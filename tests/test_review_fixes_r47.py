"""Regression tests for the forty-seventh review round's findings."""

import os
import subprocess

import pytest
from conftest import FakeDocker

from controllerd import dockerctl, procs
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


@pytest.fixture
def clean_env(monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES", "PART", "REGION"):
        monkeypatch.delenv(name, raising=False)


# 1. a service moved to another checkout isn't "adopted" by the age fallback
def test_service_moved_between_checkouts_is_stale(settings, checkout, tmp_path):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    assert ops.build(ops.find("checkout"), ["app"])
    record = ops.store.built()["app"]
    # The same image now runs for a service whose context moved to another checkout.
    ops.store.set_builds({"app": {**record, "repo": "/opt/elsewhere"}})
    ops.repos(refresh=True)
    assert "app" in ops.status(ops.find("checkout"), fetch=False).stale_services


# 2. flow-style include mappings
def test_flow_include_mappings(tmp_path, clean_env):
    (tmp_path / "docker-compose.yml").write_text(
        "include: [{path: child.yaml, env_file: [a.env, b.env]}, plain.yaml]\n"
        "services: {}\n"
    )
    (tmp_path / "child.yaml").write_text("include:\n  - {path: 'deep.yaml', project_directory: other}\n")
    files = Docker(tmp_path).config_files()
    for want in ("child.yaml", "a.env", "b.env", "plain.yaml", "deep.yaml", "other/.env"):
        assert os.path.normpath(str(tmp_path / want)) in files, want
    assert not any("{" in f for f in files)


# 3. an included .env can use the including project's variables
def test_included_env_interpolates_parent_values(tmp_path, clean_env):
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / ".env").write_text("REGION=production\n")
    (tmp_path / "docker-compose.yml").write_text("include:\n  - sub/compose.yaml\n")
    (sub / ".env").write_text("PART=${REGION}-part\n")
    (sub / "compose.yaml").write_text("include:\n  - ${PART}.yaml\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(sub / "production-part.yaml")) in files


# 4. an interrupted launch removes the helper the daemon may still start
def test_interrupted_launch_removes_helper(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, timeout=None, **kw):
        calls.append(list(cmd))
        if cmd[:3] == ["docker", "run", "-d"]:
            raise KeyboardInterrupt()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(procs, "run", fake_run)
    with pytest.raises(KeyboardInterrupt):
        Docker(tmp_path).run_detached(["--name", "helper-3", "image"], lambda _l: None)
    assert ["docker", "rm", "-f", "helper-3"] in calls


# 5. reconciliation stays within its budget, removal included
@pytest.mark.parametrize("stop_time", [0.0, procs.GRACE])
def test_reconcile_is_bounded(tmp_path, monkeypatch, stop_time):
    clock = [0.0]
    calls = []

    def fake_run(cmd, timeout=None, **kw):
        calls.append(list(cmd))
        if cmd[:3] == ["docker", "run", "-d"]:
            clock[0] += dockerctl.DETACHED_TIMEOUT
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        clock[0] += timeout + stop_time  # each call times out (and maybe takes the whole grace to stop)
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0, "created\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(procs, "run", fake_run)
    monkeypatch.setattr(dockerctl.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dockerctl.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    Docker(tmp_path).run_detached(["--name", "helper-4", "image"], lambda _l: None)
    assert clock[0] <= dockerctl.DETACHED_TIMEOUT + dockerctl.RECONCILE_TIMEOUT
    assert (["docker", "rm", "-f", "helper-4"] in calls) is (stop_time == 0)  # no time left otherwise
    # with the grace for the launch's own timeout: inside the shutdown wait
    from controllerd.jobs import SHUTDOWN_WAIT
    assert dockerctl.DETACHED_TIMEOUT + procs.GRACE + dockerctl.RECONCILE_TIMEOUT < SHUTDOWN_WAIT
