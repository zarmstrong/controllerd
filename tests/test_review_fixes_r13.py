"""Regression tests for the thirteenth review round's findings."""

import os
import threading
import time

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import engine, notify
from controllerd.dockerignore import DockerIgnore
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a switch after upstream moved master -> main lands on main
def test_switch_follows_remote_default_change(settings, tmp_path):
    up = Upstream(tmp_path / "up1", branch="master")
    co = up.clone(tmp_path / "co")
    git(co, "checkout", "-q", "-b", "feature")
    git(up.seed, "checkout", "-q", "-b", "main")
    commit(up.seed, "app/new", "on main")
    git(up.seed, "push", "-q", "origin", "main")
    git(co, "fetch", "-q", "origin")
    git(co, "branch", "-q", "main", "origin/main")  # a local main that will fall behind
    git(up.bare, "symbolic-ref", "HEAD", "refs/heads/main")
    commit(up.seed, "app/x", "x")  # main moves on; master stays behind
    git(up.seed, "push", "-q", "origin", "main")
    head = git(up.seed, "rev-parse", "HEAD")
    docker = FakeDocker({"app": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.switch(ops.find("co"))
    assert git(co, "branch", "--show-current") == "main"
    assert git(co, "rev-parse", "HEAD") == head


# 2. a secret used by a build dependency also bypasses the cache
def test_secret_in_build_dependency_builds_without_cache(settings, checkout, tmp_path):
    secret = tmp_path / "tok"
    secret.write_text("x\n")
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "service_contexts": ["base"]},
         "base": {"context": str(checkout / "web"), "dockerfile": "Dockerfile", "secret_files": [str(secret)]}},
        running={"app": "app_c"},
    )
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    # the dependency and its consumer: base's secret-derived layers flow into app
    assert docker.no_cache_builds == [["app", "base"]]


# 3. where git normalizes line endings, byte changes still count
def test_crlf_fix_is_stale_when_git_normalizes(settings, docker_for, checkout):
    commit(checkout, ".gitattributes", "*.sh text eol=lf\n")
    script = checkout / "app" / "run.sh"
    script.write_bytes(b"#!/bin/sh\necho hi\n")
    git(checkout, "add", "app/run.sh")
    git(checkout, "commit", "-q", "-m", "script")
    script.write_bytes(b"#!/bin/sh\r\necho hi\r\n")  # broken CRLF copy in the working tree
    git(checkout, "status", "--porcelain")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    script.write_bytes(b"#!/bin/sh\necho hi\n")  # fixed; git calls both clean
    assert git(checkout, "status", "--porcelain", "--", "app/run.sh") == ""
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. a failed notice doesn't freeze other repos' recoveries
def _repo(name, state, key="k"):
    return {"path": f"/opt/{name}", "name": name, "state": state, "remote_head": key, "behind": 1,
            "default_branch": "main", "blockers": [], "head": "a", "stale_services": [], "branch": "main",
            "error": "boom" if state == engine.ERROR else ""}


def test_failed_notice_keeps_other_recoveries(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    sent = []
    ok = lambda u, c: sent.append(c)  # noqa: E731

    def fail(u, c):
        raise OSError("discord down")

    notify.notify(settings, store, {"started_at": 1.0, "repos": [_repo("a", engine.ERROR)]}, lambda _l: None, ok)
    # a recovers while b's new notice fails to send
    notify.notify(settings, store, {"started_at": 2.0, "repos": [_repo("b", engine.UPDATE)]}, lambda _l: None, fail)
    # a errors again: that's news
    sent.clear()
    notify.notify(settings, store, {"started_at": 3.0, "repos": [_repo("a", engine.ERROR), _repo("b", engine.UPDATE)]},
                  lambda _l: None, ok)
    assert any("`a`" in m for m in sent) and any("`b`" in m for m in sent)


# 5. a FIFO where .dockerignore should be doesn't block
def test_fifo_dockerignore_does_not_block(tmp_path):
    os.mkfifo(tmp_path / ".dockerignore")
    result = []
    t = threading.Thread(target=lambda: result.append(DockerIgnore.load(str(tmp_path))), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive() and result == [None]


# 6. replacing a secret while keeping size and mtime is still noticed
def test_secret_replaced_with_same_size_and_mtime(settings, checkout, tmp_path):
    secret = tmp_path / "tok"
    secret.write_text("aaaa\n")
    st = secret.stat()
    spec = {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "secret_files": [str(secret)]}
    docker = FakeDocker({"app": spec})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    time.sleep(0.05)
    with open(secret, "r+") as fh:  # in place: same inode and size
        fh.write("bbbb\n")
    os.utime(secret, ns=(st.st_atime_ns, st.st_mtime_ns))  # timestamp restored
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]
