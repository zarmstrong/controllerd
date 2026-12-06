"""Regression tests for the twenty-third review round's findings."""

import subprocess
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.cli import build_parser
from controllerd.gitrepo import Git
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. an automatic self-update hands its clean-tree rule to the helper
def test_automatic_self_update_helper_requires_clean_tree(settings, upstream, checkout):
    upstream.push("web/x", "x")
    settings.in_container = True
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.update(ops.find("checkout"))
    assert "--require-clean" in docker.detached[0]


def test_manual_self_rebuild_helper_allows_local_edits(settings, checkout):
    settings.in_container = True
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["controllerd"])
    assert "--require-clean" not in docker.detached[0]


def test_cli_build_accepts_require_clean():
    args = build_parser().parse_args(["build", "--require-clean", "--services=x", "--", "/opt/repo"])
    assert args.require_clean


# 2. an edit inside a submodule that is undone during the build is caught
def test_transient_submodule_edit_during_build_is_stale(settings, checkout, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    git(lib, "init", "-q")
    commit(lib, "a.py", "A\n")
    subprocess.run(["git", "-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(lib), "app/lib"], check=True, capture_output=True)
    git(checkout, "commit", "-q", "-m", "submodule")
    target = checkout / "app" / "lib" / "a.py"

    class Undoing(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            target.write_text("B\n")  # docker reads B ...
            target.write_text("A\n")  # ... then it is put back
            return super().up_build(services, log, cancel)

    docker = Undoing({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == "changed-during-build"


# 3. a check older than an action's pruning neither announces nor restores
def test_older_snapshot_after_pruning_is_not_announced(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    t0 = time.time() - 5
    store.write("notified.json", {"/opt/x": "update:h1", notify.SEEN_AT: t0 - 10})
    older = {"started_at": t0, "repos": [{
        "path": "/opt/x", "name": "x", "state": engine.UPDATE, "remote_head": "h2", "behind": 1,
        "default_branch": "main", "blockers": [], "head": "a", "stale_services": [], "branch": "main", "error": ""}]}
    # meanwhile a web update resolved it
    notify.forget_resolved(store, {"repos": [{"path": "/opt/x", "state": engine.OK}]}, ["/opt/x"])
    sent = []
    assert notify.notify(settings, store, older, lambda _l: None, lambda u, c: sent.append(c)) == 0
    assert not sent and "/opt/x" not in store.read("notified.json", {})


# 4. edits hidden by index flags still count
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_index_flagged_edit_is_stale(settings, docker_for, checkout, flag):
    git(checkout, "update-index", flag, "app/Dockerfile")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    with open(checkout / "app" / "Dockerfile", "a") as fh:
        fh.write("RUN echo hidden\n")  # git status stays clean
    assert git(checkout, "status", "--porcelain").strip() == ""
    st = ops.status(ops.find("checkout"), fetch=False)
    assert st.stale_services == ["app"] and st.tracked_changes == 1


def test_sparse_absent_file_is_not_a_change(checkout):
    git(checkout, "update-index", "--skip-worktree", "web/Dockerfile")
    (checkout / "web" / "Dockerfile").unlink()
    assert Git(str(checkout)).hidden_changes() == []
