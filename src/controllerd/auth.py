"""Console users: scrypt password hashes and the sign-in limits.

Stdlib only, and nothing here starts a thread or touches asyncio: the bare
CLI imports this module for set-password. The console's bounded hashing
(worker threads, waiters) lives in hashgate.py.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, Optional, Tuple, Union

from .config import canonical_ip
from .store import Store

N, R, P = 2**15, 8, 1
MIN_PASSWORD = 12
MAX_USERNAME = 64
MAX_PASSWORD = 1024


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, maxmem=64 * 1024 * 1024, dklen=32)
    return f"scrypt${N}${R}${P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, n, r, p, salt, digest = encoded.split("$")
        if algo != "scrypt":
            return False
        expected = base64.b64decode(digest)
        got = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
            maxmem=64 * 1024 * 1024, dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


def _fingerprint(encoded: str) -> str:
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


# A fixed hash checked when the username is unknown, so a miss costs the same time as a hit.
_DUMMY = hash_password(os.urandom(16).hex())


class Users:
    def __init__(self, store: Store) -> None:
        self.store = store

    def _load(self) -> Dict[str, str]:
        data = self.store.read("users.json", {})
        users = data.get("users", {}) if isinstance(data, dict) else {}
        return users if isinstance(users, dict) else {}

    def configured(self) -> bool:
        return bool(self._load())

    def set_password(self, username: str, password: str) -> None:
        if not username or len(username) > MAX_USERNAME:
            raise ValueError(f"use a username of 1-{MAX_USERNAME} characters")
        if len(password) < MIN_PASSWORD or len(password) > MAX_PASSWORD:
            raise ValueError(f"use {MIN_PASSWORD}-{MAX_PASSWORD} characters")
        encoded = hash_password(password)

        def fn(data):
            # Returned, so a document that wasn't an object ([] or null) is
            # replaced rather than written back unchanged.
            data = data if isinstance(data, dict) else {}
            if not isinstance(data.get("users"), dict):
                data["users"] = {}
            data["users"][username] = encoded
            return data

        # Locked read-modify-write, so concurrent changes can't undo each other.
        self.store.update("users.json", {}, fn)

    def authenticate(self, username: str, password: str) -> Optional[str]:
        """The fingerprint of the hash that matched, or None.

        The fingerprint comes from the hash actually verified, so a password
        change racing this login can't hand an old-password session the new one.
        """
        if len(username) > MAX_USERNAME or len(password) > MAX_PASSWORD:
            verify_password("x", _DUMMY)
            return None
        encoded = self._load().get(username)
        ok = verify_password(password, encoded or _DUMMY)
        return _fingerprint(encoded) if ok and encoded is not None else None

    def fingerprint(self, username: str) -> Optional[str]:
        """Changes when the password changes; stored in the session to revoke old ones."""
        encoded = self._load().get(username)
        return _fingerprint(encoded) if encoded is not None else None


# -- sign-in limits ------------------------------------------------------------------
#
# Attempts are counted per client key and per username key, in a sliding
# window, in memory per console process; the exact tables are saved to
# login_limits.json and read back at startup (save_limits/load_limits
# below), so a restart doesn't reset them. Fallback buckets aren't saved.
# Each kind has an exact table bounded at MAX_KEYS live keys; only expired
# entries are ever removed from it. A new identity that finds its exact
# table still full after pruning is counted in a fallback bucket instead
# (same limit and window): its IPv4 /24, its IPv6 /48 (or the configured
# prefix if shorter), or its username, addressed as HMAC(per-process random
# key, bucket label) modulo FALLBACK_SLOTS. The fallback can't fill up, so a
# full table never denies every new identity, and an outsider can't aim at a
# slot; unrelated identities can share one while the table is full.

CLIENT_LIMIT = 5  # attempts per client key
USER_LIMIT = 10  # attempts per username key (lowercased)
WINDOW = 900.0  # seconds
MAX_KEYS = 10_000  # live keys per exact table
FALLBACK_SLOTS = 4096  # fallback buckets per table
IPV6_PREFIX = 64  # default client network for IPv6 (CONTROLLERD_LOGIN_IPV6_PREFIX)
IPV4_FALLBACK_PREFIX = 24
IPV6_FALLBACK_PREFIX = 48

# Where an attempt was counted: ("exact", key) or ("fallback", slot number).
Slot = Tuple[str, Union[str, int]]


class RateLimiter:
    """At most `limit` attempts per key within `window` seconds, in an exact
    table of at most `max_keys` live keys plus `fallback_slots` fallback
    buckets (see above). Live entries are never evicted.

    The public methods take the lock; the `_`-methods expect the caller to
    hold it (LoginLimiter shares one lock between its two tables, so one
    reservation checks and records both at once)."""

    def __init__(self, limit: int = CLIENT_LIMIT, window: float = WINDOW, max_keys: int = MAX_KEYS,
                 fallback_slots: int = FALLBACK_SLOTS, *, lock: Optional[threading.Lock] = None,
                 secret: Optional[bytes] = None, clock: Callable[[], float] = time.monotonic) -> None:
        if limit < 1 or max_keys < 1 or fallback_slots < 1:
            raise ValueError("limit, max_keys and fallback_slots must be positive")
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self.fallback_slots = fallback_slots
        # Ordered by each key's latest attempt (moved to the end when one is
        # recorded), so pruning stops at the first live key.
        self._hits: "OrderedDict[str, Deque[float]]" = OrderedDict()
        self._fallback: Dict[int, Deque[float]] = {}
        self._secret = secret if secret is not None else os.urandom(32)
        self._lock = lock if lock is not None else threading.Lock()
        self._clock = clock

    # -- under the lock ------------------------------------------------------------
    def _table(self, slot: Slot) -> dict:
        return self._hits if slot[0] == "exact" else self._fallback

    def _queue(self, slot: Slot, now: float) -> Optional[Deque[float]]:
        """The slot's live attempts (expired ones dropped); None if none."""
        table = self._table(slot)
        q = table.get(slot[1])
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del table[slot[1]]
            return None
        return q

    def _prune(self, now: float) -> None:
        """Drop exact entries whose latest attempt has expired, oldest first,
        stopping at the first live one. Never a live entry. (A refund can
        leave an expired entry behind a live one; it goes when reached, or
        when its own key is next looked up.)"""
        while self._hits:
            key, q = next(iter(self._hits.items()))
            if q and now - q[-1] <= self.window:
                return
            del self._hits[key]

    def fallback_slot(self, label: str) -> int:
        digest = hmac.new(self._secret, label.encode("utf-8", "surrogatepass"), hashlib.sha256).digest()
        return int.from_bytes(digest[:8], "big") % self.fallback_slots

    def _resolve(self, key: str, label: Optional[str], now: float) -> Slot:
        """Where an attempt by `key` counts now: its exact entry if it has
        one or the table has room (after pruning), else its fallback bucket
        (`label`'s, or the key's own when no label is given).

        A fallback bucket that still holds live attempts keeps its identities
        even once the exact table has room again: moving to a fresh exact
        entry would forget attempts that are still inside the window (5 used
        in the bucket, then 5 more in a new exact entry)."""
        if self._queue(("exact", key), now) is not None:
            return ("exact", key)
        fallback: Slot = ("fallback", self.fallback_slot(label if label is not None else key))
        if self._queue(fallback, now) is not None:
            return fallback
        if len(self._hits) >= self.max_keys:
            self._prune(now)
        if len(self._hits) < self.max_keys:
            return ("exact", key)
        return fallback

    def _wait(self, slot: Slot, now: float) -> float:
        q = self._queue(slot, now)
        if q is None or len(q) < self.limit:
            return 0
        return max(1.0, self.window - (now - q[len(q) - self.limit]))

    def _record(self, slot: Slot, now: float) -> None:
        table = self._table(slot)
        q = table.get(slot[1])
        if q is None:
            q = table[slot[1]] = deque()
        q.append(now)
        if slot[0] == "exact":
            self._hits.move_to_end(slot[1])

    def _refund(self, slot: Slot, at: float) -> None:
        """Take back one attempt recorded at `at`, if it is still there."""
        table = self._table(slot)
        q = table.get(slot[1])
        if q is None:
            return
        try:
            q.remove(at)
        except ValueError:  # expired, or cleared by a success since
            return
        if not q:
            del table[slot[1]]

    def _clear(self, slot: Slot, at: float) -> None:
        """After a success: an exact key is cleared; a fallback bucket is
        shared with other identities, so only this attempt is taken back."""
        if slot[0] == "exact":
            self._hits.pop(slot[1], None)
        else:
            self._refund(slot, at)

    # -- public (takes the lock) -------------------------------------------------------
    def blocked(self, key: str, label: Optional[str] = None) -> float:
        """Seconds until the next attempt is allowed (0 = allowed). Records nothing."""
        now = self._clock()
        with self._lock:
            return self._wait(self._resolve(key, label, now), now)

    def reserve(self, key: str, label: Optional[str] = None) -> float:
        """Count an attempt now. Returns the wait (and records nothing) if over the limit."""
        now = self._clock()
        with self._lock:
            slot = self._resolve(key, label, now)
            wait = self._wait(slot, now)
            if not wait:
                self._record(slot, now)
            return wait

    def fail(self, key: str) -> None:
        self.reserve(key)

    def reset(self, key: str) -> None:
        """Forget an exact key's attempts."""
        with self._lock:
            self._hits.pop(key, None)

    def fallback_count(self) -> int:
        """Fallback buckets holding attempts."""
        with self._lock:
            return len(self._fallback)

    def __len__(self) -> int:
        """Keys in the exact table."""
        return len(self._hits)


@dataclass(frozen=True)
class Identity:
    """What an attempt is counted under: the exact key, and the label of the
    fallback bucket it falls back to while the exact table is full."""

    key: str
    label: str


@dataclass
class Reservation:
    """The keys one sign-in was counted under, and when: carried to the
    success (clear) or the refund, never recomputed (the tables may have
    changed meanwhile)."""

    client: Slot
    user: Optional[Slot]
    at: float
    settled: bool = False


def client_identity(address: str, ipv6_prefix: int = IPV6_PREFIX) -> Identity:
    """IPv4 (and IPv4-mapped IPv6): the address, falling back to its /24.
    IPv6: its /ipv6_prefix network, falling back to its /48 (or to the
    prefix's network if that is shorter). Anything else (no peer address)
    is keyed as given."""
    ip = canonical_ip(address)
    if ip is None:
        return Identity("ip:" + address, "ip:" + address)
    if isinstance(ip, ipaddress.IPv4Address):
        return Identity(f"ip:{ip}", f"ip:{ipaddress.ip_network((ip, IPV4_FALLBACK_PREFIX), strict=False)}")
    net = ipaddress.ip_network((ip, ipv6_prefix), strict=False)
    wide = ipaddress.ip_network((ip, min(IPV6_FALLBACK_PREFIX, ipv6_prefix)), strict=False)
    return Identity(f"ip:{net}", f"ip:{wide}")


def user_identity(username: str) -> Optional[Identity]:
    """The username lowercased (sign-in itself stays case-sensitive); None
    for a username too long to exist (never counted, never signs in)."""
    if len(username) > MAX_USERNAME:
        return None
    key = "user:" + username.lower()
    return Identity(key, key)


class LoginLimiter:
    """The client and username limits of one console, under one lock."""

    def __init__(self, ipv6_prefix: int = IPV6_PREFIX, client_limit: int = CLIENT_LIMIT,
                 user_limit: int = USER_LIMIT, window: float = WINDOW, max_keys: int = MAX_KEYS,
                 fallback_slots: int = FALLBACK_SLOTS, clock: Callable[[], float] = time.monotonic) -> None:
        self.ipv6_prefix = ipv6_prefix
        self.window = window
        self._lock = threading.Lock()
        self._clock = clock
        self.clients = RateLimiter(client_limit, window, max_keys, fallback_slots, lock=self._lock, clock=clock)
        self.users = RateLimiter(user_limit, window, max_keys, fallback_slots, lock=self._lock, clock=clock)
        # Persistence (login_limits.json): a change counter bumped under the
        # lock whenever the tables change, the last one saved, and the unlock
        # requests already applied (by identity, bounded).
        self._changes = 0
        self._saved = 0
        self._applied: "OrderedDict[tuple, None]" = OrderedDict()

    def client(self, address: str) -> Identity:
        return client_identity(address, self.ipv6_prefix)

    @staticmethod
    def user(username: str) -> Optional[Identity]:
        return user_identity(username)

    def blocked(self, client: Identity) -> float:
        """Seconds the client must wait (0 = it may try). Records nothing."""
        return self.clients.blocked(client.key, client.label)

    def reserve(self, client: Identity, user: Optional[Identity]) -> Tuple[float, Optional[Reservation]]:
        """One attempt, counted against both keys at once. If either is over
        its limit nothing is recorded and (the wait, None) is returned;
        otherwise both are recorded and (0, the reservation) is returned."""
        now = self._clock()
        with self._lock:
            c = self.clients._resolve(client.key, client.label, now)
            u = self.users._resolve(user.key, user.label, now) if user is not None else None
            wait = max(self.clients._wait(c, now), self.users._wait(u, now) if u is not None else 0)
            if wait:
                return wait, None
            self.clients._record(c, now)
            if u is not None:
                self.users._record(u, now)
            self._changes += 1
            return 0, Reservation(c, u, now)

    def succeeded(self, res: Reservation) -> None:
        """A successful sign-in clears the keys it was counted under."""
        with self._lock:
            if res.settled:
                return
            res.settled = True
            self.clients._clear(res.client, res.at)
            if res.user is not None:
                self.users._clear(res.user, res.at)
            self._changes += 1

    def refund(self, res: Reservation) -> None:
        """Give back exactly the attempts this reservation recorded (its
        password was never checked)."""
        with self._lock:
            if res.settled:
                return
            res.settled = True
            self.clients._refund(res.client, res.at)
            if res.user is not None:
                self.users._refund(res.user, res.at)
            self._changes += 1

    # -- persistence (login_limits.json; see save_limits/load_limits) -------------
    def dirty(self) -> bool:
        with self._lock:
            return self._changes != self._saved

    def mark_saved(self, generation: int) -> None:
        with self._lock:
            self._saved = max(self._saved, generation)

    def export(self, wall_now: float) -> Tuple[int, dict]:
        """(change generation, {"clients": {key: [wall times]}, "users": ...}):
        the exact tables' live attempts, as wall-clock times. Taken under the
        lock; nothing is written here."""
        now = self._clock()
        with self._lock:
            tables = {}
            for name, limiter in (("clients", self.clients), ("users", self.users)):
                out = {}
                for key, q in limiter._hits.items():
                    times = [round(wall_now - (now - t), 3) for t in q if now - t <= limiter.window]
                    if times:
                        out[key] = times
                tables[name] = out
            return self._changes, tables

    def restore(self, tables: dict, wall_now: float) -> int:
        """Lay saved attempts (wall-clock times, as export() gives them) into
        the exact tables, converted to this limiter's clock. Times outside
        the window are dropped; a time in the future (a clock set back since
        the save) counts as now, so it is kept, not lost. At most the newest
        max_keys keys per table (by their latest attempt) and the newest
        `limit` attempts per key are kept. Returns the keys restored."""
        now = self._clock()
        restored = 0
        with self._lock:
            for name, limiter in (("clients", self.clients), ("users", self.users)):
                entries = []
                for key, times in (tables.get(name) or {}).items():
                    live = sorted(now - (wall_now - min(t, wall_now)) for t in times
                                  if wall_now - min(t, wall_now) <= limiter.window)
                    if live:
                        old = limiter._hits.get(key)
                        if old:
                            live = sorted([*old, *live])
                        entries.append((live[-1], key, live[-limiter.limit:]))
                entries.sort()
                for _latest, key, live in entries[-limiter.max_keys:]:
                    limiter._hits.pop(key, None)
                    limiter._hits[key] = deque(live)
                    restored += 1
                # A table already holding keys (restore after start) stays
                # bounded: its oldest entries go first.
                while len(limiter._hits) > limiter.max_keys:
                    limiter._hits.popitem(last=False)
        return restored

    def apply_unlocks(self, entries) -> int:
        """Apply unlock requests (controllerd unlock) not applied before:
        "user"/"client" forget that exact key's attempts, "all" forgets every
        attempt, fallback buckets included. Returns how many were new.

        entries is every request waiting in the file (both callers pass the
        whole list). What this console applied is remembered exactly while
        the request still waits there (a failed save leaves it), and
        forgotten once it is gone: ids are random, so a request that left
        the file never comes back. That bounds the memory by the file's own
        cap (UNLOCKS_MAX) without ever forgetting a request still waiting,
        which would apply it again over newer attempts."""
        applied = 0
        idents = [(e["kind"], e["key"], e["at"], e.get("id", "")) for e in entries]
        with self._lock:
            waiting = set(idents)
            for ident in [i for i in self._applied if i not in waiting]:
                del self._applied[ident]
            for entry, ident in zip(entries, idents):
                if ident in self._applied:
                    continue
                self._applied[ident] = None
                applied += 1
                if entry["kind"] == "all":
                    for limiter in (self.clients, self.users):
                        limiter._hits.clear()
                        limiter._fallback.clear()
                elif entry["kind"] == "user":
                    self.users._hits.pop(entry["key"], None)
                else:
                    self.clients._hits.pop(entry["key"], None)
            if applied:
                self._changes += 1
        return applied


# -- login_limits.json --------------------------------------------------------------
#
# {"version": 1, "saved": unix time, "clients": {key: [unix times]},
#  "users": {key: [unix times]}, "cleared": [{"kind", "key", "at", "id"}]}
#
# The exact tables only: fallback buckets are addressed by a per-process
# random key, so they mean nothing to the next process and aren't saved.
# "cleared" holds unlock requests (controllerd unlock) the console hasn't
# applied yet; it applies them (startup, then its saver every SAVE_EVERY
# seconds) and drops them from the file.

LIMITS_FILE = "login_limits.json"
SAVE_EVERY = 5.0  # seconds between the saver's looks at the limits
UNLOCKS_MAX = 100  # unlock requests kept waiting in the file
_KEY_MAX = 256  # characters of a saved key (longer ones are skipped)
_TIMES_MAX = 64  # attempts read per saved key
UNLOCK_KINDS = ("user", "client", "all")


# The latest unix time login_limits.json may carry (year 2242). Checked
# before math.isfinite, which raises OverflowError on a huge int.
MAX_TIME = 2 ** 33


def _number(value) -> bool:
    """A time as saved: a finite int or float in 0..MAX_TIME (a bool or a
    huge int is malformed, never an exception)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return 0 <= value <= MAX_TIME


def saved_tables(doc) -> dict:
    """The well-formed tables of a login_limits.json document (any value):
    {"clients": {key: [times]}, "users": {...}}; malformed parts skipped."""
    out = {"clients": {}, "users": {}}
    if not isinstance(doc, dict):
        return out
    for name in out:
        table = doc.get(name)
        if not isinstance(table, dict):
            continue
        for key, times in table.items():
            if not isinstance(key, str) or not key or len(key) > _KEY_MAX or not isinstance(times, list):
                continue
            good = [float(t) for t in times[-_TIMES_MAX:] if _number(t)]
            if good:
                out[name][key] = good
    return out


def saved_unlocks(doc) -> list:
    """The well-formed unlock requests of a login_limits.json document."""
    raw = doc.get("cleared") if isinstance(doc, dict) else None
    if not isinstance(raw, list):
        return []
    out = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        kind, key, at, ident = entry.get("kind"), entry.get("key", ""), entry.get("at"), entry.get("id", "")
        if kind not in UNLOCK_KINDS or not isinstance(key, str) or len(key) > _KEY_MAX or not _number(at):
            continue
        if kind != "all" and not key:
            continue
        out.append({"kind": kind, "key": key if kind != "all" else "", "at": float(at),
                    "id": ident if isinstance(ident, str) else ""})
    return out


def load_limits(limiter: LoginLimiter, doc, wall_now: float) -> Tuple[int, int]:
    """Startup: the saved attempts and the pending unlock requests of doc
    (store.read's answer) into limiter. Returns (keys restored, unlocks
    applied). Applied unlocks leave the limiter dirty, so the saver's first
    look drops them from the file."""
    restored = limiter.restore(saved_tables(doc), wall_now)
    unlocks = limiter.apply_unlocks(saved_unlocks(doc))
    return restored, unlocks


def save_limits(store: Store, limiter: LoginLimiter, wall: Callable[[], float] = time.time) -> bool:
    """One look by the saver (its thread, never the event loop): when the
    limiter changed or unlock requests wait in the file, a locked
    read-modify-write of login_limits.json applies the waiting requests,
    drops them, and writes the limiter's tables (exported under its lock,
    written outside it). Returns whether it wrote. Raises what the Store
    raises (the caller logs it and tries again next time)."""
    if not limiter.dirty() and not saved_unlocks(store.read(LIMITS_FILE, None)):
        return False
    generation = []

    def fn(doc):
        limiter.apply_unlocks(saved_unlocks(doc))
        now = wall()
        gen, tables = limiter.export(now)
        generation.append(gen)
        return {"version": 1, "saved": round(now, 3), "clients": tables["clients"], "users": tables["users"],
                "cleared": []}

    store.update(LIMITS_FILE, {}, fn)
    limiter.mark_saved(generation[0])
    return True


def unlock_key(kind: str, value: str, ipv6_prefix: int = IPV6_PREFIX) -> str:
    """The limiter key an unlock request names, normalized as the limiter
    keys attempts: a username lowercased, an IPv4 address (IPv4-mapped IPv6
    included) as itself, an IPv6 address as its /ipv6_prefix network.
    ValueError for anything else."""
    if kind == "all":
        return ""
    if kind == "user":
        ident = user_identity(value)
        if ident is None or not value:
            raise ValueError(f"a username has 1-{MAX_USERNAME} characters")
        return ident.key
    if kind == "client":
        if canonical_ip(value.strip()) is None:
            raise ValueError("not an IP address")
        return client_identity(value.strip(), ipv6_prefix).key
    raise ValueError(f"unknown kind {kind!r}")


class UnlockQueueFull(Exception):
    """UNLOCKS_MAX unlock requests already wait for the console to apply
    them (it isn't running, or can't save): nothing was recorded."""

    def __init__(self, waiting: int) -> None:
        super().__init__(f"{waiting} unlock requests are already waiting")
        self.waiting = waiting


def request_unlock(store: Store, kind: str, key: str, at: Optional[float] = None) -> None:
    """Record an unlock request in login_limits.json (locked
    read-modify-write): a running console applies it at its saver's next
    look, a stopped one when it starts. The named key's saved attempts (all
    of them, for "all") are dropped from the file too."""
    entry = {"kind": kind, "key": key if kind != "all" else "", "at": time.time() if at is None else at,
             "id": os.urandom(8).hex()}

    def fn(doc):
        doc = doc if isinstance(doc, dict) else {}
        if kind == "all":
            pending = [entry]  # forgets everything: subsumes every request before it
        else:
            # A repeat of a waiting request replaces it (applying it twice
            # does the same as once).
            pending = [e for e in saved_unlocks(doc) if (e["kind"], e["key"]) != (kind, entry["key"])]
            if len(pending) >= UNLOCKS_MAX:
                # Never drop a waiting request to make room: its command
                # already said it was recorded.
                raise UnlockQueueFull(len(pending))
            pending.append(entry)
        doc["cleared"] = pending
        for name, match in (("users", kind == "user"), ("clients", kind == "client")):
            table = doc.get(name)
            if not isinstance(table, dict):
                continue
            if kind == "all":
                doc[name] = {}
            elif match:
                table.pop(key, None)
        return doc

    store.update(LIMITS_FILE, {}, fn)
