import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, prbody

AUTOMATION = "https://your-org.atlassian.net/browse/PROJ-101\n\n- [ ] I added appropriate tests"
JIRA_LINKS = "\n\n[PROJ-102]: https://your-org.atlassian.net/browse/PROJ-102\n"


class MergeTests(unittest.TestCase):
    def test_empty_body_gets_only_the_section(self):
        self.assertEqual(prbody.merge("", "## Summary\nx"), f"{prbody.START}\n## Summary\nx\n{prbody.END}\n")

    def test_automation_text_is_kept_and_the_report_goes_below_it(self):
        merged = prbody.merge(AUTOMATION, "## Summary\nx")
        self.assertTrue(merged.startswith(AUTOMATION + "\n\n" + prbody.START))
        self.assertIn("## Summary\nx", merged)

    def test_existing_section_is_replaced_and_everything_around_it_kept(self):
        current = prbody.merge(AUTOMATION, "old report") + JIRA_LINKS
        merged = prbody.merge(current, "new report")
        self.assertNotIn("old report", merged)
        self.assertIn("new report", merged)
        self.assertTrue(merged.startswith(AUTOMATION))
        self.assertTrue(merged.endswith(JIRA_LINKS))

    def test_merging_the_same_report_twice_changes_nothing(self):
        once = prbody.merge(AUTOMATION, "report")
        self.assertEqual(prbody.merge(once, "report"), once)

    def test_a_start_marker_without_an_end_is_not_a_section(self):
        current = f"{AUTOMATION}\n{prbody.START}"
        self.assertTrue(prbody.merge(current, "report").startswith(current))


class PrBodyCliTests(unittest.TestCase):
    def run_merge(self, current: str | None, report: str):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "report.md").write_text(report, encoding="utf-8")
        argv = ["merge", "--report", str(tmp / "report.md"), "--out", str(tmp / "out.md")]
        if current is not None:
            (tmp / "current.md").write_text(current, encoding="utf-8")
            argv += ["--current", str(tmp / "current.md")]
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.pr_body_main(argv)
        return code, json.loads(out.getvalue()), (tmp / "out.md").read_text(encoding="utf-8")

    def test_new_pr_body(self):
        code, result, body = self.run_merge(None, "report")
        self.assertEqual((code, result["changed"]), (0, True))
        self.assertEqual(body, prbody.section("report") + "\n")

    def test_unchanged_body_reports_no_change(self):
        current = prbody.merge(AUTOMATION, "report")
        code, result, body = self.run_merge(current, "report")
        self.assertEqual((code, result["changed"], body), (0, False, current))

    def test_missing_report_file_fails(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.pr_body_main(["merge", "--report", "/nonexistent", "--out", "/tmp/x"]), 1)


if __name__ == "__main__":
    unittest.main()
