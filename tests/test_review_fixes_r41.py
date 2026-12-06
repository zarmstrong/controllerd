"""Regression tests for the forty-first review round's findings."""

import os
import threading
import time

from conftest import FakeDocker

from controllerd import cli, engine, notify
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


# 1. files a service extends are watched
def test_extends_file_is_watched(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  app:\n"
        "    extends:\n"
        "      file: common/base.yml\n"
        "      service: base\n"
        "  other:\n"
        "    extends: {file: 'flow.yaml', service: x}\n"
        "    env_file: not-this.yml\n"
    )
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "common" / "base.yml")) in files
    assert os.path.normpath(str(tmp_path / "flow.yaml")) in files
    assert not any(f.endswith("not-this.yml") for f in files)


def _cli(settings, checkout, monkeypatch):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(cli, "Ops", lambda s, st, log: Ops(s, st, log, docker=docker))
    args = cli.build_parser().parse_args(["build", "--", str(checkout)])
    args.wait_lock = 5
    return args


# 2. the CLI's cleanup happens under the run lock
def test_cli_cleanup_runs_under_the_lock(settings, checkout, monkeypatch):
    args = _cli(settings, checkout, monkeypatch)
    store = Store(settings.data_dir)
    held = []
    real = cli._after_action

    def after(ops, st, targets):
        # another process trying the run lock now must not get it
        got = []

        def probe():
            try:
                with store.run_lock(timeout=0.2):
                    got.append(True)
            except Exception:  # noqa: BLE001 - lock busy
                got.append(False)

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        held.append(got == [False])
        return real(ops, st, targets)

    monkeypatch.setattr(cli, "_after_action", after)
    assert cli.cmd_build(settings, store, args) == 0
    assert held == [True]


# 3. a local CLI action doesn't clear an unresolved fetch failure's record
def test_cli_cleanup_keeps_unresolved_fetch_error(settings, checkout, monkeypatch):
    args = _cli(settings, checkout, monkeypatch)
    store = Store(settings.data_dir)
    path = str(checkout)
    store.save_snapshot({"started_at": time.time() - 60, "repos": [{
        "path": path, "name": "checkout", "state": engine.ERROR, "error": "fetch failed: unreachable",
        "remote_head": "h", "behind": 0, "default_branch": "main", "blockers": ["fetch failed: unreachable"],
        "head": "a", "stale_services": [], "branch": "main"}]})
    store.write("notified.json", {path: engine.ERROR, path + notify.ERROR_SUFFIX: "1"})
    assert cli.cmd_build(settings, store, args) == 0
    notified = store.read("notified.json", {})
    assert path + notify.ERROR_SUFFIX in notified  # the outage isn't announced again
