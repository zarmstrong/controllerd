"""Regression tests for the thirty-fifth review round's findings."""

import json
import os
import subprocess

from controllerd.dockerctl import Docker


def _files(tmp_path):
    return Docker(tmp_path).config_files()


# 1. include forms compose accepts
def test_includes_quoted_unindented_flow_and_long_forms(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    (tmp_path / "docker-compose.yml").write_text(
        "include:\n"
        '- "quoted.yaml"   # unindented, quoted\n'
        "- 'single.yml'\n"
        "- path:\n"
        "    - long-a.yml\n"
        "    - long-b.yml\n"
        "  env_file: ../shared.env\n"
        "  project_directory: ..\n"
        "services: {}\n"
    )
    (tmp_path / "quoted.yaml").write_text("include: [flow.yml, 'flow #2.yml']\n")
    files = _files(tmp_path)
    for name in ("quoted.yaml", "single.yml", "long-a.yml", "long-b.yml", "flow.yml", "flow #2.yml"):
        assert os.path.normpath(str(tmp_path / name)) in files, name
    assert os.path.normpath(str(tmp_path.parent / "shared.env")) in files
    assert not any(f.endswith("..") for f in files)  # project_directory isn't a file


# 2. later env files interpolate with earlier ones' values
def test_env_files_chain_interpolation(tmp_path, monkeypatch):
    cfg = {"services": {"app": {"build": {"context": "/opt/x"}}}}
    for name in ("ARCH", "DOCKER_DEFAULT_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COMPOSE_ENV_FILES", "base.env,prod.env")
    (tmp_path / "prod.env").write_text("DOCKER_DEFAULT_PLATFORM=${ARCH:-linux/amd64}\n")

    def config_hash(arch):
        (tmp_path / "base.env").write_text(f"ARCH={arch}\n")
        d = Docker(tmp_path)
        monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
        return d.compose_services()["app"]["config_hash"]

    assert config_hash("linux/arm64") != config_hash("linux/riscv64")


# 3. build.platforms doesn't hide the default platform
def test_default_platform_counts_with_build_platforms(tmp_path, monkeypatch):
    cfg = {"services": {"app": {"build": {"context": "/opt/x", "platforms": ["linux/amd64", "linux/arm64"]}}}}

    def config_hash(platform):
        monkeypatch.setenv("DOCKER_DEFAULT_PLATFORM", platform)
        d = Docker(tmp_path)
        monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
        return d.compose_services()["app"]["config_hash"]

    assert config_hash("linux/amd64") != config_hash("linux/arm64")
