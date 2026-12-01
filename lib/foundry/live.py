"""Live PR, CI and review status for runs, fetched from GitHub with `gh`. Read-only: nothing is ever written to GitHub.

When a run's PR is found merged or closed, the run moves from in-review to done (state.finish_review) and its insights
metrics are frozen. A paused, failed or limited run is first checked with ci.pr_guard (read-only) for commits the PR
left out; they are recorded on the run, not filed as a follow-up.

Each result is cached in <run dir>/live.json, not in state.json: the server refreshes it in the background while
skills may be writing state, and a separate file means neither can overwrite the other's changes.
"""
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import ci, events, insights
from .feedback import PR_QUERY, PR_URL, all_nodes, is_pending
from .state import LIMITED, all_runs, finish_review, run_dir

REFRESH_SECONDS = int(os.environ.get("FACTORY_LIVE_REFRESH", "300"))


def _gh(args: list[str]) -> dict:
    out = subprocess.run(["gh", *args], capture_output=True, encoding="utf-8", errors="replace", timeout=30)
    if out.returncode != 0:
        raise RuntimeError((out.stderr or out.stdout).strip().splitlines()[-1] if (out.stderr or out.stdout) else "gh failed")
    return json.loads(out.stdout)


def summarize_checks(rollup: list[dict]) -> dict:
    """Collapse statusCheckRollup into pass / fail / pending / none, with the failing and pending checks."""
    failed, pending, passed = [], [], 0
    for c in rollup or []:
        name = c.get("name") or c.get("context") or "check"
        url = c.get("detailsUrl") or c.get("targetUrl")
        if c.get("__typename") == "StatusContext":
            state = (c.get("state") or "").upper()
            outcome = "pass" if state == "SUCCESS" else "pending" if state in ("PENDING", "EXPECTED") else "fail"
        elif (c.get("status") or "").upper() != "COMPLETED":
            outcome = "pending"
        else:
            concl = (c.get("conclusion") or "").upper()
            outcome = "pass" if concl in ("SUCCESS", "NEUTRAL", "SKIPPED") else "fail"
        if outcome == "fail":
            failed.append({"name": name, "url": url})
        elif outcome == "pending":
            pending.append({"name": name, "url": url})
        else:
            passed += 1
    overall = "fail" if failed else "pending" if pending else "pass" if passed else "none"
    return {"status": overall, "failed": failed, "pending": pending, "passed": passed}


def _is_unresolved(thread: dict) -> bool:
    """A thread that starts with a PENDING comment is only in an unsubmitted review, so it doesn't count."""
    return not thread["isResolved"] and not is_pending(thread["comments"]["nodes"][0])


def fetch(pr_url: str, gh=_gh) -> dict:
    match = PR_URL.match(pr_url or "")
    if not match:
        raise ValueError(f"not a GitHub PR URL: {pr_url!r}")
    owner, name, number = match.groups()
    pr = gh(["pr", "view", pr_url, "--json", "state,isDraft,reviewDecision,statusCheckRollup"])
    nodes = all_nodes(gh, PR_QUERY % ("reviewThreads", "isResolved comments(first:1){nodes{state}}"),
                      ["-f", f"o={owner}", "-f", f"n={name}", "-F", f"p={number}"],
                      lambda data: data["repository"]["pullRequest"]["reviewThreads"])
    return {
        "state": (pr.get("state") or "").lower(),
        "draft": bool(pr.get("isDraft")),
        "review": (pr.get("reviewDecision") or "").lower(),
        "checks": summarize_checks(pr.get("statusCheckRollup")),
        "unresolved": sum(1 for t in nodes if _is_unresolved(t)),
    }


def path(run_id: str) -> Path:
    return run_dir(run_id) / "live.json"


def load(run_id: str) -> dict:
    try:
        return json.loads(path(run_id).read_text())
    except (OSError, ValueError):
        return {}


def _check_missed(run: dict) -> dict:
    return ci.pr_guard(run["repo"], run["pr"]["number"])


def _guard_result(run: dict, pr_state: str, guard) -> dict | None:
    """The PR guard's result for a run finished outside the factory, None if not needed. {error} for an error
    that a retry won't fix, such as a missing worktree. Any other error (gh, git, network) is raised, so the
    caller can try again on the next refresh."""
    if pr_state not in ("merged", "closed") or run.get("status") not in ("paused", "failed", LIMITED):
        return None
    try:
        return guard(run)
    except OSError as error:
        return {"error": str(error)}


def _write(run_id: str, result: dict) -> None:
    tmp = path(run_id).with_suffix(".tmp")
    tmp.write_text(json.dumps(result, indent=2))
    tmp.replace(path(run_id))


def refresh(run: dict, gh=_gh, guard=_check_missed) -> dict:
    """Fetch and cache one run's live status. On failure, keep the last good data and record the error.

    A merged or closed PR is cached only after the run is closed out, so a guard that failed for a passing reason
    is tried again on the next refresh."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    previous = load(run["run_id"])
    try:
        result = {**fetch((run.get("pr") or {}).get("url"), gh), "checked_at": now}
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
        result = {**previous, "error": str(error)[:200], "error_at": now}
        _write(run["run_id"], result)
        return result
    try:
        missed = _guard_result(run, result.get("state"), guard)
    except (RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        return {**previous, "error": str(error)[:200], "error_at": now}
    if finish_review(run["run_id"], result.get("state"), missed):
        events.emit(run["run_id"], f"pr-{result['state']}", "done")
        if not run.get("dry_run"):
            insights.freeze(run["run_id"])
    _write(run["run_id"], result)
    return result


def needs_refresh(run: dict) -> bool:
    """Runs with a PR that isn't known to be finished. A merged or closed PR doesn't change, so stop asking."""
    if not (run.get("pr") or {}).get("url"):
        return False
    return run.get("status") in ("in-review", "paused", "failed", LIMITED) or load(run["run_id"]).get("state") not in ("merged", "closed")


def refresh_all(gh=_gh) -> int:
    count = 0
    for run in all_runs():
        if needs_refresh(run):
            refresh(run, gh)
            count += 1
    return count
