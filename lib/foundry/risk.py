"""Deterministic risk rating and gate decisions.

Deterministic on purpose: the gate is what stops a high-risk change shipping unattended, so it
must not be something a model can be talked out of. Same inputs, same level, every time.
"""
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

LEVELS = ["very-low", "low", "medium", "high"]


def rank(level: str) -> int:
    return LEVELS.index(level)


def max_level(*levels: str) -> str:
    return max(levels, key=rank)


@dataclass
class Assessment:
    level: str = "very-low"
    reasons: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)

    def raise_to(self, level: str, reason: str) -> None:
        if rank(level) > rank(self.level):
            self.level = level
        self.reasons.append(f"{level}: {reason}")

    def as_dict(self) -> dict:
        return {"level": self.level, "reasons": self.reasons, "metrics": self.metrics}


def matches(path: str, patterns: list[str]) -> list[str]:
    pure = PurePosixPath(path)
    return [p for p in patterns if pure.full_match(p, case_sensitive=False)]


def diff_stats(repo: Path, base: str) -> dict[str, int]:
    """{path: added+deleted lines} for base...HEAD plus uncommitted work."""
    stats: dict[str, int] = {}
    for args in (["diff", "--numstat", f"{base}...HEAD"], ["diff", "--numstat", "HEAD"]):
        out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout
        for line in out.splitlines():
            added, deleted, path = line.split("\t", 2)
            if " => " in path:  # rename: score the destination
                path = path.split(" => ")[-1].replace("}", "").replace("{", "")
            lines = (0 if added == "-" else int(added)) + (0 if deleted == "-" else int(deleted))
            stats[path] = max(stats.get(path, 0), lines)
    return stats


def project_of(path: str, repo: Path | None, markers: list[str]) -> str:
    """Nearest ancestor holding a project marker (csproj, package.json, ...).

    Files outside any marked project all count as the repo root, so a docs + README change is one
    project, not one per folder.
    """
    parts = PurePosixPath(path).parts
    if repo is not None:
        for depth in range(len(parts) - 1, 0, -1):
            folder = repo.joinpath(*parts[:depth])
            if folder.is_dir() and any(any(folder.glob(m)) for m in markers):
                return "/".join(parts[:depth])
    return "."


def assess(files: dict[str, int], config: dict, item: dict | None = None, repo: Path | None = None,
           predicted: bool = False) -> Assessment:
    risk = config.get("risk", {})
    size = risk.get("size", {})
    item = item or {}
    result = Assessment()

    total_lines = sum(files.values())
    projects = {project_of(f, repo, risk.get("project_markers", [])) for f in files}
    result.metrics = {"files": len(files), "lines": total_lines, "projects": len(projects),
                      "predicted": predicted}

    if not files:
        result.raise_to("low", "no files to assess yet")

    # Baseline: very-low only when every file is in a trivially safe area and the change is tiny.
    safe = all(matches(f, risk.get("very_low_paths", [])) for f in files)
    if not (safe and total_lines <= size.get("very_low_max_lines", 50)):
        result.raise_to("low", "touches code outside docs/tests" if not safe else
                        f"{total_lines} lines exceeds the very-low limit")

    for f in files:
        for pattern in matches(f, risk.get("high_paths", [])):
            result.raise_to("high", f"{f} matches high-risk area '{pattern}'")
        for pattern in matches(f, risk.get("medium_paths", [])):
            result.raise_to("medium", f"{f} matches medium-risk area '{pattern}'")

    # Predicted file lists carry no line counts, so only the file and project limits apply at plan time.
    if len(files) > size.get("medium_max_files", 15) or (not predicted and total_lines > size.get("medium_max_lines", 500)):
        result.raise_to("high", f"large change ({len(files)} files, {total_lines} lines)")
    elif len(files) > size.get("low_max_files", 5) or (not predicted and total_lines > size.get("low_max_lines", 150)):
        result.raise_to("medium", f"mid-size change ({len(files)} files, {total_lines} lines)")

    if len(projects) > size.get("medium_max_projects", 3):
        result.raise_to("high", f"spans {len(projects)} projects")
    elif len(projects) > size.get("low_max_projects", 1):
        result.raise_to("medium", f"spans {len(projects)} projects")

    items = risk.get("items", {})
    item_type, priority = item.get("type", ""), item.get("priority", "")
    if item_type in items.get("escalate_types", []) and priority in items.get("escalate_priorities", []):
        result.raise_to("high", f"{item_type} at {priority} priority")
    elif priority in items.get("escalate_priorities", []):
        result.raise_to("medium", f"{priority} priority")

    return result


def gate(config: dict, stage: str, level: str, plan_level: str | None = None) -> dict:
    """What happens next: proceed | pause (human must approve) | open-pr | auto-merge."""
    approval = config.get("approval", {})
    mode = approval.get("mode", "risk")
    escalated = plan_level is not None and rank(level) > rank(plan_level)

    if stage == "plan":
        pause_from = approval.get("plan_pause_from", "high" if mode == "pr-review" else "medium")
        if rank(level) >= rank(pause_from):
            return {"decision": "pause", "why": f"{level} risk: plan needs your approval before building"}
        return {"decision": "proceed", "why": f"{level} risk is below the plan pause threshold ({pause_from})"}

    if stage != "ship":
        raise ValueError(f"no gate for stage '{stage}'")

    if mode == "pr-review":
        # Work: the PR *is* the human gate. Never merge, whatever the rating.
        why = f"{level} risk; human PR review required"
        if escalated:
            why += f" (escalated from {plan_level} at plan time)"
        return {"decision": "open-pr", "why": why}

    if escalated:
        return {"decision": "pause", "why": f"risk rose from {plan_level} to {level} since planning"}
    if rank(level) >= rank(approval.get("ship_pause_from", "medium")):
        return {"decision": "pause", "why": f"{level} risk: approve before the PR is opened"}
    if approval.get("auto_merge") and rank(level) <= rank(approval.get("auto_merge_max", "very-low")):
        return {"decision": "auto-merge", "why": f"{level} risk and auto_merge on: merge once CI is green"}
    return {"decision": "open-pr", "why": f"{level} risk: PR left open for you to merge"}
