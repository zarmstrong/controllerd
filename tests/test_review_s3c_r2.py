"""Stage 3c of issue #12, review round 2.

A. read-only git refuses a repo (or an initialized submodule) with filter.*,
   core.fsmonitor or core.hooksPath set in any scope before any command that
   could run them (a port of tools/owner_audit_child.py check_repo);
B. inherited GIT_* variables: dropped when they only steer tracing, prompts,
   pagers, editors, ssh or http; any other one makes read-only git refuse to
   read repos (named, never its value), since GIT_CONFIG_PARAMETERS
   overrides the protections (tools/owner-audit.py check_git_env);
C. an include of a remote reference (git, OCI) can't be verified;
D. the adopt/undo digest covers the instance ID, the whole current binding
   and what undo puts back;
E. while the console's verdict isn't matched, the repo and image action
   endpoints answer with the action's refusal, not "unknown repo".

Real git on temporary repos; FakeDocker; no real docker."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import FakeDocker, adopt_fixture, git
from test_review_s3c_r1 import _unadopted_check, _with_submodule, write
from test_target_binding import Target, cli_env, listing, run_cli, services_of, show_digest, unadopted  # noqa: F401

from controllerd import binding, engine, gitrepo
from controllerd.gitrepo import Git, GitError
from controllerd.ops import Ops, TargetRefusal
from controllerd.store import Store

RUNS = "is set: reading it read-only could run it"


def marker_program(tmp_path: Path, name: str, then: str = "exit 1") -> tuple:
    """An executable that records that it ran (in its marker file)."""
    marker = tmp_path / f"{name}.ran"
    script = tmp_path / f"{name}.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n{then}\n")
    script.chmod(0o755)
    return script, marker


def touch(path: Path) -> None:
    """A new mtime, the same content: git must look at the file again."""
    later = path.stat().st_mtime + 100
    os.utime(path, (later, later))


# -- A: programs git config would run ---------------------------------------------------------

@pytest.mark.parametrize("scope", ["local", "global include"])
def test_r2_a_an_fsmonitor_hook_isnt_run_and_the_repo_is_an_error(scope, pristine_settings, upstream, tmp_path):
    """Old: `git status` (and diff) in a read-only check ran the
    core.fsmonitor hook (a program)."""
    repo = upstream.clone(tmp_path / "checkout")
    hook, marker = marker_program(tmp_path, "fsmonitor")
    if scope == "local":
        git(repo, "config", "core.fsmonitor", str(hook))
    else:  # set in a file the global config includes: git resolves it
        extra = tmp_path / "included.gitconfig"
        extra.write_text(f"[core]\n\tfsmonitor = {hook}\n")
        with open(Path(os.environ["HOME"]) / ".gitconfig", "a") as fh:
            fh.write(f"[include]\n\tpath = {extra}\n")
    touch(repo / "app" / "Dockerfile")
    before = listing(repo / ".git")
    snap = _unadopted_check(pristine_settings, repo)
    assert not marker.exists()  # the hook never ran (the config read doesn't run it either)
    entry = snap["repos"][0]
    assert entry["state"] == engine.ERROR and "core.fsmonitor" in entry["error"] and RUNS in entry["error"]
    assert ("global" if scope != "local" else "local") in entry["error"]  # the scope it was found in
    assert listing(repo / ".git") == before


def test_r2_a_a_filter_driver_isnt_run_and_the_repo_is_an_error(pristine_settings, upstream, tmp_path):
    """Old: a clean filter (as git LFS's) ran on `git status` and `git diff`
    of a touched file."""
    repo = upstream.clone(tmp_path / "checkout")
    clean, marker = marker_program(tmp_path, "clean", then="cat")
    with open(Path(os.environ["HOME"]) / ".gitconfig", "a") as fh:  # the global scope
        fh.write(f"[filter \"lfs\"]\n\tclean = {clean}\n")
    write(repo / ".gitattributes", "app/Dockerfile filter=lfs\n")
    touch(repo / "app" / "Dockerfile")
    snap = _unadopted_check(pristine_settings, repo)
    assert not marker.exists()  # the filter never ran
    entry = snap["repos"][0]
    assert entry["state"] == engine.ERROR and "filter.lfs.clean" in entry["error"] and RUNS in entry["error"]


def test_r2_a_an_initialized_submodule_with_a_hook_makes_its_parent_an_error(pristine_settings, upstream, tmp_path):
    """Old: the parent's `git status --ignore-submodules=none` (and diff)
    entered the submodule and ran its core.fsmonitor hook."""
    repo = _with_submodule(upstream, tmp_path)
    hook, marker = marker_program(tmp_path, "subhook")
    git(repo / "app" / "mod", "config", "core.fsmonitor", str(hook))  # the submodule's own config
    touch(repo / "app" / "mod" / "f.txt")
    snap = _unadopted_check(pristine_settings, repo)
    assert not marker.exists()  # the submodule's hook never ran
    entry = snap["repos"][0]
    assert entry["state"] == engine.ERROR and "core.fsmonitor" in entry["error"] and RUNS in entry["error"]
    assert str(repo / "app" / "mod") in entry["error"]  # names the submodule


def test_r2_a_hooks_path_refuses_and_actions_are_unchanged(upstream, tmp_path):
    """core.hooksPath refuses read-only git too; an action's git (not
    read-only) runs as before. (The second half passes on the old code too:
    a guard against over-reach.)"""
    repo = upstream.clone(tmp_path / "checkout")
    git(repo, "config", "core.hooksPath", str(tmp_path / "hooks"))
    with pytest.raises(GitError, match="core.hookspath"):
        Git(str(repo), read_only=True).changes()
    assert Git(str(repo)).changes() == (0, 0)


# -- B: inherited GIT_* variables ----------------------------------------------------------------

def test_r2_b_inherited_config_parameters_cant_turn_the_index_refresh_back_on(pristine_settings, upstream, tmp_path,
                                                                              monkeypatch):
    """Old: read_only_env kept GIT_CONFIG_PARAMETERS and added its own
    config through GIT_CONFIG_COUNT, which git applies first, so an
    inherited diff.autoRefreshIndex=true won and `git diff` rewrote the
    index."""
    repo = upstream.clone(tmp_path / "checkout")
    touch(repo / "app" / "Dockerfile")
    before = listing(repo / ".git")
    value = "'diff.autoRefreshIndex=true'"
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", value)
    with pytest.raises(GitError) as exc:
        Git(str(repo), read_only=True).tree_fingerprint(["app"])
    assert "GIT_CONFIG_PARAMETERS" in str(exc.value) and "autoRefreshIndex" not in str(exc.value)
    assert listing(repo / ".git") == before  # the index untouched
    # Through a whole read-only check: the repo is an error naming it.
    snap = _unadopted_check(pristine_settings, repo)
    entry = snap["repos"][0]
    assert entry["state"] == engine.ERROR and "GIT_CONFIG_PARAMETERS" in entry["error"]
    assert "autoRefreshIndex" not in json.dumps(snap)
    assert listing(repo / ".git") == before


@pytest.mark.parametrize("name", ["GIT_INDEX_FILE", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT",
                                  "GIT_CONFIG_KEY_0", "GIT_ATTR_SOURCE", "GIT_NO_REPLACE_OBJECTS",
                                  "GIT_SOMETHING_NEW"])
def test_r2_b_other_inherited_git_variables_make_read_only_git_refuse(name, pristine_settings, upstream, tmp_path,
                                                                      monkeypatch):
    """Old: they reached read-only git (or, process config, were kept) and
    the repo read as usual."""
    repo = upstream.clone(tmp_path / "checkout")
    # A value git accepts (a tree-ish for GIT_ATTR_SOURCE), so only the refusal makes the repo an error.
    value = "HEAD" if name == "GIT_ATTR_SOURCE" else str(tmp_path / "inherited-value-never-shown")
    monkeypatch.setenv(name, value)
    snap = _unadopted_check(pristine_settings, repo)
    entry = snap["repos"][0]
    assert entry["state"] == engine.ERROR and name in entry["error"]
    assert "inherited-value-never-shown" not in json.dumps(snap)


def test_r2_b_tracing_and_prompt_variables_are_dropped(pristine_settings, upstream, tmp_path, monkeypatch):
    """Old: an inherited GIT_TRACE reached read-only git, which wrote its
    trace file."""
    repo = upstream.clone(tmp_path / "checkout")
    trace = tmp_path / "trace.log"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    monkeypatch.setenv("GIT_PAGER", "false")
    monkeypatch.setenv("GIT_SSH_COMMAND", "false")
    snap = _unadopted_check(pristine_settings, repo)
    entry = snap["repos"][0]
    assert entry["state"] != engine.ERROR, entry["error"]
    assert not trace.exists()
    env = gitrepo.read_only_env()
    assert env.get("GIT_TRACE") == "0" and "GIT_PAGER" not in env and env.get("GIT_CONFIG_NOSYSTEM") == "1"


# -- C: remote includes ----------------------------------------------------------------------------

REMOTE = ["oci://registry.example/stack:1", "git@github.com:owner/stack.git", "https://github.com/owner/stack.git"]


@pytest.mark.parametrize("ref", REMOTE)
def test_r2_c_a_remote_include_cant_be_verified(ref, tmp_path):
    """Old: recorded as {"kind": "remote"} and not followed: an unchanged
    ref or tag could select a file whose own includes changed."""
    top = write(tmp_path / "compose.yaml", f"include:\n  - a.yml\n  - path: '{ref}'\nservices: {{}}\n")
    write(tmp_path / "a.yml")
    with pytest.raises(binding.BindingError) as exc:
        binding.include_closure([str(top)])
    assert str(top) in str(exc.value) and ref in str(exc.value) and "can't be verified" in str(exc.value)


@pytest.mark.parametrize("ref", REMOTE)
def test_r2_c_a_remote_compose_file_entry_cant_be_verified(ref, tmp_path):
    """Sibling of the remote include: a remote COMPOSE_FILE entry was kept
    as written and never followed, with the same weakness."""
    with pytest.raises(binding.BindingError) as exc:
        binding._accept_compose_file(ref, str(tmp_path))
    assert ref in str(exc.value) and "can't be verified" in str(exc.value)


def test_r2_c_adopt_show_prints_the_reason_and_no_digest(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    top = Path(os.environ["CONTROLLERD_COMPOSE_DIR"]) / "docker-compose.yml"
    top.write_text(f"include:\n  - {REMOTE[0]}\nservices: {{}}\n")
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "Digest:" not in out
    assert str(top) in err and REMOTE[0] in err and "can't be verified" in err
    code, _out, err = run_cli(capsys, "adopt", "--confirm", "0" * 64)
    assert code == 1 and REMOTE[0] in err and not (cli_env / binding.BINDING).exists()


def test_r2_c_a_remote_include_makes_checks_and_actions_unverified(settings, checkout):
    """Old: an adopted target that added a remote include read as
    mismatched (a field changed), and one bound with it as matched."""
    top = Path(settings.compose_dir) / "docker-compose.yml"
    top.write_text(f"include:\n  - {REMOTE[1]}\nservices: {{}}\n")
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=FakeDocker(services_of(checkout)))
    with pytest.raises(TargetRefusal, match="can't be verified") as exc:
        ops.build(ops.find(str(checkout)))
    assert REMOTE[1] in str(exc.value)
    snap = ops.check(fetch=True)
    assert ops.binding_verdict.state == binding.UNVERIFIED and snap["fetched"] is False


# -- D: what the digest covers ------------------------------------------------------------------

def _second_data_dir(tmp_path: Path) -> Path:
    other = tmp_path / "data-b"
    other.mkdir(mode=0o700)
    return other


def _use(monkeypatch, data: Path) -> None:
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(data))


def _adopt(capsys, *extra) -> None:
    digest, _ = show_digest(capsys, *extra)
    code, _out, err = run_cli(capsys, "adopt", *extra, "--confirm", digest)
    assert code == 0, err


def test_r2_d_undo_digests_differ_with_the_binding_they_restore(cli_env, monkeypatch, capsys, tmp_path):
    """Old: the undo digest covered the target, the evidence, the generation
    and the action only, so two data directories at generation 2 with other
    prior bindings (and the same instance ID) gave the same digest, and one
    confirmed in the other."""
    target = Target(monkeypatch)
    a, b = cli_env, _second_data_dir(tmp_path)
    for data, old in ((a, "daemon-a-before"), (b, "daemon-b-before")):
        _use(monkeypatch, data)
        if data == b:  # the same instance ID: only the histories differ
            (b / binding.INSTANCE).write_bytes((a / binding.INSTANCE).read_bytes())
            os.chmod(b / binding.INSTANCE, 0o600)
        target.docker.facts = {"daemon": old}
        _adopt(capsys)
        target.docker.facts = {}
        _adopt(capsys)
        assert json.loads((data / binding.BINDING).read_text())["generation"] == 2
    _use(monkeypatch, a)
    undo_a, _ = show_digest(capsys, "--undo")
    _use(monkeypatch, b)
    undo_b, _ = show_digest(capsys, "--undo")
    assert undo_a != undo_b
    before = listing(b)
    code, _out, err = run_cli(capsys, "adopt", "--undo", "--confirm", undo_a)
    assert code == 1 and "digest doesn't match" in err
    assert listing(b) == before
    code, _out, err = run_cli(capsys, "adopt", "--undo", "--confirm", undo_b)
    assert code == 0, err
    assert json.loads((b / binding.BINDING).read_text())["inputs"]["daemon"] == "daemon-b-before"


def test_r2_d_an_adopt_digest_is_tied_to_the_instance(cli_env, monkeypatch, capsys, tmp_path):
    """Old: two data directories at the same generation with the same target
    and other instance IDs gave the same adopt digest."""
    Target(monkeypatch)
    a, b = cli_env, _second_data_dir(tmp_path)
    for data, instance in ((a, "a" * 32), (b, "b" * 32)):
        Store(data).create(binding.INSTANCE, {"schema": 1, "instance": instance, "created": 1})
    _use(monkeypatch, a)
    digest_a, _ = show_digest(capsys)
    _use(monkeypatch, b)
    digest_b, _ = show_digest(capsys)
    assert digest_a != digest_b
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest_a)
    assert code == 1 and "digest doesn't match" in err and not (b / binding.BINDING).exists()
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest_b)
    assert code == 0, err


# -- E: the console's action endpoints while not matched ----------------------------------------

def test_r2_e_action_endpoints_refuse_as_the_action_while_not_matched(unadopted, checkout, monkeypatch):
    """Old: the dashboard showed the read-only check's rows, but the repo
    and image endpoints looked them up in the saved snapshot (none) and
    answered 404 "Unknown repo; run a check first", which a check can't fix."""
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login, page_csrf, wait_job

    from controllerd import notify
    from controllerd.auth import Users
    from controllerd.web import create_app

    Users(Store(unadopted.data_dir)).set_password("zach", PASSWORD)
    docker = FakeDocker(services_of(checkout))
    monkeypatch.setattr(notify, "notify", lambda *a, **k: None)
    app = create_app(unadopted, start_scheduler=False, ops_factory=lambda ctx: Ops(
        unadopted, Store(unadopted.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        token = page_csrf(client)
        headers = {"X-CSRF-Token": token}
        job = wait_job(client, client.post("/api/check", headers=headers).json()["job"]["id"])
        assert job["status"] == "succeeded"
        page = client.get("/").text
        assert 'data-target-state="unbound"' in page and checkout.name in page  # the read-only rows
        r = client.post("/api/repo/build", json={"repo": str(checkout)}, headers=headers)
        assert r.status_code == 409, r.text
        error = r.json()["error"]
        assert "Unknown repo" not in error
        assert "the Compose target isn't adopted" in error and "run `controllerd adopt --show`" in error
        r = client.post("/api/image/pull", json={"ref": "registry.example/x:1"}, headers=headers)
        assert r.status_code == 409 and "run `controllerd adopt --show`" in r.json()["error"]
        assert docker.builds == [] and Store(unadopted.data_dir).snapshot() is None
        # Adopted with the CLI: the next check is matched and saved, and the
        # endpoints behave as before.
        adopt_fixture(unadopted, docker)
        job = wait_job(client, client.post("/api/check", headers=headers).json()["job"]["id"])
        assert job["status"] == "succeeded"
        assert "data-target-state" not in client.get("/").text
        assert Store(unadopted.data_dir).snapshot() is not None
        r = client.post("/api/image/pull", json={"ref": "registry.example/x:1"}, headers=headers)
        assert r.status_code == 404 and "Unknown image" in r.json()["error"]  # as today
        r = client.post("/api/repo/build", json={"repo": str(checkout)}, headers=headers)
        assert r.status_code == 202, r.text
        assert wait_job(client, r.json()["job"]["id"])["status"] == "succeeded"
        assert docker.builds  # it acted
