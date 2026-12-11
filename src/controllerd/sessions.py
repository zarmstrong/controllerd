"""Server-side session records (stdlib only).

The signed session cookie carries a random session id (`sid`) next to its
older keys (`u`, `fp`, `csrf`, `t`); the console keeps one record per
signed-in session in `sessions.json` in the data directory, keyed by the
SHA-256 of that id (the raw id is never stored):

    {"sessions": {<sha256 hex>: {"u": username, "fp": password fingerprint,
                                 "created": unix time, "seen": unix time,
                                 "ip": client address, "ua": user agent}}}

A cookie is a session only while its record exists, names the cookie's
user and fingerprint, and is inside both its absolute lifetime (from
`created`) and its idle timeout (from `seen`). Deleting the record ends the
session, wherever its cookie was copied to.

Every read and write goes through the Store (locked read-modify-write, the
data directory's checks). A missing file, a document that isn't an object
and malformed records are tolerated: they are skipped, and dropped at the
next write. Imported by the bare CLI (sign-out, set-password): no threads
or asyncio here.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import Callable, Dict, List, Optional, Tuple

FILE = "sessions.json"
MAX_PER_USER = 20  # records per user; the oldest by last activity go first
MAX_TOTAL = 2000  # records in all
UA_MAX = 160  # characters of user agent kept
IP_MAX = 100  # characters of client address kept
SEEN_EVERY = 60  # seconds between two writes of one session's last activity
SEEN_KEYS = 4096  # sessions the last-written map remembers

_KEY = re.compile(r"[0-9a-f]{64}\Z")

Record = Dict[str, object]

# What validate() found.
OK, MISSING, EXPIRED = "ok", "missing", "expired"


def new_id() -> str:
    """A new raw session id (goes in the signed cookie only)."""
    return secrets.token_urlsafe(32)


def key_of(sid: str) -> str:
    """The record key of a raw session id: its SHA-256, hex."""
    return hashlib.sha256(sid.encode("utf-8", "surrogateescape")).hexdigest()


def is_key(value) -> bool:
    return isinstance(value, str) and _KEY.match(value) is not None


def clean_text(value, limit: int) -> str:
    """Printable characters only, at most limit of them ('' for a non-string)."""
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value if ch.isprintable())[:limit]


def same(a: str, b: str) -> bool:
    """Constant-time equality of two strings (any characters)."""
    return hmac.compare_digest(a.encode("utf-8", "surrogateescape"), b.encode("utf-8", "surrogateescape"))


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _record(raw) -> Optional[Record]:
    """A well-formed record, normalized; None for anything else."""
    if not isinstance(raw, dict):
        return None
    user, fp, created, seen = raw.get("u"), raw.get("fp"), raw.get("created"), raw.get("seen")
    if not isinstance(user, str) or not user or not isinstance(fp, str) or not fp:
        return None
    if not _is_int(created) or not _is_int(seen):
        return None
    return {"u": user, "fp": fp, "created": created, "seen": seen,
            "ip": clean_text(raw.get("ip"), IP_MAX), "ua": clean_text(raw.get("ua"), UA_MAX)}


def records(doc) -> Dict[str, Record]:
    """The well-formed records of a sessions.json document (any value)."""
    found = doc.get("sessions") if isinstance(doc, dict) else None
    if not isinstance(found, dict):
        return {}
    out: Dict[str, Record] = {}
    for key, raw in found.items():
        if not is_key(key):
            continue
        rec = _record(raw)
        if rec is not None:
            out[key] = rec
    return out


# The console's wait for sessions.json.lock (seconds): its writers hold it
# for one small read-modify-write, so a longer wait means a stalled disk or
# a stuck process, and the request fails (store.Busy) instead of waiting.
LOCK_WAIT = 5.0

class Sessions:
    """The session records of one data directory. max_age: the absolute
    lifetime (seconds from sign-in); idle: the idle timeout (never longer
    than max_age in effect)."""

    def __init__(self, store, max_age: int = 7 * 24 * 3600, idle: int = 12 * 3600,
                 clock: Optional[Callable[[], float]] = None, lock_wait: Optional[float] = None) -> None:
        self.store = store
        # How long a write waits for sessions.json.lock (None: as long as it
        # takes, as the CLI does). The console passes LOCK_WAIT: its writes
        # run on the event loop's default executor, whose threads the
        # process waits for at exit, so none may wait unbounded.
        self.lock_wait = lock_wait
        self.max_age = max_age
        self.idle = min(idle, max_age)
        self._clock = clock  # None: time.time(), looked up at each call
        # key -> the session's latest activity not yet written (the console's
        # SeenThrottle.latest): `seen` is written at most once a minute, so
        # the idle timeout counts from the newer of the two, never early.
        self.recent: Optional[Callable[[str], Optional[float]]] = None

    def now(self) -> int:
        return int(self._clock() if self._clock is not None else time.time())

    def last_active(self, key: Optional[str], rec: Record) -> int:
        """rec's last activity: its written `seen`, or a newer one the
        console saw but hasn't written yet (self.recent)."""
        seen = int(rec["seen"])
        if key is not None and self.recent is not None:
            pending = self.recent(key)
            if pending is not None and pending > seen:
                return int(pending)
        return seen

    def expired(self, rec: Record, now: int, key: Optional[str] = None) -> bool:
        return now - int(rec["created"]) >= self.max_age or now - self.last_active(key, rec) >= self.idle

    # -- reads ----------------------------------------------------------------------
    def _load(self) -> Dict[str, Record]:
        return records(self.store.read(FILE, {}))

    def validate(self, sid, user: str, fp: str) -> Tuple[str, Optional[str], Optional[Record]]:
        """(OK, key, record) if sid is a live session of user with password
        fingerprint fp; (EXPIRED, key, None) if its record has lapsed (the
        caller deletes it: delete_expired); (MISSING, key or None, None)
        otherwise. Reads only."""
        if not isinstance(sid, str) or not sid:
            return MISSING, None, None
        key = key_of(sid)
        rec = self._load().get(key)
        if rec is None or not same(str(rec["u"]), user) or not same(str(rec["fp"]), fp):
            return MISSING, key, None
        if self.expired(rec, self.now(), key):
            return EXPIRED, key, None
        return OK, key, rec

    def for_user(self, user: str) -> List[Tuple[str, Record]]:
        """user's live sessions, the most recently active first."""
        now = self.now()
        found = []
        for k, r in self._load().items():
            if r["u"] == user and not self.expired(r, now, k):
                found.append((k, dict(r, seen=self.last_active(k, r))))
        found.sort(key=lambda kr: (int(kr[1]["seen"]), int(kr[1]["created"])), reverse=True)
        return found

    # -- writes (locked read-modify-write) ------------------------------------------
    def _update(self, fn: Callable[[Dict[str, Record]], object]):
        result = []

        def apply(doc):
            recs = records(doc)
            result.append(fn(recs))
            # Returned: a document that wasn't an object is replaced, and
            # malformed records are dropped.
            return {"sessions": recs}

        self.store.update(FILE, {}, apply, timeout=self.lock_wait)
        return result[0]

    def _prune(self, recs: Dict[str, Record], now: int) -> None:
        for key in [k for k, r in recs.items() if self.expired(r, now)]:
            del recs[key]

    def create(self, user: str, fp: str, ip: str, ua: str) -> str:
        """A new session of user: its record is written (expired ones pruned,
        the caps applied in the same write) and its raw id returned."""
        sid = new_id()
        key = key_of(sid)
        now = self.now()

        def fn(recs):
            self._prune(recs, now)
            recs[key] = {"u": user, "fp": fp, "created": now, "seen": now,
                         "ip": clean_text(ip, IP_MAX), "ua": clean_text(ua, UA_MAX)}
            order = lambda k: (int(recs[k]["seen"]), int(recs[k]["created"]), k != key)  # noqa: E731
            mine = sorted((k for k, r in recs.items() if r["u"] == user and k != key), key=order)
            for k in mine[:max(0, len(mine) + 1 - MAX_PER_USER)]:
                del recs[k]
            others = sorted((k for k in recs if k != key), key=order)
            for k in others[:max(0, len(others) + 1 - MAX_TOTAL)]:
                del recs[k]

        self._update(fn)
        return sid

    def touch(self, key: str, now: Optional[int] = None) -> bool:
        """Record activity of a session now; False if it has no record (a
        revoked session is never brought back)."""
        at = self.now() if now is None else now

        def fn(recs):
            rec = recs.get(key)
            if rec is None:
                return False
            rec["seen"] = max(int(rec["seen"]), at)
            return True

        return self._update(fn)

    def delete(self, key: str) -> bool:
        """Delete one record; False if there was none."""
        if not is_key(key) or key not in self._load():
            return False  # nothing to write
        return self._update(lambda recs: recs.pop(key, None) is not None)

    def delete_id(self, sid: str) -> bool:
        return self.delete(key_of(sid))

    def delete_expired(self, key: str) -> bool:
        """Delete a record if it is (still) expired."""
        now = self.now()

        def fn(recs):
            rec = recs.get(key)
            if rec is None or not self.expired(rec, now):
                return False
            del recs[key]
            return True

        return self._update(fn)

    def delete_for_user(self, key: str, user: str) -> bool:
        """Delete one of user's records; False for an unknown key or another
        user's (the same answer)."""
        if not is_key(key):
            return False

        def fn(recs):
            rec = recs.get(key)
            if rec is None or rec["u"] != user:
                return False
            del recs[key]
            return True

        return self._update(fn)

    def delete_user(self, user: str) -> int:
        """Delete every record of user; how many there were."""
        def fn(recs):
            gone = [k for k, r in recs.items() if r["u"] == user]
            for k in gone:
                del recs[k]
            return len(gone)

        return self._update(fn)

    def delete_all(self) -> int:
        def fn(recs):
            count = len(recs)
            recs.clear()
            return count

        return self._update(fn)


class SeenThrottle:
    """Each session's latest activity, and when it was last written, so one
    session writes `seen` at most once per `every` seconds while its idle
    timeout still counts from the latest activity (Sessions.recent). Bounded:
    at most max_keys sessions, the least recently active forgotten first (a
    forgotten one may be written once more early, and its unwritten activity
    of under `every` seconds is lost). Thread-safe."""

    def __init__(self, every: int = SEEN_EVERY, max_keys: int = SEEN_KEYS) -> None:
        self.every = every
        self.max_keys = max_keys
        # key -> (when last written or None, latest activity)
        self._last: "OrderedDict[str, Tuple[Optional[float], float]]" = OrderedDict()
        self._lock = threading.Lock()

    def due(self, key: str, seen: int, now: float) -> bool:
        """Note activity at `now`; whether to write it now (and if so,
        counted as written)."""
        with self._lock:
            last, _ = self._last.get(key, (None, 0.0))
            write = now - seen >= self.every and (last is None or now - last >= self.every)
            self._last[key] = (now if write else last, now)
            self._last.move_to_end(key)
            while len(self._last) > self.max_keys:
                self._last.popitem(last=False)
            return write

    def latest(self, key: str) -> Optional[float]:
        """The latest activity noted for key, or None."""
        with self._lock:
            entry = self._last.get(key)
        return None if entry is None else entry[1]

    def forget(self, key: str) -> None:
        with self._lock:
            self._last.pop(key, None)

    def __len__(self) -> int:
        return len(self._last)
