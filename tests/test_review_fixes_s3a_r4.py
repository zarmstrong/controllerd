"""Stage 3a of issue #12, review round 4, each test failing on the code
under review (1e03426) by its behaviour:

1. a SIGINT/SIGTERM that lands right after the compose process returned,
   before Ops wrote its change down, keeps the incomplete markers: the
   change is recorded the moment the process exists (Docker's
   on_command_start, inside procs.stream's deferred-signal window), once;
2. compose's root command runs setEnvWithDotEnv before it loads any
   project: the .env's COMPOSE_* names are copied into its environment,
   expanded without the PWD toProjectOptions synthesizes later, so a
   COMPOSE_FILE of ${PWD:-<dir>}/compose.yaml means <dir> when the process
   has no PWD;
3. a remote first COMPOSE_FILE entry (oci://...) makes compose work in its
   downloaded copy's directory: no working directory is predicted, the
   project's containers must share one working_dir label instead, and the
   wrong-project rule looks for the compose directory and that label.

Fake-backed only (a fake daemon behind procs.run / procs.stream, FakeDocker,
and the real procs.stream with the compose Popen swapped for a harmless
`sh -c 'exit 0'`)."""

from __future__ import annotations

import subprocess
import sys

import pytest
from test_compose_target_env import Daemon, container
from test_review_fixes_s3a_r3 import GitDaemon, Guarded

from controllerd import composeenv, procs
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.ops import UP, Ops
from controllerd.store import Store

INCOMPLETE = "build-incomplete"
REAL_POPEN = subprocess.Popen
REAL_STREAM = procs.stream


def refusal(d, services):
    """verify_target's refusal text, "" when it passes."""
    try:
        d.verify_target(services)
    except TargetRefused as exc:
        return str(exc)
    return ""


# -- 1. an interrupt right after compose returned keeps the markers ------------------------------

class Reporting(Guarded):
    """Guarded, handing Ops' on_command_start to the real Docker it runs
    `up --build` through (a plain attribute on the code under review)."""

    @property
    def on_command_start(self):
        return getattr(self.real, "on_command_start", None)

    @on_command_start.setter
    def on_command_start(self, hook):
        self.real.on_command_start = hook


def _interrupt_after_stream_returns():
    """Arms a KeyboardInterrupt for the first line executed after the
    running procs.stream returns, in whichever caller runs next (a SIGINT
    landing there). Call from inside procs.stream (the compose Popen)."""
    stream_code = REAL_STREAM.__code__
    state = {"armed": False, "fired": False}

    def local(frame, event, _arg):
        if event == "return" and frame.f_code is stream_code:
            state["armed"] = True
        elif event == "line" and state["armed"] and not state["fired"]:
            state["fired"] = True
            sys.settrace(None)
            raise KeyboardInterrupt
        return local

    frame = sys._getframe(1)
    while frame is not None and frame.f_code is not stream_code:
        frame = frame.f_back
    assert frame is not None, "not called from inside procs.stream"
    while frame is not None:
        frame.f_trace = local
        frame.f_trace_lines = True
        frame = frame.f_back
    sys.settrace(lambda *_a: None)  # tracing on; frames called from here on aren't traced
    return state


@pytest.mark.parametrize("when", ["after-return", "while-running"])
def test_an_interrupt_once_up_started_keeps_the_markers(when, settings, checkout, monkeypatch):
    compose = settings.compose_dir
    compose.mkdir(parents=True, exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    GitDaemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files="x")]).install(monkeypatch)
    monkeypatch.setattr(procs, "stream", REAL_STREAM)  # the real one, not the daemon's
    popens = []
    armed = {}

    def popen(args, *a, **kw):
        if list(args)[:2] != ["docker", "compose"]:
            return REAL_POPEN(args, *a, **kw)  # git runs for real
        popens.append(list(args))
        if when == "after-return":
            proc = REAL_POPEN(["sh", "-c", "exit 0"], **kw)
            armed["state"] = _interrupt_after_stream_returns()
            return proc
        proc = REAL_POPEN(["sh", "-c", "exec sleep 30"], **kw)
        procs.deliver(KeyboardInterrupt())  # deferred until the start is complete
        return proc

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    docker = Reporting({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                       Docker(compose, ComposeTarget("inherit")))
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    try:
        with pytest.raises(KeyboardInterrupt):
            ops.build(ops.find("checkout"), ["app"])
    finally:
        sys.settrace(None)
    assert len(popens) == 1, popens
    if when == "after-return":
        assert armed["state"]["fired"], "the interrupt never landed after procs.stream returned"
    # compose ran (or ran part-way): the containers may be recreated, so the
    # previous records are not put back.
    assert store.built()["app"]["tree"] == INCOMPLETE
    ups = [text for kind, text in ops._done if kind == UP]
    assert len(ups) == 1, ops._done  # recorded once, never twice
    if when == "while-running":
        assert ups[0].endswith("(stopped part-way)"), ups
    else:
        # Compose had finished, but the interrupt came before its exit status
        # was read (round 7: the entry says so, never "stopped part-way").
        assert ups[0] == "started `docker compose up --build` for app (its outcome is unknown)", ups


# -- 2. setEnvWithDotEnv expands the .env's COMPOSE_* names without a synthesized PWD -----------

def test_dotenv_compose_file_expands_without_pwd(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    live = tmp_path / "live"
    live.mkdir()
    (live / "compose.yaml").write_text("services: {}\n")
    (compose / ".env").write_text("COMPOSE_FILE=${PWD:-%s}/compose.yaml\n" % live)
    monkeypatch.delenv("PWD", raising=False)
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    # A Compose process with no PWD (the port, as compose-go reads it).
    no_pwd = {k: v for k, v in procs.base_env().items() if k != "PWD"}
    target = ComposeTarget("inherit")
    assert composeenv.expected_working_dir(target, str(compose), no_pwd) == str(live.resolve())
    # controllerd always gives Compose a PWD (the compose directory,
    # composeenv.compose_pwd), so there the .env's ${PWD} is the compose
    # directory, whatever controllerd's own process has.
    d = Docker(compose, target)
    assert d.env()["PWD"] == str(compose.resolve())
    assert composeenv.expected_working_dir(target, str(compose), d.env()) == str(compose.resolve())
    Daemon(containers=[container("stack-app-1", "app", working_dir=compose)]).install(monkeypatch)
    assert refusal(d, ["app"]) == ""
    Daemon(containers=[container("stack-app-1", "app", working_dir=live)]).install(monkeypatch)
    assert "label com.docker.compose.project.working_dir" in refusal(d, ["app"])


# -- 3. a remote first compose file: one shared working_dir label --------------------------------

def test_remote_first_compose_file_wants_one_shared_working_dir(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    compose.mkdir()
    monkeypatch.setenv("COMPOSE_FILE", "oci://registry.example/stack:1")
    monkeypatch.setenv("COMPOSE_PATH_SEPARATOR", ";")
    d = Docker(compose, ComposeTarget("inherit"))
    cache = "/root/.cache/docker-compose/0123abcd"
    services = {"app": {"image": "x/app:1"}, "web": {"image": "x/web:1"}}

    Daemon(containers=[container("stack-app-1", "app", working_dir=cache),
                       container("stack-web-1", "web", working_dir=cache),
                       # one-offs are left out, as everywhere
                       container("stack-app-run-1", "app", working_dir="/elsewhere", oneoff="True")],
           services=services).install(monkeypatch)
    assert refusal(d, ["app", "web"]) == ""
    # (no directory is predicted: the loader's download directory can't be)
    assert composeenv.expected_working_dir(d.target, str(compose), d.env()) is None

    Daemon(containers=[container("stack-app-1", "app", working_dir=cache),
                       container("stack-web-1", "web", working_dir="/root/.cache/docker-compose/ffff")],
           services=services).install(monkeypatch)
    text = refusal(d, ["app", "web"])
    assert "different com.docker.compose.project.working_dir labels" in text, text
    assert "stack-app-1" in text and "stack-web-1" in text

    # The wrong-project rule looks for the compose directory and the shared label.
    for their_dir in (cache, str(compose)):
        Daemon(containers=[container("stack-app-1", "app", working_dir=cache),
                           container("other-web-1", "web", project="other", working_dir=their_dir)],
               services=services).install(monkeypatch)
        text = refusal(d, ["app", "web"])
        assert "points at the wrong project" in text and "other-web-1" in text, (their_dir, text)
    Daemon(containers=[container("stack-app-1", "app", working_dir=cache),
                       container("other-web-1", "web", project="other", working_dir="/srv/unrelated")],
           services=services).install(monkeypatch)
    assert refusal(d, ["app", "web"]) == ""


@pytest.mark.parametrize("entry, remote", [
    ("oci://registry.example/stack:1", True),
    ("github.com/acme/stack", True),
    ("https://github.com/acme/stack.git", True),
    ("HTTPS://example.com/acme/stack.git#main:deploy", True),
    ("git://example.com/acme/stack", True),
    ("ssh://git@example.com/acme/stack", True),
    ("git@github.com:acme/stack.git", True),
    ("https://example.com/compose.yaml", False),  # neither loader takes it: a local path
    ("file:///srv/stack/compose.yaml", False),
    ("./github.com/acme/stack", False),
    ("/srv/stack/compose.yaml", False),
    ("compose.yaml", False),
])
def test_remote_entries_follow_compose_loaders(entry, remote):
    assert composeenv._remote(entry) is remote
