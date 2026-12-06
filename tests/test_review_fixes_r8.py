"""Regression tests for the eighth review round's findings."""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import engine, procs
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _alive(pid):
    return subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0


# 1. a signal arriving while a child starts is raised once cleanup is armed
def test_signal_during_start_is_deferred_until_cleanup_is_armed(tmp_path):
    real_popen = subprocess.Popen
    started = []

    class SignalOnStart(real_popen):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            started.append(self.pid)
            # The worst moment: the child exists, nothing would stop it yet.
            procs.deliver(SystemExit(143))

    subprocess.Popen = SignalOnStart
    try:
        with pytest.raises(SystemExit):
            procs.run(["sleep", "60"])
    finally:
        subprocess.Popen = real_popen
    pid = started[0]
    deadline = time.monotonic() + 15
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)


def test_deliver_raises_immediately_outside_start():
    with pytest.raises(KeyboardInterrupt):
        procs.deliver(KeyboardInterrupt())


# 2. a single-branch clone can switch to the default branch it discovered
def test_single_branch_clone_can_switch(settings, tmp_path):
    up = Upstream(tmp_path / "up1")
    git(up.seed, "checkout", "-q", "-b", "feature")
    commit(up.seed, "app/f", "f")
    git(up.seed, "push", "-q", "origin", "feature")
    git(up.seed, "checkout", "-q", "main")
    co = tmp_path / "single"
    subprocess.run(["git", "clone", "-q", "--single-branch", "--branch", "feature", str(up.bare), str(co)], check=True)
    head = up.push("app/new", "new on main")
    docker = FakeDocker({"app": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.switch(ops.find("single"))
    assert git(co, "branch", "--show-current") == "main"
    assert git(co, "rev-parse", "HEAD") == head
    assert git(co, "rev-parse", "--abbrev-ref", "main@{upstream}") == "origin/main"


# 3. an untracked .dockerignore that ignores itself is still an input
def test_self_ignoring_untracked_dockerignore_counts(settings, docker_for, checkout):
    ign = checkout / "app" / ".dockerignore"
    ign.write_text(".dockerignore\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    ign.write_text(".dockerignore\nDockerfile\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4/9. a directory sent both as the context and as a named context counts both ways
def test_context_reused_as_named_context(settings, checkout):
    commit(checkout, "app/Dockerfile.dockerignore", "generated.txt\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                 "extra_contexts": [str(checkout / "app")]}})
    gen = checkout / "app" / "generated.txt"
    gen.write_text("v1\n")
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    gen.write_text("v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_named_context_applies_its_own_dockerignore(settings, checkout):
    commit(checkout, "web/.dockerignore", "*.log\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                 "extra_contexts": [str(checkout / "web")]}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    (checkout / "web" / "build.log").write_text("noise\n")
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK


# 5. files inside an untracked nested checkout are hashed
def test_nested_untracked_checkout_contents_count(settings, docker_for, checkout):
    nested = checkout / "app" / "vendor-lib"
    nested.mkdir()
    git(nested, "init", "-q")
    (nested / "lib.py").write_text("v1\n")
    g = Git(str(checkout))
    assert "app/vendor-lib/lib.py" in g.context_files(["app"])
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (nested / "lib.py").write_text("v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. the post-action refresh honors cancellation
def test_refresh_after_action_honors_cancel(settings, docker_for, checkout):
    from controllerd.web import Console

    token = CancelToken()
    docker = docker_for()
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=token))
    ops = console.ops_factory(type("Ctx", (), {"log": staticmethod(lambda _l: None)})())
    ops.check(fetch=False)
    token.cancel()
    with pytest.raises(Cancelled):
        console._refresh(ops, {str(checkout)})


# 7. hashing a large file stops when the job is cancelled
def test_hashing_checks_cancel(checkout):
    big = checkout / "app" / "big.bin"
    big.write_bytes(os.urandom(4 << 20))
    token = CancelToken()
    g = Git(str(checkout), cancel=token)
    g.zlist("ls-files", "-z")  # warm up before cancelling
    token.cancel()
    with pytest.raises(Cancelled):
        g.tree_fingerprint(["app"])


# 8. file names with CR or non-UTF-8 bytes survive
@pytest.mark.parametrize("name", [b"carriage\rreturn.txt", b"latin1-\xe9.txt"])
def test_unusual_file_names_are_hashed(settings, docker_for, checkout, name):
    path = os.path.join(os.fsencode(str(checkout / "app")), name)
    with open(path, "wb") as fh:
        fh.write(b"v1\n")
    g = Git(str(checkout))
    assert os.fsdecode(b"app/" + name) in g.context_files(["app"])
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    with open(path, "wb") as fh:
        fh.write(b"v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]
