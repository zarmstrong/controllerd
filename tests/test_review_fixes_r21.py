"""Regression tests for the twenty-first review round's findings."""

import os
import stat

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd.gitrepo import Git
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a file that appears and vanishes during the build makes the record unusable
def test_transient_file_during_build_is_stale(settings, checkout):
    app = checkout / "app"

    class Transient(FakeDocker):
        def up_build(self, services, log, cancel=None):
            import time

            time.sleep(0.05)
            (app / "generated.txt").write_text("copied by COPY .\n")  # docker sends it ...
            (app / "generated.txt").unlink()  # ... and it is gone before the record
            return super().up_build(services, log, cancel)

    docker = Transient({"app": {"context": str(app), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == "changed-during-build"


def _hook(checkout, name, body):
    hook = checkout / ".git" / "hooks" / name
    hook.write_text("#!/bin/sh\n" + body)
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR)


# 2. a hook that changes tracked files stops the automatic build
def test_post_merge_hook_changes_stop_update(settings, docker_for, upstream, checkout):
    upstream.push("app/new.py", "new\n")
    _hook(checkout, "post-merge", "echo hooked >> app/Dockerfile\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="git hook changed"):
        ops.update(ops.find("checkout"))
    assert docker.builds == []


def test_post_checkout_hook_changes_stop_switch(settings, docker_for, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    _hook(checkout, "post-checkout", "echo hooked >> app/Dockerfile\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="git hook changed"):
        ops.switch(ops.find("checkout"))
    assert docker.builds == []


# 3. the self-update helper gets the console's environment, by name only
def test_helper_inherits_environment_by_name(settings, checkout, monkeypatch):
    monkeypatch.setenv("BUILD_TOKEN", "s3cret-value")
    monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", "linux/arm64")
    settings.in_container = True
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["controllerd"])
    args = docker.detached[0]
    pairs = {args[i + 1] for i, a in enumerate(args[:-1]) if a == "-e"}
    assert {"BUILD_TOKEN", "DOCKER_DEFAULT_PLATFORM"} <= pairs
    assert not any("s3cret-value" in a for a in args)
    assert "CONTROLLERD_IN_CONTAINER=0" in pairs and "HOSTNAME" not in pairs and "PATH" not in pairs


# 4. a default branch that appears after the fetch is fetched, not missed
def test_default_branch_created_after_fetch_is_fetched(tmp_path):
    up = Upstream(tmp_path / "up", branch="master")
    clone = up.clone(tmp_path / "clone")
    g = Git(str(clone))
    g.fetch("origin")
    # upstream creates main and makes it the default before ls-remote runs
    git(up.seed, "checkout", "-q", "-b", "main")
    commit(up.seed, "x.txt", "x\n")
    git(up.seed, "push", "-q", "origin", "main")
    git(up.bare, "symbolic-ref", "HEAD", "refs/heads/main")
    assert g.fetch_default("origin") == "main"
    assert g.rev("refs/remotes/origin/main") == git(up.seed, "rev-parse", "HEAD").strip()
    assert g.default_branch("origin", prefer="main") == "main"
