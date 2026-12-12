"""Stage 3a of issue #12, review round 10: one regression test per finding,
each failing on the code under review (877e917) by its behaviour (names
that revision doesn't have are looked up with fallbacks, so it fails on an
assertion, not an import):

1. the helper's own script assigns `log` (`log=$1; ...`) before it execs
   controllerd, so an exported `log` changes in the helper: the names the
   script assigns are read from the script (helperenv.script_assignments)
   and CONTROLLERD_COMPOSE_ENV_PASSTHROUGH refuses them alongside the
   shell's. The real-/bin/sh test runs the launched script and checks that
   every name it changes (shell's or script's, `log` among them) is refused;
2. round 9 forwarded the effective CONTROLLERD_COMPOSE_* settings under
   their own names, so when the console read them from its .env file the
   helper's Compose (inherit mode) saw them and the console's didn't. They
   now travel under private names (CONTROLLERD_HELPER_COMPOSE_*) that the
   helper's Settings.from_env reads first and the compose policy always
   drops; the settings' own names reach the helper only from the console's
   process environment, and the pass-through list refuses both.

Fake-backed only (the fake daemon behind procs.run), except the /bin/sh
test, which runs the host's /bin/sh (skipped without one)."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
from unittest import mock

import pytest
from test_compose_target_env import FILES, MODE, PASSTHROUGH, PROJECT, adopt
from test_review_fixes_s3a_helper import _stack
from test_review_fixes_s3a_r9 import SHELL_NAMES, _launched_script

from controllerd import composeenv, config, engine, helperenv, procs
from controllerd.composeenv import ComposeTarget
from controllerd.config import ConfigError, Settings
from controllerd.ops import HELPER_SCRIPT, Ops
from controllerd.store import Store


def _refuses(settings, name, match):
    with pytest.raises(ConfigError, match=match):
        dataclasses.replace(settings, compose_env_mode="isolated", compose_env_passthrough=["TZ", name])


# -- 1. names the helper's script assigns ----------------------------------------------------

# 877e917 has no parser: nothing found, so the assertions below fail.
script_assignments = getattr(helperenv, "script_assignments", lambda _script: set())


@pytest.mark.parametrize("script, names", [
    (HELPER_SCRIPT, {"log"}),
    ('a=1 b=2 cmd c=3; d=4', {"a", "b", "d"}),  # leading words only: c=3 is an argument
    ('if true; then e=1; fi && f=2 || g=3 | h=4 & i=5', {"e", "f", "g", "h", "i"}),
    ('for j in 1 2; do k=$j; done', {"j", "k"}),
    ('echo "l=1; m=2" \'n=1;o=2\' p\\;q=1', set()),  # quoted or escaped separators split nothing
    ('export r=1; s', set()),
])
def test_script_assignments_reads_each_commands_leading_assignments(script, names):
    assert script_assignments(script) == names


@pytest.mark.parametrize("name", sorted(script_assignments(HELPER_SCRIPT) | {"log"}))
def test_passthrough_refuses_names_the_helpers_script_assigns(name, settings, monkeypatch):
    _refuses(settings, name, f"names {name}, which differs between the console and its self-update")
    monkeypatch.setenv(PASSTHROUGH, json.dumps(["TZ", name]))
    with pytest.raises(ConfigError, match=rf"{PASSTHROUGH}\[1\] names {name}"):
        Settings.from_env()


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="no /bin/sh")
def test_every_name_the_helpers_shell_or_script_changes_is_refused(settings, checkout, tmp_path):
    script = _launched_script(settings, checkout)
    assert script == HELPER_SCRIPT
    assert script_assignments(script) == {"log"}
    log = tmp_path / "helper.log"
    probe = "import json, os; print(json.dumps(dict(os.environ)))"
    # The console's environment with every shell/script name set (OPTIND
    # numeric: dash refuses to start on anything else).
    given = dict(os.environ, **{n: f"r10-{n}" for n in SHELL_NAMES + ["log"]})
    given.update(IFS="x", OPTIND="7")
    # Not a shell variable name: dash drops it before the exec (round 12;
    # the console's parity check, which reads the helper's environment
    # back, refuses it: test_review_fixes_s3a_r12b.py, _r15.py).
    given["APP.TAG"] = "r10-x"
    res = subprocess.run(["/bin/sh", "-c", script, "sh", str(log), sys.executable, "-I", "-c", probe],
                         env=given, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    seen = json.loads(log.read_text())
    assert "APP.TAG" not in seen
    changed = {n for n in set(given) | set(seen) if given.get(n) != seen.get(n)} - {"APP.TAG"}
    assert {"log", "IFS", "OPTIND"} <= changed, changed
    # Whatever this /bin/sh changes, the pass-through list refuses.
    assert changed <= set(config.COMPOSE_ENV_HELPER_DIFFERS), changed - set(config.COMPOSE_ENV_HELPER_DIFFERS)
    for name in changed:
        _refuses(settings, name, f"names {name}, which differs")


# -- 2. the effective settings reach the helper under private names --------------------------

SETTINGS = [MODE, PASSTHROUGH, PROJECT, FILES]
PRIVATE = {name: "CONTROLLERD_HELPER_" + name[len("CONTROLLERD_"):] for name in SETTINGS}


@pytest.mark.parametrize("name", SETTINGS + sorted(PRIVATE.values()))
def test_passthrough_refuses_controllerds_compose_settings(name, settings):
    _refuses(settings, name, f"names {name}, one of controllerd's own Compose target settings.*"
                             "describe controllerd's selection, not the stack")


@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_compose_environment_never_has_the_private_names(mode, tmp_path, monkeypatch):
    for private in PRIVATE.values():
        monkeypatch.setenv(private, "x")
    env = composeenv.environment(mode, ["TZ"], compose_dir=str(tmp_path))
    assert not set(PRIVATE.values()) & set(env)
    if mode == "inherit":
        pwd = os.path.realpath(tmp_path)
        assert env == {**{k: v for k, v in procs.base_env().items() if k not in PRIVATE.values()}, "PWD": pwd,
                       **composeenv.NO_REMOTE_LOADERS}
        for private in PRIVATE.values():
            monkeypatch.delenv(private)
        # The console's: base_env() with PWD set to the compose directory.
        assert composeenv.environment(mode, compose_dir=str(tmp_path)) == {**procs.base_env(), "PWD": pwd,
                                                                           **composeenv.NO_REMOTE_LOADERS}


INTERPOLATED = "services:\n  app:\n    image: x/app:${CONTROLLERD_COMPOSE_PROJECT:-fallback}\n"


def _interpolate(env):
    """${NAME:-default}, as Compose interpolates it (the only form used here)."""
    return re.sub(r"\$\{(\w+):-([^}]*)\}", lambda m: env.get(m.group(1)) or m.group(2), INTERPOLATED)


def _container_env(argv, launch_env, image_env):
    """The helper container's process environment as `docker run` makes it:
    the image's ENV, then each `-e NAME=value`, and each `-e NAME` the
    launch's environment has (docker leaves an unset one out)."""
    env = dict(image_env)
    for i in range(len(argv) - 1):
        if argv[i] != "-e":
            continue
        name, sep, value = argv[i + 1].partition("=")
        if sep:
            env[name] = value
        elif name in launch_env:
            env[name] = launch_env[name]
    return env


@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_the_helpers_compose_interpolates_what_the_consoles_did(mode, settings, tmp_path, monkeypatch):
    s, daemon = _stack(settings, tmp_path, monkeypatch, mode)
    values = {MODE: mode, FILES: json.dumps(list(s.compose_files)), PROJECT: s.compose_project,
              PASSTHROUGH: json.dumps(["APP_ARG"] if mode == "isolated" else [])}
    for name in values:
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / "elsewhere" / "controllerd.env"  # the settings only here
    env_file.parent.mkdir()
    env_file.write_text("".join(f"{k}='{v}'\n" for k, v in values.items()))
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env_file))
    monkeypatch.setenv("CONTROLLERD_COMPOSE_DIR", str(s.compose_dir))
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("CONTROLLERD_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("CONTROLLERD_IN_CONTAINER", "1")
    monkeypatch.setenv("APP_ARG", "r10")
    console = Settings.from_env()
    target = ComposeTarget.from_settings(console)
    assert (target.mode, target.project) == (mode, s.compose_project)
    console_compose = target.environment(console.compose_dir)
    assert _interpolate(console_compose) == "services:\n  app:\n    image: x/app:fallback\n"

    adopt(console, daemon)  # stage 3c: the settings read from the env file, adopted
    ops = Ops(console, Store(console.data_dir), lambda _l: None)
    assert ops._self_update(engine.RepoInfo(str(tmp_path / "controllerd"))) is True
    (run,) = [c for c in daemon.calls if c[0] == "run" and c[1][:3] == ["docker", "run", "-d"]]
    argv, launch_env = run[1], run[3]
    image_env = dict(e.split("=", 1) for e in daemon.images["sha256:self"]["Config"]["Env"])
    helper_env = _container_env(argv, launch_env, image_env)
    env_file.unlink()  # the console's .env is out of the helper's sight

    with mock.patch.dict(os.environ, helper_env, clear=True):
        helper = Settings.from_env()
        helper_target = ComposeTarget.from_settings(helper)
        helper_compose = helper_target.environment(helper.compose_dir)
    assert helper_target == target  # the helper's settings are still the console's
    assert _interpolate(helper_compose) == _interpolate(console_compose)
    assert helper_compose["PWD"] == console_compose["PWD"] == os.path.realpath(console.compose_dir)
    assert not set(PRIVATE.values()) & set(helper_compose)
    for name in SETTINGS:  # not in the console's process environment: not the helper's either
        assert name not in helper_env
