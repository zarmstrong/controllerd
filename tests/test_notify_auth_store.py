import time

import pytest

from controllerd import engine, notify
from controllerd.auth import RateLimiter, Users, hash_password, verify_password
from controllerd.store import Busy, Store


def repo(name, state, **kw):
    base = {
        "name": name, "path": f"/opt/{name}", "state": state, "head": "h1", "remote_head": "r1",
        "behind": 2, "default_branch": "main", "branch": "main", "blockers": [], "stale_services": [],
        "error": "",
    }
    base.update(kw)
    return base


def test_pending_only_announces_new_states():
    snap = {"repos": [repo("a", engine.UPDATE), repo("b", engine.OK), repo("c", engine.OFF_DEFAULT_UPDATES, branch="dev")]}
    items, record = notify.pending(snap, {})
    assert [i["name"] for i in items] == ["a", "c"]
    items, _ = notify.pending(snap, record)
    assert items == []
    snap["repos"][0]["remote_head"] = "r2"  # main moved again
    items, _ = notify.pending(snap, record)
    assert [i["name"] for i in items] == ["a"]


def test_notify_sends_once_and_mentions_console(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []
    snap = {"repos": [repo("a", engine.UPDATE), repo("c", engine.OFF_DEFAULT_UPDATES, branch="dev", behind=1)]}
    assert notify.notify(settings, store, snap, print, sender=lambda url, text: sent.append(text)) == 2
    assert notify.notify(settings, store, snap, print, sender=lambda url, text: sent.append(text)) == 0
    assert len(sent) == 1
    assert "`a`: 2 new commit(s) on main" in sent[0]
    assert "on `dev`, 1 new commit(s) on main" in sent[0]
    assert "https://controllerd.example" in sent[0]


def test_failed_notice_is_retried_next_time(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    snap = {"repos": [repo("a", engine.UPDATE)]}

    def boom(url, text):
        raise OSError("down")

    assert notify.notify(settings, store, snap, print, sender=boom) == 0
    sent = []
    assert notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t)) == 1


def test_password_hashing():
    h = hash_password("correct horse battery")
    assert verify_password("correct horse battery", h)
    assert not verify_password("wrong", h)
    assert not verify_password("x", "garbage")
    assert h != hash_password("correct horse battery")  # salted


def test_users_file_and_fingerprint(settings):
    users = Users(Store(settings.data_dir))
    assert not users.configured()
    with pytest.raises(ValueError):
        users.set_password("zach", "short")
    users.set_password("zach", "a long enough password")
    assert users.authenticate("zach", "a long enough password")
    assert not users.authenticate("zach", "nope")
    assert not users.authenticate("ghost", "a long enough password")
    fp = users.fingerprint("zach")
    users.set_password("zach", "another long password")
    assert users.fingerprint("zach") != fp
    assert oct((settings.data_dir / "users.json").stat().st_mode & 0o777) == "0o600"


def test_rate_limiter():
    rl = RateLimiter(limit=2, window=60)
    assert rl.blocked("k") == 0
    rl.fail("k")
    rl.fail("k")
    assert rl.blocked("k") > 0
    rl.reset("k")
    assert rl.blocked("k") == 0


def test_run_lock_is_exclusive(settings):
    store = Store(settings.data_dir)
    with store.run_lock():
        with pytest.raises(Busy):
            with Store(settings.data_dir).run_lock(timeout=0.3):
                pass
    with store.run_lock():
        pass


def test_record_build(settings):
    store = Store(settings.data_dir)
    store.record_build("app", "/opt/x", "abc")
    rec = store.built()["app"]
    assert rec["sha"] == "abc" and rec["repo"] == "/opt/x" and rec["at"] <= time.time()
