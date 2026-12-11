"""Regressions from review rounds 1-16 of PR #43 (server-side sessions,
persistent sign-in limits, HSTS)."""

import asyncio
import dataclasses
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from fastapi.testclient import TestClient

from controllerd import auth, cli, readiness, web
from controllerd.auth import LoginLimiter, Users
from controllerd.store import Store

PASSWORD = "a long enough password"


def pending(store):
    return auth.saved_unlocks(store.read(auth.LIMITS_FILE, {}))


# r1#1: a full unlock queue used to drop the oldest waiting request after
# its command had already said "Unlock recorded".
def test_a_full_unlock_queue_never_drops_a_waiting_request(settings):
    store = Store(settings.data_dir)
    for i in range(auth.UNLOCKS_MAX):
        auth.request_unlock(store, "user", f"user:u{i}")
    assert len(pending(store)) == auth.UNLOCKS_MAX
    with pytest.raises(Exception):  # nothing recorded, said so
        auth.request_unlock(store, "user", "user:one-too-many")
    keys = [e["key"] for e in pending(store)]
    assert keys[0] == "user:u0" and len(keys) == auth.UNLOCKS_MAX and "user:one-too-many" not in keys


def test_a_repeated_unlock_replaces_the_waiting_one_and_all_replaces_everything(settings):
    store = Store(settings.data_dir)
    for i in range(auth.UNLOCKS_MAX):
        auth.request_unlock(store, "user", f"user:u{i}")
    auth.request_unlock(store, "user", "user:u0")  # a repeat fits even when full
    keys = [e["key"] for e in pending(store)]
    assert len(keys) == auth.UNLOCKS_MAX and keys.count("user:u0") == 1 and keys[-1] == "user:u0"
    auth.request_unlock(store, "all", "")
    assert [e["kind"] for e in pending(store)] == ["all"]


def test_the_unlock_command_says_nothing_was_recorded_when_the_queue_is_full(settings, capsys):
    store = Store(settings.data_dir)
    for i in range(auth.UNLOCKS_MAX):
        auth.request_unlock(store, "user", f"user:u{i}")
    args = type("A", (), {"all": False, "username": "late", "client": None})()
    assert cli.cmd_unlock(settings, store, args) == 1
    err = capsys.readouterr().err
    assert "nothing recorded" in err and "--all" in err
    assert "user:late" not in [e["key"] for e in pending(store)]


# r1#2: the final save and the flushes went through the default executor,
# so a shutdown waited (unbounded) for a free worker before SAVE_WAIT began.
def test_shutdown_is_bounded_while_request_work_holds_every_executor_worker(settings):
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(settings, start_scheduler=False)
    blocker = threading.Event()
    release = threading.Timer(30, blocker.set)  # bounds the old code's hang
    release.start()

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        async with app.router.lifespan_context(app):
            loop.run_in_executor(None, blocker.wait)  # the only worker, held
            await asyncio.sleep(0.05)
            started = time.monotonic()
        elapsed = time.monotonic() - started
        blocker.set()  # so asyncio.run's executor shutdown doesn't wait out the timer
        return elapsed

    try:
        elapsed = asyncio.run(main())
    finally:
        blocker.set()
        release.cancel()
    assert elapsed < web.SAVE_WAIT + 3 * 2.5 + 1


# r1#3: with no thread to be had, the saver's fallback warning tried to
# start the log's writer thread, and that RuntimeError escaped startup.
def test_the_saver_fallback_survives_when_no_thread_can_start(settings, monkeypatch):
    store = Store(settings.data_dir)
    log = web.ConsoleLog()

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    saver = web.LimitSaver(store, LoginLimiter(), log, every=0.01)
    saver.start()  # must not raise: the limits stay in memory only
    monkeypatch.undo()
    assert saver.stop(timeout=0.1)


# r2#1: a session write waited for sessions.json.lock without end on the
# default executor, whose threads the process waits for at exit.
def test_a_sign_in_stuck_on_the_sessions_lock_gives_up(settings):
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(settings, start_scheduler=False)
    c = TestClient(app, base_url="http://testserver")
    csrf = c.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    holder = Store(settings.data_dir).lock("sessions.json")  # sessions.json.lock, as Store.update takes it
    holder.__enter__()
    once = threading.Lock()
    held = [True]

    def release():
        with once:
            if held[0]:
                held[0] = False
                holder.__exit__(None, None, None)

    timer = threading.Timer(20, release)  # bounds the old code's wait
    timer.start()
    try:
        started = time.monotonic()
        r = c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": csrf}, follow_redirects=False)
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()
        release()
    assert elapsed < 12
    assert r.status_code == 503
    assert c.get("/", follow_redirects=False).status_code == 303  # not signed in


# r2#2: an unhandled exception's 500 came from Starlette's error middleware,
# outside SecurityHeaders: no HSTS (nor CSP) on it.
def test_a_server_error_page_carries_hsts_and_the_security_headers(settings):
    assert settings.hsts() > 0
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(settings, start_scheduler=False)

    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    r = TestClient(app, base_url="http://testserver", raise_server_exceptions=False).get("/boom")
    assert r.status_code == 500
    assert r.headers.get("strict-transport-security") == f"max-age={settings.hsts()}"
    assert "content-security-policy" in r.headers and r.headers.get("cache-control") == "no-store"


def test_the_cold_app_has_the_same_server_error_page(settings):
    # The cold gate answers every route with 503 itself; only its own code
    # failing reaches the 500 page, so this checks the page is installed.
    checker = readiness.Checker(lambda cancel: None, log=lambda line: None)
    app = web.create_cold_app(settings, checker)
    assert Exception in app.exception_handlers


# r3#1: `seen` is written at most once a minute, and the idle timeout
# counted only from the written value: a session could lapse up to a
# minute early.
def test_the_idle_timeout_counts_from_activity_not_yet_written(settings, monkeypatch):
    from test_sessions import Clock, sign_in, signed_in

    s = dataclasses.replace(settings, session_idle_timeout=300)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(s, start_scheduler=False)
    clock = Clock(monkeypatch)
    c = sign_in(app)
    clock.advance(59)
    assert signed_in(c)  # a page load 59 s in: too soon to be written
    clock.advance(291)  # 350 s after sign-in, 291 s idle
    assert signed_in(c)
    rows = app.state.console.session_rows("zach", None)
    assert rows and rows[0]["seen"] == int(clock.now)  # the list shows the latest activity too
    clock.advance(300)  # now really idle for the whole timeout
    assert not signed_in(c)


def _idle_app(settings, idle=300):
    s = dataclasses.replace(settings, session_idle_timeout=idle)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    return web.create_app(s, start_scheduler=False)


# r4#1: pruning and the per-user cap at another sign-in read only the
# written `seen`, so a session active a moment ago (activity not written
# yet) was deleted.
def test_another_sign_in_keeps_a_session_that_was_just_active(settings, monkeypatch):
    from test_sessions import Clock, sign_in, signed_in

    app = _idle_app(settings)
    clock = Clock(monkeypatch)
    first = sign_in(app)
    clock.advance(59)
    assert signed_in(first)
    clock.advance(291)  # 291 s idle
    sign_in(app)  # another browser signs in: prunes lapsed records
    assert signed_in(first)


def test_the_per_user_cap_drops_the_least_recently_active(settings, monkeypatch):
    from controllerd import sessions as sessions_mod
    from test_sessions import Clock, sign_in, signed_in

    monkeypatch.setattr(sessions_mod, "MAX_PER_USER", 2)
    app = _idle_app(settings, idle=3600)
    clock = Clock(monkeypatch)
    a = sign_in(app)
    clock.advance(10)
    b = sign_in(app)
    clock.advance(10)
    assert signed_in(a)  # a is now the most recently active
    clock.advance(10)
    sign_in(app)  # the third: b, the least recently active, goes
    assert signed_in(a) and not signed_in(b)


# r4#2: two requests' activity landing out of order moved the latest
# activity backwards.
def test_activity_noted_out_of_order_never_moves_back(settings, monkeypatch):
    from test_sessions import Clock, sign_in, signed_in

    app = _idle_app(settings)
    clock = Clock(monkeypatch)
    c = sign_in(app)
    console = app.state.console
    t0 = clock.now
    key = next(iter(console.sessions._load()))
    clock.now = t0 + 59
    console.active(key, console.sessions._load()[key])
    clock.now = t0 + 50  # a request that sampled its time earlier
    console.active(key, {"seen": int(t0)})
    clock.now = t0 + 350  # 291 s after the latest activity
    assert signed_in(c)


# r4#3: a set-password whose session cleanup failed left the old records,
# and Settings listed them as signed-in sessions. (Round 5: they are no
# longer deleted at the next sign-in, which could hit a fresh session; they
# stay on file, unlisted and unusable, until they lapse.)
def test_sessions_of_an_old_password_are_not_listed(settings, monkeypatch):
    from test_sessions import sign_in

    app = _idle_app(settings, idle=3600)
    sign_in(app)
    Users(Store(settings.data_dir)).set_password("zach", "a brand new long password")  # cleanup "failed"
    console = app.state.console
    assert console.session_rows("zach", None) == []
    assert len(console.sessions._load()) == 1  # still on file
    sign_in(app, password="a brand new long password")
    assert len(console.session_rows("zach", None)) == 1


# r5#1: a sign-in whose password check ran against the old password, and
# that created its record after a password change, deleted the session of a
# browser that had signed in with the new password meanwhile.
def test_a_late_sign_in_with_the_old_password_keeps_new_password_sessions(settings, monkeypatch):
    from test_sessions import sign_in, signed_in

    app = _idle_app(settings, idle=3600)
    users = Users(Store(settings.data_dir))
    old_fp = users.fingerprint("zach")
    users.set_password("zach", "a brand new long password")
    fresh = sign_in(app, password="a brand new long password")
    # The delayed sign-in. (Round 8: it now writes no record at all.)
    from controllerd import sessions as sessions_mod
    with pytest.raises(sessions_mod.Superseded):
        app.state.console.sessions.create("zach", old_fp, "192.0.2.9", "Late/1.0")
    assert signed_in(fresh)


# r5#2: an action whose activity write found the record gone (signed out
# after the session was checked) went ahead anyway.
def test_an_action_whose_session_ends_before_its_activity_write_is_refused(settings, monkeypatch):
    from test_sessions import Clock, sign_in

    app = _idle_app(settings, idle=3600)
    clock = Clock(monkeypatch)
    c = sign_in(app)
    clock.advance(5)
    console = app.state.console
    real = console.sessions.touch

    def signed_out_first(key, now=None):
        console.sessions.delete(key)  # a sign-out lands here
        return real(key, now)

    monkeypatch.setattr(console.sessions, "touch", signed_out_first)
    r = c.post("/api/check", headers={"X-CSRF-Token": c.csrf})
    assert r.status_code == 401
    assert c.get("/", follow_redirects=False).status_code == 303


# r6#1: set-password's cleanup deleted every record of the user, including
# a browser that signed in with the NEW password between the save and the
# cleanup.
def test_set_password_keeps_a_session_signed_in_with_the_new_password(settings, monkeypatch):
    from test_sessions import sign_in, signed_in

    app = _idle_app(settings, idle=3600)
    old = sign_in(app)
    new_password = "a brand new long password"
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": new_password)
    fresh = []
    real_set = Users.set_password

    def set_then_sign_in(self, user, password):
        real_set(self, user, password)
        fresh.append(sign_in(app, password=new_password))  # lands before the cleanup

    monkeypatch.setattr(Users, "set_password", set_then_sign_in)
    args = type("A", (), {"username": "zach"})()
    assert cli.cmd_set_password(settings, Store(settings.data_dir), args) == 0
    monkeypatch.undo()
    assert signed_in(fresh[0])
    assert not signed_in(old)


# r6#2: applied unlock requests were remembered in a bounded history; one
# still waiting in the file (saves failing) could fall out of it and be
# applied again, erasing attempts counted since.
def test_a_waiting_unlock_is_never_applied_twice_however_many_follow():
    lim = LoginLimiter(clock=lambda: 100.0)
    a = {"kind": "user", "key": auth.unlock_key("user", "zach"), "at": 1.0, "id": "a"}
    assert lim.apply_unlocks([a]) == 1
    lim.reserve(lim.client("192.0.2.1"), lim.user("zach"))  # a failure after the unlock
    for i in range(6 * auth.UNLOCKS_MAX):  # B replaced over and over, A still waiting
        b = {"kind": "user", "key": auth.unlock_key("user", "other"), "at": 2.0 + i, "id": f"b{i}"}
        lim.apply_unlocks([a, b])
    assert auth.unlock_key("user", "zach") in lim.users._hits  # A not applied again
    assert len(lim._applied) <= 2  # only what still waits is remembered


# r7#1: a huge integer time in login_limits.json made math.isfinite raise
# OverflowError, so every save failed until the file was repaired. Session
# records took any int too (a far-future time never lapses; a huge one
# can't be shown as a date).
def test_huge_integer_times_are_malformed_not_an_exception(settings):
    store = Store(settings.data_dir)
    huge = 10 ** 400
    store.write(auth.LIMITS_FILE, {"version": 1, "clients": {"ip:192.0.2.1": [huge, 5.0]},
                                   "users": {}, "cleared": [{"kind": "all", "key": "", "at": huge, "id": "x"}]})
    doc = store.read(auth.LIMITS_FILE, None)
    assert auth.saved_unlocks(doc) == []
    assert auth.saved_tables(doc)["clients"].get("ip:192.0.2.1", [5.0]) == [5.0]
    lim = LoginLimiter()
    lim.reserve(lim.client("192.0.2.2"), lim.user("zach"))  # dirty
    assert auth.save_limits(store, lim)  # the saver replaces the file instead of failing on it


@pytest.mark.parametrize("bad", [10 ** 400, 2 ** 40, -5])
def test_session_records_with_out_of_range_times_are_dropped(bad):
    from controllerd import sessions as sessions_mod

    key = sessions_mod.key_of("some session id")
    good = {"u": "zach", "fp": "f", "created": 100, "seen": 100}
    for field in ("created", "seen"):
        doc = {"sessions": {key: dict(good, **{field: bad})}}
        assert sessions_mod.records(doc) == {}
    assert key in sessions_mod.records({"sessions": {key: good}})


# r8#1: a sign-in checked against the old password still wrote its (dead)
# record after a password change, and at the per-user cap that evicted a
# working session of the new password.
def test_a_late_old_password_sign_in_evicts_no_working_session(settings, monkeypatch):
    from controllerd import sessions as sessions_mod
    from test_sessions import sign_in, signed_in

    monkeypatch.setattr(sessions_mod, "MAX_PER_USER", 2)
    app = _idle_app(settings, idle=3600)
    users = Users(Store(settings.data_dir))
    old_fp = users.fingerprint("zach")
    new_password = "a brand new long password"
    users.set_password("zach", new_password)
    working = [sign_in(app, password=new_password) for _ in range(2)]
    try:
        app.state.console.sessions.create("zach", old_fp, "192.0.2.9", "Late/1.0")
    except Exception:  # noqa: BLE001 - refused (the fix) or not: the sessions decide
        pass
    assert all(signed_in(c) for c in working)


def test_the_web_sign_in_says_the_password_changed_meanwhile(settings, monkeypatch):
    from test_sessions import sign_in, signed_in

    app = _idle_app(settings, idle=3600)
    console = app.state.console
    real = console.sessions.create

    def password_changes_first(user, fp, ip, ua):
        Users(Store(settings.data_dir)).set_password(user, "a brand new long password")
        return real(user, fp, ip, ua)

    monkeypatch.setattr(console.sessions, "create", password_changes_first)
    c = TestClient(app, base_url="http://testserver")
    csrf = c.get("/login").text.split('name="csrf" value="')[1].split('"')[0]
    r = c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": csrf}, follow_redirects=False)
    assert r.status_code == 409 and "password changed" in r.text
    assert c.get("/", follow_redirects=False).status_code == 303
    assert console.sessions._load() == {}


def test_dead_records_go_first_at_the_cap(settings, monkeypatch):
    from controllerd import sessions as sessions_mod
    from test_sessions import Clock, sign_in, signed_in

    monkeypatch.setattr(sessions_mod, "MAX_PER_USER", 2)
    app = _idle_app(settings, idle=3600)
    clock = Clock(monkeypatch)
    store = Store(settings.data_dir)
    working = sign_in(app)
    # A dead record (another password), more recently active than the working one.
    doc = store.read(sessions_mod.FILE, {})
    doc["sessions"][sessions_mod.key_of("dead one")] = {"u": "zach", "fp": "not-the-password", "created": int(clock.now),
                                                        "seen": int(clock.now) + 30, "ip": "", "ua": ""}
    store.write(sessions_mod.FILE, doc)
    clock.advance(10)
    sign_in(app)  # the cap: the dead one goes, not the working one
    assert signed_in(working)
    assert sessions_mod.key_of("dead one") not in app.state.console.sessions._load()


# r8#2: requests of the same second each rewrote sessions.json.
def test_activity_of_the_same_second_writes_once(settings, monkeypatch):
    from controllerd import sessions as sessions_mod

    store = Store(settings.data_dir)
    s = sessions_mod.Sessions(store)
    sid = s.create("zach", "fp", "192.0.2.1", "UA")
    key = sessions_mod.key_of(sid)
    writes = []
    real = Store._write
    monkeypatch.setattr(Store, "_write", lambda self, name, data: writes.append(name) or real(self, name, data))
    at = s.now() + 5
    assert s.touch(key, at) and s.touch(key, at) and s.touch(key, at - 1)
    assert writes == ["sessions.json"]


# r9#1: the stream checked the session only at the top of its loop, so
# lines a slow read returned after a revoke were still sent.
def test_lines_read_while_the_session_was_revoked_are_not_sent(settings, monkeypatch):
    from test_sessions import sign_in

    app = _idle_app(settings, idle=3600)
    monkeypatch.setattr(web, "AUTH_RECHECK", 0.2)
    c = sign_in(app)
    console = app.state.console
    done = threading.Event()
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(20) and "done")
    key = next(iter(console.sessions._load()))
    real = console.jobs.read_log

    def slow_read(job_id, offset):
        time.sleep(0.3)  # a slow disk
        console.sessions.delete(key)  # revoked meanwhile
        text, rest = real(job_id, offset)
        return "SECRET LINE\n" + text, rest

    monkeypatch.setattr(console.jobs, "read_log", slow_read)
    try:
        with c.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
            body = "".join(resp.iter_text())
    finally:
        done.set()
    assert "SECRET LINE" not in body


# r9#2: login_limits.json was read on the main thread before serving,
# unbounded: a stalled read held the whole start. Round 10: a read that
# doesn't finish in time is abandoned (never applied late), and that run
# saves nothing, so the saved counts are neither overwritten nor mixed.
def _stalled_limits(settings, monkeypatch, release):
    store = Store(settings.data_dir)
    Users(store).set_password("zach", PASSWORD)
    saved = {"version": 1, "clients": {"ip:192.0.2.7": [time.time() - 5]}, "users": {}, "cleared": []}
    store.write(auth.LIMITS_FILE, saved)
    real = web.read_limits

    def stalled(store_, log):
        release.wait(10)  # bounded for the old code
        return real(store_, log)

    monkeypatch.setattr(web, "read_limits", stalled)
    monkeypatch.setattr(web, "LIMITS_LOAD_WAIT", 0.3, raising=False)
    return store, saved


def test_a_stalled_limits_read_doesnt_hold_the_start(settings, monkeypatch):
    release = threading.Event()
    _stalled_limits(settings, monkeypatch, release)
    started = time.monotonic()
    try:
        web.create_app(settings, start_scheduler=False)
        took = time.monotonic() - started
    finally:
        release.set()
    assert took < 3


# r10#1/#2: the late-applied read could be overwritten by the saver first
# (old lockouts lost, new attempts doubled) or restore failures a success
# had cleared meanwhile.
def test_an_abandoned_limits_read_is_never_applied_and_nothing_is_saved(settings, monkeypatch):
    release = threading.Event()
    store, saved = _stalled_limits(settings, monkeypatch, release)
    try:
        app = web.create_app(settings, start_scheduler=False)

        async def run():
            async with app.router.lifespan_context(app):
                lim = app.state.console.limits
                lim.reserve(lim.client("192.0.2.8"), lim.user("zach"))  # counted meanwhile
                release.set()  # the stalled read finishes now
                await asyncio.sleep(0.5)
                assert "ip:192.0.2.7" not in lim.clients._hits  # never applied late
                await asyncio.sleep(auth.SAVE_EVERY + 0.5)  # a saver tick, had it run

        asyncio.run(run())
    finally:
        release.set()
    doc = store.read(auth.LIMITS_FILE, None)
    assert doc["clients"] == saved["clients"]  # the saved counts are untouched, shutdown included


# r10#3: with no thread for the read, it ran on the main thread, past the
# timeout and the stop checks.
def test_no_thread_for_the_limits_read_doesnt_hold_the_start(settings, monkeypatch):
    release = threading.Event()
    _stalled_limits(settings, monkeypatch, release)
    real_start = threading.Thread.start

    def start(self):
        if self.name == "limits-load":
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", start)
    started = time.monotonic()
    try:
        app = web.create_app(settings, start_scheduler=False)
        took = time.monotonic() - started
    finally:
        release.set()
        monkeypatch.setattr(threading.Thread, "start", real_start)
    assert took < 3
    assert getattr(app.state.console.saver, "enabled", True) is False


# r11#1: after the post-read check, every line of the batch was sent with
# no further check, so a client slow to take them (backpressure) kept
# receiving lines after a revoke.
def test_a_revoke_between_two_lines_of_one_batch_stops_the_stream(settings, monkeypatch):
    import json as real_json

    from test_sessions import sign_in

    app = _idle_app(settings, idle=3600)
    monkeypatch.setattr(web, "AUTH_RECHECK", 0)
    c = sign_in(app)
    console = app.state.console
    done = threading.Event()
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(20) and "done")
    sent_first = threading.Event()

    class Json:
        def __getattr__(self, name):
            return getattr(real_json, name)

        @staticmethod
        def dumps(value, *a, **k):
            if value == "FIRST LINE":
                sent_first.set()  # line 1 is going out: the revoke lands now
            return real_json.dumps(value, *a, **k)

    monkeypatch.setattr(web, "json", Json())
    real_verify = console.verify
    monkeypatch.setattr(console, "verify", lambda *a: None if sent_first.is_set() else real_verify(*a))
    real_read = console.jobs.read_log
    monkeypatch.setattr(console.jobs, "read_log",
                        lambda job_id, offset: ("FIRST LINE\nSECOND LINE\n", real_read(job_id, offset)[1]))
    try:
        with c.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
            body = "".join(resp.iter_text())
    finally:
        done.set()
    assert "FIRST LINE" in body
    assert "SECOND LINE" not in body


# r12#2: after the last line, the closing "done" event (the job's details)
# went out without a check, however long sending that line took.
def test_the_done_event_is_not_sent_after_a_revoke_during_the_last_line(settings, monkeypatch):
    import json as real_json

    from test_sessions import sign_in

    app = _idle_app(settings, idle=3600)
    monkeypatch.setattr(web, "AUTH_RECHECK", 0)
    c = sign_in(app)
    console = app.state.console
    job = console.jobs.submit("check", "Quick", "zach", lambda ctx: "done")
    deadline = time.monotonic() + 5
    while console.jobs.get(job.id).status not in web.FINISHED and time.monotonic() < deadline:
        time.sleep(0.02)
    sent_last = threading.Event()

    class Json:
        def __getattr__(self, name):
            return getattr(real_json, name)

        @staticmethod
        def dumps(value, *a, **k):
            if value == "LAST LINE":
                sent_last.set()  # the last line is going out: the revoke lands now
            return real_json.dumps(value, *a, **k)

    monkeypatch.setattr(web, "json", Json())
    real_verify = console.verify
    monkeypatch.setattr(console, "verify", lambda *a: None if sent_last.is_set() else real_verify(*a))
    monkeypatch.setattr(console.jobs, "read_log", lambda job_id, offset: ("LAST LINE\n" if offset == 0 else "", 0))
    with c.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
        body = "".join(resp.iter_text())
    assert "LAST LINE" in body
    assert "event: done" not in body


# r12#3: the startup read's thread didn't block stop signals, so an
# abandoned one could take a SIGTERM meant for the main thread.
def test_the_limits_read_thread_blocks_stop_signals(settings, monkeypatch):
    import signal

    seen = []

    def read(store_, log):
        seen.append(signal.pthread_sigmask(signal.SIG_BLOCK, []))
        return None

    monkeypatch.setattr(web, "read_limits", read)
    loading = web.LimitsRead(Store(settings.data_dir), web.ConsoleLog(write=lambda line: None))
    loading.start()
    assert loading.wait(5)
    assert seen and signal.SIGTERM in seen[0]


# r13#1: a request that read the record just before its idle deadline, while
# another request refreshed it, signed the browser out even though the
# locked re-check (delete_expired) found the session live and kept it.
def test_activity_landing_before_the_locked_expiry_check_keeps_the_session(settings, monkeypatch):
    from test_sessions import Clock, sign_in, signed_in

    app = _idle_app(settings, idle=300)
    clock = Clock(monkeypatch)
    c = sign_in(app)
    console = app.state.console
    real = console.sessions.delete_expired

    def refreshed_first(key):
        console.sessions.touch(key, int(clock.now))  # another request's activity lands here
        return real(key)

    monkeypatch.setattr(console.sessions, "delete_expired", refreshed_first)
    clock.advance(300)  # this request read the record as lapsed
    assert c.get("/", follow_redirects=False).status_code == 200
    monkeypatch.undo()


# r14#1: a client that stopped reading blocked the stream's send, and the
# stream's session checks (between sends) stopped with it: a revoked or
# lapsed session's stream stayed open.
def test_a_client_that_stops_reading_ends_the_stream(settings, monkeypatch):
    from test_sessions import sign_in

    app = _idle_app(settings, idle=3600)
    monkeypatch.setattr(web, "STREAM_SEND_WAIT", 0.5, raising=False)
    c = sign_in(app)
    console = app.state.console
    done = threading.Event()
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(20) and "done")
    cookie = c.cookies.get("controllerd_session")
    path = f"/api/jobs/{job.id}/stream"
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
             "query_string": b"", "headers": [(b"host", b"testserver"), (b"cookie", f"controllerd_session={cookie}".encode())],
             "client": ("testclient", 50000), "server": ("testserver", 80)}

    async def receive():
        await asyncio.sleep(3600)  # the client never disconnects, never reads
        return {"type": "http.disconnect"}

    started = []

    async def send(message):
        started.append(message["type"])
        if message["type"] == "http.response.body" and message.get("body"):
            await asyncio.Event().wait()  # backpressure: this send never completes

    async def run():
        await asyncio.wait_for(app(scope, receive, send), 10)

    try:
        t0 = time.monotonic()
        asyncio.run(run())
        took = time.monotonic() - t0
    finally:
        done.set()
    assert "http.response.start" in started
    assert took < 5


# r14#2: an activity write that found the record gone still rewrote the
# file; when that needless write failed, the request went on as signed in.
def test_a_revoked_session_stays_refused_when_the_needless_write_would_fail(settings, monkeypatch):
    from controllerd import sessions as sessions_mod

    store = Store(settings.data_dir)
    s = sessions_mod.Sessions(store)
    sid = s.create("zach", "fp", "192.0.2.1", "UA")
    key = sessions_mod.key_of(sid)
    s.delete(key)  # revoked

    def no_space(self, name, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Store, "_write", no_space)
    assert s.touch(key, s.now() + 5) is False  # gone, said so, nothing written
    assert s.delete_expired(key) is False and s.delete_for_user(key, "zach") is False


# r15#1: a run whose startup read was abandoned had no saver at all, so a
# `controllerd unlock` it was told about waited for the next start while
# the user stayed locked out. The saver now applies unlock requests in
# that run too, without writing the counts.
def test_unlock_works_in_a_run_that_doesnt_save_counts(settings, monkeypatch):
    release = threading.Event()
    store, _saved = _stalled_limits(settings, monkeypatch, release)
    try:
        app = web.create_app(settings, start_scheduler=False)
        console = app.state.console
        console.saver.every = 0.1
        release.set()

        async def run():
            async with app.router.lifespan_context(app):
                lim = console.limits
                for _ in range(5):
                    lim.reserve(lim.client("192.0.2.9"), lim.user("zach"))
                assert "ip:192.0.2.9" in lim.clients._hits
                auth.request_unlock(store, "client", auth.unlock_key("client", "192.0.2.9"))
                deadline = time.monotonic() + 5
                while "ip:192.0.2.9" in lim.clients._hits and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                assert "ip:192.0.2.9" not in lim.clients._hits

        asyncio.run(run())
    finally:
        release.set()
    assert "saved" not in store.read(auth.LIMITS_FILE, {})  # the counts were never written by this run


# r16#2: the stream's session check read sessions.json with no deadline, so
# a stalled read kept the stream open past the session's lifetime.
def test_a_stalled_session_check_ends_the_stream(settings, monkeypatch):
    from test_sessions import sign_in

    app = _idle_app(settings, idle=3600)
    monkeypatch.setattr(web, "AUTH_RECHECK", 0.2)
    c = sign_in(app)
    console = app.state.console
    done, unstall = threading.Event(), threading.Event()
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(30) and "done")
    real_verify = console.verify
    real_read = console.jobs.read_log
    streaming = threading.Event()

    def reading(job_id, offset):
        streaming.set()  # the stream's loop runs: the request's own checks are done
        return real_read(job_id, offset)

    def stalled(*a):
        if streaming.is_set():  # the stream's check stalls
            unstall.wait(15)  # bounded for the old code
        return real_verify(*a)

    monkeypatch.setattr(console.jobs, "read_log", reading)
    monkeypatch.setattr(console, "verify", stalled)
    try:
        # One event loop for the whole client, as uvicorn has: a client
        # without `with` starts and closes a loop per request, and closing
        # it waits for the stalled worker thread.
        with TestClient(app, base_url="http://testserver") as tc:
            tc.cookies.set("controllerd_session", c.cookies.get("controllerd_session"))
            t0 = time.monotonic()
            with tc.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
                "".join(resp.iter_text())
            took = time.monotonic() - t0
            unstall.set()
            done.set()  # the job ends before the client's shutdown waits for it
    finally:
        unstall.set()
        done.set()
    assert took < 6
