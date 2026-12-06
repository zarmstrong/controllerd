"""Regression tests for the thirty-fourth review round's findings."""

import json
import os
import subprocess
import time

from conftest import FakeDocker

from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a changed-during-build record keeps the service stale even if the image
#    couldn't be inspected right after the build
def test_changed_during_build_without_image_stays_stale(settings, checkout):
    target = checkout / "app" / "Dockerfile"

    class Blind(FakeDocker):
        blind = False

        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            original = target.read_text()
            target.write_text(original + "# temporary\n")  # docker reads this ...
            target.write_text(original)  # ... then it's undone
            self.blind = True  # and the image can't be inspected afterwards
            return super().up_build(services, log, cancel)

        def images(self, containers):
            return {} if self.blind else super().images(containers)

    docker = Blind({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["image"] == ""
    docker.blind = False  # inspection works again
    ops.repos(refresh=True)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. a compose file edited and restored during the build
def test_compose_file_changed_during_build_is_stale(settings, checkout, tmp_path):
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n")

    class Watched(FakeDocker):
        def config_files(self):
            return [str(compose_file)]

        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            compose_file.write_text("services: {app: {build: {args: {X: B}}}}\n")  # compose reads B ...
            compose_file.write_text("services: {}\n")  # ... and A is back
            return super().up_build(services, log, cancel)

    docker = Watched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, lines = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == "changed-during-build"
    assert any("changed during the build" in line for line in lines)


# 3. COMPOSE_ENV_FILES selects the env files build args resolve from
def test_compose_env_files_feed_build_args(monkeypatch, tmp_path):
    cfg = {"services": {"app": {"build": {"context": "/opt/x", "args": {"FLAVOR": None}}}}}
    (tmp_path / ".env").write_text("FLAVOR=dotenv\n")
    (tmp_path / "prod.env").write_text("FLAVOR=one\n")
    monkeypatch.delenv("FLAVOR", raising=False)
    monkeypatch.setenv("COMPOSE_ENV_FILES", "prod.env")

    def config_hash():
        d = Docker(tmp_path)
        monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
        return d.compose_services()["app"]["config_hash"]

    first = config_hash()
    (tmp_path / ".env").write_text("FLAVOR=ignored now\n")
    assert config_hash() == first  # .env isn't read when COMPOSE_ENV_FILES is set
    (tmp_path / "prod.env").write_text("FLAVOR=two\n")
    assert config_hash() != first
    assert str(tmp_path / "prod.env") in Docker(tmp_path).config_files()


def test_config_files_follow_includes(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    (tmp_path / "sub").mkdir()
    (tmp_path / "docker-compose.yml").write_text(
        "include:\n  - sub/a.yml  # comment\n  # - sub/disabled.yml\n  - path: ./sub/b.yaml\nservices: {}\n"
    )
    (tmp_path / "sub" / "a.yml").write_text("include:\n  - c.yml\n")
    files = Docker(tmp_path).config_files()
    expected = [tmp_path / "docker-compose.yml", tmp_path / "sub" / "a.yml", tmp_path / "sub" / "b.yaml",
                tmp_path / "sub" / "c.yml", tmp_path / ".env",
                tmp_path / "sub" / ".env"]  # included projects read their own .env (r36)
    assert set(files) == {os.path.normpath(str(p)) for p in expected}
    assert not any("disabled" in f for f in files)
