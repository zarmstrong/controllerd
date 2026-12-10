"""Stage 2c: sign-in limits (client and username keys, one atomic
reservation, no eviction of live counters, fallback buckets), the bounded
hash gate, and Retry-After on every sign-in 429."""

import asyncio
import dataclasses
import http.client
import re
import signal
import threading
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from controllerd import hashgate
from controllerd.auth import LoginLimiter, RateLimiter, client_identity, user_identity
from controllerd.config import ConfigError
from controllerd.hashgate import HashGate
from test_browser_boundaries import (PASSWORD, PUBLIC, Receive, call, client_for, counters, headers_of,  # noqa: F401
                                     login_token, make_app, run)

WRONG = "not the password!"


# -- keys --------------------------------------------------------------------------------------

def test_ipv6_clients_in_one_64_share_a_key_and_ipv4_mapped_is_ipv4():
    a = client_identity("2001:db8:1:2::1")
    assert a.key == "ip:2001:db8:1:2::/64"
    assert client_identity("2001:db8:1:2:ffff:ffff:ffff:fffe").key == a.key
    assert client_identity("2001:db8:1:3::1").key != a.key
    assert a.label == "ip:2001:db8:1::/48"
    assert client_identity("::ffff:198.51.100.7") == client_identity("198.51.100.7")
    v4 = client_identity("198.51.100.7")
    assert (v4.key, v4.label) == ("ip:198.51.100.7", "ip:198.51.100.0/24")
    # The setting: /128 is per address, /48 per site; a /32 falls back to itself.
    assert client_identity("2001:db8:1:2::1", 128).key == "ip:2001:db8:1:2::1/128"
    assert client_identity("2001:db8:1:2::1", 48).key == "ip:2001:db8:1::/48"
    assert client_identity("2001:db8:1:2::1", 32).label == "ip:2001:db8::/32"


def test_username_key_is_lowercased_and_overlong_ones_are_not_counted():
    assert user_identity("Zach").key == user_identity("zach").key == "user:zach"
    assert user_identity("z" * 64) is not None and user_identity("z" * 65) is None


@pytest.mark.parametrize("value", [31, 129, 0, True, "64", 64.0])
def test_settings_built_directly_check_the_prefix(settings, value):
    with pytest.raises(ConfigError, match="CONTROLLERD_LOGIN_IPV6_PREFIX"):
        dataclasses.replace(settings, login_ipv6_prefix=value)


def test_the_prefix_setting_reaches_the_console(settings):
    app = make_app(settings, login_ipv6_prefix=48)
    assert app.state.console.limits.client("2001:db8:1:2::1").key == "ip:2001:db8:1::/48"


# -- one atomic reservation ---------------------------------------------------------------------

def test_a_username_refusal_records_no_client_attempt_and_vice_versa():
    lim = LoginLimiter()
    zach = lim.user("zach")
    for i in range(10):
        assert lim.reserve(lim.client(f"198.51.100.{i}"), zach)[0] == 0
    wait, held = lim.reserve(lim.client("203.0.113.1"), zach)
    assert wait > 0 and held is None
    assert "ip:203.0.113.1" not in lim.clients._hits
    # A blocked client records no username.
    me = lim.client("203.0.113.2")
    for i in range(5):
        assert lim.reserve(me, lim.user(f"u{i}"))[0] == 0
    wait, held = lim.reserve(me, lim.user("bob"))
    assert wait > 0 and held is None and "user:bob" not in lim.users._hits
    assert len(lim.clients._hits["ip:203.0.113.2"]) == 5


def test_concurrent_reservations_never_exceed_either_limit():
    lim = LoginLimiter()
    results = []
    barrier = threading.Barrier(40)

    def go(i):
        barrier.wait()
        # One client, forty usernames; and forty clients, one username.
        results.append(("c", lim.reserve(lim.client("203.0.113.9"), lim.user(f"user{i}"))[0]))
        results.append(("u", lim.reserve(lim.client(f"198.51.100.{i}"), lim.user("zach"))[0]))

    threads = [threading.Thread(target=go, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [w for k, w in results if k == "c"].count(0) == 5
    assert [w for k, w in results if k == "u"].count(0) == 10
    assert len(lim.clients._hits["ip:203.0.113.9"]) == 5
    assert len(lim.users._hits["user:zach"]) == 10
    # Refused reservations recorded nothing anywhere.
    assert sum(len(q) for q in lim.users._hits.values()) == 5 + 10
    assert sum(len(q) for q in lim.clients._hits.values()) == 5 + 10


def test_success_clears_both_keys_and_failure_keeps_them():
    lim = LoginLimiter()
    me, zach = lim.client("203.0.113.1"), lim.user("Zach")
    _, first = lim.reserve(me, zach)
    _, second = lim.reserve(me, zach)
    assert len(lim.clients._hits[me.key]) == 2 and len(lim.users._hits["user:zach"]) == 2
    lim.succeeded(second)
    assert me.key not in lim.clients._hits and "user:zach" not in lim.users._hits
    lim.succeeded(second)  # settled once
    lim.refund(first)  # long gone: nothing to take back, no error
    assert len(lim.clients) == 0 and len(lim.users) == 0


def test_a_refund_takes_back_exactly_its_own_attempts():
    now = [100.0]
    lim = LoginLimiter(clock=lambda: now[0])
    me, zach = lim.client("203.0.113.1"), lim.user("zach")
    _, a = lim.reserve(me, zach)
    now[0] += 1
    _, b = lim.reserve(me, zach)
    lim.refund(a)
    lim.refund(a)  # once only
    assert list(lim.clients._hits[me.key]) == [101.0] and list(lim.users._hits["user:zach"]) == [101.0]
    lim.refund(b)
    assert len(lim.clients) == 0 and len(lim.users) == 0


def test_the_wait_is_until_the_oldest_counted_attempt_expires():
    now = [1000.0]
    lim = LoginLimiter(clock=lambda: now[0])
    me = lim.client("203.0.113.1")
    for _ in range(5):
        lim.reserve(me, None)
        now[0] += 10
    assert lim.blocked(me) == pytest.approx(900 - 50)
    now[0] = 1000.0 + 900.5
    assert lim.blocked(me) == 0


# -- capacity: no eviction, fallback buckets -----------------------------------------------------

def full_limiter(max_keys=3, **kw):
    now = [0.0]
    lim = LoginLimiter(max_keys=max_keys, clock=lambda: now[0], **kw)
    for i in range(max_keys):
        assert lim.reserve(lim.client(f"192.0.2.{i}"), None)[0] == 0
    return lim, now


def test_a_full_table_evicts_no_live_entry_and_new_clients_fall_back():
    lim, now = full_limiter()
    before = {k: list(q) for k, q in lim.clients._hits.items()}
    # Many new identities: each counted in a fallback bucket, none evicts.
    for i in range(200):
        wait, held = lim.reserve(lim.client(f"10.{i}.0.1"), None)
        assert held is None or held.client[0] == "fallback"
    assert {k: list(q) for k, q in lim.clients._hits.items()} == before
    assert len(lim.clients) == 3 and lim.clients.fallback_count() <= lim.clients.fallback_slots


def test_a_new_client_still_gets_its_own_five_attempts_after_the_table_fills():
    lim, now = full_limiter()
    me = lim.client("203.0.113.50")
    for _ in range(5):
        wait, held = lim.reserve(me, None)
        assert wait == 0 and held.client[0] == "fallback"
    wait, held = lim.reserve(me, None)
    assert wait > 0 and held is None  # the fallback blocks after 5, like an exact key
    assert lim.blocked(me) > 0
    # Same /24 shares the bucket while the table is full (documented collision).
    assert lim.blocked(lim.client("203.0.113.51")) > 0
    assert me.key not in lim.clients._hits


def test_an_identity_already_in_the_table_keeps_its_exact_entry():
    lim, now = full_limiter()
    wait, held = lim.reserve(lim.client("192.0.2.0"), None)
    assert wait == 0 and held.client == ("exact", "ip:192.0.2.0")


def test_expired_entries_make_room_for_exact_keys_again():
    lim, now = full_limiter()
    now[0] += 901
    wait, held = lim.reserve(lim.client("203.0.113.50"), None)
    assert held.client == ("exact", "ip:203.0.113.50")
    assert set(lim.clients._hits) == {"ip:203.0.113.50"}


def test_a_fallback_reservation_is_refunded_and_cleared_in_the_fallback():
    lim, now = full_limiter()
    me, other = lim.client("203.0.113.50"), lim.client("203.0.113.51")  # same /24: same bucket
    _, theirs = lim.reserve(other, None)
    now[0] += 1
    _, mine = lim.reserve(me, None)
    slot = mine.client[1]
    assert theirs.client == mine.client and mine.client[0] == "fallback"
    # The exact table frees up meanwhile: the request is still settled where it was counted.
    now[0] += 0.5
    lim.clients.reset("ip:192.0.2.0")
    lim.refund(mine)
    assert list(lim.clients._fallback[slot]) == [0.0]
    now[0] += 1
    # There is room in the exact table now, but the bucket still holds live
    # attempts, so its identities keep counting there (review round 1).
    _, mine = lim.reserve(me, None)
    assert mine.client == ("fallback", slot)
    lim.refund(mine)
    now[0] += 901  # the bucket's attempts expire: exact again
    _, mine = lim.reserve(me, None)
    assert mine.client == ("exact", me.key)
    # A success in a shared bucket takes back only its own attempt.
    lim, now = full_limiter()
    _, theirs = lim.reserve(other, None)
    now[0] += 1
    _, mine = lim.reserve(me, None)
    lim.succeeded(mine)
    assert list(lim.clients._fallback[mine.client[1]]) == [0.0]


def test_usernames_fall_back_to_a_keyed_hash():
    now = [0.0]
    lim = LoginLimiter(max_keys=2, clock=lambda: now[0])
    for name in ("a", "b"):
        lim.reserve(lim.client("192.0.2.1" if name == "a" else "192.0.2.2"), lim.user(name))
    held = [lim.reserve(lim.client(f"10.{i}.0.1"), lim.user("Victim"))[1] for i in range(12)]
    assert all(h is not None and h.user[0] == "fallback" for h in held[:10])
    assert held[10] is None and held[11] is None
    assert "user:victim" not in lim.users._hits
    # The slot comes from a per-process key: another limiter puts it elsewhere (almost surely).
    slots = {RateLimiter(fallback_slots=4096).fallback_slot("user:victim") for _ in range(8)}
    assert len(slots) > 1


def test_through_http_a_full_table_still_lets_a_new_client_try_five_times(settings, counters):
    app = make_app(settings, allowed_hosts=None)
    console = app.state.console
    console.limits = LoginLimiter(max_keys=2)
    for i in range(2):
        console.limits.reserve(console.limits.client(f"192.0.2.{i}"), None)
    cookie, token = session_of(app)
    statuses = [run(post(app, cookie, token, "203.0.113.50", username=f"u{i}"))[0] for i in range(6)]
    assert statuses == [401] * 5 + [429]
    assert len(console.limits.clients) == 2 and console.limits.clients.fallback_count() == 1


# -- HTTP: Retry-After, success and failure ------------------------------------------------------

def session_of(app):
    """A login session cookie and its token (usable by many requests: the
    session lives in the signed cookie)."""
    c = TestClient(app, base_url=f"https://{PUBLIC}")
    token = login_token(c)
    return c.cookies.get("controllerd_session"), token


def post(app, cookie, token, peer, username="zach", password=WRONG):
    body = urlencode({"username": username, "password": password, "csrf": token}).encode()
    hdrs = headers_of(("Host", PUBLIC), ("Content-Type", "application/x-www-form-urlencoded"),
                      ("Cookie", f"controllerd_session={cookie}"))
    return call(app, "POST", "/login", hdrs, Receive([body]), client=(peer, 50000))


def attempt(c, username="zach", password=WRONG):
    return c.post("/login", data={"username": username, "password": password, "csrf": login_token(c)},
                  follow_redirects=False)


def retry_after(headers) -> int:
    value = headers["retry-after"]
    assert re.fullmatch(r"[1-9][0-9]*", value), value
    return int(value)


def test_every_limiter_429_has_retry_after(settings, counters):
    app = make_app(settings, allowed_hosts=None)
    console = app.state.console
    # The username limit (reservation path): ten failures from other clients.
    cookie, token = session_of(app)
    for i in range(10):
        assert run(post(app, cookie, token, f"198.51.100.{i}", username="Bob"))[0] == 401
    status, headers, body = run(post(app, cookie, token, "198.51.100.200", username="bob"))
    assert status == 429 and "Too many attempts" in body and 840 <= retry_after(headers) <= 900
    assert "ip:198.51.100.200" not in console.ip_limiter._hits  # the refusal counted nothing
    # The client limit: the early check, before the body is read.
    with client_for(app) as c:
        for _ in range(5):
            assert attempt(c).status_code == 401
        r = attempt(c)
        assert r.status_code == 429 and "Too many attempts" in r.text
        assert 840 <= retry_after(r.headers) <= 900
    assert counters["hash"] == 5 + 10


def test_success_clears_both_keys_and_failure_keeps_them_over_http(settings, counters):
    app = make_app(settings, allowed_hosts=None)
    console = app.state.console
    with client_for(app) as c:
        assert attempt(c).status_code == 401
        assert attempt(c, username="ZACH").status_code == 401  # case-sensitive sign-in, one username key
        assert len(console.ip_limiter._hits["ip:testclient"]) == 2
        assert len(console.user_limiter._hits["user:zach"]) == 2
        assert attempt(c, password=PASSWORD).status_code == 303
    assert len(console.ip_limiter) == 0 and len(console.user_limiter) == 0


# -- the hash gate ---------------------------------------------------------------------------------

class SlowAuth:
    """A Users.authenticate stand-in that blocks until released, recording
    how many run at once, their order and where they run."""

    def __init__(self, result=None):
        self.result = result
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.active = self.max_active = 0
        self.order = []
        self.threads = set()
        self.on_loop = False

    def __call__(self, username, password):
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.order.append(username)
            self.threads.add(threading.current_thread().name)
        try:
            try:
                asyncio.get_running_loop()
                self.on_loop = True
            except RuntimeError:
                pass
            assert self.release.wait(20), "never released"
            return self.result
        finally:
            with self.lock:
                self.active -= 1


@pytest.fixture
def gated(settings):
    """(app, console, cookie, token, slow): the console's authenticate replaced by SlowAuth."""
    app = make_app(settings, allowed_hosts=None)
    console = app.state.console
    slow = SlowAuth()
    console.users.authenticate = slow
    cookie, token = session_of(app)
    try:
        yield app, console, cookie, token, slow
    finally:
        slow.release.set()


async def until(cond, what, seconds=10.0):
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, what
        await asyncio.sleep(0.005)


def hash_threads():
    return [t for t in threading.enumerate() if t.name == "login-hash"]


def test_two_hash_at_once_eight_wait_without_threads_and_the_rest_get_429(gated):
    app, console, cookie, token, slow = gated
    gate = console.hash_gate
    before = len(hash_threads())

    async def scenario():
        tasks = [asyncio.create_task(post(app, cookie, token, f"198.51.100.{i}", username=f"u{i}"))
                 for i in range(10)]
        await until(lambda: gate.running == 2 and gate.waiting == 8, "two hashing, eight waiting")
        await until(lambda: slow.active == 2, "two hashes running")
        threads = len(hash_threads()) - before
        # The event loop is free while they wait.
        started = time.monotonic()
        health = await call(app, "GET", "/healthz", headers_of(("Host", PUBLIC)))
        health_took = time.monotonic() - started
        refused = []
        for i in (10, 11):
            started = time.monotonic()
            refused.append((await post(app, cookie, token, f"198.51.100.{i}", username=f"u{i}"),
                            time.monotonic() - started))
        slow.release.set()
        done = await asyncio.gather(*tasks)
        return threads, health, health_took, refused, done

    threads, health, health_took, refused, done = run(scenario())
    assert threads == 2, "waiters must hold no thread"
    assert health[0] == 200 and health_took < 1
    for (status, headers, body), took in refused:
        assert status == 429 and "server is busy" in body and took < 1
        assert retry_after(headers) == hashgate.RETRY_AFTER
    assert [d[0] for d in done] == [401] * 10
    assert slow.max_active == 2 and len(slow.order) == 10 and not slow.on_loop
    assert slow.threads == {"login-hash"}
    # The refused requests' attempts were given back; the others kept theirs.
    assert "ip:198.51.100.10" not in console.ip_limiter._hits and "user:u11" not in console.user_limiter._hits
    assert len(console.ip_limiter) == 10 and len(console.user_limiter) == 10
    assert gate.running == 0 and gate.waiting == 0 and gate.pending == 0


def test_waiters_are_served_in_fifo_order(gated):
    app, console, cookie, token, slow = gated
    gate = console.hash_gate = HashGate(workers=1, waiters=8, wait_timeout=10)

    async def scenario():
        tasks = [asyncio.create_task(post(app, cookie, token, "198.51.100.1", username="first"))]
        await until(lambda: slow.active == 1, "the first hashing")
        for i in range(2, 7):
            tasks.append(asyncio.create_task(post(app, cookie, token, f"198.51.100.{i}", username=f"w{i}")))
            await until(lambda: gate.waiting == i - 1, f"waiter {i} queued")
        slow.release.set()
        return await asyncio.gather(*tasks)

    done = run(scenario())
    assert [d[0] for d in done] == [401] * 6
    assert slow.order == ["first", "w2", "w3", "w4", "w5", "w6"]


def test_a_waiter_that_gets_no_worker_in_time_gets_429_and_no_hash(gated):
    app, console, cookie, token, slow = gated
    gate = console.hash_gate = HashGate(workers=1, waiters=8, wait_timeout=0.3)

    async def scenario():
        first = asyncio.create_task(post(app, cookie, token, "198.51.100.1"))
        await until(lambda: slow.active == 1, "the first hashing")
        started = time.monotonic()
        second = await post(app, cookie, token, "198.51.100.2", username="other")
        took = time.monotonic() - started
        slow.release.set()
        return await first, second, took

    first, (status, headers, body), took = run(scenario())
    assert first[0] == 401
    assert status == 429 and "server is busy" in body and retry_after(headers) == hashgate.RETRY_AFTER
    assert 0.25 <= took < 3
    assert slow.order == ["zach"]
    assert "ip:198.51.100.2" not in console.ip_limiter._hits and "user:other" not in console.user_limiter._hits
    assert gate.waiting == 0 and gate.pending == 0


@pytest.mark.parametrize("first_peer, second_peer", [
    ("198.51.100.1", "198.51.100.1"),
    ("198.51.100.1", "::ffff:198.51.100.1"),
    ("2001:db8:1:2::1", "2001:db8:1:2::99"),  # one /64
])
def test_a_second_pending_sign_in_from_the_same_client_gets_429_at_once(gated, first_peer, second_peer):
    app, console, cookie, token, slow = gated

    async def scenario():
        first = asyncio.create_task(post(app, cookie, token, first_peer))
        await until(lambda: slow.active == 1, "the first hashing")
        started = time.monotonic()
        second = await post(app, cookie, token, second_peer, username="other")
        took = time.monotonic() - started
        # Another client meanwhile is not affected.
        third = asyncio.create_task(post(app, cookie, token, "203.0.113.77", username="third"))
        await until(lambda: slow.active == 2, "the other client hashing")
        slow.release.set()
        return await first, second, took, await third

    first, (status, headers, body), took, third = run(scenario())
    assert (first[0], third[0]) == (401, 401)
    assert status == 429 and "server is busy" in body and retry_after(headers) == hashgate.RETRY_AFTER
    assert took < 1 and slow.order == ["zach", "third"]
    key = console.limits.client(first_peer).key
    assert len(console.ip_limiter._hits[key]) == 1  # the refused one was given back
    assert "user:other" not in console.user_limiter._hits


def test_one_pending_sign_in_per_client_even_when_counted_in_a_fallback_bucket(gated):
    # Review round 1: the gate's "one pending" key is the client's own key,
    # not the storage slot it was counted in, so it can't change under a
    # pending sign-in, and clients sharing a fallback bucket don't block
    # each other's pending sign-in.
    app, console, cookie, token, slow = gated
    console.limits = LoginLimiter(max_keys=1)
    console.limits.reserve(console.limits.client("192.0.2.1"), None)

    async def scenario():
        first = asyncio.create_task(post(app, cookie, token, "203.0.113.1"))
        await until(lambda: slow.active == 1, "the first hashing")
        again = await post(app, cookie, token, "203.0.113.1", username="again")  # same client
        # Same /24 bucket, another client: may hash alongside.
        other = asyncio.create_task(post(app, cookie, token, "203.0.113.2", username="other"))
        await until(lambda: slow.active == 2, "the other client hashing")
        slow.release.set()
        return await first, again, await other

    first, again, other = run(scenario())
    assert first[0] == 401 and again[0] == 429 and other[0] == 401
    assert sum(len(q) for q in console.limits.clients._fallback.values()) == 2


def test_a_waiter_cancelled_before_its_hash_is_refunded():
    gate = HashGate(workers=1, waiters=2, wait_timeout=10)
    release = threading.Event()
    refunds = []

    async def scenario():
        first = asyncio.create_task(gate.run("a", release.wait, 10, refund=lambda: refunds.append("a")))
        await until(lambda: gate.running == 1, "a hashing")
        second = asyncio.create_task(gate.run("b", lambda: "b", refund=lambda: refunds.append("b")))
        await until(lambda: gate.waiting == 1, "b waiting")
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert gate.waiting == 0 and gate.pending == 1
        release.set()
        assert await first is True
        # The worker is free again and "b" may try again.
        assert await gate.run("b", lambda: "b") == "b"

    run(scenario())
    assert refunds == ["b"]
    assert gate.running == 0 and gate.pending == 0


def test_close_answers_every_waiter_and_refuses_new_sign_ins():
    gate = HashGate(workers=1, waiters=4, wait_timeout=30)
    release = threading.Event()
    refunds = []

    async def scenario():
        first = asyncio.create_task(gate.run("a", release.wait, 10))
        await until(lambda: gate.running == 1, "a hashing")
        waiters = [asyncio.create_task(gate.run(k, lambda: None, refund=lambda k=k: refunds.append(k)))
                   for k in ("b", "c")]
        await until(lambda: gate.waiting == 2, "two waiting")
        started = time.monotonic()
        # From another thread, as the shutdown watcher does.
        threading.Thread(target=gate.close).start()
        results = await asyncio.gather(*waiters, return_exceptions=True)
        took = time.monotonic() - started
        with pytest.raises(hashgate.Refused):
            await gate.run("d", lambda: None)
        release.set()
        return await first, results, took

    first, results, took = run(scenario())
    assert first is True and took < 2
    assert [r.reason for r in results] == [hashgate.CLOSED, hashgate.CLOSED]
    assert sorted(refunds) == ["b", "c"]
    gate.open()


# -- shutdown on a real server -------------------------------------------------------------------

def test_shutdown_answers_the_waiter_and_does_not_wait_for_running_hashes(settings):
    import uvicorn

    from controllerd.cli import console_server

    app = make_app(settings, allowed_hosts=None, trusted_proxies=["127.0.0.1"])
    console = app.state.console
    slow = SlowAuth()
    console.users.authenticate = slow
    console.install_shutdown_watcher()
    cookie, token = session_of(app)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, proxy_headers=False, access_log=False,
                            log_level="critical", timeout_graceful_shutdown=1)
    server = console_server(config)
    thread = threading.Thread(target=server.run, name="test-uvicorn", daemon=True)
    thread.start()
    out = {}

    def sign_in(i):
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            body = urlencode({"username": f"u{i}", "password": WRONG, "csrf": token})
            conn.request("POST", "/login", body=body, headers={
                "Host": PUBLIC, "Content-Type": "application/x-www-form-urlencoded",
                "Cookie": f"controllerd_session={cookie}", "X-Real-IP": f"198.51.100.{i}"})
            resp = conn.getresponse()
            out[i] = (resp.status, resp.getheader("Retry-After"), resp.read().decode(), time.monotonic())
            conn.close()
        except (OSError, http.client.HTTPException) as exc:
            out[i] = (type(exc).__name__, None, "", time.monotonic())

    try:
        deadline = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        clients = [threading.Thread(target=sign_in, args=(i,), daemon=True) for i in range(3)]
        for t in clients[:2]:
            t.start()
        end = time.monotonic() + 10
        while slow.active < 2:
            assert time.monotonic() < end, "two hashes never started"
            time.sleep(0.01)
        clients[2].start()
        while console.hash_gate.waiting < 1:
            assert time.monotonic() < end, "the third never waited"
            time.sleep(0.01)
        stopping = time.monotonic()
        server.handle_exit(signal.SIGTERM, None)
        clients[2].join(5)
        assert 2 in out, "the waiter got no answer"
        status, retry, body, at = out[2]
        assert status == 429 and retry == str(hashgate.RETRY_AFTER) and "server is busy" in body
        assert at - stopping < 2
        # The two hashes are still running (scrypt can't be interrupted):
        # the server exits anyway, after its graceful timeout.
        thread.join(10)
        assert not thread.is_alive(), "uvicorn did not shut down"
        assert slow.active == 2
        assert time.monotonic() - stopping < 6
    finally:
        slow.release.set()
        server.should_exit = True
        thread.join(10)
    end = time.monotonic() + 10
    while slow.active:
        assert time.monotonic() < end
        time.sleep(0.01)
    assert console.hash_gate.running == 0 and console.hash_gate.pending == 0


# -- review round 1 regressions ---------------------------------------------------------------------

def test_fallback_attempts_still_count_once_the_exact_table_has_room():
    # The exact table fills at t=0; a client uses up its 5 attempts in its
    # fallback bucket at t=100; at t=901 the exact entries expire. Its
    # attempts are still inside the window, so it stays blocked.
    lim, now = full_limiter()
    me = lim.client("203.0.113.50")
    now[0] = 100.0
    for _ in range(5):
        assert lim.reserve(me, None)[0] == 0
    now[0] = 901.0
    wait, held = lim.reserve(me, None)
    assert held is None and wait > 0
    assert lim.blocked(me) > 0
    # Usernames too.
    now = [0.0]
    lim = LoginLimiter(max_keys=1, clock=lambda: now[0])
    lim.reserve(lim.client("192.0.2.1"), lim.user("first"))
    now[0] = 100.0
    for i in range(10):
        assert lim.reserve(lim.client(f"10.{i}.0.1"), lim.user("victim"))[0] == 0
    now[0] = 901.0
    wait, held = lim.reserve(lim.client("10.99.0.1"), lim.user("victim"))
    assert held is None and wait > 0


def test_a_waiter_whose_deadline_passed_while_the_loop_was_busy_gets_no_worker():
    gate = HashGate(workers=1, waiters=2, wait_timeout=0.2)
    release = threading.Event()
    refunds, ran = [], []

    async def scenario():
        first = asyncio.create_task(gate.run("a", release.wait, 10))
        await until(lambda: gate.running == 1, "a hashing")
        second = asyncio.create_task(gate.run("b", lambda: ran.append("b"), refund=lambda: refunds.append("b")))
        await until(lambda: gate.waiting == 1, "b waiting")
        # The worker frees up after b's deadline, while the event loop is
        # blocked, so b's own timeout can't have run yet.
        threading.Timer(0.35, release.set).start()
        time.sleep(0.6)
        assert await first is True
        with pytest.raises(hashgate.Refused) as refused:
            await second
        return refused.value.reason

    reason = run(scenario())
    assert reason == hashgate.TIMEOUT
    assert ran == [] and refunds == ["b"]
    assert gate.running == 0 and gate.waiting == 0 and gate.pending == 0


def test_a_busy_answer_does_not_read_the_users_file(gated):
    # Review round 1: the hash workers may be busy because users.json is
    # stalled; the gate's 429 must not wait on that storage itself.
    app, console, cookie, token, slow = gated
    reads = []
    console.users.configured = lambda: reads.append(1) or True
    console.hash_gate.close()

    async def scenario():
        return await post(app, cookie, token, "198.51.100.9")

    status, headers, body = run(scenario())
    assert status == 429 and "server is busy" in body and retry_after(headers) == hashgate.RETRY_AFTER
    assert reads == [] and slow.order == []


def test_a_waiter_granted_a_worker_just_before_close_does_not_hash():
    # Review round 2: a finishing worker hands its slot to the next waiter;
    # close() runs before that waiter resumes. It must be refused (and
    # refunded) like the waiters still in line, not start a hash.
    gate = HashGate(workers=1, waiters=2, wait_timeout=10)
    release = threading.Event()
    refunds, ran = [], []

    async def scenario():
        first = asyncio.create_task(gate.run("a", release.wait, 10))
        await until(lambda: gate.running == 1, "a hashing")
        second = asyncio.create_task(gate.run("b", lambda: ran.append("b"), refund=lambda: refunds.append("b")))
        await until(lambda: gate.waiting == 1, "b waiting")
        # With the event loop blocked: a finishes and grants b, then close().
        release.set()
        end = time.monotonic() + 5
        while gate.waiting:
            assert time.monotonic() < end, "b never granted"
            time.sleep(0.005)
        gate.close()
        assert await first is True
        with pytest.raises(hashgate.Refused) as refused:
            await second
        return refused.value.reason

    reason = run(scenario())
    assert reason == hashgate.CLOSED
    assert ran == [] and refunds == ["b"]
    assert gate.running == 0 and gate.pending == 0


def test_limit_and_token_refusals_do_not_read_the_users_file(gated):
    # Review round 3: every refusal before the password check (a locked
    # client's 429, an expired token's 400) answers without users.json.
    app, console, cookie, token, slow = gated
    reads = []
    console.users.configured = lambda: reads.append(1) or True
    for _ in range(5):
        console.limits.reserve(console.limits.client("198.51.100.20"), None)

    async def scenario():
        locked = await post(app, cookie, token, "198.51.100.20")
        expired = await post(app, cookie, "not-the-token", "198.51.100.21")
        return locked, expired

    (s1, h1, b1), (s2, _h2, b2) = run(scenario())
    assert s1 == 429 and "Too many attempts" in b1 and retry_after(h1) >= 1
    assert s2 == 400 and "session expired" in b2
    assert reads == [] and slow.order == []


def test_the_sign_in_route_reads_users_json_only_on_hash_workers(settings, counters):
    # Review round 4: the failure page's "are there users?" read happened in
    # asyncio's default pool, outside the 2-worker bound (an overlong
    # username even skips the users.json read in authenticate). Every read
    # now happens on a hash worker.
    app = make_app(settings, allowed_hosts=None)
    console = app.state.console
    real = console.users.configured
    where = []

    def configured():
        where.append(threading.current_thread().name)
        return real()

    console.users.configured = configured
    cookie, token = session_of(app)
    where.clear()  # (the session's GET /login page reads it, as on main)

    async def scenario():
        return [await post(app, cookie, token, "198.51.100.30", username=name)
                for name in ("x" * 65, "nobody", "zach")]

    done = run(scenario())
    assert [d[0] for d in done] == [401, 401, 401]
    assert where and set(where) == {"login-hash"}
