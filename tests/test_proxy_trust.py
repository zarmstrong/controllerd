"""Proxy trust (proxytrust.py, issue #12 stage 2b): which client a login
comes from. The raw peer unless it is a trusted proxy (an IP, a CIDR or a
verified compose selector), whose single valid X-Real-IP then names the
client; selectors resolved per decision through one bounded Docker batch;
503 for every peer while one is unverified; /healthz untouched."""

import dataclasses
import http.client
import json
import os
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

import fake_containers as fc
from controllerd import identity, proxytrust
from controllerd.auth import Users
from controllerd.proxytrust import ProxyTrust, TrustLog
from controllerd.store import Store
from controllerd.web import create_app
from test_browser_boundaries import PASSWORD, PUBLIC, Lines, Receive, call, counters, headers_of, run  # noqa: F401

SELECTOR = "compose:zachs_stack/haproxy_server@zachs_stack_default"
PROXY_IP = "172.18.0.5"
CLIENT_IP = "203.0.113.7"


def make(settings, proxies=(), items=None, local=None, query=None):
    """(app, trust, query, log lines) with CONTROLLERD_TRUSTED_PROXIES=proxies."""
    s = dataclasses.replace(settings, allowed_hosts=None, trusted_proxies=list(proxies))
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    if query is None:
        query = fc.FakeQuery(items if items is not None else [fc.console(), fc.proxy()])
    lines = Lines()
    lines.report = TrustLog(write=lines)
    trust = ProxyTrust(s, query=query, local=local or fc.local, log=lines.report)
    app = create_app(s, start_scheduler=False, proxy_trust=trust)
    return app, trust, query, lines


def client(app, peer):
    return TestClient(app, base_url=f"https://{PUBLIC}", client=(peer, 50000))


def attempt(c, headers=None, password="not the password"):
    """A login attempt with a valid login token (so it reaches the counters)."""
    token = re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)
    return c.post("/login", data={"username": "zach", "password": password, "csrf": token},
                  headers=headers or [], follow_redirects=False)


def ip_keys(app):
    return {k for k in app.state.console.ip_limiter._hits}


def form_post(app, peer, headers, receive=None):
    """POST /login straight through ASGI (records whether the body was read)."""
    receive = receive or Receive([b"username=zach&password=x&csrf=y"])
    hdrs = headers_of(("Host", PUBLIC), ("Content-Type", "application/x-www-form-urlencoded"), *headers)
    status, out, body = run(call(app, "POST", "/login", hdrs, receive, client=(peer, 50000)))
    return status, out, body, receive


@pytest.fixture(autouse=True)
def no_deny_memory(monkeypatch):
    """Each decision asks again (the deny memory is tested on its own)."""
    monkeypatch.setattr(proxytrust, "DENY_FOR", 0.0)


# -- untrusted and IP/CIDR peers ---------------------------------------------------------------

def test_default_ignores_x_real_ip_and_keys_on_the_peer(settings, counters):
    app, trust, query, lines = make(settings)
    with client(app, "192.0.2.10") as c:
        r = attempt(c, [("X-Real-IP", CLIENT_IP), ("X-Forwarded-For", "198.51.100.1")])
        assert r.status_code == 401
    assert ip_keys(app) == {"ip:192.0.2.10"} and counters["hash"] == 1
    assert query.calls == []  # no selector, no Docker
    assert [line for line in lines if "ignored X-Real-IP from 192.0.2.10" in line]
    assert not any(CLIENT_IP in line for line in lines)


def test_an_untrusted_peer_never_lands_in_a_forwarded_bucket(settings):
    app, *_ = make(settings, ["10.9.9.9"])
    with client(app, "192.0.2.10") as c:
        for _ in range(5):
            assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
        # Blocked on its own address, whatever it claims to be.
        assert attempt(c, [("X-Real-IP", "198.51.100.99")]).status_code == 429
    assert ip_keys(app) == {"ip:192.0.2.10"}


@pytest.mark.parametrize("proxies, peer", [
    (["172.18.0.5"], "172.18.0.5"),
    (["172.18.0.0/16"], "172.18.0.5"),
    (["::ffff:172.18.0.5"], "172.18.0.5"),
    (["172.18.0.5"], "::ffff:172.18.0.5"),  # a dual-stack socket's peer
    (["2001:db8::/64"], "2001:db8::5"),
])
def test_a_trusted_peer_names_the_client(settings, counters, proxies, peer):
    app, trust, query, _ = make(settings, proxies)
    with client(app, peer) as c:
        assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
        assert attempt(c, [("X-Real-IP", "::ffff:198.51.100.4")]).status_code == 401
        assert attempt(c, [("X-Real-IP", "2001:DB8::0:9")]).status_code == 401
    # Stage 2c: an IPv6 client is counted per /64 (CONTROLLERD_LOGIN_IPV6_PREFIX),
    # no longer per address; the header is still read in canonical form.
    assert ip_keys(app) == {f"ip:{CLIENT_IP}", "ip:198.51.100.4", "ip:2001:db8::/64"}
    assert query.calls == []


def test_other_forwarded_headers_are_ignored(settings):
    app, *_ = make(settings, ["172.18.0.5"])
    with client(app, "172.18.0.5") as c:
        r = attempt(c, [("X-Real-IP", CLIENT_IP), ("X-Forwarded-For", "198.51.100.1"),
                        ("Forwarded", "for=198.51.100.2;proto=https"), ("X-Forwarded-Proto", "https"),
                        ("CF-Connecting-IP", "198.51.100.3"), ("True-Client-IP", "198.51.100.4")])
        assert r.status_code == 401
    assert ip_keys(app) == {f"ip:{CLIENT_IP}"}


@pytest.mark.parametrize("values", [
    [],
    [CLIENT_IP, CLIENT_IP],
    [CLIENT_IP, "198.51.100.1"],
    [f"{CLIENT_IP}, 198.51.100.1"],
    [f"{CLIENT_IP},198.51.100.1"],
    [f"{CLIENT_IP}:4433"],
    ["[2001:db8::1]"],
    ["[2001:db8::1]:443"],
    ["fe80::1%eth0"],
    ["unknown"],
    [""],
    ["203.0.113.256"],
    ["0203.0.113.7"],
    [f" {CLIENT_IP}"],
])
def test_a_trusted_proxy_without_one_valid_x_real_ip_gets_400_before_anything(settings, counters, values):
    app, trust, query, lines = make(settings, ["172.18.0.5"])
    status, headers, body, receive = form_post(app, "172.18.0.5", [("X-Real-IP", v) for v in values])
    assert status == 400 and "one valid client address" in body
    assert receive.calls == 0, "the body was read"
    assert counters["hash"] == 0 and len(app.state.console.ip_limiter) == 0
    assert len(app.state.console.user_limiter) == 0
    assert app.state.console.hash_gate.calls == 0  # nor the hash gate (stage 2c)
    # Never the proxy's own bucket either; and the warning quotes no value.
    assert any("trusted proxy 172.18.0.5 sent" in line for line in lines)
    for v in values:
        if v.strip():
            assert not any(v.strip() in line for line in lines)


def test_the_400_comes_before_a_blocked_proxy_address(settings, counters):
    """Even with the proxy's own address blocked (as under the old code, where
    every proxied login shared it) a bad header is a 400, not that bucket's 429."""
    app, *_ = make(settings, ["172.18.0.5"])
    for _ in range(5):
        app.state.console.ip_limiter.reserve("ip:172.18.0.5")
    status, _, _, receive = form_post(app, "172.18.0.5", [])
    assert status == 400 and receive.calls == 0
    assert app.state.console.hash_gate.calls == 0


def test_non_ascii_x_real_ip_is_malformed(settings, counters):
    app, *_ = make(settings, ["172.18.0.5"])
    hdrs = headers_of(("Host", PUBLIC), ("Content-Type", "application/x-www-form-urlencoded"))
    hdrs.append((b"x-real-ip", "203.0.113.7 ".encode("latin-1")))
    status, _, _ = run(call(app, "POST", "/login", hdrs, Receive([b"a=b"]), client=("172.18.0.5", 1)))
    assert status == 400 and counters["hash"] == 0


# -- compose selectors ----------------------------------------------------------------------------

def test_a_verified_selector_trusts_the_proxy_at_its_address(settings, counters):
    app, trust, query, _ = make(settings, [SELECTOR])
    with client(app, PROXY_IP) as c:
        assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
    with client(app, "10.20.0.3") as c:  # the proxy's address on another network: not trusted
        assert attempt(c, [("X-Real-IP", "198.51.100.1")]).status_code == 401
    assert ip_keys(app) == {f"ip:{CLIENT_IP}", "ip:10.20.0.3"}
    # One ps + inspect round per decision; nothing cached.
    assert query.ps_count() == 2 and trust.batches == 2
    ps = query.calls[0]
    assert ps[:2] == ["ps", "--no-trunc"] and "label=com.docker.compose.config-hash" in ps
    assert "label=com.docker.compose.project=zachs_stack" in ps
    assert "label=com.docker.compose.service=haproxy_server" in ps
    assert query.calls[1] == ["inspect", "--type", "container", "--", fc.CONSOLE_ID, "p1" * 32]
    assert all(0 < t <= proxytrust.DEADLINE for t in query.timeouts)


def test_a_selector_with_an_ipv6_endpoint(settings):
    items = [fc.console(), fc.proxy(ipv6={fc.DEFAULT_NET: "fd00:18::5"})]
    app, *_ = make(settings, [SELECTOR], items=items)
    with client(app, "fd00:18::5") as c:
        assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
    assert ip_keys(app) == {f"ip:{CLIENT_IP}"}


SECOND = "p2" * 32


@pytest.mark.parametrize("items, why", [
    ([fc.console()], "0 running"),
    ([fc.console(), fc.proxy(), fc.proxy(SECOND, "172.18.0.6")], "2 running"),
    ([fc.console(), fc.proxy(running=False)], "0 running"),
    ([fc.console(), fc.proxy(status="paused")], "0 running"),
    ([fc.console(), fc.proxy(oneoff=True)], "0 running"),
    # A `docker run` of the proxy's image: its project/service labels, no config-hash.
    ([fc.console(), fc.proxy(config_hash=False, extra_labels={fc.PROJECT: "zachs_stack",
                                                               fc.SERVICE: "haproxy_server"})], "0 running"),
    ([fc.console(), fc.proxy(project="other_stack")], "0 running"),
    ([fc.console(), fc.proxy(networks={"edge": "10.20.0.3"})], "not attached to zachs_stack_default"),
    ([fc.console(networks={"edge": "10.20.0.2"}), fc.proxy()], "console is not attached"),
    ([fc.console(), fc.proxy(network_ids={fc.DEFAULT_NET: "99" * 32})], "different networks"),
    ([fc.console(), fc.proxy(networks={fc.DEFAULT_NET: ""})], "no address"),
    ([fc.console(running=False), fc.proxy()], "identity is unverified"),
    ([fc.console(hostname="other"), fc.proxy()], "identity is unverified"),
    ([fc.proxy()], "docker inspect failed"),  # "No such container" for the console itself
])
def test_an_unverified_selector_refuses_every_peer_with_503(settings, counters, items, why):
    app, trust, query, lines = make(settings, [SELECTOR, "192.0.2.10"], items=items)
    for peer in (PROXY_IP, "172.18.0.6", "192.0.2.10", "127.0.0.1"):
        status, headers, body, receive = form_post(app, peer, [("X-Real-IP", CLIENT_IP)])
        assert (status, headers["retry-after"]) == (503, proxytrust.RETRY_AFTER), peer
        assert "can't verify its proxy" in body
        assert receive.calls == 0
    assert counters["hash"] == 0 and len(app.state.console.ip_limiter) == 0
    assert len(app.state.console.user_limiter) == 0
    assert app.state.console.hash_gate.calls == 0  # nor the hash gate (stage 2c)
    assert any(why in line for line in lines), list(lines)


def test_a_console_outside_a_container_denies_selectors_without_docker(settings, counters):
    outside = lambda: identity.Local(runtime_ids=frozenset(), hostname="host", mount_points=frozenset(),
                                     in_container=False)  # noqa: E731
    app, trust, query, _ = make(settings, [SELECTOR], local=outside)
    status, headers, _, _ = form_post(app, PROXY_IP, [("X-Real-IP", CLIENT_IP)])
    assert status == 503 and headers["retry-after"] and query.calls == []


@pytest.mark.parametrize("which, err", [
    ("ps", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."),
    ("inspect", "permission denied while trying to connect to the Docker daemon socket"),
])
def test_a_docker_failure_is_a_503(settings, counters, which, err):
    app, trust, query, _ = make(settings, [SELECTOR])
    query.fail[which] = (1, err)
    assert form_post(app, PROXY_IP, [("X-Real-IP", CLIENT_IP)])[0] == 503
    assert counters["hash"] == 0 and app.state.console.hash_gate.calls == 0


def test_a_candidate_removed_between_ps_and_inspect_counts_as_gone(settings):
    query = fc.FakeQuery([fc.console(), fc.proxy(), fc.proxy(SECOND, "172.18.0.6")])
    real = query.__call__

    def racing(args, **kw):
        if args[0] == "inspect":
            query.items = [it for it in query.items if it["Id"] != SECOND]
        return real(args, **kw)

    app, *_ = make(settings, [SELECTOR], query=racing)
    with client(app, PROXY_IP) as c:
        assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
    assert ip_keys(app) == {f"ip:{CLIENT_IP}"}


def test_healthz_never_resolves(settings, counters):
    def query(*a, **kw):
        raise AssertionError("/healthz asked Docker")

    app, trust, _, _ = make(settings, [SELECTOR], query=query)
    for headers in ([], [(b"x-real-ip", b"bad, value")], [(b"host", b"elsewhere")]):
        status, _, body = run(call(app, "GET", "/healthz", headers, client=(PROXY_IP, 1)))
        assert (status, body) == (200, "ok")
    assert trust.batches == 0


def test_pages_that_dont_key_on_the_client_dont_resolve(settings):
    def query(*a, **kw):
        raise AssertionError("asked Docker")

    app, trust, _, _ = make(settings, [SELECTOR], query=query)
    with client(app, PROXY_IP) as c:
        assert c.get("/login").status_code == 200
    assert trust.batches == 0


# -- recreation, outages, the deny memory -------------------------------------------------------

def test_recreation_moves_trust_to_the_new_address(settings):
    query = fc.FakeQuery([fc.console(), fc.proxy("p1" * 32, PROXY_IP)])
    app, *_ = make(settings, [SELECTOR], query=query)
    with client(app, PROXY_IP) as c:
        assert attempt(c, [("X-Real-IP", "198.51.100.1")]).status_code == 401
    # Recreated: a new container, a new address.
    query.items = [fc.console(), fc.proxy(SECOND, "172.18.0.9")]
    with client(app, "172.18.0.9") as c:
        assert attempt(c, [("X-Real-IP", "198.51.100.2")]).status_code == 401
    with client(app, PROXY_IP) as c:  # the old address is no longer trusted
        assert attempt(c, [("X-Real-IP", "198.51.100.3")]).status_code == 401
    # And a `docker run` copy that took over the old address isn't either.
    query.items.append(fc.proxy("p3" * 32, PROXY_IP, config_hash=False))
    with client(app, PROXY_IP) as c:
        assert attempt(c, [("X-Real-IP", "198.51.100.4")]).status_code == 401
    assert ip_keys(app) == {"ip:198.51.100.1", "ip:198.51.100.2", f"ip:{PROXY_IP}"}


def test_an_outage_refuses_old_and_new_addresses_and_recovery_reverifies(settings, counters):
    query = fc.FakeQuery([fc.console(), fc.proxy()])
    app, *_ = make(settings, [SELECTOR], query=query)
    query.fail["ps"] = (1, "Cannot connect to the Docker daemon")
    for peer in (PROXY_IP, "172.18.0.9"):
        assert form_post(app, peer, [("X-Real-IP", CLIENT_IP)])[0] == 503
    del query.fail["ps"]
    query.items = [fc.console(), fc.proxy(SECOND, "172.18.0.9")]  # recreated meanwhile
    with client(app, "172.18.0.9") as c:
        assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
    with client(app, PROXY_IP) as c:
        assert attempt(c, [("X-Real-IP", "198.51.100.3")]).status_code == 401
    assert ip_keys(app) == {f"ip:{CLIENT_IP}", f"ip:{PROXY_IP}"}


def test_only_a_denial_is_remembered(settings, monkeypatch):
    monkeypatch.setattr(proxytrust, "DENY_FOR", 30.0)
    clock = [100.0]
    s = dataclasses.replace(settings, trusted_proxies=[SELECTOR])
    query = fc.FakeQuery([fc.console(), fc.proxy()])
    trust = ProxyTrust(s, query=query, local=fc.local, clock=lambda: clock[0])
    scope = {"client": (PROXY_IP, 1), "headers": [(b"x-real-ip", CLIENT_IP.encode())]}
    assert run(trust.decide(scope)).client == CLIENT_IP
    assert run(trust.decide(scope)).client == CLIENT_IP
    assert trust.batches == 2  # success: asked again
    query.fail["ps"] = (1, "down")
    assert run(trust.decide(scope)).status == 503
    del query.fail["ps"]
    assert run(trust.decide(scope)).status == 503  # within DENY_FOR: no Docker call
    assert trust.batches == 3
    clock[0] += 31
    assert run(trust.decide(scope)).client == CLIENT_IP
    assert trust.batches == 4


def test_close_stops_a_running_batch_and_refuses(settings):
    s = dataclasses.replace(settings, trusted_proxies=[SELECTOR])
    query = fc.FakeQuery([fc.console(), fc.proxy()])
    trust = ProxyTrust(s, query=query, local=fc.local)
    trust.close()
    scope = {"client": (PROXY_IP, 1), "headers": [(b"x-real-ip", CLIENT_IP.encode())]}
    assert run(trust.decide(scope)).status == 503 and query.calls == []


# -- one batch, eight waiters, a deadline ------------------------------------------------------

@pytest.fixture
def served(settings):
    """A real uvicorn server on loopback (proxy_headers=False, as cmd_serve)
    whose app trusts SELECTOR; the fake proxy's address is 127.0.0.1."""
    import uvicorn

    query = fc.FakeQuery([fc.console(), fc.proxy(ip="127.0.0.1")])
    app, trust, _, lines = make(settings, [SELECTOR], query=query)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, proxy_headers=False, access_log=False,
                            log_level="warning", timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="test-uvicorn", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        yield server.servers[0].sockets[0].getsockname()[1], app, trust, query
    finally:
        if query.gate is not None:
            query.gate.set()
        server.should_exit = True
        thread.join(timeout=15)


def _post_login(port, real_ip, out, i):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("POST", "/login", body="username=zach&password=x&csrf=forged",
                     headers={"Host": PUBLIC, "Content-Type": "application/x-www-form-urlencoded",
                              "X-Real-IP": real_ip})
        resp = conn.getresponse()
        out[i] = (resp.status, resp.getheader("Retry-After"), resp.read().decode())
    finally:
        conn.close()


def test_nine_concurrent_decisions_share_one_batch_of_eight(served, counters):
    port, app, trust, query = served
    query.gate = threading.Event()
    out = {}
    threads = [threading.Thread(target=_post_login, args=(port, f"198.51.100.{i}", out, i)) for i in range(8)]
    for t in threads:
        t.start()
    end = time.monotonic() + 20
    while not (trust._batch is not None and trust._batch.waiters == proxytrust.MAX_WAITERS):
        assert time.monotonic() < end, "the eight decisions never all waited"
        time.sleep(0.01)
    # The ninth: refused at once (the gate is still closed).
    ninth = {}
    _post_login(port, "198.51.100.9", ninth, 0)
    assert ninth[0][:2] == (503, proxytrust.RETRY_AFTER)
    query.gate.set()
    for t in threads:
        t.join(30)
    # The eight got through to the login's own checks (a forged login token).
    assert sorted(v[0] for v in out.values()) == [400] * 8
    assert all("session expired" in v[2] for v in out.values())
    assert query.ps_count() == 1 and trust.batches == 1
    assert counters["hash"] == 0


def test_a_batch_past_its_deadline_is_killed_and_answers_503(pristine_settings, tmp_path, monkeypatch, counters):
    """A real process (the fake docker CLI, stalled): the decision gets its
    503 at the deadline, and the process group is stopped."""
    import fake_docker

    monkeypatch.setattr(proxytrust, "DEADLINE", 1.0)
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    data = tmp_path / "fake"
    data.mkdir()
    (data / "inspect.json").write_text(json.dumps([fc.console(), fc.proxy()]))
    fake_docker.install(str(tmp_path / "bin"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(data))
    monkeypatch.setenv("FAKE_DOCKER_SLEEP", "ps:60")
    monkeypatch.setenv("FAKE_DOCKER_PIDS", str(tmp_path / "pids"))
    s = dataclasses.replace(pristine_settings, compose_dir=compose_dir)
    app, trust, _, _ = make(s, [SELECTOR], query=None, local=fc.local)
    trust._query = None  # the real Docker.from_settings(...).query
    started = time.monotonic()
    status, headers, _, receive = form_post(app, PROXY_IP, [("X-Real-IP", CLIENT_IP)])
    took = time.monotonic() - started
    assert (status, headers["retry-after"]) == (503, proxytrust.RETRY_AFTER)
    assert took < 4, f"answered after {took:.1f}s"
    assert receive.calls == 0 and counters["hash"] == 0 and app.state.console.hash_gate.calls == 0
    end = time.monotonic() + 15
    while trust._batch.running:
        assert time.monotonic() < end, "the batch never finished"
        time.sleep(0.05)
    pids = [int(p) for p in (tmp_path / "pids").read_text().split()]
    assert pids
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_the_batch_runs_through_the_compose_policy(pristine_settings, tmp_path, monkeypatch):
    """The real Docker.from_settings: `docker ps` and `docker inspect` in the
    compose directory with the policy's environment (a fake docker CLI)."""
    import fake_docker

    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    data = tmp_path / "fake"
    data.mkdir()
    (data / "inspect.json").write_text(json.dumps([fc.console(), fc.proxy(), fc.proxy(SECOND, running=False)]))
    fake_docker.install(str(tmp_path / "bin"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(data))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "calls.log"))
    s = dataclasses.replace(pristine_settings, compose_dir=compose_dir)
    app, trust, _, _ = make(s, [SELECTOR], local=fc.local)
    trust._query = None
    with client(app, PROXY_IP) as c:
        assert attempt(c, [("X-Real-IP", CLIENT_IP)]).status_code == 401
    assert ip_keys(app) == {f"ip:{CLIENT_IP}"}
    calls = [json.loads(line) for line in (tmp_path / "calls.log").read_text().splitlines()]
    assert [c["argv"][0] for c in calls] == ["ps", "inspect"]
    assert all(c["cwd"] == os.path.realpath(compose_dir) for c in calls)
    assert calls[1]["argv"] == ["inspect", "--type", "container", "--", fc.CONSOLE_ID, "p1" * 32]


# -- warnings ------------------------------------------------------------------------------------

def test_warnings_are_bounded_and_quote_no_header(settings):
    app, trust, _, lines = make(settings, ["172.18.0.5"])
    secret = "secret-header-value-1234"
    for _ in range(20):
        form_post(app, "192.0.2.10", [("X-Real-IP", secret)])
        form_post(app, "172.18.0.5", [("X-Real-IP", secret)])
    warned = [line for line in lines if line.startswith("controllerd: proxy trust:")]
    assert len(warned) == 2, warned  # one per (kind, peer) per 10 minutes
    assert not any(secret in line for line in lines)
    trust.log.flush()
    assert any("more warning(s) not logged" in line for line in lines)
