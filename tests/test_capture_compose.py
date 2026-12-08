"""tools/capture-compose.py's pure parts, with a fake runner (never real docker)."""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "capture-compose.py"
spec = importlib.util.spec_from_file_location("capture_compose", TOOL)
cc = importlib.util.module_from_spec(spec)
_saved_bytecode_flag, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no tools/__pycache__
spec.loader.exec_module(cc)
sys.dont_write_bytecode = _saved_bytecode_flag  # (the tool sets it for its own process only)


class FakeRunner:
    """Answers like compose would, printing the real temporary paths."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, cwd, env):
        self.calls.append((list(argv), cwd, dict(env)))
        if argv[-1] == "json":
            return 0, json.dumps({"services": {"app": {"build": {"context": f"{cwd}/app"}}}}), ""
        return 0, f"HOME={env['HOME']}\nDOCKER_HOST={env['DOCKER_HOST']}\n", ""


def test_refuses_under_pytest():
    with pytest.raises(cc.Refused, match="pytest"):
        cc.refuse_under_pytest(os.environ)  # pytest sets PYTEST_CURRENT_TEST
    cc.refuse_under_pytest({})
    assert cc.main([], runner=FakeRunner()) == 3


def test_real_runner_refuses_under_pytest():
    with pytest.raises(cc.Refused, match="pytest"):
        cc.real_runner([*cc.ARGV_PREFIX, "config", "--format", "json"], "/", {})


def test_real_runner_refuses_other_commands(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    for argv in (["docker", "compose", "up", "-d"], ["docker", "ps"], [*cc.ARGV_PREFIX, "config", "--images"]):
        with pytest.raises(cc.Refused, match="only runs"):
            cc.real_runner(argv, "/", {})


def test_refuses_inputs_outside_fixtures(tmp_path):
    with pytest.raises(cc.Refused, match="outside"):
        cc.check_inputs(str(tmp_path), "base")
    # A project inside the fixtures whose file links outside them.
    root = tmp_path / "fixtures"
    project = root / "evil" / "project"
    project.mkdir(parents=True)
    (tmp_path / "secret").write_text("x")
    (project / ".env").symlink_to(tmp_path / "secret")
    with pytest.raises(cc.Refused, match="resolves outside"):
        cc.check_inputs(str(root), "evil", allowed_root=str(root))
    with pytest.raises(cc.Refused, match="not a fixture project"):
        cc.check_inputs(str(root), "missing", allowed_root=str(root))
    assert cc.check_inputs(cc.FIXTURES, "base") == os.path.join(cc.FIXTURES, "base", "project")


def test_rewrite_paths(tmp_path):
    tmp = str(tmp_path / "t")
    project = tmp + "/project"
    text = f"context: {project}/app\nhome: {tmp}/home\nother: /usr/bin\n"
    assert cc.rewrite_paths(text, project, tmp) == (
        "context: /fixture/root/app\nhome: /fixture/tmp/home\nother: /usr/bin\n")


def test_scrubbed_env_inherits_nothing(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "x")
    env = cc.scrubbed_env("/t", {"COMPOSE_DISABLE_ENV_FILE": "1"})
    assert sorted(env) == ["COMPOSE_DISABLE_ENV_FILE", "DOCKER_CONFIG", "DOCKER_HOST", "HOME", "LC_ALL", "PATH"]
    assert env["DOCKER_HOST"] == "unix:///nonexistent/capture.sock"


def test_capture_scenario_with_fake_runner(tmp_path):
    runner = FakeRunner()
    outputs = cc.capture_scenario(cc.FIXTURES, "dotenv-disabled", runner, tmp_parent=str(tmp_path))
    assert [c[0] for c in runner.calls] == [
        ["docker", "compose", "--profile", "*", "config", "--format", "json"],
        ["docker", "compose", "--profile", "*", "config", "--environment"],
    ]
    argv, cwd, env = runner.calls[0]
    assert cwd.startswith(str(tmp_path)) and cwd.endswith("/project")  # a temporary copy, not the fixture
    assert env["COMPOSE_DISABLE_ENV_FILE"] == "1" and env["DOCKER_CONFIG"].startswith(str(tmp_path))
    assert json.loads(outputs["config.json"])["services"]["app"]["build"]["context"] == "/fixture/root/app"
    assert outputs["environment.txt"] == (
        "HOME=/fixture/tmp/home\nDOCKER_HOST=unix:///nonexistent/capture.sock\n")
    assert os.listdir(tmp_path) == []  # the temporary copy is gone


def test_capture_scenario_fails_on_compose_error(tmp_path):
    with pytest.raises(RuntimeError, match="exited 1"):
        cc.capture_scenario(cc.FIXTURES, "base", lambda *a: (1, "", "bad"), tmp_parent=str(tmp_path))


def test_manifest_building(tmp_path):
    root = tmp_path / "compose"
    shutil.copytree(Path(cc.FIXTURES) / "base", root / "base")
    outputs = {"config.json": "{}", "environment.txt": "A=1\n"}
    entry = cc.scenario_entry(str(root), "base", outputs)
    assert entry["cwd"] == "base/project"
    assert entry["env_set"] == {} and entry["compose_disable_env_file"] is False
    assert sorted(entry["files"]) == [".env", "app/Dockerfile", "docker-compose.yml", "parts/extra.yml"]
    assert entry["commands"][0]["argv"] == ["docker", "compose", "--profile", "*", "config", "--format", "json"]
    assert set(entry["outputs"]) == {"config.json", "environment.txt"}
    manifest = cc.build_manifest({"base": entry}, {"docker": "Docker version 29", "compose": "5.0.0"}, "captured")
    assert manifest["placeholder_root"] == "/fixture/root"
    assert (manifest["docker_version"], manifest["compose_version"]) == ("Docker version 29", "5.0.0")


def test_normalize_output():
    env = "A=1\nDOCKER_CLI_PLUGIN_SOCKET=@docker_cli_d3fc4ba1bd64b844111d5c631a9d2fda\nB=x=y"
    assert cc.normalize_output("environment.txt", env) == (
        "A=1\nDOCKER_CLI_PLUGIN_SOCKET=@docker_cli_<captured>\nB=x=y\n")
    assert cc.normalize_output("config.json", '{"a": 1}') == '{"a": 1}\n'
    assert cc.normalize_output("config.json", "") == ""
    # Only environment.txt's socket line, and idempotent.
    assert cc.normalize_output("config.json", "DOCKER_CLI_PLUGIN_SOCKET=@x\n") == "DOCKER_CLI_PLUGIN_SOCKET=@x\n"
    once = cc.normalize_output("environment.txt", env)
    assert cc.normalize_output("environment.txt", once) == once


def test_recapture_is_deterministic(tmp_path):
    """Two captures whose docker hands out different plugin sockets (and
    prints no final newline) produce the same bytes."""
    calls = iter(range(100))

    def runner(argv, cwd, env):
        n = next(calls)
        if argv[-1] == "json":
            return 0, json.dumps({"services": {"app": {"build": {"context": f"{cwd}/app"}}}}), ""
        return 0, f"DOCKER_CLI_PLUGIN_SOCKET=@docker_cli_{n:032x}\nHOME={env['HOME']}", ""

    first = cc.capture_scenario(cc.FIXTURES, "base", runner, tmp_parent=str(tmp_path))
    second = cc.capture_scenario(cc.FIXTURES, "base", runner, tmp_parent=str(tmp_path))
    assert first == second
    assert first["environment.txt"] == "DOCKER_CLI_PLUGIN_SOCKET=@docker_cli_<captured>\nHOME=/fixture/tmp/home\n"
    assert first["config.json"].endswith("}\n")


def test_committed_manifest_provenance():
    """The replays are real captures: the manifest names the docker and
    compose that made them, and every output is what that capture wrote."""
    manifest = json.loads((Path(cc.FIXTURES) / "manifest.json").read_text())
    docker, compose = manifest["docker_version"], manifest["compose_version"]
    assert re.match(r"Docker version \d+\.\d+\.\d+", docker), docker
    assert re.fullmatch(r"v?\d+\.\d+\.\d+\S*", compose), compose
    assert manifest["captured"] == cc.provenance({"docker": docker, "compose": compose})
    assert (manifest["placeholder_root"], manifest["placeholder_tmp"]) == (cc.PLACEHOLDER_ROOT, cc.PLACEHOLDER_TMP)
    assert sorted(manifest["scenarios"]) == sorted(cc.SCENARIOS)
    for name, entry in manifest["scenarios"].items():
        outputs = {f: (Path(cc.FIXTURES) / name / f).read_text() for f, _ in cc.COMMANDS}
        for file, text in outputs.items():
            digest = hashlib.sha256((Path(cc.FIXTURES) / name / file).read_bytes()).hexdigest()
            assert entry["outputs"][file] == digest, f"{name}/{file} differs from its capture"
            assert cc.normalize_output(file, text) == text, f"{name}/{file} isn't normalized"
        assert cc.scenario_entry(cc.FIXTURES, name, outputs) == entry
        assert entry["env_set"] == cc.SCENARIOS[name]
