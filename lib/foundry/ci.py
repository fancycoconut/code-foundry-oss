"""CI helpers for the verify and address stages. Deterministic: no models.

Spot CI jobs that never started because of account billing or a spending limit, by regex. Such a job fails with an
annotation, not a test log, so the fixer can't do anything about it.

Guard pushes and fixer launches against a PR that has already merged or closed (pr_guard).
"""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from . import processes

BILLING = re.compile(r"recent account payments (have )?failed|spending limit (needs|need|has|must)[^.\n]*"
                     r"(increased|raised)|(increase|raise) your spending limit"
                     r"|job was not started because[^.\n]*(payment|spending limit|billing)", re.I)


def blocked_reason(text: str) -> dict | None:
    """{kind, message} when the text says CI was blocked by billing; None for anything else."""
    for line in (text or "").splitlines():
        if BILLING.search(line):
            return {"kind": "billing", "message": line.strip()}
    return None


def missed_commits(pr: dict, unmerged_shas: list[str]) -> dict:
    """{open, state, final_head, missed}. `pr` is `gh pr view` JSON, and `unmerged_shas` are the local commits not
    in its head. They only count as missed once the PR is merged or closed."""
    is_open = pr["state"] == "OPEN"
    return {"open": is_open, "state": pr["state"].lower(), "final_head": pr["headRefOid"],
            "missed": [] if is_open else unmerged_shas}


GUARD_TIMEOUT_SECONDS = 60


def _run(repo, *command: str) -> str:
    done = subprocess.run(command, cwd=repo, capture_output=True, encoding="utf-8", errors="replace",
                          timeout=GUARD_TIMEOUT_SECONDS)
    if done.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:3])}: {(done.stderr or done.stdout).strip() or 'failed'}")
    return done.stdout


def _succeeds(repo, *command: str) -> bool:
    try:
        _run(repo, *command)
    except (RuntimeError, subprocess.TimeoutExpired):
        return False
    return True


def _view_pr(repo, number: int) -> dict:
    return json.loads(_run(repo, "gh", "pr", "view", str(number), "--json", "state,headRefOid,baseRefName"))


def _has_final_head(repo, number: int, sha: str) -> bool:
    """Fetches it if need be. GitHub keeps refs/pull/<n>/head after the PR's branch is deleted."""
    exists = ("git", "cat-file", "-e", f"{sha}^{{commit}}")
    if _succeeds(repo, *exists):
        return True
    _succeeds(repo, "git", "fetch", "origin", f"refs/pull/{number}/head")
    return _succeeds(repo, *exists)


def _in_line_with_head(repo, sha: str) -> bool:
    """False when they've diverged, e.g. the PR's branch was rebased or amended on the remote."""
    return any(_succeeds(repo, "git", "merge-base", "--is-ancestor", older, newer)
               for older, newer in ((sha, "HEAD"), ("HEAD", sha)))


def pr_guard(repo, number: int) -> dict:
    """missed_commits for the worktree's HEAD, plus `uncertain`. Never writes to GitHub.

    Comparing with the PR's final head works for merge, squash and rebase merges. Commits already on the base are
    left out, so merging the base into the local branch doesn't report other people's work. `uncertain` means the
    base couldn't be fetched, or the final head isn't available or has diverged from HEAD, so `missed` may list
    commits that did get in."""
    pr = _view_pr(repo, number)
    if pr["state"] == "OPEN":
        return {**missed_commits(pr, []), "uncertain": False}
    base, final_head = pr["baseRefName"], pr["headRefOid"]
    base_is_fresh = _succeeds(repo, "git", "fetch", "origin", base)
    has_final_head = _has_final_head(repo, number, final_head)
    excluded = [f"^origin/{base}", *([f"^{final_head}"] if has_final_head else [])]
    unmerged = _run(repo, "git", "rev-list", "--reverse", "HEAD", *excluded, "--").split()
    is_certain = base_is_fresh and has_final_head and _in_line_with_head(repo, final_head)
    return {**missed_commits(pr, unmerged), "uncertain": not is_certain}


TAIL_LINES = 200


def run_local(repo, command: str, timeout_seconds: int, log_path: str | None = None) -> dict:
    """Run the repo's local test command in place of blocked CI: {ran, passed, exit, seconds, tail}.

    `{python}` in the command becomes the interpreter running the factory (Windows' cmd.exe resolves `python3` to
    the Store alias). `tail` is the last TAIL_LINES lines of combined output, for the fixer. A timeout is a failure
    and kills the command's whole process tree (on POSIX, not a descendant that starts its own session).
    With `log_path`, the full output is written there instead, and the result has its path as `log` and no `tail`.
    """
    if not command:
        return {"ran": False, "passed": None, "command": "", "exit": None, "seconds": 0, "tail": ""}
    start = time.monotonic()
    try:
        code, output = processes.run_captured(command.replace("{python}", f'"{sys.executable}"'), timeout_seconds,
                                              shell=True, cwd=repo)
    except subprocess.TimeoutExpired as error:
        code, output = None, error.output + f"\nfactory-ci: timed out after {timeout_seconds}s"
    result = {"ran": True, "passed": code == 0, "command": command, "exit": code,
              "seconds": round(time.monotonic() - start)}
    if not log_path:
        return {**result, "tail": "\n".join(output.splitlines()[-TAIL_LINES:])}
    log = Path(log_path)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(output, encoding="utf-8")
    return {**result, "log": str(log)}
