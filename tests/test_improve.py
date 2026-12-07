import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, config, events, improve, insights, state

_ids = iter(range(1, 10_000))
MEDIUM_PAUSE = {"stage": "plan", "decision": "pause", "level": "medium", "why": "secret gate text"}


def approved(stage="plan"):
    return {"stage": stage, "decision": "approved", "approved_by": "user", "note": "secret note"}


def rejected(stage="plan"):
    return {"stage": stage, "decision": "rejected", "approved_by": "user"}


class Isolated(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(tempfile.mkdtemp())

    def make_run(self, repo="/w/widget", events_=(), **fields) -> dict:
        run = state.new_run("github-issues", f"#{next(_ids)}", repo, "secret title")
        run.update({"plan": {"summary": "secret plan"}, **fields})
        state.save(run)
        for stage, kind, data in events_:
            events.emit(run["run_id"], kind, stage, data)
        return run

    def make_runs(self, n, **fields) -> list[dict]:
        return [self.make_run(**fields) for _ in range(n)]

    def report(self, repo="widget", prices=None) -> dict:
        return improve.suggest(prices=prices or {}, root=self.root)["repos"][repo]

    def rules(self, repo="widget", prices=None) -> list[str]:
        return [s["rule"] for s in self.report(repo, prices)["suggestions"]]

    def suggestion(self, rule, repo="widget", prices=None) -> dict:
        return next(s for s in self.report(repo, prices)["suggestions"] if s["rule"] == rule)


class DataTests(Isolated):
    def test_no_runs_is_an_empty_report(self):
        self.assertEqual(improve.suggest(prices={}, root=self.root), {"repos": {}})

    def test_below_min_runs_is_insufficient_data(self):
        self.make_runs(improve.MIN_RUNS - 1, gates=[MEDIUM_PAUSE, approved()] * 3)
        self.assertEqual(self.report(), {"runs": improve.MIN_RUNS - 1, "insufficient_data": True, "suggestions": []})

    def test_quiet_runs_give_no_suggestions(self):
        self.make_runs(improve.MIN_RUNS)
        self.assertEqual(self.report(), {"runs": improve.MIN_RUNS, "insufficient_data": False, "suggestions": []})

    def test_dry_runs_are_left_out(self):
        self.make_runs(2)
        self.make_runs(5, dry_run=True, ci={"loops": 9})
        self.assertTrue(self.report()["insufficient_data"])
        self.assertEqual(self.report()["runs"], 2)

    def test_repo_name_filter(self):
        self.make_runs(3, ci={"loops": 3})
        self.make_runs(3, repo="/w/other")
        filtered = improve.suggest(repo_name="other", prices={}, root=self.root)
        self.assertEqual(list(filtered["repos"]), ["other"])
        self.assertEqual(list(improve.suggest(prices={}, root=self.root)["repos"]), ["other", "widget"])

    def test_output_has_no_ticket_gate_or_plan_text(self):
        self.make_runs(3, gates=[MEDIUM_PAUSE, approved()], ci={"loops": 3, "runs": [{"summary": "secret log"}]},
                       review={"findings": [{"severity": "important", "outcome": "fixed", "summary": "secret"}]})
        self.assertNotIn("secret", json.dumps(improve.suggest(prices={}, root=self.root)))


class PlanPauseTests(Isolated):
    def test_fires_when_all_medium_pauses_are_approved(self):
        self.make_runs(3, gates=[MEDIUM_PAUSE, approved()])
        s = self.suggestion("plan-pauses-approved")
        self.assertEqual(s["target"]["key"], "approval.plan_pause_from")
        self.assertEqual(s["target"]["value"], "high")
        self.assertEqual(s["target"]["file"], "repos/widget.toml")
        self.assertEqual((s["evidence"]["approved"], len(s["evidence"]["run_ids"])), (3, 3))

    def test_not_below_threshold(self):
        self.make_runs(2, gates=[MEDIUM_PAUSE, approved()])
        self.make_run()
        self.assertNotIn("plan-pauses-approved", self.rules())

    def test_a_rejection_blocks_it(self):
        self.make_runs(3, gates=[MEDIUM_PAUSE, approved()])
        self.make_run(gates=[MEDIUM_PAUSE, rejected()])
        self.assertNotIn("plan-pauses-approved", self.rules())

    def test_an_open_questions_pause_keeps_the_risk_level(self):
        proceed = {**MEDIUM_PAUSE, "decision": "proceed"}
        questions = {**MEDIUM_PAUSE, "why": "open questions", "open_questions": ["Which order?"]}
        self.make_runs(3, gates=[proceed, questions, approved()])
        self.assertEqual(self.suggestion("plan-pauses-approved")["evidence"]["approved"], 3)

    def test_high_and_ship_pauses_do_not_count(self):
        high = {**MEDIUM_PAUSE, "level": "high"}
        ship = {**MEDIUM_PAUSE, "stage": "ship"}
        self.make_runs(3, gates=[high, approved(), ship, approved("ship")])
        self.assertNotIn("plan-pauses-approved", self.rules())


class EscalationTests(Isolated):
    ESCALATED = {"plan": {"level": "low"}, "ship": {"level": "medium"}}
    FLAT = {"plan": {"level": "low"}, "ship": {"level": "low"}}

    def test_fires_at_the_rate(self):
        self.make_runs(2, risk=self.ESCALATED)
        self.make_runs(3, risk=self.FLAT)
        s = self.suggestion("escalations")
        self.assertEqual((s["target"]["file"], s["target"]["roles"]), ("prompts/widget/planning.md", ["planner"]))
        self.assertEqual((s["evidence"]["escalated"], s["evidence"]["rated"]), (2, 5))

    def test_not_below_the_rate(self):
        self.make_run(risk=self.ESCALATED)
        self.make_runs(2, risk=self.FLAT)
        self.assertNotIn("escalations", self.rules())


class CiLoopTests(Isolated):
    def test_fires_at_median_two(self):
        self.make_runs(2, ci={"loops": 2})
        self.make_run(ci={"loops": 0})
        s = self.suggestion("ci-loops")
        self.assertEqual((s["target"]["file"], s["target"]["roles"]),
                         ("prompts/widget/ci-failures.md", ["builder", "fixer"]))
        self.assertEqual(s["evidence"]["median_ci_loops"], 2)

    def test_not_below_median(self):
        self.make_run(ci={"loops": 2})
        self.make_runs(2, ci={"loops": 1})
        self.assertNotIn("ci-loops", self.rules())

    def test_a_verify_pause_fires_it(self):
        self.make_runs(2)
        self.make_run(gates=[{"stage": "verify", "decision": "pause", "level": "low"}])
        self.assertEqual(self.suggestion("ci-loops")["evidence"]["verify_pauses"], 1)

    BILLING = {"stage": "verify", "decision": "pause", "level": "medium", "reasons": ["ci/billing"]}
    OLD_BILLING = {"stage": "verify", "decision": "pause", "level": "medium",
                   "reasons": ["All checks failed in 2s: recent account payments have failed"]}

    def test_billing_pauses_are_left_out(self):
        self.make_runs(2, gates=[self.BILLING])
        self.make_run(gates=[self.OLD_BILLING])
        self.assertNotIn("ci-loops", self.rules())

    def test_a_billing_run_that_also_looped_still_counts(self):
        self.make_runs(2)
        self.make_run(gates=[self.BILLING], ci={"loops": 1})
        self.assertEqual(self.suggestion("ci-loops")["evidence"]["verify_pauses"], 1)

    def test_real_pauses_still_count_beside_billing_ones(self):
        self.make_runs(2, gates=[self.BILLING])
        real = self.make_run(gates=[{"stage": "verify", "decision": "pause", "level": "low"}])
        s = self.suggestion("ci-loops")
        self.assertEqual((s["evidence"]["verify_pauses"], s["evidence"]["run_ids"]), (1, [real["run_id"]]))


class GuardFixTests(Isolated):
    FIXER = ("build", "usage", {"role": "fixer", "tokens": 1})

    def test_fires_at_two_fixer_runs_with_a_new_topic_file(self):
        self.make_runs(2, events_=[self.FIXER])
        self.make_run()
        s = self.suggestion("guard-fixes")
        self.assertEqual((s["target"]["file"], s["target"]["roles"]), ("prompts/widget/guards.md", ["builder"]))

    def test_not_at_one_fixer_run_or_a_verify_fixer(self):
        self.make_run(events_=[self.FIXER])
        self.make_runs(2, events_=[("verify", "usage", {"role": "fixer"})])
        self.assertNotIn("guard-fixes", self.rules())

    def test_violations_fire_it_and_reuse_a_listed_guard_topic(self):
        helpers.write(self.root, "repos/widget.toml",
                      '[build]\nguards = ["csharp-7.3"]\n[roles.builder]\nprompts = ["widget/a.md", "widget/csharp-7.3.md"]\n')
        self.make_runs(2)
        self.make_run(guards={"violations": [{"line": "x"}]})
        self.assertEqual(self.suggestion("guard-fixes")["target"]["file"], "prompts/widget/csharp-7.3.md")


class ReviewTests(Isolated):
    IMPORTANT = {"severity": "important", "outcome": "fixed"}

    def test_important_fixed_findings_fire_at_min_runs(self):
        self.make_runs(3, review={"findings": [self.IMPORTANT]})
        s = self.suggestion("review-findings")
        self.assertEqual((s["target"]["file"], s["target"]["roles"]), ("prompts/widget/review-lessons.md", ["builder"]))
        self.assertEqual(s["evidence"]["important_fixed"], 3)

    def test_not_below_or_for_nits(self):
        self.make_runs(2, review={"findings": [self.IMPORTANT]})
        self.make_run(review={"findings": [{"severity": "nit", "outcome": "fixed"}]})
        self.assertNotIn("review-findings", self.rules())

    def test_skipped_share_fires_over_ten_findings(self):
        findings = [{"severity": "nit", "outcome": "skipped"}] * 2 + [{"severity": "nit", "outcome": "open"}] * 2
        self.make_runs(2, review={"findings": findings})
        self.make_run(review={"findings": findings[:2]})
        s = self.suggestion("skipped-findings")
        self.assertIn("roles.reviewer.max_findings", s["target"]["keys"])
        self.assertEqual((s["evidence"]["findings"], s["evidence"]["skipped"]), (10, 6))

    def test_skipped_share_needs_ten_findings_and_half_skipped(self):
        self.make_runs(3, review={"findings": [{"outcome": "skipped"}] * 3})
        self.assertNotIn("skipped-findings", self.rules())
        self.make_run(review={"findings": [{"outcome": "open"}] * 10})
        self.assertNotIn("skipped-findings", self.rules())


class FeedbackTests(Isolated):
    def test_fires_at_median_two(self):
        self.make_runs(2, feedback={"rounds": 2})
        self.make_run()
        s = self.suggestion("feedback-rounds")
        self.assertEqual((s["target"]["file"], s["target"]["roles"]), ("prompts/widget/review-gaps.md", ["reviewer"]))

    def test_not_below_median(self):
        self.make_run(feedback={"rounds": 3})
        self.make_runs(2, feedback={"rounds": 1})
        self.assertNotIn("feedback-rounds", self.rules())

    def test_a_human_fix_fires_it(self):
        self.make_runs(2)
        self.make_run(events_=[("verify", "human-fix", {"commit": "abc", "subject": "secret subject"})])
        s = self.suggestion("feedback-rounds")
        self.assertEqual(s["evidence"]["human_fix_runs"], 1)
        self.assertNotIn("secret", json.dumps(s))


class UsageTests(Isolated):
    def usage(self, role, tokens, model="opus"):
        return ("build", "usage", {"role": role, "model": model, "tokens": tokens})

    def test_unpriced_models_are_named_without_a_rate(self):
        self.make_runs(3, events_=[self.usage("builder", 10), self.usage("reviewer", 10, "sonnet")])
        s = self.suggestion("unpriced-cost", prices={"opus": {"usd_per_mtok": 3}})
        self.assertEqual(s["target"], {"kind": "prices", "file": "defaults.toml", "key": "insights.prices",
                                       "models": ["sonnet"]})
        self.assertNotIn("usd_per_mtok", json.dumps(s))

    def test_priced_or_no_usage_is_quiet(self):
        self.make_runs(3, events_=[self.usage("builder", 10)])
        self.assertNotIn("unpriced-cost", self.rules(prices={"opus": {"usd_per_mtok": 3}}))

    def test_an_unmeasured_only_gap_is_not_an_unpriced_cost(self):
        unmeasured = ("verify", "usage", {"role": "qa", "model": "sonnet"})
        self.make_runs(3, events_=[self.usage("builder", 10), unmeasured])
        self.assertNotIn("unpriced-cost", self.rules(prices={"opus": {"usd_per_mtok": 3}}))

    def test_unmeasured_only_runs_need_no_price(self):
        self.make_runs(3, events_=[("verify", "usage", {"role": "qa", "model": "sonnet"})])
        self.assertNotIn("unpriced-cost", self.rules())

    def test_only_runs_and_models_a_price_would_help_are_counted(self):
        unmeasured = ("verify", "usage", {"role": "qa", "model": "sonnet"})
        reported = ("build", "usage", {"role": "fixer", "model": "haiku", "cost_usd": 0.5})
        blind = self.make_run(events_=[unmeasured])
        self.make_runs(2, events_=[self.usage("builder", 10), unmeasured, reported])
        s = self.suggestion("unpriced-cost")
        self.assertEqual((s["evidence"]["models"], s["evidence"]["unpriced_runs"]), (["opus"], 2))
        self.assertNotIn(blind["run_id"], s["evidence"]["run_ids"])

    def test_token_heavy_role_at_half_the_tokens(self):
        self.make_runs(3, events_=[self.usage("builder", 50), self.usage("reviewer", 50)])
        s = self.suggestion("token-heavy-role")
        self.assertEqual(s["target"]["kind"], "consider")
        self.assertNotIn("value", s["target"])
        self.assertEqual(s["evidence"]["share"], 0.5)

    def test_token_heavy_role_not_below_half(self):
        self.make_runs(3, events_=[self.usage("builder", 40), self.usage("reviewer", 30),
                                   self.usage("planner", 30)])
        self.assertNotIn("token-heavy-role", self.rules())


class ForbiddenKeyTests(Isolated):
    def test_never_targets_merge_keys(self):
        self.make_runs(3, gates=[MEDIUM_PAUSE, approved()], ci={"loops": 5}, feedback={"rounds": 5},
                       risk={"plan": {"level": "low"}, "ship": {"level": "high"}})
        targets = json.dumps([s["target"] for s in self.report()["suggestions"]])
        self.assertTrue(self.report()["suggestions"])
        for key in improve.FORBIDDEN_KEYS:
            self.assertNotIn(f'"{key}"', targets)

    def test_a_rule_targeting_a_forbidden_key_is_dropped(self):
        self.make_runs(3)
        def bad(ctx):
            return improve._suggestion("ci-loops", {"kind": "config", "key": "approval.auto_merge"})
        with mock.patch.object(improve, "RULES", (bad,)):
            self.assertEqual(self.report()["suggestions"], [])


class CliTests(Isolated):
    def call(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(insights, "load_prices", return_value={}):
            code = cli.improve_main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_prints_json(self):
        self.make_runs(3, ci={"loops": 3})
        code, out, _ = self.call()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["repos"]["widget"]["runs"], 3)

    def test_repo_name_filters(self):
        self.make_runs(3)
        code, out, _ = self.call("--repo-name", "other")
        self.assertEqual((code, json.loads(out)), (0, {"repos": {"other": {"runs": 0, "insufficient_data": True,
                                                                           "suggestions": []}}}))

    def test_config_error_exits_1(self):
        self.make_runs(3)
        with mock.patch.object(improve, "suggest", side_effect=config.ConfigError("bad toml")):
            code, out, err = self.call()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("factory-improve: bad toml", err)


if __name__ == "__main__":
    unittest.main()
