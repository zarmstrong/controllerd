"""The web console (FastAPI)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, alerts, audit, auth, binding, engine, hashgate, images, notify, procs, readiness, \
    redact, refwatch, sessions, settings_page, signals, summary, totp
from .auth import MAX_USERNAME, LoginLimiter, Users
from .boundary import CSP, BodyGate, BrowserBoundary, ReportLog, SecurityHeaders, security_headers
from .config import ConfigError, Settings
from .jobs import FINISHED, JobContext, JobManager, JobResult
from .ops import Ops, refusal_message
from .procs import Cancelled, CancelToken
from .proxytrust import ProxyTrust
from .store import Busy, Store
from .urlpolicy import commit_href, safe_href

HERE = Path(__file__).resolve().parent

AUTH_RECHECK = 5.0  # seconds between session checks on an open log stream
FORM_FIELDS = 10  # fields a login/logout form may carry
SCHEDULER_JOIN = 2.0  # seconds stop() waits for the scheduler thread to return
# Seconds stop() waits for the ref watch thread (counted from the start of
# stop, like SCHEDULER_JOIN): a listing stopped by shutdown may still read a
# detached pipe holder's output for procs.DRAIN, then spend up to
# stop_pipe_holders' budget (2 * grace + 2 s: holders that hand the pipe on
# to new processes while being stopped) and its group's own grace, all with
# the watch's STOP_GRACE; plus slack (review rounds 2 and 3).
REF_WATCH_JOIN = procs.DRAIN + (2 * refwatch.STOP_GRACE + 2.0) + refwatch.STOP_GRACE + 2.0
# Seconds shutdown waits for the sign-in limits' final save (a stalled disk
# can't hold it longer; inside compose.yaml's stop_grace_period).
SAVE_WAIT = 3.0
# A shutdown flush's own bound (ReportLog.drain's 2 s) plus slack.
FLUSH_WAIT = 2.5
# Two-factor sign-in: how long the code page's pending marker (after the
# password) and a console enrolment's new secret (in the cookie) last.
PENDING_MAX_AGE = totp.PENDING_MAX_AGE
ENROL_MAX_AGE = 600
UNREADABLE = "unreadable"  # totp.json couldn't be read (a sign-in that needs it is refused)
TOO_LARGE = "too large"  # a code's acceptance couldn't be written: totp.json would be over totp.MAX_FILE
TOO_LARGE_TEXT = ("Too many users have two-factor sign-in: the two-factor settings (totp.json) would be larger than "
                  "the server reads, so nothing changed (the code wasn't used).")


class ConsoleLog(ReportLog):
    """The console's own warnings (sessions, sign-in limits) on stderr,
    bounded like the report-mode log: one line per event kind and key per
    10 minutes, through a writer thread that never blocks the caller. Lines
    are fixed texts and exception type names: never a session id, cookie,
    username or path."""

    def _event_line(self, kind: str, key: str, message: str) -> str:
        return f"controllerd: {kind}: {message}"

    def _summary_line(self, count: int, when: str) -> str:
        return f"controllerd: {count} more session or sign-in limit warning(s) not logged{when}"


def add_server_error_page(app: FastAPI, hsts: int) -> None:
    """The 500 page for an unhandled exception, with the security headers
    (HSTS included): Starlette's error middleware sends it from outside
    every added middleware, SecurityHeaders too."""

    async def server_error(_request, _exc):
        return PlainTextResponse("Internal Server Error", status_code=500, headers=security_headers(hsts))

    app.add_exception_handler(Exception, server_error)


async def shutdown_step(fn, wait: float) -> bool:
    """fn() on a thread of its own, awaited at most `wait` seconds (False if
    it is still running then, or no thread could be started; the daemon
    thread is left behind). Not asyncio.to_thread: the default executor's
    workers may all be held by request work (a sign-in waiting on a file
    lock), and a call queued behind them would wait, unbounded, before its
    own timeout even starts."""
    done = threading.Event()

    def run() -> None:
        try:
            procs.block_stop_signals()  # stops go to the main thread
            fn()
        except Exception:  # noqa: BLE001 - a shutdown step never fails the shutdown
            pass
        finally:
            done.set()

    try:
        threading.Thread(target=run, name="shutdown-step", daemon=True).start()
    except RuntimeError:
        return False
    deadline = time.monotonic() + wait
    while not done.is_set():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


class LimitSaver:
    """Saves the sign-in limits (auth.save_limits) from one daemon thread:
    every auth.SAVE_EVERY seconds when they changed or unlock requests
    wait in the file, and once more when stopped. Never on the event loop;
    a failed save is logged and retried at the next look."""

    def __init__(self, store: Store, limits: LoginLimiter, log: ConsoleLog, every: float = auth.SAVE_EVERY) -> None:
        self.store, self.limits, self.log, self.every = store, limits, log, every
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # False when the saved counts couldn't be read at the start
        # (LimitsRead): nothing is saved then, so they aren't overwritten;
        # the thread still applies unlock requests (controllerd unlock),
        # reading the file only.
        self.enabled = True

    def start(self) -> None:
        thread = threading.Thread(target=self._run, name="limits-saver", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # no thread to be had: the limits stay in memory only
            self.log.event("sign-in limits", "thread", "couldn't start the saver thread; counts won't be saved")
            return
        self._thread = thread

    def _run(self) -> None:
        procs.block_stop_signals()  # stops go to the main thread
        while not self._stop.wait(self.every):
            if self.enabled:
                self.save()
            else:
                self.apply_unlocks()
        if self.enabled:
            self.save()  # the final save, once stopped

    def apply_unlocks(self) -> None:
        """Without saving (enabled off): unlock requests waiting in the file
        are applied in memory, the file left as it is. Each is applied once
        (the limiter remembers those still waiting), so leaving them there
        is harmless; the next run that saves drops them."""
        try:
            doc = self.store.read(auth.LIMITS_FILE, None)
            self.limits.apply_unlocks(auth.saved_unlocks(doc))
        except Exception as exc:  # noqa: BLE001 - tried again next time
            self.log.event("sign-in limits", "unlock", f"couldn't read unlock requests ({type(exc).__name__})")

    def save(self) -> bool:
        try:
            return auth.save_limits(self.store, self.limits)
        except Exception as exc:  # noqa: BLE001 - kept in memory, tried again next time
            self.log.event("sign-in limits", "save", f"couldn't save the sign-in counts ({type(exc).__name__}); "
                                                     "they stay counted in memory")
            return False

    def stop(self, timeout: float = SAVE_WAIT) -> bool:
        """Stop the thread after its final save, waiting at most timeout
        seconds (blocks: call it off the event loop). False if it is still
        saving then (a stalled disk; the daemon thread is left behind)."""
        self._stop.set()
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()


LIMITS_LOAD_WAIT = 5.0  # seconds the start waits for login_limits.json
STREAM_SEND_WAIT = 10.0  # seconds one send of the job stream may wait for a client that doesn't read
STREAM_STEP_WAIT = 20.0  # seconds the job stream may wait for its next event (keep-alives come every 15)


class _SendStalled(Exception):
    pass


class BoundedStream(StreamingResponse):
    """The job stream's response, every step of it bounded: no wait for the
    next event and no send may run past `deadline` (the session's absolute
    lifetime, monotonic; None: none), and none may take longer than
    STREAM_STEP_WAIT (the next event: longer than the 15 s keep-alive) or
    STREAM_SEND_WAIT (a send: a client that stopped reading). The stream's
    own session checks run between those steps, so without these bounds a
    stalled disk or client would hold a revoked or lapsed session's stream
    open. A stream cut short ends without its closing chunk; the browser's
    EventSource reconnects by itself, resumes from its last event and is
    checked like any request."""

    deadline: Optional[float] = None

    def _left(self, cap: float) -> float:
        if self.deadline is None:
            return cap
        return max(0.0, min(cap, self.deadline - time.monotonic()))

    async def stream_response(self, send) -> None:
        async def bounded(message, lifetime: bool = True) -> None:
            wait = self._left(STREAM_SEND_WAIT) if lifetime else STREAM_SEND_WAIT
            if wait <= 0:
                raise _SendStalled()
            try:
                await asyncio.wait_for(send(message), wait)
            except asyncio.TimeoutError:
                raise _SendStalled() from None

        body = self.body_iterator
        try:
            # The headers always go out (bounded by the send wait only): a
            # response that ends before them would get the server's own 500,
            # sent outside the security headers. A lapsed lifetime then ends
            # the stream at once, before any event.
            await bounded({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers},
                          lifetime=False)
            while True:
                wait = self._left(STREAM_STEP_WAIT)
                if wait <= 0:
                    return  # the session's lifetime is over
                try:
                    chunk = await asyncio.wait_for(body.__anext__(), wait)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    return  # a stalled step (its await was cancelled), or the lifetime reached
                if not isinstance(chunk, (bytes, memoryview)):
                    chunk = chunk.encode(self.charset)
                await bounded({"type": "http.response.body", "body": chunk, "more_body": True})
            # The closing chunk carries nothing: a short wait of its own.
            try:
                await asyncio.wait_for(send({"type": "http.response.body", "body": b"", "more_body": False}), 1.0)
            except asyncio.TimeoutError:
                return
        except _SendStalled:
            return
        finally:
            close = getattr(body, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:  # noqa: BLE001 - already finished or cancelled
                    pass


class LimitsRead:
    """read_limits on a daemon thread, so a stalled read can't hold the
    console's start: start() it, wait() a bounded time, then apply_to() the
    console's limiter. A read that didn't finish in time (or couldn't get a
    thread) is abandoned: its result is never applied, and apply_to answers
    False, so this process doesn't save counts either (its saver would
    replace the saved ones with the few it counted since). The counts then
    hold in memory only until the next start; a slow disk can lose them,
    never mix old and new ones."""

    def __init__(self, store: Store, log: ConsoleLog) -> None:
        self.store, self.log = store, log
        self._done = threading.Event()
        self._doc = None
        self._abandoned = False

    def start(self) -> None:
        try:
            threading.Thread(target=self._run, name="limits-load", daemon=True).start()
        except RuntimeError:  # no thread to be had: not read at all
            self._abandon("no thread to read it")

    def _run(self) -> None:
        try:
            procs.block_stop_signals()  # stops go to the main thread (and survive serve's re-exec)
            self._doc = read_limits(self.store, self.log)
        except Exception:  # noqa: BLE001 - read_limits logs its own failures
            self._doc = None
        self._done.set()

    def _abandon(self, why: str) -> None:
        self._abandoned = True
        self.log.event("sign-in limits", "load", f"{auth.LIMITS_FILE} not read ({why}); starting with no counted "
                                                 "attempts, and this run won't save them")

    def wait(self, timeout: float, cancel=None) -> bool:
        if self._abandoned:
            return False
        deadline = time.monotonic() + timeout
        while not self._done.wait(0.1):
            if cancel is not None:
                cancel.check()
            if time.monotonic() >= deadline:
                self._abandon(f"no answer within {timeout:g} s")
                return False
        return True

    def apply_to(self, limiter: LoginLimiter) -> bool:
        """Load the counts read into limiter; False if the read was
        abandoned (the caller then keeps the saver off)."""
        if self._abandoned or not self._done.is_set():
            return False
        if self._doc is None:
            return True
        try:
            auth.load_limits(limiter, self._doc, time.time())
        except Exception as exc:  # noqa: BLE001 - never stops the console starting (saved_* skip bad parts)
            self.log.event("sign-in limits", "load", f"couldn't use {auth.LIMITS_FILE} ({type(exc).__name__}); "
                                                     "starting with no counted attempts")
        return True


def read_limits(store: Store, log: ConsoleLog):
    """login_limits.json as saved (create_app, before the server listens);
    None, with one log line, when it is missing, malformed or unreadable:
    the console then starts with empty counts."""
    try:
        doc = store.read(auth.LIMITS_FILE, None)
    except Exception as exc:  # noqa: BLE001 - never stops the console starting
        log.event("sign-in limits", "load", f"couldn't read {auth.LIMITS_FILE} ({type(exc).__name__}); "
                                            "starting with no counted attempts")
        return None
    if doc is None:
        # Missing, or not JSON (Store.read reads that as missing).
        log.event("sign-in limits", "load", f"no usable {auth.LIMITS_FILE}; starting with no counted attempts")
    elif not isinstance(doc, dict):
        log.event("sign-in limits", "load", f"{auth.LIMITS_FILE} is malformed; starting with no counted attempts")
        return None
    return doc

__all__ = ["CSP", "create_app"]


def tokens_match(given, expected) -> bool:
    """Constant-time comparison of a submitted token with the session's;
    False for an empty or non-string one (compare_digest refuses non-ASCII str)."""
    if not isinstance(given, str) or not isinstance(expected, str) or not given or not expected:
        return False
    return hmac.compare_digest(given.encode("utf-8", "surrogateescape"), expected.encode("utf-8", "surrogateescape"))


def parse_form(request: Request, body: bytes) -> Dict[str, str]:
    """An application/x-www-form-urlencoded body (already size-limited):
    each field at most once. HTTPException 415/400 otherwise. No body at
    all is an empty form, whatever its type."""
    if not body:
        return {}
    ctype = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        raise HTTPException(status_code=415, detail="Expected a form (application/x-www-form-urlencoded)")
    try:
        pairs = parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                          encoding="utf-8", errors="strict", max_num_fields=FORM_FIELDS)
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Malformed form") from None
    form: Dict[str, str] = {}
    for key, value in pairs:
        if key in form:
            raise HTTPException(status_code=400, detail="Malformed form")
        form[key] = value
    return form


def parse_json_object(body: bytes) -> dict:
    """A JSON object body (already size-limited); HTTPException 400 otherwise."""
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):  # RecursionError: nested too deeply
        raise HTTPException(status_code=400, detail="Malformed JSON body") from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    return value


def _finalize(value):
    """The templates' finalize (stage 4a): a string a page shows, through
    redact.clean. Markup (macros, already escaped) is left as it is: its
    own values went through here when it was rendered."""
    if isinstance(value, str) and not isinstance(value, Markup):
        return redact.clean(value)
    return value


def reltime(ts: Optional[float]) -> str:
    """How long ago ts was. Never raises: the readers bound saved times
    (0..sessions.MAX_TIME), and anything else shows as "" here."""
    if not ts:
        return "never"
    try:
        delta = max(0, int(time.time() - ts))
    except (TypeError, ValueError, OverflowError):
        return ""
    if delta < 60:
        return "just now"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if delta >= size:
            return f"{delta // size}{unit} ago"
    return "just now"


def clocktime(ts: Optional[float]) -> str:
    """ts as a local date and time. Never raises (as reltime)."""
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def duration(seconds: int) -> str:
    """A setting's length of time in words: '12 hours', '7 days', '90 minutes'."""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''}"
    if seconds >= 60:
        return f"{seconds // 60} minutes"
    return f"{seconds} seconds"


def _job_id(ctx) -> str:
    """The job's id (a job function called outside JobManager, as tests do:
    a one-off id of its own)."""
    job_id = getattr(getattr(ctx, "job", None), "id", None)
    return job_id if isinstance(job_id, str) and job_id else f"direct-{secrets.token_hex(4)}"


def _log_line(line: str) -> None:
    """A line for the console's own log (stderr); never raises. Cleaned
    (redact.clean, stage 4a): it may carry an error's text."""
    try:
        print(redact.clean(line), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


class Console:
    """Everything the routes share."""

    def __init__(self, settings: Settings, ops_factory=None, proxy_trust: Optional[ProxyTrust] = None,
                 store: Optional[Store] = None, log: Optional[ConsoleLog] = None) -> None:
        self.settings = settings
        # Who a login comes from (CONTROLLERD_TRUSTED_PROXIES): the raw peer,
        # or the X-Real-IP of a trusted proxy.
        self.proxy = proxy_trust or ProxyTrust(settings)
        # store: the checked data directory's (serve: readiness.open_storage,
        # before the server listens); default: a Store of settings.data_dir.
        self.store = store if store is not None else Store(settings.data_dir)
        self.users = Users(self.store)
        self.jobs = JobManager(self.store)
        # Sign-in limits (auth.py): 5 attempts per client key, 10 per
        # username, per 15 minutes, both reserved at once before the hash.
        self.limits = LoginLimiter(ipv6_prefix=settings.login_ipv6_prefix)
        self.ip_limiter = self.limits.clients
        self.user_limiter = self.limits.users
        # Warnings about sessions and the limits' file (bounded, non-blocking).
        self.log = log if log is not None else ConsoleLog()
        # Saved every few seconds by its own thread (started in the lifespan).
        self.saver = LimitSaver(self.store, self.limits, self.log)
        # Server-side session records (sessions.json) and the throttle of
        # their last-activity writes.
        self.sessions = sessions.Sessions(self.store, settings.session_max_age, settings.session_idle(),
                                          lock_wait=sessions.LOCK_WAIT, fingerprint=self.users.fingerprint)
        # Password checks: 2 hash threads, 8 FIFO waiters, 5 s (hashgate.py).
        # Two-factor code checks (totp.json) run on the same bounded gate.
        self.hash_gate = hashgate.HashGate()
        # The audit log (audit.log): a writer thread behind a bounded queue.
        self.audit = audit.AuditLog(self.store, self.log)
        # Sign-in alerts (Discord): a sender thread behind a bounded queue;
        # sends nothing unless CONTROLLERD_SIGNIN_ALERTS is on (by default
        # with a webhook). One lockout alert per limit key per window.
        self.alerts = alerts.AlertSender(settings.discord_webhook_url if settings.signin_alerts_on() else "", self.log)
        self.lockouts = alerts.OncePerKey(self.limits.window)
        # Pending two-factor sign-ins already completed are recorded in
        # totp.json, in the update that accepts their code (totp.verify):
        # a copied cookie can't complete one twice, across restarts too.
        self.ops_factory = ops_factory or (lambda ctx: Ops(settings, self.store, ctx.log, cancel=ctx.cancel))
        # Stage 3c: what the last job's run found of the Compose target
        # against its binding (binding.Verdict.to_dict(); None: no job ran
        # yet), for the banner and the action endpoints. Replaced whole by
        # the job thread.
        self.target: Optional[dict] = None
        self._stop = threading.Event()
        self._wake_w: Optional[int] = None
        # Stage 1a: what starts checks by itself (the scheduled check and
        # change signals, signals.py), run on the scheduler thread
        # (Console.scheduler). Woken by every job's end.
        self.signals = signals.Scheduler(
            settings.check_interval, settings.signal_debounce, submit=self._submit_scheduled,
            lock_free=self._run_lock_free, seen=self._signals_seen, log=_log_line, name=engine.repo_name)
        self.jobs.on_finish = self.signals.job_finished
        self.scheduler_thread: Optional[threading.Thread] = None  # (create_app starts it)
        # Stage 1b: the ref watch (refwatch.py): every
        # CONTROLLERD_REF_WATCH_INTERVAL seconds, git ls-remote of each saved
        # row's tracked branch; a branch that moved becomes a change signal.
        # On its own thread (create_app starts it with the scheduler; none
        # with an interval of 0). It never takes the run lock.
        self.ref_watch = refwatch.RefWatch(
            settings.ref_watch_interval, settings.remote, settings.fetch_timeout, rows=self._ref_watch_rows,
            signal=self.signal, allowed=self._ref_watch_allowed, log=_log_line, name=engine.repo_name)
        self.ref_watch_thread: Optional[threading.Thread] = None

    # -- shutdown --------------------------------------------------------------
    def install_shutdown_watcher(self) -> None:
        """Lets a signal handler start shutdown safely: the handler only writes
        to a pipe, and this thread does the work that takes locks (the handler
        may interrupt the main thread while it holds them)."""
        r, w = os.pipe()
        os.set_blocking(w, False)
        self._wake_w = w

        def watch() -> None:
            try:
                os.read(r, 1)
            except OSError:
                return
            self.begin_shutdown()

        threading.Thread(target=watch, name="shutdown-watcher", daemon=True).start()

    def request_shutdown(self) -> None:
        """Async-signal-safe."""
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass

    # -- sessions (blocking: call off the event loop) ----------------------------
    def verify(self, user, sid, cookie_fp) -> Optional[tuple]:
        """(record key, record) when a cookie's user, session id and password
        fingerprint are a live session: the user's password is still the one
        signed in with, and the session's record exists for this user and
        fingerprint, inside its absolute lifetime and idle timeout. None
        otherwise (a lapsed record is deleted). A sessions.json that can't
        be read signs out (logged), never fails the request."""
        if not isinstance(user, str) or not user or not isinstance(sid, str) or not sid:
            return None
        if not isinstance(cookie_fp, str) or not cookie_fp:
            return None
        fp = self.users.fingerprint(user)
        if fp is None or not sessions.same(fp, cookie_fp):
            return None
        try:
            state, key, rec = self.sessions.validate(sid, user, cookie_fp)
        except Exception as exc:  # noqa: BLE001 - a bad file signs out, never a 500
            self.log.event("sessions", "read", f"couldn't read {sessions.FILE} ({type(exc).__name__}); "
                                               "treating the session as signed out")
            return None
        if state == sessions.EXPIRED:
            try:
                deleted = self.sessions.delete_expired(key)
            except Exception as exc:  # noqa: BLE001 - signed out anyway
                self.log.event("sessions", "prune", f"couldn't delete a lapsed session ({type(exc).__name__})")
                return None
            if deleted:
                return None
            # Not lapsed after all under the lock (another request's activity
            # landed after this one read the record), or gone: checked again.
            try:
                state, key, rec = self.sessions.validate(sid, user, cookie_fp)
            except Exception:  # noqa: BLE001 - logged above for this file; signed out
                return None
        if state != sessions.OK:
            return None
        return key, rec

    def active(self, key: str, rec: dict) -> bool:
        """A page load or an action: the session's last activity, written
        each time (only page loads and actions count, a few a minute at
        most; never moved backwards). False if the record is gone by the
        time the write runs (signed out meanwhile): the request is then
        signed out too. A failed write keeps the session signed in (logged);
        it lapses only by its own times."""
        now = int(time.time())
        if int(rec["seen"]) >= now:
            return True  # already this second
        try:
            return self.sessions.touch(key, now)
        except Exception as exc:  # noqa: BLE001 - activity is best effort
            self.log.event("sessions", "seen", f"couldn't record session activity ({type(exc).__name__}); "
                                               "still signed in")
            return True

    def session_rows(self, user: str, current: Optional[str]) -> Optional[list]:
        """user's live sessions for the Settings page; None if unreadable."""
        try:
            found = self.sessions.for_user(user, self.users.fingerprint(user))
        except Exception as exc:  # noqa: BLE001 - the page still renders
            self.log.event("sessions", "read", f"couldn't read {sessions.FILE} ({type(exc).__name__})")
            return None
        return [{"key": key, "created": rec["created"], "seen": rec["seen"], "ip": rec["ip"], "ua": rec["ua"],
                 "current": key == current} for key, rec in found]

    # -- jobs ----------------------------------------------------------------
    def _refresh_after(self, ctx: JobContext, ops: Ops, paths) -> None:
        """_refresh after an action, also when it was cancelled or failed: the
        dashboard must not keep showing a state the action invalidated (say,
        "Up to date" for a build cancelled half-way). A cancelled job gets
        a short refresh of its own, unless the console is shutting down.

        Each refresh compares the target with its binding fresh before it
        reads anything (Ops.refresh_gate; not matched: nothing read or
        saved), and the verdict it computed is the one the banner shows
        (_note_target, after each attempt: the last one computed wins, never
        the job's cached one; review round 6)."""
        self._refresh_with(ctx, ops, lambda o: self._refresh(o, paths))  # None: every repo

    def _refresh_with(self, ctx: JobContext, ops: Ops, refresh: Callable[[Ops], None]) -> None:
        """_refresh_after's and _refresh_images_after's way: refresh(ops),
        or, cancelled or failed, refresh(a new Ops) bounded by 30 s, the
        verdict of each noted (see _refresh_after)."""
        try:
            if not ctx.cancel.cancelled:
                try:
                    refresh(ops)
                finally:
                    self._note_target(ops)
                return
        except Exception as exc:  # noqa: BLE001 - try again below, uncancelled
            if not ctx.cancel.cancelled:
                ctx.log(f"Refreshing the status failed: {type(exc).__name__}")
        if self._stop.is_set():
            return

        class _Fresh:
            def __init__(self, ctx):
                self.job, self.log, self.cancel = ctx.job, ctx.log, CancelToken()

        fresh = _Fresh(ctx)
        timer = threading.Timer(30, fresh.cancel.cancel)  # a bounded refresh
        timer.daemon = True
        timer.start()
        again = None
        try:
            again = self.ops_factory(fresh)
            refresh(again)
        except Exception as exc:  # noqa: BLE001 - the action's own outcome stands
            ctx.log(f"Refreshing the status failed: {type(exc).__name__}")
        finally:
            timer.cancel()
            if again is not None:
                self._note_target(again)

    def _refresh(self, ops: Ops, paths) -> None:
        """Re-inspect repos after an action so the dashboard shows the result
        (the target compared fresh first: Ops.refresh_snapshot)."""
        ops.refresh_snapshot(paths)

    def _note_target(self, ops) -> None:
        """What ops' target gate found (stage 3c; a recheck's verdict once it
        replaced the gate's), for the banner and the action endpoints. A run
        whose gate didn't run (refused before it) changes nothing."""
        verdict = getattr(ops, "binding_verdict", None)
        if verdict is not None:
            self.target = verdict.to_dict()

    def target_refusal(self) -> str:
        """While the last job's verdict isn't matched (stage 3c), the
        refusal an action gives (binding.Verdict.refusal, as the job's
        TargetRefusal words it), for the action endpoints: answered at once,
        before a job is queued (the dashboard shows the last saved check,
        under the banner). '' when matched, or before any job ran (each
        job's own gate still decides). The next job's verdict replaces it
        (_note_target), so an adoption made with the CLI shows once a check
        ran."""
        target = self.target
        if not target or target.get("state") == binding.MATCHED:
            return ""
        verdict = binding.Verdict(str(target.get("state") or ""), str(target.get("reason") or ""),
                                  list(target.get("differences") or []))
        return (refusal_message(verdict.refusal())
                + ". Adopted since? Run a check, and the console acts again once it finds the target matched.")

    def job_check(self, ctx: JobContext) -> str:
        """A full check (the "Check for updates" button's, the scheduled
        one). Stage 1a: it covers every repo a change signal left pending,
        and a signal that arrives meanwhile for a repo it hasn't fetched
        yet (signals.Scheduler.begin_full)."""
        run = self.signals.begin_full(_job_id(ctx))
        return self._run_full(ctx, run)

    def job_scheduled_check(self, ctx: JobContext) -> str:
        """A full check the scheduler submitted (job_check), unless a full
        check began after the scheduler decided on it and covered it
        (signals.Scheduler.begin_scheduled_full; review round 3)."""
        run = self.signals.begin_scheduled_full(_job_id(ctx))
        if run is None:
            ctx.log("A full check already ran since this one was due: nothing to do.")
            return "covered by an earlier check"
        return self._run_full(ctx, run)

    def _run_full(self, ctx: JobContext, run: signals.Run) -> str:
        try:
            return self._check_all(ctx, run)
        except BaseException:
            self._log_dropped(ctx, run)
            raise
        finally:
            self.signals.end(run)

    def _log_dropped(self, ctx: JobContext, run: signals.Run) -> None:
        """A check that took signalled repos over ended without checking
        them (refused, cancelled, failed): they are left to the next full
        check, not retried."""
        if run.targets:
            names = ", ".join(engine.repo_name(p) for p in sorted(run.targets))
            ctx.log(f"Change signals dropped (the next full check covers them): {names}")

    def _check_all(self, ctx: JobContext, run: signals.Run, ops: Optional[Ops] = None) -> str:
        if run.targets:
            ctx.log(f"Also covers the change signal(s) for {len(run.targets)} repo(s).")
        ops = ops or self.ops_factory(ctx)
        try:
            # Not matched (stage 3c): CheckBlocked before any repo is read;
            # the job ends refused with its reason (no summary or notice).
            snap = ops.check(fetch=True, on_fetch=lambda path: self.signals.fetch_started(run, path))
        finally:
            self._note_target(ops)
        self._auto_summarize(ctx, snap)
        notify.notify(self.settings, self.store, snap, ctx.log, cancel=ctx.cancel)
        summary = f"{sum(1 for r in snap['repos'] if r['state'] != engine.OK)} repo(s) need attention"
        new_images = sum(1 for r in snap.get("images") or [] if r["state"] in (images.UPDATE, images.RESTART))
        if new_images:
            summary += f", {new_images} new image(s)"
        return summary

    def job_check_repos(self, ctx: JobContext) -> str:
        """A targeted check (stage 1a, kind "check-repos", started by the
        signal scheduler only): the repos change signals left pending, as
        Ops.check_repos checks them, then the AI summaries and the notice
        for their rows only. Never builds, pulls, merges or switches."""
        run = self.signals.begin_repos(_job_id(ctx))
        try:
            return self._check_repos(ctx, run)
        except BaseException:
            self._log_dropped(ctx, run)
            raise
        finally:
            self.signals.end(run)

    def _check_repos(self, ctx: JobContext, run: signals.Run) -> str:
        if not run.targets:
            ctx.log("Nothing left to check (a full check covered the signals).")
            return "nothing new"
        ctx.log("Change signal(s) for " + ", ".join(engine.repo_name(p) for p in sorted(run.targets)))
        ops = self.ops_factory(ctx)
        try:
            # Not matched: CheckBlocked first, as a full check.
            result = ops.check_repos(dict(run.targets), on_fetch=lambda path: self.signals.fetch_started(run, path),
                                     on_plan=lambda paths: self.signals.planned(run, paths))
        finally:
            self._note_target(ops)
        if result is None:
            ctx.log("No check has been saved yet: checking everything instead.")
            self.signals.begin_full(run.job_id)
            return self._check_all(ctx, run, ops)
        rows = result["rows"]
        if not rows:
            return "nothing new"
        self._auto_summarize(ctx, {"repos": rows})
        notify.notify_rows(self.settings, self.store, rows, result["started_at"], ctx.log, cancel=ctx.cancel)
        attention = sum(1 for r in rows if r["state"] != engine.OK)
        return f"{len(rows)} repo(s) checked, {attention} need attention"

    def _auto_summarize(self, ctx: JobContext, snap: dict) -> None:
        """AI summaries at check time (CONTROLLERD_AI_AUTO_SUMMARIZE=1),
        before the notice that shows them. Never fails the check."""
        try:
            summary.auto_summarize(self.settings, self.store, snap, ctx.log, cancel=ctx.cancel)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - the check's own outcome stands
            ctx.log(f"AI summaries skipped: {type(exc).__name__}")

    def job_summarize(self, target: str):
        def fn(ctx: JobContext):
            snap = self.store.snapshot() or {}
            now = summary.current(self.settings)  # summarize() checks again right before sending
            found = summary.find(now, snap, target)
            if found is None:
                return JobResult(False, "nothing to summarize for it in the last check")
            row, which, text = found
            ctx.log(f"Asking {now.ai_model} for a summary of {row.get('name') or row['path']} "
                    f"({len(text)} characters of changelog) ...")
            try:
                entry = summary.summarize(self.settings, self.store, row, which, text, cancel=ctx.cancel)
            except summary.SummaryError as exc:
                ctx.log(f"Failed: {exc}")
                return JobResult(False, str(exc))
            for line in summary.lines(entry["summary"]):
                ctx.log("  " + line)
            return "summarized"

        return fn

    def job_update_all(self, ctx: JobContext) -> JobResult:
        ops = self.ops_factory(ctx)
        refresh = True
        try:
            results = ops.update_all()
        except BaseException:
            # Whatever ended it (a refusal, a Docker error, cancellation):
            # no step attempted, nothing changed or resolved, no refresh.
            refresh = ops.attempted()
            raise
        finally:
            self._note_target(ops)
            # Also after a failure part-way: earlier repos may be updated.
            # Never after the target gate refused (stage 3c): nothing ran.
            if refresh and not getattr(ops, "binding_refused", False):
                self._refresh_after(ctx, ops, None)
        if not results:
            return JobResult(True, "nothing to update")
        built = sum(1 for _, r in results if r == "built")
        pulled = sum(1 for _, r in results if r == "pulled; nothing to rebuild")
        summary = f"{built} of {len(results)} repo(s) built"
        if pulled:
            summary += f", {pulled} pulled with nothing to rebuild"
        handoff = [r for _, r in results if r in ("console rebuild started", "failed: console rebuild not started")]
        if handoff:
            # Not counted as built: the helper builds once this job is over.
            started = handoff[0] == "console rebuild started"
            summary += "; console rebuild " + ("started in the background (see its log)" if started else "not started")
        stopped = getattr(ops, "stopped", "")
        if stopped:
            # A recheck refusal stopped the run (review round 5): where, and
            # what was rebuilt before it.
            summary += ". " + stopped
        ok = all(r in ("built", "pulled; nothing to rebuild", "console rebuild started") for _, r in results)
        return JobResult(ok, summary)

    def job_repo(self, action: str, path: str):
        def fn(ctx: JobContext):
            ops = self.ops_factory(ctx)
            try:
                # The target gate first (find_for_action), then discovery:
                # its verdict is noted however the lookup ends (review round 8).
                repo = ops.find_for_action(path)  # refused or not found: nothing changed, no refresh
            finally:
                self._note_target(ops)
            refresh = True
            try:
                ok = {"build": ops.build, "update": ops.update, "switch": ops.switch}[action](repo)
            except BaseException:
                refresh = ops.attempted()  # as job_update_all
                raise
            finally:
                self._note_target(ops)
                if refresh and not getattr(ops, "binding_refused", False):  # (as job_update_all)
                    self._refresh_after(ctx, ops, {repo.path})
            return ok if not ok else None

        return fn

    def job_image(self, ref: str):
        def fn(ctx: JobContext):
            ops = self.ops_factory(ctx)
            refresh = True
            try:
                # The whole stack against the selection first, as the CLI's
                # pull (pull_images checks its services again): a selection
                # naming a project with no containers refuses here, unchanged,
                # instead of finding no service that runs ref.
                ops.verify_stack()
                ok = ops.pull_images(ref)
            except BaseException:
                refresh = ops.attempted()  # as job_update_all
                raise
            finally:
                self._note_target(ops)
                if refresh and not getattr(ops, "binding_refused", False):  # (as job_update_all)
                    self._refresh_images_after(ctx, ops)
            return ok if not ok else None

        return fn

    def _refresh_images_after(self, ctx: JobContext, ops: Ops) -> None:
        """Like _refresh_after, for the image rows (no registry requests; the
        target compared fresh first: Ops.refresh_images)."""
        self._refresh_with(ctx, ops, lambda o: o.refresh_images())

    # -- scheduler -------------------------------------------------------------
    def scheduler(self) -> None:
        """The scheduler thread (stage 1a, signals.Scheduler.run): the
        scheduled check (none with CONTROLLERD_CHECK_INTERVAL=0) and the
        targeted checks change signals ask for. Work that meets a running
        job or a CLI run holding the run lock waits instead of being
        dropped. Returns once shutdown begins."""
        if self._stop.is_set():
            return
        self.signals.run()

    def signal(self, paths, sha: Optional[str] = None, source: str = signals.DEFAULT_SOURCE) -> None:
        """A change upstream of a managed repo (stage 1a; the ref watch and
        webhook listener of later stages call it from their threads):
        thread-safe, returns at once. paths: the repo's absolute checkout
        path as discovery reports it (or several); sha: the tracked
        branch's new head, when known. See signals.Scheduler.signal."""
        self.signals.signal(paths, sha, source)

    def _submit_scheduled(self, kind: str, title: str, user: str, repo: str):
        fn = self.job_scheduled_check if kind == "check" else self.job_check_repos
        return self.jobs.submit(kind, title, user, fn, repo=repo)

    def _run_lock_free(self) -> bool:
        """Whether the run lock is free now (taken and let go at once; a CLI
        run holding it makes a job fail "Not started"). Under the job
        manager's gate, so a console job taking the run lock at this moment
        waits for the probe instead of failing (review round 3)."""
        try:
            with self.jobs.run_lock_gate, self.store.run_lock(timeout=0):
                return True
        except Busy:
            return False
        except Exception as exc:  # noqa: BLE001 - a storage refusal: tried again after the retry delay
            _log_line(f"controllerd: the run lock couldn't be probed: {type(exc).__name__}")
            return False

    def _signals_seen(self, targets: Dict[str, Optional[str]]):
        """The signal skip rule against the last saved check (one read):
        the paths whose signalled SHA it has as remote head; None: no check
        saved yet."""
        snap = self.store.snapshot()
        if not snap:
            return None
        rows = {r.get("path"): r for r in snap.get("repos") or [] if isinstance(r, dict)}
        return {p for p, sha in targets.items() if engine.signal_seen(rows.get(p), sha)}

    def _ref_watch_rows(self):
        """The ref watch's repos: the last saved check's rows (None: no
        check saved yet)."""
        snap = self.store.snapshot()
        return (snap.get("repos") or []) if snap else None

    def _ref_watch_allowed(self) -> bool:
        """Whether the ref watch may run a round: not while shutting down,
        nor while the last job's target verdict isn't matched (stage 3c:
        its targeted checks would be refused, and a blocked target runs no
        git command). Before any job ran, as target_refusal: each job's own
        gate decides (a refused one records the verdict, pausing the watch)."""
        target = self.target
        return not self._stop.is_set() and (not target or target.get("state") == binding.MATCHED)

    def begin_shutdown(self) -> None:
        """Stop scheduling, end log streams, refuse sign-ins waiting for a
        hash worker and cancel the running job, without waiting."""
        self._stop.set()
        # Job admission closes first (cancelling what runs): a scheduler
        # submit already past its own stop check is then refused, never
        # started after shutdown began (review round 2).
        self.jobs.cancel_current("Console is shutting down: cancelling.", close=True)
        self.signals.stop()  # pending signals are discarded; nothing more is submitted
        self.ref_watch.stop()  # its running listing is stopped; no more rounds
        self.hash_gate.close()

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()
        # The scheduler and ref watch threads' joins are counted from here:
        # they run alongside the job's wind-down below, so they add nothing
        # to the shutdown budget unless that took less than their bounds.
        join_by = time.monotonic() + SCHEDULER_JOIN
        watch_by = time.monotonic() + REF_WATCH_JOIN
        # (as begin_shutdown: admission closed before the scheduler stops;
        # jobs.shutdown below waits for the cancelled job)
        self.jobs.cancel_current("Console is shutting down: cancelling.", close=True)
        self.signals.stop()
        self.ref_watch.stop()
        # Waiting sign-ins are answered; a running hash finishes on its own
        # daemon thread (scrypt can't be interrupted) and nothing waits for it.
        self.hash_gate.close()
        # The proxy lookup's docker process is stopped while the job winds
        # down; close() then waits out what is left of that (at most
        # proxytrust.CLOSE_WAIT after jobs.SHUTDOWN_WAIT, both inside
        # compose.yaml's stop_grace_period with uvicorn's graceful timeout).
        self.proxy.cancel()
        try:
            self.jobs.shutdown()
        finally:
            self.proxy.close()
            for thread, by in ((self.scheduler_thread, join_by), (self.ref_watch_thread, watch_by)):
                if thread is not None and thread is not threading.current_thread():
                    # It returns as soon as it sees the stop (the scheduler
                    # holds no lock across I/O but a run-lock probe or a
                    # submit; the ref watch's listing was stopped above and
                    # winds down within REF_WATCH_JOIN).
                    thread.join(max(0.0, by - time.monotonic()))


# The GitHub release release-please creates for each version (tag vX.Y.Z).
RELEASE_URL = "https://github.com/zarmstrong/controllerd/releases/tag/v{version}"


def asset_version() -> str:
    """A short hash of the console's stylesheet and scripts."""
    digest = hashlib.sha256()
    for name in ("app.css", "app.js", "settings.js"):
        digest.update((HERE / "static" / name).read_bytes())
    return digest.hexdigest()[:12]


def create_cold_app(settings: Settings, checker: readiness.Checker,
                    report_log: Optional[ReportLog] = None) -> FastAPI:
    """serve's cold mode (readiness.py): the data directory couldn't be
    used at startup, so nothing is built and nothing written there (no
    Store, session key, users, jobs or scheduler). GET /healthz answers 200
    and GET /readyz 503 (the boundary), every other request 503 with
    Retry-After (readiness.ColdGate) before any session decoding. checker
    is the check thread already running (serve's); the lifespan's shutdown
    stops it (its docker inspect cancelled, joined at most
    readiness.JOIN_WAIT). Once a check passes, serve restarts itself
    (cli.cmd_serve)."""
    report = report_log or ReportLog()
    gate = BodyGate()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        checker.stop()
        # Off the event loop: the join and the flushes wait (bounded).
        await shutdown_step(checker.join, readiness.JOIN_WAIT + 0.5)
        await shutdown_step(report.flush, FLUSH_WAIT)
        flush = getattr(checker.log, "flush", None)
        if flush is not None:
            await shutdown_step(flush, FLUSH_WAIT)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.checker = checker
    app.state.body_gate = gate
    app.state.report_log = report
    app.add_middleware(readiness.ColdGate)
    app.add_middleware(BrowserBoundary, settings=settings, gate=gate, report=report, ready=lambda: False)
    app.add_middleware(SecurityHeaders, hsts=settings.hsts())
    add_server_error_page(app, settings.hsts())
    return app


def create_app(settings: Optional[Settings] = None, ops_factory=None, start_scheduler: bool = True,
               report_log: Optional[ReportLog] = None, proxy_trust: Optional[ProxyTrust] = None,
               opened: Optional[readiness.Opened] = None, cancel: Optional[CancelToken] = None) -> FastAPI:
    """The console, built now (serve: before the server listens, so no
    request or shutdown can interleave with it), ready from its first
    request. opened: the data directory serve already checked and wrote
    (readiness.open_storage: its Store and session key); default: checked
    and opened here, synchronously (raises storage.StorageError, Busy or,
    once cancel is cancelled, procs.Cancelled, with the console unbuilt).
    A console that can't use its data directory is serve's cold mode
    instead (create_cold_app)."""
    settings = settings or Settings.from_env()
    problems = settings.serve_problems()
    if problems:
        raise ConfigError("; ".join(problems))
    if opened is None:
        token = cancel or CancelToken()
        opened = readiness.open_storage(settings, readiness.check_storage(settings, token), token)
    settings.apply_saved()  # the Settings page's values (from_env applied them already)
    if cancel is not None:
        cancel.check()  # a stop during that read: no read of the limits either
    # The sign-in limits as last saved (read only; applied below, in memory),
    # read on a helper thread and waited for at most LIMITS_LOAD_WAIT: a
    # stalled read must not hold the start (nor a stop) of a console whose
    # counts are optional. An abandoned read turns this run's saver off.
    log = ConsoleLog()
    loading = LimitsRead(opened.store, log)
    loading.start()
    loading.wait(LIMITS_LOAD_WAIT, cancel)  # raises Cancelled on a stop meanwhile
    if cancel is not None:
        cancel.check()  # a stop during those reads: no console (its JobManager writes jobs.json)
    console = Console(settings, ops_factory, proxy_trust, store=opened.store, log=log)
    if not loading.apply_to(console.limits):
        console.saver.enabled = False  # the saved counts weren't read: never overwrite them
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    # Stage 4a: every value a page shows goes through redact.clean (no URL
    # credentials or secret values), the saved snapshot's and jobs' text an
    # older version stored verbatim included. Set before any template is
    # compiled (jinja applies finalize at compile time).
    templates.env.finalize = _finalize
    templates.env.filters["reltime"] = reltime
    templates.env.filters["clocktime"] = clocktime
    # Links built from data (registry labels, GitHub answers, git remotes):
    # only absolute http(s) URLs become <a href>; anything else is shown inert.
    templates.env.filters["safe_href"] = safe_href
    templates.env.globals["commit_href"] = commit_href
    templates.env.globals["version"] = __version__
    templates.env.globals["release_url"] = RELEASE_URL.format(version=__version__)
    # Cache-busts the stylesheet and script by their content, not the package
    # version (which doesn't change between deploys): a browser holding the
    # old app.css would render the new markup unstyled.
    templates.env.globals["asset_version"] = asset_version()
    templates.env.globals["labels"] = engine.STATE_LABELS

    report = report_log or ReportLog()
    gate = BodyGate()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        console.proxy.open()
        console.hash_gate.open()
        console.saver.start()
        if start_scheduler:
            # Also with CONTROLLERD_CHECK_INTERVAL=0 (no scheduled check):
            # change signals still start targeted checks (stage 1a).
            console.scheduler_thread = threading.Thread(target=console.scheduler, name="scheduler", daemon=True)
            console.scheduler_thread.start()
            # Stage 1b: the ref watch, when on (CONTROLLERD_REF_WATCH_INTERVAL).
            console.ref_watch_thread = refwatch.thread_for(console.ref_watch)
            if console.ref_watch_thread is not None:
                console.ref_watch_thread.start()
        yield
        console.stop()
        # The limits' final save and the audit log's and alerts' queues, at
        # once, off the event loop and each bounded (SAVE_WAIT, audit's and
        # alerts' FLUSH_WAIT, all equal): a stalled disk or Discord leaves
        # their daemon threads behind, not the shutdown, and together they
        # take no longer than the save alone.
        await asyncio.gather(
            shutdown_step(console.saver.stop, SAVE_WAIT + 0.5),
            shutdown_step(console.audit.flush, audit.FLUSH_WAIT + 0.5),
            shutdown_step(console.alerts.flush, alerts.FLUSH_WAIT + 0.5),
        )
        # Off the event loop: the flushes wait (bounded) for a slow stderr.
        await shutdown_step(report.flush, FLUSH_WAIT)
        await shutdown_step(console.proxy.log.flush, FLUSH_WAIT)
        await shutdown_step(console.log.flush, FLUSH_WAIT)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.console = console
    app.state.body_gate = gate  # the body limits (tests shorten the timeout)
    app.state.report_log = report
    app.add_middleware(
        SessionMiddleware,
        secret_key=opened.secret,
        session_cookie="controllerd_session",
        max_age=settings.session_max_age,
        same_site="strict",
        https_only=settings.cookie_secure,
    )
    # Added last = outermost: Host/Origin/body checks run before the session
    # is decoded, and every response (refusals too) gets the security headers.
    app.add_middleware(BrowserBoundary, settings=settings, gate=gate, report=report)
    app.add_middleware(SecurityHeaders, hsts=settings.hsts())
    add_server_error_page(app, settings.hsts())
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    # -- auth helpers ----------------------------------------------------------
    def is_activity(request: Request) -> bool:
        """What counts as using the console (refreshes a session's last
        activity): page loads and actions. Background polls (/partials/,
        job status and logs), the log stream and static files don't, so a
        forgotten open tab still times out."""
        path, method = request.url.path, request.method
        return (method == "GET" and path in ("/", "/settings")) or (method == "POST" and path.startswith("/api/"))

    def current_user(request: Request) -> Optional[str]:
        """The signed-in user, or None (and the session cleared). Blocking
        (users.json, sessions.json): call it off the event loop. Called
        again where an action starts, after its body was read, so a session
        revoked, lapsed or signed out by a password change meanwhile stops
        the action."""
        user = request.session.get("u")
        if not user:
            return None
        found = console.verify(user, request.session.get("sid"), request.session.get("fp"))
        if found is None:
            # No sid (a cookie from before server-side sessions), no record
            # (signed out, revoked), lapsed, or another password now.
            request.session.clear()
            return None
        key, rec = found
        request.state.session_key, request.state.session_record = key, rec
        if is_activity(request) and not console.active(key, rec):
            request.session.clear()  # signed out while this request was checked
            return None
        if not isinstance(request.session.get("t"), int):
            request.session["t"] = int(time.time())  # older session: re-signed with this response
        return user

    def require_user(request: Request) -> str:
        user = current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Sign in again")
        return user

    def require_csrf(request: Request) -> None:
        if not tokens_match(request.headers.get("x-csrf-token", ""), request.session.get("csrf", "")):
            raise HTTPException(status_code=403, detail="Invalid CSRF token; reload the page")

    async def require_action(request: Request) -> str:
        """The signed-in user and the action's CSRF header, checked before a
        body is read (users.json is read off the event loop)."""
        user = await asyncio.to_thread(require_user, request)
        require_csrf(request)
        return user

    async def json_body(request: Request) -> dict:
        # The boundary bounds the body (size, time, concurrent readers).
        return parse_json_object(await request.body())

    def login_page(request: Request, error: str = "", status: int = 200, username: str = "",
                   configured: Optional[bool] = None):
        request.session["login_csrf"] = secrets.token_urlsafe(24)
        request.session["t"] = int(time.time())  # the cookie is re-signed now
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": error, "csrf": request.session["login_csrf"], "configured": console.users.configured() if configured is None else configured,
             "username": username},
            status_code=status,
        )

    # -- pages -------------------------------------------------------------------
    @app.get("/healthz")
    def healthz():
        return PlainTextResponse("ok")

    @app.get("/readyz")
    def readyz():
        # The boundary answers every GET /readyz (Host-exempt, like
        # /healthz; "ready" in a console built at startup); this route makes
        # the path's other methods answer as /healthz's do (405).
        return PlainTextResponse("ready")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        # Browsers ask for it at the root whatever the page links.
        return FileResponse(HERE / "static" / "favicon.ico", media_type="image/x-icon")

    @app.get("/login")
    def login_form(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        return login_page(request)

    @app.post("/login")
    async def login(request: Request):
        # Who the client is, before any rate counter, body read or hash: the
        # raw peer, or a trusted proxy's X-Real-IP (proxytrust.py). A proxy
        # selector that can't be verified now refuses every peer (503), and
        # a trusted proxy's missing or malformed X-Real-IP refuses (400).
        who = await console.proxy.decide(request.scope)
        if who.status:
            return PlainTextResponse(who.text, status_code=who.status, headers=who.headers)
        # IPv4: the address; IPv6: its /64 (CONTROLLERD_LOGIN_IPV6_PREFIX).
        client = console.limits.client(who.client)
        # A blocked client gets its answer before its body is read (blocked()
        # records nothing; the attempt itself is reserved further down).
        blocked = console.limits.blocked(client)
        if blocked:
            note_lockout(client, None)
            return await too_many(request, blocked)
        form = parse_form(request, await request.body())
        username, password = form.get("username", ""), form.get("password", "")
        shown = username[:MAX_USERNAME]
        if not tokens_match(form.get("csrf", ""), request.session.pop("login_csrf", "")):
            return await refusal_page(request, "Your session expired. Try again.", 400, shown)
        # One reservation for the client and the username, before the hash:
        # if either is over its limit nothing is counted, and concurrent
        # sign-ins can't all slip under the limits.
        user_key = console.limits.user(username)
        wait, held = console.limits.reserve(client, user_key)
        if wait or held is None:
            note_lockout(client, user_key)
            return await too_many(request, wait, shown)
        # users.json, scrypt and (for the right password) totp.json on a hash
        # worker (at most 2 at once, 8 waiting, one pending sign-in per
        # client key). A refusal hashed nothing: the attempt is given back
        # (refund) and the answer is 429.
        try:
            fingerprint, configured, second, entry_ident = await console.hash_gate.run(
                client.key, check_password, username, password, refund=lambda: console.limits.refund(held))
        except hashgate.Refused:
            response = await refusal_page(request, "The server is busy. Try again in a few seconds.", 429, shown)
            response.headers["Retry-After"] = str(hashgate.RETRY_AFTER)
            return response
        if not fingerprint:
            console.audit.record("signin_failed", shown, who.client, "wrong username or password")
            note_lockout(client, user_key)
            return await asyncio.to_thread(login_page, request, "Wrong username or password.", 401, shown,
                                           configured)
        if second in (UNREADABLE, totp.MALFORMED):
            # Fail closed: a totp.json (or an entry) that can't be read is
            # never "no two-factor sign-in". The password was right: counted
            # as the success it was, so the user isn't locked out meanwhile.
            console.limits.succeeded(held)
            console.audit.record("signin_failed", shown, who.client, problem_detail(second))
            return await asyncio.to_thread(login_page, request, two_factor_problem(second, username), 503, shown,
                                           True)
        if second == totp.NONE:
            # The right password: the limits clear its keys, as always (also
            # when two-factor sign-in is required and it is refused below:
            # the owner shouldn't lock themselves out finding that out).
            console.limits.succeeded(held)
            if settings.require_totp:
                # No enrolment is offered after a password alone: a stolen
                # password must not be able to enrol the thief's device.
                console.audit.record("signin_failed", shown, who.client, "two-factor sign-in required, not set up")
                return await asyncio.to_thread(
                    login_page, request, "Two-factor sign-in is required. Set it up on the host with "
                    f"`controllerd totp enable --username {shown}`.", 403, shown, True)
            # Decided on "no two-factor sign-in" (ident ""): signed_in()
            # re-reads totp.json once the record is written.
            return await signed_in(request, username, fingerprint, who.client, "password only", decided="")
        # Two-factor sign-in: no session yet. The right password gives back
        # only its own attempt (refund); it doesn't clear the keys as a
        # sign-in does: earlier failures, and failed codes, stay counted
        # until a code is accepted, so a stolen password can't reset the
        # limits between code guesses. A pending marker goes in the signed
        # cookie, nested so that it is never read as a session (here, or by
        # an older image), then the code page. "e": the entry the password
        # step decided on (totp.ident); a code of any other entry (the key
        # replaced meanwhile) doesn't complete it.
        console.limits.refund(held)
        request.session.clear()
        now = int(time.time())
        request.session.update({
            "pending": {"u": username, "fp": fingerprint, "id": secrets.token_urlsafe(18), "at": now,
                        "csrf": secrets.token_urlsafe(24), "e": entry_ident},
            "t": now,
        })
        return RedirectResponse("/login/code", status_code=303)

    def problem_detail(state: str) -> str:
        if state == TOO_LARGE:
            return "two-factor data full"
        return "two-factor data unreadable" if state == UNREADABLE else "two-factor entry damaged"

    def two_factor_problem(state: str, username: str) -> str:
        if state == TOO_LARGE:
            return ("The password was right, but the server's two-factor settings (totp.json) are full (too many "
                    "users with two-factor sign-in), so the code wasn't checked and you aren't signed in. Check "
                    "`controllerd totp status` on the host.")
        if state == UNREADABLE:
            return ("The password was right, but the server can't read its two-factor settings (totp.json), so "
                    "you aren't signed in. Check `controllerd totp status` on the host.")
        return ("The password was right, but this user's two-factor entry on the server is damaged, so you aren't "
                "signed in. Fix it on the host: `controllerd totp enable --replace --username "
                f"{username[:MAX_USERNAME]}`.")

    def note_lockout(client: auth.Identity, user: Optional[auth.Identity]) -> None:
        """A client or username key at its limit now: one audit entry and
        one alert per key per window (console.lockouts), never one per
        refused attempt. No I/O here: both go through their queues."""
        for kind, ident, limiter in (("client", client, console.limits.clients),
                                     ("username", user, console.limits.users)):
            if ident is None or not limiter.blocked(ident.key, ident.label):
                continue
            if not console.lockouts.first((kind, ident.key)):
                continue
            shown = ident.key.partition(":")[2]
            console.audit.record("signin_locked", shown if kind == "username" else None,
                                 shown if kind == "client" else None, f"{kind} limit reached")
            console.alerts.send(alerts.lockout_text(kind, shown, limiter.limit, limiter.window))

    def live_pending(request: Request) -> Optional[dict]:
        """The cookie's pending two-factor sign-in, if it is well formed and
        less than PENDING_MAX_AGE old (the cookie only: no file read). A
        dead one is dropped. Whether it completed already is decided in the
        code's own locked update of totp.json (totp.verify's pending), not
        here: that record survives restarts and is shared by processes."""
        pending = request.session.get("pending")
        if pending is None:
            return None
        ok = isinstance(pending, dict) and all(isinstance(pending.get(k), str) and pending.get(k)
                                               for k in ("u", "fp", "id", "csrf", "e"))
        at = pending.get("at") if isinstance(pending, dict) else None
        if ok and isinstance(at, int) and not isinstance(at, bool) and totp.pending_live(at, time.time()):
            return pending
        request.session.pop("pending", None)
        return None

    def code_page(request: Request, error: str = "", status: int = 200):
        """The code form of a pending sign-in (reads no data file)."""
        pending = request.session.get("pending") or {}
        return templates.TemplateResponse(
            request, "login_code.html",
            {"error": error, "csrf": pending.get("csrf", ""), "username": str(pending.get("u", ""))[:MAX_USERNAME],
             "minutes": PENDING_MAX_AGE // 60},
            status_code=status)

    @app.get("/login/code")
    def login_code_form(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        if live_pending(request) is None:
            return RedirectResponse("/login", status_code=303)
        return code_page(request)

    @app.post("/login/code")
    async def login_code(request: Request):
        # As /login: who the client is, then a blocked client is answered
        # before its body is read. Nothing here reads a data file before
        # the code check, which runs on a hash worker.
        who = await console.proxy.decide(request.scope)
        if who.status:
            return PlainTextResponse(who.text, status_code=who.status, headers=who.headers)
        client = console.limits.client(who.client)
        blocked = console.limits.blocked(client)
        if blocked:
            note_lockout(client, None)
            return await too_many(request, blocked)
        pending = live_pending(request)
        if pending is None:
            return await refusal_page(request, "Your sign-in timed out or was used already. Sign in again.", 400, "")
        form = parse_form(request, await request.body())
        username = pending["u"]
        shown = username[:MAX_USERNAME]
        if not tokens_match(form.get("csrf", ""), pending["csrf"]):
            return await asyncio.to_thread(code_page, request, "Your session expired. Try again.", 400)
        code = form.get("code", "")
        if not code.strip() or len(code) > totp.MAX_CODE:
            return await asyncio.to_thread(code_page, request, "Enter the code from your authenticator app, or a "
                                           "recovery code.", 400)
        user_key = console.limits.user(username)
        wait, held = console.limits.reserve(client, user_key)
        if wait or held is None:
            note_lockout(client, user_key)
            return await too_many(request, wait, shown)
        try:
            state, found = await console.hash_gate.run(client.key, check_code, username, pending["fp"], code,
                                                       (pending["id"], pending["at"]), pending["e"], shown,
                                                       who.client, refund=lambda: console.limits.refund(held))
        except hashgate.Refused:
            response = await refusal_page(request, "The server is busy. Try again in a few seconds.", 429, shown)
            response.headers["Retry-After"] = str(hashgate.RETRY_AFTER)
            return response
        if state in ("stale", totp.NONE) or (found is not None and found.pending == "changed"):
            # The password changed (or the user went), or two-factor sign-in
            # was turned off or its key replaced, since the password was
            # checked: no code was checked, and the password step must be
            # done again.
            console.limits.refund(held)
            request.session.pop("pending", None)
            return await refusal_page(request, "Your sign-in changed meanwhile. Sign in again.", 400, shown)
        if state in (UNREADABLE, totp.MALFORMED, TOO_LARGE):
            console.limits.refund(held)  # no code was checked (or accepted: nothing was written)
            console.audit.record("signin_failed", shown, who.client, problem_detail(state))
            return await asyncio.to_thread(code_page, request, two_factor_problem(state, username), 503)
        if found.pending:
            # Refused before the code was looked at (nothing consumed):
            # this marker completed a sign-in already (a copy of the cookie,
            # here or before a restart), it timed out meanwhile, or too many
            # of the user's sign-ins completed in its lifetime.
            console.limits.refund(held)
            if found.pending == "full":
                response = await refusal_page(request, "Too many sign-ins for this user in the last few minutes. "
                                              "Try again in a few minutes.", 429, shown)
                response.headers["Retry-After"] = str(PENDING_MAX_AGE)
                return response
            request.session.pop("pending", None)
            if found.pending == "used":
                console.audit.record("signin_failed", shown, who.client, "sign-in completed already (copied cookie)")
                return await refusal_page(request, "This sign-in was completed already. Sign in again.", 400, shown)
            return await refusal_page(request, "Your sign-in timed out. Sign in again.", 400, shown)
        if not found.ok:
            # A wrong code keeps its attempt counted, as a wrong password
            # does (password steps and codes share the limits).
            console.audit.record("code_failed", shown, who.client, None)
            note_lockout(client, user_key)
            return await asyncio.to_thread(code_page, request, "That code isn't right. Enter the current code from "
                                           "your app, or a recovery code.", 401)
        # (A recovery code's use was audited and alerted by check_code
        # itself, right after it was spent.)
        console.limits.succeeded(held)
        how = "password and authenticator code" if found.kind == "totp" else "password and recovery code"
        # Decided on the entry whose code was accepted (found.ident):
        # signed_in() re-reads totp.json once the record is written.
        response = await signed_in(request, username, pending["fp"], who.client, how, decided=found.ident)
        if found.kind == "recovery" and response.status_code == 303:
            request.session["flash"] = (
                f"You signed in with a recovery code. {found.left} recovery code{'s' if found.left != 1 else ''} "
                "left: make new ones in Settings when you're running low.")
        return response

    async def too_many(request: Request, wait: float, username: str = ""):
        """429 for a client or username over its limit, with Retry-After."""
        response = await refusal_page(request, f"Too many attempts. Try again in {int(wait // 60) + 1} min.", 429,
                                      username)
        response.headers["Retry-After"] = str(max(1, math.ceil(wait)))
        return response

    async def refusal_page(request: Request, error: str, status: int, username: str):
        """The login page for a sign-in refused before its password check
        (expired token 400, limit or busy 429), rendered without reading
        users.json. The sign-in route reads users.json only on a hash worker
        (check_password), so a stalled data directory holds at most the 2
        hash workers and never piles up readers elsewhere. The page leaves
        out the first-user bootstrap hint. (Rendering itself reads only the
        templates shipped with the code, off the event loop as elsewhere.)"""
        return await asyncio.to_thread(login_page, request, error, status, username, True)

    def check_password(username: str, password: str):
        """On a hash worker: (fingerprint or None, whether users exist, the
        user's two-factor state or None, the entry's totp.ident() or "").
        The failure page needs the second; reading it and totp.json here
        keeps every data file read of the sign-in route inside the hash
        gate."""
        fingerprint = console.users.authenticate(username, password)
        if not fingerprint:
            return None, console.users.configured(), None, ""
        return (fingerprint, True) + totp_state(username)

    def totp_state(username: str) -> Tuple[str, str]:
        """(totp.NONE, totp.ON, totp.MALFORMED or UNREADABLE (logged), the
        entry's totp.ident() or ""): a totp.json that can't be read is never
        "no two-factor sign-in"."""
        try:
            found, entry = totp.state(console.store, username)
        except Exception as exc:  # noqa: BLE001 - fail closed
            console.log.event("totp", "read", f"couldn't read {totp.FILE} ({type(exc).__name__}); refusing the "
                                              "sign-ins that need it")
            return UNREADABLE, ""
        return found, totp.ident(entry)

    def check_code(username: str, fingerprint: str, code: str, pending: Tuple[str, int], entry_ident: str,
                   shown: str = "", client_addr: Optional[str] = None):
        """On a hash worker: the pending sign-in's code. ("stale", None) if
        the password changed (or the user is gone) since it was checked;
        else (the user's two-factor state, TOO_LARGE or UNREADABLE, its
        totp.Check or None). The check, the code's consumption and the
        pending sign-in's completion (pending: its id and issue time; a
        marker that completed already is refused, and so is one decided on
        another entry than entry_ident) are one locked update of
        totp.json. A recovery code spent here is audited and alerted here,
        at once: the request may be cancelled (shutdown) while this thread
        runs on."""
        current = console.users.fingerprint(username)
        if current is None or not sessions.same(current, fingerprint):
            return "stale", None
        try:
            found = totp.verify(console.store, username, code, pending=pending, entry_ident=entry_ident)
        except totp.TooLarge as exc:  # nothing written, the code not accepted
            console.log.event("totp", "write", f"couldn't write {totp.FILE} ({exc}); refusing the sign-ins that "
                                               "need it")
            return TOO_LARGE, None
        except Exception as exc:  # noqa: BLE001 - fail closed
            console.log.event("totp", "read", f"couldn't use {totp.FILE} ({type(exc).__name__}); refusing the "
                                              "sign-ins that need it")
            return UNREADABLE, None
        if found.ok and found.kind == "recovery":
            # Spent whatever happens next.
            console.audit.record("recovery_used", shown or username, client_addr,
                                 alerts.recovery_detail("signin", found.left))
            console.alerts.send(alerts.recovery_text(username, client_addr, found.left, "signin"))
        return found.state, found

    def two_factor_as_decided(username: str, decided: str) -> bool:
        """On a worker thread, after the session's record is written:
        whether the user's two-factor state is still the one the sign-in was
        decided on (decided: "" for none, else the accepted entry's
        totp.ident()). A damaged entry or an unreadable totp.json is never
        "as decided" (fail closed)."""
        try:
            found, entry = totp.state(console.store, username)
        except Exception as exc:  # noqa: BLE001 - fail closed
            console.log.event("totp", "read", f"couldn't read {totp.FILE} ({type(exc).__name__}); refusing the "
                                              "sign-ins that need it")
            return False
        return found != totp.MALFORMED and totp.ident(entry) == decided

    async def signed_in(request: Request, username: str, fingerprint: str, client: str, how: str = "password only",
                        decided: str = ""):
        """The session's record first (sessions.json, off the event loop),
        then totp.json read again, then the cookie. A record that can't be
        written fails the sign-in (503) with no signed-in cookie. decided:
        the two-factor state the sign-in was decided on ("" for none, else
        the accepted entry's totp.ident()); if the re-read finds another,
        the record is deleted again and the sign-in refused (409, no
        signed-in cookie). The limiter already counted the password check
        (and code) as the success it was (its keys cleared). Audited and
        alerted (both queued) once signed in."""
        request.session.clear()
        ua = request.headers.get("user-agent", "")
        try:
            sid = await asyncio.to_thread(console.sessions.create, username, fingerprint, client, ua)
        except sessions.Superseded:
            # The password changed while this sign-in was checked against the old one.
            console.audit.record("signin_failed", username[:MAX_USERNAME], client, "password changed meanwhile")
            return await asyncio.to_thread(
                login_page, request, "The password changed while you were signing in. Sign in again.", 409,
                username[:MAX_USERNAME], True)
        except Exception as exc:  # noqa: BLE001 - storage: never a half sign-in
            console.log.event("sessions", "create", f"couldn't record a sign-in ({type(exc).__name__}); refused it")
            console.audit.record("signin_failed", username[:MAX_USERNAME], client, "session couldn't be recorded")
            return await asyncio.to_thread(
                login_page, request, "The password was right, but the server couldn't record the session, so you "
                "aren't signed in. Try again in a moment.", 503, username[:MAX_USERNAME], True)
        # Re-check after acting. Turning two-factor sign-in on, replacing
        # its key or turning it off writes totp.json FIRST and deletes the
        # user's sessions SECOND (cli.cmd_totp_*, totp_work below; totp.py's
        # docstring). This sign-in decided on what it read earlier, then
        # wrote its record; reading totp.json now, after the write, either
        # sees such a change (and withdraws the record here), or the change
        # wrote totp.json after this read, so its session delete runs after
        # this record exists and removes it.
        if not await asyncio.to_thread(two_factor_as_decided, username, decided):
            try:
                await asyncio.to_thread(console.sessions.delete_id, sid)
            except Exception as exc:  # noqa: BLE001 - the id never reaches the browser
                console.log.event("sessions", "delete", "couldn't delete a withdrawn sign-in's session "
                                                        f"({type(exc).__name__}); its id was never handed out")
            console.audit.record("signin_failed", username[:MAX_USERNAME], client,
                                 "two-factor sign-in changed meanwhile")
            return await refusal_page(request, "Two-factor sign-in for this user changed while you were signing "
                                      "in, so you aren't signed in. Sign in again.", 409, username[:MAX_USERNAME])
        # The keys the previous image reads (u, fp; csrf, t) stay as they
        # were; sid names the record (only its hash is stored).
        request.session.update({
            "u": username,
            "fp": fingerprint,
            "csrf": secrets.token_urlsafe(32),
            # When the cookie was (re)signed (the previous image's stream
            # deadline). The session's lifetime runs from its record's
            # "created" now, whatever the cookie says.
            "t": int(time.time()),
            "sid": sid,
        })
        console.audit.record("signin", username, client, how)
        console.alerts.send(alerts.signin_text(username, client, ua, how))
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        expected = request.session.get("csrf", "")
        if not expected:  # not signed in: nothing to read
            return PlainTextResponse("Invalid CSRF token; reload the page", status_code=403)
        form = parse_form(request, await request.body())
        if not tokens_match(form.get("csrf", ""), expected):
            return PlainTextResponse("Invalid CSRF token; reload the page", status_code=403)
        # The record first (a copied cookie stops working), then the cookie.
        sid = request.session.get("sid")
        user = request.session.get("u")
        ended = True
        if isinstance(sid, str) and sid:
            try:
                await asyncio.to_thread(console.sessions.delete_id, sid)
            except Exception as exc:  # noqa: BLE001 - signed out here anyway
                ended = False
                console.log.event("sessions", "delete", f"couldn't delete a session on sign-out ({type(exc).__name__})")
            if isinstance(user, str):
                console.audit.record("signout", user, None, None if ended else "the record couldn't be deleted")
        request.session.clear()
        if not ended:
            return await asyncio.to_thread(
                login_page, request, "You're signed out in this browser, but the server couldn't end the session. "
                "It ends by itself when it expires.", 503, "", True)
        return RedirectResponse("/login", status_code=303)

    def page_context(request: Request, user: str) -> dict:
        # Stage 3c: while the target isn't adopted (or doesn't match), the
        # last saved check (if any) under the banner (target).
        target = console.target
        snap = console.store.snapshot()
        repos = snap["repos"] if snap else []
        image_rows = (snap or {}).get("images") or []
        image_updates = [r for r in image_rows if r["state"] in (images.UPDATE, images.RESTART)]
        counts = {
            # Ready means actionable: blocked ones are counted under attention.
            "updates": sum(1 for r in repos if r.get("auto")),
            "images": sum(1 for r in image_updates if not r.get("blockers")),
            "off_main": sum(1 for r in repos if r["state"] == engine.OFF_DEFAULT_UPDATES),
            "attention": sum(1 for r in repos if r["state"] in (engine.DIVERGED, engine.ERROR) or (r["blockers"] and r["state"] != engine.OK))
            + sum(1 for r in image_rows if r["state"] == images.ERROR or (r.get("blockers") and r in image_updates)),
            "ok": sum(1 for r in repos if r["state"] in (engine.OK, engine.OFF_DEFAULT))
            + sum(1 for r in image_rows if r["state"] in (images.OK, images.NEWER_TAG)),
            # Not compared at all (local or private images): not "up to date".
            "unchecked": sum(1 for r in image_rows if r["state"] in (images.LOCAL, images.NOT_PUBLIC)),
            "newer_tags": sum(1 for r in image_rows if r.get("newer_tags")),
        }
        tabs = {
            "all": len(repos) + len(image_rows),
            "source": len(repos),
            "images": len(image_rows),
            # Before the first image check (right after a deploy that added
            # it), the tab says "not checked yet" rather than 0.
            # A failed or disabled image check saves an error and no rows
            # (or the last check's): that isn't "0 images" either.
            "images_checked": bool(snap) and snap.get("images") is not None and bool(image_rows or not snap.get("images_error")),
            "images_error": (snap or {}).get("images_error") or "",
            # Rows with something to act on, per tab (the badge on each tab).
            "source_todo": sum(1 for r in repos if r["state"] not in (engine.OK, engine.OFF_DEFAULT)),
            "images_todo": sum(1 for r in image_rows if r["state"] in (images.UPDATE, images.RESTART, images.ERROR)),
        }
        current = console.jobs.current()
        return {
            "user": user,
            "snap": snap,
            "repos": repos,
            "images": image_rows,
            "counts": counts,
            "tabs": tabs,
            "auto_count": sum(1 for r in repos if r["auto"]),
            "jobs": console.jobs.list(),
            "current": current,
            "csrf": request.session.get("csrf", ""),
            "self_service": settings.self_service,
            "check_interval": settings.check_interval,
            "target": target,
            # As saved now: the file may have changed (repaired, removed) since
            # the console last applied it.
            "ai": summary.view(summary.current(settings), console.store, snap),
        }

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        context = page_context(request, user)
        flash = request.session.pop("flash", None)  # once (after a sign-in with a recovery code)
        context["flash"] = flash if isinstance(flash, str) else ""
        return templates.TemplateResponse(request, "dashboard.html", context)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_view(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request, "settings.html", {
            "user": user, "csrf": request.session.get("csrf", ""), "page": "settings",
            "s": settings_page.view(settings, console.store),
            "sessions": console.session_rows(user, getattr(request.state, "session_key", None)),
            "session_idle": duration(settings.session_idle()), "session_max_age": duration(settings.session_max_age),
            "totp": totp_view(request, user), "activity": activity_rows()})

    def session_client(request: Request) -> Optional[str]:
        """The client address the signed-in session signed in from (its
        record's, as the sign-in limits counted it); for audit entries."""
        rec = getattr(request.state, "session_record", None) or {}
        return rec.get("ip") or None

    def live_enrolment(request: Request, user: str) -> Optional[dict]:
        """The console enrolment in progress in this cookie (the new secret,
        never stored in totp.json until a code confirms it), for this user,
        less than ENROL_MAX_AGE old; a dead one is dropped."""
        new = request.session.get("totp_new")
        if new is None:
            return None
        if isinstance(new, dict) and new.get("u") == user and totp.secret_key(new.get("secret")) is not None:
            at = new.get("at")
            if isinstance(at, int) and not isinstance(at, bool) and 0 <= int(time.time()) - at < ENROL_MAX_AGE:
                return new
        request.session.pop("totp_new", None)
        return None

    def totp_view(request: Request, user: str) -> dict:
        """The Settings page's two-factor section (totp.json read here, off
        the event loop: this page's route runs in a thread)."""
        try:
            state, entry = totp.state(console.store, user)
        except Exception:  # noqa: BLE001 - the page still renders and says so
            state, entry = UNREADABLE, None
        view = {"state": state, "left": len(entry["recovery"]) if entry else 0,
                "since": entry["enabled_at"] if entry else None, "required": settings.require_totp, "new": None,
                "minutes": ENROL_MAX_AGE // 60}
        new = live_enrolment(request, user)
        if new is not None and state == totp.NONE:
            view["new"] = {"secret": totp.grouped(new["secret"]), "uri": totp.otpauth_uri(user, new["secret"])}
        return view

    def activity_rows() -> Optional[list]:
        """The audit log's newest entries for the Settings page; None if it can't be read."""
        try:
            return audit.read(console.store, 50)
        except Exception as exc:  # noqa: BLE001 - the page still renders
            console.log.event("audit", "read", f"couldn't read {audit.FILE} ({type(exc).__name__})")
            return None

    # -- two-factor sign-in (Settings) -------------------------------------------
    def limited_json(wait: float) -> JSONResponse:
        return JSONResponse({"error": f"Too many attempts. Try again in {int(wait // 60) + 1} min."}, status_code=429,
                            headers={"Retry-After": str(max(1, math.ceil(wait)))})

    @app.post("/api/totp/setup")
    async def api_totp_setup(request: Request):
        """Start (or cancel) an enrolment: a new secret in the signed cookie
        only, for ENROL_MAX_AGE; nothing is written to totp.json here."""
        user = await require_action(request)
        body = await json_body(request)

        def act():
            if require_user(request) != user:
                raise HTTPException(status_code=401, detail="Sign in again")
            require_csrf(request)
            action = body.get("action")
            if action == "cancel":
                request.session.pop("totp_new", None)
                return JSONResponse({"ok": True})
            if action != "start":
                return JSONResponse({"error": "Unknown action"}, status_code=400)
            try:
                state, _entry = totp.state(console.store, user)
            except Exception as exc:  # noqa: BLE001 - never a 500
                return JSONResponse({"error": f"The two-factor settings can't be read ({type(exc).__name__})"},
                                    status_code=503)
            if state != totp.NONE:
                return JSONResponse({"error": "Two-factor sign-in is already set up for you (or its entry is "
                                              "damaged: fix it on the host with `controllerd totp`)."},
                                    status_code=409)
            request.session["totp_new"] = {"u": user, "secret": totp.new_secret(), "at": int(time.time())}
            return JSONResponse({"ok": True})

        return await asyncio.to_thread(act)

    @app.post("/api/totp/confirm")
    async def api_totp_confirm(request: Request):
        return await totp_change(request, "confirm")

    @app.post("/api/totp/disable")
    async def api_totp_disable(request: Request):
        return await totp_change(request, "disable")

    @app.post("/api/totp/recovery-codes")
    async def api_totp_recovery(request: Request):
        return await totp_change(request, "recovery")

    async def totp_change(request: Request, kind: str):
        """Confirm an enrolment, turn two-factor sign-in off, or make new
        recovery codes: each needs the current password and a current code
        (confirm: from the new secret; the others: an authenticator or a
        recovery code, which is used up). Counted against the sign-in limits
        like a sign-in (a blocked client is refused before its body is
        read); the password and code are checked on a hash worker, where
        the session (and its password fingerprint) is checked again after
        the body arrived."""
        who = await console.proxy.decide(request.scope)
        if who.status:
            return PlainTextResponse(who.text, status_code=who.status, headers=who.headers)
        client = console.limits.client(who.client)
        blocked = console.limits.blocked(client)
        if blocked:
            note_lockout(client, None)
            return limited_json(blocked)
        user = await require_action(request)
        body = await json_body(request)
        password, code = body.get("password"), body.get("code")
        if not isinstance(password, str) or not isinstance(code, str) or not password or not code.strip() \
                or len(password) > auth.MAX_PASSWORD or len(code) > totp.MAX_CODE:
            return JSONResponse({"error": "Enter your password and a code."}, status_code=400)
        if kind == "disable" and settings.require_totp:
            return JSONResponse({"error": "Two-factor sign-in is required on this console "
                                          "(CONTROLLERD_REQUIRE_TOTP), so it can't be turned off here. Replace it "
                                          "on the host with `controllerd totp enable --replace`."}, status_code=409)
        secret, enrol_at = None, None
        if kind == "confirm":
            new = live_enrolment(request, user)  # the cookie only
            if new is None:
                return JSONResponse({"error": f"The setup timed out ({ENROL_MAX_AGE // 60} min). Start it again."},
                                    status_code=400)
            secret, enrol_at = new["secret"], new["at"]
        user_key = console.limits.user(user)
        wait, held = console.limits.reserve(client, user_key)
        if wait or held is None:
            note_lockout(client, user_key)
            return limited_json(wait)
        try:
            outcome, data = await console.hash_gate.run(client.key, totp_work, request, kind, user, password, code,
                                                        secret, enrol_at, who.client,
                                                        refund=lambda: console.limits.refund(held))
        except hashgate.Refused:
            return JSONResponse({"error": "The server is busy. Try again in a few seconds."}, status_code=429,
                                headers={"Retry-After": str(hashgate.RETRY_AFTER)})
        if outcome in ("signed out", "csrf"):
            console.limits.refund(held)  # nothing was checked
            if outcome == "csrf":
                return JSONResponse({"error": "Invalid CSRF token; reload the page"}, status_code=403)
            return JSONResponse({"error": "Sign in again"}, status_code=401)
        if outcome == "wrong":
            console.audit.record("code_failed", user, who.client, f"{kind}: wrong password or code")
            note_lockout(client, user_key)
            return JSONResponse({"error": "Wrong password or code."}, status_code=403)
        console.limits.succeeded(held)  # the password (and code, where checked) were right
        # (The change's audit entries and alerts were queued by totp_work
        # itself, so a request cancelled meanwhile can't skip them.)
        if outcome == "expired":
            return JSONResponse({"error": f"The setup timed out ({ENROL_MAX_AGE // 60} min). Start it again."},
                                status_code=400)
        if outcome != "ok":
            return JSONResponse({"error": data["error"]}, status_code=409 if outcome == "state" else 503)
        others = data.get("signed_out")
        if kind == "confirm":
            request.session.pop("totp_new", None)
            return JSONResponse({"ok": True, "recovery": data["codes"], "signed_out": others})
        if kind == "disable":
            return JSONResponse({"ok": True, "signed_out": others})
        return JSONResponse({"ok": True, "recovery": data["codes"]})

    def totp_work(request: Request, kind: str, user: str, password: str, code: str, secret: Optional[str],
                  enrol_at: Optional[int] = None, client_addr: Optional[str] = None):
        """On a hash worker: (outcome, data). Outcomes: "signed out" / "csrf"
        (the session changed while the body arrived; nothing checked),
        "wrong" (password or code), "expired" (the enrolment lapsed while
        this waited), "state" / "unreadable" (data: the message), "ok"
        (data: what to answer). A change's audit entries and alerts are
        queued here, right after it is made: the request may be cancelled
        (shutdown) while this thread runs on."""
        if current_user(request) != user:
            return "signed out", None
        if not tokens_match(request.headers.get("x-csrf-token", ""), request.session.get("csrf", "")):
            return "csrf", None
        fingerprint = console.users.authenticate(user, password)
        if not fingerprint or not sessions.same(fingerprint, str(request.session.get("fp", ""))):
            return "wrong", None
        # The hash took a while: the session (its record and the password's
        # current fingerprint) is checked again right before changing anything.
        if current_user(request) != user:
            return "signed out", None
        data: dict = {}
        if kind == "confirm":
            if not isinstance(enrol_at, int) or not 0 <= int(time.time()) - enrol_at < ENROL_MAX_AGE:
                return "expired", None
            step = totp.matching_step(secret or "", code, time.time(), -1)
            if step is None:
                return "wrong", None
            # replace=False: whether the user still has no entry (a damaged
            # one counts as one) is checked in the same locked update that
            # stores the new key; one set up meanwhile is never replaced.
            try:
                data["codes"], _replaced = totp.enable(console.store, user, secret or "", step, replace=False)
            except totp.Exists:
                return "state", {"error": "Two-factor sign-in was set up meanwhile (elsewhere): reload the page."}
            except totp.TooLarge:
                return "unreadable", {"error": TOO_LARGE_TEXT}
            except Exception as exc:  # noqa: BLE001 - nothing stored
                return "unreadable", {"error": f"Couldn't save the two-factor settings ({type(exc).__name__}); "
                                               "nothing changed."}
        else:
            # The code's check, its use and the change are ONE locked update
            # of totp.json, against the entry as it is under the lock: a key
            # the CLI replaced after this request was sent is never removed
            # (or given new recovery codes) by a code of the old one.
            change = totp.disable_with_code if kind == "disable" else totp.new_recovery_with_code
            try:
                found = change(console.store, user, code)
            except totp.TooLarge:
                return "unreadable", {"error": TOO_LARGE_TEXT}
            except Exception as exc:  # noqa: BLE001 - nothing changed
                return "unreadable", {"error": f"The two-factor settings can't be read ({type(exc).__name__})."}
            if found.state == totp.NONE:
                return "state", {"error": "Two-factor sign-in isn't set up for you."}
            if found.state == totp.MALFORMED:
                return "state", {"error": "Your two-factor entry is damaged: fix it on the host with "
                                          "`controllerd totp enable --replace`."}
            if not found.ok:
                return "wrong", None
            if found.kind == "recovery":
                # What the recovery code was used for, never "to sign in" here.
                use = "disable" if kind == "disable" else "recovery"
                console.audit.record("recovery_used", user, client_addr, alerts.recovery_detail(use, found.left))
                console.alerts.send(alerts.recovery_text(user, client_addr, found.left, use))
            if kind == "recovery":
                data["codes"] = found.codes
        if kind in ("confirm", "disable"):
            # The sign-in assurance changed: the user's other sessions end;
            # this one (which just gave the password and a code) stays.
            # totp.json was written above, FIRST; the sessions go SECOND, so
            # a sign-in recording its session meanwhile is either deleted
            # here or sees the change when it re-reads totp.json
            # (signed_in()).
            try:
                data["signed_out"] = console.sessions.delete_user_except(
                    user, getattr(request.state, "session_key", None))
            except Exception as exc:  # noqa: BLE001 - said in the answer
                console.log.event("sessions", "delete", f"couldn't end other sessions ({type(exc).__name__})")
                data["signed_out"] = None
        if kind == "confirm":
            console.audit.record("totp_enabled", user, client_addr, "console")
            console.alerts.send(alerts.totp_text(user, "turned on", alerts.console_where(client_addr)))
        elif kind == "disable":
            console.audit.record("totp_disabled", user, client_addr, "console")
            console.alerts.send(alerts.totp_text(user, "turned off", alerts.console_where(client_addr)))
        else:
            console.audit.record("recovery_codes_new", user, client_addr, "console")
        return "ok", data

    # -- sessions ----------------------------------------------------------------
    @app.post("/api/sessions/revoke-all")
    async def api_revoke_all(request: Request):
        """Sign out everywhere: every session of the signed-in user, this
        one included. The answer sends the browser to /login."""
        user = await require_action(request)

        def act():
            if require_user(request) != user:
                raise HTTPException(status_code=401, detail="Sign in again")
            require_csrf(request)
            try:
                count = console.sessions.delete_user(user)
            except Exception as exc:  # noqa: BLE001 - nothing ended: say so
                console.log.event("sessions", "delete", f"couldn't delete sessions ({type(exc).__name__})")
                return JSONResponse({"error": f"Couldn't end the sessions: {type(exc).__name__}"}, status_code=500)
            client = session_client(request)
            console.audit.record("signout_everywhere", user, client, f"{count} session{'s' if count != 1 else ''}")
            console.alerts.send(alerts.everywhere_text(user, client, count))
            request.session.clear()
            return JSONResponse({"ok": True, "revoked": count, "redirect": "/login"})

        return await asyncio.to_thread(act)

    @app.post("/api/sessions/revoke")
    async def api_revoke(request: Request):
        """End one of the signed-in user's sessions, by its record key (as
        the Settings page lists it). Another user's key gets the same 404
        as an unknown one."""
        user = await require_action(request)
        body = await json_body(request)

        def act():
            if require_user(request) != user:
                raise HTTPException(status_code=401, detail="Sign in again")
            require_csrf(request)
            key = body.get("key")
            if not sessions.is_key(key):
                return JSONResponse({"error": "No such session"}, status_code=404)
            try:
                deleted = console.sessions.delete_for_user(key, user)
            except Exception as exc:  # noqa: BLE001 - nothing ended: say so
                console.log.event("sessions", "delete", f"couldn't delete a session ({type(exc).__name__})")
                return JSONResponse({"error": f"Couldn't end the session: {type(exc).__name__}"}, status_code=500)
            if not deleted:
                return JSONResponse({"error": "No such session"}, status_code=404)
            console.audit.record("session_revoked", user, session_client(request),
                                 "this session" if key == getattr(request.state, "session_key", None) else None)
            if key == getattr(request.state, "session_key", None):
                request.session.clear()  # this one: signed out here too
                return JSONResponse({"ok": True, "redirect": "/login"})
            return JSONResponse({"ok": True})

        return await asyncio.to_thread(act)

    @app.post("/api/settings")
    async def api_settings(request: Request):
        # Sign-in and CSRF before the body is read.
        user = await require_action(request)
        body = await json_body(request)

        def act():
            # Again after the body: a password change meanwhile revokes the session.
            if require_user(request) != user:
                raise HTTPException(status_code=401, detail="Sign in again")
            require_csrf(request)
            try:
                changed = settings_page.save(settings, console.store, body, user)
            except settings_page.Invalid as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except OSError as exc:  # the data directory: never the values
                return JSONResponse({"error": f"Couldn't save the settings: {type(exc).__name__}"}, status_code=500)
            if changed:
                # Which settings, never their values (the key is one of them).
                console.audit.record("settings_saved", user, session_client(request), ", ".join(changed))
                try:
                    print(f"controllerd: settings changed by {user}: {', '.join(changed)}", file=sys.stderr, flush=True)
                except (OSError, ValueError):
                    pass  # a log that can't be written mustn't turn a done save into an error
            return JSONResponse({"ok": True, "changed": changed})

        return await asyncio.to_thread(act)

    @app.post("/api/settings/models")
    async def api_settings_models(request: Request):
        # The Settings page's "Load models": the model list of the server the
        # form points at now. Nothing is saved; the key follows Save's rule.
        user = await require_action(request)
        body = await json_body(request)

        def act():
            if require_user(request) != user:
                raise HTTPException(status_code=401, detail="Sign in again")
            require_csrf(request)
            try:
                candidate, dropped = settings_page.for_listing(settings, body)
            except settings_page.Invalid as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except OSError as exc:  # the data directory: never the values
                return JSONResponse({"error": f"Couldn't read the settings: {type(exc).__name__}"}, status_code=500)
            try:
                found = summary.list_models(candidate)
            except summary.SummaryError as exc:
                return JSONResponse({"error": str(exc), "keyless": not candidate.ai_api_key, "key_left_out": dropped},
                                    status_code=502)
            return JSONResponse({"models": found["models"], "more": found["more"],
                                 "endpoint": settings_page.endpoint(candidate),
                                 "keyless": not candidate.ai_api_key, "key_left_out": dropped})

        return await asyncio.to_thread(act)

    @app.get("/partials/{name}", response_class=HTMLResponse)
    def partial(request: Request, name: str):
        user = require_user(request)
        if name not in {"repos", "jobs", "summary", "checked-at", "tabs"}:
            raise HTTPException(status_code=404)
        return templates.TemplateResponse(request, f"_{name}.html", page_context(request, user))

    # -- API ---------------------------------------------------------------------
    def start(request: Request, kind: str, title: str, fn, repo: str = "", user: Optional[str] = None,
              audit_as: tuple = ("", None)):
        # Checked again here even when the caller checked before reading a
        # body: a password change while the body arrived revokes the session.
        current = require_user(request)
        require_csrf(request)
        if user is not None and current != user:
            raise HTTPException(status_code=401, detail="Sign in again")
        try:
            job = console.jobs.submit(kind, title, current, fn, repo=repo)
        except Busy as exc:
            return JSONResponse({"error": f"Busy: {exc}"}, status_code=409)
        # audit_as: (event, detail) of the job just started, recorded under
        # the user the check above returned.
        console.audit.record(audit_as[0] or kind, current, session_client(request), audit_as[1])
        return JSONResponse({"job": redact.clean_tree(job.to_dict())}, status_code=202)

    @app.post("/api/check")
    def api_check(request: Request):
        return start(request, "check", "Check for updates", console.job_check, audit_as=("check", None))

    @app.post("/api/update-all")
    def api_update_all(request: Request):
        return start(request, "update-all", "Update everything on main/master", console.job_update_all,
                     audit_as=("update_all", None))

    @app.post("/api/repo/{action}")
    async def api_repo(request: Request, action: str):
        if action not in {"build", "update", "switch"}:
            raise HTTPException(status_code=404)
        # Sign-in and CSRF before the body is read.
        user = await require_action(request)
        body = await json_body(request)

        def act():
            # Sync work (snapshot read, jobs.json write) runs in a thread so
            # a slow disk can't stall the event loop.
            path = str(body.get("repo", ""))
            refused = console.target_refusal()
            if refused:  # refused as the action would be, before a job is queued
                return JSONResponse({"error": refused}, status_code=409)
            snap = console.store.snapshot() or {"repos": []}
            repo = next((r for r in snap["repos"] if r["path"] == path), None)
            if repo is None:
                return JSONResponse({"error": "Unknown repo; run a check first"}, status_code=404)
            verb = {"build": "Rebuild", "update": "Pull and build", "switch": f"Switch to {repo['default_branch'] or 'main'} and build"}[action]
            return start(request, action, f"{verb}: {repo['name']}", console.job_repo(action, path), repo=repo["name"],
                         user=user, audit_as=(f"repo_{action}", path))

        return await asyncio.to_thread(act)

    @app.post("/api/image/pull")
    async def api_image_pull(request: Request):
        user = await require_action(request)
        body = await json_body(request)

        def act():
            ref = str(body.get("ref", ""))
            refused = console.target_refusal()
            if refused:  # as api_repo
                return JSONResponse({"error": refused}, status_code=409)
            snap = console.store.snapshot() or {}
            row = next((r for r in snap.get("images") or [] if r.get("ref") == ref), None)
            if row is None:
                return JSONResponse({"error": "Unknown image; run a check first"}, status_code=404)
            services = ", ".join(str(s) for s in row.get("services") or [])
            return start(request, "pull", f"Pull and restart: {ref}", console.job_image(ref), repo=row["path"], user=user,
                         audit_as=("image_pull", f"{ref} ({services})" if services else ref))

        return await asyncio.to_thread(act)

    @app.post("/api/summarize")
    async def api_summarize(request: Request):
        user = await require_action(request)
        body = await json_body(request)

        def act():
            now = summary.current(settings)  # as saved now (a repaired or removed file counts)
            if not summary.configured(now):
                return JSONResponse({"error": "AI summaries aren't set up (Settings, or CONTROLLERD_AI_MODEL)"}, status_code=409)
            if summary.problem(now):
                return JSONResponse({"error": summary.problem(now)}, status_code=409)
            target = str(body.get("target", ""))
            found = summary.find(now, console.store.snapshot(), target)
            if found is None:
                return JSONResponse({"error": "Nothing to summarize there; run a check first"}, status_code=404)
            row = found[0]
            return start(request, "summarize", f"AI summary: {row.get('name') or row['path']}",
                         console.job_summarize(target), repo=row["path"], user=user, audit_as=("summarize", target))

        return await asyncio.to_thread(act)

    @app.post("/api/jobs/{job_id}/cancel")
    def api_cancel(request: Request, job_id: str):
        user = require_user(request)
        require_csrf(request)
        if not console.jobs.cancel(job_id):
            return JSONResponse({"error": "That job is not running"}, status_code=409)
        console.audit.record("job_cancel", user, session_client(request), job_id)
        return JSONResponse({"ok": True})

    @app.get("/api/jobs/{job_id}")
    def api_job(request: Request, job_id: str):
        require_user(request)
        job = console.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404)
        # (stage 4a: a summary an older version saved verbatim, cleaned here)
        return {"job": redact.clean_tree(job.to_dict())}

    @app.get("/api/jobs/{job_id}/log")
    def api_job_log(request: Request, job_id: str):
        require_user(request)
        if console.jobs.get(job_id) is None:
            raise HTTPException(status_code=404)
        text, _ = console.jobs.read_log(job_id)
        # Line by line (stage 4a): a log an older version wrote verbatim.
        return PlainTextResponse("".join(redact.clean(line) for line in text.splitlines(keepends=True)))

    @app.get("/api/jobs/{job_id}/stream")
    async def api_stream(request: Request, job_id: str):
        # Off the event loop like the reads below: both can touch the disk.
        await asyncio.to_thread(require_user, request)
        if await asyncio.to_thread(console.jobs.get, job_id) is None:
            raise HTTPException(status_code=404)
        # EventSource reconnects on its own (for example after a proxy timeout)
        # and sends the last id it saw: the byte offset into the log.
        last_id = request.headers.get("last-event-id", "")
        start_offset = int(last_id) if last_id.isdigit() else 0

        user = request.session.get("u", "")
        fingerprint = request.session.get("fp", "")
        sid = request.session.get("sid", "")
        record = getattr(request.state, "session_record", None) or {}

        async def still_signed_in() -> bool:
            # A password change, a sign-out or revoke (the record deleted) and
            # the idle timeout (the stream doesn't count as activity) end
            # open streams too. A check that doesn't answer in time (a
            # stalled disk) ends the stream as well, by its lifetime at the
            # latest: the browser reconnects and is checked like any request.
            wait = min(max(AUTH_RECHECK, 1.0), max(0.1, expires - time.monotonic()))
            try:
                return await asyncio.wait_for(asyncio.to_thread(console.verify, user, sid, fingerprint),
                                              wait) is not None
            except asyncio.TimeoutError:
                return False

        # A stream must not outlive its session's absolute lifetime, which
        # runs from the record's sign-in ("created"); the reconnect then has
        # to sign in.
        created = record.get("created")
        created = created if isinstance(created, int) else 0
        expires = time.monotonic() + (created + settings.session_max_age - time.time())

        async def events():
            offset = start_offset
            if offset:
                # Stage 4a: a resumed stream starts at a line's start (the id
                # it was given may point inside a line: one it never sent, a
                # forged one). The client may get that line again; a line's
                # tail alone, cleaned, could still show part of a credential
                # whose scheme came before the offset.
                offset = await asyncio.to_thread(console.jobs.line_start, job_id, offset)
            beat = time.monotonic()
            vetted = time.monotonic()
            yield "retry: 3000\n\n"
            while True:
                if time.monotonic() >= expires:
                    return
                if time.monotonic() - vetted >= AUTH_RECHECK:
                    vetted = time.monotonic()
                    if not await still_signed_in():
                        return  # the reconnect then gets a 401
                # Lock-taking and disk work run in a thread: a slow disk must
                # not stall every other request (cancel, health check).
                job = await asyncio.to_thread(console.jobs.get, job_id)
                finished = job is None or job.status in FINISHED
                text, _ = await asyncio.to_thread(console.jobs.read_log, job_id, offset)
                # Those reads may have been slow: the session is checked
                # again before anything they returned is sent.
                if time.monotonic() >= expires:
                    return
                if time.monotonic() - vetted >= AUTH_RECHECK:
                    vetted = time.monotonic()
                    if not await still_signed_in():
                        return
                for line in text.splitlines(keepends=True):
                    # A slow client (backpressure) can hold any yield: the
                    # lifetime is checked before every line, the session at
                    # most every AUTH_RECHECK.
                    if time.monotonic() >= expires:
                        return
                    if time.monotonic() - vetted >= AUTH_RECHECK:
                        vetted = time.monotonic()
                        if not await still_signed_in():
                            return
                    offset += len(line.encode("utf-8"))
                    # The offset counts the line as stored; what is sent is
                    # cleaned (stage 4a: a log an older version wrote verbatim),
                    # always a whole line (read_log starts at a line's start).
                    yield f"id: {offset}\ndata: {json.dumps(redact.clean(line.rstrip(chr(10))))}\n\n"
                if finished:
                    # Sending the last lines may have been slow: the closing
                    # event (the job's details) is checked like a line, and
                    # the session always, once.
                    if time.monotonic() >= expires or not await still_signed_in():
                        return
                    payload = redact.clean_tree(job.to_dict()) if job else {}
                    yield f"event: done\ndata: {json.dumps(payload)}\n\n"
                    return
                if await request.is_disconnected() or console.stopping:
                    return
                if time.monotonic() - beat >= 15:
                    beat = time.monotonic()
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)

        response = BoundedStream(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
        response.deadline = expires  # no step outlives the session
        return response

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith(("/api/", "/partials/")):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        if exc.status_code == 401:
            return RedirectResponse("/login", status_code=303)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    return app
