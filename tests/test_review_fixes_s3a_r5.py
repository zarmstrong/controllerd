"""Stage 3a of issue #12, review round 5, each test failing on the code
under review (0cb8496) by its behaviour:

1. the self-update helper (a `docker run` of the console's image that never
   passes HOME/PATH: tests/compat/fixtures/helper.json) gets the image's
   HOME and PATH, else Docker's defaults. Compose gets them in both modes,
   so CONTROLLERD_COMPOSE_ENV_PASSTHROUGH refuses them like the other
   helper-differing names, and the console refuses a self-update whose
   helper would see other values than its own (names only), or whose image
   it can't read, before anything is launched or written;
2. Ops.check() and a status fetch record what they did (fetches, the status
   snapshot, assumed build records) where refusals read it: a refusal after
   them names it and isn't "unchanged", so the entry point refreshes
   (`controllerd pull` without a snapshot; `controllerd switch` after its
   status fetch). A refusal before anything ran still says nothing changed
   and skips the refresh.

Fake-backed only (FakeDocker, a fake daemon behind procs.run; git runs for
real on temporary repos)."""

from __future__ import annotations

import dataclasses
import json
import pwd
import subprocess
import types

import pytest
from conftest import FakeDocker, git
from test_compose_target_env import Daemon, data_files
from test_images import ImageDocker, details
from test_review_fixes_s3a_r1 import MISMATCH, services_of

from controllerd import cli, engine
from controllerd import ops as ops_module
from controllerd.composeenv import ComposeTarget
from controllerd.config import ConfigError
from controllerd.dockerctl import Docker, DockerError, TargetRefused
from controllerd.ops import Ops, TargetRefusal
from controllerd.store import Store

OLD = "2026-01-01T00:00:00Z"
CONSOLE_PATH = "/usr/local/bin:/usr/bin:/bin"


# -- 1. the self-update helper's HOME and PATH -------------------------------------------

@pytest.mark.parametrize("name", ["HOME", "PATH"])
def test_passthrough_refuses_home_and_path(name, settings):
    with pytest.raises(ConfigError, match=f"names {name}, which differs between the console and its self-update"):
        dataclasses.replace(settings, compose_env_mode="isolated", compose_env_passthrough=["TZ", name])


class ImageEnvDocker(FakeDocker):
    """FakeDocker whose console image has the given Config (Env, User), or
    whose `docker image inspect` fails (config None)."""

    def __init__(self, services, config):
        super().__init__(services)
        self.config = config
        self.inspected = []

    def image_config(self, image):
        self.inspected.append(image)
        if self.config is None:
            raise DockerError("docker image inspect failed: Error: No such image")
        return self.config


def _self_update_setup(settings, checkout, config):
    docker = ImageEnvDocker({"controllerd": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}}, config)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find(str(checkout))
    logs = settings.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    for i in range(12):  # more than the rotation keeps: none removed by a refusal
        (logs / f"self-update-2026010{i:02d}.log").write_text("x")
    return ops, repo, docker


ROOT_HOME = pwd.getpwnam("root").pw_dir  # Docker's HOME for an image that sets none and runs as root


@pytest.mark.parametrize("mode", ["inherit", "isolated"])
@pytest.mark.parametrize("case", [
    # (console HOME, console PATH, image Config, refused variable or "")
    ("/home/console", CONSOLE_PATH, {"Env": ["HOME=/root", f"PATH={CONSOLE_PATH}"]}, "HOME"),
    ("/root", "/opt/console/bin:" + CONSOLE_PATH, {"Env": ["HOME=/root", f"PATH={CONSOLE_PATH}"]}, "PATH"),
    ("/elsewhere", CONSOLE_PATH, {"Env": [f"PATH={CONSOLE_PATH}"], "User": ""}, "HOME"),  # Docker's: root's home
    (ROOT_HOME, CONSOLE_PATH, {"Env": [f"PATH={CONSOLE_PATH}"], "User": ""}, ""),
    ("/root", CONSOLE_PATH, {"Env": ["HOME=/root", f"PATH={CONSOLE_PATH}"]}, ""),
    ("/root", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", {"Env": ["HOME=/root"]}, ""),
])
def test_self_update_refuses_a_helper_home_or_path_other_than_the_consoles(
        mode, case, settings, checkout, monkeypatch):
    home, path, config, refused = case
    files = [str(settings.compose_dir / "docker-compose.yml")]
    s = dataclasses.replace(settings, compose_env_mode=mode, compose_files=files if mode == "isolated" else [])
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("PATH", path)
    ops, repo, docker = _self_update_setup(s, checkout, config)
    before = data_files(s.data_dir)
    if not refused:
        assert ops._self_update(repo) is True
        assert len(docker.detached) == 1
        return
    with pytest.raises(TargetRefusal) as exc:
        ops._self_update(repo)
    msg = str(exc.value)
    assert f"console's {refused} differs from what its self-update helper would get" in msg
    assert f"Don't override {refused} in the console's environment" in msg and "in the image" in msg
    assert "nothing was changed" in msg
    for value in (home, path, "/root", CONSOLE_PATH):
        assert value not in msg  # names only, never values
    assert docker.detached == [] and docker.verified == [["controllerd"]]
    assert data_files(s.data_dir) == before  # no log rotated, no helper marker


def test_self_update_refuses_when_the_image_cant_be_read(settings, checkout):
    ops, repo, docker = _self_update_setup(settings, checkout, None)
    before = data_files(settings.data_dir)
    with pytest.raises(TargetRefusal, match="can't verify the self-update helper's HOME and PATH") as exc:
        ops._self_update(repo)
    assert "nothing was changed" in str(exc.value)
    assert docker.detached == [] and data_files(settings.data_dir) == before


def test_the_image_is_read_with_the_policy_environment(tmp_path, monkeypatch):
    class ImageDaemon(Daemon):
        def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
            if list(cmd)[:3] == ["docker", "image", "inspect"]:
                self.calls.append(("run", list(cmd), cwd, env))
                return subprocess.CompletedProcess(cmd, 0, json.dumps([{"Config": {"Env": ["HOME=/root"]}}]), "")
            return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)

    monkeypatch.setenv("UNRELATED_SECRET", "x")
    daemon = ImageDaemon().install(monkeypatch)
    d = Docker(tmp_path, ComposeTarget("isolated", files=(str(tmp_path / "c.yml"),)))
    read = getattr(d, "image_config", None)
    assert read is not None, "Docker reads no image Config"
    assert read("sha256:self") == {"Env": ["HOME=/root"]}
    [(_k, argv, _cwd, env)] = daemon.calls
    assert argv == ["docker", "image", "inspect", "--", "sha256:self"]
    assert env == d.env() and "UNRELATED_SECRET" not in env


# -- 2. a refusal after a check or status fetch says so and refreshes ------------------

class LateRefusal(ImageDocker):
    """An image service (a: mariadb) beside the checkout's built services;
    verify_target passes refuse_from - 1 times, then refuses (the target
    changed meanwhile)."""

    def __init__(self, checkout, refuse_from):
        super().__init__({"a": "mariadb:10.11"}, {"a_c": details("sha256:m", "mariadb", OLD)})
        self.services = services_of(checkout)
        self.running_map.update({"app": "app_c", "web": "web_c"})
        self.refuse_from = refuse_from

    def verify_target(self, services, also=()):
        self.verified.append(sorted(services))
        if len(self.verified) >= self.refuse_from:
            raise TargetRefused(MISMATCH)


@pytest.mark.parametrize("refuse_from", [2, 1])
def test_cli_pull_without_a_snapshot_names_the_check_and_refreshes(refuse_from, settings, checkout, upstream,
                                                                  monkeypatch):
    s = dataclasses.replace(settings, check_images=True)
    upstream.push("app/x.txt", "new\n")
    remote_before = git(checkout, "rev-parse", "refs/remotes/origin/main")
    docker = LateRefusal(checkout, refuse_from)
    row = {"ref": "mariadb:10.11", "services": ["a"], "label": "Update available", "state": "image-update",
           "path": "image:mariadb:10.11", "error": "", "remote": {}, "changelog": {}}
    monkeypatch.setattr(engine, "check_images", lambda *a, **k: ([dict(row)], ""))
    monkeypatch.setattr(ops_module.Docker, "from_settings", lambda *_a, **_k: docker)
    refreshed = []
    real = Ops.refresh_images
    monkeypatch.setattr(Ops, "refresh_images", lambda self: (refreshed.append(True), real(self))[1])
    args = types.SimpleNamespace(wait_lock=0, image="mariadb:10.11", changelog=False, yes=True)
    with pytest.raises(TargetRefusal) as exc:
        cli.cmd_pull(s, Store(s.data_dir), args)
    msg = str(exc.value)
    assert "working_dir is /srv/old" in msg and docker.pulls == [] and docker.ups == []
    if refuse_from == 1:
        # Refused before the check: nothing fetched or saved, no refresh.
        assert exc.value.changed is False and "nothing was changed" in msg
        assert git(checkout, "rev-parse", "refs/remotes/origin/main") == remote_before
        assert Store(s.data_dir).snapshot() is None and refreshed == []
        return
    # The check fetched (the remote ref moved) and saved the snapshot before
    # pull_images was refused: the message says so, and the CLI refreshes.
    assert git(checkout, "rev-parse", "refs/remotes/origin/main") != remote_before
    assert Store(s.data_dir).snapshot() is not None
    assert exc.value.changed is True and "nothing was changed" not in msg
    # (Round 7: the fetch is named per repo.)
    assert (f"Steps taken before this refusal: fetched origin for {checkout}; recorded assumed builds for "
            "app, web; saved the status snapshot; no checkout moved; nothing was pulled, built or recreated") in msg
    assert refreshed == [True]


def test_cli_switch_refusal_after_the_status_fetch_names_it_and_refreshes(settings, checkout, upstream,
                                                                        monkeypatch):
    git(checkout, "switch", "-q", "-c", "feature")
    upstream.push("app/x.txt", "new\n")
    docker = LateRefusal(checkout, 2)  # cmd_switch's check passes, switch()'s refuses
    monkeypatch.setattr(ops_module.Docker, "from_settings", lambda *_a, **_k: docker)
    after = []
    monkeypatch.setattr(cli, "_after_action", lambda *a: after.append(a[2]))
    args = types.SimpleNamespace(wait_lock=0, repo=str(checkout), yes=True)
    with pytest.raises(TargetRefusal) as exc:
        cli.cmd_switch(settings, Store(settings.data_dir), args)
    msg = str(exc.value)
    assert exc.value.changed is True and "nothing was changed" not in msg
    # (Round 7's wording.)
    assert (f"Steps taken before this refusal: fetched origin for {checkout}; no checkout moved; "
            "nothing was pulled, built or recreated") in msg
    assert git(checkout, "branch", "--show-current") == "feature"  # the checkout didn't move
    assert after == [[str(checkout)]]


def test_check_records_assumed_builds_for_a_later_refusal(settings, checkout, docker_for):
    ops = Ops(dataclasses.replace(settings, check_images=False), Store(settings.data_dir), lambda _l: None,
              docker=docker_for())
    ops.check(fetch=False)  # no build records yet: the running services are assumed built
    msg = str(ops._refusal("refused"))
    # (Round 7: in the order the check writes them.)
    assert msg.endswith("Steps taken before this refusal: recorded assumed builds for app, web; saved the status "
                        "snapshot; no checkout moved; nothing was pulled, built or recreated")
