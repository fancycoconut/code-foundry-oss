import contextlib
import io
import itertools
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, state

_items = itertools.count(1)


class StateCliTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv: str) -> str:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.state_main(list(argv)), 0)
        return output.getvalue()

    def reply(self, *argv: str):
        return json.loads(self.run_cli(*argv))

    def test_output_is_one_line_of_compact_json(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo", "Order: sort, again")["run_id"]
        output = self.run_cli("get", run_id)
        self.assertEqual(output, json.dumps(state.load(run_id), separators=(",", ":")) + "\n")

    def test_get_returns_everything_one_raw_value_or_only_the_named_keys(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo", "Order sort")["run_id"]
        self.assertEqual(self.reply("get", run_id), state.load(run_id))
        self.assertEqual(self.reply("get", run_id, "source.title"), "Order sort")
        self.assertEqual(self.reply("get", run_id, "stage", "ci.loops", "ci.status"),
                         {"stage": "intake", "ci.loops": 0, "ci.status": None})

    def test_set_acknowledges_the_key_and_persists_the_value(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        self.assertEqual(self.reply("set", run_id, "plan", '{"summary": "x"}'), {"ok": True, "key": "plan"})
        self.assertEqual(state.load(run_id)["plan"], {"summary": "x"})

    def test_append_replies_with_only_the_new_item(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        self.run_cli("append", run_id, "unverified", "first")
        self.assertEqual(self.reply("append", run_id, "unverified", "second"),
                         {"ok": True, "key": "unverified", "appended": "second"})
        self.assertEqual(state.load(run_id)["unverified"], ["first", "second"])

    def test_value_file_stores_shell_metacharacters_untouched(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        deliverable = {"kind": "comment", "text": "It's `quoted` $(not run)\n\"twice\""}
        value_file = Path(self.home) / "value.json"
        value_file.write_text(json.dumps(deliverable), encoding="utf-8-sig")
        self.run_cli("set", run_id, "plan.deliverable", "--value-file", str(value_file))
        self.run_cli("append", run_id, "unverified", "--value-file", str(value_file))
        run = state.load(run_id)
        self.assertEqual((run["plan"]["deliverable"], run["unverified"]), (deliverable, [deliverable]))

    def test_a_value_file_that_is_not_json_is_refused(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        value_file = Path(self.home) / "value.json"
        value_file.write_text("{broken", encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.state_main(["set", run_id, "plan", "--value-file", str(value_file)]), 1)
        self.assertNotIn("{broken", json.dumps(state.load(run_id)))

    def emit(self, *argv: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.event_main(list(argv))

    def test_event_data_file_stores_shell_metacharacters_untouched(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        data = {"error": "It's `quoted` $(not run)\n\"twice\""}
        self.assertEqual(self.emit(run_id, "build", "failed", "--data-file", self.json_file("data.json", data)), 0)
        [line] = (state.run_dir(run_id) / "events.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(line)["data"], data)

    def test_an_event_data_file_that_cannot_be_read_as_json_is_refused(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        broken = Path(self.home) / "data.json"
        broken.write_text("{broken", encoding="utf-8")
        for path in (broken, Path(self.home) / "missing.json"):
            with self.subTest(path=path.name):
                self.assertEqual(self.emit(run_id, "build", "failed", "--data-file", str(path)), 1)

    def test_new_title_file_stores_the_title_untouched(self):
        title = "It's `quoted` $(not run) \"twice\""
        title_file = Path(self.home) / "title.txt"
        title_file.write_text(title + "\n", encoding="utf-8")
        run = self.reply("new", "--source", "jira", "--item", "PROJ-1", "--repo", "/repo",
                         "--title-file", str(title_file))
        self.assertEqual(state.load(run["run_id"])["source"]["title"], title)

    def json_file(self, name: str, payload) -> str:
        path = Path(self.home) / name
        path.write_text(json.dumps(payload), encoding="utf-8-sig")
        return str(path)

    def approve_with_answers(self, run_id: str, answers: dict) -> dict:
        entry = {"stage": "plan", "decision": "approved", "approved_by": "user", "via": "terminal"}
        return self.reply("append", run_id, "gates", json.dumps(entry),
                          "--answers-file", self.json_file("answers.json", answers))["appended"]

    def test_terminal_answers_from_two_rounds_survive_a_new_plan(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        first = {"Which table?": "orders", "Flag name?": "It's `quoted` $(not run)"}
        second = {"Which table?": "gifts"}
        self.assertEqual(self.approve_with_answers(run_id, first)["answers"], first)
        self.run_cli("set", run_id, "plan", "--value-file", self.json_file("plan.json", {"summary": "second"}))
        self.approve_with_answers(run_id, second)
        run = state.load(run_id)
        self.assertEqual(run["plan"], {"summary": "second", "answers": {**first, **second}})
        self.assertEqual([gate["answers"] for gate in run["gates"]], [first, second])

    def test_a_new_plan_carrying_old_answers_does_not_roll_back_newer_ones(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        self.approve_with_answers(run_id, {"Which table?": "gifts"})
        stale = {"summary": "x", "answers": {"Which table?": "orders"}}
        self.run_cli("set", run_id, "plan", json.dumps(stale))
        self.assertEqual(state.load(run_id)["plan"]["answers"], {"Which table?": "gifts"})

    def test_answers_that_cannot_be_recorded_leave_the_run_untouched(self):
        run_id = state.new_run("jira", "PROJ-1", "/repo")["run_id"]
        entry = '{"stage": "plan", "decision": "approved"}'
        cases = [("unverified", entry, {"q": "a"}), ("gates", '{"decision": "approved"}', {"q": "a"}),
                 ("gates", "approved", {"q": "a"}), ("gates", entry, {}), ("gates", entry, ["a"]),
                 ("gates", entry, {"q": 1})]
        before = state.load(run_id)
        for key, value, answers in cases:
            argv = ["append", run_id, key, value, "--answers-file", self.json_file("answers.json", answers)]
            with self.subTest(argv=argv, answers=answers), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.state_main(argv), 1)
        self.assertEqual(state.load(run_id), before)

    def test_set_needs_exactly_one_value_source(self):
        for argv in (["set", "run", "plan"], ["set", "run", "plan", "x", "--value-file", "f"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.state_main(argv)

    def listed_ids(self, *filters: str) -> set[str]:
        return {entry["run_id"] for entry in self.reply("list", *filters)}

    def run_with(self, item: str, status: str, pr: dict | None = None) -> str:
        run = state.new_run("github-issues", item, "/repo")
        run.update(status=status, pr=pr)
        state.save(run)
        return run["run_id"]

    def test_list_trims_the_source_to_type_id_and_title(self):
        run = state.new_run("jira", "PROJ-1", "/repo", "Order sort")
        run["source"].update(url="https://x/PROJ-1", acceptance_criteria=["sorted"])
        state.save(run)
        [entry] = self.reply("list")
        self.assertEqual(set(entry), {"run_id", "repo", "stage", "status", "updated_at", "source", "followup_pending"})
        self.assertEqual(entry["source"], {"type": "jira", "id": "PROJ-1", "title": "Order sort"})

    def test_list_flags_a_pending_followup(self):
        pending = self.run_with("#1", "done")
        run = state.load(pending)
        run["closeout"] = {"followup_pending": {"pr_number": 7}}
        state.save(run)
        cleared = self.run_with("#2", "done")
        run = state.load(cleared)
        run["closeout"] = {"followup_pending": None}
        state.save(run)
        plain = self.run_with("#3", "done")
        flags = {e["run_id"]: e["followup_pending"] for e in self.reply("list")}
        self.assertEqual(flags, {pending: True, cleared: False, plain: False})

    def test_list_status_filter_is_repeatable(self):
        running, paused = self.run_with("#1", "running"), self.run_with("#2", "paused")
        done = self.run_with("#3", "done")
        self.assertEqual(self.listed_ids(), {running, paused, done})
        self.assertEqual(self.listed_ids("--status", "paused"), {paused})
        self.assertEqual(self.listed_ids("--status", "running", "--status", "paused"), {running, paused})

    def test_list_filters_by_source_id_and_status_together(self):
        first = self.run_with("#1", "running")
        self.run_with("#2", "running")
        self.assertEqual(self.listed_ids("--source-id", "#1"), {first})
        self.assertEqual(self.listed_ids("--source-id", "#1", "--status", "done"), set())

    def test_list_filters_by_pr_number(self):
        shipped = self.run_with("#1", "in-review", {"number": 12})
        self.run_with("#2", "in-review", {"number": 13})
        self.run_with("#3", "running")
        self.assertEqual(self.listed_ids("--pr", "12"), {shipped})

    def run_in(self, item: str, repo: str, origin_repo: str | None = None, pr: dict | None = None) -> str:
        run = state.new_run("github-issues", item, repo)
        run.update(pr=pr)
        if origin_repo:
            run["origin_repo"] = origin_repo
        state.save(run)
        return run["run_id"]

    def test_list_repo_matches_origin_repo_not_the_worktree(self):
        mine = self.run_in("#1", "/work/wt-1", "/code/app")
        self.run_in("#2", "/work/wt-2", "/code/other")
        self.assertEqual(self.listed_ids("--repo", "/code/app"), {mine})

    def test_list_repo_falls_back_to_repo_without_origin_repo(self):
        old = self.run_in("#1", "/code/app")
        self.run_in("#2", "/code/other")
        self.assertEqual(self.listed_ids("--repo", "/code/app"), {old})

    def test_list_repo_combines_with_pr_and_source_id(self):
        shipped = self.run_in("#1", "/wt/1", "/code/app", {"number": 12})
        self.run_in("#2", "/wt/2", "/code/app", {"number": 13})
        self.run_in("#4", "/wt/3", "/code/other", {"number": 12})
        self.assertEqual(self.listed_ids("--repo", "/code/app", "--pr", "12"), {shipped})
        self.assertEqual(self.listed_ids("--repo", "/code/app", "--source-id", "#1"), {shipped})
        self.assertEqual(self.listed_ids("--repo", "/code/other", "--source-id", "#1"), set())

    def test_list_repo_resolves_a_relative_path_against_the_cwd(self):
        mine = self.run_in("#1", "/work/wt-1", os.getcwd())
        self.run_in("#2", "/work/wt-2", "/code/other")
        self.assertEqual(self.listed_ids("--repo", "."), {mine})

    def test_same_checkout_ignores_trailing_slash(self):
        run = {"repo": "/wt", "origin_repo": "/code/app"}
        self.assertTrue(state.same_checkout(run, "/code/app/"))
        self.assertFalse(state.same_checkout(run, "/wt"))

    @unittest.skipUnless(os.name == "nt", "Git Bash spelling only differs on Windows")
    def test_same_checkout_ignores_git_bash_spelling(self):
        self.assertTrue(state.same_checkout({"repo": "C:/code/app"}, "/c/code/app"))

    def run_with_delivery(self, item: str, comment_status: str | None) -> str:
        run = state.new_run("github-issues", item, "/repo")
        if comment_status:
            run["delivery"] = {"comment": {"status": comment_status}}
        state.save(run)
        return run["run_id"]

    def test_list_delivered_returns_only_runs_whose_comment_was_posted(self):
        posted = self.run_with_delivery("#1", "posted")
        self.run_with_delivery("#2", "failed")
        self.run_with_delivery("#3", None)
        self.assertEqual(self.listed_ids("--delivered"), {posted})

    def test_list_delivered_combines_with_source_id(self):
        first = self.run_with_delivery("#1", "posted")
        self.run_with_delivery("#2", "posted")
        self.run_with_delivery("#3", "failed")
        self.assertEqual(self.listed_ids("--delivered", "--source-id", "#1"), {first})
        self.assertEqual(self.listed_ids("--delivered", "--source-id", "#3"), set())

DRAFT = "The sort is stable.\n\nSee orders.py:12."


class NoCodeDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def delivering(self, source="github-issues", outcome="complete", unmet=(), **fields) -> str:
        # run ids are per second, so each run gets its own item
        run = state.new_run(source, f"#{next(_items)}", "/repo", "Is the sort stable?")
        run.update(stage="deliver", plan={"no_code": True, "files": [], "deliverable": {
            "kind": "comment", "text": DRAFT, "outcome": outcome, "unmet": list(unmet)}}, **fields)
        state.save(run)
        return run["run_id"]

    def approve(self, run_id, **choice) -> dict:
        """Approve on the page, then do what the skill does next."""
        gate = state.pending_gate(state.load(run_id))
        entry = state.record_decision(run_id, "approved", by="user", via="ui", draft_sha=gate["sha256"], **choice)
        self.set_key(run_id, "status", "running")
        return entry

    def set_key(self, run_id, key, value):
        run = state.load(run_id)
        state.set_path(run, key, value)
        state.save(run)

    def cli(self, *argv) -> tuple[int, dict | None]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.state_main(list(argv))
        return code, json.loads(out.getvalue()) if code == 0 else None

    def assert_refused(self, run_id, message):
        with self.assertRaisesRegex(ValueError, message):
            state.complete_no_code(run_id)
        self.assertNotEqual(state.load(run_id)["status"], "done")

    def test_gate_pauses_on_the_draft_and_its_hash(self):
        run_id = self.delivering()
        code, gate = self.cli("deliver-gate", run_id)
        self.assertEqual((code, gate["text"], gate["sha256"]), (0, DRAFT, state.text_sha256(DRAFT)))
        self.assertEqual((gate["outcome"], gate["unmet"]), ("complete", []))
        self.assertEqual(state.pending_gate(state.load(run_id)), gate)

    def test_unmet_criteria_or_a_missing_outcome_make_the_result_partial(self):
        for fields in ({"unmet": ["benchmark it"]}, {"outcome": None}, {"outcome": "partial"}):
            with self.subTest(fields=fields):
                self.assertEqual(state.deliver_gate(self.delivering(**fields))["outcome"], "partial")

    def test_edited_text_its_hash_and_close_are_stored(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        entry = self.approve(run_id, result_text="Edited.\r\nTwo lines.", close=True)
        self.assertEqual((entry["text"], entry["close"]), ("Edited.\nTwo lines.", True))
        self.assertEqual(entry["text_sha256"], state.text_sha256("Edited.\nTwo lines."))
        self.assertEqual(state.load(run_id)["gates"][-1], entry)

    def test_a_jira_item_is_never_closed_and_gets_a_visible_footer(self):
        run_id = self.delivering(source="jira")
        state.deliver_gate(run_id)
        self.assertFalse(self.approve(run_id, close=True)["close"])
        self.assertTrue(state.comment_body(state.load(run_id), "x").endswith(
            f"code-foundry run {run_id} -- Created by Claude 🤖\n"))

    def test_a_stale_draft_or_an_emptied_box_is_rejected(self):
        run_id = self.delivering()
        first = state.deliver_gate(run_id)
        current = state.deliver_gate(run_id, "A newer draft")
        for decision in ("approved", "rejected"):
            with self.subTest(decision=decision), self.assertRaisesRegex(ValueError, "draft changed"):
                state.record_decision(run_id, decision, by="user", via="ui", draft_sha=first["sha256"])
        with self.assertRaisesRegex(ValueError, "empty"):
            state.record_decision(run_id, "approved", by="user", via="ui", draft_sha=current["sha256"],
                                  result_text=" \n")
        self.assertEqual(state.pending_gate(state.load(run_id)), current)

    def test_a_terminal_edit_is_approved_by_its_hash(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        edit = self.home / "edit.md"
        edit.write_bytes(b"From the terminal.\r\n")
        _, gate = self.cli("deliver-gate", run_id, "--text-file", str(edit))
        run = state.load(run_id)
        run["gates"].append({"stage": "deliver", "decision": "approved", "via": "terminal",
                             "text_sha256": gate["sha256"], "close": False})
        self.assertEqual(state.approved_delivery(run)["text"], "From the terminal.\n")
        run["gates"][-1]["text_sha256"] = state.text_sha256(DRAFT)
        with self.assertRaisesRegex(ValueError, "doesn't match"):
            state.approved_delivery(run)

    def test_body_file_holds_exactly_the_approved_text_and_the_marker(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        out = self.home / "comment.md"
        self.assertEqual(self.cli("deliver-body", run_id, "--out", str(out))[0], 1)  # not approved yet
        self.assertFalse(out.exists())
        self.approve(run_id, close=True)
        _, result = self.cli("deliver-body", run_id, "--out", str(out))
        self.assertTrue(result["close"])
        self.assertEqual(out.read_bytes().decode(), f"{DRAFT}\n\n<!-- code-foundry run {run_id} -->\n")

    def test_only_our_own_comment_with_the_approved_text_counts_as_posted(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        self.approve(run_id)
        ours = state.comment_body(state.load(run_id), DRAFT)
        comments = self.home / "comments.json"
        cases = [("someone-else", ours, False),
                 ("factory", ours.replace("stable", "unstable"), False),
                 ("factory", f"<!-- code-foundry run {run_id} -->", False),
                 ("factory", ours.replace("\n", "\r\n").rstrip(), True)]
        for author, body, posted in cases:
            with self.subTest(author=author, body=body):
                comments.write_text(json.dumps([{"author": author, "body": body, "url": "u"}]), encoding="utf-8")
                _, result = self.cli("deliver-posted", run_id, "--comments-file", str(comments), "--account", "factory")
                self.assertEqual(result, {"posted": posted, "url": "u" if posted else None})
        comments.write_text('{"comments": []}', encoding="utf-8")
        self.assertEqual(self.cli("deliver-posted", run_id, "--comments-file", str(comments), "--account", "f")[0], 1)

    def test_completion_needs_an_approval_the_post_and_the_requested_close(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        self.assert_refused(run_id, "no approval")
        self.approve(run_id, close=True)
        self.assert_refused(run_id, "posted")
        self.set_key(run_id, "delivery.comment", {"status": "posted", "url": "u"})
        self.assert_refused(run_id, "closing")
        with self.assertRaisesRegex(ValueError, "already posted"):
            state.deliver_gate(run_id)
        self.set_key(run_id, "delivery.close", {"status": "closed"})
        self.assertEqual(self.cli("deliver-complete", run_id),
                         (0, {"stage": "done", "status": "done", "close": True}))
        run = state.load(run_id)
        self.assertEqual((run["stage"], run["status"], run["pr"]), ("done", "done", None))
        self.assertIn(state.NO_CODE_SKIPPED, run["unverified"])

    def test_a_failed_run_is_not_completed(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        self.approve(run_id)
        self.set_key(run_id, "delivery.comment", {"status": "posted"})
        self.set_key(run_id, "status", "failed")
        with self.assertRaisesRegex(ValueError, "not running"):
            state.complete_no_code(run_id)

    def test_completion_without_close_needs_only_the_post(self):
        run_id = self.delivering(outcome="partial")
        state.deliver_gate(run_id)
        self.approve(run_id)
        self.set_key(run_id, "delivery.comment", {"status": "posted"})
        self.assertFalse(state.complete_no_code(run_id)["close"])

    def test_a_dry_run_completes_without_posting_or_closing(self):
        run_id = self.delivering(dry_run=True)
        state.deliver_gate(run_id)
        self.approve(run_id, close=True)
        self.assertEqual(state.complete_no_code(run_id)["status"], "done")

    def test_returning_to_plan_drops_the_earlier_approval(self):
        run_id = self.delivering()
        state.deliver_gate(run_id)
        self.approve(run_id)
        self.set_key(run_id, "stage", "plan")
        self.assert_refused(run_id, "isn't delivering")
        run = state.load(run_id)
        run["gates"].append({"stage": "plan", "decision": "proceed"})
        run["stage"] = "deliver"
        state.save(run)
        self.assert_refused(run_id, "no approval")

    def test_only_a_comment_with_no_files_can_be_delivered(self):
        for key, value, message in (("plan.files", ["a.py"], "files"), ("plan.deliverable.kind", "gist", "kind"),
                                    ("plan.no_code", False, "isn't delivering")):
            with self.subTest(key=key):
                run_id = self.delivering()
                self.set_key(run_id, key, value)
                with self.assertRaisesRegex(ValueError, message):
                    state.deliver_gate(run_id)


if __name__ == "__main__":
    unittest.main()
