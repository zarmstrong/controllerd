"""Regressions from review rounds 1-2 of PR #47 (#44 rebased onto main): the
Settings page's two-factor changes."""

import threading

from controllerd import totp
from controllerd.auth import Users

from test_totp_web import (  # noqa: F401 - fixtures
    OTHER_PASSWORD, PASSWORD, app, clock, full_sign_in, page_csrf, post, secret, shown_secret,
    sign_in_password_only, store,
)


# 1: the change's audit entry and alert were queued by the request after
# the hash worker returned; a request cancelled meanwhile (shutdown) made
# the change with neither. They are now queued by the worker itself.
def test_the_changes_audit_and_alert_are_queued_by_the_worker(app, store, clock, secret, monkeypatch):
    c = full_sign_in(app, clock, secret)
    console = app.state.console
    request_threads, recorded = [], []
    real_succeeded = console.limits.succeeded
    monkeypatch.setattr(console.limits, "succeeded",
                        lambda held: request_threads.append(threading.current_thread()) or real_succeeded(held))
    real_record = console.audit.record
    monkeypatch.setattr(console.audit, "record",
                        lambda event, *a, **k: recorded.append((event, threading.current_thread()))
                        or real_record(event, *a, **k))
    clock.advance(30)
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": totp.code_at(secret, clock.now)})
    assert r.status_code == 200, r.text
    [(event, thread)] = [(e, t) for e, t in recorded if e == "totp_disabled"]
    assert request_threads and thread is not request_threads[-1]  # not the request's own thread


# 2: the session was checked before the (slow) password hash only: a
# password change landing during the hash still let the change through.
def test_a_password_change_during_the_hash_stops_the_change(app, store, clock, secret, monkeypatch):
    c = full_sign_in(app, clock, secret)
    console = app.state.console
    real = console.users.authenticate

    def changed_meanwhile(user, password):
        fp = real(user, password)  # checked against the old hash
        Users(store).set_password(user, "a brand new long password")
        return fp

    monkeypatch.setattr(console.users, "authenticate", changed_meanwhile)
    clock.advance(30)
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": totp.code_at(secret, clock.now)})
    assert r.status_code == 401
    assert totp.state(store, "zach")[0] == totp.ON


# 4: the enrolment's ten minutes were checked when the request arrived only;
# one that lapsed while the request waited for a worker still enabled.
def test_an_enrolment_that_lapses_while_waiting_isnt_enabled(app, store, clock, monkeypatch):
    c = sign_in_password_only(app)
    token = page_csrf(c)
    post(c, "/api/totp/setup", {"action": "start"}, token)
    key = shown_secret(c)
    console = app.state.console
    real = console.users.authenticate

    def slow(user, password):
        clock.advance(10)  # the hash (and the queue before it) took a while
        return real(user, password)

    monkeypatch.setattr(console.users, "authenticate", slow)
    clock.advance(595)
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": totp.code_at(key, clock.now)}, token)
    assert r.status_code == 400 and "timed out" in r.json()["error"]
    assert totp.state(store, "other") == (totp.NONE, None)


# r2#3: a recovery code spent at the sign-in code step was audited and
# alerted by the request after the worker returned; a request cancelled
# meanwhile spent the code with neither. The worker queues them now.
def test_a_recovery_code_spent_at_sign_in_is_reported_by_the_worker(app, store, clock, secret, monkeypatch):
    from test_totp_web import browser, code_step, password_step

    console = app.state.console
    request_threads, recorded = [], []
    real_succeeded = console.limits.succeeded
    monkeypatch.setattr(console.limits, "succeeded",
                        lambda held: request_threads.append(threading.current_thread()) or real_succeeded(held))
    real_record = console.audit.record
    monkeypatch.setattr(console.audit, "record",
                        lambda event, *a, **k: recorded.append((event, threading.current_thread()))
                        or real_record(event, *a, **k))
    c = browser(app)
    assert password_step(c).status_code == 303
    request_threads.clear()
    r = code_step(c, secret.codes[0])
    assert r.status_code == 303, r.text
    [(event, thread)] = [(e, t) for e, t in recorded if e == "recovery_used"]
    assert request_threads and thread is not request_threads[-1]
