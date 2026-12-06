import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import dashboard, insights, live, state

PR = "https://github.com/o/r/pull/7"
_ids = iter(range(1, 10_000))


def make_worktree():
    path = tempfile.mkdtemp()
    open(os.path.join(path, ".git"), "w").close()  # a worktree's .git is a file
    return path


def make_run(status="done", stage="done", pr_state="open", repo=None, **extra):
    run = state.new_run("jira", f"PROJ-{next(_ids)}", repo or make_worktree(), "Sort orders")  # run ids are per second
    run.update(status=status, stage=stage, **extra)
    if pr_state:
        run["pr"] = {"number": 7, "url": PR, "state": pr_state}
    state.save(run)
    return run


def thread(resolved=False, first_comment="SUBMITTED"):
    return {"isResolved": resolved, "comments": {"nodes": [{"state": first_comment}]}}


def fake_gh(pr=None, threads=None, fail=False):
    """`threads` is a list of nodes, or a list of pages (lists of nodes)."""
    def gh(args):
        if fail:
            raise RuntimeError("gh: could not resolve host")
        if args[0] == "pr":
            return pr or {"state": "OPEN", "isDraft": False, "reviewDecision": "CHANGES_REQUESTED", "statusCheckRollup": [
                {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "FAILURE",
                 "detailsUrl": "https://ci/1"},
                {"__typename": "StatusContext", "context": "lint", "state": "SUCCESS"}]}
        nodes = threads if threads is not None else [thread(), thread(resolved=True)]
        pages = nodes if nodes and isinstance(nodes[0], list) else [nodes]
        index = next((int(arg[3:]) for arg in args if arg.startswith("c=p")), 0)
        more = index + 1 < len(pages)
        page_info = {"hasNextPage": more, "endCursor": f"p{index + 1}" if more else None}
        return {"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": page_info,
                                                                        "nodes": pages[index]}}}}}
    return gh


class Isolated(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": tempfile.mkdtemp()})
        patcher.start()
        self.addCleanup(patcher.stop)


class ChecksTests(unittest.TestCase):
    def test_any_failure_wins_then_pending_then_pass(self):
        fail = {"__typename": "CheckRun", "name": "a", "status": "COMPLETED", "conclusion": "FAILURE"}
        run_ = {"__typename": "CheckRun", "name": "b", "status": "IN_PROGRESS"}
        ok = {"__typename": "StatusContext", "context": "c", "state": "SUCCESS"}
        err = {"__typename": "StatusContext", "context": "jenkins", "state": "ERROR"}
        self.assertEqual(live.summarize_checks([fail, run_, ok])["status"], "fail")
        self.assertEqual(live.summarize_checks([run_, ok])["status"], "pending")
        self.assertEqual(live.summarize_checks([ok])["status"], "pass")
        self.assertEqual(live.summarize_checks([err])["failed"][0]["name"], "jenkins")
        self.assertEqual(live.summarize_checks([])["status"], "none")


class GhTests(unittest.TestCase):
    def test_gh_output_is_decoded_as_utf8_whatever_the_locale(self):
        real_run = subprocess.run
        emit = """import sys; sys.stdout.buffer.write('{"name": "\\u270f"}'.encode('utf-8'))"""

        def run_stub_gh(_command, **kwargs):
            return real_run([sys.executable, "-c", emit], **kwargs)

        with mock.patch.object(live.subprocess, "run", run_stub_gh):
            self.assertEqual(live._gh(["pr", "view"]), {"name": "✏"})


class RefreshTests(Isolated):
    def test_fetch_reads_state_checks_review_and_unresolved_threads(self):
        result = live.refresh(make_run(), fake_gh())
        self.assertEqual((result["state"], result["review"], result["unresolved"]), ("open", "changes_requested", 1))
        self.assertEqual(result["checks"]["failed"], [{"name": "build", "url": "https://ci/1"}])

    def test_unresolved_threads_are_counted_across_every_page(self):
        calls = []
        gh = fake_gh(threads=[[thread(), thread(resolved=True)], [thread(), thread()]])
        result = live.fetch(PR, lambda args: calls.append(args) or gh(args))
        self.assertEqual(result["unresolved"], 3)
        threads_calls = [c for c in calls if c[:2] == ["api", "graphql"]]
        self.assertEqual(len(threads_calls), 2)
        self.assertIn("c=p1", threads_calls[1])

    def test_threads_only_in_an_unsubmitted_review_are_not_counted(self):
        calls = []
        gh = fake_gh(threads=[thread(), thread(first_comment="PENDING")])
        result = live.fetch(PR, lambda args: calls.append(args) or gh(args))
        self.assertEqual(result["unresolved"], 1)
        self.assertIn("comments(first:1){nodes{state}}", " ".join(calls[1]))

    def test_failure_keeps_last_good_status_and_records_the_error(self):
        run = make_run()
        live.refresh(run, fake_gh())
        result = live.refresh(run, fake_gh(fail=True))
        self.assertEqual(result["unresolved"], 1)
        self.assertIn("could not resolve host", result["error"])

    def test_merged_or_closed_prs_and_runs_without_a_pr_are_not_refreshed(self):
        run = make_run()
        self.assertTrue(live.needs_refresh(run))
        live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}))
        self.assertFalse(live.needs_refresh(run))
        self.assertFalse(live.needs_refresh(make_run(pr_state=None)))

    def test_only_reads_from_github(self):
        calls = []
        gh = fake_gh()
        live.refresh(make_run(), lambda args: calls.append(args) or gh(args))
        self.assertEqual([c[:2] for c in calls], [["pr", "view"], ["api", "graphql"]])
        self.assertNotIn("mutation", " ".join(calls[1]))


class AttentionTests(Isolated):
    def test_done_run_with_red_ci_comments_and_changes_requested_needs_attention(self):
        run = make_run()
        lv = live.refresh(run, fake_gh())
        self.assertEqual([k for k, _ in dashboard.attention(run, lv)], ["ci", "comments", "changes"])

    def test_saved_ci_failure_counts_until_live_status_arrives(self):
        run = make_run(ci={"status": "failed"})
        self.assertEqual(dashboard.attention(run, {}), [("ci", "CI red")])

    def test_merged_pr_needs_nothing_and_is_ready_to_clean(self):
        run = make_run()
        lv = live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}, threads=[thread()]))
        self.assertEqual(dashboard.attention(run, lv), [])
        self.assertTrue(dashboard.cleanable(run, lv))

    def test_open_pr_or_missing_worktree_is_not_cleanable(self):
        self.assertFalse(dashboard.cleanable(make_run(), {"state": "open"}))
        gone = make_run(repo="/nonexistent/worktree")
        self.assertFalse(dashboard.cleanable(gone, {"state": "merged"}))

    def test_empty_leftover_directory_is_not_cleanable_or_counted(self):
        leftover = make_run(repo=tempfile.mkdtemp())
        live.refresh(leftover, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}))
        self.assertFalse(dashboard.has_worktree(leftover))
        self.assertFalse(dashboard.cleanable(leftover, {"state": "merged"}))
        self.assertIn("Worktree removed", dashboard.render(state.all_runs(), "tok"))
        self.assertNotIn("data-flags='clean'", dashboard.render(state.all_runs(), "tok"))

    def test_msys_drive_path_is_normalised_on_windows_only(self):
        expected = "c:/Users/x" if os.name == "nt" else "/c/Users/x"
        self.assertEqual(dashboard._worktree_path("/c/Users/x").as_posix(), expected)
        self.assertEqual(dashboard._worktree_path("/home/x").as_posix(), "/home/x")

    def test_page_title_and_alerts_list_what_needs_you(self):
        run = make_run()
        live.refresh(run, fake_gh())
        page = dashboard.render(state.all_runs(), "tok")
        self.assertIn("<title>(3) Runs", page)
        self.assertIn('<h1><span aria-hidden="true">🏭 </span>Code Foundry</h1>', page)
        meta = page.split("name=foundry-alerts content=\"", 1)[1].split("\"", 1)[0]
        import html
        alerts = json.loads(html.unescape(meta))
        self.assertEqual(alerts[0]["k"], f"{run['run_id']}:ci")
        self.assertIn("data-flags='attn'", page)

    def test_limited_run_needs_attention_with_its_kind_and_reset(self):
        run = make_run(status=state.LIMITED, stage="build", pr_state=None,
                       limit={"kind": "usage", "resets_at": "2026-01-01T12:00:00+00:00", "resets_hint": None})
        self.assertEqual(dashboard.attention(run, {}),
                         [(state.LIMITED, "usage limit (usage), resets 2026-01-01T12:00:00+00:00")])
        run["limit"] = {"kind": "rate", "resets_hint": "resets 3pm"}
        self.assertEqual(dashboard.attention(run, {})[0][1], "usage limit (rate), resets resets 3pm")
        run["limit"] = {}
        self.assertEqual(dashboard.attention(run, {})[0][1], "usage limit (unknown), resets unknown")

    def test_attention_flags_show_icons(self):
        live.refresh(make_run(), fake_gh())
        page = dashboard.render(state.all_runs(), "tok")
        self.assertIn("<span class='flag f-ci'><span class=ico aria-hidden=true>🔴</span> CI red</span>", page)
        self.assertIn("<span class='flag f-comments'><span class=ico aria-hidden=true>💬</span> 1 unresolved comment</span>",
                      page)
        self.assertIn("<span class='flag f-changes'><span class=ico aria-hidden=true>✏️</span> changes requested</span>",
                      page)


MERGED = {"state": "MERGED", "statusCheckRollup": []}


def fake_guard(result=None, error=None):
    def guard(run):
        guard.calls += 1
        if error:
            raise error
        return result or {"missed": [], "final_head": "abc", "uncertain": False}
    guard.calls = 0
    return guard


class MissedCommitTests(Isolated):
    """Closing a paused run checks for commits the PR left out, and marks the fixes that were lost."""

    def close(self, guard, **extra):
        run = make_run(status="paused", stage="verify", **extra)
        live.refresh(run, fake_gh(pr=MERGED), guard=guard)
        return state.load(run["run_id"])

    def test_missed_fix_commit_marks_the_finding_and_lists_the_sha(self):
        review = {"findings": [{"outcome": "fixed", "commit": "aaa"}, {"outcome": "fixed", "commit": "bbb"}]}
        after = self.close(fake_guard({"missed": ["bbb"], "final_head": "abc", "uncertain": True}), review=review)
        self.assertEqual([f["outcome"] for f in after["review"]["findings"]], ["fixed", "missed-merge"])
        self.assertIn("bbb", after["unverified"][-1])
        self.assertIn("did get in", after["unverified"][-1])
        self.assertEqual(after["status"], "done")

    def test_missed_fix_commit_marks_the_feedback_item(self):
        feedback = {"items": [{"outcome": "fixed", "commit": "bbb"}, {"outcome": "fixed"}]}
        after = self.close(fake_guard({"missed": ["bbb"], "final_head": "abc", "uncertain": False}), feedback=feedback)
        self.assertEqual([i["outcome"] for i in after["feedback"]["items"]], ["missed-merge", "missed-merge"])

    def test_permanent_guard_error_closes_the_run_with_a_note(self):
        after = self.close(fake_guard(error=FileNotFoundError("no worktree")))
        self.assertEqual(after["status"], "done")
        self.assertIn("Could not check", after["unverified"][-1])
        self.assertIn("no worktree", after["unverified"][-1])

    def test_transient_guard_error_leaves_the_run_open_to_retry(self):
        run = make_run(status="paused", stage="verify", review={"findings": [{"outcome": "fixed", "commit": "aaa"}]})
        live.refresh(run, fake_gh(pr=MERGED), guard=fake_guard(error=RuntimeError("gh: no network")))
        after = state.load(run["run_id"])
        self.assertEqual((after["status"], after["review"]["findings"][0]["outcome"]), ("paused", "fixed"))
        self.assertTrue(live.needs_refresh(after))
        live.refresh(run, fake_gh(pr=MERGED), guard=fake_guard({"missed": ["aaa"], "final_head": "abc", "uncertain": False}))
        retried = state.load(run["run_id"])
        self.assertEqual((retried["status"], retried["review"]["findings"][0]["outcome"]), ("done", "missed-merge"))
        self.assertFalse(live.needs_refresh(retried))

    def test_short_sha_matches_a_full_missed_sha(self):
        full = "bbbbbbb" + "0" * 33
        review = {"findings": [{"outcome": "fixed", "commit": "bbbbbbb"}, {"outcome": "fixed", "commit": "aaaaaaa"}]}
        after = self.close(fake_guard({"missed": [full], "final_head": "abc", "uncertain": False}), review=review)
        self.assertEqual([f["outcome"] for f in after["review"]["findings"]], ["missed-merge", "fixed"])

    def test_note_names_the_branch_to_keep(self):
        after = self.close(fake_guard({"missed": ["bbb"], "final_head": "abc", "uncertain": False}),
                           branch="factory/PROJ-1-sort")
        self.assertIn("Keep the local branch factory/PROJ-1-sort", after["unverified"][-1])

    def test_failed_and_limited_runs_get_missed_merge_marking_too(self):
        for status in ("failed", state.LIMITED):
            run = make_run(status=status, stage="verify", review={"findings": [{"outcome": "fixed", "commit": "bbb"}]})
            live.refresh(run, fake_gh(pr=MERGED), guard=fake_guard({"missed": ["bbb"], "final_head": "a", "uncertain": False}))
            self.assertEqual(state.load(run["run_id"])["review"]["findings"][0]["outcome"], "missed-merge")

    def test_in_review_run_never_runs_the_guard(self):
        guard = fake_guard()
        run = make_run(status="in-review")
        live.refresh(run, fake_gh(pr=MERGED), guard=guard)
        self.assertEqual(guard.calls, 0)

    def test_nothing_missed_leaves_fixed_findings_fixed(self):
        review = {"findings": [{"outcome": "fixed", "commit": "aaa"}, {"outcome": "fixed"}]}
        after = self.close(fake_guard(), review=review)
        self.assertEqual([f["outcome"] for f in after["review"]["findings"]], ["fixed", "fixed"])
        self.assertIn("No commits were left out", after["unverified"][-1])

    def test_missed_commits_leave_a_followup_pending_marker(self):
        guard = fake_guard({"missed": ["bbb", "ccc"], "final_head": "abc", "uncertain": True})
        after = self.close(guard, branch="factory/PROJ-1-sort")
        self.assertEqual(after["closeout"]["followup_pending"], {
            "pr_number": 7, "pr_state": "merged", "stage": "verify", "final_head": "abc",
            "missed": ["bbb", "ccc"], "uncertain": True, "branch": "factory/PROJ-1-sort"})

    def test_no_marker_for_a_dry_run_a_guard_error_or_nothing_missed(self):
        missed = {"missed": ["bbb"], "final_head": "abc", "uncertain": False}
        for guard, extra in ((fake_guard(missed), {"dry_run": True}),
                             (fake_guard(error=FileNotFoundError("no worktree")), {}),
                             (fake_guard(), {})):
            self.assertNotIn("closeout", self.close(guard, **extra))


class FollowupPendingAttentionTests(Isolated):
    PENDING = {"followup_pending": {"pr_number": 7, "missed": ["bbb"]}}

    def test_pending_followup_needs_you_and_is_an_alert(self):
        run = make_run(closeout=self.PENDING)
        label = f"follow-up pending: run /factory status {run['run_id']} to file it"
        self.assertEqual(dashboard.attention(run, {}), [("followup", label)])
        self.assertEqual([k for k, _ in dashboard.alerts([run], {run["run_id"]: {}})], [f"{run['run_id']}:followup"])

    def test_no_marker_or_a_cleared_one_needs_nothing(self):
        self.assertEqual(dashboard.attention(make_run(), {}), [])
        self.assertEqual(dashboard.attention(make_run(closeout={"followup_pending": None}), {}), [])

    def test_pending_followup_blocks_cleaning(self):
        merged = {"state": "merged"}
        self.assertTrue(dashboard.cleanable(make_run(closeout={"followup_pending": None}), merged))
        self.assertFalse(dashboard.cleanable(make_run(closeout=self.PENDING), merged))

    def test_card_says_keep_while_followup_is_pending(self):
        page = dashboard.render([make_run(closeout=self.PENDING)], "tok")
        self.assertIn("Keep: follow-up pending", page)
        self.assertNotIn("Safe to clean", page)

    def test_rendered_page_shows_the_label(self):
        run = make_run(closeout=self.PENDING)
        page = dashboard.render([run], "tok")
        self.assertIn(f"follow-up pending: run /factory status {run['run_id']} to file it", page)


class DoneTests(Isolated):
    """A run with a PR is only done once the PR is merged or closed."""

    def test_merged_pr_moves_an_in_review_run_to_done(self):
        run = make_run(status="in-review")
        live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}))
        after = state.load(run["run_id"])
        self.assertEqual((after["status"], after["pr"]["state"]), ("done", "merged"))
        self.assertEqual(state.read_events(run["run_id"])[-1]["kind"], "pr-merged")

    def test_open_pr_stays_in_review_and_is_not_cleanable(self):
        run = make_run(status="in-review")
        lv = live.refresh(run, fake_gh())
        self.assertEqual(state.load(run["run_id"])["status"], "in-review")
        self.assertFalse(dashboard.cleanable(state.load(run["run_id"]), lv))

    def test_a_run_a_skill_is_working_on_is_never_overwritten(self):
        run = make_run(status="running", stage="feedback")
        live.refresh(run, fake_gh(pr={"state": "CLOSED", "statusCheckRollup": []}))
        self.assertEqual(state.load(run["run_id"])["status"], "running")

    def test_pr_merged_while_paused_closes_the_run_and_says_what_was_skipped(self):
        for status in ("paused", "failed", state.LIMITED):
            run = make_run(status=status, stage="verify")
            live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}), guard=fake_guard())
            after = state.load(run["run_id"])
            self.assertEqual((after["status"], after["pr"]["state"]), ("done", "merged"))
            self.assertTrue(after["pr"]["outside_factory"])
            self.assertIn(f"while the run was {status} at verify", after["unverified"][0])

    def test_in_review_run_finished_normally_is_not_marked_outside_the_factory(self):
        run = make_run(status="in-review")
        live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}))
        self.assertNotIn("outside_factory", state.load(run["run_id"])["pr"])

    def test_failed_fetch_never_finishes_a_run(self):
        run = make_run(status="in-review")
        live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}))
        other = make_run(status="in-review")
        (state.run_dir(other["run_id"]) / "live.json").write_text('{"state": "merged"}')
        live.refresh(other, fake_gh(fail=True))
        self.assertEqual(state.load(other["run_id"])["status"], "in-review")

    def test_merged_pr_freezes_the_run_metrics(self):
        run = make_run(status="in-review")
        live.refresh(run, fake_gh(pr={"state": "MERGED", "statusCheckRollup": []}))
        metrics = state.load(run["run_id"])["metrics"]
        self.assertEqual((metrics["version"], metrics["outcome"]), (insights.VERSION, "merged"))
        self.assertIn("frozen_at", metrics)

    def test_failed_fetch_or_open_pr_writes_no_metrics(self):
        failed = make_run(status="in-review")
        live.refresh(failed, fake_gh(fail=True))
        still_open = make_run(status="in-review")
        live.refresh(still_open, fake_gh())
        for run in (failed, still_open):
            self.assertNotIn("metrics", state.load(run["run_id"]))

    def test_in_review_run_is_refreshed_even_if_cached_as_merged(self):
        run = make_run(status="in-review")
        (state.run_dir(run["run_id"]) / "live.json").write_text('{"state": "merged"}')
        self.assertTrue(live.needs_refresh(run))

    def test_dry_run_without_a_pr_is_cleanable_but_a_done_run_without_one_is_not(self):
        self.assertTrue(dashboard.cleanable(make_run(pr_state=None, dry_run=True), {}))
        self.assertFalse(dashboard.cleanable(make_run(pr_state=None, dry_run=True, repo=tempfile.mkdtemp()), {}))
        self.assertFalse(dashboard.cleanable(make_run(pr_state=None), {}))

    def test_in_review_run_offers_address(self):
        run = make_run(status="in-review")
        self.assertIn(f"/factory address {run['run_id']}", dashboard.render(state.all_runs()))


class NoCodeRunTests(Isolated):
    def no_code_run(self, **extra):
        return make_run(pr_state=None, plan={"no_code": True}, **extra)

    def test_done_run_is_cleanable_once_its_comment_is_posted(self):
        run = self.no_code_run(delivery={"comment": {"status": "posted"}})
        self.assertTrue(dashboard.cleanable(run, {}))
        self.assertFalse(dashboard.cleanable(self.no_code_run(delivery={"comment": {"status": "failed"}}), {}))
        self.assertIn("Safe to clean: the result comment is posted.", dashboard.render([run]))

    def test_steps_are_plan_then_deliver_with_no_build_verify_or_ship(self):
        page = dashboard.render([self.no_code_run(status="paused", stage="deliver")])
        self.assertIn("<span class=chip>deliver</span><span class=steps aria-hidden=true>"
                      "<i class='past' title='intake'></i><i class='past' title='plan'></i>"
                      "<i class='now' title='deliver'></i></span>", page)
        self.assertIn("No PR: this run delivers a comment", page)

    def test_failed_delivery_needs_attention(self):
        run = self.no_code_run(status="failed", stage="deliver")
        self.assertEqual(dashboard.attention(run, {}), [("failed", "failed")])

    def test_no_code_runs_are_left_out_of_average_ci_loops(self):
        make_run(ci={"loops": 2})
        self.no_code_run(ci={"loops": 0})
        self.assertIn("<b>2.0</b>", dashboard.render(state.all_runs()))


class RunsTableLimitTests(Isolated):
    def make_many(self, n):
        for i in range(n):
            make_run(pr_state=None, updated_at=f"2026-01-01T00:{i:02d}:00+00:00")

    def test_cap_keeps_urgent_rows_and_newest_and_the_total_tile(self):
        paused = make_run(pr_state=None, status="paused", stage="plan", updated_at="2025-01-01T00:00:00+00:00",
                          gates=[{"stage": "plan", "decision": "pause", "why": "x"}])
        self.make_many(5)
        page = dashboard.render(state.all_runs(), limit=2)
        self.assertEqual(page.count("<tr class='run "), 3)
        self.assertIn(f"data-item='{paused['source']['id']}'", page)
        self.assertIn("3 older runs hidden. Run factory-dashboard --all, or open /runs?all=1 when serving.", page)
        self.assertIn("<b>6</b><span><span class=ico aria-hidden=true>📋</span> Runs", page)

    def test_limit_zero_renders_every_run_without_footer(self):
        self.make_many(5)
        page = dashboard.render(state.all_runs(), limit=0)
        self.assertEqual(page.count("<tr class='run "), 5)
        self.assertNotIn("older runs hidden", page)

    def test_live_status_is_loaded_once_per_run_per_render(self):
        self.make_many(3)
        with mock.patch.object(live, "load", wraps=live.load) as load:
            dashboard.render(state.all_runs(), "tok")
        self.assertEqual(load.call_count, 3)


class DryRunTests(Isolated):
    def test_dry_runs_are_labelled_and_searchable_on_both_pages(self):
        from foundry import approvals
        dry = make_run(pr_state=None, dry_run=True, status="paused", stage="plan",
                       gates=[{"stage": "plan", "decision": "pause", "why": "x"}])
        make_run()
        runs_page = dashboard.render(state.all_runs(), "tok")
        self.assertEqual(runs_page.count("<span class=dry"), 1)
        self.assertIn("dry run", runs_page.split(f"data-item='{dry['source']['id']}'")[0].rsplit("data-search=", 1)[1])
        self.assertIn("<span class=dry", approvals.render_page("tok"))


class FeedbackTests(Isolated):
    def test_rounds_show_newest_first_with_drafted_replies_to_copy(self):
        url = PR + "#discussion_r1"
        run = make_run(feedback={"reply": "draft", "items": [
            {"id": "a", "url": url, "kind": "change", "summary": "Use <b>flag</b>", "outcome": "fixed",
             "commit": "abc", "path": "src/X.cs", "line": 3, "round": 2},
            {"id": "b", "url": PR + "#discussion_r0", "kind": "question", "summary": "Why?", "round": 1}]})
        (state.run_dir(run["run_id"]) / "feedback-replies.md").write_text(
            f"# Round 2\n\n## me: X.cs:3\n{url}\n\n> code-foundry: Fixed in abc.\n> Second line.\n")
        page = dashboard.render(state.all_runs())
        self.assertLess(page.index("Round 2"), page.index("Round 1"))
        self.assertIn("Use &lt;b&gt;flag&lt;/b&gt;", page)
        self.assertIn("data-copy='code-foundry: Fixed in abc.\nSecond line.'", page)
        self.assertIn(f"<a href='{url}' target=_blank", page)


if __name__ == "__main__":
    unittest.main()
