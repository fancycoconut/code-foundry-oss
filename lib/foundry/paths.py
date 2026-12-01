import os
from pathlib import Path

# Resolved from this file, not the cwd, so the bin/ symlinks in ~/.factory/bin still find the repo.
FOUNDRY_ROOT = Path(__file__).resolve().parents[2]


def factory_home() -> Path:
    """Where run state lives. Central, so one dashboard spans work and personal repos."""
    return Path(os.environ.get("FACTORY_HOME", Path.home() / ".factory"))


def runs_dir() -> Path:
    return factory_home() / "runs"
