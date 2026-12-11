"""Frozen CLI and helper contracts: argparse subcommands and options, the
self-update helper's `docker run` argv, the run lock, and the module boundary
(everything but `serve` runs without the web stack). See tests/compat/README.md."""

import json
import os
import signal
import subprocess
import sys

import pytest

from controllerd import cli, ops
from controllerd.jobs import FAILED, JobManager
from controllerd.store import Store

from . import layout
from ._golden import check, check_true, load
from .make_fixtures import cli_contract

SRC = str(layout.HERE.parents[1] / "src")
WEB_MODULES = ("fastapi", "uvicorn", "jinja2", "itsdangerous", "multipart", "python_multipart", "starlette")
# Every subcommand that touches git or Compose (their options include --wait-lock).
LOCKED = {"status": [], "update": ["--no-prompt"], "build": ["stack"], "switch": ["stack", "--yes"],
          "pull": ["postgres:16", "--yes"], "check": [],
          # Stage 3c: adopt reads (--show) and writes the binding under the run lock.
          "adopt": ["--show"]}


def test_cli_parser_contract():
    check("CLI subcommands, options, defaults and handlers (build_parser)",
          json.loads(json.dumps(cli_contract())), load("cli.json"))


def test_locked_commands_match_parser():
    commands = load("cli.json")["commands"]
    with_lock = {name for name, opts in commands.items() if any(o["dest"] == "wait_lock" for o in opts)}
    check("subcommands that take the run lock (--wait-lock)", with_lock, set(LOCKED))


@pytest.fixture
def restore_signals():
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for s, h in saved.items():
        signal.signal(s, h)


@pytest.mark.parametrize("cmd", sorted(LOCKED))
def test_every_git_or_compose_command_takes_run_lock(cmd, tmp_path, monkeypatch, capsys, restore_signals):
    data = tmp_path / "data"
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(data))
    store = Store(data)
    with store.run_lock():
        check_true("the run lock file is <data_dir>/run.lock", (data / "run.lock").is_file())
        code = cli.main([cmd, *LOCKED[cmd]])
    err = capsys.readouterr().err
    check(f"`controllerd {cmd}` refuses while another run holds run.lock (exit 75)", code, 75)
    check_true(f"`controllerd {cmd}` says why", "another controllerd run is in progress" in err, err)


def test_console_jobs_take_run_lock(tmp_path):
    store = Store(tmp_path / "data")
    manager = JobManager(store)
    with store.run_lock():
        job = manager.submit("check", "Check", "owner", lambda ctx: True)
        for _ in range(200):
            if manager.current() is None:
                break
            import time

            time.sleep(0.02)
    check("a console job refuses while another run holds run.lock", manager.get(job.id).status, FAILED)


def test_self_update_helper_argv(tmp_path):
    golden = load("helper.json")
    check("helper never passes these container variables through", sorted(ops._CONTAINER_ENV), golden["container_env"])
    check("helper sets these itself", sorted(ops._HELPER_SET), golden["helper_set"])
    check("helper waits this long for the run lock", ops.SELF_UPDATE_WAIT, golden["self_update_wait"])
    root = tmp_path / "deploy"
    paths = layout.make_deployment(root)
    from .test_compat_data import data_settings

    settings = data_settings(root, in_container=True, repo_root=paths["opt"])
    for clean, key in ((False, "plain"), (True, "require_clean")):
        env = dict(os.environ, **paths["env"])
        with pytest.MonkeyPatch.context() as mp:
            for k, v in env.items():
                mp.setenv(k, v)
            argv, passed = layout.helper_argv(settings, str(paths["stack"]), require_clean=clean)
            expected = ops._helper_env_names()
        check(f"self-update helper `docker run` argv ({key})", layout.normalize(argv, root), golden[key])
        check("helper passes the console's variables through by name only (difference shown)",
              sorted(set(passed) ^ set(expected)), [])
        check_true("helper never passes container or self-set variables",
                   not set(passed) & (set(golden["container_env"]) | set(golden["helper_set"])), str(passed))


PROBE = """
import sys
sys.argv = ["controllerd"] + sys.argv[1:]
from controllerd import cli
try:
    cli.main(sys.argv[1:])
except SystemExit:
    pass
bad = sorted(m for m in sys.modules if m.split(".")[0] in {mods!r})
print("WEB-MODULES:" + ",".join(bad))
"""


@pytest.mark.parametrize("args", [["--help"], *[[c, "--help"] for c in sorted(load("cli.json")["commands"]) if c != "serve"]])
def test_cli_does_not_import_the_web_stack(args, tmp_path):
    env = dict(os.environ, PYTHONPATH=SRC, PYTHONDONTWRITEBYTECODE="1")
    res = subprocess.run([sys.executable, "-c", PROBE.format(mods=set(WEB_MODULES)), *args],
                         capture_output=True, text=True, env=env, cwd=tmp_path, timeout=60)
    assert res.returncode == 0, res.stderr
    line = [x for x in res.stdout.splitlines() if x.startswith("WEB-MODULES:")][-1]
    check(f"`controllerd {' '.join(args)}` imports no web modules", line, "WEB-MODULES:")
