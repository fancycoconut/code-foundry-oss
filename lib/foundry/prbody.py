"""Merge the factory's report into a PR body without touching text other tools wrote.

With `pr.body = "keep"` the factory owns only the part between START and END. Everything else (for
example what a work automation sets when the PR opens) is kept byte for byte.
"""

START = "<!-- code-foundry:start -->"
END = "<!-- code-foundry:end -->"


def section(report: str) -> str:
    return f"{START}\n{report.strip()}\n{END}"


def merge(current: str, report: str) -> str:
    """`current` with its factory section replaced by `report`, or `report` appended below it."""
    wrapped = section(report)
    start = current.find(START)
    end = current.find(END, start + len(START)) if start != -1 else -1
    if start != -1 and end != -1:
        return current[:start] + wrapped + current[end + len(END):]
    kept = current.rstrip()
    return f"{kept}\n\n{wrapped}\n" if kept else f"{wrapped}\n"
