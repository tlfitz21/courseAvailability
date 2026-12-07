import unittest

from src.course_monitor import MonitorError, parse_open_only_result


class ParseOpenOnlyResultTests(unittest.TestCase):
    def test_target_crn_in_results_means_open(self) -> None:
        html = """
        <div>Search Results</div>
        <div>Full Classes are not displayed.</div>
        <table><tr><th>CRN</th><th>Course</th></tr>
        <tr><td><a>13603</a></td><td>CS-4094 Computer Science Capstone</td></tr></table>
        """
        self.assertTrue(parse_open_only_result(html, "13603"))

    def test_target_crn_in_visible_result_text_means_open(self) -> None:
        html = """
        <div>Full Classes are not displayed.</div>
        <div>CRN ? Course Title</div>
        <div>13602 CS-4094 Computer Science Capstone</div>
        <div>Comments for CRN 13602: Social Computing</div>
        """
        self.assertTrue(parse_open_only_result(html, "13602"))

    def test_no_sections_means_not_listed_as_open(self) -> None:
        html = """
        <div>Search Results</div>
        <div>Full Classes are not displayed.</div>
        <div>There was a problem with your request:</div>
        <div>NO SECTIONS FOUND FOR THIS INQUIRY.</div>
        """
        self.assertFalse(parse_open_only_result(html, "13603"))

    def test_wrong_crn_in_nonempty_results_is_an_error(self) -> None:
        html = """
        <div>Search Results</div><div>Full Classes are not displayed.</div>
        <table><tr><td>99999</td><td>CS-4094</td></tr></table>
        """
        with self.assertRaises(MonitorError):
            parse_open_only_result(html, "13603")

    def test_unrecognized_or_error_page_is_not_treated_as_full(self) -> None:
        with self.assertRaises(MonitorError):
            parse_open_only_result("<html><body>Service unavailable</body></html>", "13603")


if __name__ == "__main__":
    unittest.main()