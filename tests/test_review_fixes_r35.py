"""Regression tests for the thirty-fifth review round's findings."""

import json
import os
import subprocess

from controllerd.dockerctl import Docker


def _files(tmp_path):
    return Docker(tmp_path).config_files()


# 3. build.platforms doesn't hide the default platform
def test_default_platform_counts_with_build_platforms(tmp_path, monkeypatch):
    cfg = {"services": {"app": {"build": {"context": "/opt/x", "platforms": ["linux/amd64", "linux/arm64"]}}}}

    def config_hash(platform):
        from conftest import fake_compose

        d = Docker(tmp_path)
        monkeypatch.setattr(d, "_compose", fake_compose(cfg, {"DOCKER_DEFAULT_PLATFORM": platform}))
        return d.compose_services()["app"]["config_hash"]

    assert config_hash("linux/amd64") != config_hash("linux/arm64")
