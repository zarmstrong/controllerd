"""Stage 3c of issue #12, review round 6.

A. the binding's re-check before each Compose step is its last step: after
   the incomplete-build markers, the last git checks and Docker's own label
   checks (Docker._stream's guard), right before the compose process (and
   right before the self-update helper's launch, after its log).
B. every after-action refresh (CLI and console) compares the target fresh
   before it reads anything: an action that fails after the target changed
   (before its next re-check) refreshes nothing, and the banner follows.
C. a cancelled job's recovery refresh (a new Ops) hands its verdict to the
   banner: the last verdict computed wins.
D. the CLI's update reports a console rebuild that was only queued as
   such, never "rebuilt", and says it wasn't started when the run stopped.
E. isolated mode without CONTROLLERD_COMPOSE_FILES says what is true:
   that configuration can't be adopted, so checks are blocked too.

Real git on temporary repos; FakeDocker (some commands through the real
Docker._stream, with a recording guard and process start); no real docker."""

from __future__ import annotations

import dataclasses
import os
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, adopt_fixture, git
from test_images import OLD, ImageDocker, details
from test_review_s3c_r3 import _add_an_include, _compose_in_repo
from test_review_s3c_r5 import _include_only
from test_target_binding import listing

from controllerd import binding, cli, composeenv, dockerctl, gitrepo, procs, web
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store

# -- the recorder ----------------------------------------------------------------------------------


class Events:
    """In order: the binding's evaluations (once each has read everything),
    git processes, data-directory writes and log creations, the recording
    fakes' docker calls, Docker's guard and each compose process start."""

    def __init__(self, monkeypatch):
        self.list: list = []
        ev = self.list
        real_eval = binding.evaluate

        def evaluate(*a, **k):
            verdict = real_eval(*a, **k)
            ev.append(("evaluate", verdict.state))
            return verdict

        monkeypatch.setattr(binding, "evaluate", evaluate)
        real_popen = procs.subprocess.Popen

        def popen(*a, **kw):
            argv = list(a[0]) if not isinstance(a[0], str) else [a[0]]
            if argv and os.path.basename(argv[0]) == "git":
                ev.append(("git",))
            return real_popen(*a, **kw)

        monkeypatch.setattr(procs.subprocess, "Popen", popen)
        for name in ("_write", "create", "create_log"):
            real = getattr(Store, name)

            def wrapped(store, file, *a, _real=real, _name=name, **k):
                ev.append(("save", _name, os.path.basename(str(file))))
                return _real(store, file, *a, **k)

            monkeypatch.setattr(Store, name, wrapped)

        def stream(cmd, log, cwd=None, cancel=None, env=None, on_start=None):
            ev.append(("compose", _sub(cmd)))
            if on_start is not None:
                on_start()
            return 0

        monkeypatch.setattr(dockerctl.procs, "stream", stream)

    def before(self, event) -> tuple:
        """The event right before the (first) event."""
        at = self.list.index(event)
        assert at > 0, self.list
        return self.list[at - 1]


def _sub(cmd) -> str:
    """`docker compose <sub>`'s first words: "pull", "up --no-deps", "up --build", "build --no-cache"."""
    words = list(cmd)[2:]
    if words[:1] == ["up"]:
        return "up --build" if "--build" in words else "up --no-deps"
    if words[:1] == ["build"]:
        return "build --no-cache"
    return words[0]


class Recording:
    """A fake Docker whose pull/build/up go through the real
    Docker._stream (its guard recorded, its process start recorded by
    Events), and whose every other call is recorded too."""

    CALLS_BEFORE_START = True  # Docker._stream calls the hook (review round 6)
    _QUIET = frozenset({"before_start", "on_command_start", "env", "events"})

    def __getattribute__(self, name):
        value = object.__getattribute__(self, name)
        if not name.startswith("_") and name not in Recording._QUIET and callable(value) and name.islower():
            object.__getattribute__(self, "events").append(("docker", name))
        return value

    def _guard(self, services, what, cmd=(), floor=None):
        # (floor: stage 3d, the replicas an up keeps at least; this fake's
        # guard counts none, so no --scale is added.)
        self.events.append(("guard", what))

    def compose_argv(self):
        return ["docker", "compose"]

    def env(self):
        return {}

    def _through_stream(self, args, services, what, log, cancel):
        self.__dict__.setdefault("before_start", None)
        return Docker._stream(self, [*self.compose_argv(), *args, "--", *services], services, what, log, cancel)


def _recording(base, events):
    """A Recording subclass of base (FakeDocker or ImageDocker)."""

    class Fake(Recording, base):
        def pull(self, services, log, cancel=None):
            self._through_stream(["pull"], services, "pull", log, cancel)
            return base.pull(self, services, log, cancel)

        def up_no_deps(self, services, log, cancel=None, scales=None):
            self._through_stream(["up", "--no-deps"], services, "up", log, cancel)
            return base.up_no_deps(self, services, log, cancel, scales)

        def up_build(self, services, log, cancel=None):
            self._through_stream(["up", "--build"], services, "up --build", log, cancel)
            return base.up_build(self, services, log, cancel)

        def build_no_cache(self, services, log, cancel=None):
            self._through_stream(["build", "--no-cache"], services, "build", log, cancel)
            return base.build_no_cache(self, services, log, cancel)

    def make(*a, **k):
        fake = Fake(*a, **k)
        fake.__dict__["events"] = events
        return fake

    return make


# -- A: the re-check is the last step before each compose command -----------------------------------

def test_r6_a_build_rechecks_last_before_the_no_cache_build_and_its_up(settings, checkout, tmp_path, monkeypatch):
    """Old: checked before the markers and the last git checks (and, as
    every Compose step, before Docker's guard), so a selection change made
    meanwhile went unseen before `build --no-cache`; and before the guard
    of the `up --build` that follows it."""
    secret = tmp_path / "token.txt"
    secret.write_text("v1\n")
    ev = Events(monkeypatch)
    docker = _recording(FakeDocker, ev.list)({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                                      "secret_files": [str(secret)]}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    ev.list.clear()
    assert ops.build(repo, require_clean=True)
    assert ev.before(("compose", "build --no-cache")) == ("evaluate", binding.MATCHED), ev.list
    assert ev.before(("compose", "up --build")) == ("evaluate", binding.MATCHED), ev.list
    # Everything else came before the re-check: the markers, the git checks, the guard.
    first = ev.list.index(("compose", "build --no-cache"))
    assert any(e[0] == "save" for e in ev.list[:first])  # the incomplete markers
    assert ("git",) in ev.list[:first] and ("guard", "build") in ev.list[:first]


def test_r6_a_build_rechecks_last_before_up_build(settings, checkout, monkeypatch):
    """`up --build` alone (no build secrets). Old: the re-check came before
    the markers, the last git checks and the guard."""
    ev = Events(monkeypatch)
    docker = _recording(FakeDocker, ev.list)({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    ev.list.clear()
    assert ops.build(repo, require_clean=True)
    assert ev.before(("compose", "up --build")) == ("evaluate", binding.MATCHED), ev.list
    up = ev.list.index(("compose", "up --build"))
    assert ("guard", "up --build") in ev.list[:up] and ("git",) in ev.list[:up]


def test_r6_a_pull_rechecks_last_before_the_pull_and_its_up(settings, monkeypatch):
    """Old: checked before Docker's guard of each (its label reads)."""
    ev = Events(monkeypatch)
    run = {"a_c": details("sha256:m", "mariadb", OLD)}
    docker = _recording(ImageDocker, ev.list)({"a": "mariadb:10.11"}, run)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    assert ops.pull_images("mariadb:10.11")
    assert ev.before(("compose", "pull")) == ("evaluate", binding.MATCHED), ev.list
    assert ev.before(("compose", "up --no-deps")) == ("evaluate", binding.MATCHED), ev.list
    assert ("guard", "pull") in ev.list[:ev.list.index(("compose", "pull"))]


def test_r6_a_the_helper_launch_is_rechecked_last(pristine_settings, upstream, tmp_path, monkeypatch):
    """Old: checked after the probe but before the log was created."""
    services = {"controllerd": {"context": str(tmp_path / "checkout" / "app"), "dockerfile": "Dockerfile"}}
    s, checkout, plain = _compose_in_repo(pristine_settings, upstream, tmp_path, services=services, in_container=True)
    ev = Events(monkeypatch)
    docker = _recording(FakeDocker, ev.list)(services)
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    assert ops.build(ops.find(str(checkout)))
    assert ev.before(("docker", "run_detached")) == ("evaluate", binding.MATCHED), ev.list
    launch = ev.list.index(("docker", "run_detached"))
    assert any(e[:2] == ("save", "create_log") for e in ev.list[:launch])


def test_r6_a_a_change_after_the_markers_refuses_and_puts_them_back(settings, checkout, monkeypatch):
    """The selection changes during the last git checks (after the
    markers): refused right before `up --build`, the markers put back.
    Old: checked before the markers, so `up --build` ran."""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    built = store.built()
    real_changes = gitrepo.Git.changes
    calls = []

    def changes(self, *a, **k):
        calls.append(1)
        if len(calls) == 2:  # the last check, after the markers
            docker.facts = {"project": "other"}
        return real_changes(self, *a, **k)

    monkeypatch.setattr(gitrepo.Git, "changes", changes)
    from controllerd.ops import TargetRefusal

    with pytest.raises(TargetRefusal) as exc:
        ops.build(repo, require_clean=True)
    msg = str(exc.value)
    assert docker.builds == []
    assert "not building" in msg and "project: bound stack, now other" in msg
    assert "then put them back (`docker compose up` never started)" in msg
    assert store.built() == built


def test_r6_a_docker_calls_its_hook_after_the_guard(settings, monkeypatch):
    """The real Docker: the hook runs after _guard's reads, right before
    the process. Old: there was no hook (the re-check ran before)."""
    order = []
    d = Docker.from_settings(settings)
    monkeypatch.setattr(d, "_guard", lambda *a, **k: order.append("guard"))
    monkeypatch.setattr(dockerctl.procs, "stream", lambda *a, **k: order.append("process") or 0)
    d.before_start = lambda: order.append("recheck")
    d.pull(["app"], lambda _l: None)
    assert order == ["guard", "recheck", "process"]


@pytest.mark.parametrize("cmd", ["pull", "up-build", "up-no-deps"])
def test_r6_a_the_hook_stays_last_through_the_real_guard_and_an_ups_late_read(cmd, tmp_path, monkeypatch):
    """The same, without stubbing _guard (stage 3d review round 6): the
    real guard on a fake daemon, and for an `up` its late read of the
    config and every container (stage 3d) too; the hook still runs after
    all of them, right before the process. Old (3d rounds 1 to 5): an up's
    late read came after the hook."""
    from test_compose_target_env import Daemon, container

    compose = tmp_path / "docker"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files="x")]).install(
        monkeypatch)
    d = Docker(compose, composeenv.ComposeTarget("inherit"))
    d.before_start = lambda: daemon.calls.append(("recheck", [], None, None))
    d.verify_target(["app"])
    daemon.calls.clear()
    if cmd == "pull":
        assert d.pull(["app"], lambda _l: None) == 0
    elif cmd == "up-build":
        assert d.up_build(["app"], lambda _l: None) == 0
    else:
        assert d.up_no_deps(["app"], lambda _l: None, scales={"app": 1}) == 0
    kinds = daemon.kinds()
    assert kinds[-2:] == ["recheck", "stream"], daemon.calls
    reads = [a for k, a, _c, _e in daemon.calls if k == "run"]
    assert reads and kinds.index("recheck") > max(i for i, k in enumerate(kinds) if k == "run")
    if cmd != "pull":  # the late read (every container) came before the hook
        assert reads[-2][:3] == ["docker", "ps", "-a"] and "--filter" not in reads[-2]
        assert reads[-1][:4] == ["docker", "inspect", "--type", "container"]


def test_r6_a_the_readme_names_the_remaining_window():
    # The section moved to docs/target-binding.md (docs pass, PR #42).
    readme = (Path(__file__).resolve().parents[1] / "docs" / "target-binding.md").read_text()
    assert "Compose reads the files itself a moment later; a change in\nthat moment isn't caught." in readme


# -- B: every after-action refresh compares the target fresh ---------------------------------------

def _failing_pull_docker():
    class Fake(ImageDocker):
        def pull(self, services, log, cancel=None):
            self.facts = {"project": "other"}  # an override appeared during the pull...
            self.listing = listing(self.data)
            super().pull(services, log, cancel)
            return 1  # ...and the pull failed

    return Fake({"a": "mariadb:10.11"}, {"a_c": details("sha256:m", "mariadb", OLD)})


class Gits:
    def __init__(self, monkeypatch):
        self.count = 0
        real_popen = procs.subprocess.Popen

        def popen(*a, **kw):
            argv = list(a[0]) if not isinstance(a[0], str) else [a[0]]
            if argv and os.path.basename(argv[0]) == "git":
                self.count += 1
            return real_popen(*a, **kw)

        monkeypatch.setattr(procs.subprocess, "Popen", popen)


def _console(settings, docker):
    return web.Console(settings, ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log, docker=docker,
                                                             cancel=ctx.cancel))


def test_r6_b_a_failed_pull_after_the_target_changed_refreshes_nothing(settings, monkeypatch):
    """The console's pull job. Old: the refresh used the gate's cached
    "matched": it ran a check (git) and saved the snapshot against the
    changed target, and the banner stayed "matched"."""
    docker = _failing_pull_docker()
    docker.data = Path(settings.data_dir)
    console = _console(settings, docker)
    gits = Gits(monkeypatch)
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    with Store(settings.data_dir).run_lock():
        before = gits.count
        result = console.job_image("mariadb:10.11")(ctx)
    assert result is False and docker.pulls == [["a"]] and docker.ups == []
    assert gits.count == before  # the refresh ran no git (the pull itself runs none)
    assert listing(Path(settings.data_dir)) == docker.listing  # nothing saved after the pull
    assert console.target["state"] == binding.MISMATCHED
    assert "project: bound stack, now other" in console.target_refusal()


def _failing_up_build_docker(checkout, data):
    class Fake(FakeDocker):
        def up_build(self, services, log, cancel=None):
            super().up_build(services, log, cancel)
            self.facts = {"project": "other"}  # the target changed during `up --build`...
            self.listing = listing(data)
            return 1  # ...which failed

    return Fake({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})


def test_r6_b_a_failed_up_build_after_the_target_changed_refreshes_nothing(settings, checkout, monkeypatch):
    """The console's build job. Old: the refresh re-read the repos (git)
    and saved the snapshot; the banner stayed "matched"."""
    data = Path(settings.data_dir)
    docker = _failing_up_build_docker(checkout, data)
    console = _console(settings, docker)
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    gits = Gits(monkeypatch)
    real_up = docker.up_build

    def up(*a, **k):
        code = real_up(*a, **k)
        docker.gits_at_up = gits.count
        return code

    docker.up_build = up
    with Store(settings.data_dir).run_lock():
        result = console.job_repo("build", str(checkout))(ctx)
    assert result is False and docker.builds == [["app"]]
    assert gits.count == docker.gits_at_up  # no git after the failed `up --build`
    assert listing(data) == docker.listing  # nothing saved after it (its incomplete markers stay)
    assert console.target["state"] == binding.MISMATCHED


def test_r6_b_the_cli_build_refreshes_nothing_either(cli_stack_r6, monkeypatch):
    """`controllerd build` whose `up --build` fails after the target
    changed. Old: _after_action re-read the repo (git) and wrote the
    snapshot or notice records."""
    s, checkout = cli_stack_r6
    data = Path(s.data_dir)
    docker = _failing_up_build_docker(checkout, data)
    monkeypatch.setattr(cli, "Ops", lambda settings, store, log: Ops(settings, store, log, docker=docker))
    gits = Gits(monkeypatch)
    real_up = docker.up_build

    def up(*a, **k):
        code = real_up(*a, **k)
        docker.gits_at_up = gits.count
        return code

    docker.up_build = up
    args = types.SimpleNamespace(repo=str(checkout), services=None, require_clean=False, expect_head="", helper="",
                                 wait_lock=0)
    assert cli.cmd_build(s, Store(s.data_dir), args) == 1
    assert docker.builds == [["app"]]
    assert gits.count == docker.gits_at_up
    assert listing(data) == docker.listing


@pytest.fixture
def cli_stack_r6(settings, checkout):
    """settings with a saved snapshot (so the CLI's refresh would save it)."""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker).check(fetch=False)
    assert Store(settings.data_dir).snapshot()
    return settings, checkout


def test_r6_b_a_matched_refresh_still_saves(settings, checkout):
    """The fresh comparison matches: the refresh reads and saves as before."""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    ops.check(fetch=False)
    before = (Path(settings.data_dir) / "snapshot.json").stat().st_mtime_ns
    ops.refresh_snapshot()
    assert ops.binding_verdict.matched
    assert (Path(settings.data_dir) / "snapshot.json").stat().st_mtime_ns >= before


# -- C: a cancelled job's recovery refresh hands its verdict to the banner --------------------------

def test_r6_c_cancelled_after_a_merge_that_adds_an_include(pristine_settings, upstream, tmp_path, monkeypatch):
    """The job is cancelled right after its merge (which adds an include).
    Old: the job published its cached "matched", and the recovery
    refresh's new Ops found the mismatch but never told the banner."""
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login

    from controllerd.auth import Users

    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    _add_an_include(upstream)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(s, start_scheduler=False, ops_factory=lambda ctx: Ops(
        s, Store(s.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    console = app.state.console
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    real_mutate = gitrepo.Git.mutate

    def mutate(self, *a, **k):
        out = real_mutate(self, *a, **k)
        ctx.cancel.cancel()  # cancelled right after the merge
        return out

    monkeypatch.setattr(gitrepo.Git, "mutate", mutate)
    # Left out of both listings: what the sign-in writes. audit.log (and its
    # lock) among them: the console's audit writer is a daemon thread behind
    # a queue, so the sign-in's line may land after `before` was listed
    # (it did once in CI: 0 bytes before, the signin line after). The
    # assertion is about what the job saves, which is none of these. The
    # writer is flushed before `before` too, so the data directory itself
    # (an entry of the listing) isn't changed by audit files created late.
    signin = ("logs", "users", "session", "audit.log")
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        assert console.audit.flush(5)
        data = Path(s.data_dir)
        with Store(s.data_dir).run_lock():
            before = {k: v for k, v in listing(data).items() if not k.startswith(signin)}
            with pytest.raises(procs.Cancelled):
                console.job_repo("update", str(checkout))(ctx)
        assert git(checkout, "rev-parse", "HEAD") == git(checkout, "rev-parse", "refs/remotes/origin/main")  # merged
        after = {k: v for k, v in listing(data).items() if not k.startswith(signin)}
        assert after == before  # nothing saved (no snapshot, record or notice)
        assert docker.builds == []
        assert console.target["state"] == binding.MISMATCHED
        page = client.get("/").text
        assert 'data-target-state="mismatched"' in page and "is now read for includes" in page


def test_r6_c_the_last_verdict_computed_wins(settings, checkout):
    """_refresh_after notes the verdict of whichever Ops refreshed last."""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = _console(settings, docker)
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    ops = console.ops_factory(ctx)
    ops.target_gate(action=True)  # matched, cached
    console._note_target(ops)
    docker.facts = {"project": "other"}
    with Store(settings.data_dir).run_lock():
        console._refresh_after(ctx, ops, None)
    assert console.target["state"] == binding.MISMATCHED


# -- D: the CLI's update reports a queued console rebuild as queued ---------------------------------

@pytest.fixture
def console_first(pristine_settings, tmp_path):
    """a-console (the console's own service, an update waiting), then
    b-compose (the compose directory; its merge only adds an include), then
    c-web (an update waiting). Adopted before the upstream changes."""
    ups = {n: Upstream(tmp_path / f"up-{n}") for n in ("a", "b", "c")}
    ups["b"].push("docker-compose.yml", "services: {}\n")
    a = ups["a"].clone(tmp_path / "a-console")
    b = ups["b"].clone(tmp_path / "b-compose")
    c = ups["c"].clone(tmp_path / "c-web")
    s = dataclasses.replace(pristine_settings, compose_dir=b, in_container=True)
    docker = FakeDocker({"controllerd": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
                         "bweb": {"context": str(b / "web"), "dockerfile": "Dockerfile"},
                         "cweb": {"context": str(c / "web"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    ups["a"].push("app/x.txt", "new\n")
    _include_only(ups["b"])
    ups["c"].push("web/y.txt", "new\n")
    return types.SimpleNamespace(s=s, docker=docker, A=str(a), B=str(b), C=str(c))


def test_r6_d_the_cli_update_says_the_console_rebuild_was_not_started(console_first, monkeypatch, capsys):
    """Old: "Rebuilt before that: a-console", though only its helper was
    queued, and run_deferred_self_update() then didn't start it."""
    t = console_first
    monkeypatch.setattr(cli, "Ops", lambda settings, store, log: Ops(settings, store, log, docker=t.docker))
    args = types.SimpleNamespace(dry_run=False, no_prompt=True, wait_lock=0)
    code = cli.cmd_update(t.s, Store(t.s.data_dir), args)
    out = capsys.readouterr().out
    assert code == 1
    assert f"Update all stopped at {t.B}, after {t.A}" in out
    assert f"Rebuilt before that: {t.A}" not in out and "Nothing was rebuilt before that" in out
    assert f"queued: the console's rebuild ({t.A}); its rebuild was not started because the run stopped" in out
    assert t.docker.detached == [] and t.docker.builds == []


def test_r6_d_update_all_says_the_same(console_first):
    """The console's update all (Ops.update_all), sharing the wording."""
    t = console_first
    ops = Ops(t.s, Store(t.s.data_dir), lambda _l: None, docker=t.docker)
    results = dict(ops.update_all())
    assert results[t.A] == "failed: console rebuild not started"
    assert "Nothing was rebuilt before that" in ops.stopped
    assert f"queued: the console's rebuild ({t.A}); its rebuild was not started because the run stopped" in ops.stopped
    assert t.docker.detached == []


# -- E: isolated mode without files says checks are blocked ------------------------------------------

def test_r6_e_the_refusal_says_checks_are_blocked(pristine_settings):
    s = dataclasses.replace(pristine_settings, compose_env_mode="isolated", compose_files=())
    msg = composeenv.ComposeTarget.from_settings(s).actions_refused()
    assert msg == composeenv.FILES_REFUSAL
    assert "Status and checks still work" not in msg
    assert "can't be adopted" in msg and "actions refuse and checks are blocked" in msg
    assert "CONTROLLERD_COMPOSE_FILES is set" in msg and "controllerd adopt --show" in msg


def test_r6_e_no_doc_says_reads_always_run():
    root = Path(__file__).resolve().parents[1]
    # The docs moved from README.md to docs/ (docs pass, PR #42).
    readme = "\n".join(p.read_text() for p in [root / "README.md", *sorted((root / "docs").glob("*.md"))])
    assert "--dry-run`) always run" not in readme and "Status and checks still work" not in readme
    for path in sorted((root / "src" / "controllerd").glob("*.py")):
        assert "Status and checks still work" not in path.read_text(), path.name
