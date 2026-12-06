"""Regression tests for the twelfth review round's findings."""

import os
import subprocess
import time

import pytest
from conftest import FakeDocker, Upstream, commit, git

from controllerd import engine
from controllerd.config import _load_env_file
from controllerd.dockerignore import DockerIgnore
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 2. services with build secrets are built without the cache first
def test_secret_services_build_without_cache(settings, checkout, tmp_path):
    secret = tmp_path / "tok"
    secret.write_text("x\n")
    docker = FakeDocker({
        "app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile", "secret_files": [str(secret)]},
        "web": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"},
    })
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"))
    assert docker.no_cache_builds == [["app"]] and docker.builds == [["app", "web"]]


# 3 (dismissed in part). a checkout rewriting a file with the same content is not a change
def test_rewritten_tracked_file_with_same_content_is_not_stale(settings, docker_for, checkout):
    built_at = time.time() + 1
    time.sleep(1.2)
    df = checkout / "app" / "Dockerfile"
    df.write_text(df.read_text())  # what `git checkout` back and forth does: new ctime, same content
    ops, _ = make_ops(settings, docker_for(created={"app_c": built_at, "web_c": built_at}))
    assert ops.status(ops.find("checkout"), fetch=False).state == engine.OK


# 4. the .dockerignore matcher follows moby's match types
@pytest.mark.parametrize("patterns,path,excluded", [
    (["**.log"], "a.log", True),            # leading "**": plain suffix match
    (["**.log"], "sub/a.log", True),
    (["**/foo"], "foo", True),
    (["^foo"], "foo", False),               # no wildcard: exact, literal "^foo"
    (["^foo"], "^foo", True),
    (["build**"], "buildx/file", True),     # trailing "**": plain prefix match
    (["build**"], "buil", False),
    (["[^a]*.txt"], "a.txt", False),
    (["[^a]*.txt"], "b.txt", True),
    ([" # not a comment"], "# not a comment", True),  # "#" counts only at column 0
    (["#comment", "x"], "x", True),
])
def test_dockerignore_matches_moby(patterns, path, excluded):
    assert DockerIgnore(patterns).excluded(path) is excluded


# 5. empty directories nested in an untracked tree count
def test_nested_empty_directory_is_stale(settings, docker_for, checkout):
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    (checkout / "app" / "uploads" / "cache").mkdir(parents=True)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


# 6. a remote that moved its default branch is followed
def test_remote_default_branch_change_is_followed(settings, tmp_path):
    up = Upstream(tmp_path / "up1", branch="master")
    co = up.clone(tmp_path / "co")  # origin/HEAD -> master
    git(up.seed, "checkout", "-q", "-b", "main")
    commit(up.seed, "app/new", "on main")
    git(up.seed, "push", "-q", "origin", "main")
    git(up.bare, "symbolic-ref", "HEAD", "refs/heads/main")  # upstream switches its default
    assert git(co, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/master"
    docker = FakeDocker({"app": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    st = ops.status(ops.find("co"))
    assert st.default_branch == "main" and st.state == engine.OFF_DEFAULT_UPDATES


# 7. compose-style interpolation in .env
def test_env_interpolation(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECK_SECONDS", "900")
    monkeypatch.delenv("UNSET_VAR", raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "A=${CHECK_SECONDS:-3600}\n"
        "B=${UNSET_VAR:-3600}\n"
        "HOST=example.org\n"
        'C="https://${HOST}/x"\n'
        "D='${HOST}'\n"
        "E=$$literal\n"
        "F=${UNSET_VAR:+set}\n"
    )
    assert _load_env_file(env) == {
        "A": "900", "B": "3600", "HOST": "example.org", "C": "https://example.org/x",
        "D": "${HOST}", "E": "$literal", "F": "",
    }
