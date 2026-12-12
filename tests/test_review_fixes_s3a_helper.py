"""Stage 3a of issue #12: the self-update helper must not refuse its own
rebuild. Each test fails on e08e90c by its behaviour, except
test_composes_containers_still_refuse, which keeps the rules for Compose's
own containers as they were.

The helper is a plain `docker run` of the console's image. Compose stamps
com.docker.compose.project, .service and .version on the images it builds,
so the helper container carries project=<stack> and service=controllerd,
with no working_dir, config_files, config-hash, container-number or oneoff
label. docker/compose (v5.8.0, pkg/compose/containers.go getDefaultFilters)
lists only containers carrying com.docker.compose.config-hash: those are the
containers Compose manages and acts on, so they are the only ones the
target check looks at (the `docker ps` filter and the classification of
what `docker inspect` returns), for every rule.

Fake-backed only: the fake daemon behind procs.run (test_compose_target_env.Daemon),
whose `docker run` gives the new container its image's labels, as the daemon does."""

from __future__ import annotations

import dataclasses
import os

import pytest
from test_compose_target_env import Daemon, adopt, container

from controllerd import composeenv, engine
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.ops import Ops
from controllerd.store import Store

STACK = "stack"
OWN_IMAGE = "sha256:self"  # what the fake daemon reports as this container's image
HELPER_PREFIX = "controllerd-self-update-"
# What Compose stamps on an image it builds (and so on any `docker run` of it).
IMAGE_LABELS = {
    "com.docker.compose.project": STACK,
    "com.docker.compose.service": "controllerd",
    "com.docker.compose.version": "5.8.0",
}


def _stack(settings, tmp_path, monkeypatch, mode):
    """The stack as Compose started it (the console and app, with every
    Compose label), the console's image as Compose built it, and the
    settings the console runs with in mode."""
    compose = tmp_path / "docker"
    compose.mkdir()
    top = compose / "docker-compose.yml"
    top.write_text("services: {}\n")
    files = [str(top)] if mode == "isolated" else []
    s = dataclasses.replace(settings, compose_dir=compose, compose_project=STACK, compose_env_mode=mode,
                            compose_files=files, in_container=True)
    image = {"Id": OWN_IMAGE, "Config": {
        "Env": [f"{n}={os.environ[n]}" for n in ("HOME", "PATH") if n in os.environ], "User": "",
        "Labels": dict(IMAGE_LABELS)}}
    daemon = Daemon(project=STACK, images={OWN_IMAGE: image}, services={
        "controllerd": {"image": "controllerd:local"}, "app": {"image": "x/app:1"}}, containers=[
        container(f"{STACK}-controllerd-1", "controllerd", working_dir=compose, config_files=top),
        container(f"{STACK}-app-1", "app", working_dir=compose, config_files=top),
    ]).install(monkeypatch)
    adopt(s, daemon)  # stage 3c: actions need the target adopted (this daemon's)
    return s, daemon


def _helpers(daemon):
    return [c for c in daemon.containers if c["Name"].lstrip("/").startswith(HELPER_PREFIX)]


@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_the_helper_passes_its_own_checks_while_it_runs(mode, settings, tmp_path, monkeypatch):
    """The console's _self_update launches the helper (labelled by its
    image: project, service and version only); the helper's own checks
    then pass with it present: verify_target(["controllerd"]), the
    whole-stack check, and the guard right before its compose up."""
    s, daemon = _stack(settings, tmp_path, monkeypatch, mode)
    ops = Ops(s, Store(s.data_dir), lambda _l: None)
    assert isinstance(ops.docker, Docker)
    assert ops._self_update(engine.RepoInfo(str(tmp_path / "controllerd"))) is True
    (helper,) = _helpers(daemon)
    assert helper["Image"] == OWN_IMAGE
    assert helper["Config"]["Labels"] == IMAGE_LABELS  # as the daemon gives it: the image's labels

    # The helper (CONTROLLERD_IN_CONTAINER=0, the console's other settings).
    docker = Docker.from_settings(dataclasses.replace(s, in_container=False))
    docker.verify_target(["controllerd"])
    docker.verify_target(["controllerd"], also=["app", "controllerd"])  # Ops.verify_stack's whole-stack check
    lines = []
    assert docker.up_build(["controllerd"], lines.append) == 0  # guarded: the labels read again
    assert [c[1][-1] for c in daemon.calls if c[0] == "stream"] == ["controllerd"]
    # Only Compose's containers are listed (getDefaultFilters' config-hash)
    # for the label checks. Stage 3d: the guard right before an `up` reads
    # every container once (the containers that joined one it may recreate
    # can be anyone's) and gives the label check only those the config-hash
    # filter lists (dockerctl._managed_items); the helper still passed above.
    listings = [c[1] for c in daemon.calls if c[1][:3] == ["docker", "ps", "-a"]]
    everything = ["docker", "ps", "-a", "-q", "--no-trunc"]
    assert everything in listings
    assert listings and all(f"label={composeenv.CONFIG_HASH_LABEL}" in argv for argv in listings if argv != everything)


def test_the_label_query_selects_composes_containers(settings, tmp_path, monkeypatch):
    s, daemon = _stack(settings, tmp_path, monkeypatch, "inherit")
    daemon.containers.append({"Id": "h-id", "Name": f"/{HELPER_PREFIX}x", "Image": OWN_IMAGE, "HostConfig": {},
                              "Config": {"Labels": dict(IMAGE_LABELS)}, "State": {"Status": "running"}})
    docker = Docker.from_settings(s)
    names = sorted(c["Name"] for c in docker._labelled_containers())
    assert names == [f"/{STACK}-app-1", f"/{STACK}-controllerd-1"]
    (ps,) = [c[1] for c in daemon.calls if c[1][:3] == ["docker", "ps", "-a"]]
    assert ps == ["docker", "ps", "-a", "-q", "--no-trunc", "--filter", "label=com.docker.compose.service",
                  "--filter", "label=com.docker.compose.config-hash"]


# -- classification of what `docker inspect` returns -------------------------------------------

TARGET = ComposeTarget("inherit")
WD = "/srv/stack"


def _image_run(name, service="controllerd", project=STACK, **labels):
    """A `docker run` of an image Compose built: project and service, no config-hash."""
    item = container(name, service, project=project, working_dir=None, config_files=None, config_hash=None, **labels)
    del item["Config"]["Labels"]["com.docker.compose.oneoff"]
    return item


def _problems(containers, working_dir=WD):
    return composeenv.target_problems(TARGET, STACK, working_dir, ["controllerd"], containers,
                                      also=["app"], compose_dir=WD)


def test_a_container_without_config_hash_is_not_composes():
    helper = _image_run(HELPER_PREFIX + "1", **{"com.docker.compose.version": "5.8.0"})
    assert set(helper["Config"]["Labels"]) == set(IMAGE_LABELS)
    assert _problems([helper]) == []
    assert _problems([helper], working_dir=None) == []  # without FILES
    # Not even with a working_dir that would break a rule: the wrong-project
    # rule (another project, the same directory), a wrong directory, and
    # the one shared directory without FILES.
    other = container("other-controllerd-1", "controllerd", project="other", working_dir=WD, config_hash=None)
    wrong_dir = container("stray-1", "controllerd", working_dir="/elsewhere", config_hash=None)
    stray_app = container("stray-app", "app", working_dir="/elsewhere", config_hash=None)
    kept = container(f"{STACK}-controllerd-1", "controllerd", working_dir=WD)
    assert _problems([helper, other, wrong_dir, stray_app, kept]) == []
    assert _problems([other, wrong_dir, stray_app, kept], working_dir=None) == []


def test_composes_containers_still_refuse():
    """With config-hash, every rule applies as before."""
    no_dir = container(f"{STACK}-controllerd-1", "controllerd", working_dir=None)
    (msg,) = _problems([no_dir])
    assert f"has no {composeenv.WORKING_DIR_LABEL} label" in msg
    wrong_dir = container(f"{STACK}-controllerd-1", "controllerd", working_dir="/elsewhere")
    (msg,) = _problems([wrong_dir])
    assert f"label {composeenv.WORKING_DIR_LABEL} is /elsewhere, expected {WD}" in msg
    wrong_app = container(f"{STACK}-app-1", "app", working_dir="/elsewhere")  # stack-wide (also)
    assert len(_problems([wrong_app])) == 1
    other = container("other-controllerd-1", "controllerd", project="other", working_dir=WD)
    (msg,) = _problems([other])
    assert "belongs to Compose project 'other'" in msg
    split = [container(f"{STACK}-controllerd-1", "controllerd", working_dir="/a"),
             container(f"{STACK}-app-1", "app", working_dir="/b")]
    (msg,) = _problems(split, working_dir=None)
    assert f"carry different {composeenv.WORKING_DIR_LABEL} labels" in msg


def test_the_helper_still_refuses_a_stack_that_disagrees(settings, tmp_path, monkeypatch):
    """With the helper present, a console container Compose created from
    another directory than the rest of the stack still refuses the helper's
    (whole-stack) check."""
    s, daemon = _stack(settings, tmp_path, monkeypatch, "inherit")
    daemon.containers[0] = container(f"{STACK}-controllerd-1", "controllerd", working_dir="/elsewhere")
    daemon.containers.append({"Id": "h-id", "Name": f"/{HELPER_PREFIX}x", "Image": OWN_IMAGE, "HostConfig": {},
                              "Config": {"Labels": dict(IMAGE_LABELS)}, "State": {"Status": "running"}})
    with pytest.raises(TargetRefused) as exc:
        Docker.from_settings(dataclasses.replace(s, in_container=False)).verify_target(["controllerd"], also=["app"])
    assert f"carry different {composeenv.WORKING_DIR_LABEL} labels" in str(exc.value)
    assert f"/elsewhere ({STACK}-controllerd-1)" in str(exc.value)
    assert HELPER_PREFIX not in str(exc.value)
