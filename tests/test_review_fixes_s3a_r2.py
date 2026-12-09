"""Stage 3a of issue #12, review round 2: one regression test per finding,
each failing on the code under review (42ab4f3) by its behaviour.

1. the last-line check before a compose command checks what that command
   acts on according to the compose config read then (a depends_on added
   during a long build), not just the names verified earlier;
2. (orphan removal: dropped in review round 3, when controllerd's `up`
   started passing --remove-orphans=false; see test_review_fixes_s3a_r3.py);
3. config_files labels compare canonically in both directions;
4. COMPOSE_FILE selects files only from the environment compose reads
   before it has chosen them (process environment, compose_dir/.env or
   explicit env files), never from a parent project directory's .env;
5. a failed read in the last-line check refuses before the command
   starts, and the build records come back.

Fake-backed only (FakeDocker, or a fake daemon behind procs.run)."""

from __future__ import annotations

import subprocess

import pytest
from conftest import FakeDocker
from test_compose_target_env import Daemon, container

from controllerd import composeenv, procs
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.ops import Ops
from controllerd.store import Store

INCOMPLETE = "build-incomplete"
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


# -- 1. the last-line check follows the config read right before the command ---------------

def test_the_last_check_covers_dependencies_added_since_the_first(tmp_path, monkeypatch):
    compose, top = _stack(tmp_path)
    d = Docker(compose, ComposeTarget("isolated", (), "stack", (str(top),)))
    daemon = Daemon(containers=[
        container("stack-app-1", "app", working_dir=compose, config_files=top),
        # db was started from elsewhere: `up app` must not recreate it.
        container("stack-db-1", "db", working_dir="/srv/old", config_files="/srv/old/c.yml"),
    ], services={"app": {"image": "x/app:1"}, "db": {"image": "postgres:16"}}).install(monkeypatch)
    calls = {
        "up --build": lambda: d.up_build(["app"], lambda _l: None),
        "build": lambda: d.build_no_cache(["app"], lambda _l: None),
        "up --no-deps": lambda: d.up_no_deps(["app"], lambda _l: None),
        "pull": lambda: d.pull(["app"], lambda _l: None),
    }
    refused = {}
    for what, call in calls.items():
        daemon.services = {"app": {"image": "x/app:1"}, "db": {"image": "postgres:16"}}
        d.verify_target(["app"])  # the caller's check: app's closure was app alone
        # During a long build the compose file gained app -> db (and a
        # service: build context on db).
        daemon.services = {"app": {"image": "x/app:1", "depends_on": {"db": {"condition": "service_started"}},
                                   "build": {"context": ".", "additional_contexts": {"base": "service:db"}}},
                           "db": {"image": "postgres:16"}}
        daemon.calls.clear()
        try:
            call()
        except TargetRefused as exc:
            refused[what] = str(exc)
        else:
            refused[what] = ""
            assert daemon.kinds()[-1] == "stream", what
    # up starts db along, build builds it as a context: both refuse, naming db.
    assert "stack-db-1" in refused["up --build"], refused
    assert "stack-db-1" in refused["build"], refused
    # --no-deps really passed (db isn't started) and pull (only app) still run.
    assert refused["pull"] == ""
    closure = getattr(__import__("controllerd.dockerctl", fromlist=["x"]), "command_closure", None)
    assert closure is not None
    assert closure(["up", "-d", "--no-deps", "--", "app"], ["app"], daemon.services) == {"app", "db"}  # context
    assert closure(["up", "-d", "--build", "--", "app"], ["app"],
                   {"app": {"depends_on": ["db"]}, "db": {"network_mode": "service:vpn"}}) == {"app", "db", "vpn"}
    assert closure(["pull", "--policy", "always", "--", "app"], ["app"], daemon.services) == {"app"}


# -- 3. canonical config_files in both directions --------------------------------------------

def test_config_files_label_through_a_symlink_matches_real_files(tmp_path, monkeypatch):
    compose, top = _stack(tmp_path)
    link = tmp_path / "stack-link"
    link.symlink_to(compose)
    d = Docker(compose, ComposeTarget("isolated", (), "stack", (str(top),)))
    Daemon(containers=[container("stack-app-1", "app", working_dir=link,
                                 config_files=link / "docker-compose.yml")]).install(monkeypatch)
    assert refusal(d, ["app"]) == ""  # started via /opt/stack-link, FILES names /opt/stack
    assert d._verified == frozenset({"app"})


# -- 4. which env files can select the compose files -----------------------------------------

def test_compose_file_is_taken_only_from_what_compose_reads_first(tmp_path, monkeypatch):
    stack = tmp_path / "stack"
    sub = stack / "sub"
    sub.mkdir(parents=True)
    (stack / "compose.yaml").write_text("services: {}\n")
    # The project directory's .env (read only after the parent search found
    # stack/compose.yaml): `config --environment` reports it, yet it never
    # selected the files.
    (stack / ".env").write_text("COMPOSE_FILE=compose.yaml\n")
    d = Docker(sub, ComposeTarget("inherit"))
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=stack, config_files="x")],
                    environment="COMPOSE_FILE=compose.yaml\n").install(monkeypatch)
    assert refusal(d, ["app"]) == ""
    assert d._verified == frozenset({"app"})
    # compose_dir's own .env is read first: it selects.
    (stack / "other").mkdir()
    (sub / ".env").write_text("COMPOSE_FILE=../other/c.yml\n")
    daemon.environment = "COMPOSE_FILE=../other/c.yml\n"
    with pytest.raises(TargetRefused, match="expected " + str((stack / "other").resolve())):
        d.verify_target(["app"])
    # ... unless COMPOSE_DISABLE_ENV_FILE (in compose's environment) turns it off.
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "1")
    assert refusal(d, ["app"]) == ""
    # Explicit env files (COMPOSE_ENV_FILES) are read instead of .env.
    monkeypatch.delenv("COMPOSE_DISABLE_ENV_FILE")
    (sub / "alt.env").write_text("COMPOSE_FILE=/srv/alt/c.yml\n")
    monkeypatch.setenv("COMPOSE_ENV_FILES", "alt.env")
    files = getattr(composeenv, "env_files", lambda *_a: None)(str(sub), {"COMPOSE_ENV_FILES": "alt.env,"})
    assert files == [str(sub / "alt.env")]
    with pytest.raises(TargetRefused, match="expected /srv/alt"):
        d.verify_target(["app"])


# -- 5. a failed read in the last-line check -------------------------------------------------

class FailingDaemon(Daemon):
    """Reads start failing (time out, or the job is cancelled) once failing is set."""

    failing = ""

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        cmd = list(cmd)
        if cmd[:1] != ["docker"]:  # git runs for real
            return REAL_RUN(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)
        # The label read, and (what the code under review read too) compose's environment.
        reads = cmd[:3] == ["docker", "ps", "-a"] or (
            cmd[:2] == ["docker", "compose"] and self.sub(cmd) == ["config", "--environment"])
        if self.failing and reads:
            self.calls.append(("run", cmd, cwd, env))
            if self.failing == "cancel":
                raise procs.Cancelled()
            return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {timeout}s")
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


class Guarded(FakeDocker):
    """FakeDocker for discovery; its checks and `up --build` go through a
    real Docker (its guard included) on the fake daemon."""

    def __init__(self, services, real, daemon, failing):
        super().__init__(services)
        self.real, self.daemon, self.failing = real, daemon, failing

    def verify_target(self, services, also=()):
        super().verify_target(services, also)
        self.real.verify_target(services, also)

    def up_build(self, services, log, cancel=None):
        self.daemon.failing = self.failing  # the reads fail from here on
        return self.real.up_build(services, log, cancel)

    @property
    def command_started(self):
        return getattr(self.real, "command_started", True)


@pytest.mark.parametrize("failing", ["timeout", "cancel"])
def test_a_failed_read_at_the_last_check_runs_nothing_and_keeps_the_records(failing, settings, checkout, monkeypatch):
    compose = settings.compose_dir
    compose.mkdir(parents=True, exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    daemon = FailingDaemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files="x")])
    daemon.install(monkeypatch)
    real = Docker(compose, ComposeTarget("inherit"))
    docker = Guarded({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}}, real, daemon, failing)
    store = Store(settings.data_dir)
    before = store.built()
    lines = []
    ops = Ops(settings, store, lines.append, docker=docker)
    with pytest.raises(BaseException) as exc:
        ops.build(ops.find("checkout"), ["app"])
    after = store.built()
    assert all((r or {}).get("tree") != INCOMPLETE for r in after.values()), after
    assert after == before
    assert "stream" not in daemon.kinds()  # up never started
    assert not any("stopped part-way" in text for _k, text in getattr(ops, "_done", [])), ops._done
    if failing == "cancel":
        assert isinstance(exc.value, procs.Cancelled), repr(exc.value)
    else:
        msg = str(exc.value)
        assert type(exc.value).__name__ == "TargetRefusal", repr(exc.value)
        assert "can't verify the Compose target" in msg and "timed out" in msg
        # Round 7: the incomplete markers were written (and put back) before
        # the last check refused, and every record write counts as a step.
        assert "nothing was changed" not in msg and "stopped part-way" not in msg
        assert ("Steps taken before this refusal: marked the build records of app as incomplete, then put them "
                "back (`docker compose up` never started); no checkout moved; nothing was pulled, built or "
                "recreated") in msg
