"""Regression tests for the third review round's findings."""

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, commit, git

from controllerd import cli, engine
from controllerd.ops import ActionError, Ops
from controllerd.procs import CancelToken
from controllerd.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:  # gone between the checks (ENOENT or ESRCH)
        return False


# 1. SIGTERM stops running commands before the CLI exits
def test_sigterm_stops_children(tmp_path):
    pidfile = tmp_path / "pid"
    script = textwrap.dedent(f"""
        import signal, sys
        from controllerd import cli, procs
        signal.signal(signal.SIGTERM, cli._on_sigterm)
        procs.stream(["sh", "-c", "echo $$ > {pidfile}; exec sleep 60"], lambda l: None)
    """)
    proc = subprocess.Popen([sys.executable, "-c", script], env={**os.environ, "PYTHONPATH": SRC})
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    child = int(pidfile.read_text())
    assert _alive(child)
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=20) == 128 + signal.SIGTERM
    deadline = time.monotonic() + 3
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(child)


# 2. a same-repo dependency on the console is refused inside the container
def test_dependency_on_console_is_refused(settings, checkout):
    docker = FakeDocker(
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}},
        deps={"app": ["controllerd"]},
    )
    settings.in_container = True
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="controllerd \\(this console"):
        ops.build(ops.find("checkout"), ["app"])
    assert docker.builds == [] and docker.detached == []


# 3. dependency checks see the compose config after the merge
class FileDeps(FakeDocker):
    """depends_on read from the checkout, like an included compose file would be."""

    def __init__(self, checkout, *a, **kw):
        super().__init__(*a, **kw)
        self.checkout = checkout

    def compose_services(self):
        f = self.checkout / "app" / "deps"
        self.deps = {"app": f.read_text().split()} if f.exists() else {}
        return super().compose_services()


def test_merge_that_adds_foreign_dependency_is_refused(settings, upstream, checkout, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    commit(other, "Dockerfile", "FROM scratch\n")
    docker = FileDeps(
        checkout,
        {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
         "foreign": {"context": str(other), "dockerfile": "Dockerfile"}},
        running={"app": "app_c"},
    )
    ops, _ = make_ops(settings, docker)
    repo = ops.find("checkout")
    upstream.push("app/deps", "foreign\n")
    with pytest.raises(ActionError, match="foreign"):
        ops.update(repo)
    assert docker.builds == []


# 4. a dependency with a remote build context is not image-only
def test_remote_build_dependency_is_refused(settings, checkout):
    class Remote(FakeDocker):
        def compose_services(self):
            res = super().compose_services()
            res["gitdep"] = {"build": None, "remote_build": True, "depends_on": []}
            return res

    docker = Remote({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}}, deps={"app": ["gitdep"]})
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="gitdep \\(remote build context\\)"):
        ops.build(ops.find("checkout"))


def test_compose_parser_marks_remote_builds(monkeypatch):
    import json
    from controllerd import dockerctl

    cfg = {"services": {
        "remote": {"build": {"context": "https://github.com/x/y.git"}},
        "local": {"build": {"context": "/opt/x", "args": {"A": "1"}}},
        "img": {"image": "redis"},
    }}
    d = dockerctl.Docker("/tmp")
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    svcs = d.compose_services()
    assert svcs["remote"]["remote_build"] and svcs["remote"]["build"] is None
    assert not svcs["img"]["remote_build"] and svcs["img"]["build"] is None
    assert svcs["local"]["build"]["config_hash"]


# 5. records from before image/tree/config tracking are not trusted
def test_legacy_record_is_not_trusted(settings, checkout):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": time.time() - 10 * 86400})
    ops, _ = make_ops(settings, docker)
    head = git(checkout, "rev-parse", "HEAD")
    store = ops.store
    store.write("state.json", {"built": {"app": {"repo": str(checkout), "sha": head, "at": 1, "assumed": False, "dirty": False}}})
    assert ops.status(ops.find("checkout")).stale_services == ["app"]


# 6. image age never vouches for untracked files
def test_untracked_file_is_not_assumed_built(settings, docker_for, checkout):
    built_at = time.time()
    time.sleep(1.1)  # the file comes after the image
    (checkout / "app" / "new.py").write_text("x\n")
    ops, _ = make_ops(settings, docker_for(created={"app_c": built_at, "web_c": built_at}))
    ops.check(fetch=False)
    assert "app" not in ops.store.built()
    assert "web" in ops.store.built()


# 7. compose build settings are part of what was built
def test_build_config_change_makes_service_stale(settings, checkout):
    spec = {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "config_hash": "aaa"}
    docker = FakeDocker({"app": spec})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    assert ops.status(ops.find("checkout")).state == engine.OK
    spec["config_hash"] = "bbb"
    ops, _ = make_ops(settings, docker)
    st = ops.status(ops.find("checkout"))
    assert st.state == engine.REBUILD and st.stale_services == ["app"]


# 8. build inputs outside the checkout block automatic builds
def test_external_dockerfile_blocks(settings, checkout, tmp_path):
    outside = tmp_path / "elsewhere" / "Dockerfile"
    outside.parent.mkdir()
    outside.write_text("FROM scratch\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": str(outside)}})
    ops, _ = make_ops(settings, docker)
    commit(checkout, "app/x", "x")
    st = ops.status(ops.find("checkout"))
    assert any("outside this checkout" in b for b in st.blockers) and not st.auto
    with pytest.raises(ActionError, match="outside the checkout"):
        ops.build(ops.find("checkout"))
    assert docker.builds == []


# 9. a cancelled job changes nothing
def test_cancelled_job_does_not_merge_or_hand_off(settings, docker_for, upstream, checkout):
    token = CancelToken()
    before = git(checkout, "rev-parse", "HEAD")
    upstream.push("app/x", "x")
    docker = docker_for(extra={"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    ops, _ = make_ops(settings, docker, cancel=token)
    repo = ops.find("checkout")
    token.cancel()  # cancelled after discovery (discovery itself stops on a cancelled token)
    from controllerd.procs import Cancelled

    with pytest.raises(Cancelled):
        ops.update(repo)
    with pytest.raises(Cancelled):
        ops.build(repo, ["controllerd"])
    assert git(checkout, "rev-parse", "HEAD") == before
    assert docker.builds == [] and docker.detached == []


# 10. `controllerd update` fails when a repo on main couldn't be checked
def test_cli_update_exit_code_on_fetch_failure(settings, docker_for, checkout, monkeypatch):
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    docker = docker_for()
    # (Ops builds its Docker from the settings: Docker.from_settings)
    monkeypatch.setattr("controllerd.ops.Docker.from_settings", lambda *_a, **_k: docker)

    class Args:
        wait_lock = 0
        dry_run = False
        no_prompt = True

    assert cli.cmd_update(settings, Store(settings.data_dir), Args()) == 1
