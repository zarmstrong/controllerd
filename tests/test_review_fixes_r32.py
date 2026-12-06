"""Regression tests for the thirty-second review round's findings."""

import subprocess
from pathlib import Path

from conftest import FakeDocker, commit, git

from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. an external diff program can't hide a change
def test_external_diff_does_not_hide_changes(settings, docker_for, checkout):
    git(checkout, "config", "diff.external", "true")  # prints nothing for any change
    ops, _ = make_ops(settings, docker_for())
    (checkout / "app" / "Dockerfile").write_text("FROM scratch\nRUN a\n")
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "Dockerfile").write_text("FROM scratch\nRUN b\n")  # same size and mode
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. a submodule moved to another commit counts, even with ignore=all
def test_ignored_submodule_commit_change_is_stale(settings, docker_for, checkout, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    git(lib, "init", "-q")
    first = commit(lib, "a.py", "A\n")
    second = commit(lib, "a.py", "B\n")
    subprocess.run(["git", "-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(lib), "app/lib"], check=True, capture_output=True)
    git(checkout / "app" / "lib", "checkout", "-q", first)
    git(checkout, "add", "app/lib")
    git(checkout, "commit", "-q", "-m", "submodule at A")
    git(checkout, "config", "submodule.app/lib.ignore", "all")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    git(checkout / "app" / "lib", "checkout", "-q", second)  # clean checkout of B
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 3. an init process reaps orphans in the console and the helper
def test_console_and_helper_run_with_init(settings, checkout):
    compose = (Path(__file__).resolve().parent.parent / "compose.yaml").read_text()
    assert "init: true" in compose
    settings.in_container = True
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["controllerd"])
    assert "--init" in docker.detached[0]


# 4. a directory sent with all its files excluded still counts
def test_directory_with_only_excluded_files_counts(settings, docker_for, checkout):
    commit(checkout, "app/.dockerignore", "**/*.log\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "logs").mkdir()
    (checkout / "app" / "logs" / "run.log").write_text("x\n")  # excluded, but COPY creates logs/
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_excluded_directory_does_not_count(settings, docker_for, checkout):
    commit(checkout, "app/.dockerignore", "logs\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "logs").mkdir()
    (checkout / "app" / "logs" / "run.log").write_text("x\n")  # the whole directory is excluded
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == []
