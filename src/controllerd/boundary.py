"""The console's browser boundaries, as pure ASGI middleware (no buffering,
receive passed through untouched except for the body limits):

- Host: one well-formed Host header, listed in the allowed hosts (enforce
  mode) or logged (report mode). Exactly `GET /healthz` and `GET /readyz`
  are exempt (health and readiness checks send no, or any, Host).
- Origin, on state-changing methods: a cross-site or opaque origin is
  refused; an unlisted alias of the request's own host is logged in report
  mode. A request without Origin goes on to the endpoint's CSRF check.
- Request bodies of state-changing methods: at most BODY_LIMIT bytes, read
  within BODY_TIMEOUT seconds, by at most BODY_READERS requests at once.

Installed outside SessionMiddleware, so a refused request never decodes or
sets a session cookie.
"""

from __future__ import annotations

import asyncio
import os
import sys
import queue
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse

from .config import Settings
from .urlpolicy import DEFAULT_PORTS, Authority, Origin, escape_for_log, parse_origin, same_authority, split_header_authority

BODY_LIMIT = 16 * 1024  # bytes
BODY_TIMEOUT = 5.0  # seconds to receive a whole body, from the first read
BODY_READERS = 8  # requests reading a body at once
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
READY_RETRY_AFTER = "5"  # /readyz's Retry-After while not ready

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def security_headers(hsts: int = 0, static: bool = False) -> dict:
    """The headers SecurityHeaders adds (for responses it can't see: the
    500 page Starlette's error middleware sends outside it)."""
    headers = {
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",
    }
    if hsts and hsts > 0:
        headers["Strict-Transport-Security"] = f"max-age={int(hsts)}"
    if not static:
        headers["Cache-Control"] = "no-store"
    return headers


class SecurityHeaders:
    """CSP and the other security headers on every response (refusals by
    the boundary included), unless the response set its own. hsts > 0:
    Strict-Transport-Security max-age=hsts too (CONTROLLERD_HSTS_MAX_AGE;
    no includeSubDomains or preload)."""

    def __init__(self, app, hsts: int = 0) -> None:
        self.app = app
        self.hsts = int(hsts) if hsts and hsts > 0 else 0

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        static = scope.get("path", "").startswith("/static/")

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in security_headers(self.hsts, static).items():
                    headers.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


QUEUE_LINES = 256  # report-mode lines waiting on a slow stderr; more are counted, not queued


class ReportLog:
    """Report-mode "would refuse" lines on stderr, bounded: one line per
    (kind, authority) per `per_key` seconds, at most `max_keys` authorities
    tracked and `max_lines` lines per `window`; the rest are counted and the
    count is reported once the window has passed. Never logs paths,
    queries, cookies or raw headers. Thread-safe; never raises; never
    blocks the caller on the write (a writer thread does it)."""

    def __init__(self, write: Optional[Callable[[str], None]] = None, clock: Callable[[], float] = time.monotonic,
                 per_key: float = 600, window: float = 600, max_lines: int = 30, max_keys: int = 64) -> None:
        self._write = write if write is not None else _stderr
        self._clock = clock
        self.per_key, self.window, self.max_lines, self.max_keys = per_key, window, max_lines, max_keys
        self._lock = threading.Lock()
        self._seen: Dict[Tuple[str, str], float] = {}
        self._window_start = clock()
        self._lines = 0
        self._suppressed = 0
        # Lines go to a writer thread through a bounded queue: a stalled
        # stderr (a full pipe, a stuck logging driver) must never block the
        # event loop, and so every request and /healthz, behind it.
        self._queue: "queue.Queue[str]" = queue.Queue(maxsize=QUEUE_LINES)
        self._writer: Optional[threading.Thread] = None

    def _roll(self, now: float) -> None:
        if now - self._window_start < self.window:
            return
        if self._suppressed:
            self._queue_line(self._summary_line(self._suppressed, f" in the last {int(self.window // 60)} min"),
                             summary=self._suppressed)
        self._window_start, self._lines = now, 0
        self._seen = {k: t for k, t in self._seen.items() if now - t < self.per_key}

    def event(self, kind: str, authority: str, message: str) -> None:
        """kind: "host" or "origin"; authority: what is logged (escaped here);
        message: the rest of the line (a fixed text)."""
        now = self._clock()
        with self._lock:
            self._roll(now)
            key = (kind, authority)
            last = self._seen.get(key)
            if last is not None and now - last < self.per_key:
                self._suppressed += 1
            elif last is None and len(self._seen) >= self.max_keys:
                self._suppressed += 1
            elif self._lines >= self.max_lines:
                self._suppressed += 1
            else:
                self._seen[key] = now
                self._lines += 1
                self._queue_line(self._event_line(kind, authority, message))

    # The lines' wording (a subclass logs other events the same bounded way).
    def _event_line(self, kind: str, key: str, message: str) -> str:
        return f"controllerd: report mode: would refuse {kind} '{escape_for_log(key)}' {message}"

    def _summary_line(self, count: int, when: str) -> str:
        return f"controllerd: report mode: {count} more would-refuse event(s) not logged{when}"

    def flush(self) -> None:
        """Report what is still suppressed (at shutdown)."""
        with self._lock:
            if self._suppressed:
                self._queue_line(self._summary_line(self._suppressed, ""), summary=self._suppressed)
        self.drain()

    def _queue_line(self, line: str, summary: int = 0) -> None:
        """Hand a line to the writer thread; never waits. Called with the
        lock held. `summary`: the suppressed events the line reports, taken
        off the count only once the line is queued. A line that doesn't fit
        (the writer is stuck) is counted as suppressed instead (a summary's
        events simply stay counted), so later totals stay whole."""
        if self._writer is None:
            writer = threading.Thread(target=self._run, name="report-log", daemon=True)
            try:
                writer.start()
            except RuntimeError:
                # No thread to be had (resource limits): the line is counted
                # as suppressed, never raised to the caller; the next line
                # tries again.
                if not summary:
                    self._suppressed += 1
                return
            self._writer = writer
        try:
            self._queue.put_nowait(line)
        except queue.Full:
            if not summary:
                self._suppressed += 1
            return
        self._suppressed -= summary

    def _run(self) -> None:
        from .procs import block_stop_signals

        block_stop_signals()  # stops go to the main thread (and survive serve's re-exec)
        while True:
            line = self._queue.get()
            try:
                self._write(line)
            except Exception:  # noqa: BLE001 - logging never fails anything
                pass
            finally:
                self._queue.task_done()

    def drain(self, timeout: float = 2.0) -> bool:
        """Wait up to `timeout` seconds for the queued lines to be written
        (at exit, in tests). False if the writer is still stuck."""
        end = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)
        return True


def _stderr(line: str) -> None:
    """Write straight to file descriptor 2 when there is one. A write through
    sys.stderr that blocks on a full pipe holds the stream's buffer lock, and
    the interpreter's own flush of sys.stderr at exit then waits for it
    forever; os.write holds no Python lock, so a stuck write here doesn't
    hold up the exit. (A consumer that stops reading stderr altogether still
    blocks Uvicorn's own log writes, e.g. "Shutting down"; this log, at most
    30 lines per 10 minutes, can't fill a pipe that is being read.)"""
    data = (line + "\n").encode("utf-8", "backslashreplace")
    try:
        fd = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):  # no real stream (tests, embedded)
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
        return
    while data:
        data = data[os.write(fd, data):]


class BodyRejected(Exception):
    """A request body broke a limit; the boundary answers `status`."""

    def __init__(self, status: int, text: str, headers: Optional[dict] = None) -> None:
        super().__init__(text)
        self.status, self.text, self.headers = status, text, headers or {}


class BodyGate:
    """The body limits, shared by all requests (tests may change them)."""

    def __init__(self, limit: int = BODY_LIMIT, timeout: float = BODY_TIMEOUT, readers: int = BODY_READERS) -> None:
        self.limit, self.timeout, self.readers = limit, timeout, readers
        self._lock = threading.Lock()
        self.active = 0

    def acquire(self) -> bool:
        with self._lock:
            if self.active >= self.readers:
                return False
            self.active += 1
            return True

    def release(self) -> None:
        with self._lock:
            self.active -= 1


class _BodyReader:
    """receive() for one state-changing request: counts the bytes actually
    received, bounds the time to receive them and holds a reader slot
    from the first read until the body is complete (or the request ends)."""

    def __init__(self, gate: BodyGate, receive, declared: Optional[int]) -> None:
        self.gate, self._receive, self.declared = gate, receive, declared
        self.done = False
        self.slot = False
        self.received = 0
        self.deadline: Optional[float] = None
        self.rejection: Optional[BodyRejected] = None

    def _reject(self, exc: BodyRejected):
        self.rejection = exc
        self.close()
        raise exc

    def close(self) -> None:
        if self.slot:
            self.slot = False
            self.gate.release()

    async def receive(self):
        if self.done:
            return await self._receive()  # after the body: waiting for a disconnect
        if self.rejection is not None:
            raise self.rejection
        loop = asyncio.get_running_loop()
        if self.deadline is None:
            if not self.gate.acquire():
                self._reject(BodyRejected(429, "Too many requests at once; try again", {"Retry-After": "5"}))
            self.slot = True
            self.deadline = loop.time() + self.gate.timeout
        remaining = self.deadline - loop.time()
        if remaining <= 0:
            self._reject(BodyRejected(408, "Request body too slow"))
        try:
            message = await asyncio.wait_for(self._receive(), remaining)
        except asyncio.TimeoutError:
            self._reject(BodyRejected(408, "Request body too slow"))
        if message["type"] == "http.request":
            self.received += len(message.get("body", b""))
            if self.received > self.gate.limit:
                self._reject(BodyRejected(413, "Request body too large"))
            if self.declared is not None and self.received > self.declared:
                self._reject(BodyRejected(400, "Request body longer than its Content-Length"))
            if not message.get("more_body", False):
                self.done = True
                self.close()
        else:  # http.disconnect
            self.done = True
            self.close()
        return message


def _headers(scope, name: bytes) -> List[bytes]:
    return [v for k, v in scope.get("headers") or () if k.lower() == name]


async def _no_receive():
    return {"type": "http.disconnect"}


async def respond(scope, send, status: int, text: str, headers: Optional[dict] = None) -> None:
    response = PlainTextResponse(text, status_code=status, headers=headers)
    await response(scope, _no_receive, send)


async def refuse(scope, send, status: int, text: str, headers: Optional[dict] = None) -> None:
    # Connection: close: the request's body (if any) was not read.
    await respond(scope, send, status, text, {"Connection": "close", **(headers or {})})


class BrowserBoundary:
    def __init__(self, app, settings: Settings, gate: BodyGate, report: ReportLog,
                 ready: Optional[Callable[[], bool]] = None) -> None:
        self.app = app
        # Whether the console is ready: always for a console built at
        # startup (None); never in serve's cold mode (web.create_cold_app).
        self.ready = ready or (lambda: True)
        self.gate = gate
        self.report = report
        self.enforce = settings.host_check_mode == "enforce"
        self.hosts = frozenset(settings.hosts())
        origins = settings.origins()
        self.origins = frozenset(origins) if origins is not None else None

    def _origin_allowed(self, scope, origin: Origin, host: Authority) -> bool:
        if self.origins is not None:
            return origin in self.origins
        # No public URL and no list: the request's own scheme (from the
        # connection, never forwarded headers) and Host.
        scheme = scope.get("scheme", "http")
        scheme = scheme if scheme in DEFAULT_PORTS else "http"
        return origin == Origin(scheme, host.host, host.port if host.port is not None else DEFAULT_PORTS[scheme])

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)  # lifespan
            return
        if scope["type"] == "websocket":
            # The console has none; refuse before anything decodes a session.
            await send({"type": "websocket.close", "code": 1008})
            return
        method = scope.get("method", "GET")
        if method == "GET" and scope.get("path") == "/healthz":
            # Health checks send no (or any) Host: a constant answer that
            # touches no session, store, Docker or lock.
            await respond(scope, send, 200, "ok")
            return
        if method == "GET" and scope.get("path") == "/readyz":
            # Readiness, exempt the same way: fixed answers, no details, and
            # nothing but a flag read (no session, store, Docker or lock).
            if self.ready():
                await respond(scope, send, 200, "ready")
            else:
                await respond(scope, send, 503, "not ready", {"Retry-After": READY_RETRY_AFTER})
            return

        hosts = _headers(scope, b"host")
        if len(hosts) != 1:
            await refuse(scope, send, 400, "Missing or repeated Host header")
            return
        host, _why = split_header_authority(hosts[0])
        if host is None:
            await refuse(scope, send, 400, "Malformed Host header")
            return
        if host not in self.hosts:
            if self.enforce:
                await refuse(scope, send, 400, "Unknown host")
                return
            self.report.event("host", str(host), "(not in CONTROLLERD_ALLOWED_HOSTS)")

        if method in SAFE_METHODS:
            await self.app(scope, receive, send)
            return

        origins = _headers(scope, b"origin")
        if len(origins) > 1:
            await refuse(scope, send, 403, "Cross-origin request refused")
            return
        if origins:
            try:
                origin = parse_origin(origins[0].decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                origin = None  # null, malformed or not http(s)
            if origin is None:
                await refuse(scope, send, 403, "Cross-origin request refused")
                return
            if not self._origin_allowed(scope, origin, host):
                if self.enforce or not same_authority(origin, host):
                    await refuse(scope, send, 403, "Cross-origin request refused")
                    return
                self.report.event("origin", str(origin), "(same host, not in CONTROLLERD_ALLOWED_ORIGINS)")

        lengths = _headers(scope, b"content-length")
        if len(lengths) > 1 or (lengths and not (lengths[0].isdigit() and lengths[0].isascii())):
            await refuse(scope, send, 400, "Bad Content-Length")
            return
        declared = int(lengths[0]) if lengths and len(lengths[0]) <= 15 else None
        if lengths and (declared is None or declared > self.gate.limit):
            await refuse(scope, send, 413, "Request body too large")
            return

        reader = _BodyReader(self.gate, receive, declared)
        started = False
        has_body = bool(_headers(scope, b"transfer-encoding")) or (declared or 0) > 0

        async def tracked_send(message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                if has_body and not reader.done:
                    # Answered without reading the whole body (an action that
                    # takes none, or a refusal): close the connection after
                    # the answer, so the rest of the body (a chunked stream of
                    # any size or pace) isn't read and dropped by the server
                    # without the limits above.
                    headers = MutableHeaders(scope=message)
                    headers["connection"] = "close"
            await send(message)

        try:
            await self.app(scope, reader.receive, tracked_send)
        except Exception:
            if reader.rejection is None or started:
                raise
        finally:
            reader.close()
        if reader.rejection is not None and not started:
            exc = reader.rejection
            await refuse(scope, send, exc.status, exc.text, exc.headers)
