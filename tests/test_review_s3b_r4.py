"""Stage 3b, review round 4: one regression test per finding (test_r4_<n>_...).

Each fails on the code before its fix. Ordering uses Events or a patched
primitive that forces the interleaving, never sleeps; every wait is bounded
so a regression fails instead of hanging.
"""

import errno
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
from conftest import CHILD_PYTHONPATH

from controllerd import procs, readiness, storage
from controllerd.web import create_app

REAL_FLOCK = fcntl.flock


def listing(root):
    """name -> (type and mode, inode) of root and everything under it."""
    out = {}
    for path in [root, *sorted(Path(root).rglob("*"))]:
        st = os.lstat(path)
        out[str(Path(path).relative_to(root))] = (st.st_mode, st.st_ino)
    return out


def _hold(path: Path) -> int:
    """Another process's hold on a lock file: its own open file description."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    REAL_FLOCK(fd, fcntl.LOCK_EX)
    return fd


def _free(path: Path) -> bool:
    """Nobody holds the lock file now."""
    fd = os.open(str(path), os.O_RDWR | os.O_NOFOLLOW)
    try:
        REAL_FLOCK(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# -- 1: shutdown's cancel, then the holder lets go before the next try ---------------------------------

@pytest.fixture
def cancel_then_release(monkeypatch):
    """Patches fcntl.flock so that, once a non-blocking try found the lock
    held, the next try first cancels the token (shutdown), then releases
    the other process's hold, then really tries (and succeeds)."""

    class Interleaving:
        def __init__(self):
            self.token = procs.CancelToken()
            self.held = None
            self.failed = 0
            self.released = False

        def flock(self, fd, op):
            if op & fcntl.LOCK_NB and self.failed and not self.released:
                self.token.cancel()
                REAL_FLOCK(self.held, fcntl.LOCK_UN)
                os.close(self.held)
                self.released = True
            try:
                return REAL_FLOCK(fd, op)
            except OSError as exc:
                if op & fcntl.LOCK_NB and exc.errno in (errno.EAGAIN, errno.EACCES):
                    self.failed += 1
                raise

    it = Interleaving()
    monkeypatch.setattr(fcntl, "flock", it.flock)
    yield it
    if not it.released and it.held is not None:
        REAL_FLOCK(it.held, fcntl.LOCK_UN)
        os.close(it.held)


def test_r4_1_session_key_lock_acquired_after_cancel_raises_cancelled(tmp_path, cancel_then_release):
    from controllerd.store import session_key_lock

    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    lock = data / "session.key.lock"
    cancel_then_release.held = _hold(lock)
    entered = []
    with pytest.raises(procs.Cancelled):
        with session_key_lock(data, timeout=10.0, cancel=cancel_then_release.token):
            entered.append(True)
    assert cancel_then_release.released, "the forced interleaving didn't happen"
    assert entered == []
    assert _free(lock), "the lock was left held after the cancel"


def test_r4_1_create_app_cancelled_while_waiting_for_the_key_lock_writes_nothing(pristine_settings, monkeypatch,
                                                                                  cancel_then_release):
    monkeypatch.setattr(readiness, "KEY_LOCK_WAIT", 10.0, raising=False)
    data = pristine_settings.data_dir
    os.chmod(data, 0o755)  # legacy: prepare() would tighten it
    lock = data / "session.key.lock"
    cancel_then_release.held = _hold(lock)
    before = listing(data)
    # stage 3b: recovery re-execs (owner decision): the normal start's
    # writes (readiness.open_storage, via create_app) end on the cancel.
    with pytest.raises(procs.Cancelled):
        create_app(pristine_settings, start_scheduler=False, cancel=cancel_then_release.token)
    assert cancel_then_release.released, "the forced interleaving didn't happen"
    assert listing(data) == before  # mode kept, no logs/, no session.key, no temp file
    assert not (data / "session.key").exists() and not (data / "logs").exists()
    assert _free(lock), "the lock was left held after the cancel"


# -- 2: without hard links, session.key appears whole (renamed into place) ---------------------------

def _no_link(*args, **kwargs):
    raise OSError(errno.EPERM, os.strerror(errno.EPERM))


def test_r4_2_a_reader_never_sees_a_partial_key_without_hard_links(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    monkeypatch.setattr(os, "link", _no_link)
    real_write_all = storage._write_all
    go, done, stop = threading.Event(), threading.Event(), threading.Event()
    seen = []

    def reader():
        # Another process starting meanwhile: an existing key is read without the lock.
        while go.wait(10):
            go.clear()
            if stop.is_set():
                return
            try:
                seen.append(storage.read_session_key(data))
            except Exception as exc:  # noqa: BLE001 - recorded: a refused partial key is a failure too
                seen.append(exc)
            done.set()

    def split_write(fd, payload):
        cut = len(payload) - 8  # past SESSION_KEY_MIN: a partial key would be accepted as a key
        real_write_all(fd, payload[:cut])
        done.clear()
        go.set()
        if not done.wait(10):
            raise RuntimeError("the reader didn't answer")
        real_write_all(fd, payload[cut:])

    monkeypatch.setattr(storage, "_write_all", split_write)
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        key = storage.create_session_key(data)
    finally:
        stop.set()
        go.set()
        thread.join(10)
    assert seen, "the key was never written"
    assert all(s is None or s == key for s in seen), seen
    assert storage.read_session_key(data) == key
    assert sorted(os.listdir(data)) == ["session.key"]
    assert os.lstat(data / "session.key").st_mode & 0o777 == 0o600


def test_r4_2_failures_without_hard_links_leave_no_key_and_no_temp_file(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    monkeypatch.setattr(os, "link", _no_link)
    real_write_all = storage._write_all

    def short_write(fd, payload):
        real_write_all(fd, payload[:40])
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as m:
        m.setattr(storage, "_write_all", short_write)
        with pytest.raises(OSError):
            storage.create_session_key(data)
    assert os.listdir(data) == []

    def no_rename(*args, **kwargs):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as m:
        m.setattr(os, "rename", no_rename)
        with pytest.raises(OSError):
            storage.create_session_key(data)
    assert os.listdir(data) == []

    # A key that is already there (made before this one) wins: returned, never replaced.
    winner = "w" * 64

    def link_after_winner(*args, **kwargs):
        (data / "session.key").write_text(winner + "\n")
        os.chmod(data / "session.key", 0o600)
        _no_link()

    monkeypatch.setattr(os, "link", link_after_winner)
    assert storage.create_session_key(data) == winner
    assert (data / "session.key").read_text() == winner + "\n"
    assert sorted(os.listdir(data)) == ["session.key"]


# -- 3: a stop between create_app and uvicorn's own handlers ------------------------------------------

def _serve_env(tmp_path, port):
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
    return env


# The child: serve, with SIGTERM sent to itself at a point after create_app
# returned and before uvicorn's Server.capture_signals installs its handlers.
GAP_CHILD = r"""
import os, signal, sys
import uvicorn
from controllerd import cli

where = sys.argv[1]
if where == "loop-factory":  # in Server.run(), before the event loop exists
    real = uvicorn.Config.get_loop_factory
    def get_loop_factory(self):
        os.kill(os.getpid(), signal.SIGTERM)
        return real(self)
    uvicorn.Config.get_loop_factory = get_loop_factory
else:  # on the event loop, in Server.serve() before capture_signals
    real = uvicorn.Server.serve
    async def serve(self, sockets=None):
        os.kill(os.getpid(), signal.SIGTERM)
        return await real(self, sockets)
    uvicorn.Server.serve = serve
sys.exit(cli.main(sys.argv[2:]))
"""


@pytest.mark.parametrize("where", ["loop-factory", "serve"])
def test_r4_3_sigterm_before_uvicorns_handlers_stops_without_serving(tmp_path, where):
    port = _free_port()
    env = _serve_env(tmp_path, port)
    proc = subprocess.Popen([sys.executable, "-c", GAP_CHILD, where, "serve", "--host", "127.0.0.1",
                             "--port", str(port)],
                            env=env, cwd=str(tmp_path), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=30)
        pytest.fail(f"serve didn't stop on a SIGTERM before uvicorn's handlers: {err}")
    # Lost or fatal before (the previous handlers were back: SIG_DFL, -15).
    assert proc.returncode == 0, (proc.returncode, err)
    assert "stopped before start" in err, err
    assert "Uvicorn running" not in err + out, err
    assert "Traceback" not in err, err
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0, "serve listened after the stop"


def test_r4_3_sigterm_while_serving_ends_the_process_as_before(tmp_path):
    # On main, cmd_serve only calls server.run(): SIGTERM's handler before it
    # is the default (SIG_DFL), uvicorn's capture_signals saves that, shuts
    # down gracefully on the signal, restores SIG_DFL and re-raises SIGTERM,
    # so the process is killed by SIGTERM: returncode -SIGTERM. The
    # provisional handlers kept through the handoff must not change that.
    port = _free_port()
    env = _serve_env(tmp_path, port)
    proc = subprocess.Popen([sys.executable, "-m", "controllerd", "serve", "--host", "127.0.0.1",
                             "--port", str(port)],
                            env=env, cwd=str(tmp_path), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    running = threading.Event()
    lines = []

    def read():
        for line in proc.stderr:
            lines.append(line)
            if "Uvicorn running" in line:
                running.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        if not running.wait(60):
            proc.kill()
            proc.wait(30)
            pytest.fail(f"serve never started (exit {proc.returncode}): {''.join(lines)}")
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(60)
        except subprocess.TimeoutExpired:
            pytest.fail(f"serve ignored SIGTERM while serving: {''.join(lines)}")
        reader.join(10)
        assert proc.returncode == -signal.SIGTERM, (proc.returncode, "".join(lines))
        assert "Traceback" not in "".join(lines)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(30)


# -- 4: the early stop's last line can't block on a stuck stderr --------------------------------------

def test_r4_4_early_stop_returns_promptly_when_stderr_is_stuck(settings, monkeypatch):
    from controllerd import cli

    # stage 3b: recovery re-execs (owner decision): the check thread's log
    # (the default: stderr through readiness.LineLog).
    checker = readiness.Checker(lambda cancel: None)
    release = threading.Event()

    class Stuck:
        """A stderr whose writes block (a full pipe, a stalled log driver)."""

        def write(self, text):
            release.wait(60)
            return len(text)

        def flush(self):
            release.wait(60)

        def fileno(self):
            raise OSError(errno.EBADF, "no descriptor")

    monkeypatch.setattr(sys, "stderr", Stuck())
    result = []
    stopper = threading.Thread(target=lambda: result.append(cli._stopped_before_start(checker, cli._EarlyStop())),
                               daemon=True)
    started = time.monotonic()
    try:
        stopper.start()
        stopper.join(8)
        assert not stopper.is_alive(), "the early stop blocked on stderr"
        assert result == [0]
        assert time.monotonic() - started < 8
    finally:
        release.set()
        stopper.join(30)
