import re
import unittest

from helpers import ROOT, git

STAGES = ("intake", "plan", "build", "verify", "ship", "deliver", "address")
STAGES_DIR = ROOT / "skills" / "factory" / "stages"
RETIRED_SKILL = re.compile(rf"\bfactory-({'|'.join(STAGES)})\b")
# A backticked .md path, or any backticked path that climbs out of the stages folder.
REFERENCE = re.compile(r"`(\.\./[^`\s]+|[^`\s]+\.md)`")
# These name the retired skills on purpose: sync.sh removes them.
MAY_NAME_RETIRED = ("sync.sh", "tests/test_skill_layout.py")

SYNC_SCRIPT = ROOT / "sync.sh"


def stage_text(stage: str) -> str:
    return (STAGES_DIR / f"{stage}.md").read_text(encoding="utf-8")


class StageFileTests(unittest.TestCase):
    def test_stage_files_have_no_frontmatter(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                self.assertTrue(stage_text(stage).startswith("# "))

    def test_stages_are_not_separate_skills(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                self.assertFalse((ROOT / "skills" / f"factory-{stage}").exists())

    def test_relative_references_resolve(self):
        for stage in STAGES:
            for reference in REFERENCE.findall(stage_text(stage)):
                # <run dir>/pr-body.md and the like are made at run time; only repo paths are checked.
                if "<" in reference and not reference.startswith("../"):
                    continue
                with self.subTest(stage=stage, reference=reference):
                    fixed, templated, _ = reference.partition("<")
                    target = STAGES_DIR / fixed
                    self.assertTrue(target.is_dir() if templated else target.is_file())

    def test_factory_skill_names_every_stage_file(self):
        skill = (ROOT / "skills" / "factory" / "SKILL.md").read_text(encoding="utf-8")
        for stage in STAGES:
            with self.subTest(stage=stage):
                self.assertIn(f"stages/{stage}.md", skill)

    def test_nothing_refers_to_the_retired_skills(self):
        for name in git(ROOT, "ls-files").splitlines():
            if name.startswith(MAY_NAME_RETIRED):
                continue
            with self.subTest(file=name):
                text = (ROOT / name).read_text(encoding="utf-8")
                self.assertIsNone(RETIRED_SKILL.search(text))

    def test_state_schema_reference_in_conventions_resolves(self):
        shared = ROOT / "skills" / "factory-shared"
        references = REFERENCE.findall((shared / "conventions.md").read_text(encoding="utf-8"))
        self.assertIn("state-schema.md", references)
        self.assertTrue((shared / "state-schema.md").is_file())


class FixerReuseTests(unittest.TestCase):
    def test_verify_limits_reuse_to_the_verify_stage(self):
        notes = [line for line in stage_text("verify").splitlines() if "with SendMessage" in line]
        self.assertEqual(len(notes), 1)
        self.assertIn("In the verify stage only (when address runs this loop, launch a new fixer each round)", notes[0])

    def test_verify_replaces_a_fixer_that_cannot_be_continued(self):
        self.assertIn(
            "(roles.md, Limits), except on exit 2: don't resend; launch a new `roles.fixer` with the full inputs, "
            "as for a first launch (resend-once-then-fail applies to it).",
            stage_text("verify"),
        )

    def test_verify_launches_a_new_fixer_for_review_findings(self):
        self.assertIn("always launch a new `roles.fixer`", stage_text("verify"))

    def test_address_and_build_never_continue_a_fixer(self):
        continues_fixer = re.compile(r"(?i)\bcontinu\w*[^.\n]*fixer|fixer[^.\n]*(SendMessage|\bcontinu)")
        for stage in ("address", "build"):
            with self.subTest(stage=stage):
                self.assertIsNone(continues_fixer.search(stage_text(stage)))


class ReviewOutcomesKeptTests(unittest.TestCase):
    def test_verify_records_the_reviewed_head_and_never_replaces_stored_results(self):
        verify = stage_text("verify")
        for text in ("review.reviewed_head", "rev-parse HEAD", "never replace what is stored"):
            with self.subTest(text=text):
                self.assertIn(text, verify)

    def test_state_schema_documents_reviewed_head(self):
        schema = (ROOT / "skills" / "factory-shared" / "state-schema.md").read_text(encoding="utf-8")
        self.assertIn("reviewed_head", schema)


class UsageEventTests(unittest.TestCase):
    def test_usage_waits_for_a_background_agents_task_notification(self):
        roles = (ROOT / "skills" / "factory-shared" / "roles.md").read_text(encoding="utf-8")
        self.assertIn(
            "A background role agent's hand-back message has no usage numbers: wait for its task notification before "
            "emitting the event, and copy them from there.",
            roles,
        )

    def test_plan_records_a_pause_entry_for_open_questions(self):
        step = stage_text("plan").split("6. **Decide.**")[1]
        self.assertIn('"decision":"pause","why":"open questions","level":<level>,"reasons":<reasons>,"open_questions"', step)
        self.assertIn("If the step 4 gate decision wasn't `pause`", step)
        self.assertIn("add no entry", step)
        self.assertIn("as well as that entry, not in place of it", step)


class SourceVersionTests(unittest.TestCase):
    def test_version_covers_skills_and_agents(self):
        self.assertIn("status --porcelain -- skills agents", SYNC_SCRIPT.read_text(encoding="utf-8"))

    def test_version_is_written_after_the_agents_are_installed(self):
        script = SYNC_SCRIPT.read_text(encoding="utf-8")
        agents_loop = script.index("/agents/foundry-*.md; do")
        self.assertGreater(script.index("|| write_source_version"), agents_loop)


if __name__ == "__main__":
    unittest.main()
