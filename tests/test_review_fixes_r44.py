"""Regression tests for the forty-fourth review round's findings."""

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from conftest import FakeDocker

from controllerd import engine
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a stopped consumer started along: a base edited during the build counts
def test_started_consumer_base_changed_during_build(settings, checkout):
    services = {
        "app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
        "base": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"},
        "consumer": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                     "service_contexts": ["base"]},
    }

    class Starting(FakeDocker):
        def up_build(self, svcs, log, cancel=None):
            self.builds.append(list(svcs))
            self.running_map["consumer"] = "consumer_c"
            time.sleep(0.05)
            with open(checkout / "web" / "Dockerfile", "a") as fh:
                fh.write("# base edited\n")  # after consumer's image was built
            return 0

    docker = Starting(services, running={"app": "app_c"}, deps={"app": ["consumer"], "consumer": ["base"]})
    ops, _ = make_ops(settings, docker)
    ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["consumer"]["tree"] == engine.CHANGED_DURING_BUILD


# 2. an ignore file created after discovery stops the build
def test_new_dockerfile_ignore_refused(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    repo = ops.find("checkout")
    (checkout / "app" / "Dockerfile.dockerignore").write_text("*.md\n")
    with pytest.raises(ActionError, match="changed since the check"):
        ops.build(repo, ["app"])
    assert docker.builds == []


# 3. an interrupted CLI action doesn't wait on a held notify lock
def test_interrupt_does_not_wait_for_notify_lock(tmp_path):
    data = tmp_path / "data"
    script = tmp_path / "run.py"
    script.write_text(textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {os.path.abspath("src")!r})
        from controllerd import cli
        from controllerd.config import Settings
        from controllerd.store import Store

        class Slow:
            def __init__(self, *a, **k):
                pass
            def find(self, repo):
                return repo
            find_for_action = find  # cmd_build's lookup (the stack check only when not found)
            def target_gate(self, action):  # stage 3c: cmd_build's binding check (matched)
                pass
            def build(self, *a, **k):
                print("building", flush=True)
                time.sleep(60)

        cli.Ops = Slow
        settings = Settings.from_env()
        args = cli.build_parser().parse_args(["build", "--", "x"])
        args.wait_lock = 5
        cli.cmd_build(settings, Store(settings.data_dir), args)
    """))
    env = dict(os.environ, CONTROLLERD_DATA_DIR=str(data), CONTROLLERD_ENV_FILE=str(tmp_path / "none"))
    store = Store(data)
    with store.lock("notify"):  # a check sending to Discord
        proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, env=env, text=True)
        try:
            assert proc.stdout.readline().strip() == "building"
            started = time.monotonic()
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=20)
            assert time.monotonic() - started < 15
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


# 4. a log stream ends when the session it was opened with lapses
def test_stream_ends_at_session_expiry(settings, monkeypatch):
    from fastapi.testclient import TestClient

    from controllerd import web
    from controllerd.auth import Users

    settings.session_max_age = 1
    Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
    app = web.create_app(settings, start_scheduler=False)
    console = app.state.console
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: time.sleep(8) or "done")
    with TestClient(app, base_url="https://testserver") as client:
        page = client.get("/login")
        token = page.text.split('name="csrf" value="')[1].split('"')[0]
        client.post("/login", data={"username": "zach", "password": "a long enough password", "csrf": token})
        started = time.monotonic()
        with client.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
            body = "".join(resp.iter_text())
        assert time.monotonic() - started < 6
        assert "event: done" not in body
    console.jobs.get(job.id)
