"""Stage 3b, review round 1: one regression test per finding (test_r1_<n>_...).

Each fails on the code before its fix. Modules or names a fix adds are
imported inside the test that needs them, so the file collects on the old
code too.
"""

import dataclasses
import errno
import json
import os
import stat
import sys
import threading
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream

from controllerd import cli, readiness, settings_page, storage
from controllerd.ops import HELPER_SCRIPT, Ops
from controllerd.store import Store
from controllerd.web import create_app

REPO = Path(__file__).resolve().parents[1]


def listing(root):
    """name -> (type and mode, inode) of root and everything under it."""
    out = {}
    for path in [root, *sorted(Path(root).rglob("*"))]:
        st = os.lstat(path)
        out[str(Path(path).relative_to(root))] = (st.st_mode, st.st_ino)
    return out


def fd_count():
    return len(os.listdir("/proc/self/fd"))


# -- 1: the startup scan checks what is in logs/ and cancelled-helpers/ ----------------------------

def _symlink(path, tmp_path):
    target = tmp_path / "elsewhere.log"
    target.write_text("not controllerd's\n")
    path.symlink_to(target)


@pytest.mark.parametrize("where", ["logs", "cancelled-helpers"])
@pytest.mark.parametrize("problem", ["symlink", "group-writable", "world-writable", "directory", "foreign"])
def test_r1_1_startup_scan_checks_entries_inside_logs_and_cancelled_helpers(settings, tmp_path, where, problem):
    sub = settings.data_dir / where
    sub.mkdir(mode=0o700)
    (sub / "legacy.log").write_text("ok\n")
    os.chmod(sub / "legacy.log", 0o644)  # legacy 0644 logs and markers are accepted
    storage.inspect_dir(settings.data_dir)  # passes as it is
    bad = sub / "bad.log"
    if problem == "symlink":
        _symlink(bad, tmp_path)
    elif problem == "directory":
        bad.mkdir(mode=0o700)
    else:
        bad.write_text("x\n")
        if problem == "group-writable":
            os.chmod(bad, 0o664)
        elif problem == "world-writable":
            os.chmod(bad, 0o602)
        else:
            if os.geteuid() != 0:
                pytest.skip("chown to another uid needs root")
            os.chown(bad, 4242, -1)
    before = listing(settings.data_dir)
    with pytest.raises(storage.StorageError) as err:
        storage.inspect_dir(settings.data_dir)
    assert f"{where}/bad.log" in str(err.value)
    assert listing(settings.data_dir) == before  # read-only


# -- 2: the console creates the helper's log, exclusively, before launching it ----------------------

class LogDocker(FakeDocker):
    """Records the helper's log file as it is when `docker run` is called."""

    def run_detached(self, args, log):
        logfile = args[args.index(HELPER_SCRIPT) + 2]
        try:
            st = os.lstat(logfile)
            self.log_at_launch = (logfile, stat.S_ISREG(st.st_mode), stat.S_IMODE(st.st_mode), st.st_size)
        except FileNotFoundError:
            self.log_at_launch = (logfile, None, None, None)
        return super().run_detached(args, log)


def _self_update_ops(settings, tmp_path):
    up = Upstream(tmp_path / "s")
    co = up.clone(tmp_path / "controllerd")
    docker = LogDocker({"controllerd": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    lines = []
    ops = Ops(settings, Store(settings.data_dir), lines.append, docker=docker)
    return ops, docker, lines


@pytest.fixture
def fixed_name(monkeypatch):
    """The helper's name and log as predictable as the clock and urandom."""
    import time as time_mod

    real_urandom = os.urandom
    monkeypatch.setattr(time_mod, "strftime", lambda fmt, *a: "20260101-000000")
    monkeypatch.setattr(os, "urandom", lambda n: b"\xab\xcd\xef" if n == 3 else real_urandom(n))


def test_r1_2_existing_symlink_at_the_helper_log_refuses_the_launch(settings, tmp_path, fixed_name):
    ops, docker, lines = _self_update_ops(settings, tmp_path)
    target = tmp_path / "victim.txt"
    target.write_text("must survive\n")
    before = os.stat(target)
    logs = settings.data_dir / "logs"
    for name in ("self-update-20260101-000000.log", "self-update-20260101-000000-abcdef.log"):
        (logs / name).symlink_to(target)  # the old name and the new one
    assert not ops.build(ops.find("controllerd"))
    assert docker.detached == []  # nothing launched
    assert target.read_text() == "must survive\n" and os.stat(target).st_mtime_ns == before.st_mtime_ns
    assert all((logs / n).is_symlink() for n in ("self-update-20260101-000000.log",
                                                  "self-update-20260101-000000-abcdef.log"))
    assert not (settings.data_dir / "cancelled-helpers").exists()
    assert any("already exists" in line and "not launching" in line for line in lines), lines


def test_r1_2_helper_log_is_created_0600_before_the_launch(settings, tmp_path, fixed_name):
    ops, docker, _lines = _self_update_ops(settings, tmp_path)
    old = os.umask(0o022)
    try:
        assert ops.build(ops.find("controllerd"))
    finally:
        os.umask(old)
    assert len(docker.detached) == 1
    logfile, regular, mode, size = docker.log_at_launch
    assert Path(logfile).parent == settings.data_dir / "logs"
    assert (regular, mode, size) == (True, 0o600, 0)


# -- 3: a damaged session.key refuses before anything is written ------------------------------------

@pytest.fixture
def damaged(settings):
    data = settings.data_dir
    os.chmod(data, 0o755)  # would be tightened by prepare()
    key = data / "session.key"
    key.write_text("0123456789")  # 10 characters
    os.chmod(key, 0o600)
    assert not (data / "logs").exists() and not (data / "session.key.lock").exists()
    return settings


def test_r1_3_serve_refuses_a_short_key_with_nothing_written(damaged):
    before = listing(damaged.data_dir)
    lines = []
    app = create_app(damaged, start_scheduler=False, startup_log=lines.append)
    assert not app.state.startup.ready
    assert "session.key" in app.state.startup.reason
    assert listing(damaged.data_dir) == before
    # The retry path takes the same order.
    assert not app.state.startup.attempt()
    assert listing(damaged.data_dir) == before


def test_r1_3_cli_serve_refuses_a_short_key_with_nothing_written(damaged, monkeypatch):
    import uvicorn

    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(damaged.data_dir))
    monkeypatch.setenv("CONTROLLERD_ALLOWED_HOSTS", '["testserver"]')
    monkeypatch.setenv("CONTROLLERD_COOKIE_SECURE", "0")
    monkeypatch.setenv("CONTROLLERD_CHECK_INTERVAL", "0")
    seen = []
    monkeypatch.setattr(uvicorn.Server, "run", lambda self: seen.append(self.config.app.state.startup.ready))
    before = listing(damaged.data_dir)
    assert cli.main(["serve", "--host", "127.0.0.1", "--port", "1"]) == 0
    assert seen == [False]
    assert listing(damaged.data_dir) == before


# -- 4: building the console and starting shutdown are mutually exclusive ---------------------------

class Controlled:
    """The first check refuses (a cold outage); the next one passes only once
    the test releases it."""

    def __init__(self, settings, hold=True):
        self.settings, self.calls = settings, 0
        self.entered, self.release = threading.Event(), threading.Event()
        if not hold:
            self.release.set()

    def __call__(self, cancel):
        self.calls += 1
        if self.calls == 1:
            raise storage.Unverified("could not verify the data directory's mount: test; try again")
        self.entered.set()
        assert self.release.wait(10)
        return storage.preflight(self.settings)


def test_r1_4_shutdown_while_the_check_finishes_builds_nothing(settings, monkeypatch):
    monkeypatch.setattr(readiness, "RETRY_FIRST", 0.01)
    settings.check_interval = 3600
    check = Controlled(settings)
    app = create_app(settings, storage_check=check, startup_log=lambda _l: None)
    startup, console = app.state.startup, app.state.console
    assert not startup.ready
    started = []
    startup.start(lambda: started.append("scheduler"))
    assert check.entered.wait(10)
    console.begin_shutdown()  # while the check is still running
    check.release.set()  # ... which then passes
    startup.join(10)
    assert not startup.ready
    assert console.store is None and console.jobs is None and console.users is None
    assert started == []
    assert not (settings.data_dir / "session.key").exists()


def test_r1_4_shutdown_after_the_build_closes_it_once(settings, monkeypatch):
    monkeypatch.setattr(readiness, "RETRY_FIRST", 0.01)
    check = Controlled(settings, hold=False)
    app = create_app(settings, storage_check=check, startup_log=lambda _l: None)
    startup, console = app.state.startup, app.state.console
    ready = threading.Event()
    startup.start(ready.set)
    assert ready.wait(10)
    assert startup.ready and console.jobs is not None
    closes = []
    real = console.jobs.cancel_current

    def cancel_current(*a, **kw):
        closes.append(kw.get("close"))
        return real(*a, **kw)

    monkeypatch.setattr(console.jobs, "cancel_current", cancel_current)
    console.begin_shutdown()
    assert closes == [True]
    startup.join(10)


# -- 5: the resolved data directory is used for everything ------------------------------------------

def test_r1_5_settings_use_the_resolved_data_dir(settings, tmp_path):
    real1, real2 = tmp_path / "real1", tmp_path / "real2"
    real1.mkdir(mode=0o700)
    real2.mkdir(mode=0o700)
    link = tmp_path / "datalink"
    link.symlink_to(real1)
    s = dataclasses.replace(settings, data_dir=link, ai_provider="openai", ai_model="gpt-4o-mini")
    app = create_app(s, start_scheduler=False)
    console = app.state.console
    assert app.state.startup.ready
    link.unlink()
    link.symlink_to(real2)  # retargeted after the verification
    form = {"ai_provider": "openai", "ai_base_url": "", "ai_model": "saved-model", "ai_auto": False,
            "ai_summarize_repos": False, "ai_max_per_check": 10, "ai_max_items": 10, "ai_max_input": 60000,
            "ai_release_chars": 15000, "ai_api_key_action": "keep"}
    settings_page.save(console.settings, console.store, form, "zach")
    view = settings_page.view(console.settings, console.store)
    assert view["fields"]["ai_model"]["value"] == "saved-model" and view["fields"]["ai_model"]["saved"]
    assert console.settings.ai_model == "saved-model"
    assert (real1 / "settings.json").exists()
    assert os.listdir(real2) == []  # nothing lands in the new target


def test_r1_5_cli_uses_the_resolved_data_dir(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "datalink"
    link.symlink_to(real)
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(link))
    seen = []

    def fake_status(settings, store, args):
        seen.append((settings.data_dir, store.dir))
        return 0

    monkeypatch.setattr(cli, "cmd_status", fake_status)
    assert cli.main(["status", "--no-fetch"]) == 0
    resolved = Path(os.path.realpath(real))
    assert seen == [(resolved, resolved)]


# -- 6: a failed write never leaks its temp file's descriptor ----------------------------------------

def test_r1_6_atomic_write_closes_the_fd_when_fchmod_fails(settings, monkeypatch):
    store = Store(settings.data_dir)

    def failing_fchmod(fd, mode):
        raise OSError(errno.EPERM, "injected fchmod failure")

    monkeypatch.setattr(os, "fchmod", failing_fchmod)
    before = fd_count()
    for _ in range(50):
        with pytest.raises(OSError, match="injected"):
            store.write("state.json", {"built": {}})
    after = fd_count()
    monkeypatch.undo()
    assert after <= before, f"{after - before} descriptors leaked"
    assert [n for n in os.listdir(settings.data_dir) if n.startswith(".state.json.")] == []


# -- 7: new directories and files get their mode whatever the umask ---------------------------------

def test_r1_7_ensure_dir_and_open_file_under_a_restrictive_umask(settings, monkeypatch):
    # Root bypasses the permission checks, so opening a 0300 directory
    # wouldn't fail here: assert the mode each entry has when it is opened
    # and at the end instead of relying on an open failure.
    at_open = []
    real_open_dir = storage.open_dir

    def spy(path, label, dir_fd=None):
        at_open.append(stat.S_IMODE(os.lstat(path, dir_fd=dir_fd).st_mode))
        return real_open_dir(path, label, dir_fd=dir_fd)

    monkeypatch.setattr(storage, "open_dir", spy)
    base = settings.data_dir
    old = os.umask(0o477)
    try:
        fd = storage.ensure_dir(base, "newdir", "newdir/ in the data directory")
        try:
            ffd = storage.open_file("new.lock", os.O_RDWR, "new.lock", create=True, dir_fd=fd)
            os.close(ffd)
        finally:
            os.close(fd)
    finally:
        os.umask(old)
    assert at_open == [0o700]
    assert stat.S_IMODE(os.lstat(base / "newdir").st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(base / "newdir" / "new.lock").st_mode) == 0o600


# -- 8: the qualification socket forwarder's stop() ------------------------------------------------

def _sockfwd():
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO / "qualification"))
    try:
        from qualkit import sockfwd
    finally:
        sys.dont_write_bytecode = saved
    return sockfwd


def test_r1_8_stop_between_publishing_and_starting_a_thread(tmp_path, monkeypatch):
    sockfwd = _sockfwd()
    fwd = sockfwd.UnixForwarder(str(tmp_path / "fwd.sock"), str(tmp_path / "target.sock"))
    errors = []

    class Probe(threading.Thread):
        def start(self):
            # stop() at the instant between publishing and starting: possible
            # only while _spawn doesn't hold the lock across start().
            if not fwd._lock.locked():
                try:
                    fwd.stop(timeout=1)
                except Exception as exc:  # noqa: BLE001 - recorded
                    errors.append(exc)
            super().start()

    shim = types.SimpleNamespace(Thread=Probe, Event=threading.Event, Lock=threading.Lock)
    monkeypatch.setattr(sockfwd, "threading", shim)
    fwd._spawn(lambda: None, "probe")
    fwd.stop(timeout=5)
    assert errors == []
    assert fwd.alive() == 0


def test_r1_8_stop_tolerates_a_thread_that_never_started(tmp_path):
    sockfwd = _sockfwd()
    fwd = sockfwd.UnixForwarder(str(tmp_path / "fwd.sock"), str(tmp_path / "target.sock"))
    fwd._threads.append(threading.Thread(target=lambda: None))
    fwd.stop(timeout=1)  # no RuntimeError
    assert fwd.alive() == 0


# -- 9: the owner-audit test's partial clone runs no automatic maintenance --------------------------

def _children(trace, pc):
    events = [json.loads(line) for line in trace.read_text().splitlines() if line.strip()]
    sids = {e["sid"] for e in events if e.get("event") == "start" and str(pc) in " ".join(e.get("argv", []))
            and ({"fetch", "clone"} & set(e.get("argv", [])))}
    return [e.get("argv", []) for e in events if e.get("event") == "child_start" and e.get("sid") in sids]


def test_r1_9_partial_clone_setup_runs_no_auto_maintenance(tmp_path, monkeypatch):
    from test_owner_audit import Deployment, make_partial_clone

    deploy = Deployment(tmp_path, monkeypatch)
    trace = tmp_path / "trace2.json"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    pc = make_partial_clone(deploy)
    maintenance = [a for a in _children(trace, pc) if "maintenance" in a or "gc" in a]
    assert maintenance == []
    # The probe sees it when it does run: a plain fetch starts auto-maintenance.
    trace.unlink()
    import subprocess

    subprocess.run(["git", "-C", str(pc), "fetch", "-q", "origin"], check=True, capture_output=True)
    monkeypatch.delenv("GIT_TRACE2_EVENT")
    assert [a for a in _children(trace, pc) if "maintenance" in a or "gc" in a]
