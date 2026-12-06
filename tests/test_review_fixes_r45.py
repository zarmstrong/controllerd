"""Regression tests for the forty-fifth review round's findings."""

import os

from conftest import git

from controllerd import procs
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


# 1. a nested include is interpolated with the included project's .env
def test_nested_include_uses_its_own_env(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    monkeypatch.delenv("PART", raising=False)
    sub = tmp_path / "sub"
    sub.mkdir()
    (tmp_path / "docker-compose.yml").write_text("include:\n  - sub/compose.yaml\n")
    (sub / "compose.yaml").write_text("include:\n  - ${PART}.yaml\n")
    (sub / ".env").write_text("PART=production\n")
    (sub / "production.yaml").write_text("services: {}\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(sub / "production.yaml")) in files
    assert os.path.normpath(str(sub / ".yaml")) not in files


# 2. Ctrl-C during the switch's git command still finishes the upstream setup
def test_interrupted_first_switch_sets_upstream(settings, docker_for, upstream, checkout, monkeypatch):
    upstream.push("app/new.py", "new\n")
    git(checkout, "switch", "-q", "-c", "feature")
    git(checkout, "branch", "-q", "-D", "main")
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    repo = ops.find("checkout")
    from controllerd.gitrepo import Git

    real = Git.mutate

    def interrupted(self, *args, **kw):
        result = real(self, *args, **kw)
        if args[:1] == ("switch",):
            procs.deliver(KeyboardInterrupt())  # arrived while git ran: deferred
        return result

    monkeypatch.setattr(Git, "mutate", interrupted)
    try:
        ops.switch(repo)
    except KeyboardInterrupt:
        pass
    assert git(checkout, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert git(checkout, "config", "branch.main.remote").strip() == "origin"
    assert git(checkout, "config", "branch.main.merge").strip() == "refs/heads/main"
