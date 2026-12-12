"""Stage 3c of issue #12, review round 3.

A. the binding is compared again, fresh, right before an action's compose
   build/up/pull and before the self-update hand-off: an update's or
   switch's merge that changes the selection (an include added) refuses
   that step, naming the differences, with nothing built or started;
B. every docker/compose command controllerd runs gets
   COMPOSE_EXPERIMENTAL_GIT_REMOTE=false and COMPOSE_EXPERIMENTAL_OCI_REMOTE=false
   (both modes, over inherited and passed-through values), so Compose's
   remote loaders never fetch; their refusal reads "can't verify: the compose
   files use a remote reference, which controllerd can't bind"; the
   blocked-check messages say what is true (no repo read; nothing saved);
C. a CLI action that did nothing because the binding refused it, or was a
   blocked check (`update --dry-run`), writes nothing to the data directory
   (no notified.json write); console action jobs likewise.

(B's and C's read-only checks were rewritten for the owner's "narrow blocked
checks" decision on issue #12: a check that doesn't match reads no repo.)

Real git on temporary repos; FakeDocker and the fake daemon behind procs.run;
no real docker."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, adopt_fixture, git
from test_compose_target_env import Daemon
from test_images import OLD, ImageDocker, details
from test_target_binding import Target, listing, run_cli, services_of, show_digest

from controllerd import binding, composeenv, engine, procs
from controllerd.dockerctl import Docker, DockerError
from controllerd.ops import CheckBlocked, Ops, TargetRefusal
from controllerd.store import Store

GIT_REMOTE, OCI_REMOTE = "COMPOSE_EXPERIMENTAL_GIT_REMOTE", "COMPOSE_EXPERIMENTAL_OCI_REMOTE"
REMOTE = "can't verify: the compose files use a remote reference, which controllerd can't bind"


# -- A: the binding again, right before compose -------------------------------------------------

def _compose_in_repo(pristine_settings, upstream, tmp_path, services=None, in_container=False, branch=""):
    """A stack whose top-level compose file is tracked in the managed repo
    (the compose directory is the checkout), adopted as it is."""
    upstream.push("docker-compose.yml", "services: {}\n")
    checkout = upstream.clone(tmp_path / "checkout")
    if branch:
        git(checkout, "switch", "-q", "-c", branch)
    s = dataclasses.replace(pristine_settings, compose_dir=checkout, in_container=in_container)
    docker = FakeDocker(services or services_of(checkout))
    adopt_fixture(s, docker)
    return s, checkout, docker


def _add_an_include(upstream) -> None:
    """Upstream adds an include to the bound top-level file (a selection
    change) and changes the app's build inputs (so an update builds)."""
    upstream.push("extra.yml", "services: {}\n")
    upstream.push("docker-compose.yml", "include:\n  - extra.yml\nservices: {}\n")
    upstream.push("app/x.txt", "new\n")


def _assert_refused_after_the_merge(exc, checkout, docker, built_before, store):
    msg = str(exc.value)
    # Review round 5: checked right after the merge or switch (whether or
    # not a build follows), no longer first right before Compose.
    assert "checked again right after its git step" in msg and "doesn't match its binding" in msg
    assert f"{checkout / 'extra.yml'} is now read for includes" in msg  # names the difference
    assert "git change was already applied" in msg and "nothing was built or started" in msg
    assert "controllerd adopt --show" in msg and "then build" in msg
    assert git(checkout, "rev-parse", "HEAD") == git(checkout, "rev-parse", "refs/remotes/origin/main")  # merged
    assert docker.builds == [] and docker.no_cache_builds == [] and docker.detached == []
    assert not getattr(docker, "probed", [])  # not even the helper's environment probe
    assert store.built() == built_before  # no incomplete marker left, no record


def test_r3_a_an_update_whose_merge_adds_an_include_refuses_before_compose(pristine_settings, upstream, tmp_path):
    """Old: the gate's cached "matched" let the update build the merged commit."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    _add_an_include(upstream)
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    built = store.built()
    with pytest.raises(TargetRefusal) as exc:
        ops.update(ops.find(str(checkout)))
    _assert_refused_after_the_merge(exc, checkout, docker, built, store)
    assert exc.value.changed and ops.attempted()  # the merge ran: the after-action refresh follows


def test_r3_a_update_all_reports_it_as_a_failure(pristine_settings, upstream, tmp_path):
    """The console's update all: the repo is skipped with the refusal (a
    failed result), nothing built. Old: built."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    _add_an_include(upstream)
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    results = ops.update_all()
    assert len(results) == 1
    assert results[0][1].startswith("skipped: ") and "nothing was built or started" in results[0][1]
    assert docker.builds == []


def test_r3_a_a_switch_whose_branch_adds_an_include_refuses_before_compose(pristine_settings, upstream, tmp_path):
    """build after switch. Old: built."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path, branch="feature")
    _add_an_include(upstream)
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    built = store.built()
    with pytest.raises(TargetRefusal) as exc:
        ops.switch(ops.find(str(checkout)))
    assert git(checkout, "branch", "--show-current") == "main"  # the switch ran
    _assert_refused_after_the_merge(exc, checkout, docker, built, store)


@pytest.mark.parametrize("deferred", [False, True])
def test_r3_a_the_self_update_hand_off_refuses_after_such_a_merge(deferred, pristine_settings, upstream, tmp_path):
    """The console's own rebuild (launched now, or deferred to the end of an
    update all / CLI update). Old: the helper was launched (docker run)."""
    services = {"controllerd": {"context": str(tmp_path / "checkout" / "app"), "dockerfile": "Dockerfile"}}
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path, services=services, in_container=True)
    _add_an_include(upstream)
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    ops.defer_self_update = deferred
    built = store.built()
    logs = sorted(p.name for p in Path(store.logs).iterdir())
    with pytest.raises(TargetRefusal) as exc:
        ops.update(ops.find(str(checkout)))
        assert deferred  # queued: refused when it is handed off
        ops.run_deferred_self_update()
    _assert_refused_after_the_merge(exc, checkout, docker, built, store)
    assert sorted(p.name for p in Path(store.logs).iterdir()) == logs  # no helper log created


def test_r3_a_a_merge_that_leaves_the_selection_alone_still_builds(pristine_settings, upstream, tmp_path):
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    upstream.push("app/x.txt", "new\n")
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    assert ops.update(ops.find(str(checkout))) is True
    assert docker.builds == [["app"]]


def test_r3_a_a_build_rereads_the_target_right_before_compose(pristine_settings, upstream, tmp_path):
    """A plain build: the binding read fresh (not the gate's cached verdict)
    right before compose. Old: one read, at the gate."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    reads = []
    real = docker.binding_facts
    docker.binding_facts = lambda: (reads.append(1), real())[1]
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    assert ops.build(ops.find(str(checkout)), ["app"]) is True
    assert len(reads) == 2 and docker.builds == [["app"]]


def test_r3_a_a_pull_refuses_when_the_target_changed_since_the_gate(settings):
    """pull_images: the binding again right before `docker compose pull`.
    Old: pulled and recreated."""
    run = {"a_c": details("sha256:m", "mariadb", OLD)}

    class Moving(ImageDocker):
        calls = 0

        def binding_facts(self):
            Moving.calls += 1
            facts = super().binding_facts()
            if Moving.calls > 1:  # after the gate: another project
                facts["project"] = "other"
            return facts

    docker = Moving({"a": "mariadb:10.11"}, run)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.pull_images("mariadb:10.11")
    msg = str(exc.value)
    assert "not pulling" in msg and "project: bound stack, now other" in msg and "nothing was built or started" in msg
    assert docker.pulls == [] and docker.ups == []


def test_r3_a_the_readme_states_the_cost():
    # The section moved to docs/target-binding.md (docs pass, PR #42).
    text = (Path(__file__).resolve().parents[1] / "docs" / "target-binding.md").read_text()
    assert "**Checked again before Compose acts.**" in text and "about 5 s" in text


# -- B: Compose's remote loaders off ------------------------------------------------------------

@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_r3_b_the_compose_environment_turns_the_remote_loaders_off(mode, tmp_path, monkeypatch):
    """Over the process environment and pass-through names. Old: inherit
    passed "true" on; isolated left them unset (Compose's default: on)."""
    monkeypatch.setenv(GIT_REMOTE, "true")
    monkeypatch.setenv(OCI_REMOTE, "1")
    env = composeenv.environment(mode, [GIT_REMOTE, OCI_REMOTE], compose_dir=str(tmp_path))
    assert (env.get(GIT_REMOTE), env.get(OCI_REMOTE)) == ("false", "false")
    # The helper's environment, as the console computes it from its probe (source=).
    probed = {"PATH": "/usr/bin", GIT_REMOTE: "true", OCI_REMOTE: "true"}
    env = composeenv.environment(mode, [GIT_REMOTE, OCI_REMOTE], probed, compose_dir=str(tmp_path))
    assert (env.get(GIT_REMOTE), env.get(OCI_REMOTE)) == ("false", "false")
    monkeypatch.delenv(GIT_REMOTE)
    monkeypatch.delenv(OCI_REMOTE)
    env = composeenv.environment(mode, compose_dir=str(tmp_path))
    assert (env.get(GIT_REMOTE), env.get(OCI_REMOTE)) == ("false", "false")


@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_r3_b_every_docker_command_gets_them(mode, settings, monkeypatch):
    """Through the fake daemon: the binding's reads, the label checks and the
    compose actions. Old: "true" (inherit) or unset (isolated)."""
    monkeypatch.setenv(GIT_REMOTE, "true")
    monkeypatch.setenv(OCI_REMOTE, "true")
    s = settings
    if mode == "isolated":
        top = Path(s.compose_dir) / "docker-compose.yml"
        s = dataclasses.replace(s, compose_env_mode="isolated", compose_files=[str(top)],
                                compose_env_passthrough=[GIT_REMOTE, OCI_REMOTE])
    daemon = Daemon().install(monkeypatch)
    docker = Docker.from_settings(s)
    docker.binding_facts()
    docker.compose_services()
    docker.verify_target(["app"])
    docker.up_build(["app"], lambda _l: None)
    docker.pull(["app"], lambda _l: None)
    assert {"run", "stream"} <= set(daemon.kinds())
    for _kind, cmd, _cwd, env in daemon.calls:
        assert env is not None and (env.get(GIT_REMOTE), env.get(OCI_REMOTE)) == ("false", "false"), cmd


class RemoteDaemon(Daemon):
    """Compose refusing a remote include because its loader is off (the
    message docker/compose v5.8.0 prints, pkg/remote/git.go / oci.go)."""

    def __init__(self, kind, **kw):
        super().__init__(**kw)
        self.kind = kind
        self.refuse = False

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        cmd = list(cmd)
        if self.refuse and cmd[:2] == ["docker", "compose"] and self.sub(cmd)[:1] in (["config"], ["ps"]):
            self.calls.append(("run", cmd, cwd, env))
            name = {"git": GIT_REMOTE, "OCI": OCI_REMOTE}[self.kind]
            return subprocess.CompletedProcess(
                cmd, 15, "", f"time=x level=warning msg=\"...\"\n{self.kind} remote resource is disabled by \"{name}\"\n")
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


@pytest.mark.parametrize("kind", ["git", "OCI"])
def test_r3_b_the_refusal_reads_as_a_remote_reference(kind, settings, monkeypatch):
    """Old: "docker compose config failed: git remote resource is disabled ..."."""
    daemon = RemoteDaemon(kind).install(monkeypatch)
    docker = Docker.from_settings(settings)
    store = Store(settings.data_dir)
    daemon.refuse = True
    for call in (docker.compose_services, docker.compose_env, docker.service_env_files, docker.running,
                 docker.binding_facts, lambda: docker.verify_target(["app"])):
        with pytest.raises(DockerError) as exc:
            call()
        assert REMOTE in str(exc.value) and kind in str(exc.value)
    verdict = binding.evaluate(settings, store, docker)
    assert verdict.state == binding.UNVERIFIED and REMOTE in verdict.reason
    with pytest.raises(TargetRefusal) as exc:
        Ops(settings, store, lambda _l: None, docker=docker).target_gate(action=True)
    assert REMOTE in str(exc.value)
    with pytest.raises(DockerError) as exc:  # adopt --show's read
        binding.plan(settings, store, docker)
    assert REMOTE in str(exc.value)


@pytest.fixture
def cli_compose(monkeypatch):
    data = Path(os.environ["CONTROLLERD_DATA_DIR"])
    compose = Path(os.environ["CONTROLLERD_COMPOSE_DIR"])
    compose.mkdir(exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    return data


def test_r3_b_the_cli_reports_it_for_adopt_show_and_checks(cli_compose, monkeypatch, capsys):
    daemon = RemoteDaemon("git").install(monkeypatch)
    daemon.refuse = True
    code, _out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and REMOTE in err
    # A fresh data directory's check is blocked before any compose read
    # (the owner's "narrow blocked checks" decision, issue #12).
    code, _out, err = run_cli(capsys, "check")
    assert code == 1 and "check blocked: the Compose target isn't adopted" in err


def test_r3_b_blocked_check_messages_say_what_is_true(cli_compose, monkeypatch, capsys, pristine_settings):
    """Old: "nothing was fetched or saved" (Compose and Docker are read).
    Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    a blocked check says no repo was read and nothing saved."""
    Target(monkeypatch)
    code, _out, err = run_cli(capsys, "check")
    assert code == 1 and "No repo was read and no check result was saved" in err
    assert "nothing was fetched" not in err
    Path(pristine_settings.compose_dir).mkdir()
    (Path(pristine_settings.compose_dir) / "docker-compose.yml").write_text("services: {}\n")
    lines = []
    with pytest.raises(CheckBlocked, match="No repo was read and no check result was saved"):
        Ops(pristine_settings, Store(pristine_settings.data_dir), lines.append, docker=FakeDocker({})).check()
    assert lines == []
    banner = (Path(engine.__file__).parent / "templates" / "_summary.html").read_text()
    assert "checks read no repo and save no check results" in banner and "without a git fetch" not in banner


# -- C: nothing written when the binding refused, or the check was blocked ------------------------

NOTIFIED = json.dumps({"__snapshot_started_at__": 1.0, "/somewhere": "update:abc"}).encode()


@pytest.fixture
def cli_stack(cli_compose, monkeypatch, upstream):
    """The CLI's settings with a managed repo under the repo root and a
    FakeDocker target; returns (data dir, checkout)."""
    checkout = upstream.clone(Path(os.environ["CONTROLLERD_REPO_ROOT"]) / "stack")
    Target(monkeypatch, FakeDocker(services_of(checkout), image_only=["db"]))
    upstream.push("app/x.txt", "new\n")  # an update waiting
    return cli_compose, checkout


def _notified(data: Path) -> None:
    path = data / "notified.json"
    path.write_bytes(NOTIFIED)
    path.chmod(0o600)


@pytest.mark.parametrize("state", ["no binding yet", "undone, with a snapshot"])
@pytest.mark.parametrize("args, code", [
    (["update", "--dry-run"], 1),  # blocked (was read-only, exit 0)
    (["update", "--no-prompt"], 1),
    (["build", "stack"], 1),
    (["switch", "stack", "--yes"], 1),
    (["pull", "db", "--yes"], 1),
])
def test_r3_c_cli_actions_write_nothing_while_the_target_isnt_adopted(state, args, code, cli_stack, capsys):
    """Old: `update --dry-run` (read-only, exit 0) went on to _after_action,
    which rewrote notified.json (notify.outdate, or forget_resolved without a
    snapshot) and created its lock. (The refused actions already wrote
    nothing: guards.)"""
    data, checkout = cli_stack
    if state.startswith("undone"):
        digest, _ = show_digest(capsys)
        assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0
        assert run_cli(capsys, "check")[0] == 0  # matched: a snapshot saved
        digest, _ = show_digest(capsys, "--undo")
        assert run_cli(capsys, "adopt", "--undo", "--confirm", digest)[0] == 0
        assert (data / "snapshot.json").exists()
    _notified(data)
    run_cli(capsys, "status", "--no-fetch")  # the run lock's file, as any earlier command leaves it
    before = listing(data)
    head = git(checkout, "rev-parse", "HEAD")
    got, out, err = run_cli(capsys, *args)
    assert got == code, out + err
    assert listing(data) == before  # bytes, modes, inodes, mtimes: nothing written
    assert git(checkout, "rev-parse", "HEAD") == head
    assert (data / "notified.json").read_bytes() == NOTIFIED


def test_r3_c_a_matched_dry_run_still_outdates_older_checks(cli_stack, capsys):
    """Unchanged for a run that acted (a matched check fetched and saved)."""
    data, _checkout = cli_stack
    digest, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0
    _notified(data)
    assert run_cli(capsys, "update", "--dry-run")[0] == 0
    assert json.loads((data / "notified.json").read_bytes())["__snapshot_started_at__"] > 1.0


def test_r3_c_console_action_jobs_write_nothing_while_the_target_isnt_adopted(pristine_settings, checkout, upstream):
    """Guards (the console already skipped its refresh on a refusal)."""
    from controllerd import web

    s = pristine_settings
    Path(s.compose_dir).mkdir()
    (Path(s.compose_dir) / "docker-compose.yml").write_text("services: {}\n")
    docker = FakeDocker(services_of(checkout), image_only=["db"])
    upstream.push("app/x.txt", "new\n")
    console = web.Console(s, ops_factory=lambda ctx: Ops(s, Store(s.data_dir), ctx.log, docker=docker,
                                                         cancel=ctx.cancel))
    _notified(Path(s.data_dir))
    with Store(s.data_dir).run_lock():
        pass
    before = listing(Path(s.data_dir))
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    for fn in (console.job_repo("update", str(checkout)), console.job_repo("build", str(checkout)),
               console.job_repo("switch", str(checkout)), console.job_update_all, console.job_image("db")):
        with Store(s.data_dir).run_lock():
            with pytest.raises(TargetRefusal, match="isn't adopted"):
                fn(ctx)
    assert listing(Path(s.data_dir)) == before
    assert docker.builds == [] and docker.detached == []
