"""Publish this machine's runs to the Code Foundry Insights artifact on claude.ai.

The CLI can't reach claude.ai, so it only prepares files. The /factory publish skill reads what's already in the
artifact's database, hands the document versions back here, and writes the batches this module plans with the
ArtifactData tool. Each machine owns its own documents (`runs/<machine>--<run-id>`, `machines/<machine>`), so two
machines publishing to one artifact never touch each other's data.

Documents hold plain data, never markup: the page renders them with textContent. Saved PR state only, no live fetch.
"""
import hashlib
import json
import re
import shutil
import socket
from pathlib import Path

from . import config, dashboard, insights
from .paths import factory_home
from .state import UNRESOLVED_OUTCOMES, all_runs, now_iso, pending_gate, read_events

SCHEMA = 1
PAGE = Path(__file__).resolve().parent / "static" / "insights-artifact.html"
BATCH_WRITES = 50  # ArtifactData batch limit
BATCH_BYTES = 900_000  # document size per batch, as chunk() measures it; see there for what it assumes
TEXT_LIMIT = 2000  # characters per _text() string; doesn't bound a whole run against the 256 KiB document limit
LIST_LIMIT = 30
KINDS = ("personal", "work")


def publish_dir() -> Path:
    return factory_home() / "publish"


def settings_path() -> Path:
    return factory_home() / "publish.json"


def doc_slug(text: str) -> str:
    """A database path segment: letters, digits, `.`, `_` and `-` only."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")[:80] or "machine"


def load_settings() -> dict:
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(**changes) -> dict:
    data = {**load_settings(), **{k: v for k, v in changes.items() if v is not None}}
    if data.get("kind") not in (None, *KINDS):
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


def machine_id(settings: dict | None = None) -> str:
    settings = load_settings() if settings is None else settings
    return doc_slug(settings.get("machine") or socket.gethostname().lower())


def artifact_url(settings: dict | None = None, defaults: dict | None = None) -> str | None:
    """This machine's own setting first, then `[publish] artifact_url` in defaults.toml, which every machine shares."""
    settings = load_settings() if settings is None else settings
    defaults = config.load_defaults() if defaults is None else defaults
    return settings.get("url") or (defaults.get("publish") or {}).get("artifact_url") or None


def page_sha() -> str:
    return hashlib.sha256(PAGE.read_bytes()).hexdigest()[:16]


def status() -> dict:
    settings = load_settings()
    sha = page_sha()
    return {"machine": machine_id(settings), "kind": settings.get("kind") or "personal", "url": artifact_url(settings),
            "page": str(PAGE), "page_sha": sha, "page_changed": settings.get("page_sha") != sha}


def _text(value) -> str:
    text = "" if value is None else str(value)
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT - 1] + "…"


def _url(value) -> str:
    return value if isinstance(value, str) and value.startswith("https://") else ""


def _items(values, fmt=_text) -> list:
    return [fmt(v) for v in (values or [])][-LIST_LIMIT:]


def _thing(value) -> str:
    if isinstance(value, dict):
        what = value.get("what") or value.get("summary") or value.get("file") or ""
        where = value.get("file") or value.get("kind") if value.get("what") or value.get("summary") else ""
        return _text(f"{where}: {what}" if where else what)
    return _text(value)


def _metrics(run: dict, prices: dict) -> dict | None:
    if run.get("dry_run"):
        return None
    m = insights.metrics_for(run, prices)
    usage = m.get("usage") or {}
    keep = ("finished_at", "lead_time_seconds", "stage_seconds", "gate_wait_seconds", "limited_seconds", "limit_hits",
            "pauses", "plan_level", "ship_level", "escalated", "outcome")
    return {**{k: m.get(k) for k in keep},
            **{k: usage.get(k) for k in ("agents", "tokens", "tool_uses", "unmeasured", "cost_usd", "cost_basis")},
            "by_factory_version": _by_factory_version(usage.get("by_factory_version"))}


def _by_factory_version(split) -> dict:
    """Versions are cut to 40 chars, so two can share a key: sum them rather than overwrite."""
    merged: dict = {}
    for version, b in (split or {}).items():
        slot = merged.setdefault(_text(version)[:40], {"agents": 0, "tokens": 0})
        for k in slot:
            slot[k] += b.get(k) or 0
    return merged


def run_doc(run: dict, events: list[dict], machine: str, prices: dict) -> dict:
    """Everything the page shows for one run, as plain data. Uses saved PR state only: no live fetch."""
    lv = {}
    source = run.get("source") or {}
    risk = run.get("risk") or {}
    ci = run.get("ci") or {}
    pr = run.get("pr") or {}
    plan = run.get("plan") or {}
    findings = [f for f in (run.get("review") or {}).get("findings") or [] if isinstance(f, dict)]
    fb = run.get("feedback") or {}
    worktree = dashboard.has_worktree(run)
    gave_up = run.get("abandoned") if run.get("status") == "abandoned" else None
    return {
        "schema": SCHEMA,
        "machine": machine,
        "run_id": run["run_id"],
        "item": _text(source.get("id") or run["run_id"]),
        "title": _text(source.get("title")),
        "source_type": source.get("type") or "",
        "source_url": _url(source.get("url")),
        "repo": dashboard._repo_name(run),
        "branch": _text(run.get("branch")),
        "stage": run.get("stage") or "",
        "status": run.get("status") or "",
        "dry_run": bool(run.get("dry_run")),
        "no_code": dashboard.is_no_code(run),
        "risk_plan": (risk.get("plan") or {}).get("level"),
        "risk_ship": (risk.get("ship") or {}).get("level"),
        "risk_reasons": _items((risk.get("ship") or risk.get("plan") or {}).get("reasons")),
        "ci_status": ci.get("status") or "",
        "ci_loops": ci.get("loops", 0) if isinstance(ci.get("loops"), int) else 0,
        "ci_runs": [{"result": _text(r.get("conclusion") or r.get("status") or "?"), "url": _url(r.get("url")),
                     "summary": _text(r.get("summary"))} for r in (ci.get("runs") or [])[-5:] if isinstance(r, dict)],
        "pr_url": _url(pr.get("url")),
        "pr_state": dashboard.pr_state(run, lv),
        "created_at": run.get("created_at") or "",
        "updated_at": run.get("updated_at") or "",
        "attention": [{"key": k, "label": _text(label)} for k, label in dashboard.attention(run, lv)],
        "waiting": bool(pending_gate(run)),
        "worktree": worktree,
        "cleaned": run.get("status") == "done" and not worktree,
        "cleanable": dashboard.cleanable(run, lv),
        "plan_summary": _text(plan.get("summary")),
        "plan_steps": _items(plan.get("steps")),
        "touchpoints": [{"text": _thing(t), "done": bool(isinstance(t, dict) and t.get("done"))}
                        for t in (run.get("touchpoints") or [])][-LIST_LIMIT:],
        "unverified": _items(run.get("unverified"), _thing),
        "qa_concerns": _items((run.get("qa") or {}).get("concerns"), _thing),
        "placeholders": _items(run.get("placeholders"), _thing),
        "findings": len(findings),
        "open_findings": _items([f for f in findings if f.get("outcome") in UNRESOLVED_OUTCOMES],
                                lambda f: _text(f"{f.get('file', '')}:{f.get('line', '')} {f.get('summary', '')}")),
        "followups": [{"label": _text(f.get("id") or f.get("title")), "url": _url(f.get("url")),
                       "kind": _text(f.get("kind")), "title": _text(f.get("title"))}
                      for f in run.get("followups") or [] if isinstance(f, dict)][-LIST_LIMIT:],
        "feedback": [{"round": i.get("round") or 1, "kind": _text(i.get("kind")), "outcome": _text(i.get("outcome")),
                      "where": _text(f"{Path(i['path']).name}:{i.get('line') or ''}" if i.get("path") else "PR comment"),
                      "url": _url(i.get("url")), "summary": _text(i.get("summary"))}
                     for i in fb.get("items") or [] if isinstance(i, dict)][-LIST_LIMIT:],
        "timeline": dashboard.timeline(events),
        "pauses": [{"stage": _text(g.get("stage")), "why": _text(g.get("why"))} for g in dashboard.pauses(run)][-5:],
        "abandoned": {"kind": _text(gave_up.get("kind")), "note": _text(gave_up.get("note")),
                      "stage": _text(gave_up.get("stage")), "at": _text(gave_up.get("at"))}
        if isinstance(gave_up, dict) else None,
        "metrics": _metrics(run, prices),
    }


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def plan_writes(docs: dict[str, dict], remote: dict[str, dict], versions: dict[str, int]) -> tuple[list[dict], int]:
    """(writes, unchanged). `docs` and `remote` are keyed by "collection/doc_id"; a doc already in the database is
    pinned to its version, and one that hasn't changed is left out. The machine doc always changes: it carries the
    publish time."""
    writes, unchanged = [], 0
    for path, doc in docs.items():
        if doc == remote.get(path):
            unchanged += 1
            continue
        collection, doc_id = path.split("/", 1)
        write = {"op": "set", "collection": collection, "doc_id": doc_id, "data": doc}
        if path in remote and path not in versions:
            raise ValueError(f"{path} is already in the artifact but has no version in --versions")
        if path in versions:
            write["if_version"] = versions[path]
        writes.append(write)
    return writes, unchanged


def chunk(writes: list[dict]) -> list[list[dict]]:
    """Batches of at most BATCH_WRITES writes and about BATCH_BYTES of serialized document content each.

    Size is measured from write["data"]. build() only writes files: each batch entry carries a file_path instead,
    and the /factory publish skill passes the entries to ArtifactData. The tool's documentation caps the
    "whole batch body" at 1 MiB and says file_path content "is sent as the document", so documents are counted
    toward it, as default json.dumps. That is conservative only if the server re-serializes each document no larger;
    the files build() writes (indent=1, CRLF on Windows) can be larger. Whether the server counts file_path content
    toward the limit is untested: if it doesn't, this sizing is stricter than needed."""
    batches, current, size = [], [], 0
    for write in writes:
        n = len(json.dumps(write["data"]))
        if current and (len(current) >= BATCH_WRITES or size + n > BATCH_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append(write)
        size += n
    return batches + ([current] if current else [])


def _remote_docs(remote_dir: Path | None, machine: str) -> dict[str, dict]:
    """What the database already holds for this machine, from an ArtifactData read saved with out_dir."""
    found = {}
    if not remote_dir:
        return found
    for collection in ("runs", "machines"):
        for path in sorted((remote_dir / collection).glob("*.json")):
            doc = _read_json(path)
            if isinstance(doc, dict) and doc.get("machine") == machine:
                found[f"{collection}/{path.stem}"] = doc
    return found


def build(remote_dir: Path | None = None, versions: dict[str, int] | None = None,
          runs: list[dict] | None = None) -> dict:
    """Write this machine's documents and the batches that store them. Runs the database has but this machine
    no longer does are kept, marked `missing_locally`."""
    settings = load_settings()
    machine = machine_id(settings)
    runs = all_runs() if runs is None else runs
    prices = insights.load_prices()
    stamp = now_iso()
    docs = {}
    for run in runs:
        docs[f"runs/{machine}--{doc_slug(run['run_id'])}"] = {**run_doc(run, read_events(run["run_id"]), machine, prices),
                                                             "missing_locally": False}
    remote = _remote_docs(remote_dir, machine)
    missing = [path for path in remote if path.startswith("runs/") and path not in docs]
    for path in missing:
        if not remote[path].get("missing_locally"):
            docs[path] = {**remote[path], "missing_locally": True}
    docs[f"machines/{machine}"] = {"schema": SCHEMA, "machine": machine, "kind": settings.get("kind") or "personal",
                                   "run_count": len(runs), "published_at": stamp}
    writes, unchanged = plan_writes(docs, remote, versions or {})

    out = publish_dir()
    shutil.rmtree(out / "docs", ignore_errors=True)
    for old in out.glob("batch-*.json"):
        old.unlink()
    batch_files = []
    for i, batch in enumerate(chunk(writes), 1):
        entries = []
        for write in batch:
            doc_file = out / "docs" / write["collection"] / f"{write['doc_id']}.json"
            doc_file.parent.mkdir(parents=True, exist_ok=True)
            doc_file.write_text(json.dumps(write.pop("data"), indent=1), encoding="utf-8")
            entries.append({**write, "file_path": str(doc_file)})
        batch_file = out / f"batch-{i:02d}.json"
        batch_file.write_text(json.dumps({"writes": entries}, indent=1), encoding="utf-8")
        batch_files.append(str(batch_file))
    return {"machine": machine, "runs": len(runs), "writes": len(writes), "unchanged": unchanged,
            "missing_locally": len(missing),
            "batches": batch_files}
