import io
import json
import locale
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import ORPHAN_SCRIPT, SPAWN_SCRIPT, assert_closed, git, make_repo, write  # also puts lib/ on sys.path

from foundry import ci, cli, processes

ANNOTATION = ("The job was not started because recent account payments have failed "
              "or your spending limit needs to be increased.")


class BlockedReasonTests(unittest.TestCase):
    def test_the_billing_annotation_is_classified(self):
        self.assertEqual(ci.blocked_reason(ANNOTATION), {"kind": "billing", "message": ANNOTATION})

    def test_each_half_on_its_own(self):
        for text in ("recent account payments have failed", "your spending limit needs to be increased"):
            self.assertEqual(ci.blocked_reason(text)["kind"], "billing")

    def test_case_insensitive(self):
        self.assertEqual(ci.blocked_reason(ANNOTATION.upper())["kind"], "billing")

    def test_message_is_the_matched_line(self):
        found = ci.blocked_reason("Process completed with exit code 1.\n" + ANNOTATION)
        self.assertEqual(found["message"], ANNOTATION)

    def test_ordinary_failures_and_empty_text_are_not_blocked(self):
        self.assertIsNone(ci.blocked_reason("FAILED tests/test_x.py::test_y - AssertionError"))
        self.assertIsNone(ci.blocked_reason(""))


class CiCliTests(unittest.TestCase):
    def call(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.ci_main(list(argv))
        return code, json.loads(out.getvalue())

    def test_blocked(self):
        code, out = self.call("blocked", "--text", ANNOTATION)
        self.assertEqual((code, out), (0, {"blocked": True, "kind": "billing", "message": ANNOTATION}))

    def test_not_blocked(self):
        code, out = self.call("blocked", "--text", "assertion failed")
        self.assertEqual((code, out), (0, {"blocked": False, "kind": None, "message": None}))


def pr_view(state="MERGED", head="abc", base="main"):
    return {"state": state, "headRefOid": head, "baseRefName": base}


class MissedCommitsTests(unittest.TestCase):
    def test_an_open_pr_has_missed_nothing(self):
        self.assertEqual(ci.missed_commits(pr_view("OPEN"), ["def"]),
                         {"open": True, "state": "open", "final_head": "abc", "missed": []})

    def test_a_merged_or_closed_pr_missed_the_unmerged_commits(self):
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state=state):
                self.assertEqual(ci.missed_commits(pr_view(state), ["def"]),
                                 {"open": False, "state": state.lower(), "final_head": "abc", "missed": ["def"]})


class PrGuardTests(unittest.TestCase):
    """Real git against a local origin; only `gh pr view` is stubbed."""

    def setUp(self):
        self.origin = make_repo()
        self.repo = Path(tempfile.mkdtemp(prefix="foundry-test-"), "clone")
        git(self.origin, "clone", "-q", str(self.origin), str(self.repo))
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "checkout", "-q", "-b", "feature")
        self.pushed = self.commit(self.repo, "pushed.txt")

    def commit(self, repo, name):
        write(repo, name, name)
        git(repo, "add", name)
        git(repo, "commit", "-q", "-m", name)
        return git(repo, "rev-parse", "HEAD").strip()

    def push(self):
        git(self.repo, "push", "-q", "origin", "feature")

    def squash_merge(self):
        """Squash the pushed branch into the origin's main, then delete the branch."""
        git(self.origin, "merge", "-q", "--squash", "feature")
        git(self.origin, "commit", "-q", "-m", "squashed")
        git(self.origin, "branch", "-q", "-D", "feature")

    def guard(self, **view):
        with mock.patch.object(ci, "_view_pr", return_value=pr_view(**{"head": self.pushed, **view})):
            return ci.pr_guard(self.repo, 7)

    def test_an_open_pr(self):
        self.commit(self.repo, "unpushed.txt")
        out = self.guard(state="OPEN")
        self.assertEqual((out["open"], out["missed"], out["uncertain"]), (True, [], False))

    def test_commits_after_a_squash_merge_are_missed_oldest_first(self):
        self.push()
        self.squash_merge()
        late = [self.commit(self.repo, "late.txt"), self.commit(self.repo, "later.txt")]
        out = self.guard()
        self.assertEqual((out["state"], out["missed"], out["uncertain"]), ("merged", late, False))

    def test_a_closed_pr_reports_the_unpushed_commit(self):
        self.push()
        late = self.commit(self.repo, "late.txt")
        out = self.guard(state="CLOSED")
        self.assertEqual((out["state"], out["missed"]), ("closed", [late]))

    def test_nothing_is_missed_when_head_is_the_final_head(self):
        self.push()
        self.squash_merge()
        out = self.guard()
        self.assertEqual((out["missed"], out["uncertain"]), ([], False))

    def test_a_local_branch_behind_the_final_head_missed_nothing(self):
        self.push()
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(self.guard()["missed"], [])

    def test_a_merged_base_does_not_report_its_commits(self):
        self.push()
        self.commit(self.origin, "base.txt")
        git(self.repo, "fetch", "-q", "origin")
        git(self.repo, "merge", "-q", "--no-edit", "origin/main")
        merge = git(self.repo, "rev-parse", "HEAD").strip()
        self.assertEqual(self.guard()["missed"], [merge])

    def test_a_final_head_that_is_not_local_is_fetched_from_the_pull_ref(self):
        self.push()
        git(self.origin, "checkout", "-q", "feature")
        head = self.commit(self.origin, "from-github.txt")
        git(self.origin, "update-ref", "refs/pull/7/head", head)
        git(self.origin, "checkout", "-q", "main")
        git(self.origin, "branch", "-q", "-D", "feature")
        out = self.guard(head=head)
        self.assertEqual((out["missed"], out["uncertain"]), ([], False))

    def test_a_head_that_diverged_from_the_final_head_is_uncertain(self):
        git(self.repo, "commit", "-q", "--amend", "-m", "amended before the merge")
        amended = git(self.repo, "rev-parse", "HEAD").strip()
        git(self.repo, "reset", "-q", "--hard", self.pushed)
        original = self.commit(self.repo, "original.txt")
        out = self.guard(head=amended)
        self.assertEqual((out["missed"], out["uncertain"]), ([self.pushed, original], True))

    def test_an_unknown_final_head_reports_every_commit_off_the_base(self):
        late = self.commit(self.repo, "late.txt")
        out = self.guard(head="0" * 40)
        self.assertEqual((out["missed"], out["uncertain"]), ([self.pushed, late], True))

    def test_a_base_that_cannot_be_fetched_is_uncertain(self):
        git(self.repo, "remote", "set-url", "origin", str(self.repo / "gone"))
        out = self.guard()
        self.assertEqual((out["missed"], out["uncertain"]), ([], True))

    def test_a_fetch_that_times_out_is_uncertain(self):
        run = ci._run

        def slow_fetch(repo, *command):
            if command[1] == "fetch":
                raise subprocess.TimeoutExpired(command, ci.GUARD_TIMEOUT_SECONDS)
            return run(repo, *command)

        with mock.patch.object(ci, "_run", side_effect=slow_fetch):
            out = self.guard()
        self.assertEqual((out["missed"], out["uncertain"]), ([], True))

    def test_an_unknown_base_is_an_error(self):
        with self.assertRaises(RuntimeError):
            self.guard(base="no-such-branch")


class PrGuardCliTests(unittest.TestCase):
    """gh and git are both stubbed."""

    def call(self, **stub):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ci, "_run", **stub), redirect_stdout(out), redirect_stderr(err):
            code = cli.ci_main(["pr-guard", "--repo", ".", "--pr", "7"])
        return code, out.getvalue(), err.getvalue()

    def fake_commands(self, state):
        def run(repo, *command):
            if command[0] == "gh":
                return json.dumps(pr_view(state))
            return "def\n" if command[1] == "rev-list" else ""
        return run

    def test_open_exits_0(self):
        code, out, _ = self.call(side_effect=self.fake_commands("OPEN"))
        self.assertEqual((code, json.loads(out)["open"]), (0, True))

    def test_merged_or_closed_exits_1(self):
        for state in ("MERGED", "CLOSED"):
            with self.subTest(state=state):
                code, out, _ = self.call(side_effect=self.fake_commands(state))
                self.assertEqual((code, json.loads(out)), (1, {
                    "open": False, "state": state.lower(), "final_head": "abc", "missed": ["def"], "uncertain": False}))

    def test_a_gh_or_git_failure_exits_2_with_the_error_on_stderr(self):
        code, out, err = self.call(side_effect=RuntimeError("gh pr view: not logged in"))
        self.assertEqual((code, out), (2, ""))
        self.assertIn("not logged in", err)

    def test_unreadable_gh_output_exits_2(self):
        self.assertEqual(self.call(return_value="not json")[0], 2)


PY = f'"{sys.executable}"'


class RunLocalTests(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()

    def test_no_command_does_not_run(self):
        self.assertEqual(ci.run_local(self.repo, "", 5)["ran"], False)

    def test_passing_command(self):
        out = ci.run_local(self.repo, f'{PY} -c "print(42)"', 30)
        self.assertEqual((out["ran"], out["passed"], out["exit"]), (True, True, 0))
        self.assertIn("42", out["tail"])

    def test_failing_command_keeps_the_output_tail(self):
        out = ci.run_local(self.repo, f'{PY} -c "import sys; print(sys.argv[1]); sys.exit(3)" boom', 30)
        self.assertEqual((out["passed"], out["exit"]), (False, 3))
        self.assertIn("boom", out["tail"])

    def test_runs_in_the_repo(self):
        Path(self.repo, "marker.txt").write_text("here")
        out = ci.run_local(self.repo, f'{PY} -c "import sys; print(open(sys.argv[1]).read())" marker.txt', 30)
        self.assertTrue(out["passed"])

    def test_tail_is_capped(self):
        out = ci.run_local(self.repo, f'{PY} -c "[print(i) for i in range(1000)]"', 30)
        self.assertEqual(len(out["tail"].splitlines()), ci.TAIL_LINES)

    def test_non_ascii_output_in_utf8_or_the_locale_encoding(self):
        script = "import sys; sys.stdout.buffer.write(chr(233).encode(sys.argv[1]))"
        for encoding in ("utf-8", locale.getpreferredencoding(False)):
            with self.subTest(encoding=encoding):
                out = ci.run_local(self.repo, f'{PY} -c "{script}" {encoding}', 30)
                self.assertEqual(out["tail"], chr(233))

    def test_every_kind_of_newline_becomes_a_line_feed(self):
        script = "import sys; sys.stdout.buffer.write(bytes([49, 13, 50, 13, 10, 51, 10]))"
        self.assertEqual(processes.run_captured([sys.executable, "-c", script], 30), (0, "1\n2\n3\n"))

    def test_python_placeholder_is_this_interpreter(self):
        out = ci.run_local(self.repo, '{python} -c "import sys; print(sys.executable)"', 30)
        self.assertEqual(out["tail"].strip(), sys.executable)

    def test_timeout_is_a_failure(self):
        out = ci.run_local(self.repo, f'{PY} -c "import time; time.sleep(10)"', 1)
        self.assertEqual((out["passed"], out["exit"]), (False, None))
        self.assertIn("timed out", out["tail"])

    def test_timeout_kills_processes_the_command_started(self):
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(30)
        self.addCleanup(server.close)
        write(Path(self.repo), "spawn.py", SPAWN_SCRIPT)
        # long enough for both interpreters to start on a slow machine
        start = time.monotonic()
        ci.run_local(self.repo, f"{{python}} spawn.py {server.getsockname()[1]}", 5)
        self.assertLess(time.monotonic() - start, 30, "the call blocked until the grandchild's 60s sleep ended")
        connection = server.accept()[0]
        self.addCleanup(connection.close)
        connection.settimeout(10)
        assert_closed(self, connection)

    def test_timeout_kills_descendants_whose_parent_exited(self):
        server = socket.create_server(("127.0.0.1", 0))
        server.settimeout(30)
        self.addCleanup(server.close)
        write(Path(self.repo), "orphan.py", ORPHAN_SCRIPT)
        out = ci.run_local(self.repo, f"{{python}} orphan.py {server.getsockname()[1]}", 15)
        self.assertIn("timed out", out["tail"])
        connection = server.accept()[0]
        self.addCleanup(connection.close)
        connection.settimeout(10)
        assert_closed(self, connection)

    def test_log_gets_the_full_output(self):
        log = Path(self.repo, "run", "ci-1-local.log")
        out = ci.run_local(self.repo, f'{PY} -c "[print(i) for i in range(1000)]"', 30, str(log))
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), [str(i) for i in range(1000)])
        self.assertEqual(out["log"], str(log))
        self.assertNotIn("tail", out)

    def test_without_a_log_path_nothing_is_written(self):
        out = ci.run_local(self.repo, f'{PY} -c "print(42)"', 30)
        self.assertNotIn("log", out)
        self.assertEqual(os.listdir(self.repo), [])

    def test_timeout_still_writes_the_log(self):
        log = Path(self.repo, "timeout.log")
        command = f'{PY} -u -c "import sys, time; print(111); print(222, file=sys.stderr); time.sleep(10)"'
        ci.run_local(self.repo, command, 2, str(log))
        written = log.read_text(encoding="utf-8")
        for expected in ("111", "222", "timed out"):
            self.assertIn(expected, written)


class RunCapturedTests(unittest.TestCase):
    def test_returns_every_line_of_both_streams_in_order(self):
        script = "import sys; print(1, flush=True); print(2, file=sys.stderr, flush=True); print(3)"
        self.assertEqual(processes.run_captured([sys.executable, "-c", script], 30), (0, "1\n2\n3\n"))

    def test_runs_outside_the_main_thread(self):
        with ThreadPoolExecutor() as pool:
            result = pool.submit(processes.run_captured, [sys.executable, "-c", "print(1)"], 30).result()
        self.assertEqual(result, (0, "1\n"))


class LocalCliTests(unittest.TestCase):
    def call(self, conf, *extra):
        out = io.StringIO()
        with mock.patch.object(cli.cfg, "load_config", return_value=conf), redirect_stdout(out):
            code = cli.ci_main(["local", "--repo", tempfile.mkdtemp(), *extra])
        return code, json.loads(out.getvalue())

    def test_nothing_configured(self):
        code, out = self.call({"ci": {}})
        self.assertEqual((code, out["ran"]), (0, False))

    def test_pass_and_fail_exit_codes(self):
        self.assertEqual(self.call({"ci": {"local_command": f'{PY} -c "pass"'}})[0], 0)
        code, out = self.call({"ci": {"local_command": f'{PY} -c "raise SystemExit(1)"'}})
        self.assertEqual((code, out["passed"]), (1, False))

    def test_log_is_passed_through(self):
        log = Path(tempfile.mkdtemp(), "local.log")
        _, out = self.call({"ci": {"local_command": f'{PY} -c "print(42)"'}}, "--log", str(log))
        self.assertEqual(out["log"], str(log))
        self.assertNotIn("tail", out)
        self.assertEqual(log.read_text(encoding="utf-8").strip(), "42")

    def test_defaults_ship_no_command(self):
        from foundry import config
        self.assertEqual(config.load_defaults()["ci"]["local_command"], "")


if __name__ == "__main__":
    unittest.main()
