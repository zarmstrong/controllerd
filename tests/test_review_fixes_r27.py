"""Regression tests for the twenty-seventh review round's findings."""

import os
import signal
import subprocess
import time

from conftest import FakeDocker, commit, git

from controllerd import procs
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a running dependency that compose built but didn't recreate gets no record
def test_not_recreated_dependency_is_not_recorded(settings, checkout):
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "service_contexts": ["base"]},
         "base": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
    )
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    built = ops.store.built()
    assert "app" in built and "base" not in built  # base_c still runs its old image


# 2. a transient Dockerfile-specific ignore file next to an outside Dockerfile
def test_transient_dockerfile_ignore_file_is_caught(settings, checkout):
    commit(checkout, "docker/app.Dockerfile", "FROM scratch\nCOPY . /\n")

    class Transient(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            ignore = checkout / "docker" / "app.Dockerfile.dockerignore"
            ignore.write_text("secret.txt\n")  # changes what docker sends ...
            ignore.unlink()  # ... and is gone before the record
            return super().up_build(services, log, cancel)

    docker = Transient({"app": {"context": str(checkout / "app"),
                                "dockerfile": str(checkout / "docker" / "app.Dockerfile")}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == "changed-during-build"


# 3. a detached child that holds the pipes is stopped, not left running
def test_detached_pipe_holder_is_stopped(tmp_path):
    pidfile = tmp_path / "detached.pid"
    script = f"setsid sh -c 'echo $$ > {pidfile}; exec sleep 30' & echo done"
    try:
        res = procs.run(["sh", "-c", script], timeout=20)
        assert res.returncode == 0
        pid = int(pidfile.read_text())
        assert not procs._alive(pid)
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_detached_pipe_holder_of_a_stream_is_stopped(tmp_path):
    pidfile = tmp_path / "detached.pid"
    script = f"setsid sh -c 'echo $$ > {pidfile}; exec sleep 30' & echo built"
    try:
        assert procs.stream(["sh", "-c", script], lambda _l: None) == 0
        assert not procs._alive(int(pidfile.read_text()))
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
