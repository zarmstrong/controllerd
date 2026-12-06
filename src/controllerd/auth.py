"""Console users: scrypt password hashes and a login rate limiter."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from collections import deque
from typing import Deque, Dict, Optional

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


class RateLimiter:
    """At most `limit` login attempts per key within `window` seconds.

    Attempts are reserved before the password is checked, so concurrent
    requests can't all slip under the limit; a successful login clears its key.
    """

    def __init__(self, limit: int = 5, window: float = 900, max_keys: int = 10000) -> None:
        self.limit = limit
        self.window = window
        self.max_keys = max_keys
        self._hits: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> Optional[Deque[float]]:
        q = self._hits.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self._hits[key]
            return None
        return q

    def _prune(self, now: float) -> None:
        for key in list(self._hits):
            self._trim(key, now)
        # Still too many live keys: forget the oldest ones.
        if len(self._hits) >= self.max_keys:
            for key in sorted(self._hits, key=lambda k: self._hits[k][-1])[: len(self._hits) - self.max_keys + 1]:
                del self._hits[key]

    def _wait(self, q: Optional[Deque[float]], now: float) -> float:
        if q is None or len(q) < self.limit:
            return 0
        return max(1.0, self.window - (now - q[0]))

    def blocked(self, key: str) -> float:
        """Seconds until the next attempt is allowed (0 = allowed). Records nothing."""
        now = time.monotonic()
        with self._lock:
            return self._wait(self._trim(key, now), now)

    def reserve(self, key: str) -> float:
        """Count an attempt now. Returns the wait (and records nothing) if over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._trim(key, now)
            wait = self._wait(q, now)
            if wait:
                return wait
            if q is None:
                if len(self._hits) >= self.max_keys:
                    self._prune(now)
                q = self._hits[key] = deque()
            q.append(now)
            return 0

    def fail(self, key: str) -> None:
        self.reserve(key)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def __len__(self) -> int:
        return len(self._hits)
