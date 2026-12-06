"""Regression tests for the forty-sixth review round's findings."""

import os
import subprocess

import pytest

from controllerd import dockerctl, procs
from controllerd.dockerctl import Docker


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES", "PART"):
        monkeypatch.delenv(name, raising=False)


# 3. a helper the daemon started after the client timed out counts as started
@pytest.mark.parametrize("state, expected, removed", [("running", 0, False), ("created", 124, True)])
def test_timed_out_launch_is_reconciled(tmp_path, monkeypatch, state, expected, removed):
    calls = []

    def fake_run(cmd, timeout=None, **kw):
        calls.append(list(cmd))
        if cmd[:3] == ["docker", "run", "-d"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, state + "\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(procs, "run", fake_run)
    code = Docker(tmp_path).run_detached(["--name", "helper-1", "image"], lambda _l: None)
    assert code == expected
    assert (["docker", "rm", "-f", "helper-1"] in calls) is removed


def test_unknown_state_is_not_killed(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, timeout=None, **kw):
        calls.append(list(cmd))
        if cmd[:3] == ["docker", "run", "-d"]:
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        return subprocess.CompletedProcess(cmd, 1, "", "daemon timeout")

    monkeypatch.setattr(procs, "run", fake_run)
    monkeypatch.setattr(dockerctl.time, "sleep", lambda _s: None)
    monotonic = iter(range(0, 1000, 5))
    monkeypatch.setattr(dockerctl.time, "monotonic", lambda: next(monotonic))
    assert Docker(tmp_path).run_detached(["--name", "helper-2", "image"], lambda _l: None) == 124
    assert not any(c[:2] == ["docker", "rm"] for c in calls)
