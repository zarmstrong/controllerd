"""Stage 3a of issue #12, review round 9: one regression test per finding,
each failing on the code under review (acfd09c) by its behaviour:

1. the self-update helper starts through `sh -c` (dash in the image), which
   sets or resets IFS, OPTIND, PPID, PWD (and owns PS1, PS2, PS4, LINENO,
   OLDPWD, SHLVL and `_`) before it execs controllerd: the helper's values
   are the shell's, so CONTROLLERD_COMPOSE_ENV_PASSTHROUGH refuses those
   names like the other helper-differing ones. A second test runs the
   helper's own script (as the console launches it) through /bin/sh and
   shows IFS and OPTIND change;
2. controllerd's compose settings (CONTROLLERD_COMPOSE_ENV_MODE, _FILES,
   _PROJECT, _PASSTHROUGH) read from an env file the helper may not see
   (CONTROLLERD_ENV_FILE outside what it mounts) reach the helper anyway:
   each is passed by name (`-e NAME`, the golden's placeholder; since
   round 10 under its private name, helperenv.HELPER_SETTING_NAMES), with the
   value the console used in the `docker run` process environment (never
   on its command line or in the log). Read from the process environment,
   the helper gets them as before.

Fake-backed only (the fake daemon behind procs.run, FakeDocker), except
the /bin/sh test, which runs the host's /bin/sh (skipped without one)."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys

import pytest
from test_compose_target_env import FILES, MODE, PASSTHROUGH, PROJECT, adopt
from test_review_fixes_s3a_helper import _stack
from test_review_fixes_s3a_r5 import _self_update_setup

from controllerd import engine
from controllerd.composeenv import HELPER_SETTING_NAMES, ComposeTarget
from controllerd.config import ConfigError, Settings
from controllerd.ops import Ops
from controllerd.store import Store

# -- 1. names the helper's `sh -c` sets or resets ------------------------------------------

SHELL_NAMES = ["IFS", "OPTIND", "PPID", "PS1", "PS2", "PS4", "LINENO", "PWD", "OLDPWD", "SHLVL", "_"]


@pytest.mark.parametrize("name", SHELL_NAMES)
def test_passthrough_refuses_names_the_helpers_shell_sets(name, settings, monkeypatch):
    with pytest.raises(ConfigError, match=f"names {name}, which differs between the console and its self-update"):
        dataclasses.replace(settings, compose_env_mode="isolated", compose_env_passthrough=["TZ", name])
    monkeypatch.setenv(PASSTHROUGH, json.dumps(["TZ", name]))
    with pytest.raises(ConfigError) as exc:
        Settings.from_env()
    msg = str(exc.value)
    assert f"{PASSTHROUGH}[1] names {name}" in msg and "self-update helper" in msg


def _launched_script(settings, checkout):
    """The `sh -c` script of the helper the console launches (from the
    `docker run` arguments, not a copy)."""
    config = {"Env": [f"{n}={os.environ[n]}" for n in ("HOME", "PATH") if n in os.environ], "User": ""}
    ops, repo, docker = _self_update_setup(settings, checkout, config)
    assert ops._self_update(repo) is True
    (args,) = docker.detached
    image = args.index("--entrypoint")
    assert args[image + 1] == "sh" and args[image + 3] == "-c"
    return args[image + 4]


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="no /bin/sh")
def test_the_helpers_shell_rewrites_ifs_and_optind(settings, checkout, tmp_path):
    script = _launched_script(settings, checkout)
    log = tmp_path / "helper.log"
    probe = "import json, os; print(json.dumps({n: os.environ.get(n) for n in ('IFS', 'OPTIND')}))"
    env = dict(os.environ, IFS="x", OPTIND="7")
    res = subprocess.run(["/bin/sh", "-c", script, "sh", str(log), sys.executable, "-I", "-c", probe],
                         env=env, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    seen = json.loads(log.read_text())
    # What the console's process had is not what the helper's process gets.
    assert seen["IFS"] != "x" and seen["OPTIND"] != "7", seen


# -- 2. compose settings from an env file the helper may not read ----------------------------

APP_VALUE = "r9-build-arg-value"


@pytest.mark.parametrize("source", ["env file", "process"])
def test_compose_settings_from_an_env_file_reach_the_helper(source, settings, tmp_path, monkeypatch):
    s, daemon = _stack(settings, tmp_path, monkeypatch, "isolated")
    values = {MODE: "isolated", FILES: json.dumps(list(s.compose_files)), PROJECT: s.compose_project,
              PASSTHROUGH: json.dumps(["APP_ARG"])}
    for name in values:
        monkeypatch.delenv(name, raising=False)
    outside = tmp_path / "elsewhere" / "controllerd.env"  # not under /opt: the helper doesn't mount it
    outside.parent.mkdir()
    assert not str(outside).startswith("/opt/")
    if source == "env file":
        outside.write_text("".join(f"{k}='{v}'\n" for k, v in values.items()))
    else:
        outside.write_text("")
        for k, v in values.items():
            monkeypatch.setenv(k, v)
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(outside))
    monkeypatch.setenv("CONTROLLERD_COMPOSE_DIR", str(s.compose_dir))
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(s.data_dir))
    monkeypatch.setenv("CONTROLLERD_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("CONTROLLERD_IN_CONTAINER", "1")
    monkeypatch.setenv("APP_ARG", APP_VALUE)
    console = Settings.from_env()
    target = ComposeTarget.from_settings(console)
    assert target == ComposeTarget("isolated", ("APP_ARG",), s.compose_project, tuple(s.compose_files))

    adopt(console, daemon)  # stage 3c: the settings read from the env file (APP_ARG passed through), adopted
    lines = []
    ops = Ops(console, Store(console.data_dir), lines.append)
    assert ops._self_update(engine.RepoInfo(str(tmp_path / "controllerd"))) is True
    (run,) = [c for c in daemon.calls if c[0] == "run" and c[1][:3] == ["docker", "run", "-d"]]
    argv, launch_env = run[1], run[3]
    named = {argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-e"}
    for name, value in values.items():
        # By name, under the private name (round 10: the real name only
        # when the console's process has it, as any other variable).
        private = HELPER_SETTING_NAMES[name]
        assert private in named  # by name: the helper takes it from the launch's environment
        assert launch_env[private] == value  # what the console used, wherever it was read
        assert (name in named) == (source == "process")
    assert launch_env["APP_ARG"] == APP_VALUE
    # Values are never on the command line or in the log.
    logged = "\n".join(lines)
    for value in (values[FILES], values[PASSTHROUGH], APP_VALUE):
        assert not [a for a in argv if value in a] and value not in logged

    # The helper (its process environment: what the launch passed by name;
    # the console's env file out of its sight) selects the same target.
    for k in list(os.environ):
        if k.startswith("CONTROLLERD_COMPOSE_"):
            monkeypatch.delenv(k)
    for name in named:
        if name in launch_env:
            monkeypatch.setenv(name, launch_env[name])
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(tmp_path / "not-mounted.env"))
    helper = Settings.from_env()
    assert ComposeTarget.from_settings(helper) == target
