"""Regression tests for the forty-eighth review round's findings."""

import os
import subprocess
import sys
import time

import pytest
from conftest import FakeDocker

from controllerd import cli, engine
from controllerd.dockerctl import Docker
from controllerd.dockerignore import DockerIgnore
from controllerd.ops import Ops
from controllerd.store import Store


# 1. a helper the console called off stands down once it gets the lock
def test_called_off_helper_does_not_build(settings, checkout, monkeypatch):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(cli, "Ops", lambda s, st, log: Ops(s, st, log, docker=docker))
    store = Store(settings.data_dir)
    store.cancel_helper("controllerd-self-update-1")
    args = cli.build_parser().parse_args(["build", "--helper=controllerd-self-update-1", "--", str(checkout)])
    args.wait_lock = 5
    assert cli.cmd_build(settings, store, args) == 1
    assert docker.builds == []
    assert not store.helper_cancelled("controllerd-self-update-1")  # used up


def test_failed_or_interrupted_launch_calls_helper_off(settings, checkout, monkeypatch):
    class Launch(FakeDocker):
        outcome = 1

        def own_image(self):
            return "sha256:img"

        def run_detached(self, args, log):
            self.name = args[args.index("--name") + 1]
            assert f"--helper={self.name}" in args
            if self.outcome == "interrupt":
                raise KeyboardInterrupt()
            return self.outcome

    docker = Launch({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    assert ops._self_update(repo) is False
    assert ops.store.helper_cancelled(docker.name)
    docker.outcome = "interrupt"
    with pytest.raises(KeyboardInterrupt):
        ops._self_update(repo)
    assert ops.store.helper_cancelled(docker.name)
    docker.outcome = 0
    assert ops._self_update(repo) is True
    assert not ops.store.helper_cancelled(docker.name)


# 2. repeated wildcards match in linear time
def test_wildcard_patterns_are_linear():
    code = (
        "import sys; sys.path.insert(0, 'src');"
        "from controllerd.dockerignore import DockerIgnore;"
        "print(DockerIgnore(['a*' * 30 + 'b']).excluded('a' * 500))"
    )
    started = time.monotonic()
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
    assert out.stdout.strip() == "False"
    assert time.monotonic() - started < 5


def test_matcher_semantics_kept():
    ig = DockerIgnore(["**/*.md", "build/[a-c]?.txt", "!keep.md", "x/**/y", "[[:digit:]]*.log", "\\[lit]"])
    assert ig.excluded("docs/a.md") and not ig.excluded("keep.md")
    assert ig.excluded("build/b1.txt") and not ig.excluded("build/d1.txt")
    assert ig.excluded("x/y") and ig.excluded("x/p/q/y") and not ig.excluded("xy")
    assert ig.excluded("7err.log") and not ig.excluded("err.log")
    assert ig.excluded("[lit]")


# 3. a stream opened late in a session ends when that session's cookie lapses
def test_stream_ends_when_old_session_lapses(settings, monkeypatch):
    from fastapi.testclient import TestClient

    from controllerd import web
    from controllerd.auth import Users

    settings.session_max_age = 4
    Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
    app = web.create_app(settings, start_scheduler=False)
    console = app.state.console
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: time.sleep(10) or "done")
    with TestClient(app, base_url="https://testserver") as client:
        page = client.get("/login")
        token = page.text.split('name="csrf" value="')[1].split('"')[0]
        client.post("/login", data={"username": "zach", "password": "a long enough password", "csrf": token})
        time.sleep(2.5)  # most of the session used up
        started = time.monotonic()
        with client.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
            body = "".join(resp.iter_text())
        assert time.monotonic() - started < 3
        assert "event: done" not in body


# 4. YAML aliases in include
def test_include_alias(tmp_path, monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "docker-compose.yml").write_text(
        "x-parts: &parts\n"
        "  - child.yaml\n"
        "x-one: &one 'solo.yaml'\n"
        "include: *parts\n"
        "services: {}\n"
    )
    (tmp_path / "child.yaml").write_text("include:\n  - *one\n  - path: *two\nx: &one a.yml\nx2: &two b.yml\n")
    files = Docker(tmp_path).config_files()
    for want in ("child.yaml", "a.yml", "b.yml"):
        assert os.path.normpath(str(tmp_path / want)) in files, want
    assert not any("*" in f for f in files)


# 5. a CLI build's outcome reaches the dashboard snapshot
def test_cli_build_updates_dashboard(settings, checkout, monkeypatch):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(cli, "Ops", lambda s, st, log: Ops(s, st, log, docker=docker))
    store = Store(settings.data_dir)
    Ops(settings, store, lambda _l: None, docker=docker).check(fetch=False)
    assert store.snapshot()["repos"][0]["state"] == engine.OK
    docker.build_code = 1  # the build fails part-way: the service is left incomplete
    args = cli.build_parser().parse_args(["build", "--", str(checkout)])
    args.wait_lock = 5
    assert cli.cmd_build(settings, store, args) == 1
    assert store.snapshot()["repos"][0]["state"] == engine.REBUILD
