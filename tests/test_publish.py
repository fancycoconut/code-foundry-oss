import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401  (puts lib/ on sys.path)

from foundry import cli, publish, state


def make_run(item="42", **extra) -> dict:
    run = state.new_run("github", item, "/nowhere/repo-a", title=f"Ticket {item}")
    run.update(extra)
    state.save(run)
    return run


class PublishTestCase(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        patcher = mock.patch.dict(os.environ, {"FACTORY_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        no_defaults = mock.patch("foundry.config.load_defaults", return_value={})
        no_defaults.start()
        self.addCleanup(no_defaults.stop)
        publish.save_settings(machine="Home Desktop!", kind="personal")


class SettingsTests(PublishTestCase):
    def test_machine_is_a_stable_path_segment(self):
        self.assertEqual(publish.machine_id(), "Home-Desktop")
        self.assertEqual(publish.doc_slug("a/b c"), "a-b-c")

    def test_hostname_is_the_default_machine(self):
        with mock.patch("socket.gethostname", return_value="WORK-LAPTOP"):
            self.assertEqual(publish.machine_id({}), "work-laptop")

    def test_this_machines_url_wins_over_the_shared_default(self):
        defaults = {"publish": {"artifact_url": "https://claude.ai/artifact/shared"}}
        self.assertEqual(publish.artifact_url({}, defaults), "https://claude.ai/artifact/shared")
        self.assertEqual(publish.artifact_url({"url": "https://claude.ai/artifact/mine"}, defaults),
                         "https://claude.ai/artifact/mine")
        self.assertIsNone(publish.artifact_url({}, {}))

    def test_bad_kind_is_refused(self):
        with self.assertRaises(ValueError):
            publish.save_settings(kind="school")

    def test_page_changed_until_its_sha_is_recorded(self):
        self.assertTrue(publish.status()["page_changed"])
        publish.save_settings(page_sha=publish.page_sha())
        self.assertFalse(publish.status()["page_changed"])


class RunDocTests(PublishTestCase):
    def test_doc_is_plain_data_from_saved_state(self):
        run = make_run(status="paused", stage="plan", gates=[{"stage": "plan", "decision": "pause", "why": "medium"}],
                       pr={"url": "https://github.com/o/r/pull/1", "state": "open"},
                       source={"type": "github", "id": "42", "title": "T", "url": "javascript:alert(1)"})
        with mock.patch("foundry.live.load", side_effect=AssertionError("no live fetch")):
            doc = publish.run_doc(run, [], "m", {})
        self.assertEqual(doc["machine"], "m")
        self.assertEqual(doc["pr_state"], "open")
        self.assertEqual(doc["source_url"], "")  # only https links survive
        self.assertTrue(doc["waiting"])
        self.assertEqual(doc["attention"][0]["key"], "decide")
        self.assertEqual(doc["pauses"], [{"stage": "plan", "why": "medium"}])
        json.dumps(doc)

    def test_a_missed_merge_finding_is_still_open(self):
        findings = [{"outcome": "fixed", "summary": "in"},
                    {"outcome": "missed-merge", "file": "a.py", "line": 3, "summary": "left out"}]
        doc = publish.run_doc(make_run(review={"findings": findings}), [], "m", {})
        self.assertEqual(doc["open_findings"], ["a.py:3 left out"])

    def test_doc_carries_qa_concerns(self):
        run = make_run(qa={"concerns": ["flaky test"]})
        self.assertEqual(publish.run_doc(run, [], "m", {})["qa_concerns"], ["flaky test"])

    def test_doc_without_qa_concerns_has_an_empty_list(self):
        run = make_run()
        for extra in ({}, {"qa": {}}, {"qa": {"concerns": []}}):
            with self.subTest(extra=extra):
                self.assertEqual(publish.run_doc({**run, **extra}, [], "m", {})["qa_concerns"], [])

    def test_doc_metrics_count_unmeasured_agents(self):
        log = [{"kind": "usage", "stage": "verify", "data": {"role": "qa"}}]
        run = make_run()
        with mock.patch("foundry.state.read_events", return_value=log):
            doc = publish.run_doc(run, log, "m", {})
        self.assertEqual((doc["metrics"]["agents"], doc["metrics"]["unmeasured"]), (1, 1))

    def test_doc_metrics_split_by_factory_version(self):
        log = [{"kind": "usage", "stage": "build", "data": {"role": "builder", "tokens": 100, "factory_version": "abc1234"}},
               {"kind": "usage", "stage": "verify", "data": {"role": "qa", "tokens": 50}}]
        run = make_run()
        with mock.patch("foundry.state.read_events", return_value=log):
            doc = publish.run_doc(run, log, "m", {})
        split = doc["metrics"]["by_factory_version"]
        self.assertEqual(split["abc1234"], {"agents": 1, "tokens": 100})
        self.assertEqual(split["unknown"], {"agents": 1, "tokens": 50})

    def test_factory_versions_sharing_a_cut_key_are_summed(self):
        split = {"v" * 40 + "a": {"agents": 1, "tokens": 10}, "v" * 40 + "b": {"agents": 2, "tokens": 5}}
        self.assertEqual(publish._by_factory_version(split), {"v" * 40: {"agents": 3, "tokens": 15}})

    def test_long_text_is_cut(self):
        run = make_run(plan={"summary": "x" * 5000})
        self.assertEqual(len(publish.run_doc(run, [], "m", {})["plan_summary"]), publish.TEXT_LIMIT)

    def test_done_run_without_worktree_is_cleaned(self):
        run = make_run(status="done", stage="done")
        self.assertTrue(publish.run_doc(run, [], "m", {})["cleaned"])

    def test_abandoned_run_carries_its_reason(self):
        entry = {"kind": "superseded", "note": "done in #9", "stage": "verify", "at": "2026-11-30T00:00:00Z"}
        run = make_run(status="abandoned", stage="verify", abandoned=entry)
        self.assertEqual(publish.run_doc(run, [], "m", {})["abandoned"], entry)

    def test_restarted_run_has_no_abandon_reason(self):
        run = make_run(status="running", abandons=[{"kind": "stuck"}])
        self.assertIsNone(publish.run_doc(run, [], "m", {})["abandoned"])


class PlanTests(unittest.TestCase):
    def test_unchanged_docs_are_skipped_and_existing_ones_pinned(self):
        docs = {"runs/a": {"n": 1}, "runs/b": {"n": 2}, "runs/c": {"n": 3}}
        remote = {"runs/a": {"n": 1}, "runs/b": {"n": 1}}
        writes, unchanged = publish.plan_writes(docs, remote, {"runs/a": 4, "runs/b": 7})
        self.assertEqual(unchanged, 1)
        self.assertEqual([(w["doc_id"], w.get("if_version")) for w in writes], [("b", 7), ("c", None)])

    def test_existing_doc_without_version_is_an_error(self):
        with self.assertRaises(ValueError):
            publish.plan_writes({"runs/a": {"n": 2}}, {"runs/a": {"n": 1}}, {})

    def test_batches_hold_at_most_50_writes(self):
        writes = [{"data": {"i": i}} for i in range(120)]
        self.assertEqual([len(b) for b in publish.chunk(writes)], [50, 50, 20])

    def test_batches_stay_under_the_size_limit(self):
        writes = [{"data": {"s": "x" * 400_000}} for _ in range(3)]
        self.assertEqual([len(b) for b in publish.chunk(writes)], [2, 1])


class BuildTests(PublishTestCase):
    def test_build_writes_docs_and_batches(self):
        make_run("1")
        make_run("2")
        result = publish.build()
        self.assertEqual((result["machine"], result["runs"], result["writes"]), ("Home-Desktop", 2, 3))
        batch = json.loads(Path(result["batches"][0]).read_text())
        paths = sorted(f"{w['collection']}/{w['doc_id']}" for w in batch["writes"])
        self.assertTrue(paths[0].startswith("machines/Home-Desktop"))
        self.assertTrue(all(Path(w["file_path"]).is_file() for w in batch["writes"]))
        self.assertTrue(all("if_version" not in w for w in batch["writes"]))
        self.assertTrue(all("data" not in w for w in batch["writes"]))

    def test_second_build_only_writes_changes_and_keeps_missing_runs(self):
        run = make_run("1")
        first = publish.build()
        remote = self.home / "remote"
        for entry in json.loads(Path(first["batches"][0]).read_text())["writes"]:
            target = remote / entry["collection"] / f"{entry['doc_id']}.json"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(Path(entry["file_path"]).read_text())
        machine_doc = remote / "machines" / "Home-Desktop.json"
        machine_doc.write_text(json.dumps({**json.loads(machine_doc.read_text()), "published_at": "2026-01-01T00:00:00+00:00"}))
        gone = remote / "runs" / "Home-Desktop--old-run.json"
        gone.write_text(json.dumps({"machine": "Home-Desktop", "run_id": "old-run"}))
        other = remote / "runs" / "work--x.json"
        other.write_text(json.dumps({"machine": "work", "run_id": "x"}))
        versions = {f"runs/{p.stem}": 1 for p in (remote / "runs").glob("*.json")}
        versions[f"machines/Home-Desktop"] = 3
        second = publish.build(remote, versions)
        writes = json.loads(Path(second["batches"][0]).read_text())["writes"]
        ids = {w["doc_id"]: w for w in writes}
        self.assertEqual(second["unchanged"], 1)  # run 1 didn't change
        self.assertNotIn(f"Home-Desktop--{run['run_id']}", ids)
        self.assertNotIn("work--x", ids)  # another machine's docs are never touched
        self.assertEqual(ids["Home-Desktop--old-run"]["if_version"], 1)
        self.assertTrue(json.loads(Path(ids["Home-Desktop--old-run"]["file_path"]).read_text())["missing_locally"])
        self.assertEqual(ids["Home-Desktop"]["if_version"], 3)

    def test_already_flagged_runs_still_count_as_missing(self):
        gone = self.home / "remote" / "runs" / "Home-Desktop--old-run.json"
        gone.parent.mkdir(parents=True)
        gone.write_text(json.dumps({"machine": "Home-Desktop", "run_id": "old-run", "missing_locally": True}))
        result = publish.build(self.home / "remote", {"runs/Home-Desktop--old-run": 2})
        self.assertEqual((result["missing_locally"], result["writes"]), (1, 1))  # only the machine doc is rewritten

    def test_cli_build_prints_json(self):
        make_run("1")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.publish_main(["build"]), 0)
        self.assertEqual(json.loads(out.getvalue())["runs"], 1)

    def test_cli_rejects_a_bad_versions_file(self):
        bad = self.home / "v.json"
        bad.write_text("[]")
        with redirect_stdout(io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.publish_main(["build", "--versions", str(bad)]), 1)


class PageTests(unittest.TestCase):
    def test_page_is_one_static_file_without_markup_injection(self):
        page = publish.PAGE.read_text(encoding="utf-8")
        self.assertIn("<title>Code Foundry Insights</title>", page)
        self.assertNotIn("innerHTML", page)
        self.assertNotIn("<script src", page)
        self.assertIn("by_factory_version ?? ", page)
        self.assertIn("by_skills_version", page)


if __name__ == "__main__":
    unittest.main()
