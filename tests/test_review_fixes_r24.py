"""Regression tests for the twenty-fourth review round's findings."""

import os
import subprocess
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import dockerctl, ops as ops_mod
from controllerd.dockerctl import Docker
from controllerd.gitrepo import Git
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a deleted assume-unchanged file is a change (only skip-worktree may be absent)
def test_deleted_assume_unchanged_file_is_a_change(checkout):
    git(checkout, "update-index", "--assume-unchanged", "app/Dockerfile")
    (checkout / "app" / "Dockerfile").unlink()
    assert git(checkout, "status", "--porcelain").strip() == ""
    g = Git(str(checkout))
    assert g.hidden_changes() == ["app/Dockerfile"] and g.changes()[0] == 1


# 2. an unchanged flagged symlink is not a change; a retargeted one is
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_flagged_symlink(checkout, flag):
    os.symlink("Dockerfile", checkout / "app" / "link")
    git(checkout, "add", "app/link")
    git(checkout, "commit", "-q", "-m", "link")
    git(checkout, "update-index", flag, "app/link")
    g = Git(str(checkout))
    assert g.hidden_changes() == [] and g.changes()[0] == 0
    os.unlink(checkout / "app" / "link")
    os.symlink("elsewhere", checkout / "app" / "link")
    assert g.hidden_changes() == ["app/link"]


# 3. compose is asked about every profile
def test_compose_queries_use_all_profiles(monkeypatch):
    calls = []
    monkeypatch.setattr(dockerctl.procs, "run", lambda cmd, **kw: (
        calls.append(cmd), subprocess.CompletedProcess(cmd, 0, '{"services": {}}', ""))[1])
    monkeypatch.setattr(dockerctl.procs, "stream", lambda cmd, log, **kw: (calls.append(cmd), 0)[1])
    d = Docker("/tmp")
    d.compose_services()
    d.up_build(["app"], lambda _l: None)
    d.build_no_cache(["app"], lambda _l: None)
    assert calls and all(c[:4] == ["docker", "compose", "--profile", "*"] for c in calls)


# 4. the helper gets PYTHON-prefixed variables too
def test_helper_passes_python_prefixed_variables(settings, checkout, monkeypatch):
    monkeypatch.setenv("PYTHON_BUILD_TOKEN", "x")
    settings.in_container = True
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["controllerd"])
    args = docker.detached[0]
    assert "PYTHON_BUILD_TOKEN" in {args[i + 1] for i, a in enumerate(args[:-1]) if a == "-e"}


# 5. automatic builds re-check right before docker, and fail if files moved during it
def test_edit_after_fingerprints_stops_automatic_build(settings, docker_for, upstream, checkout, monkeypatch):
    upstream.push("app/new.py", "new\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    real = Git.mode_fingerprint
    real_build = Ops.build
    edited, building = [], []

    def build(self, *a, **kw):
        building.append(1)  # past the update's checks: the build's own fingerprints follow
        return real_build(self, *a, **kw)

    def fingerprint_then_edit(self, paths):
        result = real(self, paths)
        if building and not edited and os.path.realpath(self.path) == os.path.realpath(checkout):
            edited.append(1)
            with open(checkout / "app" / "Dockerfile", "a") as fh:
                fh.write("# saved while fingerprinting\n")
        return result

    monkeypatch.setattr(Git, "mode_fingerprint", fingerprint_then_edit)
    monkeypatch.setattr(Ops, "build", build)
    with pytest.raises(ActionError, match="changed since the check"):
        ops.update(ops.find("checkout"))
    assert edited and docker.builds == []


def test_edit_during_automatic_build_fails_the_update(settings, upstream, checkout):
    upstream.push("app/new.py", "new\n")
    target = checkout / "app" / "Dockerfile"

    class Editing(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            with open(target, "a") as fh:
                fh.write("# saved while docker reads\n")
            return super().up_build(services, log, cancel)

    docker = Editing({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, lines = make_ops(settings, docker)
    assert ops.update(ops.find("checkout")) is False
    assert any("may include uncommitted edits" in line for line in lines)
