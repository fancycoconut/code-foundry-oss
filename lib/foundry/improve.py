"""Tuning suggestions: where past runs show a repo's config or role prompts could help the next run.

Everything is derived from insights metrics plus state.json and events.jsonl, with fixed thresholds, so the same runs
always give the same suggestions. Nothing is changed here: each suggestion names a target (a repos/<repo>.toml key, a
prompts/<repo>/ topic file and the roles whose `prompts` should list it, or `[insights] prices`), a static reason, and
evidence made of counts and run ids only. No ticket, gate, CI log or review text is copied.

Dry runs are left out. A repo with fewer than MIN_RUNS runs gets no suggestions. Keys that decide what may merge
unreviewed are never targeted.
"""
from collections import Counter
from pathlib import Path
from statistics import median

from . import ci, config, insights, state
from .paths import FOUNDRY_ROOT

MIN_RUNS = 3
ESCALATION_RATE = 0.34
CI_LOOPS_MEDIAN = 2
SKIPPED_FINDINGS_SHARE = 0.5
SKIPPED_FINDINGS_MIN = 10
FEEDBACK_ROUNDS_MEDIAN = 2
TOKEN_SHARE = 0.5
GUARD_FIX_RUNS = 2
FORBIDDEN_KEYS = ("approval.mode", "approval.auto_merge", "approval.auto_merge_max")

WHY = {
    "plan-pauses-approved": "Every medium-risk plan pause was approved and none rejected: pausing from high would "
                            "save the wait. The ship gate is unchanged.",
    "escalations": "Risk often rose between plan and ship: the planner is missing something this repo needs.",
    "ci-loops": "Runs need several CI fix loops: the builder and fixer keep hitting the same kind of failure.",
    "guard-fixes": "Builds keep needing guard fixes: the builder should know the guarded syntax up front.",
    "review-findings": "Reviewers keep finding important issues the builder then fixes: teach the builder first.",
    "skipped-findings": "Most review findings are skipped: reviewers report more than is worth acting on.",
    "feedback-rounds": "PRs need several feedback rounds or human fixes: reviewers miss what people then catch.",
    "unpriced-cost": "Some models have no price, so run cost can't be estimated.",
    "token-heavy-role": "One role uses most of the tokens: its model, effort or prompt may be worth a look.",
}


def _suggestion(rule: str, target: dict, **evidence) -> dict:
    return {"rule": rule, "target": target, "why": WHY[rule], "evidence": evidence}


def _prompt_target(path: str, *roles: str) -> dict:
    return {"kind": "prompt", "file": f"prompts/{path}", "roles": list(roles),
            "keys": [f"roles.{role}.prompts" for role in roles]}


def _ids(runs: list[dict]) -> list:
    return [run.get("run_id") for run in runs]


def _median(values: list) -> float:
    return median(values) if values else 0


def _events_of(ctx: dict, run: dict) -> list[dict]:
    return ctx["events"].get(run.get("run_id"), [])


def _medium_plan_decisions(run: dict) -> list[str]:
    """The decision that ended each medium-risk plan pause, in order."""
    decisions, waiting = [], False
    for gate in run.get("gates") or []:
        if not isinstance(gate, dict) or gate.get("stage") != "plan":
            continue
        if gate.get("decision") == "pause":
            waiting = gate.get("level") == "medium"
        elif waiting and gate.get("decision") in state.DECISIONS:
            decisions.append(gate["decision"])
            waiting = False
    return decisions


def plan_pauses_approved(ctx: dict) -> dict | None:
    per_run = {run.get("run_id"): _medium_plan_decisions(run) for run in ctx["runs"]}
    decisions = Counter(d for run_decisions in per_run.values() for d in run_decisions)
    if decisions["rejected"] or decisions["approved"] < MIN_RUNS:
        return None
    target = {"kind": "config", "file": f"repos/{ctx['name']}.toml", "key": "approval.plan_pause_from",
              "value": "high"}
    return _suggestion("plan-pauses-approved", target, approved=decisions["approved"], rejected=0,
                       run_ids=[run_id for run_id, d in per_run.items() if d])


def escalations(ctx: dict) -> dict | None:
    rated = [m for m in ctx["metrics"] if m.get("plan_level") and m.get("ship_level")]
    escalated = [m for m in rated if m.get("escalated")]
    if len(rated) < MIN_RUNS or len(escalated) / len(rated) < ESCALATION_RATE:
        return None
    return _suggestion("escalations", _prompt_target(f"{ctx['name']}/planning.md", "planner"),
                       escalated=len(escalated), rated=len(rated), run_ids=_ids(escalated))


def _paused_in_verify(metrics: dict) -> bool:
    return any(reason.startswith("verify/") for reason in metrics.get("pause_reasons") or {})


def _blocked_gate(gate: dict) -> bool:
    reasons = [str(r) for r in gate.get("reasons") or []]
    return "ci/billing" in reasons or ci.blocked_reason("\n".join([str(gate.get("why") or ""), *reasons])) is not None


def _only_blocked(run: dict) -> bool:
    """CI never ran on the code: a verify pause was for billing and no fix loop ran. Its pauses say nothing
    about what the builder or fixer gets wrong, so the ci-loops rule leaves them out."""
    if ((run.get("ci") or {}).get("loops") or 0) > 0:
        return False
    return any(isinstance(g, dict) and g.get("stage") == "verify" and g.get("decision") == "pause" and _blocked_gate(g)
               for g in run.get("gates") or [])


def ci_loops(ctx: dict) -> dict | None:
    loops = [m.get("ci_loops") or 0 for m in ctx["metrics"]]
    blocked = {run.get("run_id") for run in ctx["runs"] if _only_blocked(run)}
    paused = [m for m in ctx["metrics"] if _paused_in_verify(m) and m.get("run_id") not in blocked]
    looping = [m for m in ctx["metrics"] if (m.get("ci_loops") or 0) >= CI_LOOPS_MEDIAN or m in paused]
    verify_pauses = len(paused)
    if _median(loops) < CI_LOOPS_MEDIAN and not verify_pauses:
        return None
    return _suggestion("ci-loops", _prompt_target(f"{ctx['name']}/ci-failures.md", "builder", "fixer"),
                       median_ci_loops=_median(loops), verify_pauses=verify_pauses, run_ids=_ids(looping))


def _fixed_at_build(events: list[dict]) -> bool:
    return any(e.get("kind") == "usage" and e.get("stage") == "build"
               and (e.get("data") or {}).get("role") == "fixer" for e in events)


def _guard_topic(ctx: dict) -> str:
    """An existing builder prompt named after one of the repo's guards, else a new guards.md."""
    layer = ctx["layer"]
    guards = set((layer.get("build") or {}).get("guards") or [])
    listed = ((layer.get("roles") or {}).get("builder") or {}).get("prompts") or []
    return next((p for p in listed if Path(p).stem in guards), f"{ctx['name']}/guards.md")


def guard_fixes(ctx: dict) -> dict | None:
    fixed = [run for run in ctx["runs"] if _fixed_at_build(_events_of(ctx, run))]
    violated = [run for run in ctx["runs"] if (run.get("guards") or {}).get("violations")]
    if len(fixed) < GUARD_FIX_RUNS and not violated:
        return None
    return _suggestion("guard-fixes", _prompt_target(_guard_topic(ctx), "builder"), fixer_runs=len(fixed),
                       violation_runs=len(violated), run_ids=list(dict.fromkeys(_ids(fixed) + _ids(violated))))


def _findings(run: dict) -> list[dict]:
    findings = (run.get("review") or {}).get("findings")
    return [f for f in findings if isinstance(f, dict)] if isinstance(findings, list) else []


def review_findings(ctx: dict) -> dict | None:
    per_run = {run.get("run_id"): sum(1 for f in _findings(run)
                                      if f.get("severity") == "important" and f.get("outcome") == "fixed")
               for run in ctx["runs"]}
    if sum(per_run.values()) < MIN_RUNS:
        return None
    return _suggestion("review-findings", _prompt_target(f"{ctx['name']}/review-lessons.md", "builder"),
                       important_fixed=sum(per_run.values()), run_ids=[r for r, n in per_run.items() if n])


def skipped_findings(ctx: dict) -> dict | None:
    findings = [f for run in ctx["runs"] for f in _findings(run)]
    skipped = sum(1 for f in findings if f.get("outcome") == "skipped")
    if len(findings) < SKIPPED_FINDINGS_MIN or skipped / len(findings) < SKIPPED_FINDINGS_SHARE:
        return None
    target = {"kind": "consider", "file": f"repos/{ctx['name']}.toml",
              "keys": ["roles.reviewer.max_findings", "roles.reviewer.code_review_level", "roles.reviewer.prompts"]}
    return _suggestion("skipped-findings", target, findings=len(findings), skipped=skipped,
                       run_ids=_ids([run for run in ctx["runs"] if _findings(run)]))


def _has_human_fix(events: list[dict]) -> bool:
    return any(e.get("kind") == "human-fix" for e in events)


def feedback_rounds(ctx: dict) -> dict | None:
    rounds = [m.get("feedback_rounds") or 0 for m in ctx["metrics"]]
    human = [run for run in ctx["runs"] if _has_human_fix(_events_of(ctx, run))]
    if _median(rounds) < FEEDBACK_ROUNDS_MEDIAN and not human:
        return None
    many = [m for m in ctx["metrics"] if (m.get("feedback_rounds") or 0) >= FEEDBACK_ROUNDS_MEDIAN]
    run_ids = list(dict.fromkeys(_ids(many) + _ids(human)))
    return _suggestion("feedback-rounds", _prompt_target(f"{ctx['name']}/review-gaps.md", "reviewer"),
                       median_feedback_rounds=_median(rounds), human_fix_runs=len(human), run_ids=run_ids)


def _needs_price(usage: dict, prices: dict) -> bool:
    return not insights._is_unmeasured(usage) and insights._cost(usage, prices)[1] == "unpriced"


def _models_needing_a_price(events: list[dict], prices: dict) -> set[str]:
    """Read from events: `by_model` doesn't say which of a model's agents were unmeasured or reported a cost."""
    usages = [e["data"] for e in events if e.get("kind") == "usage" and isinstance(e.get("data"), dict)]
    return {u["model"] for u in usages if u.get("model") not in (None, "", "unknown") and _needs_price(u, prices)}


def unpriced_cost(ctx: dict) -> dict | None:
    unpriced = [m for m in ctx["metrics"]
                if insights._has_measured(m.get("usage") or {}) and m["usage"].get("cost_basis") == "unpriced"]
    models = sorted({model for m in unpriced
                     for model in _models_needing_a_price(ctx["events"].get(m.get("run_id"), []), ctx["prices"])})
    if not models:
        return None
    target = {"kind": "prices", "file": "defaults.toml", "key": "insights.prices", "models": models}
    return _suggestion("unpriced-cost", target, unpriced_runs=len(unpriced), models=models, run_ids=_ids(unpriced))


def _tokens_by_role(metrics: list[dict]) -> Counter:
    tokens = Counter()
    for m in metrics:
        for role, bucket in (m["usage"].get("by_role") or {}).items():
            tokens[role] += bucket.get("tokens", 0) if role != "unknown" else 0
    return +tokens


def token_heavy_role(ctx: dict) -> dict | None:
    used = [m for m in ctx["metrics"] if (m.get("usage") or {}).get("agents")]
    tokens = _tokens_by_role(used)
    total = sum(tokens.values())
    if len(used) < MIN_RUNS or not total:
        return None
    role, top = tokens.most_common(1)[0]
    if top / total < TOKEN_SHARE:
        return None
    target = {"kind": "consider", "file": f"repos/{ctx['name']}.toml",
              "keys": [f"roles.{role}.model", f"roles.{role}.effort", f"roles.{role}.prompts"]}
    return _suggestion("token-heavy-role", target, role=role, share=round(top / total, 3), runs=len(used),
                       run_ids=_ids(used))


RULES = (plan_pauses_approved, escalations, ci_loops, guard_fixes, review_findings, skipped_findings,
         feedback_rounds, unpriced_cost, token_heavy_role)


def _targets_forbidden(suggestion: dict) -> bool:
    target = suggestion["target"]
    keys = [target.get("key"), *(target.get("keys") or [])]
    return any(key in FORBIDDEN_KEYS for key in keys)


def _repo_layer(name: str, root: Path) -> dict:
    return config._read_toml(root / "repos" / f"{name}.toml")


def _repo_report(name: str, runs: list[dict], prices: dict, root: Path) -> dict:
    if len(runs) < MIN_RUNS:
        return {"runs": len(runs), "insufficient_data": True, "suggestions": []}
    ctx = {"name": name, "runs": runs, "prices": prices, "layer": _repo_layer(name, root),
           "metrics": [insights.metrics_for(run, prices) for run in runs],
           "events": {run.get("run_id"): state.read_events(run["run_id"]) for run in runs if run.get("run_id")}}
    suggestions = [s for s in (rule(ctx) for rule in RULES) if s and not _targets_forbidden(s)]
    return {"runs": len(runs), "insufficient_data": False, "suggestions": suggestions}


def _repo_of(run: dict) -> str:
    return Path(run.get("repo") or "").name


def suggest(runs: list[dict] | None = None, repo_name: str | None = None, prices: dict | None = None,
            root: Path = FOUNDRY_ROOT) -> dict:
    """Suggestions per repo from every run that isn't a dry run, optionally only one repo's."""
    prices = insights.load_prices() if prices is None else prices
    runs = state.all_runs() if runs is None else runs
    by_repo = {}
    for run in runs:
        if not run.get("dry_run"):
            by_repo.setdefault(_repo_of(run), []).append(run)
    names = [repo_name] if repo_name else sorted(by_repo)
    return {"repos": {name: _repo_report(name, by_repo.get(name, []), prices, root) for name in names}}
