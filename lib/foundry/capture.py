"""Screenshots of the dashboard and approvals pages, showing made-up runs only. Real run data is never read."""
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import processes, state

TIMEOUT_SECONDS = 60  # per render and per screenshot
PAGES = ("dashboard", "approvals")
BROWSER_NAMES = ("chrome", "google-chrome", "chromium", "msedge", "microsoft-edge")
WINDOWS_BROWSERS = ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe")
MAC_BROWSERS = ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")

# Runs in the rendered checkout's lib, so it may only use what an older checkout also has.
RENDER_SCRIPT = """
import sys
from pathlib import Path
from foundry import approvals, dashboard
out = Path(sys.argv[1])
dashboard.render_to_file(out / "dashboard.html")
(out / "approvals.html").write_text(approvals.render_page("fixture"), encoding="utf-8")
"""

FIXTURE_REPO = "example/app"  # relative, so no real checkout is named or probed
FIXTURE_RUNS = (
    ("#101", "Add a health check endpoint", {
        "stage": "plan", "status": "paused", "branch": "factory/101-health-check",
        "risk": {"plan": {"level": "medium", "reasons": ["Adds a public endpoint"]}},
        "plan": {"summary": "Add a health check endpoint that reports the app's status.",
                 "steps": ["Add the route", "Cover it with a test"],
                 "files": ["src/health.py", "tests/test_health.py"]},
        "gates": [{"stage": "plan", "decision": "pause", "why": "medium risk plan needs approval"}],
    }),
    ("#98", "Fix paging on the orders list", {
        "stage": "build", "status": "running", "branch": "factory/98-orders-paging",
        "risk": {"plan": {"level": "low"}},
        "touchpoints": [{"kind": "tests", "what": "Cover the last page", "done": True}],
    }),
    ("#95", "Update the getting started guide", {
        "stage": "ship", "status": "in-review", "branch": "factory/95-getting-started",
        "risk": {"ship": {"level": "very-low"}}, "ci": {"status": "passed", "loops": 1, "runs": []},
        "pr": {"number": 12, "url": "https://github.com/example/app/pull/12", "state": "open"},
    }),
    ("#90", "Remove an unused setting", {
        "stage": "done", "status": "done", "branch": "factory/90-unused-setting",
        "risk": {"ship": {"level": "low"}}, "ci": {"status": "passed", "loops": 0, "runs": []},
        "pr": {"number": 11, "url": "https://github.com/example/app/pull/11", "state": "merged"},
    }),
)


@contextmanager
def _factory_home_at(home: Path):
    previous = os.environ.get("FACTORY_HOME")
    os.environ["FACTORY_HOME"] = str(home)
    try:
        yield
    finally:
        if previous is None:
            del os.environ["FACTORY_HOME"]
        else:
            os.environ["FACTORY_HOME"] = previous


def seed_fixture_runs(home: Path) -> None:
    with _factory_home_at(home):
        for item, title, fields in FIXTURE_RUNS:
            run = state.new_run("github-issues", item, FIXTURE_REPO, title)
            state.save({**run, **fields})


def render_pages(repo: Path, home: Path, html_dir: Path) -> list[Path]:
    """The pages as `repo`'s own lib renders them. FACTORY_HOME is passed as a relative name because the pages print
    it, and an absolute temp path can hold the user's name."""
    html_dir = html_dir.resolve()
    html_dir.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONPATH": str(repo.resolve() / "lib"), "FACTORY_HOME": home.name}
    _run([sys.executable, "-P", "-c", RENDER_SCRIPT, str(html_dir)], "render", cwd=home.parent, env=env)
    return [html_dir / f"{page}.html" for page in PAGES]


def _standard_browser_paths() -> list[Path]:
    roots = [os.environ.get(name) for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    windows = [Path(root) / browser for browser in WINDOWS_BROWSERS for root in roots if root]
    return windows + [Path(path) for path in MAC_BROWSERS]


def find_browser() -> str | None:
    """FACTORY_BROWSER, else a Chrome or Edge on PATH or in a standard install location."""
    if override := os.environ.get("FACTORY_BROWSER"):
        return override
    if found := next(filter(None, map(shutil.which, BROWSER_NAMES)), None):
        return found
    return next((str(path) for path in _standard_browser_paths() if path.is_file()), None)


def screenshot(browser: str, page: Path, png: Path, profile: Path) -> None:
    """A throwaway profile keeps the headless browser away from the user's own, which may be open."""
    png.unlink(missing_ok=True)  # an earlier image must not pass for this one
    _run([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--window-size=1400,1000",
          f"--user-data-dir={profile}", f"--screenshot={png}", page.as_uri()], "screenshot")
    if not png.is_file():
        raise RuntimeError(f"the browser wrote no {png.name}")


def _run(command: list[str], step: str, **options) -> None:
    try:
        code, last_line = processes.run_logged(command, TIMEOUT_SECONDS, **options)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"{step} timed out after {TIMEOUT_SECONDS}s") from error
    if code != 0:
        raise RuntimeError(f"{step} exited {code}: {last_line}")


def capture(repo: Path, out: Path) -> list[str]:
    """Write one PNG per page into `out` and return their paths."""
    browser = find_browser()
    if not browser:
        raise RuntimeError("no Chrome or Edge found; install one or set FACTORY_BROWSER")
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    # the browser can hold files in its profile for a moment after it exits (Windows)
    with tempfile.TemporaryDirectory(prefix="foundry-capture-", ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        home = work / "fixture-factory-home"
        seed_fixture_runs(home)
        written = []
        for page in render_pages(repo, home, work / "html"):
            png = out / f"{page.stem}.png"
            screenshot(browser, page, png, work / "profile")
            written.append(str(png))
    return written
