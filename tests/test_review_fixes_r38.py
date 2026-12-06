"""Regression tests for the thirty-eighth review round's findings."""

import os
import threading
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import notify, procs
from controllerd.auth import Users
from controllerd.gitrepo import Git
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. an edit a clean filter hides from git status isn't deployed automatically
def test_filter_hidden_edit_blocks_automatic_build(settings, docker_for, upstream, checkout):
    git(checkout, "config", "filter.strip.clean", "sed '/^# local/d'")
    git(checkout, "config", "filter.strip.smudge", "cat")
    upstream.push(".gitattributes", "*.conf filter=strip\n")
    upstream.push("app/app.conf", "a=1\n")
    git(checkout, "pull", "-q", "--ff-only")
    upstream_new = upstream.push("app/new.py", "new\n")
    with open(checkout / "app" / "app.conf", "a") as fh:
        fh.write("# local override\n")  # stripped by the clean filter
    git(checkout, "add", "app/app.conf")  # index refreshed: git status is clean
    assert git(checkout, "status", "--porcelain").strip() == ""
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="changed since the check"):
        ops.update(ops.find("checkout"))
    assert docker.builds == [] and upstream_new


# 2. a secret file changed during an automatic build fails it
def test_secret_changed_during_automatic_build_fails(settings, upstream, checkout, tmp_path):
    upstream.push("app/new.py", "new\n")
    secret = tmp_path / "token"
    secret.write_text("one\n")

    class Rotating(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            secret.write_text("two\n")  # rotated while docker reads it
            return super().up_build(services, log, cancel)

    docker = Rotating({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                               "secret_files": [str(secret)]}})
    ops, _ = make_ops(settings, docker)
    assert ops.update(ops.find("checkout")) is False
    assert ops.store.built()["app"]["tree"] == "changed-during-build"


# 3. a Discord request that never finishes doesn't hold a cancelled job
def test_hanging_send_gives_way_to_cancel(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    stuck = threading.Event()

    def hanging_sender(url, content):
        stuck.wait(30)  # a server trickling bytes

    token = procs.CancelToken()
    threading.Timer(0.5, token.cancel).start()
    snap = {"started_at": 1.0, "repos": [{
        "path": "/opt/x", "name": "x", "state": "update", "remote_head": "h", "behind": 1, "default_branch": "main",
        "blockers": [], "head": "a", "stale_services": [], "branch": "main", "error": ""}]}
    started = time.monotonic()
    try:
        assert notify.notify(settings, store, snap, lambda _l: None, hanging_sender, cancel=token) == 0
    except procs.Cancelled:
        pass
    assert time.monotonic() - started < 3
    stuck.set()


# 4. skip-worktree plus assume-unchanged ("s") on an absent file is no change
def test_combined_flags_absent_file_is_not_a_change(checkout):
    git(checkout, "update-index", "--skip-worktree", "web/Dockerfile")
    git(checkout, "update-index", "--assume-unchanged", "web/Dockerfile")
    (checkout / "web" / "Dockerfile").unlink()
    tags = git(checkout, "ls-files", "-v", "web/Dockerfile")
    assert tags.startswith("s ")
    assert Git(str(checkout)).hidden_changes() == []


# 5. set-password repairs a users.json that isn't an object
@pytest.mark.parametrize("content", ["[]", "null", '{"users": []}'])
def test_set_password_replaces_unusable_document(settings, content):
    store = Store(settings.data_dir)
    os.makedirs(settings.data_dir, exist_ok=True)
    (settings.data_dir / "users.json").write_text(content)
    users = Users(store)
    users.set_password("zach", "a long enough password")
    assert users.authenticate("zach", "a long enough password")
