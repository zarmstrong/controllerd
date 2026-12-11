"""Two-factor sign-in: RFC 6238 time-based codes and one-time recovery codes
(stdlib only: the bare CLI imports it for `controllerd totp`; no threads or
asyncio here).

Codes: HMAC-SHA1, 6 digits, 30-second steps; the current step and one on
each side are accepted. A secret is 160 random bits, base32 without padding
(shown in groups of 4). Each user's last accepted step is stored, and a code
whose step is at or before it is refused: a code works once, and an older one
never works after a newer one did.

Recovery codes: RECOVERY_COUNT one-time codes of RECOVERY_LEN characters from
an alphabet without look-alikes, shown as `xxxxx-xxxxx` and accepted with or
without the dash, in any case. Only the SHA-256 (hex) of the normalized code
is stored; a used one is removed.

`totp.json` in the data directory, through the Store only:

    {"users": {name: {"secret": base32, "last_step": int,
                      "recovery": [sha256 hex, ...], "enabled_at": unix time}}}

Fail closed: a missing file means nobody has two-factor sign-in; a file
that is there but can't be read, isn't JSON, or isn't an object with a
"users" object is Unreadable (every sign-in that needs it is refused); a
malformed entry is MALFORMED for that user (the user's sign-in is refused
until it is fixed from the CLI). Writes keep every other user's entry as it
was, malformed ones included: a write never turns anyone's two-factor
sign-in off by dropping an entry it couldn't read.

An enrolment in progress is never stored here: the console keeps the new
secret in the signed session cookie until a code confirms it, and the CLI
keeps it in memory.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import json
import re
import secrets
import struct
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from . import storage
from .store import Busy

FILE = "totp.json"
STEP = 30  # seconds
DIGITS = 6
SKEW = 1  # steps accepted on each side of the current one
SECRET_BYTES = 20  # 160 bits
RECOVERY_COUNT = 10
RECOVERY_LEN = 10
RECOVERY_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"  # no 0/o, 1/l/i
ISSUER = "controllerd"
MAX_FILE = 1024 * 1024  # bytes of totp.json read; a larger file is unreadable
MAX_RECOVERY = 100  # recovery hashes an entry may hold
MAX_CODE = 64  # characters of a typed code looked at
LOCK_WAIT = 10.0  # seconds a write waits for totp.json.lock

# A user's two-factor state.
NONE, ON, MALFORMED = "none", "on", "malformed"

_B32 = re.compile(r"[A-Z2-7]{16,128}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class Unreadable(Exception):
    """totp.json is there but can't be used (not readable, not JSON, not an
    object with a "users" object, too large, or its lock is held): every
    sign-in that needs it is refused. The message names why, never contents."""


class Damaged(Exception):
    """The user's entry is malformed: fix it from the CLI (disable, then enable)."""


class NotEnabled(Exception):
    """The user has no two-factor sign-in."""


class Exists(Exception):
    """The user has two-factor sign-in already (enable without replace)."""


# -- codes ------------------------------------------------------------------------------

def new_secret() -> str:
    """A new random secret: 160 bits, base32 without padding (32 characters)."""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def secret_key(secret) -> Optional[bytes]:
    """The key bytes of a base32 secret (any case, spaces ignored, no
    padding needed); None if it isn't one of at least 80 bits."""
    if not isinstance(secret, str):
        return None
    text = "".join(secret.split()).upper()
    if not _B32.match(text):
        return None
    try:
        key = base64.b32decode(text + "=" * (-len(text) % 8))
    except (ValueError, TypeError):
        return None
    return key if len(key) >= 10 else None


def grouped(secret: str) -> str:
    """The secret in groups of 4, as people type it."""
    return " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))


def hotp(key: bytes, counter: int, digits: int = DIGITS) -> str:
    """RFC 4226 HOTP (HMAC-SHA1, dynamic truncation, value mod 10^digits)."""
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def step_at(t: float) -> int:
    return int(t // STEP)


def code_at(secret: str, t: float, digits: int = DIGITS) -> str:
    """The code for time t (tests, the CLI's own check)."""
    key = secret_key(secret)
    if key is None:
        raise ValueError("not a base32 secret")
    return hotp(key, step_at(t), digits)


def otpauth_uri(username: str, secret: str) -> str:
    """otpauth://totp/controllerd:NAME?secret=...&issuer=controllerd"""
    label = urllib.parse.quote(f"{ISSUER}:{username}", safe=":")
    return f"otpauth://totp/{label}?secret={secret}&issuer={ISSUER}"


def digits_of(code) -> Optional[str]:
    """A typed authenticator code (spaces allowed, as apps show it), or None."""
    if not isinstance(code, str) or len(code) > MAX_CODE:
        return None
    text = "".join(code.split())
    return text if len(text) == DIGITS and text.isascii() and text.isdigit() else None


def matching_step(secret: str, code: str, now: float, last_step: int) -> Optional[int]:
    """The step (current one, or one on either side) whose code is `code`
    and that is after last_step; None otherwise. Every candidate is
    compared, in constant time."""
    key = secret_key(secret)
    typed = digits_of(code)
    if key is None or typed is None:
        return None
    found = None
    current = step_at(now)
    for step in range(current - SKEW, current + SKEW + 1):
        if step < 0:
            continue
        same = hmac.compare_digest(hotp(key, step).encode("ascii"), typed.encode("ascii"))
        if same and step > last_step:
            found = step if found is None else max(found, step)
    return found


def new_recovery_codes(count: int = RECOVERY_COUNT) -> List[str]:
    """New recovery codes as shown: xxxxx-xxxxx."""
    out = []
    for _ in range(count):
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_LEN))
        out.append(f"{raw[:5]}-{raw[5:]}")
    return out


def normalize_recovery(code) -> Optional[str]:
    """A typed recovery code as stored (lowercase, no dash or spaces), or None."""
    if not isinstance(code, str) or len(code) > MAX_CODE:
        return None
    text = "".join(code.split()).replace("-", "").lower()
    if len(text) != RECOVERY_LEN or any(ch not in RECOVERY_ALPHABET for ch in text):
        return None
    return text


def recovery_hash(code: str) -> str:
    """The stored form of a recovery code (normalized first)."""
    norm = normalize_recovery(code)
    if norm is None:
        raise ValueError("not a recovery code")
    return hashlib.sha256(norm.encode("ascii")).hexdigest()


# -- totp.json --------------------------------------------------------------------------

def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def entry_of(raw) -> Optional[dict]:
    """A well-formed entry, normalized; None for anything else."""
    if not isinstance(raw, dict):
        return None
    secret, last, rec, at = raw.get("secret"), raw.get("last_step"), raw.get("recovery"), raw.get("enabled_at")
    if secret_key(secret) is None or not _is_int(last) or last < 0 or not _is_int(at):
        return None
    if not isinstance(rec, list) or len(rec) > MAX_RECOVERY or not all(isinstance(h, str) and _HEX64.match(h) for h in rec):
        return None
    return {"secret": "".join(secret.split()).upper(), "last_step": last, "recovery": list(rec), "enabled_at": at}


def read_doc(store) -> dict:
    """totp.json as a document ({} when missing). Raises Unreadable (fail
    closed) for anything that isn't an object with a "users" object.
    storage.StorageError (an unsafe entry) is raised as it is."""
    try:
        raw = store.read_bytes(FILE, MAX_FILE)
    except storage.StorageError:
        raise
    except OSError as exc:
        raise Unreadable(f"{FILE} can't be read ({errno.errorcode.get(exc.errno or 0, type(exc).__name__)})") from None
    if raw is None:
        return {}
    if len(raw) > MAX_FILE:
        raise Unreadable(f"{FILE} is larger than {MAX_FILE} bytes")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Unreadable(f"{FILE} is not valid JSON") from None
    if not isinstance(doc, dict):
        raise Unreadable(f"{FILE} is not a JSON object")
    users = doc.get("users", {})
    if not isinstance(users, dict):
        raise Unreadable(f'{FILE} has no "users" object')
    return doc


def users_of(doc: dict) -> dict:
    return doc.get("users", {}) if doc else {}


def state(store, user: str) -> Tuple[str, Optional[dict]]:
    """(NONE, None), (ON, entry) or (MALFORMED, None) for user. Raises
    Unreadable (and storage.StorageError) as read_doc."""
    raw = users_of(read_doc(store)).get(user)
    if raw is None:
        return NONE, None
    entry = entry_of(raw)
    return (ON, entry) if entry is not None else (MALFORMED, None)


def status(store) -> Dict[str, Tuple[str, int, Optional[int]]]:
    """Every user with an entry: (ON or MALFORMED, recovery codes left,
    enabled_at). Never the secrets."""
    out = {}
    for name, raw in users_of(read_doc(store)).items():
        if not isinstance(name, str):
            continue
        entry = entry_of(raw)
        out[name] = (ON, len(entry["recovery"]), entry["enabled_at"]) if entry else (MALFORMED, 0, None)
    return out


def _update(store, fn: Callable[[dict], Tuple[bool, object]]):
    """A locked read-modify-write of totp.json: fn(users) mutates the users
    object in place and returns (changed, result); the file is written only
    when it changed, and never when it can't be read (Unreadable)."""
    try:
        with store.lock(FILE, timeout=LOCK_WAIT):
            doc = dict(read_doc(store))
            users = dict(users_of(doc))
            changed, result = fn(users)
            if changed:
                doc["users"] = users
                store.write(FILE, doc)
            return result
    except Busy:  # only the lock's wait raises it
        raise Unreadable(f"{FILE}.lock is held by another process") from None


@dataclass
class Check:
    """What verify() found. state: NONE, ON or MALFORMED (Unreadable is
    raised). ok: the code was accepted (and consumed); kind: "totp" or
    "recovery"; left: recovery codes left."""

    state: str
    ok: bool = False
    kind: str = ""
    left: int = 0


def verify(store, user: str, code: str, now: Optional[float] = None) -> Check:
    """Check user's code and consume it, in one locked update: an
    authenticator code moves last_step to its step, a recovery code is
    removed. Two concurrent checks of one code can't both pass."""
    at = time.time() if now is None else now

    def fn(users):
        raw = users.get(user)
        if raw is None:
            return False, Check(NONE)
        entry = entry_of(raw)
        if entry is None:
            return False, Check(MALFORMED)
        left = len(entry["recovery"])
        if digits_of(code) is not None:
            step = matching_step(entry["secret"], code, at, entry["last_step"])
            if step is None:
                return False, Check(ON, left=left)
            users[user] = dict(raw, last_step=step)
            return True, Check(ON, True, "totp", left)
        norm = normalize_recovery(code)
        if norm is None:
            return False, Check(ON, left=left)
        wanted = hashlib.sha256(norm.encode("ascii")).hexdigest().encode("ascii")
        hit = -1
        for i, stored in enumerate(entry["recovery"]):  # every one compared, in constant time
            if hmac.compare_digest(stored.encode("ascii"), wanted) and hit < 0:
                hit = i
        if hit < 0:
            return False, Check(ON, left=left)
        kept = entry["recovery"][:hit] + entry["recovery"][hit + 1:]
        users[user] = dict(raw, recovery=kept)
        return True, Check(ON, True, "recovery", len(kept))

    return _update(store, fn)


def enable(store, user: str, secret: str, step: int, replace: bool = False,
           now: Optional[float] = None) -> Tuple[List[str], bool]:
    """Store a secret a code has just confirmed (step: that code's step, the
    new last_step) with new recovery codes. Returns (the recovery codes as
    shown, whether an entry was replaced). Raises Exists if user has one
    (valid or not) and replace is off."""
    if secret_key(secret) is None:
        raise ValueError("not a base32 secret")
    codes = new_recovery_codes()
    at = int(time.time() if now is None else now)

    def fn(users):
        had = user in users
        if had and not replace:
            raise Exists(user)
        users[user] = {"secret": "".join(secret.split()).upper(), "last_step": int(step),
                       "recovery": [recovery_hash(c) for c in codes], "enabled_at": at}
        return True, had

    replaced = _update(store, fn)
    return codes, bool(replaced)


def disable(store, user: str) -> bool:
    """Remove user's entry (a malformed one too); False if there was none."""
    def fn(users):
        if user not in users:
            return False, False
        del users[user]
        return True, True

    return bool(_update(store, fn))


def replace_recovery(store, user: str) -> List[str]:
    """New recovery codes for user (the old ones stop working). Raises
    NotEnabled or Damaged."""
    codes = new_recovery_codes()

    def fn(users):
        raw = users.get(user)
        if raw is None:
            raise NotEnabled(user)
        if entry_of(raw) is None:
            raise Damaged(user)
        users[user] = dict(raw, recovery=[recovery_hash(c) for c in codes])
        return True, None

    _update(store, fn)
    return codes


__all__ = ["Check", "Damaged", "Exists", "FILE", "MALFORMED", "NONE", "NotEnabled", "ON", "Unreadable",
           "code_at", "digits_of", "disable", "enable", "entry_of", "grouped", "hotp", "matching_step",
           "new_recovery_codes", "new_secret", "normalize_recovery", "otpauth_uri", "read_doc",
           "recovery_hash", "replace_recovery", "secret_key", "state", "status", "step_at", "verify"]
