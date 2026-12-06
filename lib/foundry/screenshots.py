"""Decide whether a run diff needs before/after UI screenshots (deterministic: globs only), and run the capture."""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from . import processes, risk

MAX_REASON_CHARS = 200
DEFAULT_UI_PATTERNS = ["**/*.css", "**/*.scss", "**/*.sass", "**/*.less", "**/*.html", "**/*.htm", "**/*.jsx",
                       "**/*.tsx", "**/*.vue", "**/*.svelte", "**/*.razor", "**/*.cshtml"]


def ui_patterns(config: dict) -> list[str]:
    """`screenshots.paths` when set, else the built-in UI globs. The defaults only flag likely UI changes for ship's note; capture still needs both paths and command (see `enabled`)."""
    return config.get("screenshots", {}).get("paths") or DEFAULT_UI_PATTERNS


def ui_files(files: dict[str, int], patterns: list[str]) -> list[str]:
    """Sorted changed paths that match any UI pattern."""
    return sorted(path for path in files if risk.matches(path, patterns))


def enabled(config: dict) -> bool:
    """Screenshots run only when both the UI paths and the capture command are set."""
    section = config.get("screenshots", {})
    return bool(section.get("paths") and section.get("command"))


def command_line(command: str, python: str, tools: str, out: str) -> str:
    """Fill in the command's placeholders. {python} is quoted here; the command quotes {tools} and {out} itself."""
    return command.replace("{python}", f'"{python}"').replace("{tools}", tools).replace("{out}", out)


def public_reason(text: str, repo: Path, tools: Path, out: Path) -> str:
    """`text` with local paths replaced by placeholders, then truncated: ship publishes it on the PR and issue."""
    places = (("{repo}", repo), ("{tools}", tools), ("{out}", out), ("{temp}", tempfile.gettempdir()),
              ("{home}", Path.home()))
    # both forms, because the temp dir can be a symlink (macOS) or a short 8.3 name (Windows)
    forms = [(form, name) for name, path in places for form in (os.path.abspath(path), os.path.realpath(path))]
    # longest first, so a path inside another one gets its own placeholder
    for path, name in sorted(forms, key=lambda form: len(form[0]), reverse=True):
        text = _replace_path(text, path, name)
    return text[:MAX_REASON_CHARS]


def _replace_path(text: str, path: str, placeholder: str) -> str:
    """Replace `path` written with either slash, or with doubled backslashes as in an OSError message."""
    parts = re.split(r"[\\/]+", path.rstrip("\\/"))
    if len(parts) < 2:  # a filesystem root would match every path
        return text
    pattern = r"[\\/]+".join(map(re.escape, parts)) + r"(?![\w-]|\.\w)"  # not a longer name with the same start
    return re.sub(pattern, lambda _: placeholder, text, flags=re.IGNORECASE if os.name == "nt" else 0)


def run_command(repo: Path, tools: Path, out: Path, config: dict) -> tuple[bool, str]:
    """Run screenshots.command from `repo`, writing into `out`. `tools` is the checkout whose scripts the command uses."""
    section = config.get("screenshots", {})
    if not section.get("command"):
        return False, "screenshots.command is not set"
    line = command_line(section["command"], sys.executable, str(tools.resolve()), str(out.resolve()))
    timeout = section.get("timeout_seconds", 300)
    try:
        code, last_line = processes.run_logged(line, timeout, shell=True, cwd=repo)
    except subprocess.TimeoutExpired:
        return False, f"command timed out after {timeout}s"
    if code == 0:
        return True, ""
    return False, f"command exited {code}: {public_reason(last_line, repo, tools, out)}"
