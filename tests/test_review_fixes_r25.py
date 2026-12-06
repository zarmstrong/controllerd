"""Regression tests for the twenty-fifth review round's findings."""

import os
import subprocess
import time

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import procs
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a dependency compose rebuilds along is watched during automatic builds too
def test_dependency_edit_during_automatic_build_fails(settings, upstream, checkout):
    upstream.push("app/new.py", "new\n")
    dep_file = checkout / "web" / "Dockerfile"

    class Editing(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            with open(dep_file, "a") as fh:
                fh.write("# saved while docker reads the dependency\n")
            return super().up_build(services, log, cancel)

    docker = Editing(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "migrate": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        running={"app": "app_c"}, deps={"app": ["migrate"]},
    )
    ops, lines = make_ops(settings, docker)
    assert ops.update(ops.find("checkout")) is False
    assert any("migrate" in line and "uncommitted" in line for line in lines)


# 2. a hidden executable-bit change counts
def test_hidden_executable_bit_change(checkout):
    script = checkout / "app" / "run.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    git(checkout, "add", "app/run.sh")
    git(checkout, "commit", "-q", "-m", "script")
    git(checkout, "update-index", "--assume-unchanged", "app/run.sh")
    script.chmod(0o644)
    assert git(checkout, "status", "--porcelain").strip() == ""
    assert Git(str(checkout)).hidden_changes() == ["app/run.sh"]


# 3. without a record, a hidden edit newer than the image is stale
def test_fallback_sees_hidden_edit(settings, checkout):
    git(checkout, "update-index", "--assume-unchanged", "app/Dockerfile")
    (checkout / "app" / "extra.txt").write_text("old untracked input\n")
    built_at = time.time() + 0.5
    time.sleep(1.2)
    with open(checkout / "app" / "Dockerfile", "a") as fh:
        fh.write("RUN echo newer than the image\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": built_at})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. upstream dropping main/master is an error, whatever refs are cached
def test_deleted_upstream_default_is_an_error(settings, tmp_path):
    up = Upstream(tmp_path / "up")
    git(up.seed, "checkout", "-q", "-b", "feature")
    commit(up.seed, "app/f.py", "f\n")
    git(up.seed, "push", "-q", "origin", "feature")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--single-branch", "-b", "feature", str(up.bare), str(clone)],
                   check=True, capture_output=True)
    docker = FakeDocker({"app": {"context": str(clone / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    st = ops.status(ops.find("clone"), fetch=True)
    assert st.default_branch == "main" and not st.error  # main fetched explicitly
    git(up.seed, "checkout", "-q", "-b", "develop")
    git(up.seed, "push", "-q", "origin", "develop")
    git(up.bare, "symbolic-ref", "HEAD", "refs/heads/develop")
    git(up.seed, "push", "-q", "origin", "--delete", "main")
    st = ops.status(ops.find("clone"), fetch=True)
    assert "no main or master" in st.error and st.blockers and not st.auto


# 5. dependency discovery honours cancellation
def test_dependency_discovery_is_cancellable(settings, checkout):
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "migrate": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        running={"app": "app_c"}, deps={"app": ["migrate"]},
    )
    token = procs.CancelToken()
    ops, _ = make_ops(settings, docker, cancel=token)
    repo = ops.find("checkout")
    token.cancel()
    with pytest.raises(procs.Cancelled):
        ops._check_dependencies(repo, ["app"])
