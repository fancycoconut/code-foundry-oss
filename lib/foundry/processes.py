"""Run a command so that giving up on it also stops everything it started."""
import locale
import os
import signal
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from typing import IO, Iterator


def run_logged(command: str | list[str], timeout: float, **options) -> tuple[int, str]:
    """run_captured, keeping only the last output line."""
    code, output = run_captured(command, timeout, **options)
    lines = output.strip().splitlines()
    return code, lines[-1] if lines else ""


def run_captured(command: str | list[str], timeout: float, **options) -> tuple[int, str]:
    """Run `command` and return its exit code and combined stdout and stderr. A timeout (subprocess.TimeoutExpired,
    with the partial output as its `output`) or an interruption kills its whole process tree. `options` go to Popen."""
    if os.name != "nt":
        options["start_new_session"] = True  # its own process group, which we can kill as a whole
    # A file, not pipes: a process left behind would keep a pipe open and block us past the timeout (Windows).
    with tempfile.TemporaryFile() as log:
        try:
            code = _wait_or_kill_tree(command, timeout, stdout=log, stderr=subprocess.STDOUT, **options)
        except subprocess.TimeoutExpired as error:
            error.output = _read(log)
            raise
        return code, _read(log)


def _wait_or_kill_tree(command: str | list[str], timeout: float, **options) -> int:
    with _exit_on_termination(), subprocess.Popen(command, **options) as process:
        try:
            return process.wait(timeout)
        except BaseException:  # includes KeyboardInterrupt: Ctrl+C doesn't reach the new session
            _kill_tree(process)
            raise


@contextmanager
def _exit_on_termination() -> Iterator[None]:
    """By default SIGTERM and SIGHUP end us without unwinding, leaving the command running in its new session. Make
    them raise SystemExit while inside."""
    replaced = []
    if threading.current_thread() is threading.main_thread():  # signal.signal raises anywhere else
        found = [getattr(signal, name) for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]  # Windows: no HUP
        # Only the defaults: an ignored signal (nohup) stays ignored, and a caller's own handler stays in charge.
        replaced = [number for number in found if signal.getsignal(number) == signal.SIG_DFL]
    for number in replaced:
        signal.signal(number, _raise_exit)
    try:
        yield
    finally:
        for number in replaced:
            signal.signal(number, signal.SIG_DFL)


def _raise_exit(number: int, _frame) -> None:
    raise SystemExit(128 + number)


def _read(log: IO[bytes]) -> str:
    log.seek(0)
    # Universal newlines, as in text mode. Writing "\r\n" back out in text mode on Windows would double the "\r".
    return _decode(log.read()).replace("\r\n", "\n").replace("\r", "\n")


def _decode(output: bytes) -> str:
    """UTF-8 if the whole output is valid UTF-8, else the locale's encoding (Windows programs often write that)."""
    try:
        return output.decode()
    except UnicodeDecodeError:
        return output.decode(locale.getpreferredencoding(False), errors="replace")


def _kill_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the whole group has already exited
    process.kill()  # in case the tree kill failed: leaving Popen's context waits for the process
