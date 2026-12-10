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
# window, in memory (a restart resets them; they hold per console process).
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
        self._lock = threading.Lock()
        self._clock = clock
        self.clients = RateLimiter(client_limit, window, max_keys, fallback_slots, lock=self._lock, clock=clock)
        self.users = RateLimiter(user_limit, window, max_keys, fallback_slots, lock=self._lock, clock=clock)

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
