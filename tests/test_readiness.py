"""Stage 3b: serve's cold outage and readiness (readiness.py, cli.cmd_serve,
web.create_app / create_cold_app).

stage 3b: recovery re-execs (owner decision). A console whose first storage
check passes is built before it listens and is ready from its first
request; a later Docker outage changes nothing. Otherwise serve runs in
cold mode: /healthz 200, /readyz 503, everything else 503 with Retry-After,
nothing built or written, the check retried on its one thread; once it
passes the server stops and serve re-execs itself (os.execv of the same
command line), unless a stop was requested.

Most tests here run cli.cmd_serve itself on this (the main) thread, with a
real loopback uvicorn and os.execv patched to record its arguments and
raise SystemExit; a driver thread probes it over HTTP.
"""

import argparse
import dataclasses
import os
import re
import signal
import stat
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from controllerd import cli, identity, jobs as jobs_mod, procs, readiness, storage, web
from controllerd.auth import Users
from controllerd.store import Store
from controllerd.web import create_app

PASSWORD = "a long enough password"
UNVERIFIED = ("could not verify the data directory's mount: docker inspect failed (exit 1); "
              "try again when Docker answers")
HOST = "controllerd.example"
REAL_CHECK = getattr(readiness, "check_storage", None)


def listing(root):
    out = {}
    for path in [root, *sorted(Path(root).rglob("*"))]:
        st = os.lstat(path)
        out[str(Path(path).relative_to(root))] = (stat.S_IMODE(st.st_mode), st.st_ino, st.st_size, st.st_mtime_ns)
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


def get(port, path, extra=b"", method=b"GET") -> bytes:
    return raw(port, method + b" " + path.encode() + b" HTTP/1.1\r\nHost: " + HOST.encode()
               + b"\r\nConnection: close\r\n" + extra + b"\r\n")


def status(answer: bytes) -> int:
    return int(answer.split(b" ", 2)[1])


def wait_for(pred, timeout=10.0, what="condition"):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.02)


def inheritable_fds():
    out = set()
    for name in os.listdir("/proc/self/fd"):
        try:
            if os.get_inheritable(int(name)):
                out.add(int(name))
        except OSError:
            pass  # the listing's own descriptor, closed by now
    return out


def threads_taking_stops(exclude):
    """Live threads (but this one and exclude) the kernel may hand a
    SIGTERM or SIGINT to (not blocked: /proc/self/task/<tid>/status SigBlk)."""
    out = []
    for thread in threading.enumerate():
        if thread is threading.current_thread() or thread in exclude or thread.native_id is None:
            continue
        try:
            with open(f"/proc/self/task/{thread.native_id}/status") as fh:
                text = fh.read()
        except OSError:
            continue  # gone
        mask = int(re.search(r"^SigBlk:\s*([0-9a-f]+)", text, re.M).group(1), 16)
        if not all(mask >> (sig - 1) & 1 for sig in (signal.SIGTERM, signal.SIGINT)):
            out.append(thread.name)
    return out


@pytest.fixture
def lines(monkeypatch):
    """The check's log lines: readiness.LineLog with its writer thread, writing here."""
    log = []
    real = readiness.LineLog

    class Log(real):
        def __init__(self, write=None, size=64):
            super().__init__(write=log.append, size=size)

    monkeypatch.setattr(readiness, "LineLog", Log)
    return log


@pytest.fixture
def fast_retry(monkeypatch):
    monkeypatch.setattr(readiness, "RETRY_FIRST", 0.05)
    monkeypatch.setattr(readiness, "RETRY_MAX", 0.1)


@pytest.fixture
def scheduled(monkeypatch):
    runs = []
    monkeypatch.setattr(web.Console, "scheduler", lambda self: runs.append(threading.current_thread().name))
    return runs


class Flaky:
    """readiness.check_storage refusing (Docker not answering) until .ok,
    then the real one."""

    def __init__(self, ok=False):
        self.ok, self.calls = ok, 0

    def __call__(self, settings, cancel):
        self.calls += 1
        if not self.ok:
            raise storage.Unverified(UNVERIFIED)
        return REAL_CHECK(settings, cancel)


class Serve:
    """cli.cmd_serve on this thread (port 0 on loopback), driven by drive(self)
    on another; os.execv recorded (path, argv, descriptors that would have
    been inherited beyond those open before serve) and raising SystemExit."""

    def __init__(self, monkeypatch):
        self.servers, self.execs, self.earlies = [], [], []
        self.monkeypatch = monkeypatch
        real_server, real_early = cli.console_server, cli._EarlyStop
        test = self

        def console_server(config, early=None):
            server = real_server(config, early)
            test.servers.append(server)
            return server

        class EarlyStop(real_early):
            def __init__(self):
                super().__init__()
                test.earlies.append(self)

        def execv(path, argv):
            test.execs.append((path, list(argv), sorted(inheritable_fds() - test.inherited),
                               threads_taking_stops(test.threads)))
            raise SystemExit("exec")

        monkeypatch.setattr(cli, "console_server", console_server)
        monkeypatch.setattr(cli, "_EarlyStop", EarlyStop)
        monkeypatch.setattr(os, "execv", execv)
        self.inherited, self.threads = set(), set()

    @property
    def server(self):
        return self.servers[0]

    def port(self, timeout=20.0) -> int:
        wait_for(lambda: self.servers and self.server.started, timeout, "the server to listen")
        return self.server.servers[0].sockets[0].getsockname()[1]

    def run(self, settings, drive, timeout=60.0):
        box = {}

        def driver():
            try:
                box["value"] = drive(self)
            except BaseException as exc:  # noqa: BLE001 - re-raised on the test's thread
                box["error"] = exc
            finally:
                # Never leave serve running: stop it once it exists (bounded).
                end = time.monotonic() + timeout
                while not self.servers and time.monotonic() < end and not box.get("done"):
                    time.sleep(0.02)
                for server in self.servers:
                    if not getattr(server, "restart_requested", False):
                        server.should_exit = True

        self.inherited = inheritable_fds()
        thread = threading.Thread(target=driver, name="test-driver", daemon=True)
        self.threads = set(threading.enumerate()) | {thread}  # the suite's, and the driver
        thread.start()
        try:
            self.rc = cli.cmd_serve(settings, None, argparse.Namespace(host="127.0.0.1", port=0))
        except SystemExit as exc:
            self.rc = exc
        finally:
            box["done"] = True
        thread.join(timeout)
        assert not thread.is_alive(), "the driver didn't finish"
        if "error" in box:
            raise box["error"]
        return box.get("value")


def assert_cold(port):
    ok = raw(port, b"GET /healthz HTTP/1.0\r\n\r\n")
    assert status(ok) == 200 and ok.endswith(b"\r\n\r\nok")
    nr = raw(port, b"GET /readyz HTTP/1.0\r\n\r\n")
    assert status(nr) == 503 and b"retry-after: 5" in nr.lower() and nr.endswith(b"not ready")
    for path in ("/", "/login", "/settings", "/partials/repos", "/api/jobs/x", "/static/app.css", "/readyz/"):
        page = get(port, path, b"Cookie: controllerd_session=garbage\r\n")
        assert status(page) == 503, (path, page[:200])
        head, _, body = page.partition(b"\r\n\r\n")
        assert b"retry-after: 5" in head.lower() and b"set-cookie" not in head.lower()
        assert b"x-frame-options: DENY" in head  # still inside the security headers
        assert body == readiness.NOT_READY_TEXT.encode()
    post = get(port, "/login", b"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: 0\r\n", b"POST")
    assert status(post) == 503
    assert status(get(port, "/readyz", method=b"HEAD")) == 503


# -- (a) cold mode builds nothing ---------------------------------------------------------------------

def test_cold_mode_builds_nothing(settings, monkeypatch, fast_retry, lines, scheduled):
    """stage 3b: recovery re-execs (owner decision). Through cmd_serve and
    real HTTP: no Store, Users, JobManager, Console, scheduler, session key,
    prepare() or any change in the data directory, however many checks."""
    s = dataclasses.replace(settings, check_interval=3600)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    before = listing(s.data_dir)
    built = []
    for cls in (Store, Users, jobs_mod.JobManager, web.Console):
        real = cls.__init__

        def init(self, *a, _real=real, _cls=cls, **kw):
            built.append(_cls.__name__)
            return _real(self, *a, **kw)

        monkeypatch.setattr(cls, "__init__", init)
    for name in ("prepare", "create_session_key"):
        monkeypatch.setattr(storage, name, lambda *a, _n=name, **kw: built.append(_n))
    monkeypatch.setattr(readiness, "open_storage", lambda *a, **kw: built.append("open_storage"))
    check = Flaky()
    monkeypatch.setattr(readiness, "check_storage", check, raising=False)
    serve = Serve(monkeypatch)

    def drive(serve):
        port = serve.port()
        assert_cold(port)
        wait_for(lambda: check.calls >= 5, what="retries")
        assert_cold(port)

    serve.run(s, drive)
    assert serve.rc == 0 and serve.execs == []
    assert built == [] and scheduled == []
    assert listing(s.data_dir) == before and not (s.data_dir / "session.key").exists()
    reasons = [line for line in lines if "not ready" in line]
    assert len(reasons) == 1 and UNVERIFIED in reasons[0]  # the same reason: logged once
    assert readiness.RESTART_LINE not in lines


# -- (b) recovery: the server stops and serve execs itself ----------------------------------------------

def test_recovery_stops_the_server_and_execs_the_same_command(settings, monkeypatch, fast_retry, lines):
    """stage 3b: recovery re-execs (owner decision)."""
    before = listing(settings.data_dir)
    check = Flaky()
    monkeypatch.setattr(readiness, "check_storage", check, raising=False)
    serve = Serve(monkeypatch)

    def drive(serve):
        port = serve.port()
        assert_cold(port)
        wait_for(lambda: check.calls >= 2, what="a retry")
        check.ok = True
        wait_for(lambda: serve.server.restart_requested, what="the restart request")
        return port

    port = serve.run(settings, drive)
    assert isinstance(serve.rc, SystemExit) and serve.rc.code == "exec"
    assert len(serve.execs) == 1
    path, argv, leaked, taking = serve.execs[0]
    assert (path, argv) == (sys.executable, list(sys.orig_argv))
    assert leaked == []  # nothing controllerd opened survives the exec
    # A stop at the exec stays pending (for this thread, then across the
    # exec): no thread serve started can take it.
    assert taking == []
    assert serve.server.stop_signal is None
    import socket

    with socket.socket() as sock:
        assert sock.connect_ex(("127.0.0.1", port)) != 0, "still listening at the exec"
    assert lines.count(readiness.RESTART_LINE) == 1
    assert listing(settings.data_dir) == before  # the cold process wrote nothing, even when the check passed


def test_a_failed_exec_is_logged_and_exits_non_zero(settings, monkeypatch, fast_retry, lines):
    """stage 3b: recovery re-execs (owner decision): never a half state."""
    check = Flaky()
    monkeypatch.setattr(readiness, "check_storage", check, raising=False)
    serve = Serve(monkeypatch)

    def execv(path, argv):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "execv", execv)
    exits = []
    # Round 14: a failed exec leaves with os._exit (no interpreter shutdown
    # waiting on a stuck stream's lock); recorded here instead.
    monkeypatch.setattr(cli, "_hard_exit", exits.append)

    def drive(serve):
        serve.port()
        check.ok = True
        wait_for(lambda: serve.server.restart_requested, what="the restart request")

    serve.run(settings, drive)
    assert serve.rc == cli.RESTART_FAILED != 0
    assert exits == [cli.RESTART_FAILED]
    assert any("the restart failed (EACCES)" in line for line in lines), lines


# -- (d) a first check that stalls past its bound ---------------------------------------------------------

def test_a_stalled_first_check_serves_cold_then_restarts(settings, monkeypatch, lines):
    """stage 3b: recovery re-execs (owner decision). The first check blocks
    (a stalled filesystem) past FIRST_CHECK_WAIT: serve listens in cold
    mode meanwhile, and that same check, released and passing, requests
    the restart (no second check ever ran)."""
    monkeypatch.setattr(readiness, "FIRST_CHECK_WAIT", 0.5, raising=False)
    monkeypatch.setattr(readiness, "RETRY_FIRST", 60.0)  # no retry could pass in time: only the stalled one
    entered, release, calls = threading.Event(), threading.Event(), []

    def check(settings, cancel):
        calls.append(1)
        entered.set()
        while not release.wait(0.01):
            if cancel.cancelled:
                raise procs.Cancelled()
        return REAL_CHECK(settings, cancel)

    monkeypatch.setattr(readiness, "check_storage", check, raising=False)
    serve = Serve(monkeypatch)
    began = time.monotonic()

    def drive(serve):
        port = serve.port(timeout=readiness.FIRST_CHECK_WAIT + 10)
        ok = raw(port, b"GET /healthz HTTP/1.0\r\n\r\n")
        elapsed = time.monotonic() - began
        assert status(ok) == 200 and elapsed < readiness.FIRST_CHECK_WAIT + 5, elapsed
        assert entered.is_set() and not release.is_set() and len(calls) == 1  # still blocked
        assert_cold(port)
        release.set()
        wait_for(lambda: serve.server.restart_requested, what="the restart request")

    serve.run(settings, drive)
    assert len(serve.execs) == 1 and len(calls) == 1
    assert lines.count(readiness.RESTART_LINE) == 1
    assert not (settings.data_dir / "session.key").exists()


def test_first_check_bound_covers_the_check_and_fits_the_start_period():
    assert readiness.FIRST_CHECK_WAIT >= identity.TIMEOUT + procs.GRACE
    dockerfile = (Path(__file__).parents[1] / "Dockerfile").read_text()
    start = re.search(r"--start-period=(\d+)s", dockerfile)
    assert start and readiness.FIRST_CHECK_WAIT < int(start.group(1))


# -- (f) a normal start: ready at once, and warm --------------------------------------------------------

def login(client):
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    return client.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": token},
                       follow_redirects=False)


def test_a_normal_start_stays_ready_through_a_later_docker_outage(settings, monkeypatch, fast_retry, lines,
                                                                  scheduled):
    """stage 3b: recovery re-execs (owner decision). Warm: nothing re-checks."""
    s = dataclasses.replace(settings, check_interval=3600)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    check = Flaky(ok=True)
    monkeypatch.setattr(readiness, "check_storage", check, raising=False)
    serve = Serve(monkeypatch)

    def drive(serve):
        port = serve.port()
        app = serve.server.config.app
        assert isinstance(app.state.console.store, Store)  # built before it listened
        assert any(m.cls is SessionMiddleware for m in app.user_middleware)
        ready = raw(port, b"GET /readyz HTTP/1.0\r\n\r\n")
        assert status(ready) == 200 and ready.endswith(b"ready")
        assert status(get(port, "/login")) == 200
        check.ok = False  # Docker goes away
        time.sleep(0.5)  # several retry periods: none runs
        assert status(raw(port, b"GET /readyz HTTP/1.0\r\n\r\n")) == 200
        assert status(get(port, "/login")) == 200
        wait_for(lambda: scheduled, what="the scheduler")

    serve.run(s, drive)
    assert serve.rc == 0 and serve.execs == []
    assert check.calls == 1 and len(scheduled) == 1 and lines == []


def test_create_app_builds_a_ready_console(settings, scheduled):
    s = dataclasses.replace(settings, check_interval=3600)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    app = create_app(s)
    with TestClient(app, base_url="https://controllerd.example") as c:
        assert c.get("/readyz").text == "ready"
        assert c.head("/readyz").status_code == c.head("/healthz").status_code == 405  # GET only, as /healthz
        assert login(c).status_code == 303 and c.get("/").status_code == 200
        wait_for(lambda: scheduled, what="the scheduler")
    assert len(scheduled) == 1


def test_a_fresh_start_writes_only_what_the_console_needs(pristine_settings):
    create_app(pristine_settings, start_scheduler=False)
    # No run lock, markers or state: the key (and its lock), jobs.json, logs/.
    assert sorted(os.listdir(pristine_settings.data_dir)) == ["jobs.json", "logs", "session.key", "session.key.lock"]


# -- a damaged key: cold, untouched, until repaired ----------------------------------------------------

def test_damaged_session_key_keeps_it_cold_until_repaired(settings, monkeypatch, fast_retry, lines):
    """stage 3b: recovery re-execs (owner decision): repaired, it restarts."""
    (settings.data_dir / "session.key").write_text("short\n")
    os.chmod(settings.data_dir / "session.key", 0o600)
    before = listing(settings.data_dir)
    serve = Serve(monkeypatch)

    def drive(serve):
        port = serve.port()
        assert_cold(port)
        time.sleep(0.3)  # a few retries
        assert listing(settings.data_dir) == before  # never replaced, nothing else written
        assert not serve.server.restart_requested
        (settings.data_dir / "session.key").unlink()
        wait_for(lambda: serve.server.restart_requested, what="the restart request")

    serve.run(settings, drive)
    assert len(serve.execs) == 1
    assert "delete it to generate a new one; this signs everyone out" in lines[0]
    assert len([line for line in lines if "not ready" in line]) == 1
    assert not (settings.data_dir / "session.key").exists()  # made by the exec'd process, not this one


# -- the check thread ---------------------------------------------------------------------------------------

def test_storage_refusal_reason_is_logged_rate_limited():
    now = [0.0]
    reasons = iter(["a", "a", "a", "b", "b", "b", "b"])
    lines = []

    def check(cancel):
        raise storage.StorageError(next(reasons))

    checker = readiness.Checker(check, log=lines.append, clock=lambda: now[0])
    for t in (0, 1, 2, 3, 4, readiness.LOG_EVERY + 3.5, readiness.LOG_EVERY + 4):
        now[0] = t
        assert checker.attempt().passed is False
    assert [line.rsplit(": ", 1)[1] for line in lines] == ["a", "b", "b"]
    assert checker.failures == 7


def test_unexpected_check_errors_are_retried_not_fatal():
    lines = []

    def check(cancel):
        raise RuntimeError("/secret/path contents")

    checker = readiness.Checker(check, log=lines.append)
    assert checker.attempt().passed is False
    assert lines == ["controllerd: not ready (every request but /healthz gets 503): "
                     "the data directory's check failed (RuntimeError)"]


def test_after_failed_writes_the_retry_waits_before_restarting(monkeypatch):
    """A passed first check whose writes then failed: go_cold() retries
    after the given delay, never counting that first pass as a restart."""
    monkeypatch.setattr(readiness, "RETRY_MAX", 0.2)
    passes, restarts = [], []

    def check(cancel):
        passes.append(time.monotonic())
        return "ok"

    checker = readiness.Checker(check, log=lambda line: None)
    checker.start()
    first = checker.first(5)
    assert first is not None and first.passed
    began = time.monotonic()
    checker.go_cold(lambda: restarts.append(time.monotonic()), readiness.RETRY_MAX)
    wait_for(lambda: restarts, what="the restart")
    assert len(passes) == 2 and restarts[0] - began >= 0.2


def test_stopped_while_a_check_passes_requests_no_restart():
    """stage 3b: recovery re-execs (owner decision); was r1_4's "shutdown
    while the check finishes builds nothing": a stop during a cold-mode
    check that then passes never requests the restart."""
    entered, release, restarts = threading.Event(), threading.Event(), []

    def check(cancel):
        entered.set()
        assert release.wait(10)
        return "ok"

    checker = readiness.Checker(check, log=lambda line: None)
    checker.go_cold(lambda: restarts.append(1))  # serve gave up waiting: this check counts
    checker.start()
    assert entered.wait(10)
    checker.stop()
    release.set()
    checker.join(10)
    assert restarts == [] and not checker.passed


# -- shutdown in cold mode ------------------------------------------------------------------------------

def test_shutdown_during_a_cold_outage_is_prompt(pristine_settings, monkeypatch, fast_retry):
    """stage 3b: recovery re-execs (owner decision). The cold app on a real
    server (off the main thread: uvicorn installs no handlers there):
    SIGTERM as uvicorn gets it ends serving promptly, the check (a docker
    inspect hanging until cancelled) is stopped, nothing was written."""
    import uvicorn

    started, calls = threading.Event(), []

    def check(cancel):
        calls.append(1)
        if len(calls) == 1:
            raise storage.Unverified(UNVERIFIED)
        started.set()
        while not cancel.cancelled:
            time.sleep(0.01)
        raise procs.Cancelled()

    checker = readiness.Checker(check, log=lambda line: None)
    checker.start()
    assert checker.first(10) == readiness.First(False)
    app = web.create_cold_app(pristine_settings, checker)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, proxy_headers=False, access_log=False,
                            log_level="warning", timeout_graceful_shutdown=5)
    server = cli.console_server(config)
    checker.go_cold(server.request_restart)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait_for(lambda: server.started)
    port = server.servers[0].sockets[0].getsockname()[1]
    assert started.wait(10)
    assert_cold(port)
    began = time.monotonic()
    server.handle_exit(15, None)  # SIGTERM as uvicorn gets it
    thread.join(10)
    assert not thread.is_alive() and time.monotonic() - began < 5
    assert checker._thread is not None and not checker._thread.is_alive()
    assert server.stop_signal == 15 and not server.restart_requested
    assert sorted(os.listdir(pristine_settings.data_dir)) == []  # nothing written, ever


def test_a_signal_after_a_restart_request_is_kept_and_never_forces_exit():
    """A restart request sets should_exit; the stop that follows must still
    count as the first signal (re-raised after run(), no force_exit)."""
    import uvicorn

    server = cli.console_server(uvicorn.Config(create_app_stub()))
    server.request_restart()
    server.handle_exit(2, None)  # SIGINT
    assert server.stop_signal == 2 and server.should_exit and not server.force_exit
    assert server._captured_signals == [2]
    server.handle_exit(2, None)  # a repeat: dropped as before
    assert not server.force_exit and server._captured_signals == [2]


def create_app_stub():
    class App:
        class state:
            pass

    return App()


def test_shutdown_budget_fits_the_stop_grace_period():
    """Even summed as if a cold outage's check (its docker inspect cancelled,
    SIGTERM then SIGKILL after procs.GRACE) and a running job both had to be
    waited for, shutdown fits compose.yaml's stop_grace_period."""
    grace = re.search(r"stop_grace_period:\s*(\d+)s", (Path(__file__).parents[1] / "compose.yaml").read_text())
    assert readiness.JOIN_WAIT >= procs.GRACE
    assert grace and readiness.JOIN_WAIT + jobs_mod.SHUTDOWN_WAIT + cli.GRACEFUL_SHUTDOWN <= int(grace.group(1))
