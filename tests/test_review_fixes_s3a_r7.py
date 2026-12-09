"""Stage 3a of issue #12, review round 7: what a refusal says was done
before it is conservative and literal. Each test but the last fails on the
code under review (8f891a0) by its behaviour:

1. every attempted step counts: a `git fetch` that started counts whether
   it succeeded or failed (git fetch isn't atomic: a failed one may have
   moved some remote-tracking refs), so a refusal after it is "changed" and
   the CLI refreshes;
2. a compose command is named with its known outcome: a no-cache build that
   exited 1 is "ran `docker compose build --no-cache` for app (it failed
   with exit 1)", never "built images";
3. a fetch interrupted while it runs is still named (its entry is written as
   it starts);
4. a refusal before any step was attempted still says nothing was changed
   and skips the refresh (a guard: 8f891a0 already did this).

Fake-backed only (FakeDocker, temporary git repos)."""

from __future__ import annotations

import dataclasses
import re
import types

import pytest
from conftest import FakeDocker, Upstream, git
from test_review_fixes_s3a_r1 import MISMATCH
from test_review_fixes_s3a_r5 import LateRefusal

from controllerd import cli
from controllerd import ops as ops_module
from controllerd.dockerctl import TargetRefused
from controllerd.gitrepo import Git
from controllerd.ops import Ops, TargetRefusal
from controllerd.store import Store

NOTHING = "; nothing was changed (no checkout moved; nothing pulled, built or recreated)"


def _break_origin(checkout, tmp_path):
    git(checkout, "remote", "set-url", "origin", str(tmp_path / "no-such-origin.git"))


def _cli_switch(settings, checkout, docker, monkeypatch):
    """cmd_switch on checkout with docker; the repos _after_action refreshed."""
    monkeypatch.setattr(ops_module.Docker, "from_settings", lambda *_a, **_k: docker)
    after = []
    monkeypatch.setattr(cli, "_after_action", lambda *a: after.append(a[2]))
    args = types.SimpleNamespace(wait_lock=0, repo=str(checkout), yes=True)
    with pytest.raises(TargetRefusal) as exc:
        cli.cmd_switch(settings, Store(settings.data_dir), args)
    return exc.value, after


# -- 1. a failed fetch is an attempted step -----------------------------------------------------

def test_switch_after_a_failed_status_fetch_names_it_as_tried_and_refreshes(settings, checkout, upstream,
                                                                          tmp_path, monkeypatch):
    git(checkout, "switch", "-q", "-c", "feature")
    upstream.push("app/x.txt", "new\n")
    _break_origin(checkout, tmp_path)
    # cmd_switch's check passes; its status fetch fails; switch()'s check refuses.
    refusal, after = _cli_switch(settings, checkout, LateRefusal(checkout, 2), monkeypatch)
    assert refusal.changed is True
    assert after == [[str(checkout)]]  # the CLI refreshed after it
    assert git(checkout, "branch", "--show-current") == "feature"  # the checkout didn't move
    assert str(refusal) == (f"{MISMATCH}. Steps taken before this refusal: tried to fetch origin for {checkout} "
                            "(it failed; some remote-tracking refs may have moved); no checkout moved; nothing was "
                            "pulled, built or recreated")


# -- 2. a compose command's entry gives its outcome ----------------------------------------------

class RefusesBeta(FakeDocker):
    """Passes the stack-wide check and alpha's; refuses beta's (bweb)."""

    def verify_target(self, services, also=()):
        super().verify_target(services, also)
        if "bweb" in services and not also:
            raise TargetRefused(MISMATCH)


def test_update_all_names_a_failed_no_cache_build_with_its_exit_status(settings, tmp_path):
    secret = tmp_path / "token"
    secret.write_text("s\n")
    ups = {n: Upstream(tmp_path / f"up-{n}") for n in ("alpha", "beta")}
    alpha, beta = (ups[n].clone(tmp_path / n) for n in ("alpha", "beta"))
    ups["alpha"].push("app/x.txt", "new\n")
    ups["beta"].push("web/x.txt", "new\n")
    docker = RefusesBeta({
        # A file-backed build secret: built without the cache first.
        "app": {"context": str(alpha / "app"), "dockerfile": "Dockerfile", "secret_files": [str(secret)]},
        "bweb": {"context": str(beta / "web"), "dockerfile": "Dockerfile"},
    })
    docker.build_code = 1  # the no-cache build exits 1
    s = dataclasses.replace(settings, check_images=False)
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    results = dict(ops.update_all())
    assert docker.no_cache_builds == [["app"]] and docker.builds == []  # up never ran
    assert results[str(alpha)] == "failed"
    alpha_head = git(alpha, "rev-parse", "HEAD")
    skipped = results[str(beta)]
    assert skipped.startswith("skipped: " + MISMATCH)
    steps = skipped[len("skipped: " + MISMATCH):]
    assert "ran `docker compose build --no-cache` for app (it failed with exit 1)" in steps
    assert re.search(r"\bbuilt\b", steps) is None  # the build failed: nothing says anything was built
    assert skipped == (
        f"skipped: {MISMATCH}. Steps taken before this refusal: fetched origin for {alpha}, {beta}; "
        "recorded assumed builds for app, bweb; saved the status snapshot; "
        f"fetched origin for {alpha}; fast-forwarded the checkout of {alpha} to {alpha_head[:10]}; "
        "marked the build records of app as incomplete; "
        "ran `docker compose build --no-cache` for app (it failed with exit 1); "
        "no container was recreated")
    assert git(beta, "rev-parse", "HEAD") != git(beta, "rev-parse", "refs/remotes/origin/main")  # beta untouched


# -- 3. a fetch interrupted while it runs is named -------------------------------------------

def test_a_fetch_interrupted_while_it_runs_is_named_as_started(settings, checkout, docker_for, monkeypatch):
    def interrupted(self, *a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(Git, "fetch", interrupted)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    with pytest.raises(KeyboardInterrupt):
        ops.status(ops.find("checkout"), fetch=True)
    refusal = ops._refusal("refused")
    assert refusal.changed is True
    assert str(refusal) == (f"refused. Steps taken before this refusal: started to fetch origin for {checkout} "
                            "(its outcome is unknown; some remote-tracking refs may have moved); no checkout "
                            "moved; nothing was pulled, built or recreated")


# -- 4. nothing attempted: nothing changed, no refresh (guard) ------------------------------

def test_a_refusal_before_any_step_says_nothing_changed_and_skips_the_refresh(settings, checkout, upstream,
                                                                            monkeypatch):
    git(checkout, "switch", "-q", "-c", "feature")
    upstream.push("app/x.txt", "new\n")
    remote_before = git(checkout, "rev-parse", "refs/remotes/origin/main")
    # cmd_switch's own check, before the status fetch, refuses.
    refusal, after = _cli_switch(settings, checkout, LateRefusal(checkout, 1), monkeypatch)
    assert str(refusal) == MISMATCH + NOTHING
    assert refusal.changed is False and refusal.done == ()
    assert git(checkout, "rev-parse", "refs/remotes/origin/main") == remote_before  # never fetched
    assert Store(settings.data_dir).snapshot() is None
    assert after == []  # no refresh
