import pytest
from conftest import git

from controllerd import engine
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, lines=None):
    lines = [] if lines is None else lines
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker), lines


def test_update_fast_forwards_and_builds_only_changed_services(settings, docker_for, upstream, checkout):
    new = upstream.push("web/index.html", "v2\n", "feat: new page")
    docker = docker_for()
    ops, lines = make_ops(settings, docker)
    assert ops.update(ops.find(str(checkout)))
    assert git(checkout, "rev-parse", "HEAD") == new
    assert docker.builds == [["web"]]
    built = ops.store.built()
    assert built["web"]["sha"] == new and not built["web"]["assumed"]
    assert any("feat: new page" in line for line in lines)


def test_update_records_unchanged_services_without_building(settings, docker_for, upstream, checkout):
    new = upstream.push("README.md", "docs\n")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    assert ops.update(ops.find("checkout"))
    assert docker.builds == []
    assert git(checkout, "rev-parse", "HEAD") == new
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK


def test_update_rebuilds_stale_service_when_nothing_to_pull(settings, docker_for, checkout):
    base = git(checkout, "rev-parse", "HEAD")
    from conftest import commit

    commit(checkout, "app/x", "x")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    from controllerd.gitrepo import Git

    for svc in ops.find("checkout").services:
        modes = Git(str(checkout)).mode_fingerprint(svc.paths)
        ops.store.record_build(svc.name, str(checkout), base, image=f"sha256:{svc.name}_c", modes=modes)
    assert ops.update(ops.find("checkout"))
    assert docker.builds == [["app"]]


def test_update_refuses_off_default_and_dirty(settings, docker_for, upstream, checkout):
    upstream.push("app/a", "a")
    ops, _ = make_ops(settings, docker_for())
    (checkout / "app" / "Dockerfile").write_text("dirty\n")
    with pytest.raises(ActionError, match="uncommitted"):
        ops.update(ops.find("checkout"))
    git(checkout, "checkout", "-q", "--", ".")
    git(checkout, "checkout", "-q", "-b", "feature")
    with pytest.raises(ActionError, match="not main"):
        ops.update(ops.find("checkout"))


def test_failed_build_is_not_recorded(settings, docker_for, upstream, checkout):
    upstream.push("app/a", "a")
    docker = docker_for()
    docker.build_code = 1
    ops, _ = make_ops(settings, docker)
    assert not ops.update(ops.find("checkout"))
    # Not recorded as built: the record says the build never finished (r28).
    assert ops.store.built()["app"]["tree"] == "build-incomplete"
    assert "app" in ops.status(ops.find("checkout"), fetch=False).stale_services


def test_switch_checks_out_main_pulls_and_builds_everything(settings, docker_for, upstream, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    new = upstream.push("app/a", "a")
    docker = docker_for()
    ops, _ = make_ops(settings, docker)
    assert ops.switch(ops.find("checkout"))
    assert git(checkout, "branch", "--show-current") == "main"
    assert git(checkout, "rev-parse", "HEAD") == new
    assert docker.builds == [["app", "web"]]


def test_switch_creates_local_default_branch_when_missing(settings, docker_for, upstream, checkout):
    git(checkout, "checkout", "-q", "-b", "feature")
    git(checkout, "branch", "-q", "-D", "main")
    upstream.push("app/a", "a")
    ops, _ = make_ops(settings, docker_for())
    assert ops.switch(ops.find("checkout"))
    assert git(checkout, "branch", "--show-current") == "main"


def test_switch_refuses_dirty_tree_and_busy_worktree(settings, docker_for, checkout, tmp_path):
    git(checkout, "checkout", "-q", "-b", "feature")
    (checkout / "app" / "Dockerfile").write_text("dirty\n")
    ops, _ = make_ops(settings, docker_for())
    with pytest.raises(ActionError, match="uncommitted changes"):
        ops.switch(ops.find("checkout"))
    git(checkout, "checkout", "-q", "--", ".")
    git(checkout, "worktree", "add", "-q", str(tmp_path / "wt"), "main")
    with pytest.raises(ActionError, match="checked out in another worktree"):
        ops.switch(ops.find("checkout"))
    assert git(checkout, "branch", "--show-current") == "feature"


def test_update_all_skips_blocked_and_off_default(settings, tmp_path):
    from conftest import FakeDocker, Upstream

    up_a, up_b = Upstream(tmp_path / "a"), Upstream(tmp_path / "b")
    a, b = up_a.clone(tmp_path / "a-co"), up_b.clone(tmp_path / "b-co")
    git(b, "checkout", "-q", "-b", "feature")
    up_a.push("app/x", "x")
    up_b.push("app/x", "x")
    docker = FakeDocker({
        "a": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
        "b": {"context": str(b / "app"), "dockerfile": "Dockerfile"},
    })
    ops, _ = make_ops(settings, docker)
    results = ops.update_all()
    assert [(n.rsplit("/", 1)[-1], r) for n, r in results] == [("a-co", "built")]
    assert docker.builds == [["a"]]


def test_self_service_in_container_uses_detached_helper(settings, tmp_path):
    from conftest import FakeDocker, Upstream

    up = Upstream(tmp_path / "s")
    co = up.clone(tmp_path / "controllerd")
    docker = FakeDocker({
        "controllerd": {"context": str(co / "app"), "dockerfile": "Dockerfile"},
    })
    settings.in_container = True
    ops, lines = make_ops(settings, docker)
    assert ops.build(ops.find("controllerd"))
    assert docker.builds == []
    args = docker.detached[0]
    assert "sha256:self" in args
    name = args[args.index("--name") + 1]
    assert args[-7:] == ["controllerd", "build", "--services=controllerd", f"--helper={name}", "--wait-lock=600", "--", str(co)]
    assert any("helper container" in line for line in lines)


def test_find_by_name_and_errors(settings, docker_for, checkout):
    ops, _ = make_ops(settings, docker_for())
    assert ops.find(str(checkout)).path == str(checkout)
    with pytest.raises(ActionError):
        ops.find("nope")
    with pytest.raises(ActionError, match="not running"):
        ops.build(ops.find("checkout"), ["db"])


def test_check_logs_summary(settings, docker_for, upstream):
    upstream.push("app/x", "x")
    ops, lines = make_ops(settings, docker_for())
    snap = ops.check()
    assert snap["repos"][0]["state"] == engine.UPDATE
    assert any(line.startswith("Checked 1 repos") for line in lines)
