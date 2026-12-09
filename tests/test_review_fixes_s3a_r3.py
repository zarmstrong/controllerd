"""Stage 3a of issue #12, review round 3, each test failing on the code
under review (bc8442d) by its behaviour.

The owner's decision: controllerd never lets Compose remove orphan
containers. Every `docker compose up` it runs passes --remove-orphans=false
among the up options (docker/compose's removeOrphansFromEnv returns the
flag's value whenever the flag is given), so COMPOSE_REMOVE_ORPHANS, from
the environment or .env, does nothing, and the check of every container of
the project that mirrored orphan removal is gone:

1. every `up` argv carries --remove-orphans=false before "--", whatever
   COMPOSE_REMOVE_ORPHANS says, in both environment modes;
2. a container of a service no longer in the compose files, labelled for
   another directory and other files, doesn't refuse: `up` leaves it alone;
3. command_started means the compose process exists: a cancel between the
   last check and the start (or a Popen that fails) keeps the build
   records; once the process exists, the incomplete markers stay.

Fake-backed only (a fake daemon behind procs.run / procs.stream, FakeDocker,
and the real procs.stream with the compose Popen swapped for a harmless
`sleep`)."""

from __future__ import annotations

import subprocess

import pytest
from conftest import FakeDocker
from test_compose_target_env import Daemon, container

from controllerd import procs
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.ops import Ops
from controllerd.store import Store

INCOMPLETE = "build-incomplete"
NO_REMOVAL = "--remove-orphans=false"
REAL_POPEN = subprocess.Popen
REAL_STREAM = procs.stream
REAL_RUN = procs.run


def refusal(d, services):
    """verify_target's refusal text, "" when it passes."""
    try:
        d.verify_target(services)
    except TargetRefused as exc:
        return str(exc)
    return ""


def _stack(tmp_path):
    compose = tmp_path / "docker"
    compose.mkdir()
    top = compose / "docker-compose.yml"
    top.write_text("services: {}\n")
    return compose, top


def _docker(mode, compose, top):
    if mode == "inherit":
        return Docker(compose, ComposeTarget("inherit"))
    passthrough = ("COMPOSE_REMOVE_ORPHANS",) if mode == "isolated-passthrough" else ()
    return Docker(compose, ComposeTarget("isolated", passthrough, "stack", (str(top),)))


# -- 1. every `up` passes --remove-orphans=false -----------------------------------------------

@pytest.mark.parametrize("source", ["unset", "environment-true", "environment-false", "dotenv-true"])
@pytest.mark.parametrize("mode", ["inherit", "isolated", "isolated-passthrough"])
def test_every_up_passes_remove_orphans_false(mode, source, tmp_path, monkeypatch):
    compose, top = _stack(tmp_path)
    monkeypatch.delenv("COMPOSE_REMOVE_ORPHANS", raising=False)
    if source == "environment-true":
        monkeypatch.setenv("COMPOSE_REMOVE_ORPHANS", "1")
    elif source == "environment-false":
        monkeypatch.setenv("COMPOSE_REMOVE_ORPHANS", "false")
    elif source == "dotenv-true":
        (compose / ".env").write_text("COMPOSE_REMOVE_ORPHANS=true\n")
    d = _docker(mode, compose, top)
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files=top),
                                container("stack-web-1", "web", working_dir=compose, config_files=top)],
                    services={"app": {"image": "x/app:1"}, "web": {"image": "x/web:1"}}).install(monkeypatch)
    d.verify_target(["app", "web"])
    d.up_no_deps(["app"], lambda _l: None)
    d.up_no_deps(["app", "web"], lambda _l: None, scales={"web": 2})
    d.up_build(["web"], lambda _l: None)
    ups = [argv for _k, argv, _cwd, _env in daemon.calls
           if argv[:2] == ["docker", "compose"] and Daemon.sub(argv)[:1] == ["up"]]
    assert len(ups) == 3, daemon.calls
    for argv in ups:
        assert NO_REMOVAL in argv, argv
        up, flag, end = argv.index("up"), argv.index(NO_REMOVAL), argv.index("--")
        assert up < flag < end, argv  # an up option, never a service name
        assert not any(a.startswith("--remove-orphans") for a in argv if a != NO_REMOVAL), argv
    # The isolated allowlist no longer carries COMPOSE_REMOVE_ORPHANS (it
    # would do nothing); a pass-through of it still can't turn removal on.
    if mode == "isolated":
        assert "COMPOSE_REMOVE_ORPHANS" not in d.env()


# -- 2. a foreign container of a service no longer in the config isn't touched -------------------

@pytest.mark.parametrize("source", ["environment", "dotenv"])
def test_a_foreign_container_of_a_removed_service_does_not_refuse(source, tmp_path, monkeypatch):
    compose, top = _stack(tmp_path)
    if source == "environment":
        monkeypatch.setenv("COMPOSE_REMOVE_ORPHANS", "True")
        d = Docker(compose, ComposeTarget("isolated", ("COMPOSE_REMOVE_ORPHANS",), "stack", (str(top),)))
    else:
        (compose / ".env").write_text("COMPOSE_REMOVE_ORPHANS=1\n")
        d = Docker(compose, ComposeTarget("isolated", (), "stack", (str(top),)))
    daemon = Daemon(containers=[
        container("stack-app-1", "app", working_dir=compose, config_files=top),
        # Same project, a service no longer in the compose files, started from
        # another directory with other files: up --remove-orphans would delete it.
        container("stack-legacy-1", "legacy", working_dir="/srv/other", config_files="/srv/other/c.yml"),
        # A finished `docker compose run` from elsewhere: skipped, as every one-off.
        {**container("stack-app-run-1", "app", working_dir="/srv/other", config_files="/srv/other/c.yml",
                     oneoff="True"), "State": {"Status": "exited"}},
    ]).install(monkeypatch)
    assert refusal(d, ["app"]) == ""
    # The guard right before each `up` lets it through too, and the command
    # names app alone and never removes orphans.
    d.up_no_deps(["app"], lambda _l: None)
    d.up_build(["app"], lambda _l: None)
    streamed = [argv for kind, argv, _cwd, _env in daemon.calls if kind == "stream"]
    assert len(streamed) == 2, daemon.calls
    for argv in streamed:
        assert argv[argv.index("--") + 1:] == ["app"] and NO_REMOVAL in argv, argv


# -- 3. command_started means the compose process exists ------------------------------------------

class GitDaemon(Daemon):
    """The fake daemon; git runs for real."""

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        if list(cmd)[:1] != ["docker"]:
            return REAL_RUN(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


class Guarded(FakeDocker):
    """FakeDocker for discovery; its checks and `up --build` go through a
    real Docker (its guard and the real procs.stream) on the fake daemon."""

    def __init__(self, services, real):
        super().__init__(services)
        self.real = real

    def verify_target(self, services, also=()):
        super().verify_target(services, also)
        self.real.verify_target(services, also)

    def up_build(self, services, log, cancel=None):
        return self.real.up_build(services, log, cancel)

    @property
    def command_started(self):
        return getattr(self.real, "command_started", True)


def _build_setup(settings, checkout, monkeypatch, on_popen):
    """An Ops whose `up --build` runs through the real procs.stream; the
    compose Popen is replaced by on_popen(ops, args, kwargs) -> process."""
    compose = settings.compose_dir
    compose.mkdir(parents=True, exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    daemon = GitDaemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files="x")])
    daemon.install(monkeypatch)
    monkeypatch.setattr(procs, "stream", REAL_STREAM)  # the real one, not the daemon's
    popens = []
    holder = {}

    def popen(args, *a, **kw):
        if list(args)[:2] == ["docker", "compose"]:
            popens.append(list(args))
            return on_popen(holder["ops"], args, kw)
        return REAL_POPEN(args, *a, **kw)  # git runs for real

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    real = Docker(compose, ComposeTarget("inherit"))
    docker = Guarded({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}}, real)
    store = Store(settings.data_dir)
    lines = []
    ops = Ops(settings, store, lines.append, docker=docker)
    holder["ops"] = ops
    return ops, store, popens, lines


@pytest.mark.parametrize("how", ["cancel", "popen-fails"])
def test_no_compose_process_keeps_the_records(how, settings, checkout, monkeypatch):
    def popen(_ops, args, _kw):
        if how == "cancel":
            raise AssertionError(f"compose started: {args}")
        raise FileNotFoundError(2, "No such file or directory", "docker")

    ops, store, popens, lines = _build_setup(settings, checkout, monkeypatch, popen)
    before = store.built()

    def log(line):
        lines.append(line)
        if how == "cancel" and line.startswith("$ cd ") and " up " in line:
            ops.cancel.cancel()  # the guard passed; compose isn't started yet

    ops.log = log
    with pytest.raises((procs.Cancelled, FileNotFoundError)):
        ops.build(ops.find("checkout"), ["app"])
    assert any(" up " in line for line in lines if line.startswith("$ cd "))  # it got past the guard
    # and no compose process exists: never asked for, or its Popen failed.
    assert len(popens) == (0 if how == "cancel" else 1), popens
    after = store.built()
    assert all((r or {}).get("tree") != INCOMPLETE for r in after.values()), after
    assert after == before
    assert not any("stopped part-way" in text for _k, text in ops._done), ops._done


def _sleeper(kw):
    return REAL_POPEN(["sh", "-c", "exec sleep 30"], **kw)


@pytest.mark.parametrize("how", ["cancel", "signal"])
def test_once_the_process_exists_the_markers_stay(how, settings, checkout, monkeypatch):
    def started(ops, args, kw):
        proc = _sleeper(kw)
        if how == "cancel":
            ops.cancel.cancel()  # right after Popen, before stream attaches it
        else:
            # SIGINT right after Popen: deferred until the start is complete.
            procs.deliver(KeyboardInterrupt())
        return proc

    ops, store, popens, _lines = _build_setup(settings, checkout, monkeypatch, started)
    with pytest.raises((procs.Cancelled, KeyboardInterrupt)):
        ops.build(ops.find("checkout"), ["app"])
    assert len(popens) == 1
    assert ops.docker.command_started is True
    assert store.built()["app"]["tree"] == INCOMPLETE
    assert any("stopped part-way" in text for _k, text in ops._done), ops._done
