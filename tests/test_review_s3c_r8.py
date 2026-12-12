"""Stage 3c of issue #12, review round 8.

A. Docker._stream: the binding's last re-check (before_start) comes after
   the command's log line (and its environment), right before the process
   starts: nothing that can block sits between the two.
B. the self-update hand-off prunes old helper logs only once the launch was
   attempted: a hand-off refused by its last re-check removes no log.
C. a target-binding.json (or instance.json) over what controllerd reads back
   is a damaged binding (status, status --json, adopt --show, a console
   check's banner), not a storage error that escapes the verdict.
D. the CLI's interactive switches after `update` builds: a refusal for a
   switched repo describes that repo's steps only (begin_repo).
E. a console repo job compares the target before discovery: a Compose or
   Docker failure is the "unverified" verdict, which the banner shows.

Real git on temporary repos; FakeDocker; no real docker."""

from __future__ import annotations

import dataclasses
import json
import os
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, adopt_fixture, git
from test_review_s3c_r3 import _compose_in_repo
from test_review_s3c_r5 import _include_only
from test_target_binding import cli_env  # noqa: F401 - the fixture
from test_target_binding import Target, run_cli, show_digest

from controllerd import binding, dockerctl, procs, web
from controllerd.dockerctl import DockerError
from controllerd.ops import SELF_UPDATE_LOGS, CheckBlocked, Ops, TargetRefusal
from controllerd.store import READ_LIMIT, Store


# -- A: the last re-check right before the process starts -------------------------------------------

def test_r8_a_the_log_line_comes_before_the_last_recheck(tmp_path, monkeypatch):
    """Old: before_start, then the log line (a write that can block), then
    the process."""
    events: list = []
    docker = dockerctl.Docker(tmp_path)  # no target: no guard reads
    monkeypatch.setattr(docker, "env", lambda: (events.append(("env",)), {})[1])
    docker.before_start = lambda: events.append(("before_start",))

    def stream(cmd, log, cwd=None, cancel=None, env=None, on_start=None):
        events.append(("start",))
        on_start()
        return 0

    monkeypatch.setattr(procs, "stream", stream)
    assert docker.up_build(["app"], lambda line: events.append(("log", line))) == 0
    assert [e[0] for e in events] == ["log", "env", "before_start", "start"], events
    assert events[0][1].startswith("$ cd ") and docker.command_started


def test_r8_a_a_refusal_there_starts_nothing(tmp_path, monkeypatch):
    docker = dockerctl.Docker(tmp_path)
    started: list = []
    monkeypatch.setattr(procs, "stream", lambda *a, **k: started.append(1) or 0)

    def refuse():
        raise TargetRefusal("refused")

    docker.before_start = refuse
    with pytest.raises(TargetRefusal):
        docker.pull(["app"], lambda _l: None)
    assert started == [] and not docker.command_started


# -- B: a refused hand-off removes no old log ---------------------------------------------------------

def _old_logs(store: Store, n: int) -> dict:
    logs = Path(store.logs)
    logs.mkdir(exist_ok=True)
    for i in range(n):
        p = logs / f"self-update-20240101-0000{i:02d}-aaaaaa.log"
        p.write_bytes(f"log {i}\n".encode())
        os.chmod(p, 0o600)
    return {p.name: p.read_bytes() for p in logs.glob("self-update-*.log")}


def _console_only(pristine_settings, upstream, tmp_path):
    services = {"controllerd": {"context": str(tmp_path / "checkout" / "app"), "dockerfile": "Dockerfile"}}
    return _compose_in_repo(pristine_settings, upstream, tmp_path, services=services, in_container=True)


def test_r8_b_a_handoff_refused_after_the_probe_removes_no_log(pristine_settings, upstream, tmp_path):
    """Ten self-update logs; the target changes during the helper's
    environment probe. Old: the oldest log was pruned before the last
    re-check refused (the message said nothing changed)."""
    s, checkout, docker = _console_only(pristine_settings, upstream, tmp_path)
    real_probe = docker.probe_env

    def probe(args):
        docker.facts = {"project": "other"}  # the target changes during the probe
        return real_probe(args)

    docker.probe_env = probe
    store = Store(s.data_dir)
    before = _old_logs(store, SELF_UPDATE_LOGS)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal, match="not handing off the console's rebuild") as exc:
        ops.build(ops.find(str(checkout)))
    assert docker.detached == [] and "nothing was built or started" in str(exc.value)
    after = {p.name: p.read_bytes() for p in Path(store.logs).glob("self-update-*.log")}
    assert after == before  # all ten, byte for byte; no new log left


def test_r8_b_a_launched_handoff_keeps_the_bound(pristine_settings, upstream, tmp_path):
    """As before: once launched, SELF_UPDATE_LOGS logs, the new one among them."""
    s, checkout, docker = _console_only(pristine_settings, upstream, tmp_path)
    store = Store(s.data_dir)
    before = _old_logs(store, SELF_UPDATE_LOGS + 2)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    assert ops.build(ops.find(str(checkout)))
    assert len(docker.detached) == 1
    names = sorted(p.name for p in Path(store.logs).glob("self-update-*.log"))
    assert len(names) == SELF_UPDATE_LOGS
    new = [n for n in names if n not in before]
    assert len(new) == 1 and sorted(before)[-(SELF_UPDATE_LOGS - 1):] == [n for n in names if n in before]


# -- C: an oversized binding is damaged ---------------------------------------------------------------

def _oversize(path: Path) -> int:
    size = READ_LIMIT + 10
    path.write_bytes(b" " * size)
    os.chmod(path, 0o600)
    return size


def _adopted_cli(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    digest, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0


def test_r8_c_an_oversized_binding_through_the_cli(cli_env, monkeypatch, capsys):
    """Old: the store's StorageError escaped the verdict (exit 2, no
    target/error JSON)."""
    _adopted_cli(cli_env, monkeypatch, capsys)
    size = _oversize(cli_env / binding.BINDING)
    why = f"{binding.BINDING} in the data directory is damaged: it is {size} bytes, over the {READ_LIMIT} bytes"
    code, out, err = run_cli(capsys, "status", "--no-fetch")
    assert code == 1 and "Traceback" not in out + err
    assert "check blocked: the Compose target can't be compared with its binding" in err and why in err
    code, out, err = run_cli(capsys, "status", "--json", "--no-fetch")
    assert code == 1
    doc = json.loads(out)
    assert doc["target"]["state"] == binding.DAMAGED and why in doc["target"]["reason"] and why in doc["error"]
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "Digest:" not in out
    assert why in err and "move it aside (it is never deleted)" in err
    code, _out, err = run_cli(capsys, "build", "stack")
    assert code == 1 and "can't be compared with its binding" in err
    # As for any damaged binding: moved aside, it can be adopted again.
    (cli_env / binding.BINDING).rename(cli_env / "target-binding.json.bad")
    digest, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0


def test_r8_c_an_oversized_instance_marker_is_damaged(cli_env, monkeypatch, capsys):
    _adopted_cli(cli_env, monkeypatch, capsys)
    size = _oversize(cli_env / binding.INSTANCE)
    code, out, err = run_cli(capsys, "status", "--json", "--no-fetch")
    assert code == 1
    doc = json.loads(out)
    assert doc["target"]["state"] == binding.DAMAGED
    assert f"{binding.INSTANCE} in the data directory is damaged: it is {size} bytes" in doc["target"]["reason"]
    code, _out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and f"{binding.INSTANCE} in the data directory is damaged" in err


def test_r8_c_other_storage_refusals_stay_as_they_were(cli_env, monkeypatch, capsys):
    """A link is still the storage check's refusal (not "damaged")."""
    _adopted_cli(cli_env, monkeypatch, capsys)
    real = cli_env / binding.BINDING
    real.rename(cli_env / "elsewhere.json")
    real.symlink_to(cli_env / "elsewhere.json")
    code, out, err = run_cli(capsys, "status", "--no-fetch")
    assert code == 2 and "damaged" not in out + err and "link" in err


def _console(s, docker):
    return web.Console(s, ops_factory=lambda ctx: Ops(s, Store(s.data_dir), ctx.log, docker=docker,
                                                      cancel=ctx.cancel))


def _ctx():
    return types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)


def test_r8_c_a_console_check_shows_it_as_damaged(settings, checkout):
    """Old: the check failed with the StorageError and the banner kept its
    previous verdict."""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = _console(settings, docker)
    with Store(settings.data_dir).run_lock():
        console.job_check(_ctx())
    assert console.target["state"] == binding.MATCHED
    size = _oversize(Path(settings.data_dir) / binding.BINDING)
    with Store(settings.data_dir).run_lock():
        with pytest.raises(CheckBlocked, match="check blocked: the Compose target can't be compared with its"):
            console.job_check(_ctx())
    assert console.target["state"] == binding.DAMAGED and f"it is {size} bytes" in console.target["reason"]
    assert "can't be compared with its binding" in console.target_refusal()


# -- D: the interactive switches describe their own repo ---------------------------------------------

@pytest.fixture
def build_then_switch(pristine_settings, tmp_path):
    """a-app (an update waiting: built by `update`), then b-compose (the
    compose directory, on a branch; main adds an include: switching to it
    changes the selection). Adopted before the upstreams change."""
    ups = {n: Upstream(tmp_path / f"up-{n}") for n in ("a", "b")}
    ups["b"].push("docker-compose.yml", "services: {}\n")
    a = ups["a"].clone(tmp_path / "a-app")
    b = ups["b"].clone(tmp_path / "b-compose")
    git(b, "switch", "-q", "-c", "feature")
    git(b, "branch", "-q", "-D", "main")  # the switch creates main from origin's, with the include
    s = dataclasses.replace(pristine_settings, compose_dir=b)
    docker = FakeDocker({"app": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
                         "bweb": {"context": str(b / "web"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    ups["a"].push("app/x.txt", "new\n")
    _include_only(ups["b"])
    return types.SimpleNamespace(s=s, docker=docker, a=a, b=b, A=str(a), B=str(b))


def test_r8_d_an_interactive_switch_refusal_describes_its_repo(build_then_switch, monkeypatch, capsys):
    """Old: b-compose's refusal described a-app's steps as its own (the
    merge and `up --build` of app)."""
    from controllerd import cli

    t = build_then_switch
    monkeypatch.setattr(cli, "Ops", lambda settings, store, log: Ops(settings, store, log, docker=t.docker))
    monkeypatch.setattr(cli, "ask", lambda _q: True)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    args = types.SimpleNamespace(dry_run=False, no_prompt=False, wait_lock=0)
    code = cli.cmd_update(t.s, Store(t.s.data_dir), args)
    out = capsys.readouterr().out
    assert code == 1
    assert t.docker.builds == [["app"]]  # a-app built first
    assert git(t.b, "branch", "--show-current") == "main"  # the switch ran, then the recheck refused
    line = next(ln for ln in out.splitlines() if f"{t.B}: not going on with {t.B}" in ln)
    # What it says this repo did (refusal_message then lists the whole run's steps).
    head = line.split(" Run `controllerd adopt --show`", 1)[0]
    assert "checked again right after its git step" in head
    assert f"{t.B}: its git change was already applied and stays, but nothing was built or started for it" in head
    assert "rebuilt" not in head and t.A not in head, line


# -- E: the console's repo job compares the target before discovery ----------------------------------

class _NoCompose(FakeDocker):
    """`docker compose config` fails (an invalid compose file, Docker down)."""

    broken = False

    def binding_facts(self):
        if self.broken:
            raise DockerError("docker compose config failed: yaml: line 3: mapping values are not allowed")
        return super().binding_facts()

    def compose_services(self):
        if self.broken:
            raise DockerError("docker compose config failed: yaml: line 3: mapping values are not allowed")
        return super().compose_services()


def test_r8_e_a_repo_job_with_compose_failing_shows_unverified(settings, checkout):
    """Old: discovery raised the DockerError before the gate; the banner
    kept "matched"."""
    docker = _NoCompose({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = _console(settings, docker)
    with Store(settings.data_dir).run_lock():
        console.job_check(_ctx())
    assert console.target["state"] == binding.MATCHED
    docker.broken = True
    with Store(settings.data_dir).run_lock():
        with pytest.raises(TargetRefusal, match="can't be verified") as exc:
            console.job_repo("build", str(checkout))(_ctx())
    assert "its inputs can't be read now" in str(exc.value) and "mapping values" in str(exc.value)
    assert console.target["state"] == binding.UNVERIFIED
    assert "can't be verified" in console.target_refusal()
    assert docker.builds == []


@pytest.mark.parametrize("action", ["update", "switch"])
def test_r8_e_every_repo_action_gates_first(action, settings, checkout):
    docker = _NoCompose({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    docker.broken = True
    console = _console(settings, docker)
    with Store(settings.data_dir).run_lock():
        with pytest.raises(TargetRefusal, match="can't be verified"):
            console.job_repo(action, str(checkout))(_ctx())
    assert console.target["state"] == binding.UNVERIFIED
