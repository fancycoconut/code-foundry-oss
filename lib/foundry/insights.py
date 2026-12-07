"""Run insights: how long runs take, where they wait for people, how often risk rises, and what the agents used.

Everything is derived from state.json and events.jsonl, so older runs work too. Tokens, tool uses and durations are
measured: copied from each agent's result into a `usage` event. The model is declared, by role config or the agent's
frontmatter. Cost is reported by the agent, estimated from `[insights] prices` in defaults.toml, or left unpriced:
nothing is guessed. A `usage` event with neither tokens nor a reported cost is unmeasured: it's left out of the cost
total and basis, and counted in `usage.unmeasured`.

Dry runs are left out everywhere. A done run gets a compact, versioned `metrics` snapshot (counts, seconds and usage
totals, no copied text), and insights prefer it to recomputing. A snapshot of an older version is recomputed in memory
when read; frozen files are never rewritten for it.
"""
from collections import Counter
from pathlib import Path
from statistics import median

from . import config, limits, risk, state

# 2 added limited_seconds and limit_hits; 3 added abandons; 4 added usage.unmeasured; unmeasured events no longer make
# cost unpriced; 5 added by_skills_version; 6 renamed it by_factory_version. Older snapshots are recomputed from events.
VERSION = 6
FINISHED = ("done", state.ABANDONED)
SPAN_STARTS = ("started", "approved", "resumed")
SPAN_ENDS = ("finished", "failed", "rejected", "limited", "interrupted")
DECISIONS = ("approved", "rejected")
COST_BASES = ["reported", "estimated", "unpriced"]  # weakest last: a total is only as good as its weakest part


def load_prices() -> dict:
    prices = (config.load_defaults().get("insights") or {}).get("prices")
    return prices if isinstance(prices, dict) else {}


def _is_amount(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _amount(value) -> int:
    return int(value) if _is_amount(value) else 0


def _is_pause(event: dict) -> bool:
    return event.get("kind") == "gate" and (event.get("data") or {}).get("decision") == "pause"


def effective_time(event: dict) -> str | None:
    """When the event really happened: `data.since` for a limit or interruption recorded later, else its `ts`."""
    return (event.get("data") or {}).get("since") or event.get("ts")


def stage_durations(events: list[dict]) -> dict[str, int]:
    """Working seconds per stage, from `started` (or a resume `approved` or `resumed`) to the next `finished`,
    `failed`, `rejected`, `limited`, `interrupted` or pause at that stage. Time spent waiting on a person or a limit
    isn't counted, and neither is a span still open."""
    opened, totals = {}, {}
    for event in events:
        stage, kind = event.get("stage"), event.get("kind")
        if kind in SPAN_STARTS:
            opened.setdefault(stage, event.get("ts"))
        elif stage in opened and (kind in SPAN_ENDS or _is_pause(event)):
            totals[stage] = totals.get(stage, 0) + state.seconds_between(opened.pop(stage), effective_time(event))
    return totals


def gate_wait_seconds(events: list[dict]) -> int:
    """Seconds runs sat paused, from each pause to the decision that ended it."""
    paused_at, total = None, 0
    for event in events:
        if _is_pause(event):
            paused_at = paused_at or event.get("ts")
        elif paused_at and event.get("kind") in DECISIONS:
            total += state.seconds_between(paused_at, event.get("ts"))
            paused_at = None
    return total


def limited_seconds(events: list[dict]) -> int:
    """Seconds runs sat limited, from each `limited` event's effective time to the next `resumed`."""
    limited_at, total = None, 0
    for event in events:
        if event.get("kind") == "limited":
            limited_at = limited_at or effective_time(event)
        elif limited_at and event.get("kind") == "resumed":
            total += state.seconds_between(limited_at, event.get("ts"))
            limited_at = None
    return total


def limit_hits(events: list[dict]) -> dict[str, int]:
    """How many limits the run hit, by kind; a kind the factory doesn't know counts as unknown."""
    kinds = ((e.get("data") or {}).get("kind") for e in events if e.get("kind") == "limited")
    return dict(Counter(kind if kind in limits.KINDS else "unknown" for kind in kinds))


def _cost(usage: dict, prices: dict) -> tuple[float | None, str]:
    if _is_amount(usage.get("cost_usd")):
        return float(usage["cost_usd"]), "reported"
    price = prices.get(usage.get("model") or "")
    rate = price.get("usd_per_mtok") if isinstance(price, dict) else None
    if _is_amount(rate) and _is_amount(usage.get("tokens")):
        return usage["tokens"] / 1_000_000 * rate, "estimated"
    return None, "unpriced"


def _is_unmeasured(usage: dict) -> bool:
    return not (_is_amount(usage.get("tokens")) or _is_amount(usage.get("cost_usd")))


def _has_measured(totals: dict) -> bool:
    """Whether a run's usage totals count any measured agent. An all-unmeasured run adds no cost."""
    return totals.get("agents", 0) > totals.get("unmeasured", 0)


def _total_cost(costs: list[tuple[float | None, str]]) -> tuple[float | None, str]:
    basis = max((b for _, b in costs), key=COST_BASES.index, default="unpriced")
    return None if basis == "unpriced" else round(sum(c for c, _ in costs), 4), basis


def _add_usage(bucket: dict, usage: dict) -> dict:
    bucket["agents"] = bucket.get("agents", 0) + 1
    bucket["tokens"] = bucket.get("tokens", 0) + _amount(usage.get("tokens"))
    bucket["tool_uses"] = bucket.get("tool_uses", 0) + _amount(usage.get("tool_uses"))
    bucket["duration_seconds"] = bucket.get("duration_seconds", 0) + _amount(usage.get("duration_ms")) // 1000
    return bucket


def _factory_version(usage: dict) -> str:
    version = usage.get("factory_version") or usage.get("skills_version")  # older events carry skills_version
    return version if isinstance(version, str) and version else "unknown"


def usage_totals(events: list[dict], prices: dict) -> dict:
    """Agents launched, tokens, tool uses and agent time, in total and by model, role and factory version, from `usage` events.
    Cost covers measured events only."""
    usages = [e["data"] for e in events if e.get("kind") == "usage" and isinstance(e.get("data"), dict)]
    totals = {"agents": 0, "tokens": 0, "tool_uses": 0, "duration_seconds": 0}
    by_model, by_role, by_factory_version, costs = {}, {}, {}, []
    for usage in usages:
        _add_usage(totals, usage)
        _add_usage(by_model.setdefault(usage.get("model") or "unknown", {}), usage)
        _add_usage(by_role.setdefault(usage.get("role") or "unknown", {}), usage)
        _add_usage(by_factory_version.setdefault(_factory_version(usage), {}), usage)
        if not _is_unmeasured(usage):
            costs.append(_cost(usage, prices))
    cost, basis = _total_cost(costs)
    return {**totals, "unmeasured": len(usages) - len(costs), "cost_usd": cost, "cost_basis": basis,
            "by_model": by_model, "by_role": by_role, "by_factory_version": by_factory_version}


def outcome(run: dict) -> str:
    """merged or closed for a done run whose PR finished, otherwise the run's status."""
    status = run.get("status") or "unknown"
    pr = run.get("pr") or {}
    if status != "done":
        return status
    if pr.get("state") in ("merged", "closed"):
        return pr["state"]
    return "merged" if pr.get("merged") else status


def _level(run: dict, stage: str) -> str | None:
    level = ((run.get("risk") or {}).get(stage) or {}).get("level")
    return level if level in risk.LEVELS else None


def escalated(plan_level: str | None, ship_level: str | None) -> bool:
    if not (plan_level and ship_level):
        return False
    return risk.LEVELS.index(ship_level) > risk.LEVELS.index(plan_level)


def _pause_reasons(run: dict) -> dict[str, int]:
    """Pauses counted by stage and risk level, e.g. "plan/medium". Keys only: no gate text is copied."""
    pauses = [g for g in run.get("gates") or [] if isinstance(g, dict) and g.get("decision") == "pause"]
    return dict(Counter(f"{g.get('stage') or 'unknown'}/{g.get('level') or 'none'}" for g in pauses))


def _abandons(run: dict) -> list[str]:
    """Reason kinds of every time the run was abandoned, restarts included. Kinds only: no note text is copied."""
    return [a.get("kind") or "other" for a in run.get("abandons") or [] if isinstance(a, dict)]


def _finished_at(run: dict, events: list[dict]) -> str | None:
    if run.get("status") not in FINISHED:
        return None
    return events[-1].get("ts") if events else run.get("updated_at")


def run_metrics(run: dict, events: list[dict], prices: dict) -> dict:
    finished_at = _finished_at(run, events)
    plan_level, ship_level = _level(run, "plan"), _level(run, "ship")
    pause_reasons = _pause_reasons(run)
    findings = (run.get("review") or {}).get("findings")
    return {
        "version": VERSION,
        "run_id": run.get("run_id"),
        "repo": Path(run.get("repo") or "").name,
        "outcome": outcome(run),
        "outside_factory": bool((run.get("pr") or {}).get("outside_factory")),
        "created_at": run.get("created_at"),
        "finished_at": finished_at,
        "lead_time_seconds": state.seconds_between(run.get("created_at"), finished_at) if finished_at else None,
        "stage_seconds": stage_durations(events),
        "gate_wait_seconds": gate_wait_seconds(events),
        "limited_seconds": limited_seconds(events),
        "limit_hits": limit_hits(events),
        "pauses": sum(pause_reasons.values()),
        "pause_reasons": pause_reasons,
        "ci_loops": _amount((run.get("ci") or {}).get("loops")),
        "plan_level": plan_level,
        "ship_level": ship_level,
        "escalated": escalated(plan_level, ship_level),
        "findings": len(findings) if isinstance(findings, list) else 0,
        "feedback_rounds": _amount((run.get("feedback") or {}).get("rounds")),
        "abandons": _abandons(run),
        "usage": usage_totals(events, prices),
    }


def metrics_for(run: dict, prices: dict) -> dict:
    """The run's frozen snapshot when it has a current one, else metrics computed from its files now."""
    snapshot = run.get("metrics")
    if isinstance(snapshot, dict) and snapshot.get("version") == VERSION:
        return snapshot
    return run_metrics(run, state.read_events(run["run_id"]), prices)


def collect(runs: list[dict] | None = None, repo_name: str | None = None, prices: dict | None = None) -> list[dict]:
    """Metrics for every run that isn't a dry run, optionally only one repo's."""
    prices = load_prices() if prices is None else prices
    runs = state.all_runs() if runs is None else runs
    return [metrics_for(run, prices) for run in runs
            if not run.get("dry_run") and (not repo_name or Path(run.get("repo") or "").name == repo_name)]


def _median(values: list) -> int | None:
    return int(median(values)) if values else None


def _merged_buckets(used: list[dict], key: str) -> dict:
    merged = {}
    for usage in used:
        for name, bucket in (usage.get(key) or {}).items():
            so_far = merged.get(name, {})
            merged[name] = {field: so_far.get(field, 0) + value for field, value in bucket.items()}
    return merged


def _usage_summary(metrics: list[dict]) -> dict:
    used = [m["usage"] for m in metrics if (m.get("usage") or {}).get("agents")]
    cost, basis = _total_cost([(u.get("cost_usd") or 0, u.get("cost_basis") or "unpriced")
                               for u in used if _has_measured(u)])
    return {"agents": sum(u.get("agents", 0) for u in used), "tokens": sum(u.get("tokens", 0) for u in used),
            "tool_uses": sum(u.get("tool_uses", 0) for u in used),
            "unmeasured": sum(u.get("unmeasured", 0) for u in used), "cost_usd": cost, "cost_basis": basis,
            "by_model": _merged_buckets(used, "by_model"),
            "by_factory_version": _merged_buckets(used, "by_factory_version")}


def _median_stage_seconds(metrics: list[dict]) -> dict[str, int]:
    per_stage = {}
    for m in metrics:
        for stage, seconds in (m.get("stage_seconds") or {}).items():
            per_stage.setdefault(stage, []).append(seconds)
    return {stage: _median(values) for stage, values in sorted(per_stage.items())}


def summarize(metrics: list[dict]) -> dict:
    rated = [m for m in metrics if m.get("plan_level") and m.get("ship_level")]
    escalations = sum(1 for m in rated if m.get("escalated"))
    pause_reasons = sum((Counter(m.get("pause_reasons") or {}) for m in metrics), Counter())
    hits = sum((Counter(m.get("limit_hits") or {}) for m in metrics), Counter())
    return {
        "runs": len(metrics),
        "outcomes": dict(Counter(m.get("outcome") for m in metrics)),
        "median_lead_time_seconds": _median([m["lead_time_seconds"] for m in metrics
                                             if m.get("lead_time_seconds") is not None]),
        "median_stage_seconds": _median_stage_seconds(metrics),
        "median_gate_wait_seconds": _median([m.get("gate_wait_seconds") or 0 for m in metrics]),
        "escalations": escalations,
        "rated": len(rated),
        "escalation_rate": round(escalations / len(rated), 3) if rated else None,
        "top_pause_reasons": pause_reasons.most_common(5),
        "limited_seconds": sum(m.get("limited_seconds") or 0 for m in metrics),
        "limit_hits": dict(hits),
        "abandon_reasons": dict(sum((Counter(m.get("abandons") or []) for m in metrics), Counter())),
        "usage": _usage_summary(metrics),
    }


def freeze(run_id: str, prices: dict | None = None) -> dict:
    """Write the run's `metrics` snapshot. Only for done or abandoned runs that aren't dry runs."""
    run = state.load(run_id)
    if run.get("dry_run"):
        raise ValueError(f"run {run_id} is a dry run; dry runs are left out of insights")
    if run.get("status") not in FINISHED:
        raise ValueError(f"run {run_id} is {run.get('status')!r}, not done; only done or abandoned runs are frozen")
    prices = load_prices() if prices is None else prices
    snapshot = {**run_metrics(run, state.read_events(run_id), prices), "frozen_at": state.now_iso()}
    run["metrics"] = snapshot
    state.save(run)
    return snapshot
