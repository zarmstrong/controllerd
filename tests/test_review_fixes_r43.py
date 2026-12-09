"""Regression tests for the forty-third review round's findings."""

import os
import time

from conftest import FakeDocker

from controllerd import engine
from controllerd import ops as ops_module
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.procs import Cancelled
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 3. a cancelled build still refreshes the dashboard row
def test_cancelled_build_refreshes_dashboard(settings, checkout):
    from controllerd.web import Console

    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = Console(settings, lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=ctx.cancel))

    class Ctx:
        def __init__(self):
            from controllerd.procs import CancelToken
            self.cancel, self.job, self.lines = CancelToken(), None, []

        def log(self, line):
            self.lines.append(line)

    ctx = Ctx()
    ops = console.ops_factory(ctx)
    ops.check(fetch=False)
    assert console.store.snapshot()["repos"][0]["state"] == engine.OK

    def cancelled_build(services, log, cancel=None):
        ctx.cancel.cancel()  # cancelled while compose runs
        raise Cancelled()

    docker.up_build = cancelled_build
    try:
        console.job_repo("build", str(checkout))(ctx)
    except Cancelled:
        pass
    assert console.store.snapshot()["repos"][0]["state"] == engine.REBUILD


# 3b. an exception escaping update_all still refreshes
def test_update_all_exception_refreshes(settings, checkout, monkeypatch):
    from controllerd.web import Console

    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = Console(settings, lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=ctx.cancel))
    refreshed = []
    monkeypatch.setattr(console, "_refresh", lambda ops, paths: refreshed.append(paths))

    class Ctx:
        def __init__(self):
            from controllerd.procs import CancelToken
            self.cancel, self.job = CancelToken(), None

        def log(self, line):
            pass

    def boom(self):
        # Part-way: an earlier repo's build had started (stage 3a: the
        # refresh follows the attempted-steps record, Ops.attempted).
        self._note_change(ops_module.BUILD, "started `docker compose build --no-cache` for app")
        raise RuntimeError("docker went away")

    monkeypatch.setattr(Ops, "update_all", boom)
    try:
        console.job_update_all(Ctx())
    except RuntimeError:
        pass
    assert refreshed

    # Before any step: nothing changed, so no refresh (stage 3a round 12).
    refreshed.clear()

    def early(self):
        raise RuntimeError("docker went away")

    monkeypatch.setattr(Ops, "update_all", early)
    try:
        console.job_update_all(Ctx())
    except RuntimeError:
        pass
    assert refreshed == []
