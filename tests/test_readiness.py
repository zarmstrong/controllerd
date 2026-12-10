"""Stage 3b: serve's cold outage and readiness (readiness.py, web.create_app).

Until the data directory is verified the console answers /healthz 200,
/readyz 503 and everything else 503 with Retry-After, writes nothing there
and builds no Store, key, users, jobs or scheduler; a background retry then
builds it and publishes ready, which a later Docker outage never takes back.
"""

import dataclasses
import os
import re
import stat
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from controllerd import procs, readiness, storage, web
from controllerd.auth import Users
from controllerd.store import Store
from controllerd.web import create_app

PASSWORD = "a long enough password"
UNVERIFIED = ("could not verify the data directory's mount: docker inspect failed (exit 1); "
              "try again when Docker answers")


def listing(root):
    out = {}
    for path in [root, *sorted(root.rglob("*"))]:
        st = os.lstat(path)
        out[str(path.relative_to(root))] = (stat.S_IMODE(st.st_mode), st.st_ino, st.st_size, st.st_mtime_ns)
    return out


def raw(port, data: bytes, timeout=10.0) -> bytes:
    """One request on a real socket, read to EOF (bounded as a whole)."""
    import socket

    end = time.monotonic() + timeout
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            sock.settimeout(max(0.01, end - time.monotonic()))
            chunk = sock.recv(65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)


def wait_for(pred, timeout=10.0):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


class Flaky:
    """A storage check that refuses (Docker not answering) until .ok is set,
    then runs the real one."""

    def __init__(self, settings, ok=False):
        self.settings, self.ok, self.calls = settings, ok, 0

    def __call__(self, cancel):
        self.calls += 1
        if not self.ok:
            raise storage.Unverified(UNVERIFIED)
        return storage.preflight(self.settings, cancel=cancel)


@pytest.fixture
def fast_retry(monkeypatch):
    monkeypatch.setattr(readiness, "RETRY_FIRST", 0.05)
    monkeypatch.setattr(readiness, "RETRY_MAX", 0.1)


@pytest.fixture
def scheduled(monkeypatch):
    runs = []
    monkeypatch.setattr(web.Console, "scheduler", lambda self: runs.append(threading.current_thread().name))
    return runs


def login(client):
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    return client.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": token},
                       follow_redirects=False)


def assert_not_ready(response):
    body = "" if response.request.method == "HEAD" else readiness.NOT_READY_TEXT
    assert response.status_code == 503 and response.text == body
    assert response.headers["retry-after"] == "5" and "set-cookie" not in response.headers
    assert response.headers["x-frame-options"] == "DENY"  # still inside the security headers


def test_cold_outage_then_recovery(settings, fast_retry, scheduled):
    s = dataclasses.replace(settings, check_interval=3600)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    before = listing(s.data_dir)
    check, lines = Flaky(s), []
    app = create_app(s, storage_check=check, startup_log=lines.append)
    console = app.state.console
    assert (console.store, console.users, console.jobs) == (None, None, None)
    assert not any(m.cls is SessionMiddleware for m in app.user_middleware)
    with TestClient(app, base_url="https://controllerd.example") as c:
        assert (c.get("/healthz").status_code, c.get("/healthz").text) == (200, "ok")
        r = c.get("/readyz")
        assert (r.status_code, r.text, r.headers["retry-after"]) == (503, "not ready", "5")
        c.cookies.set("controllerd_session", "garbage")
        for path in ("/login", "/", "/settings", "/partials/repos", "/api/jobs/x", "/static/app.css", "/readyz/"):
            assert_not_ready(c.get(path))
        c.cookies.clear()
        assert_not_ready(c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": "x"}))
        assert_not_ready(c.head("/readyz"))
        wait_for(lambda: check.calls >= 4)
        assert listing(s.data_dir) == before and not (s.data_dir / "session.key").exists()
        assert scheduled == [] and console.store is None
        check.ok = True
        wait_for(lambda: c.get("/readyz").status_code == 200)
        assert c.get("/readyz").text == "ready"
        assert c.head("/readyz").status_code == c.head("/healthz").status_code == 405  # GET only, as /healthz
        assert login(c).status_code == 303 and c.get("/").status_code == 200
        wait_for(lambda: scheduled)
        time.sleep(0.2)
        assert len(scheduled) == 1  # started once, by the retry thread
    assert (s.data_dir / "session.key").exists() and not (s.data_dir / "run.lock").exists()
    reasons = [line for line in lines if "not ready" in line]
    assert len(reasons) == 1 and UNVERIFIED in reasons[0]  # the same reason: logged once
    assert lines[-1] == "controllerd: the data directory is verified; the console is ready"


def test_ready_at_startup_is_as_before(settings, scheduled):
    s = dataclasses.replace(settings, check_interval=3600)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    check, lines = Flaky(s, ok=True), []
    app = create_app(s, storage_check=check, startup_log=lines.append)
    assert app.state.console.store is not None and app.state.startup.ready
    assert any(m.cls is SessionMiddleware for m in app.user_middleware)
    assert not any(m.cls is readiness.StorageGate for m in app.user_middleware)
    with TestClient(app, base_url="https://controllerd.example") as c:
        assert c.get("/readyz").text == "ready" and login(c).status_code == 303
        wait_for(lambda: scheduled)
        # Warm: a later Docker outage doesn't take readiness back (nothing re-checks).
        check.ok = False
        time.sleep(0.3)
        assert c.get("/readyz").status_code == 200 and c.get("/").status_code == 200
    assert check.calls == 1 and len(scheduled) == 1 and lines == []


def test_a_fresh_start_writes_only_what_the_console_needs(settings):
    app = create_app(settings, start_scheduler=False)
    assert app.state.startup.ready
    # No run lock, markers or state: the key (and its lock), jobs.json, logs/.
    assert sorted(os.listdir(settings.data_dir)) == ["jobs.json", "logs", "session.key", "session.key.lock"]


def test_damaged_session_key_keeps_it_not_ready_until_repaired(settings, fast_retry):
    (settings.data_dir / "session.key").write_text("short\n")
    os.chmod(settings.data_dir / "session.key", 0o600)
    lines = []
    app = create_app(settings, start_scheduler=False, startup_log=lines.append)
    assert not app.state.startup.ready and app.state.console.store is None
    assert "delete it to generate a new one; this signs everyone out" in lines[0]
    with TestClient(app, base_url="https://controllerd.example") as c:
        time.sleep(0.3)
        assert c.get("/readyz").status_code == 503
        assert (settings.data_dir / "session.key").read_text() == "short\n"  # never replaced
        assert len([line for line in lines if "not ready" in line]) == 1
        (settings.data_dir / "session.key").unlink()
        wait_for(lambda: c.get("/readyz").status_code == 200)
    assert len((settings.data_dir / "session.key").read_text().strip()) == 64


def test_storage_refusal_reason_is_logged_rate_limited():
    now = [0.0]
    reasons = iter(["a", "a", "a", "b", "b", "b", "b"])
    lines = []

    def check(cancel):
        raise storage.StorageError(next(reasons))

    startup = readiness.Startup(check, lambda p: "k" * 64, threading.Event(), log=lines.append, clock=lambda: now[0])
    for t in (0, 1, 2, 3, 4, readiness.LOG_EVERY + 3.5, readiness.LOG_EVERY + 4):
        now[0] = t
        assert startup.attempt() is False
    assert [line.rsplit(": ", 1)[1] for line in lines] == ["a", "b", "b"]
    assert startup.failures == 7 and not startup.ready


def test_unexpected_check_errors_are_retried_not_fatal():
    lines = []

    def check(cancel):
        raise RuntimeError("/secret/path contents")

    startup = readiness.Startup(check, lambda p: "k" * 64, threading.Event(), log=lines.append)
    assert startup.attempt() is False
    assert lines == ["controllerd: not ready (every request but /healthz gets 503): "
                     "the data directory's check failed (RuntimeError)"]


def test_shutdown_during_a_cold_outage_is_prompt(settings, fast_retry):
    import uvicorn

    started, calls = threading.Event(), []

    def check(cancel):
        calls.append(1)
        if len(calls) == 1:
            raise storage.Unverified(UNVERIFIED)  # create_app's first attempt
        started.set()
        while not cancel.cancelled:  # a docker inspect that hangs until cancelled
            time.sleep(0.01)
        raise procs.Cancelled()

    app = create_app(settings, storage_check=check, startup_log=lambda line: None)
    app.state.console.install_shutdown_watcher()
    from controllerd.cli import console_server

    config = uvicorn.Config(app, host="127.0.0.1", port=0, proxy_headers=False, access_log=False,
                            log_level="warning", timeout_graceful_shutdown=5)
    server = console_server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]
    assert started.wait(10)
    ok = raw(port, b"GET /healthz HTTP/1.0\r\n\r\n")
    assert ok.startswith(b"HTTP/1.1 200 ") and ok.endswith(b"\r\n\r\nok")
    nr = raw(port, b"GET /readyz HTTP/1.0\r\n\r\n")
    assert nr.startswith(b"HTTP/1.1 503 ") and b"retry-after: 5" in nr.lower() and nr.endswith(b"not ready")
    page = raw(port, b"GET /login HTTP/1.1\r\nHost: controllerd.example\r\nConnection: close\r\n\r\n")
    assert page.startswith(b"HTTP/1.1 503 ") and b"retry-after: 5" in page.lower()
    began = time.monotonic()
    server.handle_exit(15, None)  # SIGTERM as uvicorn gets it
    thread.join(10)
    assert not thread.is_alive() and time.monotonic() - began < 5
    startup = app.state.startup
    assert startup._thread is not None and not startup._thread.is_alive()
    assert app.state.console.store is None and not startup.ready
    assert sorted(os.listdir(settings.data_dir)) == []  # nothing written, ever


def test_stop_without_a_lifespan_stops_nothing_never_built(settings):
    app = create_app(settings, storage_check=Flaky(settings), startup_log=lambda line: None)
    console = app.state.console
    console.begin_shutdown()
    console.stop()  # no jobs, no retry thread: returns at once
    assert console.jobs is None


def test_shutdown_budget_fits_the_stop_grace_period():
    """Even summed as if a cold outage's retry (its docker inspect cancelled,
    SIGTERM then SIGKILL after procs.GRACE) and a running job both had to be
    waited for, shutdown fits compose.yaml's stop_grace_period."""
    from pathlib import Path

    from controllerd import cli, jobs

    grace = re.search(r"stop_grace_period:\s*(\d+)s", (Path(__file__).parents[1] / "compose.yaml").read_text())
    assert readiness.JOIN_WAIT >= procs.GRACE
    assert grace and readiness.JOIN_WAIT + jobs.SHUTDOWN_WAIT + cli.GRACEFUL_SHUTDOWN <= int(grace.group(1))
