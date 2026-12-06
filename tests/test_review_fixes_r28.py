"""Regression tests for the twenty-eighth review round's findings."""

import os
import signal
import threading
import time

import pytest
from conftest import FakeDocker

from controllerd import engine, notify, procs
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _kill(pidfile):
    if pidfile.exists():
        try:
            os.kill(int(pidfile.read_text()), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass


def _wait_for(pidfile):
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        time.sleep(0.05)
    raise AssertionError("no pid")


# 1. an interrupted command's detached pipe holders are stopped too
@pytest.mark.parametrize("runner", ["run", "stream"])
def test_interrupt_stops_detached_pipe_holder(tmp_path, runner):
    pidfile = tmp_path / "detached.pid"
    script = f"setsid sh -c 'echo $$ > {pidfile}; exec sleep 30' & sleep 30"

    def on_alarm(signum, frame):
        procs.deliver(KeyboardInterrupt())  # Ctrl-C, as cli's handler delivers it

    old = signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        with pytest.raises(KeyboardInterrupt):
            if runner == "run":
                procs.run(["sh", "-c", script], timeout=20)
            else:
                procs.stream(["sh", "-c", script], lambda _l: None)
        assert not procs._alive(_wait_for(pidfile))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        _kill(pidfile)


# 2. a build that never finished keeps the service stale, even without a record before
def test_incomplete_build_stays_stale(settings, checkout):
    class Partial(FakeDocker):
        def up_build(self, services, log, cancel=None):
            self.image_ids["app_c"] = "sha256:half-deployed"  # restarted, then compose failed
            return 1

    docker = Partial({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert not ops.build(ops.find("checkout"), ["app"])
    ops.repos(refresh=True)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]
    assert ops.store.built()["app"]["tree"] == "build-incomplete"  # not adopted by the fallback


# 3. a fetch failure on a feature branch is announced
def test_fetch_failure_off_default_is_announced(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    repo = {"path": "/opt/x", "name": "x", "state": engine.OFF_DEFAULT, "remote_head": "h", "behind": 0,
            "default_branch": "main", "blockers": ["fetch failed: boom"], "head": "a", "stale_services": [],
            "branch": "feature", "error": "fetch failed: boom"}
    sent = []
    assert notify.notify(settings, store, {"started_at": 1.0, "repos": [repo]}, lambda _l: None,
                         lambda u, c: sent.append(c)) == 1
    assert "fetch failed: boom" in sent[0]


# 4. a queued console rebuild that never launches is not "built"
def test_console_handoff_failure_is_not_built(settings, upstream, checkout):
    from controllerd.web import Console

    upstream.push("web/x", "x")

    class NoLaunch(FakeDocker):
        def run_detached(self, args, log):
            return 125

    docker = NoLaunch({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=ctx.cancel))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None), "cancel": procs.CancelToken()})()
    result = console.job_update_all(ctx)
    assert not result.ok and result.summary.startswith("0 of 1 repo(s) built") and "not started" in result.summary
