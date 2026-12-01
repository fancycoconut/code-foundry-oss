import shutil
from pathlib import Path

from .dashboard import _worktree_path
from .paths import factory_home


def worktrees_dir() -> Path:
    return factory_home() / "worktrees"


def tidy_leftover(repo: str) -> list[str]:
    """Delete the directory `git worktree remove` can leave behind (no .git entry), then its run directory if empty.
    Only ever acts on a path inside the worktrees directory; refuses anything else."""
    root = worktrees_dir().resolve()
    path = _worktree_path(repo).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError(f"{path} is not inside {root}")
    if not path.exists():
        return []
    if (path / ".git").exists():
        raise ValueError(f"{path} is still a git worktree")
    shutil.rmtree(path)
    removed = [str(path)]
    parent = path.parent
    if parent != root and not any(parent.iterdir()):
        parent.rmdir()
        removed.append(str(parent))
    return removed
