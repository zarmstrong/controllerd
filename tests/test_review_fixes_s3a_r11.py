"""Stage 3a of issue #12, review round 11, each test failing on the code
under review (9f24179) by its behaviour:

1. the self-update helper gets the console's variables by name (`docker
   run -e NAME`), which can't unset one: a name the compose policy hands to
   Compose (anything in inherit mode; an allowlisted or pass-through name
   in isolated mode) that the console doesn't have but the image's
   Config.Env sets reaches the helper's Compose with the image's value, so
   `${NAME:-fallback}` resolves otherwise. Before the handoff the console
   compares the environment its Compose gets with the one the helper's
   would get (one parity check, which replaced round 5's HOME/PATH one) and
   refuses when they differ, naming the names only; equal environments
   launch;
2. with a remote first COMPOSE_FILE (inherit, files unset) and a project
   name that matches no Compose-managed container, Compose containers of
   another project with the configured services refuse, naming that project
   and the setting to fix; a fresh stack whose services exist in no other
   project still passes.

Fake-backed only (FakeDocker; the fake daemon behind procs.run)."""

from __future__ import annotations

import dataclasses
import os

import pytest
from test_compose_target_env import Daemon, container, data_files
from test_review_fixes_s3a_r4 import refusal
from test_review_fixes_s3a_r5 import _self_update_setup

from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker
from controllerd.ops import TargetRefusal

IMAGE_VALUE = "3.12.7-image-only"


# -- 1. a name the console lacks keeps the image's value in the helper --------------------------

@pytest.mark.parametrize("mode, passthrough, name", [
    ("isolated", ["PYTHON_VERSION"], "PYTHON_VERSION"),  # a pass-through name
    ("isolated", [], "DOCKER_DEFAULT_PLATFORM"),  # an allowlisted name
    ("inherit", [], "PYTHON_VERSION"),  # inherit: any name
])
def test_self_update_refuses_a_name_only_the_image_sets(mode, passthrough, name, settings, checkout, monkeypatch):
    files = [str(settings.compose_dir / "docker-compose.yml")]
    s = dataclasses.replace(settings, compose_env_mode=mode, compose_env_passthrough=passthrough,
                            compose_files=files if mode == "isolated" else [])
    # The image sets the console's HOME and PATH (as FakeDocker's does), and name.
    config = {"Env": [f"HOME={os.environ['HOME']}", f"PATH={os.environ['PATH']}", f"{name}={IMAGE_VALUE}"],
              "User": ""}

    # The console has no such variable: the helper's Compose would get the image's.
    monkeypatch.delenv(name, raising=False)
    ops, repo, docker = _self_update_setup(s, checkout, config)
    before = data_files(s.data_dir)
    with pytest.raises(TargetRefusal) as exc:
        ops._self_update(repo)
    msg = str(exc.value)
    assert f"the console's {name} differs from what its self-update helper would get" in msg, msg
    assert f"the console has no {name}" in msg and "not launching the self-update" in msg
    assert "nothing was changed" in msg
    assert IMAGE_VALUE not in msg  # names only, never values
    assert docker.detached == [] and data_files(s.data_dir) == before

    # The console has it with the image's value (as a container of that
    # image does): both Compose environments match, and the helper launches.
    monkeypatch.setenv(name, IMAGE_VALUE)
    ops, repo, docker = _self_update_setup(s, checkout, config)
    assert ops._self_update(repo) is True
    assert len(docker.detached) == 1


# -- 2. a remote first compose file and another project's containers ----------------------------

def test_remote_first_file_refuses_another_projects_services(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    monkeypatch.setenv("COMPOSE_FILE", "oci://registry.example/stack:1")
    monkeypatch.setenv("COMPOSE_PATH_SEPARATOR", ";")  # the reference holds a ":"
    d = Docker(compose, ComposeTarget("inherit"))
    assert d.target.files == () and d.target.mode == "inherit"
    cache = "/root/.cache/docker-compose/0123abcd"  # the real stack's working_dir: the download cache
    services = {"app": {"image": "x/app:1"}, "web": {"image": "x/web:1"}}

    # The selection resolves to project "fresh", which has no containers;
    # project "stack" runs the configured services.
    Daemon(project="fresh", services=services,
           containers=[container("stack-app-1", "app", working_dir=cache),
                       container("stack-web-1", "web", working_dir=cache)]).install(monkeypatch)
    text = refusal(d, ["app", "web"])
    assert "project 'fresh' has no containers Compose manages" in text, text
    assert "Compose project 'stack'" in text and "stack-app-1 (service app)" in text
    assert "CONTROLLERD_COMPOSE_PROJECT=stack" in text

    # A fresh stack whose services no other project has passes (another
    # project's unrelated service, a one-off and a non-Compose container
    # of these services don't count).
    Daemon(project="fresh", services=services,
           containers=[container("other-db-1", "db", project="other", working_dir=cache),
                       container("stack-app-run-1", "app", working_dir=cache, oneoff="True"),
                       container("plain-web", "web", working_dir=cache, config_hash=None)]).install(monkeypatch)
    assert refusal(d, ["app", "web"]) == ""
