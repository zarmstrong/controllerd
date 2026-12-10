"""Regression tests for the fourteenth review round's findings."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import engine, procs
from controllerd.config import _load_env_file
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. uncommitted CRLF vs LF edits differ, without any .gitattributes
def test_crlf_vs_lf_uncommitted_edit_is_stale(settings, docker_for, checkout):
    commit(checkout, "app/run.sh", "#!/bin/sh\necho one\n")
    script = checkout / "app" / "run.sh"
    script.write_bytes(b"#!/bin/sh\r\necho two\r\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    script.write_bytes(b"#!/bin/sh\necho two\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_distinct_invalid_utf8_edits_differ(settings, docker_for, checkout):
    commit(checkout, "app/data.bin.txt", "x\n")
    f = checkout / "app" / "data.bin.txt"
    f.write_bytes(b"\xff\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    f.write_bytes(b"\xfe\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. a named context's self-excluding ignore file is an input
def test_named_context_ignore_file_change_is_stale(settings, checkout):
    commit(checkout, "web/asset.txt", "asset\n")
    ign = checkout / "web" / ".dockerignore"
    ign.write_text(".dockerignore\nasset.txt\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                 "extra_contexts": [str(checkout / "web")]}})
    ops, _ = make_ops(settings, docker)
    assert "web/.dockerignore" in ops.find("checkout").services[0].paths
    assert ops.build(ops.find("checkout"))
    ign.write_text(".dockerignore\n")  # asset.txt is sent now
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 3. environment-backed secrets also force a no-cache build
def test_env_secret_services_build_without_cache(settings, checkout, monkeypatch):
    cfg = {"services": {"app": {"build": {"context": str(checkout / "app"), "secrets": ["tok"]}}},
           "secrets": {"tok": {"environment": "TOKEN"}}}
    d = Docker("/tmp")
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    assert d.compose_services()["app"]["build"]["secret_envs"] == ["TOKEN"]
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "secret_envs": ["TOKEN"]}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    assert docker.no_cache_builds == [["app"]]


# 4. an interrupted protected command keeps its overall deadline
def test_protected_interrupt_keeps_deadline():
    t0 = time.monotonic()
    real_communicate = subprocess.Popen.communicate
    real_first_wait = procs._communicate
    calls = []

    def first_wait(proc, timeout, partial, *rest):
        calls.append(timeout)
        time.sleep(0.6)
        raise KeyboardInterrupt  # the interrupt, 0.6s into a 1s budget

    def communicate(self, input=None, timeout=None):
        calls.append(timeout)  # the protected wait for the command to finish
        return real_communicate(self, input, timeout)

    procs._communicate = first_wait
    subprocess.Popen.communicate = communicate
    try:
        with pytest.raises(KeyboardInterrupt):
            procs.run(["sleep", "5"], timeout=1.0, protect=True)
    finally:
        subprocess.Popen.communicate = real_communicate
        procs._communicate = real_first_wait
    assert calls[1] is not None and calls[1] <= 0.5
    assert time.monotonic() - t0 < 2.5


# 5. the post-action refresh keeps the remote's reported default
def test_refresh_after_switch_uses_remote_default(settings, tmp_path):
    from controllerd.web import Console

    up = Upstream(tmp_path / "up1", branch="master")
    co = up.clone(tmp_path / "co")
    git(co, "checkout", "-q", "-b", "feature")
    git(up.seed, "checkout", "-q", "-b", "main")
    commit(up.seed, "app/new", "on main")
    git(up.seed, "push", "-q", "origin", "main")
    git(up.bare, "symbolic-ref", "HEAD", "refs/heads/main")
    docker = FakeDocker({"app": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None)})()
    ops = console.ops_factory(ctx)
    ops.check(fetch=False)
    assert ops.switch(ops.find("co"))
    console._refresh(ops, {str(co)})
    row = console.store.snapshot()["repos"][0]
    assert row["default_branch"] == "main" and row["state"] == engine.OK


# 6. nested interpolation
def test_nested_env_interpolation(tmp_path, monkeypatch):
    monkeypatch.delenv("CHECK_SECONDS", raising=False)
    monkeypatch.delenv("DEFAULT_SECONDS", raising=False)
    env = tmp_path / ".env"
    env.write_text("A=${CHECK_SECONDS:-${DEFAULT_SECONDS:-3600}}\nB=${UNSET_X:-a${A}b}\nC=${UNTERMINATED\n")
    assert _load_env_file(env) == {"A": "3600", "B": "a3600b", "C": "${UNTERMINATED"}
