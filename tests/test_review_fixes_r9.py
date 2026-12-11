"""Regression tests for the ninth review round's findings."""

import os
import threading
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.dockerignore import DockerIgnore
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. retargeting a symlinked Dockerfile makes the service stale
def test_symlinked_dockerfile_retarget_is_stale(settings, checkout):
    commit(checkout, "docker/v1", "FROM scratch\n")
    commit(checkout, "docker/v2", "FROM scratch\nLABEL v=2\n")
    os.symlink("v1", checkout / "docker" / "current")
    git(checkout, "add", "docker/current")
    git(checkout, "commit", "-q", "-m", "current -> v1")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": str(checkout / "docker" / "current")}})
    ops, _ = make_ops(settings, docker)
    assert "docker/current" in ops.find("checkout").services[0].paths
    assert ops.build(ops.find("checkout"))
    (checkout / "docker" / "current").unlink()
    os.symlink("v2", checkout / "docker" / "current")
    git(checkout, "add", "docker/current")
    git(checkout, "commit", "-q", "-m", "current -> v2")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. a FIFO among the inputs is never opened
def test_fifo_in_nested_checkout_does_not_block(checkout):
    nested = checkout / "app" / "vendored"
    nested.mkdir()
    git(nested, "init", "-q")
    os.mkfifo(nested / "pipe")
    result = []
    t = threading.Thread(target=lambda: result.append(Git(str(checkout)).tree_fingerprint(["app"])), daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive() and result and result[0]


# 3. linked worktrees of one repo fetch one at a time
def test_linked_worktrees_share_a_fetch_lock(settings, checkout, tmp_path, monkeypatch):
    other = tmp_path / "wt"
    git(checkout, "worktree", "add", "-q", "-b", "side", str(other))
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
                         "side": {"context": str(other / "app"), "dockerfile": "Dockerfile"}})
    seen = {}
    real = engine.inspect_repo

    def spy(settings_, repo, built, fetch=True, cancel=None, **_kw):  # (stage 3c: read_only=)
        seen[repo.path] = repo.fetch_lock
        return real(settings_, repo, built, fetch=False, cancel=cancel)

    monkeypatch.setattr(engine, "inspect_repo", spy)
    engine.check_all(settings, docker, Store(settings.data_dir), fetch=True)
    locks = list(seen.values())
    assert len(locks) == 2 and locks[0] is not None and locks[0] is locks[1]


# 4. cancelling a check stops its notices; what was sent stays recorded
def _snap(n, started=1.0):
    return {"started_at": started, "repos": [
        {"path": f"/opt/repo-{i:03d}", "name": f"repo-{i:03d}-with-a-longish-name", "state": engine.UPDATE,
         "remote_head": f"h{i}", "behind": 3, "default_branch": "main", "blockers": [], "head": "a",
         "stale_services": [], "branch": "main", "error": ""} for i in range(n)]}


def test_cancel_stops_notice_delivery(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    token = CancelToken()
    sent = []

    def sender(url, content):
        sent.append(content)
        token.cancel()  # cancelled while the first message was going out

    with pytest.raises(Cancelled):
        notify.notify(settings, store, _snap(100), lambda _l: None, sender, cancel=token)
    first = sum(m.count("repo-") for m in sent)
    assert len(sent) == 1 and 0 < first < 100
    later = notify.notify(settings, store, _snap(100, 2.0), lambda _l: None, lambda u, c: None)
    assert first + later == 100


# 5. a UTF-8 BOM doesn't break the first pattern
def test_dockerignore_bom_is_stripped(tmp_path):
    f = tmp_path / ".dockerignore"
    f.write_bytes(b"\xef\xbb\xbf*.log\n")
    assert DockerIgnore.load_file(str(f)).excluded("a.log")


# (round 8, #7, made meaningful) hashing stops mid-file when cancelled
def test_hashing_stops_mid_file(checkout):
    big = checkout / "app" / "big.bin"
    big.write_bytes(os.urandom(8 << 20))

    class CancelAfter(CancelToken):
        """Turns cancelled at the n-th check: after git ran, during the reads."""

        def __init__(self, n):
            super().__init__()
            self.n = n

        def check(self):
            self.n -= 1
            if self.n == 0:
                self.cancel()
            super().check()

    g = Git(str(checkout))
    git_checks = 0  # how many checks the git commands of a fingerprint make

    class Counter(CancelToken):
        def check(self):
            nonlocal git_checks
            git_checks += 1

    g.cancel = Counter()
    g.context_files(["app"])
    g._run(["diff", "HEAD", "--binary", "--", "app"])
    g.cancel = CancelAfter(git_checks + 2)  # past every git call, inside the chunk loop
    with pytest.raises(Cancelled):
        g.tree_fingerprint(["app"])
