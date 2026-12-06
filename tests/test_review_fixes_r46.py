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


# 1a. the including project's values win over the included project's .env
def test_parent_env_wins_in_nested_include(tmp_path, clean_env):
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / ".env").write_text("PART=production\n")
    (tmp_path / "docker-compose.yml").write_text("include:\n  - sub/compose.yaml\n")
    (sub / "compose.yaml").write_text("include:\n  - ${PART}.yaml\n")
    (sub / ".env").write_text("PART=development\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(sub / "production.yaml")) in files
    assert os.path.normpath(str(sub / "development.yaml")) not in files


# 1b. an include's env_file and project_directory set the included environment
def test_include_env_file_sets_nested_env(tmp_path, clean_env):
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / "docker-compose.yml").write_text(
        "include:\n"
        "  - path:\n"
        "      - sub/compose.yaml\n"
        "    env_file: settings/part.env\n"
    )
    (tmp_path / "settings").mkdir()
    (tmp_path / "settings" / "part.env").write_text("PART=staging\n")
    (sub / "compose.yaml").write_text("include:\n  - ${PART}.yaml\n")
    (sub / ".env").write_text("PART=ignored\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "settings" / "part.env")) in files
    assert os.path.normpath(str(sub / "staging.yaml")) in files
    assert os.path.normpath(str(sub / "ignored.yaml")) not in files


# 2. compose prefers docker-compose.yml over .yaml (and for overrides)
def test_default_name_precedence(tmp_path, clean_env):
    for name in ("docker-compose.yml", "docker-compose.yaml",
                 "docker-compose.override.yml", "docker-compose.override.yaml"):
        (tmp_path / name).write_text("services: {}\n")
    files = Docker(tmp_path).config_files()
    assert str(tmp_path / "docker-compose.yml") in files
    assert str(tmp_path / "docker-compose.override.yml") in files
    assert str(tmp_path / "docker-compose.yaml") not in files
    assert str(tmp_path / "docker-compose.override.yaml") not in files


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
