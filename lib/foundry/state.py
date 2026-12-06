"""Run state: ~/.factory/runs/<run-id>/state.json plus an append-only events.jsonl."""
import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import install, limits
from .paths import factory_home, runs_dir

STAGES = ["intake", "plan", "build", "verify", "ship", "deliver", "done", "feedback"]
# missed-merge: fixed on the run's branch, but the PR merged or closed without the fix commit
UNRESOLVED_OUTCOMES = ("open", "missed-merge")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def seconds_between(start: str, end: str) -> int:
    """Whole seconds from one ISO timestamp to another; 0 when either is missing or malformed."""
    try:
        return int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return 0


def slug(text: str, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:limit].strip("-")


def run_dir(run_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        raise ValueError(f"invalid run id: {run_id!r}")
    return runs_dir() / run_id


def _write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".tmp")
    with os.fdopen(fd, "w") as handle:
        json.dump(payload, handle, indent=2)
        handle.write("\n")
    os.replace(tmp, path)


def new_run(source: str, item_id: str, repo: str, title: str = "") -> dict:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    run_id = f"{slug(item_id, 20) or 'item'}-{stamp}"
    state = {
        "run_id": run_id,
        "source": {"type": source, "id": item_id, "title": title},
        "repo": repo,
        "factory_version": install.installed_factory_version(),
        "branch": None,
        "stage": "intake",
        "status": "running",
        "risk": {},
        "gates": [],
        "touchpoints": [],
        "placeholders": [],
        "unverified": [],
        "ci": {"loops": 0, "runs": []},
        "review": {"findings": []},
        "followups": [],
        "pr": None,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    if run_dir(run_id).exists():
        raise FileExistsError(f"run {run_id} already exists")
    save(state)
    return state


def load(run_id: str) -> dict:
    path = run_dir(run_id) / "state.json"
    if not path.is_file():
        raise FileNotFoundError(f"no run {run_id} ({path})")
    return json.loads(path.read_text())


IN_REVIEW = "in-review"  # shipped: the PR is open and waiting on people. Only a merged or closed PR makes a run done.
LIMITED = "limited"  # stopped by a usage, budget or rate limit; only the user's resume restarts it
LIMIT_MESSAGE_CHARS = 300


def _was_missed(commit: str | None, missed: list[str]) -> bool:
    """Guards give full SHAs and fixers record short ones, so a SHA matches by prefix either way."""
    return bool(commit) and any(sha.startswith(commit) or commit.startswith(sha) for sha in missed if sha)


def _mark_missed_fixes(run: dict, missed: list[str]) -> None:
    """Fixed findings and feedback items whose fix commit was missed become missed-merge. With any missed commit,
    a fixed item with no commit may hold its fix there, so it is marked too."""
    items = [*(run.get("review") or {}).get("findings", []), *(run.get("feedback") or {}).get("items", [])]
    for item in items:
        if item.get("outcome") == "fixed" and (_was_missed(item.get("commit"), missed) or (missed and not item.get("commit"))):
            item["outcome"] = "missed-merge"


def _missed_note(run: dict, pr_state: str, guard: dict) -> str:
    if "error" in guard:
        return (f"Could not check for commits left out of the {pr_state} PR ({str(guard['error'])[:200]}); "
                "check by hand that every fix was merged")
    missed = guard.get("missed") or []
    if not missed:
        return f"No commits were left out of the {pr_state} PR"
    keep = f" Keep the local branch {run['branch']} until they are dealt with." if run.get("branch") else ""
    uncertain = "; the list may include commits that did get in" if guard.get("uncertain") else ""
    return (f"{len(missed)} commit(s) left out of the {pr_state} PR (final head {guard.get('final_head')}): "
            f"{', '.join(missed)}{uncertain}.{keep}")


def _mark_followup_pending(run: dict, pr_state: str, guard: dict) -> None:
    if run.get("dry_run") or "error" in guard or not guard.get("missed"):
        return
    run.setdefault("closeout", {})["followup_pending"] = {
        "pr_number": (run.get("pr") or {}).get("number"), "pr_state": pr_state, "stage": run.get("stage"),
        "final_head": guard.get("final_head"), "missed": guard["missed"],
        "uncertain": bool(guard.get("uncertain")), "branch": run.get("branch")}


def finish_review(run_id: str, pr_state: str, guard: dict | None = None) -> bool:
    """Mark a run done once its PR is merged or closed. Re-reads state right before writing, and never touches a
    running run, because a skill is working on it.

    A paused, failed or limited run whose PR was merged or closed was finished by someone outside the factory, before ship.
    It's closed out too, and the stages it skipped are listed under unverified. `guard` is the PR guard's
    {missed, final_head, uncertain}, or {error} if it could not run. It adds a note on missed commits and marks
    fixes that were missed as missed-merge. The follow-up issue for them is not filed here: unless the run is a dry
    run, missed commits leave closeout.followup_pending for the factory skill to file when the run is next opened."""
    if pr_state not in ("merged", "closed"):
        return False
    run = load(run_id)
    status = run.get("status")
    if status not in (IN_REVIEW, "paused", "failed", LIMITED):
        return False
    if status != IN_REVIEW:
        run.setdefault("unverified", []).append(
            f"PR {pr_state} outside the factory while the run was {status} at {run.get('stage')}; "
            "the stages after it did not run")
        if guard is not None:
            run["unverified"].append(_missed_note(run, pr_state, guard))
            _mark_missed_fixes(run, guard.get("missed") or [])
            _mark_followup_pending(run, pr_state, guard)
        run.setdefault("pr", {})["outside_factory"] = True
    run["status"] = "done"
    run.setdefault("pr", {})["state"] = pr_state
    save(run)
    return True


QA_SKIPPED_PREFIX = "QA skipped:"
ABANDONED = "abandoned" # given up on by the user; its PR is closed. Only restart_abandoned brings it back.
ABANDON_KINDS = ("wrong-approach", "superseded", "not-needed", "ticket-changed", "too-risky", "stuck", "other")
ABANDON_NOTE_CHARS = 500
RESTART_FROM_VERIFY = ("verify", "ship", "done", "feedback")  # past these the PR existed; verify opens a new one


def abandon(run_id: str, kind: str, note: str = "", by: str = "user", via: str = "terminal",
            force: bool = False) -> dict:
    """Give up on a run. The reason is kept on `abandoned` and appended to `abandons` for insights.

    A done or already abandoned run can't be abandoned. A running run needs `force`, since a session may be driving it.
    Closing the PR is the caller's job; this only records which PR it was."""
    if kind not in ABANDON_KINDS:
        raise ValueError(f"unknown abandon reason {kind!r}; use one of {', '.join(ABANDON_KINDS)}")
    run = load(run_id)
    status = run.get("status")
    if status in ("done", ABANDONED):
        raise ValueError(f"run {run_id} is {status!r}; only an unfinished run can be abandoned")
    if status == "running" and not force:
        raise ValueError(f"run {run_id} is running; confirm no session is driving it, then pass --force")
    pr = run.get("pr") or {}
    entry = {"kind": kind, "note": (note or "").strip()[:ABANDON_NOTE_CHARS], "by": by, "via": via, "at": now_iso(),
             "stage": run.get("stage"), "status_before": status,
             "pr": {k: pr.get(k) for k in ("number", "url")} if pr.get("number") else None}
    run["abandoned"] = entry
    run.setdefault("abandons", []).append(entry)
    run["status"] = ABANDONED
    save(run)
    return entry


def _clear_attempt_qa(run: dict) -> None:
    """Drop the earlier attempt's QA results, review marker and `QA skipped:` notes. Review findings stay."""
    qa, review = run.get("qa"), run.get("review")
    if qa is not None:
        qa["concerns"] = []
        qa["criteria"] = []
    if review is not None:
        review.pop("reviewed_head", None)
    if "unverified" in run:
        run["unverified"] = [item for item in run["unverified"] if not item.startswith(QA_SKIPPED_PREFIX)]


def restart_abandoned(run_id: str) -> dict:
    """Bring an abandoned run back to `running`. The closed PR moves to `previous_prs` and `pr` is cleared, so the
    next PR the run needs is a new one. A run abandoned at verify or later restarts at verify, which opens it.
    The earlier attempt's QA results, `review.reviewed_head` and any `unverified` entries starting `QA skipped:` are
    cleared, so review and QA run again. Other `unverified` entries stay."""
    run = load(run_id)
    if run.get("status") != ABANDONED:
        raise ValueError(f"run {run_id} is {run.get('status')!r}, not abandoned")
    stage = (run.get("abandoned") or {}).get("stage") or run.get("stage")
    restart_at = "verify" if stage in RESTART_FROM_VERIFY and not run.get("plan", {}).get("no_code") else stage
    if run.get("pr"):
        run.setdefault("previous_prs", []).append(run["pr"])
    run["pr"] = None
    run.pop("abandoned", None)
    run.pop("metrics", None)  # an abandoned snapshot no longer describes the run
    _clear_attempt_qa(run)
    run["ci"] = {**(run.get("ci") or {}), "status": None}
    run.update(stage=restart_at, status="running")
    save(run)
    return {"stage": restart_at, "status": "running", "previous_prs": len(run.get("previous_prs", []))}


def record_limit(run_id: str, stage: str, role: str, message: str) -> dict | None:
    """Mark a running run limited when the error message is a usage, budget or rate limit.

    Returns the recorded limit, or None (state untouched) when the message isn't one."""
    found = limits.classify(message)
    if found is None:
        return None
    run = load(run_id)
    if run.get("status") != "running":
        raise ValueError(f"run {run_id} is {run.get('status')!r}, not running; only a running run can be limited")
    limit = {"kind": found["kind"], "stage": stage, "role": role, "message": (message or "")[:LIMIT_MESSAGE_CHARS],
             "resets_at": found["resets_at"], "resets_hint": found["resets_hint"], "at": now_iso()}
    run["status"] = LIMITED
    run["limit"] = limit
    save(run)
    return limit


def _title_key(title: str) -> str:
    return " ".join(title.lower().split())


FOLLOWUP_CLAIM_TTL_SECONDS = 3600  # after this, the source adapter's open-issue title check does the dedupe
FOLLOWUP_CLAIM_ATTEMPTS = 3


def _repo_identity(spelling: str) -> str:
    """One string for the ways run states spell a checkout. A path that isn't absolute is compared as written,
    because resolving it would depend on the caller's cwd."""
    path = spelling.strip().strip("\"'")
    if os.name == "nt":  # Git Bash writes C:/x as /c/x, which on POSIX is a real path
        path = re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:/", path)
    path = os.path.realpath(path) if os.path.isabs(path) else os.path.normpath(path)
    return os.path.normcase(path)


def _run_repo_identity(run: dict) -> str:
    # origin_repo first: `repo` can be the per-run worktree, which no other run shares
    return _repo_identity(run.get("origin_repo") or run["repo"])


def same_checkout(run: dict, path: str) -> bool:
    return _run_repo_identity(run) == _repo_identity(path)


def _followup_claims_dir(run: dict) -> Path:
    repo = _run_repo_identity(run)
    return factory_home() / "followups" / hashlib.sha256(repo.encode()).hexdigest()[:16]


def _latest_generation(directory: Path, digest: str) -> int:
    return max((int(path.name.split(".")[1]) for path in directory.glob(f"{digest}.*.json")), default=0)


def _read_claim(path: Path) -> tuple[str | None, float]:
    """(owning run id, creation time in epoch seconds). A corrupt or half-written claim has no owner and dates from
    its mtime, so one being written right now counts as held. A vanished one dates from the epoch: expired."""
    try:
        try:
            claim = json.loads(path.read_text(encoding="utf-8"))
            return claim["run_id"], datetime.fromisoformat(claim["created_at"]).timestamp()
        except (ValueError, KeyError, TypeError):
            return None, path.stat().st_mtime
    except FileNotFoundError:
        return None, 0.0


def _create_claim(path: Path, claim: dict) -> bool:
    """False when the file already exists, i.e. someone else created it first."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "wb") as handle:
        handle.write(json.dumps(claim).encode())
        handle.flush()
        os.fsync(handle.fileno())
    return True


def _claim_followup_title(run: dict, title: str) -> bool:
    """True when this run holds the title among all runs on its repo.

    Claim files are never deleted or replaced: a takeover creates the next generation, so only one run can win it.
    An expired claim is taken over even by its owner, because another run may be taking it over right now."""
    directory = _followup_claims_dir(run)
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(_title_key(title).encode()).hexdigest()[:32]
    for _ in range(FOLLOWUP_CLAIM_ATTEMPTS):
        latest = _latest_generation(directory, digest)
        owner, created_at = _read_claim(directory / f"{digest}.{latest}.json") if latest else (None, 0.0)
        if time.time() - created_at < FOLLOWUP_CLAIM_TTL_SECONDS:
            return owner == run["run_id"]
        claim = {"run_id": run["run_id"], "title": title, "created_at": now_iso(), "gen": latest + 1}
        if _create_claim(directory / f"{digest}.{latest + 1}.json", claim):
            return True
    return False


# Why a follow-up can't be fixed in this run (conventions.md, Boy scout rule). Every reason but outside-diff is an
# exception that holds even inside a touched file.
WHY_NOT_HERE = ("outside-diff", "large", "public-api", "migration", "config", "decision")


def _norm_path(path: str) -> str:
    return path.strip().removeprefix("./")


def must_fix_here(entry: dict, diff_files: list[str] | None) -> bool:
    """Boy scout rule: a follow-up without a valid why_not_here, or one claiming outside-diff for a file the run
    touches, is fixed in this run instead of being filed. Deterministic: no model judgement. An entry with no
    why_not_here key predates the rule (the CLI always sets one) and is let through."""
    if "why_not_here" not in entry:
        return False
    why = entry["why_not_here"]
    if why not in WHY_NOT_HERE:
        return True
    if why == "outside-diff" and diff_files is not None:
        return _norm_path(entry.get("file", "")) in {_norm_path(f) for f in diff_files if f.strip()}
    return False


def record_followup(run_id: str, entry: dict, max_per_run: int, check_only: bool = False,
                    diff_files: list[str] | None = None) -> dict:
    """Record a follow-up item filed from this run, unless its title is already recorded or claimed by another run
    on the repo, or the cap is hit.

    Returns {"result": "recorded"|"duplicate"|"capped"|"fix-here", "followup": entry}. "fix-here" (must_fix_here)
    is checked first and records nothing: the stage hands the item to the fixer instead. With check_only, the run state isn't
    written (result "recorded" then means "would be recorded"), but the title is claimed. Outside check_only, an
    entry with an id or url names an item that already exists, so it's recorded even if the claim was lost."""
    if must_fix_here(entry, diff_files):
        return {"result": "fix-here", "followup": entry}
    run = load(run_id)
    filed = run.setdefault("followups", [])
    if any(_title_key(item.get("title", "")) == _title_key(entry["title"]) for item in filed):
        return {"result": "duplicate", "followup": entry}
    if len(filed) >= max_per_run:
        return {"result": "capped", "followup": entry}
    already_created = not check_only and bool(entry.get("id") or entry.get("url"))
    if not _claim_followup_title(run, entry["title"]) and not already_created:
        return {"result": "duplicate", "followup": entry}
    if not check_only:
        filed.append({**entry, "created_at": now_iso()})
        save(run)
    return {"result": "recorded", "followup": entry}


def save(state: dict) -> None:
    state["updated_at"] = now_iso()
    _write_atomic(run_dir(state["run_id"]) / "state.json", state)


def set_path(state: dict, dotted: str, value) -> dict:
    parts = dotted.split(".")
    node = state
    for part in parts[:-1]:
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise ValueError(f"{dotted}: '{part}' is not an object")
    if len(parts) == 1:
        value = _keep_answers(node.get(dotted), value)
    node[parts[-1]] = value
    return state


def _keep_answers(old, new):
    """Replacing a stage object, e.g. saving a new plan, never drops or rolls back the answers stored on it."""
    if not isinstance(old, dict) or not old.get("answers") or not isinstance(new, dict):
        return new
    return {**new, "answers": {**(new.get("answers") or {}), **old["answers"]}}


def append_path(state: dict, dotted: str, value) -> dict:
    parts = dotted.split(".")
    node = state
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    target = node.setdefault(parts[-1], [])
    if not isinstance(target, list):
        raise ValueError(f"{dotted} is not a list")
    target.append(value)
    return state


def all_runs() -> list[dict]:
    root = runs_dir()
    if not root.is_dir():
        return []
    runs = []
    for path in sorted(root.glob("*/state.json")):
        try:
            runs.append(json.loads(path.read_text()))
        except json.JSONDecodeError:
            continue  # a half-written file must not take the dashboard down
    return sorted(runs, key=lambda run: run.get("updated_at", ""), reverse=True)


def read_events(run_id: str) -> list[dict]:
    path = run_dir(run_id) / "events.jsonl"
    if not path.is_file():
        return []
    events = []
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


DECISIONS = ("approved", "rejected")


def pending_gate(run: dict) -> dict | None:
    """The last pause gate, if the run is paused and nobody has decided it yet."""
    if run.get("status") != "paused":
        return None
    for gate in reversed(run.get("gates", [])):
        if gate.get("decision") in DECISIONS:
            return None
        if gate.get("decision") == "pause":
            return gate
    return None


def gate_questions(run: dict, gate: dict) -> list:
    """Questions a pause is waiting on: the gate's own `open_questions`, else the plan's for a plan gate."""
    if gate.get("open_questions"):
        return list(gate["open_questions"])
    if gate.get("stage") == "plan":
        return list((run.get("plan") or {}).get("open_questions") or [])
    return []


def latest_decision(run: dict) -> dict | None:
    """The decision recorded after the last pause, or None while it's still waiting."""
    for gate in reversed(run.get("gates", [])):
        if gate.get("decision") in DECISIONS:
            return gate
        if gate.get("decision") == "pause":
            return None
    return None


def add_answers(run: dict, entry: dict, answers: dict) -> None:
    """Put one round's answers on its decision entry, and merge them into `<stage>.answers`, e.g. `plan.answers`.

    The entry keeps what was said that round. The merged object keeps every question, with its newest answer."""
    entry["answers"] = answers
    stage_state = run.setdefault(entry.get("stage") or "plan", {})
    stage_state["answers"] = {**(stage_state.get("answers") or {}), **answers}


def record_decision(run_id: str, decision: str, by: str, via: str, note: str = "",
                    answers: dict | None = None, result_text: str | None = None, draft_sha: str | None = None,
                    close: bool = False) -> dict:
    """Record the user's decision on a paused run's pending gate. The paused stage resumes from it.

    A deliver gate's approval is bound to exact text: `draft_sha` names the draft the user saw, `result_text` is their
    edit of it (None keeps the draft), and `close` is whether to close the issue too.

    Only appends the gate entry and records any answers (see `add_answers`). Status and stage stay with the skill, so
    the terminal and the browser go through the same resume steps.
    """
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {DECISIONS}")
    run = load(run_id)
    gate = pending_gate(run)
    if gate is None:
        raise ValueError(f"run {run_id} has no pending gate (status {run.get('status')!r})")
    if draft_sha != gate.get("sha256"):
        raise ValueError("the draft changed since you opened it: reload and review the current one")
    entry = {"stage": gate.get("stage"), "decision": decision, "approved_by": by, "via": via, "at": now_iso()}
    if note:
        entry["note"] = note
    if gate.get("stage") == "deliver" and decision == "approved":
        entry.update(_approved_result(run, gate, result_text, close))
    if answers:
        add_answers(run, entry, answers)
    run.setdefault("gates", []).append(entry)
    save(run)
    return entry


def wait_for_decision(run_id: str, timeout: float = 0, interval: float = 2.0) -> dict | None:
    """Poll until the pending gate is decided. Returns the decision, or None on timeout.

    Also returns (with decision None inside) if the run stops being paused some other way,
    e.g. the user resumed it from the terminal.
    """
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        try:
            run = load(run_id)
        except (FileNotFoundError, json.JSONDecodeError):
            run = None  # mid-write or gone; try again
        if run is not None:
            decision = latest_decision(run)
            if decision is not None:
                return {"run_id": run_id, "status": run.get("status"), **decision}
            if run.get("status") != "paused":
                return {"run_id": run_id, "status": run.get("status"), "decision": None}
        if deadline is not None and time.monotonic() >= deadline:
            return None
        time.sleep(interval)


NO_CODE_SKIPPED = "No code change: build, verify and ship were skipped"
RUN_MARKER = "<!-- code-foundry run {run_id} -->"
JIRA_FOOTER = "code-foundry run {run_id} -- Created by Claude 🤖"  # Jira drops HTML comments


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _unix_newlines(text: str) -> str:
    """Browsers submit textareas with CRLF; the same draft must keep the same hash."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def can_close(run: dict) -> bool:
    """Only a GitHub issue is ever closed. Other items are never closed or transitioned."""
    return (run.get("source") or {}).get("type") == "github-issues"


def comment_posted(run: dict) -> bool:
    return ((run.get("delivery") or {}).get("comment") or {}).get("status") == "posted"


def _require_delivering(run: dict) -> None:
    if run.get("stage") != "deliver" or not (run.get("plan") or {}).get("no_code"):
        raise ValueError(f"run {run['run_id']} isn't delivering a no-code result (stage {run.get('stage')!r})")


def _draft_of(run: dict, edited: str | None) -> str:
    plan = run["plan"]
    deliverable = plan.get("deliverable") or {}
    if deliverable.get("kind") != "comment":
        raise ValueError("plan.deliverable.kind must be 'comment'")
    if plan.get("files"):
        raise ValueError("a no-code plan can't have files")
    draft = _unix_newlines((deliverable.get("text") or "") if edited is None else edited)
    if not draft.strip():
        raise ValueError("the result text is empty")
    return draft


def deliver_gate(run_id: str, edited_text: str | None = None) -> dict:
    """Pause a no-code run on the exact text to be posted: the planner's draft, or the user's edit of it.

    A new pause replaces any earlier one, so an approval of older text no longer counts."""
    run = load(run_id)
    _require_delivering(run)
    if run.get("status") not in ("running", "paused"):
        raise ValueError(f"run {run_id} is {run.get('status')!r}; only a running or paused run can pause")
    if comment_posted(run):
        raise ValueError(f"run {run_id} already posted its comment; the approved text can't change")
    draft = _draft_of(run, edited_text)
    deliverable = run["plan"]["deliverable"]
    unmet = list(deliverable.get("unmet") or [])
    complete = deliverable.get("outcome") == "complete" and not unmet
    why = "approve the exact text before it's posted"
    gate = {"stage": "deliver", "decision": "pause", "why": why if complete else f"partial result: {why}",
            "text": draft, "sha256": text_sha256(draft), "outcome": "complete" if complete else "partial",
            "unmet": unmet, "at": now_iso()}
    run.setdefault("gates", []).append(gate)
    run["status"] = "paused"
    save(run)
    return gate


def _approved_result(run: dict, gate: dict, result_text: str | None, close: bool) -> dict:
    text = gate["text"] if result_text is None else _unix_newlines(result_text)
    if not text.strip():
        raise ValueError("the result text is empty")
    return {"text": text, "text_sha256": text_sha256(text), "close": close and can_close(run)}


def _delivery_decision(run: dict) -> tuple[dict, dict] | None:
    """(pause, decision) for the latest deliver pause. None while it's undecided, and once a later plan gate shows
    that the plan behind it has been replaced."""
    decided = None
    for gate in reversed(run.get("gates", [])):
        if gate.get("stage") == "plan":
            return None
        if gate.get("stage") != "deliver":
            continue
        if gate.get("decision") == "pause":
            return (gate, decided) if decided else None
        if gate.get("decision") in DECISIONS:
            decided = decided or gate
    return None


def approved_delivery(run: dict) -> dict:
    """The text and close choice the user approved. Raises unless the text still matches the approved hash.

    A terminal approval carries only the hash; its text is the draft on the pause."""
    _require_delivering(run)
    found = _delivery_decision(run)
    if found is None or found[1]["decision"] != "approved":
        raise ValueError(f"run {run['run_id']} has no approval for its current draft")
    pause, decision = found
    text = decision.get("text") or pause.get("text") or ""
    if text_sha256(text) != decision.get("text_sha256"):
        raise ValueError("the text doesn't match the hash that was approved")
    return {"text": text, "text_sha256": decision["text_sha256"],
            "close": decision.get("close") is True and can_close(run)}


def comment_body(run: dict, text: str) -> str:
    """The approved text plus the footer that marks which run posted it."""
    jira = (run.get("source") or {}).get("type") == "jira"
    footer = (JIRA_FOOTER if jira else RUN_MARKER).format(run_id=run["run_id"])
    return f"{text.rstrip()}\n\n{footer}\n"


def find_posted_comment(run: dict, comments: list[dict], account: str) -> dict | None:
    """The comment that already delivered the approved text, if any. The run marker alone proves nothing, since the
    run id is public: the factory's own account must have written it, and the text must be the approved text."""
    if not account:
        raise ValueError("the factory's own account is required")
    expected = comment_body(run, approved_delivery(run)["text"]).strip()
    return next((c for c in comments if c.get("author") == account
                 and _unix_newlines(c.get("body") or "").strip() == expected), None)


def complete_no_code(run_id: str) -> dict:
    """Finish a no-code run once what was approved has happened. A dry run posts and closes nothing."""
    run = load(run_id)
    approved = approved_delivery(run)
    if run.get("status") != "running":
        raise ValueError(f"run {run_id} is {run.get('status')!r}, not running")
    if not run.get("dry_run"):
        if not comment_posted(run):
            raise ValueError("the comment isn't recorded as posted")
        if approved["close"] and ((run.get("delivery") or {}).get("close") or {}).get("status") != "closed":
            raise ValueError("closing the issue was approved but isn't recorded as done")
    run.setdefault("unverified", []).append(NO_CODE_SKIPPED)
    run.update(stage="done", status="done")
    save(run)
    return {"stage": "done", "status": "done", "close": approved["close"]}
