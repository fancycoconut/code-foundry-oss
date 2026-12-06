"""Static HTML dashboard over ~/.factory/runs. Offline, no server, no account.

Everything is rendered and escaped here. Styles and script live in static/ and are inlined. The script only filters, sorts, expands and copies;
it never builds HTML from run data, so ticket text can't inject markup.
"""
import html
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from . import insights, live
from .paths import factory_home
from .state import (ABANDONED, IN_REVIEW, LIMITED, UNRESOLVED_OUTCOMES, all_runs, comment_posted, pending_gate, read_events, run_dir,
                    seconds_between)

DEFAULT_LIMIT = 100  # non-urgent rows shown in the Runs table; 0 shows every run

PIPELINE = ["intake", "plan", "build", "verify", "ship", "done"]
NO_CODE_PIPELINE = ["intake", "plan", "deliver", "done"]

STATIC = Path(__file__).parent / "static"


def asset(name: str) -> str:
    """A CSS or JS file from lib/foundry/static, inlined so the page stays one offline file."""
    return (STATIC / name).read_text(encoding="utf-8")


CSS = asset("dashboard.css")
SCRIPT = asset("dashboard.js")


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def _duration(start: str, end: str) -> str:
    try:
        seconds = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return ""
    return _clock(seconds)


def _clock(seconds: int) -> str:
    hours, rem = divmod(seconds, 3600)
    return f"{hours}h {rem // 60}m" if hours else f"{rem // 60}m"


def _list(items, fmt=_esc, tag="ul") -> str:
    if not items:
        return "<span class=none>None</span>"
    return f"<{tag}>" + "".join(f"<li>{fmt(i)}</li>" for i in items) + f"</{tag}>"


def dry_label(run: dict) -> str:
    """A badge for dry runs: nothing was pushed, no PR was opened, and the ticket wasn't updated."""
    return ("<span class=dry title='Dry run: nothing pushed, no PR opened, ticket not updated'>dry run</span>"
            if run.get("dry_run") else "")


def ext_link(url, text, cls="") -> str:
    """A link that leaves the factory (PR, ticket, CI run): opens in a new tab. Only http(s) URLs are linked."""
    if not isinstance(url, str) or not url.startswith(("https://", "http://")):
        return _esc(text)
    c = f" class={cls}" if cls else ""
    return f"<a href='{_esc(url)}' target=_blank rel='noopener noreferrer'{c}>{_esc(text)}</a>"


def source_link(source: dict) -> str:
    """The ticket or issue link, labelled by source type (Jira or Issue); empty if the run has no URL."""
    label = {"jira": "Jira ↗", "github": "Issue ↗"}.get(source.get("type"), "Ticket ↗")
    return ext_link(source.get("url"), label, "src") if source.get("url") else ""


def _item(value) -> str:
    if isinstance(value, dict):
        what = value.get("what") or value.get("summary") or value.get("file") or ""
        where = value.get("file") or value.get("kind") if value.get("what") or value.get("summary") else ""
        return _esc(f"{where}: {what}" if where else what)
    return _esc(value)


def is_no_code(run: dict) -> bool:
    """A run that delivers a comment instead of a PR: build, verify and ship never run."""
    return bool((run.get("plan") or {}).get("no_code"))


def _steps(run: dict, stage: str) -> str:
    pipeline = NO_CODE_PIPELINE if is_no_code(run) else PIPELINE
    current = pipeline.index(stage) if stage in pipeline else (len(pipeline) - 1 if stage == "feedback" else -1)
    cells = []
    for i, name in enumerate(pipeline[:-1]):
        cls = "past" if i < current or stage == "done" else "now" if i == current else ""
        cells.append(f"<i class='{cls}' title='{name}'></i>")
    return f"<span class=steps aria-hidden=true>{''.join(cells)}</span>"


REVIEW = {"approved": "approved", "changes_requested": "changes requested", "review_required": "review required"}

ICONS = {
    "all": "📋", "attn": "⚠️", "paused": "✋", "running": "⚙️", IN_REVIEW: "👀", "done": "✅", "failed": "❌", LIMITED: "⏳",
    ABANDONED: "🗑️",
    "clean": "🧹", "loops": "🔁", "lead": "⏱️", "escalate": "📈", "cost": "💲",
    "decide": "✋", "ci": "🔴", "comments": "💬", "changes": "✏️",
    "intake": "📥", "plan": "🗺️", "build": "🔨", "verify": "🔍", "ship": "🚀", "deliver": "📮", "feedback": "💬",
    "approve": "✅", "reject": "❌",
}


def icon(key: str) -> str:
    """A decorative emoji before a label, hidden from screen readers; empty for keys without one."""
    emoji = ICONS.get(key)
    return f"<span class=ico aria-hidden=true>{emoji}</span> " if emoji else ""


def pr_state(run: dict, lv: dict) -> str:
    """The PR's state: live from GitHub when we have it, else what the factory last saved."""
    return (lv.get("state") or str((run.get("pr") or {}).get("state") or "")).lower()


def attention(run: dict, lv: dict) -> list[tuple[str, str]]:
    """Why a run needs you, as (key, label). Paused gates, failures and limits, plus done runs whose open PR is
    red, has unresolved comments or has changes requested. Not-verified items are shown, but don't count."""
    reasons = []
    if pending_gate(run):
        reasons.append(("decide", "needs your decision"))
    if run.get("status") == "failed":
        reasons.append(("failed", "failed"))
    if run.get("status") == LIMITED:
        reasons.append((LIMITED, limit_label(run)))
    if followup_pending(run):
        reasons.append(("followup", f"follow-up pending: run /factory status {run['run_id']} to file it"))
    if (run.get("pr") or {}).get("url") and pr_state(run, lv) == "open":
        checks = (lv.get("checks") or {}).get("status")
        if checks == "fail" or (not checks and (run.get("ci") or {}).get("status") == "failed"):
            reasons.append(("ci", "CI red"))
        if lv.get("unresolved"):
            n = lv["unresolved"]
            reasons.append(("comments", f"{n} unresolved comment{'s' if n != 1 else ''}"))
        if lv.get("review") == "changes_requested":
            reasons.append(("changes", "changes requested"))
    return reasons


def limit_label(run: dict) -> str:
    limit = run.get("limit") or {}
    resets = limit.get("resets_at") or limit.get("resets_hint") or "unknown"
    return f"usage limit ({limit.get('kind') or 'unknown'}), resets {resets}"


def _worktree_path(repo: str) -> Path:
    """Windows pathlib misreads MSYS paths such as /c/Users/x, so turn them into c:/Users/x."""
    msys = re.match(r"^/([a-zA-Z])/(.*)", repo)
    if os.name == "nt" and msys:
        return Path(f"{msys.group(1)}:/{msys.group(2)}")
    return Path(repo)


def has_worktree(run: dict) -> bool:
    """A worktree's .git is a file; `git worktree remove` can leave an empty directory behind on Windows."""
    return bool(run.get("repo")) and (_worktree_path(run["repo"]) / ".git").exists()


def followup_pending(run: dict) -> bool:
    return bool((run.get("closeout") or {}).get("followup_pending"))


def cleanable(run: dict, lv: dict) -> bool:
    """Done with its worktree still a git worktree: safe for /factory clean. A run with a PR is only done once the PR is
    merged or closed. Without one, it's a dry run or a no-code run whose comment was posted."""
    has_pr = bool((run.get("pr") or {}).get("url"))
    finished = pr_state(run, lv) in ("merged", "closed") if has_pr else bool(run.get("dry_run")) or comment_posted(run)
    return run.get("status") == "done" and finished and has_worktree(run) and not followup_pending(run)


def load_live(runs: list[dict]) -> dict[str, dict]:
    """Live PR status per run id, read once so a render doesn't reload each run's file for every panel."""
    return {r["run_id"]: live.load(r["run_id"]) for r in runs}


def alerts(runs: list[dict], live_by_id: dict[str, dict] | None = None) -> list[tuple[str, str]]:
    """(run-id:reason, text) for every run that needs you; the live page notifies on new ones."""
    live_by_id = load_live(runs) if live_by_id is None else live_by_id
    out = []
    for run in runs:
        item = (run.get("source") or {}).get("id") or run["run_id"]
        out += [(f"{run['run_id']}:{key}", f"{item}: {label}") for key, label in attention(run, live_by_id[run["run_id"]])]
    return out


def _live_html(run: dict, lv: dict) -> str:
    if not (run.get("pr") or {}).get("url"):
        return f"<span class=none>{'No PR: this run delivers a comment' if is_no_code(run) else 'No PR yet'}</span>"
    if not lv.get("checked_at"):
        msg = f"Not checked yet{': ' + lv['error'] if lv.get('error') else ''}. The live page refreshes it every few minutes."
        return f"<span class=none>{_esc(msg)}</span>"
    checks = lv.get("checks") or {}
    parts = [f"<div>PR <b>{_esc(lv.get('state'))}</b>{' (draft)' if lv.get('draft') else ''}"
             f"{' · ' + _esc(REVIEW.get(lv['review'], lv['review'])) if lv.get('review') else ''}"
             f" · {_esc(lv.get('unresolved', 0))} unresolved</div>",
             f"<div>Checks <b class='ck-{_esc(checks.get('status'))}'>{_esc(checks.get('status') or 'none')}</b>"
             f" · {_esc(checks.get('passed', 0))} passed</div>"]
    for kind in ("failed", "pending"):
        if checks.get(kind):
            parts.append(_list(checks[kind], lambda c, k=kind: f"<span class='ck-{'fail' if k == 'failed' else 'pending'}'>"
                               f"{_esc(k)}</span> " + ext_link(c.get("url"), c.get("name") or "check")))
    stale = f" · last error: {_esc(lv['error'])}" if lv.get("error") else ""
    parts.append(f"<div class=muted>Checked <time datetime='{_esc(lv['checked_at'])}'>{_esc(lv['checked_at'][:16].replace('T', ' '))}"
                 f"</time>{stale}</div>")
    return "".join(parts)


def draft_replies(run_id: str) -> dict[str, str]:
    """Thread URL -> drafted reply, parsed from feedback-replies.md, for runs drafted before replies were stored."""
    try:
        lines = (run_dir(run_id) / "feedback-replies.md").read_text().splitlines()
    except OSError:
        return {}
    replies, url = {}, None
    for line in lines:
        if line.startswith("https://"):
            url = line.strip()
        elif line.startswith("#"):
            url = None
        elif url and line.startswith(">"):
            replies[url] = (replies.get(url, "") + "\n" + line[1:].strip()).strip()
    return replies


def _feedback_html(run: dict) -> str:
    fb = run.get("feedback") or {}
    items = [i for i in fb.get("items") or [] if isinstance(i, dict)]
    if not items:
        return "<span class=none>No review feedback handled yet</span>"
    drafted = draft_replies(run["run_id"])
    rounds = {}
    for item in items:
        rounds.setdefault(item.get("round") or 1, []).append(item)
    out = []
    for n in sorted(rounds, reverse=True):
        out.append(f"<h5>Round {_esc(n)}</h5><ul class=fb>")
        for item in rounds[n]:
            where = f"{Path(item['path']).name}:{item.get('line') or ''}" if item.get("path") else "PR comment"
            outcome = item.get("outcome") or ""
            commit = f" {item['commit']}" if item.get("commit") else ""
            reply = item.get("reply") or drafted.get(item.get("url") or "")
            reply_html = _reply_html(reply, item.get("reply_status")) if reply else ""
            out.append(
                f"<li><span class='chip k-{_esc(item.get('kind'))}'>{_esc(item.get('kind'))}</span> "
                f"<b>{_esc(outcome)}{_esc(commit)}</b> <span class=muted>{_esc(where)}</span> "
                + ext_link(item.get("url"), "thread ↗") + f"<div>{_esc(item.get('summary'))}</div>"
                + reply_html + "</li>")
        out.append("</ul>")
    return "".join(out)


REPLY_LABELS = {"posted": "Posted", "pending-review": "Pending review", "draft": "Draft"}


def _reply_html(reply: str, status: str | None) -> str:
    """The reply with its status label. Only a draft (or a legacy reply without a status) can be copied."""
    label = REPLY_LABELS.get(status, status) if status else "Draft"
    html = f"<div class=muted>{_esc(label)}</div><blockquote>{_esc(reply)}</blockquote>"
    if status not in (None, "", "draft"):
        return html
    return html + f"<button class=copy type=button data-copy='{_esc(reply)}'>Copy reply</button>"


def _followup_html(item: dict) -> str:
    label = item.get("id") or item.get("title")
    return f"{ext_link(item.get('url'), label)} <span class=muted>{_esc(item.get('kind'))}</span> {_esc(item.get('title'))}"


def timeline(events: list[dict], keep: int = 12) -> list[dict]:
    """Events grouped into consecutive stage runs: stage, first timestamp, how long it took and the last event kinds."""
    groups = []
    for e in events:
        if groups and groups[-1]["stage"] == e.get("stage"):
            groups[-1]["events"].append(e)
        else:
            groups.append({"stage": e.get("stage"), "events": [e]})
    out = []
    for g in groups[-keep:]:
        first, last = g["events"][0].get("ts", ""), g["events"][-1].get("ts", "")
        out.append({"stage": g["stage"], "at": first, "took": _duration(first, last) if first != last else "",
                    "kinds": [e.get("kind") or "" for e in g["events"][-8:]]})
    return out


def pauses(run: dict) -> list[dict]:
    return [g for g in run.get("gates") or [] if isinstance(g, dict) and g.get("decision") == "pause"]


def _timeline_html(run: dict, events: list[dict]) -> str:
    """Events grouped into consecutive stage runs with how long each took, then why the run paused."""
    items = [f"<li><b>{_esc(g['stage'])}</b> <span class=muted>{_esc(g['took'])} · "
             f"<time datetime='{_esc(g['at'])}'>{_esc(g['at'][11:16])}</time></span><br>"
             f"<span class=kinds>{_esc(', '.join(g['kinds']))}</span></li>" for g in timeline(events)]
    pauses_ = pauses(run)
    html_ = f"<ol class=tl>{''.join(items)}</ol>" if items else "<span class=none>None</span>"
    if pauses_:
        html_ += "<h5>Pauses</h5>" + _list(pauses_[-5:], lambda g: f"<b>{_esc(g.get('stage'))}</b> {_esc(g.get('why'))}")
    return html_


def _cost_text(usage: dict) -> str:
    cost = usage.get("cost_usd")
    text = "unpriced" if cost is None else f"${cost:.2f} ({usage.get('cost_basis')})"
    unmeasured = usage.get("unmeasured", 0)
    return f"{text} · {unmeasured} unmeasured" if unmeasured else text


def _cost_tile(usage: dict) -> tuple[str, str]:
    """The Est. cost tile's value and title."""
    cost, unmeasured = usage["cost_usd"], usage["unmeasured"]
    value = f"${cost:.2f}" if cost is not None else "–"
    why = f"Cost basis: {usage['cost_basis']}. Set [insights] prices in defaults.toml to estimate it"
    if not unmeasured:
        return value, why
    value = f"{value} + {unmeasured} unmeasured" if cost is not None else f"{value} ({unmeasured} unmeasured)"
    return value, f"{why}. Unmeasured agents, left out of the cost: {unmeasured}"


MAX_VERSIONS_SHOWN = 5


def _short_version(version: str) -> str:
    return re.sub(r"^([0-9a-f]{7})[0-9a-f]+", lambda m: m.group(1), version)


def _agents_text(count: int) -> str:
    return f"{count} agent" if count == 1 else f"{count} agents"


def _versions_text(by_version: dict) -> str:
    return " · ".join(f"{_short_version(version)} {_agents_text(bucket.get('agents', 0))} · {bucket.get('tokens', 0):,} tokens"
                      for version, bucket in by_version.items()) or "none recorded"


def _top_versions_text(by_version: dict) -> str:
    ranked = sorted(by_version.items(), key=lambda item: item[1].get("tokens", 0), reverse=True)
    shown = ", ".join(f"{_short_version(version)} {bucket.get('tokens', 0):,}"
                      for version, bucket in ranked[:MAX_VERSIONS_SHOWN])
    return f"{shown}, +{len(ranked) - MAX_VERSIONS_SHOWN} more" if len(ranked) > MAX_VERSIONS_SHOWN else shown


def _hits_text(hits: dict) -> str:
    return ", ".join(f"{kind} {count}" for kind, count in sorted(hits.items())) or "no limits hit"


def _insights_html(run: dict, prices: dict) -> str:
    """What the run took: time per stage, waits, risk movement and agent usage. Marked when it's the frozen snapshot."""
    m = insights.metrics_for(run, prices)
    usage = m.get("usage") or {}
    lead = m.get("lead_time_seconds")
    stages = " · ".join(f"{stage} {_clock(seconds)}" for stage, seconds in (m.get("stage_seconds") or {}).items())
    levels = f"{m.get('plan_level')} → {m.get('ship_level')}" if m.get("plan_level") and m.get("ship_level") else ""
    pauses = m.get("pauses", 0)
    lines = [
        f"Lead time: {_clock(lead) if lead is not None else 'not done yet'}",
        f"Working time: {stages or 'none recorded'}",
        f"Waiting on gates: {_clock(m.get('gate_wait_seconds', 0))} ({pauses} pause{'s' if pauses != 1 else ''})",
        f"Limited: {_clock(m.get('limited_seconds') or 0)} ({_hits_text(m.get('limit_hits') or {})})",
        f"Plan → ship risk: {levels + (' (escalated)' if m.get('escalated') else '') if levels else 'not rated'}",
        f"Agents: {usage.get('agents', 0)} · {usage.get('tokens', 0):,} tokens · {usage.get('tool_uses', 0)} tool uses",
        f"Factory version: {_versions_text(usage.get('by_factory_version') or {})}",
        f"Cost: {_cost_text(usage)}",
    ]
    frozen = m.get("frozen_at")
    return _list(lines) + (f"<div class=muted>Frozen <time datetime='{_esc(frozen)}'>"
                           f"{_esc(str(frozen)[:16].replace('T', ' '))}</time></div>" if frozen else "")


def _commands(run: dict) -> list[str]:
    rid, status = run["run_id"], run.get("status")
    cmds = [f"/factory status {rid}"]
    if status == "paused":
        cmds.insert(0, f"/factory resume {rid} --approve")
    elif status in ("failed", LIMITED):
        cmds.insert(0, f"/factory resume {rid}")
    elif status == IN_REVIEW:
        cmds.insert(0, f"/factory address {rid}")
    if status in ("paused", "failed", IN_REVIEW):
        cmds.insert(1, f"/factory abandon {rid}")
    return cmds


def _detail(run: dict, events: list[dict], lv: dict, prices: dict) -> str:
    plan = run.get("plan") or {}
    risk = run.get("risk", {})
    ci = run.get("ci", {})
    findings = run.get("review", {}).get("findings") or []
    reasons = (risk.get("ship") or risk.get("plan") or {}).get("reasons") or []
    ci_runs = ci.get("runs") or []
    ci_html = _list(ci_runs[-5:], lambda r: (
        f"<span class='{'s-done' if r.get('conclusion') == 'success' else 's-failed'}'>"
        f"{_esc(r.get('conclusion') or r.get('status') or '?')}</span> "
        + (ext_link(r["url"], "run") + " " if r.get("url") else "")
        + _esc(r.get("summary") or "")) if isinstance(r, dict) else _esc(r))
    followups = [f for f in run.get("followups") or [] if isinstance(f, dict)]
    open_findings = [f for f in findings if isinstance(f, dict) and f.get("outcome") in UNRESOLVED_OUTCOMES]
    commands = _commands(run)
    if cleanable(run, lv):
        commands.insert(0, "/factory clean")
    cmds = "".join(f"<div class=cmd><code>{_esc(c)}</code>"
                   f"<button class=copy type=button data-copy='{_esc(c)}'>Copy</button></div>" for c in commands)
    flags = attention(run, lv)
    if flags:
        cmds = "<ul class=why>" + "".join(f"<li>{_esc(label)}</li>" for _, label in flags) + "</ul>" + cmds
    worktree = run.get("repo") or ""
    if worktree and not has_worktree(run):
        cleanup = "<span class=none>Worktree removed</span>"
    elif cleanable(run, lv):
        finished = "the result comment is posted" if comment_posted(run) else f"the PR is {_esc(pr_state(run, lv))}"
        cleanup = f"Safe to clean: {finished}. Run <code>/factory clean</code>."
    else:
        cleanup = "<span class=none>Keep: " + _esc(
            "follow-up pending" if followup_pending(run) else
            "PR still in review" if run.get("status") == IN_REVIEW else
            "run not finished" if run.get("status") != "done" else "no PR and not a dry run") + "</span>"
    sections = [
        ("Next step", cmds),
        ("Live PR", _live_html(run, lv)),
        ("Plan", (f"<div>{_esc(plan['summary'])}</div>" if plan.get("summary") else "") + _list(plan.get("steps") or [])),
        ("Risk reasons", _list(reasons)),
        ("Touchpoints", _list(run.get("touchpoints") or [], lambda t: (
            ("✓ " if isinstance(t, dict) and t.get("done") else "○ ") + _item(t)))),
        ("Not verified", _list(run.get("unverified") or [], _item)),
        ("QA concerns", _list((run.get("qa") or {}).get("concerns") or [], _item)),
        ("Placeholders", _list(run.get("placeholders") or [], _item)),
        (f"CI ({_esc(ci.get('status') or 'n/a')}, {_esc(ci.get('loops', 0))} loops)", ci_html),
        (f"Review ({len(findings)} findings, {len(open_findings)} open)", _list(open_findings, lambda f: _esc(
            f"{f.get('file', '')}:{f.get('line', '')} {f.get('summary', '')}"))),
        *([] if run.get("dry_run") else [("Insights", _insights_html(run, prices))]),
        (f"Follow-ups ({len(followups)})", _list(followups, _followup_html)),
        ("Feedback", _feedback_html(run)),
        ("Timeline", _timeline_html(run, events)),
        ("Worktree", cleanup),
    ]
    meta = (f"<p class=muted>{'Dry run · ' if run.get('dry_run') else ''}Run <code>{_esc(run['run_id'])}</code> · branch <code>{_esc(run.get('branch'))}</code>"
            f" · worktree <code>{_esc(run.get('repo'))}</code></p>")
    wide = {"Feedback", "Timeline"}
    grid = "".join(f"<section{' class=wide' if title in wide else ''}><h4>{title}</h4>{content}</section>"
                   for title, content in sections)
    return f"<tr class=detail hidden><td colspan=8>{meta}<div class=grid>{grid}</div></td></tr>"


def _stage_order(stage: str) -> int:
    """Where the stage column sorts: deliver beside ship, the other stage that sends the result out."""
    stage = "ship" if stage == "deliver" else stage
    return PIPELINE.index(stage) if stage in PIPELINE else 9


def _repo_name(run: dict) -> str:
    return Path(run.get("repo") or "").name


def _row(run: dict, lv: dict, prices: dict) -> str:
    risk = run.get("risk", {}).get("ship") or run.get("risk", {}).get("plan") or {}
    level = risk.get("level", "")
    pr = run.get("pr") or {}
    pr_cell = ""
    if pr.get("url"):
        pr_cell = ext_link(pr["url"], f"{pr_state(run, lv) or 'pr'} ↗")
        checks = (lv.get("checks") or {}).get("status")
        if checks and checks != "none" and pr_state(run, lv) == "open":
            pr_cell += f"<br><span class='ck ck-{_esc(checks)}' title='CI checks'>CI {_esc(checks)}</span>"
        if lv.get("unresolved"):
            pr_cell += f" <span class='ck ck-pending' title='Unresolved review threads'>{_esc(lv['unresolved'])} 💬</span>"
    flags = attention(run, lv)
    reason_html = "".join(f"<span class='flag f-{_esc(k)}'>{icon(k)}{_esc(label)}</span>" for k, label in flags)
    tags = " ".join(["attn"] * bool(flags) + ["clean"] * cleanable(run, lv))
    source = run.get("source", {})
    status, stage = run.get("status") or "", run.get("stage") or ""
    events = read_events(run["run_id"])
    updated = run.get("updated_at") or ""
    search = " ".join(str(x) for x in (source.get("id"), source.get("title"), run.get("repo"),
                                       run.get("branch"), stage, status, "dry run" if run.get("dry_run") else "")
                      if x).lower()
    levels = {"very-low": 1, "low": 2, "medium": 3, "high": 4}
    data = {"status": status, "repo": _repo_name(run), "search": search, "item": source.get("id") or "",
            "stage": str(_stage_order(stage)), "risk": str(levels.get(level, 0)),
            "loops": str(run.get("ci", {}).get("loops", 0)), "updated": updated,
            "elapsed": str(seconds_between(run.get("created_at"), updated)), "flags": tags}
    attrs = " ".join(f"data-{k}='{_esc(v)}'" for k, v in data.items())
    return (
        f"<tr class='run {_esc(status)}{' attn' if flags else ''}' {attrs}>"
        f"<td><button class=toggle type=button aria-expanded=false aria-label='Show details'>▸</button> "
        f"<b>{_esc(source.get('id'))}</b> {source_link(source)}{dry_label(run)}<br><span class=muted>{_esc(source.get('title'))}</span>"
        f"{'<div class=flags>' + reason_html + '</div>' if reason_html else ''}</td>"
        f"<td>{_esc(_repo_name(run))}</td>"
        f"<td><span class=chip>{_esc(stage)}</span>{_steps(run, stage)}</td>"
        f"<td class='s-{_esc(status)}'>{icon(status)}{_esc(status)}</td>"
        f"<td class='r-{_esc(level)}'>{_esc(level)}</td>"
        f"<td>{_esc(run.get('ci', {}).get('loops', 0))}</td>"
        f"<td>{pr_cell}</td>"
        f"<td>{_esc(_duration(run.get('created_at'), updated))}<br>"
        f"<time class=muted datetime='{_esc(updated)}'>{_esc(updated[:16].replace('T', ' '))}</time></td>"
        "</tr>" + _detail(run, events, lv, prices)
    )


def _hidden_footer(hidden: int) -> str:
    text = f"{hidden} older runs hidden. Run factory-dashboard --all, or open /runs?all=1 when serving."
    return f"<p class='muted hidden-runs'>{_esc(text)}</p>"


def render_table(runs: list[dict], live_by_id: dict[str, dict], prices: dict, limit: int = DEFAULT_LIMIT) -> str:
    if not runs:
        return "<div class='wrap empty'>No runs yet. Start one with <code>/factory next</code>.</div>"
    # Runs that need you first (paused, failed or limited, then any other flag), then the most recently updated.
    urgency = {"paused": 0, "failed": 1, LIMITED: 1}
    later = {"running": 3, IN_REVIEW: 4}
    runs = sorted(runs, key=lambda r: r.get("updated_at") or "", reverse=True)

    def rank(run):
        return urgency.get(run.get("status"), 2 if attention(run, live_by_id[run["run_id"]]) else later.get(run.get("status"), 5))

    runs = sorted(runs, key=rank)
    repos = sorted({_repo_name(r) for r in runs if _repo_name(r)})
    # Every run that needs you stays; the rest are cut to the limit, newest first (the sort already put them in order).
    shown = runs if limit <= 0 else [r for r in runs if rank(r) <= 2] + [r for r in runs if rank(r) > 2][:limit]
    body = "".join(_row(r, live_by_id[r["run_id"]], prices) for r in shown)
    footer = _hidden_footer(len(runs) - len(shown)) if len(shown) < len(runs) else ""
    options = "".join(f"<option value='{_esc(r)}'>{_esc(r)}</option>" for r in repos)
    cols = [("Item", "item", False), ("Repo", "repo", False), ("Stage", "stage", True), ("Status", "status", False),
            ("Risk", "risk", True), ("CI loops", "loops", True), ("PR", None, False), ("Elapsed", "elapsed", True)]
    head = "".join(
        (f"<th data-key='{k}'{' data-num' if num else ''}><button type=button>{t}</button></th>" if k else f"<th>{t}</th>")
        for t, k, num in cols)
    return (
        "<div class=bar><input id=q type=search placeholder='Search item, title, repo or branch  ( / )' "
        "aria-label='Search runs'>"
        f"<select id=repo aria-label='Filter by repo'><option value=''>All repos</option>{options}</select>"
        "<span id=count class=count></span></div>"
        f"<div class=wrap><table id=runs><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>{footer}"
        f"<script>{SCRIPT}</script>"
    )


def nav(active: str, token: str | None = None, waiting: int = 0) -> str:
    """Tabs shared by both pages. With a token (served), both link; the static file can't reach the server."""
    badge = f" <span class=badge>{waiting}</span>" if waiting else ""
    tabs = [("runs", "Runs", "/runs"), ("approvals", f"Approvals{badge}", "/")]
    items = []
    for key, label, href in tabs:
        current = " aria-current=page" if key == active else ""
        if token:
            items.append(f"<a class=tab href='{href}?token={_esc(token)}'{current}>{label}</a>")
        elif key == active:
            items.append(f"<span class=tab{current}>{label}</span>")
        else:
            items.append(f"<span class='tab off' title='Start the live pages with: factory-dashboard --serve --open'>"
                         f"{label}</span>")
    return f"<nav class=tabs aria-label=Pages>{''.join(items)}</nav>"


def shell(title: str, active: str, body: str, token: str | None = None, waiting: int = 0,
          extra_css: str = "", script: str = "", runs: list[dict] | None = None,
          live_by_id: dict[str, dict] | None = None) -> str:
    """The page both views share: same head, header, tabs and styles, so moving between them feels like one app."""
    generated = datetime.now(timezone.utc).astimezone()
    found = alerts(all_runs() if runs is None else runs, live_by_id)
    count = f"({len(found)}) " if found else ""
    notify = ("<button type=button id=notify class=copy hidden>Notify me</button>" if token else "")
    alert_json = html.escape(json.dumps([{"k": k, "t": t} for k, t in found]), quote=True)
    mode = "Live: refreshes on its own, and PR status every few minutes." if token else (
        "Snapshot. Refresh with <code>factory-dashboard</code>, or run <code>factory-dashboard --serve --open</code> "
        "for live pages and approvals.")
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{count}{_esc(title)} · Code Foundry</title><meta name=foundry-alerts content=\"{alert_json}\">"
        f"<style>{CSS}{extra_css}</style></head><body><main>"
        f"<header class=top><h1><span aria-hidden=\"true\">🏭 </span>Code Foundry</h1><div class=right>{notify}{nav(active, token, waiting)}</div></header>"
        f"<p class=sub>Updated <time datetime='{generated.isoformat()}'>{generated:%Y-%m-%d %H:%M}</time> "
        f"from {_esc(factory_home())}/runs. {mode}</p>"
        f"{body}</main><script>{asset('common.js')}</script>{script}"
        + (f"<script>{asset('live.js')}</script>" if token else "") + "</body></html>"
    )


def _insight_tiles(runs: list[dict], prices: dict) -> str:
    """Summary tiles over every run but dry runs. A dash means there's nothing measured (or priced) to show."""
    summary = insights.summarize(insights.collect(runs, prices=prices))
    lead = summary["median_lead_time_seconds"]
    cost, cost_why = _cost_tile(summary["usage"])
    by_version = summary["usage"].get("by_factory_version") or {}
    if by_version:
        cost_why += ". Tokens by factory version: " + _top_versions_text(by_version)
    tiles = [
        ("Median lead time", _clock(lead) if lead is not None else "–", "lead", ""),
        ("Plan→ship escalations", f"{summary['escalations']}/{summary['rated']}" if summary["rated"] else "–",
         "escalate", "Runs rated higher at ship than at plan, of runs rated at both"),
        ("Est. cost", cost, "cost", cost_why),
    ]
    return "".join(f"<div class='tile static' title='{_esc(why)}'><b>{_esc(value)}</b><span>{icon(key)}{_esc(label)}"
                   "</span></div>" for label, value, key, why in tiles)


def render(runs: list[dict], token: str | None = None, limit: int = DEFAULT_LIMIT) -> str:
    live_by_id = load_live(runs)
    prices = insights.load_prices()  # read once, not once per run

    def count(status):
        return sum(1 for r in runs if r.get("status") == status)

    loops = [r.get("ci", {}).get("loops", 0) for r in runs
             if r.get("stage") in ("ship", "done", "feedback") and not is_no_code(r)]  # a no-code run has no CI
    avg_loops = f"{sum(loops) / len(loops):.1f}" if loops else "–"
    # A paused run you've already decided on is waiting for Claude, not for you.
    waiting = sum(1 for r in runs if pending_gate(r))
    flagged = sum(1 for r in runs if attention(r, live_by_id[r["run_id"]]))
    clean = sum(1 for r in runs if cleanable(r, live_by_id[r["run_id"]]))
    tiles = [("Runs", len(runs), "all", ""), ("Action", flagged, "attn", "attn" if flagged else ""),
             ("Waiting", waiting, "paused", "attn" if waiting else ""), ("Running", count("running"), "running", ""),
             ("In review", count(IN_REVIEW), IN_REVIEW, ""), ("Done", count("done"), "done", ""),
             ("Failed", count("failed"), "failed", "bad" if count("failed") else ""),
             ("Limited", count(LIMITED), LIMITED, "attn" if count(LIMITED) else ""),
             ("Abandoned", count(ABANDONED), ABANDONED, ""),
             ("Ready to clean", clean, "clean", "")]
    tile_html = "".join(
        f"<button type=button class='tile {cls}' data-status='{key}' aria-pressed=false>"
        f"<b>{_esc(v)}</b><span>{icon(key)}{_esc(k)}</span></button>" for k, v, key, cls in tiles)
    tile_html += f"<div class='tile static'><b>{_esc(avg_loops)}</b><span>{icon('loops')}Avg CI loops</span></div>"
    tile_html += _insight_tiles(runs, prices)
    hint = "<p class=hint>Click a tile to filter, a row for details, a header to sort. Press <kbd>/</kbd> to search.</p>"
    body = f"<div class=tiles>{tile_html}</div>{hint}{render_table(runs, live_by_id, prices, limit)}"
    return shell("Runs", "runs", body, token, waiting, runs=runs, live_by_id=live_by_id)


def render_to_file(path: Path | None = None, limit: int = DEFAULT_LIMIT) -> Path:
    path = path or factory_home() / "dashboard.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(all_runs(), limit=limit), encoding="utf-8")
    return path
