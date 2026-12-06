"""Regression tests for the twenty-second review round's findings."""

import os
import re
import signal
import threading
import time

import pytest
from conftest import FakeDocker, git
from test_web import PASSWORD, app, client, docker, login  # noqa: F401 - fixtures

from controllerd import engine, procs
from controllerd.auth import Users
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. tracked edits made after the update's check are not deployed automatically
def test_edit_after_check_stops_automatic_build(settings, docker_for, upstream, checkout, monkeypatch):
    upstream.push("app/new.py", "new\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    real = Ops._refind

    def refind_then_edit(self, repo):
        with open(checkout / "app" / "Dockerfile", "a") as fh:
            fh.write("# edited meanwhile\n")  # an editor saves during rediscovery
        return real(self, repo)

    monkeypatch.setattr(Ops, "_refind", refind_then_edit)
    with pytest.raises(ActionError, match="changed since the check"):
        ops.update(ops.find("checkout"))
    assert docker.builds == []


def test_manual_rebuild_still_builds_local_edits(settings, docker_for, checkout):
    with open(checkout / "app" / "Dockerfile", "a") as fh:
        fh.write("# local tweak\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])


# 2. a signal right after the command finished still stops its leftovers
def test_signal_after_completion_stops_leftovers(tmp_path):
    pidfile = tmp_path / "bg.pid"

    class SignalAtDetach(procs.CancelToken):
        def detach(self, proc):
            super().detach(proc)
            procs.deliver(SystemExit(143))  # SIGTERM lands right here

    script = f"sleep 30 >/dev/null 2>&1 & echo $! > {pidfile}"
    try:
        with pytest.raises(SystemExit):
            procs.run(["sh", "-c", script], timeout=10, cancel=SignalAtDetach())
        pid = int(pidfile.read_text())
        for _ in range(50):
            if not os.path.exists(f"/proc/{pid}") or open(f"/proc/{pid}/stat").read().split()[2] == "Z":
                break
            time.sleep(0.1)
        else:
            pytest.fail("background child survived")
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


# 3. a password change ends open log streams
def test_password_change_ends_open_stream(app, client, settings, monkeypatch):  # noqa: F811
    from controllerd import web

    monkeypatch.setattr(web, "AUTH_RECHECK", 0.2)
    login(client)
    console = app.state.console

    def slow(ctx):
        for i in range(40):
            ctx.log(f"line {i}")
            time.sleep(0.1)

    job = console.jobs.submit("check", "slow", "zach", slow)
    threading.Timer(0.6, lambda: Users(Store(settings.data_dir)).set_password("zach", PASSWORD + " changed")).start()
    started = time.monotonic()
    with client.stream("GET", f"/api/jobs/{job.id}/stream") as r:
        body = "".join(r.iter_text())
    assert "event: done" not in body and time.monotonic() - started < 3.5
    console.jobs.cancel_current()


# 4. an action that resolves an announced state clears its notice record
def test_refresh_clears_resolved_notice_record(settings, docker_for, checkout):
    from controllerd.web import Console

    docker = docker_for()
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None)})()
    console.ops_factory(ctx).check(fetch=False)
    path = str(checkout)
    console.store.write("notified.json", {path: "rebuild:abc:app", path + "#error": "1", "/other": "update:x"})
    console._refresh(console.ops_factory(ctx), {path})  # the repo is OK now
    notified = console.store.read("notified.json", {})
    assert path not in notified and path + "#error" not in notified and notified["/other"] == "update:x"


# 5. "ready" counts only repos an update would actually act on
def test_ready_count_excludes_blocked_repos(app, client, upstream, checkout):  # noqa: F811
    upstream.push("app/new.py", "new\n")
    with open(checkout / "app" / "Dockerfile", "a") as fh:
        fh.write("# uncommitted\n")  # blocks the update
    login(client)
    console = app.state.console
    ops = Ops(console.settings, console.store, lambda _l: None, docker=FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}}))
    ops.check(fetch=True)
    row = console.store.snapshot()["repos"][0]
    assert row["state"] == engine.UPDATE and row["blockers"]
    html = client.get("/").text
    ready = re.search(r'<span class="stat-num">(\d+)</span>', html).group(1)
    assert ready == "0"
