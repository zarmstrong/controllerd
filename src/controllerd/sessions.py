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
import time
from typing import Callable, Dict, List, Optional, Tuple

from .store import UNCHANGED

FILE = "sessions.json"
MAX_PER_USER = 20  # records per user; the oldest by last activity go first
MAX_TOTAL = 2000  # records in all
UA_MAX = 160  # characters of user agent kept
IP_MAX = 100  # characters of client address kept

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


# The latest unix time a record may carry (year 2242): anything outside
# 0..MAX_TIME is malformed, so a damaged file can't hold a session that
# never lapses or a time too large to show as a date.
MAX_TIME = 2 ** 33


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TIME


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


class NoWrite:
    """A Sessions._update fn's answer when nothing changed: result, with
    no write (so a failing disk can't turn "nothing to do" into an error)."""

    def __init__(self, result) -> None:
        self.result = result


class Superseded(Exception):
    """A sign-in's password changed before its record was written (its
    check ran against the old one): no record was written."""


# The console's wait for sessions.json.lock (seconds): its writers hold it
# for one small read-modify-write, so a longer wait means a stalled disk or
# a stuck process, and the request fails (store.Busy) instead of waiting.
LOCK_WAIT = 5.0

class Sessions:
    """The session records of one data directory. max_age: the absolute
    lifetime (seconds from sign-in); idle: the idle timeout (never longer
    than max_age in effect)."""

    def __init__(self, store, max_age: int = 7 * 24 * 3600, idle: int = 12 * 3600,
                 clock: Optional[Callable[[], float]] = None, lock_wait: Optional[float] = None,
                 fingerprint: Optional[Callable[[str], Optional[str]]] = None) -> None:
        self.store = store
        # username -> the current password fingerprint (Users.fingerprint;
        # None: not known, as in the CLI). With it, a sign-in whose password
        # changed meanwhile writes no record, and records of an old password
        # (dead: the cookie check refuses them) go first at the caps.
        self.fingerprint = fingerprint
        # How long a write waits for sessions.json.lock (None: as long as it
        # takes, as the CLI does). The console passes LOCK_WAIT: its writes
        # run on the event loop's default executor, whose threads the
        # process waits for at exit, so none may wait unbounded.
        self.lock_wait = lock_wait
        self.max_age = max_age
        self.idle = min(idle, max_age)
        self._clock = clock  # None: time.time(), looked up at each call

    def now(self) -> int:
        return int(self._clock() if self._clock is not None else time.time())

    def expired(self, rec: Record, now: int) -> bool:
        return now - int(rec["created"]) >= self.max_age or now - int(rec["seen"]) >= self.idle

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
        if self.expired(rec, self.now()):
            return EXPIRED, key, None
        return OK, key, rec

    def for_user(self, user: str, fp: Optional[str] = None) -> List[Tuple[str, Record]]:
        """user's live sessions, the most recently active first. fp: the
        user's current password fingerprint; records of an older password
        (a set-password whose cleanup failed) are left out, since they can't
        sign in any more."""
        now = self.now()
        found = [(k, r) for k, r in self._load().items()
                 if r["u"] == user and not self.expired(r, now) and (fp is None or same(str(r["fp"]), fp))]
        found.sort(key=lambda kr: (int(kr[1]["seen"]), int(kr[1]["created"])), reverse=True)
        return found

    # -- writes (locked read-modify-write) ------------------------------------------
    def _update(self, fn: Callable[[Dict[str, Record]], object]):
        result = []

        def apply(doc):
            recs = records(doc)
            outcome = fn(recs)
            if isinstance(outcome, NoWrite):
                result.append(outcome.result)
                return UNCHANGED
            result.append(outcome)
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
            # Records of another password aren't deleted here, only ordered
            # first at the caps (dead ones aren't listed, and lapse by time).
            current: Dict[str, Optional[str]] = {}

            def live_fp(name: str) -> Optional[str]:
                if name not in current:
                    current[name] = self.fingerprint(name) if self.fingerprint is not None else None
                return current[name]

            if self.fingerprint is not None:
                now_fp = live_fp(user)
                if now_fp is None or not same(now_fp, fp):
                    raise Superseded()  # nothing written
            self._prune(recs, now)
            recs[key] = {"u": user, "fp": fp, "created": now, "seen": now,
                         "ip": clean_text(ip, IP_MAX), "ua": clean_text(ua, UA_MAX)}

            def dead(k: str) -> bool:
                if self.fingerprint is None:
                    return False
                cur = live_fp(recs[k]["u"])
                return cur is None or not same(cur, str(recs[k]["fp"]))

            # Dead records go first, then the least recently active.
            order = lambda k: (not dead(k), int(recs[k]["seen"]), int(recs[k]["created"]), k != key)  # noqa: E731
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
                return NoWrite(False)  # gone (signed out meanwhile): nothing to write
            if int(rec["seen"]) >= at:
                return NoWrite(True)  # recorded already (a request of the same second): no write
            rec["seen"] = at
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
                return NoWrite(False)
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
                return NoWrite(False)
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

    def delete_user_except(self, user: str, keep: Optional[str]) -> int:
        """Delete every record of user but `keep` (a record key: the session
        that made the change); how many were deleted."""
        def fn(recs):
            gone = [k for k, r in recs.items() if r["u"] == user and k != keep]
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
