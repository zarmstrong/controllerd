"""Regression tests for the thirty-seventh review round's findings."""

import os
import subprocess

import pytest
from conftest import FakeDocker, git

from controllerd.dockerctl import Docker
from controllerd.gitrepo import Git
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a switch creates main from the inspected commit and re-checks blockers
def test_switch_uses_inspected_commit_and_rechecks(settings, docker_for, upstream, checkout, monkeypatch):
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "branch", "-q", "-D", "main")
    inspected = git(checkout, "rev-parse", "refs/remotes/origin/main").strip()
    real = Git.mutate
    moved = []

    def mutate(self, *args, timeout=None):
        if args and args[0] == "switch" and not moved:
            # another worktree fetches a commit adding a submodule meanwhile
            upstream.push(".gitmodules", '[submodule "x"]\n\tpath = x\n\turl = ../x\n')
            subprocess.run(["git", "-C", str(checkout), "fetch", "-q", "origin"], check=True)
            moved.append(1)
        return real(self, *args, timeout=timeout)

    monkeypatch.setattr(Git, "mutate", mutate)
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="not building"):
        ops.switch(ops.find("checkout"))
    assert moved and git(checkout, "rev-parse", "HEAD").strip() == inspected and docker.builds == []


# 2. include paths with ${VARS} are resolved before watching
def test_interpolated_include_is_watched(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    monkeypatch.setenv("FRAGMENT", "parts")
    (tmp_path / "parts").mkdir()
    (tmp_path / "docker-compose.yml").write_text('include:\n  - "${FRAGMENT}/compose.yaml"\n')
    (tmp_path / "parts" / "compose.yaml").write_text("services: {}\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "parts" / "compose.yaml")) in files
    assert os.path.normpath(str(tmp_path / "parts" / ".env")) in files
    assert not any("$" in f for f in files)


# 3. a context directory whose name looks like pathspec magic is taken literally
def test_pathspec_magic_names_are_literal(settings, checkout):
    odd = checkout / ":(literal)app"
    odd.mkdir()
    (odd / "Dockerfile").write_text("FROM scratch\n")
    subprocess.run(["git", "--literal-pathspecs", "-C", str(checkout), "add", ":(literal)app/Dockerfile"], check=True)
    git(checkout, "commit", "-q", "-m", "odd dir")
    docker = FakeDocker({"odd": {"context": str(odd), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["odd"])
    (odd / "Dockerfile").write_text("FROM scratch\nRUN changed\n")  # app/ itself is untouched
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["odd"]
