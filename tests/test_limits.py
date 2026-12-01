import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, limits, state

_ids = iter(range(1, 10_000))


class ClassifyTests(unittest.TestCase):
    def test_usage_limit_with_an_epoch_gets_resets_at(self):
        found = limits.classify("Claude AI usage limit reached|1767268800")
        self.assertEqual(found, {"kind": "usage", "resets_at": "2026-01-01T12:00:00+00:00", "resets_hint": None})

    def test_usage_limit_forms(self):
        for message in ("You've hit your limit", "Usage limit reached for today", "5-hour limit reached",
                        "5h limit reached", "Weekly limit reached"):
            with self.subTest(message=message):
                self.assertEqual(limits.classify(message)["kind"], "usage")

    def test_iso_reset_time_is_normalised_to_utc(self):
        found = limits.classify("Weekly limit reached, resets 2026-01-02T09:30:00+02:00")
        self.assertEqual((found["resets_at"], found["resets_hint"]), ("2026-01-02T07:30:00+00:00", None))

    def test_budget_limits(self):
        for message in ("Spend limit reached", "Budget exceeded for this workspace",
                        "Your credit balance is too low to access the API", "insufficient_quota", "Quota exceeded"):
            with self.subTest(message=message):
                self.assertEqual(limits.classify(message)["kind"], "budget")

    def test_rate_limits(self):
        for message in ("rate_limit_error: Number of requests exceeded", "Rate limit hit, retry later",
                        "HTTP 429: Too Many Requests", "overloaded_error", "API Error: 529",
                        "API Error: 529 overloaded_error"):
            with self.subTest(message=message):
                self.assertEqual(limits.classify(message)["kind"], "rate")

    def test_budget_wins_over_rate(self):
        self.assertEqual(limits.classify("429 insufficient_quota: too many requests")["kind"], "budget")

    def test_ordinary_errors_are_not_limits(self):
        for message in ("Agent crashed: file not found", "exit code 4290", "process exited with 4290 errors", "", None,
                        "tests/foo.py:529 AssertionError", "SyntaxError: invalid syntax, line 529",
                        "File x.py:529: in test_it"):
            with self.subTest(message=message):
                self.assertIsNone(limits.classify(message))

    def test_an_unrelated_timestamp_is_not_the_reset_time(self):
        found = limits.classify("API Error at 2026-11-27T21:00:00Z: rate limit exceeded, resets in 5 minutes")
        self.assertEqual((found["resets_at"], found["resets_hint"]), (None, "resets in 5 minutes"))

    def test_a_reset_cue_before_the_timestamp_parses(self):
        found = limits.classify("rate limit exceeded, resets at 2026-11-27T21:00:00Z")
        self.assertEqual(found["resets_at"], "2026-11-27T21:00:00+00:00")

    def test_a_local_reset_time_is_kept_as_a_hint(self):
        found = limits.classify("You've hit your limit · resets 3pm (Europe/London)")
        self.assertEqual((found["kind"], found["resets_at"]), ("usage", None))
        self.assertEqual(found["resets_hint"], "resets 3pm (Europe/London)")

    def test_no_reset_information_leaves_both_empty(self):
        found = limits.classify("rate_limit_error")
        self.assertEqual((found["resets_at"], found["resets_hint"]), (None, None))


class Isolated(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_run(self, status="running") -> dict:
        run = state.new_run("github-issues", f"#{next(_ids)}", "/w/r", "Limits")  # run ids are per second
        run.update(status=status, stage="build")
        state.save(run)
        return run


class RecordLimitTests(Isolated):
    def test_records_the_limit_and_marks_the_run_limited(self):
        run = self.make_run()
        limit = state.record_limit(run["run_id"], "build", "builder", "Claude AI usage limit reached|1767268800")
        saved = state.load(run["run_id"])
        self.assertEqual(saved["status"], state.LIMITED)
        self.assertEqual(saved["limit"], limit)
        self.assertEqual((limit["kind"], limit["stage"], limit["role"], limit["resets_at"]),
                         ("usage", "build", "builder", "2026-01-01T12:00:00+00:00"))
        self.assertIn("at", limit)

    def test_long_messages_are_truncated(self):
        run = self.make_run()
        limit = state.record_limit(run["run_id"], "build", "builder", "rate limit " + "x" * 1000)
        self.assertEqual(len(limit["message"]), state.LIMIT_MESSAGE_CHARS)

    def test_a_non_limit_leaves_state_unchanged(self):
        run = self.make_run()
        before = state.load(run["run_id"])
        self.assertIsNone(state.record_limit(run["run_id"], "build", "builder", "file not found"))
        self.assertEqual(state.load(run["run_id"]), before)

    def test_only_a_running_run_can_be_limited(self):
        for status in ("paused", "failed", state.IN_REVIEW, state.LIMITED, "done"):
            run = self.make_run(status)
            with self.subTest(status=status), self.assertRaises(ValueError):
                state.record_limit(run["run_id"], "build", "builder", "rate limit")
            self.assertNotIn("limit", state.load(run["run_id"]))


class LimitCliTests(Isolated):
    def call(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.state_main(["limit", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_a_limit_exits_0_and_prints_it(self):
        run = self.make_run()
        code, out, _ = self.call(run["run_id"], "build", "--role", "builder", "--message", "overloaded_error")
        self.assertEqual((code, json.loads(out)["kind"]), (0, "rate"))
        self.assertEqual(state.load(run["run_id"])["status"], state.LIMITED)

    def test_a_message_file_records_the_limit_with_its_text_untouched(self):
        run = self.make_run()
        message = "overloaded_error: It's `quoted` $(not run) \"twice\""
        message_file = Path(os.environ["FACTORY_HOME"]) / "limit-message.txt"
        message_file.write_text(message, encoding="utf-8")
        code, out, _ = self.call(run["run_id"], "build", "--role", "builder", "--message-file", str(message_file))
        self.assertEqual((code, json.loads(out)["kind"], json.loads(out)["message"]), (0, "rate", message))
        self.assertEqual(state.load(run["run_id"])["status"], state.LIMITED)

    def test_a_non_limit_exits_2_and_touches_nothing(self):
        run = self.make_run()
        before = state.load(run["run_id"])
        code, out, err = self.call(run["run_id"], "build", "--role", "builder", "--message", "file not found")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("not a usage, budget or rate limit", err)
        self.assertEqual(state.load(run["run_id"]), before)

    def test_a_run_that_is_not_running_exits_1(self):
        run = self.make_run("paused")
        code, _, err = self.call(run["run_id"], "build", "--message", "rate limit")
        self.assertEqual(code, 1)
        self.assertIn("not running", err)


if __name__ == "__main__":
    unittest.main()
