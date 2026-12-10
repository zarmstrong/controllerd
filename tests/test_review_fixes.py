"""Regression tests for the first review round's findings."""

import os
import subprocess
import threading
import time

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import auth, engine, procs
from controllerd.auth import RateLimiter, Users
from controllerd.dockerctl import Docker
from controllerd.gitrepo import Git
from controllerd.jobs import FAILED, SUCCEEDED, JobManager
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, lines=None):
    lines = [] if lines is None else lines
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker), lines


# 1. self-update passes values as arguments, never as shell text
def test_self_update_script_takes_values_as_arguments(settings, tmp_path):
    up = Upstream(tmp_path / "s")
    co = up.clone(tmp_path / "control d; touch pwned")
    docker = FakeDocker({"controllerd": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find(str(co)))
    args = docker.detached[0]
    i = args.index("-c")
    script, argv0, logfile = args[i + 1], args[i + 2], args[i + 3]
    assert str(co) not in script and argv0 == "sh"
    assert args[-2:] == ["--", str(co)]
    # Run the same script with a harmless command in place of controllerd.
    log = tmp_path / "self.log"
    rest = ["printf", "%s\n", *args[i + 4:]]
    subprocess.run(["sh", "-c", script, "sh", str(log), *rest], check=True, cwd=tmp_path)
    assert str(co) in log.read_text()
    assert not (tmp_path / "pwned").exists()
    assert logfile.startswith(str(settings.data_dir))


# 2. an interrupted stream never leaves its command running
def test_interrupted_stream_kills_the_command():
    pids = []

    def log(line):
        pids.append(int(line))
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        procs.stream(["sh", "-c", "echo $$; exec sleep 30"], log)
    with pytest.raises(ProcessLookupError):
        os.kill(pids[0], 0)


def test_cancel_stops_the_command():
    token = procs.CancelToken()
    started = time.monotonic()
    threading.Timer(0.3, token.cancel).start()
    with pytest.raises(procs.Cancelled):
        procs.stream(["sh", "-c", "echo hi; exec sleep 30"], lambda _l: None, cancel=token)
    assert time.monotonic() - started < 10


# 3. service names can't become compose options
def test_up_build_ends_options_before_services(monkeypatch):
    seen = []
    monkeypatch.setattr(procs, "stream", lambda cmd, log, cwd=None, cancel=None, env=None, on_start=None: seen.append(cmd) or 0)
    Docker("/tmp").up_build(["--remove-orphans"], lambda _l: None)
    # The options end with --remove-orphans=false (review round 3: controllerd
    # never lets Compose remove orphans), then "--" and the names.
    assert seen[0][-6:] == ["up", "-d", "--build", "--remove-orphans=false", "--", "--remove-orphans"]


# 4. a password change racing a login can't hand out the new fingerprint
def test_login_returns_fingerprint_of_the_hash_it_verified(settings, monkeypatch):
    users = Users(Store(settings.data_dir))
    users.set_password("zach", "the old long password")
    real = auth.verify_password

    def racing(password, encoded):
        ok = real(password, encoded)
        users.set_password("zach", "the new long password")
        return ok

    monkeypatch.setattr(auth, "verify_password", racing)
    fp = users.authenticate("zach", "the old long password")
    monkeypatch.setattr(auth, "verify_password", real)
    assert fp is not None and fp != users.fingerprint("zach")


# 5. concurrent password changes don't lose each other
def test_concurrent_set_password_keeps_every_user(settings):
    users = Users(Store(settings.data_dir))
    names = [f"user{i}" for i in range(6)]
    threads = [threading.Thread(target=users.set_password, args=(n, f"password for {n}!")) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for n in names:
        assert users.authenticate(n, f"password for {n}!")


# 6. the limiter can't grow without bound
def test_limiter_forgets_expired_keys_and_caps_size():
    # Stage 2c: a full table no longer evicts its oldest live keys; keys
    # beyond max_keys are counted in the fallback buckets (bounded too).
    # The intent stays: the exact table never exceeds its cap, and expired
    # keys are forgotten so new ones get exact entries again.
    now = [0.0]
    rl = RateLimiter(limit=1, window=60, max_keys=50, fallback_slots=8, clock=lambda: now[0])
    for i in range(500):
        rl.reserve(f"k{i}")
        assert len(rl) <= 50 and rl.fallback_count() <= 8
    assert rl.blocked("k0") > 0 and rl.blocked("k49") > 0  # live entries kept
    now[0] += 61
    assert rl.blocked("k499") == 0
    assert all(rl.reserve(f"new{i}") == 0 for i in range(50))
    assert len(rl) == 50 and set(rl._hits) == {f"new{i}" for i in range(50)}
    assert rl.fallback_count() <= 8


def test_blocked_ip_records_no_usernames(client_factory):
    client, console = client_factory()
    for i in range(5):
        client.post("/login", data={"username": "zach", "password": "wrong password!!", "csrf": _csrf(client)})
    for i in range(50):
        r = client.post("/login", data={"username": f"u{i}", "password": "x" * 20, "csrf": _csrf(client)})
        assert r.status_code == 429
    assert len(console.user_limiter) == 1
    r = client.post("/login", data={"username": "x" * 5000, "password": "x", "csrf": _csrf(client)})
    assert r.status_code == 429


# 7. attempts are reserved atomically
def test_reserve_is_atomic_under_concurrency():
    rl = RateLimiter(limit=5, window=60)
    results = []
    barrier = threading.Barrier(20)

    def go():
        barrier.wait()
        results.append(rl.reserve("ip"))

    threads = [threading.Thread(target=go) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(0) == 5


# 8. nothing outside the repo root is managed
def test_discovery_skips_contexts_outside_root(settings, tmp_path):
    outside = Upstream(tmp_path.parent / f"{tmp_path.name}-outside").clone(tmp_path.parent / f"{tmp_path.name}-outside-co")
    inside_link = tmp_path / "link"
    inside_link.symlink_to(outside)
    docker = FakeDocker({
        "direct": {"context": str(outside / "app"), "dockerfile": "Dockerfile"},
        "via_link": {"context": str(inside_link / "app"), "dockerfile": "Dockerfile"},
    })
    repos, skipped = engine.discover(docker, str(tmp_path))
    assert repos == []
    assert sorted(s.service for s in skipped) == ["direct", "via_link"]


# 9. significant whitespace in a path is kept
def test_toplevel_keeps_trailing_whitespace(tmp_path):
    for name in ("repo", "repo "):
        (tmp_path / name).mkdir()
        subprocess.run(["git", "init", "-q", str(tmp_path / name)], check=True)
    assert Git.toplevel(str(tmp_path / "repo ")) == str(tmp_path / "repo ")


# 10. a failed fetch blocks actions even when cached refs say "update"
def test_fetch_failure_blocks_update(settings, docker_for, upstream, checkout):
    upstream.push("app/x", "x")
    git(checkout, "fetch", "-q")
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    ops, _ = make_ops(settings, docker_for())
    st = ops.status(ops.find("checkout"))
    assert st.state == engine.UPDATE and not st.auto
    assert any("fetch failed" in b for b in st.blockers)
    with pytest.raises(ActionError, match="fetch failed"):
        ops.update(ops.find("checkout"))
    assert git(checkout, "rev-list", "--count", "HEAD..origin/main") == "1"  # not merged


def test_fetch_failure_blocks_switch(settings, docker_for, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    ops, _ = make_ops(settings, docker_for())
    with pytest.raises(ActionError, match="fetch failed"):
        ops.switch(ops.find("checkout"))
    assert git(checkout, "branch", "--show-current") == "feature"


# 11. a refused switch leaves the checkout where it was
@pytest.mark.parametrize("detached", [False, True])
def test_switch_refuses_diverged_main_before_switching(settings, docker_for, upstream, checkout, detached):
    commit(checkout, "web/local", "local")  # local main ahead of origin
    upstream.push("app/x", "x")
    if detached:
        git(checkout, "checkout", "-q", "--detach", "HEAD~1")
    else:
        git(checkout, "checkout", "-q", "-b", "feature", "HEAD~1")
    before = git(checkout, "rev-parse", "HEAD")
    ops, _ = make_ops(settings, docker_for())
    with pytest.raises(ActionError, match="not on origin/main"):
        ops.switch(ops.find("checkout"))
    assert git(checkout, "rev-parse", "HEAD") == before
    assert git(checkout, "branch", "--show-current") == ("" if detached else "feature")


# 12. a build from uncommitted changes stays flagged after they are reverted
def test_dirty_build_is_stale_after_restore(settings, docker_for, checkout):
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    (checkout / "app" / "Dockerfile").write_text("FROM busybox\n")
    assert ops.build(ops.find("checkout"), ["app"])
    git(checkout, "checkout", "-q", "--", ".")
    st = ops.status(ops.find("checkout"))
    assert st.state == engine.REBUILD and st.stale_services == ["app"]


# 13. jobs can't wedge the manager
def test_failed_submit_rolls_back(settings, monkeypatch):
    store = Store(settings.data_dir)
    jobs = JobManager(store)
    real = store.write
    monkeypatch.setattr(store, "write", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        jobs.submit("check", "t", "u", lambda ctx: None)
    monkeypatch.setattr(store, "write", real)
    job = jobs.submit("check", "t2", "u", lambda ctx: None)
    _wait(jobs, job.id)
    assert jobs.get(job.id).status == SUCCEEDED


def test_job_survives_log_failure(settings):
    jobs = JobManager(Store(settings.data_dir))

    def fn(ctx):
        ctx._fh.close()
        ctx.log("after close")
        raise RuntimeError("boom")

    job = jobs.submit("check", "t", "u", fn)
    _wait(jobs, job.id)
    assert jobs.get(job.id).status == FAILED and jobs.current() is None
    assert jobs.submit("check", "again", "u", lambda ctx: None)


# 14. "update all" fails when a build fails
def test_update_all_job_fails_when_a_build_fails(client_factory, upstream, docker):
    upstream.push("app/x", "x")
    docker.build_code = 1
    client, _ = client_factory()
    _login(client)
    token = _page_csrf(client)
    job = _wait_http(client, client.post("/api/update-all", headers={"X-CSRF-Token": token}).json()["job"]["id"])
    assert job["status"] == "failed" and job["summary"] == "0 of 1 repo(s) built"


# -- helpers ------------------------------------------------------------------
import re  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from controllerd.web import create_app  # noqa: E402


@pytest.fixture
def docker(docker_for):
    return docker_for()


@pytest.fixture
def client_factory(settings, docker):
    clients = []

    def make():
        Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
        app = create_app(settings, start_scheduler=False,
                         ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
        c = TestClient(app, base_url="http://testserver")
        c.__enter__()
        clients.append(c)
        return c, app.state.console

    yield make
    for c in clients:
        c.__exit__(None, None, None)


def _csrf(client):
    return re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)


def _login(client):
    client.post("/login", data={"username": "zach", "password": "a long enough password", "csrf": _csrf(client)})


def _page_csrf(client):
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)


def _wait(jobs, job_id, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline and jobs.get(job_id).status == "running":
        time.sleep(0.02)


def _wait_http(client, job_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()["job"]
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")
