"""Regression tests for the tenth review round's findings."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine
from controllerd.config import Settings
from controllerd.jobs import JobManager
from controllerd.ops import Ops
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def _wait_file(path, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path} never written")


# 1. a second interrupt can't cut cleanup short
SECOND_SIGNAL = """
import signal, sys
from controllerd import cli, procs
procs.stop_group.__defaults__ = (2.0, False)  # short grace for the test
signal.signal(signal.SIGTERM, cli._on_sigterm)
procs.run(["sh", "-c", "trap '' TERM; echo $$ > " + sys.argv[1] + "; while :; do sleep 0.1; done"])
"""


def test_second_signal_does_not_abort_cleanup(tmp_path):
    pidfile = tmp_path / "pid"
    proc = subprocess.Popen([sys.executable, "-c", SECOND_SIGNAL, str(pidfile)], env={**os.environ, "PYTHONPATH": SRC})
    child = int(_wait_file(pidfile))
    proc.send_signal(signal.SIGTERM)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)  # impatient second Ctrl-C/SIGTERM during the grace period
    proc.wait(timeout=20)
    time.sleep(0.3)
    assert not _alive(child), "command survived its CLI"


# 2. a protected command's background children are stopped afterwards
PROTECTED = """
import signal, sys
from controllerd import cli
from controllerd.gitrepo import Git
signal.signal(signal.SIGTERM, cli._on_sigterm)
repo, started, bg = sys.argv[1:4]
hook = f"!touch {started}; (sh -c 'echo $$ > {bg}; exec sleep 60' >/dev/null 2>&1 &); sleep 1"
Git(repo).mutate("-c", "alias.slow=" + hook, "slow")
"""


def test_protected_command_leaves_no_background_children(checkout, tmp_path):
    started, bgfile = tmp_path / "started", tmp_path / "bg"
    proc = subprocess.Popen([sys.executable, "-c", PROTECTED, str(checkout), str(started), str(bgfile)],
                            env={**os.environ, "PYTHONPATH": SRC})
    for _ in range(100):
        if started.exists():
            break
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=30)
    bg = int(_wait_file(bgfile))
    deadline = time.monotonic() + 15
    while _alive(bg) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(bg)


# 3. discovery stops when cancelled
def test_discovery_honors_cancel(settings, docker_for):
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        engine.discover(docker_for(), str(settings.repo_root), cancel=token)


# 4. a stalled log write doesn't delay cancellation
def test_cancel_current_is_not_blocked_by_logging(settings):
    jobs = JobManager(Store(settings.data_dir))
    started = threading.Event()

    def fn(ctx):
        started.set()
        while True:
            ctx.cancel.check()
            time.sleep(0.05)

    jobs.submit("build", "t", "u", fn)
    started.wait(5)
    ctx = jobs._current
    ctx.log = lambda _line: time.sleep(10)  # disk stalled
    t0 = time.monotonic()
    jobs.cancel_current("shutting down", close=True)
    assert time.monotonic() - t0 < 1 and ctx.cancel.cancelled


# 5. permission changes to tracked inputs count
def test_tracked_mode_change_is_stale(settings, docker_for, checkout):
    commit(checkout, "app/config.ini", "x\n")
    (checkout / "app" / "config.ini").chmod(0o644)
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "config.ini").chmod(0o600)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. retargeting a link further down a symlink chain counts
def test_symlink_chain_retarget_is_stale(settings, checkout):
    commit(checkout, "docker/v1", "FROM scratch\n")
    commit(checkout, "docker/v2", "FROM scratch\nLABEL v=2\n")
    os.symlink("selector", checkout / "docker" / "current")
    os.symlink("v1", checkout / "docker" / "selector")
    git(checkout, "add", "docker/current", "docker/selector")
    git(checkout, "commit", "-q", "-m", "links")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": str(checkout / "docker" / "current")}})
    ops, _ = make_ops(settings, docker)
    paths = ops.find("checkout").services[0].paths
    assert "docker/current" in paths and "docker/selector" in paths
    assert ops.build(ops.find("checkout"))
    (checkout / "docker" / "selector").unlink()
    os.symlink("v2", checkout / "docker" / "selector")
    git(checkout, "add", "docker/selector")
    git(checkout, "commit", "-q", "-m", "selector -> v2")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 7. a negative refspec excluding main doesn't leave main stale
def test_negative_refspec_still_fetches_main(settings, docker_for, upstream, checkout):
    git(checkout, "config", "--add", "remote.origin.fetch", "^refs/heads/main")
    upstream.push("app/new", "new")
    ops, _ = make_ops(settings, docker_for())
    st = ops.status(ops.find("checkout"))
    assert st.behind == 1 and not st.error


# 8. the post-action refresh drops repos that left management
def test_refresh_drops_repos_that_disappeared(settings, docker_for, checkout):
    from controllerd.web import Console

    docker = docker_for()
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None)})()
    console.ops_factory(ctx).check(fetch=False)
    assert [r["path"] for r in console.store.snapshot()["repos"]] == [str(checkout)]
    docker.running_map = {}  # its services stopped / moved during the action
    console._refresh(console.ops_factory(ctx), {str(checkout)})
    assert console.store.snapshot()["repos"] == []


# 9. the host CLI reads .env like compose does; the environment wins
def test_settings_read_env_file(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment\nCONTROLLERD_DISCORD_WEBHOOK_URL="https://discord.invalid/hook"\n'
                   "export CONTROLLERD_CHECK_INTERVAL=600\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env))
    monkeypatch.delenv("CONTROLLERD_DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("CONTROLLERD_CHECK_INTERVAL", raising=False)
    s = Settings.from_env()
    assert s.discord_webhook_url == "https://discord.invalid/hook" and s.check_interval == 600
    monkeypatch.setenv("CONTROLLERD_CHECK_INTERVAL", "60")
    assert Settings.from_env().check_interval == 60
