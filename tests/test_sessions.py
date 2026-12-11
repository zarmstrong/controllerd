"""Server-side sessions (sessions.py, web.py), sign-in limits that survive a
restart (auth.py: login_limits.json, the saver, `controllerd unlock`) and
HSTS (boundary.SecurityHeaders)."""

import asyncio
import base64
import dataclasses
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from controllerd import auth, cli, readiness, sessions, web
from controllerd.auth import LoginLimiter, Users
from controllerd.config import ConfigError, Settings
from controllerd.store import Store

from test_browser_boundaries import Receive, action_headers, call, client_for, login, make_app, page_token, \
    session_cookie

PASSWORD = "a long enough password"
OTHER_PASSWORD = "another long password"


# -- helpers -----------------------------------------------------------------------------------------------

class Clock:
    """time.time, settable (the sessions' and the cookie signer's clock)."""

    def __init__(self, monkeypatch):
        self.now = float(int(time.time()))
        monkeypatch.setattr(time, "time", lambda: self.now)

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def app(settings):
    store = Store(settings.data_dir)
    Users(store).set_password("zach", PASSWORD)
    Users(store).set_password("other", OTHER_PASSWORD)
    return web.create_app(settings, start_scheduler=False)


def sign_in(app, user="zach", password=PASSWORD, ua="TestBrowser/1.0", client=None):
    c = client or TestClient(app, base_url="http://testserver")
    page = c.get("/login")
    csrf = page.text.split('name="csrf" value="')[1].split('"')[0]
    r = c.post("/login", data={"username": user, "password": password, "csrf": csrf},
               headers={"User-Agent": ua}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/", r.text
    c.csrf = c.get("/").text.split('name="csrf-token" content="')[1].split('"')[0]
    return c


def copy_of(app, c):
    """Another browser holding a copy of c's cookie."""
    other = TestClient(app, base_url="http://testserver")
    other.cookies.set("controllerd_session", c.cookies.get("controllerd_session"))
    return other


def records(settings) -> dict:
    return sessions.records(Store(settings.data_dir).read(sessions.FILE, {}))


def signed_in(c) -> bool:
    r = c.get("/", follow_redirects=False)
    assert r.status_code in (200, 303)
    return r.status_code == 200


def only_key(settings, user="zach") -> str:
    keys = [k for k, r in records(settings).items() if r["u"] == user]
    assert len(keys) == 1, keys
    return keys[0]


# -- the record ------------------------------------------------------------------------------------------

def test_sign_in_writes_a_hashed_record_and_the_cookie_names_it(app, settings):
    c = sign_in(app, ua="Mozilla/5.0 \x1b[31m<b>" + "x" * 300)
    raw = (settings.data_dir / sessions.FILE).read_text()
    key = only_key(settings)
    rec = records(settings)[key]
    assert set(json.loads(raw)["sessions"][key]) == {"u", "fp", "created", "seen", "ip", "ua"}
    assert rec["u"] == "zach" and rec["fp"] == Users(Store(settings.data_dir)).fingerprint("zach")
    assert rec["created"] == rec["seen"] and isinstance(rec["created"], int)
    assert rec["ip"] == "testclient"  # the same client the sign-in limits count
    assert rec["ua"].startswith("Mozilla/5.0 [31m<b>") and len(rec["ua"]) == 160  # printable, bounded
    assert (settings.data_dir / sessions.FILE).stat().st_mode & 0o777 == 0o600
    # Only the hash: the raw id (in the signed cookie) is nowhere in the file.
    payload = json.loads(base64.b64decode(c.cookies.get("controllerd_session").split(".")[0]))
    assert set(payload) == {"u", "fp", "csrf", "t", "sid"} and len(payload["sid"]) >= 43
    assert key == sessions.key_of(payload["sid"]) and payload["sid"] not in raw
    assert signed_in(c)


def test_a_copied_cookie_is_refused_after_sign_out(app, settings):
    c = sign_in(app)
    thief = copy_of(app, c)
    assert signed_in(thief)  # the copy works while the session lives
    r = c.post("/logout", data={"csrf": c.csrf}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert records(settings) == {}
    assert not signed_in(thief)
    assert not signed_in(c)


def test_cookie_without_a_record_or_with_the_wrong_user_is_signed_out(app, settings):
    c = sign_in(app)
    key = only_key(settings)
    store = Store(settings.data_dir)

    def rename(doc):
        doc["sessions"][key]["u"] = "other"  # the record names someone else
        return doc

    store.update(sessions.FILE, {}, rename)
    assert not signed_in(c)


@pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"sessions": [1]}',
                                     '{"sessions": {"zz": {"u": 1}}}', ""])
def test_a_bad_sessions_file_signs_out_and_never_fails_a_request(app, settings, content):
    c = sign_in(app)
    path = settings.data_dir / sessions.FILE
    path.write_text(content)
    assert not signed_in(c)
    assert c.get("/login").status_code == 200
    sign_in(app, client=c)  # and the next sign-in replaces the file
    assert len(records(settings)) == 1


def test_idle_timeout(app, settings, monkeypatch):
    clock = Clock(monkeypatch)
    settings.session_idle_timeout = 600
    app = web.create_app(settings, start_scheduler=False)
    c = sign_in(app)
    clock.advance(500)
    assert signed_in(c)  # a page load: activity
    clock.advance(500)
    assert signed_in(c)  # 500 s idle since the last page load
    clock.advance(601)
    key = only_key(settings)
    assert not signed_in(c)
    assert key not in records(settings)  # the lapsed record is deleted


def test_absolute_lifetime_is_not_renewed_by_use(app, settings, monkeypatch):
    clock = Clock(monkeypatch)
    settings.session_max_age = 3600
    settings.session_idle_timeout = 1800
    app = web.create_app(settings, start_scheduler=False)
    c = sign_in(app)
    for _ in range(4):
        clock.advance(890)
        assert signed_in(c)  # used every 15 minutes: never idle
    clock.advance(50)  # 3610 s after the sign-in
    assert not signed_in(c)


def test_idle_longer_than_max_age_is_max_age(settings):
    settings.session_max_age = 3600
    settings.session_idle_timeout = 7200
    assert settings.session_idle() == 3600
    assert web.create_app(settings, start_scheduler=False).state.console.sessions.idle == 3600


def test_polls_streams_and_static_files_dont_refresh_last_activity(app, settings, monkeypatch):
    clock = Clock(monkeypatch)
    c = sign_in(app)
    key = only_key(settings)
    seen = records(settings)[key]["seen"]
    job = app.state.console.jobs.submit("check", "Quick", "zach", lambda ctx: "done")
    clock.advance(120)
    assert c.get("/partials/repos").status_code == 200
    assert c.get(f"/api/jobs/{job.id}").status_code == 200
    assert c.get(f"/api/jobs/{job.id}/log").status_code == 200
    assert c.get(f"/api/jobs/{job.id}/stream").status_code == 200
    assert c.get("/static/app.css").status_code == 200
    assert records(settings)[key]["seen"] == seen
    assert c.get("/settings").status_code == 200  # a page load
    assert records(settings)[key]["seen"] == int(clock.now)
    clock.advance(120)
    r = c.post(f"/api/jobs/{job.id}/cancel", headers={"X-CSRF-Token": c.csrf})  # an action
    assert r.status_code == 409  # (already finished)
    assert records(settings)[key]["seen"] == int(clock.now)


def test_a_forgotten_tab_that_only_polls_times_out(app, settings, monkeypatch):
    clock = Clock(monkeypatch)
    settings.session_max_age, settings.session_idle_timeout = 86400, 600
    app = web.create_app(settings, start_scheduler=False)
    c = sign_in(app)
    for _ in range(5):
        clock.advance(110)
        assert c.get("/partials/repos").status_code == 200
    clock.advance(110)  # 660 s with only polls
    assert c.get("/partials/repos").status_code == 401


def test_last_activity_is_written_at_most_once_a_minute(app, settings, monkeypatch):
    clock = Clock(monkeypatch)
    c = sign_in(app)
    console = app.state.console
    writes = []
    real = console.sessions.touch
    monkeypatch.setattr(console.sessions, "touch", lambda key, now=None: writes.append(now) or real(key, now))
    for _ in range(5):
        clock.advance(10)
        assert signed_in(c)
    assert writes == []  # within a minute of the sign-in
    clock.advance(15)  # 65 s
    assert signed_in(c)
    assert signed_in(c)
    c.post("/api/jobs/nope/cancel", headers={"X-CSRF-Token": c.csrf})
    assert writes == [int(clock.now)]
    clock.advance(61)
    assert signed_in(c)
    assert len(writes) == 2


def test_the_last_activity_map_is_bounded():
    throttle = sessions.SeenThrottle(every=60, max_keys=3)
    for i in range(10):
        assert throttle.due(f"k{i}", 0, 1000)
    assert len(throttle) == 3
    assert not throttle.due("k9", 0, 1030)  # written 30 s ago
    assert throttle.due("k9", 0, 1061)
    assert not throttle.due("new", 990, 1000)  # the record itself was seen 10 s ago


def test_a_failed_activity_write_keeps_the_session_and_logs_one_line(app, settings, monkeypatch):
    clock = Clock(monkeypatch)
    c = sign_in(app)
    console = app.state.console
    events = []
    monkeypatch.setattr(console.log, "event", lambda *a: events.append(a))

    def broken(key, now=None):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(console.sessions, "touch", broken)
    clock.advance(120)
    assert signed_in(c)
    assert len(events) == 1 and "OSError" in events[0][2] and "still signed in" in events[0][2]
    cookie = c.cookies.get("controllerd_session")
    assert all(cookie not in " ".join(e) for e in events)


# -- sign-in and sign-out failures ------------------------------------------------------------------------

def test_a_session_that_cant_be_recorded_fails_the_sign_in(app, settings, monkeypatch):
    console = app.state.console

    def broken(*a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(console.sessions, "create", broken)
    c = TestClient(app, base_url="http://testserver")
    csrf = c.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    r = c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 503 and "couldn&#39;t record the session" in r.text
    assert not signed_in(c)
    # The password was right: the limiter counted it as the success it was.
    assert len(console.limits.clients) == 0 and len(console.limits.users) == 0


def test_a_sign_out_whose_record_cant_be_deleted_says_so(app, settings, monkeypatch):
    c = sign_in(app)
    console = app.state.console

    def broken(sid):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(console.sessions, "delete_id", broken)
    r = c.post("/logout", data={"csrf": c.csrf}, follow_redirects=False)
    assert r.status_code == 503 and "couldn&#39;t end the session" in r.text
    assert not signed_in(c)  # the cookie is cleared all the same
    assert len(records(settings)) == 1  # (the record lapses by its own times)


# -- revoking ----------------------------------------------------------------------------------------------

def test_sign_out_everywhere(app, settings):
    a = sign_in(app)
    b = sign_in(app)
    o = sign_in(app, "other", OTHER_PASSWORD)
    r = a.post("/api/sessions/revoke-all", headers={"X-CSRF-Token": a.csrf})
    assert r.status_code == 200 and r.json() == {"ok": True, "revoked": 2, "redirect": "/login"}
    assert not signed_in(a) and not signed_in(b)
    assert signed_in(o)
    assert [r["u"] for r in records(settings).values()] == ["other"]


def test_revoke_needs_the_csrf_header(app, settings):
    a = sign_in(app)
    assert a.post("/api/sessions/revoke-all").status_code == 403
    assert a.post("/api/sessions/revoke-all", headers={"X-CSRF-Token": a.csrf + "x"}).status_code == 403
    assert len(records(settings)) == 1


def test_revoke_one_session_of_ones_own_only(app, settings):
    a = sign_in(app, ua="Browser A")
    b = sign_in(app, ua="Browser B")
    o = sign_in(app, "other", OTHER_PASSWORD)
    recs = records(settings)
    key_b = next(k for k, r in recs.items() if r["ua"] == "Browser B")
    key_o = next(k for k, r in recs.items() if r["u"] == "other")
    for key in (key_o, "f" * 64, "nope", None, 5):
        r = a.post("/api/sessions/revoke", json={"key": key}, headers={"X-CSRF-Token": a.csrf})
        assert (r.status_code, r.json()) == (404, {"error": "No such session"}), key
    assert signed_in(o) and len(records(settings)) == 3
    r = a.post("/api/sessions/revoke", json={"key": key_b}, headers={"X-CSRF-Token": a.csrf})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert not signed_in(b) and signed_in(a) and signed_in(o)
    assert key_b not in records(settings)


def test_revoking_ones_current_session_signs_out_here(app, settings):
    a = sign_in(app)
    r = a.post("/api/sessions/revoke", json={"key": only_key(settings)}, headers={"X-CSRF-Token": a.csrf})
    assert r.json() == {"ok": True, "redirect": "/login"}
    assert not signed_in(a)


def test_a_revoke_landing_while_a_body_arrives_stops_the_action(settings):
    """The session is checked again where the action starts, after its body
    was read: a sign-out everywhere that lands meanwhile stops it."""
    app = make_app(settings, allowed_hosts=None)
    with client_for(app) as c:
        assert login(c).status_code == 303
        token = page_token(c)
        cookie = session_cookie(c)
    body = json.dumps({"ai_provider": "openai", "ai_model": "x"}).encode()

    async def scenario():
        release = asyncio.Event()
        receive = Receive([body], gate=release)
        action = asyncio.create_task(call(app, "POST", "/api/settings",
                                          action_headers(cookie, token, ("Content-Length", str(len(body)))),
                                          receive))
        for _ in range(200):  # signed in and CSRF checked: now waiting for the body
            if receive.calls:
                break
            await asyncio.sleep(0.01)
        assert receive.calls == 1
        status, _, _ = await call(app, "POST", "/api/sessions/revoke-all", action_headers(cookie, token))
        assert status == 200
        release.set()
        return await action

    status, _, text = asyncio.run(scenario())
    assert status == 401 and "Sign in again" in text
    assert not (settings.data_dir / "settings.json").exists()


def test_the_settings_page_lists_the_sessions_escaped(app, settings):
    a = sign_in(app, ua='Evil <script>alert("x")</script>')
    sign_in(app, ua="Other browser")
    sign_in(app, "other", OTHER_PASSWORD, ua="Not listed for zach")
    page = a.get("/settings").text
    assert "<script>alert" not in page
    assert "Evil &lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in page
    assert "Other browser" in page and "Not listed for zach" not in page
    assert page.count("This session") == 1
    mine = [k for k, r in records(settings).items() if r["u"] == "zach"]
    current = next(k for k in mine if records(settings)[k]["ua"].startswith("Evil"))
    other = next(k for k in mine if k != current)
    assert f'data-key="{other}"' in page and f'data-key="{current}"' not in page
    assert 'id="revoke-all"' in page and 'id="confirm-dialog"' in page


def test_health_static_and_refusals_never_read_sessions(app, settings, monkeypatch):
    console = app.state.console
    reads = []
    real = console.sessions._load
    monkeypatch.setattr(console.sessions, "_load", lambda: reads.append(1) or real())
    c = sign_in(app)
    reads.clear()
    for path in ("/healthz", "/readyz", "/static/app.css", "/favicon.ico"):
        assert c.get(path).status_code == 200, path
    assert reads == []


# -- caps and pruning --------------------------------------------------------------------------------------

class FakeClock:
    def __init__(self, now=1_000_000):
        self.now = now

    def __call__(self):
        return self.now


def test_at_most_twenty_sessions_per_user_the_least_recently_active_dropped(tmp_path):
    (tmp_path / "data").mkdir(mode=0o700)
    clock = FakeClock()
    s = sessions.Sessions(Store(tmp_path / "data"), max_age=10**6, idle=10**6, clock=clock)
    first = s.create("zach", "fp", "1.2.3.4", "ua")
    keep = s.create("zach", "fp", "1.2.3.4", "ua")
    clock.now += 1
    for _ in range(sessions.MAX_PER_USER - 2):
        s.create("zach", "fp", "1.2.3.4", "ua")
        clock.now += 1
    s.create("other", "fp", "1.2.3.4", "ua")
    s.touch(sessions.key_of(keep), clock.now)  # the oldest sign-in, but active now
    clock.now += 1
    s.create("zach", "fp", "1.2.3.4", "ua")
    recs = sessions.records(s.store.read(sessions.FILE, {}))
    assert sum(1 for r in recs.values() if r["u"] == "zach") == sessions.MAX_PER_USER
    assert sessions.key_of(first) not in recs and sessions.key_of(keep) in recs
    assert sum(1 for r in recs.values() if r["u"] == "other") == 1


def test_at_most_max_total_records_and_lapsed_ones_pruned_at_sign_in(tmp_path, monkeypatch):
    monkeypatch.setattr(sessions, "MAX_TOTAL", 5)
    (tmp_path / "data").mkdir(mode=0o700)
    clock = FakeClock()
    s = sessions.Sessions(Store(tmp_path / "data"), max_age=1000, idle=500, clock=clock)
    ids = []
    for i in range(7):
        ids.append(s.create(f"user{i}", "fp", "", ""))
        clock.now += 1
    recs = sessions.records(s.store.read(sessions.FILE, {}))
    assert sorted(recs) == sorted(sessions.key_of(i) for i in ids[2:])
    clock.now += 600  # all idle past 500 s
    s.create("late", "fp", "", "")
    assert [r["u"] for r in sessions.records(s.store.read(sessions.FILE, {})).values()] == ["late"]


def test_validate_and_lists(tmp_path):
    (tmp_path / "data").mkdir(mode=0o700)
    clock = FakeClock()
    s = sessions.Sessions(Store(tmp_path / "data"), max_age=1000, idle=100, clock=clock)
    sid = s.create("zach", "fp", "", "")
    assert s.validate(sid, "zach", "fp")[0] == sessions.OK
    assert s.validate(sid, "zach", "other fp")[0] == sessions.MISSING
    assert s.validate(sid, "other", "fp")[0] == sessions.MISSING
    assert s.validate(None, "zach", "fp")[0] == sessions.MISSING
    assert s.validate("unknown", "zach", "fp")[0] == sessions.MISSING
    clock.now += 100
    assert s.validate(sid, "zach", "fp")[0] == sessions.EXPIRED
    assert s.for_user("zach") == []
    assert s.delete_expired(sessions.key_of(sid)) is True


# -- the job stream ----------------------------------------------------------------------------------------

@pytest.fixture
def long_job(app):
    done = threading.Event()
    job = app.state.console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(20) and "done")
    yield job
    done.set()


def stream_for(c, job):
    started = time.monotonic()
    with c.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
        body = "".join(resp.iter_text())
    return body, time.monotonic() - started


def test_an_open_stream_ends_when_its_session_is_revoked(app, settings, long_job, monkeypatch):
    monkeypatch.setattr(web, "AUTH_RECHECK", 0.2)
    c = sign_in(app)
    key = only_key(settings)
    timer = threading.Timer(0.5, lambda: app.state.console.sessions.delete(key))
    timer.start()
    try:
        body, took = stream_for(c, long_job)
    finally:
        timer.cancel()
    assert took < 5 and "event: done" not in body


def test_the_stream_ends_at_the_records_lifetime_not_the_cookies(app, settings, long_job):
    """The cookie was signed just now ("t"), but the session's sign-in
    (its record's "created") was almost max-age ago."""
    c = sign_in(app)
    key = only_key(settings)

    def age(doc):
        doc["sessions"][key]["created"] = int(time.time()) - settings.session_max_age + 2
        return doc

    Store(settings.data_dir).update(sessions.FILE, {}, age)
    body, took = stream_for(c, long_job)
    assert took < 5 and "event: done" not in body


# -- the CLI -----------------------------------------------------------------------------------------------

def test_cli_sign_out_and_set_password_end_sessions(app, settings, capsys):
    a = sign_in(app)
    o = sign_in(app, "other", OTHER_PASSWORD)
    store = Store(settings.data_dir)
    args = cli.build_parser().parse_args(["sign-out", "--username", "zach"])
    assert cli.cmd_sign_out(settings, store, args) == 0
    assert "Signed out 1 session of zach." in capsys.readouterr().out
    assert not signed_in(a) and signed_in(o)
    assert cli.cmd_sign_out(settings, store, cli.build_parser().parse_args(["sign-out", "--all"])) == 0
    assert not signed_in(o) and records(settings) == {}
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["sign-out"])
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["sign-out", "--all", "--username", "zach"])


# -- persisted sign-in limits ------------------------------------------------------------------------------

def fail(c, user="zach"):
    csrf = c.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    return c.post("/login", data={"username": user, "password": "wrong password!", "csrf": csrf},
                  follow_redirects=False).status_code


def try_sign_in(c):
    csrf = c.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    return c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": csrf},
                  follow_redirects=False).status_code


def test_counts_survive_a_restart(app, settings):
    c = TestClient(app, base_url="http://testserver")
    assert [fail(c) for _ in range(5)] == [401] * 5
    assert fail(c) == 429
    assert app.state.console.saver.save() is True
    saved = json.loads((settings.data_dir / auth.LIMITS_FILE).read_text())
    assert len(saved["clients"]["ip:testclient"]) == 5 and len(saved["users"]["user:zach"]) == 5
    assert (settings.data_dir / auth.LIMITS_FILE).stat().st_mode & 0o777 == 0o600
    assert app.state.console.saver.save() is False  # unchanged: nothing written
    restarted = web.create_app(settings, start_scheduler=False)
    assert try_sign_in(TestClient(restarted, base_url="http://testserver")) == 429


def test_the_lifespan_saves_at_shutdown_and_bounds_it(app, settings, monkeypatch):
    with TestClient(app, base_url="http://testserver") as c:
        assert [fail(c) for _ in range(3)] == [401] * 3
    saved = json.loads((settings.data_dir / auth.LIMITS_FILE).read_text())
    assert len(saved["clients"]["ip:testclient"]) == 3
    # A stalled disk can't hold the shutdown: the stop waits at most its bound.
    stall = threading.Event()
    store = Store(settings.data_dir)
    limits = LoginLimiter()
    saver = web.LimitSaver(store, limits, web.ConsoleLog(write=lambda line: None), every=0.01)
    monkeypatch.setattr(auth, "save_limits", lambda *a, **kw: stall.wait(30))
    saver.start()
    started = time.monotonic()
    try:
        assert saver.stop(timeout=0.3) is False
        assert time.monotonic() - started < 2
    finally:
        stall.set()
    assert web.SAVE_WAIT <= 5


def test_shutdown_budget_with_the_final_save_fits_the_stop_grace_period():
    import re
    from pathlib import Path

    from controllerd import jobs as jobs_mod

    grace = re.search(r"stop_grace_period:\s*(\d+)s", (Path(__file__).parents[1] / "compose.yaml").read_text())
    assert grace and (readiness.JOIN_WAIT + jobs_mod.SHUTDOWN_WAIT + cli.GRACEFUL_SHUTDOWN + web.SAVE_WAIT
                      <= int(grace.group(1)))


def test_restore_converts_drops_and_clamps_times():
    lim = LoginLimiter(clock=lambda: 5000.0)
    wall = 1_800_000_000.0
    tables = {"clients": {"ip:future": [wall + 600] * 5, "ip:recent": [wall - 100], "ip:old": [wall - 1000]},
              "users": {"user:zach": [wall - 10, wall - 20]}}
    assert lim.restore(tables, wall) == 3
    assert list(lim.clients._hits["ip:future"]) == [5000.0] * 5  # a future time counts as now
    assert list(lim.clients._hits["ip:recent"]) == [4900.0]
    assert "ip:old" not in lim.clients._hits  # outside the 900 s window
    assert sorted(lim.users._hits["user:zach"]) == [4980.0, 4990.0]
    assert lim.clients.blocked("ip:future") == pytest.approx(900, abs=1)


def test_restore_keeps_the_newest_keys_up_to_the_cap():
    lim = LoginLimiter(clock=lambda: 5000.0, max_keys=3)
    wall = 1_800_000_000.0
    lim.restore({"clients": {f"ip:{i}": [wall - 100 + i] for i in range(10)}}, wall)
    assert list(lim.clients._hits) == ["ip:7", "ip:8", "ip:9"]


@pytest.mark.parametrize("content", ["not json", "[]", '{"clients": 5, "users": {"user:x": ["a", null, true]}}',
                                     '{"clients": {"ip:x": [1e400]}}', ""])
def test_a_bad_limits_file_starts_empty(settings, content, monkeypatch):
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    (settings.data_dir / auth.LIMITS_FILE).write_text(content)
    lines = []
    monkeypatch.setattr(web.ConsoleLog, "event", lambda self, *a: lines.append(a))
    app = web.create_app(settings, start_scheduler=False)
    assert len(app.state.console.limits.clients) == 0 and len(app.state.console.limits.users) == 0
    assert len(lines) <= 1
    assert try_sign_in(TestClient(app, base_url="http://testserver")) == 303


def test_an_unreadable_limits_file_never_stops_the_console(settings, monkeypatch):
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    lines = []
    monkeypatch.setattr(web.ConsoleLog, "event", lambda self, *a: lines.append(a))
    real = Store.read

    def read(self, name, default):
        if name == auth.LIMITS_FILE:
            raise PermissionError(13, "Permission denied")
        return real(self, name, default)

    monkeypatch.setattr(Store, "read", read)
    app = web.create_app(settings, start_scheduler=False)
    assert [a[2] for a in lines] == [f"couldn't read {auth.LIMITS_FILE} (PermissionError); "
                                     "starting with no counted attempts"]
    assert len(app.state.console.limits.clients) == 0


def test_a_stop_before_the_limits_are_read_builds_nothing(settings, monkeypatch):
    from controllerd import procs

    token = procs.CancelToken()
    real = web.read_limits
    reads = []

    def read(store, log):
        reads.append(1)
        token.cancel()  # a stop arrives during the read
        return real(store, log)

    monkeypatch.setattr(web, "read_limits", read)
    built = []
    monkeypatch.setattr(web, "Console", lambda *a, **kw: built.append(1))
    with pytest.raises(procs.Cancelled):
        web.create_app(settings, start_scheduler=False, cancel=token)
    assert reads == [1] and built == []


def test_refused_sign_ins_touch_no_data_file(app, settings, monkeypatch):
    c = TestClient(app, base_url="http://testserver")
    assert [fail(c) for _ in range(5)] == [401] * 5
    touched = []
    for name in ("read", "update", "write"):
        real = getattr(Store, name)
        monkeypatch.setattr(Store, name, lambda self, n, *a, _real=real, _name=name: touched.append((_name, n))
                            or _real(self, n, *a))
    assert fail(c) == 429  # blocked before the body
    csrf = c.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    touched.clear()
    r = c.post("/login", data={"username": "zach", "password": "x" * 20, "csrf": csrf + "x"},
               follow_redirects=False)
    assert r.status_code in (400, 429)
    assert [t for t in touched if t[1] in (sessions.FILE, auth.LIMITS_FILE)] == []


def test_unlock_while_stopped_applies_at_the_next_start(app, settings):
    c = TestClient(app, base_url="http://testserver")
    assert [fail(c) for _ in range(5)] == [401] * 5
    app.state.console.saver.save()
    store = Store(settings.data_dir)
    args = cli.build_parser().parse_args(["unlock", "--client", "testclient"])
    # Not an IP address: the CLI refuses it (a real client always is one).
    assert cli.cmd_unlock(settings, store, args) == 2
    auth.request_unlock(store, "client", "ip:testclient")
    restarted = web.create_app(settings, start_scheduler=False)
    assert try_sign_in(TestClient(restarted, base_url="http://testserver")) == 303
    # The applied request leaves the file at the saver's next look.
    assert restarted.state.console.saver.save() is True
    assert json.loads((settings.data_dir / auth.LIMITS_FILE).read_text())["cleared"] == []


def test_unlock_while_running_applies_within_the_savers_tick(app, settings):
    app.state.console.saver.every = 0.05
    with TestClient(app, base_url="http://testserver") as c:
        assert [fail(c, "Zach") for _ in range(5)] == [401] * 5
        assert fail(c) == 429
        args = cli.build_parser().parse_args(["unlock", "--all"])
        assert cli.cmd_unlock(settings, Store(settings.data_dir), args) == 0
        deadline = time.monotonic() + 5
        while app.state.console.limits.clients.blocked("ip:testclient") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert try_sign_in(c) == 303
    saved = json.loads((settings.data_dir / auth.LIMITS_FILE).read_text())
    assert saved["cleared"] == []


def test_unlock_of_one_username_only(app, settings):
    app.state.console.saver.every = 0.05
    lim = app.state.console.limits
    with TestClient(app, base_url="http://testserver"):
        lim.reserve(lim.client("192.0.2.1"), lim.user("Zach"))
        lim.reserve(lim.client("192.0.2.2"), lim.user("other"))
        auth.request_unlock(Store(settings.data_dir), "user", auth.unlock_key("user", "ZACH"))
        deadline = time.monotonic() + 5
        while "user:zach" in lim.users._hits and time.monotonic() < deadline:
            time.sleep(0.05)
        assert "user:zach" not in lim.users._hits
        assert "user:other" in lim.users._hits and len(lim.clients) == 2


def test_unlock_keys_are_normalized_as_the_limiter_counts():
    assert auth.unlock_key("user", "ZaCh") == "user:zach"
    assert auth.unlock_key("client", "192.0.2.7") == "ip:192.0.2.7"
    assert auth.unlock_key("client", "::ffff:192.0.2.7") == "ip:192.0.2.7"
    assert auth.unlock_key("client", "2001:db8::1:2:3:4") == "ip:2001:db8::/64"
    assert auth.unlock_key("client", "2001:db8:aa::1", 48) == "ip:2001:db8:aa::/48"
    assert auth.unlock_key("client", "2001:db8::1") == auth.client_identity("2001:db8::1").key
    for kind, value in (("client", "nope"), ("user", ""), ("user", "x" * 300), ("other", "x")):
        with pytest.raises(ValueError):
            auth.unlock_key(kind, value)


def test_an_unlock_is_applied_once():
    lim = LoginLimiter(clock=lambda: 100.0)
    entry = {"kind": "all", "key": "", "at": 1.0, "id": "abc"}
    assert lim.apply_unlocks([entry]) == 1
    lim.reserve(lim.client("192.0.2.1"), lim.user("zach"))
    assert lim.apply_unlocks([entry]) == 0  # seen again (a failed save): not re-applied
    assert len(lim.clients) == 1


# -- HSTS --------------------------------------------------------------------------------------------------

def hsts_app(settings, **changes):
    s = dataclasses.replace(settings, **changes)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    return web.create_app(s, start_scheduler=False)


def test_hsts_on_every_response_for_an_https_public_url(settings):
    app = hsts_app(settings)
    c = TestClient(app, base_url="http://testserver")
    for path in ("/healthz", "/readyz", "/login", "/static/app.css", "/", "/nope"):
        assert c.get(path, follow_redirects=False).headers["strict-transport-security"] == "max-age=31536000", path
    refused = c.get("/login", headers={"Host": "elsewhere.example"})
    assert refused.status_code == 400
    assert refused.headers["strict-transport-security"] == "max-age=31536000"


@pytest.mark.parametrize("changes, expected", [
    ({"hsts_max_age": 0}, None),
    ({"hsts_max_age": 600}, "max-age=600"),
    ({"public_url": "http://controllerd.example"}, None),
    ({"public_url": "http://controllerd.example", "hsts_max_age": 600}, "max-age=600"),
    ({"public_url": ""}, None),
])
def test_hsts_by_setting(settings, changes, expected):
    c = TestClient(hsts_app(settings, **changes), base_url="http://testserver")
    for path in ("/healthz", "/login"):
        assert c.get(path).headers.get("strict-transport-security") == expected


def test_hsts_in_the_cold_app_too(settings):
    checker = readiness.Checker(lambda cancel: None, log=lambda line: None)
    app = web.create_cold_app(settings, checker)
    c = TestClient(app, base_url="http://testserver")
    for path in ("/healthz", "/readyz", "/login"):
        assert c.get(path).headers["strict-transport-security"] == "max-age=31536000", path
    cold = web.create_cold_app(dataclasses.replace(settings, hsts_max_age=0), checker)
    assert "strict-transport-security" not in TestClient(cold, base_url="http://testserver").get("/healthz").headers


@pytest.mark.parametrize("env, attr, value", [
    ({"CONTROLLERD_SESSION_IDLE_TIMEOUT": ""}, "session_idle_timeout", 43200),
    ({"CONTROLLERD_SESSION_IDLE_TIMEOUT": "300"}, "session_idle_timeout", 300),
    ({"CONTROLLERD_SESSION_IDLE_TIMEOUT": str(400 * 86400)}, "session_idle_timeout", 400 * 86400),
    ({"CONTROLLERD_HSTS_MAX_AGE": "0"}, "hsts_max_age", 0),
    ({"CONTROLLERD_HSTS_MAX_AGE": "63072000"}, "hsts_max_age", 63072000),
    ({"CONTROLLERD_HSTS_MAX_AGE": ""}, "hsts_max_age", None),
])
def test_new_settings_parse(monkeypatch, env, attr, value):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert getattr(Settings.from_env(), attr) == value


@pytest.mark.parametrize("name, raw", [
    ("CONTROLLERD_SESSION_IDLE_TIMEOUT", "299"), ("CONTROLLERD_SESSION_IDLE_TIMEOUT", str(400 * 86400 + 1)),
    ("CONTROLLERD_SESSION_IDLE_TIMEOUT", "12h"), ("CONTROLLERD_HSTS_MAX_AGE", "-1"),
    ("CONTROLLERD_HSTS_MAX_AGE", "63072001"), ("CONTROLLERD_HSTS_MAX_AGE", "1y"),
])
def test_new_settings_refuse_bad_values(monkeypatch, name, raw):
    monkeypatch.setenv(name, raw)
    with pytest.raises(ConfigError) as err:
        Settings.from_env()
    assert name in str(err.value) and "whole number" in str(err.value)


def test_hsts_default_follows_the_public_url(monkeypatch):
    monkeypatch.setenv("CONTROLLERD_PUBLIC_URL", "https://controllerd.example")
    assert Settings.from_env().hsts() == 31536000
    monkeypatch.setenv("CONTROLLERD_PUBLIC_URL", "http://controllerd.example")
    assert Settings.from_env().hsts() == 0
    monkeypatch.setenv("CONTROLLERD_HSTS_MAX_AGE", "86400")
    assert Settings.from_env().hsts() == 86400
