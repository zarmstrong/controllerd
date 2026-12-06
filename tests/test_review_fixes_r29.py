"""Regression tests for the twenty-ninth review round's findings."""

import json
import subprocess

import pytest
from conftest import FakeDocker

from controllerd.dockerctl import Docker
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a dependency recreated by a build that then failed stays stale
def test_failed_build_marks_recreated_dependency(settings, checkout):
    class Partial(FakeDocker):
        def up_build(self, services, log, cancel=None):
            self.image_ids["dep_c"] = "sha256:dep-recreated"  # dep came up first ...
            return 1  # ... then the selected service failed

    docker = Partial(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        deps={"app": ["dep"]},
    )
    ops, _ = make_ops(settings, docker)
    assert not ops.build(ops.find("checkout"), ["app"])
    ops.repos(refresh=True)
    assert set(ops.status(ops.find("checkout"), fetch=False).stale_services) == {"app", "dep"}


def test_successful_build_restores_untouched_dependency_record(settings, checkout):
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        deps={"app": ["dep"]},
    )
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["dep"])
    before = ops.store.built()["dep"]
    assert ops.build(ops.find("checkout"), ["app"])  # dep_c not recreated
    assert ops.store.built()["dep"] == before


# 2. build args compose takes from the environment are part of the settings
def _hash(monkeypatch, tmp_path, cfg):
    d = Docker(tmp_path)
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    return {n: s["config_hash"] for n, s in d.compose_services().items()}


def test_env_resolved_build_args_change_config_hash(monkeypatch, tmp_path):
    cfg = {"services": {"app": {"build": {"context": "/opt/x", "args": {"FLAVOR": None}}},
                        "plain": {"build": {"context": "/opt/y", "args": {"FIXED": "1"}}}}}
    monkeypatch.delenv("FLAVOR", raising=False)
    (tmp_path / ".env").write_text("FLAVOR=from-dotenv\n")
    first = _hash(monkeypatch, tmp_path, cfg)
    monkeypatch.setenv("FLAVOR", "from-shell")  # the shell overrides .env
    second = _hash(monkeypatch, tmp_path, cfg)
    assert first["app"] != second["app"] and first["plain"] == second["plain"]
    (tmp_path / ".env").write_text("FLAVOR=changed\n")
    monkeypatch.delenv("FLAVOR")
    assert _hash(monkeypatch, tmp_path, cfg)["app"] not in (first["app"], second["app"])


# 3. the clean-tree check comes after the record writes, right before docker
def test_edit_during_marker_write_stops_automatic_build(settings, docker_for, upstream, checkout, monkeypatch):
    upstream.push("app/new.py", "new\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    real = Store.set_builds
    edited = []

    def slow_write(self, records):
        if not edited:
            edited.append(1)
            with open(checkout / "app" / "Dockerfile", "a") as fh:
                fh.write("# saved while state.json was written\n")
        return real(self, records)

    monkeypatch.setattr(Store, "set_builds", slow_write)
    before = ops.store.built()
    with pytest.raises(ActionError, match="changed since the check"):
        ops.update(ops.find("checkout"))
    assert docker.builds == [] and ops.store.built() == before  # markers rolled back
