"""Regression tests for the forty-third review round's findings."""

import os
import time

from conftest import FakeDocker

from controllerd import engine
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.procs import Cancelled
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. an included project's .env is read from its project_directory
def test_include_project_directory_env_is_watched(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    (tmp_path / "parts").mkdir()
    (tmp_path / "shared").mkdir()
    (tmp_path / "parts" / "service.yaml").write_text("services: {}\n")
    (tmp_path / "docker-compose.yml").write_text(
        "include:\n"
        "  - path: parts/service.yaml\n"
        "    project_directory: shared\n"
    )
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "shared" / ".env")) in files


# 2. a config symlink retargeted at an older file counts as a change
def test_config_symlink_retarget_detected(settings, checkout, tmp_path):
    old = tmp_path / "old.env"
    new = tmp_path / "new.env"
    old.write_text("A=1\n")
    new.write_text("A=2\n")
    past = time.time() - 3600
    for f in (old, new):
        os.utime(f, (past, past))
    link = tmp_path / ".env"
    os.symlink(old, link)

    class Watched(FakeDocker):
        def config_files(self):
            return [str(link)]

    docker = Watched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    before = ops._config_state()
    started = time.time()
    tmp = tmp_path / ".env.tmp"
    os.symlink(new, tmp)
    os.rename(tmp, link)  # atomic retarget, as deploy tools do
    assert ops._config_changed_since(started, before)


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
        raise RuntimeError("docker went away")

    monkeypatch.setattr(Ops, "update_all", boom)
    try:
        console.job_update_all(Ctx())
    except RuntimeError:
        pass
    assert refreshed
