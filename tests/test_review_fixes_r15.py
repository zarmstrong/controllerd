"""Regression tests for the fifteenth review round's findings."""

import asyncio
import os
import subprocess
import time

import pytest
from conftest import FakeDocker, commit, git
from test_web import app, client, docker, login  # noqa: F401 - fixtures

from controllerd import engine, procs
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a repeated signal never makes uvicorn skip the lifespan shutdown
def test_repeat_signal_does_not_force_exit():
    import uvicorn

    from controllerd.cli import console_server

    requests = []

    class FakeConsole:
        def request_shutdown(self):
            requests.append(1)

    class App:
        class state:
            console = FakeConsole()

    server = console_server(uvicorn.Config(App()))
    server.handle_exit(2, None)
    server.handle_exit(2, None)  # impatient second Ctrl-C
    assert server.should_exit and not server.force_exit and len(requests) == 2


# 2. a signal during timeout cleanup is raised, not swallowed
def test_signal_during_timeout_cleanup_is_raised(monkeypatch):
    real = procs._stop_group

    def stop_and_signal(proc, grace):
        procs.deliver(SystemExit(143))  # SIGTERM lands while cleanup runs
        real(proc, 0.5)

    monkeypatch.setattr(procs, "_stop_group", stop_and_signal)
    with pytest.raises(SystemExit):
        procs.run(["sleep", "30"], timeout=0.3)


# 3. edits inside a dirty submodule count
def test_dirty_submodule_edit_is_stale(settings, docker_for, checkout, tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    git(lib, "init", "-q")
    commit(lib, "a.py", "a\n")
    subprocess.run(["git", "-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                    str(lib), "app/lib"], check=True, capture_output=True)
    git(checkout, "commit", "-q", "-m", "submodule")
    sub = checkout / "app" / "lib"
    (sub / "a.py").write_text("dirty 1\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (sub / "a.py").write_text("dirty 2\n")  # parent diff still says "<sha>-dirty"
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. without a record, a secret replaced after the image means stale
def test_fallback_secret_newer_than_image_is_stale(settings, checkout, tmp_path):
    built_at = time.time()
    time.sleep(1.1)
    secret = tmp_path / "tok"
    secret.write_text("new\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                                 "secret_files": [str(secret)]}}, created={"app_c": built_at})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 5. a local action doesn't paper over an unresolved fetch failure
def test_refresh_keeps_unresolved_fetch_error(settings, docker_for, checkout):
    from controllerd.web import Console

    docker = docker_for()
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None)})()
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    console.ops_factory(ctx).check(fetch=True)
    assert console.store.snapshot()["repos"][0]["error"].startswith("fetch failed")
    ops = console.ops_factory(ctx)
    assert ops.build(ops.find("checkout"))  # a local rebuild, no fetch
    console._refresh(ops, {str(checkout)})
    row = console.store.snapshot()["repos"][0]
    assert row["error"].startswith("fetch failed") and row["state"] == engine.ERROR


# 6. log streaming reads off the event loop
def test_stream_reads_off_the_event_loop(app, client, settings):  # noqa: F811
    login(client)
    console = app.state.console
    on_loop = []
    real_read, real_get = console.jobs.read_log, console.jobs.get

    def running_loop():
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def read_log(job_id, offset=0):
        on_loop.append(running_loop())
        return real_read(job_id, offset)

    def get(job_id):
        on_loop.append(running_loop())
        return real_get(job_id)

    job = console.jobs.submit("check", "t", "u", lambda ctx: ctx.log("hello"))
    for _ in range(100):
        if console.jobs.get(job.id).status != "running":
            break
        time.sleep(0.05)
    console.jobs.read_log, console.jobs.get = read_log, get
    with client.stream("GET", f"/api/jobs/{job.id}/stream") as r:
        body = "".join(r.iter_text())
    assert "hello" in body and on_loop and not any(on_loop)
