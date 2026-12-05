"""Console users: scrypt password hashes and a login rate limiter."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional

from .store import Store, atomic_write

N, R, P = 2**15, 8, 1
MIN_PASSWORD = 12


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


# A fixed hash checked when the username is unknown, so a miss costs the same time as a hit.
_DUMMY = hash_password(os.urandom(16).hex())


class Users:
    def __init__(self, store: Store) -> None:
        self.path = store.dir / "users.json"

    def _load(self) -> Dict[str, str]:
        try:
            return json.loads(self.path.read_text()).get("users", {})
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def configured(self) -> bool:
        return bool(self._load())

    def set_password(self, username: str, password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"use at least {MIN_PASSWORD} characters")
        users = self._load()
        users[username] = hash_password(password)
        atomic_write(self.path, json.dumps({"users": users}, indent=2))

    def authenticate(self, username: str, password: str) -> bool:
        encoded = self._load().get(username)
        ok = verify_password(password, encoded or _DUMMY)
        return ok and encoded is not None

    def fingerprint(self, username: str) -> Optional[str]:
        """Changes when the password changes; stored in the session to revoke old ones."""
        encoded = self._load().get(username)
        if encoded is None:
            return None
        return hashlib.sha256(encoded.encode()).hexdigest()[:16]


class RateLimiter:
    """At most `limit` failed logins per key within `window` seconds."""

    def __init__(self, limit: int = 5, window: float = 900) -> None:
        self.limit = limit
        self.window = window
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> Deque[float]:
        q = self._hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, key: str) -> float:
        """Seconds until the next attempt is allowed (0 = allowed)."""
        now = time.monotonic()
        with self._lock:
            q = self._trim(key, now)
            if len(q) < self.limit:
                return 0
            return max(1.0, self.window - (now - q[0]))

    def fail(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._trim(key, now).append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
