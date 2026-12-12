"""PR #44 review round 1: two-factor sign-in, sign-in alerts and the audit log.

1. Any value under a user's key in totp.json that isn't a well-formed entry
   (null included) is DAMAGED for every reader; only a missing key is "no 2FA".
2. A sign-in re-reads the two-factor state after its session record is
   written and withdraws it if the state changed since it was decided.
3. Settings' turn-off / new recovery codes check the code and make the
   change in one locked update of totp.json.
4. audit.log appends hold audit.log.lock shared, rotation exclusive: an
   entry is never written to a file rotated away meanwhile.
5. Every alert delivery attempt counts against the rate limit; failed
   summaries back off, timed-out ones are never resent as they were.
6. A recovery code's alert and audit entry name what it was used for.
"""

import dataclasses
import fcntl
import json
import os
import threading
import time
import urllib.error

import pytest

from controllerd import alerts, audit, cli, sessions, totp, web
from controllerd.store import Store

from test_totp_web import (  # noqa: F401 - fixtures
    OTHER_PASSWORD, PASSWORD, app, browser, clock, code_step, full_sign_in, password_step, post, records, secret,
    sign_in_password_only, signed_in, store,
)

WEBHOOK = "https://discord.invalid/api/webhooks/123/WEBHOOK-TOKEN-abcdef"


def audit_entries(app):
    console = app.state.console
    assert console.audit.flush(5)
    return list(reversed(audit.read(console.store, 1000)))


def set_entry(store, user, value):
    path = store.dir / totp.FILE
    doc = json.loads(path.read_text()) if path.exists() else {"users": {}}
    doc["users"][user] = value
    path.write_text(json.dumps(doc))


# -- 1. damaged entries ----------------------------------------------------------------------------------------

NOT_ENTRIES = [None, [], [1, 2], "", "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 0, 7, 1.5, True, False, {},
               {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"},
               {"secret": "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", "last_step": 0, "recovery": []}]


@pytest.mark.parametrize("value", NOT_ENTRIES, ids=repr)
def test_r1_any_value_under_a_users_key_that_isnt_an_entry_is_damaged_for_every_reader(store, value):
    other_key = totp.new_secret()
    totp.enable(store, "other", other_key, 0)
    set_entry(store, "zach", value)
    assert totp.state(store, "zach") == (totp.MALFORMED, None)
    assert totp.verify(store, "zach", "123456").state == totp.MALFORMED
    assert totp.status(store)["zach"][0] == totp.MALFORMED
    with pytest.raises(totp.Damaged):
        totp.replace_recovery(store, "zach")
    with pytest.raises(totp.Exists):
        totp.enable(store, "zach", totp.new_secret(), 0)
    # Kept as it is by every write (never read as "no 2FA" and dropped).
    assert json.loads((store.dir / totp.FILE).read_text())["users"]["zach"] == value
    # Only a missing key is "no two-factor sign-in".
    assert totp.state(store, "nobody") == (totp.NONE, None)
    assert totp.verify(store, "nobody", "123456").state == totp.NONE


@pytest.mark.parametrize("value", [None, [], "x", 0, {}], ids=repr)
def test_r1_the_settings_changes_see_a_damaged_entry_as_damaged(store, value):
    set_entry(store, "zach", value)
    assert totp.disable_with_code(store, "zach", "123456").state == totp.MALFORMED
    assert totp.new_recovery_with_code(store, "zach", "123456").state == totp.MALFORMED
    assert json.loads((store.dir / totp.FILE).read_text())["users"]["zach"] == value


def test_r1_a_null_entry_refuses_the_password_sign_in(app, store, settings, clock):
    set_entry(store, "zach", None)
    c = browser(app)
    r = password_step(c)
    assert r.status_code == 503 and "damaged" in r.text
    assert not signed_in(c) and records(settings) == {}
    assert ("signin_failed", "two-factor entry damaged") in [(e["event"], e["detail"]) for e in audit_entries(app)]


def test_r1_a_null_entry_refuses_the_code_step(app, store, settings, clock, secret):
    c = browser(app)
    assert password_step(c).headers["location"] == "/login/code"
    set_entry(store, "zach", None)
    r = code_step(c, totp.code_at(secret, clock.now))
    assert r.status_code == 503 and "damaged" in r.text
    assert not signed_in(c) and records(settings) == {}


def test_r1_a_null_entry_shows_as_damaged_in_settings_and_setup_is_refused(app, store, clock):
    c = sign_in_password_only(app)
    set_entry(store, "other", None)
    assert "damaged" in c.get("/settings").text
    assert post(c, "/api/totp/setup", {"action": "start"}).status_code == 409


def test_r1_the_cli_treats_a_null_entry_as_damaged(store, settings, monkeypatch, capsys):
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    set_entry(store, "zach", None)
    assert cli.main(["totp", "recovery-codes", "--username", "zach"]) == 1
    assert "damaged" in capsys.readouterr().err
    assert cli.main(["totp", "status"]) == 0
    assert "zach: DAMAGED entry" in capsys.readouterr().out
    key = totp.new_secret()
    assert cli.main(["totp", "enable", "--username", "zach", "--secret", key, "--code",
                     totp.code_at(key, time.time())]) == 2
    assert "--replace" in capsys.readouterr().err
    assert json.loads((store.dir / totp.FILE).read_text())["users"]["zach"] is None


# -- 2. a sign-in decided on an older two-factor state -----------------------------------------------------------

def hook_before_record(monkeypatch, app, change):
    """Run change() after the sign-in decided and before its record is written."""
    console = app.state.console
    real = console.sessions.create

    def create(*a, **kw):
        change()
        return real(*a, **kw)

    monkeypatch.setattr(console.sessions, "create", create)


def cli_like_enable(store, user, replace=False):
    """What `controllerd totp enable` does: totp.json first, sessions second."""
    key = totp.new_secret()
    codes, _ = totp.enable(store, user, key, 0, replace=replace)
    sessions.Sessions(store).delete_user(user)
    return key, codes


def test_r2_a_password_only_sign_in_is_withdrawn_when_two_factor_was_turned_on_meanwhile(
        app, store, settings, clock, monkeypatch):
    hook_before_record(monkeypatch, app, lambda: cli_like_enable(store, "other"))
    c = browser(app)
    r = password_step(c, "other", OTHER_PASSWORD)
    assert r.status_code == 409 and "Sign in again" in r.text, r.text
    assert not signed_in(c)
    assert [rec for rec in records(settings).values() if rec["u"] == "other"] == []
    found = [(e["event"], e["detail"]) for e in audit_entries(app) if e["user"] == "other"]
    assert ("signin_failed", "two-factor sign-in changed meanwhile") in found and ("signin", "password only") \
        not in found


def test_r2_the_delete_after_the_record_also_ends_it(app, store, settings, clock, monkeypatch):
    # The other order: the change lands after the record was written (its
    # session delete removes the record) and before the re-read.
    console = app.state.console
    real = console.sessions.create

    def create(*a, **kw):
        sid = real(*a, **kw)
        cli_like_enable(store, "other")
        return sid

    monkeypatch.setattr(console.sessions, "create", create)
    c = browser(app)
    assert password_step(c, "other", OTHER_PASSWORD).status_code == 409
    assert not signed_in(c) and records(settings) == {}


def test_r2_a_code_sign_in_is_withdrawn_when_the_key_was_replaced_meanwhile(
        app, store, settings, clock, secret, monkeypatch):
    c = browser(app)
    assert password_step(c).headers["location"] == "/login/code"
    hook_before_record(monkeypatch, app, lambda: cli_like_enable(store, "zach", replace=True))
    r = code_step(c, totp.code_at(secret, clock.now))
    assert r.status_code == 409, r.text
    assert not signed_in(c) and records(settings) == {}


def test_r2_a_code_sign_in_is_withdrawn_when_two_factor_was_turned_off_meanwhile(
        app, store, settings, clock, secret, monkeypatch):
    c = browser(app)
    assert password_step(c).headers["location"] == "/login/code"

    def turn_off():
        totp.disable(store, "zach")
        sessions.Sessions(store).delete_user("zach")

    hook_before_record(monkeypatch, app, turn_off)
    assert code_step(c, totp.code_at(secret, clock.now)).status_code == 409
    assert not signed_in(c) and records(settings) == {}


def test_r2_an_unchanged_state_still_signs_in(app, store, settings, clock, secret, monkeypatch):
    # Another user's change meanwhile is no reason to refuse.
    hook_before_record(monkeypatch, app, lambda: cli_like_enable(store, "other"))
    c = full_sign_in(app, clock, secret)
    assert signed_in(c)


def test_r2_every_change_path_writes_totp_json_before_ending_sessions(app, store, settings, clock, secret,
                                                                         monkeypatch, capsys):
    """The ordering the re-check relies on: at each session delete, totp.json
    already holds the new state (CLI enable / replace / disable, console
    confirm / disable)."""
    seen = []

    def secret_now(user):
        entry = totp.state(store, user)[1]
        return entry["secret"] if entry else None

    for cls_name in ("delete_user", "delete_user_except"):
        real = getattr(sessions.Sessions, cls_name)

        def spy(self, user, *a, _real=real, **kw):
            seen.append(secret_now(user))
            return _real(self, user, *a, **kw)

        monkeypatch.setattr(sessions.Sessions, cls_name, spy)
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(settings.data_dir))
    key = totp.new_secret()
    assert cli.main(["totp", "enable", "--username", "other", "--secret", key, "--code",
                     totp.code_at(key, clock.now)]) == 0
    assert seen[-1] == key
    key2 = totp.new_secret()
    assert cli.main(["totp", "enable", "--replace", "--username", "other", "--secret", key2, "--code",
                     totp.code_at(key2, clock.now)]) == 0
    assert seen[-1] == key2
    assert cli.main(["totp", "disable", "--username", "other"]) == 0
    assert seen[-1] is None
    capsys.readouterr()
    # Console: confirm, then turn off.
    c = sign_in_password_only(app)
    post(c, "/api/totp/setup", {"action": "start"})
    new = c.get("/settings").text.split('id="totp-secret">')[1].split("<")[0].replace(" ", "")
    assert post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": totp.code_at(new, clock.now)}
                ).status_code == 200
    assert seen[-1] == new
    clock.advance(30)
    assert post(c, "/api/totp/disable", {"password": OTHER_PASSWORD, "code": totp.code_at(new, clock.now)}
                ).status_code == 200
    assert seen[-1] is None


# -- 3. Settings' changes check the code under the same lock ---------------------------------------------------

def hook_after_first_update(monkeypatch, change):
    """change() right after the request's first locked update of totp.json
    (old code: between verify() and disable()/replace_recovery())."""
    real = totp._update
    state = {"done": False, "inside": False}

    def update(store, fn):
        if state["inside"]:
            return real(store, fn)
        result = real(store, fn)
        if not state["done"]:
            state["done"] = True
            state["inside"] = True
            try:
                change()
            finally:
                state["inside"] = False
        return result

    monkeypatch.setattr(totp, "_update", update)


def test_r3_turning_off_with_an_old_key_never_removes_its_replacement(app, store, clock, secret, monkeypatch):
    c = full_sign_in(app, clock, secret)
    clock.advance(30)
    code = totp.code_at(secret, clock.now)
    replacement = {}

    def cli_replace():
        replacement["key"], replacement["codes"] = totp.new_secret(), None
        replacement["codes"], _ = totp.enable(store, "zach", replacement["key"], 0, replace=True)

    hook_after_first_update(monkeypatch, cli_replace)
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": code})
    assert r.status_code == 200, r.text  # it turned off the key the code was for
    state, entry = totp.state(store, "zach")
    assert state == totp.ON and entry["secret"] == replacement["key"]
    assert totp.verify(store, "zach", replacement["codes"][0]).ok


def test_r3_new_recovery_codes_with_an_old_key_never_land_on_its_replacement(app, store, clock, secret, monkeypatch):
    c = full_sign_in(app, clock, secret)
    clock.advance(30)
    code = totp.code_at(secret, clock.now)
    replacement = {}

    def cli_replace():
        replacement["key"] = totp.new_secret()
        replacement["codes"], _ = totp.enable(store, "zach", replacement["key"], 0, replace=True)

    hook_after_first_update(monkeypatch, cli_replace)
    r = post(c, "/api/totp/recovery-codes", {"password": PASSWORD, "code": code})
    assert r.status_code == 200, r.text
    console_codes = r.json()["recovery"]
    state, entry = totp.state(store, "zach")
    assert state == totp.ON and entry["secret"] == replacement["key"]
    # The replacement's own codes still work; the console's never applied to it.
    assert not totp.verify(store, "zach", console_codes[0]).ok
    assert totp.verify(store, "zach", replacement["codes"][0]).ok


def test_r3_a_replacement_before_the_check_refuses_the_old_code(app, store, clock, secret, monkeypatch):
    c = full_sign_in(app, clock, secret)
    clock.advance(30)
    code = totp.code_at(secret, clock.now)
    key = totp.new_secret()
    real = totp._update
    first = []

    def update(s, fn):
        if not first:
            first.append(1)
            totp.enable(store, "zach", key, 0, replace=True)
        return real(s, fn)

    monkeypatch.setattr(totp, "_update", update)
    assert post(c, "/api/totp/disable", {"password": PASSWORD, "code": code}).status_code == 403
    assert totp.state(store, "zach")[1]["secret"] == key


def test_r3_the_code_is_consumed_in_the_same_update_as_the_change(store, clock):
    key = totp.new_secret()
    codes, _ = totp.enable(store, "zach", key, 0)
    calls = []
    real = totp._update
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(totp, "_update", lambda s, fn: calls.append(1) or real(s, fn))
        found = totp.new_recovery_with_code(store, "zach", codes[3])
    assert len(calls) == 1 and found.ok and found.kind == "recovery" and found.left == 9
    assert len(found.codes) == 10 and not totp.verify(store, "zach", codes[3]).ok
    assert totp.verify(store, "zach", found.codes[0]).ok
    code = totp.code_at(key, clock.now)
    with pytest.MonkeyPatch.context() as mp:
        calls.clear()
        mp.setattr(totp, "_update", lambda s, fn: calls.append(1) or real(s, fn))
        assert totp.disable_with_code(store, "zach", code).ok
    assert len(calls) == 1 and totp.state(store, "zach") == (totp.NONE, None)


def test_r3_console_enrolment_never_replaces_an_entry_set_up_meanwhile(app, store, clock, monkeypatch):
    c = sign_in_password_only(app)
    post(c, "/api/totp/setup", {"action": "start"})
    new = c.get("/settings").text.split('id="totp-secret">')[1].split("<")[0].replace(" ", "")
    real = totp._update
    first = []

    def update(s, fn):
        if not first:
            first.append(1)
            set_entry(store, "other", None)  # a damaged entry counts as one too
        return real(s, fn)

    monkeypatch.setattr(totp, "_update", update)
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": totp.code_at(new, clock.now)})
    assert r.status_code == 409 and "meanwhile" in r.json()["error"]
    assert json.loads((store.dir / totp.FILE).read_text())["users"]["other"] is None


# -- 4. audit rotation against a paused writer -------------------------------------------------------------------

def test_r4_two_rotations_while_a_writer_pauses_never_lose_its_entry(settings, monkeypatch):
    monkeypatch.setattr(audit, "ROTATE_AT", 300)
    monkeypatch.setattr(audit, "ROTATE_LOCK_WAIT", 0.2)
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("start", "zach", None, "small", t=1)])  # under ROTATE_AT
    paused, go = threading.Event(), threading.Event()
    real_line_of = audit.line_of

    def line_of(item):
        # Writer A pauses with audit.log open, right before its write.
        if threading.current_thread().name == "writer-a" and not paused.is_set():
            paused.set()
            assert go.wait(10)
        return real_line_of(item)

    monkeypatch.setattr(audit, "line_of", line_of)
    errors = []

    def writer_a():
        try:
            audit.append(s, [audit.entry("from_a", "zach", "cli", "written by the paused writer", t=2)])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    a = threading.Thread(target=writer_a, name="writer-a")
    a.start()
    assert paused.wait(10)
    # Writer B: three long entries, each past ROTATE_AT: two rotations are
    # due while A holds its descriptor (old code: A's file is rotated to
    # audit.log.1, then replaced by the next generation).
    for i in range(3):
        audit.append(s, [audit.entry("from_b", "zach", None, f"b{i} " + "x" * 280, t=3 + i)])
    go.set()
    a.join(10)
    assert not errors
    found = audit.read(s, 1000)
    assert [e["detail"] for e in found if e["event"] == "from_a"] == ["written by the paused writer"]
    assert sorted(e["detail"][:2] for e in found if e["event"] == "from_b") == ["b0", "b1", "b2"]
    # Once A is done, rotation works again.
    audit.append(s, [audit.entry("after", t=9)])
    assert (settings.data_dir / audit.OLD).exists()


def test_r4_an_append_that_cant_get_the_lock_raises_and_the_console_counts_it(settings, monkeypatch):
    monkeypatch.setattr(audit, "APPEND_LOCK_WAIT", 0.2, raising=False)
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("first", t=1)])
    fd = os.open(str(settings.data_dir / "audit.log.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)  # a rotation in progress elsewhere
        start = time.monotonic()
        with pytest.raises(OSError):
            audit.append(s, [audit.entry("blocked", t=2)])
        assert time.monotonic() - start < 5
        log = audit.AuditLog(s)
        log.record("blocked_too")
        assert wait_until(lambda: log.dropped == 1)
    finally:
        os.close(fd)
    log.record("later")
    assert log.flush(5)
    events = [(e["event"], e["detail"]) for e in audit.read(s, 100)]
    assert ("dropped", "1 entries") in events and ("later", None) in events
    assert ("blocked", None) not in events


def wait_until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


# -- 5. the alert rate limit covers summaries and their retries ---------------------------------------------------

def failing_sender(calls):
    def send(url, text):
        calls.append(text)
        raise urllib.error.HTTPError(url, 500, "boom", {}, None)
    return send


def settle(seconds=0.4):
    time.sleep(seconds)


def test_r5_a_summary_that_fails_fast_is_retried_with_backoff_not_every_tick():
    now = [1000.0]
    calls = []
    sender = alerts.AlertSender(WEBHOOK, None, sender=failing_sender(calls), clock=lambda: now[0], tick=0.01)
    for i in range(25):
        sender.send(f"alert {i}")
    assert wait_until(lambda: len(calls) == 20)
    now[0] += alerts.WINDOW + 1  # the 5 suppressed are due as a summary
    assert wait_until(lambda: len(calls) == 21)
    settle()  # ~40 idle ticks
    assert len(calls) == 21 and "5 more sign-in alerts weren't sent" in calls[-1]
    now[0] += 29
    settle()
    assert len(calls) == 21
    now[0] += 1  # 30 s: the first retry
    assert wait_until(lambda: len(calls) == 22)
    now[0] += 59
    settle()
    assert len(calls) == 22
    now[0] += 1  # then 60 s
    assert wait_until(lambda: len(calls) == 23)
    settle()
    assert len(calls) == 23


def test_r5_summary_retries_count_against_the_windows_attempts():
    now = [1000.0]
    calls = []
    sender = alerts.AlertSender(WEBHOOK, None, sender=failing_sender(calls), clock=lambda: now[0], tick=0.01,
                                per_window=2)
    for i in range(4):
        sender.send(f"alert {i}")
    assert wait_until(lambda: len(calls) == 2)
    now[0] += alerts.WINDOW + 1  # window 2 starts: 2 attempts in it
    assert wait_until(lambda: len(calls) == 3)
    now[0] += 30
    assert wait_until(lambda: len(calls) == 4)
    # The backoff (60 s) passes, but the window's 2 attempts are spent.
    for _ in range(8):
        now[0] += 60
        settle(0.05)
    assert len(calls) == 4
    now[0] = 1000.0 + 2 * alerts.WINDOW + 2  # window 3
    assert wait_until(lambda: len(calls) == 5)
    # Alerts queued in that window share its attempts with the summary.
    sender.send("one more")
    sender.send("and another")
    assert wait_until(lambda: len(calls) == 6)
    settle()
    assert len(calls) == 6


def test_r5_a_summary_that_timed_out_is_not_resent_as_it_was():
    now = [1000.0]
    hold = threading.Event()
    calls = []

    def send(url, text):
        calls.append(text)
        if "more sign-in alert" in text and len([t for t in calls if "more sign-in alert" in t]) == 1:
            hold.wait(10)  # no answer in time; it may still arrive

    sender = alerts.AlertSender(WEBHOOK, None, sender=send, clock=lambda: now[0], tick=0.01, per_window=5,
                                deadline=0.2)
    try:
        for i in range(6):
            sender.send(f"alert {i}")
        assert wait_until(lambda: len(calls) == 5)
        now[0] += alerts.WINDOW + 1
        assert wait_until(lambda: len(calls) == 6)
        first = calls[-1]
        assert "1 more sign-in alert weren't sent" in first and "may repeat" not in first
        settle(0.8)  # the deadline passed several times over: nothing resent
        assert len(calls) == 6
        now[0] += alerts.SUMMARY_RETRY
        # PR #44 review round 2: at most one send in flight. The retry is
        # due, but the first summary's send is still running (no answer):
        # no second send starts until it ends (it used to start at once).
        settle(0.5)
        assert len(calls) == 6
        hold.set()
        assert wait_until(lambda: len(calls) == 7)
        second = calls[-1]
        assert second != first and "1 more sign-in alert weren't sent" in second
        assert "may repeat an earlier summary that got no answer" in second
        settle()
        assert len(calls) == 7
    finally:
        hold.set()


# -- 6. what a recovery code was used for -------------------------------------------------------------------------

def alert_app(settings, sent):
    app = web.create_app(dataclasses.replace(settings, discord_webhook_url=WEBHOOK), start_scheduler=False)
    app.state.console.alerts.sender = sent
    return app


class Sent(list):
    def __call__(self, url, text):
        self.append(text)


def recovery_alerts(app, sent):
    assert app.state.console.alerts.flush(5)
    return [t for t in sent if "recovery code used" in t]


def recovery_details(app):
    return [e["detail"] for e in audit_entries(app) if e["event"] == "recovery_used"]


def test_r6_recovery_code_used_to_turn_off_two_factor_sign_in(settings, store, clock, secret):
    sent = Sent()
    app = alert_app(settings, sent)
    c = full_sign_in(app, clock, secret, "192.0.2.5")
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": secret.codes[2]})
    assert r.status_code == 200, r.text
    assert recovery_alerts(app, sent) == [
        "**controllerd: recovery code used** to turn off two-factor sign-in for zach from 192.0.2.5"]
    assert recovery_details(app) == ["to turn off two-factor sign-in"]


def test_r6_recovery_code_used_to_make_new_recovery_codes(settings, store, clock, secret):
    sent = Sent()
    app = alert_app(settings, sent)
    c = full_sign_in(app, clock, secret, "192.0.2.6")
    r = post(c, "/api/totp/recovery-codes", {"password": PASSWORD, "code": secret.codes[2]})
    assert r.status_code == 200, r.text
    assert recovery_alerts(app, sent) == [
        "**controllerd: recovery code used** to make new recovery codes for zach from 192.0.2.6; "
        "the old ones no longer work"]
    assert recovery_details(app) == ["to make new recovery codes"]


def test_r6_recovery_code_used_to_sign_in(settings, store, clock, secret):
    sent = Sent()
    app = alert_app(settings, sent)
    c = browser(app, "192.0.2.7")
    assert password_step(c).headers["location"] == "/login/code"
    assert code_step(c, secret.codes[0]).status_code == 303
    assert recovery_alerts(app, sent) == [
        "**controllerd: recovery code used** to sign in zach from 192.0.2.7; 9 recovery codes left"]
    assert recovery_details(app) == ["to sign in; 9 left"]
