"""Regressions from review rounds 1-3 of PR #43 (server-side sessions,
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
