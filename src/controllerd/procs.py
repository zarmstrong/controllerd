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
import weakref
from typing import Callable, Mapping, Optional, Sequence, Tuple

LogFn = Callable[[str], None]
GRACE = 10.0


class Cancelled(Exception):
    """The running job was cancelled."""


def _group_alive(pgid: int) -> bool:
    """killpg(pgid, 0). Counts a zombie leader as a member: see _members_left."""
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
    """Stop every process in proc's group, whether or not the leader is still
    alive, then reap the leader (see _stop_group).

    Another Ctrl-C or SIGTERM during the grace period must not cut this short
    (the lock would be released with the command still running): signals are
    deferred meanwhile and raised afterwards, unless the caller is already
    unwinding from an exception (then a further signal is redundant).
    """
    with _Shield(unwinding):
        _stop_group(proc, grace)


def _exited(proc: subprocess.Popen) -> bool:
    """Whether proc's leader has exited, *without* reaping it (lock-free; see
    "process cleanup" below)."""
    if proc.returncode is not None:
        return True
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        # No waitid (macOS before Python 3.13): exit can't be seen without
        # reaping. Hold the wait lock so the group is signalled in the same
        # step as the reap, before anything else can reuse the ID: leftovers
        # get one SIGKILL instead of a graceful stop, as main did, best effort.
        with proc._waitpid_lock:
            if proc.returncode is not None:
                return True
            try:
                pid, status = os.waitpid(proc.pid, os.WNOHANG)
            except ChildProcessError:
                return True
            if pid == 0:
                return False
            _signal_group(proc.pid, signal.SIGKILL)
            handle_exitstatus = getattr(proc, "_handle_exitstatus", None)
            if handle_exitstatus is not None:
                handle_exitstatus(status)
            else:
                proc.returncode = os.waitstatus_to_exitcode(status)
            return True
    try:
        return waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:  # reaped behind Popen's back: gone
        return True


def _wait_exit(proc: subprocess.Popen, timeout: Optional[float]) -> bool:
    """Wait (timeout seconds; None: no limit) for proc's leader to exit,
    without reaping it. Whether it did."""
    end = None if timeout is None else time.monotonic() + timeout
    delay = 0.0005  # a command that closed its output is usually a moment from exiting
    while not _exited(proc):
        if end is not None and time.monotonic() >= end:
            return False
        time.sleep(delay)
        delay = min(delay * 2, 0.05)
    return True


# -- process cleanup: one rule -------------------------------------------------------
# A process group ID is only ever signalled while the group's leader is
# unreaped. An unreaped leader, running or a zombie, keeps its pid, and with
# it the group ID, from being reused; so nothing reaps a command's leader
# before every signal to its group is done:
# - exit is detected without reaping (waitid WNOWAIT: _exited, _leader);
# - once the leader has exited, what is left of its group is stopped
#   (SIGTERM, SIGKILL after the grace) and waited for, until the group is
#   empty or the stop's time is up; only then is the leader reaped (_reap)
#   and its pidfd closed;
# - every check-and-signal (_signal) and the check-and-reap (_reap) run
#   under Popen's _waitpid_lock, the lock Popen itself reaps under (poll,
#   wait, __del__), so no reap can slip in between the check and the
#   killpg. The cancel's stop thread, wait_stopped() and the runner may all
#   stop a command; whichever reaps it has finished its group first, and
#   after the reap nobody signals the group ID again. No procs-started Popen
#   is poll()ed, wait()ed or communicate()d anywhere else.
# The leader itself is signalled through a pidfd (Linux 5.3+, Python 3.9+),
# or by pid (a refused pidfd send, no pidfd support), safe under the lock
# while it is unreaped. Pipe holders (other sessions, not our children) are
# signalled only through pidfds, pinned when found (stop_pipe_holders).

LOCK_WAIT = 2.0  # seconds to wait for Popen's _waitpid_lock (held only briefly) before skipping a step
KILL_WAIT = 0.5  # seconds wait_stopped() waits for SIGKILLed groups to empty, at least
_PIDFD_ATTR = "_controllerd_pidfd"
_LEFT_ATTR = "_controllerd_left"  # set when a stop ran out of time and reaped with group members still alive
_pidfd_ok: Optional[bool] = None


def _pidfd_supported() -> bool:
    """Whether pidfds work here: the API exists and the kernel has it."""
    global _pidfd_ok
    if _pidfd_ok is None:
        ok = getattr(os, "pidfd_open", None) is not None and getattr(signal, "pidfd_send_signal", None) is not None
        if ok:
            try:
                fd = os.pidfd_open(os.getpid())
                try:
                    # Signal 0 to ourselves: a seccomp policy may allow
                    # pidfd_open but deny pidfd_send_signal.
                    signal.pidfd_send_signal(fd, 0)
                finally:
                    os.close(fd)
            except OSError:  # ENOSYS (a kernel before 5.3), EPERM (seccomp)
                ok = False
        _pidfd_ok = ok
    return _pidfd_ok


def _open_pidfd(pid: int) -> Optional[int]:
    """A pidfd for pid (close-on-exec), or None: no pidfd support, or the
    process is gone or can't be opened."""
    if not _pidfd_supported():
        return None
    try:
        return os.pidfd_open(pid)
    except OSError:
        return None


def _pidfd_signal(fd: int, sig: int) -> Optional[bool]:
    """Send sig through a pidfd. True: sent. False: the process is gone
    (exited and reaped: ProcessLookupError). None: the send was refused
    (PermissionError, e.g. a seccomp policy): that says nothing about the
    process."""
    try:
        signal.pidfd_send_signal(fd, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return None


class _Pidfd:
    """A command leader's pidfd, kept with its Popen. The lock orders every
    use against close(), so a closed fd number (maybe reused by another
    file) is never used. Closed once the leader is reaped."""

    def __init__(self, fd: int) -> None:
        self.fd: Optional[int] = fd
        self.lock = threading.Lock()

    def close(self) -> None:
        with self.lock:
            fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _attach_pidfd(proc: subprocess.Popen) -> None:
    """Open the leader's pidfd right after Popen (inside _Starting: the
    child can't have been reaped yet) and keep it with proc."""
    fd = _open_pidfd(proc.pid)
    if fd is None:
        return
    handle = _Pidfd(fd)
    setattr(proc, _PIDFD_ATTR, handle)
    weakref.finalize(proc, handle.close)  # a Popen dropped unreaped


def _release_pidfd(proc: subprocess.Popen) -> None:
    """Close the leader's pidfd once proc has been reaped."""
    handle = getattr(proc, _PIDFD_ATTR, None)
    if handle is not None and proc.returncode is not None:
        handle.close()


_RUNNING, _EXITED, _GONE = "running", "exited", "gone"
_REAPED, _SENT, _PARTIAL = "reaped", "sent", "partial"
# How long a reap waits, after the group's final SIGKILL, for its members to finish dying.
SWEEP_WAIT = 1.0


def _leader(proc: subprocess.Popen) -> str:
    """Call under proc._waitpid_lock. _RUNNING; _EXITED: a zombie, not reaped
    (its pid, and the group ID, can't be reused); _GONE: reaped (by us, or
    behind Popen's back)."""
    if proc.returncode is not None:
        return _GONE
    if getattr(os, "waitid", None) is None:
        return _RUNNING  # can't tell without reaping (see _exited)
    flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
    # By pid, not P_PIDFD (that needs Linux 5.4, a pidfd only 5.3): under
    # the wait lock with returncode unset, proc.pid is still our unreaped
    # child, so it can't name anything else.
    try:
        got = os.waitid(os.P_PID, proc.pid, flags)
    except ChildProcessError:
        return _GONE
    return _RUNNING if got is None else _EXITED


def _members_left(pgid: int) -> bool:
    """Whether a live process other than the leader is in group pgid. Only
    meaningful while the leader is unreaped (the ID is pinned). killpg(pgid,
    0) can't tell: it counts a zombie leader. Without /proc: False."""
    try:
        entries = os.listdir("/proc")
    except OSError:
        # No /proc (macOS): killpg(pgid, 0) would count the zombie leader and
        # make every command wait out the whole grace. Report none; the reap
        # still SIGKILLs the group first, so leftovers don't outlive it.
        return False
    for entry in entries:
        if not entry.isdigit() or int(entry) == pgid:
            continue
        try:
            if os.getpgid(int(entry)) == pgid and _alive(int(entry)):  # a zombie can't do anything
                return True
        except OSError:
            continue  # gone meanwhile
    return False


def _signal(proc: subprocess.Popen, sig: int) -> str:
    """Signal proc's group (its leader included: a session leader can't
    leave its group, so one killpg reaches it exactly once), never through
    an ID that may have been reused. _REAPED: the leader is reaped, nothing
    was sent; _SENT: the group; _PARTIAL: Popen's wait lock stayed busy, so
    the reap can't be ruled out: the leader got it through its pidfd at
    most, the group nothing."""
    handle = getattr(proc, _PIDFD_ATTR, None)
    lock = proc._waitpid_lock
    if not lock.acquire(timeout=LOCK_WAIT):
        if handle is not None:
            with handle.lock:  # a pidfd names that process or nobody: safe without the lock
                if handle.fd is not None and _pidfd_signal(handle.fd, sig) is False:
                    return _REAPED
        return _PARTIAL
    try:
        if _leader(proc) == _GONE:
            return _REAPED
        _signal_group(proc.pid, sig)  # the leader is unreaped: the ID is still its group's
        return _SENT
    finally:
        lock.release()


def _reap(proc: subprocess.Popen, force: bool = False) -> Optional[bool]:
    """Reap proc's exited leader once its group has no other live member
    (force: also with members left, a stop whose time is up), under Popen's
    _waitpid_lock, then close its pidfd. None: not reaped (still running,
    members left, or the lock busy). True: reaped (now or before) with the
    group empty; False: reaped with members left."""
    lock = proc._waitpid_lock
    if not lock.acquire(timeout=LOCK_WAIT):
        return None
    try:
        if proc.returncode is not None:
            return not getattr(proc, _LEFT_ATTR, False)
        state = _leader(proc)
        if state == _RUNNING:
            return None
        left = state == _EXITED and _members_left(proc.pid)  # _GONE: the ID may be anyone's now
        if left and not force:
            return None
        if state == _EXITED:
            # The /proc scan is a snapshot: a member can fork a child after
            # it and exit before being looked at. One SIGKILL to the group,
            # while the zombie leader still pins its ID, reaches every
            # member there is at that instant (the kernel restarts a fork
            # that races with a group signal), so nothing in the group
            # outlives the reap.
            _signal_group(proc.pid, signal.SIGKILL)
            # No process can join the group after that SIGKILL (a fork racing
            # it is restarted and dies), so one scan that finds no live
            # member really means none: wait (bounded) for the killed ones,
            # a missed one included, to finish dying before the reap.
            end = time.monotonic() + SWEEP_WAIT
            left = _members_left(proc.pid)
            while left and time.monotonic() < end:
                time.sleep(0.01)
                left = _members_left(proc.pid)
            if left and not force:
                return None  # still unreaped: the ID stays pinned; tried again later
        try:
            pid, status = os.waitpid(proc.pid, os.WNOHANG)
        except ChildProcessError:  # reaped behind Popen's back: as Popen does
            pid, status = proc.pid, 0
        if pid != proc.pid:
            return None
        if left:
            setattr(proc, _LEFT_ATTR, True)
        handle_exitstatus = getattr(proc, "_handle_exitstatus", None)
        if handle_exitstatus is not None:
            handle_exitstatus(status)
        else:
            proc.returncode = os.waitstatus_to_exitcode(status)
    finally:
        lock.release()
    _release_pidfd(proc)
    return not left


def _settle(proc: subprocess.Popen, end: float) -> Optional[bool]:
    """Wait until the time.monotonic() end for the leader to exit and its
    group to empty, and reap it then (see _reap). None: not reaped by then."""
    while True:
        got = _reap(proc)
        if got is not None or time.monotonic() >= end:
            return got
        time.sleep(0.05)


def _stop_group(proc: subprocess.Popen, grace: float) -> bool:
    """Stop proc's group and reap its leader: SIGTERM, SIGKILL after grace,
    reaped as soon as the leader has exited and the group is empty, or
    after another grace past the SIGKILL. True: reaped (by this stop or
    another) with nothing left in the group."""
    got = _reap(proc)  # exited with nothing left (or reaped already): nothing to signal
    sent = _SENT
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if got is not None:
            return got
        sent = _signal(proc, sig)
        got = _settle(proc, time.monotonic() + grace)
    if got is None and sent == _SENT:
        got = _reap(proc, force=True)
    return bool(got)


def _await_reap(proc: subprocess.Popen) -> None:
    """The runner, after stopping proc's group: block until the leader is
    reaped (normally it already is; else it is stuck, or the wait lock was
    busy). Its group got its signals; this only reaps."""
    while proc.returncode is None:
        if not (_exited(proc) and _reap(proc, force=True) is not None):
            time.sleep(0.05)


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


class _stops_unblocked:
    """Around a Popen in a thread that blocked SIGTERM/SIGINT
    (block_stop_signals): the child inherits the spawning thread's signal
    mask, so a wrapper `docker` (a shell or Python script) would ignore the
    cancel's SIGTERM until the SIGKILL after the grace. The stops are
    unblocked for the fork and blocked again after; a stop arriving in
    between goes to the main thread's handler as usual. The re-exec never
    overlaps this: it happens only after the check thread has finished."""

    def __enter__(self):
        self._blocked = ()
        if threading.current_thread() is threading.main_thread():
            return self
        try:
            current = signal.pthread_sigmask(signal.SIG_BLOCK, [])
            self._blocked = tuple(s for s in STOP_SIGNALS if s in current)
            if self._blocked:
                signal.pthread_sigmask(signal.SIG_UNBLOCK, self._blocked)
        except (AttributeError, OSError, ValueError):
            self._blocked = ()
        return self

    def __exit__(self, *exc):
        if self._blocked:
            try:
                signal.pthread_sigmask(signal.SIG_BLOCK, self._blocked)
            except (AttributeError, OSError, ValueError):
                pass
        return False


def block_stop_signals() -> None:
    """In a helper thread, at its start: SIGTERM/SIGINT are never delivered
    to it. Python runs signal handlers on the main thread anyway, so this
    changes nothing for them, except that the kernel no longer hands a stop
    to this thread: once the main thread blocks them too (serve's re-exec,
    cli._restart), a stop stays pending (seen there, or carried across the
    exec) instead of being taken by a helper thread and lost with it."""
    if threading.current_thread() is threading.main_thread():
        return
    try:
        signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    except (AttributeError, OSError, ValueError):  # no pthread_sigmask (not POSIX)
        pass


class CancelToken:
    """Shared between a job and the commands it runs, so cancel() can stop them."""

    def __init__(self, grace: float = GRACE) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._procs: set = set()
        # (thread, proc) of each stop started by cancel(), for wait_stopped().
        self._stops: list = []
        self.grace = grace
        self._requested = False  # request(): seen by check() at once

    @property
    def cancelled(self) -> bool:
        return self._requested or self._event.is_set()

    def check(self) -> None:
        if self._requested or self._event.is_set():
            raise Cancelled()

    def request(self) -> None:
        """Mark the token cancelled for check() and cancelled, at once and
        signal-safely (one attribute store, no lock): a signal handler calls
        this, then has cancel() (which takes locks and stops commands) run
        on another thread. Code that checks in between sees the stop."""
        self._requested = True

    def wait(self, timeout: float) -> bool:
        """Pause up to timeout seconds, ending at once on cancel(); True if cancelled."""
        return self._event.wait(timeout)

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
        started, then SIGKILL the group of each of their commands not reaped
        yet, wait for those groups to empty (until the deadline, but at least
        KILL_WAIT seconds) and reap them. The stops run on daemon threads,
        which the interpreter doesn't wait for: a caller about to exit calls
        this, or a command that ignores SIGTERM outlives it. A reaped
        command's group is never signalled (its ID may be reused); whoever
        reaped it stopped the group first. True only when every group is gone."""
        with self._lock:
            stops = list(self._stops)
        for t, proc in stops:
            if proc.returncode is None:
                try:
                    t.join(max(0.0, deadline - time.monotonic()))
                except RuntimeError:  # never started (no thread to be had): killed below
                    pass
        gone, killed = True, []
        for _t, proc in stops:
            got = _reap(proc)
            if got is None:
                killed.append((proc, _signal(proc, signal.SIGKILL)))
            elif not got:
                gone = False
        end = max(deadline, time.monotonic() + KILL_WAIT)
        for proc, sent in killed:
            got = _settle(proc, end)
            if got is None and sent == _SENT:
                got = _reap(proc, force=True)
            if not got:
                gone = False
        return gone


def _stop_unreaped(proc: subprocess.Popen, grace: float) -> None:
    """A cancel's stop. One already reaped is finished: whoever reaped it
    stopped its group first."""
    if proc.returncode is None:
        with _Shield():
            _stop_group(proc, grace)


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
        with _Starting(), _stops_unblocked():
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
            if proc is not None:
                _attach_pidfd(proc)
            if proc is not None and cancel is not None:
                cancel.attach(proc)
        _Starting.armed()
        if proc is None:
            return missing
        started = time.monotonic()
        out, err = _communicate(proc, timeout, partial, grace)
        # Still inside the try: a signal arriving before the shield goes to
        # the cleanup below; inside it, it waits until leftovers are stopped.
        with _Shield():
            if cancel is not None:
                cancel.detach(proc)
            # Leftovers in the group (ones that detached from the pipes),
            # then the reap: the leader has exited but isn't reaped yet.
            stop_group(proc, grace)
            _await_reap(proc)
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
            _await_reap(proc)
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
                    if len(_open_fds(proc)) == 2:  # keep reading, or it may block on a full pipe
                        _communicate(proc, left, partial, grace)
                    elif not _wait_exit(proc, left):
                        raise subprocess.TimeoutExpired(proc.args, left)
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
        if proc is not None:
            _release_pidfd(proc)
    if cancel is not None:
        cancel.check()
    return subprocess.CompletedProcess(list(cmd), proc.returncode, _out(out, binary), _text(err))


DRAIN = 2.0  # seconds of output still read after a command exits


def _communicate(proc: subprocess.Popen, timeout: Optional[float], partial: dict,
                 grace: float = GRACE) -> Tuple[bytes, bytes]:
    """Like proc.communicate(timeout), except that it returns once the command
    has exited and DRAIN seconds have passed: a child that detached into its
    own session (setsid) and kept the pipes open can't hold it up for ever,
    and no stop_group reaches it. The leader is left unreaped (see "process
    cleanup"). Raises TimeoutExpired; partial gets the output read so far."""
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
            # Never reaped here: the caller stops what is left of the group
            # first, while the leader still pins the group ID.
            if exited_at is None and _exited(proc):
                exited_at = now
            if exited_at is not None and now - exited_at >= DRAIN:
                stop_pipe_holders(open_fds, grace=min(grace, 5.0))  # the caller's grace: a lookup's is short
                break
            if deadline is not None and now >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout)
        left = None if deadline is None else max(0.0, deadline - time.monotonic())
        if not _wait_exit(proc, left):  # the pipes closed, the command runs on
            raise subprocess.TimeoutExpired(proc.args, timeout)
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
    detached and closed the pipes can't be traced; see docs/how-it-works.md.

    Holders aren't our children: one that exits is reaped by its parent and
    its pid can be reused. Each is signalled only through a pidfd opened
    when it was found (and its fd table confirmed after that), so a signal
    reaches that process or nobody. Without pidfd support none is signalled:
    this logs them, and the caller closes its end of the pipes."""
    inodes = set()
    for fd in fds:
        try:
            inodes.add(f"pipe:[{os.fstat(fd).st_ino}]")
        except OSError:
            pass
    if not inodes or not os.path.isdir("/proc"):
        return
    if not _pidfd_supported():
        found = _holder_pids(inodes)
        if found:
            # Some may still be in the command's group (stop_group handles
            # those); ones that left it can't be signalled safely here.
            _warn(f"controllerd: {len(found)} process(es) still hold the command's output; without pidfd support "
                  "(Linux 5.3+) any that left its process group can't be stopped safely and may outlive it")
        return
    with _Shield(unwinding):
        # Rescanned after every round: a holder can start another process
        # (say, from its SIGTERM handler) that inherits the pipe.
        attempt = empty = 0
        # A bounded whole: holders that keep handing the pipe on can't hold
        # up the caller (a console shutting down) past it.
        budget_end = time.monotonic() + 2 * grace + 2.0
        while attempt < HOLDER_ROUNDS and time.monotonic() < budget_end:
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
            try:
                attempt += 1
                left = list(holders.values())
                for sig in (signal.SIGTERM, signal.SIGKILL):
                    # Refused (None): says nothing about the process, so it
                    # stays for the next signal; only False (gone) drops it.
                    left = [pidfd for pidfd in left if _pidfd_signal(pidfd, sig) is not False]
                    left = _wait_exited(left, min(budget_end, time.monotonic() + (grace if attempt == 1 else 1.0)))
                    if not left:
                        break
            finally:
                for pidfd in holders.values():
                    os.close(pidfd)


def _wait_exited(pidfds: list, end: float) -> list:
    """Wait until the time.monotonic() end for the processes behind pidfds
    to exit (a pidfd polls readable then); returns those still running."""
    left = set(pidfds)
    poller = select.poll()
    for fd in left:
        poller.register(fd, select.POLLIN)
    while left:
        wait = end - time.monotonic()
        if wait <= 0:
            break
        for fd, _events in poller.poll(max(1, int(wait * 1000))):
            left.discard(fd)
            poller.unregister(fd)
    return [fd for fd in pidfds if fd in left]


def _warn(line: str) -> None:
    """Log a line on stderr from a throwaway thread: never blocks, never raises."""
    def write() -> None:
        try:
            data = (line + "\n").encode("utf-8", "replace")
            while data:
                data = data[os.write(2, data):]
        except Exception:  # noqa: BLE001 - logging never fails anything
            pass

    try:
        threading.Thread(target=write, daemon=True).start()
    except RuntimeError:
        pass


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


def _pipe_holders(inodes: set) -> dict:
    """{pid: pidfd} of the processes holding a write end of the pipes. Each
    candidate's pidfd is opened first and its fd table read again after
    that: the pidfd then names a process that held the pipe after it was
    opened (a pid reused before the open is re-checked, one reused after it
    leaves the pidfd on the old, exited process, and signals fail). The
    caller closes the pidfds."""
    holders = {}
    for pid in _holder_pids(inodes):
        pidfd = _open_pidfd(pid)
        if pidfd is None:
            continue  # gone (or no pidfd): never signalled
        if _holds(pid, inodes):
            holders[pid] = pidfd
        else:
            os.close(pidfd)
    return holders


def _holder_pids(inodes: set) -> set:
    me = os.getpid()
    return {int(entry) for entry in os.listdir("/proc")
            if entry.isdigit() and int(entry) != me and _holds(int(entry), inodes)}


def _holds(pid: int, inodes: set) -> bool:
    """Whether the live process pid has a write end of one of the pipes open."""
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            if os.readlink(f"/proc/{pid}/fd/{fd}") in inodes and _writes(str(pid), fd):
                # Only writers keep the pipe open for us. A process with
                # just a read end can be another worker's command that
                # inherited ours while starting (before close_fds).
                return _alive(pid)
    except OSError:
        pass  # gone, or not ours to inspect
    return False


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
        with _Starting(), _stops_unblocked():  # see run()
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
            _attach_pidfd(proc)
            if on_start is not None:
                on_start()
            if cancel is not None:
                cancel.attach(proc)
        _Starting.armed()
        assert proc.stdout is not None
        _stream_lines(proc, log)
        _wait_exit(proc, None)  # the pipe can close before the command exits
        stop_group(proc)  # leftovers, then the reap (see "process cleanup")
        _await_reap(proc)
        code = proc.returncode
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
            _release_pidfd(proc)
    if cancel is not None and cancel.cancelled:
        raise Cancelled()
    return code
