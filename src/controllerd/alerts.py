"""Sign-in alerts to Discord (stdlib only: the bare CLI sends its own, for
`controllerd totp`; nothing here starts a thread at import).

The console sends through one AlertSender: a daemon thread fed by a bounded
queue, so a slow or unreachable Discord never holds a request or the
shutdown. A full queue drops the alert and counts it (the count goes out
with the next message); at most PER_WINDOW alerts per WINDOW seconds go out,
the rest are counted and summarized once the window has passed. Each send
is bounded by SEND_DEADLINE seconds, the whole request included.

Every user-controlled value (username, user agent) is cut to a fixed length
and has Discord's markdown escaped; messages never hold passwords, codes,
secrets, cookies or the webhook URL. A failed send logs the exception's type
and HTTP status only (urllib's messages can carry the URL).
"""

from __future__ import annotations

import queue
import threading
import time
import urllib.error
from collections import OrderedDict
from typing import Callable, Hashable, Optional

from . import notify

QUEUE_MAX = 50  # alerts waiting for the sender thread; more are dropped and counted
PER_WINDOW = 20  # alerts sent per WINDOW; more are counted and summarized
WINDOW = 600.0  # seconds
SEND_DEADLINE = 15.0  # seconds for one send, the whole request included
FLUSH_WAIT = 3.0  # seconds the shutdown waits for queued alerts
NAME_MAX = 64  # characters of a username shown
UA_MAX = 60  # characters of a user agent shown (when it isn't recognised)
CLIENT_MAX = 64  # characters of a client address shown
MESSAGE_MAX = 1900  # Discord allows 2000

# Characters Discord reads as markdown, mentions, links, headings or lists.
_MARKDOWN = frozenset("\\*_~`|>#-[]()<@:!")


def escape(value, limit: int) -> str:
    """value as plain text in a Discord message: printable characters only
    (no line breaks, zero-width or direction marks), whitespace collapsed,
    cut to limit characters, then every markdown character escaped."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value if value is not None else ""))
    text = " ".join(text.split())[:limit]
    return "".join("\\" + ch if ch in _MARKDOWN else ch for ch in text)


_BROWSERS = (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"),
             ("Safari/", "Safari"), ("curl/", "curl"), ("python-requests/", "python-requests"),
             ("python-httpx/", "python-httpx"))
_SYSTEMS = (("Windows", "Windows"), ("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"),
            ("Mac OS X", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux"))


def short_ua(ua) -> str:
    """A short, escaped description of a user agent: "Firefox on Linux" when
    it is recognised (fixed words only), else its first UA_MAX characters."""
    text = ua if isinstance(ua, str) else ""
    browser = next((name for mark, name in _BROWSERS if mark in text), "")
    system = next((name for mark, name in _SYSTEMS if mark in text), "")
    if browser and system:
        return f"{browser} on {system}"
    if browser or system:
        return browser or f"a browser on {system}"
    return escape(text, UA_MAX) or "unknown browser"


def _who(user) -> str:
    return escape(user, NAME_MAX) or "(empty)"


def _where(client) -> str:
    return escape(client, CLIENT_MAX) or "an unknown address"


def signin_text(user: str, client: str, ua: str, how: str) -> str:
    """how: "password only", "password and authenticator code", "password and recovery code"."""
    return f"**controllerd: sign-in** {_who(user)} from {_where(client)} ({short_ua(ua)}), {how}"


def lockout_text(kind: str, key: str, limit: int, window: float) -> str:
    """kind: "client" or "username"; key: the address or username."""
    what = f"client {_where(key)}" if kind == "client" else f"username {_who(key)}"
    return (f"**controllerd: sign-in limit reached** for {what}: {limit} attempts in {int(window // 60)} min. "
            "Further sign-ins from it are refused until the attempts age out")


def recovery_text(user: str, client: str, left: int) -> str:
    return (f"**controllerd: recovery code used** to sign in {_who(user)} from {_where(client)}; "
            f"{left} recovery code{'s' if left != 1 else ''} left")


def totp_text(user: str, what: str, where: str) -> str:
    """what: "turned on", "replaced", "turned off"; where: "from the console (address)" or "from the host CLI"."""
    return f"**controllerd: two-factor sign-in {what}** for {_who(user)} {where}"


def console_where(client: str) -> str:
    return f"from the console ({_where(client)})"


def everywhere_text(user: str, client: str, count: int) -> str:
    return (f"**controllerd: signed out everywhere**: {_who(user)} ended {count} session{'s' if count != 1 else ''} "
            f"from {_where(client)}")


def describe(exc: BaseException) -> str:
    """An exception as a log may show it: its type, and an HTTP status.
    Never its message (urllib's can carry the webhook URL)."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"{type(exc).__name__}, HTTP {exc.code}"
    return type(exc).__name__


def deliver(url: str, text: str, sender: Optional[Callable[[str, str], None]] = None,
            deadline: float = SEND_DEADLINE) -> Optional[str]:
    """sender(url, text) (notify.send_discord) on a helper thread, given up
    on after deadline seconds (urlopen's timeout bounds each socket read,
    not the request). None when it was sent, else why not (describe()). A
    send given up on may still arrive later."""
    send = sender if sender is not None else notify.send_discord
    done = threading.Event()
    failure: list = []

    def run() -> None:
        try:
            send(url, text[:MESSAGE_MAX])
        except BaseException as exc:  # noqa: BLE001 - reported to the caller
            failure.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=run, name="alert-send", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        return "no thread to send from"
    if not done.wait(deadline):
        return f"no answer within {deadline:.0f} s"
    return describe(failure[0]) if failure else None


class OncePerKey:
    """Whether a key is seen for the first time within ttl seconds, at most
    max_keys remembered (the oldest forgotten first, so a forgotten key may
    count as first once more). Thread-safe."""

    def __init__(self, ttl: float, max_keys: int = 4096, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self.max_keys, self._clock = ttl, max_keys, clock
        self._seen: "OrderedDict[Hashable, float]" = OrderedDict()
        self._lock = threading.Lock()

    def first(self, key: Hashable) -> bool:
        now = self._clock()
        with self._lock:
            while self._seen:
                oldest, at = next(iter(self._seen.items()))
                if now - at < self.ttl:
                    break
                del self._seen[oldest]
            if key in self._seen:
                return False
            self._seen[key] = now
            while len(self._seen) > self.max_keys:
                self._seen.popitem(last=False)
            return True

    def seen(self, key: Hashable) -> bool:
        """Whether key was seen within ttl (records nothing)."""
        now = self._clock()
        with self._lock:
            at = self._seen.get(key)
            return at is not None and now - at < self.ttl

    def __len__(self) -> int:
        return len(self._seen)


class AlertSender:
    """The console's sign-in alerts (see the module docstring). send() never
    blocks and never raises; nothing is sent without a URL."""

    def __init__(self, url: str, log=None, sender: Optional[Callable[[str, str], None]] = None,
                 clock: Callable[[], float] = time.monotonic, queue_max: int = QUEUE_MAX,
                 per_window: int = PER_WINDOW, window: float = WINDOW, deadline: float = SEND_DEADLINE,
                 tick: float = 1.0) -> None:
        self.url = url or ""
        self.log = log
        self.sender = sender
        self._clock = clock
        self.per_window, self.window, self.deadline, self.tick = per_window, window, deadline, tick
        self._queue: "queue.Queue[str]" = queue.Queue(maxsize=queue_max)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._window_start = clock()
        self._count = 0  # queued in this window
        self._suppressed = 0  # over the window's cap
        self._summary_due = 0  # suppressed in a window that has ended: the thread reports it
        self._dropped = 0  # the queue was full, the thread couldn't start or a send failed with a count
        self.sent = 0  # (tests)

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def _roll(self, now: float) -> None:
        if now - self._window_start < self.window:
            return
        self._summary_due += self._suppressed
        self._suppressed = 0
        self._count = 0
        self._window_start = now

    def send(self, text: str) -> None:
        if not self.enabled:
            return
        now = self._clock()
        with self._lock:
            self._roll(now)
            if self._count >= self.per_window:
                self._suppressed += 1
                return
            if not self._ensure_thread():
                self._dropped += 1
                return
            try:
                self._queue.put_nowait(text)
            except queue.Full:
                self._dropped += 1
                return
            self._count += 1

    def _ensure_thread(self) -> bool:
        if self._thread is not None:
            return True
        thread = threading.Thread(target=self._run, name="signin-alerts", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # no thread to be had: counted, tried again with the next alert
            return False
        self._thread = thread
        return True

    def _run(self) -> None:
        from .procs import block_stop_signals

        block_stop_signals()  # stops go to the main thread
        while True:
            try:
                item: Optional[str] = self._queue.get(timeout=self.tick)
            except queue.Empty:
                item = None
            try:
                self._one(item)
            except Exception:  # noqa: BLE001 - the thread must outlive any one alert
                pass
            finally:
                if item is not None:
                    self._queue.task_done()

    def _one(self, item: Optional[str]) -> None:
        with self._lock:
            self._roll(self._clock())
            summary, self._summary_due = self._summary_due, 0
            dropped, self._dropped = self._dropped, 0
        parts = []
        if summary:
            parts.append(summary_text(summary, self.per_window, self.window))
        if item is not None:
            parts.append(item)
        if not parts:
            with self._lock:
                self._dropped += dropped  # nothing to send them with yet
            return
        if dropped:
            parts.append(f"({dropped} earlier sign-in alert{'s' if dropped != 1 else ''} couldn't be sent)")
        why = deliver(self.url, "\n".join(parts), self.sender, self.deadline)
        if why is None:
            self.sent += 1
            return
        with self._lock:
            self._dropped += dropped
            self._summary_due += summary
        if self.log is not None:
            self.log.event("alerts", "send", f"couldn't send a sign-in alert ({why})")

    def flush(self, timeout: float = FLUSH_WAIT) -> bool:
        """At shutdown (off the event loop): what is counted but unsent goes
        out as one last summary, and queued alerts get at most timeout
        seconds. False if some were still waiting then."""
        with self._lock:
            pending = self._suppressed + self._summary_due + self._dropped
            if pending and self._thread is not None:
                try:
                    self._queue.put_nowait(f"**controllerd: {pending} sign-in alert{'s' if pending != 1 else ''} "
                                           "weren't sent** (too many at once). See `controllerd audit`.")
                    self._suppressed = self._summary_due = self._dropped = 0
                except queue.Full:
                    pass
        end = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)
        return True


def summary_text(count: int, per_window: int, window: float) -> str:
    return (f"**controllerd: {count} more sign-in alert{'s' if count != 1 else ''} weren't sent** "
            f"(at most {per_window} per {int(window // 60)} min). See `controllerd audit` on the host.")


__all__ = ["AlertSender", "OncePerKey", "console_where", "deliver", "describe", "escape", "everywhere_text",
           "lockout_text", "recovery_text", "short_ua", "signin_text", "summary_text", "totp_text"]
