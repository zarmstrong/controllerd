"""Regression tests for the thirty-third review round's findings."""

import subprocess
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. without a record, a normalized edit inside a submodule is not adopted as built
def test_fallback_sees_normalized_edit_in_submodule(settings, checkout, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    git(lib, "init", "-q")
    commit(lib, ".gitattributes", "*.sh text eol=crlf\n")
    commit(lib, "run.sh", "echo hi\n")
    subprocess.run(["git", "-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(lib), "app/lib"], check=True, capture_output=True)
    git(checkout, "commit", "-q", "-m", "submodule")
    sub = checkout / "app" / "lib"
    (sub / "run.sh").unlink()
    git(sub, "checkout", "--", "run.sh")  # CRLF, as a fresh checkout writes it
    built_at = time.time() + 0.5
    time.sleep(1.2)
    (sub / "run.sh").write_bytes(b"echo hi\n")  # LF saved after the image ...
    git(sub, "add", "run.sh")  # ... index refreshed: both repos look clean
    assert git(checkout, "status", "--porcelain").strip() == ""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": built_at})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. a build refuses when compose now describes the service differently
def test_build_refuses_changed_compose_config(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    repo = ops.find("checkout")  # checked with context app/
    docker.services["app"] = {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}  # edited meanwhile
    with pytest.raises(ActionError, match="compose configuration changed"):
        ops.build(repo, ["app"])
    assert docker.builds == []


def test_build_proceeds_with_unchanged_config(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) and docker.builds == [["app"]]
