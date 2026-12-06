"""Regression tests for the sixteenth review round's findings."""

import json
import subprocess

import pytest
from conftest import FakeDocker, git

from controllerd import ops as ops_mod
from controllerd.dockerctl import Docker
from controllerd.dockerignore import DockerIgnore
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a switch and its upstream setup share one time budget
def test_switch_sequence_shares_one_budget(settings, docker_for, checkout, monkeypatch):
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "branch", "-q", "-D", "main")
    monkeypatch.setattr(ops_mod, "MUTATE_TIMEOUT", 7)
    timeouts = []
    real_out = Git.out

    def out(self, *args, timeout=None, cancellable=True):
        if not cancellable:
            timeouts.append(timeout)
        return real_out(self, *args, timeout=timeout, cancellable=cancellable)

    monkeypatch.setattr(Git, "out", out)
    ops, _ = make_ops(settings, docker_for())
    assert ops.switch(ops.find("checkout"))
    # switch + config reads/writes, then the fast-forward has its own budget
    sequence = timeouts[:4]
    assert len(sequence) == 4 and all(t is not None and t <= 7 for t in sequence)
    assert sequence == sorted(sequence, reverse=True)


# 2. the service-level platform is part of the build settings
def test_platform_changes_config_hash(monkeypatch):
    def hash_for(platform):
        cfg = {"services": {"app": {"platform": platform, "build": {"context": "/opt/x"}}}}
        d = Docker("/tmp")
        monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
        return d.compose_services()["app"]["config_hash"]

    assert hash_for("linux/amd64") != hash_for("linux/arm64")


# 4. POSIX classes mean what they mean in Go
@pytest.mark.parametrize("pattern,path,excluded", [
    ("[[:digit:]]*.txt", "1.txt", True),
    ("[[:digit:]]*.txt", "d]config.txt", False),
    ("[[:digit:]]*.txt", "a.txt", False),
    ("[^[:alpha:]]x", "1x", True),
    ("[^[:alpha:]]x", "ax", False),
    ("[[:upper:][:digit:]]", "Q", True),
    ("[]a]", "]", True),
])
def test_posix_classes(pattern, path, excluded):
    assert DockerIgnore([pattern]).excluded(path) is excluded
