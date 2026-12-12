"""Stage 3d of issue #12 (`fix!: keep replicas and joined containers safe
when recreating`):

1. every `up` controllerd runs keeps the replicas that run now (running,
   restarting or paused; `docker compose run` one-offs aside): `--scale
   <service>=<count>` for each service it may act on (its runtime closure,
   never a build-only context), counted as Docker._stream's last step before
   the process starts, and the action fails when fewer run
   afterwards (shared by build and pull: Ops._up_kept/short_of_replicas);
2. an `up` refuses when an active container anywhere on the daemon (another
   project, none, a one-off of any project) joined the network, IPC or PID
   namespace or the volumes of a container it may recreate: early and
   read-only (nothing written), and again as the last step before the
   process starts (markers put back, no compose process); what it may not
   join is any container of a service `up` acts on, whatever its state;
3. Compose's volume prompt is never answered: stdin /dev/null, no -y/--yes;
4. the checkout lock (checkoutlock.py): update, switch, build and the
   self-update's hand-off and helper build hold `<git common dir>/
   controllerd.lock`; another holder makes them refuse Busy before any
   fetch, merge or compose command.

Fake-backed only: FakeDocker (conftest; its up models Compose's scaling),
the real Docker on a fake daemon behind procs.run/procs.stream (git real),
and the bare fake `docker` executable for the stdin check."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import stat
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, commit, git
from test_compose_target_env import Daemon, container
from test_images import ImageDocker, details
from test_review_fixes_s3a_r1 import console_for, ctx_for, refs, services_of
from test_review_fixes_s3a_r3 import GitDaemon

from controllerd import binding, checkoutlock, cli, dockerctl, engine, procs
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.gitrepo import Git
from controllerd.jobs import FAILED, JobManager
from controllerd.ops import SELF_UPDATE_WAIT, ActionError, Ops, TargetRefusal
from controllerd.store import Busy, Store

OLD = "sha256:" + "0" * 64
REAL_POPEN = subprocess.Popen
REAL_STREAM = procs.stream
# What `docker inspect` gives every fake container unless a test says
# otherwise (stage 3d review round 3: a ref is current only when what it
# resolves to existed when the joiner took it): all created at once,
# started a second later.
CREATED = "2026-01-01T00:00:00.123456789Z"
STARTED = "2026-01-01T00:00:01.123456789Z"


def _ops(settings, docker, lines=None):
    lines = [] if lines is None else lines
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker), lines


def _app_id(docker, name="app_c"):
    return docker.container_info([name])[name]["id"]


def _foreign(name, host, project="", service="", oneoff=False, status="running"):
    """A container of another project (or none) as `docker inspect` gives it."""
    labels = {}
    if project:
        labels = {"com.docker.compose.project": project, "com.docker.compose.service": service,
                  "com.docker.compose.config-hash": "1" * 64, "com.docker.compose.oneoff": "True" if oneoff else "False"}
    return {"Id": f"{name}-" + "9" * 40, "Name": f"/{name}", "Image": OLD, "HostConfig": host, "Created": CREATED,
            "State": {"Status": status, "Running": status == "running", "StartedAt": STARTED},
            "Config": {"Labels": labels}}


def _built(settings):
    path = settings.data_dir / "state.json"
    return json.loads(path.read_text()).get("built") if path.exists() else None


# -- 1. replicas kept (FakeDocker: its `up` scales as Compose does) ------------------------------------

def test_build_keeps_a_scaled_service_and_a_scaled_dependency_it_starts_along(settings, checkout, docker_for):
    docker = docker_for(running={"app": ["app_c", "app_c2"], "web": "web_c", "db": ["db_c", "db_c2"]},
                        deps={"app": ["db"]}, image_only=["db"])
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    # Counted right before `up` (the guard): the service and the dependency
    # `up --build` starts along, each kept at 2; web isn't acted on.
    assert docker.scaled == [{"app": 2, "db": 2}]
    assert docker.running_map["app"] == ["app_c", "app_c2"] and docker.running_map["db"] == ["db_c", "db_c2"]
    assert ops.kept_replicas == {"app": 2, "db": 2}
    assert docker.recreation_reads == [["up", "-d", "--build"], ["up", "-d", "--build"]]  # early, then the guard


def test_without_scale_the_fake_scales_back_as_compose_does(checkout, docker_for):
    """The fake's model of Compose (what the build above relies on): an up
    without --scale leaves one replica."""
    docker = docker_for(running={"app": ["app_c", "app_c2"], "web": "web_c"})
    docker._keep(["app"], {})
    assert docker.running_map["app"] == ["app_c"]


def test_build_counts_restarting_and_paused_replicas_but_not_one_offs(settings, checkout, docker_for):
    docker = docker_for(running={"app": "app_c", "web": "web_c"})
    docker.restarting = {"app": ["app_c2"]}  # in restart backoff: still a replica
    docker.paused = {"web": ["web_c2"]}
    docker.oneoffs = {"app": ["app_run_1"], "web": ["web_run_1"]}  # `docker compose run`: never counted
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app", "web"]) is True, lines
    assert docker.scaled == [{"app": 2, "web": 2}]
    assert sorted(docker.running_map["app"]) == ["app_c", "app_c2"] and sorted(docker.running_map["web"]) == [
        "web_c", "web_c2"]


def test_a_replica_missing_after_up_fails_the_build_naming_it(settings, checkout, docker_for):
    docker = docker_for(running={"app": ["app_c", "app_c2"], "web": "web_c"})
    docker.lose_replicas = True  # one replica comes back after the recreation
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert any("Not (fully) running after the restart: app (1 of 2)" in line and "docker compose logs app" in line
               for line in lines), lines
    # The build itself ran and its records were written (the image was built).
    assert docker.builds == [["app"]] and _built(settings)["app"]["tree"] != engine.INCOMPLETE


def test_a_pull_keeps_the_replicas_the_guard_counts_right_before_up(settings):
    """Pull through the shared helper: a replica that starts after Ops' own
    reads, before `up`, is counted by the guard (Docker.last_scales) and
    must run again afterwards."""
    run = {"db_c": details("sha256:m", "mariadb", OLD), "db_c2": details("sha256:m", "mariadb", OLD)}
    # (The pull gets the image that runs: the fake's up recreates only db_c.)
    docker = ImageDocker({"db": "mariadb:10.11"}, run, local={"mariadb:10.11": details("sha256:m", "mariadb", OLD)})
    docker.running_map["db"] = ["db_c"]
    real_verify = docker.verify_target

    def verify(services, also=()):
        real_verify(services, also)
        if len(docker.verified) == 2:  # right before up: a second replica appears
            docker.running_map["db"] = ["db_c", "db_c2"]

    docker.verify_target = verify
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("mariadb:10.11") is True, lines
    assert docker.scales == [{"db": 1}]  # what Ops passed (its reads)
    assert docker.last_scales == {"db": 2} and ops.kept_replicas == {"db": 2}  # what the guard kept
    docker.running_map["db"] = ["db_c"]
    ops2, lines2 = _ops(settings, docker)
    ops2.kept_replicas = {"db": 2}
    assert ops2.short_of_replicas(must_run=["db"]) == ["db"]


# -- 1b. through the real Docker: the argv ------------------------------------------------------------

class Live(FakeDocker):
    """FakeDocker for discovery and what runs; the target checks, the
    recreation reads and `up` go through a real Docker on the fake daemon."""

    def __init__(self, services, real, daemon, **kw):
        self.__dict__["real"] = real
        self.__dict__["daemon"] = daemon
        self.__dict__["before_up"] = None
        super().__init__(services, **kw)

    last_scales = property(lambda self: self.real.last_scales,
                           lambda self, value: setattr(self.real, "last_scales", value))
    last_one_shots = property(lambda self: self.real.last_one_shots,
                              lambda self, value: setattr(self.real, "last_one_shots", value))

    def one_shot_containers(self, services):
        self.__dict__.setdefault("one_shot_reads", []).append(sorted(services))
        return self.real.one_shot_containers(services)

    @property
    def command_started(self):
        return getattr(self.real, "command_started", True)

    def verify_target(self, services, also=()):
        super().verify_target(services, also)
        self.real.verify_target(services, also)

    def recreation(self, cmd, services, floor=None):
        self.__dict__.setdefault("recreation_reads", []).append(list(cmd))
        return self.real.recreation(cmd, services, floor)

    def up_build(self, services, log, cancel=None):
        if self.before_up is not None:
            self.before_up()
        return self.real.up_build(services, log, cancel)


def _live(settings, checkout, monkeypatch, running, extra=(), dep="db", condition="service_started"):
    """app depends on dep (an image service) with condition."""
    compose = settings.compose_dir
    compose.mkdir(parents=True, exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    containers = [container(name, svc, working_dir=compose, config_files="x")
                  for svc, names in running.items() for name in ([names] if isinstance(names, str) else names)]
    cfg = {"app": {"build": {"context": str(checkout / "app")}, "depends_on": {dep: {"condition": condition}}},
           "web": {"build": {"context": str(checkout / "web")}}, dep: {"image": "postgres:16"}}
    daemon = GitDaemon(containers=[*containers, *extra], services=cfg).install(monkeypatch)
    real = Docker(compose, ComposeTarget("inherit"))
    docker = Live(services_of(checkout), real, daemon, running=running, deps={"app": [dep]}, image_only=[dep])
    return docker, daemon


def _streams(daemon):
    return [argv for kind, argv, _cwd, _env in daemon.calls if kind == "stream"]


def test_the_build_argv_scales_every_replica_the_guard_counted(settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1", "stack-app-2"], "web": ["stack-web-1"], "db": ["stack-db-1", "stack-db-2"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    (argv,) = _streams(daemon)
    assert argv[-10:] == ["up", "-d", "--build", "--scale", "app=2", "--scale", "db=2", "--remove-orphans=false",
                          "--", "app"]
    # One daemon-wide read of every container right before it (the labels and the joiners).
    reads = [a for _k, a, _c, _e in daemon.calls if a[:3] == ["docker", "ps", "-a"]]
    assert ["docker", "ps", "-a", "-q", "--no-trunc"] in reads


def test_a_joiner_that_appears_before_the_last_check_is_refused_with_the_markers_put_back(
        settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)
    joiner = _foreign("sidecar", {"NetworkMode": "container:stack-app-1-id"})
    docker.before_up = lambda: daemon.containers.append(joiner)  # after the early check, before the guard
    ops, _lines = _ops(settings, docker)
    before = _built(settings)
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert "sidecar (no Compose project) joins the network namespace of stack-app-1 (service app)" in msg
    assert "Update them together by hand" in msg
    assert "then put them back (`docker compose up` never started)" in msg
    assert _streams(daemon) == []  # no compose process
    assert (_built(settings) or {}) == (before or {})  # the incomplete markers put back
    assert docker.recreation_reads == [["up", "-d", "--build"]]  # the early check passed


def test_a_failed_inspect_in_the_last_check_refuses(settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)
    docker.before_up = lambda: setattr(daemon, "inspect_error", "Error response from daemon: i/o timeout")
    ops, _lines = _ops(settings, docker)
    before = _built(settings)
    with pytest.raises(TargetRefusal, match="can't verify .*docker inspect failed: Error response from daemon"):
        ops.build(ops.find("checkout"), ["app"])
    assert _streams(daemon) == [] and (_built(settings) or {}) == (before or {})


def test_an_unreadable_item_refuses_as_cant_verify(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    d = Docker(compose, ComposeTarget("inherit"))
    item = container("stack-app-1", "app", working_dir=compose, config_files="x")
    del item["State"]
    GitDaemon(containers=[item], services={"app": {"image": "x/app:1"}}).install(monkeypatch)
    with pytest.raises(TargetRefused, match="can't verify which containers join .*without its ID, state"):
        d.recreation(["up", "-d", "--no-deps"], ["app"])


# -- 2. joiners (FakeDocker: the real rule, dockerctl.recreation_check) -------------------------------

def _host(kind, ref):
    return {"VolumesFrom": [f"{ref}:ro"]} if kind == "volumes_from" else {
        {"network": "NetworkMode", "ipc": "IpcMode", "pid": "PidMode"}[kind]: f"container:{ref}"}


WHAT = {"network": "the network namespace", "ipc": "the IPC namespace", "pid": "the PID namespace",
        "volumes_from": "the volumes"}


@pytest.mark.parametrize("kind", ["network", "ipc", "pid", "volumes_from"])
@pytest.mark.parametrize("ref", ["name", "slash-name", "id", "id-prefix"])
@pytest.mark.parametrize("owner", ["other-project", "no-project", "one-off"])
def test_build_refuses_a_joiner_before_anything_is_written(owner, ref, kind, settings, checkout, docker_for):
    docker = docker_for()
    target = {"name": "app_c", "slash-name": "/app_c", "id": _app_id(docker), "id-prefix": _app_id(docker)[:12]}[ref]
    if owner == "one-off":
        docker.oneoffs = {"web": ["web_run_1"]}
        docker.host_config = {"web_run_1": _host(kind, target)}
        who = "web_run_1 (a `docker compose run` container of project stack)"
    elif owner == "other-project":
        docker.foreign = [_foreign("other-x-1", _host(kind, target), project="other", service="x")]
        who = "other-x-1 (project other, service x)"
    else:
        docker.foreign = [_foreign("sidecar", _host(kind, target))]
        who = "sidecar (no Compose project)"
    ops, _lines = _ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert f"{who} joins {WHAT[kind]} of app_c (service app)" in msg
    assert "Update them together by hand" in msg and "nothing was changed" in msg
    assert docker.builds == [] and docker.recreation_reads == [["up", "-d", "--build"]]  # the early check
    assert _built(settings) is None and git(checkout, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("owner", ["other-project", "no-project", "one-off"])
def test_pull_refuses_a_joiner_anywhere_on_the_daemon(owner, settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest"}, run)
    vpn = docker.container_info(["vpn_c"])["vpn_c"]["id"]
    if owner == "one-off":
        docker.oneoffs = {"vpn": ["vpn_run_1"]}  # one-offs of the pulled service itself are never exempt
        docker.host_config = {"vpn_run_1": {"NetworkMode": f"container:{vpn}"}}
        who = "vpn_run_1 (a `docker compose run` container of project stack)"
    elif owner == "other-project":
        docker.foreign = [_foreign("media-qbit-1", {"NetworkMode": f"container:{vpn}"}, project="media", service="qbit")]
        who = "media-qbit-1 (project media, service qbit)"
    else:
        docker.foreign = [_foreign("qbit", {"NetworkMode": f"container:{vpn[:12]}"})]
        who = "qbit (no Compose project)"
    ops, _lines = _ops(settings, docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.pull_images("qmcgaw/gluetun:latest")
    assert f"{who} joins the network namespace of vpn_c (service vpn)" in str(exc.value)
    assert "Update them together by hand" in str(exc.value) and "nothing was changed" in str(exc.value)
    assert docker.pulls == [] and docker.ups == []


def test_a_replica_of_a_service_in_the_set_joining_by_service_refuses(settings, checkout, docker_for):
    """Stage 3d review round 8, owner decision: a `service:` namespace join
    is no longer exempt when both are in the set (this used to pass):
    Compose may restart app under the same ID without recreating web."""
    class Sharing(FakeDocker):
        def compose_services(self):
            out = super().compose_services()
            out["web"]["shares"] = ["app"]  # network_mode: service:app
            return out

    docker = Sharing(services_of(checkout))
    docker.host_config = {"web_c": {"NetworkMode": f"container:{_app_id(docker)}"}}
    ops, lines = _ops(settings, docker)
    remedy = ("in the compose directory: `docker compose up -d --force-recreate app web`; nothing was changed")
    for selected in (["app", "web"], ["app"]):
        with pytest.raises(TargetRefusal) as exc:
            _ops(settings, docker)[0].build(ops.find("checkout"), selected)
        msg = str(exc.value)
        assert msg.startswith("web_c (project stack, service web) joins the network namespace of app_c (service app). "
                              "controllerd doesn't update a container that shares another container's network, IPC "
                              "or PID namespace"), msg
        assert remedy in msg, msg
    assert docker.builds == [] and _built(settings) is None


def test_a_compose_file_join_of_a_running_service_without_a_live_one(settings, checkout, docker_for):
    """web's compose file joins app while its running container was
    created otherwise (no live join). A namespace (network_mode
    service:app): nothing of web is in a namespace `up` replaces, and
    `up app` leaves web alone; the compose-file rule for namespaces is gone
    (stage 3d review round 8), the build passes. volumes_from naming app:
    the compose-file rule stays, unchanged."""
    class Sharing(FakeDocker):
        web_joins: dict = {}

        def compose_services(self):
            out = super().compose_services()
            out["web"].update(self.web_joins)
            return out

    docker = Sharing(services_of(checkout))
    docker.web_joins = {"network_mode": "service:app"}
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    docker = Sharing(services_of(checkout))
    docker.web_joins = {"volumes_from": ["app"]}
    with pytest.raises(TargetRefusal, match=r"service web of project stack \(its compose volumes_from names one of "
                                            r"them\)"):
        _ops(settings, docker)[0].build(_ops(settings, docker)[0].find("checkout"), ["app"])
    assert docker.builds == []


def test_stopped_joiners_and_shared_named_volumes_dont_refuse(settings, checkout, docker_for):
    docker = docker_for()
    volume = {"Binds": ["shared:/data"], "Mounts": [{"Type": "volume", "Name": "shared", "Destination": "/data"}]}
    docker.host_config = {"app_c": dict(volume), "web_c": dict(volume)}
    docker.foreign = [_foreign("backup", dict(volume)),  # mounts the same named volume: fine
                      _foreign("old-sidecar", {"NetworkMode": "container:app_c"}, status="exited")]  # not active
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines


def test_recreation_check_rules_directly():
    items = [
        {"Id": "a" * 64, "Name": "/stack-app-1", "State": {"Status": "running"}, "HostConfig": {},
         "Config": {"Labels": {"com.docker.compose.project": "stack", "com.docker.compose.service": "app",
                               "com.docker.compose.config-hash": "x", "com.docker.compose.oneoff": "False"}}},
        # The self-update helper (a `docker run` of an image Compose built): no config-hash, not a replica.
        {"Id": "h" * 64, "Name": "/controllerd-self-update-x", "State": {"Status": "running"}, "HostConfig": {},
         "Config": {"Labels": {"com.docker.compose.project": "stack", "com.docker.compose.service": "app"}}},
        {"Id": "b" * 64, "Name": "/stack-app-2", "State": {"Status": "restarting"}, "HostConfig": {},
         "Config": {"Labels": {"com.docker.compose.project": "stack", "com.docker.compose.service": "app",
                               "com.docker.compose.config-hash": "x"}}},  # no oneoff label: a replica (isNotOneOff)
        {"Id": "c" * 64, "Name": "/stack-app-3", "State": {"Status": "exited"}, "HostConfig": {},
         "Config": {"Labels": {"com.docker.compose.project": "stack", "com.docker.compose.service": "app",
                               "com.docker.compose.config-hash": "x", "com.docker.compose.oneoff": "False"}}},
    ]
    assert dockerctl.recreation_check(items, "stack", ["app"], {}) == {"app": 2}
    assert dockerctl.recreation_check(items, "stack", ["app"], {}, floor={"app": 3}) == {"app": 3}
    assert dockerctl.recreation_check(items, "stack", ["web"], {}) == {}  # no replica: no --scale
    assert dockerctl.recreation_check(items, "other", ["app"], {}) == {}
    with pytest.raises(ValueError):
        dockerctl.recreation_check([*items, {"Id": "d" * 64, "Name": "/x", "HostConfig": {}}], "stack", ["app"], {})
    assert dockerctl.with_scales(["docker", "compose", "up", "-d", "--remove-orphans=false", "--", "app"],
                                 {"web": 1, "app": 2}) == [
        "docker", "compose", "up", "-d", "--scale", "app=2", "--scale", "web=1", "--remove-orphans=false", "--", "app"]


# -- review round 1 -----------------------------------------------------------------------------------------
# 1. what `up` may recreate is its runtime closure (the services and their
#    depends_on), never a service used only as a `service:` build context
#    (docker/compose v5.8.0 internal/build addBuildDependencies adds those
#    to the services BUILT only).

def test_up_closure_is_the_runtime_closure_and_command_closure_keeps_the_build_contexts():
    cfg = {"app": {"build": {"context": ".", "additional_contexts": {"base": "service:base"}},
                   "depends_on": {"db": {"condition": "service_started"}}},
           "base": {"build": {"context": "base"}, "depends_on": {"basedb": {}}},
           "basedb": {"image": "postgres:16"},
           "db": {"image": "postgres:16", "depends_on": {"vpn": {}}}, "vpn": {"image": "gluetun"},
           "side": {"image": "x", "network_mode": "service:vpn", "links": ["db:database"]}}
    up = ["up", "-d", "--build", "--remove-orphans=false", "--", "app"]
    assert dockerctl.up_closure(up, ["app"], cfg) == {"app", "db", "vpn"}  # never base (nor what base needs)
    assert dockerctl.up_closure(["up", "-d", "--no-deps"], ["app"], cfg) == {"app"}
    assert dockerctl.up_closure(["up", "-d"], ["side"], cfg) == {"side", "vpn", "db"}  # compose-go's implicit ones
    # What gets built and label-checked (3a/3c) still follows the contexts.
    assert dockerctl.command_closure(up, ["app"], cfg) == {"app", "db", "vpn", "base", "basedb"}


def _context_docker(docker_for, checkout, **kw):
    """app builds FROM web (additional_contexts: service:web), web runs."""
    return docker_for(extra={"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                     "service_contexts": ["web"]}}, **kw)


def test_a_joiner_of_a_running_context_only_service_doesnt_refuse_and_it_gets_no_scale(settings, checkout,
                                                                                        docker_for):
    docker = _context_docker(docker_for, checkout)
    docker.foreign = [_foreign("sidecar", {"NetworkMode": "container:web_c"})]  # joins web, which up won't recreate
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert docker.scaled == [{"app": 1}] and ops.kept_replicas == {"app": 1}  # no --scale web=1
    assert any("web" in v for v in docker.verified)  # (the label checks still cover what is built)


def test_a_joiner_of_a_running_depends_on_dependency_still_refuses(settings, checkout, docker_for):
    docker = _context_docker(docker_for, checkout, running={"app": "app_c", "web": "web_c", "db": "db_c"},
                             deps={"app": ["db"]}, image_only=["db"])
    docker.foreign = [_foreign("sidecar", {"NetworkMode": "container:db_c"})]
    ops, _lines = _ops(settings, docker)
    with pytest.raises(TargetRefusal, match=r"sidecar \(no Compose project\) joins the network namespace of db_c "
                                            r"\(service db\)"):
        ops.build(ops.find("checkout"), ["app"])
    assert docker.builds == []


def test_the_real_docker_passes_no_scale_for_a_context_only_service_and_ignores_its_joiner(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    cfg = {"app": {"build": {"context": "app", "additional_contexts": {"base": "service:base"}},
                   "depends_on": {"db": {"condition": "service_started"}}},
           "base": {"build": {"context": "base"}}, "db": {"image": "postgres:16"}}
    containers = [container(n, s, working_dir=compose, config_files="x")
                  for n, s in (("stack-app-1", "app"), ("stack-base-1", "base"), ("stack-base-2", "base"),
                               ("stack-db-1", "db"))]
    joiner = _foreign("sidecar", {"NetworkMode": "container:stack-base-1"})
    daemon = GitDaemon(containers=[*containers, joiner], services=cfg).install(monkeypatch)
    d = Docker(compose, ComposeTarget("inherit"))
    d.verify_target(["app", "base", "db"])
    assert d.up_build(["app"], lambda _l: None) == 0
    (argv,) = _streams(daemon)
    assert argv[-8:] == ["--build", "--scale", "app=1", "--scale", "db=1", "--remove-orphans=false", "--", "app"]
    assert d.last_scales == {"app": 1, "db": 1}


# 2. a joiner's targets are every container of a service `up` acts on,
#    whatever its state; the counts stay running/restarting/paused only.

def test_an_exited_dependency_with_a_running_foreign_joiner_refuses(settings, checkout, docker_for):
    docker = docker_for(running={"app": "app_c", "web": "web_c"}, deps={"app": ["vpn"]}, image_only=["vpn"])
    docker.exited = {"vpn": ["vpn_c"]}  # `up` starts it again as a new container
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines  # nothing joins it: fine,
    assert docker.scaled == [{"app": 1}]  # and an exited container is never counted
    docker.foreign = [_foreign("qbit", {"NetworkMode": "container:vpn_c"})]
    with pytest.raises(TargetRefusal) as exc:
        _ops(settings, docker)[0].build(ops.find("checkout"), ["app"])
    assert "qbit (no Compose project) joins the network namespace of vpn_c (service vpn)" in str(exc.value)
    assert "Update them together by hand" in str(exc.value)
    assert docker.builds == [["app"]]  # (the first build only)


@pytest.mark.parametrize("ref", ["name", "id-prefix"])
def test_an_exited_replica_of_the_built_service_with_a_running_joiner_refuses(ref, settings, checkout, docker_for):
    docker = docker_for(running={"app": "app_c", "web": "web_c"})
    docker.exited = {"app": ["app_c2"]}  # above the scale: `up` removes it
    target = "app_c2" if ref == "name" else _app_id(docker, "app_c2")[:12]
    docker.foreign = [_foreign("other-x-1", {"VolumesFrom": [f"{target}:ro"]}, project="other", service="x")]
    ops, _lines = _ops(settings, docker)
    with pytest.raises(TargetRefusal, match=r"other-x-1 \(project other, service x\) joins the volumes of app_c2 "
                                            r"\(service app\)"):
        ops.build(ops.find("checkout"), ["app"])
    assert docker.builds == [] and _built(settings) is None


def test_recreation_check_targets_any_state_and_counts_the_active_ones():
    def item(cid, name, service, status, host=None, project="stack", oneoff="False"):
        labels = {"com.docker.compose.project": project, "com.docker.compose.service": service,
                  "com.docker.compose.config-hash": "x", "com.docker.compose.oneoff": oneoff} if service else {}
        return {"Id": cid * 64, "Name": f"/{name}", "State": {"Status": status}, "HostConfig": host or {},
                "Config": {"Labels": labels}}

    base = [item("a", "stack-app-1", "app", "running"), item("b", "stack-app-2", "app", "created"),
            item("c", "stack-app-3", "app", "exited")]
    assert dockerctl.recreation_check(base, "stack", ["app"], {}) == {"app": 1}
    for target in ("stack-app-2", "/stack-app-3", "c" * 12):
        with pytest.raises(TargetRefused, match="sidecar .* joins the PID namespace of stack-app-"):
            dockerctl.recreation_check([*base, item("s", "sidecar", "", "running", {"PidMode": f"container:{target}"})],
                                       "stack", ["app"], {})
    # A stopped joiner still doesn't count; the exited replicas of the
    # service itself are exempt (recreated along), a one-off never is.
    assert dockerctl.recreation_check([*base, item("s", "sidecar", "", "exited", {"PidMode": "container:stack-app-3"}),
                                       item("d", "stack-app-4", "app", "exited", {"IpcMode": "container:stack-app-1"})],
                                      "stack", ["app"], {}) == {"app": 1}
    with pytest.raises(TargetRefused, match="stack-app-run-x .* joins the IPC namespace of stack-app-3"):
        dockerctl.recreation_check([*base, item("e", "stack-app-run-x", "app", "running",
                                                {"IpcMode": "container:stack-app-3"}, oneoff="True")],
                                   "stack", ["app"], {})
    # A fixed container:<name> of a stopped container of a service acted,
    # as Docker keeps it in the joiner's HostConfig. (Review round 5 of
    # 3d: container refs are resolved live only, by Docker's lookup
    # order; the compose file's own `container:` entry is never matched.)
    with pytest.raises(TargetRefused, match=r"stack-web-1 \(project stack, service web\) joins the PID namespace "
                                            r"of stack-app-3 \(service app\)"):
        dockerctl.recreation_check([*base, item("w", "stack-web-1", "web", "running",
                                                {"PidMode": "container:stack-app-3"})], "stack", ["app"],
                                   {"web": {"pid": "container:stack-app-3"}})


# 3. the replicas and the joiners are read right before the process starts:
#    after the log line and env(), before before_start (the binding's last
#    re-check, which stays the very last step: review round 6 of 3d moved
#    it back after this read; until then it came before it, and these
#    tests made their changes in it).

def _after_the_guard(d, change):
    """Make change() happen after d's real label guard (_guard, its reads
    and checks unchanged) and its log line and env(), right before the
    late read it returns for an `up` runs (Docker._stream)."""
    real = d._guard

    def guard(*a, **k):
        late = real(*a, **k)
        if late is None:
            return None

        def changed_then_late():
            change()
            return late()

        return changed_then_late

    d._guard = guard


def _late_docker(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    daemon = GitDaemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files="x")],
                       services={"app": {"image": "x/app:1"}}).install(monkeypatch)
    d = Docker(compose, ComposeTarget("inherit"))
    real_env = d.env
    d.env = lambda: (daemon.calls.append(("env", [], None, None)), real_env())[1]
    return d, daemon, compose


@pytest.mark.parametrize("up", ["build", "no-deps"])
def test_a_replica_added_after_the_guard_is_counted_and_nothing_is_logged_once_started(up, tmp_path, monkeypatch):
    d, daemon, compose = _late_docker(tmp_path, monkeypatch)
    _after_the_guard(d, lambda: daemon.containers.append(
        container("stack-app-2", "app", working_dir=compose, config_files="x")))
    d.before_start = lambda: daemon.calls.append(("before_start", [], None, None))
    log = lambda line: daemon.calls.append(("log", [line], None, None))  # noqa: E731
    d.verify_target(["app"])
    daemon.calls.clear()
    if up == "build":
        assert d.up_build(["app"], log) == 0
    else:
        assert d.up_no_deps(["app"], log, scales={"app": 1}) == 0
    (argv,) = _streams(daemon)
    assert argv[argv.index("--scale"):argv.index("--scale") + 2] == ["--scale", "app=2"]
    assert d.last_scales == {"app": 2}
    # The order: the label guard's reads, the log line (the placeholder
    # where --scale goes), the environment, then the compose config read
    # again (stage 3d review round 2: never the guard's copy) and the one
    # read of every container, then before_start, then the process: the
    # binding's re-check is the very last step before it (review round 6
    # of 3d; rounds 1 to 5 pinned before_start before those reads), and
    # nothing is logged once it started (review round 3: Ops logs the
    # values passed after it ended).
    seen = [(k, a) for k, a, _c, _e in daemon.calls]
    at = [k for k, _a in seen].index("log")
    line = seen[at][1][0]
    assert line.startswith(f"$ cd {compose} && docker compose") and "app=" not in line
    assert line.endswith(f" {dockerctl.SCALE_PLACEHOLDER} --remove-orphans=false -- app"), line
    tail = [(k, Daemon.sub(a) if k == "run" and a[:2] == ["docker", "compose"] else a[:5])
            for k, a in seen[at + 1:]]
    assert tail[0] == ("env", [])  # _stream's own env(), before the late read
    assert [t for t in tail if t[0] != "env"] == [("run", ["config", "--format", "json"]),
                                                  ("run", ["docker", "ps", "-a", "-q", "--no-trunc"]),
                                                  ("run", ["docker", "inspect", "--type", "container", "--"]),
                                                  ("before_start", []),
                                                  ("stream", argv[:5])]
    assert tail[-2:] == [("before_start", []), ("stream", argv[:5])]  # nothing between them


def test_a_joiner_started_after_the_guard_refuses_with_nothing_started(tmp_path, monkeypatch):
    d, daemon, _compose = _late_docker(tmp_path, monkeypatch)
    _after_the_guard(d, lambda: daemon.containers.append(_foreign("sidecar", {"NetworkMode": "container:stack-app-1"})))
    rechecks = []
    d.before_start = lambda: rechecks.append(1)
    d.verify_target(["app"])
    lines = []
    with pytest.raises(TargetRefused, match=r"sidecar \(no Compose project\) joins the network namespace of "
                                            r"stack-app-1 \(service app\)"):
        d.up_build(["app"], lines.append)
    assert _streams(daemon) == [] and d.command_started is False and d.last_scales is None
    assert rechecks == []  # refused by the late read, before the binding's re-check
    assert len(lines) == 1 and lines[0].startswith("$ cd ")  # never the "started" line
    # Nothing counts as verified after that refusal: the next command refuses.
    with pytest.raises(TargetRefused, match="were not checked against the Compose selection first"):
        d.up_build(["app"], lines.append)


def test_through_ops_a_joiner_started_after_the_label_guard_is_refused_with_the_markers_put_back(
        settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)
    joiner = _foreign("sidecar", {"NetworkMode": "container:stack-db-1-id"})
    # Inside Docker._stream: after the label guard and the log line, before the late read.
    _after_the_guard(docker.real, lambda: daemon.containers.append(joiner))
    ops, lines = _ops(settings, docker)
    before = _built(settings)
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert "sidecar (no Compose project) joins the network namespace of stack-db-1 (service db)" in msg
    assert "Update them together by hand" in msg
    assert "then put them back (`docker compose up` never started)" in msg
    assert _streams(daemon) == [] and docker.command_started is False
    assert (_built(settings) or {}) == (before or {})  # the incomplete markers put back


def test_through_ops_a_replica_added_after_the_label_guard_is_kept_and_checked(settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)

    def change():
        daemon.containers.append(container("stack-app-2", "app", working_dir=settings.compose_dir, config_files="x"))
        docker.running_map["app"] = ["stack-app-1", "stack-app-2"]

    _after_the_guard(docker.real, change)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    (argv,) = _streams(daemon)
    assert "app=2" in argv and ops.kept_replicas == {"app": 2, "db": 1}
    # The placeholder before the start, the values once the process ended.
    (cmd,) = [i for i, line in enumerate(lines) if line.startswith("$ cd ") and " up " in line]
    assert dockerctl.SCALE_PLACEHOLDER in lines[cmd] and "app=2" not in lines[cmd]
    assert lines.index("Kept the replicas: app 2, db 1 (passed as --scale)") > cmd, lines


# -- review round 2 -----------------------------------------------------------------------------------------
# 1. the last check reads the compose config again (never the guard's copy):
#    a service it acts on that the guard didn't verify refuses.

def test_a_depends_on_added_after_the_guard_refuses_with_nothing_started(tmp_path, monkeypatch):
    d, daemon, compose = _late_docker(tmp_path, monkeypatch)
    # db runs two replicas and has a joiner: the guard's config never saw it.
    daemon.containers += [container("stack-db-1", "db", working_dir=compose, config_files="x"),
                          container("stack-db-2", "db", working_dir=compose, config_files="x"),
                          _foreign("sidecar", {"NetworkMode": "container:stack-db-1"})]

    def change():  # a content edit: passes the binding's re-check
        daemon.services = {"app": {"image": "x/app:1", "depends_on": {"db": {"condition": "service_started"}}},
                           "db": {"image": "postgres:16"}}

    _after_the_guard(d, change)
    d.verify_target(["app"])
    lines = []
    with pytest.raises(TargetRefused) as exc:
        d.up_build(["app"], lines.append)
    assert str(exc.value) == "the Compose file changed since the check: db wasn't checked; nothing was started"
    assert _streams(daemon) == [] and d.command_started is False and d.last_scales is None
    assert d.last_one_shots == frozenset()
    # Nothing counts as verified after it: the next command refuses.
    with pytest.raises(TargetRefused, match="were not checked against the Compose selection first"):
        d.up_build(["app"], lines.append)


def test_the_last_check_reads_the_config_once_more_and_passes_when_it_didnt_change(tmp_path, monkeypatch):
    d, daemon, _compose = _late_docker(tmp_path, monkeypatch)
    d.before_start = lambda: daemon.calls.append(("before_start", [], None, None))
    d.verify_target(["app"])
    daemon.calls.clear()
    assert d.up_build(["app"], lambda _l: None) == 0
    configs = [i for i, (k, a, _c, _e) in enumerate(daemon.calls)
               if k == "run" and a[:2] == ["docker", "compose"] and Daemon.sub(a) == ["config", "--format", "json"]]
    at = [k for k, *_r in daemon.calls].index("before_start")
    # The guard's, then one more in the last check, then the binding's
    # re-check (review round 6 of 3d: it came between the two before).
    assert len(configs) == 2 and configs[0] < configs[1] < at
    assert d.last_scales == {"app": 1}


def test_through_ops_a_dependency_added_after_the_label_guard_refuses_with_the_markers_put_back(
        settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)

    def change():
        daemon.services = {**daemon.services, "cache": {"image": "redis:7"}}
        daemon.services["app"] = {**daemon.services["app"],
                                  "depends_on": {"db": {"condition": "service_started"}, "cache": {}}}

    _after_the_guard(docker.real, change)
    ops, _lines = _ops(settings, docker)
    before = _built(settings)
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert "the Compose file changed since the check: cache wasn't checked; nothing was started" in msg
    assert "then put them back (`docker compose up` never started)" in msg
    assert _streams(daemon) == [] and docker.command_started is False
    assert (_built(settings) or {}) == (before or {})


# 2. a running joiner whose `container:<ref>` names no container now (its
#    target may have been renamed: Docker keeps the ref as given) can't be
#    verified: refused; stopped joiners and refs to other containers don't.

def test_recreation_check_resolves_refs_against_every_container():
    def item(cid, name, service, status="running", host=None):
        labels = {"com.docker.compose.project": "stack", "com.docker.compose.service": service,
                  "com.docker.compose.config-hash": "x", "com.docker.compose.oneoff": "False"} if service else {}
        return {"Id": cid, "Name": f"/{name}", "State": {"Status": status, "StartedAt": STARTED},
                "HostConfig": host or {}, "Config": {"Labels": labels}, "Created": CREATED}

    app = item("ab12" + "0" * 60, "stack-app-1", "app")
    web = item("ab34" + "0" * 60, "stack-web-1", "web")
    base = [app, web]

    def check(host, status="running", acted=("app",), extra=()):
        return dockerctl.recreation_check([*base, *extra, item("f" * 64, "sidecar", "", status, host)],
                                          "stack", list(acted), {})

    for host in ({"NetworkMode": "container:old-name"}, {"IpcMode": "container:old-name"},
                 {"PidMode": "container:/old-name"}, {"VolumesFrom": ["old-name:ro"]}):
        with pytest.raises(TargetRefused) as exc:
            check(host)
        ref = "/old-name" if "PidMode" in host else "old-name"
        assert str(exc.value).startswith(dockerctl._JOINS_UNVERIFIED + ": sidecar (no Compose project) joins ")
        assert f'of "{ref}", which no container on the daemon has as its ID, an ID prefix or its name (the ' \
               "container may have been renamed), so it may be joined to a container `docker compose up` may " \
               "recreate" in str(exc.value)
        assert check(host, status="exited") == {"app": 1}  # a stopped joiner doesn't refuse
    # Resolved to a container outside the acted set: not a target.
    assert check({"NetworkMode": "container:stack-web-1"}) == {"app": 1}
    assert check({"NetworkMode": "container:" + web["Id"][:12]}) == {"app": 1}
    # A current name wins over an ID prefix: "ab12" names another container here.
    assert check({"NetworkMode": "container:ab12"}, extra=[item("c" * 64, "ab12", "")]) == {"app": 1}
    # An ambiguous ID prefix: refused when a target is among the matches.
    with pytest.raises(TargetRefused, match=r'"ab", an ID prefix of several containers, stack-app-1 among them'):
        check({"NetworkMode": "container:ab"})
    assert check({"NetworkMode": "container:ab"}, acted=("db",)) == {}  # (neither is a target)
    # Nothing `up` acts on has a container: nothing it replaces can carry the old name.
    assert check({"NetworkMode": "container:old-name"}, acted=("db",)) == {}
    # With a real joiner too: both named, one refusal.
    with pytest.raises(TargetRefused) as exc:
        check({"NetworkMode": "container:old-name", "PidMode": "container:stack-app-1"})
    assert '"old-name"' in str(exc.value) and "joins the PID namespace of stack-app-1 (service app)" in str(exc.value)


@pytest.mark.parametrize("status", ["running", "restarting", "paused", "exited"])
def test_build_refuses_a_running_joiner_of_a_name_nothing_has(status, settings, checkout, docker_for):
    docker = docker_for()
    docker.foreign = [_foreign("sidecar", {"NetworkMode": "container:app-before-rename"}, status=status)]
    ops, lines = _ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    if status == "exited":  # a stopped joiner still doesn't refuse
        assert ops.build(ops.find("checkout"), ["app"]) is True, lines
        return
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert "can't verify which containers join" in msg and 'sidecar (no Compose project) joins the network ' \
           'namespace of "app-before-rename"' in msg and "may have been renamed" in msg
    assert "nothing was changed" in msg
    assert docker.builds == [] and _built(settings) is None and git(checkout, "rev-parse", "HEAD") == head


def test_build_passes_a_running_joiner_of_a_container_outside_the_update(settings, checkout, docker_for):
    docker = docker_for()
    docker.foreign = [_foreign("vpn", {}), _foreign("qbit", {"NetworkMode": "container:vpn"}),
                      _foreign("backup", {"VolumesFrom": ["web_c:ro"]})]
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines


def test_pull_refuses_a_running_joiner_of_a_name_nothing_has(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest"}, run)
    docker.foreign = [_foreign("qbit", {"NetworkMode": "container:gluetun"})]  # vpn_c was "gluetun" once
    ops, _lines = _ops(settings, docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.pull_images("qmcgaw/gluetun:latest")
    assert 'qbit (no Compose project) joins the network namespace of "gluetun"' in str(exc.value)
    assert "nothing was changed" in str(exc.value)
    assert docker.pulls == [] and docker.ups == []
    docker.foreign = [_foreign("qbit", {"NetworkMode": "container:gluetun"}, status="exited")]
    assert _ops(settings, docker)[0].pull_images("qmcgaw/gluetun:latest") is True


# 3. a one-shot (a dependency of an acted service with condition
#    service_completed_successfully) that exited 0 since the `up` started
#    counts as kept; a non-zero exit or a missing one is still short.

def _one_shot(docker_for, condition="service_completed_successfully", code=0):
    docker = docker_for(running={"app": "app_c", "web": "web_c", "migrate": "migrate_c"},
                        deps={"app": ["migrate"]}, image_only=["migrate"])
    docker.conditions = {"app": {"migrate": condition}}
    docker.exits = {"migrate": code}  # it runs, then exits during the up
    return docker


def test_a_one_shot_that_exits_0_during_the_up_is_kept(settings, checkout, docker_for):
    docker = _one_shot(docker_for)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert ops.kept_replicas == {"app": 1, "migrate": 1} and "migrate" not in docker.running_map
    assert docker.last_one_shots == {"migrate"} and docker.one_shot_reads == [["migrate"]]
    assert not any("Not (fully) running" in line for line in lines), lines


def test_a_one_shot_that_exits_1_is_short_and_named(settings, checkout, docker_for):
    docker = _one_shot(docker_for, code=1)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert any("Not (fully) running after the restart: migrate (0 of 1)" in line for line in lines), lines


def test_a_plain_dependency_that_stopped_is_short_as_before(settings, checkout, docker_for):
    docker = _one_shot(docker_for, condition="service_started")
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert any("Not (fully) running after the restart: migrate (0 of 1)" in line for line in lines), lines
    assert docker.last_one_shots == frozenset() and "one_shot_reads" not in docker.__dict__  # no second read


def test_a_failed_one_shot_read_counts_everything_short(settings, checkout, docker_for):
    docker = _one_shot(docker_for)
    docker.one_shot_error = "docker ps failed: Cannot connect to the Docker daemon"
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert any("Couldn't read what runs after the restart (docker ps failed" in line
               and "can't tell whether app, migrate run as before" in line for line in lines), lines


@pytest.mark.parametrize("code", [0, 1])
def test_a_one_shot_that_completes_lets_the_hand_off_run(code, pristine_settings, upstream, tmp_path):
    """The console's repo builds app here (`up --build app`, migrate run
    along), then hands the console's own rebuild off: only after an `up`
    whose services all run (or completed) as before."""
    from test_review_s3c_r3 import _compose_in_repo

    app = {"context": str(tmp_path / "checkout" / "app"), "dockerfile": "Dockerfile"}
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path,
                                           services={"controllerd": dict(app), "app": dict(app)}, in_container=True)
    docker.image_only = ["migrate"]
    docker.deps = {"app": ["migrate"]}
    docker.running_map["migrate"] = "migrate_c"
    docker.conditions = {"app": {"migrate": "service_completed_successfully"}}
    docker.exits = {"migrate": code}
    ops, lines = _ops(s, docker)
    if code == 0:
        assert ops.build(ops.find(str(checkout))) is True, lines
        assert docker.builds == [["app"]] and len(docker.detached) == 1  # app built and up, then handed off
    else:
        assert ops.build(ops.find(str(checkout))) is False
        assert docker.builds == [["app"]] and docker.detached == []
        assert any("migrate (0 of 1)" in line for line in lines), lines


def _stamp(when):
    """A Docker timestamp (nanoseconds, UTC) for time.time()-style when."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(when)) + f".{int(when % 1 * 1e9):09d}Z"


DAY = 86400.0


def _exits_during_up(monkeypatch, daemon, docker, name, code, how="now"):
    """The fake daemon's compose `up`: name's container exits with code
    once the process started. how: what the daemon's times say, by its own
    clock: "now" (FinishedAt by this host's clock; StartedAt as before: it
    was running), "behind"/"ahead" (FinishedAt a day before/after this
    host's clock: a daemon on another host whose clock is off), "rerun"
    (started and finished again, a day behind), "new" (Compose replaced it
    with a new container, which ran a day behind)."""
    stream = daemon.stream

    def run(cmd, log, **kw):
        result = stream(cmd, log, **kw)
        if "up" in cmd:
            when = time.time() + {"behind": -DAY, "ahead": DAY, "rerun": -DAY, "new": -DAY}.get(how, 0.0)
            for c in daemon.containers:
                if c["Name"] == f"/{name}":
                    started = c["State"].get("StartedAt", "")
                    if how in ("rerun", "new"):
                        started = _stamp(when - 5)
                    c["State"] = {"Status": "exited", "Running": False, "ExitCode": code, "StartedAt": started,
                                  "FinishedAt": _stamp(when)}
                    if how == "new":
                        c["Id"] = name + "-recreated-id"
            for svc, names in list(docker.running_map.items()):
                if name in ([names] if isinstance(names, str) else names):
                    docker.running_map.pop(svc)
        return result

    monkeypatch.setattr(dockerctl.procs, "stream", run)


@pytest.mark.parametrize("code,how,ok", [(0, "now", True), (1, "now", False), (0, "behind", True), (0, "ahead", True),
                                         (0, "rerun", True), (0, "new", True), (1, "behind", False),
                                         (1, "new", False)])
def test_through_the_real_docker_a_one_shot_counts_by_its_exit_code_and_the_daemons_times(code, how, ok, settings,
                                                                                         checkout, monkeypatch):
    """Review round 4 of 3d: a completion during the `up` is told by the
    daemon's own times (a new container, or StartedAt/FinishedAt changed
    since the last check read them), never against controllerd's clock: a
    daemon whose clock is a day behind (the old rule's "exited before the
    up") or ahead counts the same."""
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "migrate": ["stack-migrate-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running, dep="migrate",
                           condition="service_completed_successfully")
    _exits_during_up(monkeypatch, daemon, docker, "stack-migrate-1", code, how)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is ok, lines
    assert ops.kept_replicas == {"app": 1, "migrate": 1} and docker.last_one_shots == {"migrate"}
    assert docker.one_shot_reads == [["migrate"]]
    # One read of the project's containers (any state) after the up.
    (argv,) = _streams(daemon)
    after = [a for k, a, _c, _e in daemon.calls[[c[1] for c in daemon.calls].index(argv) + 1:] if k == "run"]
    assert after[0] == ["docker", "ps", "-a", "-q", "--no-trunc", "--filter", "label=com.docker.compose.project=stack"]
    assert after[1][:5] == ["docker", "inspect", "--type", "container", "--"] and len(after) == 2
    if not ok:
        assert any("Not (fully) running after the restart: migrate (0 of 1)" in line for line in lines), lines


def test_through_the_real_docker_a_failed_read_after_the_up_counts_everything_short(settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "migrate": ["stack-migrate-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running, dep="migrate",
                           condition="service_completed_successfully")
    _exits_during_up(monkeypatch, daemon, docker, "stack-migrate-1", 0)
    real_stream = dockerctl.procs.stream

    def broken(cmd, log, **kw):
        code = real_stream(cmd, log, **kw)
        daemon.inspect_error = "Error response from daemon: i/o timeout"
        return code

    monkeypatch.setattr(dockerctl.procs, "stream", broken)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert any("Couldn't read what runs after the restart" in line and "docker inspect failed" in line
               for line in lines), lines


def test_a_pulls_no_deps_up_leaves_the_dependant_out_so_no_one_shot(tmp_path, monkeypatch):
    """The pull path as before: `up --no-deps` of the one-shot alone acts on
    nothing that waits for it (Compose doesn't wait for it then), so it is
    no one-shot there and must run again like any other service."""
    compose = tmp_path / "docker"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    cfg = {"app": {"image": "x/app:1", "depends_on": {"migrate": {"condition": "service_completed_successfully"}}},
           "migrate": {"image": "x/migrate:1"}}
    GitDaemon(containers=[container(n, s, working_dir=compose, config_files="x")
                          for n, s in (("stack-app-1", "app"), ("stack-migrate-1", "migrate"))],
              services=cfg).install(monkeypatch)
    d = Docker(compose, ComposeTarget("inherit"))
    d.verify_target(["migrate"])
    assert d.up_no_deps(["migrate"], lambda _l: None, scales={"migrate": 1}) == 0
    assert d.last_one_shots == frozenset() and d.last_one_shot_times == {}  # (the last check ran: nothing to record)
    d.verify_target(["app", "migrate"])
    assert d.up_no_deps(["app", "migrate"], lambda _l: None) == 0
    assert d.last_one_shots == {"migrate"}  # both named: Compose waits for it
    assert d.last_one_shot_times == {"stack-migrate-1-id": (STARTED, "")}
    assert dockerctl.completion_deps({"app"}, {"app": {"depends_on": ["migrate"]}}) == frozenset()


def _completed_before(tmp_path, monkeypatch, finished):
    """app waits on migrate (service_completed_successfully), whose one
    container had exited 0 before the `up` (StartedAt STARTED, FinishedAt
    finished, by the daemon's clock), and app_c runs."""
    compose = tmp_path / "docker"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    cfg = {"app": {"image": "x/app:1", "depends_on": {"migrate": {"condition": "service_completed_successfully"}}},
           "migrate": {"image": "x/migrate:1"}}
    migrate = container("stack-migrate-1", "migrate", working_dir=compose, config_files="x")
    migrate["State"] = {"Status": "exited", "Running": False, "ExitCode": 0, "StartedAt": STARTED,
                        "FinishedAt": finished}
    daemon = GitDaemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files="x"), migrate],
                       services=cfg).install(monkeypatch)
    d = Docker(compose, ComposeTarget("inherit"))
    d.verify_target(["app"])
    return d, daemon, migrate


@pytest.mark.parametrize("offset", [-DAY, DAY], ids=["daemon-behind", "daemon-ahead"])
def test_a_one_shot_that_had_exited_0_before_the_up_with_its_times_unchanged_is_short(offset, tmp_path,
                                                                                     monkeypatch):
    """Review round 4 of 3d: an exit 0 the `up`'s last check already saw,
    StartedAt and FinishedAt unchanged after it, isn't a completion during
    the `up`, whatever the daemon's clock says (a day behind or ahead of
    this host's); the same container with a FinishedAt changed by the
    `up`, or a new one, is."""
    finished = _stamp(time.time() + offset)
    d, daemon, migrate = _completed_before(tmp_path, monkeypatch, finished)
    assert d.up_build(["app"], lambda _l: None) == 0  # (the fake daemon's up changes nothing)
    assert d.last_one_shots == {"migrate"}
    assert d.last_one_shot_times == {"stack-migrate-1-id": (STARTED, finished)}
    assert d.one_shot_replicas(["migrate"]) == {"migrate": 0}
    # The same container, run again by the `up` (its FinishedAt changed;
    # by the daemon's clock, still behind or ahead): completed during it.
    migrate["State"] = {**migrate["State"], "FinishedAt": _stamp(dockerctl.parse_docker_time(finished) + 1.0)}
    assert d.one_shot_replicas(["migrate"]) == {"migrate": 1}
    migrate["State"] = {**migrate["State"], "FinishedAt": finished, "StartedAt": finished}
    assert d.one_shot_replicas(["migrate"]) == {"migrate": 1}
    # ... unless it exited non-zero.
    migrate["State"] = {**migrate["State"], "ExitCode": 3}
    assert d.one_shot_replicas(["migrate"]) == {"migrate": 0}
    # A container the last check didn't see (Compose created it), exit 0,
    # its times whatever they are: completed during the `up`.
    migrate["State"] = {"Status": "exited", "Running": False, "ExitCode": 0, "StartedAt": STARTED,
                        "FinishedAt": finished}
    migrate["Id"] = "stack-migrate-1-new-id"
    assert d.one_shot_replicas(["migrate"]) == {"migrate": 1}


def test_without_the_last_checks_record_no_one_shot_counts(tmp_path, monkeypatch):
    """An `up` refused right before its start (here by the binding's
    re-check, which since review round 6 of 3d runs after the last check's
    read) records nothing, and nothing counts as completed."""
    d, daemon, _migrate = _completed_before(tmp_path, monkeypatch, _stamp(time.time()))
    d.before_start = lambda: (_ for _ in ()).throw(TargetRefused("refused late"))
    with pytest.raises(TargetRefused, match="refused late"):
        d.up_build(["app"], lambda _l: None)
    assert d.last_one_shot_times is None
    d._up_project = "stack"  # (even with a project from an earlier up)
    assert d.one_shot_replicas(["migrate"]) == {"migrate": 0}


# -- 3. Compose's volume prompt: stdin /dev/null, never -y/--yes ------------------------------------------

def test_every_compose_command_has_no_terminal_input_and_no_yes(tmp_path, monkeypatch):
    from fakes import fake_docker

    compose = tmp_path / "compose"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    fake = tmp_path / "fake"
    fake.mkdir()
    labels = {"com.docker.compose.project": "stack", "com.docker.compose.oneoff": "False",
              "com.docker.compose.config-hash": "0" * 64, "com.docker.compose.service": "app",
              "com.docker.compose.project.working_dir": str(compose)}
    (fake / "config.json").write_text(json.dumps({"name": "stack", "services": {"app": {"image": "x/app:1"}}}))
    (fake / "ps.json").write_text(json.dumps(
        {"Service": "app", "Name": "stack-app-1", "State": "running", "Labels": "com.docker.compose.oneoff=False"}))
    (fake / "inspect.json").write_text(json.dumps([{"Name": "/stack-app-1", "Id": "app-id", "Image": OLD,
                                                    "HostConfig": {}, "State": {"Status": "running"},
                                                    "Config": {"Labels": labels}}]))
    fake_docker.install(str(tmp_path / "bin"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(fake))
    monkeypatch.setenv("FAKE_DOCKER_MUTATIONS", "1")
    seen = []

    def popen(args, *a, **kw):
        seen.append((list(args), kw.get("stdin", "unset")))
        return REAL_POPEN(args, *a, **kw)

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    lines = []
    for d in (Docker(compose), Docker(compose, ComposeTarget("inherit"))):
        d.compose_services()
        d.running()
        for act in (lambda: d.pull(["app"], lines.append), lambda: d.up_no_deps(["app"], lines.append, scales={"app": 1}),
                    lambda: d.build_no_cache(["app"], lines.append), lambda: d.up_build(["app"], lines.append)):
            d.verify_target(["app"])
            assert act() == 0
    compose_calls = [(argv, stdin) for argv, stdin in seen if argv[:2] == ["docker", "compose"]]
    subs = {tuple(argv[4:6]) for argv, _ in compose_calls}
    assert {("pull", "--policy"), ("up", "-d"), ("build", "--no-cache"), ("config", "--format")} <= subs
    assert len([1 for argv, _ in compose_calls if "--build" in argv]) == 2
    for argv, stdin in seen:
        assert stdin is subprocess.DEVNULL, argv  # nothing can answer a prompt
        assert "-y" not in argv and "--yes" not in argv and not any(a.startswith("--yes=") for a in argv), argv


# -- 4. the checkout lock ---------------------------------------------------------------------------------

@contextlib.contextmanager
def held(checkout):
    """Another holder of the checkout's lock: another open file of it, flocked."""
    path = os.path.join(str(checkout), ".git", checkoutlock.LOCK_NAME)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield path
    finally:
        os.close(fd)


def free(checkout) -> bool:
    """Whether nobody holds the checkout's lock now (checked from another open file)."""
    path = os.path.join(str(checkout), ".git", checkoutlock.LOCK_NAME)
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _switchable(checkout, upstream):
    git(checkout, "switch", "-q", "-c", "feature")
    upstream.push("app/x.txt", "new\n")


@pytest.mark.parametrize("action", ["update", "switch", "build"])
def test_a_held_checkout_lock_refuses_busy_before_any_fetch_merge_or_compose(action, settings, checkout, upstream,
                                                                              docker_for):
    if action == "switch":
        _switchable(checkout, upstream)
    else:
        upstream.push("app/x.txt", "new\n")
    docker = docker_for()
    ops, _lines = _ops(settings, docker)
    repo = ops.find("checkout")
    before = refs(checkout)
    with held(checkout) as path:
        with pytest.raises(checkoutlock.CheckoutBusy) as exc:
            getattr(ops, action)(repo)
    assert isinstance(exc.value, Busy)
    assert str(checkout) in str(exc.value) and "another controllerd instance" in str(exc.value)
    assert path in str(exc.value)
    assert refs(checkout) == before  # no fetch (remote ref, FETCH_HEAD), merge or switch
    assert docker.builds == [] and docker.no_cache_builds == [] and docker.__dict__.get("recreation_reads") is None
    assert _built(settings) is None and not ops.attempted()
    assert free(checkout)


def test_a_child_process_holding_the_lock_refuses_and_its_release_lets_it_run(settings, checkout, docker_for):
    path = os.path.join(str(checkout), ".git", checkoutlock.LOCK_NAME)
    child = subprocess.Popen(
        [os.sys.executable, "-c", "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600); "
         "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()", path],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        docker = docker_for()
        ops, _lines = _ops(settings, docker)
        with pytest.raises(checkoutlock.CheckoutBusy):
            ops.build(ops.find("checkout"), ["app"])
        assert docker.builds == []
    finally:
        child.stdin.close()
        child.wait(10)
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert docker.builds == [["app"]]


def test_the_lock_is_held_while_compose_runs_and_released_after_success_failure_refusal_and_cancel(
        settings, checkout, docker_for):
    seen = []

    class Watching(FakeDocker):
        def up_build(self, services, log, cancel=None):
            seen.append(free(checkout))
            if getattr(self, "cancel_now", False):
                cancel.cancel()
                cancel.check()
            return super().up_build(services, log, cancel)

    docker = Watching(services_of(checkout))
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines  # success
    assert seen == [False] and free(checkout)
    docker.build_code = 1
    assert _ops(settings, docker)[0].build(ops.find("checkout"), ["app"]) is False  # failure
    assert free(checkout)
    docker.build_code = 0
    docker.foreign = [_foreign("sidecar", {"NetworkMode": "container:app_c"})]
    with pytest.raises(TargetRefusal):  # refusal
        _ops(settings, docker)[0].build(ops.find("checkout"), ["app"])
    assert free(checkout)
    docker.foreign = []
    docker.cancel_now = True
    with pytest.raises(procs.Cancelled):  # cancel
        _ops(settings, docker)[0].build(ops.find("checkout"), ["app"])
    assert free(checkout)


def test_switch_and_update_take_it_once_for_the_whole_action(settings, checkout, upstream, docker_for):
    _switchable(checkout, upstream)
    seen = []

    class Watching(FakeDocker):
        def up_build(self, services, log, cancel=None):
            seen.append(free(checkout))
            return super().up_build(services, log, cancel)

    docker = Watching(services_of(checkout))
    ops, lines = _ops(settings, docker)
    assert ops.switch(ops.find("checkout")) is True, lines  # switch -> build, re-entrant
    assert seen == [False] and free(checkout) and docker.builds
    assert git(checkout, "branch", "--show-current") == "main"


def test_a_worktree_and_its_main_checkout_share_one_lock(settings, checkout, tmp_path):
    wt = tmp_path / "wt"
    git(checkout, "worktree", "add", "-q", "-b", "side", str(wt))
    assert Git(str(wt)).common_dir() == os.path.realpath(str(checkout / ".git"))
    ops, _lines = _ops(settings, FakeDocker({}))
    with held(checkout):
        with pytest.raises(checkoutlock.CheckoutBusy):
            with ops.checkout_lock(engine.RepoInfo(str(wt))):
                pass
    with ops.checkout_lock(engine.RepoInfo(str(wt))):
        assert not free(checkout)  # held through the worktree, on the main checkout's .git
        with ops.checkout_lock(engine.RepoInfo(str(checkout))):  # the same lock: re-entrant, no self-deadlock
            pass
        assert not free(checkout)
    assert free(checkout)


@pytest.mark.parametrize("kind", ["symlink", "dangling-symlink", "directory", "fifo"])
def test_a_lock_path_that_isnt_a_regular_file_refuses(kind, settings, checkout, tmp_path, docker_for):
    path = checkout / ".git" / checkoutlock.LOCK_NAME
    target = tmp_path / "elsewhere"
    if kind == "symlink":
        target.write_text("")
        os.symlink(target, path)
    elif kind == "dangling-symlink":
        os.symlink(target, path)
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    docker = docker_for()
    ops, _lines = _ops(settings, docker)
    with pytest.raises(ActionError) as exc:
        ops.build(ops.find("checkout"), ["app"])
    assert str(path) in str(exc.value)
    assert ("symbolic link" if "symlink" in kind else "not a regular file") in str(exc.value)
    assert docker.builds == [] and _built(settings) is None
    if kind == "dangling-symlink":
        assert not target.exists()  # never created through the link
    assert os.path.islink(path) if "symlink" in kind else not path.is_file()  # left as it was


def test_a_read_only_git_directory_refuses(settings, checkout, docker_for):
    if os.geteuid() == 0:
        pytest.skip("root writes into a read-only directory")
    gitdir = checkout / ".git"
    mode = stat.S_IMODE(gitdir.stat().st_mode)
    os.chmod(gitdir, 0o555)
    try:
        ops, _lines = _ops(settings, docker_for())
        with pytest.raises(ActionError, match="can't be created or opened"):
            ops.build(ops.find("checkout"), ["app"])
    finally:
        os.chmod(gitdir, mode)


@pytest.mark.parametrize("umask", [0, 0o277])
def test_the_lock_file_is_created_0600_whatever_the_umask_and_kept(umask, settings, checkout, docker_for):
    path = checkout / ".git" / checkoutlock.LOCK_NAME
    assert not path.exists()
    old = os.umask(umask)
    try:
        ops, lines = _ops(settings, docker_for())
        assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    finally:
        os.umask(old)
    st = path.lstat()
    assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_size == 0
    path.write_text("left by the owner\n")  # never truncated or replaced: the same inode, the same bytes
    assert _ops(settings, docker_for())[0].build(ops.find("checkout"), ["app"]) is True
    assert path.lstat().st_ino == st.st_ino and path.read_text() == "left by the owner\n"
    assert git(checkout, "status", "--porcelain") == ""  # .git is never part of the work tree


def test_owner_audit_never_creates_the_lock(tmp_path, monkeypatch):
    from test_owner_audit import Deployment

    deploy = Deployment(tmp_path, monkeypatch)
    res = deploy.run()
    assert res.returncode == 0, res.stderr
    assert str(deploy.checkout) in deploy.report()["incumbent"]["computed"]["repos"]  # it read the checkout
    assert not (deploy.checkout / ".git" / checkoutlock.LOCK_NAME).exists()


# -- the self-update hand-off ---------------------------------------------------------------------------

def _console(pristine_settings, upstream, tmp_path):
    from test_review_s3c_r8 import _console_only

    return _console_only(pristine_settings, upstream, tmp_path)


def test_the_hand_off_still_launches_and_lets_go_of_the_lock(pristine_settings, upstream, tmp_path):
    s, checkout, docker = _console(pristine_settings, upstream, tmp_path)
    ops, lines = _ops(s, docker)
    assert ops.build(ops.find(str(checkout))) is True, lines
    (args,) = docker.detached
    assert f"--wait-lock={SELF_UPDATE_WAIT}" in args  # the helper waits for both locks, bounded
    assert free(checkout)  # let go when the build returned, before the run lock (the helper's turn)


def test_a_held_lock_refuses_the_hand_off(pristine_settings, upstream, tmp_path):
    s, checkout, docker = _console(pristine_settings, upstream, tmp_path)
    ops, lines = _ops(s, docker)
    repo = ops.find(str(checkout))
    with held(checkout):
        with pytest.raises(checkoutlock.CheckoutBusy):
            ops.build(repo)
        assert docker.detached == [] and docker.__dict__.get("probed") is None
        # update all's deferred hand-off takes it again (its update let go):
        # refused, reported as not started.
        ops2, lines2 = _ops(s, docker)
        ops2._pending_self_update = (repo, False, git(checkout, "rev-parse", "HEAD"))
        assert ops2.run_deferred_self_update() is False
        assert any("is not handed off" in line and "is busy" in line for line in lines2), lines2
        assert docker.detached == []
    ops3, lines3 = _ops(s, docker)
    ops3._pending_self_update = (repo, False, git(checkout, "rev-parse", "HEAD"))
    assert ops3.run_deferred_self_update() is True, lines3
    assert len(docker.detached) == 1 and free(checkout)


def test_the_helpers_build_waits_for_the_lock_within_its_wait(pristine_settings, upstream, tmp_path, monkeypatch):
    """The helper's `controllerd build --wait-lock=N` takes the run lock,
    then waits for the checkout lock with what is left of N (here a holder
    lets go after half a second); with no wait, Busy at once."""
    s, checkout, docker = _console(pristine_settings, upstream, tmp_path)
    s = dataclasses.replace(s, in_container=False)  # the helper: CONTROLLERD_IN_CONTAINER=0
    import controllerd.ops

    monkeypatch.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: docker)
    args = types.SimpleNamespace(wait_lock=0, repo=str(checkout), services="controllerd", require_clean=False,
                                 expect_head="", helper="")
    with held(checkout):
        with pytest.raises(checkoutlock.CheckoutBusy):
            cli.cmd_build(s, Store(s.data_dir), args)
    assert docker.builds == []
    holder = held(checkout)
    holder.__enter__()
    timer = threading.Timer(0.5, lambda: holder.__exit__(None, None, None))
    timer.start()
    try:
        started = time.monotonic()
        assert cli.cmd_build(s, Store(s.data_dir), types.SimpleNamespace(**{**vars(args), "wait_lock": 10})) == 0
        assert 0.4 <= time.monotonic() - started < 10
    finally:
        timer.join()
    assert docker.builds == [["controllerd"]] and free(checkout)


# -- public entry points: the CLI and the console ---------------------------------------------------------

def _patched(monkeypatch, docker):
    import controllerd.ops

    monkeypatch.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: docker)


def test_cli_build_and_switch_refuse_busy(settings, checkout, upstream, docker_for, monkeypatch):
    _switchable(checkout, upstream)
    docker = docker_for()
    _patched(monkeypatch, docker)
    before = refs(checkout)
    with held(checkout):
        with pytest.raises(checkoutlock.CheckoutBusy):
            cli.cmd_switch(settings, Store(settings.data_dir),
                           types.SimpleNamespace(wait_lock=0, repo=str(checkout), yes=True))
        with pytest.raises(checkoutlock.CheckoutBusy):
            cli.cmd_build(settings, Store(settings.data_dir), types.SimpleNamespace(
                wait_lock=0, repo=str(checkout), services="app", require_clean=False, expect_head="", helper=""))
    assert refs(checkout) == before  # switch: no status fetch either
    assert docker.builds == [] and _built(settings) is None


def test_cli_main_maps_a_busy_checkout_to_exit_75(monkeypatch, capsys):
    def busy(*_a):
        raise checkoutlock.CheckoutBusy("/opt/app", "/opt/app/.git/controllerd.lock")

    monkeypatch.setattr(cli, "cmd_build", busy)
    assert cli.main(["build", "app"]) == 75
    err = capsys.readouterr().err
    assert "the checkout /opt/app is busy" in err and "another controllerd instance" in err


def test_cli_update_skips_a_busy_repo(settings, checkout, upstream, docker_for, monkeypatch, capsys):
    upstream.push("app/x.txt", "new\n")
    docker = docker_for()
    _patched(monkeypatch, docker)
    head = git(checkout, "rev-parse", "HEAD")
    with held(checkout):
        code = cli.cmd_update(settings, Store(settings.data_dir),
                              types.SimpleNamespace(wait_lock=0, dry_run=False, no_prompt=True))
    out = capsys.readouterr().out
    assert code == 1 and "skipped: the checkout" in out and "is busy" in out
    assert git(checkout, "rev-parse", "HEAD") == head and docker.builds == []  # no merge, no build


@pytest.mark.parametrize("action", ["build", "update", "switch"])
def test_console_repo_jobs_end_failed_busy(action, settings, checkout, upstream, docker_for, monkeypatch):
    if action == "switch":
        _switchable(checkout, upstream)
    else:
        upstream.push("app/x.txt", "new\n")
    docker = docker_for()
    console, refreshed = console_for(settings, docker, monkeypatch)
    before = refs(checkout)
    manager = JobManager(Store(settings.data_dir))
    with held(checkout):
        job = manager.submit(action, action, "owner", console.job_repo(action, str(checkout)))
        for _ in range(500):
            if manager.current() is None:
                break
            time.sleep(0.02)
    job = manager.get(job.id)
    assert job.status == FAILED and "is busy" in job.summary
    log = manager.read_log(job.id)[0]
    assert "Busy: the checkout" in log and "Traceback" not in log
    assert refs(checkout) == before and docker.builds == [] and refreshed == []


def test_console_update_all_skips_a_busy_repo(settings, checkout, upstream, docker_for, monkeypatch):
    upstream.push("app/x.txt", "new\n")
    docker = docker_for()
    console, _refreshed = console_for(settings, docker, monkeypatch)
    head = git(checkout, "rev-parse", "HEAD")
    lines = []
    with held(checkout):
        result = console.job_update_all(ctx_for(lines))
    assert result.ok is False and git(checkout, "rev-parse", "HEAD") == head and docker.builds == []
    assert any(line.startswith("skipped: the checkout") for line in lines), lines


# -- review round 3 -----------------------------------------------------------------------------------------
# 1. nothing is logged from procs.stream's on_start (it runs before
#    cancel.attach and inside the deferred-signal window): the `up` line
#    before the start has a placeholder where --scale goes, and Ops logs
#    the values passed once the process has ended.

def test_a_log_write_that_stalls_once_up_started_doesnt_hold_off_a_cancel(tmp_path, monkeypatch):
    d, daemon, compose = _late_docker(tmp_path, monkeypatch)
    daemon.containers.append(container("stack-app-2", "app", working_dir=compose, config_files="x"))  # app=2
    monkeypatch.setattr(procs, "stream", REAL_STREAM)  # the real one, with a harmless real child
    children = []

    def popen(args, *a, **kw):
        if list(args)[:2] != ["docker", "compose"]:
            return REAL_POPEN(args, *a, **kw)
        proc = REAL_POPEN(["sh", "-c", "exec sleep 30"], *a, **kw)
        children.append(proc)
        return proc

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    release = threading.Event()
    stalled = []

    def log(line):  # a job log that stalls (a full pipe, a stuck disk) after the command's line
        if not line.startswith("$ cd "):
            stalled.append(line)
            release.wait(30)

    cancel = procs.CancelToken(grace=1)
    d.verify_target(["app"])
    out = {}

    def run():
        try:
            out["code"] = d.up_build(["app"], log, cancel=cancel)
        except BaseException as exc:  # noqa: BLE001 (reported below)
            out["exc"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while not d.command_started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert d.command_started and len(children) == 1
        cancel.cancel()
        worker.join(8)
        # The cancel reached compose while nothing was released: no log
        # write sits between the start and cancel.attach.
        assert not worker.is_alive(), f"the cancel was held off by the log write {stalled}"
        assert isinstance(out.get("exc"), procs.Cancelled), out
        assert children[0].poll() is not None and stalled == []
        assert d.last_scales == {"app": 2}
    finally:
        release.set()
        worker.join(30)
        cancel.wait_stopped(time.monotonic() + 5)


def test_the_scale_values_are_logged_after_a_failed_up_too(settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1", "stack-app-2"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)
    seen = []

    def failing(cmd, log, cwd=None, cancel=None, env=None, on_start=None):
        daemon.calls.append(("stream", list(cmd), cwd, env))
        on_start()
        seen.append(len(lines))  # nothing about the values logged while it runs
        return 1

    monkeypatch.setattr(dockerctl.procs, "stream", failing)
    ops, lines = _ops(settings, docker)
    with contextlib.suppress(ActionError):
        assert ops.build(ops.find("checkout"), ["app"]) is not True
    (argv,) = _streams(daemon)
    assert "app=2" in argv and "db=1" in argv
    (cmd,) = [i for i, line in enumerate(lines) if line.startswith("$ cd ") and " up " in line]
    assert dockerctl.SCALE_PLACEHOLDER in lines[cmd] and seen == [cmd + 1]
    assert lines[cmd + 1] == "Kept the replicas: app 2, db 1 (passed as --scale)", lines


# 2. the last check repeats the guard's target check (project, working
#    dir, config files, labels) from its own two reads.

def test_a_project_name_changed_after_the_guard_refuses_with_nothing_started(tmp_path, monkeypatch):
    d, daemon, _compose = _late_docker(tmp_path, monkeypatch)
    _after_the_guard(d, lambda: setattr(daemon, "project", "other"))  # a top-level `name:` edit, no -p
    d.verify_target(["app"])
    lines = []
    with pytest.raises(TargetRefused) as exc:
        d.up_build(["app"], lines.append)
    msg = str(exc.value)
    assert msg.startswith("the Compose selection doesn't match the running stack: container stack-app-1 (service "
                          "app) belongs to Compose project 'stack'") and "resolves to project 'other'" in msg, msg
    assert _streams(daemon) == [] and d.command_started is False and d.last_scales is None
    assert len(lines) == 1 and lines[0].startswith("$ cd ")
    with pytest.raises(TargetRefused, match="were not checked against the Compose selection first"):
        d.up_build(["app"], lines.append)  # nothing left verified


@pytest.mark.parametrize("label", ["working_dir", "config_files"])
def test_a_label_mismatch_appearing_after_the_guard_refuses_with_nothing_started(label, tmp_path, monkeypatch):
    if label == "working_dir":
        d, daemon, _compose = _late_docker(tmp_path, monkeypatch)
        # Another client starts a replica from another directory.
        _after_the_guard(d, lambda: daemon.containers.append(
            container("stack-app-2", "app", working_dir=tmp_path / "elsewhere", config_files="x")))
        expected = "carry different com.docker.compose.project.working_dir labels"
    else:
        compose = tmp_path / "docker"
        compose.mkdir()
        files = (str(tmp_path / "stack" / "docker-compose.yml"), str(tmp_path / "stack" / "extra.yml"))
        d = Docker(compose, ComposeTarget("isolated", (), "proj", files))
        daemon = GitDaemon(project="proj", containers=[container(
            "proj-app-1", "app", project="proj", working_dir=tmp_path / "stack", config_files=",".join(files))],
            services={"app": {"image": "x/app:1"}}).install(monkeypatch)
        # Recreated meanwhile from the first file only.
        _after_the_guard(d, lambda: daemon.containers[0]["Config"]["Labels"].update(
            {"com.docker.compose.project.config_files": files[0]}))
        expected = f"label com.docker.compose.project.config_files is {files[0]}, expected"
    d.verify_target(["app"])
    with pytest.raises(TargetRefused) as exc:
        d.up_build(["app"], lambda _l: None)
    assert str(exc.value).startswith("the Compose selection doesn't match the running stack: ") and \
        expected in str(exc.value), str(exc.value)
    assert _streams(daemon) == [] and d.command_started is False and d.last_scales is None


def test_through_ops_a_project_name_changed_after_the_label_guard_refuses_with_the_markers_put_back(
        settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    docker, daemon = _live(settings, checkout, monkeypatch, running)
    _after_the_guard(docker.real, lambda: setattr(daemon, "project", "other"))
    ops, _lines = _ops(settings, docker)
    before = _built(settings)
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert "the Compose selection doesn't match the running stack" in msg and "project 'other'" in msg
    assert "then put them back (`docker compose up` never started)" in msg
    assert _streams(daemon) == [] and docker.command_started is False
    assert (_built(settings) or {}) == (before or {})


# 3. and 4. a ref is current only when what it resolves to existed when the
#    joiner took the join; joins are followed through containers in any
#    state.

def _t(seconds):
    return f"2026-01-01T00:00:{seconds:02d}.123456789Z"


_DEFAULT = object()


def _item(name, service="", status="running", host=None, created=_DEFAULT, started=_DEFAULT, oneoff="False"):
    labels = {"com.docker.compose.project": "stack", "com.docker.compose.service": service,
              "com.docker.compose.config-hash": "x", "com.docker.compose.oneoff": oneoff} if service else {}
    return {"Id": (name.encode().hex() + "0" * 64)[:64], "Name": f"/{name}",
            "Created": _t(0) if created is _DEFAULT else created,
            "State": {"Status": status, "StartedAt": _t(1) if started is _DEFAULT else started},
            "HostConfig": host or {}, "Config": {"Labels": labels}}


def _check(*items, acted=("app",)):
    return dockerctl.recreation_check([_item("stack-app-1", "app"), *items], "stack", list(acted), {})


def test_a_ref_to_a_container_created_after_the_joiner_took_it_is_stale():
    vpn = _item("vpn", created=_t(5), started=_t(5))  # took the name of the container the sidecar joined
    for ref in ("vpn", "/vpn", vpn["Id"], vpn["Id"][:12]):
        for key in ("NetworkMode", "IpcMode", "PidMode"):
            with pytest.raises(TargetRefused) as exc:
                _check(vpn, _item("sidecar", host={key: f"container:{ref}"}, started=_t(3)))
            msg = str(exc.value)
            assert msg.startswith(dockerctl._JOINS_UNVERIFIED + ": sidecar (no Compose project) joins the "), msg
            assert f'of "{ref}", but vpn, the container with that name or ID now, was created after sidecar ' \
                   "started: the container it named was replaced or renamed since, so it may be joined to a " \
                   "container `docker compose up` may recreate" in msg, msg
            # Started after the current vpn was created: current, and vpn isn't a target.
            assert _check(vpn, _item("sidecar", host={key: f"container:{ref}"}, started=_t(6))) == {"app": 1}
            # Stopped: doesn't count; nothing `up` acts on has a container: nothing to refuse.
            assert _check(vpn, _item("sidecar", "", "exited", {key: f"container:{ref}"}, started=_t(3))) == {"app": 1}
            assert _check(vpn, _item("sidecar", host={key: f"container:{ref}"}, started=_t(3)), acted=("db",)) == {}
        # Volumes are copied when the joiner is created: its Created counts, not its start.
        with pytest.raises(TargetRefused, match=f'of "{ref}", but vpn, .* was created after sidecar was created'):
            _check(vpn, _item("sidecar", host={"VolumesFrom": [f"{ref}:ro"]}, created=_t(3), started=_t(7)))
        assert _check(vpn, _item("sidecar", host={"VolumesFrom": [f"{ref}:ro"]}, created=_t(6), started=_t(7))) == {
            "app": 1}
    # A stale ref to a target refuses as can't verify too (the joiner isn't on it).
    with pytest.raises(TargetRefused, match=r'"stack-app-1", but stack-app-1, .* replaced or renamed since'):
        dockerctl.recreation_check([_item("stack-app-1", "app", created=_t(5)),
                                    _item("sidecar", host={"NetworkMode": "container:stack-app-1"}, started=_t(3))],
                                   "stack", ["app"], {})


def test_a_name_swapped_to_an_older_container_is_not_detected_the_documented_limit():
    """Review round 4 of 3d pins a KNOWN LIMIT, documented in
    docs/how-it-works.md ("A known limit: a swapped name") and the
    recreation_check docstring: Docker keeps no rename history, so this
    snapshot is ACCEPTED. Sidecar C joined `container:vpn` when that was A
    (a replica of the service `up` acts on); A was renamed, and an older
    container B renamed to `vpn`. C's ref resolves to B, created before C
    started: current by the staleness rule, and B isn't a target. Making
    this refuse (or changing the docs) is a deliberate change: update both
    the docs and this test together."""
    # A: the container C really joined, renamed since (now stack-app-1).
    a = _item("stack-app-1", "app", created=_t(2), started=_t(2))
    b = _item("vpn", created=_t(0), started=_t(0))  # older than C, renamed to "vpn" after C joined A
    for ref in ("vpn", "/vpn"):
        for key in ("NetworkMode", "IpcMode", "PidMode"):
            c = _item("sidecar", host={key: f"container:{ref}"}, created=_t(3), started=_t(3))
            assert dockerctl.recreation_check([a, b, c], "stack", ["app"], {}) == {"app": 1}
        c = _item("sidecar", host={"VolumesFrom": [f"{ref}:ro"]}, created=_t(3), started=_t(3))
        assert dockerctl.recreation_check([a, b, c], "stack", ["app"], {}) == {"app": 1}
    # An ID-prefix ref is swapped the same way: B renamed to the prefix C
    # used for A (a current name wins over an ID prefix).
    prefix = a["Id"][:12]
    b_prefix = _item(prefix, created=_t(0), started=_t(0))
    c = _item("sidecar", host={"NetworkMode": f"container:{prefix}"}, created=_t(3), started=_t(3))
    assert dockerctl.recreation_check([a, b_prefix, c], "stack", ["app"], {}) == {"app": 1}
    # A full-ID ref can't be swapped: it is looked up before any name, and
    # still finds A (a target): refused.
    c = _item("sidecar", host={"NetworkMode": f"container:{a['Id']}"}, created=_t(3), started=_t(3))
    b_full = _item(a["Id"], created=_t(0), started=_t(0))  # even with a container named as A's full ID
    b_full["Id"] = "b" * 64
    with pytest.raises(TargetRefused, match=r"sidecar \(no Compose project\) joins the network namespace of "
                                            r"stack-app-1 \(service app\)"):
        dockerctl.recreation_check([a, b_full, c], "stack", ["app"], {})
    # (Without the swap, B younger than C: the staleness rule refuses as before.)
    young = _item("vpn", created=_t(5), started=_t(5))
    with pytest.raises(TargetRefused, match="was created after sidecar started"):
        dockerctl.recreation_check([a, young, _item("sidecar", host={"NetworkMode": "container:vpn"},
                                                    created=_t(3), started=_t(3))], "stack", ["app"], {})


@pytest.mark.parametrize("bad", ["", "yesterday", "0001-01-01T00:00:00Z", None, 17])
def test_unreadable_times_refuse_only_when_the_ref_would_resolve_to_a_non_target(bad):
    vpn = _item("vpn", created=bad)
    with pytest.raises(TargetRefused) as exc:
        _check(vpn, _item("sidecar", host={"NetworkMode": "container:vpn"}))
    assert str(exc.value).startswith(dockerctl._JOINS_UNVERIFIED + ": sidecar (no Compose project) joins the "
                                     'network namespace of "vpn" (vpn), whose Created time, or the StartedAt time '
                                     "of sidecar, can't be read"), str(exc.value)
    with pytest.raises(TargetRefused, match=r"the StartedAt time of sidecar, can't be read"):
        _check(_item("vpn"), _item("sidecar", host={"NetworkMode": "container:vpn"}, started=bad))
    with pytest.raises(TargetRefused, match=r"the Created time of sidecar, can't be read"):
        _check(_item("vpn"), _item("sidecar", host={"VolumesFrom": ["vpn"]}, created=bad))
    # To a target: refused as a joiner, as before (not "can't verify").
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([_item("stack-app-1", "app", created=bad),
                                    _item("sidecar", host={"NetworkMode": "container:stack-app-1"}, started=bad)],
                                   "stack", ["app"], {})
    assert str(exc.value).startswith("sidecar (no Compose project) joins the network namespace of stack-app-1 "
                                     "(service app). "), str(exc.value)
    # Nothing `up` acts on has a container: nothing to refuse.
    assert _check(vpn, _item("sidecar", host={"NetworkMode": "container:vpn"}), acted=("db",)) == {}


@pytest.mark.parametrize("key,what", [("NetworkMode", "the network namespace"), ("IpcMode", "the IPC namespace"),
                                      ("PidMode", "the PID namespace"), ("VolumesFrom", "the volumes")])
def test_a_join_through_an_exited_container_reaches_the_target(key, what):
    def joins(ref):
        return {key: [ref]} if key == "VolumesFrom" else {key: f"container:{ref}"}

    mid = _item("mid", status="exited", host=joins("stack-app-1"))
    with pytest.raises(TargetRefused) as exc:
        _check(mid, _item("sidecar", host=joins("mid")))
    msg = str(exc.value)
    assert msg.startswith(f"sidecar (no Compose project) joins {what} of stack-app-1 (service app) through "
                          "sidecar -> mid -> stack-app-1. `docker compose up` may recreate service app"), msg
    assert "Update them together by hand" in msg
    # Three hops; a one-off joiner too.
    far = _item("far", status="exited", host=joins("mid"))
    with pytest.raises(TargetRefused, match="through sidecar -> far -> mid -> stack-app-1"):
        _check(mid, far, _item("sidecar", host=joins("far")))
    with pytest.raises(TargetRefused, match=r"stack-app-run-1 \(a `docker compose run` container of project stack\) "
                                            "joins .* through stack-app-run-1 -> mid -> stack-app-1"):
        _check(mid, _item("stack-app-run-1", "app", host=joins("mid"), oneoff="True"))
    # Ends at a container outside the update: passes; so does a stopped
    # joiner.
    assert _check(_item("vpn"), _item("mid", status="exited", host=joins("vpn")),
                  _item("sidecar", host=joins("mid"))) == {"app": 1}
    assert _check(mid, _item("sidecar", status="exited", host=joins("mid"))) == {"app": 1}
    # Review round 5 of 3d: a replica of a service acted is no longer
    # exempt as a whole (this used to pass). Compose re-resolves only its
    # `service:` entries; this join through mid (a fixed container: ref, no
    # compose-file entry explains it) is followed like any other, and
    # reaches app: recreating app leaves stack-app-2 on the old one's.
    with pytest.raises(TargetRefused, match=r"stack-app-2 \(project stack, service app\) joins .* through "
                                            r"stack-app-2 -> mid -> stack-app-1"):
        _check(mid, _item("stack-app-2", "app", host=joins("mid")))
    # Another kind of join on the way: the joiner's own isn't the target's.
    other = "IpcMode" if key != "IpcMode" else "PidMode"
    assert _check(_item("mid", status="exited", host={other: "container:stack-app-1"}),
                  _item("sidecar", host=joins("mid"))) == {"app": 1}


def test_a_volumes_from_chain_follows_every_entry():
    mid = _item("mid", status="exited", host={"VolumesFrom": ["vpn:ro", "stack-app-1"]})
    with pytest.raises(TargetRefused, match=r"backup \(no Compose project\) joins the volumes of stack-app-1 "
                                            r"\(service app\) through backup -> mid -> stack-app-1"):
        _check(_item("vpn"), mid, _item("backup", host={"VolumesFrom": ["mid"]}))


def test_a_chain_with_a_ref_it_cant_verify_refuses_as_cant_verify():
    def refused(*items):
        with pytest.raises(TargetRefused) as exc:
            _check(*items)
        assert str(exc.value).startswith(dockerctl._JOINS_UNVERIFIED + ": sidecar (no Compose project) joins the "
                                         "network namespace through sidecar -> mid"), str(exc.value)
        return str(exc.value)

    side = _item("sidecar", host={"NetworkMode": "container:mid"}, started=_t(3))
    # Unresolved further on.
    msg = refused(_item("mid", status="exited", host={"NetworkMode": "container:gone"}), side)
    assert 'and mid joins that of "gone", which no container on the daemon has' in msg
    # Stale further on: vpn was created after mid started.
    msg = refused(_item("vpn", created=_t(2)),
                  _item("mid", status="exited", host={"NetworkMode": "container:vpn"}, started=_t(1)), side)
    assert 'and mid joins that of "vpn", but vpn, the container with that name or ID now, was created after mid ' \
           "started" in msg
    # mid started again after the sidecar joined it: which namespace mid
    # had then can't be told.
    msg = refused(_item("vpn"), _item("mid", host={"NetworkMode": "container:vpn"}, started=_t(5)), side)
    assert "through sidecar -> mid, but mid started again after sidecar started, and what it was joined to then " \
           "can't be told" in msg
    # More hops than it follows.
    n = dockerctl.MAX_JOIN_HOPS + 2
    hops = [_item(f"mid{i}" if i else "mid", status="exited", host={"NetworkMode": f"container:mid{i + 1}"})
            for i in range(n)]
    msg = refused(*hops, _item(f"mid{n}"), side)
    assert f"more containers joined in turn than controllerd follows ({dockerctl.MAX_JOIN_HOPS})" in msg
    # Nothing `up` acts on has a container: nothing to refuse.
    assert _check(_item("mid", status="exited", host={"NetworkMode": "container:gone"}), side, acted=("db",)) == {}


def test_a_join_cycle_ends():
    side = _item("sidecar", host={"NetworkMode": "container:mid"})
    started = time.monotonic()
    assert _check(_item("mid", status="exited", host={"NetworkMode": "container:sidecar"}), side) == {"app": 1}
    assert _check(_item("mid", status="exited", host={"NetworkMode": "container:loop"}),
                  _item("loop", status="exited", host={"NetworkMode": "container:mid"}), side) == {"app": 1}
    assert _check(_item("mid", status="exited", host={"VolumesFrom": ["loop", "sidecar"]}),
                  _item("loop", status="exited", host={"VolumesFrom": ["mid", "loop"]}),
                  _item("sidecar", host={"VolumesFrom": ["mid"]})) == {"app": 1}
    assert time.monotonic() - started < 5


def test_build_refuses_a_joiner_through_an_exited_container(settings, checkout, docker_for):
    docker = docker_for()
    docker.foreign = [_foreign("mid", {"NetworkMode": f"container:{_app_id(docker)}"}, status="exited"),
                      _foreign("sidecar", {"NetworkMode": "container:mid"})]
    ops, _lines = _ops(settings, docker)
    with pytest.raises(TargetRefusal, match=r"sidecar \(no Compose project\) joins the network namespace of app_c "
                                            r"\(service app\) through sidecar -> mid -> app_c"):
        ops.build(ops.find("checkout"), ["app"])
    assert docker.builds == [] and _built(settings) is None


# -- review round 5 -----------------------------------------------------------------------------------------
# One resolver: every join of an active container goes through follow()
# (Docker's lookup order, chains, staleness), a replica of a service acted
# included. Exempt was only what Compose re-resolves: that replica's join
# whose compose-file entry for the key is `service:x` (network_mode, ipc,
# pid; volumes_from naming x), x acted, and whose live ref is the full ID
# of a container of x (what Compose writes for it). Since round 8 (owner
# decision) only the volumes_from half of that is left. No config-side
# matching of `container:<ref>` any more.

_CFG_KEY = {"NetworkMode": "network_mode", "IpcMode": "ipc", "PidMode": "pid"}
_WHAT = {"NetworkMode": "the network namespace", "IpcMode": "the IPC namespace", "PidMode": "the PID namespace",
         "VolumesFrom": "the volumes"}


def _join(key, ref):
    """(the live HostConfig, the raw compose-file entry) of a join of ref."""
    if key == "VolumesFrom":
        return {"VolumesFrom": [ref]}, {"volumes_from": [ref]}
    return {key: f"container:{ref}"}, {_CFG_KEY[key]: f"container:{ref}"}


def _worker(host, started=_t(3), **kw):
    return _item("stack-worker-1", "worker", host=host, created=_t(2), started=started, **kw)


@pytest.mark.parametrize("key", ["NetworkMode", "IpcMode", "PidMode", "VolumesFrom"])
def test_round5_a_fixed_container_ref_of_a_replica_acted_is_resolved_live(key):
    """Finding 1: `container:/stack-app-1` (leading slash) in the compose
    file of worker, acted with app: the old config-side path didn't match
    it, and worker was exempt live; Compose doesn't re-resolve a fixed
    container: ref, so worker stays on app's old container."""
    app = _item("stack-app-1", "app")
    for ref in ("/stack-app-1", "stack-app-1", app["Id"], app["Id"][:20]):  # (_item's IDs: "stack-" shared)
        host, entry = _join(key, ref)
        with pytest.raises(TargetRefused) as exc:
            dockerctl.recreation_check([app, _worker(host)], "stack", ["app", "worker"], {"worker": entry})
        assert str(exc.value).startswith(f"stack-worker-1 (project stack, service worker) joins {_WHAT[key]} of "
                                         "stack-app-1 (service app). `docker compose up` may recreate services "
                                         "app, worker"), str(exc.value)
        # app not acted (`up --no-deps worker`): nothing it joined is recreated.
        assert dockerctl.recreation_check([app, _worker(host)], "stack", ["worker"], {"worker": entry}) == {
            "worker": 1}


@pytest.mark.parametrize("key", ["NetworkMode", "IpcMode", "PidMode", "VolumesFrom"])
def test_round5_a_replica_acted_is_followed_through_a_stopped_container(key):
    """Finding 2: worker (acted) joined `container:mid`, mid joined app and
    has stopped since: the old exemption skipped worker's live chain."""
    mid_host, _entry = _join(key, "stack-app-1")
    mid = _item("mid", status="exited", host=mid_host)
    host, entry = _join(key, "mid")
    with pytest.raises(TargetRefused, match=rf"stack-worker-1 \(project stack, service worker\) joins {_WHAT[key]} of "
                                            r"stack-app-1 \(service app\) through stack-worker-1 -> mid -> stack-app-1"):
        _check(mid, _worker(host), acted=("app", "worker"))
    # A `service:app` entry doesn't explain a live ref to mid either.
    service_entry = {"volumes_from": ["app"]} if key == "VolumesFrom" else {_CFG_KEY[key]: "service:app"}
    with pytest.raises(TargetRefused, match=r"through stack-worker-1 -> mid -> stack-app-1"):
        dockerctl.recreation_check([_item("stack-app-1", "app"), mid, _worker(host)], "stack", ["app", "worker"],
                                   {"worker": service_entry})


def test_round5_a_name_is_looked_up_before_an_id_prefix_for_a_replica_acted():
    """Finding 3: `container:db` while app's ID starts with "db" and a
    container named db exists: Docker resolves the name first (moby
    GetContainer), so worker joined db, not app; the old config-side path
    matched app's ID prefix and refused."""
    app = _item("stack-app-1", "app")
    app["Id"] = "db" + "1" * 62
    host, entry = _join("NetworkMode", "db")
    acted = ["app", "worker"]
    assert dockerctl.recreation_check([app, _item("db"), _worker(host)], "stack", acted, {"worker": entry}) == {
        "app": 1, "worker": 1}
    # It is db that is followed: a db joined to app in turn refuses, through db.
    db_joined = _item("db", status="exited", host={"NetworkMode": "container:stack-app-1"})
    with pytest.raises(TargetRefused, match=r"stack-worker-1 \(project stack, service worker\) joins the network "
                                            r"namespace of stack-app-1 \(service app\) through stack-worker-1 -> db "
                                            r"-> stack-app-1"):
        dockerctl.recreation_check([app, db_joined, _worker(host)], "stack", acted, {"worker": entry})
    # With no container named db, "db" is app's ID prefix: worker joins app.
    with pytest.raises(TargetRefused, match=r"stack-worker-1 .* joins the network namespace of stack-app-1 "
                                            r"\(service app\)\."):
        dockerctl.recreation_check([app, _worker(host)], "stack", acted, {"worker": entry})
    # A container outside the project resolves the same way (unchanged).
    side = _item("sidecar", host=host, started=_t(3))
    assert dockerctl.recreation_check([app, _item("db"), side], "stack", ["app"], {}) == {"app": 1}


@pytest.mark.parametrize("key", ["NetworkMode", "IpcMode", "PidMode", "VolumesFrom"])
def test_round5_only_a_volumes_from_entry_with_the_id_compose_writes_is_exempt(key):
    app = _item("stack-app-1", "app")
    db = _item("stack-db-1", "db")
    entry = {"volumes_from": ["app:ro"]} if key == "VolumesFrom" else {_CFG_KEY[key]: "service:app"}

    def check(ref, acted=("app", "worker"), config=None, **kw):
        host, _e = _join(key, ref)
        return dockerctl.recreation_check([app, db, _worker(host, **kw)], "stack", list(acted),
                                          {"worker": entry} if config is None else config)

    if key == "VolumesFrom":
        # volumes_from naming app, app acted, the live ref app's full ID:
        # exempt (unchanged by round 8: a restart keeps the mounts).
        assert check(app["Id"]) == {"app": 1, "worker": 1}
    else:
        # Round 8, owner decision: service:app with the ID Compose writes
        # refuses (Compose may restart app under that ID and leave worker
        # in the old namespace), naming both and the remedy.
        with pytest.raises(TargetRefused) as exc:
            check(app["Id"])
        assert str(exc.value) == (
            f"stack-worker-1 (project stack, service worker) joins {_WHAT[key]} of stack-app-1 (service app). "
            "controllerd doesn't update a container that shares another container's network, IPC or PID namespace "
            "(`network_mode: service:...`, likewise `ipc` and `pid`) together with that container: `docker compose "
            "up` may replace or restart the other one, which gets a new namespace, and leave the one sharing it in "
            "the old one, cut off. Update them together by hand, in the compose directory: `docker compose up -d "
            "--force-recreate app worker`")
    # The same live ref without a service: entry explaining it (none; a
    # fixed container:<ID>; service:db): followed, refused.
    for config in ({}, {"worker": _join(key, app["Id"])[1]},
                   {"worker": {"volumes_from": ["db"]} if key == "VolumesFrom" else {_CFG_KEY[key]: "service:db"}}):
        with pytest.raises(TargetRefused, match=rf"stack-worker-1 .* joins {_WHAT[key]} of stack-app-1"):
            check(app["Id"], acted=("app", "db", "worker"), config=config)
    # service:app, but the live ref isn't what Compose writes for it (a
    # name, an ID prefix, another acted service's container): refused.
    for ref, target in (("stack-app-1", "stack-app-1"), (app["Id"][:20], "stack-app-1"), (db["Id"], "stack-db-1")):
        with pytest.raises(TargetRefused, match=rf"stack-worker-1 .* joins {_WHAT[key]} of {target}"):
            check(ref, acted=("app", "db", "worker"))
    # service:app with app not acted (`up --no-deps worker`): followed; app
    # isn't recreated, so it passes.
    assert check(app["Id"], acted=("worker",)) == {"worker": 1}
    # A one-off of worker is never exempt, nor given the `service:` remedy.
    host, _e = _join(key, app["Id"])
    run = _item("stack-worker-run-1", "worker", host=host, started=_t(3), oneoff="True")
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, run], "stack", ["app", "worker"], {"worker": entry})
    msg = str(exc.value)
    assert msg.startswith(f"stack-worker-run-1 (a `docker compose run` container of project stack) joins {_WHAT[key]} "
                          "of stack-app-1 (service app). `docker compose up` may recreate services app, worker"), msg
    assert "--force-recreate" not in msg, msg


def test_round5_the_volumes_from_exemption_is_per_join():
    app = _item("stack-app-1", "app")
    host = {"VolumesFrom": [app["Id"]], "IpcMode": "container:stack-app-1"}
    config = {"worker": {"volumes_from": ["app"], "ipc": "container:stack-app-1"}}
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, _worker(host)], "stack", ["app", "worker"], config)
    msg = str(exc.value)
    assert "joins the IPC namespace of stack-app-1" in msg and "volumes" not in msg, msg
    assert "--force-recreate" not in msg, msg  # a fixed container: entry, not a `service:` one


def test_round5_the_compose_file_rule_reads_volumes_from_service_entries_only():
    """Outside acted, the compose file's volumes_from naming an acted
    service still refuses (a running web created before its compose file
    said so; unchanged). Its `service:` namespace entries no longer do
    (round 8: web's container isn't in a namespace `up` replaces, and `up`
    leaves web alone), and its `container:<ref>` entries never did: a
    container ref is resolved live only (here web has none)."""
    app = _item("stack-app-1", "app")
    web = _item("stack-web-1", "web", started=_t(3))
    with pytest.raises(TargetRefused, match=r"^service web of project stack \(its compose volumes_from names one of "
                                            r"them\)\. `docker compose up` may recreate service app"):
        dockerctl.recreation_check([app, web], "stack", ["app"], {"web": {"volumes_from": ["app:ro"]}})
    for entry in ({"network_mode": "service:app"}, {"ipc": "service:app"}, {"pid": "service:app"},
                  {"network_mode": "container:stack-app-1"}, {"volumes_from": ["container:stack-app-1:ro"]},
                  {"network_mode": "service:db"}):
        assert dockerctl.recreation_check([app, web], "stack", ["app"], {"web": entry}) == {"app": 1}


class _Joining(FakeDocker):
    """FakeDocker whose compose file gives web the raw joins web_joins."""

    web_joins: dict = {}

    def compose_services(self):
        out = super().compose_services()
        out["web"].update(self.web_joins)
        return out


@pytest.mark.parametrize("case", ["slash-name", "through-stopped", "name-before-prefix", "service"])
def test_round5_build_of_app_and_web_resolves_web_s_joins_live(case, settings, checkout):
    docker = _Joining(services_of(checkout))
    app = _app_id(docker)
    if case == "slash-name":  # finding 1
        docker.web_joins = {"network_mode": "container:/app_c"}
        docker.host_config = {"web_c": {"NetworkMode": "container:/app_c"}}
        refused = r"web_c \(project stack, service web\) joins the network namespace of app_c \(service app\)"
    elif case == "through-stopped":  # finding 2
        docker.web_joins = {"network_mode": "container:mid"}
        docker.host_config = {"web_c": {"NetworkMode": "container:mid"}}
        docker.foreign = [_foreign("mid", {"NetworkMode": f"container:{app}"}, status="exited")]
        refused = r"web_c \(project stack, service web\) joins the network namespace of app_c \(service app\) " \
                  r"through web_c -> mid -> app_c"
    elif case == "name-before-prefix":  # finding 3
        docker.web_joins = {"network_mode": f"container:{app[:12]}"}
        docker.host_config = {"web_c": {"NetworkMode": f"container:{app[:12]}"}}
        docker.foreign = [_foreign(app[:12], {})]  # a container named as app's ID prefix
        refused = None
    else:  # service:app, as Compose writes it: refused since round 8 (owner decision)
        docker.web_joins = {"network_mode": "service:app"}
        docker.host_config = {"web_c": {"NetworkMode": f"container:{app}"}}
        refused = r"web_c \(project stack, service web\) joins the network namespace of app_c \(service app\)\. " \
                  r"controllerd doesn't update .* `docker compose up -d --force-recreate app web`"
    ops, lines = _ops(settings, docker)
    if refused is None:
        assert ops.build(ops.find("checkout"), ["app", "web"]) is True, lines
        return
    with pytest.raises(TargetRefusal, match=refused):
        ops.build(ops.find("checkout"), ["app", "web"])
    assert docker.builds == [] and _built(settings) is None


# -- review round 6 -----------------------------------------------------------------------------------------
# The binding's re-check (before_start: the include/env-file closure, the
# file selection, the project; stage 3c) is again the very last step before
# the compose process starts, after the late read of the replicas and the
# joiners (round 1 had moved that read after it, so an include or env file
# changed during the slow daemon-wide read went unseen and Compose ran a
# selection nobody adopted). All through the real _guard and its late read.

class _Hooked(Live):
    """Live whose real Docker gets Ops' last re-check as before_start, as
    production's Docker does (CALLS_BEFORE_START)."""

    CALLS_BEFORE_START = True

    def up_build(self, services, log, cancel=None):
        self.real.before_start = self.__dict__.get("before_start")
        try:
            return super().up_build(services, log, cancel)
        finally:
            self.real.before_start = None


def _during_the_late_read(d, daemon, monkeypatch, first, change):
    """change() when the late read runs its first command starting with
    first (armed only once d's real guard passed: the early check reads
    every container too). Returns the list that records it ran."""
    armed, done = [], []
    _after_the_guard(d, lambda: armed.append(1))
    real_run = daemon.run

    def run(cmd, *a, **k):
        if armed and not done and list(cmd)[:len(first)] == first:
            done.append(1)
            change()
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(dockerctl.procs, "run", run)
    return done


@pytest.mark.parametrize("what", ["include", "env-file"])
def test_round6_a_selection_changed_during_the_late_read_is_refused_by_the_binding_with_nothing_started(
        what, settings, checkout, monkeypatch):
    running = {"app": ["stack-app-1"], "web": ["stack-web-1"], "db": ["stack-db-1"]}
    compose = settings.compose_dir
    live, daemon = _live(settings, checkout, monkeypatch, running)
    docker = _Hooked(services_of(checkout), live.real, daemon, running=running, deps={"app": ["db"]},
                     image_only=["db"])
    evaluated = []
    real_eval = binding.evaluate

    def evaluate(*a, **k):
        evaluated.append(len(daemon.calls))
        return real_eval(*a, **k)

    monkeypatch.setattr(binding, "evaluate", evaluate)

    def change():
        if what == "include":
            (compose / "extra.yml").write_text("services: {}\n")
            (compose / "docker-compose.yml").write_text("include:\n  - extra.yml\nservices: {}\n")
        else:
            (compose / ".env").write_text("X=1\n")

    # During the late read's `docker inspect` of every container.
    done = _during_the_late_read(docker.real, daemon, monkeypatch, ["docker", "inspect", "--type", "container"],
                                 change)
    ops, _lines = _ops(settings, docker)
    before = _built(settings)
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert done == [1], msg  # the late read ran, and the change came during it
    assert "doesn't match its binding" in msg, msg
    assert (str(compose / "extra.yml") if what == "include" else str(compose / ".env")) in msg, msg
    assert "then put them back (`docker compose up` never started)" in msg, msg
    assert _streams(daemon) == [] and docker.command_started is False
    assert (_built(settings) or {}) == (before or {})  # the incomplete markers put back
    # The binding's last evaluation came after the late read's inspect.
    inspects = [i for i, (_k, a, _c, _e) in enumerate(daemon.calls) if a[:4] == ["docker", "inspect", "--type",
                                                                               "container"]]
    assert evaluated and evaluated[-1] > inspects[-1]
    assert docker.real.last_scales is None and docker.real.last_one_shot_times is None


def test_round6_a_replica_added_during_the_late_read_is_counted_one_added_during_the_recheck_isnt(
        tmp_path, monkeypatch):
    d, daemon, compose = _late_docker(tmp_path, monkeypatch)
    # During the late read's config read, before its `docker ps -a`: counted, as before.
    done = _during_the_late_read(d, daemon, monkeypatch, ["docker", "compose"], lambda: daemon.containers.append(
        container("stack-app-2", "app", working_dir=compose, config_files="x")))
    # While the binding's re-check reads (after the late read): not counted,
    # the documented window (docs/how-it-works.md).
    d.before_start = lambda: daemon.containers.append(
        container("stack-app-3", "app", working_dir=compose, config_files="x"))
    d.verify_target(["app"])
    assert d.up_build(["app"], lambda _l: None) == 0
    (argv,) = _streams(daemon)
    assert done == [1] and "app=2" in argv and d.last_scales == {"app": 2}


def test_round6_the_docs_name_the_window_after_the_late_read():
    text = (Path(__file__).resolve().parents[1] / "docs" / "how-it-works.md").read_text()
    flat = " ".join(text.split())
    assert "The binding's check reads the compose files once more after that count" in flat
    assert ("A container added or one that joins another while the binding's check runs, or in that moment "
            "after, isn't caught") in flat


# -- review round 7 -----------------------------------------------------------------------------------------
# 1. One read of what runs after the `up` (Ops.after_up): a pull's image
#    check and restart detection, and a build's records, look at exactly
#    the containers the replica check counted; never at a second read in
#    which one may have exited meanwhile.
# 2. A one-shot counted because it exited 0 during the `up` has its image
#    checked too, and is reported as having run to completion, never as
#    "left running".
# 3. A `service:` namespace join is exempt only while its donor runs; a
#    changed network of the donor is Compose's own documented limit.
#    (Superseded by round 8: no namespace join is exempt; see below.)

NEW7 = "sha256:" + "b" * 64


class _ReadsAfterUp(ImageDocker):
    """ImageDocker whose running() reads after the `up` give, in turn,
    what `up` left and then nothing (the container exited in between):
    reads_after_up counts them."""

    def up_no_deps(self, services, log, cancel=None, scales=None):
        code = super().up_no_deps(services, log, cancel, scales)
        self.reads_after_up = 0
        return code

    def running(self):
        out = super().running()
        if getattr(self, "reads_after_up", None) is None:
            return out
        self.reads_after_up += 1
        return out if self.reads_after_up == 1 else {}


def test_round7_a_pull_checks_the_image_of_what_its_one_read_counted(settings):
    """Finding 1: the old path read running() twice; the second read found
    db gone, so the image check iterated over nothing and the pull passed
    as "nothing to restart" although db's container ran the old image."""
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = _ReadsAfterUp({"db": "mariadb:10.11"}, run)
    docker.pulled = details("sha256:n", "mariadb", NEW7)
    docker.stuck = True  # up leaves db on the old image
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("mariadb:10.11") is False
    assert docker.reads_after_up == 1, lines
    assert any("After the restart, db run(s) another image than the one pulled" in line for line in lines), lines
    assert not any("nothing to restart" in line for line in lines), lines
    # On the pulled image: passes, from the same one read.
    docker = _ReadsAfterUp({"db": "mariadb:10.11"}, {"db_c": details("sha256:m", "mariadb", OLD)})
    docker.pulled = details("sha256:n", "mariadb", NEW7)
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("mariadb:10.11") is True, lines
    assert docker.reads_after_up == 1 and any(line == "Pulled and restarted: db" for line in lines), lines


def test_round7_a_service_the_read_found_no_container_of_never_passes(settings, monkeypatch):
    """However the replica check is bypassed, a pulled service with no
    container in the one read fails the pull (nothing after it turns that
    into success)."""
    from controllerd.ops import AfterUp

    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": "mariadb:10.11"}, run, local={"mariadb:10.11": details("sha256:m", "mariadb", OLD)})
    ops, lines = _ops(settings, docker)
    monkeypatch.setattr(ops, "after_up", lambda must_run=(): AfterUp([], {}, {}, ""))
    assert ops.pull_images("mariadb:10.11") is False
    assert any("Not running after the restart: db" in line for line in lines), lines
    assert not any("nothing to restart" in line for line in lines), lines


class _PullOneShot(ImageDocker):
    """app and migrate run one image; app waits for migrate with
    `service_completed_successfully`. The pull's `up` recreates both on
    what the tag names, and migrate exits 0 during it (a migration), on
    migrate_image when set (the tag moved meanwhile)."""

    migrate_image = None

    def compose_services(self):
        out = super().compose_services()
        out["app"]["depends_on"] = ["migrate"]
        return out

    def up_no_deps(self, services, log, cancel=None, scales=None):
        code = super().up_no_deps(services, log, cancel, scales)
        if self.migrate_image is not None:
            self.run_map["migrate_c"] = self.migrate_image
        # (ImageDocker's own `exits` is a flag: FakeDocker's exit codes go in here.)
        self.exits = {"migrate": 0}
        try:
            self._run_one_shots(services)
        finally:
            self.exits = False
        return code


def _pull_one_shot(settings, migrate_image=None):
    run = {"app_c": details("sha256:m", "me/app", OLD), "migrate_c": details("sha256:m", "me/app", OLD)}
    docker = _PullOneShot({"app": "me/app:1", "migrate": "me/app:1"}, run)
    docker.pulled = details("sha256:n", "me/app", NEW7)
    docker.conditions = {"app": {"migrate": "service_completed_successfully"}}
    docker.migrate_image = migrate_image
    ops, lines = _ops(settings, docker)
    return ops, lines, docker


def test_round7_a_completed_one_shot_of_a_pull_has_its_image_checked(settings):
    """Finding 2: migrate counted as kept (exited 0 during the `up`) but
    run on the old image: the old check looked at running containers only
    and reported it "already on it, left running"."""
    ops, lines, docker = _pull_one_shot(settings, migrate_image=details("sha256:m", "me/app", OLD))
    assert ops.pull_images("me/app:1") is False
    assert docker.last_one_shots == {"migrate"} and "migrate" not in docker.running_map
    assert any("After the restart, migrate run(s) another image than the one pulled" in line for line in lines), lines
    assert not any("left running: migrate" in line for line in lines), lines


def test_round7_a_completed_one_shot_of_a_pull_is_reported_as_run_to_completion(settings):
    ops, lines, docker = _pull_one_shot(settings)
    assert ops.pull_images("me/app:1") is True, lines
    assert docker.one_shot_reads == [["migrate"]]
    assert "Pulled and restarted: app; migrate ran to completion on the pulled image" in lines, lines
    assert not any("left running" in line for line in lines), lines


class _BuildReads(FakeDocker):
    """FakeDocker whose running() reads after the `up` give after_up_reads
    in turn (the last one repeated): reads_after_up counts them."""

    after_up_reads: list = []

    def up_build(self, services, log, cancel=None):
        code = super().up_build(services, log, cancel)
        self.reads_after_up = 0
        return code

    def running(self):
        n = getattr(self, "reads_after_up", None)
        if n is None:
            return super().running()
        self.reads_after_up = n + 1
        return dict(self.after_up_reads[min(n, len(self.after_up_reads) - 1)])


def test_round7_a_build_records_and_checks_from_one_read(settings, checkout):
    """Finding 1, the build path: the old one read running() for the
    records and again for the replica check. app not running in the first
    read and running in the second passed (recorded from a container the
    check never counted); one read now: short, the build fails."""
    docker = _BuildReads(services_of(checkout), running={"app": "app_c", "web": "web_c"})
    docker.after_up_reads = [{"web": "web_c"}, {"app": "app_c", "web": "web_c"}]
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert docker.reads_after_up == 1, lines
    assert any("Not (fully) running after the restart: app (0 of 1)" in line for line in lines), lines
    # Both reads find app running: passes, from one read as well.
    docker = _BuildReads(services_of(checkout), running={"app": "app_c", "web": "web_c"})
    docker.after_up_reads = [{"app": "app_c", "web": "web_c"}]
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert docker.reads_after_up == 1


def test_round7_a_built_one_shot_that_completed_is_reported_as_run_to_completion(settings, checkout, docker_for):
    """Finding 2, the build path: web (built) is a one-shot app waits on;
    it exited 0 during the `up`: not "restarted"."""
    docker = docker_for(running={"app": "app_c", "web": "web_c"}, deps={"app": ["web"]})
    docker.conditions = {"app": {"web": "service_completed_successfully"}}
    docker.exits = {"web": 0}
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app", "web"]) is True, lines
    assert "Built and restarted: app; web ran to completion after the build" in lines, lines
    # Recorded from the container counted as completed.
    assert _built(settings)["web"]["image"] == "sha256:web_c"


_REMEDY = ("controllerd doesn't update a container that shares another container's network, IPC or PID namespace "
           "(`network_mode: service:...`, likewise `ipc` and `pid`) together with that container: `docker compose up` "
           "may replace or restart the other one, which gets a new namespace, and leave the one sharing it in the "
           "old one, cut off. Update them together by hand, in the compose directory: ")


@pytest.mark.parametrize("key", ["NetworkMode", "IpcMode", "PidMode"])
@pytest.mark.parametrize("status", ["exited", "created"])
def test_round7_a_service_namespace_join_to_a_donor_that_isnt_running_refuses(key, status):
    """Finding 3a: Compose starts a stopped donor it doesn't recreate under
    the same ID (its start phase), in a new namespace, and leaves the
    `service:` joiner where it is. Still refused since round 8, by the
    general rule (a join of a container of a service acted, any state);
    the round-7 special case is gone, and the message is round 8's."""
    app = _item("stack-app-1", "app", status=status,
                started="0001-01-01T00:00:00Z" if status == "created" else _t(1))
    entry = {_CFG_KEY[key]: "service:app"}
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, _worker({key: f"container:{app['Id']}"})], "stack", ["app", "worker"],
                                   {"worker": entry})
    assert str(exc.value) == (f"stack-worker-1 (project stack, service worker) joins {_WHAT[key]} of stack-app-1 "
                              f"(service app). {_REMEDY}`docker compose up -d --force-recreate app worker`")


# -- review round 8 -----------------------------------------------------------------------------------------
# Owner decision: the `service:` exemption for namespace joins is dropped.
# Rounds 5, 7 and 8 each found a case where Compose restarts a donor under
# the same ID without recreating its `service:` joiner (a stopped donor; a
# changed network; a `depends_on: {restart: true}` cascade,
# planStopDependents), leaving the joiner on a dead namespace while every
# count passes. Predicting Compose's cascade is no longer attempted: any
# active container whose network/IPC/PID join reaches a container of a
# service `up` acts on refuses. volumes_from is unchanged.

@pytest.mark.parametrize("key", ["NetworkMode", "IpcMode", "PidMode"])
@pytest.mark.parametrize("status", ["running", "restarting", "paused"])
def test_round8_an_acted_service_joiner_of_an_acted_active_donor_refuses(key, status):
    """Was round 7's "stays exempt": worker (acted, `service:app`, the full
    ID Compose writes) of app (acted, active)."""
    app = _item("stack-app-1", "app", status=status)
    host, _e = _join(key, app["Id"])
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, _worker(host)], "stack", ["app", "worker"],
                                   {"worker": {_CFG_KEY[key]: "service:app"}})
    assert str(exc.value) == (f"stack-worker-1 (project stack, service worker) joins {_WHAT[key]} of stack-app-1 "
                              f"(service app). {_REMEDY}`docker compose up -d --force-recreate app worker`")


@pytest.mark.parametrize("status", ["running", "restarting", "paused", "exited", "created"])
def test_round8_volumes_from_of_an_acted_service_is_unchanged(status):
    """volumes_from: a restart keeps the donor's mounts (VolumesFrom copied
    them at create): the replica's volumes_from naming an acted service,
    with the full ID Compose writes, stays exempt whatever the donor's
    state; by name it is followed and refuses, with the generic message."""
    app = _item("stack-app-1", "app", status=status)
    config = {"worker": {"volumes_from": ["app"]}}
    expected = {"app": 1, "worker": 1} if status in dockerctl.ACTIVE_STATES else {"worker": 1}
    assert dockerctl.recreation_check([app, _worker({"VolumesFrom": [app["Id"]]})], "stack", ["app", "worker"],
                                      config) == expected
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, _worker({"VolumesFrom": ["stack-app-1"]})], "stack", ["app", "worker"],
                                   config)
    msg = str(exc.value)
    assert msg.startswith("stack-worker-1 (project stack, service worker) joins the volumes of stack-app-1 (service "
                          "app). `docker compose up` may recreate services app, worker"), msg
    assert "--force-recreate" not in msg, msg


def test_round8_a_changed_network_of_a_running_donor_refuses():
    """Was round 7's documented limit (it passed): now refused like any
    `service:` join of a donor `up` acts on, whatever Compose would do."""
    app = _item("stack-app-1", "app")
    app["NetworkSettings"] = {"Networks": {"stack_backend": {"NetworkID": "old-network-id"}}}
    config = {"app": {"networks": {"backend": {"aliases": ["changed"]}}}, "worker": {"network_mode": "service:app"}}
    with pytest.raises(TargetRefused, match=r"--force-recreate app worker`$"):
        dockerctl.recreation_check([app, _worker({"NetworkMode": f"container:{app['Id']}"})], "stack",
                                   ["app", "worker"], config)
    flat = " ".join((Path(__file__).resolve().parents[1] / "docs" / "how-it-works.md").read_text().split())
    assert "A known limit: a changed network" not in flat
    assert "`docker compose up -d --force-recreate <donor service> <joiner service>`" in flat
    doc = " ".join((dockerctl.recreation_check.__doc__ or "").split())
    assert "No namespace join is exempt (review round 8 of 3d, owner decision)" in doc
    assert "changed network" not in doc.split("Predicting")[1]


class _Cascade(FakeDocker):
    """The round-8 trigger: app (built) depends on sidecar, an image-only
    service with `network_mode: service:donor`; donor depends on db with
    `restart: true`. A build of app recreates db, and Compose's
    planStopDependents restarts donor under the same ID, in a new
    namespace, without recreating sidecar."""

    def compose_services(self):
        out = super().compose_services()
        out["sidecar"]["network_mode"] = "service:donor"
        return out


def test_round8_the_restart_cascade_trigger_refuses_with_nothing_started(settings, checkout):
    raw = {"app": {"depends_on": {"sidecar": {"condition": "service_started"}}},
           "sidecar": {"network_mode": "service:donor",
                       "depends_on": {"donor": {"condition": "service_started", "required": True}}},
           "donor": {"depends_on": {"db": {"condition": "service_started", "restart": True}}},
           "db": {}}
    # (What `up --build app` acts on, by the real closure: all four.)
    assert dockerctl.up_closure(["up", "-d", "--build"], ["app"], raw) == {"app", "sidecar", "donor", "db"}
    running = {"app": "app_c", "web": "web_c", "sidecar": "sidecar_c", "donor": "donor_c", "db": "db_c"}
    docker = _Cascade(services_of(checkout), running=running,
                      deps={"app": ["sidecar"], "sidecar": ["donor"], "donor": ["db"]},
                      image_only=["sidecar", "donor", "db"])
    donor = _app_id(docker, "donor_c")
    docker.host_config = {"sidecar_c": {"NetworkMode": f"container:{donor}"}}
    ops, lines = _ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert msg.startswith("sidecar_c (project stack, service sidecar) joins the network namespace of donor_c (service "
                          f"donor). {_REMEDY}`docker compose up -d --force-recreate donor sidecar`; nothing was "
                          "changed"), msg
    # Nothing started: no build, no `up`, no record, the checkout unmoved,
    # and every count as it was.
    assert docker.builds == [] and docker.last_scales is None and getattr(docker, "scaled", []) == []
    assert _built(settings) is None and git(checkout, "rev-parse", "HEAD") == head
    assert docker.running_map == running
    assert docker.recreation_reads == [["up", "-d", "--build"]]  # the early check refused


# -- review round 9 -----------------------------------------------------------------------------------------
# 1. An ambiguous ID-prefix ref always refuses as can't verify: Docker
#    refuses it (GetContainer: full ID, exact name, unique prefix), so what
#    the joiner named has been renamed or removed since.
# 2. The volumes_from exemption: none when the entry also has a fixed
#    `container:` volumes_from entry; at most one live ref per entry.
# 3. The docs' remedy: recreate each joiner after the update, not start it.

_AMBIGUOUS = ("an ID prefix of several containers, which Docker doesn't resolve: the container it named has been "
              "renamed or removed since, and which one it was can't be told")


@pytest.mark.parametrize("key", ["NetworkMode", "IpcMode", "PidMode", "VolumesFrom"])
@pytest.mark.parametrize("when", [0, 5])  # the two created before or after the join (at 3)
def test_round9_an_ambiguous_prefix_matching_no_target_refuses(key, when):
    """The reviewer's trigger: sidecar joined donor `db`, db was renamed
    since, and two unrelated containers have IDs starting with "db"."""
    ones = [_item(f"x{i}", created=_t(when), started=_t(when)) for i in (1, 2)]
    for i, one in enumerate(ones, 1):
        one["Id"] = f"db{i}" + "0" * 61
    host, _e = _join(key, "db")
    side = _item("sidecar", host=host, created=_t(3), started=_t(3))
    with pytest.raises(TargetRefused) as exc:
        _check(*ones, side)
    msg = str(exc.value)
    assert msg == (f"{dockerctl._JOINS_UNVERIFIED}: sidecar (no Compose project) joins {_WHAT[key]} of \"db\", "
                   f"{_AMBIGUOUS}, so it may be joined to a container `docker compose up` may recreate."), msg
    # Further on in a chain too.
    mid_host, _e = _join(key, "mid")
    with pytest.raises(TargetRefused) as exc:
        _check(*ones, _item("mid", status="exited", host=host, created=_t(1), started=_t(1)),
               _item("sidecar", host=mid_host, created=_t(3), started=_t(3)))
    assert f'through sidecar -> mid, and mid joins that of "db", {_AMBIGUOUS}' in str(exc.value), str(exc.value)
    # Unchanged: a stopped joiner doesn't count; nothing `up` acts on has a
    # container: nothing to refuse.
    stopped = _item("sidecar", status="exited", host=host, created=_t(3), started=_t(3))
    assert _check(*ones, stopped) == {"app": 1}
    assert _check(*ones, side, acted=("db",)) == {}


def test_round9_an_ambiguous_prefix_with_a_target_among_the_matches_keeps_its_wording():
    app = _item("stack-app-1", "app")
    app["Id"] = "db1" + "0" * 61
    other = _item("x2")
    other["Id"] = "db2" + "0" * 61
    side = _item("sidecar", host={"NetworkMode": "container:db"}, started=_t(3))
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, other, side], "stack", ["app"], {})
    assert '"db", an ID prefix of several containers, stack-app-1 among them, so it may be joined' in str(exc.value)
    assert "doesn't resolve" not in str(exc.value)


def test_round9_build_refuses_an_ambiguous_prefix_joiner_with_nothing_written(settings, checkout, docker_for):
    docker = docker_for()
    # (_foreign's IDs are "<name>-999...": both start with "vpn".)
    docker.foreign = [_foreign("vpn1", {}), _foreign("vpn2", {}), _foreign("qbit", {"NetworkMode": "container:vpn"})]
    ops, _lines = _ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"), ["app"])
    msg = str(exc.value)
    assert f'qbit (no Compose project) joins the network namespace of "vpn", {_AMBIGUOUS}' in msg, msg
    assert "nothing was changed" in msg
    assert docker.builds == [] and _built(settings) is None and git(checkout, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("fixed", ["full-id", "name", "slash-name", "prefix", "other"])
def test_round9_a_volumes_from_with_a_fixed_container_entry_exempts_nothing(fixed):
    """`volumes_from: [app, "container:<app's full ID>"]`: both live refs
    are app's full ID, and the exemption took both; after app is recreated
    the fixed one names a removed container. Any fixed container: entry
    (whatever form or container it names) costs the exemption."""
    app = _item("stack-app-1", "app")
    vpn = _item("vpn")
    entry = {"full-id": app["Id"], "name": "stack-app-1", "slash-name": "/stack-app-1", "prefix": app["Id"][:20],
             "other": "vpn"}[fixed]
    config = {"worker": {"volumes_from": ["app", f"container:{entry}:ro"]}}
    live = [app["Id"], app["Id"] + ":ro"] if fixed != "other" else [app["Id"], vpn["Id"] + ":ro"]
    with pytest.raises(TargetRefused) as exc:
        dockerctl.recreation_check([app, vpn, _worker({"VolumesFrom": live})], "stack", ["app", "worker"], config)
    msg = str(exc.value)
    assert msg.startswith("stack-worker-1 (project stack, service worker) joins the volumes of stack-app-1 (service "
                          "app). `docker compose up` may recreate services app, worker"), msg
    assert msg.count("joins the volumes of stack-app-1") == 1, msg  # (named once)
    # Without the fixed entry: the plain `volumes_from: [app]` stays exempt.
    assert dockerctl.recreation_check([app, vpn, _worker({"VolumesFrom": [app["Id"]]})], "stack",
                                      ["app", "worker"], {"worker": {"volumes_from": ["app"]}}) == {
        "app": 1, "worker": 1}


def test_round9_no_more_live_refs_are_exempt_than_entries_name_the_service():
    app = _item("stack-app-1", "app")
    twice = _worker({"VolumesFrom": [app["Id"], app["Id"] + ":ro"]})
    # One entry naming app, two live refs to it: the second isn't exempt.
    with pytest.raises(TargetRefused, match=r"^stack-worker-1 \(project stack, service worker\) joins the volumes of "
                                            r"stack-app-1 \(service app\)\. "):
        dockerctl.recreation_check([app, twice], "stack", ["app", "worker"], {"worker": {"volumes_from": ["app"]}})
    # Two entries naming app: both are.
    assert dockerctl.recreation_check([app, twice], "stack", ["app", "worker"],
                                      {"worker": {"volumes_from": ["app", "app:ro"]}}) == {"app": 1, "worker": 1}
    # Per service: an entry naming db doesn't stretch app's.
    db = _item("stack-db-1", "db")
    with pytest.raises(TargetRefused, match=r"joins the volumes of stack-app-1"):
        dockerctl.recreation_check([app, db, twice], "stack", ["app", "db", "worker"],
                                   {"worker": {"volumes_from": ["app", "db"]}})
    assert dockerctl.recreation_check([app, db, _worker({"VolumesFrom": [app["Id"], db["Id"]]})], "stack",
                                      ["app", "db", "worker"], {"worker": {"volumes_from": ["app", "db"]}}) == {
        "app": 1, "db": 1, "worker": 1}


def test_round9_the_docs_give_recreate_not_start_as_the_remedy():
    docs = Path(__file__).resolve().parents[1] / "docs"
    how = " ".join((docs / "how-it-works.md").read_text().split())
    trouble = " ".join((docs / "troubleshooting.md").read_text().split())
    for flat in (how, trouble):
        assert "start them again" not in flat and "stop the joiners yourself" not in flat
        assert "stop or recreate those joiners" not in flat
        assert "`docker compose up -d --force-recreate <donor service> <joiner service>`" in flat
        assert "remove it and run it again with the same options" in flat
    assert "Run the update, then recreate each joiner so it joins the new container" in how
    assert "run the update, then recreate each joiner so it joins the new container" in trouble
    assert "recreate those joiners yourself after an update" in how
    assert "recreate the joiners yourself after an update" in trouble
    assert "an ID prefix that several containers share (whichever they are" in how


# -- review round 10 ----------------------------------------------------------------------------------------
# 1. What the read after the `up` counted is checked by container ID, never
#    by name (Ops.after_up, Ops.counted_images): a completed one-shot's
#    image is the one that read's `docker inspect` gave; a running
#    container's is read by the ID `docker compose ps --no-trunc` gave. One
#    whose ID is gone by then (removed, its name maybe another container's)
#    fails the pull or build, never passes it.
# 2. The checkout lock also covers every initialized submodule (recursively)
#    and every managed repo inside the checkout, in sorted lock-path order.

class _SwapAfterRead:
    """Mixin: right after the first read of what runs after the `up`
    (running() on the old path, running_with_ids() now: the same moment),
    swap() runs once: another container takes a counted one's name."""

    _armed = False
    _in_ids = False

    def _after_read(self):
        if self._armed:
            self._armed = False
            self.swap()

    def running(self):
        out = super().running()
        if not self._in_ids:
            self._after_read()
        return out

    def running_with_ids(self):
        self._in_ids = True
        try:
            got = super().running_with_ids()
        finally:
            self._in_ids = False
        self._after_read()
        return got


class _OneShotReplaced(_PullOneShot):
    """The reviewer's sequence: migrate's container A completes (exit 0)
    on the wrong image during the `up`; right after the read that counted
    it, B replaces it under the same name, on the pulled image, and fails."""

    def one_shot_containers(self, services):
        got = super().one_shot_containers(services)
        self.run_map["migrate_c"] = self.pulled  # B: the pulled image ...
        self.finished = {"migrate": [("migrate_c", 1)]}  # ... and it failed
        return got


def test_round10_a_one_shot_replaced_under_its_name_after_the_read_fails_the_pull(settings):
    """Finding 1: the old path read the image of "migrate_c" again by name,
    got B's (the pulled one) and passed the pull with A's exit, reporting
    "ran to completion on the pulled image"."""
    run = {"app_c": details("sha256:m", "me/app", OLD), "migrate_c": details("sha256:m", "me/app", OLD)}
    docker = _OneShotReplaced({"app": "me/app:1", "migrate": "me/app:1"}, run)
    docker.pulled = details("sha256:n", "me/app", NEW7)
    docker.conditions = {"app": {"migrate": "service_completed_successfully"}}
    docker.migrate_image = details("sha256:m", "me/app", OLD)  # A ran on the old image
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("me/app:1") is False
    assert docker.one_shot_reads == [["migrate"]]
    assert any("After the restart, migrate run(s) another image than the one pulled" in line for line in lines), lines
    assert not any("ran to completion" in line for line in lines), lines
    # Its image came from the read that counted it: only app_c (running) is
    # read again, by the ID that read gave.
    assert docker.by_id_reads == [[docker.container_info(["app_c"])["app_c"]["id"]]], lines


class _RunningReplaced(_SwapAfterRead, ImageDocker):
    """db runs on the old image after the `up` (stuck); right after the read
    that counted db_c, another container takes its name, on the pulled image."""

    def up_no_deps(self, services, log, cancel=None, scales=None):
        code = super().up_no_deps(services, log, cancel, scales)
        self._armed = True
        return code

    def swap(self):
        self.run_map["db_c"] = self.pulled  # (a new container: a new ID)


def test_round10_a_running_container_replaced_under_its_name_after_the_read_fails_the_pull(settings):
    """Finding 1, a running container: the old path read "db_c" again by
    name, got the replacement's image (the pulled one) and passed. Now its
    image is read by the ID the read gave: gone, so not verified."""
    docker = _RunningReplaced({"db": "mariadb:10.11"}, {"db_c": details("sha256:m", "mariadb", OLD)})
    docker.pulled = details("sha256:n", "mariadb", NEW7)
    docker.stuck = True
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("mariadb:10.11") is False
    assert ("After the restart, can't check which image db_c ran: the container counted is gone (removed or "
            "replaced since); not verified") in lines, lines
    assert not any(line.startswith("Pulled and restarted") for line in lines), lines
    # Without the swap, the same read by ID finds it: on the old image, refused as before.
    docker = _RunningReplaced({"db": "mariadb:10.11"}, {"db_c": details("sha256:m", "mariadb", OLD)})
    docker.pulled = details("sha256:n", "mariadb", NEW7)
    docker.stuck = True
    docker.swap = lambda: None
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("mariadb:10.11") is False
    assert any("After the restart, db run(s) another image than the one pulled" in line for line in lines), lines
    assert docker.by_id_reads == [[docker.container_info(["db_c"])["db_c"]["id"]]]


def test_round10_a_built_one_shot_replaced_under_its_name_is_recorded_from_the_read(settings, checkout):
    """Finding 1, the build path: web (built) is a one-shot app waits on; it
    exited 0 during the `up` and was counted; then another container takes
    "web_c" on another image and fails. The old path recorded that one's
    image (read by name); now the counted container's, from the read."""

    class Replaced(FakeDocker):
        def one_shot_containers(self, services):
            got = super().one_shot_containers(services)
            self.image_ids["web_c"] = "sha256:replacement"
            self.finished["web"] = [("web_c", 1)]
            return got

    docker = Replaced(services_of(checkout), running={"app": "app_c", "web": "web_c"}, deps={"app": ["web"]})
    docker.conditions = {"app": {"web": "service_completed_successfully"}}
    docker.exits = {"web": 0}
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app", "web"]) is True, lines
    assert _built(settings)["web"]["image"] == "sha256:web_c"
    assert "Built and restarted: app; web ran to completion after the build" in lines, lines


def test_round10_a_running_built_container_gone_after_the_read_fails_the_build(settings, checkout):
    """Finding 1, the build path, a running container: app_c is replaced
    under its name right after the read that counted it. The old path
    recorded the replacement's image and passed; now the counted ID is gone:
    not verified, the build fails and app's incomplete marker stands."""

    class Gone(_SwapAfterRead, FakeDocker):
        def up_build(self, services, log, cancel=None):
            code = super().up_build(services, log, cancel)
            self._armed = True
            return code

        def swap(self):
            self.image_ids["app_c"] = "sha256:replacement"  # (another container: another ID)

    docker = Gone(services_of(checkout))
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert ("After the restart, can't check which image app ran: the container counted is gone (removed or "
            "replaced since); not verified, left marked incomplete") in lines, lines
    assert _built(settings)["app"]["tree"] == engine.INCOMPLETE
    assert not any("Built and restarted: app" in line for line in lines), lines


def test_round10_the_real_docker_reads_ids_and_images_in_the_same_read(tmp_path, monkeypatch):
    """Docker's side: `compose ps --no-trunc` gives each running container's
    full ID (running_with_ids); the one-shot read's `docker inspect` gives
    each counted container's ID and image (one_shot_containers); a read by
    ID leaves out an ID no container has, and refuses any other failure."""
    d, daemon, migrate = _completed_before(tmp_path, monkeypatch, _stamp(time.time()))
    assert d.up_build(["app"], lambda _l: None) == 0
    migrate["State"] = {**migrate["State"], "FinishedAt": _stamp(time.time() + 1)}  # exited 0 during the up
    got = d.one_shot_containers(["migrate"])["migrate"]
    assert got["completed"] == ["stack-migrate-1"]
    assert got["ids"] == {"stack-migrate-1": "stack-migrate-1-id"}
    assert got["images"] == {"stack-migrate-1": "sha256:" + "1" * 64}

    full = "a" * 64
    calls = []

    def run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "compose"]:
            rows = [{"Service": "app", "Name": "stack-app-1", "ID": full, "State": "running", "Labels": ""}]
            return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(r) for r in rows), "")
        asked = cmd[cmd.index("--") + 1:]
        items = [{"Id": full, "Name": "/stack-app-1", "Image": "sha256:img"}] if full in asked else []
        stderr = "".join(f"Error response from daemon: No such container: {a}\n" for a in asked if a != full)
        if getattr(run, "broken", False):
            stderr = "error during connect: i/o timeout\n"
        return subprocess.CompletedProcess(cmd, 1 if stderr else 0, json.dumps(items), stderr)

    monkeypatch.setattr(dockerctl.procs, "run", run)
    bare = Docker(tmp_path)
    assert bare.running_with_ids() == ({"app": ["stack-app-1"]}, {"stack-app-1": full})
    assert "--no-trunc" in calls[-1] and calls[-1][-2:] == ["--format", "json"]
    assert bare.running() == {"app": ["stack-app-1"]} and "--no-trunc" not in calls[-1]  # (unchanged)
    assert bare.container_images_by_id([full, "b" * 64]) == {full: "sha256:img"}
    assert calls[-1] == ["docker", "inspect", "--type", "container", "--", full, "b" * 64]
    assert bare.container_images_by_id(["b" * 64]) == {}
    run.broken = True
    with pytest.raises(dockerctl.DockerError, match="i/o timeout"):
        bare.container_images_by_id([full])


@contextlib.contextmanager
def _held_at(path):
    """Another holder of the lock file at path (another open file of it, flocked)."""
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield str(path)
    finally:
        os.close(fd)


def _free_at(path) -> bool:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


@contextlib.contextmanager
def _child_holding(path):
    """A child process holding the lock file at path."""
    child = subprocess.Popen(
        [os.sys.executable, "-c", "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600); "
         "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "held"
        yield child
    finally:
        child.stdin.close()
        child.wait(10)


def _origin(tmp_path, name, inner=None):
    """A repo to add as a submodule (with inner, an origin, as its own
    initialized submodule `inner`)."""
    path = tmp_path / f"{name}-origin"
    path.mkdir()
    git(path, "init", "-q")
    commit(path, "README", f"{name}\n", "init")
    if inner is not None:
        git(path, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "inner")
        git(path, "commit", "-q", "-m", "add inner")
    return path


def _add_submodule(checkout, origin, rel, init=True):
    git(checkout, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), rel)
    git(checkout, "commit", "-q", "-m", f"add {rel}")
    if init:
        git(checkout, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", "--recursive")
    else:
        git(checkout, "submodule", "deinit", "-q", "-f", rel)  # listed, nothing on disk
    return checkout / rel


def _lock_of(path):
    return checkoutlock.lock_path(Git(str(path)).common_dir())


def test_round10_a_submodule_held_by_a_child_process_makes_the_parent_build_busy(settings, checkout, tmp_path,
                                                                               docker_for):
    sub = _add_submodule(checkout, _origin(tmp_path, "lib"), "app/lib")
    lock = _lock_of(sub)
    assert lock == os.path.join(os.path.realpath(str(checkout / ".git" / "modules" / "app" / "lib")),
                                checkoutlock.LOCK_NAME)
    docker = docker_for()
    with _child_holding(lock):
        ops, lines = _ops(settings, docker)
        with pytest.raises(checkoutlock.CheckoutBusy) as exc:
            ops.build(ops.find("checkout"), ["app"])
        assert f"the checkout {sub} (a submodule of {checkout}) is busy" in str(exc.value)
        assert lock in str(exc.value)
        assert docker.builds == [] and _built(settings) is None and not ops.attempted()
        assert free(checkout)  # the parent's lock, taken first (sorted), let go again
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert docker.builds == [["app"]] and _free_at(lock) and free(checkout)


@pytest.mark.parametrize("action", ["update", "switch"])
def test_round10_update_and_switch_take_the_submodule_locks_too(action, settings, checkout, upstream, tmp_path,
                                                                docker_for):
    if action == "switch":
        _switchable(checkout, upstream)
    else:
        upstream.push("app/x.txt", "new\n")
    sub = _add_submodule(checkout, _origin(tmp_path, "lib"), "app/lib")
    docker = docker_for()
    ops, _lines = _ops(settings, docker)
    before = refs(checkout)
    with _held_at(_lock_of(sub)):
        with pytest.raises(checkoutlock.CheckoutBusy, match="a submodule of"):
            getattr(ops, action)(ops.find("checkout"))
    assert refs(checkout) == before and docker.builds == []


def test_round10_an_uninitialized_submodule_has_no_lock_and_doesnt_block(settings, checkout, tmp_path, docker_for):
    sub = _add_submodule(checkout, _origin(tmp_path, "lib"), "app/lib", init=False)
    assert not os.path.lexists(sub / ".git")  # listed in the index, nothing on disk
    modules = checkout / ".git" / "modules" / "app" / "lib"
    assert modules.is_dir()  # (its git directory is left behind by deinit)
    ops, lines = _ops(settings, docker_for())
    repo = ops.find("checkout")
    assert list(ops.checkout_lock_set(repo)) == [os.path.join(os.path.realpath(str(checkout / ".git")),
                                                              checkoutlock.LOCK_NAME)]
    with _held_at(modules / checkoutlock.LOCK_NAME):
        assert ops.build(repo, ["app"]) is True, lines


def _nested(checkout):
    """A repo of its own (not a submodule) inside the checkout at "-nested"
    (ignored by the checkout), with a service "side" built from it: a
    FakeDocker of both."""
    nested = checkout / "-nested"
    nested.mkdir()
    git(nested, "init", "-q")
    commit(nested, "app/Dockerfile", "FROM scratch\n", "init nested")
    with open(checkout / ".git" / "info" / "exclude", "a") as fh:
        fh.write("/-nested/\n")
    services = {**services_of(checkout), "side": {"context": str(nested / "app"), "dockerfile": "Dockerfile"}}
    return nested, FakeDocker(services)


def test_round10_a_managed_repo_inside_the_checkout_held_elsewhere_makes_the_build_busy(settings, checkout):
    nested, docker = _nested(checkout)
    ops, lines = _ops(settings, docker)
    assert [r.path for r in ops.repos()] == sorted([str(checkout), str(nested)])  # two managed repos
    with _child_holding(_lock_of(nested)):
        with pytest.raises(checkoutlock.CheckoutBusy) as exc:
            ops.build(ops.find("checkout"), ["app"])
        assert f"the checkout {nested} (inside {checkout}) is busy" in str(exc.value)
        assert docker.builds == [] and _built(settings) is None
    # The nested repo's own build takes only its lock (the checkout isn't inside it).
    with _held_at(_lock_of(checkout)):
        assert ops.build(ops.find(str(nested)), ["side"]) is True, lines


def test_round10_the_locks_are_taken_in_sorted_order_recursively_and_released_together(settings, checkout,
                                                                                       tmp_path, monkeypatch):
    """lib has its own initialized submodule (inner): three locks. A
    managed repo nested in the checkout at "-nested" (its lock path sorts
    before the checkout's own: "-" < ".") is taken first, not in the order
    they are found."""
    sub = _add_submodule(checkout, _origin(tmp_path, "lib", inner=_origin(tmp_path, "inner")), "app/lib")
    nested, docker = _nested(checkout)
    taken, real_hold = [], checkoutlock.hold

    @contextlib.contextmanager
    def hold(common, checkout_, timeout=0, cancel=None):
        with real_hold(common, checkout_, timeout=timeout, cancel=cancel) as path:
            taken.append(path)
            yield path

    monkeypatch.setattr(checkoutlock, "hold", hold)
    seen = []

    def up_build(services_, log, cancel=None):
        seen.append({p: _free_at(p) for p in taken})
        return FakeDocker.up_build(docker, services_, log, cancel)

    docker.up_build = up_build
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    expected = [_lock_of(nested), _lock_of(checkout), _lock_of(sub), _lock_of(sub / "inner")]
    assert taken == sorted(taken) == expected
    assert seen == [{p: False for p in expected}]  # all held while compose ran ...
    assert all(_free_at(p) for p in expected)  # ... and all released after


def test_round10_the_docs_say_ids_not_names_and_name_the_submodule_locks():
    docs = Path(__file__).resolve().parents[1] / "docs"
    how = " ".join((docs / "how-it-works.md").read_text().split())
    images = " ".join((docs / "registry-images.md").read_text().split())
    assert "What that read counted is then checked by container ID, never by name" in how
    assert "Each is checked by the container ID that read gave, never by name" in images
    assert ("the action also takes the locks of every initialized submodule (recursively, in the submodule's own "
            "git directory) and of every other repo controllerd manages that sits inside the checkout") in how
    assert "a submodule that isn't initialized has no lock" in how


# -- review round 11 ---------------------------------------------------------------------------------

class _ExitsBeforeTheLateRead(FakeDocker):
    """The services of gone exited after discovery, before the late read
    (the guard's count right before `up`): no replica to keep. `up` starts
    each again and it exits at once with exits_with's code (not running
    afterwards; Compose leaves the exited container)."""

    gone: tuple = ()
    exits_with: dict = {}

    def up_build(self, services, log, cancel=None):
        for svc in self.gone:
            self.running_map.pop(svc, None)
        code = super().up_build(services, log, cancel)
        for svc, exit_code in self.exits_with.items():
            self.__dict__.setdefault("finished", {})[svc] = [(f"{svc}_c", exit_code)]
        return code


def _exits_before_the_late_read(checkout, gone, exits_with, **kw):
    docker = _ExitsBeforeTheLateRead(services_of(checkout), running={"app": "app_c", "web": "web_c"}, **kw)
    docker.gone, docker.exits_with = tuple(gone), dict(exits_with)
    return docker


def test_round11_a_built_service_that_exited_before_the_late_read_and_after_up_fails_the_build(settings, checkout):
    """Finding 1: app ran at discovery, exited before the late read (no
    --scale, nothing to keep), and `up` started it and it exited non-zero.
    Old: no minimum for it, so the build said "Built and restarted: app"
    with app stopped. Now each service built and restarted must run once."""
    docker = _exits_before_the_late_read(checkout, ["app"], {"app": 1})
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert docker.builds == [["app"]] and not (docker.last_scales or {}).get("app")  # nothing counted to keep
    assert "app" not in docker.running_map
    assert any("Not (fully) running after the restart: app (0 of 1)" in line and "docker compose logs app" in line
               for line in lines), lines
    assert not any("Built and restarted: app" in line for line in lines), lines
    assert "Built" in lines  # (built, but restarted it isn't)


def test_round11_a_dependency_started_along_is_still_not_held_to_running(settings, checkout):
    """Unchanged: web, a stopped dependency compose builds and starts
    along (not in the build's names), isn't required to run."""
    docker = _exits_before_the_late_read(checkout, ["web"], {"web": 1}, deps={"app": ["web"]})
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert "Built and restarted: app" in lines, lines


@pytest.mark.parametrize("exit_code", [0, 1])
def test_round11_a_one_shot_in_the_build_that_exited_before_the_late_read(exit_code, settings, checkout):
    """web (built) is a one-shot app waits on with
    service_completed_successfully. It had exited before the late read;
    `up` runs it again: exit 0 during the `up` counts (the round 2/4/10
    rule), recorded from that container; non-zero is short and fails the
    build (old: passed, no minimum)."""
    docker = _exits_before_the_late_read(checkout, ["web"], {}, deps={"app": ["web"]})
    docker.conditions = {"app": {"web": "service_completed_successfully"}}
    real_run = docker._run_one_shots

    def run_one_shots(acted):
        real_run(acted)
        docker.__dict__.setdefault("finished", {})["web"] = [("web_c", exit_code)]  # (the `up` ran it again)

    docker._run_one_shots = run_one_shots
    ops, lines = _ops(settings, docker)
    ok = ops.build(ops.find("checkout"), ["app", "web"])
    assert docker.last_one_shots == {"web"} and not (docker.last_scales or {}).get("web")
    if exit_code == 0:
        assert ok is True, lines
        assert "Built and restarted: app; web ran to completion after the build" in lines, lines
        assert _built(settings)["web"]["image"] == "sha256:web_c"
    else:
        assert ok is False
        assert any("Not (fully) running after the restart: web (0 of 1)" in line for line in lines), lines
        assert "Built and restarted: app" in lines, lines


def test_round11_the_build_never_passes_a_service_the_read_found_nothing_of(settings, checkout, monkeypatch):
    """However the replica check is bypassed (as the pull's round-7 test):
    a service built with no container in the one read fails the build with
    the plain message, and isn't reported restarted."""
    from controllerd.ops import AfterUp

    docker = FakeDocker(services_of(checkout), running={"app": "app_c", "web": "web_c"})
    ops, lines = _ops(settings, docker)
    # (Round 12: the counted containers' identities per service, AfterUp.entries.)
    monkeypatch.setattr(ops, "after_up", lambda must_run=(): AfterUp([], {"web": ["web_c"]}, {}, "",
                                                                     {"web": [("web_c", _app_id(docker, "web_c"), "")]}))
    assert ops.build(ops.find("checkout"), ["app", "web"]) is False
    assert "Not running after the restart: app; check `docker compose logs app`" in lines, lines
    assert "Built and restarted: web" in lines, lines


def _initialized_while_waiting(monkeypatch, checkout, rel, first):
    """checkoutlock.hold, recording each take and release (events); the
    first time it got the lock at first, it initializes submodule rel (as
    another instance's switch would, while this one waited)."""
    events, real_hold = [], checkoutlock.hold

    @contextlib.contextmanager
    def hold(common, label, timeout=0, cancel=None):
        with real_hold(common, label, timeout=timeout, cancel=cancel) as path:
            events.append(("take", path))
            if path == first and events.count(("take", first)) == 1:
                git(checkout, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", rel)
            try:
                yield path
            finally:
                events.append(("free", path))

    monkeypatch.setattr(checkoutlock, "hold", hold)
    return events


def test_round11_a_submodule_initialized_while_waiting_has_its_lock_held_during_the_build(settings, checkout,
                                                                                           tmp_path, docker_for,
                                                                                           monkeypatch):
    """Finding 2: the set was computed before the wait (app/lib not
    initialized: only the checkout's lock); while waiting, the tree
    changed (app/lib initialized). Old: built holding the checkout's lock
    only. Now: read again once held, all released and taken again in
    order, app/lib's included, held while compose runs."""
    sub = _add_submodule(checkout, _origin(tmp_path, "lib"), "app/lib", init=False)
    own = _lock_of(checkout)
    sub_lock = os.path.join(os.path.realpath(str(checkout / ".git" / "modules" / "app" / "lib")),
                            checkoutlock.LOCK_NAME)
    docker = docker_for()
    ops, lines = _ops(settings, docker)
    repo = ops.find("checkout")
    assert list(ops.checkout_lock_set(repo)) == [own]
    events = _initialized_while_waiting(monkeypatch, checkout, "app/lib", own)
    seen = []

    def up_build(services_, log, cancel=None):
        seen.append({p: _free_at(p) for p in (own, sub_lock)})
        return FakeDocker.up_build(docker, services_, log, cancel)

    docker.up_build = up_build
    assert ops.build(repo, ["app"]) is True, lines
    assert os.path.lexists(sub / ".git") and _lock_of(sub) == sub_lock
    assert seen == [{own: False, sub_lock: False}]  # both held while compose ran
    assert events == [("take", own), ("free", own),  # the first set, released ...
                      ("take", own), ("take", sub_lock),  # ... and taken again, in order
                      ("free", sub_lock), ("free", own)]
    assert any("changed while waiting for the checkout lock; taking the checkout locks again" in line
               for line in lines), lines
    assert _free_at(own) and _free_at(sub_lock) and not ops._checkout_locks


def test_round11_a_new_submodule_lock_held_elsewhere_makes_the_build_busy(settings, checkout, tmp_path,
                                                                         docker_for, monkeypatch):
    """The lock the new set needs is held by another process: Busy, naming
    that checkout, within the same (here: no) wait; nothing built, all
    released."""
    sub = _add_submodule(checkout, _origin(tmp_path, "lib"), "app/lib", init=False)
    own = _lock_of(checkout)
    sub_lock = os.path.join(os.path.realpath(str(checkout / ".git" / "modules" / "app" / "lib")),
                            checkoutlock.LOCK_NAME)
    docker = docker_for()
    ops, lines = _ops(settings, docker)
    repo = ops.find("checkout")
    _initialized_while_waiting(monkeypatch, checkout, "app/lib", own)
    with _child_holding(sub_lock):
        with pytest.raises(checkoutlock.CheckoutBusy) as exc:
            ops.build(repo, ["app"])
        assert f"the checkout {sub} (a submodule of {checkout}) is busy" in str(exc.value)
        assert docker.builds == [] and _built(settings) is None and not ops.attempted()
        assert _free_at(own) and not ops._checkout_locks


def test_round11_a_lock_set_that_keeps_changing_refuses_after_the_bound(settings, checkout, tmp_path, docker_for,
                                                                       monkeypatch):
    """Each read of the set needs one more lock (a real lock file each):
    retried CHECKOUT_LOCK_TRIES times, then a plain refusal; nothing built,
    every lock released."""
    from controllerd import ops as ops_module

    docker = docker_for()
    ops, lines = _ops(settings, docker)
    repo = ops.find("checkout")
    real_set, added = Ops.checkout_lock_set, []

    def growing(self, repo_):
        out = real_set(self, repo_)
        common = tmp_path / f"appeared-{len(added)}"
        common.mkdir()
        added.append(checkoutlock.lock_path(str(common)))
        out[added[-1]] = (str(common), f"{common} (a submodule that appeared)")
        return out

    monkeypatch.setattr(Ops, "checkout_lock_set", growing)
    with pytest.raises(ActionError, match="kept changing while controllerd took the checkout locks"):
        ops.build(repo, ["app"])
    assert len(added) == ops_module.CHECKOUT_LOCK_TRIES + 1  # the first read, then one after each try
    assert docker.builds == [] and _built(settings) is None and not ops.attempted()
    # (The last read's new lock was never taken: refused before trying it.)
    assert all(_free_at(p) for p in [_lock_of(checkout), *added[:-1]]) and not ops._checkout_locks
    assert not os.path.exists(added[-1])


def test_round11_a_lock_set_that_only_shrank_keeps_the_extra_lock_to_the_end(settings, checkout, tmp_path,
                                                                            docker_for, monkeypatch):
    """The first read needed a lock the second doesn't: no retry, and the
    extra lock is held until the build ends."""
    docker = docker_for()
    ops, lines = _ops(settings, docker)
    repo = ops.find("checkout")
    common = tmp_path / "went-away"
    common.mkdir()
    extra = checkoutlock.lock_path(str(common))
    real_set, reads = Ops.checkout_lock_set, []

    def shrinking(self, repo_):
        reads.append(1)
        out = real_set(self, repo_)
        if len(reads) == 1:
            out[extra] = (str(common), f"{common} (a submodule that went away)")
        return out

    monkeypatch.setattr(Ops, "checkout_lock_set", shrinking)
    seen = []

    def up_build(services_, log, cancel=None):
        seen.append(_free_at(extra))
        return FakeDocker.up_build(docker, services_, log, cancel)

    docker.up_build = up_build
    assert ops.build(repo, ["app"]) is True, lines
    assert len(reads) == 2 and seen == [False]
    assert not any("taking the checkout locks again" in line for line in lines), lines
    assert _free_at(extra) and _free_at(_lock_of(checkout))


def test_round11_the_docs_say_restarted_services_must_run_and_the_lock_set_is_read_again():
    docs = Path(__file__).resolve().parents[1] / "docs"
    how = " ".join((docs / "how-it-works.md").read_text().split())
    assert ("each service the build or pull was asked to restart at least one (also one that had exited before "
            "the count, so it had no replica to keep)") in how
    assert "Dependencies a build starts along aren't held to that." in how
    assert "Which locks those are is read again once they are all held" in how
    assert ("its submodules (or the repos inside it) kept changing while controllerd took the checkout locks"
            in how)


# -- review round 12 ---------------------------------------------------------------------------------
# 1. A build verifies every counted container of each service it records
#    (not only the first), by ID; they must all run one image.
# 2. AfterUp keeps each counted container's identity per service: a recount
#    replaces only that service's entries; two services counting the same
#    name or ID: can't verify.
# 3. Ops.checkout_lock recognizes a held lock by its file (st_dev, st_ino),
#    so a git directory moved while held isn't flocked a second time.

class _ReplicaGone(_SwapAfterRead, FakeDocker):
    """app runs two replicas; right after the read that counted them, the
    second is replaced under its name (another container: another ID)."""

    def up_build(self, services, log, cancel=None):
        code = super().up_build(services, log, cancel)
        self._armed = True
        return code

    def swap(self):
        self.image_ids["app_c2"] = "sha256:replacement"


def test_round12_a_second_replica_gone_before_verification_fails_the_build(settings, checkout):
    """Finding 1: the old path verified app_c only, recorded app and passed
    with app_c2 gone. Now every counted container is read by its ID."""
    docker = _ReplicaGone(services_of(checkout), running={"app": ["app_c", "app_c2"], "web": "web_c"})
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert ("After the restart, can't check which image app ran: the container counted is gone (removed or "
            "replaced since); not verified, left marked incomplete") in lines, lines
    assert _built(settings)["app"]["tree"] == engine.INCOMPLETE  # unrecorded: the marker stands
    assert not any("Built and restarted: app" in line for line in lines), lines
    # Both counted containers were read by the IDs the read gave.
    (ids,) = docker.by_id_reads
    assert len(ids) == 2


def test_round12_replicas_on_different_images_fail_the_build(settings, checkout, docker_for):
    """Finding 1: the record holds one image per service; replicas on
    different images can't say which one the build made."""
    docker = docker_for(running={"app": ["app_c", "app_c2"], "web": "web_c"},
                        image_ids={"app_c": "sha256:new", "app_c2": "sha256:other"})
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert ("After the restart, the containers of app run different images; can't tell which one the build "
            "made: not recorded, left marked incomplete") in lines, lines
    assert _built(settings)["app"]["tree"] == engine.INCOMPLETE
    assert not any("Built and restarted: app" in line for line in lines), lines


def test_round12_a_normal_two_replica_build_records(settings, checkout, docker_for):
    docker = docker_for(running={"app": ["app_c", "app_c2"], "web": "web_c"})
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is True, lines
    assert "Built and restarted: app" in lines, lines
    assert _built(settings)["app"]["image"] == "sha256:app_c"  # (the fake: one image per service)
    assert docker.by_id_reads == [sorted(_app_id(docker, c) for c in ["app_c", "app_c2"])]


class _NameTakenBeforeRecount(_SwapAfterRead, _PullOneShot):
    """The reviewer's sequence: the read after the pull's `up` counts app's
    container A, "app_c" (on the pulled image); then A is removed, and
    migrate's container that completed during the `up` (exit 0, on the
    pulled image) has the name "app_c" when the one-shot recount reads it.
    generation: container -> how many times it was replaced (its ID changes)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.generation = {}

    def container_info(self, containers):
        out = super().container_info(containers)
        for c, info in out.items():
            info["id"] = f"{info['id']}-{self.generation.get(c, 0)}"
        return out

    def up_no_deps(self, services, log, cancel=None, scales=None):
        code = super().up_no_deps(services, log, cancel, scales)
        self._armed = True
        return code

    def swap(self):
        self.running_map.pop("app", None)  # A is removed ...
        self.generation["app_c"] = 1  # ... and another container has its name:
        self.finished = {"migrate": [("app_c", 0)]}  # migrate's, completed on the pulled image


def test_round12_a_counted_name_taken_by_another_service_before_the_recount_fails_the_pull(settings):
    """Finding 2: the old path merged the recount's identities into the
    first read's by name, so app's counted "app_c" took migrate's container
    ID and image (the pulled one) and the pull passed with app not
    running. Now each service's entries are its own, and two services
    counting one name can't be verified: the pull fails."""
    run = {"app_c": details("sha256:m", "me/app", OLD), "migrate_c": details("sha256:m", "me/app", OLD)}
    docker = _NameTakenBeforeRecount({"app": "me/app:1", "migrate": "me/app:1"}, run)
    docker.pulled = details("sha256:n", "me/app", NEW7)
    docker.conditions = {"app": {"migrate": "service_completed_successfully"}}
    ops, lines = _ops(settings, docker)
    assert ops.pull_images("me/app:1") is False
    assert docker.one_shot_reads == [["migrate"]]  # the recount ran
    assert any(line.startswith("Can't verify what runs after the restart (container name app_c was counted for "
                               "both app and migrate)") for line in lines), lines
    assert not any(line.startswith("Pulled and restarted") or "ran to completion" in line for line in lines), lines


def test_round12_a_recount_replaces_only_its_own_services_entries(settings):
    """Finding 2, the entries themselves: after a recount of migrate, app's
    entry is the first read's (its ID), migrate's the recount's (ID and
    image); counted_images reads app's image by app's own ID."""
    ops, lines, docker = _pull_one_shot(settings)
    assert ops.pull_images("me/app:1") is True, lines
    docker.running_map["app"] = ["app_c"]
    ops.kept_replicas = {"app": 1, "migrate": 1}
    docker.last_one_shots = frozenset({"migrate"})
    docker.finished = {"migrate": [("migrate_c", 0)]}
    after = ops.after_up(must_run=["app", "migrate"])
    assert after.short == [] and after.running == {"app": ["app_c"], "migrate": []}
    assert after.entries["app"] == [("app_c", _app_id(docker, "app_c"), "")]
    assert after.entries["migrate"] == [("migrate_c", _app_id(docker, "migrate_c"), docker.run_map["migrate_c"]["id"])]
    docker.by_id_reads = []
    on, lost = ops.counted_images(after, ["app", "migrate"])
    assert lost == [] and on == {"app": {"app_c": docker.pulled["id"]}, "migrate": {"migrate_c": docker.pulled["id"]}}
    assert docker.by_id_reads == [[_app_id(docker, "app_c")]]


def _moving_lock_set(ops, monkeypatch, where):
    """ops.checkout_lock_set: the one lock in where["dir"] (a git directory
    that moves while held)."""
    monkeypatch.setattr(ops, "checkout_lock_set", lambda repo: {
        checkoutlock.lock_path(str(where["dir"])): (str(where["dir"]), f"{where['dir']} (a submodule)")})


def test_round12_a_lock_whose_git_directory_moved_while_held_is_still_held(settings, tmp_path, docker_for,
                                                                         monkeypatch):
    """Finding 3: git absorbs an old-form submodule's .git into the
    superproject's .git/modules/ during a recursive checkout: the held
    lock file is the same inode under a new path. Old: the nested take
    flocked it again through a new descriptor and conflicted with itself
    (Busy at once, or after the whole wait). Now it is recognized as held."""
    old = tmp_path / "work" / "sub" / ".git"
    new = tmp_path / "work" / ".git" / "modules" / "sub"
    old.mkdir(parents=True)
    new.parent.mkdir(parents=True)
    ops, _lines = _ops(settings, docker_for())
    where = {"dir": old}
    _moving_lock_set(ops, monkeypatch, where)
    repo = types.SimpleNamespace(name="sub", path=str(tmp_path / "work" / "sub"))
    moved_lock = checkoutlock.lock_path(str(new))
    with ops.checkout_lock(repo):
        os.rename(old, new)  # (the git directory moves while its lock is held)
        where["dir"] = new
        assert not _free_at(moved_lock)
        ops.checkout_wait_until = time.monotonic() + 5  # (the old path waited all of it, then Busy)
        began = time.monotonic()
        with ops.checkout_lock(repo):  # nested: neither raises nor blocks
            assert not _free_at(moved_lock)
        assert time.monotonic() - began < 2
        assert not _free_at(moved_lock)  # (still the outer one's)
    assert _free_at(moved_lock) and not ops._checkout_locks


def test_round12_another_file_at_a_held_lock_path_is_taken(settings, tmp_path, docker_for, monkeypatch):
    """The held lock's directory moved away and a new git directory (a new
    lock file: another inode) is at the old path: it isn't held, so it is
    taken (the old path skipped it by its path), and released with the
    nested take; the moved one stays the outer take's."""
    old = tmp_path / "work" / "sub" / ".git"
    away = tmp_path / "work" / "away"
    old.mkdir(parents=True)
    ops, _lines = _ops(settings, docker_for())
    where = {"dir": old}
    _moving_lock_set(ops, monkeypatch, where)
    repo = types.SimpleNamespace(name="sub", path=str(tmp_path / "work" / "sub"))
    lock = checkoutlock.lock_path(str(old))
    with ops.checkout_lock(repo):
        os.rename(old, away)
        old.mkdir()  # a new git directory at the held path: its lock file is another inode
        with ops.checkout_lock(repo):
            assert not _free_at(lock)  # taken
            assert os.stat(lock).st_ino != os.stat(checkoutlock.lock_path(str(away))).st_ino
        assert _free_at(lock)  # released with the nested take
        assert not _free_at(checkoutlock.lock_path(str(away)))
    assert _free_at(checkoutlock.lock_path(str(away))) and not ops._checkout_locks


def test_round12_hold_yields_the_held_files_identity(tmp_path):
    with checkoutlock.hold(str(tmp_path), "x") as held:
        st = os.stat(held)
        assert held == checkoutlock.lock_path(str(tmp_path)) and held.identity == (st.st_dev, st.st_ino)
        assert checkoutlock.identity_at(held) == held.identity


def test_round12_the_docs_say_replicas_share_an_image_and_locks_are_known_by_file():
    docs = Path(__file__).resolve().parents[1] / "docs"
    how = " ".join((docs / "how-it-works.md").read_text().split())
    images = " ".join((docs / "registry-images.md").read_text().split())
    assert "A build checks every counted container of each service it records" in how
    assert "controllerd can't verify what runs and the build or pull fails" in how
    assert "one it holds already is recognized by the file (its device and inode), not only by its path" in how
    assert "as does a container counted for two services at once (can't verify)" in images


# -- review round 13 ---------------------------------------------------------------------------------
# 1. A dependency a build starts along is verified by the selected services'
#    rule (Ops.verified_images): every counted container (running and
#    completed) by its ID, all on one image; otherwise unrecorded, the build fails.
# 2. A read after `up` that can't be trusted (it failed, or two services
#    counted one container): the build records no service; every marker stands.

class _StartsWebAlong(FakeDocker):
    """web is stopped at discovery; `up --build app` starts it along: web_c
    runs, and web_c2 (a one-shot replica of it) completed during the `up`."""

    def up_build(self, services, log, cancel=None):
        code = super().up_build(services, log, cancel)
        self.running_map["web"] = ["web_c"]
        self.__dict__.setdefault("finished", {})["web"] = [("web_c2", 0)]
        return code


@pytest.mark.parametrize("same", [True, False])
def test_round13_a_dependency_started_along_has_every_counted_container_verified(same, settings, checkout,
                                                                                monkeypatch):
    """Finding 1: the old path checked web's running container only, so
    web_c2 (completed, on another image) never failed the build. Now its
    completed replica is verified too: different images, web unrecorded
    (its marker stands) and the build fails; the same image, recorded."""
    from controllerd.ops import AfterUp

    docker = _StartsWebAlong(services_of(checkout), running={"app": "app_c"}, deps={"app": ["web"]},
                             image_ids={"web_c2": "sha256:web_c" if same else "sha256:other"})
    ops, lines = _ops(settings, docker)

    def after_up(must_run=()):
        info = docker.container_info(["app_c", "web_c", "web_c2"])
        # As after_up gives it: the running read's IDs; the recount's ID and image.
        return AfterUp([], {"app": ["app_c"], "web": ["web_c"]}, {"web": ["web_c2"]}, "",
                       {"app": [("app_c", info["app_c"]["id"], "")],
                        "web": [("web_c", info["web_c"]["id"], ""),
                                ("web_c2", info["web_c2"]["id"], info["web_c2"]["image"])]})

    monkeypatch.setattr(ops, "after_up", after_up)
    ok = ops.build(ops.find("checkout"), ["app"])
    assert docker.builds == [["app"]]
    assert _built(settings)["app"]["image"] == "sha256:app_c"
    if same:
        assert ok is True, lines
        web = _built(settings)["web"]
        assert web["image"] == "sha256:web_c" and web["tree"] not in (engine.INCOMPLETE, engine.CHANGED_DURING_BUILD)
    else:
        assert ok is False
        assert ("After the restart, the containers of web run different images; can't tell which one the build "
                "made: not recorded, left marked incomplete") in lines, lines
        assert _built(settings)["web"]["tree"] == engine.INCOMPLETE  # unrecorded: the marker stands


def test_round13_a_dependency_started_along_whose_completed_replica_is_gone_fails_the_build(settings, checkout,
                                                                                           monkeypatch):
    """Finding 1, a counted completed container gone (no container has its
    ID) before it is verified: lost, as for a selected service."""
    from controllerd.ops import AfterUp

    docker = _StartsWebAlong(services_of(checkout), running={"app": "app_c"}, deps={"app": ["web"]})
    ops, lines = _ops(settings, docker)

    def after_up(must_run=()):
        info = docker.container_info(["app_c", "web_c"])
        return AfterUp([], {"app": ["app_c"], "web": ["web_c"]}, {"web": ["web_c2"]}, "",
                       {"app": [("app_c", info["app_c"]["id"], "")],
                        "web": [("web_c", info["web_c"]["id"], ""), ("web_c2", "f" * 64, "")]})

    monkeypatch.setattr(ops, "after_up", after_up)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert ("After the restart, can't check which image web ran: the container counted is gone (removed or "
            "replaced since); not verified, left marked incomplete") in lines, lines
    assert _built(settings)["web"]["tree"] == engine.INCOMPLETE


# -- focused review of round 13: one service's failed inspection hides nothing -----------------------

def test_round13f_a_failed_read_of_one_service_doesnt_hide_anothers_mixed_images(settings, checkout, monkeypatch):
    """The combined read discarded every result when one service's
    inspection failed, so a dependency on mixed images passed. Each service
    is now read on its own: the failed one is unverified, the other mixed."""
    from controllerd.dockerctl import DockerError
    from controllerd.ops import AfterUp

    ops, lines = _ops(settings, FakeDocker(services_of(checkout)))
    after = AfterUp([], {"a": ["a_1"], "b": ["b_1", "b_2"]}, {}, "",
                    {"a": [("a_1", "1" * 64, "")], "b": [("b_1", "2" * 64, ""), ("b_2", "3" * 64, "")]})

    def counted_images(_after, services):
        if services == ["a"]:
            raise DockerError("permission denied")
        return {"b": {"b_1": "sha256:one", "b_2": "sha256:two"}}, []

    monkeypatch.setattr(ops, "counted_images", counted_images)
    image_of, lost, mixed, unreadable = ops.verified_images(after, ["a", "b"])
    assert (image_of, lost, mixed, unreadable) == ({}, [], ["b"], ["a"])
    assert any(line.startswith("Can't inspect what a runs after the restart: permission denied") for line in lines)


def test_round13f_a_dependency_whose_inspection_fails_fails_the_build(settings, checkout, monkeypatch):
    """A started dependency whose counted containers can't be inspected
    isn't recorded (its marker stands), as before; it no longer hides
    another dependency's mixed images (the test above)."""
    from controllerd.dockerctl import DockerError
    from controllerd.ops import AfterUp

    docker = _StartsWebAlong(services_of(checkout), running={"app": "app_c"}, deps={"app": ["web"]})
    ops, lines = _ops(settings, docker)
    real = ops.counted_images

    def counted_images(after, services):
        if list(services) == ["web"]:
            raise DockerError("permission denied")
        return real(after, services)

    def after_up(must_run=()):
        info = docker.container_info(["app_c", "web_c"])
        return AfterUp([], {"app": ["app_c"], "web": ["web_c"]}, {}, "",
                       {"app": [("app_c", info["app_c"]["id"], "")], "web": [("web_c", info["web_c"]["id"], "")]})

    monkeypatch.setattr(ops, "counted_images", counted_images)
    monkeypatch.setattr(ops, "after_up", after_up)
    ops.build(ops.find("checkout"), ["app"])
    assert _built(settings)["app"]["image"] == "sha256:app_c"
    assert _built(settings)["web"]["tree"] == engine.INCOMPLETE


class _MigrationTakesAppsName(_SwapAfterRead, FakeDocker):
    """The reviewer's build sequence: web is a one-shot (a migration) app
    waits on with service_completed_successfully; it completes during the
    `up`. Right after the read that counted app's "app_c", app's container
    is removed and the migration's completed container has the name
    "app_c" (on its own image) when the one-shot recount reads it."""

    def up_build(self, services, log, cancel=None):
        code = super().up_build(services, log, cancel)
        self._armed = True
        return code

    def swap(self):
        self.running_map.pop("app", None)
        self.image_ids["app_c"] = "sha256:migration"
        self.finished = {"web": [("app_c", 0)]}


def test_round13_a_build_whose_read_after_up_cant_be_verified_records_nothing(settings, checkout):
    """Finding 2: the read after `up` can't be verified (app_c counted for
    both app and web). The old path fell back to the discovered container
    names and recorded app with the migration's image ("sha256:migration",
    read by name), replacing app's marker, while failing the build. Now no
    service of the build is recorded: both markers stand."""
    docker = _MigrationTakesAppsName(services_of(checkout), running={"app": "app_c", "web": "web_c"},
                                     deps={"app": ["web"]})
    docker.conditions = {"app": {"web": "service_completed_successfully"}}
    docker.exits = {"web": 0}
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app", "web"]) is False
    assert docker.one_shot_reads == [["web"]]  # the recount ran
    assert any(line.startswith("Can't verify what runs after the restart (container name app_c was counted for "
                               "both app and web)") for line in lines), lines
    built = _built(settings)
    assert built["app"]["tree"] == engine.INCOMPLETE and built["app"]["image"] == ""  # the marker stands
    assert built["web"]["tree"] == engine.INCOMPLETE and built["web"]["image"] == ""
    assert not any("ran to completion" in line for line in lines), lines
    assert not any("Built and restarted" in line for line in lines), lines  # (a read that can't be trusted)


def test_round13_a_build_whose_read_after_up_failed_records_nothing(settings, checkout, docker_for):
    """Finding 2, the read failing (here the one-shot recount): the old
    path recorded each service from its discovered container's name. Now
    every marker stands and the build fails with the plain message."""
    docker = _one_shot(docker_for)
    docker.one_shot_error = "docker ps failed: Cannot connect to the Docker daemon"
    ops, lines = _ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"]) is False
    assert any("Couldn't read what runs after the restart (docker ps failed" in line for line in lines), lines
    assert not any("Built and restarted" in line for line in lines), lines
    built = {n: r for n, r in (_built(settings) or {}).items() if r}
    assert "app" in built and all(r["tree"] == engine.INCOMPLETE for r in built.values()), built


def test_round13_the_docs_say_an_unverified_read_records_nothing():
    docs = Path(__file__).resolve().parents[1] / "docs"
    how = " ".join((docs / "how-it-works.md").read_text().split())
    assert ("When the read after `up` failed, or can't be verified, the build records no service at all: every "
            "build record it marked incomplete stays so") in how
    assert "The same goes for a stopped dependency the build started along" in how
