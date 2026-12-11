"""Stage 3b, review round 2: one regression test per finding (test_r2_<n>_...).

Each fails on the code before its fix. Names a fix adds are reached
defensively (getattr, monkeypatch raising=False) so the file collects and
the tests fail on behaviour on the old code. Ordering uses Events, never
sleeps; every wait is bounded so a regression fails instead of hanging.
"""

import fcntl
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream
from test_readiness import lines  # noqa: F401 - fixture

from controllerd import readiness, storage
from controllerd.ops import Ops
from controllerd.store import Store
from controllerd.web import create_app

REPO = Path(__file__).resolve().parents[1]
UNVERIFIED = "could not verify the data directory's mount: docker inspect failed (exit 1); try again when Docker answers"


def _hold(path: Path) -> int:
    """Another process's hold on a lock file: its own open file description."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


# -- 1: a held session.key.lock bounds the build, and shutdown doesn't wait on it ------------------
# stage 3b: recovery re-execs (owner decision): the writes run on serve's
# main thread before it listens (readiness.open_storage). Kept: the wait is
# bounded and writes nothing; serve then runs cold and retries (after
# RETRY_MAX: the read-only check passes at once); a stop while it waits for
# the lock ends serve promptly with nothing written.

def test_r2_1a_create_app_is_bounded_while_another_process_holds_session_key_lock(settings, monkeypatch):
    monkeypatch.setattr(readiness, "KEY_LOCK_WAIT", 0.5, raising=False)
    data = settings.data_dir
    held = _hold(data / "session.key.lock")
    made = {}
    try:
        def make():
            try:
                create_app(settings, start_scheduler=False)
            except storage.StorageError as exc:
                made["error"] = exc

        maker = threading.Thread(target=make, daemon=True)
        maker.start()
        maker.join(10)  # far above the 0.5 s bound: never a timing race
        assert not maker.is_alive(), "create_app blocked on session.key.lock"
        assert "session.key.lock is held by another process" in str(made.get("error"))
        assert not (data / "session.key").exists()
        assert sorted(n for n in os.listdir(data) if n.startswith("session.key")) == ["session.key.lock"]
    finally:
        _release(held)
    # Released: the next start (the restarted process's) makes the key.
    app = create_app(settings, start_scheduler=False)
    assert len((data / "session.key").read_text().strip()) == 64
    assert app.state.console.store is not None


def test_r2_1a_serve_runs_cold_while_the_key_lock_is_held_and_retries_after_the_longest_wait(
        pristine_settings, monkeypatch, lines):
    from test_readiness import Serve, assert_cold, wait_for

    monkeypatch.setattr(readiness, "KEY_LOCK_WAIT", 0.5, raising=False)
    monkeypatch.setattr(readiness, "RETRY_FIRST", 60.0)  # the usual first retry: never in time
    monkeypatch.setattr(readiness, "RETRY_MAX", 0.3)
    data = pristine_settings.data_dir
    held = _hold(data / "session.key.lock")
    serve = Serve(monkeypatch)
    try:
        def drive(serve):
            port = serve.port()
            assert_cold(port)
            assert not (data / "session.key").exists()
            wait_for(lambda: serve.server.restart_requested, what="the retry after RETRY_MAX")

        serve.run(pristine_settings, drive)
    finally:
        _release(held)
    assert len(serve.execs) == 1
    assert any("session.key.lock is held by another process" in line for line in lines), lines
    assert sorted(n for n in os.listdir(data)) == ["session.key.lock"]  # nothing else written


def test_r2_1b_stop_while_serve_waits_for_session_key_lock_returns_promptly(pristine_settings, monkeypatch, lines):
    from test_readiness import Serve, wait_for

    monkeypatch.setattr(readiness, "KEY_LOCK_WAIT", 60.0, raising=False)  # only the stop can end it in time
    data = pristine_settings.data_dir
    waiting = threading.Event()
    real_lock = readiness.session_key_lock

    def session_key_lock(*a, **kw):
        waiting.set()  # about to wait for it (a stop before the wait ends it too)
        return real_lock(*a, **kw)

    monkeypatch.setattr(readiness, "session_key_lock", session_key_lock)
    held = _hold(data / "session.key.lock")
    serve = Serve(monkeypatch)
    timing = {}
    try:
        def drive(serve):
            assert waiting.wait(10), "serve never reached session.key.lock"
            wait_for(lambda: serve.earlies, what="the early-stop handlers")
            timing["stop"] = time.monotonic()
            serve.earlies[0]._handle(signal.SIGTERM, None)  # what the handler does on SIGTERM

        serve.run(pristine_settings, drive, timeout=30)
        timing["end"] = time.monotonic()
    finally:
        _release(held)
    assert serve.rc == 0 and serve.servers == [] and serve.execs == []
    assert timing["end"] - timing["stop"] < 5, "serve waited on session.key.lock after the stop"
    assert any("stopped before start" in line for line in lines), lines
    assert not (data / "session.key").exists()
    assert not [n for n in os.listdir(data) if n.startswith(".session.key")]
    assert sorted(os.listdir(data)) == ["session.key.lock"]


# -- 2a: pruning and creating the helper's log go through one checked logs/ descriptor -------------

def test_r2_2a_logs_replaced_by_a_link_prunes_nothing_through_it(settings, tmp_path):
    up = Upstream(tmp_path / "s")
    co = up.clone(tmp_path / "controllerd")
    docker = FakeDocker({"controllerd": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    lines = []
    ops = Ops(settings, Store(settings.data_dir), lines.append, docker=docker)
    # After the Store was built: logs/ becomes a link to another directory
    # holding more self-update logs than the cap keeps.
    other = tmp_path / "elsewhere"
    other.mkdir()
    for i in range(15):
        (other / f"self-update-20250101-0000{i:02d}-abcdef.log").write_text(f"log {i}\n")
    (other / "unrelated.txt").write_text("keep\n")
    before = {p.name: (p.stat().st_ino, p.read_text()) for p in other.iterdir()}
    logs = settings.data_dir / "logs"
    for entry in logs.iterdir():
        entry.unlink()
    logs.rmdir()
    logs.symlink_to(other)

    assert not ops.build(ops.find("controllerd"))

    after = {p.name: (p.stat().st_ino, p.read_text()) for p in other.iterdir()}
    assert after == before  # nothing removed, nothing created there
    assert docker.detached == []  # not launched
    assert logs.is_symlink()
    refusals = [line for line in lines if "not launching the self-update" in line]
    assert refusals and "logs/ in the data directory is a symbolic link" in refusals[0], lines


def test_r2_2a_pruning_keeps_the_cap_and_removes_only_regular_files(settings, tmp_path):
    """The same path with a real logs/: the old ordering and cap, links and
    directories under a matching name left alone."""
    up = Upstream(tmp_path / "s")
    co = up.clone(tmp_path / "controllerd")
    docker = FakeDocker({"controllerd": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    ops = Ops(settings, Store(settings.data_dir), lambda line: None, docker=docker)
    logs = settings.data_dir / "logs"
    victim = tmp_path / "victim.log"
    victim.write_text("must survive\n")
    (logs / "self-update-20250101-000000-aaaaaa.log").symlink_to(victim)
    (logs / "self-update-20250101-000001-aaaaaa.log").mkdir()
    for i in range(2, 14):
        (logs / f"self-update-20250101-0000{i:02d}-aaaaaa.log").write_text("old\n")
    assert ops.build(ops.find("controllerd"))
    names = sorted(n for n in os.listdir(logs) if n.startswith("self-update-"))
    # As before: the names sorted, all but the newest SELF_UPDATE_LOGS - 1
    # pruned. The link and the directory among them stay (only regular
    # files are removed); the regular ones (02-04) go.
    assert names[:2] == ["self-update-20250101-000000-aaaaaa.log", "self-update-20250101-000001-aaaaaa.log"]
    assert names[2:11] == [f"self-update-20250101-0000{i:02d}-aaaaaa.log" for i in range(5, 14)]
    assert len(names) == 12 and victim.read_text() == "must survive\n"
    assert (logs / names[0]).is_symlink() and (logs / names[1]).is_dir()


# -- 2b: the docs state the helper log's residual window plainly -------------------------------------

def test_r2_2b_readme_states_the_helper_logs_residual_window():
    readme = (REPO / "README.md").read_text()
    start = readme.index("### Data directory checks")
    section = readme[start:readme.index("\n## ", start)]
    flat = " ".join(section.split())
    assert "creates the log file `0600` and exclusively" in flat
    assert "the helper's shell then reopens it by path" in flat
    assert "someone who can already write the data directory could swap it" in flat
    ops_src = (REPO / "src" / "controllerd" / "ops.py").read_text()
    assert "only truncates that file" not in ops_src  # the old claim that the window was closed
    assert "reopens it by path" in " ".join(ops_src.split())


# -- 3: the qualification forwarder starts no relay once stop() began --------------------------------

def test_r2_3_sockfwd_stop_leaves_no_relay_behind(tmp_path):
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO / "qualification"))
    try:
        from qualkit.sockfwd import UnixForwarder
    finally:
        sys.path.remove(str(REPO / "qualification"))
        sys.dont_write_bytecode = saved

    fwd = UnixForwarder(str(tmp_path / "fwd.sock"), str(tmp_path / "nowhere.sock"))
    tracked, release, snapshotted, relay_gate = (threading.Event() for _ in range(4))
    accepted = []

    class Lock:
        """fwd's lock: says when stop() released it with the stop flag set."""

        def __init__(self):
            self._lock = threading.Lock()

        def __enter__(self):
            self._lock.acquire()
            return self

        def __exit__(self, *exc):
            self._lock.release()
            if fwd._stop.is_set():
                snapshotted.set()

    fwd._lock = Lock()
    real_track = fwd._track

    def track(sock):
        ok = real_track(sock)
        if ok and not accepted:
            accepted.append(sock)
            tracked.set()
            release.wait(10)  # held between tracking the connection and starting its relay
        return ok

    def relay(conn):
        relay_gate.wait(30)  # a relay that started stays visible until released

    fwd._track = track
    fwd._relay = relay
    before = {t.ident for t in threading.enumerate()}
    fwd.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stopper = threading.Thread(target=fwd.stop, kwargs={"timeout": 5.0}, daemon=True)
    try:
        client.connect(fwd.path)
        assert tracked.wait(10), "the connection was never accepted"
        stopper.start()
        assert snapshotted.wait(10), "stop() never took the lock"
        release.set()
        stopper.join(10)
        assert not stopper.is_alive()
        relays = [t for t in threading.enumerate()
                  if t.name == "sockfwd-conn" and t.ident not in before and t.is_alive()]
        assert relays == [] and fwd.alive() == 0, "a relay started after stop() and outlived it"
        assert accepted[0].fileno() == -1  # the accepted connection is closed
        client.settimeout(5)
        assert client.recv(1) == b""
    finally:
        release.set()
        relay_gate.set()
        stopper.join(10)
        client.close()


# -- 4: bare CLI children don't take the host's container signals --------------------------------------

# Runs `python -m controllerd` with /.dockerenv made to exist: the host the
# suite runs on looks like a Docker container, whatever it really is. Done
# here, not by the guard, so the simulation holds on any guard.
SIMULATE_CONTAINER_HOST = (
    "import os, runpy, sys\n"
    "_exists = os.path.exists\n"
    "os.path.exists = lambda p: True if os.fspath(p) == '/.dockerenv' else _exists(p)\n"
    "sys.argv = ['controllerd', *sys.argv[1:]]\n"
    "runpy.run_module('controllerd', run_name='__main__', alter_sys=True)\n"
)


def test_r2_4_bare_cli_children_ignore_a_container_host():
    from bare.support import Sandbox

    box = Sandbox()
    try:
        box.upstream()
        # Stage 3c: adopted first, so `status` runs (an unadopted data
        # directory's checks are blocked, exit 1: the owner's "narrow blocked
        # checks" decision, issue #12).
        box.adopt()

        def run(**extra):
            return subprocess.run([sys.executable, "-c", SIMULATE_CONTAINER_HOST, "status", "--no-fetch"],
                                  cwd=box.tmp, env=box.env(**extra), capture_output=True, text=True,
                                  timeout=120, start_new_session=True)

        # What a plain host's `status` inspects: the stack's containers, by
        # name, and (stage 3c, the binding's evidence) by ID.
        plain = box.run("status", "--no-fetch")
        assert plain.returncode == 0, (plain.returncode, plain.stdout, plain.stderr)
        stack = {tuple(c) for c in box.docker_calls() if c[:1] == ["inspect"]}
        box.docker_log.unlink()
        res = run()
        assert res.returncode == 0, (res.returncode, res.stdout, res.stderr)
        # Never asked who it is (status inspects only the stack's containers).
        assert [c for c in box.docker_calls() if c[:1] == ["inspect"] and tuple(c) not in stack and
                not all(ref.startswith("stack-") for ref in c[1:] if not ref.startswith("-"))] == []
        # Opted in, the same simulated host is a container: verified through
        # the fake docker, which can't, so the mount is unverified (75).
        res = run(BARE_IN_CONTAINER="1")
        assert res.returncode == 75, (res.returncode, res.stdout, res.stderr)
    finally:
        box.cleanup()
