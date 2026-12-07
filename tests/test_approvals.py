import http.client
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import approvals, state


def paused_run(questions=None):
    run = state.new_run("jira", "PROJ-1", "/repo", "Sort orders")
    run["status"] = "paused"
    run["stage"] = "plan"
    run["plan"] = {"summary": "Add <b>sort</b>", "steps": ["a"], "open_questions": questions or []}
    run["risk"] = {"plan": {"level": "high", "reasons": ["touches auth"]}}
    run["gates"] = [{"stage": "plan", "decision": "pause", "why": "high risk", "at": state.now_iso()}]
    state.save(run)
    return run["run_id"]


class DecisionStateTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_approve_records_gate_but_leaves_status_to_the_skill(self):
        rid = paused_run()
        entry = state.record_decision(rid, "approved", by="user", via="ui")
        run = state.load(rid)
        self.assertEqual(run["gates"][-1], entry)
        self.assertEqual(entry["stage"], "plan")
        self.assertEqual(run["status"], "paused")
        self.assertIsNone(state.pending_gate(run))
        self.assertEqual(state.latest_decision(run)["decision"], "approved")

    def test_a_plan_pause_for_open_questions_after_a_proceed_is_pending(self):
        rid = paused_run()
        run = state.load(rid)
        question_gate = {"stage": "plan", "decision": "pause", "why": "open questions", "level": "medium",
                         "reasons": ["touches auth"], "open_questions": ["Which order?"]}
        run["gates"] = [{"stage": "plan", "decision": "proceed", "why": "medium risk", "level": "medium"}, question_gate]
        state.save(run)
        run = state.load(rid)
        self.assertEqual(state.pending_gate(run), question_gate)
        self.assertEqual(state.gate_questions(run, question_gate), ["Which order?"])

    def test_cannot_decide_twice_or_decide_a_running_run(self):
        rid = paused_run()
        state.record_decision(rid, "rejected", by="user", via="ui")
        with self.assertRaises(ValueError):
            state.record_decision(rid, "approved", by="user", via="ui")
        other = state.new_run("jira", "PROJ-2", "/repo")
        with self.assertRaises(ValueError):
            state.record_decision(other["run_id"], "approved", by="user", via="ui")

    def test_unknown_decision_is_refused(self):
        with self.assertRaises(ValueError):
            state.record_decision(paused_run(), "merge", by="user", via="ui")

    def test_a_new_pause_after_a_decision_is_pending_again(self):
        rid = paused_run()
        state.record_decision(rid, "approved", by="user", via="ui")
        run = state.load(rid)
        run["gates"].append({"stage": "ship", "decision": "pause", "why": "x"})
        state.save(run)
        self.assertEqual(state.pending_gate(state.load(rid))["stage"], "ship")
        self.assertIsNone(state.latest_decision(state.load(rid)))

    def test_open_questions_must_all_be_answered(self):
        rid = paused_run(["Which table?", "Feature flag name?"])
        with self.assertRaises(ValueError):
            approvals.decide({"run_id": rid, "decision": "approved", "answer_0": "orders"})
        approvals.decide({"run_id": rid, "decision": "approved", "answer_0": "orders", "answer_1": "SortOrders"})
        self.assertEqual(state.load(rid)["plan"]["answers"],
                         {"Which table?": "orders", "Feature flag name?": "SortOrders"})

    def test_feedback_pause_asks_its_own_questions_and_stores_feedback_answers(self):
        rid = paused_run()
        run = state.load(rid)
        run["stage"] = "feedback"
        run["gates"].append({"stage": "plan", "decision": "approved", "via": "terminal"})
        run["gates"].append({"stage": "feedback", "decision": "pause", "why": "review conflicts",
                             "open_questions": ["Which design?"]})
        state.save(run)
        page = approvals.render_page("t")
        self.assertIn("Which design?", page)
        self.assertIn("Submit answers and approve", page)
        with self.assertRaises(ValueError):
            approvals.decide({"run_id": rid, "decision": "approved"})
        approvals.decide({"run_id": rid, "decision": "approved", "answer_0": "cursor"})
        run = state.load(rid)
        self.assertEqual(run["feedback"]["answers"], {"Which design?": "cursor"})
        self.assertNotIn("answers", run["plan"])

    def pause_again(self, rid, stage, questions=None):
        run = state.load(rid)
        run["status"] = "paused"
        run["gates"].append({"stage": stage, "decision": "pause", "why": "x", "open_questions": questions or []})
        state.save(run)

    def answer(self, rid, *answers):
        form = {f"answer_{i}": text for i, text in enumerate(answers)}
        approvals.decide({"run_id": rid, "decision": "approved", **form})

    def decisions(self, rid):
        return [g for g in state.load(rid)["gates"] if g["decision"] == "approved"]

    def test_each_plan_round_keeps_its_answers_and_a_repeated_question_uses_the_newest(self):
        rid = paused_run(["Which table?", "Flag name?"])
        self.answer(rid, "orders", "SortOrders")
        run = state.load(rid)
        state.set_path(run, "plan", {"summary": "second plan", "open_questions": ["Which table?", "Page size?"]})
        state.save(run)
        self.pause_again(rid, "plan")
        self.answer(rid, "gifts", "50")
        self.assertEqual(state.load(rid)["plan"]["answers"],
                         {"Which table?": "gifts", "Flag name?": "SortOrders", "Page size?": "50"})
        self.assertEqual([entry["answers"] for entry in self.decisions(rid)],
                         [{"Which table?": "orders", "Flag name?": "SortOrders"},
                          {"Which table?": "gifts", "Page size?": "50"}])

    def test_the_latest_feedback_decision_carries_only_that_rounds_answers(self):
        rid = paused_run()
        state.record_decision(rid, "approved", by="user", via="ui")
        self.pause_again(rid, "feedback", ["Which design?"])
        self.answer(rid, "cursor")
        self.pause_again(rid, "feedback", ["Drop the filter?"])
        self.answer(rid, "no")
        self.assertEqual(state.latest_decision(state.load(rid))["answers"], {"Drop the filter?": "no"})
        self.assertEqual(state.load(rid)["feedback"]["answers"],
                         {"Which design?": "cursor", "Drop the filter?": "no"})

    def test_a_decision_without_answers_has_none_and_keeps_the_earlier_ones(self):
        rid = paused_run()
        self.pause_again(rid, "feedback", ["Which design?"])
        self.answer(rid, "cursor")
        self.pause_again(rid, "feedback")
        self.answer(rid)
        self.assertNotIn("answers", state.latest_decision(state.load(rid)))
        self.assertEqual(state.load(rid)["feedback"]["answers"], {"Which design?": "cursor"})

    def test_wait_returns_decision_or_times_out(self):
        rid = paused_run()
        self.assertIsNone(state.wait_for_decision(rid, timeout=0.05, interval=0.01))
        state.record_decision(rid, "approved", by="user", via="ui")
        self.assertEqual(state.wait_for_decision(rid, timeout=1, interval=0.01)["decision"], "approved")

    def test_wait_ends_if_resumed_elsewhere(self):
        rid = paused_run()
        run = state.load(rid)
        run["status"] = "running"
        state.save(run)
        self.assertIsNone(state.wait_for_decision(rid, timeout=1, interval=0.01)["decision"])

    def test_both_served_pages_link_to_each_other_with_the_token(self):
        paused_run()
        for page in (approvals.render_page("tok"), approvals.render(state.all_runs(), "tok")):
            self.assertIn("href='/runs?token=tok'", page)
            self.assertIn("href='/?token=tok'", page)
            self.assertIn("<span class=badge>1</span>", page)

    def test_decided_pause_no_longer_counts_as_waiting_on_you(self):
        rid = paused_run()
        state.record_decision(rid, "rejected", by="user", via="ui")
        self.assertNotIn("class=badge", approvals.render(state.all_runs(), "tok"))
        self.assertIn("Waiting on you (0)", approvals.render_page("tok"))

    def test_external_links_open_in_a_new_tab_and_ticket_is_linked(self):
        rid = paused_run()
        run = state.load(rid)
        run["source"]["url"] = "https://your-org.atlassian.net/browse/PROJ-1"
        run["pr"] = {"number": 7, "state": "open", "url": "https://github.com/o/r/pull/7"}
        state.save(run)
        for page in (approvals.render_page("tok"), approvals.render(state.all_runs(), "tok")):
            self.assertIn("<a href='https://your-org.atlassian.net/browse/PROJ-1' target=_blank "
                          "rel='noopener noreferrer' class=src>Jira ↗</a>", page)
            self.assertIn("<a href='https://github.com/o/r/pull/7' target=_blank", page)

    def test_pr_state_link_is_lowercase(self):
        rid = paused_run()
        run = state.load(rid)
        run["pr"] = {"number": 7, "state": "MERGED", "url": "https://github.com/o/r/pull/7"}
        state.save(run)
        self.assertIn(">merged ↗</a>", approvals.render(state.all_runs(), "tok"))

    def test_non_http_urls_are_not_linked(self):
        rid = paused_run()
        run = state.load(rid)
        run["source"]["url"] = "javascript:alert(1)"
        state.save(run)
        self.assertNotIn("javascript:", approvals.render(state.all_runs(), "tok"))

    def test_page_escapes_run_content(self):
        paused_run()
        page = approvals.render_page("tok")
        self.assertIn("Add &lt;b&gt;sort&lt;/b&gt;", page)
        self.assertIn("Waiting on you (1)", page)

    def test_stage_chips_and_decision_buttons_show_icons(self):
        paused_run()
        run = state.new_run("jira", "PROJ-2", "/repo", "Ship orders")
        run.update(status="paused", stage="ship", gates=[{"stage": "ship", "decision": "pause", "why": "x"}])
        state.save(run)
        page = approvals.render_page("tok")
        self.assertIn("data-stage='plan' aria-pressed=false><span class=ico aria-hidden=true>🗺️</span> plan</button>", page)
        self.assertIn("data-stage='ship' aria-pressed=false><span class=ico aria-hidden=true>🚀</span> ship</button>", page)
        self.assertIn("value=approved><span class=ico aria-hidden=true>✅</span> <span class=label>Approve</span></button>",
                      page)
        self.assertIn("formnovalidate><span class=ico aria-hidden=true>❌</span> <span class=label>Reject</span></button>",
                      page)


def delivering_run(source="github-issues", outcome="complete", unmet=(), text="Result <script>x</script></textarea>"):
    run = state.new_run(source, "#9", "/repo", "Is the sort stable?")
    run.update(stage="deliver", plan={"no_code": True, "files": [], "deliverable": {
        "kind": "comment", "text": text, "outcome": outcome, "unmet": list(unmet)}})
    state.save(run)
    state.deliver_gate(run["run_id"])
    return run["run_id"]


class DeliveryCardTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)

    def form(self, run_id, **fields) -> dict:
        sha = state.pending_gate(state.load(run_id))["sha256"]
        return {"run_id": run_id, "decision": "approved", "draft_sha": sha, "result_text": "Edited", **fields}

    def test_draft_is_escaped_in_an_editable_box_with_a_warning(self):
        delivering_run()
        page = approvals.render_page("t")
        self.assertIn("name=result_text class=result rows=14 required>\n"
                      "Result &lt;script&gt;x&lt;/script&gt;&lt;/textarea&gt;</textarea>", page)
        self.assertNotIn("<script>x</script>", page)
        self.assertIn("untrusted input", page)

    def test_close_is_on_for_a_complete_result(self):
        delivering_run()
        page = approvals.render_page("t")
        self.assertIn("<input type=checkbox name=close value=1 checked> Close the issue too", page)
        self.assertIn("<span class=label>Approve, post and close</span>", page)
        self.assertNotIn("class=unmet", page)

    def test_close_is_off_for_a_partial_result_which_lists_what_is_unmet(self):
        delivering_run(outcome="partial", unmet=["<b>benchmark</b> it"])
        page = approvals.render_page("t")
        self.assertIn("<input type=checkbox name=close value=1> Close the issue too", page)
        self.assertIn("<li>&lt;b&gt;benchmark&lt;/b&gt; it</li>", page)
        self.assertIn("<span class=label>Approve and post</span>", page)

    def test_jira_has_no_close_box(self):
        delivering_run(source="jira")
        page = approvals.render_page("t")
        self.assertNotIn("<input type=checkbox name=close", page)
        self.assertIn("<span class=label>Approve and post</span>", page)

    def test_the_edit_and_close_choice_are_recorded(self):
        run_id = delivering_run()
        approvals.decide(self.form(run_id, result_text="Edited\r\ntext", close="1"))
        entry = state.latest_decision(state.load(run_id))
        self.assertEqual((entry["text"], entry["close"], entry["via"]), ("Edited\ntext", True, "ui"))
        self.assertEqual(entry["text_sha256"], state.text_sha256("Edited\ntext"))

    def test_an_unticked_box_does_not_close(self):
        run_id = delivering_run()
        approvals.decide(self.form(run_id))
        self.assertFalse(state.latest_decision(state.load(run_id))["close"])

    def test_a_post_against_a_replaced_draft_is_rejected(self):
        run_id = delivering_run()
        stale = self.form(run_id)
        state.deliver_gate(run_id, "A newer draft")
        with self.assertRaisesRegex(ValueError, "draft changed"):
            approvals.decide(stale)
        self.assertIsNotNone(state.pending_gate(state.load(run_id)))

    def test_a_delivery_form_cannot_approve_a_later_plan_pause(self):
        run_id = delivering_run()
        stale = self.form(run_id)
        run = state.load(run_id)
        run["gates"].append({"stage": "plan", "decision": "pause", "why": "files are needed after all"})
        state.save(run)
        with self.assertRaisesRegex(ValueError, "draft changed"):
            approvals.decide(stale)

    def test_a_cleared_box_does_not_post_the_draft(self):
        run_id = delivering_run()
        form = self.form(run_id)
        del form["result_text"]  # what parse_qsl does with a blank field
        with self.assertRaisesRegex(ValueError, "empty"):
            approvals.decide(form)
        approvals.decide({**form, "decision": "rejected"})
        self.assertEqual(state.latest_decision(state.load(run_id))["decision"], "rejected")


def card_run(stage="plan", risk=None, ci=None, **extra):
    run = {"run_id": "r-1", "stage": stage, "repo": "/repos/app", "source": {"id": "PROJ-1", "title": "Sort"},
           "risk": risk or {}, "ci": ci or {}, "plan": {}}
    run.update(extra)
    return run, {"stage": stage, "decision": "pause", "why": "needs you"}


def more_detail(card):
    return card[card.index("<details class='sec more'>"):card.index("<form")]


class DecisionImpactTests(unittest.TestCase):
    def impact(self, stage, risk=None, ci=None):
        run, gate = card_run(stage, risk, ci)
        return approvals.decision_impact(run, gate)

    def test_levels_map_to_three_impacts(self):
        for level, label in (("very-low", "low"), ("low", "low"), ("medium", "medium"), ("high", "high")):
            self.assertEqual(self.impact("plan", {"plan": {"level": level}})["label"], label)

    def test_falls_back_to_ship_then_plan_rating(self):
        both = self.impact("feedback", {"ship": {"level": "high"}, "plan": {"level": "low"}})
        self.assertEqual((both["label"], both["source"]), ("high", "ship"))
        plan_only = self.impact("feedback", {"plan": {"level": "medium"}, "feedback": {"level": "bogus"}})
        self.assertEqual((plan_only["label"], plan_only["source"]), ("medium", "plan"))

    def test_ci_failure_pause_is_at_least_medium(self):
        self.assertEqual(self.impact("verify", {"verify": {"level": "low"}})["label"], "medium")
        self.assertEqual(self.impact("verify", {"verify": {"level": "high"}})["label"], "high")
        self.assertEqual(self.impact("verify")["label"], "medium")
        self.assertEqual(self.impact("feedback", {"plan": {"level": "low"}}, {"status": "failed"})["label"], "medium")
        self.assertEqual(self.impact("feedback", {"plan": {"level": "low"}}, {"status": "passed"})["label"], "low")

    def test_ship_pause_blocked_by_failed_ci_is_at_least_medium(self):
        self.assertEqual(self.impact("ship", {"ship": {"level": "very-low"}}, {"status": "failed"})["label"], "medium")
        self.assertEqual(self.impact("ship", None, {"status": "failed"})["label"], "medium")

    def test_feedback_pause_blocked_by_ci_is_a_ci_failure(self):
        self.assertEqual(
            self.impact("feedback", None, {"status": "blocked"}),
            {"label": "medium", "level": None, "source": "CI failure"},
        )
        self.assertEqual(self.impact("feedback", {"plan": {"level": "low"}}, {"status": "blocked"})["label"], "medium")

    def test_ship_pause_blocked_by_ci_is_a_ci_failure(self):
        self.assertEqual(
            self.impact("ship", None, {"status": "blocked"}),
            {"label": "medium", "level": None, "source": "CI failure"},
        )

    def test_no_rating_outside_ci_failure_means_no_chip(self):
        run, gate = card_run("ship")
        self.assertIsNone(approvals.decision_impact(run, gate))
        self.assertNotIn("class='impact", approvals._card(run, gate, "t"))

    def test_is_deterministic_and_leaves_the_run_alone(self):
        run, gate = card_run("verify", {"plan": {"level": "very-low"}}, {"status": "failed"})
        before = json.dumps(run, sort_keys=True)
        self.assertEqual(approvals.decision_impact(run, gate), approvals.decision_impact(run, gate))
        self.assertEqual(json.dumps(run, sort_keys=True), before)


class ConciseCardTests(unittest.TestCase):
    def test_chip_shows_once_in_the_header_and_not_by_questions(self):
        run, gate = card_run("plan", {"plan": {"level": "high"}}, plan={"open_questions": ["Which table?"]})
        card = approvals._card(run, gate, "t")
        self.assertEqual(card.count("class='impact"), 1)
        self.assertIn("<span class='impact r-high' title='from the plan risk rating: high'>high impact</span>",
                      card[:card.index("</header>")])
        self.assertIn("Which table?", card[card.index("<form"):])

    def test_raised_impact_says_why_in_its_title(self):
        run, gate = card_run("verify", {"verify": {"level": "low"}})
        self.assertIn("title='from the verify risk rating: low, raised to at least medium for a CI failure'",
                      approvals._card(run, gate, "t"))

    def test_blocked_ship_warns_that_approve_pauses_again(self):
        approve = "<button class=approve name=decision value=approved>"
        for extra, expected in (({"placeholders": [{"file": "a", "what": "bucket"}]}, "the placeholders are filled"),
                                ({"ci": {"status": "failed"}}, "CI is green")):
            run, gate = card_run("ship", **extra)
            card = approvals._card(run, gate, "t")
            self.assertIn("<p class=note>Approve will pause again until", card)
            self.assertIn(expected, card)
            self.assertIn(approve, card)
        run, gate = card_run("ship", ci={"status": "passed"})
        card = approvals._card(run, gate, "t")
        self.assertNotIn("class=note", card)
        self.assertIn(approve, card)

    def test_verify_terminal_commands_sit_in_more_detail(self):
        run, gate = card_run("verify")
        detail = more_detail(approvals._card(run, gate, "t"))
        for cmd in ("/factory resume r-1 --rerun-ci", "/factory resume r-1 --approve --skip-ci"):
            self.assertIn(f"<code>{cmd}</code><button class=copy type=button data-copy='{cmd}'>Copy</button>", detail)
        run, gate = card_run("plan")
        card = approvals._card(run, gate, "t")
        self.assertIn("/factory resume r-1 --approve</code>", more_detail(card))
        self.assertNotIn("--rerun-ci", card)
        self.assertNotIn("--skip-ci", card)

    def test_no_section_opens_by_default(self):
        run, gate = card_run("verify", placeholders=["x"], ci={"runs": [{"summary": "boom"}]})
        card = approvals._card(run, gate, "t")
        self.assertNotIn("<details class=sec open", card)
        self.assertNotIn(" open>", card)

    def test_steps_touchpoints_and_files_sit_in_more_detail(self):
        run, gate = card_run("plan", plan={"summary": "Add sort", "steps": ["step one"], "files": ["a.py"]},
                             touchpoints=[{"kind": "di", "what": "none", "done": True}])
        card = approvals._card(run, gate, "t")
        detail = more_detail(card)
        for text in ("step one", "Touchpoints (1/1 done)", "Files (1)", "a.py", "app", "r-1"):
            self.assertIn(text, detail)
        self.assertNotIn("step one", card.replace(detail, ""))

    def test_glance_counts_skip_zero_and_flag_warnings(self):
        run, gate = card_run("ship", plan={"files": ["a", "b"]}, placeholders=["p"],
                             touchpoints=[{"done": True}, {"done": False}])
        card = approvals._card(run, gate, "t")
        self.assertIn("<div class=glance><span class='chip'>2 files</span>"
                      "<span class='chip'>1/2 touchpoints done</span>"
                      "<span class='chip warn'>1 placeholders</span></div>", card)
        self.assertNotIn("not verified</span>", card)
        run, gate = card_run("ship")
        self.assertNotIn("class=glance", approvals._card(run, gate, "t"))

    def test_qa_concerns_show_in_glance_and_more_detail_escaped(self):
        run, gate = card_run("ship", qa={"concerns": ["<b>flaky</b>", "slow"]})
        card = approvals._card(run, gate, "t")
        self.assertIn("<span class='chip warn'>2 QA concerns</span>", card)
        self.assertIn("<summary>QA concerns (2)</summary><ul><li>&lt;b&gt;flaky&lt;/b&gt;</li><li>slow</li></ul>",
                      more_detail(card))
        self.assertNotIn("<b>flaky</b>", card)

    def test_no_qa_concerns_means_no_chip_or_section(self):
        for extra in ({}, {"qa": {}}, {"qa": {"concerns": []}}):
            with self.subTest(extra=extra):
                run, gate = card_run("ship", **extra)
                self.assertNotIn("QA concerns", approvals._card(run, gate, "t"))

    def test_plan_summary_is_inline(self):
        run, gate = card_run("plan", plan={"summary": "Add <b>sort</b>"})
        card = approvals._card(run, gate, "t")
        self.assertIn("<div class=context><b>Plan:</b> Add &lt;b&gt;sort&lt;/b&gt;</div>", card)

    def test_verify_ci_failure_is_inline(self):
        run, gate = card_run("verify", ci={"runs": [{"summary": "tests red"}]})
        card = approvals._card(run, gate, "t")
        self.assertIn("<div class=context><b>Last CI failure:</b> tests red</div>", card)

    def test_feedback_ci_failure_pause_shows_ci_commands_and_failure_context(self):
        run, gate = card_run("feedback", ci={"status": "failed", "runs": [{"summary": "tests red"}]})
        card = approvals._card(run, gate, "t")
        detail = more_detail(card)
        self.assertIn("/factory resume r-1 --rerun-ci</code>", detail)
        self.assertIn("/factory resume r-1 --approve --skip-ci</code>", detail)
        self.assertIn("<div class=context><b>Last CI failure:</b> tests red</div>", card)

    def test_feedback_blocked_ci_pause_shows_ci_commands_and_context(self):
        run, gate = card_run("feedback", ci={"status": "blocked", "runs": [{"summary": "billing"}]})
        card = approvals._card(run, gate, "t")
        self.assertIn("--rerun-ci", card)
        self.assertIn("<div class=context><b>Last CI failure:</b> billing</div>", card)

    def test_feedback_open_questions_pause_has_no_ci_options_or_context(self):
        run, gate = card_run("feedback", ci={"status": "passed", "runs": [{"summary": "old red"}]})
        card = approvals._card(run, gate, "t")
        self.assertNotIn("--rerun-ci", card)
        self.assertNotIn("--skip-ci", card)
        self.assertNotIn("<div class=context>", card)
        self.assertNotIn("old red", card)


class ServerTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), approvals.Handler)
        self.port = self.server.server_address[1]
        approvals.Handler.token, approvals.Handler.port = "secret", self.port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, host=None, origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": host or f"127.0.0.1:{self.port}",
                   "Content-Type": "application/x-www-form-urlencoded"}
        if origin:
            headers["Origin"] = origin
        conn.request(method, path, urllib.parse.urlencode(body) if body else None, headers)
        resp = conn.getresponse()
        self.last_body = resp.read().decode()
        conn.close()
        return resp.status

    def test_page_needs_token_and_loopback_host(self):
        self.assertEqual(self.request("GET", "/?token=secret"), 200)
        self.assertEqual(self.request("GET", "/"), 403)
        self.assertEqual(self.request("GET", "/?token=wrong"), 403)
        self.assertEqual(self.request("GET", "/?token=secret", host="evil.example:80"), 403)

    def test_runs_page_is_served_with_the_same_token_checks(self):
        self.assertEqual(self.request("GET", "/runs?token=secret"), 200)
        self.assertEqual(self.request("GET", "/runs"), 403)
        self.assertEqual(self.request("GET", "/runs?token=secret", host="evil.example:80"), 403)

    def test_runs_page_caps_rows_unless_all_is_asked_for(self):
        for n in range(3):
            state.save(state.new_run("jira", f"PROJ-{n}", "/repo", "Sort orders"))
        with mock.patch("foundry.approvals.DEFAULT_LIMIT", 1):
            self.assertEqual(self.request("GET", "/runs?token=secret"), 200)
            self.assertEqual(self.last_body.count("<tr class='run "), 1)
            self.assertIn("2 older runs hidden", self.last_body)
            self.assertEqual(self.request("GET", "/runs?token=secret&all=1"), 200)
            self.assertEqual(self.last_body.count("<tr class='run "), 3)
            self.assertNotIn("older runs hidden", self.last_body)

    def test_post_needs_token_and_same_origin(self):
        rid = paused_run()
        form = {"run_id": rid, "decision": "approved", "token": "secret"}
        self.assertEqual(self.request("POST", "/decide", {**form, "token": "x"}), 403)
        self.assertEqual(self.request("POST", "/decide", form, origin="https://evil.example"), 403)
        self.assertIsNotNone(state.pending_gate(state.load(rid)))
        self.assertEqual(self.request("POST", "/decide", form, origin=f"http://127.0.0.1:{self.port}"), 303)
        self.assertEqual(state.latest_decision(state.load(rid))["via"], "ui")


if __name__ == "__main__":
    unittest.main()
