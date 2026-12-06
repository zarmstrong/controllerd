import time

from conftest import commit, git

from controllerd import engine
from controllerd.gitrepo import Git
from controllerd.dockerctl import parse_docker_time
from controllerd.engine import discover, inspect_repo
from controllerd.store import Store


def status(settings, docker, built=None):
    repos, skipped = discover(docker, str(settings.repo_root))
    assert len(repos) == 1
    st, assume = inspect_repo(settings, repos[0], built or {}, fetch=True)
    return st, assume, repos[0]


def test_up_to_date_repo_is_ok_and_assumed_built(settings, docker_for, checkout):
    st, assume, repo = status(settings, docker_for())
    assert st.state == engine.OK
    assert st.branch == "main" and st.default_branch == "main"
    assert st.behind == 0 and not st.blockers
    # Images newer than the last commit: recorded as built from HEAD.
    assert {n: {k: v for k, v in rec.items() if k != "modes"} for n, rec in assume.items()} == {
        "app": {"sha": st.head, "tree": "", "image": "sha256:app_c", "config": ""},
        "web": {"sha": st.head, "tree": "", "image": "sha256:web_c", "config": ""},
    }
    assert all(rec["modes"] for rec in assume.values())


def test_new_commits_on_origin_mean_update(settings, docker_for, upstream):
    upstream.push("app/main.py", "print(1)\n", "feat: one")
    upstream.push("app/main.py", "print(2)\n", "feat: two")
    st, _, _ = status(settings, docker_for())
    assert st.state == engine.UPDATE
    assert st.behind == 2
    assert [c["subject"] for c in st.incoming] == ["feat: two", "feat: one"]
    assert st.auto


def test_running_image_older_than_code_means_rebuild(settings, docker_for, checkout):
    old = time.time() - 3600
    commit(checkout, "web/index.html", "hi\n")
    st, _, _ = status(settings, docker_for(created={"app_c": time.time() + 60, "web_c": old}))
    assert st.state == engine.REBUILD
    assert st.stale_services == ["web"]


def test_build_record_decides_staleness_by_build_inputs(settings, docker_for, checkout):
    base = git(checkout, "rev-parse", "HEAD")
    commit(checkout, "app/x.txt", "x\n")
    docker = docker_for()
    repo = engine.discover(docker, str(settings.repo_root))[0][0]
    modes = {s.name: Git(str(checkout)).mode_fingerprint(s.paths) for s in repo.services}
    built = {
        n: {"repo": str(checkout), "sha": base, "tree": "", "image": f"sha256:{n}_c", "config": "", "modes": modes[n]}
        for n in ("app", "web")
    }
    st, assume, _ = status(settings, docker, built)
    assert st.stale_services == ["app"]  # web's context did not change
    assert assume == {}


def test_other_branch_with_updates_on_main(settings, docker_for, upstream, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    upstream.push("app/main.py", "print(1)\n")
    st, _, _ = status(settings, docker_for())
    assert st.state == engine.OFF_DEFAULT_UPDATES
    assert st.branch == "feature" and st.behind == 1
    assert not st.auto and not st.blockers


def test_other_branch_without_updates(settings, docker_for, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    st, _, _ = status(settings, docker_for())
    assert st.state == engine.OFF_DEFAULT


def test_master_default_branch(settings, tmp_path):
    from conftest import FakeDocker, Upstream

    up = Upstream(tmp_path / "m", branch="master")
    co = up.clone(tmp_path / "mco")
    docker = FakeDocker({"app": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    up.push("app/a", "a")
    st, _, _ = status(settings, docker)
    assert st.default_branch == "master" and st.state == engine.UPDATE


def test_dirty_tracked_files_block_auto_update(settings, docker_for, upstream, checkout):
    upstream.push("app/main.py", "print(1)\n")
    (checkout / "web" / "Dockerfile").write_text("FROM busybox\n")
    (checkout / "notes.txt").write_text("untracked\n")
    st, _, _ = status(settings, docker_for())
    assert st.state == engine.UPDATE
    assert not st.auto
    assert st.tracked_changes == 1 and st.untracked == 1
    assert any("uncommitted" in b for b in st.blockers)


def test_untracked_files_alone_do_not_block(settings, docker_for, upstream, checkout):
    upstream.push("app/main.py", "print(1)\n")
    (checkout / "notes.txt").write_text("untracked\n")
    st, _, _ = status(settings, docker_for())
    assert st.auto


def test_diverged_main(settings, docker_for, upstream, checkout):
    upstream.push("app/main.py", "print(1)\n")
    commit(checkout, "web/local.txt", "local\n")
    st, _, _ = status(settings, docker_for())
    assert st.state == engine.DIVERGED and not st.auto


def test_main_checked_out_elsewhere_blocks_switch(settings, docker_for, checkout, tmp_path):
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "worktree", "add", "-q", str(tmp_path / "wt-main"), "main")
    st, _, _ = status(settings, docker_for())
    assert st.default_elsewhere == str(tmp_path / "wt-main")
    assert st.blockers


def test_fetch_failure_is_reported(settings, docker_for, checkout):
    git(checkout, "remote", "set-url", "origin", "/nonexistent/repo.git")
    st, _, _ = status(settings, docker_for())
    assert st.state == engine.ERROR
    assert "fetch failed" in st.error


def test_discover_groups_by_repo_and_skips_non_git(settings, docker_for, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    docker = docker_for(extra={"bot": {"context": str(plain), "dockerfile": "Dockerfile"}, "stopped": {"context": str(plain), "dockerfile": "Dockerfile"}})
    docker.running_map.pop("stopped")
    repos, skipped = discover(docker, str(tmp_path))
    assert [s.name for s in repos[0].services] == ["app", "web"]
    assert dirs(repos[0].services[0].paths) == ["app"]
    assert [s.service for s in skipped] == ["bot"]


def test_dockerfile_outside_context_is_a_build_input(checkout):
    paths, external, _ = engine._service_paths(str(checkout), str(checkout / "app"), "../docker/app.Dockerfile")
    # The Dockerfile and the ignore files docker could use are inputs of their own.
    assert paths == ["app", "docker/app.Dockerfile", "docker/app.Dockerfile.dockerignore", "app/.dockerignore"]
    assert external == []
    paths, external, _ = engine._service_paths(str(checkout), str(checkout), "apps/crm/Dockerfile")
    assert dirs(paths) == ["."] and external == []


def test_check_all_saves_snapshot_sorted_by_state(settings, docker_for, upstream):
    upstream.push("app/main.py", "print(1)\n")
    store = Store(settings.data_dir)
    snap = engine.check_all(settings, docker_for(), store)
    assert snap["repos"][0]["state"] == engine.UPDATE
    assert store.snapshot()["repos"][0]["name"] == snap["repos"][0]["name"]


def test_web_url():
    assert engine.web_url("git@github.com:zarmstrong/dyndns.git") == "https://github.com/zarmstrong/dyndns"
    assert engine.web_url("https://github.com/zarmstrong/scum-rusted-wilds-fx") == "https://github.com/zarmstrong/scum-rusted-wilds-fx"
    assert engine.web_url("/srv/git/x.git") == ""


def test_parse_docker_time():
    from datetime import datetime, timezone

    t = parse_docker_time("2026-11-10T20:22:45.026217802Z")
    assert t == datetime(2026, 11, 10, 20, 22, 45, 26217, tzinfo=timezone.utc).timestamp()
    assert parse_docker_time("2026-11-17T23:49:23-07:00") == parse_docker_time("2026-11-18T06:49:23Z")
    assert parse_docker_time("garbage") is None


def dirs(paths):
    """The directory inputs, without the files docker always reads (Dockerfile, ignore files)."""
    return [p for p in paths if not (p.endswith("Dockerfile") or p.endswith(".dockerignore"))]
