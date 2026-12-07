"""Run a command so that giving up on it also stops everything it started."""
import ctypes
import functools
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
    with the partial output as its `output`) or an interruption kills its whole process tree, even descendants whose
    parents have exited. On POSIX, a descendant that starts its own session (setsid, daemons) is not killed.
    `options` go to Popen."""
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
    with _exit_on_termination(), subprocess.Popen(command, **options) as process, _job_for(process) as job:
        try:
            return process.wait(timeout)
        except BaseException:  # includes KeyboardInterrupt: Ctrl+C doesn't reach the new session
            _kill_tree(process, job)
            raise


@contextmanager
def _job_for(process: subprocess.Popen) -> Iterator[int | None]:
    """On Windows, a Job Object holding `process` and all it starts, which can be killed even after the parents
    have exited. None elsewhere, or when no job could be made."""
    job = _new_job(process) if os.name == "nt" else None
    try:
        yield job
    finally:
        if job is not None:
            _kernel32().CloseHandle(job)


@functools.cache
def _kernel32():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes, kernel32.CreateJobObjectW.restype = [handle, ctypes.c_wchar_p], handle
    kernel32.AssignProcessToJobObject.argtypes = [handle, handle]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.TerminateJobObject.argtypes, kernel32.TerminateJobObject.restype = [handle, ctypes.c_uint], ctypes.c_int
    kernel32.CloseHandle.argtypes, kernel32.CloseHandle.restype = [handle], ctypes.c_int
    return kernel32


def _new_job(process: subprocess.Popen) -> int | None:
    """Any failure gives None, so the caller falls back to taskkill: the process is already running, and an
    exception here would leave Popen's context waiting for it without a timeout."""
    try:
        kernel32 = _kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if job is None:
            return None
        # Popen has no public way to get its Windows process handle.
        # Popen can't start a process suspended, so a grandchild spawned before this assignment escapes the job.
        if kernel32.AssignProcessToJobObject(job, int(process._handle)):
            return job
        kernel32.CloseHandle(job)
    except Exception:
        pass
    return None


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


def _kill_tree(process: subprocess.Popen, job: int | None) -> None:
    if job is not None and _kernel32().TerminateJobObject(job, 1):
        process.kill()  # reaped by Popen's context
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the whole group has already exited
    process.kill()  # in case the tree kill failed: leaving Popen's context waits for the process
