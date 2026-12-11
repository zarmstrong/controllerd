"""Regression tests for the sixth review round's findings."""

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
from controllerd.dockerctl import Docker
from controllerd.dockerignore import DockerIgnore
from controllerd.gitrepo import Git
from controllerd.ops import ActionError, Ops
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _alive(pid):
    return subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode == 0


def _slow_remote(checkout, tmp_path, pidfile):
    slow = tmp_path / "slow.sh"
    slow.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 60\n")
    slow.chmod(0o755)
    git(checkout, "remote", "set-url", "origin", f"ext::{slow}")
    git(checkout, "config", "protocol.ext.allow", "always")


# 1. a shutdown request from a signal handler never takes the job lock
def test_shutdown_request_while_job_lock_is_held(settings):
    from controllerd.web import Console

    console = Console(settings)
    console.install_shutdown_watcher()
    started = threading.Event()

    def fn(ctx):
        started.set()
        while True:
            ctx.cancel.check()
            time.sleep(0.05)

    job = console.jobs.submit("build", "t", "u", fn)
    started.wait(5)
    with console.jobs._lock:  # what a signal arriving inside submit() would see
        t0 = time.monotonic()
        console.request_shutdown()
        assert time.monotonic() - t0 < 0.5
    for _ in range(100):
        if console.jobs.get(job.id).status != "running":
            break
        time.sleep(0.05)
    assert console.jobs.get(job.id).status == "cancelled"


# 2. SIGTERM during a parallel check stops the fetches
CHECK_SCRIPT = """
import signal, sys
from controllerd import cli
from controllerd.config import Settings
from controllerd.ops import Ops
from controllerd.store import Store

checkout, data = sys.argv[1], sys.argv[2]

class Docker:
    cancel = None
    def binding_facts(self):  # stage 3c: the target adopted below
        return {"daemon": "d", "project": "p", "environment": {}, "service_env_files": [], "containers": [],
                "remote": ""}
    def compose_services(self):
        return {"app": {"build": {"context": checkout + "/app", "dockerfile": "Dockerfile", "extra_contexts": []}, "depends_on": []}}
    def build_services(self, services=None):
        services = services or self.compose_services()
        return {n: s["build"] for n, s in services.items() if s["build"]}
    def running(self):
        return {"app": "app_c"}
    def images(self, containers):
        return {c: ("sha256:x", 0.0) for c in containers}

signal.signal(signal.SIGTERM, cli._on_sigterm)
settings = Settings.from_env()
store = Store(settings.data_dir)
# Stage 3c: a check fetches only once the target is adopted (binding.py's
# real adopt path, against this Docker).
import os
from controllerd import binding
os.makedirs(settings.compose_dir, exist_ok=True)
with open(os.path.join(settings.compose_dir, "compose.yaml"), "w") as fh:
    fh.write("services: {}\\n")
binding.apply(store, binding.plan(settings, store, Docker()))
Ops(settings, store, print, docker=Docker()).check(fetch=True)
"""


def test_sigterm_during_parallel_check_stops_fetches(checkout, tmp_path):
    pidfile = tmp_path / "fetch.pid"
    _slow_remote(checkout, tmp_path, pidfile)
    env = {**os.environ, "PYTHONPATH": SRC, "CONTROLLERD_DATA_DIR": str(tmp_path / "data"),
           "CONTROLLERD_REPO_ROOT": str(tmp_path), "CONTROLLERD_FETCH_TIMEOUT": "120"}
    proc = subprocess.Popen([sys.executable, "-c", CHECK_SCRIPT, str(checkout), str(tmp_path / "data")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.05)
        helper = int(pidfile.read_text())
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        assert time.monotonic() - t0 < 15
    finally:
        if proc.poll() is None:
            proc.kill()
    deadline = time.monotonic() + 5
    while _alive(helper) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(helper)


# 3. read-only git and compose calls honor cancellation; checkout changes don't start once cancelled
def test_reads_honor_cancel_and_mutations_check_first(checkout, tmp_path):
    token = CancelToken()
    token.cancel()
    with pytest.raises(Cancelled):
        Git(str(checkout), cancel=token).out("status")
    with pytest.raises(Cancelled):
        Git(str(checkout), cancel=token).mutate("switch", "-c", "x")
    assert git(checkout, "branch", "--show-current") == "main"
    d = Docker(str(tmp_path))
    d.cancel = token
    with pytest.raises(Cancelled):
        d._compose("version")


def test_ops_wires_its_token_into_docker(settings, docker_for):
    token = CancelToken()
    docker = docker_for()
    make_ops(settings, docker, cancel=token)
    assert docker.cancel is token


# 4. <Dockerfile>.dockerignore takes precedence
def test_dockerfile_specific_ignore_wins(settings, checkout):
    commit(checkout, "app/.dockerignore", "generated/\n")
    commit(checkout, "app/Dockerfile.dockerignore", "*.log\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    (checkout / "app" / "generated").mkdir()
    (checkout / "app" / "generated" / "a.js").write_text("v1\n")
    assert ops.build(ops.find("checkout"))
    (checkout / "app" / "generated" / "a.js").write_text("v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 5. a nested additional context is sent whole, whatever the context's .dockerignore says
def test_nested_additional_context_counts_despite_root_ignore(settings, checkout):
    commit(checkout, ".dockerignore", "web/\n")
    docker = FakeDocker({"app": {"context": str(checkout), "dockerfile": "app/Dockerfile",
                                 "extra_contexts": [str(checkout / "web")]}})
    ops, _ = make_ops(settings, docker)
    (checkout / "web" / "asset.css").write_text("v1\n")
    assert ops.build(ops.find("checkout"))
    (checkout / "web" / "asset.css").write_text("v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. an untracked Dockerfile outside the context is fingerprinted
def test_untracked_external_dockerfile_is_fingerprinted(settings, checkout):
    df = checkout / "docker" / "app.Dockerfile"
    df.parent.mkdir()
    df.write_text("FROM scratch\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": str(df)}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    df.write_text("FROM scratch\nLABEL x=1\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 7. character classes keep their meaning; "**.log" matches like moby's matcher
def test_dockerignore_classes_and_double_star():
    ig = DockerIgnore(["[^a]*.txt"])
    assert not ig.excluded("a.txt") and ig.excluded("b.txt")
    # moby treats a leading "**" as a plain suffix match (patternmatcher suffixMatch)
    assert DockerIgnore(["**.log"]).excluded("a.log")
    assert DockerIgnore(["**.log"]).excluded("sub/a.log")


# 8. missing image metadata is not "up to date"
def test_uninspectable_image_is_stale(settings, checkout):
    class NoTimes(FakeDocker):
        def images(self, containers):
            return {}

    docker = NoTimes({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_dirty_inputs_without_commits_are_stale(settings, checkout):
    built_at = time.time()
    time.sleep(1.1)
    (checkout / "fresh").mkdir()
    (checkout / "fresh" / "Dockerfile").write_text("FROM scratch\n")  # never committed, newer than the image
    docker = FakeDocker({"fresh": {"context": str(checkout / "fresh"), "dockerfile": "Dockerfile"}},
                        created={"fresh_c": built_at})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["fresh"]


# 9. remote additional contexts block automatic builds
def test_remote_additional_context_blocks(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                 "remote_contexts": ["https://github.com/example/other.git"]}})
    ops, _ = make_ops(settings, docker)
    st = ops.status(ops.find("checkout"), fetch=False)
    assert any("remote context" in b for b in st.blockers)
    with pytest.raises(ActionError, match="outside the checkout"):
        ops.build(ops.find("checkout"))


def test_parser_reports_remote_additional_contexts(monkeypatch):
    import json

    cfg = {"services": {"app": {"build": {"context": "/opt/x", "additional_contexts": {
        "a": "https://github.com/example/other.git", "b": "docker-image://alpine:3", "c": "git@github.com:x/y.git"}}}}}
    d = Docker("/tmp")
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    assert d.compose_services()["app"]["build"]["remote_contexts"] == [
        "https://github.com/example/other.git", "git@github.com:x/y.git"]
