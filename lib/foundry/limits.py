"""Tell usage, budget and rate limits apart from ordinary agent errors. Deterministic: regexes only, no models.

A limit is classified from the error text an agent returned. When it says when the limit resets, as a unix epoch or
an ISO timestamp, that becomes `resets_at` (ISO UTC). Any other "resets ..." phrase is kept as `resets_hint`, because
reading local times like "3pm" right needs a time zone the text doesn't give.
"""
import re
from datetime import datetime, timezone

KINDS = ("usage", "budget", "rate")

# Checked in this order: a budget or usage message may also mention a rate, never the other way round.
PATTERNS = (
    ("budget", re.compile(r"spend(ing)? limit|budget (is )?exceeded|exceeded (your |the )?budget"
                          r"|credit balance is too low|insufficient_quota|quota exceeded", re.I)),
    ("usage", re.compile(r"usage limit reached|hit your( usage)? limit|\b(5-hour|5h|weekly) limit"
                         r"|claude ai usage limit reached", re.I)),
    ("rate", re.compile(r"rate_limit_error|rate limit|\b429\b.*too many requests|too many requests.*\b429\b"
                        r"|overloaded|API Error:? 529|status\D{0,10}529", re.I)),
)
EPOCH = re.compile(r"\|\s*(\d{10})\b|\b(?:resets?|reset at|until)\s*:?\s*(\d{10})\b", re.I)
ISO = re.compile(r"\b(?:resets?(?: at)?|until|retry after)\s*:?\s*"
                 r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", re.I)
HINT = re.compile(r"\bresets?\b[^.\n|]*", re.I)


def classify(message: str) -> dict | None:
    """{kind, resets_at, resets_hint} for a usage, budget or rate limit; None for anything else."""
    kind = _kind(message or "")
    if kind is None:
        return None
    resets_at = _resets_at(message)
    return {"kind": kind, "resets_at": resets_at, "resets_hint": None if resets_at else _resets_hint(message)}


def _kind(message: str) -> str | None:
    for kind, pattern in PATTERNS:
        if pattern.search(message):
            return kind
    return None


def _resets_at(message: str) -> str | None:
    return _from_epoch(message) or _from_iso(message)


def _from_epoch(message: str) -> str | None:
    match = EPOCH.search(message)
    if not match:
        return None
    seconds = int(match.group(1) or match.group(2))
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def _from_iso(message: str) -> str | None:
    match = ISO.search(message)
    if not match:
        return None
    try:
        parsed = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _resets_hint(message: str) -> str | None:
    match = HINT.search(message)
    return match.group(0).strip() if match else None
