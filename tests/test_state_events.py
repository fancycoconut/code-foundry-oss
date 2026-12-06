import contextlib
import io
import json
import os
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, dashboard, events, insights, state


class SkillsVersionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="foundry-test-")
        self.addCleanup(scratch.cleanup)
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": scratch.name, "CLAUDE_SKILLS_DIR": scratch.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.version_file = Path(scratch.name) / ".factory-source-version"
        self.version_file.write_text("abc123\n", encoding="utf-8")

    def new_run_id(self) -> str:
        return state.new_run("jira", "PROJ-1", "/repo")["run_id"]

    def emitted_data(self, run_id: str, kind: str, data: str = '{"role": "builder"}') -> dict:
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(dashboard, "render_to_file"):
            self.assertEqual(cli.event_main([run_id, "build", kind, "--data", data]), 0)
        return json.loads(out.getvalue())["data"]

    def test_new_run_records_the_installed_factory_version(self):
        self.assertEqual(state.load(self.new_run_id())["factory_version"], "abc123")

    def test_usage_event_gets_the_version_installed_now_not_the_runs(self):
        run_id = self.new_run_id()
        self.version_file.write_text("def456\n", encoding="utf-8")
        self.assertEqual(self.emitted_data(run_id, "usage"), {"role": "builder", "factory_version": "def456"})
        self.assertEqual(state.load(run_id)["factory_version"], "abc123")

    def test_usage_event_omits_an_unreadable_version_despite_the_runs(self):
        run_id = self.new_run_id()
        self.version_file.unlink()
        self.assertEqual(self.emitted_data(run_id, "usage"), {"role": "builder"})

    def test_other_events_are_unchanged(self):
        self.assertEqual(self.emitted_data(self.new_run_id(), "finished"), {"role": "builder"})

    def test_explicit_version_in_data_is_kept(self):
        data = self.emitted_data(self.new_run_id(), "usage", '{"skills_version": "mine"}')
        self.assertEqual(data, {"skills_version": "mine"})

    def test_explicit_factory_version_in_data_is_kept(self):
        data = self.emitted_data(self.new_run_id(), "usage", '{"factory_version": "mine"}')
        self.assertEqual(data, {"factory_version": "mine"})


class StateTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_set_append_roundtrip(self):
        run = state.new_run("jira", "PROJ-123", "/repo", "Order sort")
        self.assertTrue(run["run_id"].startswith("proj-123-"))
        loaded = state.load(run["run_id"])
        state.set_path(loaded, "risk.plan", {"level": "low"})
        state.append_path(loaded, "unverified", "tests not run on macOS")
        state.save(loaded)
        again = state.load(run["run_id"])
        self.assertEqual(again["risk"]["plan"]["level"], "low")
        self.assertEqual(again["unverified"], ["tests not run on macOS"])

    def test_dry_run_delivery_logs_what_it_skipped(self):
        run = state.new_run("github-issues", "#9", "/repo")
        run.update(stage="deliver", dry_run=True, plan={"no_code": True, "deliverable": {
            "kind": "comment", "text": "Done.", "outcome": "complete"}})
        state.save(run)
        gate = state.deliver_gate(run["run_id"])
        state.record_decision(run["run_id"], "approved", by="user", via="ui", draft_sha=gate["sha256"], close=True)
        run = state.load(run["run_id"])
        run["status"] = "running"
        state.save(run)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.state_main(["deliver-complete", run["run_id"]]), 0)
        self.assertEqual([(e["stage"], e["kind"], e["data"]) for e in state.read_events(run["run_id"])],
                         [("deliver", "skipped", {"would": "comment"}), ("deliver", "skipped", {"would": "close"})])
        self.assertNotIn("delivery", state.load(run["run_id"]))

    def test_seconds_between_is_zero_for_missing_or_bad_timestamps(self):
        self.assertEqual(state.seconds_between("2026-01-01T10:00:00+00:00", "2026-01-01T11:30:05+00:00"), 5405)
        self.assertEqual(state.seconds_between(None, "2026-01-01T10:00:00+00:00"), 0)
        self.assertEqual(state.seconds_between("nope", "2026-01-01T10:00:00+00:00"), 0)

    def test_run_ids_cannot_escape_runs_dir(self):
        for bad in ("../x", "a/b", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                state.run_dir(bad)

    def test_corrupt_state_is_skipped_by_all_runs(self):
        good = state.new_run("github-issues", "#3", "/repo")
        bad_dir = Path(self.home) / "runs" / "broken"
        bad_dir.mkdir(parents=True)
        (bad_dir / "state.json").write_text("{not json")
        self.assertEqual([r["run_id"] for r in state.all_runs()], [good["run_id"]])

    def test_emit_appends_jsonl_and_renders_html(self):
        run = state.new_run("jira", "PROJ-1", "/repo", "<script>alert(1)</script>")
        events.emit(run["run_id"], "started", "plan", {"x": 1}, sinks=["jsonl", "html"])
        events.emit(run["run_id"], "finished", "plan", sinks=["jsonl"])
        lines = (state.run_dir(run["run_id"]) / "events.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["kind"] for line in lines], ["started", "finished"])
        page = (Path(self.home) / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("PROJ-1", page)
        self.assertNotIn("<script>alert(1)</script>", page)  # titles come from tickets: escape them

    def test_new_run_has_no_followups(self):
        self.assertEqual(state.new_run("jira", "PROJ-5", "/repo")["followups"], [])

    def test_followup_cli_reads_the_title_from_a_file(self):
        run_id = state.new_run("jira", "PROJ-7", "/repo")["run_id"]
        title_file = Path(self.home) / "title.txt"
        title_file.write_text("$(touch pwned) `x` \"q\"\n", encoding="utf-8")
        with mock.patch("sys.stdout"):
            code = cli.state_main(["followup", run_id, "--title-file", str(title_file), "--kind", "finding",
                                   "--stage", "verify", "--max-per-run", "3", "--why-not-here", "decision"])
        self.assertEqual(code, 0)
        self.assertEqual(state.load(run_id)["followups"][0]["title"], '$(touch pwned) `x` "q"')

    def test_followup_is_recorded_once_per_title_and_capped(self):
        run_id = state.new_run("jira", "PROJ-6", "/repo")["run_id"]
        entry = {"title": "Remove dead flag", "kind": "finding", "stage": "verify", "role": "reviewer",
                 "id": "#9", "url": "https://github.com/o/r/issues/9", "status": "open"}
        self.assertEqual(state.record_followup(run_id, entry, 2, check_only=True)["result"], "recorded")
        self.assertEqual(state.load(run_id)["followups"], [])
        self.assertEqual(state.record_followup(run_id, entry, 2)["result"], "recorded")
        self.assertEqual(state.record_followup(run_id, {**entry, "title": "  remove DEAD flag "}, 2)["result"], "duplicate")
        self.assertEqual(state.record_followup(run_id, {**entry, "title": "Second"}, 2)["result"], "recorded")
        self.assertEqual(state.record_followup(run_id, {**entry, "title": "Third"}, 2)["result"], "capped")
        self.assertEqual([f["title"] for f in state.load(run_id)["followups"]], ["Remove dead flag", "Second"])
        self.assertIn("created_at", state.load(run_id)["followups"][0])

    def test_followup_in_a_touched_file_is_fixed_here_not_filed(self):
        run_id = state.new_run("jira", "PROJ-8", "/repo")["run_id"]
        entry = {"title": "Rename helper", "file": "./src/a.py", "why_not_here": "outside-diff"}
        self.assertEqual(state.record_followup(run_id, entry, 5, diff_files=["src/a.py"])["result"], "fix-here")
        self.assertEqual(state.load(run_id)["followups"], [])
        self.assertEqual(state.record_followup(run_id, entry, 5, diff_files=["src/b.py"])["result"], "recorded")

    def test_followup_with_a_real_exception_is_filed_even_in_a_touched_file(self):
        run_id = state.new_run("jira", "PROJ-9", "/repo")["run_id"]
        entry = {"title": "Version the endpoint", "file": "src/a.py", "why_not_here": "public-api"}
        self.assertEqual(state.record_followup(run_id, entry, 5, diff_files=["src/a.py"])["result"], "recorded")

    def test_followup_with_an_unknown_reason_is_fixed_here(self):
        run_id = state.new_run("jira", "PROJ-10", "/repo")["run_id"]
        self.assertEqual(state.record_followup(run_id, {"title": "X", "why_not_here": "out of scope"}, 5)["result"],
                         "fix-here")

    def test_followup_cli_reports_fix_here_for_a_touched_file(self):
        run_id = state.new_run("jira", "PROJ-11", "/repo")["run_id"]
        diff = Path(self.home) / "diff.txt"
        diff.write_text("src/a.py\nsrc/b.py\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.state_main(["followup", run_id, "--title", "Tidy", "--kind", "finding", "--stage", "verify",
                                   "--max-per-run", "3", "--why-not-here", "outside-diff", "--file", "src/b.py",
                                   "--diff-files-file", str(diff)])
        self.assertEqual((code, json.loads(out.getvalue())["result"]), (0, "fix-here"))
        self.assertEqual(state.load(run_id)["followups"], [])

    def run_on(self, item: str, origin: str = "/origin") -> str:
        run = state.new_run("jira", item, f"/worktrees/{item}")
        run["origin_repo"] = origin
        state.save(run)
        return run["run_id"]

    def follow_up(self, run_id: str, title: str = "Remove dead flag", check_only: bool = False, **fields) -> str:
        return state.record_followup(run_id, {"title": title, **fields}, 5, check_only)["result"]

    def claim_files(self) -> list[Path]:
        return sorted(Path(self.home).glob("followups/*/*.json"))

    def age_claim(self, path: Path, seconds: int) -> None:
        claim = json.loads(path.read_text())
        claim["created_at"] = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        path.write_text(json.dumps(claim))

    def claim_owners(self) -> list[str]:
        return [json.loads(path.read_text())["run_id"] for path in self.claim_files()]

    def test_followup_title_claimed_by_another_run_is_a_duplicate(self):
        first, second = self.run_on("PROJ-1"), self.run_on("PROJ-2")
        self.assertEqual(self.follow_up(first, check_only=True), "recorded")
        for check_only in (True, False):
            with self.subTest(check_only=check_only):
                self.assertEqual(self.follow_up(second, check_only=check_only), "duplicate")
        self.assertEqual(state.load(second)["followups"], [])

    def test_created_followup_is_recorded_even_when_the_claim_is_lost(self):
        first, second = self.run_on("PROJ-1"), self.run_on("PROJ-2")
        self.follow_up(first, check_only=True)
        self.assertEqual(self.follow_up(second, check_only=True, id="#9"), "duplicate")
        self.assertEqual(self.follow_up(second, id="#9"), "recorded")
        self.assertEqual([f["id"] for f in state.load(second)["followups"]], ["#9"])
        self.assertEqual(self.claim_owners(), [first])

    def test_followup_claims_are_scoped_to_the_repo(self):
        self.follow_up(self.run_on("PROJ-1"))
        self.assertEqual(self.follow_up(self.run_on("PROJ-2", "/other")), "recorded")

    def test_followup_check_then_record_in_one_run(self):
        run_id = self.run_on("PROJ-1")
        self.assertEqual(self.follow_up(run_id, check_only=True), "recorded")
        self.assertEqual(self.follow_up(run_id), "recorded")
        self.assertEqual(self.claim_owners(), [run_id])

    def test_followup_claim_ignores_title_case_and_whitespace(self):
        self.follow_up(self.run_on("PROJ-1"))
        self.assertEqual(self.follow_up(self.run_on("PROJ-2"), "  remove   DEAD flag "), "duplicate")

    def test_followup_repo_key_prefers_origin_repo_and_falls_back_to_repo(self):
        self.follow_up(state.new_run("jira", "PROJ-1", "/origin")["run_id"])
        self.assertEqual(self.follow_up(self.run_on("PROJ-2", "/origin")), "duplicate")
        self.assertEqual(self.follow_up(state.new_run("jira", "PROJ-3", "/origin/")["run_id"]), "duplicate")

    def assert_same_claims(self, first: str, second: str, same: bool = True) -> None:
        title = f"{first} then {second}"
        self.follow_up(self.run_on(uuid.uuid4().hex, first), title)
        self.assertEqual(self.follow_up(self.run_on(uuid.uuid4().hex, second), title), "duplicate" if same else "recorded")

    def test_followup_repo_key_ignores_quotes_and_redundant_separators(self):
        checkout = tempfile.mkdtemp()
        for spelling in (f'"{checkout}"', f"'{checkout}'", f' "{checkout}/" ', f"{checkout}/./"):
            with self.subTest(spelling=spelling):
                self.assert_same_claims(checkout, spelling)

    def test_followup_repo_key_resolves_links(self):
        checkout, link = tempfile.mkdtemp(), os.path.join(tempfile.mkdtemp(), "link")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(checkout, link)  # unlike a symlink, needs no privilege
        else:
            os.symlink(checkout, link)
        self.assert_same_claims(checkout, link)

    def test_followup_repo_key_reads_the_git_bash_drive_form_only_on_windows(self):
        windows = os.name == "nt"
        self.assert_same_claims("C:/code/app", "/c/code/app", same=windows)
        self.assert_same_claims("C:/code/app", r"c:\code\app", same=windows)
        self.assert_same_claims("C:/", "/c", same=windows)

    def test_followup_repo_key_of_a_relative_path_ignores_the_cwd(self):
        first, second = tempfile.mkdtemp(), tempfile.mkdtemp()
        with contextlib.chdir(first):
            self.follow_up(self.run_on("PROJ-1", "app"))
        with contextlib.chdir(second):
            self.assertEqual(self.follow_up(self.run_on("PROJ-2", "./app")), "duplicate")
            self.assertEqual(self.follow_up(self.run_on("PROJ-3", os.path.join(second, "app"))), "recorded")

    def test_expired_followup_claim_is_taken_over(self):
        first, second, third = self.run_on("PROJ-1"), self.run_on("PROJ-2"), self.run_on("PROJ-3")
        self.follow_up(first, check_only=True)
        self.age_claim(self.claim_files()[0], 59 * 60)
        self.assertEqual(self.follow_up(second, check_only=True), "duplicate")
        self.age_claim(self.claim_files()[0], 61 * 60)
        self.assertEqual(self.follow_up(second, check_only=True), "recorded")
        self.assertEqual(self.claim_owners(), [first, second])
        self.assertEqual(json.loads(self.claim_files()[1].read_text())["gen"], 2)
        self.assertEqual(self.follow_up(third, check_only=True), "duplicate")

    def test_own_expired_followup_claim_moves_to_the_next_generation(self):
        run_id = self.run_on("PROJ-1")
        self.follow_up(run_id, check_only=True)
        self.age_claim(self.claim_files()[0], 61 * 60)
        self.assertEqual(self.follow_up(run_id, check_only=True), "recorded")
        self.assertEqual(self.claim_owners(), [run_id, run_id])

    def test_losing_the_followup_takeover_race_is_a_duplicate(self):
        first, loser, winner = self.run_on("PROJ-1"), self.run_on("PROJ-2"), self.run_on("PROJ-3")
        self.follow_up(first, check_only=True)
        self.age_claim(self.claim_files()[0], 61 * 60)
        self.follow_up(winner, check_only=True)
        scan = state._latest_generation
        stale_then_fresh = iter([lambda *_: 1, scan])
        with mock.patch.object(state, "_latest_generation", lambda *args: next(stale_then_fresh)(*args)):
            self.assertEqual(self.follow_up(loser, check_only=True), "duplicate")
        self.assertEqual(self.claim_owners(), [first, winner])

    def test_corrupt_followup_claim_expires_by_mtime(self):
        self.follow_up(self.run_on("PROJ-1"), check_only=True)
        claim = self.claim_files()[0]
        second = self.run_on("PROJ-2")
        for corrupt in ("", '{"run_id": "x', "[]"):
            with self.subTest(corrupt=corrupt):
                claim.write_text(corrupt)
                self.assertEqual(self.follow_up(second, check_only=True), "duplicate")
        old = time.time() - 61 * 60
        os.utime(claim, (old, old))
        self.assertEqual(self.follow_up(second, check_only=True), "recorded")
        self.assertEqual(len(self.claim_files()), 2)

    def test_followup_command_records_and_emits_an_event(self):
        run_id = state.new_run("jira", "PROJ-7", "/repo")["run_id"]
        argv = ["followup", run_id, "--title", "Tidy", "--kind", "pr-feedback", "--stage", "feedback",
                "--max-per-run", "5", "--why-not-here", "decision"]
        with mock.patch("sys.stdout"):
            self.assertEqual(cli.state_main(argv), 0)
        self.assertEqual(state.load(run_id)["followups"][0]["kind"], "pr-feedback")
        self.assertEqual([e["kind"] for e in state.read_events(run_id)], ["followup created"])

    def test_dashboard_shows_followup_count_and_escaped_links(self):
        run = state.new_run("jira", "PROJ-8", "/repo")
        run["followups"] = [{"title": "<b>x</b>", "kind": "finding", "id": "#3", "url": "https://github.com/o/r/issues/3"}]
        page = dashboard.render([run])
        self.assertIn("Follow-ups (1)", page)
        self.assertIn("href='https://github.com/o/r/issues/3'", page)
        self.assertNotIn("<b>x</b>", page)
        del run["followups"]
        self.assertIn("Follow-ups (0)", dashboard.render([run]))

    def test_dashboard_counts_a_missed_merge_finding_as_open(self):
        run = state.new_run("jira", "PROJ-10", "/repo")
        run["review"] = {"findings": [{"outcome": "fixed"}, {"outcome": "missed-merge", "summary": "left out"}]}
        page = dashboard.render([run])
        self.assertIn("Review (2 findings, 1 open)", page)
        self.assertIn("left out", page)

    def test_dashboard_shows_escaped_qa_concerns(self):
        run = state.new_run("jira", "PROJ-11", "/repo")
        run["qa"] = {"concerns": ["<b>flaky</b>"]}
        self.assertIn("<h4>QA concerns</h4><ul><li>&lt;b&gt;flaky&lt;/b&gt;</li></ul>", dashboard.render([run]))

    def test_dashboard_shows_none_without_qa_concerns(self):
        run = state.new_run("jira", "PROJ-12", "/repo")
        for qa in ({}, {"concerns": []}):
            with self.subTest(qa=qa):
                run["qa"] = qa
                self.assertIn("<h4>QA concerns</h4><span class=none>None</span>", dashboard.render([run]))
        del run["qa"]
        self.assertIn("<h4>QA concerns</h4><span class=none>None</span>", dashboard.render([run]))

    def feedback_page(self, **item):
        run = state.new_run("jira", f"PROJ-{uuid.uuid4().hex[:8]}", "/repo")
        run["feedback"] = {"items": [{"kind": "change", "summary": "s", "reply": "code-foundry: ok", **item}]}
        return dashboard.render([run])

    def test_dashboard_shows_posted_and_pending_replies_without_copy(self):
        for status, label in (("posted", "Posted"), ("pending-review", "Pending review")):
            with self.subTest(status=status):
                page = self.feedback_page(reply_status=status)
                self.assertIn(f"<div class=muted>{label}</div><blockquote>code-foundry: ok", page)
                self.assertNotIn("Copy reply</button>", page)

    def test_dashboard_offers_copy_for_draft_and_legacy_replies(self):
        for item in ({"reply_status": "draft"}, {}):
            with self.subTest(item=item):
                page = self.feedback_page(**item)
                self.assertIn("<div class=muted>Draft</div>", page)
                self.assertIn("Copy reply</button>", page)
        self.assertNotIn("Replies are drafted", page)

    def test_dashboard_shows_unknown_reply_status_without_copy(self):
        page = self.feedback_page(reply_status="sent<")
        self.assertIn("<div class=muted>sent&lt;</div><blockquote>code-foundry: ok", page)
        self.assertNotIn("Copy reply</button>", page)

    def test_dashboard_renders_empty(self):
        self.assertIn("No runs yet", dashboard.render([]))

    def test_dashboard_escapes_run_data_in_attributes_and_details(self):
        run = state.new_run("jira", "PROJ-9", "/w/webapp", "x' onmouseover='alert(1)")
        run["plan"] = {"summary": "<img src=x onerror=alert(1)>", "steps": []}
        run["unverified"] = ["<b>bold</b>"]
        page = dashboard.render([run])
        self.assertNotIn("onmouseover='alert", page)
        self.assertNotIn("<img src=x", page)
        self.assertNotIn("<b>bold</b>", page)
        self.assertIn("data-repo='webapp'", page)

    def test_dashboard_offers_the_next_command_for_each_status(self):
        paused = state.new_run("jira", "PROJ-1", "/w/r")
        paused["status"] = "paused"
        shipped = state.new_run("jira", "PROJ-2", "/w/r")
        shipped.update(stage="done", status="in-review", pr={"state": "open", "url": "https://x/pr/1"})
        failed = state.new_run("jira", "PROJ-3", "/w/r")
        failed["status"] = "failed"
        page = dashboard.render([paused, shipped, failed])
        self.assertIn(f"/factory resume {paused['run_id']} --approve", page)
        self.assertIn(f"/factory address {shipped['run_id']}", page)
        self.assertIn(f"/factory resume {failed['run_id']}<", page)
        for run in (paused, shipped, failed):
            self.assertIn(f"/factory abandon {run['run_id']}<", page)

    def test_limited_run_offers_resume_and_is_flagged(self):
        run = state.new_run("jira", "PROJ-4", "/w/r")
        run.update(status=state.LIMITED, limit={"kind": "<b>usage</b>", "resets_hint": "resets <i>3pm</i>"})
        page = dashboard.render([run])
        self.assertIn(f"/factory resume {run['run_id']}<", page)
        self.assertNotIn(f"/factory resume {run['run_id']} --approve", page)
        self.assertIn("<span class='flag f-limited'><span class=ico aria-hidden=true>⏳</span> usage limit "
                      "(&lt;b&gt;usage&lt;/b&gt;), resets resets &lt;i&gt;3pm&lt;/i&gt;</span>", page)
        self.assertNotIn("<b>usage</b>", page)
        self.assertNotIn("<i>3pm</i>", page)
        self.assertIn("<td class='s-limited'><span class=ico aria-hidden=true>⏳</span> limited</td>", page)

    def test_limited_tile_counts_limited_runs(self):
        run = state.new_run("jira", "PROJ-5", "/w/r")
        run["status"] = state.LIMITED
        page = dashboard.render([run])
        self.assertIn("<button type=button class='tile attn' data-status='limited' aria-pressed=false><b>1</b>"
                      "<span><span class=ico aria-hidden=true>⏳</span> Limited</span></button>", page)

    def test_dashboard_inlines_its_static_assets(self):
        page = dashboard.render([state.new_run("jira", "PROJ-1", "/w/r")])
        self.assertIn(dashboard.asset("dashboard.css"), page)
        self.assertIn(dashboard.asset("dashboard.js"), page)
        self.assertNotIn("<link", page)  # one offline file: nothing to fetch
        self.assertNotIn("<script src", page)

    def test_static_dashboard_never_contains_a_token_or_server_link(self):
        page = dashboard.render([state.new_run("jira", "PROJ-1", "/w/r")])
        self.assertNotIn("token=", page)
        self.assertNotIn("href='/", page)
        self.assertIn("factory-dashboard --serve --open", page)
        self.assertNotIn(dashboard.asset("live.js"), page)  # a snapshot never reloads itself

    def test_dashboard_tiles_filter_by_status(self):
        page = dashboard.render([state.new_run("jira", "PROJ-1", "/w/r")])
        for status in ("all", "running", "paused", "done", "failed", state.LIMITED):
            self.assertIn(f"data-status='{status}'", page)

    def test_render_to_file_writes_utf8(self):
        state.new_run("jira", "PROJ-1", "/w/r")
        path = dashboard.render_to_file(Path(self.home) / "dashboard.html")
        page = path.read_bytes().decode("utf-8")
        self.assertIn("▸", page)
        self.assertIn("✅", page)

    def test_dashboard_tiles_show_decorative_icons(self):
        page = dashboard.render([state.new_run("jira", "PROJ-1", "/w/r")])
        for key in ("all", "attn", "paused", "running", state.IN_REVIEW, "done", "failed", state.LIMITED, "clean",
                    "loops"):
            self.assertIn(f"<span class=ico aria-hidden=true>{dashboard.ICONS[key]}</span>", page)
        for label in ("Runs", "Action", "Waiting", "Running", "In review", "Done", "Failed",
                      "Limited", "Ready to clean", "Avg CI loops"):
            self.assertIn(f"</span> {label}</span>", page)

    def test_dashboard_status_cell_has_icon_and_text(self):
        run = state.new_run("jira", "PROJ-1", "/w/r")
        run["status"] = "failed"
        page = dashboard.render([run])
        self.assertIn("<td class='s-failed'><span class=ico aria-hidden=true>❌</span> failed</td>", page)
        self.assertEqual(dashboard.icon("unknown-status"), "")


class InsightsDashboardTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        for patcher in (mock.patch.dict(os.environ, {"FACTORY_HOME": self.home}),
                        mock.patch.object(insights, "load_prices", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def done_run(self, item="PROJ-1", **fields) -> dict:
        run = state.new_run("jira", item, "/w/r")
        run.update(status="done", stage="done", created_at="2026-01-01T10:00:00+00:00", **fields)
        state.save(run)
        events.emit(run["run_id"], "started", "plan")
        return run

    def test_insight_tiles_are_shown_with_icons(self):
        page = dashboard.render([self.done_run()])
        for key, label in (("lead", "Median lead time"), ("escalate", "Plan→ship escalations"),
                           ("cost", "Est. cost")):
            self.assertIn(f"<span class=ico aria-hidden=true>{dashboard.ICONS[key]}</span> {label}</span>", page)

    def test_est_cost_is_a_dash_without_prices_or_reported_cost(self):
        run = self.done_run()
        events.emit(run["run_id"], "usage", "build", {"role": "builder", "model": "opus", "tokens": 1200})
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("1,200 tokens", page)  # per-run details keep the count
        self.assertIn("<b>–</b><span><span class=ico aria-hidden=true>💲</span> Est. cost", page)
        self.assertIn("Cost: unpriced", page)

    def test_factory_version_line_shortens_a_sha_and_keeps_dirty(self):
        run = self.done_run()
        sha = "0123456789abcdef0123456789abcdef01234567"
        events.emit(run["run_id"], "usage", "build", {"tokens": 1200, "factory_version": f"{sha}-dirty"})
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("Factory version: 0123456-dirty 1 agent · 1,200 tokens", page)
        self.assertNotIn(sha, page)

    def test_cost_tooltip_lists_only_the_top_factory_versions(self):
        by_version = {f"v{n}": {"tokens": n} for n in range(1, 8)}
        text = dashboard._top_versions_text(by_version)
        self.assertEqual(text, "v7 7, v6 6, v5 5, v4 4, v3 3, +2 more")

    def test_priced_usage_shows_a_cost(self):
        run = self.done_run()
        events.emit(run["run_id"], "usage", "build", {"model": "opus", "tokens": 2_000_000})
        with mock.patch.object(insights, "load_prices", return_value={"opus": {"usd_per_mtok": 1.5}}):
            page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("<b>$3.00</b>", page)
        self.assertIn("Cost: $3.00 (estimated)", page)

    def test_unmeasured_agents_are_counted_in_the_cost_tile_title(self):
        run = self.done_run()
        events.emit(run["run_id"], "usage", "verify", {"role": "qa"})
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("<b>–</b><span><span class=ico aria-hidden=true>💲</span> Est. cost", page)
        self.assertIn("Unmeasured agents, left out of the cost: 1", page)
        self.assertIn("Cost: unpriced · 1 unmeasured", page)
        events.emit(run["run_id"], "usage", "build", {"role": "builder", "cost_usd": 1.23})
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("<b>$1.23</b><span><span class=ico aria-hidden=true>💲</span> Est. cost", page)
        self.assertIn("Unmeasured agents, left out of the cost: 1", page)
        self.assertIn("Cost: $1.23 (reported) · 1 unmeasured", page)

    def test_unmeasured_is_not_mentioned_when_there_is_none(self):
        run = self.done_run()
        events.emit(run["run_id"], "usage", "build", {"role": "builder", "cost_usd": 1.23})
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("<b>$1.23</b>", page)
        self.assertNotIn("unmeasured", page)

    def test_prices_are_read_once_per_render(self):
        runs = [self.done_run(f"PROJ-{n}") for n in range(3)]
        with mock.patch.object(insights, "load_prices", return_value={}) as load:
            dashboard.render(runs)
        load.assert_called_once()

    def test_insights_section_is_escaped_and_marks_a_frozen_snapshot(self):
        run = self.done_run()
        events.emit(run["run_id"], "started", "<img src=x>")
        events.emit(run["run_id"], "finished", "<img src=x>")
        insights.freeze(run["run_id"], prices={})
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("<h4>Insights</h4>", page)
        self.assertNotIn("<img src=x>", page)
        self.assertIn("&lt;img src=x&gt; 0m", page)
        self.assertIn("Frozen <time", page)

    def test_insights_section_shows_time_limited_and_hits_by_kind(self):
        run = self.done_run()
        for kind, data in (("limited", {"kind": "usage"}), ("resumed", {}), ("limited", {"kind": "rate"}),
                           ("resumed", {})):
            events.emit(run["run_id"], kind, "build", data)
        page = dashboard.render([state.load(run["run_id"])])
        self.assertIn("Limited: 0m (rate 1, usage 1)", page)

    def test_insights_section_says_when_no_limits_were_hit(self):
        page = dashboard.render([self.done_run()])
        self.assertIn("Limited: 0m (no limits hit)", page)

    def test_dry_runs_get_no_insights_and_do_not_count(self):
        dry = self.done_run("PROJ-2", dry_run=True)
        page = dashboard.render([dry])
        self.assertNotIn("<h4>Insights</h4>", page)
        self.assertIn("<b>–</b><span><span class=ico aria-hidden=true>⏱️</span> Median lead time", page)


if __name__ == "__main__":
    unittest.main()
