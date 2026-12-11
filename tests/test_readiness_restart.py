"""Stage 3b: cold mode's recovery re-execs serve, and a stop always wins,
in real `controllerd serve` processes.

stage 3b: recovery re-execs (owner decision). Children get
conftest.CHILD_PYTHONPATH (the bare suite's site guard first: the host is
outside a container unless CONTROLLERD_IN_CONTAINER says otherwise, and
then without runtime IDs, so identity looks the container up by hostname
through `docker` on PATH: the fake below). Waits are bounded, ordering
comes from the children's own output.
"""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import pytest
from conftest import CHILD_PYTHONPATH

from controllerd import readiness, storage
from controllerd.auth import Users
from controllerd.store import Store

RESTART_LINE = getattr(readiness, "RESTART_LINE",
                       "controllerd: storage verified; restarting the console to start normally")
PASSWORD = "a long enough password"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(tmp_path, port, **extra):
    data = tmp_path / "data"
    data.mkdir(mode=0o700, exist_ok=True)
    os.chmod(data, 0o700)
    compose = tmp_path / "compose"
    compose.mkdir(exist_ok=True)
    env = {**os.environ, "PYTHONPATH": CHILD_PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1",
           "CONTROLLERD_COMPOSE_DIR": str(compose), "CONTROLLERD_DATA_DIR": str(data),
           "CONTROLLERD_CHECK_INTERVAL": "0", "CONTROLLERD_COOKIE_SECURE": "0",
           "CONTROLLERD_ALLOWED_HOSTS": f'["127.0.0.1:{port}"]'}
    env.pop("CONTROLLERD_IN_CONTAINER", None)
    env.pop("BARE_IN_CONTAINER", None)
    env.update(extra)
    return env


class Child:
    """A serve process, its stderr collected by a reader thread."""

    def __init__(self, argv, env, cwd):
        self.proc = subprocess.Popen(argv, env=env, cwd=str(cwd), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                     start_new_session=True)
        self.lines = []
        self._lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stderr:
            with self._lock:
                self.lines.append(line)

    @property
    def err(self) -> str:
        with self._lock:
            return "".join(self.lines)

    def count(self, text) -> int:
        return sum(1 for line in self.err.splitlines() if text in line)

    def wait_for(self, pred, timeout, what):
        end = time.monotonic() + timeout
        while not pred():
            if time.monotonic() >= end:
                pytest.fail(f"timed out waiting for {what} (exit {self.proc.poll()}): {self.err[-3000:]}")
            time.sleep(0.02)

    def finish(self, timeout=60):
        try:
            self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            pytest.fail(f"serve didn't end: {self.err[-3000:]}")
        self.reader.join(10)

    def kill(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait(30)


def _http(port, method, path, body=b"", headers=None, timeout=10.0):
    """(status, headers, body) of one request (bounded as a whole)."""
    end = time.monotonic() + timeout
    head = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", "Connection: close"]
    for k, v in (headers or {}).items():
        head.append(f"{k}: {v}")
    if body:
        head.append(f"Content-Length: {len(body)}")
    data = ("\r\n".join(head) + "\r\n\r\n").encode() + body
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            sock.settimeout(max(0.01, end - time.monotonic()))
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    top, _, rest = raw.partition(b"\r\n\r\n")
    lines = top.decode("latin-1").split("\r\n")
    hdrs = {}
    for line in lines[1:]:
        k, _, v = line.partition(":")
        hdrs.setdefault(k.strip().lower(), []).append(v.strip())
    return int(lines[0].split(" ", 2)[1]), hdrs, rest


def _status(port, path) -> int:
    try:
        return _http(port, "GET", path)[0]
    except OSError:
        return 0


# -- (c) a stop in cold mode never execs ---------------------------------------------------------------

# The child: serve with the read-only check refusing until a flag file
# exists, quick retries, os.execv replaced by a marker (unless mode is
# "carried", which execs for real), and a SIGTERM to itself at the point
# the mode names.
CHILD = r"""
import os, signal, sys
from controllerd import cli, readiness, storage

mode, flag, pids = sys.argv[1], sys.argv[2], sys.argv[3]
with open(pids, "a") as fh:
    fh.write(f"{os.getpid()}\n")
readiness.RETRY_FIRST = 0.05
readiness.RETRY_MAX = 0.1
real_check = readiness.check_storage

def check(settings, cancel):
    if not os.path.exists(flag):
        raise storage.Unverified("could not verify the data directory's mount: test; try again when Docker answers")
    return real_check(settings, cancel)

readiness.check_storage = check

def execv(path, argv):
    os.write(2, b"EXEC\n")
    os._exit(99)

def term():
    os.kill(os.getpid(), signal.SIGTERM)

if mode != "carried":
    os.execv = execv
if mode == "after-pass":  # right after the check thread asked for the restart: run() hasn't returned
    real_server = cli.console_server
    def console_server(config, early=None):
        server = real_server(config, early)
        real_restart = server.request_restart
        def request_restart():
            real_restart()
            term()
        server.request_restart = request_restart
        return server
    cli.console_server = console_server
elif mode == "after-run":  # run() returned, serve is about to exec
    real_flush = cli._flush_streams
    def flush(timeout):
        term()
        real_flush(timeout)
    cli._flush_streams = flush
elif mode in ("blocked", "carried"):
    real_pending = signal.sigpending
    def sigpending():
        if mode == "blocked":  # once blocked, before the last look
            term()
            return real_pending()
        seen = real_pending()  # after the last look: pending across the exec
        term()
        return seen
    signal.sigpending = sigpending
sys.exit(cli.main(sys.argv[4:]))
"""


def _child(tmp_path, mode, port):
    flag, pids = tmp_path / "docker-back", tmp_path / "pids"
    argv = [sys.executable, "-c", CHILD, mode, str(flag), str(pids), "serve", "--host", "127.0.0.1",
            "--port", str(port)]
    return Child(argv, _env(tmp_path, port), tmp_path), flag, pids


def test_sigterm_while_cold_ends_the_process_as_on_main(tmp_path):
    """stage 3b: recovery re-execs (owner decision): a SIGTERM while cold is
    uvicorn's, re-raised after run(): killed by SIGTERM (-15), as on main."""
    port = _free_port()
    child, _flag, _pids = _child(tmp_path, "cold", port)
    try:
        child.wait_for(lambda: "Uvicorn running" in child.err, 60, "serve to listen")
        child.wait_for(lambda: child.count("not ready") >= 1, 30, "the cold-mode line")
        assert _status(port, "/healthz") == 200 and _status(port, "/readyz") == 503
        child.proc.send_signal(signal.SIGTERM)
        child.finish()
        assert child.proc.returncode == -signal.SIGTERM, (child.proc.returncode, child.err)
        assert RESTART_LINE not in child.err and "EXEC" not in child.err and "Traceback" not in child.err
    finally:
        child.kill()


@pytest.mark.parametrize("mode", ["after-pass", "after-run", "blocked"])
def test_a_stop_after_the_check_passed_never_execs(tmp_path, mode):
    """stage 3b: recovery re-execs (owner decision): a SIGTERM that lands
    after the check passed (the restart requested) but before run()
    returned, after run() returned, or once the signals are blocked for the
    exec: the process ends by SIGTERM and never execs."""
    port = _free_port()
    child, flag, _pids = _child(tmp_path, mode, port)
    try:
        child.wait_for(lambda: "Uvicorn running" in child.err, 60, "serve to listen")
        flag.touch()  # the check passes from now on
        child.finish()
        assert child.proc.returncode == -signal.SIGTERM, (child.proc.returncode, child.err)
        assert "EXEC" not in child.err and "Traceback" not in child.err, child.err
        if mode != "blocked":  # blocked: the line was written just before
            assert RESTART_LINE not in child.err
    finally:
        child.kill()


def test_a_stop_at_the_exec_itself_stops_the_new_process_before_start(tmp_path):
    """stage 3b: recovery re-execs (owner decision): a SIGTERM after serve's
    last look before the exec stays pending across it; the new process (same
    PID) takes it as a stop before start: it never listens or writes."""
    port = _free_port()
    child, flag, pids = _child(tmp_path, "carried", port)
    try:
        child.wait_for(lambda: "Uvicorn running" in child.err, 60, "serve to listen")
        flag.touch()
        child.finish()
        assert child.proc.returncode == 0, (child.proc.returncode, child.err)
        assert child.count(RESTART_LINE) == 1
        assert child.count("stopped before start") == 1
        assert child.count("Uvicorn running") == 1  # only the cold one listened
        assert pids.read_text().split() == [str(child.proc.pid)] * 2  # exec'd once, same PID
        assert not (tmp_path / "data" / "session.key").exists()
    finally:
        child.kill()


# -- (e) a real re-exec, end to end --------------------------------------------------------------------

FAKE_DOCKER = """#!/bin/sh
# docker for serve's identity check: refuses until the flag file exists.
if [ -e '{flag}' ]; then
    cat '{inspect}'
    exit 0
fi
echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2
exit 1
"""


def _point(path: Path):
    """The mount holding path, as storage.check sees it (point, fstype)."""
    with open("/proc/self/mountinfo") as fh:
        mounts = storage.parse_mounts(fh.read())
    real = os.path.realpath(path)
    holding = [m for m in mounts if storage.under(real, m.point)]
    point = max((m.point for m in holding), key=len)
    return point, [m for m in holding if m.point == point][-1].fstype


def test_cold_outage_recovers_by_re_exec_end_to_end(tmp_path):
    """stage 3b: recovery re-execs (owner decision). `python -m controllerd
    serve` "in a container" whose docker refuses: cold. Docker comes back
    (the flag file): the same PID re-execs once, then starts normally:
    /readyz 503 -> 200 and a sign-in reaches the dashboard."""
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    point, fstype = _point(data)
    if fstype in storage.VOLATILE_FS:
        pytest.skip(f"the test's temp directory is on a {fstype}: storage.check refuses it in a container")
    Users(Store(data)).set_password("zach", PASSWORD)
    flag, inspect = tmp_path / "docker-back", tmp_path / "inspect.json"
    inspect.write_text(json.dumps([{
        # Found by hostname: its name (Compose sets the hostname to the ID's start).
        "Id": "c0" * 32, "Name": "/" + socket.gethostname(), "Image": "sha256:" + "a1" * 32,
        "State": {"Status": "running", "Running": True, "Paused": False, "Restarting": False},
        "Config": {"Hostname": socket.gethostname(), "Image": "controllerd:local", "Labels": {}},
        "Mounts": [{"Type": "bind", "Source": "/srv/controllerd", "Destination": point}],
        "NetworkSettings": {"Networks": {"test": {"NetworkID": "n9" * 32, "IPAddress": "127.0.0.1",
                                                  "GlobalIPv6Address": ""}}},
    }]))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER.format(flag=flag, inspect=inspect))
    docker.chmod(0o755)
    port = _free_port()
    env = _env(tmp_path, port, CONTROLLERD_IN_CONTAINER="1",  # the guard keeps this opt-in
               PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    child = Child([sys.executable, "-m", "controllerd", "serve", "--host", "127.0.0.1", "--port", str(port)],
                  env, tmp_path)
    try:
        child.wait_for(lambda: "Uvicorn running" in child.err, 60, "the cold server")
        assert "could not verify the data directory's mount" in child.err
        assert _status(port, "/healthz") == 200 and _status(port, "/readyz") == 503
        assert _status(port, "/login") == 503
        assert not (data / "session.key").exists()
        flag.touch()  # Docker is back
        child.wait_for(lambda: _status(port, "/readyz") == 200, 60, "/readyz 200 after the restart")
        assert child.proc.poll() is None
        assert child.count(RESTART_LINE) == 1
        started = [line for line in child.err.splitlines() if "Started server process" in line]
        assert len(started) == 2 and all(f"[{child.proc.pid}]" in line for line in started), started
        # Sign in on the restarted console.
        code, hdrs, page = _http(port, "GET", "/login")
        assert code == 200, page[:300]
        cookie = hdrs["set-cookie"][0].split(";", 1)[0]
        import re

        csrf = re.search(rb'name="csrf" value="([^"]+)"', page).group(1).decode()
        form = urllib.parse.urlencode({"username": "zach", "password": PASSWORD, "csrf": csrf}).encode()
        code, hdrs, _ = _http(port, "POST", "/login", form, {
            "Content-Type": "application/x-www-form-urlencoded", "Cookie": cookie})
        assert code == 303, hdrs
        cookie = hdrs["set-cookie"][0].split(";", 1)[0]
        assert _http(port, "GET", "/")[0] in (302, 303, 307)  # signed out: sent to /login
        code, _, page = _http(port, "GET", "/", headers={"Cookie": cookie})
        assert code == 200, page[:300]  # signed in: the dashboard
        assert len((data / "session.key").read_text().strip()) == 64
        child.proc.send_signal(signal.SIGTERM)
        child.finish()
        assert child.proc.returncode == -signal.SIGTERM, child.err
        assert child.count(RESTART_LINE) == 1 and "Traceback" not in child.err
    finally:
        child.kill()
