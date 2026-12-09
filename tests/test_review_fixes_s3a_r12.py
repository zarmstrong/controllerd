"""Stage 3a of issue #12, follow-up to round 11: the owner's console, in
inherit mode, must be able to self-update.

The console container runs controllerd as the image's entrypoint, with no
shell, so its process has no PWD; the self-update helper's `sh -c` (dash)
exports PWD=/app (the image's WORKDIR). Compose synthesizes PWD=os.Getwd()
when it has none (docker/compose toProjectOptions), and controllerd runs
every compose command in the compose directory, so the console's Compose
saw PWD=<compose dir> and the helper's PWD=/app, and round 11's parity
check refused every inherit-mode self-update. The compose policy now sets
PWD to the compose directory in both modes (composeenv.compose_pwd), so it
is equal on both sides by construction.

Built from the variables verified on the live image: the console has
GIT_SSH_COMMAND, GPG_KEY, HOME, HOSTNAME, LANG, PATH, PYTHONUNBUFFERED,
PYTHON_SHA256, PYTHON_VERSION, TZ and CONTROLLERD_*; the helper's child has
the same plus PWD and the helper-set CONTROLLERD_* names, and TZ only as
the console passes it on (`-e TZ`).

Fake-backed only (FakeDocker)."""

from __future__ import annotations

import os
import pwd
from unittest import mock

import pytest
from test_review_fixes_s3a_r5 import _self_update_setup

from controllerd import composeenv, dockerctl, helperenv
from controllerd import ops as ops_module
from controllerd.composeenv import ComposeTarget
from controllerd.ops import TargetRefusal

ROOT_HOME = pwd.getpwnam("root").pw_dir  # Docker's HOME for the image (root, no HOME in ENV)


def _owner_image(settings) -> dict:
    """The console image's `docker image inspect` Config, as python:3.12-slim
    and this repo's Dockerfile make it: no HOME, root, WORKDIR /app."""
    return {
        "Env": [
            f"PATH={os.environ['PATH']}",  # the test's (git and the docker stub must stay reachable)
            "LANG=C.UTF-8",
            "GPG_KEY=7169605F62C751356D054A26A821E680E5FA6305",
            "PYTHON_VERSION=3.12.7",
            "PYTHON_SHA256=24887b92e2afd4a2ac602419ad4b596372f67ac9b077190f459aba390faf5550",
            "PYTHONUNBUFFERED=1",
            "CONTROLLERD_IN_CONTAINER=1",
            f"CONTROLLERD_DATA_DIR={settings.data_dir}",
            f"CONTROLLERD_COMPOSE_DIR={settings.compose_dir}",
            "GIT_SSH_COMMAND=ssh -o BatchMode=yes -o StrictHostKeyChecking=yes",
        ],
        "User": "",
        "WorkingDir": "/app",
    }


def _owner_console_env(config: dict) -> dict:
    """The console's process environment: the image's, Docker's HOME and
    HOSTNAME, the TZ and CONTROLLERD_* settings of its compose definition;
    no PWD (no shell) and nothing else."""
    env = dict(entry.split("=", 1) for entry in config["Env"])
    env.update(HOME=ROOT_HOME, HOSTNAME="0123456789ab", TZ="Europe/Berlin",
               CONTROLLERD_COMPOSE_ENV_MODE="inherit", CONTROLLERD_SELF_SERVICE="controllerd",
               CONTROLLERD_REPO_ROOT="/opt")
    return env


CONSOLE_NAMES = {"GIT_SSH_COMMAND", "GPG_KEY", "HOME", "HOSTNAME", "LANG", "PATH", "PYTHONUNBUFFERED",
                 "PYTHON_SHA256", "PYTHON_VERSION", "TZ"}


def test_owner_console_self_updates_in_inherit_mode(settings, checkout, monkeypatch):
    assert settings.compose_env_mode == "inherit" and not settings.compose_files
    config = _owner_image(settings)
    console_env = _owner_console_env(config)
    assert {n for n in console_env if not n.startswith("CONTROLLERD_")} == CONSOLE_NAMES
    assert "PWD" not in console_env

    seen = {}
    real = helperenv.helper_process_env

    def spy(cfg, given):
        seen["helper"] = real(cfg, given)
        return seen["helper"]

    monkeypatch.setattr(helperenv, "helper_process_env", spy)
    ops, repo, docker = _self_update_setup(settings, checkout, config)
    with mock.patch.dict(os.environ, console_env, clear=True):
        assert ops._self_update(repo) is True
        console_compose = ComposeTarget.from_settings(settings).environment(settings.compose_dir)
    assert len(docker.detached) == 1

    # The helper's child: the console's names minus TZ, plus PWD (dash's),
    # the helper-set CONTROLLERD_* names and the private settings names; and
    # TZ, which the console passes on by name.
    helper = seen["helper"]
    assert helper["PWD"] == os.path.realpath("/app")
    assert {n for n in helper if not n.startswith("CONTROLLERD_")} == (CONSOLE_NAMES - {"TZ"}) | {"PWD", "TZ"}
    assert helperenv.HELPER_SET <= set(helper)
    assert set(helperenv.HELPER_SETTING_NAMES.values()) <= set(helper)
    args = docker.detached[0]
    assert "TZ" in [args[i + 1] for i in range(len(args) - 1) if args[i] == "-e"]  # `-e TZ`: by name
    assert "PWD" not in [args[i + 1].split("=", 1)[0] for i in range(len(args) - 1) if args[i] == "-e"]
    assert helper["TZ"] == console_env["TZ"]

    # Both Composes get the compose directory as PWD, whatever the helper's shell exported.
    helper_compose = ComposeTarget.from_settings(settings).environment(settings.compose_dir, helper)
    assert console_compose["PWD"] == helper_compose["PWD"] == os.path.realpath(settings.compose_dir)
    assert helperenv.parity_differences(console_compose, helper_compose) == []


def test_owner_helper_without_tz_would_be_refused(settings, checkout, monkeypatch):
    """Were TZ not passed on (the helper's child exactly as verified: the
    console's names minus TZ, plus PWD), the helper's Compose would have no
    TZ while the console's has one: the check (rightly) refuses, naming TZ
    only (PWD no longer differs)."""
    config = _owner_image(settings)
    console_env = _owner_console_env(config)
    real = ops_module._helper_env_names
    monkeypatch.setattr(ops_module, "_helper_env_names", lambda: [n for n in real() if n != "TZ"])
    ops, repo, docker = _self_update_setup(settings, checkout, config)
    with mock.patch.dict(os.environ, console_env, clear=True):
        with pytest.raises(TargetRefusal) as exc:
            ops._self_update(repo)
    msg = str(exc.value)
    assert "the console's TZ differs from what its self-update helper would get" in msg, msg
    assert "PWD" not in msg and "Europe/Berlin" not in msg
    assert docker.detached == []


@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_compose_pwd_ignores_the_process_pwd(mode, settings, monkeypatch):
    for process_pwd in (None, "/", "/app"):
        if process_pwd is None:
            monkeypatch.delenv("PWD", raising=False)
        else:
            monkeypatch.setenv("PWD", process_pwd)
        env = composeenv.environment(mode, compose_dir=str(settings.compose_dir))
        assert env["PWD"] == os.path.realpath(settings.compose_dir)


def test_launch_env_carries_the_compose_pwd_but_never_passes_it_on(settings, checkout, monkeypatch):
    """PWD is the policy's in the `docker run` client's environment too
    (harmless: plain docker ignores it) and is never one of the helper's
    `-e` names (helperenv.CONTAINER_ENV): the helper's shell sets its own."""
    config = _owner_image(settings)
    ops, repo, docker = _self_update_setup(settings, checkout, config)
    with mock.patch.dict(os.environ, _owner_console_env(config), clear=True):
        args = ops._helper_env_args()
        env = dockerctl.launch_env(args, ComposeTarget.from_settings(settings).environment(settings.compose_dir),
                                   ComposeTarget.from_settings(settings))
    assert env["PWD"] == os.path.realpath(settings.compose_dir)
    assert "PWD" not in [args[i + 1].split("=", 1)[0] for i in range(len(args) - 1) if args[i] == "-e"]
