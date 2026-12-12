"""Two-factor codes and their storage (totp.py): RFC test vectors, replay
refusal, one-time recovery codes, and a totp.json that fails closed."""

import base64
import json
import threading

import pytest

from controllerd import totp
from controllerd.store import Store

RFC_KEY = b"12345678901234567890"  # RFC 4226 appendix D and RFC 6238 appendix B (SHA1)
NOW = 1_800_000_000.0  # a fixed time, mid-step


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "data")


def rfc_secret() -> str:
    return base64.b32encode(RFC_KEY).decode().rstrip("=")


# -- codes ------------------------------------------------------------------------------

def test_rfc4226_appendix_d_hotp_vectors():
    expected = ["755224", "287082", "359152", "969429", "338314", "254676", "287922", "162583", "399871", "520489"]
    assert [totp.hotp(RFC_KEY, counter) for counter in range(10)] == expected


@pytest.mark.parametrize("t, eight", [(59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
                                      (1234567890, "89005924"), (2000000000, "69279037"),
                                      (20000000000, "65353130")])
def test_rfc6238_appendix_b_sha1_vectors(t, eight):
    assert totp.hotp(RFC_KEY, t // 30, 8) == eight
    # Six digits as the RFC truncates: the value mod 10^6, i.e. the last 6.
    assert totp.code_at(rfc_secret(), t) == eight[-6:]
    assert totp.code_at(rfc_secret(), t, 8) == eight


def test_a_new_secret_is_160_bits_of_unpadded_base32():
    secrets = {totp.new_secret() for _ in range(20)}
    assert len(secrets) == 20
    for s in secrets:
        assert len(s) == 32 and "=" not in s and s == s.upper()
        assert len(totp.secret_key(s)) == 20
    s = next(iter(secrets))
    shown = totp.grouped(s)
    assert shown.split() == [s[i:i + 4] for i in range(0, 32, 4)]
    assert totp.secret_key(shown.lower()) == totp.secret_key(s)  # typed back, any case, with spaces


def test_otpauth_uri():
    s = totp.new_secret()
    assert totp.otpauth_uri("zach", s) == f"otpauth://totp/controllerd:zach?secret={s}&issuer=controllerd"
    assert totp.otpauth_uri("a b/c?d", s).startswith("otpauth://totp/controllerd:a%20b%2Fc%3Fd?secret=")


@pytest.mark.parametrize("bad", [None, 1, "", "short", "A" * 15, "!" * 32, "A" * 129, "AAAAAAAAAAAAAAAA1"])
def test_bad_secrets_are_refused(bad):
    assert totp.secret_key(bad) is None


def test_the_current_step_and_one_on_each_side_are_accepted():
    s = rfc_secret()
    step = totp.step_at(NOW)
    for offset, accepted in ((-2, False), (-1, True), (0, True), (1, True), (2, False)):
        code = totp.code_at(s, NOW + offset * 30)
        found = totp.matching_step(s, code, NOW, -1)
        assert (found == step + offset) if accepted else found is None, offset
    assert totp.matching_step(s, totp.code_at(s, NOW)[:5], NOW, -1) is None
    assert totp.matching_step(s, " ".join([totp.code_at(s, NOW)[:3], totp.code_at(s, NOW)[3:]]), NOW, -1) == step
    assert totp.matching_step(s, "١٢٣٤٥٦", NOW, -1) is None  # non-ASCII digits


def test_a_step_at_or_before_the_last_accepted_one_is_refused():
    s = rfc_secret()
    step = totp.step_at(NOW)
    code = totp.code_at(s, NOW)
    assert totp.matching_step(s, code, NOW, step - 1) == step
    assert totp.matching_step(s, code, NOW, step) is None


def test_recovery_codes_shape_and_normalization():
    codes = totp.new_recovery_codes()
    assert len(codes) == 10 and len(set(codes)) == 10
    for c in codes:
        assert len(c) == 11 and c[5] == "-"
        assert set(c.replace("-", "")) <= set(totp.RECOVERY_ALPHABET)
        assert not set(c) & set("01ilo")
    c = codes[0]
    assert totp.normalize_recovery(c) == totp.normalize_recovery(c.replace("-", "")) == \
        totp.normalize_recovery(f"  {c.upper()} ") == c.replace("-", "")
    assert totp.normalize_recovery("short") is None and totp.normalize_recovery("0" * 10) is None


# -- totp.json ----------------------------------------------------------------------------

def enable(store, user="zach", secret=None, step=0):
    secret = secret or rfc_secret()
    codes, _ = totp.enable(store, user, secret, step)
    return secret, codes


def test_enable_stores_only_hashes_and_the_documented_shape(store):
    secret, codes = enable(store)
    raw = (store.dir / totp.FILE).read_text()
    doc = json.loads(raw)
    entry = doc["users"]["zach"]
    assert set(entry) == {"secret", "last_step", "recovery", "enabled_at"}
    assert entry["secret"] == secret and entry["last_step"] == 0 and isinstance(entry["enabled_at"], int)
    assert len(entry["recovery"]) == 10 and all(len(h) == 64 for h in entry["recovery"])
    for c in codes:
        assert c not in raw and c.replace("-", "") not in raw
    assert (store.dir / totp.FILE).stat().st_mode & 0o777 == 0o600
    assert totp.state(store, "zach") == (totp.ON, totp.entry_of(entry))
    assert totp.state(store, "other") == (totp.NONE, None)


def test_a_frozen_document_reads_as_written(store):
    """The format a later version must keep reading (docs/two-factor.md, "Two-factor sign-in")."""
    (store.dir / totp.FILE).write_text(json.dumps({"users": {"zach": {
        "secret": rfc_secret(), "last_step": 5, "enabled_at": 1700000000,
        "recovery": [totp.recovery_hash("abcde-fghjk")]}}}))
    state, entry = totp.state(store, "zach")
    assert state == totp.ON and entry["last_step"] == 5 and entry["enabled_at"] == 1700000000
    found = totp.verify(store, "zach", "ABCDEFGHJK")
    assert (found.ok, found.kind, found.left) == (True, "recovery", 0)


def test_a_code_works_once_and_an_older_one_never_after_a_newer_one(store):
    secret, _ = enable(store)
    now_code = totp.code_at(secret, NOW)
    first = totp.verify(store, "zach", now_code, NOW)
    assert (first.ok, first.kind) == (True, "totp")
    assert not totp.verify(store, "zach", now_code, NOW).ok  # the same code again
    newer = totp.code_at(secret, NOW + 30)
    assert totp.verify(store, "zach", newer, NOW + 30).ok
    older = totp.code_at(secret, NOW)  # still inside the window at NOW + 30
    assert not totp.verify(store, "zach", older, NOW + 30).ok
    assert json.loads((store.dir / totp.FILE).read_text())["users"]["zach"]["last_step"] == totp.step_at(NOW + 30)


def test_two_concurrent_checks_of_one_code_pass_once(store):
    secret, _ = enable(store)
    code = totp.code_at(secret, NOW)
    barrier = threading.Barrier(8)
    results = []

    def check():
        barrier.wait()
        results.append(totp.verify(Store(store.dir), "zach", code, NOW).ok)

    threads = [threading.Thread(target=check) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == [False] * 7 + [True]


def test_a_recovery_code_works_once_with_or_without_the_dash(store):
    _, codes = enable(store)
    found = totp.verify(store, "zach", codes[0].upper().replace("-", ""))
    assert (found.ok, found.kind, found.left) == (True, "recovery", 9)
    assert not totp.verify(store, "zach", codes[0]).ok  # used up
    found = totp.verify(store, "zach", codes[1])
    assert (found.ok, found.left) == (True, 8)
    assert not totp.verify(store, "zach", "zzzzz-zzzzz").ok
    assert len(json.loads((store.dir / totp.FILE).read_text())["users"]["zach"]["recovery"]) == 8


def test_concurrent_use_of_one_recovery_code_passes_once(store):
    _, codes = enable(store)
    barrier = threading.Barrier(6)
    results = []

    def check():
        barrier.wait()
        results.append(totp.verify(Store(store.dir), "zach", codes[3]).ok)

    threads = [threading.Thread(target=check) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == [False] * 5 + [True]


def test_new_recovery_codes_invalidate_the_old_ones(store):
    _, old = enable(store)
    new = totp.replace_recovery(store, "zach")
    assert not set(old) & set(new)
    assert not totp.verify(store, "zach", old[0]).ok
    assert totp.verify(store, "zach", new[0]).ok
    with pytest.raises(totp.NotEnabled):
        totp.replace_recovery(store, "nobody")


def test_enable_refuses_an_existing_entry_unless_replacing(store):
    enable(store)
    with pytest.raises(totp.Exists):
        totp.enable(store, "zach", totp.new_secret(), 0)
    other = totp.new_secret()
    _, replaced = totp.enable(store, "zach", other, 3, replace=True)
    assert replaced and totp.state(store, "zach")[1]["secret"] == other
    assert totp.disable(store, "zach") and not totp.disable(store, "zach")
    assert totp.state(store, "zach") == (totp.NONE, None)


@pytest.mark.parametrize("content", ["not json", "", "[1, 2]", "null", '"text"', '{"users": []}', '{"users": 3}',
                                     "\xff\xfe", "[" * 5000 + "]" * 5000])
def test_an_unusable_file_fails_closed_and_is_never_rewritten(store, content):
    path = store.dir / totp.FILE
    path.write_bytes(content.encode("latin-1") if content == "\xff\xfe" else content.encode())
    before = path.read_bytes()
    for call in (lambda: totp.state(store, "zach"), lambda: totp.status(store),
                 lambda: totp.verify(store, "zach", "123456"), lambda: totp.disable(store, "zach"),
                 lambda: totp.enable(store, "zach", totp.new_secret(), 0, replace=True),
                 lambda: totp.replace_recovery(store, "zach")):
        with pytest.raises(totp.Unreadable):
            call()
    assert path.read_bytes() == before


def test_a_missing_file_means_nobody_but_an_object_without_users_is_unreadable(store):
    # PR #44 review round 2: only a MISSING totp.json means nobody has
    # two-factor sign-in. An existing object without a "users" object ({}
    # included: every write here stores "users") is damage and fails closed
    # (it used to read as "nobody", so password-only sign-in was allowed).
    assert totp.state(store, "zach") == (totp.NONE, None) and totp.status(store) == {}
    for content in ("{}", '{"user": {}}', '{"users": null}'):
        (store.dir / totp.FILE).write_text(content)
        with pytest.raises(totp.Unreadable):
            totp.state(store, "zach")
        with pytest.raises(totp.Unreadable):
            totp.disable(store, "zach")
        assert (store.dir / totp.FILE).read_text() == content


@pytest.mark.parametrize("entry", [
    "text", [], {}, {"secret": "x", "last_step": 0, "recovery": [], "enabled_at": 1},
    {"last_step": 0, "recovery": [], "enabled_at": 1},
    {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": "0", "recovery": [], "enabled_at": 1},
    {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": -1, "recovery": [], "enabled_at": 1},
    {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": True, "recovery": [], "enabled_at": 1},
    {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": 0, "recovery": ["nothex"], "enabled_at": 1},
    {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": 0, "recovery": {}, "enabled_at": 1},
    {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": 0, "recovery": []},
])
def test_a_malformed_entry_refuses_that_user_only_and_writes_keep_it(store, entry):
    secret, _ = enable(store, "other")
    doc = json.loads((store.dir / totp.FILE).read_text())
    doc["users"]["zach"] = entry
    (store.dir / totp.FILE).write_text(json.dumps(doc))
    assert totp.state(store, "zach") == (totp.MALFORMED, None)
    assert totp.verify(store, "zach", totp.code_at(rfc_secret(), NOW), NOW).state == totp.MALFORMED
    assert totp.status(store)["zach"][0] == totp.MALFORMED
    with pytest.raises(totp.Damaged):
        totp.replace_recovery(store, "zach")
    # Another user's write keeps the damaged entry as it is (never "no 2FA").
    assert totp.verify(store, "other", totp.code_at(secret, NOW), NOW).ok
    assert json.loads((store.dir / totp.FILE).read_text())["users"]["zach"] == entry
    # The CLI's repairs: disable removes it, enable --replace replaces it.
    assert totp.disable(store, "zach")
    assert totp.state(store, "zach") == (totp.NONE, None)


def test_a_held_lock_is_unreadable_not_a_hang(store, monkeypatch):
    import fcntl
    import os

    enable(store)
    monkeypatch.setattr(totp, "LOCK_WAIT", 0.2)
    fd = os.open(str(store.dir / "totp.json.lock"), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(totp.Unreadable, match="lock"):
            totp.verify(store, "zach", "123456")
    finally:
        os.close(fd)
