"""PR #44 review round 2: two-factor sign-in, sign-in alerts and the audit log.

1. Only a MISSING totp.json means nobody has two-factor sign-in: an existing
   document that isn't an object with a "users" object ({} included) is
   unreadable (sign-ins that need it get 503, the CLI changes nothing).
2. A completed pending sign-in (the code page's cookie marker) is recorded
   in totp.json, in the locked update that accepts its code: a copy of the
   cookie can't complete it again, after a restart either (authenticator
   and recovery codes alike), nor with a code of a key replaced meanwhile.
3. Discord's request cap is counted when the sender thread sends, in the
   window it sends in: a backlog queued before a rollover can't exceed it.
4. At most one send in flight: a send that never ends leaves one helper
   thread, however many alerts follow.
5. An audit entry never merges with a line a failed write left incomplete,
   and the `dropped` count stays until its line is written whole.
6. A totp.json write that would exceed MAX_FILE (which readers refuse)
   writes nothing (CLI, console Settings, the code step).
7. Saved times outside 0..MAX_TIME: a totp entry's enabled_at makes it
   damaged, an audit line's t makes it malformed; nothing that formats a
   time raises (Settings, CLI, the template filters).
8. Audit readers hold audit.log.lock shared across both files: a rotation
   between the two reads can't repeat or hide a generation; past the wait
   they read anyway and say it may be incomplete.
"""

import base64
import dataclasses
import fcntl
import hashlib
import json
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from controllerd import alerts, audit, cli, sessions, totp, web
from controllerd.store import Store

from test_totp_web import (  # noqa: F401 - fixtures
    OTHER_PASSWORD, PASSWORD, app, browser, clock, code_step, code_token, full_sign_in, password_step, post,
    records, secret, sign_in_password_only, signed_in, store,
)

WEBHOOK = "https://discord.invalid/api/webhooks/123/WEBHOOK-TOKEN-abcdef"
NOW = 1_800_000_000


def make(settings, **changes):
    return web.create_app(dataclasses.replace(settings, **changes), start_scheduler=False)


def set_entry(store, user, value):
    path = store.dir / totp.FILE
    doc = json.loads(path.read_text()) if path.exists() else {"users": {}}
    doc["users"][user] = value
    path.write_text(json.dumps(doc))


def wait_until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def lenient(app, ip="testclient"):
    """A browser that sees a 500 as a response, not an exception."""
    return TestClient(app, base_url="http://testserver", client=(ip, 50000), raise_server_exceptions=False)


# -- 1. a document without "users" fails closed ---------------------------------------------------------------

@pytest.mark.parametrize("content", ['{"user": {"zach": {}}}', "{}"])
def test_f1_a_document_without_users_refuses_password_only_sign_in(app, store, settings, content):
    # A MISSING file still means nobody has two-factor sign-in.
    assert not (store.dir / totp.FILE).exists()
    r = password_step(browser(app, "192.0.2.40"), "other", OTHER_PASSWORD)
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert len(records(settings)) == 1
    (store.dir / totp.FILE).write_text(content)
    c = browser(app)
    r = password_step(c, "other", OTHER_PASSWORD)  # "other" never had two-factor sign-in
    assert r.status_code == 503 and "totp.json" in r.text, r.status_code
    assert len(records(settings)) == 1 and not signed_in(c)
    assert (store.dir / totp.FILE).read_text() == content  # never rewritten


@pytest.mark.parametrize("content", ['{"user": {"zach": {}}}', "{}"])
def test_f1_the_cli_refuses_to_change_a_document_without_users(store, settings, monkeypatch, capsys, content):
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    (store.dir / totp.FILE).write_text(content)
    assert cli.main(["totp", "status"]) == 1
    assert "users" in capsys.readouterr().err
    key = totp.new_secret()
    assert cli.main(["totp", "enable", "--username", "zach", "--secret", key, "--code",
                     totp.code_at(key, time.time())]) == 1
    assert "Nothing was changed" in capsys.readouterr().err
    assert cli.main(["totp", "disable", "--username", "zach"]) == 1
    assert cli.main(["totp", "recovery-codes", "--username", "zach"]) == 1
    assert (store.dir / totp.FILE).read_text() == content


# -- 2. a completed pending sign-in, recorded durably ---------------------------------------------------------

@pytest.mark.parametrize("kind", ["totp", "recovery"])
def test_f2_a_completed_pending_cookie_cant_complete_again_after_a_restart(settings, store, clock, secret, kind):
    first = make(settings)
    c = browser(first)
    assert password_step(c).status_code == 303
    saved = c.cookies.get("controllerd_session")
    pending_id = json.loads(base64.b64decode(saved.split(".")[0]))["pending"]["id"]
    code = totp.code_at(secret, clock.now) if kind == "totp" else secret.codes[0]
    r = code_step(c, code)
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert len(records(settings)) == 1
    raw = (store.dir / totp.FILE).read_text()
    assert pending_id not in raw and hashlib.sha256(pending_id.encode()).hexdigest() in raw  # only its hash
    before = totp.state(store, "zach")[1]
    # A restart: a new console on the same data directory, nothing in memory.
    second = make(settings)
    clock.advance(30)  # a new, valid code
    replay = browser(second)
    replay.cookies.set("controllerd_session", saved)
    again = totp.code_at(secret, clock.now) if kind == "totp" else secret.codes[1]
    r = code_step(replay, again)
    assert r.status_code == 400 and "completed already" in r.text
    assert len(records(settings)) == 1 and not signed_in(replay)
    # The refused replay consumed nothing: its code still works for a real sign-in.
    after = totp.state(store, "zach")[1]
    assert (after["last_step"], after["recovery"]) == (before["last_step"], before["recovery"])
    fresh = browser(second, "192.0.2.77")
    assert password_step(fresh).status_code == 303
    assert code_step(fresh, again).status_code == 303


def test_f2_a_pending_sign_in_decided_on_a_replaced_key_doesnt_complete(app, store, settings, clock, secret):
    c = browser(app)
    assert password_step(c).status_code == 303
    token = code_token(c)
    new = totp.new_secret()
    totp.enable(store, "zach", new, 0, replace=True)  # e.g. from the host CLI
    r = code_step(c, totp.code_at(new, clock.now), token)
    assert r.status_code == 400 and "changed meanwhile" in r.text
    assert records(settings) == {} and totp.state(store, "zach")[1]["last_step"] == 0  # not consumed


def test_f2_completed_records_are_pruned_once_the_marker_is_dead(app, store, clock, secret):
    def pending_id(c):
        raw = c.cookies.get("controllerd_session").split(".")[0]
        return json.loads(base64.b64decode(raw))["pending"]["id"]

    c = browser(app)
    assert password_step(c).status_code == 303
    first = pending_id(c)
    assert code_step(c, totp.code_at(secret, clock.now)).status_code == 303
    clock.advance(web.PENDING_MAX_AGE + 30)
    c2 = browser(app, "192.0.2.5")
    assert password_step(c2).status_code == 303
    second = pending_id(c2)
    assert code_step(c2, totp.code_at(secret, clock.now)).status_code == 303
    kept = json.loads((store.dir / totp.FILE).read_text())["users"]["zach"].get("completed") or []
    assert [h for h, _at in kept] == [hashlib.sha256(second.encode()).hexdigest()]
    assert hashlib.sha256(first.encode()).hexdigest() not in json.dumps(kept)


def test_f2_completed_records_are_bounded_and_a_full_list_refuses_without_using_the_code(app, store, settings,
                                                                                        clock, secret, monkeypatch):
    monkeypatch.setattr(totp, "MAX_COMPLETED", 1, raising=False)
    full_sign_in(app, clock, secret)
    clock.advance(30)
    c = browser(app, "192.0.2.6")
    assert password_step(c).status_code == 303
    r = code_step(c, totp.code_at(secret, clock.now))
    assert r.status_code == 429 and r.headers.get("Retry-After")
    assert len(records(settings)) == 1
    assert totp.state(store, "zach")[1]["last_step"] == totp.step_at(clock.now - 30)  # not consumed


# -- 3. the request cap, counted in the window a send is made in -----------------------------------------------

def test_f3_a_backlog_queued_before_a_rollover_cant_exceed_the_cap_in_the_next_window():
    now = [1000.0]
    gate = threading.Event()
    sends = []  # the fake clock's time at each request to "Discord"

    def send(url, text):
        if not sends:
            sends.append(now[0])
            assert gate.wait(10)  # the first send holds the sender: the rest queue up
            return
        sends.append(now[0])

    sender = alerts.AlertSender(WEBHOOK, None, sender=send, clock=lambda: now[0], queue_max=100, per_window=20,
                                window=600.0, deadline=10, tick=0.01)
    try:
        for i in range(20):  # window 1
            sender.send(f"alert {i}")
        assert wait_until(lambda: len(sends) == 1)
        now[0] += 601  # window 2 starts while 19 still wait in the queue
        for i in range(20, 40):
            sender.send(f"alert {i}")
        gate.set()
        assert wait_until(lambda: sender._queue.unfinished_tasks == 0)
        time.sleep(0.1)
        in_window_2 = [t for t in sends if 1601 <= t < 1601 + 600]
        assert len(in_window_2) <= 20, len(in_window_2)
        assert len(sends) <= 21
        # The rest are summarized once window 2 has passed, within window 3's cap.
        texts = []
        sender.sender = lambda url, text: texts.append(text)
        now[0] += 601
        assert wait_until(lambda: texts)
        assert "19 more sign-in alerts weren't sent" in texts[0]
    finally:
        gate.set()


# -- 4. at most one send in flight -----------------------------------------------------------------------------

def test_f4_a_send_that_never_ends_leaves_at_most_one_helper_thread():
    stop = threading.Event()
    calls = []

    def trickles(url, text):  # a webhook that never finishes answering
        calls.append(text)
        stop.wait(30)

    sender = alerts.AlertSender(WEBHOOK, None, sender=trickles, per_window=1000, deadline=0.05, tick=0.01)
    try:
        for i in range(30):
            sender.send(f"alert {i}")
        assert wait_until(lambda: sender._queue.unfinished_tasks == 0, 15)
        helpers = [t for t in threading.enumerate() if t.name == "alert-send" and t.is_alive()]
        assert len(helpers) <= 1, len(helpers)
        assert len(calls) == 1
        # Those that couldn't start are counted for the summary, not lost.
        assert sender._suppressed + sender._summary_due >= 29
    finally:
        stop.set()


def test_f4_flush_at_shutdown_doesnt_wait_for_a_stuck_send():
    stop = threading.Event()
    calls = []

    def stuck(url, text):
        calls.append(text)
        stop.wait(30)

    sender = alerts.AlertSender(WEBHOOK, None, sender=stuck, deadline=20, tick=0.01)
    try:
        sender.send("first")  # its send never ends
        assert wait_until(lambda: calls)
        sender.send("second")
        start = time.monotonic()
        assert sender.flush(3)
        assert time.monotonic() - start < 2.5
        assert len([t for t in threading.enumerate() if t.name == "alert-send" and t.is_alive()]) <= 1
    finally:
        stop.set()


# -- 5. a partial audit line never swallows the next entry ------------------------------------------------------

class CutWrites:
    """os for audit.py, with os.write cutting the write of a line holding
    one of `cut` in half (once each), as a full disk does."""

    def __init__(self, *cut):
        self.cut = list(cut)

    def write(self, fd, data):
        for mark in list(self.cut):
            if mark.encode() in data:
                self.cut.remove(mark)
                return os.write(fd, data[:len(data) // 2])
        return os.write(fd, data)

    def __getattr__(self, name):
        return getattr(os, name)


def test_f5_an_entry_after_a_half_written_line_is_readable(settings, monkeypatch):
    s = Store(settings.data_dir)
    monkeypatch.setattr(audit, "os", CutWrites('"cut-me"'))
    with pytest.raises(OSError):
        audit.append(s, [audit.entry("cut-me", "zach", "cli", t=1)])  # e.g. the CLI's
    audit.append(s, [audit.entry("next", "zach", "cli", t=2)])
    assert [e["event"] for e in audit.read(s)] == ["next"]


def test_f5_the_dropped_summary_survives_a_half_written_line_and_counts_once(settings, monkeypatch):
    s = Store(settings.data_dir)
    monkeypatch.setattr(audit, "os", CutWrites('"first"', '"second"'))
    log = audit.AuditLog(s, clock=lambda: 5)
    log.record("first")  # half written: counted as dropped
    # PR #44 review round 4: flush() itself now writes the dropped line for
    # a write that failed while it waited (shutdown flushes once), so the
    # count is 0 here, not 1 until a later flush.
    assert log.flush(5) and log.dropped == 0
    log.record("second")  # half written: counted, and its dropped line written by the same flush
    assert log.flush(5) and log.dropped == 0
    log.record("third")
    assert log.flush(5) and log.dropped == 0
    found = [(e["event"], e["detail"]) for e in reversed(audit.read(s))]
    # Each loss counted once, in a line that can be read.
    assert found == [("dropped", "1 entries"), ("dropped", "1 entries"), ("third", None)]


# -- 6. a totp.json write past MAX_FILE writes nothing ----------------------------------------------------------

KEY_A, KEY_B = "A" * 32, "B" * 32


def size_with(tmp_path, users):
    """The bytes totp.json takes with these users enabled (at NOW)."""
    s = Store(tmp_path / "measure")
    for user, key in users:
        totp.enable(s, user, key, 0, now=NOW)
    return len((s.dir / totp.FILE).read_bytes())


def test_f6_enable_at_the_boundary(store, tmp_path, monkeypatch):
    two = size_with(tmp_path, [("a", KEY_A), ("b", KEY_B)])
    totp.enable(store, "a", KEY_A, 0, now=NOW)
    before = (store.dir / totp.FILE).read_bytes()
    monkeypatch.setattr(totp, "MAX_FILE", two - 1)
    with pytest.raises(totp.Unreadable) as raised:
        totp.enable(store, "b", KEY_B, 0, now=NOW)
    assert (store.dir / totp.FILE).read_bytes() == before  # nothing written
    assert totp.status(store).keys() == {"a"}  # still readable
    assert type(raised.value).__name__ == "TooLarge" and "too many users" in str(raised.value)
    monkeypatch.setattr(totp, "MAX_FILE", two)
    totp.enable(store, "b", KEY_B, 0, now=NOW)  # exactly at the limit: written, and read back
    assert len((store.dir / totp.FILE).read_bytes()) == two
    assert totp.status(store).keys() == {"a", "b"}


def test_f6_the_cli_refuses_a_write_past_the_limit(store, settings, monkeypatch, capsys):
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    totp.enable(store, "other", KEY_A, 0)
    before = (store.dir / totp.FILE).read_bytes()
    monkeypatch.setattr(totp, "MAX_FILE", len(before) + 10)
    key = totp.new_secret()
    assert cli.main(["totp", "enable", "--username", "zach", "--secret", key, "--code",
                     totp.code_at(key, time.time())]) == 1
    assert "too many users with two-factor sign-in" in capsys.readouterr().err
    assert (store.dir / totp.FILE).read_bytes() == before
    assert cli.main(["totp", "status"]) == 0  # the repairs still work


def test_f6_the_console_refuses_a_write_past_the_limit(app, store, settings, clock, monkeypatch):
    c = sign_in_password_only(app)
    assert post(c, "/api/totp/setup", {"action": "start"}).status_code == 200
    key = c.get("/settings").text.split('id="totp-secret">')[1].split("<")[0].replace(" ", "")
    totp.enable(store, "zach", KEY_A, 0)
    before = (store.dir / totp.FILE).read_bytes()
    monkeypatch.setattr(totp, "MAX_FILE", len(before) + 10)
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": totp.code_at(key, clock.now)})
    assert r.status_code == 503 and "Too many users have two-factor sign-in" in r.json()["error"]
    assert (store.dir / totp.FILE).read_bytes() == before
    assert c.get("/settings").status_code == 200


def test_f6_the_code_step_refuses_a_write_past_the_limit_without_using_the_code(app, store, settings, clock,
                                                                              secret, monkeypatch):
    before = (store.dir / totp.FILE).read_bytes()
    monkeypatch.setattr(totp, "MAX_FILE", len(before))  # any growth is too much
    c = browser(app)
    assert password_step(c).status_code == 303
    r = code_step(c, totp.code_at(secret, clock.now))
    assert r.status_code == 503 and records(settings) == {}
    assert (store.dir / totp.FILE).read_bytes() == before


# -- 7. saved times out of range ---------------------------------------------------------------------------------

def entry_at(key, enabled_at):
    return {"secret": key, "last_step": 0, "recovery": [], "enabled_at": enabled_at}


@pytest.mark.parametrize("enabled_at", [10 ** 100, sessions.MAX_TIME + 1, -1])
def test_f7_an_out_of_range_enabled_at_is_a_damaged_entry_everywhere(app, store, settings, monkeypatch, capsys,
                                                                    enabled_at):
    set_entry(store, "zach", entry_at(KEY_A, enabled_at))
    set_entry(store, "other", entry_at(KEY_B, sessions.MAX_TIME))  # the bound itself is accepted
    assert totp.state(store, "other")[0] == totp.ON
    assert totp.state(store, "zach") == (totp.MALFORMED, None)
    # Sign-in: refused (503), never the code page.
    r = password_step(browser(app), "zach", PASSWORD)
    assert r.status_code == 503 and "damaged" in r.text
    # CLI status: says so, doesn't crash.
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    assert cli.main(["totp", "status"]) == 0
    assert "zach: DAMAGED entry" in capsys.readouterr().out


def test_f7_the_settings_page_renders_with_a_huge_enabled_at(app, store, settings, clock):
    c = sign_in_password_only(app)  # "other", password only
    set_entry(store, "other", entry_at(KEY_B, 10 ** 100))
    page = lenient(app)
    page.cookies.set("controllerd_session", c.cookies.get("controllerd_session"))
    r = page.get("/settings")
    assert r.status_code == 200 and "damaged" in r.text


def test_f7_an_out_of_range_audit_time_is_a_malformed_line(app, store, settings, monkeypatch, capsys):
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("signin", "zach", t=7)])
    with open(settings.data_dir / audit.FILE, "ab") as fh:
        for t in (10 ** 100, sessions.MAX_TIME + 1, -5):
            fh.write(json.dumps({"t": t, "event": "huge", "user": "zach"}).encode() + b"\n")
    assert [e["event"] for e in audit.read(s)] == ["signin"]
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    assert cli.main(["audit"]) == 0
    out = capsys.readouterr().out
    assert "signin" in out and "huge" not in out
    c = sign_in_password_only(app)
    page = lenient(app)
    page.cookies.set("controllerd_session", c.cookies.get("controllerd_session"))
    r = page.get("/settings")
    assert r.status_code == 200 and "huge" not in r.text


@pytest.mark.parametrize("ts", [10 ** 400, float("inf"), float("nan")])
def test_f7_the_time_filters_never_raise(ts):
    assert web.clocktime(ts) == ""
    assert web.reltime(ts) == ""


# -- 8. readers and rotation -------------------------------------------------------------------------------------

def test_f8_a_rotation_between_the_two_reads_neither_repeats_nor_hides_a_generation(settings, monkeypatch):
    monkeypatch.setattr(audit, "ROTATE_AT", 300)
    monkeypatch.setattr(audit, "ROTATE_LOCK_WAIT", 0.3)
    s = Store(settings.data_dir)
    for i in range(12):  # a few generations; audit.log.1 holds older ones
        audit.append(s, [audit.entry("gen", "zach", None, f"e{i} " + "x" * 120, t=i + 1)])
    real_tail = audit._tail
    rotated = []

    def tail(store, dfd, name):
        lines = real_tail(store, dfd, name)
        if name == audit.FILE and not rotated:
            # Another process appends past ROTATE_AT right after the first read.
            t = threading.Thread(target=lambda: audit.append(Store(settings.data_dir), [
                audit.entry("late", "zach", None, "y" * 300, t=100)]))
            t.start()
            t.join(5)
            rotated.append(True)
        return lines

    monkeypatch.setattr(audit, "_tail", tail)
    expected_old = [json.loads(line) for line in (settings.data_dir / audit.OLD).read_text().splitlines()]
    expected_cur = [json.loads(line) for line in (settings.data_dir / audit.FILE).read_text().splitlines()]
    found = audit.read(s, 1000)
    details = [e["detail"] for e in found]
    assert len(details) == len(set(details)), "an entry was read twice"
    assert {e["detail"] for e in expected_old + expected_cur} <= set(details)
    assert getattr(found, "complete", True)


def test_f8_a_held_lock_reads_anyway_and_every_reader_says_it_may_be_incomplete(app, settings, monkeypatch, capsys):
    monkeypatch.setattr(audit, "READ_LOCK_WAIT", 0.2, raising=False)
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("signin", "zach", t=7)])
    c = sign_in_password_only(app)
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    fd = os.open(str(settings.data_dir / "audit.log.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # a rotation stuck in another process
        start = time.monotonic()
        found = audit.read(s, user="zach")
        assert time.monotonic() - start < 3
        assert [e["event"] for e in found] == ["signin"]
        assert getattr(found, "complete", True) is False
        assert cli.main(["audit"]) == 0
        captured = capsys.readouterr()
        assert "signin" in captured.out and "may be missing or repeated" in captured.err
        page = c.get("/settings")
        assert page.status_code == 200 and "may be incomplete" in page.text
    finally:
        os.close(fd)
    assert "may be incomplete" not in c.get("/settings").text


# PR #44 review round 3: a check that waited for the lock with an older
# time pruned a later marker's completion record (issued "in the future"
# from its point of view), so that marker could complete a second time.
def test_r3_a_delayed_check_keeps_a_later_markers_completion(store, clock, secret):
    t = int(clock.now)
    b = totp.verify(store, "zach", secret.codes[0], now=t, pending=("marker-b", t - 1))
    assert b.ok
    a = totp.verify(store, "zach", secret.codes[1], now=t - 3, pending=("marker-a", t - 4))  # waited for the lock
    assert a.ok
    replay = totp.verify(store, "zach", secret.codes[2], now=t + 30, pending=("marker-b", t - 1))
    assert not replay.ok and replay.pending == "used"


# PR #44 review round 4 -----------------------------------------------------------------------------------------

# r4#1: verify() read the time BEFORE waiting for the lock: a check that
# waited past its marker's lifetime, while a later check pruned the
# marker's completion record, completed the same marker a second time.
def test_r4_a_check_judges_by_the_time_it_holds_the_lock(store, secret, monkeypatch):
    t = int(time.time())
    now = [t + 10]

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def time():
            return now[0]

    monkeypatch.setattr(totp, "time", Clock())
    assert totp.verify(store, "zach", secret.codes[0], pending=("marker-m", t)).ok  # B completes m
    now[0] = t + 301
    assert totp.verify(store, "zach", secret.codes[1], pending=("marker-n", t + 300)).ok  # C prunes m's record
    now[0] = t + 299  # A reads the clock here, then waits for the lock until t + 301
    real_lock = Store.lock

    def waited(self, *a, **k):  # totp._update takes totp.json's lock through Store.lock
        now[0] = t + 301
        return real_lock(self, *a, **k)

    monkeypatch.setattr(Store, "lock", waited)
    again = totp.verify(store, "zach", secret.codes[2], pending=("marker-m", t))
    assert not again.ok


# r4#2: `totp enable` printed before signing the user's sessions out, so a
# closed stdout (BrokenPipeError) left them signed in.
def test_r4_a_closed_stdout_doesnt_skip_the_sign_out(settings, monkeypatch):
    from controllerd.auth import Users
    from controllerd.sessions import Sessions

    s = Store(settings.data_dir)
    Users(s).set_password("owner", "a long enough password")
    Sessions(s).create("owner", Users(s).fingerprint("owner"), "192.0.2.1", "UA")
    key = totp.new_secret()

    class Closed:
        def write(self, _text):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr("sys.stdout", Closed())
    args = cli.build_parser().parse_args(["totp", "enable", "--username", "owner", "--secret", key,
                                          "--code", totp.code_at(key, time.time())])
    try:
        cli.cmd_totp_enable(settings, s, args)
    except BrokenPipeError:
        pass
    assert totp.state(s, "owner")[0] == totp.ON
    assert Sessions(s).for_user("owner") == []


# r4#3: flush() looked for dropped entries only before waiting: a write
# failing during the wait counted a drop that shutdown then lost.
def test_r4_a_write_failing_during_the_flush_still_gets_its_dropped_line(settings, monkeypatch):
    s = Store(settings.data_dir)
    started, release = threading.Event(), threading.Event()
    real_os = audit.os

    class Os:
        def __getattr__(self, name):
            return getattr(real_os, name)

        @staticmethod
        def write(fd, data):
            if b'"last"' in bytes(data):
                started.set()
                release.wait(5)
                raise OSError(28, "No space left on device")
            return real_os.write(fd, data)

    monkeypatch.setattr(audit, "os", Os())
    log = audit.AuditLog(s, clock=lambda: 5)
    log.record("last")
    assert started.wait(5)
    threading.Timer(0.2, release.set).start()  # the write fails while flush() waits
    assert log.flush(5)
    assert log.dropped == 0
    assert ("dropped", "1 entries") in [(e["event"], e["detail"]) for e in audit.read(s)]
