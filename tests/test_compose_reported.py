"""The compose configuration as compose itself reports it (replacing a
hand-written reader of compose files): build settings from `docker compose
config`, the interpolation environment from `config --environment`, and
"changed during the build" as a difference in compose's resolved settings."""

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import FakeDocker

from controllerd import dockerctl, engine
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "compose"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text())


def make_ops(settings, docker):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker), lines


# -- compose's own reading, replayed ---------------------------------------------
# What `docker compose config --format json` / `config --environment` printed
# for the fixture projects under tests/fixtures/compose/ (regenerated with
# tools/capture-compose.py, outside pytest). The replay picks the scenario
# whose recorded inputs (file hashes, COMPOSE_DISABLE_ENV_FILE) match the
# project on disk, and checks the invocation against the manifest.

def _project_files(project: Path) -> dict:
    out = {}
    for dirpath, dirnames, filenames in os.walk(project):
        for name in filenames:
            full = Path(dirpath) / name
            out[str(full.relative_to(project))] = hashlib.sha256(full.read_bytes()).hexdigest()
    return out


class ComposeReplay:
    """Stands in for procs.run for `docker ...` commands (others run for real)."""

    def __init__(self, project: Path, real_run):
        self.project = project
        self.real_run = real_run
        self.calls = []
        self.envs = []  # the environment each docker command was given

    def scenario(self, env: dict) -> str:
        """The capture matching the project on disk and the environment the
        command was given (what compose itself would have seen)."""
        files = _project_files(self.project)
        scenarios = MANIFEST["scenarios"]
        env_names = {k for s in scenarios.values() for k in s["env_set"]}
        hits = [
            name for name, s in scenarios.items()
            if s["files"] == files and all(env.get(k) == s["env_set"].get(k) for k in env_names)
        ]
        assert len(hits) == 1, f"no single captured scenario matches the project on disk: {hits or files}"
        return hits[0]

    def __call__(self, cmd, cwd=None, timeout=None, cancel=None, **kw):
        if list(cmd)[:1] != ["docker"]:
            return self.real_run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, **kw)
        # Every docker command gets its environment from the Compose
        # environment policy (Docker.env()); none may fall back to procs'.
        env = kw.get("env")
        assert env is not None, f"Docker ran {list(cmd)} without passing its environment"
        self.calls.append((list(cmd), cwd))
        self.envs.append(dict(env))
        name = self.scenario(env)
        entry = MANIFEST["scenarios"][name]
        recorded = {tuple(c["argv"]): c["stdout"] for c in entry["commands"]}
        assert tuple(cmd) in recorded, (
            f"Docker invoked compose as {list(cmd)}; the captured fixtures were made with "
            f"{[c['argv'] for c in entry['commands']]} (recapture with tools/capture-compose.py)"
        )
        assert cwd is not None and os.path.realpath(cwd) == os.path.realpath(self.project), (
            f"compose ran in {cwd}, not the project directory {self.project} (manifest cwd {entry['cwd']})"
        )
        text = (FIXTURES / name / recorded[tuple(cmd)]).read_text()
        return subprocess.CompletedProcess(list(cmd), 0, text.replace(MANIFEST["placeholder_root"], str(self.project)), "")


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name in ("FLAVOR", "MODE"):
        monkeypatch.delenv(name, raising=False)
    dest = tmp_path / "project"
    shutil.copytree(FIXTURES / "base" / "project", dest)
    return dest


@pytest.fixture
def replay(project, monkeypatch):
    r = ComposeReplay(project, dockerctl.procs.run)
    monkeypatch.setattr(dockerctl.procs, "run", r)
    return r


def test_fixture_manifest_matches_files():
    assert MANIFEST["captured"], "manifest must say how its outputs were made"
    for name, entry in MANIFEST["scenarios"].items():
        assert entry["cwd"] == f"{name}/project"
        assert _project_files(FIXTURES / entry["cwd"]) == entry["files"], f"{name}: project changed since capture"
        for command in entry["commands"]:
            data = (FIXTURES / name / command["stdout"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == entry["outputs"][command["stdout"]], f"{name}: output edited"
        assert entry["compose_disable_env_file"] == ("COMPOSE_DISABLE_ENV_FILE" in entry["env_set"])


def test_replay_catches_a_changed_invocation(project, replay, monkeypatch):
    monkeypatch.setattr(dockerctl, "ALL_PROFILES", ("--profile", "default"))
    with pytest.raises(AssertionError, match="captured fixtures were made with"):
        Docker(project).compose_services()


def test_replay_catches_another_directory(project, replay, tmp_path):
    with pytest.raises(AssertionError, match="not the project directory"):
        Docker(tmp_path).compose_services()


def test_build_args_follow_compose_env(project, replay, monkeypatch):
    d = Docker(project)
    first = d.compose_services()["app"]["config_hash"]
    (project / ".env").write_text("FLAVOR=other\n")
    assert d.compose_services()["app"]["config_hash"] != first
    assert d.compose_env()["FLAVOR"] == "other"


def test_disabled_env_file_is_respected(project, replay, monkeypatch):
    d = Docker(project)
    with_file = d.compose_services()["app"]["config_hash"]
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "1")
    assert "FLAVOR" not in d.compose_env()  # compose no longer reads .env
    assert d.compose_services()["app"]["config_hash"] != with_file


def test_replay_follows_the_environment_docker_passed(project, replay, monkeypatch):
    """The replay answers for the environment compose was given, not for
    os.environ: an isolated policy keeps COMPOSE_DISABLE_ENV_FILE (allowlisted)
    and the replay sees it; a policy without it gets compose's .env reading."""
    from controllerd import composeenv
    from controllerd.composeenv import ComposeTarget

    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "1")
    d = Docker(project, ComposeTarget("isolated"))
    assert "FLAVOR" not in d.compose_env()
    assert replay.envs[-1]["COMPOSE_DISABLE_ENV_FILE"] == "1" and "TZ" not in replay.envs[-1]
    monkeypatch.setattr(composeenv, "ISOLATED_NAMES",
                        tuple(n for n in composeenv.ISOLATED_NAMES if n != "COMPOSE_DISABLE_ENV_FILE"))
    assert d.compose_env()["FLAVOR"]  # still set in os.environ, but compose wasn't given it
    assert "COMPOSE_DISABLE_ENV_FILE" not in replay.envs[-1]
    with pytest.raises(AssertionError, match="without passing its environment"):
        replay(["docker", "compose", "--profile", "*", "config", "--environment"], cwd=str(project))


def test_included_file_change_shows_in_snapshot(project, replay):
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

        def container_images_by_id(self, ids):
            # (Since review round 10 of 3d the image of a counted container
            # is read by its ID: that read fails the same way.)
            if self.container_info(["dep_c"])["dep_c"]["id"] in ids:
                raise dockerctl.DockerError("docker inspect failed: i/o timeout")
            return super().container_images_by_id(ids)

    services = {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
                "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}}
    docker = Starting(services, running={"app": "app_c"}, deps={"app": ["dep"]})
    ops, _ = make_ops(settings, docker)
    ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["dep"]["tree"] == engine.INCOMPLETE  # not the old record, not dropped
