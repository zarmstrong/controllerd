"""Regression tests for the fifth review round's findings."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import CHILD_PYTHONPATH, FakeDocker, commit, git

from controllerd import engine, notify
from controllerd.dockerignore import DockerIgnore
from controllerd.ops import Ops
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. SIGTERM to `serve` cancels the job even while a log stream is open
SERVE_SCRIPT = """
import http.cookiejar, re, sys, threading, time, urllib.parse, urllib.request
from controllerd import cli, procs, web
from controllerd.auth import Users
from controllerd.config import Settings
from controllerd.store import Store

PIDFILE, PORT, FLAG = sys.argv[1], int(sys.argv[2]), sys.argv[3]
settings = Settings.from_env()
Users(Store(settings.data_dir)).set_password("zach", "a long enough test password")
orig = web.create_app

def create_app(s, **kw):
    app = orig(s, **kw)
    console = app.state.console
    def fn(ctx):
        procs.stream(["sh", "-c", f"echo $$ > {PIDFILE}; exec sleep 120"], ctx.log, cancel=ctx.cancel)
    job = console.jobs.submit("build", "t", "u", fn)

    def open_stream():
        time.sleep(1.5)
        base = f"http://127.0.0.1:{PORT}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        page = opener.open(base + "/login").read().decode()
        csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
        body = urllib.parse.urlencode({"username": "zach", "password": "a long enough test password", "csrf": csrf}).encode()
        opener.open(base + "/login", data=body)
        resp = opener.open(base + f"/api/jobs/{job.id}/stream", timeout=120)
        resp.readline()
        open(FLAG, "w").write("open")
        try:
            resp.read()
        except Exception:
            pass

    threading.Thread(target=open_stream, daemon=True).start()
    return app

web.create_app = create_app
sys.exit(cli.main(["serve", "--host", "127.0.0.1", "--port", str(PORT)]))
"""


def test_serve_sigterm_cancels_job_with_open_stream(tmp_path):
    pidfile, flag = tmp_path / "pid", tmp_path / "stream-open"
    env = {**os.environ, "PYTHONPATH": CHILD_PYTHONPATH, "CONTROLLERD_DATA_DIR": str(tmp_path / "data"),
           "CONTROLLERD_CHECK_INTERVAL": "0", "CONTROLLERD_COOKIE_SECURE": "0",
           "CONTROLLERD_ALLOWED_HOSTS": '["127.0.0.1:18731"]'}  # the Host urllib sends below
    proc = subprocess.Popen([sys.executable, "-c", SERVE_SCRIPT, str(pidfile), "18731", str(flag)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if flag.exists() and pidfile.exists() and pidfile.read_text().strip():
                break
            time.sleep(0.05)
        assert flag.exists(), "log stream never opened"
        child = int(pidfile.read_text())
        started = time.monotonic()
        proc.terminate()
        proc.wait(timeout=40)
        assert time.monotonic() - started < 25
    finally:
        if proc.poll() is None:
            proc.kill()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and subprocess.run(["kill", "-0", str(child)], capture_output=True).returncode == 0:
        time.sleep(0.1)
    assert subprocess.run(["kill", "-0", str(child)], capture_output=True).returncode != 0


def test_begin_shutdown_ends_streams_and_cancels(settings):
    from controllerd.web import Console

    console = Console(settings)
    started = threading.Event()

    def fn(ctx):
        started.set()
        while True:
            ctx.cancel.check()
            time.sleep(0.05)

    job = console.jobs.submit("build", "t", "u", fn)
    started.wait(5)
    console.begin_shutdown()
    assert console.stopping
    for _ in range(100):
        if console.jobs.get(job.id).status != "running":
            break
        time.sleep(0.05)
    assert console.jobs.get(job.id).status == "cancelled"


# 2. .dockerignore follows docker's rules, not git's
@pytest.mark.parametrize("patterns,path,excluded", [
    (["*.log"], "a.log", True),
    (["*.log"], "sub/a.log", False),  # docker anchors at the root; git would exclude this
    (["**/*.log"], "sub/deep/a.log", True),
    (["notes"], "notes/a.md", True),  # a matching directory excludes its contents
    (["/root.md"], "root.md", True),
    (["*", "!keep.txt"], "keep.txt", False),
    (["*", "!keep.txt"], "other.txt", True),
    (["docs/**", "!docs/keep/**"], "docs/keep/a.md", False),
    (["# comment", "", "build"], "build/x", True),
])
def test_dockerignore_matches_docker_semantics(patterns, path, excluded):
    assert DockerIgnore(patterns).excluded(path) is excluded


def test_nested_file_matching_unanchored_pattern_counts(settings, docker_for, checkout):
    commit(checkout, "app/.dockerignore", "*.log\n")
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "top.log").write_text("x\n")
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK
    (checkout / "app" / "sub").mkdir()
    (checkout / "app" / "sub" / "nested.log").write_text("x\n")  # docker sends this one
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 3. local changes without a build record mean stale, not up to date
def test_untracked_file_without_record_is_stale(settings, docker_for, checkout):
    built_at = time.time()
    time.sleep(1.1)  # the file comes after the image
    (checkout / "app" / "new.py").write_text("x\n")
    ops, _ = make_ops(settings, docker_for(created={"app_c": built_at, "web_c": built_at}))
    st = ops.status(ops.find("checkout"), fetch=False)
    assert st.stale_services == ["app"] and st.state == engine.REBUILD


def test_untracked_file_older_than_image_is_assumed_built(settings, docker_for, checkout):
    (checkout / "app" / "old.py").write_text("x\n")
    time.sleep(1.1)
    built_at = time.time()  # the image was built after the file appeared
    ops, _ = make_ops(settings, docker_for(created={"app_c": built_at, "web_c": built_at}))
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK
    ops.check(fetch=False)
    assert ops.store.built()["app"]["tree"]  # recorded with the local change
    (checkout / "app" / "old.py").write_text("changed\n")
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 4. cancelling update() stops its fetch
def test_cancel_stops_single_repo_fetch(settings, docker_for, checkout, tmp_path):
    slow = tmp_path / "slow.sh"
    slow.write_text("#!/bin/sh\nsleep 60\n")
    slow.chmod(0o755)
    git(checkout, "remote", "set-url", "origin", f"ext::{slow}")
    git(checkout, "config", "protocol.ext.allow", "always")
    token = CancelToken(grace=1)
    ops, _ = make_ops(settings, docker_for(), cancel=token)
    repo = ops.find("checkout")
    threading.Timer(1.0, token.cancel).start()
    started = time.monotonic()
    with pytest.raises(Cancelled):
        ops.update(repo)
    assert time.monotonic() - started < 10


# 5. permission changes to untracked inputs count
def test_untracked_mode_change_is_stale(settings, docker_for, checkout):
    script = checkout / "app" / "run.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o644)
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK
    script.chmod(0o755)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. an older check can't overwrite a newer one's notice record
def test_older_check_does_not_undo_newer_notice(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    repo = {"path": "/opt/x", "name": "x", "state": engine.UPDATE, "remote_head": "abc", "behind": 1,
            "default_branch": "main", "blockers": [], "head": "a", "stale_services": [], "branch": "main", "error": ""}
    sent = []
    sender = lambda url, content: sent.append(content)  # noqa: E731
    newer = {"started_at": 200.0, "checked_at": 201, "repos": [repo]}
    older = {"started_at": 100.0, "checked_at": 101, "repos": []}
    assert notify.notify(settings, store, newer, lambda _l: None, sender) == 1
    assert notify.notify(settings, store, older, lambda _l: None, sender) == 0
    again = {"started_at": 300.0, "checked_at": 301, "repos": [repo]}
    assert notify.notify(settings, store, again, lambda _l: None, sender) == 0
    assert len(sent) == 1


# 7. the "Last check" line is a refreshable partial
def test_checked_at_partial_and_refresh(settings):
    js = (Path(SRC) / "controllerd" / "static" / "app.js").read_text()
    assert 'refresh("checked-at")' in js
    assert (Path(SRC) / "controllerd" / "templates" / "_checked-at.html").exists()
