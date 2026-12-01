import tempfile
import unittest
from pathlib import Path

from helpers import ROOT, make_repo, make_work_repo

from foundry import config


class LayeringTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / "profiles").mkdir()
        (self.root / "repos").mkdir()
        (self.root / "defaults.toml").write_text('[approval]\nmode = "risk"\nauto_merge = false\n[ci]\nmax_fix_loops = 5\n')
        (self.root / "profiles" / "personal.toml").write_text('[ci]\nmax_fix_loops = 3\n')
        (self.root / "profiles" / "work.toml").write_text('[approval]\nmode = "pr-review"\n')

    def test_later_layers_win_and_merge_deeply(self):
        repo = make_repo("git@github.com:me/widget.git")
        (self.root / "repos" / "widget.toml").write_text('[ci]\ntrigger = "pr"\n')
        (repo / ".factory.toml").write_text('[ci]\nmax_fix_loops = 1\n')
        resolved = config.load_config(repo, self.root)
        self.assertEqual(resolved["ci"], {"max_fix_loops": 1, "trigger": "pr"})
        self.assertEqual(resolved["profile"], "personal")
        self.assertEqual(resolved["repo"]["name"], "widget")

    def test_repo_file_cannot_enable_auto_merge_in_pr_review_mode(self):
        repo = make_repo("https://github.com/org/webapp.git")
        (self.root / "repos" / "webapp.toml").write_text('profile = "work"\n')
        (repo / ".factory.toml").write_text('[approval]\nauto_merge = true\n')
        resolved = config.load_config(repo, self.root)
        self.assertEqual(resolved["approval"]["mode"], "pr-review")
        self.assertFalse(resolved["approval"]["auto_merge"])

    def test_unknown_profile_is_an_error(self):
        repo = make_repo()
        (repo / ".factory.toml").write_text('profile = "nope"\n')
        with self.assertRaises(config.ConfigError):
            config.load_config(repo, self.root)

    def test_role_prompt_files_are_joined_ahead_of_extra_prompt(self):
        (self.root / "prompts" / "widget").mkdir(parents=True)
        (self.root / "prompts" / "widget" / "a.md").write_text("# A\nfirst\n")
        (self.root / "prompts" / "widget" / "b.md").write_text("second")
        (self.root / "repos" / "widget.toml").write_text(
            '[roles.builder]\nprompts = ["widget/a.md", "widget/b.md"]\nextra_prompt = "third"\n')
        resolved = config.load_config(make_repo("git@github.com:me/widget.git"), self.root)
        self.assertEqual(resolved["roles"]["builder"]["extra_prompt"], "# A\nfirst\n\nsecond\n\nthird")

    def test_prompt_paths_cannot_leave_the_prompts_folder(self):
        (self.root / "prompts").mkdir()
        (self.root / "secret.md").write_text("nope")
        repo = make_repo()
        (repo / ".factory.toml").write_text('[roles.builder]\nprompts = ["../secret.md"]\n')
        with self.assertRaises(config.ConfigError):
            config.load_config(repo, self.root)

    def test_missing_prompt_file_is_an_error(self):
        repo = make_repo()
        (repo / ".factory.toml").write_text('[roles.builder]\nprompts = ["nope.md"]\n')
        with self.assertRaises(config.ConfigError):
            config.load_config(repo, self.root)

    def test_role_effort_max_is_an_error(self):
        repo = make_repo()
        (repo / ".factory.toml").write_text('[roles.builder]\neffort = "max"\n')
        with self.assertRaises(config.ConfigError):
            config.load_config(repo, self.root)

    def test_role_model_and_effort_override_by_layer(self):
        (self.root / "profiles" / "personal.toml").write_text('[roles.builder]\nmodel = "sonnet"\neffort = "low"\n')
        repo = make_repo()
        (repo / ".factory.toml").write_text('[roles.builder]\neffort = "high"\n')
        builder = config.load_config(repo, self.root)["roles"]["builder"]
        self.assertEqual(builder["model"], "sonnet")
        self.assertEqual(builder["effort"], "high")

    def test_followup_label_matching_source_label_is_an_error(self):
        repo = make_repo()
        (repo / ".factory.toml").write_text('[source]\nlabel = "x"\n[followups]\nfindings_label = "x"\n')
        with self.assertRaises(config.ConfigError):
            config.load_config(repo, self.root)

    def test_followup_max_per_run_must_be_a_non_negative_integer(self):
        repo = make_repo()
        for bad in ("-1", '"5"', "true"):
            with self.subTest(bad=bad):
                (repo / ".factory.toml").write_text(f"[followups]\nmax_per_run = {bad}\n")
                with self.assertRaises(config.ConfigError):
                    config.load_config(repo, self.root)

    def test_repo_name_falls_back_to_folder_without_remote(self):
        repo = make_repo()
        self.assertEqual(config.repo_name(repo), repo.name)


class RealConfigTests(unittest.TestCase):
    """Guards the shipped profiles, not just the loader."""

    def test_work_profile_is_pr_review_with_jira(self):
        resolved = config.load_config(make_work_repo(), ROOT)
        self.assertEqual(resolved["approval"]["mode"], "pr-review")
        self.assertFalse(resolved["approval"]["auto_merge"])
        self.assertEqual(resolved["source"]["type"], "jira")
        self.assertEqual(resolved["commit"]["prefix"], "hook")

    def test_unknown_repo_gets_personal_profile_without_jira(self):
        repo = make_repo("git@github.com:me/side-project.git")
        resolved = config.load_config(repo, ROOT)
        self.assertEqual(resolved["profile"], "personal")
        self.assertEqual(resolved["source"]["type"], "github-issues")
        self.assertTrue(resolved["approval"]["auto_merge"])

    def test_followups_ship_on_with_labels_distinct_from_the_source_label(self):
        resolved = config.load_config(make_repo("git@github.com:me/side-project.git"), ROOT)
        followups = resolved["followups"]
        self.assertTrue(followups["enabled"])
        self.assertEqual(followups["max_per_run"], 5)
        self.assertNotIn(resolved["source"]["label"], (followups["findings_label"], followups["feedback_label"]))

    def test_repo_layer_overrides_followups(self):
        repo = make_repo()
        (repo / ".factory.toml").write_text('[followups]\nenabled = false\nmax_per_run = 2\n')
        followups = config.load_config(repo, ROOT)["followups"]
        self.assertEqual((followups["enabled"], followups["max_per_run"]), (False, 2))
        self.assertEqual(followups["findings_label"], "code-foundry-findings")

    def test_screenshots_ship_off(self):
        shots = config.load_defaults(ROOT)["screenshots"]
        self.assertEqual((shots["paths"], shots["command"]), ([], ""))
        self.assertNotIn("ref_prefix", shots)

    def test_insights_prices_ship_empty_so_no_cost_is_invented(self):
        self.assertEqual(config.load_defaults(ROOT)["insights"], {"prices": {}})

    def test_load_config_still_resolves_with_the_insights_table(self):
        resolved = config.load_config(make_repo("git@github.com:me/side-project.git"), ROOT)
        self.assertEqual(resolved["insights"]["prices"], {})
        self.assertEqual(resolved["profile"], "personal")


if __name__ == "__main__":
    unittest.main()
