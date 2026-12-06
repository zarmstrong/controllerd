"""Regression tests for the fourth review round's findings."""

import json
import subprocess
import threading
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.jobs import JobManager
from controllerd.ops import ActionError, Ops
from controllerd.procs import Cancelled, CancelToken, stream
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. building the whole repo can't rebuild the console through a dependency
def test_whole_repo_build_with_dependency_on_console_is_refused(settings, checkout):
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        deps={"app": ["controllerd"]},
    )
    settings.in_container = True
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="this console"):
        ops.build(ops.find("checkout"))
    assert docker.builds == [] and docker.detached == []


def test_console_alone_still_self_updates(settings, checkout):
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    assert docker.builds == [] and len(docker.detached) == 1


# 2. shutting the server down stops the running job's commands
def test_shutdown_cancels_running_job(settings, tmp_path):
    pidfile = tmp_path / "pid"
    jobs = JobManager(Store(settings.data_dir))

    def fn(ctx):
        stream(["sh", "-c", f"echo $$ > {pidfile}; exec sleep 60"], ctx.log, cancel=ctx.cancel)

    job = jobs.submit("build", "t", "u", fn)
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    started = time.monotonic()
    jobs.shutdown()
    assert time.monotonic() - started < 15
    assert jobs.get(job.id).status == "cancelled"
    pid = int(pidfile.read_text())
    assert subprocess.run(["kill", "-0", str(pid)], capture_output=True).returncode != 0


# 3. a cancelled check saves nothing
def test_cancelled_check_raises_and_saves_nothing(settings, docker_for):
    token = CancelToken()
    token.cancel()
    ops, _ = make_ops(settings, docker_for(), cancel=token)
    with pytest.raises(Cancelled):
        ops.check(fetch=True)
    assert ops.store.snapshot() is None


def test_cancel_stops_parallel_fetches(settings, docker_for, checkout, tmp_path):
    # A remote helper that hangs stands in for a slow GitHub fetch.
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 60\n")
    slow.chmod(0o755)
    git(checkout, "remote", "set-url", "origin", f"ext::{slow}")
    git(checkout, "config", "protocol.ext.allow", "always")
    token = CancelToken(grace=1)
    ops, _ = make_ops(settings, docker_for(), cancel=token)
    threading.Timer(1.0, token.cancel).start()
    started = time.monotonic()
    with pytest.raises(Cancelled):
        ops.check(fetch=True)
    assert time.monotonic() - started < 10
    assert ops.store.snapshot() is None


# 4. edits to an untracked build input count; .dockerignored files don't
def test_untracked_content_change_is_stale(settings, docker_for, checkout):
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    gen = checkout / "app" / "generated.py"
    gen.write_text("v1\n")
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK
    gen.write_text("v2\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_dockerignored_untracked_files_are_ignored(settings, docker_for, checkout):
    commit(checkout, "app/.dockerignore", "*.log\nnotes/\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "run.log").write_text("x\n")
    (checkout / "app" / "notes").mkdir()
    (checkout / "app" / "notes" / "a.md").write_text("x\n")
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK
    (checkout / "app" / "real.py").write_text("x\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 5. a record without an image ID is not trusted
def test_record_without_image_is_not_trusted(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": time.time() - 10 * 86400})
    ops, _ = make_ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    ops.store.record_build("app", str(checkout), head, image="")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. edits made while docker builds don't get recorded as built
def test_edit_during_build_is_stale(settings, checkout):
    class EditingDocker(FakeDocker):
        def up_build(self, services, log, cancel=None):
            (checkout / "app" / "Dockerfile").write_text("FROM scratch\n# edited mid-build\n")
            return super().up_build(services, log, cancel)

    docker = EditingDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, lines = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    assert any("changed during the build" in l for l in lines)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 7. same-repo dependencies with outside inputs are refused
def test_same_repo_dependency_with_external_dockerfile_is_refused(settings, checkout, tmp_path):
    outside = tmp_path / "outside.Dockerfile"
    outside.write_text("FROM scratch\n")
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "migrate": {"context": str(checkout / "web"), "dockerfile": str(outside)}},
        running={"app": "app_c"},
        deps={"app": ["migrate"]},
    )
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="migrate \\(builds from"):
        ops.build(ops.find("checkout"))
    assert docker.builds == []


# 8. services built FROM another service's image follow its changes
def test_service_context_base_change_makes_consumer_stale(settings, checkout):
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "service_contexts": ["base"]},
         "base": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        running={"app": "app_c"},
    )
    ops, _ = make_ops(settings, docker)
    repo = ops.find("checkout")
    assert [[p for p in s.paths if not p.endswith(("Dockerfile", ".dockerignore"))] for s in repo.services] == [["app", "web"]]
    assert ops.build(repo)
    commit(checkout, "web/base.txt", "new base layer")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_compose_parser_reads_service_contexts(monkeypatch):
    from controllerd import dockerctl

    cfg = {"services": {"app": {"build": {"context": "/opt/x", "additional_contexts": {"base": "service:base", "x": "/opt/x/y"}}}}}
    d = dockerctl.Docker("/tmp")
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    build = d.compose_services()["app"]["build"]
    assert build["service_contexts"] == ["base"] and build["extra_contexts"] == ["/opt/x/y"]


# 9. concurrent checks announce a state once
def test_concurrent_notify_sends_once(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    snap = {"repos": [{"path": "/opt/x", "name": "x", "state": engine.UPDATE, "remote_head": "abc", "behind": 1,
                       "default_branch": "main", "blockers": [], "head": "a", "stale_services": [], "branch": "main",
                       "error": ""}]}
    sent = []

    def slow_sender(url, content):
        time.sleep(0.5)
        sent.append(content)

    threads = [threading.Thread(target=notify.notify, args=(settings, store, snap, lambda _l: None, slow_sender)) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sent) == 1
