"""Stage 3a of issue #12, review round 1: regression tests, one or more per
finding (each fails on the code under review, 744138f, by its behaviour).

1. a selection naming a project with no containers, beside the stack's,
   refuses update / update-all (whole-stack check) instead of "nothing to
   update";
2. every compose pull/build/up re-reads the labels right before it runs;
3. public entry points check before they fetch or write (CLI update,
   switch, pull; the console's update-all);
4. without files, the expected working directory follows compose-go's
   discovery (parent directories, COMPOSE_FILE);
5. `docker compose run` one-offs of another project are left out;
6. a refusal after the checkout moved says what changed;
7. pass-through names that differ between the console and its
   self-update helper are refused.

Fake-backed only (FakeDocker, or a fake daemon behind procs.run)."""

from __future__ import annotations

import dataclasses
import inspect
import types

import pytest
from conftest import FakeDocker, git
from test_compose_target_env import Daemon, container, data_files

from controllerd import cli, composeenv, ops as ops_module, procs, web
from controllerd.composeenv import ComposeTarget
from controllerd.config import ConfigError, Settings
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.ops import ActionError, Ops, TargetRefusal
from controllerd.store import Store

REAL_RUN = procs.run
MISMATCH = ("the Compose selection doesn't match the running stack: container stack-app-1 (service app): "
            "label com.docker.compose.project.working_dir is /srv/old, expected /opt/docker")


class StackDaemon(Daemon):
    """The fake daemon for docker commands; git runs for real."""

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        if list(cmd)[:1] != ["docker"]:
            return REAL_RUN(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


class Refuses(FakeDocker):
    """verify_target refuses (a label mismatch) from its nth call on."""

    refuse_from = 1

    def verify_target(self, services, also=()):
        self.verified.append(sorted(services))
        self.__dict__.setdefault("verified_also", []).append(sorted(also))
        if len(self.verified) >= self.refuse_from:
            raise TargetRefused(MISMATCH)


def refs(checkout):
    return (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "refs/remotes/origin/main"),
            git(checkout, "branch", "--show-current"), (checkout / ".git" / "FETCH_HEAD").exists())


def written(settings):
    """Files written to the data dir, the run lock aside."""
    return set(data_files(settings.data_dir)) - {"run.lock"}


def services_of(checkout):
    return {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
            "web": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}}


def console_for(settings, docker, monkeypatch):
    console = web.Console(settings, ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log,
                                                                docker=docker, cancel=ctx.cancel))
    refreshed = []
    monkeypatch.setattr(console, "_refresh_after", lambda *a: refreshed.append(a))
    monkeypatch.setattr(console, "_refresh_images_after", lambda *a: refreshed.append(a))
    return console, refreshed


def ctx_for(lines=None):
    return types.SimpleNamespace(log=(lines.append if lines is not None else (lambda _l: None)),
                                 cancel=procs.CancelToken(), job=None)


class UpdateArgs:
    wait_lock = 0
    dry_run = False
    no_prompt = True


# -- 1. a project with no containers beside the stack's --------------------------------

def _wrong_project(settings, tmp_path, monkeypatch, containers):
    compose = tmp_path / "docker"
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    s = dataclasses.replace(settings, compose_dir=compose, compose_project="stack2", check_images=False)
    daemon = StackDaemon(project="stack2", containers=containers(compose),
                         services={"app": {"image": "x/app:1"}, "db": {"image": "postgres:16"}}).install(monkeypatch)
    return s, daemon


@pytest.mark.parametrize("entry", ["update_all", "cli_update"])
def test_a_project_with_no_containers_beside_the_stack_refuses_update(entry, settings, tmp_path, monkeypatch):
    """CONTROLLERD_COMPOSE_PROJECT names a project with no containers while
    the stack's run from the same directory: no repo is discovered, so
    without the whole-stack check update would report nothing to do."""
    s, daemon = _wrong_project(settings, tmp_path, monkeypatch, lambda compose: [
        container("zachs_stack-db-1", "db", project="zachs_stack", working_dir=compose, config_files="x"),
    ])
    with pytest.raises(ActionError) as exc:
        if entry == "update_all":
            Ops(s, Store(s.data_dir), lambda _l: None).update_all()
        else:
            cli.cmd_update(s, Store(s.data_dir), UpdateArgs())
    msg = str(exc.value)
    assert "belongs to Compose project 'zachs_stack'" in msg and "resolves to project 'stack2'" in msg
    assert "CONTROLLERD_COMPOSE_PROJECT=zachs_stack" in msg and "nothing was changed" in msg
    assert getattr(exc.value, "changed", None) is False
    assert written(s) == set()  # no snapshot, record or notice
    # The stack-wide check read every service's containers daemon-wide.
    assert ["docker", "ps", "-a"] in [argv[:3] for _k, argv, _c, _e in daemon.calls]


def test_a_fresh_stack_with_no_containers_still_updates(settings, tmp_path, monkeypatch):
    s, daemon = _wrong_project(settings, tmp_path, monkeypatch, lambda compose: [
        container("other-db-1", "db", project="other", working_dir="/srv/other", config_files="x"),
    ])
    assert Ops(s, Store(s.data_dir), lambda _l: None).update_all() == []


def test_the_stack_check_runs_before_the_fetch_over_every_compose_service(settings, checkout, upstream):
    upstream.push("app/x.txt", "new\n")
    docker = FakeDocker(services_of(checkout), image_only=["db", "cache"])
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    fetched = []
    real_check = ops.check
    ops.check = lambda fetch=True: (fetched.append((len(docker.verified), fetch)), real_check(fetch=fetch))[1]
    ops.update_all()
    # Before the check's fetch: one check over every service compose reports.
    assert fetched and fetched[0][0] >= 1
    assert docker.verified_also[0] == ["app", "cache", "db", "web"]
    assert docker.verified[0] == ["app", "web"]  # what an update could act on: config_files compared too


def test_stack_wide_services_are_checked_without_config_files(tmp_path, monkeypatch):
    """With FILES set, a service no update acts on may have been started
    directly from an included file (the owner's tfd_mongo): only the services
    acted on compare config_files."""
    compose = tmp_path / "docker"
    compose.mkdir()
    top = compose / "docker-compose.yml"
    top.write_text("services: {}\n")
    d = Docker(compose, ComposeTarget("isolated", (), "stack", (str(top),)))
    daemon = Daemon(containers=[
        container("stack-app-1", "app", working_dir=compose, config_files=top),
        container("tfd_mongo", "tfd_mongo", working_dir=compose, config_files=compose / "tfd.yml"),
    ]).install(monkeypatch)
    assert "also" in inspect.signature(d.verify_target).parameters, "no stack-wide check (also=)"
    d.verify_target(["app"], also=["app", "tfd_mongo"])
    assert d._verified == frozenset({"app"})  # tfd_mongo checked, but not verified for actions
    with pytest.raises(TargetRefused, match="tfd_mongo"):
        d.verify_target(["app", "tfd_mongo"])
    daemon.containers.append(container("old-tfd_mongo", "tfd_mongo", project="old", working_dir=compose))
    with pytest.raises(TargetRefused, match="belongs to Compose project 'old'"):
        d.verify_target(["app"], also=["tfd_mongo"])


# -- 2. every compose command re-reads the labels -------------------------------------

def test_every_compose_action_rereads_the_labels_right_before_it_runs(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    top = compose / "docker-compose.yml"
    top.write_text("services: {}\n")
    d = Docker(compose, ComposeTarget("isolated", (), "stack", (str(top),)))
    good = [container("stack-app-1", "app", working_dir=compose, config_files=top),
            container("stack-db-1", "db", working_dir=compose, config_files=top)]
    daemon = Daemon(containers=list(good)).install(monkeypatch)
    calls = {
        "pull": lambda: d.pull(["app"], print), "up": lambda: d.up_no_deps(["app"], print),
        "build": lambda: d.build_no_cache(["app"], print), "up --build": lambda: d.up_build(["app"], print),
    }
    for what, call in calls.items():
        daemon.containers = list(good)
        d.verify_target(["app", "db"])  # the caller's check: these and their closure
        # Another client recreates db from elsewhere before the command runs.
        daemon.containers = [good[0], container("stack-db-1", "db", working_dir="/srv/old", config_files=top)]
        daemon.calls.clear()
        with pytest.raises(TargetRefused, match="stack-db-1"):
            call()
        assert "stream" not in daemon.kinds(), what
        assert ["docker", "ps", "-a"] in [argv[:3] for _k, argv, _c, _e in daemon.calls], what
    # Still matching: each command reads the labels once more, then runs.
    daemon.containers = list(good)
    d.verify_target(["app", "db"])
    for what, call in calls.items():
        daemon.calls.clear()
        assert call() == 0
        kinds = [argv[:3] for _k, argv, _c, _e in daemon.calls]
        assert kinds.count(["docker", "ps", "-a"]) == 1 and daemon.kinds()[-1] == "stream", what


# -- 3. public entry points check before fetching or writing -----------------------------

def test_cli_update_refuses_before_the_fetch(settings, checkout, upstream, capsys):
    upstream.push("app/x.txt", "new\n")
    before = refs(checkout)
    docker = Refuses(services_of(checkout))
    import controllerd.ops

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: docker)
        try:
            code = cli.cmd_update(settings, Store(settings.data_dir), UpdateArgs())
        except ActionError as exc:
            code, out = 1, str(exc)
        else:
            out = capsys.readouterr().out
    assert code == 1 and "working_dir is /srv/old" in out
    assert refs(checkout) == before  # no fetch (remote ref, FETCH_HEAD), merge or switch
    assert written(settings) == set()  # no snapshot, build record or notice
    assert docker.builds == []


def test_cli_switch_refuses_before_the_status_fetch(settings, checkout, upstream):
    git(checkout, "switch", "-q", "-c", "feature")
    upstream.push("app/x.txt", "new\n")
    before = refs(checkout)
    docker = Refuses(services_of(checkout))
    import controllerd.ops

    args = types.SimpleNamespace(wait_lock=0, repo=str(checkout), yes=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: docker)
        with pytest.raises(TargetRefusal) as exc:
            cli.cmd_switch(settings, Store(settings.data_dir), args)
    assert exc.value.changed is False and "working_dir is /srv/old" in str(exc.value)
    assert refs(checkout) == before
    assert written(settings) == set()


def test_cli_pull_without_a_snapshot_refuses_before_the_first_check(settings, checkout, upstream):
    upstream.push("app/x.txt", "new\n")
    before = refs(checkout)
    docker = Refuses(services_of(checkout), image_only=["db"])
    import controllerd.ops

    args = types.SimpleNamespace(wait_lock=0, image="postgres:16", changelog=False, yes=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: docker)
        with pytest.raises(TargetRefusal):
            cli.cmd_pull(settings, Store(settings.data_dir), args)
    assert refs(checkout) == before
    assert written(settings) == set()


def test_console_update_all_refuses_before_the_fetch(settings, checkout, upstream, monkeypatch):
    upstream.push("app/x.txt", "new\n")
    before = refs(checkout)
    docker = Refuses(services_of(checkout))
    console, refreshed = console_for(settings, docker, monkeypatch)
    state = data_files(settings.data_dir)  # the job manager's own files
    with pytest.raises(TargetRefusal) as exc:
        console.job_update_all(ctx_for())
    assert exc.value.changed is False and "nothing was changed" in str(exc.value)
    assert refs(checkout) == before and data_files(settings.data_dir) == state
    assert "snapshot.json" not in state
    assert refreshed == [] and docker.builds == []


# -- 4. compose-go's file discovery -----------------------------------------------------

def test_without_files_the_working_dir_is_where_compose_finds_its_file(tmp_path, monkeypatch):
    stack = tmp_path / "stack"
    sub = stack / "sub"
    sub.mkdir(parents=True)
    (stack / "compose.yaml").write_text("services: {}\n")
    d = Docker(sub, ComposeTarget("inherit"))
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=stack, config_files="x")])
    daemon.install(monkeypatch)
    d.verify_target(["app"])  # compose ran in sub found ../compose.yaml: the project lives in stack
    assert d._verified == frozenset({"app"})
    # A compose file in sub itself wins over the parent's.
    (sub / "docker-compose.yaml").write_text("services: {}\n")
    with pytest.raises(TargetRefused, match="expected " + str(sub.resolve())):
        d.verify_target(["app"])
    daemon.containers = [container("stack-app-1", "app", working_dir=sub, config_files="x")]
    d.verify_target(["app"])


def test_compose_file_entries_resolve_against_compose_dir_and_skip_stdin(tmp_path, monkeypatch):
    stack = tmp_path / "stack"
    sub = stack / "sub"
    sub.mkdir(parents=True)
    (stack / "other").mkdir()
    d = Docker(sub, ComposeTarget("inherit"))
    # "-" (stdin) is skipped; the next entry is relative to compose's working directory.
    # (In sub/.env, which compose reads before choosing its files; round 2
    # stopped taking COMPOSE_FILE from `config --environment`.)
    (sub / ".env").write_text("COMPOSE_FILE=-:../other/c.yml:/elsewhere/d.yml\n")
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=stack / "other", config_files="x")])
    daemon.install(monkeypatch)
    d.verify_target(["app"])
    daemon.containers = [container("stack-app-1", "app", working_dir=sub, config_files="x")]
    with pytest.raises(TargetRefused, match="expected " + str((stack / "other").resolve())):
        d.verify_target(["app"])


def test_compose_file_dir_follows_compose_go():
    """composeenv.compose_file_dir, case by case (no files on disk needed
    for COMPOSE_FILE; compose-go's GetWorkingDir)."""
    f = composeenv.compose_file_dir
    assert f("/srv/a", {"COMPOSE_FILE": "x/c.yml"}).endswith("/a/x")
    assert f("/srv/a", {"COMPOSE_FILE": "/abs/c.yml;b.yml", "COMPOSE_PATH_SEPARATOR": ";"}) == "/abs"
    assert f("/srv/a", {"COMPOSE_FILE": "./x/../y/c.yml"}).endswith("/a/y")  # cleaned, as filepath.Abs
    assert f("/srv/a", {"COMPOSE_FILE": "oci://registry.invalid/stack:1"}).endswith("/srv/a")  # remote: the cwd


# -- 5. one-offs of any project ------------------------------------------------------------

def test_a_one_off_of_another_project_from_the_same_directory_is_left_out(tmp_path, monkeypatch):
    """A leftover `docker compose -p debug run app` started in the stack's directory."""
    compose = tmp_path / "docker"
    compose.mkdir()
    top = compose / "docker-compose.yml"
    top.write_text("services: {}\n")
    d = Docker(compose, ComposeTarget("inherit"))
    Daemon(containers=[
        container("debug-app-run-1a2b", "app", project="debug", working_dir=compose, config_files=top, oneoff="True"),
        container("stack-app-1", "app", working_dir=compose, config_files=top),
    ]).install(monkeypatch)
    d.verify_target(["app"])
    d.verify_target([], also=["app"])  # the stack-wide check too
    assert d._verified == frozenset()


# -- 6. what a refusal says matches what changed ---------------------------------------------

def test_a_refusal_after_the_merge_says_the_checkout_moved(settings, checkout, upstream, monkeypatch):
    sha = upstream.push("app/x.txt", "new\n")
    docker = Refuses(services_of(checkout))
    docker.refuse_from = 2  # passes before the fetch, refuses right before the build
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.update(ops.find(str(checkout)))
    msg = str(exc.value)
    assert exc.value.changed is True and git(checkout, "rev-parse", "HEAD") == sha
    assert "nothing was changed" not in msg
    # (Round 7: each step is named as attempted, with its outcome.)
    assert f"; fast-forwarded the checkout of {checkout} to {sha[:10]};" in msg
    assert "no container was pulled, built or recreated" in msg
    # The console shows the same text (the job's summary is str(exc)).
    sha2 = upstream.push("app/y.txt", "newer\n")
    docker = Refuses(services_of(checkout))
    docker.refuse_from = 2
    console, refreshed = console_for(settings, docker, monkeypatch)
    with pytest.raises(TargetRefusal) as exc:
        console.job_repo("update", str(checkout))(ctx_for())
    # (Round 7's wording.)
    assert f"fast-forwarded the checkout of {checkout} to {sha2[:10]}" in str(exc.value)
    assert "nothing was changed" not in str(exc.value)
    assert len(refreshed) == 1


def test_cli_update_shows_what_changed_before_a_refusal(settings, checkout, upstream, capsys):
    sha = upstream.push("app/x.txt", "new\n")
    docker = Refuses(services_of(checkout))
    docker.refuse_from = 3  # the stack, the repo before its merge, then the build: refused
    import controllerd.ops

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: docker)
        assert cli.cmd_update(settings, Store(settings.data_dir), UpdateArgs()) == 1
    out = capsys.readouterr().out
    # (Round 7's wording.)
    assert "skipped: " in out and f"; fast-forwarded the checkout of {checkout} to {sha[:10]};" in out
    assert "no container was pulled, built or recreated" in out and "nothing was changed" not in out


def test_a_refusal_before_anything_says_nothing_changed(settings, checkout, upstream):
    upstream.push("app/x.txt", "new\n")
    docker = Refuses(services_of(checkout))
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.update(ops.find(str(checkout)))
    msg = str(exc.value)
    assert exc.value.changed is False and "nothing was changed" in msg and "Changed before" not in msg


def test_a_refused_compose_command_after_a_pull_says_no_container_was_recreated():
    assert "done" in inspect.signature(TargetRefusal).parameters, "a refusal can't say what changed"
    # (Round 7: an entry names the command and its outcome, never "pulled images".)
    msg = str(TargetRefusal("labels moved", changed=True, done=(
        (getattr(ops_module, "PULL", "pull"), "ran `docker compose pull` for a (succeeded)"),)))
    assert "ran `docker compose pull` for a (succeeded)" in msg and "no container was recreated" in msg
    assert "nothing was changed" not in msg


# -- 7. pass-through names that differ in the self-update helper --------------------------------

def test_passthrough_refuses_names_that_differ_in_the_self_update_helper(settings, monkeypatch):
    allow = set(getattr(composeenv, "ISOLATED_NAMES", ()))
    names = sorted((ops_module._CONTAINER_ENV | ops_module._HELPER_SET) - allow)
    assert {"HOSTNAME", "TERM", "PWD", "OLDPWD", "SHLVL", "_", "GPG_KEY", "CONTROLLERD_IN_CONTAINER"} <= set(names)
    for name in names:
        with pytest.raises(ConfigError, match="differs between the console and its self-update helper"):
            dataclasses.replace(settings, compose_env_passthrough=["TZ", name])
        monkeypatch.setenv("CONTROLLERD_COMPOSE_ENV_PASSTHROUGH", f'["TZ", "{name}"]')
        with pytest.raises(ConfigError) as exc:
            Settings.from_env()
        assert "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH[1]" in str(exc.value) and "self-update helper" in str(exc.value)
    # Allowlisted ones (PATH, HOME) are refused too since review s3a round 5
    # (naming them adds nothing; test_review_fixes_s3a_r5.py).
    for name in ("PATH", "HOME"):
        with pytest.raises(ConfigError, match="differs between the console and its self-update helper"):
            dataclasses.replace(settings, compose_env_passthrough=[name, "TZ"])
