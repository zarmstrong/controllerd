"""Stage 3a of issue #12, review round 12: one regression test per finding,
each failing on the code under review (5173911) by its behaviour (names
that revision doesn't have are looked up with fallbacks, so it fails on an
assertion, not an import):

1. the helper/console parity check left out every CONTROLLERD_* name,
   custom ones included. Inherit mode hands Compose all of them, so an
   image's `ENV CONTROLLERD_BUILD_TAG=image-only` reached the helper's
   Compose and not the console's (which has none) unnoticed. The check now
   leaves out exactly the names controllerd defines (config.CONTROLLERD_NAMES,
   read from Settings.from_env's code, with the Compose target settings,
   their private names and the helper-set ones) and compares any other; and
   CONTROLLERD_COMPOSE_ENV_PASSTHROUGH refuses every CONTROLLERD_* name;
2. the helper's shell (dash) drops environment entries whose name isn't a
   shell variable name (`APP.TAG`) before it execs controllerd; the model
   of the helper's environment kept them, so parity passed while the
   helper's Compose lost them. The model drops them (helperenv.SHELL_NAME),
   checked against the host's real /bin/sh, and the check refuses;
3. an action that failed before attempting any step (a Docker error in
   discovery: CONTROLLERD_COMPOSE_FILES naming a missing file) still ran
   the after-action refresh, whose own lookup failed too and wrote
   notified.json (notify.outdate). Whether to refresh is now decided from
   the attempted-steps record (Ops.attempted), whatever ended the action.

Fake-backed only (FakeDocker, the fake daemon behind procs.run), except the
/bin/sh test, which runs the host's /bin/sh (skipped without one)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from unittest import mock

import pytest
from test_compose_target_env import data_files
from test_review_fixes_s3a_r1 import StackDaemon
from test_review_fixes_s3a_r5 import _self_update_setup
from test_review_fixes_s3a_r12 import _owner_console_env, _owner_image

from controllerd import cli, config, helperenv
from controllerd.config import ConfigError, Settings
from controllerd.ops import HELPER_SCRIPT, TargetRefusal
from controllerd.store import Store

# 5173911 has neither: nothing is left out but HOSTNAME and the prefix, no name is dropped.
CONTROLLERD_NAMES = getattr(config, "CONTROLLERD_NAMES", frozenset())
SHELL_NAME = getattr(helperenv, "SHELL_NAME", None)


def _refused(settings, checkout, cfg, console_env) -> str:
    ops, repo, docker = _self_update_setup(settings, checkout, cfg)
    with mock.patch.dict(os.environ, console_env, clear=True):
        with pytest.raises(TargetRefusal) as exc:
            ops._self_update(repo)
    assert docker.detached == []  # nothing launched
    return str(exc.value)


def _self_updates(settings, checkout, cfg, console_env) -> None:
    ops, repo, docker = _self_update_setup(settings, checkout, cfg)
    with mock.patch.dict(os.environ, console_env, clear=True):
        assert ops._self_update(repo) is True
    assert len(docker.detached) == 1


# -- 1. custom CONTROLLERD_* names are compared ------------------------------------------------

def test_a_custom_controllerd_name_only_the_image_sets_is_refused(settings, checkout):
    assert settings.compose_env_mode == "inherit"  # Compose gets every name the console has
    cfg = _owner_image(settings)
    cfg["Env"].append("CONTROLLERD_BUILD_TAG=image-only")
    console_env = _owner_console_env(cfg)
    del console_env["CONTROLLERD_BUILD_TAG"]  # the console's own environment lacks it
    msg = _refused(settings, checkout, cfg, console_env)
    assert "the console's CONTROLLERD_BUILD_TAG differs from what its self-update helper would get" in msg, msg
    assert "the console has no CONTROLLERD_BUILD_TAG" in msg and "image-only" not in msg

    # Equal on both sides: no refusal.
    _self_updates(settings, checkout, cfg, {**console_env, "CONTROLLERD_BUILD_TAG": "image-only"})

    # The names controllerd defines stay out of the comparison, the ones
    # Settings.from_env reads included: an image-only one passes.
    cfg = _owner_image(settings)
    cfg["Env"].append("CONTROLLERD_CHECK_INTERVAL=5")
    _self_updates(settings, checkout, cfg, _owner_console_env(_owner_image(settings)))

    # Those are read from the code: every name from_env looks up is there.
    read = {"CONTROLLERD_ENV_FILE"}  # from_env reads it from os.environ itself
    real_get = config._get
    with mock.patch.object(config, "_get", lambda name, *a: read.add(name) or real_get(name, *a)):
        Settings.from_env()
    assert read <= CONTROLLERD_NAMES, sorted(read - CONTROLLERD_NAMES)
    assert {"CONTROLLERD_PUBLIC_URL", "CONTROLLERD_CHECK_INTERVAL"} <= read
    assert set(helperenv.SETTING_NAMES) | set(helperenv.HELPER_SETTING_NAMES.values()) <= CONTROLLERD_NAMES
    assert helperenv.HELPER_SET <= CONTROLLERD_NAMES
    assert "CONTROLLERD_BUILD_TAG" not in CONTROLLERD_NAMES

    # And the pass-through list refuses the prefix outright.
    with pytest.raises(ConfigError, match=r"CONTROLLERD_COMPOSE_ENV_PASSTHROUGH\[1\] names CONTROLLERD_BUILD_TAG: "
                                          r"the CONTROLLERD_ prefix belongs to controllerd's own settings"):
        config.parse_compose_passthrough(["TZ", "CONTROLLERD_BUILD_TAG"])


# -- 2. names the helper's shell drops ---------------------------------------------------------

DROPPED = {"APP.TAG", "A-B", "9X"}


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="no /bin/sh")
def test_names_the_helpers_shell_drops_are_dropped_by_the_model_and_refused(settings, checkout, tmp_path):
    # The real /bin/sh, running the helper's script: the names that aren't
    # shell variable names are gone from what it execs.
    log = tmp_path / "helper.log"
    probe = "import json, os; print(json.dumps(dict(os.environ)))"
    given = {"PATH": os.environ["PATH"], "HOME": "/root", "APP_TAG": "kept", **{n: "x" for n in DROPPED}}
    res = subprocess.run(["/bin/sh", "-c", HELPER_SCRIPT, "sh", str(log), sys.executable, "-I", "-c", probe],
                         env=given, capture_output=True, text=True, timeout=30, cwd=tmp_path)
    assert res.returncode == 0, res.stderr
    seen = json.loads(log.read_text())
    assert {n for n in given if n not in seen} == DROPPED
    assert seen["APP_TAG"] == "kept"
    # The model agrees, name for name.
    model = helperenv.helper_process_env({"Env": [], "WorkingDir": str(tmp_path)}, given)
    assert {n for n in given if n not in model} == DROPPED
    assert SHELL_NAME is not None and not any(SHELL_NAME.fullmatch(n) for n in DROPPED)

    # The console (inherit) has the image's APP.TAG; its helper's controllerd
    # never will: refused, with the reason, and nothing launched.
    cfg = _owner_image(settings)
    cfg["Env"].append("APP.TAG=x")
    console_env = _owner_console_env(cfg)
    assert console_env["APP.TAG"] == "x"
    msg = _refused(settings, checkout, cfg, console_env)
    assert "the console's Compose gets APP.TAG, which its self-update helper's shell (`sh -c`) drops" in msg, msg
    assert "not a shell variable name" in msg


# -- 3. nothing attempted: no refresh, no notify write -----------------------------------------

class MissingFileDaemon(StackDaemon):
    """`docker compose -f missing.yml ...` fails as Compose does."""

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        cmd = list(cmd)
        if cmd[:2] == ["docker", "compose"]:
            for i, arg in enumerate(cmd[:-1]):
                if arg == "-f" and not os.path.exists(cmd[i + 1]):
                    self.calls.append(("run", cmd, cwd, env))
                    return subprocess.CompletedProcess(cmd, 1, "", f"open {cmd[i + 1]}: no such file or directory")
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


@pytest.fixture
def keep_signals():
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    yield
    for s, handler in saved.items():
        signal.signal(s, handler)


@pytest.mark.parametrize("command", [["build"], ["switch", "--yes"]])
def test_a_discovery_failure_before_any_step_leaves_snapshot_and_notices_alone(command, settings, checkout, tmp_path,
                                                                             monkeypatch, capsys, keep_signals):
    compose = tmp_path / "docker"
    compose.mkdir()
    missing = compose / "missing.yml"
    for name, value in {
        "CONTROLLERD_DATA_DIR": str(settings.data_dir), "CONTROLLERD_COMPOSE_DIR": str(compose),
        "CONTROLLERD_REPO_ROOT": str(tmp_path), "CONTROLLERD_ENV_FILE": str(tmp_path / "no.env"),
        "CONTROLLERD_COMPOSE_ENV_MODE": "isolated", "CONTROLLERD_COMPOSE_FILES": json.dumps([str(missing)]),
        "CONTROLLERD_CHECK_IMAGES": "0",
    }.items():
        monkeypatch.setenv(name, value)
    daemon = MissingFileDaemon().install(monkeypatch)
    store = Store(settings.data_dir)
    store.save_snapshot({"checked_at": 1, "started_at": 1, "fetched": True, "repos": [], "skipped": [],
                         "images": [], "images_error": ""})
    store.update("notified.json", {}, lambda n: {**n, "seen_at": 1, "keys": ["older-check"]})
    before = data_files(settings.data_dir)

    code = cli.main([*command, str(checkout)])
    err = capsys.readouterr().err
    assert code == 1 and "no such file or directory" in err, err
    assert any(c[1][:2] == ["docker", "compose"] for c in daemon.calls)  # it did fail in discovery

    after = data_files(settings.data_dir)
    for files in (before, after):
        for lock in ("run.lock", "snapshot.json.lock", "notified.json.lock"):
            files.pop(lock, None)
    assert after == before  # snapshot.json and notified.json byte-for-byte unchanged
