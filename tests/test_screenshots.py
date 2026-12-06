import io
import json
import os
import signal
import socket
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from helpers import ROOT, SPAWN_SCRIPT, assert_closed, git, make_repo, write

from foundry import capture, cli, screenshots, state


class UiFilesTests(unittest.TestCase):
    def test_matches_are_sorted_and_case_insensitive(self):
        files = {"src/ui/b.css": 1, "web/App.TSX": 2, "README.md": 3, "src/ui/a/x.js": 4}
        self.assertEqual(screenshots.ui_files(files, ["**/*.tsx", "src/ui/**"]),
                         ["src/ui/a/x.js", "src/ui/b.css", "web/App.TSX"])

    def test_empty_without_patterns_or_ui_files(self):
        self.assertEqual(screenshots.ui_files({"a.tsx": 1}, []), [])
        self.assertEqual(screenshots.ui_files({"a.py": 1}, ["**/*.tsx"]), [])

    def test_ui_patterns_prefer_configured_paths(self):
        conf = {"screenshots": {"paths": ["src/ui/**"]}}
        self.assertEqual(screenshots.ui_patterns(conf), ["src/ui/**"])

    def test_ui_patterns_default_when_paths_missing_or_empty(self):
        self.assertEqual(screenshots.ui_patterns({}), screenshots.DEFAULT_UI_PATTERNS)
        self.assertEqual(screenshots.ui_patterns({"screenshots": {"paths": []}}), screenshots.DEFAULT_UI_PATTERNS)

    def test_default_patterns_flag_ui_files_only(self):
        files = {"a/b.tsx": 1, "c.css": 1, "d.py": 1}
        self.assertEqual(screenshots.ui_files(files, screenshots.DEFAULT_UI_PATTERNS), ["a/b.tsx", "c.css"])


class EnabledTests(unittest.TestCase):
    def test_needs_both_paths_and_command(self):
        def conf(paths, command):
            return {"screenshots": {"paths": paths, "command": command}}
        self.assertTrue(screenshots.enabled(conf(["**/*.tsx"], "npm run shots")))
        self.assertFalse(screenshots.enabled(conf([], "npm run shots")))
        self.assertFalse(screenshots.enabled(conf(["**/*.tsx"], "")))
        self.assertFalse(screenshots.enabled({}))


def shots_config(command: str, timeout: int = 60) -> dict:
    return {"screenshots": {"command": command, "timeout_seconds": timeout}}


class CommandLineTests(unittest.TestCase):
    def test_replaces_placeholders_and_leaves_other_text_alone(self):
        line = screenshots.command_line('{python} "{tools}/x.py" --out "{out}" {other} $HOME',
                                        "/py dir/python", "/tools", "/out")
        self.assertEqual(line, '"/py dir/python" "/tools/x.py" --out "/out" {other} $HOME')


class PublicReasonTests(unittest.TestCase):
    def setUp(self):
        base = Path(os.path.abspath(os.sep)) / "work" / "Some User"
        self.repo, self.tools, self.out = base / "before-wt", base / "tools", base / "run" / "out"

    def redact(self, text: str) -> str:
        return screenshots.public_reason(text, self.repo, self.tools, self.out)

    def test_replaces_paths_written_with_either_slash(self):
        native = str(self.repo / "a.py")
        for text in (native, native.replace("\\", "/"), native.replace("/", "\\")):
            with self.subTest(text=text):
                self.assertRegex(self.redact(f"no file {text}"), r"^no file \{repo\}[\\/]a\.py$")

    def test_replaces_paths_in_an_os_error_message(self):
        error = FileNotFoundError(2, "No such file", str(self.out))
        self.assertEqual(self.redact(str(error)), "[Errno 2] No such file: '{out}'")

    def test_replaces_the_temp_and_home_dirs(self):
        text = f"{Path(tempfile.gettempdir()) / 'x'} {Path.home() / 'y'}"
        self.assertEqual(self.redact(text), f"{{temp}}{os.sep}x {{home}}{os.sep}y")

    def test_keeps_a_longer_name_that_starts_like_a_path(self):
        text = f"{self.repo}-old"
        self.assertEqual(self.redact(text), text)

    def test_ignores_case_on_windows_only(self):
        upper = str(self.repo).upper()
        self.assertEqual(self.redact(upper), "{repo}" if os.name == "nt" else upper)

    def test_truncates_after_replacing(self):
        reason = self.redact(f"{self.repo} " + "x" * 500)
        self.assertEqual(reason, ("{repo} " + "x" * 500)[:screenshots.MAX_REASON_CHARS])


class RunCommandTests(unittest.TestCase):
    def setUp(self):
        self.repo, self.tools, self.out = (Path(tempfile.mkdtemp(prefix="foundry shots ")) for _ in range(3))
        write(self.tools, "shot.py", "import os, sys\nfrom pathlib import Path\n"
                                     "Path(sys.argv[1], 'a.png').write_text(os.getcwd())\n")

    def test_runs_in_the_repo_and_writes_into_out(self):
        config = shots_config('{python} "{tools}/shot.py" "{out}"')
        self.assertEqual(screenshots.run_command(self.repo, self.tools, self.out, config), (True, ""))
        self.assertTrue(Path((self.out / "a.png").read_text()).samefile(self.repo))

    def test_non_zero_exit_gives_the_last_output_line(self):
        config = shots_config('{python} -c "raise SystemExit(\'boom\')"')
        result = screenshots.run_command(self.repo, self.tools, self.out, config)
        self.assertEqual(result, (False, "command exited 1: boom"))

    def test_the_reason_hides_local_paths(self):
        write(self.tools, "fail.py", "import sys\nraise SystemExit(' '.join(sys.argv[1:]))\n")
        config = shots_config('{python} "{tools}/fail.py" "{tools}/fail.py" "{out}"')
        result = screenshots.run_command(self.repo, self.tools, self.out, config)
        self.assertEqual(result, (False, "command exited 1: {tools}/fail.py {out}"))

    def test_timeout_is_a_failure(self):
        config = shots_config('{python} -c "import time; time.sleep(3)"', timeout=1)
        result = screenshots.run_command(self.repo, self.tools, self.out, config)
        self.assertEqual(result, (False, "command timed out after 1s"))

    def test_missing_command_is_a_failure(self):
        result = screenshots.run_command(self.repo, self.tools, self.out, {})
        self.assertEqual(result, (False, "screenshots.command is not set"))


class ProcessTreeTests(unittest.TestCase):
    def setUp(self):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.server.settimeout(30)
        self.addCleanup(self.server.close)
        self.dir = Path(tempfile.mkdtemp(prefix="foundry tree "))
        write(self.dir, "spawn.py", SPAWN_SCRIPT)
        self.command = f'{{python}} "{{tools}}/spawn.py" {self.server.getsockname()[1]}'

    def accept(self) -> socket.socket:
        connection = self.server.accept()[0]
        connection.settimeout(10)
        self.addCleanup(connection.close)
        return connection

    def test_timeout_kills_processes_the_command_started(self):
        # long enough for both interpreters to start on a slow machine
        config = shots_config(self.command, timeout=5)
        result = screenshots.run_command(self.dir, self.dir, self.dir, config)
        self.assertEqual(result, (False, "command timed out after 5s"))
        assert_closed(self, self.accept())

    def assert_interruption_kills_the_tree(self, interrupt, raised: type[BaseException]):
        real_wait = subprocess.Popen.wait
        connections = []

        def interrupt_once_the_child_runs(process, timeout=None):
            if connections:
                return real_wait(process, timeout)
            connections.append(self.accept())
            interrupt()

        with mock.patch.object(subprocess.Popen, "wait", interrupt_once_the_child_runs):
            with self.assertRaises(raised):
                screenshots.run_command(self.dir, self.dir, self.dir, shots_config(self.command))
        assert_closed(self, connections[0])

    def test_interruption_kills_processes_the_command_started(self):
        def press_ctrl_c():
            raise KeyboardInterrupt

        self.assert_interruption_kills_the_tree(press_ctrl_c, KeyboardInterrupt)

    def test_sigterm_kills_processes_the_command_started(self):
        self.assert_interruption_kills_the_tree(lambda: signal.raise_signal(signal.SIGTERM), SystemExit)
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)


class FixtureRunTests(unittest.TestCase):
    def setUp(self):
        self.real_home = Path(tempfile.mkdtemp(prefix="foundry-real-"))
        patch = mock.patch.dict(os.environ, {"FACTORY_HOME": str(self.real_home)})
        patch.start()
        self.addCleanup(patch.stop)
        self.work = Path(tempfile.mkdtemp(prefix="foundry-capture-test-"))
        self.home = self.work / "fixture-factory-home"

    def test_writes_made_up_runs_only_under_the_given_home(self):
        capture.seed_fixture_runs(self.home)
        self.assertEqual(os.environ["FACTORY_HOME"], str(self.real_home))
        self.assertEqual(list(self.real_home.iterdir()), [])
        runs = [json.loads(path.read_text()) for path in self.home.glob("runs/*/state.json")]
        self.assertEqual(sorted(run["source"]["title"] for run in runs),
                         sorted(title for _, title, _ in capture.FIXTURE_RUNS))
        self.assertEqual({run["repo"] for run in runs}, {"example/app"})
        self.assertEqual(len([run for run in runs if state.pending_gate(run)]), 1)

    def test_both_pages_render_from_the_repos_lib_without_naming_real_paths(self):
        write(self.real_home, "runs/real-1/state.json",
              json.dumps({"run_id": "real-1", "source": {"title": "Real private ticket"}}))
        capture.seed_fixture_runs(self.home)
        pages = capture.render_pages(ROOT, self.home, self.work / "html")
        self.assertEqual([page.name for page in pages], ["dashboard.html", "approvals.html"])
        for page in pages:
            with self.subTest(page=page.name):
                html = page.read_text(encoding="utf-8")
                self.assertIn("Add a health check endpoint", html)
                self.assertIn("fixture-factory-home", html)
                self.assertNotIn("Real private ticket", html)
                self.assertNotIn(self.work.name, html)

    def test_a_checkout_without_the_lib_fails_with_a_reason(self):
        with self.assertRaisesRegex(RuntimeError, "render exited"):
            capture.render_pages(Path(tempfile.mkdtemp()), self.home, self.work / "html")


class FindBrowserTests(unittest.TestCase):
    def test_factory_browser_overrides_the_lookup(self):
        with mock.patch.dict(os.environ, {"FACTORY_BROWSER": "/opt/my-browser"}):
            self.assertEqual(capture.find_browser(), "/opt/my-browser")

    def test_none_when_nothing_is_found(self):
        with mock.patch.dict(os.environ, {"FACTORY_BROWSER": ""}), \
                mock.patch.object(capture.shutil, "which", return_value=None), \
                mock.patch.object(capture, "_standard_browser_paths", return_value=[]):
            self.assertIsNone(capture.find_browser())


@unittest.skipUnless(capture.find_browser(), "no Chrome or Edge installed")
class EndToEndCaptureTests(unittest.TestCase):
    def test_writes_a_png_per_page(self):
        out = Path(tempfile.mkdtemp(prefix="foundry-shots-"))
        written = capture.capture(ROOT, out)
        self.assertEqual([Path(path).name for path in written], ["dashboard.png", "approvals.png"])
        for path in written:
            self.assertEqual(Path(path).read_bytes()[:4], b"\x89PNG")


class ScreenshotsCliTests(unittest.TestCase):
    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.screenshots_main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_ui_prints_disabled_by_default(self):
        repo = make_repo()
        write(repo, "a.tsx", "x\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "ui")
        code, out, _ = self.call("ui", "--repo", str(repo), "--base", "HEAD~1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"enabled": False, "ui_files": ["a.tsx"]})

    def test_ui_is_empty_when_no_ui_file_changed(self):
        repo = make_repo()
        write(repo, "a.py", "x\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "py")
        code, out, _ = self.call("ui", "--repo", str(repo), "--base", "HEAD~1")
        self.assertEqual((code, json.loads(out)), (0, {"enabled": False, "ui_files": []}))

    def test_ui_lists_matching_files_when_configured(self):
        repo = make_repo()
        write(repo, ".factory.toml", '[screenshots]\npaths = ["**/*.tsx"]\ncommand = "x"\n')
        write(repo, "a.tsx", "x\n")
        write(repo, "b.py", "x\n")
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "ui")
        code, out, _ = self.call("ui", "--repo", str(repo), "--base", "HEAD~1")
        self.assertEqual((code, json.loads(out)), (0, {"enabled": True, "ui_files": ["a.tsx"]}))

    def test_bad_repo_exits_2_with_stderr(self):
        code, out, err = self.call("ui", "--repo", str(Path("no-such-dir-xyz")), "--base", "main")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("factory-screenshots", err)

    def test_capture_without_a_browser_exits_1_with_stderr(self):
        with mock.patch.object(capture, "find_browser", return_value=None):
            code, out, err = self.call("capture", "--out", tempfile.mkdtemp())
        self.assertEqual((code, out), (1, ""))
        self.assertIn("factory-screenshots: no Chrome or Edge found", err)

    def test_run_hides_local_paths_in_a_config_error(self):
        tools = make_repo()
        write(tools, ".factory.toml", "not toml\n")
        code, out, err = self.call("run", "--repo", str(tools), "--tools", str(tools), "--out", str(tools / "out"))
        self.assertEqual((code, out), (1, ""))
        self.assertIn(".factory.toml", err)
        self.assertNotIn(tools.name, err)

    def test_run_prints_ok_and_reason(self):
        cases = (('{python} -c "pass"', (0, True, "")),
                 ('{python} -c "raise SystemExit(3)"', (1, False, "command exited 3: ")))
        for command, expected in cases:
            with self.subTest(command=command):
                tools = make_repo()
                write(tools, ".factory.toml", f"[screenshots]\ncommand = '{command}'\n")
                code, out, _ = self.call("run", "--repo", str(tools), "--tools", str(tools),
                                         "--out", str(tools / "out"))
                result = json.loads(out)
                self.assertEqual((code, result["ok"], result["reason"]), expected)


if __name__ == "__main__":
    unittest.main()
