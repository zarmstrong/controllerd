"""Regression tests for the twenty-sixth review round's findings."""

import os
import signal
import time

import pytest
from conftest import FakeDocker

from controllerd import procs
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


@pytest.fixture
def detached(tmp_path):
    """A pidfile for a setsid'd child; the child is killed by pid afterwards."""
    pidfile = tmp_path / "detached.pid"
    yield pidfile
    if pidfile.exists():
        try:
            os.kill(int(pidfile.read_text()), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass


# 1. a child that left the process group but kept the pipes can't hang a run
def test_timeout_with_detached_child_returns(detached):
    script = f"setsid sh -c 'echo $$ > {detached}; exec sleep 30' & sleep 10"
    started = time.monotonic()
    res = procs.run(["sh", "-c", script], timeout=0.5)
    assert res.returncode == 124 and time.monotonic() - started < 0.5 + procs.DRAIN + 3


def test_finished_command_with_detached_child_returns(detached):
    script = f"setsid sh -c 'echo $$ > {detached}; exec sleep 30' & echo done"
    started = time.monotonic()
    res = procs.run(["sh", "-c", script], timeout=20)
    assert res.returncode == 0 and res.stdout == "done\n"
    assert time.monotonic() - started < procs.DRAIN + 3


def test_stream_with_detached_child_returns(detached):
    lines = []
    script = f"setsid sh -c 'echo $$ > {detached}; exec sleep 30' & echo built"
    started = time.monotonic()
    assert procs.stream(["sh", "-c", script], lines.append) == 0
    assert lines == ["built"] and time.monotonic() - started < procs.DRAIN + 3


def test_stream_keeps_text_mode_line_endings():
    lines = []
    procs.stream(["sh", "-c", "printf 'a\\r\\nb\\rc\\nlast \\303\\251'"], lines.append)
    assert lines == ["a", "b", "c", "last é"]


# 2. a running dependency rebuilt along gets a record, kept stale if it moved
def test_running_dependency_changed_during_build_stays_stale(settings, checkout):
    dep_file = checkout / "web" / "Dockerfile"

    class Editing(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            with open(dep_file, "a") as fh:
                fh.write("# saved while docker reads the dependency\n")
            self.image_ids["dep_c"] = "sha256:dep-rebuilt"  # compose recreated it
            return super().up_build(services, log, cancel)

    docker = Editing(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        deps={"app": ["dep"]},
    )
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["dep"]["tree"] == "changed-during-build"
    ops.repos(refresh=True)  # as the post-action refresh does: dep_c's new image
    assert "dep" in ops.status(ops.find("checkout"), fetch=False).stale_services


# 3. unrelated activity at the repo root doesn't invalidate a subdirectory build
def test_root_activity_during_build_is_not_a_change(settings, checkout):
    class RootNoise(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            (checkout / "notes.tmp").write_text("x")
            (checkout / "notes.tmp").unlink()
            return super().up_build(services, log, cancel)

    docker = RootNoise({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] != "changed-during-build"
