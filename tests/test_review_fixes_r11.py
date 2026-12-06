"""Regression tests for the eleventh review round's findings."""

import json
import os
import subprocess
import threading
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.config import Settings, _load_env_file
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. compose-style inline comments in .env
def test_env_inline_comments(tmp_path):
    env = tmp_path / ".env"
    env.write_text('A=3600 # hourly\nB="x # not a comment" # but this is\nC=a#b\nD=\'q\'\n')
    assert _load_env_file(env) == {"A": "3600", "B": "x # not a comment", "C": "a#b", "D": "q"}


def test_settings_survive_commented_interval(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("CONTROLLERD_CHECK_INTERVAL=600 # ten minutes\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env))
    monkeypatch.delenv("CONTROLLERD_CHECK_INTERVAL", raising=False)
    assert Settings.from_env().check_interval == 600


# 2. every replica's image counts
def test_running_lists_every_replica(monkeypatch):
    d = Docker("/tmp")
    rows = "\n".join(json.dumps(r) for r in [
        {"Service": "web", "Name": "p-web-1", "State": "running"},
        {"Service": "web", "Name": "p-web-2", "State": "running"},
    ])
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, rows, ""))
    assert d.running() == {"web": ["p-web-1", "p-web-2"]}


def test_replicas_on_different_images_are_stale(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        running={"app": ["app_1", "app_2"]},
                        image_ids={"app_1": "sha256:new", "app_2": "sha256:old"})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 3. directory permissions and empty directories count
def test_directory_mode_change_is_stale(settings, docker_for, checkout):
    commit(checkout, "app/static/a.css", "a\n")
    (checkout / "app" / "static").chmod(0o755)
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "static").chmod(0o700)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_new_empty_directory_is_stale(settings, docker_for, checkout):
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "uploads").mkdir()
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. actions discover under the job's token
def test_action_discovery_uses_job_token(settings, docker_for, monkeypatch):
    token = CancelToken()
    seen = []
    real = engine.discover

    def spy(*a, **kw):
        seen.append(kw.get("cancel"))
        return real(*a, **kw)

    monkeypatch.setattr(engine, "discover", spy)
    ops, _ = make_ops(settings, docker_for(), cancel=token)
    ops.repos()
    assert seen == [token]


# 5. waiting for the notification lock can be cancelled
def test_notify_lock_wait_is_cancellable(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    token = CancelToken()
    held = threading.Event()
    release = threading.Event()

    def holder():
        with store.lock("notify"):
            held.set()
            release.wait(10)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    threading.Timer(0.5, token.cancel).start()
    t0 = time.monotonic()
    with pytest.raises(Cancelled):
        notify.notify(settings, store, {"started_at": 1.0, "repos": []}, lambda _l: None, lambda u, c: None, cancel=token)
    assert time.monotonic() - t0 < 3
    release.set()
    t.join()


# 6. build secrets are inputs: replacing the file makes the service stale
def test_build_secret_file_change_is_stale(settings, checkout, tmp_path):
    secret = tmp_path / "token.txt"
    secret.write_text("v1\n")
    spec = {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "secret_files": [str(secret)]}
    docker = FakeDocker({"app": spec})
    ops, _ = make_ops(settings, docker)
    assert not ops.status(ops.find("checkout"), fetch=False).blockers  # outside secrets don't block
    assert ops.build(ops.find("checkout"))
    time.sleep(0.01)
    secret.write_text("v2-longer\n")
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]
    assert "v2" not in (settings.data_dir / "state.json").read_text()


def test_parser_reads_build_secret_files(monkeypatch):
    cfg = {"services": {"app": {"build": {"context": "/opt/x", "secrets": ["tok", {"source": "env_secret"}]}}},
           "secrets": {"tok": {"file": "/run/secrets/tok"}, "env_secret": {"environment": "TOKEN"}}}
    d = Docker("/tmp")
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    assert d.compose_services()["app"]["build"]["secret_files"] == ["/run/secrets/tok"]
