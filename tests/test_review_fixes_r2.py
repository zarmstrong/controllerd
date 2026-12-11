"""Regression tests for the second review round's findings."""

import os
import signal
import subprocess
import time

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import engine, procs
from controllerd.jobs import MAX_HISTORY, JobManager
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, lines=None):
    lines = [] if lines is None else lines
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker), lines


def _gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    # A zombie still answers kill(0); check its state.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] == "Z"
    except OSError:  # gone between the checks (ENOENT or ESRCH)
        return True


def _wait_gone(pid, timeout=3.0):
    # SIGKILL is delivered asynchronously; give the kernel a moment.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _gone(pid):
            return True
        time.sleep(0.05)
    return _gone(pid)


# 1. a tag named like the remote branch is never used
def test_tag_cannot_shadow_remote_branch(settings, docker_for, upstream, checkout):
    evil = commit(checkout, "web/evil", "evil")  # local-only commit
    git(checkout, "tag", "origin/main", evil)
    git(checkout, "reset", "-q", "--hard", "HEAD~1")
    real = upstream.push("app/x", "x")
    ops, _ = make_ops(settings, docker_for())
    st = ops.status(ops.find("checkout"))
    assert st.remote_head == real and st.behind == 1
    assert ops.update(ops.find("checkout"))
    assert git(checkout, "rev-parse", "HEAD") == real


# 2. dependencies from other checkouts are refused
def test_dependency_from_another_checkout_is_refused(settings, tmp_path):
    a = Upstream(tmp_path / "a").clone(tmp_path / "a-co")
    b = Upstream(tmp_path / "b").clone(tmp_path / "b-co")
    docker = FakeDocker(
        {"web": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
         "migrate": {"context": str(a / "web"), "dockerfile": "Dockerfile"},
         "other": {"context": str(b / "app"), "dockerfile": "Dockerfile"}},
        running={"web": "web_c", "other": "other_c"},
        deps={"web": ["migrate", "db"], "migrate": ["other"]},
        image_only=["db"],
    )
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="dependencies it can't vouch for: other"):
        ops.build(ops.find("a-co"))
    assert docker.builds == []
    docker.deps = {"web": ["migrate", "db"]}  # same-repo and image-only deps are fine
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("a-co"))
    assert docker.builds == [["web"]]


# 3/4/5. process groups are stopped completely
def test_stream_stops_descendants_after_leader_exits():
    pids = []

    def log(line):
        pids.append(int(line))
        if len(pids) == 1:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        procs.stream(["sh", "-c", "(trap '' TERM; echo $(exec sh -c 'echo $PPID'); sleep 60) & wait"], log)
    time.sleep(0.2)
    assert pids and _wait_gone(pids[0])


def test_run_timeout_stops_descendants(tmp_path):
    pidfile = tmp_path / "pid"
    res = procs.run(["sh", "-c", f"(trap '' TERM; echo $$ > /dev/null; sh -c 'echo $$ > {pidfile}; exec sleep 60') & wait"], timeout=1)
    assert res.returncode == 124
    for _ in range(50):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    assert _wait_gone(int(pidfile.read_text()))


def test_cancel_escalates_to_sigkill():
    token = procs.CancelToken(grace=0.5)
    started = time.monotonic()

    def log(_line):
        token.cancel()

    with pytest.raises(procs.Cancelled):
        procs.stream(["sh", "-c", "trap '' TERM; echo go; while :; do sleep 0.1; done"], log, cancel=token)
    assert time.monotonic() - started < 5


# 6. a missing default branch is created from the configured remote only
def test_switch_creates_default_branch_from_configured_remote(settings, docker_for, upstream, checkout, tmp_path):
    other = Upstream(tmp_path / "other")
    other.push("app/other", "other remote")
    git(checkout, "remote", "add", "fork", str(other.bare))
    git(checkout, "fetch", "-q", "fork")
    git(checkout, "config", "checkout.defaultRemote", "fork")
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "branch", "-q", "-D", "main")
    real = upstream.push("app/x", "x")
    ops, _ = make_ops(settings, docker_for())
    assert ops.switch(ops.find("checkout"))
    assert git(checkout, "rev-parse", "HEAD") == real
    assert git(checkout, "rev-parse", "--abbrev-ref", "main@{upstream}") == "origin/main"


# 7. untracked build inputs are part of what was built
def test_untracked_input_removed_after_build_is_stale(settings, docker_for, checkout):
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    (checkout / "app" / "extra.py").write_text("print('x')\n")
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.status(ops.find("checkout")).state == engine.OK
    (checkout / "app" / "extra.py").unlink()
    st = ops.status(ops.find("checkout"))
    assert st.state == engine.REBUILD and st.stale_services == ["app"]


# 8. submodules block automatic updates
def test_submodules_block_updates(settings, docker_for, upstream, checkout):
    upstream.push(".gitmodules", '[submodule "lib"]\n\tpath = lib\n\turl = ../lib.git\n')
    ops, _ = make_ops(settings, docker_for())
    st = ops.status(ops.find("checkout"))
    assert st.state == engine.UPDATE and not st.auto
    assert any("submodules" in b for b in st.blockers)


# 9. a record stops counting once the running image was replaced elsewhere
def test_replaced_image_invalidates_build_record(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": time.time() - 10 * 86400})
    ops, _ = make_ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    ops.store.record_build("app", str(checkout), head, image="sha256:built-by-us")
    docker.image_ids["app_c"] = "sha256:rolled-back-by-hand"
    st = ops.status(ops.find("checkout"))
    assert st.stale_services == ["app"]  # falls back to image age, which is older than HEAD


# 10. additional build contexts in the repo are build inputs
def test_additional_contexts_are_tracked(checkout):
    paths, external, _ = engine._service_paths(str(checkout), str(checkout / "app"), "Dockerfile", [str(checkout / "web")])
    assert [p for p in paths if not p.endswith(("Dockerfile", ".dockerignore"))] == ["app", "web"] and external == []
    # Nested additional contexts stay separate inputs, filtered by their own .dockerignore.
    paths, _, ignores = engine._service_paths(str(checkout), str(checkout), "Dockerfile", [str(checkout / "web")])
    assert "web" in paths and ignores["web"] == [str(checkout / "web" / ".dockerignore")]


# 11. update-all fails when repos on main couldn't be checked
def test_update_all_reports_fetch_failures(settings, docker_for, checkout):
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    ops, _ = make_ops(settings, docker_for())
    results = ops.update_all()
    assert len(results) == 1 and results[0][1].startswith("failed: fetch failed")


def test_update_all_ignores_fetch_failure_on_other_branch(settings, docker_for, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    ops, _ = make_ops(settings, docker_for())
    assert ops.update_all() == []


# 12. a failed scheduled submission doesn't stop the schedule
def test_scheduler_survives_submit_errors(settings, monkeypatch):
    from controllerd.web import Console

    settings.check_interval = 1
    console = Console(settings)
    calls = []

    def submit(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk full")
        console.stop()

    monkeypatch.setattr(console.jobs, "submit", submit)
    import threading

    t = threading.Thread(target=console.scheduler)
    t.start()
    t.join(10)
    assert not t.is_alive() and len(calls) == 2


# 13. pruned jobs take their logs with them
def test_pruned_jobs_delete_their_logs(settings):
    store = Store(settings.data_dir)
    jobs = JobManager(store)
    for i in range(MAX_HISTORY + 3):
        job = jobs.submit("check", f"t{i}", "u", lambda ctx: None)
        while jobs.get(job.id) and jobs.get(job.id).status == "running":
            time.sleep(0.005)
    logs = list(store.logs.glob("job-*.log"))
    assert len(logs) == MAX_HISTORY


def test_self_update_logs_are_capped(settings, tmp_path):
    from controllerd import ops as ops_mod

    up = Upstream(tmp_path / "s")
    co = up.clone(tmp_path / "controllerd")
    docker = FakeDocker({"controllerd": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    ops, _ = make_ops(settings, docker)
    for i in range(15):
        (settings.data_dir / "logs" / f"self-update-2026010{i:02d}.log").write_text("x")
    assert ops.build(ops.find("controllerd"))
    # SELF_UPDATE_LOGS - 1 old ones kept, plus the new helper's, which the
    # console now creates itself before the launch (stage 3b, review r1 #2).
    assert len(list((settings.data_dir / "logs").glob("self-update-*.log"))) == ops_mod.SELF_UPDATE_LOGS
