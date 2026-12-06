"""Subprocess helpers: captured runs and streamed, cancellable runs.

Every command runs in its own process group, and every way out of a run
(timeout, cancel, Ctrl-C, an exception) stops the whole group: SIGTERM, then
SIGKILL after a grace period. Nothing a command started may keep running once
the caller (and the run lock) has gone.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Callable, Optional, Sequence

LogFn = Callable[[str], None]
GRACE = 10.0


class Cancelled(Exception):
    """The running job was cancelled."""


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_group(proc: subprocess.Popen, grace: float = GRACE) -> None:
    """Stop every process in proc's group, whether or not the leader is still alive."""
    pgid = proc.pid  # start_new_session=True makes the leader's pid the group id
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _group_alive(pgid):
            break
        time.sleep(0.05)
    else:
        _signal_group(pgid, signal.SIGKILL)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    # The leader may have exited first; descendants still holding the group
    # get the same treatment.
    if _group_alive(pgid):
        _signal_group(pgid, signal.SIGKILL)


class CancelToken:
    """Shared between a job and the commands it runs, so cancel() can stop them."""

    def __init__(self, grace: float = GRACE) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._procs: set = set()
        self.grace = grace

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise Cancelled()

    def attach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.add(proc)
        if self._event.is_set():
            self._stop(proc)

    def detach(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)

    def cancel(self) -> None:
        self._event.set()
        with self._lock:
            running = list(self._procs)
        for proc in running:
            self._stop(proc)

    def _stop(self, proc: subprocess.Popen) -> None:
        # Escalates to SIGKILL in the background, so a command that ignores
        # SIGTERM still ends (and the reader loop with it).
        threading.Thread(target=stop_group, args=(proc, self.grace), daemon=True).start()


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
    cancel: Optional[CancelToken] = None,
    protect: bool = False,
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. Never raises on a non-zero exit,
    but raises Cancelled when cancel fires before or during the run.

    protect: the command must not be killed half-way (it changes a checkout).
    An interrupt of the caller (Ctrl-C, SIGTERM) then waits for it to finish
    within its timeout before propagating.
    """
    if cancel is not None:
        cancel.check()
    try:
        proc = subprocess.Popen(
            list(cmd),
            cwd=cwd,
            env=base_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(list(cmd), 127, "", str(exc))
    if cancel is not None:
        cancel.attach(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_group(proc)
        out, err = proc.communicate()
        return subprocess.CompletedProcess(list(cmd), 124, out or "", f"timed out after {timeout}s")
    except BaseException:
        if protect:
            try:
                proc.communicate(timeout=timeout)
            except BaseException:  # noqa: BLE001 - out of time (or interrupted again)
                stop_group(proc)
        else:
            stop_group(proc)
        raise
    finally:
        if cancel is not None:
            cancel.detach(proc)
    if _group_alive(proc.pid):
        stop_group(proc)  # leftovers that detached from the pipes
    if cancel is not None:
        cancel.check()
    return subprocess.CompletedProcess(list(cmd), proc.returncode, out, err)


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
        if _group_alive(proc.pid):
            stop_group(proc)
    except BaseException:
        stop_group(proc)
        raise
    finally:
        if cancel is not None:
            cancel.detach(proc)
        if proc.stdout is not None:
            proc.stdout.close()
    if cancel is not None and cancel.cancelled:
        raise Cancelled()
    return code
