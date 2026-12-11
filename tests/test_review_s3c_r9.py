"""Stage 3c of issue #12, review round 9.

A. the self-update hand-off's last re-check runs inside Docker.run_detached
   (before_start, as Docker._stream since round 8): after the command's log
   line (a write that can block), right before `docker run` is spawned. A
   target change during that log write refuses: no spawn, no old log
   pruned, no helper called off.
B. a multi-repo run that stops on a recheck refusal names every earlier
   repo whose recorded steps include a completed build or a started service,
   whatever its result: a repo whose `up --build` restarted services and
   then failed was a partial deployment, not "nothing was rebuilt".

Real git on temporary repos; FakeDocker, with the real
dockerctl.Docker.run_detached where it says so (the process spawn stubbed
at procs.run); no real docker."""

from __future__ import annotations

import dataclasses
import subprocess
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, adopt_fixture
from test_review_s3c_r5 import _include_only
from test_review_s3c_r8 import _old_logs

from controllerd import dockerctl, procs, web
from controllerd.ops import SELF_UPDATE_LOGS, Ops, TargetRefusal, stop_summary
from controllerd.store import Store


# -- A: the hand-off's last re-check right before the spawn -------------------------------------------

def _spawns(monkeypatch, events: list) -> None:
    """procs.run: `docker ...` commands are recorded (and succeed) instead
    of run; everything else (git) runs as it does."""
    real = procs.run

    def run(cmd, *a, **k):
        if list(cmd[:1]) == ["docker"]:
            events.append(("spawn", list(cmd)))
            return subprocess.CompletedProcess(cmd, 0, "c0ffee\n", "")
        return real(cmd, *a, **k)

    monkeypatch.setattr(procs, "run", run)


def test_r9_a_run_detached_logs_then_checks_then_spawns(tmp_path, monkeypatch):
    """Old: the log line, then the spawn; before_start was never called."""
    events: list = []
    _spawns(monkeypatch, events)
    docker = dockerctl.Docker(tmp_path)  # no target
    docker.before_start = lambda: events.append(("before_start",))
    code = docker.run_detached(["--name", "helper-9", "img"], lambda line: events.append(("log", line)))
    assert code == 0
    assert [e[0] for e in events[:3]] == ["log", "before_start", "spawn"], events
    assert events[0][1] == "$ docker run -d --rm --name helper-9 img"


def test_r9_a_a_refusal_there_spawns_nothing(tmp_path, monkeypatch):
    """Nothing is run: neither the launch nor a `docker rm -f` of a helper
    that was never created."""
    events: list = []
    _spawns(monkeypatch, events)
    docker = dockerctl.Docker(tmp_path)

    def refuse():
        raise TargetRefusal("refused")

    docker.before_start = refuse
    with pytest.raises(TargetRefusal):
        docker.run_detached(["--name", "helper-9", "img"], lambda _l: None)
    assert [e for e in events if e[0] == "spawn"] == []


class RealLaunch(FakeDocker):
    """FakeDocker, but the self-update helper is launched by the real
    dockerctl.Docker.run_detached (its spawn stubbed at procs.run)."""

    DETACHED_CALLS_BEFORE_START = True
    before_start = None
    target = None
    run_detached = dockerctl.Docker.run_detached

    def launch_env(self, args):
        return {}


@pytest.fixture
def console_repo(pristine_settings, upstream, tmp_path):
    """The console's own repo, which is also the compose directory (as
    test_review_s3c_r8's _console_only), adopted; its Docker: RealLaunch."""
    upstream.push("docker-compose.yml", "services: {}\n")
    checkout = upstream.clone(tmp_path / "checkout")
    s = dataclasses.replace(pristine_settings, compose_dir=checkout, in_container=True)
    docker = RealLaunch({"controllerd": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    return s, checkout, docker


def _recorded_rechecks(monkeypatch, events: list) -> None:
    real = Ops.recheck_binding

    def recheck(ops, step, *a, **k):
        if step == "handing off the console's rebuild":
            events.append(("recheck",))
        return real(ops, step, *a, **k)

    monkeypatch.setattr(Ops, "recheck_binding", recheck)


def test_r9_a_the_handoff_logs_then_rechecks_then_spawns(console_repo, monkeypatch):
    """Through Ops.build and the real run_detached. Old: the re-check, then
    the log line, then the spawn."""
    s, checkout, docker = console_repo
    events: list = []
    _spawns(monkeypatch, events)
    _recorded_rechecks(monkeypatch, events)

    def log(line):
        if line.startswith("$ docker run -d --rm"):
            events.append(("log",))

    ops = Ops(s, Store(s.data_dir), log, docker=docker)
    assert ops.build(ops.find(str(checkout)))
    # (The first re-check is _self_update's, before the probe.)
    assert [e[0] for e in events] == ["recheck", "log", "recheck", "spawn"], events
    assert docker.before_start is None  # handed back


def test_r9_a_a_target_change_during_the_log_write_refuses(console_repo, monkeypatch):
    """The target changes while the launch's log line is written. Old: the
    re-check had already passed; the helper was spawned and an old log
    pruned."""
    s, checkout, docker = console_repo
    events: list = []
    _spawns(monkeypatch, events)
    store = Store(s.data_dir)
    before = _old_logs(store, SELF_UPDATE_LOGS)

    def log(line):
        if line.startswith("$ docker run -d --rm"):
            docker.facts = {"project": "other"}  # a slow write; meanwhile the target changes

    ops = Ops(s, store, log, docker=docker)
    with pytest.raises(TargetRefusal, match="not handing off the console's rebuild") as exc:
        ops.build(ops.find(str(checkout)))
    assert [e for e in events if e[0] == "spawn"] == []
    assert "nothing was built or started" in str(exc.value)
    after = {p.name: p.read_bytes() for p in Path(store.logs).glob("self-update-*.log")}
    assert after == before  # all of them, byte for byte; the new one removed again
    assert not (Path(s.data_dir) / "cancelled-helpers").exists()  # no helper to call off
    assert docker.before_start is None


def test_r9_a_a_fake_without_the_hook_is_still_rechecked(pristine_settings, upstream, tmp_path):
    """FakeDocker (no DETACHED_CALLS_BEFORE_START): the re-check before
    run_detached (round 6's fallback) still refuses a change made before it.
    (test_review_s3c_r6's Recording says CALLS_BEFORE_START, for _stream
    only, and keeps that fallback too.)"""
    upstream.push("docker-compose.yml", "services: {}\n")
    checkout = upstream.clone(tmp_path / "checkout")
    s = dataclasses.replace(pristine_settings, compose_dir=checkout, in_container=True)
    docker = FakeDocker({"controllerd": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    real_probe = docker.probe_env

    def probe(args):
        docker.facts = {"project": "other"}
        return real_probe(args)

    docker.probe_env = probe
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal, match="not handing off the console's rebuild"):
        ops.build(ops.find(str(checkout)))
    assert docker.detached == []


# -- B: the stop summary names a partial deployment -----------------------------------------------------

class HalfUp(FakeDocker):
    """`up --build` of a1 and a2: a1 is rebuilt and started, then a2 fails."""

    def up_build(self, services, log, cancel=None):
        self.builds.append(list(services))
        log("$ docker compose up -d --build " + " ".join(services))
        if "a2" in services:
            log(" Container a1  Started")
            log(" a2 Error failed to solve: exit code 1")
            return 1
        return 0


@pytest.fixture
def half(pristine_settings, tmp_path):
    """a-app (services a1, a2; both changed upstream: its `up --build`
    starts a1, then fails on a2), then b-compose (the compose directory;
    its merge adds an include: the selection changes). Adopted first."""
    ups = {n: Upstream(tmp_path / f"up-{n}") for n in ("a", "b")}
    ups["b"].push("docker-compose.yml", "services: {}\n")
    a = ups["a"].clone(tmp_path / "a-app")
    b = ups["b"].clone(tmp_path / "b-compose")
    s = dataclasses.replace(pristine_settings, compose_dir=b)
    docker = HalfUp({"a1": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
                     "a2": {"context": str(a / "web"), "dockerfile": "Dockerfile"},
                     "bweb": {"context": str(b / "web"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    ups["a"].push("app/x.txt", "new\n")
    ups["a"].push("web/x.txt", "new\n")
    _include_only(ups["b"])
    return types.SimpleNamespace(s=s, docker=docker, A=str(a), B=str(b))


PARTIAL = ("`docker compose up --build` for a1, a2 was started and failed with exit 1, so containers of a1, a2 "
           "may have been rebuilt and recreated")


def _assert_names_the_partial_deployment(t, text: str) -> None:
    assert f"Update all stopped at {t.B}, after {t.A}" in text, text
    assert "Nothing was rebuilt before that" not in text and "nothing was rebuilt" not in text.lower(), text
    # Final review: the heading says what is known ("may have changed"), not "partly rebuilt".
    assert (f"Earlier updates that ran Compose and didn't finish (they may have changed images or containers): "
            f"{t.A} (its update failed; its git change was already applied and stays; {PARTIAL})") in text, text


def test_r9_b_the_cli_update_names_a_failed_repo_s_partial_deployment(half, monkeypatch, capsys):
    """Old: "Nothing was rebuilt before that" (only "built" results counted)."""
    from controllerd import cli

    t = half
    monkeypatch.setattr(cli, "Ops", lambda settings, store, log: Ops(settings, store, log, docker=t.docker))
    args = types.SimpleNamespace(dry_run=False, no_prompt=True, wait_lock=0)
    code = cli.cmd_update(t.s, Store(t.s.data_dir), args)
    out = capsys.readouterr().out
    assert code == 1
    assert t.docker.builds == [["a1", "a2"]]
    _assert_names_the_partial_deployment(t, out)


def test_r9_b_console_update_all_names_it_too(half):
    t = half
    console = web.Console(t.s, ops_factory=lambda ctx: Ops(t.s, Store(t.s.data_dir), ctx.log, docker=t.docker,
                                                            cancel=ctx.cancel))
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    with Store(t.s.data_dir).run_lock():
        result = console.job_update_all(ctx)
    assert not result.ok and t.docker.builds == [["a1", "a2"]]
    _assert_names_the_partial_deployment(t, result.summary)


def test_r9_b_a_built_repo_is_described_and_still_rebuilt():
    """A repo that was built is named under "Rebuilt before that" with what
    its steps did; nothing is said to be partial."""
    steps = {"a": ([("git", "fast-forwarded a"), ("up", "ran x (succeeded)")],
                   [None, {"kind": "up", "names": ["x"], "command": "docker compose up --build",
                           "outcome": "succeeded"}]),
             "p": ([("git", "fast-forwarded p")], [None])}
    text = stop_summary("b", [("a", "built"), ("p", "pulled; nothing to rebuild"), ("b", "skipped: x")], ["c"], steps)
    assert ("Rebuilt before that: a (its git change was already applied and stays; service x was rebuilt and "
            "started); pulled with nothing to rebuild: p. Not attempted: c.") in text
    assert "Earlier updates" not in text and "earlier updates" not in text


# -- final review of round 9: failed builds count, and the wording says "may" ---------------

def _facts(kind, command, outcome, names=("x", "y")):
    return {"kind": kind, "names": list(names), "command": command, "outcome": outcome}


def test_final_a_failed_no_cache_build_is_named_not_nothing_rebuilt():
    """A multi-service `build --no-cache` can export one image before another
    service fails; old: the failed BUILD was filtered out and the summary
    said "Nothing was rebuilt before that"."""
    steps = {"a": ([("git", "fast-forwarded a"), ("build", "built x, y without the cache (failed)")],
                   [None, _facts("build", "docker compose build --no-cache", 1)])}
    text = stop_summary("b", [("a", "failed: build"), ("b", "skipped: x")], [], steps)
    assert "Nothing was rebuilt before that" not in text, text
    assert ("Earlier updates that ran Compose and didn't finish (they may have changed images or containers): a "
            "(its update failed; its git change was already applied and stays; `docker compose build --no-cache` "
            "for x, y was started and failed with exit 1, so images of some of x, y may have been built)") in text, text


def test_final_a_failed_up_is_never_said_to_have_rebuilt():
    """An `up` whose process failed before changing anything: old: "Partly
    rebuilt or started before that". The summary may only say it may have."""
    steps = {"a": ([("git", "fast-forwarded a"), ("up", "ran x, y (failed)")],
                   [None, _facts("up", "docker compose up --build", 17)])}
    text = stop_summary("b", [("a", "failed: up"), ("b", "skipped: x")], [], steps)
    assert "artly rebuilt" not in text and "Rebuilt before that" not in text, text
    assert "they may have changed images or containers" in text and "may have been rebuilt and recreated" in text
