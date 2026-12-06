import contextlib
import io
import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, insights, state

_items = itertools.count(1)


class AbandonTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, status="paused", stage="verify", pr=True) -> str:
        run = state.new_run("github", f"#{next(_items)}", "/repo", "Thing")
        run.update(status=status, stage=stage)
        if pr:
            run["pr"] = {"number": 12, "url": "https://example/pr/12", "state": "open"}
        state.save(run)
        return run["run_id"]

    def cli(self, *argv) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.state_main(list(argv))
        return code, out.getvalue()

    def test_abandon_records_reason_and_pr_and_sets_status(self):
        run_id = self.make()
        entry = state.abandon(run_id, "superseded", "  done in #9  ")
        run = state.load(run_id)
        self.assertEqual(run["status"], state.ABANDONED)
        self.assertEqual(entry["note"], "done in #9")
        self.assertEqual(entry["status_before"], "paused")
        self.assertEqual(entry["pr"], {"number": 12, "url": "https://example/pr/12"})
        self.assertEqual(run["abandons"], [entry])

    def test_unknown_kind_and_finished_runs_are_refused(self):
        run_id = self.make()
        with self.assertRaises(ValueError):
            state.abandon(run_id, "bored")
        for status in ("done", state.ABANDONED):
            with self.assertRaises(ValueError):
                state.abandon(self.make(status=status), "other")

    def test_running_run_needs_force(self):
        run_id = self.make(status="running")
        with self.assertRaises(ValueError):
            state.abandon(run_id, "stuck")
        state.abandon(run_id, "stuck", force=True)
        self.assertEqual(state.load(run_id)["status"], state.ABANDONED)

    def test_restart_clears_the_pr_so_the_next_one_is_new(self):
        run_id = self.make(stage="done", status="in-review")
        state.abandon(run_id, "wrong-approach")
        result = state.restart_abandoned(run_id)
        run = state.load(run_id)
        self.assertEqual(result["stage"], "verify")
        self.assertEqual((run["status"], run["pr"]), ("running", None))
        self.assertEqual(run["previous_prs"][0]["number"], 12)
        self.assertNotIn("abandoned", run)
        self.assertEqual(len(run["abandons"]), 1)

    def test_restart_before_verify_keeps_the_stage(self):
        run_id = self.make(stage="build", pr=False)
        state.abandon(run_id, "other")
        self.assertEqual(state.restart_abandoned(run_id)["stage"], "build")
        self.assertNotIn("previous_prs", state.load(run_id))

    def test_restart_clears_qa_and_reviewed_head_but_keeps_findings(self):
        run_id = self.make()
        run = state.load(run_id)
        findings = [{"summary": "x", "outcome": "open"}]
        run["review"] = {"findings": findings, "reviewed_head": "abc"}
        run["qa"] = {"criteria": [{"criterion": "c"}], "concerns": ["old"]}
        state.save(run)
        state.abandon(run_id, "stuck")
        state.restart_abandoned(run_id)
        run = state.load(run_id)
        self.assertEqual(run["qa"], {"criteria": [], "concerns": []})
        self.assertEqual(run["review"], {"findings": findings})

    def test_restart_clears_reviewed_head_when_there_is_no_qa(self):
        run_id = self.make()
        run = state.load(run_id)
        run.pop("qa", None)
        run["review"] = {"findings": [], "reviewed_head": "abc"}
        state.save(run)
        state.abandon(run_id, "stuck")
        state.restart_abandoned(run_id)
        run = state.load(run_id)
        self.assertNotIn("qa", run)
        self.assertEqual(run["review"], {"findings": []})

    def test_restart_clears_qa_when_there_is_no_review(self):
        run_id = self.make()
        run = state.load(run_id)
        run.pop("review", None)
        run["qa"] = {"criteria": [{"criterion": "c"}], "concerns": ["old"]}
        state.save(run)
        state.abandon(run_id, "stuck")
        state.restart_abandoned(run_id)
        run = state.load(run_id)
        self.assertEqual(run["qa"], {"criteria": [], "concerns": []})
        self.assertNotIn("review", run)

    def test_restart_drops_only_qa_skipped_unverified_items(self):
        run_id = self.make()
        run = state.load(run_id)
        run["unverified"] = ["QA skipped: no browser", "CI never started", "QA skipped: again"]
        state.save(run)
        state.abandon(run_id, "stuck")
        state.restart_abandoned(run_id)
        self.assertEqual(state.load(run_id)["unverified"], ["CI never started"])

    def test_restart_without_qa_or_review_adds_neither(self):
        run_id = self.make()
        run = state.load(run_id)
        run.pop("review", None)
        state.save(run)
        state.abandon(run_id, "stuck")
        state.restart_abandoned(run_id)
        run = state.load(run_id)
        self.assertNotIn("qa", run)
        self.assertNotIn("review", run)

    def test_restart_only_abandoned_runs(self):
        with self.assertRaises(ValueError):
            state.restart_abandoned(self.make())

    def test_a_closed_pr_does_not_turn_an_abandoned_run_done(self):
        run_id = self.make()
        state.abandon(run_id, "not-needed")
        self.assertFalse(state.finish_review(run_id, "closed"))
        self.assertEqual(state.load(run_id)["status"], state.ABANDONED)

    def test_cli_abandon_reads_note_file_and_emits_events(self):
        run_id = self.make()
        note = Path(self.home) / "note.txt"
        note.write_text("it's `wrong` $(x)", encoding="utf-8")
        code, out = self.cli("abandon", run_id, "--kind", "wrong-approach", "--note-file", str(note))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["note"], "it's `wrong` $(x)")
        code, out = self.cli("restart", run_id)
        self.assertEqual((code, json.loads(out)["stage"]), (0, "verify"))
        kinds = [e["kind"] for e in state.read_events(run_id)]
        self.assertEqual(kinds[-2:], ["abandoned", "restarted"])
        self.assertEqual(self.cli("restart", run_id)[0], 1)

    def test_insights_count_abandon_reasons_across_restarts_without_notes(self):
        first, second = self.make(), self.make()
        state.abandon(first, "stuck", "secret detail")
        state.restart_abandoned(first)
        state.save({**state.load(first), "status": "paused"})
        state.abandon(first, "superseded")
        state.abandon(second, "stuck")
        metrics = insights.collect(prices={})
        summary = insights.summarize(metrics)
        self.assertEqual(summary["abandon_reasons"], {"stuck": 2, "superseded": 1})
        self.assertEqual(summary["outcomes"], {"abandoned": 2})
        self.assertNotIn("secret detail", json.dumps(metrics))
        self.assertEqual(insights.freeze(second, prices={})["abandons"], ["stuck"])


if __name__ == "__main__":
    unittest.main()
