"""Local approvals page (/) and live runs page (/runs): paused runs with Approve / Reject / Answer, served on 127.0.0.1 only.

It records decisions with state.record_decision, the same entry the terminal's resume writes.
A Claude session waiting on the run (factory-state wait) picks the decision up and resumes.
Nothing here decides a gate or merges; risk.gate still owns that.
"""
import hmac
import json
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import events, live, risk, state
from .dashboard import DEFAULT_LIMIT, _esc, _item, _steps, asset, dry_label, ext_link, icon, render, shell, source_link
from .paths import factory_home

EXTRA_CSS = asset("approvals.css")

MAX_BODY = 512 * 1024  # a result comment can be 64k characters, several bytes each once form-encoded


def ui_file():
    return factory_home() / "ui.json"


def _list(items, fmt=_esc) -> str:
    return "<ul>" + "".join(f"<li>{fmt(i)}</li>" for i in items) + "</ul>" if items else ""


def _touchpoint(tp) -> str:
    if not isinstance(tp, dict):
        return _esc(tp)
    text = f"{_esc(tp.get('kind', ''))}: {_esc(tp.get('what', ''))}"
    return f"<span class=done-x>{text}</span>" if tp.get("done") else text


def _section(title: str, content: str) -> str:
    return f"<details class=sec><summary>{title}</summary>{content}</details>"


IMPACT = {"very-low": "low", "low": "low", "medium": "medium", "high": "high"}


def _is_ci_failure_pause(run: dict, gate: dict) -> bool:
    stage = gate.get("stage") or run.get("stage")
    if stage == "verify":
        return True
    return stage in ("feedback", "ship") and (run.get("ci") or {}).get("status") in ("failed", "blocked")


def _stored_rating(run: dict, stage: str) -> tuple[str, str] | None:
    ratings = run.get("risk") or {}
    for source in (stage, "ship", "plan"):
        level = (ratings.get(source) or {}).get("level")
        if level in risk.LEVELS:
            return source, level
    return None


def decision_impact(run: dict, gate: dict) -> dict | None:
    """The one impact label a card shows; `level` is the stored rating it came from. Read-only."""
    stage = gate.get("stage") or run.get("stage")
    rating = _stored_rating(run, stage)
    ci_failure = _is_ci_failure_pause(run, gate)
    if not rating:
        return {"label": "medium", "level": None, "source": "CI failure"} if ci_failure else None
    source, level = rating
    shown = risk.max_level(level, "medium") if ci_failure else level
    return {"label": IMPACT[shown], "level": level, "source": source}


def _impact_title(impact: dict) -> str:
    if impact["level"] is None:
        return "no stored risk rating; at least medium for a CI failure"
    title = f"from the {impact['source']} risk rating: {impact['level']}"
    if IMPACT[impact["level"]] != impact["label"]:
        title += ", raised to at least medium for a CI failure"
    return title


def _impact_chip(impact: dict | None) -> str:
    if not impact:
        return ""
    label = _esc(impact["label"])
    return f"<span class='impact r-{label}' title='{_esc(_impact_title(impact))}'>{label} impact</span>"


def _header(run: dict, gate: dict, stage: str) -> str:
    source = run.get("source", {})
    pr = run.get("pr") or {}
    paused_at = gate.get("at") or run.get("updated_at") or ""
    pr_link = " " + ext_link(pr["url"], "PR ↗") if pr.get("url") else ""
    return (
        f"<header><h2>{_esc(source.get('id'))} · {_esc(source.get('title'))} {source_link(source)}{dry_label(run)}</h2>"
        f"<div class=meta><span class=chip>{_esc(stage)}</span> {_steps(run, stage)}"
        f" {_impact_chip(decision_impact(run, gate))}"
        f" <span>paused <time datetime='{_esc(paused_at)}'>{_esc(paused_at[:16].replace('T', ' '))}</time></span>"
        f"{pr_link}</div></header>")


def _why(gate: dict) -> str:
    return f"<div class=why><b>Why it paused:</b> {_esc(gate.get('why') or '') or 'Waiting for your decision.'}</div>"


def _done_count(touchpoints: list) -> int:
    return sum(1 for t in touchpoints if isinstance(t, dict) and t.get("done"))


def _glance(run: dict) -> str:
    files = (run.get("plan") or {}).get("files") or []
    touchpoints = run.get("touchpoints") or []
    placeholders = run.get("placeholders") or []
    unverified = run.get("unverified") or []
    concerns = (run.get("qa") or {}).get("concerns") or []
    counts = [
        (files, f"{len(files)} files", "chip"),
        (touchpoints, f"{_done_count(touchpoints)}/{len(touchpoints)} touchpoints done", "chip"),
        (placeholders, f"{len(placeholders)} placeholders", "chip warn"),
        (unverified, f"{len(unverified)} not verified", "chip warn"),
        (concerns, f"{len(concerns)} QA concerns", "chip warn"),
    ]
    items = "".join(f"<span class='{cls}'>{_esc(text)}</span>" for present, text, cls in counts if present)
    return f"<div class=glance>{items}</div>" if items else ""


def _last_ci_failure(run: dict) -> str:
    ci_runs = (run.get("ci") or {}).get("runs") or []
    if not ci_runs:
        return ""
    last = ci_runs[-1]
    link = " " + ext_link(last["url"], "CI run ↗") if last.get("url") else ""
    return f"{_esc(last.get('summary'))}{link}"


def _context(run: dict, gate: dict) -> str:
    stage = gate.get("stage") or run.get("stage")
    summary = (run.get("plan") or {}).get("summary")
    if stage == "plan" and summary:
        return f"<div class=context><b>Plan:</b> {_esc(summary)}</div>"
    if not _is_ci_failure_pause(run, gate):
        return ""
    failure = _last_ci_failure(run)
    return f"<div class=context><b>Last CI failure:</b> {failure}</div>" if failure else ""


def _terminal_commands(run: dict, gate: dict) -> str:
    run_id = run["run_id"]
    commands = [f"/factory resume {run_id} --approve"]
    if _is_ci_failure_pause(run, gate):
        commands += [f"/factory resume {run_id} --rerun-ci", f"/factory resume {run_id} --approve --skip-ci"]
    return "".join(f"<div class=cmd><code>{_esc(c)}</code>"
                   f"<button class=copy type=button data-copy='{_esc(c)}'>Copy</button></div>" for c in commands)


def _placeholder(p) -> str:
    return _esc(f"{p.get('file')}: {p.get('what')}") if isinstance(p, dict) else _esc(p)


def _detail_sections(run: dict, gate: dict, stage: str) -> list[str]:
    plan = run.get("plan") or {}
    reasons = gate.get("reasons") or ((run.get("risk") or {}).get(stage) or {}).get("reasons") or []
    touchpoints = run.get("touchpoints") or []
    files = plan.get("files") or []
    placeholders = run.get("placeholders") or []
    unverified = run.get("unverified") or []
    concerns = (run.get("qa") or {}).get("concerns") or []
    sections = [
        reasons and _section("Risk reasons", _list(reasons)),
        plan.get("steps") and _section("Plan steps", _list(plan["steps"])),
        touchpoints and _section(f"Touchpoints ({_done_count(touchpoints)}/{len(touchpoints)} done)",
                                 _list(touchpoints, _touchpoint)),
        files and _section(f"Files ({len(files)})", _list(files)),
        placeholders and _section(f"Placeholders ({len(placeholders)})", _list(placeholders, _placeholder)),
        unverified and _section(f"Not verified ({len(unverified)})", _list(unverified, _item)),
        concerns and _section(f"QA concerns ({len(concerns)})", _list(concerns, _item)),
        _section("Repo and run", f"<div>{_esc(Path(run.get('repo') or '').name)} · <code>{_esc(run['run_id'])}</code></div>"),
        _section("In the terminal", _terminal_commands(run, gate)),
    ]
    return [s for s in sections if s]


def _details(run: dict, gate: dict, stage: str) -> str:
    return f"<details class='sec more'><summary>More detail</summary>{''.join(_detail_sections(run, gate, stage))}</details>"


def _ship_blocked_note(run: dict, gate: dict) -> str:
    if (gate.get("stage") or run.get("stage")) != "ship":
        return ""
    blockers = []
    if run.get("placeholders"):
        blockers.append("the placeholders are filled")
    if (run.get("ci") or {}).get("status") in ("failed", "blocked"):
        blockers.append("CI is green (or use --approve --skip-ci in the terminal)")
    if not blockers:
        return ""
    return f"<p class=note>Approve will pause again until {_esc(' and '.join(blockers))}.</p>"


def _questions(run_id: str, questions: list) -> str:
    if not questions:
        return ""
    fields = "".join(f"<label for='{_esc(run_id)}-q{i}'>{_esc(q)}</label>"
                     f"<textarea id='{_esc(run_id)}-q{i}' name='answer_{i}' class=answer required></textarea>"
                     for i, q in enumerate(questions))
    return f"<h3>Questions <span class=progress aria-live=polite>0 of {len(questions)} answered</span></h3>{fields}"


def _close_checkbox(run: dict, partial: bool) -> str:
    if not state.can_close(run):
        return ""
    checked = "" if partial else " checked"
    return f"<label class=close><input type=checkbox name=close value=1{checked}> Close the issue too</label>"


def _delivery_fields(run: dict, gate: dict) -> str:
    """The exact text to be posted, editable. `draft_sha` makes a submit against an older draft fail."""
    if gate.get("stage") != "deliver":
        return ""
    field = f"{_esc(run['run_id'])}-result"
    partial = gate.get("outcome") != "complete"
    unmet = _list(gate.get("unmet") or []) or "<div>The result is inconclusive.</div>"
    warning = f"<div class=unmet><b>Partial result. Not met:</b>{unmet}</div>" if partial else ""
    return (
        f"<input type=hidden name=draft_sha value='{_esc(gate.get('sha256'))}'>"
        "<p class=note>An agent drafted this from untrusted input, so read all of it. "
        "The text in the box is what gets posted, plus a line naming the run.</p>"
        f"{warning}<label for='{field}'>Comment to post</label>"
        # the parser drops a newline right after <textarea>, so this one keeps the draft's own first newline
        f"<textarea id='{field}' name=result_text class=result rows=14 required>\n{_esc(gate.get('text'))}</textarea>"
        f"{_close_checkbox(run, partial)}")


def _approve_label(run: dict, gate: dict, questions: list) -> str:
    if questions:
        return "Submit answers and approve"
    if gate.get("stage") != "deliver":
        return "Approve"
    closes = state.can_close(run) and gate.get("outcome") == "complete"
    return "Approve, post and close" if closes else "Approve and post"


def _decision_form(run: dict, gate: dict, token: str) -> str:
    rid = run["run_id"]
    questions = state.gate_questions(run, gate)
    approve = _approve_label(run, gate, questions)
    note = (f"<label for='{_esc(rid)}-note'>Note (optional)</label>"
            f"<textarea id='{_esc(rid)}-note' name=note rows=2></textarea>")
    return (
        f"<form method=post action='/decide' class=decide data-questions='{len(questions)}'>"
        f"<input type=hidden name=token value='{_esc(token)}'>"
        f"<input type=hidden name=run_id value='{_esc(rid)}'>"
        f"{_questions(rid, questions)}{_delivery_fields(run, gate)}{_ship_blocked_note(run, gate)}"
        f"{_section('Add a note', note)}"
        f"<div class=actions><button class=approve name=decision value=approved>"
        f"{icon('approve')}<span class=label>{approve}</span></button>"
        f"<button class=reject name=decision value=rejected formnovalidate>{icon('reject')}<span class=label>Reject</span></button>"
        f"</div></form>")


def _card(run: dict, gate: dict, token: str) -> str:
    stage = gate.get("stage") or run.get("stage")
    return (f"<article class=card id='{_esc(run['run_id'])}' data-stage='{_esc(stage)}'>"
            f"{_header(run, gate, stage)}{_why(gate)}{_glance(run)}{_context(run, gate)}"
            f"{_details(run, gate, stage)}{_decision_form(run, gate, token)}</article>")


def render_page(token: str, flash: str = "") -> str:
    runs = state.all_runs()
    pending = [(r, g) for r in runs if (g := state.pending_gate(r))]
    stages = sorted({g.get("stage") or r.get("stage") for r, g in pending})
    chips = "".join(f"<button type=button class=chip-btn data-stage='{_esc(s)}' aria-pressed=false>{icon(s)}{_esc(s)}</button>"
                    for s in stages) if len(stages) > 1 else ""
    bar = (f"<div class=bar><span class=count>{len(pending)} waiting</span>{chips}</div>" if pending else "")
    cards = "".join(_card(r, g, token) for r, g in pending) or (
        "<div class='card empty'>Nothing is waiting on you. "
        f"<a href='/runs?token={_esc(token)}'>See all runs</a>.</div>")
    flash_html = (f"<div class=flash role=status>{_esc(flash)}"
                  "<button type=button class=dismiss aria-label=Dismiss>×</button></div>") if flash else ""
    lead = ("<p class=hint>Decisions here are the same as <code>/factory resume --approve</code> in the terminal; "
            "the first answer wins. The page refreshes for new pauses, but never while you're typing.</p>")
    body = f"<h2 class=page-title>Waiting on you ({len(pending)})</h2>{lead}{flash_html}{bar}<div class=cards>{cards}</div>"
    return shell("Approvals", "approvals", body, token, len(pending), EXTRA_CSS,
                 f"<script>{asset('approvals.js')}</script>", runs=runs)


def decide(form: dict, by: str = "user") -> str:
    """Apply a submitted form. Returns a message for the page; raises ValueError on bad input."""
    run_id = form.get("run_id", "")
    decision = form.get("decision", "")
    run = state.load(run_id)
    gate = state.pending_gate(run)
    questions = state.gate_questions(run, gate) if gate else []
    answers = None
    if decision == "approved" and questions:
        answers = {q: form.get(f"answer_{i}", "").strip() for i, q in enumerate(questions)}
        if not all(answers.values()):
            raise ValueError("answer every open question before approving")
    # parse_qsl drops blank fields, so a cleared box arrives as no field and must not fall back to the draft
    result_text = form.get("result_text", "") if gate and gate.get("stage") == "deliver" else None
    entry = state.record_decision(run_id, decision, by=by, via="ui",
                                  note=form.get("note", "").strip(), answers=answers, result_text=result_text,
                                  draft_sha=form.get("draft_sha"), close=form.get("close") == "1")
    events.emit(run_id, decision, entry["stage"] or "", {"via": "ui"})
    return f"{decision.capitalize()} {run_id}. The waiting Claude session will pick it up."


class Handler(BaseHTTPRequestHandler):
    token = ""
    port = 0

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    def _host_ok(self) -> bool:
        # Blocks DNS rebinding: only our own loopback names may address the server.
        return self.headers.get("Host", "") in (f"127.0.0.1:{self.port}", f"localhost:{self.port}")

    def _token_ok(self, given: str) -> bool:
        return bool(given) and hmac.compare_digest(given, self.token)

    def _send(self, status, body: str, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")  # no-referrer makes browsers post Origin: null, which the POST check rejects
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if url.path == "/health":
            return self._send(HTTPStatus.OK, '{"ok":true}', "application/json")
        if not self._host_ok() or not self._token_ok(query.get("token", "")):
            return self._send(HTTPStatus.FORBIDDEN, "Forbidden: open the link factory-dashboard --serve printed.")
        if url.path == "/runs":
            return self._send(HTTPStatus.OK, render(state.all_runs(), self.token, 0 if query.get("all") == "1" else DEFAULT_LIMIT))
        if url.path != "/":
            return self._send(HTTPStatus.NOT_FOUND, "Not found")
        self._send(HTTPStatus.OK, render_page(self.token, query.get("msg", "")))

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Too large")
        form = dict(urllib.parse.parse_qsl(self.rfile.read(length).decode()))
        origin = self.headers.get("Origin")
        if (not self._host_ok() or not self._token_ok(form.get("token", ""))
                or (origin and origin not in (f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"))):
            return self._send(HTTPStatus.FORBIDDEN, "Forbidden")
        if urllib.parse.urlsplit(self.path).path != "/decide":
            return self._send(HTTPStatus.NOT_FOUND, "Not found")
        try:
            msg = decide(form)
        except (ValueError, FileNotFoundError) as error:
            msg = f"Not recorded: {error}"
        target = "/?" + urllib.parse.urlencode({"token": self.token, "msg": msg})
        self._send(HTTPStatus.SEE_OTHER, "", extra={"Location": target})


def _existing() -> dict | None:
    """The already-running server, if ui.json points at one that answers."""
    try:
        info = json.loads(ui_file().read_text())
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=0.5) as sock:
            sock.sendall(b"GET /health HTTP/1.0\r\n\r\n")
            reply = b""
            while chunk := sock.recv(1024):  # headers and body can arrive in separate packets
                reply += chunk
            if b'"ok":true' in reply:
                return info
    except (OSError, ValueError, KeyError):
        pass
    return None


def _open(url: str) -> bool:
    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False


def _refresh_loop(interval: int = live.REFRESH_SECONDS) -> None:
    """Keep each open PR's live status fresh while the server runs. Read-only towards GitHub."""
    while True:
        try:
            live.refresh_all()
        except Exception as error:  # a bad run or a gh hiccup must not kill the loop
            print(f"factory-dashboard: live refresh failed: {error}", file=sys.stderr)
        time.sleep(interval)


def serve(port: int = 8765, open_browser: bool = False) -> int:
    if info := _existing():
        opened = _open(info["url"]) if open_browser else False
        print(json.dumps({"url": info["url"], "already_running": True, "opened": opened}))
        return 0
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    Handler.token, Handler.port = token, server.server_address[1]
    url = f"http://127.0.0.1:{Handler.port}/?token={token}"
    path = ui_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"url": url, "port": Handler.port}))
    path.chmod(0o600)  # the token is the only credential; keep it to this user
    threading.Thread(target=_refresh_loop, daemon=True, name="live-refresh").start()
    opened = _open(url) if open_browser else False  # the socket is bound, so the page loads
    print(json.dumps({"url": url, "already_running": False, "opened": opened}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        path.unlink(missing_ok=True)
        print("factory-dashboard: approvals server stopped", file=sys.stderr)
    return 0
