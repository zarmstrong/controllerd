"""Subprocess helpers: captured runs and streamed, cancellable runs."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from typing import Callable, Optional, Sequence

LogFn = Callable[[str], None]


class Cancelled(Exception):
    """The running job was cancelled."""


class CancelToken:
    """Shared between a job and the commands it runs, so cancel() can stop them."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise Cancelled()

    def attach(self, proc: Optional[subprocess.Popen]) -> None:
        with self._lock:
            self._proc = proc
        if proc is not None and self._event.is_set():
            _terminate(proc)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            proc = self._proc
        if proc is not None:
            _terminate(proc)


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    _signal_group(proc, signal.SIGTERM)


def base_env() -> dict:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    env["LC_ALL"] = "C"
    return env


def run(
    cmd: Sequence[str],
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. Never raises on a non-zero exit."""
    try:
        return subprocess.run(
            list(cmd),
            cwd=cwd,
            env=base_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(list(cmd), 124, exc.stdout or "", f"timed out after {timeout}s")
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(list(cmd), 127, "", str(exc))


def stream(
    cmd: Sequence[str],
    log: LogFn,
    cwd: Optional[str] = None,
    cancel: Optional[CancelToken] = None,
) -> int:
    """Run a command, sending each output line to log. Returns the exit code."""
    if cancel is not None:
        cancel.check()
    proc = subprocess.Popen(
        list(cmd),
        cwd=cwd,
        env=base_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        errors="replace",
        start_new_session=True,
    )
    if cancel is not None:
        cancel.attach(proc)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            log(line.rstrip("\n"))
        code = proc.wait()
    except BaseException:
        # Ctrl-C, a failing log sink, ...: never leave the command running
        # after the caller (and the run lock) has gone.
        stop_process(proc)
        raise
    finally:
        if cancel is not None:
            cancel.attach(None)
    if cancel is not None and cancel.cancelled:
        raise Cancelled()
    return code


def stop_process(proc: subprocess.Popen, grace: float = 10.0) -> None:
    """SIGTERM the process group, then SIGKILL it if it outlives the grace period."""
    if proc.poll() is None:
        _signal_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGKILL)
            proc.wait()
    if proc.stdout is not None:
        proc.stdout.close()


def _signal_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
