"""Static guards over *added* lines of the diff: catch syntax the target can't compile.

Exists because .NET Framework code can't be built on macOS, so a C# 8 pattern in a C# 7.3 project
otherwise survives until CI (or a human) finds it.
"""
import re
import subprocess
from pathlib import Path, PurePosixPath


def added_lines(repo: Path, base: str) -> list[tuple[str, int, str]]:
    """(path, line number, text) for every line added in base...HEAD plus the working tree."""
    results: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for args in (["diff", "-U0", f"{base}...HEAD"], ["diff", "-U0", "HEAD"]):
        out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout
        path, line_no = None, 0
        for raw in out.splitlines():
            if raw.startswith("+++ "):
                path = None if raw == "+++ /dev/null" else raw[6:]
            elif raw.startswith("@@"):
                match = re.search(r"\+(\d+)", raw)
                line_no = int(match.group(1)) if match else 0
            elif raw.startswith("+") and path:
                if (path, line_no) not in seen:
                    seen.add((path, line_no))
                    results.append((path, line_no, raw[1:]))
                line_no += 1
    return results


def check(lines: list[tuple[str, int, str]], guard_names: list[str], guards: dict) -> list[dict]:
    violations = []
    for name in guard_names:
        guard = guards.get(name)
        if guard is None:
            violations.append({"guard": name, "file": "", "line": 0, "rule": "unknown guard", "text": ""})
            continue
        globs = guard.get("files", ["**/*"])
        rules = [(rule["name"], re.compile(rule["pattern"])) for rule in guard.get("rules", [])]
        for path, line_no, text in lines:
            if not any(PurePosixPath(path).full_match(g) for g in globs):
                continue
            stripped = text.strip()
            if stripped.startswith("//") or stripped.startswith("*"):
                continue  # comments may legitimately mention newer syntax
            for rule_name, pattern in rules:
                if pattern.search(text):
                    violations.append({"guard": name, "file": path, "line": line_no,
                                       "rule": rule_name, "text": stripped})
    return violations
