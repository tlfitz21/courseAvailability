"""Monitor a Virginia Tech timetable CRN and optionally email on openings."""

from __future__ import annotations

import base64
import argparse
import json
import os
import re
import smtplib
import ssl
import sys
from email.message import EmailMessage
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener


TIMETABLE_URL = "https://selfservice.banner.vt.edu/ssb/HZSKVTSC.P_DispRequest"
RESULTS_URL = "https://selfservice.banner.vt.edu/ssb/HZSKVTSC.P_ProcRequest"
TIMETABLE_LINK = "https://selfservice.banner.vt.edu/ssb/HZSKVTSC.P_DispRequest"
STATE_PATH = ".course-monitor-state.json"


class MonitorError(RuntimeError):
    """Raised when the timetable or notification cannot be handled safely."""


class _PageParser(HTMLParser):
    """Collect table rows and visible text from the timetable response."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.text_parts: list[str] = []
        self._row: list[str] | None = None
        self._cell_parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell_parts = []
        elif tag == "br" and self._cell_parts is not None:
            self._cell_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._row is not None and self._cell_parts is not None:
            self._row.append(_clean_text("".join(self._cell_parts)))
            self._cell_parts = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)
        if self._cell_parts is not None:
            self._cell_parts.append(data)


def _clean_text(value: str) -> str:
    return " ".join(value.replace("\xa0", " ").split())


def parse_open_only_result(html: str, crn: str) -> bool:
    """Return True if CRN is listed, False if the timetable confirms no rows.

    The public timetable hides full classes when its open-only filter is used.
    Unexpected response shapes raise an error instead of being mistaken for a
    full section.
    """
    parser = _PageParser()
    parser.feed(html)
    page_text = _clean_text(" ".join(parser.text_parts)).casefold()
    target = str(crn).strip()

    if "no sections found for this inquiry" in page_text and "full classes are not displayed" in page_text:
        return False

    if re.search(rf"(?<!\d){re.escape(target)}(?!\d)", page_text):
        return True

    for row in parser.rows:
        if row and _clean_text(row[0]) == target:
            return True

    if any(row and re.fullmatch(r"\d{5}", row[0]) for row in parser.rows):
        raise MonitorError(f"Timetable returned sections, but not the requested CRN {target}.")

    raise MonitorError("Could not confirm the timetable search result; no availability alert was sent.")


def fetch_open_status(term_code: str, campus_code: str, crn: str) -> bool:
    """Submit an open-only CRN search using the public timetable form."""
    cookie_jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(cookie_jar))
    headers = {
        "User-Agent": "course-availability-monitor/1.0 (personal timetable checker)",
        "Accept": "text/html,application/xhtml+xml",
    }

    try:
        opener.open(Request(TIMETABLE_URL, headers=headers), timeout=30).close()
        fields = {
            "CAMPUS": campus_code,
            "TERMYEAR": term_code,
            "CORE_CODE": "AR%",
            "subj_code": "%",
            "SCHDTYPE": "%",
            "CRSE_NUMBER": "",
            "crn": crn,
            "open_only": "on",
            "disp_comments_in": "Y",
            "sess_code": "%",
            "BTN_PRESSED": "FIND class sections",
        }
        post_headers = headers | {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": TIMETABLE_URL,
        }
        request = Request(RESULTS_URL, data=urlencode(fields).encode(), headers=post_headers)
        with opener.open(request, timeout=30) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            html = response.read().decode(charset, errors="replace")
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise MonitorError(f"Unable to retrieve the Virginia Tech timetable: {exc}") from exc

    return parse_open_only_result(html, crn)


class GitHubStateStore:
    """Store the last status in the repository to prevent repeated alerts."""

    def __init__(self, term_code: str, campus_code: str, crn: str) -> None:
        self.repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
        self.token = os.environ.get("GITHUB_TOKEN", "").strip()
        self.sha: str | None = None
        self.identity = {"term_code": term_code, "campus_code": campus_code, "crn": crn}
        self.enabled = bool(self.repository and self.token)

    def _request(self, method: str, payload: dict[str, str] | None = None) -> dict:
        url = f"https://api.github.com/repos/{self.repository}/contents/{STATE_PATH}"
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(
            url,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "course-availability-monitor",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with build_opener().open(request, timeout=20) as response:
                return json.loads(response.read())
        except HTTPError as exc:
            if method == "GET" and exc.code == 404:
                return {}
            detail = exc.read().decode(errors="replace")
            raise MonitorError(f"GitHub state storage returned HTTP {exc.code}: {detail}") from exc
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise MonitorError(f"Unable to access GitHub state storage: {exc}") from exc

    def load(self) -> bool | None:
        if not self.enabled:
            return None
        result = self._request("GET")
        if not result:
            return None
        self.sha = result.get("sha")
        try:
            encoded = result["content"].replace("\n", "")
            state = json.loads(base64.b64decode(encoded).decode("utf-8"))
            value = state["is_open"]
            if not isinstance(value, bool):
                raise ValueError("is_open is not a boolean")
            if any(state.get(key) != expected for key, expected in self.identity.items()):
                return None
            return value
        except (KeyError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MonitorError("The saved monitor state is invalid; refusing to send duplicate alerts.") from exc

    def save(self, is_open: bool) -> None:
        if not self.enabled:
            return
        state = json.dumps(self.identity | {"is_open": is_open}, indent=2) + "\n"
        payload = {
            "message": "Update course availability monitor state",
            "content": base64.b64encode(state.encode()).decode(),
        }
        if self.sha:
            payload["sha"] = self.sha
        result = self._request("PUT", payload)
        self.sha = result.get("content", {}).get("sha", self.sha)


def send_email(
    sender: str,
    app_password: str,
    recipient: str,
    crn: str,
    term_code: str,
    test_mode: bool = False,
) -> None:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    if test_mode:
        message["Subject"] = "Test: VT course availability monitor"
        message.set_content("This is a test email. The monitor has not confirmed that a course is open.\n")
    else:
        message["Subject"] = f"VT course may be open: CRN {crn}"
        message.set_content(
            f"CRN {crn} for term {term_code} appeared in Virginia Tech's public "
            "ONLY OPEN Sections results.\n\n"
            "Availability can change quickly and does not guarantee you can register. "
            "Please verify in HokieSPA and register manually if eligible.\n\n"
            f"Timetable: {TIMETABLE_LINK}\n"
        )

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as smtp:
            smtp.login(sender, app_password.replace(" ", ""))
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        raise MonitorError(f"Unable to send the Gmail notification: {exc}") from exc


def main() -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument(
        "--test-email",
        action="store_true",
        help="send a test email without checking the timetable",
    )
    args = argument_parser.parse_args()
    term_code = os.environ.get("TERM_CODE", "202701")
    campus_code = os.environ.get("CAMPUS_CODE", "0")
    crn = os.environ.get("COURSE_CRN", "13603")

    try:
        if args.test_email:
            sender = os.environ.get("GMAIL_ADDRESS", "").strip()
            password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
            recipient = os.environ.get("ALERT_TO", sender).strip()
            if not sender or not password or not recipient:
                raise MonitorError("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD before testing email delivery.")
            send_email(sender, password, recipient, crn, term_code, test_mode=True)
            print(f"Test email sent to {recipient}.")
            return 0

        is_open = fetch_open_status(term_code, campus_code, crn)
        state_store = GitHubStateStore(term_code, campus_code, crn)
        was_open = state_store.load()
        print(f"CRN {crn} ({term_code}): {'OPEN' if is_open else 'not listed as open'}")

        if is_open and was_open is not True:
            sender = os.environ.get("GMAIL_ADDRESS", "").strip()
            password = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
            recipient = os.environ.get("ALERT_TO", sender).strip()
            if not sender or not password or not recipient:
                raise MonitorError("Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD before an opening can be emailed.")
            send_email(sender, password, recipient, crn, term_code)
            print(f"Availability notification sent to {recipient}.")

        if state_store.enabled and was_open is not is_open:
            state_store.save(is_open)
            print("Saved the status transition to the repository.")
        elif not state_store.enabled:
            print("Persistent alert state is unavailable; local runs may notify on each open check.")
        return 0
    except MonitorError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())