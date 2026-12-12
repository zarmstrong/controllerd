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
                      "recovery": [sha256 hex, ...], "enabled_at": unix time,
                      "completed": [[sha256 hex, unix time], ...]}}}

"completed" (optional): the console's pending sign-ins (the code page's
marker, after the password) this entry completed, as the SHA-256 of the
marker's id and the time the marker was issued; recorded in the same
locked update that accepts the code, and kept while the marker could still
be used (PENDING_MAX_AGE). A marker already there is refused, so a copied
cookie never completes a sign-in twice, across restarts too.

Fail closed: only a MISSING file means nobody has two-factor sign-in. A
file that is there but can't be read, isn't JSON, or isn't an object with a
"users" object ({} included: every write here stores "users") is
Unreadable (every sign-in that needs it is refused, and the CLI changes
nothing). Only a user with no key under "users" has no two-factor sign-in:
any value under the user's key that isn't a well-formed entry (null, a
list, a string, a number, an object with missing or wrong fields, a time
outside 0..MAX_TIME) is MALFORMED for every reader (sign-in, the code step,
Settings, the CLI), and the user's sign-in is refused until it is fixed
from the CLI. Writes keep every other user's entry as it was, malformed
ones included: a write never turns anyone's two-factor sign-in off by
dropping an entry it couldn't read. A write whose file would be larger than
MAX_FILE (which every reader refuses) writes nothing and raises TooLarge.

Changing a user's two-factor sign-in (enable, replace, disable) writes
totp.json FIRST and ends the user's sessions SECOND, on every path (the
CLI's and the console's). The console relies on that order: a sign-in
records its session, then reads this file again and withdraws the session
if the state isn't the one it decided on (ident()); so either the change's
session delete removes the new record, or the re-read sees the change.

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
from .sessions import MAX_TIME
from .store import Busy, dumps
from .store import TooLarge as TooLargeFile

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
PENDING_MAX_AGE = 300  # seconds a console sign-in's code page (its pending marker) lasts
MAX_COMPLETED = 128  # completed pending sign-ins an entry remembers (each for PENDING_MAX_AGE)
MAX_STEP = MAX_TIME // STEP  # a last_step past it is malformed

# A user's two-factor state.
NONE, ON, MALFORMED = "none", "on", "malformed"

_B32 = re.compile(r"[A-Z2-7]{16,128}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class Unreadable(Exception):
    """totp.json is there but can't be used (not readable, not JSON, not an
    object with a "users" object, too large, or its lock is held): every
    sign-in that needs it is refused. The message names why, never contents."""


class TooLarge(Unreadable):
    """A write would make totp.json larger than MAX_FILE (which every reader
    refuses): nothing was written. Too many users with two-factor sign-in."""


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


def _is_time(value) -> bool:
    """A saved unix time: an int in 0..MAX_TIME (sessions.MAX_TIME). A bool
    or a huge int is malformed, never an exception, and every accepted one
    formats as a date."""
    return _is_int(value) and 0 <= value <= MAX_TIME


def _completed_of(raw) -> Optional[list]:
    """An entry's "completed" list (missing: empty), or None if malformed."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_COMPLETED:
        return None
    out = []
    for item in raw:
        if not (isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and _HEX64.match(item[0])
                and _is_time(item[1])):
            return None
        out.append([item[0], item[1]])
    return out


def entry_of(raw) -> Optional[dict]:
    """A well-formed entry, normalized; None for anything else."""
    if not isinstance(raw, dict):
        return None
    secret, last, rec, at = raw.get("secret"), raw.get("last_step"), raw.get("recovery"), raw.get("enabled_at")
    if secret_key(secret) is None or not _is_int(last) or not 0 <= last <= MAX_STEP or not _is_time(at):
        return None
    if not isinstance(rec, list) or len(rec) > MAX_RECOVERY or not all(isinstance(h, str) and _HEX64.match(h) for h in rec):
        return None
    completed = _completed_of(raw.get("completed"))
    if completed is None:
        return None
    return {"secret": "".join(secret.split()).upper(), "last_step": last, "recovery": list(rec), "enabled_at": at,
            "completed": completed}


def read_doc(store) -> dict:
    """totp.json as a document ({"users": {}} when the file is missing).
    Raises Unreadable (fail closed) for anything that isn't an object with
    a "users" object, {} and an object without "users" included (every
    write here stores "users", so that is damage, never "nobody").
    storage.StorageError (an unsafe entry) is raised as it is."""
    try:
        raw = store.read_bytes(FILE, MAX_FILE)
    except TooLargeFile as exc:  # a StorageError, but damage here: fail closed
        raise Unreadable(f"{FILE} is larger than {MAX_FILE} bytes ({exc.size} bytes)") from None
    except storage.StorageError:
        raise
    except OSError as exc:
        raise Unreadable(f"{FILE} can't be read ({errno.errorcode.get(exc.errno or 0, type(exc).__name__)})") from None
    if raw is None:
        return {"users": {}}
    if len(raw) > MAX_FILE:
        raise Unreadable(f"{FILE} is larger than {MAX_FILE} bytes")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Unreadable(f"{FILE} is not valid JSON") from None
    if not isinstance(doc, dict):
        raise Unreadable(f"{FILE} is not a JSON object")
    if not isinstance(doc.get("users"), dict):
        raise Unreadable(f'{FILE} has no "users" object')
    return doc


def users_of(doc: dict) -> dict:
    """The "users" object of a document read_doc() returned."""
    return doc["users"]


def ident(entry: Optional[dict]) -> str:
    """Which entry this is: "" for none, else a digest of its secret and
    enabled_at (never the secret). A sign-in decided on one entry is
    withdrawn when the user's entry is another one by the time its session
    is recorded (the key replaced, or turned off and on again)."""
    if not entry:
        return ""
    text = f"{entry['secret']}:{entry['enabled_at']}"
    return hashlib.sha256(text.encode("ascii")).hexdigest()[:32]


def _lookup(users: dict, user: str) -> Tuple[str, Optional[dict]]:
    """The user's state in a users object: NONE only when the key is
    missing; any value there that isn't a well-formed entry (null
    included) is MALFORMED."""
    if user not in users:
        return NONE, None
    entry = entry_of(users[user])
    return (ON, entry) if entry is not None else (MALFORMED, None)


def state(store, user: str) -> Tuple[str, Optional[dict]]:
    """(NONE, None), (ON, entry) or (MALFORMED, None) for user. Raises
    Unreadable (and storage.StorageError) as read_doc."""
    return _lookup(users_of(read_doc(store)), user)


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
    when it changed, and never when it can't be read (Unreadable) or would
    be larger than MAX_FILE, which every reader refuses (TooLarge, nothing
    written). Every write of totp.json, the CLI's and the console's, is
    this one."""
    try:
        with store.lock(FILE, timeout=LOCK_WAIT):
            doc = dict(read_doc(store))
            users = dict(users_of(doc))
            changed, result = fn(users)
            if changed:
                doc["users"] = users
                size = len(dumps(doc).encode("utf-8"))  # exactly what store.write writes
                if size > MAX_FILE:
                    raise TooLarge(f"{FILE} would be {size} bytes, more than the {MAX_FILE} it may hold (too many "
                                   "users with two-factor sign-in); nothing was written")
                store.write(FILE, doc)
            return result
    except Busy:  # only the lock's wait raises it
        raise Unreadable(f"{FILE}.lock is held by another process") from None


@dataclass
class Check:
    """What verify() found. state: NONE, ON or MALFORMED (Unreadable is
    raised). ok: the code was accepted (and consumed); kind: "totp" or
    "recovery"; left: recovery codes left; ident: the ident() of the entry
    the code was checked against ("" without one); codes: the new recovery
    codes of new_recovery_with_code(); pending: why a console sign-in's
    pending marker was refused before its code was looked at ("" if it
    wasn't): "used" (it completed already), "expired", "changed" (decided
    on another entry), or "full" (MAX_COMPLETED sign-ins completed within
    PENDING_MAX_AGE)."""

    state: str
    ok: bool = False
    kind: str = ""
    left: int = 0
    ident: str = ""
    codes: Optional[List[str]] = None
    pending: str = ""


def pending_hash(pending_id: str) -> str:
    """The stored form of a pending sign-in's id (only its SHA-256)."""
    return hashlib.sha256(pending_id.encode("utf-8")).hexdigest()


def pending_live(issued: int, now: float) -> bool:
    """Whether a pending sign-in issued at `issued` can still be completed
    at now: the console's rule, and how long "completed" keeps it."""
    return 0 <= int(now) - issued < PENDING_MAX_AGE


def _check(users: dict, user: str, code: str, at: float, pending: Optional[Tuple[str, int]] = None,
           entry_ident: Optional[str] = None) -> Tuple[bool, Check]:
    """verify()'s check inside a locked update: (changed, Check). An
    accepted code is consumed in users (last_step moved, or the recovery
    code removed). pending: (id, issued at) of the console's pending
    sign-in the code completes: refused before the code is looked at if it
    completed already or can't be used any more; else recorded in the same
    change as the code's use. entry_ident: the ident() the pending sign-in
    was decided on; another entry (a key replaced meanwhile, whose
    "completed" list starts empty) refuses it ("changed")."""
    found, entry = _lookup(users, user)
    if entry is None:
        return False, Check(found)
    raw = users[user]
    left, which = len(entry["recovery"]), ident(entry)
    extra: dict = {}
    if entry_ident is not None and not hmac.compare_digest(which, entry_ident):
        return False, Check(ON, left=left, ident=which, pending="changed")
    if pending is not None:
        pid, issued = pending
        # A dead marker is refused here too (not only by the console's
        # cookie check before): every marker accepted is still live, so its
        # record outlives every copy of it.
        if not _is_time(issued) or not pending_live(issued, at):
            return False, Check(ON, left=left, ident=which, pending="expired")
        digest = pending_hash(pid)
        # Pruned only once too OLD: a record issued after `at` (this check
        # waited for the lock while a later marker completed) is kept, or
        # its marker could complete a second time.
        kept = [item for item in entry["completed"] if int(at) - item[1] < PENDING_MAX_AGE]
        if any(hmac.compare_digest(item[0], digest) for item in kept):
            return False, Check(ON, left=left, ident=which, pending="used")
        if len(kept) >= MAX_COMPLETED:
            return False, Check(ON, left=left, ident=which, pending="full")
        extra["completed"] = kept + [[digest, issued]]
    if digits_of(code) is not None:
        step = matching_step(entry["secret"], code, at, entry["last_step"])
        if step is None:
            return False, Check(ON, left=left, ident=which)
        users[user] = dict(raw, last_step=step, **extra)
        return True, Check(ON, True, "totp", left, which)
    norm = normalize_recovery(code)
    if norm is None:
        return False, Check(ON, left=left, ident=which)
    wanted = hashlib.sha256(norm.encode("ascii")).hexdigest().encode("ascii")
    hit = -1
    for i, stored in enumerate(entry["recovery"]):  # every one compared, in constant time
        if hmac.compare_digest(stored.encode("ascii"), wanted) and hit < 0:
            hit = i
    if hit < 0:
        return False, Check(ON, left=left, ident=which)
    kept = entry["recovery"][:hit] + entry["recovery"][hit + 1:]
    users[user] = dict(raw, recovery=kept, **extra)
    return True, Check(ON, True, "recovery", len(kept), which)


def verify(store, user: str, code: str, now: Optional[float] = None,
           pending: Optional[Tuple[str, int]] = None, entry_ident: Optional[str] = None) -> Check:
    """Check user's code and consume it, in one locked update: an
    authenticator code moves last_step to its step, a recovery code is
    removed. Two concurrent checks of one code can't both pass. pending:
    (id, issued at) of the console's pending sign-in this code completes,
    recorded in the same update (only its id's hash) and refused
    (Check.pending) once it completed, by any process, restarts included;
    entry_ident: the entry it was decided on (_check). The time is read
    under the lock, so a check that waited for it judges markers, codes
    and records by the time it really acts at."""
    return _update(store, lambda users: _check(users, user, code, _now(now), pending, entry_ident))


def _now(now: Optional[float]) -> float:
    """now, or the time this moment (called inside a locked update)."""
    return time.time() if now is None else now


def disable_with_code(store, user: str, code: str, now: Optional[float] = None) -> Check:
    """Turn user's two-factor sign-in off if code is right for the entry as
    it is under the lock: the check, the code's use and the removal are one
    locked update (a key replaced meanwhile is never removed by a code of
    the old one). Check.ok: removed. The caller ends the user's other
    sessions afterwards (totp.json first, sessions second)."""

    def fn(users):
        changed, found = _check(users, user, code, _now(now))  # the time under the lock
        if found.ok:
            del users[user]
        return changed, found

    return _update(store, fn)


def new_recovery_with_code(store, user: str, code: str, now: Optional[float] = None) -> Check:
    """New recovery codes for user if code is right for the entry as it is
    under the lock, in one locked update with the code's use (a recovery
    code given is spent, and the new set replaces the rest). Check.ok:
    replaced; Check.codes: the new codes as shown; Check.left: what was
    left of the old set after the code's use."""
    codes = new_recovery_codes()

    def fn(users):
        changed, found = _check(users, user, code, _now(now))  # the time under the lock
        if found.ok:
            users[user] = dict(users[user], recovery=[recovery_hash(c) for c in codes])
            found.codes = list(codes)
        return changed, found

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
        found, _entry = _lookup(users, user)
        if found == NONE:
            raise NotEnabled(user)
        if found == MALFORMED:
            raise Damaged(user)
        users[user] = dict(users[user], recovery=[recovery_hash(c) for c in codes])
        return True, None

    _update(store, fn)
    return codes


__all__ = ["Check", "Damaged", "Exists", "FILE", "MALFORMED", "NONE", "NotEnabled", "ON", "TooLarge", "Unreadable",
           "code_at", "pending_hash", "pending_live", "digits_of", "disable", "disable_with_code", "enable", "entry_of", "grouped", "hotp",
           "ident", "matching_step", "new_recovery_codes", "new_recovery_with_code", "new_secret",
           "normalize_recovery", "otpauth_uri", "read_doc", "recovery_hash", "replace_recovery", "secret_key",
           "state", "status", "step_at", "verify"]
