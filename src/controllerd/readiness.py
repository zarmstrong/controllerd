"""serve's startup: the data directory's checks, the cold outage and readiness.

Before the console reads or writes anything in its data directory, serve
(cli.cmd_serve) runs the read-only storage check (check_storage:
storage.check() and the session key's read-only validation) on the single
check thread (Checker) and waits for it at most FIRST_CHECK_WAIT:

- it passes in time (the normal case): on the main thread, before the
  server listens, open_storage() does the writes the check allows
  (session.key.lock, storage.prepare(), a missing session key) and
  web.create_app builds the console (Store, users, jobs; the scheduler
  starts in its lifespan), which then serves as it always did, "ready"
  from its first request. Nothing re-checks: a later Docker outage
  changes nothing;
- it fails (Docker not answering, the identity unverified, the directory
  not on a persistent mount, a filesystem check failing, a damaged
  session.key), doesn't finish in time (a stalled filesystem), or the
  writes after it fail: serve starts in cold mode (web.create_cold_app).

In cold mode the process builds nothing and writes nothing in the data
directory (no Store, session key, users, jobs or scheduler):

- GET /healthz answers 200 "ok" as always (boundary.py; HAProxy checks it);
- GET /readyz answers 503 "not ready" (boundary.py; the image's HEALTHCHECK);
- every other request gets 503 with Retry-After from ColdGate, before any
  session cookie is decoded;
- the check thread re-runs the read-only check (every 2 s at first,
  backing off to 30 s; its docker inspect bounded by identity.TIMEOUT),
  logging why it failed to stderr (the first time, when the reason
  changes, and at most every LOG_EVERY seconds otherwise). It is the same
  thread that ran the first check, so only one check ever runs at a time
  (a stalled first check just delays the retries).

When a cold-mode check passes, the console restarts itself: the check
thread asks the uvicorn server to exit (cli.console_server's
request_restart), uvicorn shuts down normally, and serve re-execs itself
with the same command line (cli._restart: same PID, a fresh interpreter),
which then starts the normal way. A stop requested at any point wins: no
exec happens after a SIGTERM/SIGINT. If the check fails again in the new
process, it goes back to cold mode with its own backoff.

Shutdown during a cold outage stops the check promptly (its wait is an
Event, its docker inspect is cancelled through the token) and stops nothing
that was never built.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, List, Optional

from . import identity, procs, storage
from .boundary import _stderr, respond
from .store import Store, session_key_lock

RETRY_FIRST = 2.0  # seconds before the first retry
RETRY_MAX = 30.0  # the longest wait between retries
LOG_EVERY = 300.0  # seconds between repeats of an unchanged failure in the log
RETRY_AFTER = "5"  # the 503s' Retry-After
NOT_READY_TEXT = "controllerd is starting: it can't use its data directory yet. Try again shortly."
# How long serve waits for the first check before it starts in cold mode:
# what the check itself can take (its docker inspect: identity.TIMEOUT, then
# SIGTERM and SIGKILL after procs.GRACE), and a little more for the
# filesystem checks. A check that takes longer (a stalled filesystem) goes on
# in the background while cold mode serves /healthz.
FIRST_CHECK_WAIT = identity.TIMEOUT + procs.GRACE + 2.0
# How long shutdown waits for a check in progress: its docker inspect is
# cancelled (SIGTERM, SIGKILL after procs.GRACE) and reaped.
JOIN_WAIT = procs.GRACE + 2.0
# How long making a missing session key waits for session.key.lock (another
# process creating the key): past it the start fails like a failed check
# (cold mode), and a stop's cancel ends the wait at once.
KEY_LOCK_WAIT = 5.0
RESTART_LINE = "controllerd: storage verified; restarting the console to start normally"
# The restarted process waits for its first check at least twice as long as
# the check that passed took (plus a little), up to this: storage that is
# valid but slow to check (above FIRST_CHECK_WAIT) still starts, instead of
# going cold, passing and restarting forever.
FIRST_CHECK_WAIT_MAX = 120.0
WAIT_OPTION = "--first-check-wait"


def first_check_wait(given: Optional[float]) -> float:
    """How long serve waits for its first check: FIRST_CHECK_WAIT, or what
    the restart passed on (--first-check-wait), never more than the cap."""
    if not given or given <= FIRST_CHECK_WAIT:
        return FIRST_CHECK_WAIT
    return min(float(given), FIRST_CHECK_WAIT_MAX)


def restart_would_loop(passed_in: Optional[float]) -> bool:
    """A passing check this slow wouldn't fit even the longest wait after a
    restart: restarting would time out, go cold and restart again forever."""
    return passed_in is not None and passed_in + 2.0 > FIRST_CHECK_WAIT_MAX


def restart_argv(argv: List[str], passed_in: Optional[float]) -> List[str]:
    """argv for the re-exec: the same command line, with any earlier
    --first-check-wait replaced by one covering the check that just passed
    (twice its time plus 2 s; none when it fit FIRST_CHECK_WAIT anyway)."""
    kept = [a for a in argv if not a.startswith(WAIT_OPTION + "=")]
    if passed_in is not None:
        wait = min(2 * passed_in + 2.0, FIRST_CHECK_WAIT_MAX)
        if wait > FIRST_CHECK_WAIT:
            kept.append(f"{WAIT_OPTION}={wait:.1f}")
    return kept

Check = Callable[[procs.CancelToken], Any]


class LineLog:
    """Lines on stderr from a daemon writer thread through a bounded queue:
    a stalled stderr never blocks the caller (lines are dropped when full)."""

    def __init__(self, write: Optional[Callable[[str], None]] = None, size: int = 64) -> None:
        self._write = write or _stderr
        self._queue: "queue.Queue[str]" = queue.Queue(maxsize=size)
        self._lock = threading.Lock()
        self._writer: Optional[threading.Thread] = None

    def __call__(self, line: str) -> None:
        with self._lock:
            if self._writer is None:
                writer = threading.Thread(target=self._run, name="startup-log", daemon=True)
                try:
                    writer.start()
                except RuntimeError:  # no thread to be had (a PID/thread limit): drop the line,
                    return            # try again with the next; logging never stops the caller
                self._writer = writer
        try:
            self._queue.put_nowait(line)
        except queue.Full:
            pass

    def _run(self) -> None:
        procs.block_stop_signals()  # stops go to the main thread (and survive a re-exec)
        while True:
            line = self._queue.get()
            try:
                self._write(line)
            except Exception:  # noqa: BLE001 - logging never fails anything
                pass
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 2.0) -> bool:
        end = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)
        return True


# -- the check and the writes it allows -------------------------------------------------

def check_storage(settings, cancel: procs.CancelToken) -> storage.Checked:
    """The read-only check (the check thread runs it): storage.check(), then
    an existing session.key read and validated (no lock, no write), so a
    damaged one refuses with the directory untouched. Raises
    storage.StorageError, or procs.Cancelled once a stop was requested."""
    try:
        checked = storage.check(settings, cancel=cancel)
    except storage.StorageError:
        cancel.check()  # stopped meanwhile (its docker inspect cancelled): not a reason to log
        raise
    cancel.check()
    storage.read_session_key(checked.path)
    cancel.check()
    return checked


@dataclass
class Opened:
    """The data directory once serve's normal start wrote what it needed."""

    path: Path  # the resolved directory
    store: Store
    secret: str  # the session key


def open_storage(settings, checked: storage.Checked, cancel: procs.CancelToken) -> Opened:
    """The writes a passed check allows (serve's main thread, before the
    server listens): storage.prepare() (tighten the directory, logs/) and,
    for a missing key, session.key.lock first (bounded, cancellable; no
    Store, so nothing else is made), prepare() and the key under the same
    hold. Another process holding the lock refuses with nothing written. A
    stop requested meanwhile (cancel) raises procs.Cancelled before any
    write. Then the Store of the resolved directory (create=False: a
    directory gone since the check is refused, never recreated) and its
    session key. settings.data_dir becomes the resolved directory: a
    configured link retargeted later can't split the state."""
    cancel.check()
    storage.still_checked(checked)  # replaced since the check: not even a lock file written there
    # A stop is looked for after every step that can be slow (a stalled
    # filesystem) and before every write: none is made once it came.
    existing = storage.read_session_key(checked.path)
    cancel.check()
    if existing is not None:
        storage.still_checked(checked)  # replaced while the key was read (through its open file)
        cancel.check()  # a stop while that ran: prepare() writes
        path = storage.prepare(checked)
    else:
        with session_key_lock(checked.path, timeout=KEY_LOCK_WAIT, cancel=cancel):
            cancel.check()  # a stop requested while it waited for the lock: write nothing
            storage.still_checked(checked)
            cancel.check()  # a stop while that ran: prepare() writes
            path = storage.prepare(checked)
            cancel.check()  # a stop while prepare() ran: no key made after it
            missing = storage.read_session_key(path) is None
            cancel.check()  # a stop during that read: no key either
            if missing:
                storage.create_session_key(path)
    cancel.check()
    settings.data_dir = path
    store = Store(path, create=False, ident=checked.ident)  # gone since the check: refused, not recreated
    secret = store.session_secret(timeout=KEY_LOCK_WAIT, cancel=cancel)
    return Opened(path, store, secret)


def failure_reason(exc: BaseException) -> str:
    """What the log says about a failed check or start (an unexpected
    error's text can hold paths or contents: only its type is shown)."""
    if isinstance(exc, storage.StorageError):
        return str(exc)
    return f"the data directory's check failed ({type(exc).__name__})"


# -- the check thread -----------------------------------------------------------------------

@dataclass(frozen=True)
class First:
    """The first check's outcome, as serve sees it."""

    passed: bool
    value: Any = None  # check()'s answer when it passed


_FIRST, _NORMAL, _COLD = "first", "normal", "cold"


class Checker:
    """The single storage-check thread: it runs the first check, and in
    cold mode carries on as the retry loop, so only one check runs at a time.

    check(cancel) -> its answer (raises storage.StorageError; read-only).
    serve: start(), then first(bound) for the outcome, then exactly one of
    started() (normal start: the thread ends), go_cold(on_pass, delay)
    (cold mode: retry after delay, on_pass() once a check passes, then the
    thread ends) or stop(). A go_cold() before the first check ended (it
    took longer than the bound) makes that check count as a retry: if it
    passes, on_pass() at once.

    token: cancelled by stop() (and by serve's early-stop handlers): a
    check in progress (its docker inspect) ends on it."""

    def __init__(self, check: Check, token: Optional[procs.CancelToken] = None,
                 log: Optional[Callable[[str], None]] = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._check = check
        self.passed_in: Optional[float] = None  # seconds the last passing check took
        self._cancel = token if token is not None else procs.CancelToken()
        self._stop = threading.Event()
        self.log = log or LineLog()
        self._clock = clock
        self._lock = threading.Lock()
        self._mode = _FIRST
        self._first: Optional[First] = None
        self._first_done = threading.Event()
        self._decided = threading.Event()
        self._on_pass: Optional[Callable[[], None]] = None
        self._delay = RETRY_FIRST
        self._thread: Optional[threading.Thread] = None
        self.reason = ""
        self._logged: Optional[str] = None
        self._logged_at = 0.0
        self.failures = 0
        self.attempts = 0
        self.passed = False  # a cold-mode check passed (on_pass was called)

    @property
    def token(self) -> procs.CancelToken:
        return self._cancel

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    # -- one check ---------------------------------------------------------------
    def attempt(self) -> First:
        """One check; a failure is logged (rate-limited), a cancelled one not."""
        self.attempts += 1
        began = time.monotonic()
        try:
            value = self._check(self._cancel)
        except procs.Cancelled:
            return First(False)
        except Exception as exc:  # noqa: BLE001 - never fatal: cold mode, retried
            if not (self._stop.is_set() or self._cancel.cancelled):
                self.failed(failure_reason(exc))
            return First(False)
        self.reason = ""
        self.passed_in = time.monotonic() - began
        return First(True, value)

    def failed(self, reason: str) -> None:
        """A failed check or start: logged the first time, when the reason
        changes, and at most every LOG_EVERY seconds otherwise."""
        self.failures += 1
        self.reason = reason
        now = self._clock()
        if reason != self._logged or now - self._logged_at >= LOG_EVERY:
            self._logged, self._logged_at = reason, now
            self.log(f"controllerd: not ready (every request but /healthz gets 503): {' '.join(reason.split())}")

    # -- serve's side ------------------------------------------------------------
    def start(self) -> None:
        """The check thread, running the first check now."""
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="storage-check", daemon=True)
            self._thread.start()

    def first(self, timeout: float, stopped: Callable[[], bool] = lambda: False, step: float = 0.05) -> Optional[First]:
        """The first check's outcome, waited for at most timeout seconds
        (in short steps, ending early once stopped() is true: serve's
        early-stop flag, set by a signal handler that can't take locks);
        None if it hasn't finished."""
        end = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._first is not None:
                    return self._first
            left = end - time.monotonic()
            if left <= 0 or stopped():
                return None
            self._first_done.wait(min(step, left))

    def started(self) -> None:
        """serve started normally from the first check: the thread ends."""
        self._decide(_NORMAL)

    def go_cold(self, on_pass: Callable[[], None], delay: float = RETRY_FIRST) -> None:
        """Cold mode: retry after delay seconds (backing off), and call
        on_pass() (from the check thread) once a check passes."""
        self._decide(_COLD, on_pass, delay)

    def _decide(self, mode: str, on_pass: Optional[Callable[[], None]] = None, delay: float = RETRY_FIRST) -> None:
        with self._lock:
            if self._mode == _FIRST:
                self._mode, self._on_pass, self._delay = mode, on_pass, delay
        self._decided.set()

    def stop(self) -> None:
        """Stop checking: a check in progress is cancelled (its docker
        inspect stopped), the wait between checks ends. Never waits."""
        self._cancel.cancel()
        self._stop.set()
        self._decided.set()

    def join(self, timeout: float = JOIN_WAIT) -> None:
        """Wait (bounded) for the check thread after stop()."""
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    # -- the thread ----------------------------------------------------------------
    def _run(self) -> None:
        procs.block_stop_signals()  # stops go to the main thread (and survive a re-exec)
        outcome = self.attempt()
        with self._lock:
            counts = self._mode == _COLD  # serve stopped waiting for it: it is a retry
            if not counts:
                self._first = outcome
        self._first_done.set()
        self._decided.wait()
        with self._lock:
            mode, on_pass, delay = self._mode, self._on_pass, self._delay
        if mode != _COLD or self._stop.is_set():
            return
        if counts and outcome.passed and self._pass(on_pass):
            return
        if counts:
            delay = RETRY_FIRST
        while not self._stop.wait(delay):
            if self.attempt().passed and self._pass(on_pass):
                return
            delay = min(delay * 2, RETRY_MAX)

    def _pass(self, on_pass: Optional[Callable[[], Optional[bool]]]) -> bool:
        """A passing check: on_pass() (the restart request). True ends the
        checking; on_pass() returning False declines this pass (a check too
        slow for the restarted process to wait for) and checking goes on."""
        if self._stop.is_set():
            return True
        if on_pass is not None and on_pass() is False:
            return False
        self.passed = True
        return True


class ColdGate:
    """ASGI middleware between the browser boundary and the (empty) cold
    app: 503 with Retry-After for every request that gets this far (all
    but GET /healthz and GET /readyz, which the boundary answers), before
    any session is decoded: there is no session key in cold mode."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)  # lifespan
            return
        await respond(scope, send, 503, NOT_READY_TEXT, {"Retry-After": RETRY_AFTER})


__all__ = ["Checker", "ColdGate", "First", "LineLog", "NOT_READY_TEXT", "Opened", "RESTART_LINE", "RETRY_AFTER",
           "check_storage", "open_storage"]
