"""Browser boundaries of the console: Host and Origin checks (enforce and
report mode), the /healthz exemption, bounded request bodies, CSRF before
bodies, login/logout hardening, safe external links and the login page text."""

import asyncio
import os
import dataclasses
import re
import socket
import threading
import time
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from controllerd import auth, boundary
from controllerd.auth import Users
from controllerd.boundary import ReportLog
from controllerd.store import Store
from controllerd.urlpolicy import commit_href, safe_href
from controllerd.web import create_app

PASSWORD = "a long enough password"
PUBLIC = "controllerd.example"


# -- helpers ---------------------------------------------------------------------------------------

class Lines(list):
    """The lines a ReportLog wrote. Its writer thread writes them, so every
    read first waits for the queued lines (`report` is the ReportLog)."""

    report = None

    def __call__(self, line):
        self.append(line)

    def _drained(self):
        if self.report is not None:
            assert self.report.drain(5), "the report log's writer is stuck"
        return self

    def __eq__(self, other):
        return list.__eq__(self._drained(), other)

    def __len__(self):
        return list.__len__(self._drained())

    def __getitem__(self, i):
        return list.__getitem__(self._drained(), i)

    def __iter__(self):
        return list.__iter__(self._drained())

    @property
    def events(self):
        """Without the "N more not logged" totals (the app's shutdown adds one)."""
        return [line for line in self if "would refuse " in line]


def make_app(settings, **changes):
    s = dataclasses.replace(settings, **changes)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    log = Lines()
    log.report = ReportLog(write=log)
    app = create_app(s, start_scheduler=False, report_log=log.report)
    app.state.log_lines = log
    return app


@pytest.fixture
def counters(monkeypatch):
    """Counts password hashes and job submissions (both must stay 0 in refused cases)."""
    seen = {"hash": 0, "jobs": 0}
    real_verify = auth.verify_password

    def verify(*a, **kw):
        seen["hash"] += 1
        return real_verify(*a, **kw)

    monkeypatch.setattr(auth, "verify_password", verify)
    from controllerd.jobs import JobManager

    class Started:
        def to_dict(self):
            return {"id": "counted"}

    def submit(self, *a, **kw):
        # Counted, never run: no job may start in a refused case.
        seen["jobs"] += 1
        return Started()

    monkeypatch.setattr(JobManager, "submit", submit)
    return seen


def client_for(app, host=PUBLIC, scheme="https"):
    return TestClient(app, base_url=f"{scheme}://{host}")


def login_token(client):
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)


def login(client, headers=None):
    return client.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": login_token(client)},
                       headers=headers or {}, follow_redirects=False)


def page_token(client):
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)


class Receive:
    """An ASGI receive that records whether (and how often) it was called."""

    def __init__(self, chunks=(b"",), delay=0.0, gate=None):
        self.chunks = list(chunks)
        self.delay = delay
        self.gate = gate  # an asyncio.Event to wait for before the first chunk
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.chunks:
            chunk = self.chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(self.chunks)}
        await asyncio.sleep(3600)  # after the body: wait for a disconnect


def headers_of(*pairs):
    return [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in pairs]


async def call(app, method, path, headers, receive=None, scheme="https", client=("127.0.0.1", 50000)):
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": scheme,
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": headers,
             "client": client, "server": ("127.0.0.1", 8080), "state": {}}
    receive = receive or Receive()
    sent = []

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict((k.decode(), v.decode()) for k, v in start["headers"]), body.decode()


def run(coro):
    return asyncio.run(coro)


def session_cookie(client) -> str:
    return client.cookies.get("controllerd_session")


@pytest.fixture
def enforce_app(settings):
    return make_app(settings, allowed_hosts=None)  # derived from the public URL: controllerd.example


@pytest.fixture
def report_app(settings):
    return make_app(settings, allowed_hosts=None, host_check_mode="report")


@pytest.fixture
def signed_in(enforce_app):
    """(app, session cookie, action token) of a signed-in browser at the public host."""
    with client_for(enforce_app) as c:
        assert login(c).status_code == 303
        token = page_token(c)
        cookie = session_cookie(c)
    return enforce_app, cookie, token


# -- Host ------------------------------------------------------------------------------------------

def test_enforce_refuses_unlisted_host(enforce_app):
    with client_for(enforce_app, "elsewhere.example") as c:
        r = c.get("/login")
        assert r.status_code == 400 and r.text == "Unknown host"
        assert "set-cookie" not in r.headers  # refused before the session middleware
        assert r.headers["x-frame-options"] == "DENY" and "default-src 'self'" in r.headers["content-security-policy"]
        for path in ("/static/app.css", "/favicon.ico", "/", "/partials/repos"):
            assert c.get(path).status_code == 400, path
        assert c.head("/healthz").status_code == 400  # only GET /healthz is exempt
    with client_for(enforce_app) as c:
        assert c.get("/login").status_code == 200
    with client_for(enforce_app, "Controllerd.Example.") as c:  # case and the trailing dot normalize
        assert c.get("/login").status_code == 200
    with client_for(enforce_app) as c:  # an entry without a port matches only no port
        assert c.get("/login", headers={"Host": f"{PUBLIC}:443"}).status_code == 400


def test_host_entry_with_a_port_matches_only_that_port(settings):
    app = make_app(settings, allowed_hosts=[f"{PUBLIC}:8443"], public_url="")
    with client_for(app, f"{PUBLIC}:8443") as c:
        assert c.get("/login").status_code == 200
    for host in (PUBLIC, f"{PUBLIC}:8444"):
        with client_for(app, host) as c:
            assert c.get("/login").status_code == 400, host


@pytest.mark.parametrize("mode", ["enforce", "report"])
@pytest.mark.parametrize("hosts, problem", [
    ([], "Missing or repeated Host header"),
    ([PUBLIC, PUBLIC], "Missing or repeated Host header"),
    (["controllerd.example/x"], "Malformed Host header"),
    (["user@controllerd.example"], "Malformed Host header"),
    (["*.example"], "Malformed Host header"),
    (["controllerd.example:0"], "Malformed Host header"),
    (["bücher.example"], "Malformed Host header"),
    ([""], "Malformed Host header"),
])
def test_missing_duplicate_malformed_host_refused_in_both_modes(settings, mode, hosts, problem):
    app = make_app(settings, allowed_hosts=None, host_check_mode=mode)
    headers = [(b"host", h.encode("utf-8")) for h in hosts]
    status, hdrs, body = run(call(app, "GET", "/login", headers))
    assert (status, body) == (400, problem)
    assert "set-cookie" not in hdrs
    assert app.state.log_lines == []


def test_report_mode_allows_and_logs_unlisted_host(report_app):
    with client_for(report_app, "Alias.Example") as c:
        r = c.get("/login?next=/secret-path", headers={"Cookie": "other=cookie-value"})
        assert r.status_code == 200
        c.get("/login")
    lines = report_app.state.log_lines.events
    assert lines == ["controllerd: report mode: would refuse host 'alias.example' (not in CONTROLLERD_ALLOWED_HOSTS)"]
    assert not any("secret-path" in line or "cookie-value" in line for line in lines)


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_healthz_is_exempt_with_any_or_no_host(settings, mode, counters):
    app = make_app(settings, allowed_hosts=None, host_check_mode=mode)
    for headers in ([], [(b"host", b"elsewhere.example")], [(b"host", b"a"), (b"host", b"b")], [(b"host", b"*bad*")]):
        status, hdrs, body = run(call(app, "GET", "/healthz", headers, scheme="http"))
        assert (status, body) == (200, "ok")
        assert "set-cookie" not in hdrs and hdrs["cache-control"] == "no-store"
    assert app.state.log_lines == []
    # Not exempt: other methods on the path.
    assert run(call(app, "HEAD", "/healthz", []))[0] == 400
    assert run(call(app, "POST", "/healthz", []))[0] == 400


def test_healthz_touches_no_session_store_or_lock(enforce_app, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("healthz touched the store")

    for name in ("read", "snapshot", "run_lock", "session_secret"):
        monkeypatch.setattr(Store, name, boom)
    status, hdrs, body = run(call(enforce_app, "GET", "/healthz",
                                  [(b"cookie", b"controllerd_session=garbage")], scheme="http"))
    assert (status, body) == (200, "ok") and "set-cookie" not in hdrs


@pytest.mark.parametrize("mode", ["enforce", "report"])
@pytest.mark.parametrize("ready", [True, False])
def test_readyz_is_exempt_with_any_or_no_host(settings, mode, ready):
    """Stage 3b: GET /readyz is exempt exactly as GET /healthz: answered by
    the boundary from the readiness flag alone, fixed bodies."""
    async def inner(scope, receive, send):
        raise AssertionError("GET /readyz went past the boundary")

    lines = Lines()
    lines.report = ReportLog(write=lines)
    s = dataclasses.replace(settings, allowed_hosts=None, host_check_mode=mode)
    app = boundary.BrowserBoundary(inner, settings=s, gate=boundary.BodyGate(), report=lines.report,
                                   ready=lambda: ready)
    for headers in ([], [(b"host", b"elsewhere.example")], [(b"host", b"a"), (b"host", b"b")], [(b"host", b"*bad*")],
                    [(b"host", PUBLIC.encode()), (b"cookie", b"controllerd_session=garbage")]):
        status, hdrs, body = run(call(app, "GET", "/readyz", headers, scheme="http"))
        assert (status, body) == ((200, "ready") if ready else (503, "not ready"))
        assert "set-cookie" not in hdrs and (ready or hdrs["retry-after"] == "5")
    assert lines == []
    # Not exempt: other methods on the path, and other spellings of it.
    for method, path in (("HEAD", "/readyz"), ("POST", "/readyz"), ("GET", "/readyz/"), ("GET", "/Readyz")):
        assert run(call(app, method, path, []))[0] == 400


def test_readyz_touches_no_session_store_or_lock(enforce_app, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("readyz touched the store")

    for name in ("read", "snapshot", "run_lock", "session_secret"):
        monkeypatch.setattr(Store, name, boom)
    status, hdrs, body = run(call(enforce_app, "GET", "/readyz",
                                  [(b"cookie", b"controllerd_session=garbage")], scheme="http"))
    assert (status, body) == (200, "ready") and "set-cookie" not in hdrs and hdrs["cache-control"] == "no-store"


# -- a real server ---------------------------------------------------------------------------------

def _raw(port, data: bytes, timeout=10.0) -> bytes:
    end = time.monotonic() + timeout
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            sock.settimeout(max(0.01, end - time.monotonic()))
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


@pytest.fixture
def real_server(settings):
    """uvicorn as cmd_serve configures it, on an ephemeral loopback port."""
    import uvicorn

    app = make_app(settings, allowed_hosts=None)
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
        port = server.servers[0].sockets[0].getsockname()[1]
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        assert not thread.is_alive(), "uvicorn did not shut down"
    with pytest.raises(OSError):  # the listening socket is closed
        socket.create_connection(("127.0.0.1", port), timeout=1).close()


def test_real_server_healthz_without_host_and_host_checks(real_server):
    port = real_server
    ok = _raw(port, b"GET /healthz HTTP/1.0\r\n\r\n")
    assert ok.startswith(b"HTTP/1.1 200 ") and ok.endswith(b"\r\n\r\nok")
    ready = _raw(port, b"GET /readyz HTTP/1.0\r\n\r\n")  # stage 3b: exempt the same way
    assert ready.startswith(b"HTTP/1.1 200 ") and ready.endswith(b"\r\n\r\nready")
    unlisted = _raw(port, b"GET /login HTTP/1.1\r\nHost: elsewhere.example\r\nConnection: close\r\n\r\n")
    assert unlisted.startswith(b"HTTP/1.1 400 ") and unlisted.endswith(b"Unknown host")
    twice = _raw(port, b"GET /login HTTP/1.1\r\nHost: controllerd.example\r\nHost: controllerd.example\r\n"
                       b"Connection: close\r\n\r\n")
    assert twice.startswith(b"HTTP/1.1 400 ")
    no_host = _raw(port, b"GET /login HTTP/1.0\r\n\r\n")
    assert no_host.startswith(b"HTTP/1.1 400 ") and no_host.endswith(b"Missing or repeated Host header")
    listed = _raw(port, b"GET /login HTTP/1.1\r\nHost: controllerd.example\r\nConnection: close\r\n\r\n")
    assert listed.startswith(b"HTTP/1.1 200 ")


def test_real_server_refuses_a_declared_oversized_body_without_reading_it(real_server):
    # 20000 bytes declared, none sent: an answer at all proves nothing waited for the body.
    resp = _raw(real_server, b"POST /api/check HTTP/1.1\r\nHost: controllerd.example\r\nConnection: close\r\n"
                             b"Content-Type: application/json\r\nContent-Length: 20000\r\n\r\n", timeout=5)
    assert resp.startswith(b"HTTP/1.1 413 ")


def test_real_server_closes_after_answering_without_reading_a_chunked_body(real_server):
    """Codex r3: actions that take no body (and refusals) answered without
    reading it, and the server then kept reading (and dropping) a chunked
    stream of any size or pace. The answer now closes the connection."""
    with socket.create_connection(("127.0.0.1", real_server), timeout=10) as sock:
        sock.sendall(b"POST /api/check HTTP/1.1\r\nHost: controllerd.example\r\nContent-Type: application/json\r\n"
                     b"Transfer-Encoding: chunked\r\n\r\n4000\r\n" + b" " * 0x4000 + b"\r\n")
        t0 = time.monotonic()
        data = b""
        sock.settimeout(4)
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pytest.fail(f"the connection stayed open after the answer ({data[:40]!r})")
        assert data.startswith(b"HTTP/1.1 401 ") and time.monotonic() - t0 < 4


def test_real_server_repeated_content_length(real_server):
    """Conflicting repeats are refused; identical repeats are merged into one
    by the HTTP server (h11, as RFC 9110 allows), so the body is framed
    once: the sign-out then fails on its token (403), not on framing."""
    conflicting = _raw(real_server, b"POST /logout HTTP/1.1\r\nHost: controllerd.example\r\nConnection: close\r\n"
                                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                                    b"Content-Length: 3\r\nContent-Length: 4\r\n\r\na=bc", timeout=5)
    assert conflicting.startswith(b"HTTP/1.1 400 ")
    identical = _raw(real_server, b"POST /logout HTTP/1.1\r\nHost: controllerd.example\r\nConnection: close\r\n"
                                  b"Content-Type: application/x-www-form-urlencoded\r\n"
                                  b"Content-Length: 3\r\nContent-Length: 3\r\n\r\na=b", timeout=5)
    assert identical.startswith(b"HTTP/1.1 403 ")


def test_unread_body_closes_the_connection_and_a_read_one_does_not(signed_in, counters):
    app, cookie, token = signed_in
    chunked = Receive([b" " * 9000, b" " * 9000, b"{}"])
    status, hdrs, _ = run(call(app, "POST", "/api/check",
                               action_headers(cookie, token, ("Transfer-Encoding", "chunked")), chunked))
    assert status == 202 and chunked.calls == 0 and hdrs.get("connection") == "close"
    declared = Receive([b"{}"])
    status, hdrs, _ = run(call(app, "POST", "/api/update-all", action_headers(cookie, token, ("Content-Length", "2")),
                               declared))
    assert status == 202 and hdrs.get("connection") == "close"
    read = Receive([b'{"repo": "/nope"}'])
    status, hdrs, _ = run(call(app, "POST", "/api/repo/build", action_headers(cookie, token, ("Content-Length", "17")),
                               read))
    assert status == 404 and "connection" not in hdrs
    empty = Receive()
    status, hdrs, _ = run(call(app, "POST", "/api/check", action_headers(cookie, token), empty))
    assert status == 202 and "connection" not in hdrs  # no body at all: the connection may be reused


# -- Origin ----------------------------------------------------------------------------------------

def test_alias_works_in_report_mode_and_is_logged(report_app, counters):
    alias = {"Origin": "https://alias.example"}
    with client_for(report_app, "alias.example") as c:
        assert login(c, alias).status_code == 303
        token = page_token(c)
        r = c.post("/api/check", headers={**alias, "X-CSRF-Token": token})
        assert r.status_code == 202
    assert counters["jobs"] == 1
    lines = report_app.state.log_lines.events
    assert "controllerd: report mode: would refuse host 'alias.example' (not in CONTROLLERD_ALLOWED_HOSTS)" in lines
    assert ("controllerd: report mode: would refuse origin 'https://alias.example' "
            "(same host, not in CONTROLLERD_ALLOWED_ORIGINS)") in lines
    assert len(lines) == 2  # once per authority, not per request


def test_alias_fails_in_enforce_until_listed(settings, counters):
    alias = {"Origin": "https://alias.example"}
    app = make_app(settings, allowed_hosts=None)
    with client_for(app, "alias.example") as c:
        assert c.get("/login").status_code == 400
    # Listed as a host but not as an origin: the form loads, the POST is refused.
    app = make_app(settings, allowed_hosts=[PUBLIC, "alias.example"])
    with client_for(app, "alias.example") as c:
        assert login(c, alias).status_code == 403
    assert counters["hash"] == 0
    app = make_app(settings, allowed_hosts=[PUBLIC, "alias.example"],
                   allowed_origins=[f"https://{PUBLIC}", "https://alias.example"])
    with client_for(app, "alias.example") as c:
        assert login(c, alias).status_code == 303
        assert c.post("/api/check", headers={**alias, "X-CSRF-Token": page_token(c)}).status_code == 202
    assert app.state.log_lines == []


@pytest.mark.parametrize("mode", ["enforce", "report"])
@pytest.mark.parametrize("origin", [
    "https://evil.example", "https://controllerd.example:8443", "http://controllerd.example:8443", "null",
    "https://controllerd.example/", "ftp://controllerd.example", "file://", "https://user@controllerd.example",
    "not an origin", "chrome-extension://abc",
])
def test_unrelated_opaque_or_malformed_origin_fails_in_both_modes(settings, mode, origin, counters):
    app = make_app(settings, allowed_hosts=None, host_check_mode=mode)
    with client_for(app) as c:
        assert login(c).status_code == 303
        token = page_token(c)
        r = c.post("/api/check", headers={"Origin": origin, "X-CSRF-Token": token})
        assert r.status_code == 403 and r.text == "Cross-origin request refused"
        r = c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": login_token(c)},
                   headers={"Origin": origin})
        assert r.status_code == 403
    assert counters == {"hash": 1, "jobs": 0}  # only the first, same-origin login hashed


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_duplicate_origin_fails_in_both_modes(signed_in, settings, mode):
    app, cookie, token = signed_in
    if mode == "report":
        app = make_app(settings, allowed_hosts=None, host_check_mode="report")
    headers = headers_of(("Host", PUBLIC), ("Cookie", f"controllerd_session={cookie}"), ("X-CSRF-Token", token),
                         ("Origin", f"https://{PUBLIC}"), ("Origin", f"https://{PUBLIC}"))
    receive = Receive()
    assert run(call(app, "POST", "/api/check", headers, receive))[0] == 403
    assert receive.calls == 0


def test_missing_origin_goes_to_the_csrf_check(signed_in, counters):
    app, cookie, token = signed_in
    base = [("Host", PUBLIC), ("Cookie", f"controllerd_session={cookie}")]
    status, _, _ = run(call(app, "POST", "/api/check", headers_of(*base, ("X-CSRF-Token", token))))
    assert status == 202 and counters["jobs"] == 1
    status, _, body = run(call(app, "POST", "/api/check", headers_of(*base, ("X-CSRF-Token", token + "x"))))
    assert status == 403 and "CSRF" in body and counters["jobs"] == 1


def test_other_scheme_same_host_is_an_alias_in_report_mode_only(settings, counters):
    for mode, expected in (("enforce", 403), ("report", 202)):
        app = make_app(settings, allowed_hosts=None, host_check_mode=mode)
        with client_for(app) as c:
            assert login(c).status_code == 303
            r = c.post("/api/check", headers={"Origin": f"http://{PUBLIC}", "X-CSRF-Token": page_token(c)})
            assert r.status_code == expected, mode
    assert app.state.log_lines.events == [
        f"controllerd: report mode: would refuse origin 'http://{PUBLIC}' (same host, not in CONTROLLERD_ALLOWED_ORIGINS)"]


def test_direct_origin_rule_without_a_public_url(settings, counters):
    app = make_app(settings, public_url="", allowed_hosts=["controllerd.localhost:8080"])
    with client_for(app, "controllerd.localhost:8080", scheme="http") as c:
        assert login(c, {"Origin": "http://controllerd.localhost:8080"}).status_code == 303
        token = page_token(c)
        ok = c.post("/api/check", headers={"Origin": "http://controllerd.localhost:8080", "X-CSRF-Token": token})
        assert ok.status_code == 202
        # The scheme is the connection's, never a forwarded header's.
        for origin, extra in (("https://controllerd.localhost:8080", {}),
                              ("https://controllerd.localhost:8080", {"X-Forwarded-Proto": "https"}),
                              ("http://controllerd.localhost", {})):
            r = c.post("/api/check", headers={"Origin": origin, "X-CSRF-Token": token, **extra})
            assert r.status_code == 403, origin


def test_mutating_routes_are_post_only(enforce_app):
    routes = {(tuple(sorted(r.methods)), r.path) for r in enforce_app.routes if isinstance(r, APIRoute)}
    posts = {path for methods, path in routes if methods == ("POST",)}
    gets = {path for methods, path in routes if methods == ("GET",)}
    # Two-factor sign-in added /login/code (the code step) and the Settings
    # page's /api/totp/* actions (tests/test_totp_web.py).
    assert posts == {"/login", "/logout", "/api/check", "/api/update-all", "/api/repo/{action}", "/api/image/pull",
                     "/api/summarize", "/api/settings", "/api/settings/models", "/api/jobs/{job_id}/cancel",
                     "/api/sessions/revoke", "/api/sessions/revoke-all", "/login/code", "/api/totp/setup",
                     "/api/totp/confirm", "/api/totp/disable", "/api/totp/recovery-codes"}
    # /readyz: stage 3b's readiness route (every GET is answered by the
    # boundary, Host-exempt like /healthz; other methods get 405 as there).
    assert gets == {"/healthz", "/readyz", "/favicon.ico", "/login", "/", "/settings", "/partials/{name}",
                    "/api/jobs/{job_id}", "/api/jobs/{job_id}/log", "/api/jobs/{job_id}/stream", "/login/code"}
    assert {path for methods, path in routes} == posts | gets  # no other methods anywhere


# -- request bodies --------------------------------------------------------------------------------

API_WITH_BODY = ["/api/repo/build", "/api/image/pull", "/api/summarize", "/api/settings", "/api/settings/models",
                 "/api/sessions/revoke", "/api/totp/setup", "/api/totp/confirm", "/api/totp/disable",
                 "/api/totp/recovery-codes"]
ALL_API = API_WITH_BODY + ["/api/check", "/api/update-all", "/api/jobs/abc/cancel", "/api/sessions/revoke-all"]


@pytest.mark.parametrize("path", ALL_API)
def test_anonymous_or_bad_csrf_mutation_reads_no_body(signed_in, counters, path):
    app, cookie, token = signed_in
    body = b'{"repo": "/x", "ref": "x", "target": "x"}'
    cases = [
        ([("Host", PUBLIC)], 401),  # anonymous
        ([("Host", PUBLIC), ("Cookie", "controllerd_session=forged")], 401),
        ([("Host", PUBLIC), ("Cookie", f"controllerd_session={cookie}")], 403),  # no token
        ([("Host", PUBLIC), ("Cookie", f"controllerd_session={cookie}"), ("X-CSRF-Token", token[:-1])], 403),
        ([("Host", PUBLIC), ("Cookie", f"controllerd_session={cookie}"), ("X-CSRF-Token", "é" + token)], 403),
    ]
    for headers, expected in cases:
        receive = Receive([body])
        headers = headers_of(*headers, ("Content-Type", "application/json"), ("Content-Length", str(len(body))))
        status, _, _ = run(call(app, "POST", path, headers, receive))
        assert status == expected, headers
        assert receive.calls == 0, f"{path} read the body of a refused request"
    assert counters == {"hash": 0, "jobs": 0}
    assert app.state.body_gate.active == 0


def action_headers(cookie, token, *extra):
    return headers_of(("Host", PUBLIC), ("Cookie", f"controllerd_session={cookie}"), ("X-CSRF-Token", token),
                      ("Content-Type", "application/json"), *extra)


@pytest.mark.parametrize("length", ["16385", "20000", "9" * 40])
def test_oversized_content_length_is_413_unread(signed_in, length, counters):
    app, cookie, token = signed_in
    for path in ALL_API + ["/login", "/logout", "/login/code"]:
        receive = Receive([b"x"])
        status, hdrs, _ = run(call(app, "POST", path, action_headers(cookie, token, ("Content-Length", length)), receive))
        assert status == 413 and receive.calls == 0 and hdrs["connection"] == "close", path
    assert counters == {"hash": 0, "jobs": 0}


@pytest.mark.parametrize("lengths", [["5", "5"], ["5", "6"], ["5x"], ["-1"], [" 5"], ["0x10"], [""], ["٣"]])
def test_duplicate_or_malformed_content_length_is_400_unread(signed_in, lengths):
    app, cookie, token = signed_in
    receive = Receive([b"{}"])
    extra = [("Content-Length", v) for v in lengths]
    headers = [(k, v) for k, v in action_headers(cookie, token)] + [(b"content-length", v.encode("utf-8")) for _, v in extra]
    status, _, body = run(call(app, "POST", "/api/repo/build", headers, receive))
    assert (status, body) == (400, "Bad Content-Length") and receive.calls == 0


def test_chunked_body_beyond_the_limit_is_413(signed_in, counters):
    app, cookie, token = signed_in
    receive = Receive([b"{" + b" " * 8000] + [b" " * 8000] * 3 + [b"}"])  # no Content-Length
    status, _, body = run(call(app, "POST", "/api/repo/build", action_headers(cookie, token), receive))
    assert (status, body) == (413, "Request body too large")
    assert receive.calls == 3  # stopped once more than 16 KiB had arrived
    assert counters["jobs"] == 0 and app.state.body_gate.active == 0


def test_understated_content_length_is_refused(signed_in, counters):
    app, cookie, token = signed_in
    receive = Receive([b'{"repo": "/x"}', b" " * 10])
    status, _, body = run(call(app, "POST", "/api/repo/build", action_headers(cookie, token, ("Content-Length", "14")),
                               receive))
    assert status == 400 and "Content-Length" in body
    assert counters["jobs"] == 0 and app.state.body_gate.active == 0


def test_a_body_at_the_limit_is_accepted(signed_in):
    app, cookie, token = signed_in
    body = b'{"repo": "/nope"}'
    body = body[:-1] + b" " * (16384 - len(body)) + b"}"
    receive = Receive([body[:9000], body[9000:]])
    status, _, text = run(call(app, "POST", "/api/repo/build", action_headers(cookie, token), receive))
    assert status == 404 and "Unknown repo" in text


@pytest.mark.parametrize("body, problem", [(b"", "Malformed JSON body"), (b"{nope", "Malformed JSON body"),
                                           (b"\xff\xfe", "Malformed JSON body"), (b"[1, 2]", "Expected a JSON object"),
                                           (b'"repo"', "Expected a JSON object")])
@pytest.mark.parametrize("path", API_WITH_BODY)
def test_malformed_or_non_object_json_is_400(signed_in, body, problem, path, counters):
    app, cookie, token = signed_in
    status, _, text = run(call(app, "POST", path, action_headers(cookie, token), Receive([body])))
    assert status == 400 and problem in text
    assert counters["jobs"] == 0


@pytest.mark.parametrize("path", API_WITH_BODY)
def test_deeply_nested_json_body_is_400(signed_in, path, counters, monkeypatch):
    """Codex r6 (sibling of the settings case): where the decoder raises
    RecursionError for deep nesting (Python 3.12's recursion limit), that was
    a 500 instead of a 400. 3.14 decodes 16 KiB of nesting, so the decoder's
    error is forced here; the real nesting is sent as well."""
    app, cookie, token = signed_in
    body = b"[" * 8000 + b"]" * 8000
    status, _, _ = run(call(app, "POST", path, action_headers(cookie, token), Receive([body])))
    assert status == 400

    from controllerd import web

    def too_deep(*a, **kw):
        raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

    import types
    # Only web's own reference: the session cookie is decoded with json too.
    monkeypatch.setattr(web, "json", types.SimpleNamespace(loads=too_deep, dumps=web.json.dumps))
    status, _, text = run(call(app, "POST", path, action_headers(cookie, token), Receive([b'{"x": 1}'])))
    assert status == 400 and "Malformed JSON body" in text
    assert counters["jobs"] == 0


def test_slow_body_is_refused(signed_in, counters):
    app, cookie, token = signed_in
    app.state.body_gate.timeout = 0.2
    receive = Receive([b'{"repo": ', b'"/x"}'], delay=0.15)  # 0.3 s in total
    started = time.monotonic()
    status, _, body = run(call(app, "POST", "/api/repo/build", action_headers(cookie, token), receive))
    assert status == 408 and body == "Request body too slow"
    assert time.monotonic() - started < 2
    assert counters["jobs"] == 0 and app.state.body_gate.active == 0


def test_ninth_concurrent_reader_gets_429_at_once(signed_in, counters):
    app, cookie, token = signed_in
    gate = app.state.body_gate

    async def scenario():
        release = asyncio.Event()
        slow = [asyncio.create_task(call(app, "POST", "/api/repo/build", action_headers(cookie, token),
                                         Receive([b'{"repo": "/nope"}'], gate=release))) for _ in range(8)]
        while gate.active < 8:
            await asyncio.sleep(0.01)
        ninth_receive = Receive([b'{"repo": "/nope"}'])
        started = time.monotonic()
        ninth = await call(app, "POST", "/api/repo/build", action_headers(cookie, token), ninth_receive)
        waited = time.monotonic() - started
        release.set()
        results = await asyncio.gather(*slow)
        return ninth, waited, results

    (status, hdrs, body), waited, results = run(scenario())
    assert status == 429 and hdrs["retry-after"] == "5" and waited < 1
    assert all(r[0] == 404 for r in results)  # unknown repo: read in full, nothing started
    assert gate.active == 0 and counters["jobs"] == 0


def test_slot_released_on_disconnect_and_cancellation(signed_in):
    app, cookie, token = signed_in
    gate = app.state.body_gate

    async def disconnect():
        return {"type": "http.disconnect"}

    try:
        run(call(app, "POST", "/api/repo/build", action_headers(cookie, token), disconnect))
    except Exception:  # noqa: BLE001 - a client that went away; only the slot matters here
        pass
    assert gate.active == 0

    async def cancelled():
        never = asyncio.Event()
        task = asyncio.create_task(call(app, "POST", "/api/repo/build", action_headers(cookie, token),
                                        Receive([b"{}"], gate=never)))
        while gate.active < 1:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancelled())
    assert gate.active == 0

    class Boom(Exception):
        pass

    async def broken():
        raise Boom()

    with pytest.raises(Boom):
        run(call(app, "POST", "/api/repo/build", action_headers(cookie, token), broken))
    assert gate.active == 0


# -- login and logout ------------------------------------------------------------------------------

def test_blocked_ip_gets_429_without_reading_the_body(enforce_app, counters):
    console = enforce_app.state.console
    for _ in range(console.ip_limiter.limit):
        console.ip_limiter.reserve("ip:127.0.0.1")
    receive = Receive([b"username=zach&password=x&csrf=y"])
    headers = headers_of(("Host", PUBLIC), ("Content-Type", "application/x-www-form-urlencoded"))
    status, _, body = run(call(enforce_app, "POST", "/login", headers, receive))
    assert status == 429 and "Too many attempts" in body
    assert receive.calls == 0 and counters["hash"] == 0
    assert len(console.user_limiter) == 0


@pytest.mark.parametrize("ctype, body, status", [
    ("application/x-www-form-urlencoded", b"username=zach&password", 400),  # a field without "="
    ("application/x-www-form-urlencoded", b"username=%FF&password=x&csrf=y", 400),  # not UTF-8
    ("application/x-www-form-urlencoded", b"username=\xc3\xa9&csrf=y", 400),  # raw non-ASCII
    ("application/x-www-form-urlencoded", b"username=zach&username=root&password=x&csrf=y", 400),
    ("application/x-www-form-urlencoded", b"&".join(b"f%d=1" % i for i in range(20)), 400),
    ("multipart/form-data; boundary=x", b"--x\r\nContent-Disposition: form-data; name=\"username\"\r\n\r\nzach\r\n--x--", 415),
    ("application/json", b'{"username": "zach"}', 415),
    ("", b"username=zach", 415),
])
def test_malformed_login_form(enforce_app, counters, ctype, body, status):
    headers = headers_of(("Host", PUBLIC), *([("Content-Type", ctype)] if ctype else []))
    assert run(call(enforce_app, "POST", "/login", headers, Receive([body])))[0] == status
    assert counters["hash"] == 0
    assert len(enforce_app.state.console.ip_limiter) == 0


def test_login_order_csrf_then_length_then_limiter_then_hash(enforce_app, counters):
    console = enforce_app.state.console
    with client_for(enforce_app) as c:
        r = c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": "forged"})
        assert r.status_code == 400 and "session expired" in r.text
        assert counters["hash"] == 0 and len(console.ip_limiter) == 0
        r = c.post("/login", data={"username": "z" * 65, "password": PASSWORD, "csrf": login_token(c)})
        assert r.status_code == 401 and len(console.user_limiter) == 0 and len(console.ip_limiter) == 1
        assert login(c).status_code == 303


def test_logout_requires_the_action_token(enforce_app):
    with client_for(enforce_app) as c:
        assert login(c).status_code == 303
        token = page_token(c)
        for data in ({}, {"csrf": ""}, {"csrf": "wrong"}, {"csrf": token + "x"}):
            r = c.post("/logout", data=data, follow_redirects=False)
            assert r.status_code == 403, data
            assert c.get("/", follow_redirects=False).status_code == 200  # still signed in
        r = c.post("/logout", content=f"csrf={token}".encode(), follow_redirects=False,
                   headers={"Content-Type": "text/plain"})
        assert r.status_code == 415 and c.get("/", follow_redirects=False).status_code == 200
        r = c.post("/logout", data={"csrf": token}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        assert c.get("/", follow_redirects=False).status_code == 303


def test_login_token_is_not_an_action_token(enforce_app):
    with client_for(enforce_app) as c:
        login_csrf = login_token(c)
        r = c.post("/logout", data={"csrf": login_csrf}, follow_redirects=False)
        assert r.status_code == 403
        assert c.post("/api/check", headers={"X-CSRF-Token": login_csrf}).status_code == 401


# -- external links --------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://github.com/acme/widget", "http://example.com/x?y=1#z", "https://example.com:8443/a/b",
    "HTTPS://Example.com/", "https://[2001:db8::1]/x",
])
def test_safe_href_accepts(url):
    assert safe_href(url) == url


@pytest.mark.parametrize("url", [
    None, "", 5, "javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)", "/relative/path", "relative", "//evil.example/x", "https://user:pw@example.com/",
    "https://user@example.com/", "https://example.com/a b", " https://example.com/", "https://example.com/\n",
    "https://example.com/\x00", "https://example.com\\@evil.example/", "https:\\\\evil.example", "https:/evil.example",
    "https://", "https:///x", "ftp://example.com/", "https://exa mple.com/", "https://*.example.com/",
    "https://example.com/ ", "https://example.com/ x", "https://bücher.example/",
])
def test_safe_href_rejects(url):
    assert safe_href(url) is None


def test_commit_href():
    sha = "a" * 40
    assert commit_href("https://github.com/acme/widget", sha) == f"https://github.com/acme/widget/commit/{sha}"
    assert commit_href("https://github.com/acme/widget/", sha) == f"https://github.com/acme/widget/commit/{sha}"
    for base, s in (("javascript:alert(1)", sha), ("https://github.com/acme/widget", "../../x"),
                    ("https://github.com/acme/widget", "A" * 40), ("https://github.com/acme/widget?x", sha),
                    ("", sha), ("https://github.com/acme/widget", None)):
        assert commit_href(base, s) is None


def test_unsafe_links_render_inert(enforce_app):
    from test_ai_summary import changelog, image_row, repo_row

    bad = "javascript:alert(document.cookie)"
    cl = changelog(compare_url="data:text/html,x", commits=[{"sha": "b" * 40, "subject": "s", "author": "a",
                                                               "url": "//evil.example/c"}],
                   releases=[{"tag": "v2", "name": "Two", "body": "", "url": "vbscript:x", "published": None,
                              "prerelease": False, "truncated": False}])
    snap = {"checked_at": int(time.time()), "skipped": [],
            "repos": [repo_row(web_url=bad, incoming=[{"sha": "c" * 40, "subject": "feat: x", "author": "me", "time": 1}]),
                      repo_row(name="good", path="/opt/good", web_url="https://github.com/acme/good",
                               incoming=[{"sha": "d" * 40, "subject": "feat: y", "author": "me", "time": 1},
                                         {"sha": "<script>", "subject": "feat: z", "author": "me", "time": 1}])],
            "images": [image_row(web_url="https://user:pw@hub.example/x", source_url=bad, changelog=cl)]}
    Store(enforce_app.state.console.settings.data_dir).save_snapshot(snap)
    with client_for(enforce_app) as c:
        assert login(c).status_code == 303
        page = c.get("/").text
    hrefs = re.findall(r'href="([^"]*)"', page)
    for h in hrefs:
        assert h.startswith(("/", "https://github.com/")), h
    for needle in ("javascript:", "data:text", "vbscript:", "//evil.example", "user:pw@"):
        assert needle not in " ".join(hrefs)
    assert f'href="https://github.com/acme/good/commit/{"d" * 40}"' in page
    assert "private-app" in page and "Two" in page  # shown, just not linked
    assert "/commit/&lt;script&gt;" not in page and "/commit/<script>" not in page


def test_app_js_sets_no_href_or_src_from_data():
    from pathlib import Path

    from controllerd import web

    js = (Path(web.__file__).parent / "static" / "app.js").read_text()
    assert not re.search(r"\.(href|src)\s*=(?!=)", js.replace("location.href = \"/login\"", ""))
    assert "setAttribute(\"href\"" not in js and "setAttribute('href'" not in js
    assert "setAttribute(\"src\"" not in js and "setAttribute('src'" not in js


# -- login page text -------------------------------------------------------------------------------

def test_login_page_is_generic(settings, tmp_path):
    # A fresh install: an empty data directory. Stage 3b: it must exist
    # (`install -d -m 700`); the console no longer creates a missing one.
    (tmp_path / "fresh").mkdir(mode=0o700)
    app = create_app(dataclasses.replace(settings, data_dir=tmp_path / "fresh"), start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as c:
        page = c.get("/login").text
    for owner in ("zachs_stack", "LAN only", "docker exec -it controllerd"):
        assert owner not in page
    assert "Pull and rebuild Docker Compose services" in page
    assert "No users yet." in page and "controllerd set-password" in page
    assert "docker compose exec &lt;service&gt; controllerd set-password" in page


# -- report log bounds -----------------------------------------------------------------------------

def test_report_log_bounds():
    now = [1000.0]
    lines = Lines()
    log = lines.report = ReportLog(write=lines, clock=lambda: now[0], per_key=600, window=600, max_lines=3, max_keys=4)
    for _ in range(5):
        log.event("host", "a.example", "(x)")
    assert lines == ["controllerd: report mode: would refuse host 'a.example' (x)"]  # once per key
    for name in ("b", "c", "d", "e"):
        log.event("host", f"{name}.example", "(x)")
    assert len(lines) == 3  # the global cap
    log.event("host", "weird\x00\x1b[31m\\' " + "x" * 200, "(x)")
    now[0] += 601
    log.event("host", "f.example", "(x)")
    assert lines[3] == "controllerd: report mode: 7 more would-refuse event(s) not logged in the last 10 min"
    assert lines[4] == "controllerd: report mode: would refuse host 'f.example' (x)"
    log.event("host", "weird\x00\x1b[31m\\' " + "x" * 200, "(x)")
    escaped = "weird\\x00\\x1b[31m\\\\\\'\\u2028"  # control characters, a backslash, a quote, U+2028
    assert lines[5] == f"controllerd: report mode: would refuse host '{escaped}{'x' * (80 - len(escaped))}...' (x)"
    assert all(len(line) < 200 and line.isascii() and line.isprintable() for line in lines)
    # A full table of tracked authorities counts new ones as suppressed.
    for name in "ghijkl":
        log.event("origin", name, "(x)")
    log.flush()
    assert lines[-1].endswith("not logged") and "would-refuse" in lines[-1]


def test_report_log_never_raises():
    def broken(line):
        raise BrokenPipeError()

    log = ReportLog(write=broken)
    log.event("host", "a.example", "(x)")
    log.flush()


def test_report_log_is_thread_safe(monkeypatch):
    # Room for every line: with the default queue a descheduled writer would
    # (correctly) count some as suppressed (Codex r4).
    monkeypatch.setattr(boundary, "QUEUE_LINES", 10_000)
    lines = Lines()
    log = lines.report = ReportLog(write=lines, max_lines=1000, max_keys=1000)
    threads = [threading.Thread(target=lambda i=i: [log.event("host", f"h{i}-{j}", "(x)") for j in range(50)])
               for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(lines) == 400 and len(set(lines)) == 400


def test_report_log_never_blocks_the_caller_on_a_stuck_write():
    """Codex r1: a stalled stderr (full pipe, stuck logging driver) blocked
    the event loop, so one unlisted Host froze every request. Lines now go
    through a bounded queue to a writer thread; overflow is counted."""
    release = threading.Event()
    written = []

    def stuck(line):
        release.wait(10)
        written.append(line)

    log = ReportLog(write=stuck, max_lines=10_000, max_keys=10_000)
    t0 = time.monotonic()
    for i in range(boundary.QUEUE_LINES + 50):
        log.event("host", f"h{i}.example", "(x)")
    assert time.monotonic() - t0 < 2.0, "event() waited for the stuck write"
    assert not log.drain(0.2)  # still stuck
    release.set()
    assert log.drain(5)
    log.flush()
    # One line was taken by the writer before the queue filled; the overflow
    # is reported as a total instead of being queued.
    assert len(written) <= boundary.QUEUE_LINES + 2
    assert written[-1].endswith("not logged") and " more would-refuse" in written[-1]
    total = int(written[-1].split("report mode: ")[1].split(" ")[0])
    assert total + sum("would refuse host" in w for w in written) == boundary.QUEUE_LINES + 50


def test_report_mode_request_does_not_wait_for_a_stuck_stderr(settings):
    """The same through the app: a report-mode request completes while the
    write of its log line is stuck."""
    release = threading.Event()

    def stuck(line):
        release.wait(10)

    s = dataclasses.replace(settings, allowed_hosts=None, host_check_mode="report")
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    report = ReportLog(write=stuck)
    app = create_app(s, start_scheduler=False, report_log=report)
    try:
        t0 = time.monotonic()
        for name in ("one.example", "two.example", "three.example"):
            status, _, _ = run(call(app, "GET", "/login", headers_of(("Host", name))))
            assert status == 200
        assert time.monotonic() - t0 < 3.0
    finally:
        release.set()
        assert report.drain(5)


@pytest.mark.parametrize("path, body", [("/api/repo/build", b'{"repo": "/srv/x"}'),
                                        ("/api/image/pull", b'{"ref": "example/img:1"}')])
def test_password_change_while_the_body_arrives_revokes_the_action(signed_in, settings, counters, path, body):
    """Codex r1: sign-in was checked before the body was read and not again,
    so a session revoked (password changed) while its body arrived still
    started the job. start() now re-checks the session after the body."""
    app, cookie, token = signed_in
    console = app.state.console
    console.store.snapshot = lambda: {"repos": [{"path": "/srv/x", "name": "x", "default_branch": "main"}],
                                      "images": [{"ref": "example/img:1", "path": "/srv/x"}]}

    class Revoking(Receive):
        async def __call__(self):
            if self.calls == 0:
                Users(Store(settings.data_dir)).set_password("zach", "another long enough password")
            return await super().__call__()

    receive = Revoking([body])
    status, _, text = run(call(app, "POST", path, action_headers(cookie, token), receive))
    assert receive.calls >= 1
    assert status == 401 and "Sign in again" in text
    assert counters["jobs"] == 0


def test_password_change_while_the_body_arrives_revokes_a_settings_save(signed_in, settings):
    """The Settings page's save re-checks the session after its body, as
    start() does: nothing is saved for a session revoked meanwhile."""
    from controllerd.config import SETTINGS_FILE
    app, cookie, token = signed_in

    class Revoking(Receive):
        async def __call__(self):
            if self.calls == 0:
                Users(Store(settings.data_dir)).set_password("zach", "another long enough password")
            return await super().__call__()

    receive = Revoking([b'{"ai_model": "m"}'])
    status, _, text = run(call(app, "POST", "/api/settings", action_headers(cookie, token), receive))
    assert receive.calls >= 1
    assert status == 401 and "Sign in again" in text
    assert not (settings.data_dir / SETTINGS_FILE).exists()


@pytest.mark.parametrize("path, body", [("/api/repo/build", b'{"repo": "/srv/x"}'),
                                        ("/api/image/pull", b'{"ref": "example/img:1"}')])
def test_action_with_an_intact_session_still_starts(signed_in, counters, path, body):
    app, cookie, token = signed_in
    app.state.console.store.snapshot = lambda: {"repos": [{"path": "/srv/x", "name": "x", "default_branch": "main"}],
                                                "images": [{"ref": "example/img:1", "path": "/srv/x"}]}
    status, _, _ = run(call(app, "POST", path, action_headers(cookie, token), Receive([body])))
    assert status == 202 and counters["jobs"] == 1


@pytest.mark.parametrize("path, body", [("/api/check", None), ("/api/update-all", None),
                                        ("/api/repo/build", b'{"repo": "/srv/x"}'),
                                        ("/api/image/pull", b'{"ref": "example/img:1"}')])
def test_jobs_are_recorded_for_the_signed_in_user(signed_in, monkeypatch, path, body):
    """Codex r2: start() submitted its optional `user` argument, so check and
    update-all (which pass none) recorded jobs by None."""
    from controllerd.jobs import JobManager
    users = []

    class Started:
        def to_dict(self):
            return {"id": "recorded"}

    def submit(self, kind, title, user, fn, repo=""):
        users.append(user)
        return Started()

    monkeypatch.setattr(JobManager, "submit", submit)
    app, cookie, token = signed_in
    app.state.console.store.snapshot = lambda: {"repos": [{"path": "/srv/x", "name": "x", "default_branch": "main"}],
                                                "images": [{"ref": "example/img:1", "path": "/srv/x"}]}
    receive = Receive([body]) if body is not None else Receive()
    status, _, _ = run(call(app, "POST", path, action_headers(cookie, token), receive))
    assert status == 202 and users == ["zach"]


def _accounted(lines):
    """Events a report log's output accounts for: one per event line plus
    the totals its summary lines report."""
    total = 0
    for line in lines:
        if "would refuse " in line:
            total += 1
        elif " more would-refuse" in line:
            total += int(line.split("report mode: ")[1].split(" ")[0])
    return total


def test_report_log_keeps_suppressed_totals_when_a_summary_does_not_fit(monkeypatch):
    """Codex r2: a summary line that didn't fit the queue (the writer stuck)
    was counted back as one event, losing the rest of its total."""
    monkeypatch.setattr(boundary, "QUEUE_LINES", 3)
    release = threading.Event()
    written = []

    def stuck(line):
        release.wait(10)
        written.append(line)

    now = [1000.0]
    log = ReportLog(write=stuck, clock=lambda: now[0], per_key=600, window=600, max_lines=2, max_keys=1000)
    events = 0
    for window in range(5):  # each window: 2 logged, the rest suppressed, then a rollover summary
        for i in range(40):
            log.event("host", f"w{window}-h{i}.example", "(x)")
            events += 1
        now[0] += 601
    release.set()
    assert log.drain(5)
    log.flush()
    assert _accounted(written) == events


def test_report_log_does_not_keep_the_process_alive_on_a_stuck_stderr(tmp_path):
    """Codex r2: the writer thread blocked in sys.stderr.write holds the
    stream's buffer lock, and the interpreter's own flush of sys.stderr at
    exit then waits forever. The process must exit although nobody ever reads
    its stderr pipe."""
    import subprocess
    import sys as _sys
    src = Path(boundary.__file__).resolve().parents[1]
    script = tmp_path / "stuck_stderr.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(src)!r})\n"
        "from controllerd import boundary\n"
        "boundary.QUEUE_LINES = 10**5\n"  # queue them all, so the pipe really fills
        "log = boundary.ReportLog(max_lines=10**6, max_keys=10**6)\n"
        "for i in range(3000):\n"  # ~250 KB: far more than a pipe buffer
        "    log.event('host', 'h%d.example' % i + 'x' * 40, '(not in CONTROLLERD_ALLOWED_HOSTS)')\n"
        "log.flush()\n"
        "print('exiting', flush=True)\n")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    proc = subprocess.Popen([_sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        # Never read stderr: the pipe fills and the writer thread blocks.
        assert proc.wait(timeout=20) == 0, "the process did not exit with its stderr pipe full"
        assert proc.stdout.read().strip() == b"exiting"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        proc.stdout.close()
        proc.stderr.close()


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_listed_origin_may_act_on_any_allowed_host(settings, counters, mode):
    """As docs/security.md states (Codex r5 found the old wording promised more):
    the allowed origins are trusted whichever allowed Host a request names;
    an unlisted origin for another host is refused in both modes."""
    app = make_app(settings, allowed_hosts=[PUBLIC, "alias.example"], allowed_origins=None, host_check_mode=mode)
    with client_for(app, "alias.example") as c:
        assert login(c).status_code == 303
        token = page_token(c)
        cookie = session_cookie(c)
    for origin, expected in ((f"https://{PUBLIC}", 202), ("https://third.example", 403)):
        status, _, _ = run(call(app, "POST", "/api/check",
                                headers_of(("Host", "alias.example"), ("Cookie", f"controllerd_session={cookie}"),
                                           ("X-CSRF-Token", token), ("Origin", origin))))
        assert status == expected, origin


def test_body_limits_are_the_documented_ones():
    assert (boundary.BODY_LIMIT, boundary.BODY_TIMEOUT, boundary.BODY_READERS) == (16384, 5.0, 8)
