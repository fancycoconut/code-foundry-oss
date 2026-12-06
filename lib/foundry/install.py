"""What's known about the installed skills and agents: sync.sh copies them rather than linking them."""
import os
from pathlib import Path

from .paths import FOUNDRY_ROOT

VERSION_FILE = ".factory-source-version"  # written by sync.sh


def installed_factory_version(skills_dest: Path | None = None) -> str | None:
    """The repo commit the installed skills and agents were copied from, as sync.sh recorded it. None when it can't tell."""
    try:
        return ((skills_dest or _skills_dest()) / VERSION_FILE).read_text(encoding="utf-8").strip() or None
    except (OSError, RuntimeError, UnicodeDecodeError):
        return None


def installed_skill_drift(root: Path = FOUNDRY_ROOT, skills_dest: Path | None = None) -> list[str]:
    """Paths under skills/ whose installed copy is missing or different. [] when it can't tell."""
    # In a linked worktree (.git is a file) the skills are a branch's work in progress, not what to install.
    if (root / ".git").is_file():
        return []
    try:
        installed = skills_dest or _skills_dest()
        if not installed.is_dir():
            return []
        skills = root / "skills"
        relative_paths = (source.relative_to(skills) for source in skills.glob("factory*/**/*") if source.is_file())
        return sorted(path.as_posix() for path in relative_paths if not _matches(skills / path, installed / path))
    except (OSError, RuntimeError):  # RuntimeError: no home directory
        return []


def _skills_dest() -> Path:
    # The same destination as sync.sh, where an empty override also means the default.
    return Path(os.environ.get("CLAUDE_SKILLS_DIR") or Path.home() / ".claude" / "skills")


def _matches(source: Path, copy: Path) -> bool:
    return copy.is_file() and _content(copy) == _content(source)


def _content(path: Path) -> bytes:
    # A Windows checkout may rewrite line endings (core.autocrlf), which isn't drift.
    return path.read_bytes().replace(b"\r\n", b"\n")
