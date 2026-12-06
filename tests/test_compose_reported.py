"""The compose configuration as compose itself reports it (replacing a
hand-written reader of compose files): build settings from `docker compose
config`, the interpolation environment from `config --environment`, and
"changed during the build" as a difference in compose's resolved settings."""

import shutil
import subprocess

import pytest
from conftest import FakeDocker

from controllerd import engine
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


def _compose_available() -> bool:
    if not shutil.which("docker"):
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0


needs_compose = pytest.mark.skipif(not _compose_available(), reason="docker compose not installed")


def make_ops(settings, docker):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker), lines


# -- real compose: only `docker compose config` (reads files, touches nothing) --

@pytest.fixture
def project(tmp_path, monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES", "COMPOSE_DISABLE_ENV_FILE", "FLAVOR",
                 "COMPOSE_PROFILES", "COMPOSE_PROJECT_NAME", "DOCKER_DEFAULT_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "app").mkdir()
    (tmp_path / "parts").mkdir()
    (tmp_path / "docker-compose.yml").write_text(
        "name: cdtest\n"
        "include:\n  - parts/extra.yml\n"
        "services:\n"
        "  app:\n"
        "    build:\n"
        "      context: ./app\n"
        "      args: [FLAVOR]\n"
    )
    (tmp_path / "parts" / "extra.yml").write_text(
        "services:\n  side:\n    build:\n      context: ../app\n      args:\n        MODE: ${MODE:-plain}\n"
    )
    (tmp_path / ".env").write_text("FLAVOR=from-dotenv\n")
    return tmp_path


@needs_compose
def test_build_args_follow_compose_env(project, monkeypatch):
    d = Docker(project)
    first = d.compose_services()["app"]["config_hash"]
    (project / ".env").write_text("FLAVOR=other\n")
    assert d.compose_services()["app"]["config_hash"] != first
    assert d.compose_env()["FLAVOR"] == "other"


@needs_compose
def test_disabled_env_file_is_respected(project, monkeypatch):
    d = Docker(project)
    with_file = d.compose_services()["app"]["config_hash"]
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "1")
    assert "FLAVOR" not in d.compose_env()  # compose no longer reads .env
    assert d.compose_services()["app"]["config_hash"] != with_file


@needs_compose
def test_included_file_change_shows_in_snapshot(project):
    d = Docker(project)
    before = d.config_snapshot()
    assert d.config_snapshot() == before  # stable
    # An included file, found by compose itself (no list of files kept here).
    (project / "parts" / "extra.yml").write_text(
        "services:\n  side:\n    build:\n      context: ../app\n      args:\n        MODE: special\n"
    )
    assert d.config_snapshot() != before


def test_compose_env_parses_multiline_values(monkeypatch):
    d = Docker("/tmp")
    out = "A=1\nCERT=-----BEGIN\nline two\n-----END\nB=x=y\n"
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, out, ""))
    assert d.compose_env() == {"A": "1", "CERT": "-----BEGIN\nline two\n-----END", "B": "x=y"}


# -- the watch during a build ------------------------------------------------

def test_config_change_during_build_is_stale(settings, checkout):
    class Changing(FakeDocker):
        def up_build(self, services, log, cancel=None):
            self.services["app"]["args"] = {"X": "B"}  # compose now resolves other settings
            return super().up_build(services, log, cancel)

    docker = Changing({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, lines = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == engine.CHANGED_DURING_BUILD
    assert any("changed during the build" in line for line in lines)


def test_unchanged_config_records_normally(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] not in (engine.CHANGED_DURING_BUILD, engine.INCOMPLETE)


def test_unreadable_config_after_build_counts_as_changed(settings, checkout):
    class Failing(FakeDocker):
        built = False

        def up_build(self, services, log, cancel=None):
            self.built = True
            return super().up_build(services, log, cancel)

        def config_snapshot(self, services=None):
            if self.built and services is None:
                raise RuntimeError("compose config failed")
            return super().config_snapshot(services)

    docker = Failing({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == engine.CHANGED_DURING_BUILD


# -- round 54, finding 1: a started dependency that can't be inspected ---------

def test_started_dependency_uninspectable_keeps_marker(settings, checkout):
    class Starting(FakeDocker):
        def up_build(self, services, log, cancel=None):
            self.builds.append(list(services))
            self.running_map["dep"] = "dep_c"
            return 0

        def images(self, containers):
            return {} if "dep_c" in containers else super().images(containers)  # inspect failed

    services = {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
                "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}}
    docker = Starting(services, running={"app": "app_c"}, deps={"app": ["dep"]})
    ops, _ = make_ops(settings, docker)
    ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["dep"]["tree"] == engine.INCOMPLETE  # not the old record, not dropped
