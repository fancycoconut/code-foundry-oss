import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

# Starts a grandchild that connects back to the test and then hangs. Only the grandchild holds that socket, so the
# connection closes exactly when the grandchild is gone.
SPAWN_SCRIPT = """
import subprocess, sys
CHILD = "import socket, sys, time; s = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); time.sleep(60)"
subprocess.run([sys.executable, "-c", CHILD, sys.argv[1]])
"""

# The launcher starts an intermediate process that starts the grandchild and exits at once, orphaning it.
ORPHAN_SCRIPT = """
import subprocess, sys, time
MIDDLE = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]])"
CHILD = "import socket, sys, time; s = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); time.sleep(60)"
subprocess.run([sys.executable, "-c", MIDDLE, sys.argv[1], CHILD])
time.sleep(60)
"""


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True, env=env).stdout


def make_repo(remote: str | None = None) -> Path:
    """A throwaway repo with one commit on 'main'. Global config (and its hooks) are bypassed."""
    repo = Path(tempfile.mkdtemp(prefix="foundry-test-"))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    if remote:
        git(repo, "remote", "add", "origin", remote)
    return repo


def make_work_repo() -> Path:
    """A throwaway repo that opts into the shipped work profile."""
    repo = make_repo()
    write(repo, ".factory.toml", 'profile = "work"\n')
    return repo


def write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def assert_closed(test: unittest.TestCase, connection: socket.socket) -> None:
    try:
        test.assertEqual(connection.recv(1), b"")
    except ConnectionResetError:
        pass  # how Windows can report a killed process
    except TimeoutError:
        test.fail("a process the command started is still running")
