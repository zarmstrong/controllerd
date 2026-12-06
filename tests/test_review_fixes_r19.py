"""Regression tests for the nineteenth review round's findings."""

import json
import subprocess

from conftest import FakeDocker, commit, git

from controllerd import engine, procs
from controllerd.dockerctl import Docker
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


def compose_json(monkeypatch, cfg):
    d = Docker("/tmp")
    monkeypatch.setattr(d, "_compose", lambda *a: subprocess.CompletedProcess(a, 0, json.dumps(cfg), ""))
    return d.compose_services()


# 1. an inline Dockerfile uses no Dockerfile-specific ignore file
def test_inline_dockerfile_has_no_dockerfile(monkeypatch):
    svc = compose_json(monkeypatch, {"services": {"app": {"build": {
        "context": "/opt/x", "dockerfile": "Dockerfile", "dockerfile_inline": "FROM scratch\nCOPY . /\n"}}}})
    assert svc["app"]["build"]["dockerfile"] == ""


def test_inline_dockerfile_ignores_context_specific_ignore_file(settings, checkout):
    app = checkout / "app"
    (app / "Dockerfile.dockerignore").write_text("gen.txt\n")
    (app / "gen.txt").write_text("1\n")
    docker = FakeDocker({"app": {"context": str(app), "dockerfile": ""}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    (app / "gen.txt").write_text("2\n")  # buildx sends it: the inline recipe can COPY it
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 2. the record holds the image of the container running after the build
def test_record_follows_renamed_container(settings, checkout):
    class Renaming(FakeDocker):
        def up_build(self, services, log, cancel=None):
            self.running_map = {"app": "app_new"}  # compose recreated it under a new name
            return super().up_build(services, log, cancel)

        def images(self, containers):
            return {c: v for c, v in super().images(containers).items() if c in self.running_map.values()}

    docker = Renaming({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["image"] == "sha256:app_new"


# 3. compose config's "$$" escaping is undone in paths
def test_dollar_in_paths_is_unescaped(monkeypatch):
    svc = compose_json(monkeypatch, {
        "services": {"app": {"build": {"context": "/opt/p$$demo/app", "dockerfile": "Docker$$file",
                                       "additional_contexts": {"lib": "/opt/p$$demo/lib"}, "secrets": ["tok"]}}},
        "secrets": {"tok": {"file": "/opt/p$$demo/tok"}},
    })
    build = svc["app"]["build"]
    assert build["context"] == "/opt/p$demo/app" and build["dockerfile"] == "Docker$file"
    assert build["extra_contexts"] == ["/opt/p$demo/lib"] and build["secret_files"] == ["/opt/p$demo/tok"]


# 4. a later job's refresh keeps the default branch the remote reported
def test_refresh_in_new_job_keeps_reported_default(settings, docker_for, checkout, monkeypatch):
    from controllerd import web
    from controllerd.web import Console

    docker = docker_for()
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None)})()
    console.ops_factory(ctx).check(fetch=True)
    snap = console.store.snapshot()
    snap["repos"][0]["remote_default"] = "main"  # as the remote reported it
    console.store.save_snapshot(snap)
    seen = []
    real = web.engine.inspect_repo

    def spy(*a, **kw):
        seen.append(kw.get("remote_default"))
        return real(*a, **kw)

    monkeypatch.setattr(web.engine, "inspect_repo", spy)
    ops = console.ops_factory(ctx)  # a fresh job: it hasn't fetched
    console._refresh(ops, {str(checkout)})
    assert seen == ["main"]


def test_status_records_remote_default(settings, docker_for, checkout):
    ops, _ = make_ops(settings, docker_for())
    st = ops.status(ops.find("checkout"), fetch=True)
    assert st.to_dict()["remote_default"] == "main"


# 5. counts describe the same remote commit as remote_head
def test_counts_use_the_inspected_remote_commit(settings, docker_for, checkout, monkeypatch):
    head = git(checkout, "rev-parse", "HEAD").strip()
    newer = git(checkout, "commit-tree", "-p", head, "-m", "later", f"{head}^{{tree}}").strip()
    real_count = Git.count
    moved = []

    def count(self, rev_range):
        if not moved:
            # a linked worktree's fetch lands after remote_head was read
            subprocess.run(["git", "-C", str(checkout), "update-ref", "refs/remotes/origin/main", newer], check=True)
            moved.append(1)
        return real_count(self, rev_range)

    monkeypatch.setattr(Git, "count", count)
    ops, _ = make_ops(settings, docker_for())
    st = ops.status(ops.find("checkout"), fetch=False)
    assert moved and st.remote_head == head and st.behind == 0


# 6. the summary counts repos, and says the console rebuild is only started
def test_update_all_summary_with_console_handoff(settings, upstream, checkout):
    from controllerd.web import Console

    upstream.push("web/x", "x")
    docker = FakeDocker({"controllerd": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}})
    settings.in_container = True
    console = Console(settings, ops_factory=lambda ctx: Ops(settings, console.store, ctx.log, docker=docker, cancel=ctx.cancel))
    ctx = type("Ctx", (), {"log": staticmethod(lambda _l: None), "cancel": procs.CancelToken()})()
    result = console.job_update_all(ctx)
    assert result.ok
    # only queued, so not counted as built (r28); the job still succeeds
    assert result.summary.startswith("0 of 1 repo(s) built") and "started in the background" in result.summary
