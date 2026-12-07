import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, events, insights, state

T0 = "2026-01-01T10:00:00+00:00"
_ids = iter(range(1, 10_000))


def ts(minutes: int, seconds: int = 0) -> str:
    return f"2026-01-01T{10 + minutes // 60:02d}:{minutes % 60:02d}:{seconds:02d}+00:00"


def ev(minutes, stage, kind, **data):
    return {"ts": ts(minutes), "stage": stage, "kind": kind, "data": data}


def limited(minutes, stage, limit_kind=None, **data):
    event = ev(minutes, stage, "limited", **data)
    if limit_kind:
        event["data"]["kind"] = limit_kind
    return event


def usage(role="builder", model="opus", tokens=1000, tool_uses=4, duration_ms=60_000, **extra):
    return ev(0, "build", "usage", role=role, agent=f"foundry-{role}", model=model, model_source="agent",
              tokens=tokens, tool_uses=tool_uses, duration_ms=duration_ms, **extra)


UNMEASURED = ev(0, "verify", "usage", role="qa", agent="qa-review")


class StageDurationTests(unittest.TestCase):
    def test_started_pairs_with_finished_and_repeats_add_up(self):
        log = [ev(0, "plan", "started"), ev(2, "plan", "finished"),
               ev(3, "build", "started"), ev(8, "build", "failed", error="x"),
               ev(10, "build", "started"), ev(11, "build", "finished")]
        self.assertEqual(insights.stage_durations(log), {"plan": 120, "build": 360})

    def test_pause_ends_a_span_and_approval_starts_the_next(self):
        log = [ev(0, "plan", "started"), ev(1, "plan", "gate", decision="pause"),
               ev(30, "plan", "approved", via="ui"), ev(32, "plan", "finished")]
        self.assertEqual(insights.stage_durations(log), {"plan": 180})

    def test_open_stages_are_not_counted(self):
        self.assertEqual(insights.stage_durations([ev(0, "verify", "started"), ev(9, "verify", "ci-failed")]), {})

    def test_usage_events_neither_open_nor_close_a_span(self):
        log = [ev(0, "build", "started"), usage(), ev(5, "build", "finished")]
        self.assertEqual(insights.stage_durations(log), {"build": 300})


    def test_a_limit_ends_the_span_at_its_since_and_resumed_starts_the_next(self):
        log = [ev(0, "build", "started"), limited(40, "build", "usage", since=ts(5)),
               ev(60, "build", "resumed"), ev(63, "build", "finished")]
        self.assertEqual(insights.stage_durations(log), {"build": 480})

    def test_an_interruption_ends_the_span_at_its_since(self):
        log = [ev(0, "plan", "started"), ev(30, "plan", "interrupted", since=ts(2)),
               ev(30, "plan", "resumed"), ev(31, "plan", "finished")]
        self.assertEqual(insights.stage_durations(log), {"plan": 180})


class LimitTests(unittest.TestCase):
    def test_limited_seconds_count_from_each_limit_to_its_resume(self):
        log = [limited(0, "build", "usage"), ev(30, "build", "resumed"),
               limited(40, "verify", "rate", since=ts(35)), ev(45, "verify", "resumed")]
        self.assertEqual(insights.limited_seconds(log), 40 * 60)

    def test_an_unresumed_limit_adds_nothing(self):
        self.assertEqual(insights.limited_seconds([limited(0, "build", "usage")]), 0)

    def test_limit_hits_by_kind(self):
        log = [limited(0, "build", "usage"), limited(1, "build", "usage"),
               limited(2, "build", "rate"), limited(3, "build", "<odd>"),
               limited(4, "build")]
        self.assertEqual(insights.limit_hits(log), {"usage": 2, "rate": 1, "unknown": 2})


class GateWaitTests(unittest.TestCase):
    def test_counts_from_each_pause_to_its_decision(self):
        log = [ev(0, "plan", "gate", decision="pause"), ev(10, "plan", "approved"),
               ev(11, "plan", "gate", decision="proceed"),
               ev(20, "ship", "gate", decision="pause"), ev(25, "ship", "rejected")]
        self.assertEqual(insights.gate_wait_seconds(log), 15 * 60)

    def test_an_undecided_pause_adds_nothing(self):
        self.assertEqual(insights.gate_wait_seconds([ev(0, "plan", "gate", decision="pause")]), 0)


class UsageTests(unittest.TestCase):
    def test_totals_by_model_and_role(self):
        totals = insights.usage_totals([usage(), usage("fixer", "sonnet", 500, 2, 30_500), usage(tokens=250)], {})
        self.assertEqual((totals["agents"], totals["tokens"], totals["tool_uses"], totals["duration_seconds"]),
                         (3, 1750, 10, 150))
        self.assertEqual(totals["by_model"]["opus"]["tokens"], 1250)
        self.assertEqual(totals["by_role"]["fixer"], {"agents": 1, "tokens": 500, "tool_uses": 2,
                                                      "duration_seconds": 30})

    def test_totals_by_factory_version_with_a_missing_one_unknown(self):
        totals = insights.usage_totals([usage(factory_version="abc1234"), usage(tokens=500, factory_version="abc1234"),
                                        usage()], {})
        self.assertEqual(totals["by_factory_version"]["abc1234"]["agents"], 2)
        self.assertEqual(totals["by_factory_version"]["abc1234"]["tokens"], 1500)
        self.assertEqual(totals["by_factory_version"]["unknown"]["agents"], 1)

    def test_a_legacy_skills_version_is_bucketed_as_the_factory_version(self):
        totals = insights.usage_totals([usage(skills_version="abc1234")], {})
        self.assertEqual(totals["by_factory_version"]["abc1234"]["agents"], 1)

    def test_factory_version_wins_over_the_legacy_skills_version(self):
        totals = insights.usage_totals([usage(factory_version="new", skills_version="old")], {})
        self.assertEqual(list(totals["by_factory_version"]), ["new"])

    def test_a_non_string_skills_version_is_unknown(self):
        totals = insights.usage_totals([usage(skills_version=["a"]), usage(skills_version=7)], {})
        self.assertEqual(totals["by_factory_version"]["unknown"]["agents"], 2)

    def test_unpriced_without_prices_or_reported_cost(self):
        totals = insights.usage_totals([usage()], {})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"]), (None, "unpriced"))

    def test_no_usage_is_unpriced_not_free(self):
        self.assertEqual(insights.usage_totals([], {"opus": {"usd_per_mtok": 1}})["cost_usd"], None)

    def test_reported_cost_is_used_as_is(self):
        totals = insights.usage_totals([usage(cost_usd=0.5), usage(cost_usd=0.25)], {})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"]), (0.75, "reported"))

    def test_prices_give_an_estimate(self):
        totals = insights.usage_totals([usage(tokens=2_000_000), usage(cost_usd=1.0)], {"opus": {"usd_per_mtok": 3}})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"]), (7.0, "estimated"))

    def test_one_unpriced_agent_makes_the_total_unpriced(self):
        totals = insights.usage_totals([usage(), usage(model="haiku")], {"opus": {"usd_per_mtok": 3}})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"]), (None, "unpriced"))

    def test_an_unmeasured_event_is_left_out_of_the_cost(self):
        totals = insights.usage_totals([usage(tokens=2_000_000), UNMEASURED], {"opus": {"usd_per_mtok": 3}})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"], totals["unmeasured"], totals["agents"]),
                         (6.0, "estimated", 1, 2))
        self.assertEqual((totals["by_role"]["qa"]["agents"], totals["by_model"]["unknown"]["agents"]), (1, 1))

    def test_tokens_without_a_model_price_are_unpriced_not_unmeasured(self):
        totals = insights.usage_totals([usage()], {})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"], totals["unmeasured"]), (None, "unpriced", 0))

    def test_a_reported_cost_without_tokens_is_measured(self):
        totals = insights.usage_totals([ev(0, "build", "usage", role="qa", cost_usd=0.5)], {})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"], totals["unmeasured"]), (0.5, "reported", 0))

    def test_all_unmeasured_is_unpriced_not_free(self):
        totals = insights.usage_totals([UNMEASURED, UNMEASURED], {})
        self.assertEqual((totals["cost_usd"], totals["cost_basis"], totals["unmeasured"]), (None, "unpriced", 2))

    def test_malformed_numbers_count_as_zero_and_never_price(self):
        bad = usage(tokens="lots", tool_uses=True, duration_ms=-5)
        totals = insights.usage_totals([bad], {"opus": {"usd_per_mtok": "cheap"}})
        self.assertEqual((totals["tokens"], totals["tool_uses"], totals["duration_seconds"]), (0, 0, 0))
        self.assertEqual(totals["cost_basis"], "unpriced")


def full_run(**extra) -> dict:
    run = {"run_id": "r1", "repo": "/w/widget", "status": "done", "stage": "done", "created_at": T0,
           "updated_at": ts(90), "pr": {"url": "https://github.com/o/r/pull/1", "state": "merged"},
           "risk": {"plan": {"level": "low"}, "ship": {"level": "medium"}},
           "gates": [{"stage": "plan", "decision": "pause", "level": "medium", "why": "secret <b>text</b>"},
                     {"stage": "plan", "decision": "approved"}],
           "ci": {"loops": 2}, "review": {"findings": [{"summary": "x"}]}, "feedback": {"rounds": 1}}
    run.update(extra)
    return run


FULL_LOG = [ev(0, "plan", "started"), ev(2, "plan", "gate", decision="pause"), ev(12, "plan", "approved"),
            ev(13, "plan", "finished"), usage(), ev(14, "build", "started"), ev(20, "build", "finished"),
            ev(60, "ship", "pr-merged")]


class RunMetricsTests(unittest.TestCase):
    def test_full_run(self):
        m = insights.run_metrics(full_run(), FULL_LOG, {})
        self.assertEqual(m["version"], insights.VERSION)
        self.assertEqual((m["repo"], m["outcome"], m["outside_factory"]), ("widget", "merged", False))
        self.assertEqual((m["finished_at"], m["lead_time_seconds"]), (ts(60), 3600))
        self.assertEqual(m["stage_seconds"], {"plan": 180, "build": 360})
        self.assertEqual((m["gate_wait_seconds"], m["pauses"], m["pause_reasons"]), (600, 1, {"plan/medium": 1}))
        self.assertEqual((m["plan_level"], m["ship_level"], m["escalated"]), ("low", "medium", True))
        self.assertEqual((m["ci_loops"], m["findings"], m["feedback_rounds"]), (2, 1, 1))
        self.assertEqual(m["usage"]["tokens"], 1000)
        self.assertNotIn("secret", json.dumps(m))  # counts only: no gate or ticket text

    def test_bare_old_run_does_not_break(self):
        m = insights.run_metrics({"run_id": "old", "status": "running"}, [], {})
        self.assertEqual((m["outcome"], m["lead_time_seconds"], m["plan_level"], m["escalated"]),
                         ("running", None, None, False))
        self.assertEqual((m["stage_seconds"], m["pauses"], m["ci_loops"], m["findings"]), ({}, 0, 0, 0))
        self.assertEqual((m["limited_seconds"], m["limit_hits"]), (0, {}))

    def test_limits_are_in_the_run_metrics(self):
        log = [ev(0, "build", "started"), limited(5, "build", "budget"), ev(25, "build", "resumed")]
        m = insights.run_metrics(full_run(), log, {})
        self.assertEqual((m["version"], m["limited_seconds"], m["limit_hits"]), (insights.VERSION, 1200, {"budget": 1}))

    def test_outcome_and_outside_factory(self):
        cases = [({"status": "in-review", "pr": {"state": "open"}}, "in-review"),
                 ({"status": "done", "pr": {"state": "closed"}}, "closed"),
                 ({"status": "done", "pr": {"merged": True}}, "merged"),
                 ({"status": "done"}, "done"), ({"status": "failed"}, "failed")]
        for run, expected in cases:
            with self.subTest(run=run):
                self.assertEqual(insights.outcome(run), expected)
        m = insights.run_metrics(full_run(pr={"state": "merged", "outside_factory": True}), [], {})
        self.assertTrue(m["outside_factory"])

    def test_delivered_no_code_run_counts_without_pr_or_ci_metrics(self):
        run = full_run(plan={"no_code": True}, pr=None, ci={"loops": 0}, risk={"plan": {"level": "low"}},
                       review={"findings": []}, feedback=None)
        log = [ev(0, "plan", "started"), ev(1, "plan", "finished"), ev(1, "deliver", "started"),
               ev(2, "deliver", "gate", decision="pause"), ev(12, "deliver", "approved"),
               ev(13, "deliver", "finished")]
        m = insights.run_metrics(run, log, {})
        self.assertEqual((m["outcome"], m["ci_loops"], m["ship_level"], m["escalated"]), ("done", 0, None, False))
        self.assertEqual((m["stage_seconds"], m["gate_wait_seconds"]), ({"plan": 60, "deliver": 120}, 600))
        summary = insights.summarize([m])
        self.assertEqual((summary["runs"], summary["outcomes"], summary["rated"]), (1, {"done": 1}, 0))

    def test_lower_or_equal_ship_rating_is_not_an_escalation(self):
        self.assertFalse(insights.escalated("medium", "low"))
        self.assertFalse(insights.escalated("low", "low"))
        self.assertFalse(insights.escalated("low", None))


class Isolated(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_run(self, repo="/w/widget", **fields) -> dict:
        run = state.new_run("github-issues", f"#{next(_ids)}", repo, "Title")
        run.update(fields)
        state.save(run)
        return run


class SummaryTests(Isolated):
    def test_empty_is_safe(self):
        summary = insights.summarize([])
        self.assertEqual((summary["runs"], summary["median_lead_time_seconds"], summary["escalation_rate"]),
                         (0, None, None))
        self.assertEqual((summary["usage"]["cost_usd"], summary["usage"]["cost_basis"]), (None, "unpriced"))

    def test_medians_escalation_rate_and_top_reasons(self):
        a = insights.run_metrics(full_run(), FULL_LOG, {})
        b = insights.run_metrics(full_run(risk={"plan": {"level": "low"}, "ship": {"level": "low"}},
                                          created_at=ts(30)), FULL_LOG, {})
        c = insights.run_metrics({"run_id": "c", "status": "running"}, [], {})
        summary = insights.summarize([a, b, c])
        self.assertEqual(summary["runs"], 3)
        self.assertEqual(summary["outcomes"], {"merged": 2, "running": 1})
        self.assertEqual(summary["median_lead_time_seconds"], (3600 + 1800) // 2)
        self.assertEqual((summary["escalations"], summary["rated"], summary["escalation_rate"]), (1, 2, 0.5))
        self.assertEqual(summary["median_stage_seconds"], {"build": 360, "plan": 180})
        self.assertEqual(summary["top_pause_reasons"], [("plan/medium", 2)])
        self.assertEqual(summary["usage"]["tokens"], 2000)
        self.assertEqual(summary["usage"]["by_model"]["opus"]["agents"], 2)

    def test_factory_versions_merge_across_runs(self):
        log = [usage(factory_version="abc1234"), usage(tokens=500)]
        a = insights.run_metrics(full_run(), log, {})
        b = insights.run_metrics(full_run(), [usage(factory_version="abc1234")], {})
        merged = insights.summarize([a, b])["usage"]["by_factory_version"]
        self.assertEqual((merged["abc1234"]["agents"], merged["abc1234"]["tokens"]), (2, 2000))
        self.assertEqual(merged["unknown"]["tokens"], 500)

    def test_limits_are_totalled(self):
        log = [limited(0, "build", "usage"), ev(10, "build", "resumed")]
        a = insights.run_metrics(full_run(), log, {})
        b = insights.run_metrics(full_run(), log + [limited(11, "verify", "rate")], {})
        old = insights.run_metrics({"run_id": "old"}, [], {})
        del old["limited_seconds"], old["limit_hits"]  # a version-1 snapshot has neither
        summary = insights.summarize([a, b, old])
        self.assertEqual((summary["limited_seconds"], summary["limit_hits"]), (1200, {"usage": 2, "rate": 1}))
        empty = insights.summarize([])
        self.assertEqual((empty["limited_seconds"], empty["limit_hits"]), (0, {}))

    def test_runs_without_usage_do_not_make_the_cost_unpriced(self):
        priced = insights.run_metrics(full_run(), [usage(cost_usd=0.5)], {})
        bare = insights.run_metrics({"run_id": "old"}, [], {})
        self.assertEqual(insights.summarize([priced, bare])["usage"]["cost_usd"], 0.5)

    def test_unmeasured_is_added_up_and_left_out_of_the_cost(self):
        mixed = insights.run_metrics(full_run(), [usage(cost_usd=0.5), UNMEASURED], {})
        blind = insights.run_metrics(full_run(), [UNMEASURED, UNMEASURED], {})
        total = insights.summarize([mixed, blind])["usage"]
        self.assertEqual((total["cost_usd"], total["cost_basis"], total["unmeasured"], total["agents"]),
                         (0.5, "reported", 3, 4))
        alone = insights.summarize([blind])["usage"]
        self.assertEqual((alone["cost_usd"], alone["cost_basis"], alone["unmeasured"]), (None, "unpriced", 2))

    def test_a_run_with_unpriced_events_still_makes_the_summary_unpriced(self):
        priced = insights.run_metrics(full_run(), [usage(cost_usd=0.5)], {})
        unpriced = insights.run_metrics(full_run(), [usage(), UNMEASURED], {})
        total = insights.summarize([priced, unpriced])["usage"]
        self.assertEqual((total["cost_usd"], total["cost_basis"], total["unmeasured"]), (None, "unpriced", 1))

    def test_collect_drops_dry_runs_and_filters_by_repo(self):
        kept = self.make_run()
        self.make_run(dry_run=True)
        self.make_run(repo="/w/other")
        self.assertEqual([m["run_id"] for m in insights.collect(repo_name="widget", prices={})], [kept["run_id"]])
        self.assertEqual(len(insights.collect(prices={})), 2)


class FreezeTests(Isolated):
    def test_writes_a_compact_versioned_snapshot_for_done_runs(self):
        run = self.make_run(status="done", stage="done", pr={"state": "merged"},
                            plan={"summary": "<secret plan>"}, source={"title": "secret title"})
        events.emit(run["run_id"], "usage", "build", {"role": "builder", "model": "opus", "tokens": 10})
        snapshot = insights.freeze(run["run_id"], prices={})
        saved = state.load(run["run_id"])["metrics"]
        self.assertEqual(saved, snapshot)
        self.assertEqual((saved["version"], saved["outcome"], saved["usage"]["tokens"]), (insights.VERSION, "merged", 10))
        self.assertIn("frozen_at", saved)
        self.assertNotIn("secret", json.dumps(saved))

    def test_refuses_runs_that_are_not_done_or_are_dry(self):
        for fields in ({"status": "in-review"}, {"status": "done", "dry_run": True}):
            run = self.make_run(**fields)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                insights.freeze(run["run_id"], prices={})
            self.assertNotIn("metrics", state.load(run["run_id"]))

    def test_metrics_for_prefers_the_snapshot(self):
        run = self.make_run(status="done", stage="done")
        insights.freeze(run["run_id"], prices={})
        events.emit(run["run_id"], "usage", "build", {"tokens": 999})
        frozen = state.load(run["run_id"])
        self.assertEqual(insights.metrics_for(frozen, {})["usage"]["tokens"], 0)
        frozen["metrics"]["version"] = insights.VERSION - 1
        self.assertEqual(insights.metrics_for(frozen, {})["usage"]["tokens"], 999)

    def test_a_version_5_snapshot_is_recomputed_with_factory_versions(self):
        run = self.make_run(status="done", stage="done", metrics={"version": 5, "usage": {"tokens": 5, "by_skills_version": {}}})
        events.emit(run["run_id"], "usage", "build", {"tokens": 7, "factory_version": "abc1234"})
        m = insights.metrics_for(state.load(run["run_id"]), {})
        self.assertEqual(m["usage"]["by_factory_version"]["abc1234"]["tokens"], 7)

    def test_a_version_1_snapshot_is_recomputed_with_limits(self):
        run = self.make_run(status="done", stage="done", metrics={"version": 1, "usage": {"tokens": 5}})
        events.emit(run["run_id"], "limited", "build", {"kind": "usage"})
        m = insights.metrics_for(state.load(run["run_id"]), {})
        self.assertEqual((m["version"], m["limit_hits"]), (insights.VERSION, {"usage": 1}))


    def test_a_version_3_snapshot_is_recomputed_without_rewriting_the_file(self):
        stale = {"version": 3, "usage": {"agents": 1, "cost_usd": None, "cost_basis": "unpriced"}}
        run = self.make_run(status="done", stage="done", metrics=stale)
        events.emit(run["run_id"], "usage", "verify", {"role": "qa"})
        files = [p for p in Path(os.environ["FACTORY_HOME"]).rglob("state.json")]
        before = [p.read_bytes() for p in files]
        m = insights.metrics_for(state.load(run["run_id"]), {})
        self.assertEqual((m["version"], m["usage"]["unmeasured"]), (insights.VERSION, 1))
        self.assertEqual((len(files), [p.read_bytes() for p in files]), (1, before))


class CliTests(Isolated):
    def call(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(insights, "load_prices", return_value={}):
            code = cli.insights_main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_summary_over_all_runs_without_dry_runs(self):
        self.make_run()
        self.make_run(dry_run=True)
        code, out, _ = self.call()
        payload = json.loads(out)
        self.assertEqual((code, payload["summary"]["runs"], len(payload["runs"])), (0, 1, 1))

    def test_repo_name_filters(self):
        self.make_run()
        code, out, _ = self.call("--repo-name", "other")
        self.assertEqual((code, json.loads(out)["summary"]["runs"]), (0, 0))

    def test_one_run(self):
        run = self.make_run()
        code, out, _ = self.call(run["run_id"])
        self.assertEqual((code, json.loads(out)["run_id"]), (0, run["run_id"]))

    def test_freeze_writes_the_snapshot(self):
        run = self.make_run(status="done", stage="done")
        code, out, _ = self.call(run["run_id"], "--freeze")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), state.load(run["run_id"])["metrics"])

    def test_unknown_dry_and_not_done_runs_exit_1(self):
        dry = self.make_run(dry_run=True, status="done")
        running = self.make_run()
        for argv in (["nope-1"], [dry["run_id"]], [running["run_id"], "--freeze"]):
            with self.subTest(argv=argv):
                code, out, err = self.call(*argv)
                self.assertEqual((code, out), (1, ""))
                self.assertIn("factory-insights:", err)

    def test_freeze_needs_a_run_id(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            cli.insights_main(["--freeze"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
