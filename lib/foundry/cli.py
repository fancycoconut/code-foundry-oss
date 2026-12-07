"""Entry points behind bin/factory-*. JSON on stdout, errors on stderr, non-zero exit on failure."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import config as cfg
from . import capture, ci, dashboard, events, feedback, guards, improve, insights, install, prbody, risk, screenshots, state, worktrees
from .paths import FOUNDRY_ROOT


def _print(payload) -> None:
    json.dump(payload, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")


def _parse_value(raw: str):
    """Values are JSON when they parse as JSON, plain strings otherwise."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _read_json(path: str):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _read_title(path: str) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def _add_terminal_answers(run: dict, key: str, entry, answers) -> None:
    """The terminal's counterpart to the approvals page: both record answers with state.add_answers."""
    if key != "gates" or not isinstance(entry, dict) or not entry.get("stage"):
        raise ValueError("--answers-file only goes with appending a gate entry, which needs a stage, to gates")
    if not isinstance(answers, dict) or not answers or not all(isinstance(a, str) for a in answers.values()):
        raise ValueError("--answers-file must hold a JSON object of question: answer")
    state.add_answers(run, entry, answers)


def _selected(current: dict, keys: list[str]):
    """The whole state for no keys, the raw value for one, {dotted key: value} for several."""
    if not keys:
        return current
    if len(keys) == 1:
        return cfg.get_path(current, keys[0])
    return {key: cfg.get_path(current, key) for key in keys}


def _list_entry(run: dict) -> dict:
    source = run.get("source") or {}
    return {**{key: run.get(key) for key in ("run_id", "repo", "stage", "status", "updated_at")},
            "source": {key: source.get(key) for key in ("type", "id", "title")},
            "followup_pending": bool((run.get("closeout") or {}).get("followup_pending"))}


def _absolute_repo(spelling: str) -> str:
    # a POSIX-style /c/x or /x is already absolute to state.same_checkout, even where os.path says otherwise
    path = os.path.expanduser(spelling)
    return path if path.startswith("/") else os.path.abspath(path)


def _matches(run: dict, statuses: list[str] | None, source_id: str | None, pr_number: int | None,
             delivered: bool, repo: str | None) -> bool:
    if delivered and not state.comment_posted(run):
        return False
    if statuses and run.get("status") not in statuses:
        return False
    if repo is not None and not state.same_checkout(run, repo):
        return False
    if source_id is not None and (run.get("source") or {}).get("id") != source_id:
        return False
    return pr_number is None or (run.get("pr") or {}).get("number") == pr_number


def _add_delivery_commands(commands) -> None:
    """A no-code run's deliver stage. None of these records an approval."""
    gate = commands.add_parser("deliver-gate", help="pause a no-code run on the exact text to be posted")
    gate.add_argument("run_id")
    gate.add_argument("--text-file", help="the user's edit of the draft (the planner's draft if omitted)")
    body = commands.add_parser("deliver-body", help="write the approved comment to a file")
    body.add_argument("run_id")
    body.add_argument("--out", required=True)
    posted = commands.add_parser("deliver-posted", help="is the approved comment already on the item?")
    posted.add_argument("run_id")
    posted.add_argument("--comments-file", required=True, help="JSON list of {author, body, url}")
    posted.add_argument("--account", required=True, help="the factory's own authenticated account")
    complete = commands.add_parser("deliver-complete", help="finish a no-code run once the approved delivery happened")
    complete.add_argument("run_id")


def _write_comment_body(run_id: str, out: str) -> dict:
    run = state.load(run_id)
    approved = state.approved_delivery(run)
    # bytes, so Windows doesn't turn the approved newlines into CRLF
    Path(out).write_bytes(state.comment_body(run, approved["text"]).encode())
    return {"file": out, "text_sha256": approved["text_sha256"], "close": approved["close"]}


def _find_posted(run_id: str, comments_file: str, account: str) -> dict:
    comments = json.loads(Path(comments_file).read_text(encoding="utf-8-sig"))
    if not isinstance(comments, list) or not all(isinstance(c, dict) for c in comments):
        raise ValueError("--comments-file must be a JSON list of objects")
    found = state.find_posted_comment(state.load(run_id), comments, account)
    return {"posted": found is not None, "url": found.get("url") if found else None}


def _complete_no_code(run_id: str) -> dict:
    result = state.complete_no_code(run_id)
    if state.load(run_id).get("dry_run"):
        for action in ["comment", "close"] if result["close"] else ["comment"]:
            events.emit(run_id, "skipped", "deliver", {"would": action})
    return result


def _delivery_command(args) -> dict:
    if args.cmd == "deliver-gate":
        edited = Path(args.text_file).read_text(encoding="utf-8-sig") if args.text_file else None
        return state.deliver_gate(args.run_id, edited)
    if args.cmd == "deliver-body":
        return _write_comment_body(args.run_id, args.out)
    if args.cmd == "deliver-posted":
        return _find_posted(args.run_id, args.comments_file, args.account)
    return _complete_no_code(args.run_id)


def _warn_on_skill_drift() -> None:
    drift = install.installed_skill_drift(FOUNDRY_ROOT)
    if not drift:
        return
    print(f"factory-config: warning: installed skills differ from {FOUNDRY_ROOT} "
          f"({len(drift)} files, e.g. {drift[0]}); run ./sync.sh", file=sys.stderr)


def config_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-config", description="Resolve layered config for a repo.")
    parser.add_argument("--repo", default=".", help="target repo path")
    parser.add_argument("key", nargs="?", help="dotted key, e.g. roles.builder (whole config if omitted)")
    args = parser.parse_args(argv)
    try:
        resolved = cfg.load_config(Path(args.repo))
    except cfg.ConfigError as error:
        print(f"factory-config: {error}", file=sys.stderr)
        return 1
    _print(cfg.get_path(resolved, args.key) if args.key else resolved)
    _warn_on_skill_drift()
    return 0


def state_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-state", description="Create, read and update run state.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    new = sub.add_parser("new")
    new.add_argument("--source", required=True)
    new.add_argument("--item", required=True)
    new.add_argument("--repo", required=True)
    new_title = new.add_mutually_exclusive_group()
    new_title.add_argument("--title", default="")
    new_title.add_argument("--title-file", help="read the title from this file, so ticket text never goes through a shell string")
    get = sub.add_parser("get")
    get.add_argument("run_id")
    get.add_argument("keys", nargs="*", metavar="key", help="dotted keys; several print {key: value}")
    for name in ("set", "append"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
        p.add_argument("key")
        value = p.add_mutually_exclusive_group(required=True)
        value.add_argument("value", nargs="?", help="JSON, or a plain string")
        value.add_argument("--value-file", help="read the value, as JSON, from this file, so agent text never goes through a shell string")
        if name == "append":
            p.add_argument("--answers-file", help="with gates: the user's answers, as a JSON {question: answer} file; "
                                                  "put on the entry and merged into <stage>.answers")
    listing = sub.add_parser("list")
    listing.add_argument("--status", action="append", help="repeat to match any of several")
    listing.add_argument("--source-id", help="e.g. #12 or PROJ-1")
    listing.add_argument("--repo", help="target repo path (relative paths resolve against the cwd); matches origin_repo, else repo; drops runs it can't place")
    listing.add_argument("--pr", type=int, help="PR number")
    listing.add_argument("--delivered", action="store_true", help="only runs whose result comment was posted")
    path = sub.add_parser("path")
    path.add_argument("run_id")
    wait = sub.add_parser("wait", help="block until a paused run's gate is decided (e.g. on the approvals page)")
    wait.add_argument("run_id")
    wait.add_argument("--timeout", type=float, default=0, help="seconds; 0 waits forever")
    wait.add_argument("--interval", type=float, default=2.0)
    limit = sub.add_parser("limit", help="record a usage, budget or rate limit an agent hit (exit 2 if it isn't one)")
    limit.add_argument("run_id")
    limit.add_argument("stage")
    limit.add_argument("--role", default="")
    message = limit.add_mutually_exclusive_group(required=True)
    message.add_argument("--message", help="the error text the agent returned")
    message.add_argument("--message-file", help="read the error text from this file, so it never goes through a shell string")
    followup = sub.add_parser("followup", help="record a follow-up item filed from this run (title dedupe across runs on the repo, capped)")
    followup.add_argument("run_id")
    title = followup.add_mutually_exclusive_group(required=True)
    title.add_argument("--title")
    title.add_argument("--title-file", help="read the title from this file, so agent text never goes through a shell string")
    followup.add_argument("--kind", required=True, choices=["finding", "pr-feedback"])
    followup.add_argument("--stage", required=True)
    followup.add_argument("--role", default="")
    followup.add_argument("--id", default="", help="the new item's id, e.g. #12 or PROJ-1")
    followup.add_argument("--url", default="")
    followup.add_argument("--max-per-run", type=int, required=True, help="config followups.max_per_run")
    followup.add_argument("--why-not-here", required=True, choices=list(state.WHY_NOT_HERE),
                          help="why it can't be fixed in this run (conventions, Boy scout rule)")
    followup.add_argument("--file", default="", help="the file the debt is in")
    followup.add_argument("--diff-files-file", help="file listing the run's changed (or planned) files, one per line; "
                          "an outside-diff follow-up in one of them comes back fix-here")
    followup.add_argument("--check", action="store_true", help="say whether it would be recorded and claim the title for 1h; run state is not written")
    abandon = sub.add_parser("abandon", help="give up on a run, with a reason kept for insights")
    abandon.add_argument("run_id")
    abandon.add_argument("--kind", required=True, choices=state.ABANDON_KINDS)
    note = abandon.add_mutually_exclusive_group()
    note.add_argument("--note", default="")
    note.add_argument("--note-file", help="read the note from this file, so user text never goes through a shell string")
    abandon.add_argument("--via", default="terminal", choices=["terminal", "ui"])
    abandon.add_argument("--force", action="store_true", help="abandon a run whose status is still running")
    restart = sub.add_parser("restart", help="bring an abandoned run back; its next PR is a new one")
    restart.add_argument("run_id")
    _add_delivery_commands(sub)
    args = parser.parse_args(argv)

    try:
        if args.cmd == "new":
            title = _read_title(args.title_file) if args.title_file else args.title
            _print(state.new_run(args.source, args.item, args.repo, title))
        elif args.cmd == "get":
            _print(_selected(state.load(args.run_id), args.keys))
        elif args.cmd in ("set", "append"):
            current = state.load(args.run_id)
            mutate = state.set_path if args.cmd == "set" else state.append_path
            value = _read_json(args.value_file) if args.value_file else _parse_value(args.value)
            if args.cmd == "append" and args.answers_file:
                _add_terminal_answers(current, args.key, value, _read_json(args.answers_file))
            mutate(current, args.key, value)
            state.save(current)
            appended = {"appended": value} if args.cmd == "append" else {}
            _print({"ok": True, "key": args.key, **appended})
        elif args.cmd == "list":
            _print([_list_entry(run) for run in state.all_runs()
                    if _matches(run, args.status, args.source_id, args.pr, args.delivered,
                              args.repo and _absolute_repo(args.repo))])
        elif args.cmd == "path":
            print(state.run_dir(args.run_id))
        elif args.cmd == "wait":
            decision = state.wait_for_decision(args.run_id, args.timeout, args.interval)
            if decision is None:
                print(f"factory-state: no decision on {args.run_id} yet", file=sys.stderr)
                return 3
            _print(decision)
        elif args.cmd == "limit":
            text = Path(args.message_file).read_text(encoding="utf-8") if args.message_file else args.message
            recorded = state.record_limit(args.run_id, args.stage, args.role, text)
            if recorded is None:
                print("factory-state: not a usage, budget or rate limit", file=sys.stderr)
                return 2
            _print(recorded)
        elif args.cmd == "followup":
            title = _read_title(args.title_file) if args.title_file else args.title
            entry = {"title": title, "kind": args.kind, "stage": args.stage, "role": args.role,
                     "id": args.id, "url": args.url, "status": "open",
                     "why_not_here": args.why_not_here, "file": args.file}
            diff_files = (Path(args.diff_files_file).read_text(encoding="utf-8").splitlines()
                          if args.diff_files_file else None)
            outcome = state.record_followup(args.run_id, entry, args.max_per_run, args.check, diff_files)
            if outcome["result"] == "recorded" and not args.check:
                events.emit(args.run_id, "followup created", args.stage, {k: entry[k] for k in ("title", "kind", "id", "url")})
            _print(outcome)
        elif args.cmd == "abandon":
            text = Path(args.note_file).read_text(encoding="utf-8") if args.note_file else args.note
            entry = state.abandon(args.run_id, args.kind, text, via=args.via, force=args.force)
            events.emit(args.run_id, "abandoned", entry["stage"] or "", {"kind": entry["kind"], "pr": entry["pr"]})
            _print(entry)
        elif args.cmd == "restart":
            result = state.restart_abandoned(args.run_id)
            events.emit(args.run_id, "restarted", result["stage"])
            _print(result)
        elif args.cmd.startswith("deliver-"):
            _print(_delivery_command(args))
    except (FileNotFoundError, FileExistsError, ValueError) as error:
        print(f"factory-state: {error}", file=sys.stderr)
        return 1
    return 0


def _with_factory_version(data):
    """Usage data stamped with the factory version installed now: stage files are read as each stage runs."""
    if not isinstance(data, dict) or "factory_version" in data or "skills_version" in data:
        return data
    version = install.installed_factory_version()
    return {**data, "factory_version": version} if version else data


def event_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-event", description="Append an event and fan out to sinks.")
    parser.add_argument("run_id")
    parser.add_argument("stage")
    parser.add_argument("kind", help="e.g. started, gate, ci-failed, ci-passed, finished, failed")
    payload = parser.add_mutually_exclusive_group()
    payload.add_argument("--data", default="{}", help="JSON object")
    payload.add_argument("--data-file", help="read the JSON object from this file, so agent text never goes through a shell string")
    parser.add_argument("--repo", help="repo path, to pick sinks from its config (default: jsonl+html)")
    args = parser.parse_args(argv)
    try:
        data = _read_json(args.data_file) if args.data_file else json.loads(args.data)
        if args.kind == "usage":
            data = _with_factory_version(data)
        sinks = ["jsonl", "html"]
        if args.repo:
            sinks = cfg.load_config(Path(args.repo)).get("observability", {}).get("sinks", sinks)
        _print(events.emit(args.run_id, args.kind, args.stage, data, sinks))
    except (OSError, ValueError, cfg.ConfigError) as error:
        print(f"factory-event: {error}", file=sys.stderr)
        return 1
    return 0


def risk_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-risk", description="Rate risk and decide the gate.")
    parser.add_argument("--repo", default=".")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--base", help="diff base ref (actual diff: base...HEAD + working tree)")
    source.add_argument("--files", nargs="+", help="predicted files (plan time)")
    source.add_argument("--no-code", action="store_true", help="rate a plan with a deliverable, which predicts no files")
    parser.add_argument("--item-type", default="")
    parser.add_argument("--priority", default="")
    parser.add_argument("--gate", choices=["plan", "ship"], help="also return the gate decision")
    parser.add_argument("--plan-level", choices=risk.LEVELS, help="plan-time level, to detect escalation")
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    try:
        conf = cfg.load_config(repo)
        files = risk.diff_stats(repo, args.base) if args.base else {f: 0 for f in args.files or []}
    except (cfg.ConfigError, subprocess.CalledProcessError) as error:
        print(f"factory-risk: {getattr(error, 'stderr', '') or error}", file=sys.stderr)
        return 1
    result = risk.assess(files, conf, {"type": args.item_type, "priority": args.priority}, repo,
                         predicted=args.base is None).as_dict()
    if args.gate:
        result["gate"] = risk.gate(conf, args.gate, result["level"], args.plan_level)
        result["approval_mode"] = conf.get("approval", {}).get("mode")
    _print(result)
    return 0


def guard_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-guard", description="Check added lines against syntax guards.")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", required=True)
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    try:
        conf = cfg.load_config(repo)
        lines = guards.added_lines(repo, args.base)
    except (cfg.ConfigError, subprocess.CalledProcessError) as error:
        print(f"factory-guard: {getattr(error, 'stderr', '') or error}", file=sys.stderr)
        return 2
    names = conf.get("build", {}).get("guards", [])
    violations = guards.check(lines, names, conf.get("guards", {}))
    _print({"guards": names, "violations": violations})
    return 1 if violations else 0


def _ci_pr_guard(args) -> int:
    try:
        result = ci.pr_guard(args.repo, args.pr)
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f"factory-ci: {error}", file=sys.stderr)
        return 2
    _print(result)
    return 0 if result["open"] else 1


def ci_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-ci",
                                     description="Classify CI failures the fixer can't fix, and guard pushes.")
    sub = parser.add_subparsers(dest="command", required=True)
    blocked = sub.add_parser("blocked", help="was CI blocked by billing or a spending limit?")
    blocked.add_argument("--text", help="check-run annotations or log text (stdin if omitted)")
    local = sub.add_parser("local", help="run [ci] local_command in the worktree when CI is blocked")
    local.add_argument("--repo", default=".")
    local.add_argument("--log", help="write the full output to this file and leave tail out of the result")
    guard = sub.add_parser("pr-guard", help="is the PR still open, and if not, which local commits did it miss?")
    guard.add_argument("--repo", default=".")
    guard.add_argument("--pr", type=int, required=True)
    args = parser.parse_args(argv)
    if args.command == "pr-guard":
        return _ci_pr_guard(args)
    if args.command == "local":
        try:
            section = cfg.load_config(Path(args.repo)).get("ci", {})
        except cfg.ConfigError as error:
            print(f"factory-ci: {error}", file=sys.stderr)
            return 2
        result = ci.run_local(args.repo, section.get("local_command", ""), int(section.get("local_timeout_seconds", 900)),
                              args.log)
        _print(result)
        return 1 if result["ran"] and not result["passed"] else 0
    text = args.text if args.text is not None else sys.stdin.read()
    found = ci.blocked_reason(text)
    _print({"blocked": found is not None, "kind": found and found["kind"], "message": found and found["message"]})
    return 0


def feedback_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-feedback", description="PR feedback still to be triaged.")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="the run's PR comments, filtered (read-only; bodies are untrusted data)")
    fetch.add_argument("run_id")
    args = parser.parse_args(argv)
    try:
        run = state.load(args.run_id)
        pr_url = (run.get("pr") or {}).get("url")
        if not pr_url:
            print(f"factory-feedback: run {args.run_id} has no pr", file=sys.stderr)
            return 2
        _print(feedback.collect(pr_url, (run.get("feedback") or {}).get("handled") or []))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"factory-feedback: {error}", file=sys.stderr)
        return 1
    return 0


def _screenshots_ui(args) -> int:
    repo = Path(args.repo)
    try:
        conf = cfg.load_config(repo)
        files = risk.diff_stats(repo, args.base)
    except (cfg.ConfigError, subprocess.CalledProcessError) as error:
        print(f"factory-screenshots: {getattr(error, 'stderr', '') or error}", file=sys.stderr)
        return 2
    _print({"enabled": screenshots.enabled(conf), "ui_files": screenshots.ui_files(files, screenshots.ui_patterns(conf))})
    return 0


def _screenshots_capture(args) -> int:
    try:
        _print({"written": capture.capture(Path(args.repo), Path(args.out))})
    except (RuntimeError, OSError) as error:
        print(f"factory-screenshots: {error}", file=sys.stderr)
        return 1
    return 0


def _screenshots_run(args) -> int:
    repo, tools, out = Path(args.repo), Path(args.tools), Path(args.out)
    try:
        conf = cfg.load_config(tools)
        ok, reason = screenshots.run_command(repo, tools, out, conf)
    except (cfg.ConfigError, OSError) as error:
        print(f"factory-screenshots: {screenshots.public_reason(str(error), repo, tools, out)}", file=sys.stderr)
        return 1
    _print({"ok": ok, "reason": reason})
    return 0 if ok else 1


def screenshots_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-screenshots", description="UI screenshot helpers.")
    sub = parser.add_subparsers(dest="command", required=True)
    ui = sub.add_parser("ui", help="are screenshots enabled, and which changed files are UI files?")
    ui.add_argument("--repo", default=".")
    ui.add_argument("--base", required=True)
    ui.set_defaults(handler=_screenshots_ui)
    shots = sub.add_parser("capture", help="screenshot the dashboard and approvals pages with made-up runs")
    shots.add_argument("--repo", default=".", help="checkout whose lib/ renders the pages")
    shots.add_argument("--out", required=True, help="directory for the PNGs")
    shots.set_defaults(handler=_screenshots_capture)
    run = sub.add_parser("run", help="run screenshots.command with its placeholders filled in")
    run.add_argument("--repo", required=True, help="checkout to run the command in")
    run.add_argument("--tools", required=True, help="checkout whose config is used, and {tools} in the command")
    run.add_argument("--out", required=True, help="{out} in the command")
    run.set_defaults(handler=_screenshots_run)
    args = parser.parse_args(argv)
    return args.handler(args)


def insights_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-insights",
                                     description="Run insights: lead time, gate waits, escalations and agent usage.")
    parser.add_argument("run_id", nargs="?", help="one run's metrics (summary over all runs if omitted)")
    parser.add_argument("--repo-name", help="only runs for this repo, e.g. code-foundry")
    parser.add_argument("--freeze", action="store_true", help="write the run's metrics snapshot (done runs only)")
    args = parser.parse_args(argv)
    if args.freeze and not args.run_id:
        parser.error("--freeze needs a run id")
    try:
        prices = insights.load_prices()
        if not args.run_id:
            metrics = insights.collect(repo_name=args.repo_name, prices=prices)
            _print({"summary": insights.summarize(metrics), "runs": metrics})
            return 0
        if args.freeze:
            _print(insights.freeze(args.run_id, prices))
            return 0
        run = state.load(args.run_id)
        if run.get("dry_run"):
            raise ValueError(f"run {args.run_id} is a dry run; dry runs are left out of insights")
        _print(insights.metrics_for(run, prices))
    except (FileNotFoundError, ValueError, cfg.ConfigError) as error:
        print(f"factory-insights: {error}", file=sys.stderr)
        return 1
    return 0


def improve_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-improve",
                                     description="Tuning suggestions for repo config and role prompts from past runs.")
    parser.add_argument("--repo-name", help="only runs for this repo, e.g. code-foundry")
    args = parser.parse_args(argv)
    try:
        _print(improve.suggest(repo_name=args.repo_name, prices=insights.load_prices()))
    except (FileNotFoundError, ValueError, cfg.ConfigError) as error:
        print(f"factory-improve: {error}", file=sys.stderr)
        return 1
    return 0


def dashboard_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-dashboard", description="Render the HTML dashboard.")
    parser.add_argument("--out", help="output file (default ~/.factory/dashboard.html)")
    parser.add_argument("--serve", action="store_true",
                        help="serve the approvals page on 127.0.0.1 (reuses a running server)")
    parser.add_argument("--port", type=int, default=8765, help="port for --serve (0 picks a free one)")
    parser.add_argument("--open", action="store_true", help="with --serve, also open the page in your browser")
    parser.add_argument("--refresh", action="store_true",
                        help="fetch live PR, CI and review status from GitHub (read-only) before rendering")
    parser.add_argument("--all", action="store_true",
                        help="list every run in the Runs table (default: those needing you plus the 100 most recent)")
    args = parser.parse_args(argv)
    if args.refresh:
        from . import live
        live.refresh_all()
    if args.serve:
        from . import approvals
        try:
            return approvals.serve(args.port, open_browser=args.open)
        except OSError as error:
            print(f"factory-dashboard: cannot serve on port {args.port}: {error}", file=sys.stderr)
            return 1
    print(dashboard.render_to_file(Path(args.out) if args.out else None, limit=0 if args.all else dashboard.DEFAULT_LIMIT))
    return 0

def _publish_status(publish, args) -> dict:
    return publish.status()


def _publish_config(publish, args) -> dict:
    publish.save_settings(url=args.url, machine=args.machine, kind=args.kind, page_sha=args.page_sha)
    return publish.status()


def _publish_build(publish, args) -> dict:
    return publish.build()


def _json_object(text: str, what: str) -> dict:
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{what} must be a JSON object")
    return data


def _written_versions(text: str | None) -> list[int]:
    if not text:
        raise ValueError("--written needs --versions")
    results = _json_object(text, "--versions").get("results")
    if not isinstance(results, list) or not all(isinstance(r, dict) and "version" in r for r in results):
        raise ValueError('--versions must look like {"results": [{"version": 1}]}')
    return [r["version"] for r in results]


def _publish_record(publish, args) -> dict:
    source = Path(args.written or args.rebuild)
    data = _json_object(source.read_text(encoding="utf-8"), str(source))
    if args.rebuild:
        return {"record": publish.record_summary(publish.rebuild_record(data))}
    record = publish.record_written(data, _written_versions(args.versions))
    return {"record": publish.record_summary(record)}


def publish_main(argv=None) -> int:
    from . import publish
    parser = argparse.ArgumentParser(prog="factory-publish",
                                     description="Prepare this machine's runs for the Code Foundry Insights artifact.")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="machine name, artifact URL and whether the page changed since it was published")
    status.set_defaults(handler=_publish_status)
    conf = sub.add_parser("config", help="save this machine's publish settings in ~/.factory/publish.json")
    conf.add_argument("--url", help="the artifact's claude.ai URL")
    conf.add_argument("--machine", help="this machine's name in the artifact (default: hostname)")
    conf.add_argument("--kind", choices=publish.KINDS, help="shown as 🏠 or 💼 next to the machine")
    conf.add_argument("--page-sha", help="record the page version just published")
    conf.set_defaults(handler=_publish_config)
    build = sub.add_parser("build", help="write the db_write batches for what changed since the last recorded publish")
    build.set_defaults(handler=_publish_build)
    record = sub.add_parser("record", help="save what the database holds in the local publish record")
    source = record.add_mutually_exclusive_group(required=True)
    source.add_argument("--written", help="batch file that db_write accepted")
    source.add_argument("--rebuild", help='JSON file of {"runs": [...], "machines": [...]} ids, versions and times from db_query')
    record.add_argument("--versions", help="with --written: the JSON db_write returned")
    record.set_defaults(handler=_publish_record)
    args = parser.parse_args(argv)
    try:
        _print(args.handler(publish, args))
    except (OSError, ValueError, KeyError, cfg.ConfigError) as error:
        print(f"factory-publish: {error}", file=sys.stderr)
        return 1
    return 0


def pr_body_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-pr-body",
                                     description="Put the factory's report into a PR body, keeping text it didn't write.")
    sub = parser.add_subparsers(dest="command", required=True)
    merge = sub.add_parser("merge", help="replace the factory section of --current with --report, or append it")
    merge.add_argument("--current", help="file holding the PR's body now (omit for a new PR)")
    merge.add_argument("--report", required=True, help="file holding the factory's report")
    merge.add_argument("--out", required=True, help="file to write the merged body to")
    args = parser.parse_args(argv)
    try:
        current = Path(args.current).read_text(encoding="utf-8") if args.current else ""
        merged = prbody.merge(current, Path(args.report).read_text(encoding="utf-8"))
        Path(args.out).write_text(merged, encoding="utf-8")
    except OSError as error:
        print(f"factory-pr-body: {error}", file=sys.stderr)
        return 1
    _print({"out": args.out, "changed": merged != current})
    return 0


def worktree_main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="factory-worktree", description="Worktree directory helpers.")
    sub = parser.add_subparsers(dest="command", required=True)
    tidy = sub.add_parser("tidy", help="delete a leftover worktree directory (no .git) under ~/.factory/worktrees")
    tidy.add_argument("path")
    args = parser.parse_args(argv)
    try:
        _print({"removed": worktrees.tidy_leftover(args.path)})
    except (ValueError, OSError) as error:
        print(f"factory-worktree: {error}", file=sys.stderr)
        return 1
    return 0
