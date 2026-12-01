import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import write

from foundry import cli, worktrees


class TidyLeftoverTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="foundry-test-"))
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_dir = self.home / "worktrees" / "run-1"

    def test_removes_leftover_and_empty_run_dir(self):
        write(self.run_dir, "repo/node_modules/x.js", "x")
        removed = worktrees.tidy_leftover(str(self.run_dir / "repo"))
        self.assertEqual(len(removed), 2)
        self.assertFalse(self.run_dir.exists())
        self.assertTrue((self.home / "worktrees").exists())

    def test_keeps_run_dir_that_is_not_empty(self):
        write(self.run_dir, "repo/a", "x")
        write(self.run_dir, "other/b", "x")
        worktrees.tidy_leftover(str(self.run_dir / "repo"))
        self.assertTrue((self.run_dir / "other").exists())

    def test_refuses_a_live_worktree(self):
        write(self.run_dir, "repo/.git", "gitdir: x")
        with self.assertRaises(ValueError):
            worktrees.tidy_leftover(str(self.run_dir / "repo"))
        self.assertTrue((self.run_dir / "repo").exists())

    def test_refuses_paths_outside_worktrees_dir(self):
        outside = self.home / "runs"
        write(outside, "a", "x")
        for bad in (str(outside), str(self.home / "worktrees"), str(self.run_dir / ".." / ".." / "runs")):
            with self.assertRaises(ValueError):
                worktrees.tidy_leftover(bad)
        self.assertTrue((outside / "a").exists())

    def test_missing_path_is_a_no_op(self):
        self.assertEqual(worktrees.tidy_leftover(str(self.run_dir / "repo")), [])

    def test_cli_reports_removed_and_refusal(self):
        write(self.run_dir, "repo/a", "x")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(cli.worktree_main(["tidy", str(self.run_dir / "repo")]), 0)
            self.assertEqual(cli.worktree_main(["tidy", str(self.home)]), 1)
        self.assertEqual(len(json.loads(out.getvalue())["removed"]), 2)
        self.assertIn("not inside", err.getvalue())


if __name__ == "__main__":
    unittest.main()
