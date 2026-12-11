"""Two-factor sign-in in the console (web.py): the code step after the
password, its pending marker, the sign-in limits, CONTROLLERD_REQUIRE_TOTP,
a totp.json that fails closed, recovery codes, and enrolment, turning off and
new recovery codes from the Settings page."""

import base64
import dataclasses
import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from controllerd import audit, sessions, totp, web
from controllerd.auth import Users
from controllerd.store import Store

from test_browser_boundaries import Receive, call, headers_of, run

PASSWORD = "a long enough password"
OTHER_PASSWORD = "another long password"


class Clock:
    """time.time, settable (codes, sessions, pending markers, the cookie signer)."""

    def __init__(self, monkeypatch):
        self.now = float(int(time.time()) // 30 * 30 + 10)  # 10 s into a step
        monkeypatch.setattr(time, "time", lambda: self.now)

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def store(settings):
    s = Store(settings.data_dir)
    Users(s).set_password("zach", PASSWORD)
    Users(s).set_password("other", OTHER_PASSWORD)
    return s


class Secret(str):
    """zach's key, with the recovery codes it was enabled with (.codes)."""

    codes: list = []


@pytest.fixture
def secret(store, clock):
    """zach has two-factor sign-in (other doesn't)."""
    key = Secret(totp.new_secret())
    key.codes, _ = totp.enable(store, "zach", key, 0)
    return key


def make(settings, **changes):
    return web.create_app(dataclasses.replace(settings, **changes), start_scheduler=False)


@pytest.fixture
def app(settings, store):
    return make(settings)


def browser(app, ip="testclient"):
    return TestClient(app, base_url="http://testserver", client=(ip, 50000))


def login_token(c):
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)


def password_step(c, user="zach", password=PASSWORD):
    return c.post("/login", data={"username": user, "password": password, "csrf": login_token(c)},
                  follow_redirects=False)


def code_token(c):
    page = c.get("/login/code", follow_redirects=False)
    assert page.status_code == 200, page.headers.get("location")
    return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)


def code_step(c, code, token=None):
    return c.post("/login/code", data={"code": code, "csrf": token or code_token(c)}, follow_redirects=False)


def payload(c) -> dict:
    cookie = c.cookies.get("controllerd_session")
    return json.loads(base64.b64decode(cookie.split(".")[0])) if cookie else {}


def records(settings) -> dict:
    return sessions.records(Store(settings.data_dir).read(sessions.FILE, {}))


def signed_in(c) -> bool:
    return c.get("/", follow_redirects=False).status_code == 200


def page_csrf(c) -> str:
    return re.search(r'name="csrf-token" content="([^"]+)"', c.get("/settings").text).group(1)


def audit_events(app) -> list:
    console = app.state.console
    assert console.audit.flush(5)
    return list(reversed(audit.read(console.store, 1000)))


def full_sign_in(app, clock, secret, ip="testclient"):
    c = browser(app, ip)
    assert password_step(c).status_code == 303
    r = code_step(c, totp.code_at(secret, clock.now))
    assert (r.status_code, r.headers["location"]) == (303, "/"), r.text
    return c


# -- the code step ------------------------------------------------------------------------------------------

def test_password_then_code_signs_in_and_the_pending_marker_is_not_a_session(app, settings, clock, secret):
    c = browser(app)
    r = password_step(c)
    assert (r.status_code, r.headers["location"]) == (303, "/login/code")
    # No session yet: no record, no sid, and the marker is nested.
    assert records(settings) == {}
    p = payload(c)
    assert "sid" not in p and "u" not in p and "fp" not in p
    # PR #44 review round 2: the marker also names the entry the password
    # step decided on ("e": totp.ident, a digest, never the secret), so a
    # code of a key replaced meanwhile doesn't complete it.
    assert set(p["pending"]) == {"u", "fp", "id", "at", "csrf", "e"} and p["pending"]["u"] == "zach"
    assert p["pending"]["e"] == totp.ident(totp.state(Store(settings.data_dir), "zach")[1])
    assert secret not in json.dumps(p)
    assert not signed_in(c)  # the dashboard sends it to /login
    assert c.post("/api/check", headers={"X-CSRF-Token": p["pending"]["csrf"]}).status_code == 401
    assert c.get("/partials/repos").status_code == 401
    page = c.get("/login/code")
    assert page.status_code == 200 and "authenticator app" in page.text
    r = code_step(c, totp.code_at(secret, clock.now))
    assert (r.status_code, r.headers["location"]) == (303, "/")
    assert "pending" not in payload(c) and payload(c)["sid"]
    assert [rec["u"] for rec in records(settings).values()] == ["zach"]
    assert signed_in(c)
    assert c.get("/login/code", follow_redirects=False).headers["location"] == "/"


def test_a_wrong_code_is_401_on_the_code_page_and_the_marker_stays(app, settings, clock, secret):
    c = browser(app)
    password_step(c)
    token = code_token(c)
    wrong = str((int(totp.code_at(secret, clock.now)) + 1) % 1_000_000).zfill(6)
    r = code_step(c, wrong, token)
    assert r.status_code == 401 and "That code isn&#39;t right" in r.text and 'action="/login/code"' in r.text
    assert records(settings) == {}
    assert code_step(c, totp.code_at(secret, clock.now), token).status_code == 303


def test_a_code_is_accepted_once(app, clock, secret):
    full_sign_in(app, clock, secret)
    c = browser(app)
    password_step(c)
    r = code_step(c, totp.code_at(secret, clock.now))
    assert r.status_code == 401  # its step was used by the first sign-in
    clock.advance(30)
    assert code_step(c, totp.code_at(secret, clock.now)).status_code == 303


def test_the_pending_marker_expires_after_5_minutes(app, settings, clock, secret):
    c = browser(app)
    password_step(c)
    token = code_token(c)
    clock.advance(301)
    r = code_step(c, totp.code_at(secret, clock.now), token)
    assert r.status_code == 400 and "Sign in again" in r.text and 'action="/login"' in r.text
    assert records(settings) == {} and "pending" not in payload(c)
    assert c.get("/login/code", follow_redirects=False).headers["location"] == "/login"


def test_the_pending_marker_cant_be_used_twice(app, settings, clock, secret):
    c = browser(app)
    password_step(c)
    token = code_token(c)
    copy = browser(app)
    copy.cookies.set("controllerd_session", c.cookies.get("controllerd_session"))
    assert code_step(c, totp.code_at(secret, clock.now), token).status_code == 303
    clock.advance(30)  # a new, valid code
    r = code_step(copy, totp.code_at(secret, clock.now), token)
    assert r.status_code == 400 and len(records(settings)) == 1


def test_a_password_changed_after_the_password_step_ends_the_pending_sign_in(app, store, settings, clock, secret):
    c = browser(app)
    password_step(c)
    token = code_token(c)
    Users(store).set_password("zach", "a brand new long password")
    r = code_step(c, totp.code_at(secret, clock.now), token)
    assert r.status_code == 400 and records(settings) == {}
    # No code was checked: the code is still unused.
    assert totp.state(store, "zach")[1]["last_step"] == 0


def test_two_factor_turned_off_meanwhile_ends_the_pending_sign_in(app, store, settings, clock, secret):
    c = browser(app)
    password_step(c)
    token = code_token(c)
    totp.disable(store, "zach")
    assert code_step(c, "123456", token).status_code == 400 and records(settings) == {}


def test_a_new_password_sign_in_replaces_the_pending_marker(app, clock, secret):
    c = browser(app)
    password_step(c)
    first = payload(c)["pending"]["id"]
    password_step(c)
    assert payload(c)["pending"]["id"] != first


# -- the sign-in limits -------------------------------------------------------------------------------------

def test_five_wrong_codes_lock_the_client_out(app, clock, secret):
    c = browser(app, "192.0.2.10")
    assert password_step(c).status_code == 303
    token = code_token(c)
    right = totp.code_at(secret, clock.now)
    wrong = str((int(right) + 1) % 1_000_000).zfill(6)
    for _ in range(5):
        assert code_step(c, wrong, token).status_code == 401
    r = code_step(c, right, token)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert password_step(c).status_code == 429  # the password step too
    # The right password didn't reset the count (another client still can).
    assert password_step(browser(app, "192.0.2.11")).status_code == 303


def test_a_blocked_client_is_refused_before_its_code_body_is_read(app, clock, secret):
    c = browser(app, "127.0.0.1")
    password_step(c)
    token = code_token(c)
    for _ in range(5):
        code_step(c, "000000" if totp.code_at(secret, clock.now) != "000000" else "111111", token)
    cookie = c.cookies.get("controllerd_session")
    body = f"code=123456&csrf={token}".encode()
    receive = Receive([body])
    status, hdrs, _ = run(call(app, "POST", "/login/code", headers_of(
        ("Host", "testserver"), ("Cookie", f"controllerd_session={cookie}"),
        ("Content-Type", "application/x-www-form-urlencoded"), ("Content-Length", str(len(body)))), receive))
    assert status == 429 and receive.calls == 0 and hdrs["retry-after"]


def test_the_password_steps_and_codes_share_the_limits(app, clock, secret):
    """A stolen password can't reset the limits between code guesses: the
    right password only gives back its own attempt."""
    c = browser(app, "192.0.2.20")
    wrong = str((int(totp.code_at(secret, clock.now)) + 1) % 1_000_000).zfill(6)
    for _ in range(4):
        assert password_step(c).status_code == 303
        assert code_step(c, wrong).status_code == 401
    assert password_step(c).status_code == 303
    assert code_step(c, wrong).status_code == 401  # the 5th wrong code
    assert password_step(c).status_code == 429


def test_a_code_accepted_clears_the_limits(app, clock, secret):
    c = browser(app, "192.0.2.30")
    password_step(c)
    for _ in range(3):
        code_step(c, "999999" if totp.code_at(secret, clock.now) != "999999" else "888888")
    code_step(c, totp.code_at(secret, clock.now))
    assert app.state.console.limits.blocked(app.state.console.limits.client("192.0.2.30")) == 0
    assert "ip:192.0.2.30" not in app.state.console.limits.clients._hits


def test_a_busy_hash_gate_refuses_the_code_with_429_and_gives_the_attempt_back(app, clock, secret, monkeypatch):
    from controllerd import hashgate

    c = browser(app, "192.0.2.40")
    password_step(c)
    token = code_token(c)
    console = app.state.console

    async def refuse(key, fn, *args, refund=None):
        refund()
        raise hashgate.Refused(hashgate.FULL)

    monkeypatch.setattr(console.hash_gate, "run", refuse)
    r = code_step(c, totp.code_at(secret, clock.now), token)
    assert r.status_code == 429 and r.headers["Retry-After"] == str(hashgate.RETRY_AFTER)
    assert "ip:192.0.2.40" not in console.limits.clients._hits


# -- CONTROLLERD_REQUIRE_TOTP and a totp.json that fails closed ---------------------------------------------

def test_require_totp_refuses_a_user_without_it(settings, store, clock, secret):
    app = make(settings, require_totp=True)
    c = browser(app)
    r = password_step(c, "other", OTHER_PASSWORD)
    assert r.status_code == 403
    assert "Two-factor sign-in is required" in r.text and "controllerd totp enable --username other" in r.text
    assert records(settings) == {} and "sid" not in payload(c) and "pending" not in payload(c)
    assert "/api/totp" not in r.text and "secret" not in r.text.lower()  # no enrolment offered
    # The right password counted as a success: its keys are clear.
    assert "ip:testclient" not in app.state.console.limits.clients._hits
    # A user with two-factor sign-in still signs in.
    full_sign_in(app, clock, secret)


def test_a_malformed_entry_refuses_that_user_only(app, store, settings, clock, secret):
    doc = json.loads((settings.data_dir / totp.FILE).read_text())
    doc["users"]["zach"]["recovery"] = "broken"
    (settings.data_dir / totp.FILE).write_text(json.dumps(doc))
    r = password_step(browser(app))
    assert r.status_code == 503 and "controllerd totp enable --replace --username zach" in r.text
    assert records(settings) == {}
    assert password_step(browser(app), "other", OTHER_PASSWORD).status_code == 303
    assert [rec["u"] for rec in records(settings).values()] == ["other"]


@pytest.mark.parametrize("content", ["not json", "[]", '{"users": "x"}'])
def test_an_unreadable_totp_json_refuses_every_sign_in_with_503(app, settings, clock, secret, content):
    (settings.data_dir / totp.FILE).write_text(content)
    for user, password in (("zach", PASSWORD), ("other", OTHER_PASSWORD)):
        r = password_step(browser(app), user, password)
        assert r.status_code == 503 and "totp.json" in r.text, user
    assert records(settings) == {}
    assert (settings.data_dir / totp.FILE).read_text() == content  # never rewritten


def test_totp_json_unreadable_at_the_code_step_is_503(app, settings, clock, secret):
    c = browser(app)
    password_step(c)
    token = code_token(c)
    (settings.data_dir / totp.FILE).write_text("{broken")
    r = code_step(c, totp.code_at(secret, clock.now), token)
    assert r.status_code == 503 and records(settings) == {}


def test_refusals_before_the_check_read_no_data_file(app, clock, secret, monkeypatch):
    """A blocked client and an expired marker are answered from memory and
    the cookie only: no users.json, sessions.json or totp.json read."""
    c = browser(app, "192.0.2.50")
    password_step(c)
    token = code_token(c)
    for _ in range(5):
        code_step(c, "000000" if totp.code_at(secret, clock.now) != "000000" else "111111", token)
    reads = []
    counting = {"on": False}
    real_bytes, real_read = Store.read_bytes, Store.read

    def read_bytes(self, name, limit):
        if counting["on"]:
            reads.append(name)
        return real_bytes(self, name, limit)

    def read(self, name, default):
        if counting["on"]:
            reads.append(name)
        return real_read(self, name, default)

    monkeypatch.setattr(Store, "read_bytes", read_bytes)
    monkeypatch.setattr(Store, "read", read)
    counting["on"] = True
    assert code_step(c, "123456", token).status_code == 429  # blocked client
    counting["on"] = False
    expired = browser(app, "192.0.2.51")
    password_step(expired)
    token = code_token(expired)
    clock.advance(400)
    counting["on"] = True
    assert code_step(expired, "123456", token).status_code == 400  # expired marker
    counting["on"] = False
    assert reads == []


# -- recovery codes ------------------------------------------------------------------------------------------

def test_a_recovery_code_signs_in_once_and_the_dashboard_says_how_many_are_left(app, settings, clock, secret):
    code = secret.codes[0]
    c = browser(app)
    password_step(c)
    r = code_step(c, code.upper().replace("-", ""))
    assert r.status_code == 303
    assert "You signed in with a recovery code. 9 recovery codes left" in c.get("/").text
    assert "You signed in with a recovery code" not in c.get("/").text  # shown once
    other = browser(app)
    password_step(other)
    assert code_step(other, code).status_code == 401  # used up
    events = [e["event"] for e in audit_events(app)]
    assert "recovery_used" in events


# -- enrolment and changes from the Settings page -----------------------------------------------------------

def sign_in_password_only(app, user="other", password=OTHER_PASSWORD, ip="testclient"):
    c = browser(app, ip)
    r = password_step(c, user, password)
    assert (r.status_code, r.headers["location"]) == (303, "/"), r.text
    return c


def post(c, path, body, token=None):
    return c.post(path, json=body, headers={"X-CSRF-Token": token or page_csrf(c)})


def shown_secret(c) -> str:
    m = re.search(r'id="totp-secret">([^<]+)<', c.get("/settings").text)
    return m.group(1).replace(" ", "") if m else ""


def test_console_enrolment_needs_the_password_and_a_code_and_never_stores_an_unconfirmed_secret(
        app, store, settings, clock):
    c = sign_in_password_only(app)
    other_session = sign_in_password_only(app)
    token = page_csrf(c)
    assert post(c, "/api/totp/setup", {"action": "start"}, token).json() == {"ok": True}
    key = shown_secret(c)
    assert totp.secret_key(key) is not None
    # In the signed cookie only, until confirmed.
    assert payload(c)["totp_new"]["secret"] == key
    assert not (settings.data_dir / totp.FILE).exists() or "other" not in (settings.data_dir / totp.FILE).read_text()
    page = c.get("/settings").text
    assert "otpauth://totp/controllerd:other?secret=" + key in page and "There's no QR code" in page
    code = totp.code_at(key, clock.now)
    r = post(c, "/api/totp/confirm", {"password": "wrong password!!", "code": code}, token)
    assert r.status_code == 403 and totp.state(store, "other") == (totp.NONE, None)
    wrong = str((int(code) + 1) % 1_000_000).zfill(6)
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": wrong}, token)
    assert r.status_code == 403 and totp.state(store, "other") == (totp.NONE, None)
    assert post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD}, token).status_code == 400
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": code}, token)
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["recovery"]) == 10 and data["signed_out"] == 1
    state, entry = totp.state(store, "other")
    assert state == totp.ON and entry["secret"] == key and entry["last_step"] == totp.step_at(clock.now)
    assert "totp_new" not in payload(c)
    # This session stays; the other one was signed out.
    assert signed_in(c) and not signed_in(other_session)
    # The recovery codes are never in a page.
    assert all(code not in c.get("/settings").text for code in data["recovery"])
    # The next sign-in asks for a code.
    assert password_step(browser(app), "other", OTHER_PASSWORD).headers["location"] == "/login/code"


def test_an_enrolment_expires_after_10_minutes(app, store, clock):
    c = sign_in_password_only(app)
    token = page_csrf(c)
    post(c, "/api/totp/setup", {"action": "start"}, token)
    key = shown_secret(c)
    clock.advance(601)
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": totp.code_at(key, clock.now)}, token)
    assert r.status_code == 400 and totp.state(store, "other") == (totp.NONE, None)
    assert shown_secret(c) == ""


def test_an_enrolment_cookie_is_bound_to_its_user(app, store, clock):
    c = sign_in_password_only(app)
    post(c, "/api/totp/setup", {"action": "start"})
    cookie = c.cookies.get("controllerd_session")
    raw = json.loads(base64.b64decode(cookie.split(".")[0]))
    assert raw["totp_new"]["u"] == "other"


def test_setup_cancel_and_setup_when_already_on(app, store, clock, secret):
    c = sign_in_password_only(app)
    token = page_csrf(c)
    post(c, "/api/totp/setup", {"action": "start"}, token)
    assert post(c, "/api/totp/setup", {"action": "cancel"}, token).status_code == 200
    assert "totp_new" not in payload(c) and shown_secret(c) == ""
    assert post(c, "/api/totp/setup", {"action": "nope"}, token).status_code == 400
    z = full_sign_in(app, clock, secret)
    assert post(z, "/api/totp/setup", {"action": "start"}).status_code == 409


def test_turning_it_off_needs_the_password_and_a_code_and_signs_other_sessions_out(app, store, clock, secret):
    c = full_sign_in(app, clock, secret)
    clock.advance(30)
    other = full_sign_in(app, clock, secret, "192.0.2.60")
    token = page_csrf(c)
    clock.advance(30)
    code = totp.code_at(secret, clock.now)
    assert post(c, "/api/totp/disable", {"password": "wrong password!!", "code": code}, token).status_code == 403
    assert post(c, "/api/totp/disable", {"password": PASSWORD, "code": "000000" if code != "000000" else "111111"},
                token).status_code == 403
    assert totp.state(store, "zach")[0] == totp.ON
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": code}, token)
    assert r.status_code == 200 and r.json()["signed_out"] == 1
    assert totp.state(store, "zach") == (totp.NONE, None)
    assert signed_in(c) and not signed_in(other)


def test_turning_it_off_with_a_recovery_code(app, store, clock, secret):
    c = full_sign_in(app, clock, secret)
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": secret.codes[4]})
    assert r.status_code == 200 and totp.state(store, "zach") == (totp.NONE, None)
    assert "recovery_used" in [e["event"] for e in audit_events(app)]


def test_require_totp_keeps_it_from_being_turned_off_in_the_console(settings, store, clock, secret):
    app = make(settings, require_totp=True)
    c = full_sign_in(app, clock, secret)
    clock.advance(30)
    r = post(c, "/api/totp/disable", {"password": PASSWORD, "code": totp.code_at(secret, clock.now)})
    assert r.status_code == 409 and "CONTROLLERD_REQUIRE_TOTP" in r.json()["error"]
    assert totp.state(store, "zach")[0] == totp.ON


def test_new_recovery_codes_from_the_console(app, store, clock, secret):
    c = full_sign_in(app, clock, secret)
    clock.advance(30)
    r = post(c, "/api/totp/recovery-codes", {"password": PASSWORD, "code": totp.code_at(secret, clock.now)})
    assert r.status_code == 200
    new = r.json()["recovery"]
    assert len(new) == 10 and not set(new) & set(secret.codes)
    assert not totp.verify(store, "zach", secret.codes[0]).ok
    assert totp.verify(store, "zach", new[0]).ok
    assert signed_in(c)


def test_wrong_codes_in_settings_count_against_the_sign_in_limits(app, store, clock):
    c = sign_in_password_only(app, ip="192.0.2.70")
    token = page_csrf(c)
    post(c, "/api/totp/setup", {"action": "start"}, token)
    key = shown_secret(c)
    right = totp.code_at(key, clock.now)
    wrong = str((int(right) + 1) % 1_000_000).zfill(6)
    for _ in range(5):
        assert post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": wrong}, token).status_code == 403
    r = post(c, "/api/totp/confirm", {"password": OTHER_PASSWORD, "code": right}, token)
    assert r.status_code == 429 and r.headers["Retry-After"]
    assert totp.state(store, "other") == (totp.NONE, None)


def test_a_session_signed_out_while_the_body_arrives_stops_the_change(app, store, settings, clock):
    c = sign_in_password_only(app, ip="127.0.0.1")
    token = page_csrf(c)
    post(c, "/api/totp/setup", {"action": "start"}, token)
    key = shown_secret(c)
    cookie = c.cookies.get("controllerd_session")
    body = json.dumps({"password": OTHER_PASSWORD, "code": totp.code_at(key, clock.now)}).encode()
    console = app.state.console

    class SignOutFirst(Receive):
        async def __call__(self):
            if self.calls == 0:
                console.sessions.delete_user("other")
            return await super().__call__()

    status, _, text = run(call(app, "POST", "/api/totp/confirm", headers_of(
        ("Host", "testserver"), ("Cookie", f"controllerd_session={cookie}"), ("X-CSRF-Token", token),
        ("Content-Type", "application/json"), ("Content-Length", str(len(body)))), SignOutFirst([body])))
    assert status == 401, text
    assert totp.state(store, "other") == (totp.NONE, None)


def test_a_password_change_while_the_body_arrives_stops_the_change(app, store, clock, secret):
    c = full_sign_in(app, clock, secret, "127.0.0.1")
    token = page_csrf(c)
    cookie = c.cookies.get("controllerd_session")
    clock.advance(30)
    body = json.dumps({"password": PASSWORD, "code": totp.code_at(secret, clock.now)}).encode()

    class NewPasswordFirst(Receive):
        async def __call__(self):
            if self.calls == 0:
                Users(store).set_password("zach", "a changed long password")
            return await super().__call__()

    status, _, _ = run(call(app, "POST", "/api/totp/disable", headers_of(
        ("Host", "testserver"), ("Cookie", f"controllerd_session={cookie}"), ("X-CSRF-Token", token),
        ("Content-Type", "application/json"), ("Content-Length", str(len(body)))), NewPasswordFirst([body])))
    assert status == 401
    assert totp.state(store, "zach")[0] == totp.ON


def test_the_settings_page_shows_each_state(app, store, settings, clock, secret):
    z = full_sign_in(app, clock, secret)
    page = z.get("/settings").text
    assert "On for zach" in page and "10 recovery codes left" in page and 'id="totp-manage"' in page
    o = sign_in_password_only(app)
    assert "Off for other" in o.get("/settings").text and 'id="totp-setup"' in o.get("/settings").text
    doc = json.loads((settings.data_dir / totp.FILE).read_text())
    doc["users"]["zach"]["last_step"] = "x"
    (settings.data_dir / totp.FILE).write_text(json.dumps(doc))
    assert "damaged" in z.get("/settings").text
    (settings.data_dir / totp.FILE).write_text("nope")
    assert "can't read its two-factor settings" in z.get("/settings").text
