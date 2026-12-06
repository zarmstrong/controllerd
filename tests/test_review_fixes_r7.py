"""Regression tests for the seventh review round's findings."""

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import engine, jobs as jobs_mod, notify
from controllerd.gitrepo import MUTATE_TIMEOUT
from controllerd.jobs import JobManager
from controllerd.ops import Ops
from controllerd.procs import GRACE, Cancelled, CancelToken
from controllerd.store import Busy, Store

SRC = str(Path(__file__).resolve().parents[1] / "src")
ROOT = Path(__file__).resolve().parents[1]


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a signal during a merge/switch lets git finish
MUTATE_SCRIPT = """
import signal, sys
from controllerd import cli
from controllerd.gitrepo import Git
signal.signal(signal.SIGTERM, cli._on_sigterm)
repo, started, marker = sys.argv[1:4]
Git(repo).mutate("-c", f"alias.slow=!touch {started} && sleep 2 && touch {marker}", "slow")
"""


def test_signal_during_mutation_waits_for_git(checkout, tmp_path):
    started, marker = tmp_path / "started", tmp_path / "finished"
    proc = subprocess.Popen([sys.executable, "-c", MUTATE_SCRIPT, str(checkout), str(started), str(marker)],
                            env={**os.environ, "PYTHONPATH": SRC}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if started.exists():
            break
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=30) == 128 + signal.SIGTERM
    assert marker.exists(), "git was killed mid-command"


# 2. shutdown waits out a merge/switch, and the container allows for that
def test_shutdown_budget_covers_mutations():
    assert jobs_mod.SHUTDOWN_WAIT >= MUTATE_TIMEOUT + GRACE
    grace = re.search(r"stop_grace_period:\s*(\d+)s", (ROOT / "compose.yaml").read_text())
    assert grace and int(grace.group(1)) >= jobs_mod.SHUTDOWN_WAIT + 15


# 3. cancelling while the console inspects its own image launches no helper
def test_cancel_during_own_image_launches_no_helper(settings, checkout):
    token = CancelToken()

    class SlowInspect(FakeDocker):
        def own_image(self):
            token.cancel()  # the user cancels while docker inspect runs
            return "sha256:self"

    docker = SlowInspect({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    ops, _ = make_ops(settings, docker, cancel=token)
    with pytest.raises(Cancelled):
        ops.build(ops.find("checkout"))
    assert docker.detached == []


# 4. a committed change to an external Dockerfile's ignore file makes it stale
def test_external_dockerfile_ignore_change_is_stale(settings, checkout):
    commit(checkout, "docker/app.Dockerfile", "FROM scratch\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": str(checkout / "docker/app.Dockerfile")}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    commit(checkout, "docker/app.Dockerfile.dockerignore", "secret.txt\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 5. an untracked Dockerfile excluded by .dockerignore is still an input
def test_dockerignored_untracked_dockerfile_counts(settings, checkout):
    commit(checkout, "app/.dockerignore", "Dockerfile.dev\n")
    df = checkout / "app" / "Dockerfile.dev"
    df.write_text("FROM scratch\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile.dev"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    df.write_text("FROM scratch\nLABEL changed=1\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. large untracked files count by content
def test_large_untracked_file_content_change_is_stale(settings, docker_for, checkout):
    big = checkout / "app" / "artifact.bin"
    big.write_bytes(b"a" * (9 << 20))
    stamp = big.stat().st_mtime_ns
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    big.write_bytes(b"b" * (9 << 20))
    os.utime(big, ns=(stamp, stamp))
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 7. untracked names keep their leading whitespace
def test_leading_space_filename_is_tracked(settings, checkout):
    docker = FakeDocker({"root": {"context": str(checkout), "dockerfile": "app/Dockerfile"}})
    odd = checkout / " generated.py"
    odd.write_text("v1\n")
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    odd.write_text("v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["root"]


# 8. long notices are split, and nothing unsent is marked as announced
def _snap(n, started=1.0):
    return {"started_at": started, "repos": [
        {"path": f"/opt/repo-{i:03d}", "name": f"repo-{i:03d}-with-a-longish-name", "state": engine.UPDATE,
         "remote_head": f"h{i}", "behind": 3, "default_branch": "main", "blockers": [], "head": "a",
         "stale_services": [], "branch": "main", "error": ""} for i in range(n)]}


def test_long_notices_are_split_and_complete(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    sent = []
    assert notify.notify(settings, store, _snap(100), lambda _l: None, lambda u, c: sent.append(c)) == 100
    assert len(sent) > 1 and all(len(m) <= 2000 for m in sent)
    assert sum(m.count("repo-") for m in sent) == 100
    assert notify.notify(settings, store, _snap(100, 2.0), lambda _l: None, lambda u, c: sent.append(c)) == 0


def test_failed_part_is_retried(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    calls = []

    def flaky(url, content):
        calls.append(content)
        if len(calls) == 2:
            raise OSError("rate limited")

    first = notify.notify(settings, store, _snap(100), lambda _l: None, flaky)
    assert 0 < first < 100
    second = notify.notify(settings, store, _snap(100, 2.0), lambda _l: None, lambda u, c: None)
    assert first + second == 100


# 9. no job starts once shutdown began
def test_no_submit_after_shutdown(settings):
    manager = JobManager(Store(settings.data_dir))
    manager.shutdown()
    with pytest.raises(Busy, match="shutting down"):
        manager.submit("check", "t", "scheduler", lambda ctx: None)


# 10. a single-branch clone of a feature branch still sees main
def test_single_branch_clone_finds_default_branch(settings, tmp_path):
    up = Upstream(tmp_path / "up1")
    git(up.seed, "checkout", "-q", "-b", "feature")
    commit(up.seed, "app/f", "f")
    git(up.seed, "push", "-q", "origin", "feature")
    git(up.seed, "checkout", "-q", "main")
    co = tmp_path / "single"
    subprocess.run(["git", "clone", "-q", "--single-branch", "--branch", "feature", str(up.bare), str(co)], check=True)
    up.push("app/new", "new on main")
    docker = FakeDocker({"app": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    st = ops.status(ops.find("single"))
    assert st.default_branch == "main" and st.state == engine.OFF_DEFAULT_UPDATES and not st.error
