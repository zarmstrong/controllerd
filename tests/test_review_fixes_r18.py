"""Regression tests for the eighteenth review round's findings."""

import os
import subprocess
import threading
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _add_submodule(checkout, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    git(lib, "init", "-q")
    commit(lib, "a.py", "a\n")
    subprocess.run(["git", "-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(lib), "app/lib"], check=True, capture_output=True)
    git(checkout, "commit", "-q", "-m", "submodule")
    return checkout / "app" / "lib"


# 1. without a record, an edit inside a submodule after the image is stale
def test_fallback_sees_edits_inside_submodule(settings, checkout, tmp_path):
    sub = _add_submodule(checkout, tmp_path)
    built_at = time.time() + 1
    time.sleep(1.2)
    # An in-place edit: the submodule directory's own times don't move.
    (sub / "a.py").write_text("edited after the image\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": built_at})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. an ignored .gitattributes still means git normalizes
def test_ignored_gitattributes_enables_byte_check(checkout):
    commit(checkout, ".gitignore", ".gitattributes\n")
    (checkout / ".gitattributes").write_text("*.sh text eol=lf\n")
    assert Git(str(checkout)).normalizes()


# 3. consumers of a secret-using dependency skip the cache too (see also r13)
def test_consumer_of_secret_dependency_builds_without_cache(settings, checkout, tmp_path):
    secret = tmp_path / "tok"
    secret.write_text("x\n")
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "service_contexts": ["base"]},
         "base": {"context": str(checkout / "web"), "dockerfile": "Dockerfile", "secret_files": [str(secret)]}},
        running={"app": "app_c"},
    )
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    assert "app" in docker.no_cache_builds[0]


# 4. a started console handoff counts as success in "update all"
def test_update_all_job_succeeds_with_console_handoff(settings, upstream, checkout):
    from controllerd.web import Console

    upstream.push("web/x", "x")
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=ctx.cancel))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None), "cancel": __import__("controllerd.procs").procs.CancelToken()})()
    result = console.job_update_all(ctx)
    assert result.ok, result.summary


# 5. every notice says when the check failed
@pytest.mark.parametrize("state", [engine.REBUILD, engine.OFF_DEFAULT_UPDATES, engine.DIVERGED, engine.UPDATE])
def test_notice_mentions_check_failure(state):
    repo = {"path": "/opt/x", "name": "x", "state": state, "remote_head": "h", "behind": 1, "default_branch": "main",
            "blockers": [], "head": "a", "stale_services": ["app"], "branch": "feature", "error": "fetch failed: boom"}
    assert "fetch failed: boom" in notify.format_message([repo], "")


# 6. a regular file swapped for a FIFO before opening doesn't block
def test_open_regular_never_blocks_on_fifo(tmp_path):
    from controllerd import fsutil

    fifo = tmp_path / "x"
    os.mkfifo(fifo)
    result = []
    t = threading.Thread(target=lambda: result.append(fsutil.open_regular(str(fifo))), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive() and result == [None]


def test_hashing_a_swapped_fifo_does_not_block(checkout, monkeypatch):
    target = checkout / "app" / "gen.txt"
    target.write_text("x\n")
    g = Git(str(checkout))
    real_lstat = os.lstat

    def lstat_then_swap(path, *a, **kw):
        st = real_lstat(path, *a, **kw)
        if str(path) == str(target) and not os.path.exists(str(target) + ".swapped"):
            os.unlink(target)
            os.mkfifo(target)  # replaced right after the type check
            open(str(target) + ".swapped", "w").close()
        return st

    monkeypatch.setattr(os, "lstat", lstat_then_swap)
    result = []
    t = threading.Thread(target=lambda: result.append(g.tree_fingerprint(["app"])), daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive() and result
