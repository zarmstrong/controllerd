"""Stage 3b, review round 3: one regression test per finding (test_r3_<n>_...).

Each fails on the code before its fix. Ordering uses Events or a marker the
child writes, never sleeps; every wait is bounded so a regression fails
instead of hanging.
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

from controllerd import readiness, storage
from controllerd.web import create_app

REPO = Path(__file__).resolve().parents[1]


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
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _release(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# -- 3: a stop requested during serve's first storage check (before uvicorn) -------------------------

def test_r3_3_sigterm_during_the_first_storage_check_exits_cleanly(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    os.chmod(data, 0o700)
    mark = tmp_path / "docker.pid"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # The first check's docker inspect (in a container, by hostname): blocks
    # far past identity.TIMEOUT, after saying it started.
    docker = bin_dir / "docker"
    docker.write_text(f"#!/bin/sh\necho $$ > '{mark}.tmp' && mv '{mark}.tmp' '{mark}'\nexec sleep 120\n")
    docker.chmod(0o755)
    compose = tmp_path / "compose"  # docker commands run there
    compose.mkdir()
    port = _free_port()
    env = {**os.environ, "PYTHONPATH": CHILD_PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1",
           "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "CONTROLLERD_COMPOSE_DIR": str(compose),
           "CONTROLLERD_DATA_DIR": str(data), "CONTROLLERD_IN_CONTAINER": "1",  # the guard keeps this opt-in
           "CONTROLLERD_CHECK_INTERVAL": "0", "CONTROLLERD_COOKIE_SECURE": "0",
           "CONTROLLERD_ALLOWED_HOSTS": f'["127.0.0.1:{port}"]'}
    env.pop("BARE_IN_CONTAINER", None)
    before = listing(data)
    proc = subprocess.Popen([sys.executable, "-m", "controllerd", "serve", "--host", "127.0.0.1", "--port", str(port)],
                            env=env, cwd=str(tmp_path), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    docker_pid = None
    try:
        deadline = time.monotonic() + 60
        while not mark.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)  # polling for the child's marker, not ordering
        if not mark.exists():
            proc.kill()
            out, err = proc.communicate(timeout=30)
            pytest.fail(f"the first check never ran docker (exit {proc.returncode}): {err}")
        docker_pid = int(mark.read_text())
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        try:
            out, err = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate(timeout=30)
            pytest.fail(f"serve ignored SIGTERM during its first storage check: {err}")
        elapsed = time.monotonic() - started
        # identity.TIMEOUT is 5 s (plus a 10 s kill grace): the stop ends the check, not the bound.
        assert proc.returncode == 0, (proc.returncode, err)
        assert elapsed < 4.0, elapsed
        assert "stopped before start" in err, err
        assert len([line for line in err.splitlines() if "stopped before start" in line]) == 1, err
        assert "Uvicorn running" not in err + out, err
        assert "Traceback" not in err, err
        with socket.socket() as s:
            assert s.connect_ex(("127.0.0.1", port)) != 0, "serve listened after the stop"
        assert not _alive(docker_pid), "the cancelled docker inspect was left running"
        assert listing(data) == before
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=30)
        if docker_pid is not None and _alive(docker_pid):
            os.kill(docker_pid, signal.SIGKILL)


# -- 4: a missing key: session.key.lock is taken before prepare() writes anything --------------------

def test_r3_4_a_held_key_lock_refuses_before_prepare_writes(pristine_settings, monkeypatch):
    monkeypatch.setattr(readiness, "KEY_LOCK_WAIT", 0.5, raising=False)
    data = pristine_settings.data_dir
    os.chmod(data, 0o755)  # legacy: prepare() would tighten it
    assert not (data / "logs").exists() and not (data / "session.key").exists()
    held = _hold(data / "session.key.lock")
    made = {}
    try:
        before = listing(data)

        def make():
            try:
                create_app(pristine_settings, start_scheduler=False)
            except storage.StorageError as exc:
                made["error"] = exc

        maker = threading.Thread(target=make, daemon=True)
        maker.start()
        maker.join(10)  # far above the 0.5 s bound
        assert not maker.is_alive(), "create_app blocked on session.key.lock"
        assert "session.key.lock is held by another process" in str(made.get("error"))
        assert listing(data) == before  # not tightened, no logs/, no key, no temp file
    finally:
        _release(held)
    # stage 3b: recovery re-execs (owner decision): no retry in this
    # process; released, the next start (a restarted serve's) tightens the
    # directory, makes logs/ and the key.
    app = create_app(pristine_settings, start_scheduler=False)
    assert os.stat(data).st_mode & 0o777 == 0o700
    assert (data / "logs").is_dir()
    assert len((data / "session.key").read_text().strip()) == 64
    assert app.state.console.store is not None


# -- 5: storage without hard links still gets a session key ------------------------------------------

@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.EXDEV])
def test_r3_5_session_key_is_created_where_hard_links_are_refused(tmp_path, monkeypatch, code):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    calls = []

    def no_link(*args, **kwargs):
        calls.append(args)
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", no_link)
    key = storage.create_session_key(data)
    assert calls, "the link path was not tried first"
    assert isinstance(key, str) and len(key) == 64
    path = data / "session.key"
    st = os.lstat(path)
    assert os.path.isfile(path) and not os.path.islink(path)
    assert st.st_mode & 0o777 == 0o600
    assert path.read_text() == key + "\n"
    assert storage.read_session_key(data) == key
    assert sorted(os.listdir(data)) == ["session.key"]  # no temp file left
    # A second call (another process that missed it) returns the same key.
    assert storage.create_session_key(data) == key
    assert path.read_text() == key + "\n"
    assert sorted(os.listdir(data)) == ["session.key"]
