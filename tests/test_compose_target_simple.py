"""The live-label checks without CONTROLLERD_COMPOSE_FILES: controllerd no
longer predicts the working directory Compose's own file selection would
use, it checks that the live containers are consistent (docs/compose-target.md,
"Compose target and environment"):

1. every Compose-managed, non-one-off container of the effective project
   (of the services checked) carries a working_dir label, and all carry
   the same one; config_files is diagnostic only;
2. a Compose-managed, non-one-off container of another project with one of
   those services refuses (wrong project) when it was started from that
   shared directory, from compose_dir or from a parent of compose_dir;
3. a project with no containers of those services passes, unless 2.

With FILES set nothing changed: the first file's directory and the exact
config_files are expected.

Fake-backed only (the fake daemon behind procs.run)."""

from __future__ import annotations

import os

import pytest
from test_compose_target_env import Daemon, container

from controllerd import composeenv
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused

PROJECT = "zachs_stack"
SERVICES = {"app": {"image": "x/app:1"}, "tfd_mongo": {"image": "mongo:7"}, "web": {"image": "x/web:1"}}
WD = composeenv.WORKING_DIR_LABEL


@pytest.fixture
def compose(tmp_path):
    """compose_dir, shaped like the owner's /opt/docker."""
    path = tmp_path / "opt" / "docker"
    path.mkdir(parents=True)
    (path / "docker-compose.yml").write_text("services: {}\n")
    return path


def check(compose, monkeypatch, containers, target=None, project=PROJECT, services=("app",),
          also=("app", "tfd_mongo", "web")):
    """verify_target's refusal text ("" when it passes), as Ops runs it
    before an update: services acted on, and the whole stack (also)."""
    d = Docker(compose, target or ComposeTarget("inherit"))
    Daemon(project=project, services=SERVICES, containers=containers).install(monkeypatch)
    try:
        d.verify_target(list(services), also=list(also))
    except TargetRefused as exc:
        assert d._verified is None
        return str(exc)
    assert d._verified == frozenset(services)
    return ""


def test_the_owners_shape_passes(compose, monkeypatch):
    """No FILES, inherit: every container started from compose_dir, one of
    them (tfd_mongo) directly from an included file."""
    top = compose / "docker-compose.yml"
    assert composeenv.expected_working_dir(ComposeTarget("inherit")) is None
    assert check(compose, monkeypatch, [
        container(f"{PROJECT}-app-1", "app", project=PROJECT, working_dir=compose, config_files=top),
        container(f"{PROJECT}-web-1", "web", project=PROJECT, working_dir=compose, config_files=top),
        container("tfd_mongo", "tfd_mongo", project=PROJECT, working_dir=compose, config_files=compose / "tfd.yml"),
    ], services=("app", "tfd_mongo")) == ""


def test_the_shared_directory_need_not_be_compose_dir(compose, monkeypatch, tmp_path):
    """Wherever Compose's own selection put the project (a parent's file,
    COMPOSE_FILE, a remote file's download), one shared label passes."""
    for shared in (compose.parent, tmp_path / "elsewhere", "/root/.cache/docker-compose/0123abcd"):
        assert check(compose, monkeypatch, [
            container(f"{PROJECT}-app-1", "app", project=PROJECT, working_dir=shared),
            container(f"{PROJECT}-web-1", "web", project=PROJECT, working_dir=shared),
        ]) == "", shared


def test_two_working_dirs_in_the_project_refuse(compose, monkeypatch, tmp_path):
    other = tmp_path / "old"
    text = check(compose, monkeypatch, [
        container(f"{PROJECT}-app-1", "app", project=PROJECT, working_dir=compose),
        container(f"{PROJECT}-web-1", "web", project=PROJECT, working_dir=other),  # stack-wide (also)
    ])
    assert f"the containers of project '{PROJECT}' carry different {WD} labels" in text, text
    assert f"{os.path.realpath(compose)} ({PROJECT}-app-1)" in text
    assert f"{os.path.realpath(other)} ({PROJECT}-web-1)" in text
    assert "CONTROLLERD_COMPOSE_FILES" in text
    # Through a symlink, the same directory is one label.
    link = tmp_path / "link"
    link.symlink_to(compose)
    assert check(compose, monkeypatch, [
        container(f"{PROJECT}-app-1", "app", project=PROJECT, working_dir=compose),
        container(f"{PROJECT}-web-1", "web", project=PROJECT, working_dir=link),
    ]) == ""


def test_a_container_of_the_project_without_a_working_dir_refuses(compose, monkeypatch):
    text = check(compose, monkeypatch, [
        container(f"{PROJECT}-app-1", "app", project=PROJECT, working_dir=compose),
        container(f"{PROJECT}-web-1", "web", project=PROJECT, working_dir=None),
    ])
    assert f"container {PROJECT}-web-1 (service web) has no {WD} label" in text, text


def _foreign_at(where, compose, tmp_path):
    return {"compose_dir": compose, "parent": compose.parent, "grandparent": compose.parent.parent,
            "root": "/", "shared": tmp_path / "shared"}[where]


@pytest.mark.parametrize("where, own", [
    *((where, own) for where in ("compose_dir", "parent", "grandparent", "root") for own in (True, False)),
    ("shared", True),  # (a fresh project shares no directory)
])
def test_a_foreign_project_where_compose_would_find_its_file_refuses(where, own, compose, monkeypatch, tmp_path):
    shared = tmp_path / "shared"
    mine = [container("stack2-app-1", "app", project="stack2", working_dir=shared)] if own else []
    foreign = container(f"{PROJECT}-web-1", "web", project=PROJECT,
                        working_dir=_foreign_at(where, compose, tmp_path))
    text = check(compose, monkeypatch, mine + [foreign], project="stack2")
    assert f"container {PROJECT}-web-1 (service web) belongs to Compose project '{PROJECT}'" in text, text
    assert "resolves to project 'stack2'" in text and "points at the wrong project" in text
    assert f"CONTROLLERD_COMPOSE_PROJECT={PROJECT}" in text


@pytest.mark.parametrize("own", [True, False], ids=["with-own-containers", "fresh-project"])
def test_a_foreign_project_elsewhere_passes(own, compose, monkeypatch, tmp_path):
    """Not compose_dir, one of its parents or the shared directory: a
    sibling, a subdirectory (discovery searches upwards only), a name that
    merely starts like compose_dir, another tree."""
    mine = [container("stack2-app-1", "app", project="stack2", working_dir=compose)] if own else []
    for elsewhere in (compose.parent / "other", compose / "sub", str(compose) + "-old", tmp_path / "srv"):
        foreign = container(f"{PROJECT}-web-1", "web", project=PROJECT, working_dir=elsewhere)
        assert check(compose, monkeypatch, mine + [foreign], project="stack2") == "", elsewhere


def test_one_offs_and_non_compose_containers_are_left_out(compose, monkeypatch, tmp_path):
    """Neither a `docker compose run` one-off nor a container without the
    config-hash label (a `docker run` of an image Compose built) counts for
    any rule."""
    assert check(compose, monkeypatch, [
        container(f"{PROJECT}-app-1", "app", project=PROJECT, working_dir=compose),
        container(f"{PROJECT}-app-run-1", "app", project=PROJECT, working_dir=tmp_path / "x", oneoff="True"),
        container("debug-web-run-1", "web", project="debug", working_dir=compose, oneoff="True"),
        container("plain-web", "web", project="other", working_dir=compose, config_hash=None),
        container("plain-app", "app", project=PROJECT, working_dir=tmp_path / "y", config_hash=None),
    ]) == ""


def test_a_fresh_project_passes(compose, monkeypatch):
    assert check(compose, monkeypatch, [], project="fresh") == ""
    # Another project's containers of other services don't count either.
    assert check(compose, monkeypatch, [container("other-db-1", "db", project="other", working_dir=compose)],
                 project="fresh") == ""


# -- CONTROLLERD_COMPOSE_FILES set: unchanged ------------------------------------------------

def test_with_files_set_the_first_files_directory_and_exact_files_are_expected(compose, monkeypatch, tmp_path):
    top = compose / "docker-compose.yml"
    extra = compose / "extra.yml"
    target = ComposeTarget("isolated", (), PROJECT, (str(top), str(extra)))
    assert composeenv.expected_working_dir(target) == os.path.realpath(compose)
    files = f"{top},{extra}"

    def ours(name, service, working_dir=compose, config_files=files):
        return container(name, service, project=PROJECT, working_dir=working_dir, config_files=config_files)

    assert check(compose, monkeypatch, [ours(f"{PROJECT}-app-1", "app"), ours(f"{PROJECT}-web-1", "web")],
                 target) == ""
    # Another directory refuses, even one every container shares.
    text = check(compose, monkeypatch, [ours(f"{PROJECT}-app-1", "app", working_dir=tmp_path / "old")], target)
    assert f"label {WD} is {tmp_path / 'old'}, expected {os.path.realpath(compose)}" in text, text
    # config_files must name FILES, in order, for the services acted on
    # (an included file's label refuses here) ...
    text = check(compose, monkeypatch, [ours(f"{PROJECT}-app-1", "app", config_files=compose / "tfd.yml")], target)
    assert f"expected {files} (CONTROLLERD_COMPOSE_FILES)" in text, text
    # ... and isn't compared stack-wide.
    assert check(compose, monkeypatch, [ours(f"{PROJECT}-app-1", "app"),
                                        ours(f"{PROJECT}-web-1", "web", config_files=compose / "tfd.yml")],
                 target) == ""
    # The wrong-project rule looks for the first file's directory only.
    foreign = container("other-web-1", "web", project="other", working_dir=compose)
    assert "points at the wrong project" in check(compose, monkeypatch, [foreign], target)
    parent = container("other-web-1", "web", project="other", working_dir=compose.parent)
    assert check(compose, monkeypatch, [parent], target) == ""
