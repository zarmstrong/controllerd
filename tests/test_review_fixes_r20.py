"""Regression tests for the twentieth review round's findings."""

import json
import os
import subprocess
import time

from conftest import FakeDocker

from controllerd import dockerctl, jobs, procs
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. the helper launch is bounded inside shutdown's wait
def test_helper_launch_finishes_within_shutdown_wait(monkeypatch):
    timeouts = []
    monkeypatch.setattr(procs, "run", lambda cmd, timeout=None, **kw: (
        timeouts.append(timeout), subprocess.CompletedProcess(cmd, 0, "id\n", ""))[1])
    Docker("/tmp").run_detached(["img"], lambda _l: None)
    assert timeouts and timeouts[0] + procs.GRACE < jobs.SHUTDOWN_WAIT


# 2. a fetch failure in the action itself survives the dashboard refresh
def test_refresh_keeps_fetch_failure_from_this_action(settings, docker_for, checkout):
    from controllerd.web import Console

    docker = docker_for()
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None)})()
    console.ops_factory(ctx).check(fetch=True)  # healthy snapshot
    assert not console.store.snapshot()["repos"][0]["error"]
    subprocess.run(["git", "-C", str(checkout), "remote", "set-url", "origin", "/nonexistent/repo.git"], check=True)
    ops = console.ops_factory(ctx)
    st = ops.status(ops.find("checkout"), fetch=True)  # the action's own fetch fails
    assert st.error.startswith("fetch failed")
    console._refresh(ops, {str(checkout)})
    row = console.store.snapshot()["repos"][0]
    assert row["error"].startswith("fetch failed") and not row["auto"]


# 3. an input edited and restored during the build makes the record unusable
def test_edit_and_undo_during_build_is_stale(settings, checkout):
    target = checkout / "app" / "main.py"
    target.write_text("A\n")

    class Undoing(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            target.write_text("B\n")  # docker reads B ...
            target.write_text("A\n")  # ... then the editor undoes it
            return super().up_build(services, log, cancel)

    docker = Undoing({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == "changed-during-build"
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. DOCKER_DEFAULT_PLATFORM shapes builds without a platform
def test_default_platform_env_changes_config_hash(monkeypatch):
    cfg = {"services": {"app": {"build": {"context": "/opt/x"}}}}

    def hash_with(value):
        if value is None:
            monkeypatch.delenv("DOCKER_DEFAULT_PLATFORM", raising=False)
        else:
            monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", value)
        d = Docker("/tmp")
        monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
        return d.compose_services()["app"]["config_hash"]

    unset = hash_with(None)
    assert hash_with("linux/arm64") != hash_with("linux/amd64")
    assert hash_with("") == unset  # unset keeps earlier records valid
