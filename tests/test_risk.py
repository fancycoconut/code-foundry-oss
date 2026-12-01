import contextlib
import io
import json
import unittest

from helpers import ROOT, git, make_repo, make_work_repo, write

from foundry import cli, config, risk


def personal_config():
    return config.load_config(make_repo("git@github.com:me/side.git"), ROOT)


def work_config():
    return config.load_config(make_work_repo(), ROOT)


class AssessTests(unittest.TestCase):
    def setUp(self):
        self.conf = personal_config()

    def test_small_docs_change_is_very_low(self):
        result = risk.assess({"README.md": 10, "docs/guide.md": 5}, self.conf)
        self.assertEqual(result.level, "very-low", result.reasons)

    def test_tests_only_change_is_very_low(self):
        result = risk.assess({"src/Api.Tests/OrderSpecs.cs": 30}, self.conf)
        self.assertEqual(result.level, "very-low", result.reasons)

    def test_small_code_change_is_low(self):
        result = risk.assess({"src/Orders/OrderService.cs": 40}, self.conf)
        self.assertEqual(result.level, "low", result.reasons)

    def test_auth_or_migration_is_high(self):
        for path in ("src/Auth/TokenValidator.cs", "db/Migrations/0042_add_scope.sql", "src/PaymentGateway.cs"):
            with self.subTest(path=path):
                self.assertEqual(risk.assess({path: 5}, self.conf).level, "high")

    def test_size_thresholds(self):
        mid = {f"src/f{i}.cs": 10 for i in range(8)}
        big = {f"src/f{i}.cs": 10 for i in range(20)}
        self.assertEqual(risk.assess(mid, self.conf).level, "medium")
        self.assertEqual(risk.assess(big, self.conf).level, "high")
        self.assertEqual(risk.assess({"src/a.cs": 800}, self.conf).level, "high")

    def test_predicted_files_ignore_line_limits(self):
        self.assertEqual(risk.assess({"src/a.cs": 0}, self.conf, predicted=True).level, "low")

    def test_critical_bug_escalates_to_high(self):
        result = risk.assess({"src/a.cs": 5}, self.conf, {"type": "Bug", "priority": "Critical"})
        self.assertEqual(result.level, "high")

    def test_item_escalation_applies_with_no_files(self):
        for item, level in (({"type": "Bug", "priority": "Critical"}, "high"),
                            ({"type": "Task", "priority": "Critical"}, "medium"),
                            ({"type": "Task", "priority": "Low"}, "low")):
            with self.subTest(item=item):
                self.assertEqual(risk.assess({}, self.conf, item, predicted=True).level, level)

    def test_projects_counted_by_marker(self):
        repo = make_repo()
        for project in ("Api", "Core", "Web", "Jobs"):
            write(repo, f"src/{project}/{project}.csproj", "<Project/>")
        files = {f"src/{p}/Thing.cs": 5 for p in ("Api", "Core", "Web", "Jobs")}
        result = risk.assess(files, self.conf, repo=repo)
        self.assertEqual(result.metrics["projects"], 4)
        self.assertEqual(result.level, "high")

    def test_diff_stats_reads_committed_and_uncommitted(self):
        repo = make_repo()
        git(repo, "switch", "-q", "-c", "work")
        write(repo, "src/a.cs", "a\nb\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "a")
        write(repo, "src/b.cs", "c\n")
        git(repo, "add", ".")  # staged but uncommitted
        self.assertEqual(risk.diff_stats(repo, "main"), {"src/a.cs": 2, "src/b.cs": 1})


class GateTests(unittest.TestCase):
    def test_work_never_merges_and_always_opens_pr(self):
        conf = work_config()
        for level in risk.LEVELS:
            with self.subTest(level=level):
                self.assertEqual(risk.gate(conf, "ship", level)["decision"], "open-pr")

    def test_work_pauses_plan_only_at_high(self):
        conf = work_config()
        self.assertEqual(risk.gate(conf, "plan", "medium")["decision"], "proceed")
        self.assertEqual(risk.gate(conf, "plan", "high")["decision"], "pause")

    def test_personal_ship_decisions(self):
        conf = personal_config()
        self.assertEqual(risk.gate(conf, "ship", "very-low")["decision"], "auto-merge")
        self.assertEqual(risk.gate(conf, "ship", "low")["decision"], "open-pr")
        self.assertEqual(risk.gate(conf, "ship", "medium")["decision"], "pause")
        self.assertEqual(risk.gate(conf, "plan", "medium")["decision"], "pause")
        self.assertEqual(risk.gate(conf, "plan", "low")["decision"], "proceed")

    def test_personal_escalation_since_plan_pauses(self):
        conf = personal_config()
        self.assertEqual(risk.gate(conf, "ship", "low", plan_level="very-low")["decision"], "pause")

    def test_personal_without_auto_merge_opens_pr(self):
        conf = personal_config()
        conf["approval"]["auto_merge"] = False
        self.assertEqual(risk.gate(conf, "ship", "very-low")["decision"], "open-pr")


class EmptyFilesCliTests(unittest.TestCase):
    """A no-code plan predicts no files."""

    def rate(self, repo, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.risk_main(["--repo", str(repo), *argv]), 0)
        return json.loads(output.getvalue())

    def test_a_no_code_plan_is_low_with_a_deterministic_gate_in_both_profiles(self):
        for profile, make in (("personal", make_repo), ("work", make_work_repo)):
            with self.subTest(profile=profile):
                repo = make()
                first = self.rate(repo, "--no-code", "--item-type", "task", "--gate", "plan")
                self.assertEqual((first["level"], first["gate"]["decision"]), ("low", "proceed"))
                self.assertTrue(first["metrics"]["predicted"])
                self.assertEqual(self.rate(repo, "--no-code", "--item-type", "task", "--gate", "plan"), first)

    def test_a_critical_bug_with_no_code_pauses_the_plan(self):
        result = self.rate(make_repo(), "--no-code", "--item-type", "Bug", "--priority", "Critical", "--gate", "plan")
        self.assertEqual((result["level"], result["gate"]["decision"]), ("high", "pause"))

    def test_an_empty_or_missing_file_list_is_a_usage_error(self):
        for argv in (["--files"], [], ["--no-code", "--files", "a.py"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.risk_main([*argv, "--gate", "plan"])

    def test_pr_review_never_merges_a_change_with_no_files(self):
        repo = make_work_repo()
        self.assertEqual(self.rate(repo, "--no-code", "--gate", "ship")["gate"]["decision"], "open-pr")


class BranchPatternTests(unittest.TestCase):
    def test_work_branches_are_lowercase_ticket_then_slug(self):
        branch = work_config()["branch"]
        self.assertEqual(branch["pattern"], "{item}-{slug}")
        self.assertIs(branch["lowercase"], True)


class CommitStyleTests(unittest.TestCase):
    def test_work_commits_use_short_style(self):
        self.assertEqual(work_config()["commit"]["style"], "short")

    def test_personal_commits_use_short_style(self):
        self.assertEqual(personal_config()["commit"]["style"], "short")


class FeedbackReplyTests(unittest.TestCase):
    def test_work_drafts_replies(self):
        self.assertEqual(work_config()["feedback"]["reply"], "draft")

    def test_personal_posts_replies(self):
        self.assertEqual(personal_config()["feedback"]["reply"], "post")


class SourceLabelTests(unittest.TestCase):
    def test_personal_uses_code_foundry_run_label(self):
        self.assertEqual(personal_config()["source"]["label"], "code-foundry-run")

    def test_work_uses_code_foundry_run_label(self):
        self.assertEqual(work_config()["source"]["label"], "code-foundry-run")


class RoleModelTests(unittest.TestCase):
    def test_personal_planner_uses_opus_at_low_effort(self):
        planner = personal_config()["roles"]["planner"]
        self.assertEqual(planner["model"], "opus")
        self.assertEqual(planner["effort"], "low")

    def test_personal_other_roles_use_sonnet_with_agent_effort(self):
        roles = personal_config()["roles"]
        for name in ("builder", "reviewer", "fixer"):
            with self.subTest(role=name):
                self.assertEqual(roles[name]["model"], "sonnet")
                self.assertNotIn("effort", roles[name])

    def test_work_roles_keep_agent_defaults(self):
        roles = work_config()["roles"]
        for name in ("planner", "builder", "reviewer", "fixer"):
            with self.subTest(role=name):
                self.assertNotIn("model", roles[name])
                self.assertNotIn("effort", roles[name])


if __name__ == "__main__":
    unittest.main()
