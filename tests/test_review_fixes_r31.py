"""Regression tests for the thirty-first review round's findings."""

import os
import signal
import subprocess
import time

from conftest import FakeDocker, git

from controllerd import gitrepo, procs
from controllerd.config import _load_env_file
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _kill_from(*pidfiles):
    for f in pidfiles:
        if f.exists() and f.read_text().strip():
            try:
                os.kill(int(f.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


# 1. a holder that hands the pipe to a new process while being stopped
def test_pipe_holder_spawning_on_sigterm_is_stopped(tmp_path):
    parent, child = tmp_path / "parent.pid", tmp_path / "child.pid"
    holder = tmp_path / "holder.sh"
    holder.write_text(
        f"trap 'sh -c \"echo \\$\\$ > {child}; exec sleep 30\" & exit 0' TERM\n"
        f"echo $$ > {parent}\n"
        "while :; do sleep 0.2; done\n"
    )
    try:
        res = procs.run(["sh", "-c", f"setsid sh {holder} & echo done"], timeout=30)
        assert res.returncode == 0
        for _ in range(40):
            if child.exists() and child.read_text().strip():
                break
            time.sleep(0.05)
        assert child.exists(), "the holder's TERM handler never ran"
        assert not procs._alive(int(child.read_text()))
    finally:
        _kill_from(parent, child)


# 2. the update merges the commit it checked, not where the ref moved since
def test_update_merges_the_inspected_commit(settings, docker_for, upstream, checkout, monkeypatch):
    checked = upstream.push("app/new.py", "new\n")
    real = Git.mutate
    moved = []

    def mutate(self, *args, timeout=None):
        if args and args[0] == "merge" and not moved:
            # a linked worktree's fetch lands just before the merge
            newer = git(checkout, "commit-tree", "-p", checked, "-m", "unchecked",
                        f"{checked}^{{tree}}").strip()
            subprocess.run(["git", "-C", str(checkout), "update-ref", "refs/remotes/origin/main", newer], check=True)
            moved.append(newer)
        return real(self, *args, timeout=timeout)

    monkeypatch.setattr(Git, "mutate", mutate)
    ops, _ = make_ops(settings, docker_for())
    assert ops.update(ops.find("checkout"))
    assert moved and git(checkout, "rev-parse", "HEAD").strip() == checked


# 3. escaped quotes in double-quoted .env values
def test_env_file_escapes(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        'ONE="{\\"version\\":\\"one\\"}"\n'
        'TWO="{\\"version\\":\\"two\\"}"\n'
        'LINES="a\\nb" # comment\n'
        'PRICE="cost \\$5"\n'
        "LITERAL='no \\\"escapes\\\" here'\n"
    )
    values = _load_env_file(env)
    assert values["ONE"] == '{"version":"one"}' and values["TWO"] == '{"version":"two"}'
    assert values["LINES"] == "a\nb" and values["PRICE"] == "cost $5"
    assert values["LITERAL"] == 'no \\"escapes\\" here'


# 4. big normalized files aren't read whole: they count as changed
def test_raw_compare_is_bounded(checkout, monkeypatch):
    from conftest import commit

    commit(checkout, ".gitattributes", "*.txt text eol=lf\n")
    commit(checkout, "app/big.txt", "x" * 4096 + "\n")
    monkeypatch.setattr(gitrepo, "RAW_COMPARE_MAX", 1024)
    g = Git(str(checkout))
    assert g.raw_changed_after(["app"], time.time() - 3600)
    assert not g.raw_changed_after(["app"], time.time() + 3600)  # untouched since: not read at all
