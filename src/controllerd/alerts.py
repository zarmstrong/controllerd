"""Sign-in alerts to Discord (stdlib only: the bare CLI sends its own, for
`controllerd totp`; nothing here starts a thread at import).

The console sends through one AlertSender: a daemon thread fed by a bounded
queue, so a slow or unreachable Discord never holds a request or the
shutdown. A full queue drops the alert and counts it (the count goes out
with the next message). At most PER_WINDOW delivery attempts per WINDOW
seconds, counted by the sender thread when it makes them (in the window it
sends in, not the one an alert was queued in): every request to Discord
counts (an alert, a summary, a retry, the shutdown's last summary); alerts
over the cap are never sent, only counted and summarized once the window
has passed. A summary that fails is retried with a backoff (SUMMARY_RETRY
seconds, doubling, at most WINDOW) and still within the cap; one whose send
got no answer in time (it may still arrive) is never resent as it was: its
count goes into the next summary, which says it may repeat. Each send is
waited for at most SEND_DEADLINE seconds, the whole request included; at
most one send is in flight: while a send given up on is still running (a
webhook that trickles its answer), no other starts, and an alert that
can't start within a deadline is counted as suppressed.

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
from typing import Callable, Hashable, Optional, Tuple

from . import notify

QUEUE_MAX = 50  # alerts waiting for the sender thread; more are dropped and counted
PER_WINDOW = 20  # alerts sent per WINDOW; more are counted and summarized
WINDOW = 600.0  # seconds
SEND_DEADLINE = 15.0  # seconds for one send, the whole request included
SUMMARY_RETRY = 30.0  # seconds before a failed summary is tried again (doubling, at most WINDOW)
FLUSH_WAIT = 3.0  # seconds the shutdown waits for queued alerts
STOP_GRACE = 0.5  # seconds a send still gets once the shutdown's flush began (then given up on)
NAME_MAX = 64  # characters of a username shown
UA_MAX = 60  # characters of a user agent shown (when it isn't recognised)
CLIENT_MAX = 64  # characters of a client address shown
MESSAGE_MAX = 1900  # Discord allows 2000

# The sender thread's queue item for flush()'s last summary.
_FINAL = object()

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


# What a recovery code was used for (recovery_text, recovery_detail).
RECOVERY_USES = {"signin": "to sign in", "disable": "to turn off two-factor sign-in",
                 "recovery": "to make new recovery codes"}


def recovery_text(user: str, client: str, left: int, use: str = "signin") -> str:
    """use: "signin", "disable" (turning two-factor sign-in off in Settings)
    or "recovery" (new recovery codes in Settings)."""
    if use == "signin":
        return (f"**controllerd: recovery code used** to sign in {_who(user)} from {_where(client)}; "
                f"{left} recovery code{'s' if left != 1 else ''} left")
    if use == "disable":
        return (f"**controllerd: recovery code used** to turn off two-factor sign-in for {_who(user)} "
                f"from {_where(client)}")
    if use == "recovery":
        return (f"**controllerd: recovery code used** to make new recovery codes for {_who(user)} "
                f"from {_where(client)}; the old ones no longer work")
    raise ValueError(f"unknown recovery code use {use!r}")


def recovery_detail(use: str, left: int) -> str:
    """The audit entry's detail for a recovery code used (use as recovery_text)."""
    what = RECOVERY_USES[use]
    return f"{what}; {left} left" if use == "signin" else what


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
    return _attempt(url, text, sender, deadline)[0]


def _attempt(url: str, text: str, sender: Optional[Callable[[str, str], None]],
             deadline: float, started: Optional[Callable[[threading.Thread], None]] = None,
             stop: Optional[threading.Event] = None) -> Tuple[Optional[str], bool]:
    """deliver()'s work: (why not, or None; whether the outcome is unknown,
    i.e. the send was given up on and may still arrive). started(thread):
    told the helper thread once it runs (AlertSender keeps it, so that it
    starts no other send while this one is still alive). stop: once set
    (the shutdown's flush), the wait ends early, as at the deadline."""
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
        return "no thread to send from", False
    if started is not None:
        started(thread)
    end = time.monotonic() + deadline
    while not done.wait(max(0.0, min(0.05, end - time.monotonic())) if stop is not None else deadline):
        now = time.monotonic()
        if stop is None or now >= end:
            return f"no answer within {deadline:.0f} s", True
        if stop.is_set():
            end = min(end, now + STOP_GRACE)  # a send finishing right now still counts as sent
    return (describe(failure[0]) if failure else None), False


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
        self._queue: "queue.Queue[object]" = queue.Queue(maxsize=queue_max)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._helper: Optional[threading.Thread] = None  # the last send's helper thread (sender thread only)
        self._stopping = threading.Event()  # flush() at shutdown: stop waiting for a stuck helper
        self._window_start = clock()
        self._count = 0  # delivery attempts in this window, counted when they are made (sender thread)
        self._suppressed = 0  # over the window's cap, or no send possible: summarized later
        self._summary_due = 0  # suppressed in a window that has ended: the thread reports it
        self._summary_maybe = False  # some of _summary_due were in a summary that got no answer (may repeat)
        self._summary_next = 0.0  # clock() before which no summary of its own is tried (backoff)
        self._summary_backoff = 0.0  # the last backoff (0: none)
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
        """Queue an alert (never blocks). The window's cap is applied when
        the sender thread gets to it, in the window it is sent in: an
        alert queued in one window and sent in the next counts in the
        next."""
        if not self.enabled:
            return
        with self._lock:
            if not self._ensure_thread():
                self._dropped += 1
                return
            try:
                self._queue.put_nowait(text)
            except queue.Full:
                self._dropped += 1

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
                item: object = self._queue.get(timeout=self.tick)
            except queue.Empty:
                item = None
            try:
                if item is _FINAL:
                    self._final()
                else:
                    self._one(item)  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001 - the thread must outlive any one alert
                pass
            finally:
                if item is not None:
                    self._queue.task_done()

    def _helper_free(self, wait: float) -> bool:
        """At most ONE send in flight: whether the previous send's helper
        thread has ended, waiting for it at most `wait` seconds (cut short
        once flush() has begun: the shutdown doesn't wait for a stuck one).
        A helper given up on (its send got no answer in time) may still be
        alive, e.g. on a webhook that trickles its answer: no other send
        starts until it ends, so stuck sends never pile up threads."""
        helper = self._helper
        if helper is None:
            return True
        end = time.monotonic() + wait
        stop_end = None
        while helper.is_alive():
            now = time.monotonic()
            if self._stopping.is_set() and stop_end is None:
                stop_end = now + 0.1  # a helper finishing right now still ends
            if now >= end or (stop_end is not None and now >= stop_end):
                return False
            helper.join(min(0.05, end - now))
        self._helper = None
        return True

    def _started(self, thread: threading.Thread) -> None:
        self._helper = thread

    def _one(self, item: Optional[str]) -> None:
        """One delivery, in the window it is made in: a queued alert (its
        attempt counted now; over the window's cap it is suppressed and
        summarized later, never sent; a due summary rides along at no extra
        attempt), or on an idle tick a due summary of its own, only once its
        backoff has passed and while the window has an attempt left. No
        attempt starts while the previous send's helper is still alive: an
        alert waits for it (at most a send's deadline) and is suppressed if
        it is still running; a summary of its own is tried on a later tick."""
        if not self._helper_free(self.deadline if item is not None else 0.0):
            if item is not None:
                with self._lock:
                    self._roll(self._clock())
                    self._suppressed += 1  # no send possible: summarized later
            return
        summary, maybe = 0, False
        with self._lock:
            now = self._clock()
            self._roll(now)
            if item is not None:
                if self._count >= self.per_window:
                    self._suppressed += 1  # over the cap: summarized once the window has passed
                    return
                self._count += 1  # the attempt, counted in the window it is made in
            if self._summary_due:
                take = item is not None
                if not take and now >= self._summary_next and self._count < self.per_window:
                    self._count += 1  # a request of its own: counted like any alert
                    take = True
                if take:
                    summary, self._summary_due = self._summary_due, 0
                    maybe, self._summary_maybe = self._summary_maybe, False
            dropped, self._dropped = self._dropped, 0
        parts = []
        if summary:
            parts.append(summary_text(summary, self.per_window, self.window, maybe))
        if item is not None:
            parts.append(item)
        if not parts:
            with self._lock:
                self._dropped += dropped  # nothing to send them with yet
            return
        if dropped:
            parts.append(f"({dropped} earlier sign-in alert{'s' if dropped != 1 else ''} couldn't be sent)")
        why, unknown = _attempt(self.url, "\n".join(parts), self.sender, self.deadline, self._started,
                                self._stopping)
        if why is None:
            self.sent += 1
            if summary:
                with self._lock:
                    self._summary_backoff, self._summary_next = 0.0, 0.0
            return
        with self._lock:
            self._dropped += dropped
            if summary:
                # Tried again later, never at once: SUMMARY_RETRY, doubling,
                # at most a window, and within the window's attempts. A send
                # with no answer may still arrive: never resent as it was,
                # its count goes into the next summary, which says so.
                self._summary_due += summary
                self._summary_maybe = self._summary_maybe or maybe or unknown
                self._summary_backoff = min(self.window, max(SUMMARY_RETRY, self._summary_backoff * 2))
                self._summary_next = self._clock() + self._summary_backoff
        if self.log is not None:
            self.log.event("alerts", "send", f"couldn't send a sign-in alert ({why})")

    def flush(self, timeout: float = FLUSH_WAIT) -> bool:
        """At shutdown (off the event loop): queued alerts get at most
        timeout seconds, then what is counted but unsent goes out as one
        last summary (if its window has an attempt left when the sender
        gets to it). A send still stuck from before isn't waited for: no
        other starts while it runs, so what is queued behind it is counted
        as suppressed. False if some were still waiting then."""
        self._stopping.set()
        try:
            with self._lock:
                pending = self._suppressed + self._summary_due + self._dropped
                if self._thread is not None and (pending or self._queue.unfinished_tasks):
                    try:
                        self._queue.put_nowait(_FINAL)
                    except queue.Full:
                        pass
            end = time.monotonic() + timeout
            while self._queue.unfinished_tasks:
                if time.monotonic() >= end:
                    return False
                time.sleep(0.02)
            return True
        finally:
            self._stopping.clear()

    def _final(self) -> None:
        """flush()'s last summary, on the sender thread: counted as an
        attempt in the window it is made in, and only while that window has
        one left and no earlier send is still running."""
        if not self._helper_free(self.deadline):
            return
        with self._lock:
            self._roll(self._clock())
            pending = self._suppressed + self._summary_due + self._dropped
            if not pending or self._count >= self.per_window:
                return
            self._count += 1
            maybe = " Some may repeat an earlier summary that got no answer." if self._summary_maybe else ""
            taken = (self._suppressed, self._summary_due, self._dropped, self._summary_maybe)
            self._suppressed = self._summary_due = self._dropped = 0
            self._summary_maybe = False
        text = (f"**controllerd: {pending} sign-in alert{'s' if pending != 1 else ''} weren't sent** "
                f"(too many at once).{maybe} See `controllerd audit`.")
        why, unknown = _attempt(self.url, text, self.sender, self.deadline, self._started, self._stopping)
        if why is None:
            self.sent += 1
            return
        with self._lock:  # still counted: for a later summary, if there is one
            self._summary_due += taken[0] + taken[1]
            self._dropped += taken[2]
            self._summary_maybe = self._summary_maybe or taken[3] or unknown


def summary_text(count: int, per_window: int, window: float, may_repeat: bool = False) -> str:
    """may_repeat: the count includes a summary whose send got no answer
    (it may have arrived after all)."""
    repeat = " Some of them may repeat an earlier summary that got no answer." if may_repeat else ""
    return (f"**controllerd: {count} more sign-in alert{'s' if count != 1 else ''} weren't sent** "
            f"(at most {per_window} per {int(window // 60)} min).{repeat} See `controllerd audit` on the host.")


__all__ = ["AlertSender", "OncePerKey", "RECOVERY_USES", "SUMMARY_RETRY", "console_where", "deliver", "describe",
           "escape", "everywhere_text", "lockout_text", "recovery_detail", "recovery_text", "short_ua",
           "signin_text", "summary_text", "totp_text"]
