"""Publish this machine's runs to the Code Foundry Insights artifact on claude.ai.

The CLI can't reach claude.ai, so it only prepares files. The /factory publish skill sends the batches this module
plans with the claude-artifacts `db_write` tool, then hands the returned versions back to the local publish record,
which the next build compares against. Each machine owns its own documents (`runs/<machine>--<run-id>`,
`machines/<machine>`), so two machines publishing to one artifact never touch each other's data.

Documents hold plain data, never markup: the page renders them with textContent. Saved PR state only, no live fetch.
"""
import hashlib
import json
import re
import socket
from pathlib import Path

from . import config, dashboard, insights
from .paths import factory_home
from .state import UNRESOLVED_OUTCOMES, all_runs, now_iso, pending_gate, read_events

SCHEMA = 1
PAGE = Path(__file__).resolve().parent / "static" / "insights-artifact.html"
BATCH_WRITES = 50  # db_write's limit on ops per call
BATCH_BYTES = 60_000  # the model copies each batch into db_write, so keep what it has to send small
SIZE_LIMIT = 60_000  # above this total, the skill asks before writing
TEXT_LIMIT = 2000  # characters per _text() string; doesn't bound a whole run against the 256 KiB document limit
LIST_LIMIT = 30
KINDS = ("personal", "work")


def publish_dir() -> Path:
    return factory_home() / "publish"


def settings_path() -> Path:
    return factory_home() / "publish.json"


def record_path() -> Path:
    return publish_dir() / "record.json"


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


def load_record() -> dict:
    """What this machine last wrote to the database. A record left under another machine name doesn't count."""
    data = _read_json(record_path())
    return data if isinstance(data, dict) and data.get("machine") == machine_id() else {}


def save_record(record: dict) -> dict:
    record_path().parent.mkdir(parents=True, exist_ok=True)
    record_path().write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def record_summary(record: dict) -> dict | None:
    """What the drift check compares with the database's machine document."""
    if not record:
        return None
    machine_doc = record["docs"].get(f"machines/{record['machine']}") or {}
    return {"version": machine_doc.get("version"), "published_at": record.get("published_at"),
            "docs": len(record["docs"])}


def doc_hash(doc: dict) -> str:
    """`published_at` is left out: it changes on every build."""
    content = {k: v for k, v in doc.items() if k != "published_at"}
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()


def _record_entry(doc: dict, version: int) -> dict:
    return {"hash": doc_hash(doc), "version": version, "missing_locally": bool(doc.get("missing_locally"))}


def record_written(batch: dict, versions: list[int]) -> dict:
    """Record a batch db_write accepted. `versions` are the ones it returned, in op order."""
    ops = batch["ops"]
    if len(ops) != len(versions):
        raise ValueError(f"{len(ops)} ops in the batch but {len(versions)} versions")
    machine = machine_id()
    record = load_record() or {"machine": machine, "published_at": None, "docs": {}}
    for op, version in zip(ops, versions):
        path, data = op["path"], op["data"]
        if op["op"] == "update":
            # Only ever the missing_locally mark, so the stored hash still describes the rest of the document.
            if path in record["docs"]:
                record["docs"][path].update(version=version, missing_locally=data["missing_locally"])
            continue
        if data.get("machine") != machine:
            continue
        record["docs"][path] = _record_entry(data, version)
        if path == f"machines/{machine}":
            record["published_at"] = data["published_at"]
    return save_record(record)


def rebuild_record(dump: dict, runs: list[dict] | None = None) -> dict:
    """Replace the record with what the database holds. `dump` is {"runs": [...], "machines": [...]} of small fields
    only, so the model never re-types a document: `id` and `version`, plus `updated_at` and `missing_locally` for a run
    and `published_at` for the machine."""
    machine = machine_id()
    docs = _run_docs(all_runs() if runs is None else runs, machine)
    record = {"machine": machine, "published_at": None, "docs": {}}
    for found in dump.get("runs") or []:
        if found["id"].startswith(f"{machine}--"):
            path = f"runs/{found['id']}"
            record["docs"][path] = _rebuilt_entry(found, docs.get(path))
    for found in dump.get("machines") or []:
        if found["id"] == machine:
            record["docs"][f"machines/{machine}"] = _rebuilt_entry(found, None)
            record["published_at"] = found.get("published_at")
    return save_record(record)


def _rebuilt_entry(found: dict, local: dict | None) -> dict:
    """With no hash, the next build re-sends the document, pinned to its version."""
    missing = bool(found.get("missing_locally"))
    is_current = bool(local) and not missing and local["updated_at"] == found.get("updated_at")
    return {"hash": doc_hash(local) if is_current else None, "version": found["version"], "missing_locally": missing}


def page_sha() -> str:
    return hashlib.sha256(PAGE.read_bytes()).hexdigest()[:16]


def status() -> dict:
    settings = load_settings()
    sha = page_sha()
    return {"machine": machine_id(settings), "kind": settings.get("kind") or "personal", "url": artifact_url(settings),
            "page": str(PAGE), "page_sha": sha, "page_changed": settings.get("page_sha") != sha,
            "record": record_summary(load_record())}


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


def _run_docs(runs: list[dict], machine: str) -> dict[str, dict]:
    prices = insights.load_prices()
    return {f"runs/{machine}--{doc_slug(run['run_id'])}":
            {**run_doc(run, read_events(run["run_id"]), machine, prices), "missing_locally": False}
            for run in runs}


def _is_published(doc: dict, entry: dict | None) -> bool:
    if not entry:
        return False
    return entry["hash"] == doc_hash(doc) and entry["missing_locally"] == bool(doc.get("missing_locally"))


def _write(op: str, path: str, data: dict, entry: dict | None) -> dict:
    """One db_write op. A document already in the database is pinned to its version."""
    write = {"op": op, "path": path, "data": data}
    return {**write, "ifVersion": entry["version"]} if entry else write


def _newly_missing(docs: dict[str, dict], published: dict[str, dict]) -> list[str]:
    return [path for path, entry in published.items()
            if path.startswith("runs/") and path not in docs and not entry["missing_locally"]]


def plan_writes(docs: dict[str, dict], record: dict) -> tuple[list[dict], int]:
    """(writes, unchanged). `docs` is keyed by "collection/doc_id". A run the record has but `docs` doesn't is only
    marked `missing_locally`. The machine doc goes last, and also whenever anything else is written: it carries the
    publish time."""
    published = record.get("docs") or {}
    runs = {path: doc for path, doc in docs.items() if path.startswith("runs/")}
    changed = {path: doc for path, doc in runs.items() if not _is_published(doc, published.get(path))}
    writes = [_write("set", path, doc, published.get(path)) for path, doc in changed.items()]
    writes += [_write("update", path, {"missing_locally": True}, published[path])
               for path in _newly_missing(docs, published)]
    unchanged = len(runs) - len(changed)
    for path in docs.keys() - runs.keys():
        if not writes and _is_published(docs[path], published.get(path)):
            unchanged += 1
            continue
        writes.append(_write("set", path, docs[path], published.get(path)))
    return writes, unchanged


def _size(write: dict) -> int:
    return len(json.dumps(write["data"]))


def chunk(writes: list[dict]) -> list[list[dict]]:
    """Batches for one db_write call each: at most BATCH_WRITES ops and about BATCH_BYTES of document content."""
    batches, current, size = [], [], 0
    for write in writes:
        n = _size(write)
        if current and (len(current) >= BATCH_WRITES or size + n > BATCH_BYTES):
            batches.append(current)
            current, size = [], 0
        current.append(write)
        size += n
    return batches + ([current] if current else [])


def _write_batches(writes: list[dict]) -> list[str]:
    out = publish_dir()
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("batch-*.json"):
        old.unlink()
    files = []
    for i, batch in enumerate(chunk(writes), 1):
        batch_file = out / f"batch-{i:02d}.json"
        # One op per line, so a whole batch fits in one Read.
        ops = ",\n".join(map(json.dumps, batch))
        batch_file.write_text(f'{{"ops": [\n{ops}\n]}}', encoding="utf-8")
        files.append(str(batch_file))
    return files


def build(record: dict | None = None, runs: list[dict] | None = None) -> dict:
    """Write the batches that bring the database up to date with this machine's runs. Runs the record has but this
    machine no longer does are kept, marked `missing_locally`. The record itself only changes once a write is
    confirmed (record_written)."""
    settings = load_settings()
    machine = machine_id(settings)
    record = load_record() if record is None else record
    runs = all_runs() if runs is None else runs
    docs = _run_docs(runs, machine)
    missing = [path for path in record.get("docs") or {} if path.startswith("runs/") and path not in docs]
    docs[f"machines/{machine}"] = {"schema": SCHEMA, "machine": machine, "kind": settings.get("kind") or "personal",
                                   "run_count": len(runs), "published_at": now_iso()}
    writes, unchanged = plan_writes(docs, record)
    size = sum(map(_size, writes))
    return {"machine": machine, "runs": len(runs), "writes": len(writes), "unchanged": unchanged,
            "missing_locally": len(missing), "bytes": size, "over_limit": size > SIZE_LIMIT,
            "batches": _write_batches(writes)}
