"""Regression tests for the fifty-third review round's findings."""

import pytest
from conftest import FakeDocker, commit, git

from controllerd import cli, engine
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


# 1. a clean switch after HEAD was read, before docker runs, stops the build
def test_switch_while_build_is_prepared(settings, checkout, monkeypatch):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    approved = git(checkout, "rev-parse", "HEAD").strip()
    real = ops.store.set_builds
    done = []

    def switching(records):
        real(records)
        if not done:  # the incomplete markers are written: switch now
            done.append(1)
            git(checkout, "switch", "-q", "-c", "feature")
            commit(checkout, "app/feature.py", "f\n")

    monkeypatch.setattr(ops.store, "set_builds", switching)
    with pytest.raises(ActionError, match="moved off"):
        ops.build(repo, ["app"], require_clean=True, expect_head=approved)
    assert docker.builds == []


# 2. after update-all, rows of repos that left management are dropped
def test_refresh_all_drops_vanished_repo(settings, checkout):
    services = {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}}
    docker = FakeDocker(services)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    ops.check(fetch=False)
    assert [r["path"] for r in ops.store.snapshot()["repos"]] == [str(checkout)]
    docker.running_map.clear()  # its service stopped meanwhile
    ops.refresh_snapshot(None)
    assert ops.store.snapshot()["repos"] == []


# 3. an update that pulls without rebuilding isn't reported as built
def test_update_all_reports_pull_without_build(settings, upstream, checkout):
    upstream.push("docs/notes.md", "outside every build input\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    assert ops.build(ops.find("checkout"), ["app"])
    docker.builds.clear()
    results = dict(ops.update_all())
    assert results[engine_name(ops)] == "pulled; nothing to rebuild"
    assert docker.builds == []


def engine_name(ops):
    return ops.repos()[0].name


def test_console_summary_counts_pulls(settings, upstream, checkout):
    from controllerd.web import Console

    upstream.push("docs/notes.md", "outside every build input\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = Console(settings, lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=ctx.cancel))

    class Ctx:
        def __init__(self):
            from controllerd.procs import CancelToken
            self.cancel, self.job = CancelToken(), None

        def log(self, line):
            pass

    Ops(settings, console.store, lambda _l: None, docker=docker).build(
        Ops(settings, console.store, lambda _l: None, docker=docker).find("checkout"), ["app"])
    result = console.job_update_all(Ctx())
    assert result.ok and "0 of 1 repo(s) built, 1 pulled with nothing to rebuild" in result.summary
