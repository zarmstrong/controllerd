"""Regression tests for the seventeenth review round's findings."""

import os
import subprocess

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. "update all" hands the console's own rebuild off last
def test_update_all_starts_console_rebuild_last(settings, upstream, checkout, tmp_path):
    from conftest import Upstream

    other_up = Upstream(tmp_path / "other-up")
    other = other_up.clone(tmp_path / "other")
    upstream.push("web/x", "x")  # the console's repo has an update
    other_up.push("app/y", "y")  # so does another repo

    order = []

    class Recording(FakeDocker):
        def up_build(self, services, log, cancel=None):
            order.append(("build", list(services)))
            return super().up_build(services, log, cancel)

        def run_detached(self, args, log):
            order.append(("helper", None))
            return super().run_detached(args, log)

    docker = Recording({
        "controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"},
        "app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
        "zz_other": {"context": str(other / "app"), "dockerfile": "Dockerfile"},
    })
    settings.in_container = True
    ops, _ = make_ops(settings, docker)
    results = dict(ops.update_all())
    assert order[-1] == ("helper", None) and ("build", ["zz_other"]) in order
    # the console's repo reports the handoff, not "built" (r28)
    assert [r for n, r in results.items() if n.endswith("checkout")] == ["console rebuild started"]


# 2. global and untracked attribute files count as normalization
def test_untracked_gitattributes_enables_byte_check(checkout):
    g = Git(str(checkout))
    assert not g.normalizes()
    (checkout / ".gitattributes").write_text("*.sh text eol=lf\n")  # untracked
    assert g.normalizes()


def test_global_attributes_file_enables_byte_check(checkout, monkeypatch, tmp_path):
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    (xdg / "git" / "attributes").write_text("* text=auto\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert Git(str(checkout)).normalizes()


# 3. a permission change inside a submodule counts
def test_submodule_mode_change_is_stale(settings, docker_for, checkout, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    git(lib, "init", "-q")
    commit(lib, "a.py", "a\n")
    subprocess.run(["git", "-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(lib), "app/lib"], check=True, capture_output=True)
    git(checkout, "commit", "-q", "-m", "submodule")
    (checkout / "app" / "lib" / "a.py").chmod(0o644)
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "lib" / "a.py").chmod(0o600)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. a check failure on an already-announced update is news
def _repo(error=""):
    return {"path": "/opt/x", "name": "x", "state": engine.UPDATE, "remote_head": "h1", "behind": 1,
            "default_branch": "main", "blockers": [error] if error else [], "head": "a", "stale_services": [],
            "branch": "main", "error": error}


def test_fetch_failure_after_update_notice_is_announced(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    sent = []
    send = lambda u, c: sent.append(c)  # noqa: E731
    assert notify.notify(settings, store, {"started_at": 1.0, "repos": [_repo()]}, lambda _l: None, send) == 1
    assert notify.notify(settings, store, {"started_at": 2.0, "repos": [_repo("fetch failed: x")]},
                         lambda _l: None, send) == 1
    assert "fetch failed" in sent[-1]
    # recovering isn't news, and the update isn't re-announced
    assert notify.notify(settings, store, {"started_at": 3.0, "repos": [_repo()]}, lambda _l: None, send) == 0
    # failing again is
    assert notify.notify(settings, store, {"started_at": 4.0, "repos": [_repo("fetch failed: y")]},
                         lambda _l: None, send) == 1
