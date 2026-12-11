"""Regressions from review round 1 of PR #43 (server-side sessions,
persistent sign-in limits)."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from controllerd import auth, cli, web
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
