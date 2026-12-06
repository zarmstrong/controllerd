"""Regression tests for the forty-fifth review round's findings."""

import os

from conftest import git

from controllerd import procs
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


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
