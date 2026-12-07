import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import make_repo, write

from foundry import cli, install

SKILL_FILES = {"factory/SKILL.md": "skill\n", "factory/stages/verify.md": "verify\n",
               "factory-shared/roles.md": "roles\n"}


class DriftTestCase(unittest.TestCase):
    """A fake repo and a fake install, so the developer's real ~/.claude is never read."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="foundry-test-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name) / "repo"
        self.dest = Path(scratch.name) / "installed"
        for rel, text in SKILL_FILES.items():
            write(self.root / "skills", rel, text)
            write(self.dest, rel, text)

    def drift(self) -> list[str]:
        return install.installed_skill_drift(self.root, self.dest)


class InstalledSkillDriftTests(DriftTestCase):
    def test_identical_copies_are_not_drift(self):
        self.assertEqual(self.drift(), [])

    def test_symlinked_skills_are_not_drift(self):
        linked = self.dest.with_name("linked")
        linked.mkdir()
        try:
            for name in ("factory", "factory-shared"):
                os.symlink(self.root / "skills" / name, linked / name, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlinks aren't allowed here: {error}")
        self.assertEqual(install.installed_skill_drift(self.root, linked), [])

    def test_changed_and_missing_files_are_reported(self):
        write(self.dest, "factory/SKILL.md", "old\n")
        (self.dest / "factory" / "stages" / "verify.md").unlink()
        self.assertEqual(self.drift(), ["factory/SKILL.md", "factory/stages/verify.md"])

    def test_line_endings_alone_are_not_drift(self):
        (self.root / "skills" / "factory" / "SKILL.md").write_bytes(b"skill\n")
        (self.dest / "factory" / "SKILL.md").write_bytes(b"skill\r\n")
        self.assertEqual(self.drift(), [])

    def test_files_sync_does_not_install_are_ignored(self):
        write(self.root / "skills", "other/SKILL.md", "not ours\n")
        write(self.dest, "factory-retired/SKILL.md", "left over\n")
        self.assertEqual(self.drift(), [])

    def test_missing_destination_is_not_drift(self):
        self.assertEqual(install.installed_skill_drift(self.root, self.dest / "nope"), [])

    def test_linked_worktree_is_not_checked(self):
        write(self.root, ".git", "gitdir: elsewhere\n")
        write(self.dest, "factory/SKILL.md", "old\n")
        self.assertEqual(self.drift(), [])

    def test_claude_skills_dir_overrides_the_destination(self):
        write(self.dest, "factory/SKILL.md", "old\n")
        with mock.patch.dict(os.environ, {"CLAUDE_SKILLS_DIR": str(self.dest)}):
            self.assertEqual(install.installed_skill_drift(self.root), ["factory/SKILL.md"])

    def test_unreadable_file_does_not_raise(self):
        with mock.patch.object(Path, "read_bytes", side_effect=PermissionError("locked")):
            self.assertEqual(self.drift(), [])


class InstalledSkillVersionTests(DriftTestCase):
    def test_reads_the_recorded_version(self):
        write(self.dest, ".factory-source-version", "abc123-dirty\n")
        self.assertEqual(install.installed_factory_version(self.dest), "abc123-dirty")

    def test_missing_file_is_none(self):
        self.assertIsNone(install.installed_factory_version(self.dest))

    def test_unreadable_file_is_none(self):
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked")):
            self.assertIsNone(install.installed_factory_version(self.dest))

    def test_claude_skills_dir_overrides_the_destination(self):
        write(self.dest, ".factory-source-version", "abc123\n")
        with mock.patch.dict(os.environ, {"CLAUDE_SKILLS_DIR": str(self.dest)}):
            self.assertEqual(install.installed_factory_version(), "abc123")


class ConfigCliDriftTests(DriftTestCase):
    def call(self) -> tuple[int, str, str]:
        repo = make_repo()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "FOUNDRY_ROOT", self.root), \
                mock.patch.dict(os.environ, {"CLAUDE_SKILLS_DIR": str(self.dest)}), \
                redirect_stdout(out), redirect_stderr(err):
            code = cli.config_main(["--repo", str(repo), "profile"])
        return code, out.getvalue(), err.getvalue()

    def test_drift_warns_on_stderr_and_leaves_stdout_and_exit_code_alone(self):
        write(self.dest, "factory/SKILL.md", "old\n")
        code, out, err = self.call()
        self.assertEqual((code, json.loads(out)), (0, "personal"))
        self.assertEqual(err, f"factory-config: warning: installed skills differ from {self.root} "
                              "(1 files, e.g. factory/SKILL.md); run ./sync.sh\n")

    def test_no_warning_without_drift(self):
        code, out, err = self.call()
        self.assertEqual((code, json.loads(out), err), (0, "personal", ""))


if __name__ == "__main__":
    unittest.main()
