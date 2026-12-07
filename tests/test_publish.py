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


MACHINE = "Home-Desktop"
MACHINE_PATH = f"machines/{MACHINE}"


def read_ops(result: dict) -> list[dict]:
    return [op for batch in result["batches"] for op in json.loads(Path(batch).read_text(encoding="utf-8"))["ops"]]


def publish_all(version=1) -> dict:
    """Build and record every batch, as the skill does after db_write accepts it."""
    result = publish.build()
    for batch in result["batches"]:
        ops = json.loads(Path(batch).read_text(encoding="utf-8"))
        publish.record_written(ops, [version] * len(ops["ops"]))
    return result


class ChunkTests(unittest.TestCase):
    def test_batches_hold_at_most_50_ops(self):
        writes = [{"data": {"i": i}} for i in range(120)]
        self.assertEqual([len(b) for b in publish.chunk(writes)], [50, 50, 20])

    def test_batches_stay_under_60_kb(self):
        writes = [{"data": {"s": "x" * 25_000}} for _ in range(3)]
        self.assertEqual([len(b) for b in publish.chunk(writes)], [2, 1])


class RecordTests(PublishTestCase):
    def test_saved_record_loads_back(self):
        record = {"machine": MACHINE, "published_at": "t", "docs": {}}
        publish.save_record(record)
        self.assertEqual(publish.load_record(), record)

    def test_a_record_from_another_machine_name_is_ignored(self):
        publish.save_record({"machine": "old-name", "published_at": "t", "docs": {}})
        self.assertEqual(publish.load_record(), {})
        self.assertIsNone(publish.status()["record"])

    def test_written_batch_is_recorded_for_this_machine_only(self):
        mine = {"machine": MACHINE, "published_at": "2026-01-01"}
        batch = {"ops": [{"op": "set", "path": "runs/work--x", "data": {"machine": "work"}},
                         {"op": "update", "path": "runs/work--y", "data": {"missing_locally": True}},
                         {"op": "set", "path": MACHINE_PATH, "data": mine}]}
        record = publish.record_written(batch, [1, 2, 3])
        self.assertEqual(list(record["docs"]), [MACHINE_PATH])
        self.assertEqual(record["published_at"], "2026-01-01")
        self.assertEqual(publish.status()["record"], {"version": 3, "published_at": "2026-01-01", "docs": 1})

    def test_update_keeps_the_hash_and_marks_the_run_missing(self):
        path = f"runs/{MACHINE}--a"
        publish.record_written({"ops": [{"op": "set", "path": path, "data": {"machine": MACHINE}}]}, [1])
        before = publish.load_record()["docs"][path]
        publish.record_written({"ops": [{"op": "update", "path": path, "data": {"missing_locally": True}}]}, [2])
        self.assertEqual(publish.load_record()["docs"][path], {**before, "version": 2, "missing_locally": True})

    def test_versions_must_match_the_ops(self):
        with self.assertRaises(ValueError):
            publish.record_written({"ops": [{"op": "set", "path": MACHINE_PATH, "data": {}}]}, [])

    def test_rebuild_replaces_the_record_with_this_machines_documents(self):
        publish.save_record({"machine": MACHINE, "published_at": "old", "docs": {"runs/stale": {}}})
        dump = {"runs": [{"id": f"{MACHINE}--a", "version": 4}, {"id": "work--x", "version": 9}],
                "machines": [{"id": MACHINE, "published_at": "new", "version": 7},
                             {"id": "work", "published_at": "w", "version": 2}]}
        record = publish.rebuild_record(dump)
        self.assertEqual({p: e["version"] for p, e in record["docs"].items()},
                         {f"runs/{MACHINE}--a": 4, MACHINE_PATH: 7})
        self.assertEqual(record["published_at"], "new")

    def test_after_a_rebuild_only_unmatched_documents_are_sent_again(self):
        for item in ("1", "2", "3"):
            make_run(item)
        sent = {op["path"]: op["data"] for op in read_ops(publish.build()) if op["path"].startswith("runs/")}
        current, outdated, too_large = sorted(sent)
        found = [{"id": path.removeprefix("runs/"), "version": 5, "updated_at": sent[path]["updated_at"],
                  "missing_locally": False} for path in (current, outdated)]
        found[1]["updated_at"] = "earlier"
        found.append({"id": too_large.removeprefix("runs/"), "version": 5})
        publish.rebuild_record({"runs": found, "machines": [{"id": MACHINE, "version": 2, "published_at": "t"}]})
        self.assertEqual({op["path"]: op.get("ifVersion") for op in read_ops(publish.build())},
                         {outdated: 5, too_large: 5, MACHINE_PATH: 2})


class BuildTests(PublishTestCase):
    def test_without_a_record_everything_is_set(self):
        make_run("1")
        make_run("2")
        result = publish.build()
        self.assertEqual((result["machine"], result["runs"], result["writes"]), (MACHINE, 2, 3))
        ops = read_ops(result)
        self.assertEqual({op["op"] for op in ops}, {"set"})
        self.assertTrue(all("ifVersion" not in op and op["data"]["machine"] == MACHINE for op in ops))
        self.assertEqual(ops[-1]["path"], MACHINE_PATH)

    def test_published_runs_are_skipped_and_the_publish_time_is_not_a_change(self):
        make_run("1")
        publish_all()
        with mock.patch("foundry.publish.now_iso", return_value="2099-01-01T00:00:00+00:00"):
            result = publish.build()
        self.assertEqual((result["writes"], result["unchanged"], result["batches"]), (0, 2, []))

    def test_a_changed_run_is_pinned_and_takes_the_machine_doc_with_it(self):
        run = make_run("1")
        publish_all(version=3)
        run["branch"] = "other"
        state.save(run)
        ops = read_ops(publish.build())
        self.assertEqual([(op["path"], op["ifVersion"]) for op in ops],
                         [(f"runs/{MACHINE}--{run['run_id']}", 3), (MACHINE_PATH, 3)])

    def test_a_missing_run_is_only_marked(self):
        run = make_run("1")
        publish_all(version=5)
        result = publish.build(runs=[])
        mark = read_ops(result)[0]
        self.assertEqual(mark, {"op": "update", "path": f"runs/{MACHINE}--{run['run_id']}",
                                "data": {"missing_locally": True}, "ifVersion": 5})
        self.assertEqual(result["missing_locally"], 1)

    def test_an_already_marked_run_is_not_written_again_until_it_returns(self):
        run = make_run("1")
        publish_all()
        for batch in publish.build(runs=[])["batches"]:
            ops = json.loads(Path(batch).read_text(encoding="utf-8"))
            publish.record_written(ops, [2] * len(ops["ops"]))
        again = publish.build(runs=[])
        self.assertEqual((again["missing_locally"], again["writes"]), (1, 0))
        returned = read_ops(publish.build(runs=[run]))
        self.assertFalse(returned[0]["data"]["missing_locally"])

    def test_a_build_that_is_never_recorded_changes_nothing(self):
        make_run("1")
        first = publish.build()
        second = publish.build()
        self.assertEqual((first["writes"], second["writes"]), (2, 2))
        self.assertEqual(publish.load_record(), {})

    def test_size_is_reported_against_the_limit(self):
        make_run("1")
        small = publish.build()
        self.assertEqual(small["bytes"], sum(len(json.dumps(op["data"])) for op in read_ops(small)))
        self.assertFalse(small["over_limit"])
        with mock.patch("foundry.publish.SIZE_LIMIT", small["bytes"] - 1):
            self.assertTrue(publish.build()["over_limit"])
        self.assertEqual(publish.SIZE_LIMIT, 60_000)


class CliTests(PublishTestCase):
    def run_cli(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("sys.stderr", io.StringIO()):
            code = cli.publish_main(list(argv))
        return code, out.getvalue()

    def test_build_then_record_written(self):
        make_run("1")
        code, out = self.run_cli("build")
        self.assertEqual((code, json.loads(out)["runs"]), (0, 1))
        versions = json.dumps({"results": [{"version": 1}, {"version": 1}]})
        code, out = self.run_cli("record", "--written", json.loads(out)["batches"][0], "--versions", versions)
        self.assertEqual((code, json.loads(out)["record"]["docs"]), (0, 2))

    def test_record_rebuild(self):
        dump = self.home / "dump.json"
        dump.write_text(json.dumps({"machines": [{"id": MACHINE, "data": {"machine": MACHINE}, "version": 2}]}))
        code, out = self.run_cli("record", "--rebuild", str(dump))
        self.assertEqual((code, json.loads(out)["record"]["version"]), (0, 2))

    def test_record_rejects_bad_input(self):
        batch = self.home / "batch.json"
        batch.write_text(json.dumps({"ops": []}))
        for versions in ([], ["--versions", "[]"], ["--versions", "{}"]):
            with self.subTest(versions=versions):
                self.assertEqual(self.run_cli("record", "--written", str(batch), *versions)[0], 1)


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
