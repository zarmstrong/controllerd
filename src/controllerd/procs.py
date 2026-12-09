"""Subprocess helpers: captured runs and streamed, cancellable runs.

Every command runs in its own process group, and every way out of a run
(timeout, cancel, Ctrl-C, an exception) stops the whole group: SIGTERM, then
SIGKILL after a grace period. Nothing a command started may keep running once
the caller (and the run lock) has gone.
"""

from __future__ import annotations

import codecs
import os
import select
import signal
import subprocess
import sys
import threading
import time
from typing import Callable, Mapping, Optional, Sequence, Tuple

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


def stop_group(proc: subprocess.Popen, grace: float = GRACE, unwinding: bool = False) -> None:
    """Stop every process in proc's group, whether or not the leader is still alive.

    Another Ctrl-C or SIGTERM during the grace period must not cut this short
    (the lock would be released with the command still running): signals are
    deferred meanwhile and raised afterwards, unless the caller is already
    unwinding from an exception (then a further signal is redundant).
    """
    with _Shield(unwinding):
        _stop_group(proc, grace)


def _exited(proc: subprocess.Popen) -> bool:
    """Whether proc's leader has exited, *without* reaping it: an unreaped
    (zombie) leader keeps its pid, and the group id with it, from being
    reused, so the group can still be signalled safely afterwards."""
    if proc.returncode is not None:
        return True
    waitid = getattr(os, "waitid", None)
    if waitid is None:  # no waitid: poll() reaps, the best there is
        return proc.poll() is not None
    try:
        return waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:  # reaped meanwhile (another thread's wait)
        return True


def _kill_unreaped(proc: subprocess.Popen, sig: int) -> bool:
    """Signal proc's group only if its leader hasn't been reaped (then its
    pid, the group id, may belong to an unrelated process). Popen reaps only
    under its _waitpid_lock, so holding it makes the check and the signal
    one step; when another thread holds it (blocked in wait() on a leader
    still running), the returncode check alone. True if signalled."""
    lock = getattr(proc, "_waitpid_lock", None)
    held = lock is not None and lock.acquire(timeout=0.2)
    try:
        if proc.returncode is not None:
            return False
        _signal_group(proc.pid, sig)
        return True
    finally:
        if held:
            lock.release()


def _stop_group(proc: subprocess.Popen, grace: float) -> None:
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
    # get the same treatment. Right after the reap, never later: while any of
    # them lives the group id can't be reused, and once none does this finds
    # nothing (wait_stopped and a later cancel skip reaped commands).
    if _group_alive(pgid):
        _signal_group(pgid, signal.SIGKILL)


class CancelToken:
    """Shared between a job and the commands it runs, so cancel() can stop them."""

    def __init__(self, grace: float = GRACE) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._procs: set = set()
        # (thread, proc) of each stop started by cancel(), for wait_stopped().
        self._stops: list = []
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
        t = threading.Thread(target=_stop_unreaped, args=(proc, self.grace), daemon=True)
        with self._lock:
            self._stops.append((t, proc))
        t.start()

    def wait_stopped(self, deadline: float) -> bool:
        """Wait (until the time.monotonic() deadline) for the stops cancel()
        started, then SIGKILL the group of any of their commands still
        running. The stops run on daemon threads, which the interpreter
        doesn't wait for: a caller about to exit calls this, or a command
        that ignores SIGTERM outlives it. A command already reaped (by its
        stop or its runner, which also stopped what was left in its group)
        is never signalled: its pid may belong to an unrelated process by
        now. True when no command was left running."""
        with self._lock:
            stops = list(self._stops)
        gone = True
        for t, proc in stops:
            if proc.poll() is not None:
                continue  # reaped
            try:
                t.join(max(0.0, deadline - time.monotonic()))
            except RuntimeError:  # never started (no thread to be had): killed below
                pass
            if proc.poll() is not None:
                continue
            if _kill_unreaped(proc, signal.SIGKILL):
                gone = False
        return gone


def _stop_unreaped(proc: subprocess.Popen, grace: float) -> None:
    """A cancel's stop: only for a command not reaped yet. One its runner
    already reaped is the runner's to finish (it stops what is left in the
    group right after reaping); its pid may be reused by now."""
    if proc.returncode is None:
        stop_group(proc, grace)


def base_env(source: Optional[Mapping[str, str]] = None) -> dict:
    """The environment of git (and of docker/compose in inherit mode): the
    process environment (source: another process's, say the self-update
    helper's, ops.Ops._verify_helper_env), a C locale, git/ssh never prompt."""
    env = dict(os.environ if source is None else source)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    env["LC_ALL"] = "C"
    return env


# -- signals during process start -----------------------------------------------
# A signal handler that raises (the CLI turns SIGTERM/SIGINT into exceptions)
# could fire after Popen started a child but before the code that stops it on
# the way out is in place. While the main thread is in that window, handlers
# defer the exception here and it is raised once cleanup is armed.
_window = threading.local()


def deliver(exc: BaseException) -> None:
    """Raise exc from a signal handler, or defer it while a child is starting
    or being stopped. A further signal while the main thread already handles
    one (the cleanup in an except block) is redundant and dropped, so it can't
    cut that cleanup short."""
    if isinstance(sys.exc_info()[1], (SystemExit, KeyboardInterrupt)):
        return
    if threading.current_thread() is threading.main_thread() and getattr(_window, "depth", 0):
        if getattr(_window, "pending", None) is None:
            _window.pending = exc
        return
    raise exc


class _Shield:
    """Defers signal exceptions (see deliver) for the duration of the block.

    On a clean exit a deferred one is raised; when the block is left by an
    exception it is dropped, since the caller is already unwinding.
    """

    def __init__(self, unwinding: bool = False) -> None:
        self.unwinding = unwinding

    def __enter__(self) -> "_Shield":
        _window.depth = getattr(_window, "depth", 0) + 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        _window.depth -= 1
        if _window.depth:
            return
        pending, _window.pending = getattr(_window, "pending", None), None
        if pending is not None and exc_type is None and not self.unwinding:
            raise pending


class _Starting:
    def __enter__(self) -> "_Starting":
        _window.depth = getattr(_window, "depth", 0) + 1
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        _window.depth -= 1
        if exc_type is not None and not _window.depth:
            # Start-up failed: a deferred signal still wins over that error.
            pending, _window.pending = getattr(_window, "pending", None), None
            if pending is not None:
                raise pending

    @staticmethod
    def armed() -> None:
        """Call inside the cleanup try: raises a signal that arrived meanwhile."""
        if not getattr(_window, "depth", 0):
            pending, _window.pending = getattr(_window, "pending", None), None
            if pending is not None:
                raise pending


def run(
    cmd: Sequence[str],
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    cancel: Optional[CancelToken] = None,
    protect: bool = False,
    binary: bool = False,
    env: Optional[Mapping[str, str]] = None,
    grace: float = GRACE,
) -> subprocess.CompletedProcess:
    """Run a command and capture its output. Never raises on a non-zero exit,
    but raises Cancelled when cancel fires before or during the run.

    protect: the command must not be killed half-way (it changes a checkout).
    An interrupt of the caller (Ctrl-C, SIGTERM) then waits for it to finish
    within its timeout before propagating.
    binary: stdout is returned as bytes (exact file names); stderr stays text.
    env: the command's whole environment; None = base_env() (git and
    everything else). Docker/compose commands pass their policy's
    (composeenv.py).
    grace: seconds between SIGTERM and SIGKILL when the group is stopped
    (a timeout, an interrupt, leftovers).
    """
    if cancel is not None:
        cancel.check()
    proc: Optional[subprocess.Popen] = None
    started = time.monotonic()
    partial = {"out": b"", "err": b""}  # what a timed-out command printed
    try:
        # Signals are deferred until proc is set, so cleanup below always
        # knows the child; the try covers every instruction after Popen.
        with _Starting():
            try:
                proc = subprocess.Popen(
                    list(cmd),
                    cwd=cwd,
                    env=base_env() if env is None else dict(env),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                )
            except FileNotFoundError as exc:
                missing = subprocess.CompletedProcess(list(cmd), 127, b"" if binary else "", str(exc))
            if proc is not None and cancel is not None:
                cancel.attach(proc)
        _Starting.armed()
        if proc is None:
            return missing
        started = time.monotonic()
        out, err = _communicate(proc, timeout, partial)
        # Still inside the try: a signal arriving before the shield goes to
        # the cleanup below; inside it, it waits until leftovers are stopped.
        with _Shield():
            if cancel is not None:
                cancel.detach(proc)
            if _group_alive(proc.pid):
                stop_group(proc, grace)  # leftovers that detached from the pipes
    except subprocess.TimeoutExpired:
        # Not unwinding: the run returns normally, so a signal that arrives
        # during this cleanup is raised once it is done.
        # One shield for the whole cleanup: a signal arriving meanwhile is
        # raised once everything is stopped, not between the two steps.
        with _Shield():
            stop_group(proc, grace)
            # A child that left the group (setsid) may still hold the pipes.
            stop_pipe_holders(_open_fds(proc), grace=min(grace, 5.0))
            _close_pipes(proc)
            proc.wait()
        if cancel is not None:
            cancel.check()  # cancelled meanwhile: that's the outcome, not the timeout
        return subprocess.CompletedProcess(list(cmd), 124, _out(partial["out"], binary), f"timed out after {timeout}s")
    except BaseException:
        if proc is None:
            raise
        if protect:
            try:
                with _Shield(unwinding=True):
                    # The rest of its time, not a fresh timeout.
                    left = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
                    proc.communicate(timeout=left)
            except BaseException:  # noqa: BLE001 - out of time
                pass
            # Hooks may leave background children: stop them too (the leader
            # has exited, so the checkout change itself is complete).
        stop_group(proc, grace, unwinding=True)
        stop_pipe_holders(_open_fds(proc), grace=min(grace, 5.0), unwinding=True)  # detached (setsid) ones too
        raise
    finally:
        if cancel is not None and proc is not None:
            cancel.detach(proc)
    if cancel is not None:
        cancel.check()
    return subprocess.CompletedProcess(list(cmd), proc.returncode, _out(out, binary), _text(err))


DRAIN = 2.0  # seconds of output still read after a command exits


def _communicate(proc: subprocess.Popen, timeout: Optional[float], partial: dict) -> Tuple[bytes, bytes]:
    """Like proc.communicate(timeout), except that it returns once the command
    has exited and DRAIN seconds have passed: a child that detached into its
    own session (setsid) and kept the pipes open can't hold it up for ever,
    and no stop_group reaches it. Raises TimeoutExpired; partial gets the
    output read so far."""
    bufs = {proc.stdout.fileno(): bytearray(), proc.stderr.fileno(): bytearray()}
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    open_fds = set(bufs)
    deadline = None if timeout is None else time.monotonic() + timeout
    exited_at: Optional[float] = None
    try:
        while open_fds:
            ready, _, _ = select.select(list(open_fds), [], [], 0.1)
            for fd in ready:
                chunk = os.read(fd, 65536)
                if chunk:
                    bufs[fd] += chunk
                else:
                    open_fds.discard(fd)
            now = time.monotonic()
            # Not reaped until the drain is over: the caller's check for
            # leftovers in the group then follows the reap at once.
            if exited_at is None and _exited(proc):
                exited_at = now
            if exited_at is not None and now - exited_at >= DRAIN:
                stop_pipe_holders(open_fds)
                break
            if deadline is not None and now >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout)
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        proc.wait(timeout=left)
    finally:
        partial["out"], partial["err"] = bytes(bufs[out_fd]), bytes(bufs[err_fd])
    _close_pipes(proc)
    return partial["out"], partial["err"]


def _open_fds(proc: subprocess.Popen) -> list:
    return [p.fileno() for p in (proc.stdout, proc.stderr) if p is not None and not p.closed]


def stop_pipe_holders(fds, grace: float = 5.0, unwinding: bool = False) -> None:
    """Stop processes outside the command's group that still hold its output
    pipes: a child that detached into its own session (setsid) is beyond
    stop_group, but holding the pipe gives it away (Linux /proc). One that
    detached and closed the pipes can't be traced; see the README."""
    inodes = set()
    for fd in fds:
        try:
            inodes.add(f"pipe:[{os.fstat(fd).st_ino}]")
        except OSError:
            pass
    if not inodes or not os.path.isdir("/proc"):
        return
    with _Shield(unwinding):
        # Rescanned after every round: a holder can start another process
        # (say, from its SIGTERM handler) that inherits the pipe.
        attempt = empty = 0
        while attempt < HOLDER_ROUNDS:
            holders = _pipe_holders(inodes)
            if not holders:
                # An empty scan can miss a holder that handed the pipe to a
                # child and exited mid-scan: done only once the pipes read
                # EOF, i.e. no process anywhere still holds a write end.
                if not _writers_remain(fds) or empty >= EMPTY_SCANS:
                    return
                empty += 1
                time.sleep(0.05)
                continue
            attempt += 1
            # Not our children: once one exits, its parent reaps it and the
            # pid can be reused. Each is signalled only while it is the same
            # process (pid and start time) the scan found.
            seen = {pid: _incarnation(pid) for pid in holders}
            seen = {pid: start for pid, start in seen.items() if start is not None}
            for sig in (signal.SIGTERM, signal.SIGKILL):
                for pid, start in seen.items():
                    if _incarnation(pid) != start:
                        continue
                    try:
                        os.kill(pid, sig)
                    except ProcessLookupError:
                        pass
                end = time.monotonic() + (grace if attempt == 1 else 1.0)
                while time.monotonic() < end and any(_incarnation(pid) == start for pid, start in seen.items()):
                    time.sleep(0.05)
                if not any(_incarnation(pid) == start for pid, start in seen.items()):
                    break


HOLDER_ROUNDS = 5  # rescans for processes that took over a stopped holder's pipe
EMPTY_SCANS = 20  # rescans while a write end is open but no holder was seen


def _writers_remain(fds) -> bool:
    """Whether any of the pipes still has a writer: a non-blocking read
    gives EOF only once every write end is closed. (Output still buffered
    is read and dropped: the command is over.)"""
    for fd in fds:
        try:
            blocking = os.get_blocking(fd)
        except OSError:
            continue
        try:
            os.set_blocking(fd, False)
            for _ in range(1024):  # at most 64 MiB of leftovers
                if os.read(fd, 65536) == b"":
                    break  # EOF: no writers left on this one
            else:
                return True
        except BlockingIOError:
            return True  # empty but open: a writer remains
        except OSError:
            continue
        finally:
            try:
                os.set_blocking(fd, blocking)
            except OSError:
                pass
    return False


def _pipe_holders(inodes: set) -> set:
    me = os.getpid()
    holders = set()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            for fd in os.listdir(f"/proc/{entry}/fd"):
                if os.readlink(f"/proc/{entry}/fd/{fd}") in inodes and _writes(entry, fd):
                    # Only writers keep the pipe open for us. A process with
                    # just a read end can be another worker's command that
                    # inherited ours while starting (before close_fds).
                    if _alive(int(entry)):
                        holders.add(int(entry))
                    break
        except OSError:
            continue  # gone, or not ours to inspect
    return holders


def _writes(pid: str, fd: str) -> bool:
    """Whether /proc/<pid>/fd/<fd> is open for writing."""
    try:
        with open(f"/proc/{pid}/fdinfo/{fd}") as fh:
            for line in fh:
                if line.startswith("flags:"):
                    return int(line.split()[1], 8) & os.O_ACCMODE in (os.O_WRONLY, os.O_RDWR)
    except (OSError, ValueError, IndexError):
        pass
    return True  # can't tell: count it


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _incarnation(pid: int) -> Optional[str]:
    """The start time of the running (not zombie) process pid (proc(5)
    field 22), which tells it apart from a later process given the same
    pid; None when there is none."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
    except OSError:
        return None
    if len(fields) < 20 or fields[0] in ("Z", "X"):
        return None
    return fields[19]


def _close_pipes(proc: subprocess.Popen) -> None:
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None and not pipe.closed:
            pipe.close()


def _text(data: Optional[bytes]) -> str:
    return (data or b"").decode("utf-8", "replace").replace("\r\n", "\n")


def _out(data: Optional[bytes], binary: bool):
    return (data or b"") if binary else _text(data)


def _stream_lines(proc: subprocess.Popen, log: LogFn) -> None:
    """Send proc's output to log line by line until the pipe closes, or until
    DRAIN seconds after the command exited (see _communicate). Line endings
    as in text mode: \r\n and a lone \r end a line too."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    fd = proc.stdout.fileno()
    pending = ""
    exited_at: Optional[float] = None

    def emit(text: str, final: bool) -> str:
        """Log the complete lines of text; return the incomplete rest."""
        text = text.replace("\r\n", "\n")
        hold = ""
        if not final and text.endswith("\r"):
            text, hold = text[:-1], "\r"  # maybe the first half of \r\n
        lines = text.replace("\r", "\n").split("\n")
        rest = lines.pop()
        for line in lines:
            log(line)
        if final:
            if rest:
                log(rest)
            return ""
        return rest + hold

    while True:
        ready, _, _ = select.select([fd], [], [], 0.1)
        if ready:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            pending = emit(pending + decoder.decode(chunk), final=False)
        if exited_at is None and _exited(proc):  # not reaped yet: see _communicate
            exited_at = time.monotonic()
        if exited_at is not None and time.monotonic() - exited_at >= DRAIN:
            stop_pipe_holders([fd])
            break
    pending += decoder.decode(b"", final=True)
    if pending:
        emit(pending, final=True)


def stream(
    cmd: Sequence[str],
    log: LogFn,
    cwd: Optional[str] = None,
    cancel: Optional[CancelToken] = None,
    env: Optional[Mapping[str, str]] = None,
    on_start: Optional[Callable[[], None]] = None,
) -> int:
    """Run a command, sending each output line to log. Returns the exit code.
    env: as for run(). on_start: called once the process exists (Popen
    succeeded), before anything else can raise, inside the window where
    signals are deferred: a deferred SIGTERM/SIGINT is raised only after it
    ran, so a caller's "it started" flag never misses a started command. Not
    called when nothing started (a cancel before the start, Popen failing)."""
    if cancel is not None:
        cancel.check()
    proc: Optional[subprocess.Popen] = None
    try:
        with _Starting():  # see run()
            proc = subprocess.Popen(
                list(cmd),
                cwd=cwd,
                env=base_env() if env is None else dict(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                start_new_session=True,
            )
            if on_start is not None:
                on_start()
            if cancel is not None:
                cancel.attach(proc)
        _Starting.armed()
        assert proc.stdout is not None
        _stream_lines(proc, log)
        code = proc.wait()
        if _group_alive(proc.pid):
            stop_group(proc)
    except BaseException:
        if proc is not None:
            stop_group(proc, unwinding=True)
            stop_pipe_holders(_open_fds(proc), unwinding=True)  # detached (setsid) ones too
        raise
    finally:
        if proc is not None:
            if cancel is not None:
                cancel.detach(proc)
            if proc.stdout is not None:
                proc.stdout.close()
    if cancel is not None and cancel.cancelled:
        raise Cancelled()
    return code
