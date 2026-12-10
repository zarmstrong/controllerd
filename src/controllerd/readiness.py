"""serve's startup: the data directory's checks, the cold outage and readiness.

Before the console reads or writes anything in its data directory it runs
storage.check()/prepare() (storage.py). When that passes at startup (the
normal case) the console is built right away, before the server listens,
and serves as it always did. When it doesn't (Docker not answering, the
identity unverified, the directory not on a persistent mount, a filesystem
check failing, a damaged session.key), the console is in a cold outage:

- GET /healthz answers 200 "ok" as always (boundary.py; HAProxy checks it);
- GET /readyz answers 503 "not ready" (boundary.py; the image's HEALTHCHECK);
- every other request gets 503 with Retry-After, from StorageGate, before
  the session cookie is decoded and before anything touches the data
  directory;
- nothing is written there: no Store, session key, users, jobs or
  scheduler exist yet;
- a background thread retries the check (every 2 s at first, backing off to
  30 s; each attempt bounded by identity.TIMEOUT), logging why it failed to
  stderr (the first time, when the reason changes, and at most every
  LOG_EVERY seconds otherwise). Once it passes, the console is built (Store,
  session key, users, jobs), the scheduler starts, and only then is
  "ready" published. A later Docker outage never takes that back.

Shutdown during a cold outage stops the retry promptly (its wait is an
Event, its docker inspect is cancelled) and stops nothing that was never
built. Building the console (and publishing ready) and the start of
shutdown are mutually exclusive (Startup.shutdown): a check that passes as
shutdown begins builds nothing, and a console built just before is closed.
Making a missing session key waits for session.key.lock (taken before the
check writes anything: web.create_app) at most KEY_LOCK_WAIT seconds and
stops at once on shutdown's cancel (Startup.token), so neither the first
attempt in create_app nor shutdown can hang on another process holding it.
serve's provisional signal handlers (cli.cmd_serve) cancel the same token
when a stop is requested before the server runs.
"""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from starlette.middleware.sessions import SessionMiddleware

from . import procs, storage
from .boundary import _stderr, respond

RETRY_FIRST = 2.0  # seconds before the first retry
RETRY_MAX = 30.0  # the longest wait between retries
LOG_EVERY = 300.0  # seconds between repeats of an unchanged failure in the log
RETRY_AFTER = "5"  # the 503s' Retry-After
NOT_READY_TEXT = "controllerd is starting: it can't use its data directory yet. Try again shortly."
# How long shutdown waits for a retry in progress: its docker inspect is
# cancelled (SIGTERM, SIGKILL after procs.GRACE) and reaped.
JOIN_WAIT = procs.GRACE + 2.0
# How long building the console waits for session.key.lock (another process
# creating the key): past it the attempt fails like any other (not ready,
# retried later), and shutdown's cancel ends the wait at once, so neither
# create_app nor shutdown (which takes the build lock) waits longer.
KEY_LOCK_WAIT = 5.0

Check = Callable[[procs.CancelToken], Path]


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
                self._writer = threading.Thread(target=self._run, name="startup-log", daemon=True)
                self._writer.start()
        try:
            self._queue.put_nowait(line)
        except queue.Full:
            pass

    def _run(self) -> None:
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


class Startup:
    """Verifies the data directory and builds the console's storage side.

    check(cancel) -> the resolved data directory (raises storage.StorageError);
    build(path) -> the session key, building the console's Store, users and
    jobs (raises storage.StorageError for a refused key). Both run at most
    one at a time (the first attempt in create_app, later ones on the retry
    thread). Anything build() waits on must end on Startup.token (cancelled
    when shutdown begins, before shutdown takes the build lock) and be
    bounded (KEY_LOCK_WAIT for session.key.lock)."""

    def __init__(self, check: Check, build: Callable[[Path], str], stop: threading.Event,
                 log: Optional[Callable[[str], None]] = None, clock: Callable[[], float] = time.monotonic,
                 token: Optional[procs.CancelToken] = None) -> None:
        self._check = check
        self._build = build
        self._stop = stop  # the console's: set when shutdown begins
        self.log = log or LineLog()
        self._clock = clock
        self._ready = threading.Event()
        self._attempt_lock = threading.Lock()
        # Held while the console is built and ready published, and while
        # shutdown sets the stop flag: one of them happens first, entirely.
        self._build_lock = threading.Lock()
        # token: one the caller already holds (serve's provisional signal
        # handlers cancel it before the server runs); default: a new one.
        self._cancel = token if token is not None else procs.CancelToken()
        self._thread: Optional[threading.Thread] = None
        self.secret: Optional[str] = None
        self.reason = ""
        self._logged: Optional[str] = None
        self._logged_at = 0.0
        self.failures = 0
        self.attempts = 0

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    @property
    def token(self) -> procs.CancelToken:
        """Cancelled when shutdown begins: the check and build() end on it."""
        return self._cancel

    # -- one attempt -------------------------------------------------------------
    def attempt(self) -> bool:
        """One check; on success the console is built, then ready is
        published (last, so whoever sees it sees everything built)."""
        with self._attempt_lock:
            if self._ready.is_set():
                return True
            if self._stop.is_set():
                return False
            self.attempts += 1
            try:
                path = self._check(self._cancel)  # not under _build_lock: shutdown never waits for Docker
                # Build and publish, or shutdown: never both (shutdown()).
                with self._build_lock:
                    if self._stop.is_set():
                        return False  # shutdown began while the check finished: build nothing
                    secret = self._build(path)
                    self.secret = secret
                    self.reason = ""
                    self._ready.set()
            except procs.Cancelled:
                return False
            except Exception as exc:  # noqa: BLE001 - never fatal: retried
                if self._stop.is_set():
                    return False  # shutdown cancelled it: not a reason worth logging
                self._failed(str(exc) if isinstance(exc, storage.StorageError)
                             else f"the data directory's check failed ({type(exc).__name__})")
                return False
        if self.failures:
            self.log("controllerd: the data directory is verified; the console is ready")
        return True

    def _failed(self, reason: str) -> None:
        self.failures += 1
        self.reason = reason
        now = self._clock()
        if reason != self._logged or now - self._logged_at >= LOG_EVERY:
            self._logged, self._logged_at = reason, now
            self.log(f"controllerd: not ready (every request but /healthz gets 503): {' '.join(reason.split())}")

    # -- the retry thread ------------------------------------------------------------
    def start(self, on_ready: Callable[[], None]) -> None:
        """At the app's startup: on_ready() now if ready, else retry in the
        background and call on_ready() once ready (unless shutting down)."""
        if self.ready:
            on_ready()
            return
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._retry, args=(on_ready,), name="storage-check", daemon=True)
        self._thread.start()

    def _retry(self, on_ready: Callable[[], None]) -> None:
        delay = RETRY_FIRST
        while not self._stop.wait(delay):
            if self.attempt():
                if not self._stop.is_set():
                    on_ready()
                return
            delay = min(delay * 2, RETRY_MAX)

    def cancel(self) -> None:
        """Shutdown began: stop retrying and cancel a check in progress
        (its docker inspect is stopped). Never waits."""
        self._cancel.cancel()

    def shutdown(self) -> None:
        """cancel(), then set the stop flag under the build lock: when this
        returns, the console was either built and published first (the
        caller closes what was built) or is never built. Waits at most for
        a build in progress (never for the Docker check); the cancel comes
        first, so a build waiting on session.key.lock gives up at once
        rather than after KEY_LOCK_WAIT."""
        self.cancel()
        with self._build_lock:
            self._stop.set()

    def join(self, timeout: float = JOIN_WAIT) -> None:
        """Wait (bounded) for the retry thread after cancel()."""
        thread = self._thread
        if thread is not None:
            thread.join(timeout)


class StorageGate:
    """ASGI middleware between the browser boundary and the routes: 503 with
    Retry-After until the startup is ready, decided before the session is
    decoded (the session middleware, and its key, exist only once ready).
    Then it is SessionMiddleware, configured as the console always was."""

    def __init__(self, app, startup: Startup, session_options: dict) -> None:
        self.app = app
        self.startup = startup
        self.options = dict(session_options)
        self._sessions: Optional[SessionMiddleware] = None

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)  # lifespan
            return
        sessions = self._sessions
        if sessions is None:
            if not self.startup.ready:
                await respond(scope, send, 503, NOT_READY_TEXT, {"Retry-After": RETRY_AFTER})
                return
            sessions = self._sessions = SessionMiddleware(self.app, secret_key=self.startup.secret, **self.options)
        await sessions(scope, receive, send)


__all__ = ["LineLog", "NOT_READY_TEXT", "RETRY_AFTER", "Startup", "StorageGate"]
