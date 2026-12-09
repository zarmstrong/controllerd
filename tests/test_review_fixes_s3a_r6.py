"""Stage 3a of issue #12, review round 6, each test failing on the code
under review (d8060da) by its behaviour:

1. a cancel or interrupt in the last git checks of a build (git.rev,
   git.changes), after the incomplete markers are written and before any
   compose process starts, puts the previous build records back;
2. (compose's env files, parsed as compose parses them: removed with the
   ported parser when controllerd stopped predicting Compose's file
   selection);
3. a check or status fetch that failed isn't reported as a fetch. (Round 7
   changed this: a fetch that failed may still have moved some refs, so it
   is named as tried, with its failure, and counts as a step: see the tests
   of part 3 and test_review_fixes_s3a_r7.py.)

Fake-backed only (FakeDocker, temporary git repos)."""

from __future__ import annotations

import dataclasses
import types

import pytest
from conftest import git
from test_review_fixes_s3a_r5 import LateRefusal

from controllerd import cli, engine
from controllerd import ops as ops_module
from controllerd.gitrepo import Git
from controllerd.ops import Ops, TargetRefusal
from controllerd.procs import Cancelled
from controllerd.store import Store

INCOMPLETE = "build-incomplete"


# -- 1. a cancel in the last git checks restores the build records ------------------------

@pytest.mark.parametrize("exc_type", [Cancelled, KeyboardInterrupt])
@pytest.mark.parametrize("where", ["rev", "changes"])
def test_a_cancel_after_the_markers_in_the_last_git_checks_restores_the_records(
        where, exc_type, settings, checkout, docker_for, monkeypatch):
    docker = docker_for()
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    head = git(checkout, "rev-parse", "HEAD")
    store.record_build("app", repo.path, head, tree="", image="sha256:app_c", config="c", modes="m")
    before = store.built()
    real = getattr(Git, where)
    fired = []

    def interrupted(self, *a, **kw):
        if (store.built().get("app") or {}).get("tree") == INCOMPLETE:
            fired.append(where)  # the markers are written: cancelled here
            raise exc_type()
        return real(self, *a, **kw)

    monkeypatch.setattr(Git, where, interrupted)
    with pytest.raises(exc_type):
        ops.build(repo, ["app"], require_clean=True, expect_head=head)
    assert fired == [where]
    assert docker.builds == [] and docker.no_cache_builds == []  # compose never ran
    assert store.built() == before  # the valid record is back, not "build incomplete"


# -- 3. a failed fetch isn't reported as a successful one ------------------------------------

def _break_origin(checkout, tmp_path):
    git(checkout, "remote", "set-url", "origin", str(tmp_path / "no-such-origin.git"))


def test_cli_pull_after_a_check_whose_fetch_failed_names_it_as_failed(settings, checkout, tmp_path,
                                                                     monkeypatch):
    s = dataclasses.replace(settings, check_images=True)
    _break_origin(checkout, tmp_path)
    docker = LateRefusal(checkout, 2)  # the stack check passes, pull_images' refuses
    row = {"ref": "mariadb:10.11", "services": ["a"], "label": "Update available", "state": "image-update",
           "path": "image:mariadb:10.11", "error": "", "remote": {}, "changelog": {}}
    monkeypatch.setattr(engine, "check_images", lambda *a, **k: ([dict(row)], ""))
    monkeypatch.setattr(ops_module.Docker, "from_settings", lambda *_a, **_k: docker)
    refreshed = []
    real = Ops.refresh_images
    monkeypatch.setattr(Ops, "refresh_images", lambda self: (refreshed.append(True), real(self))[1])
    args = types.SimpleNamespace(wait_lock=0, image="mariadb:10.11", changelog=False, yes=True)
    with pytest.raises(TargetRefusal) as exc:
        cli.cmd_pull(s, Store(s.data_dir), args)
    msg = str(exc.value)
    snap = Store(s.data_dir).snapshot()
    assert snap is not None and snap["repos"][0]["error"].startswith("fetch failed")
    # Round 7: the failed fetch is named as tried (it may have moved some
    # refs), never as "fetched".
    assert "fetched origin" not in msg
    assert (f"Steps taken before this refusal: tried to fetch origin for {checkout} (it failed; some "
            "remote-tracking refs may have moved); recorded assumed builds for app, web; saved the status "
            "snapshot; no checkout moved; nothing was pulled, built or recreated") in msg
    assert exc.value.changed is True and refreshed == [True]  # the snapshot was written


def test_a_failed_status_fetch_alone_is_named_as_tried(settings, checkout, docker_for, tmp_path):
    # Round 7 reversed this test's expectation (it was "changes nothing"):
    # git fetch isn't atomic, so a failed fetch is a step that may have
    # changed something.
    _break_origin(checkout, tmp_path)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    st = ops.status(ops.find("checkout"), fetch=True)
    assert st.error.startswith("fetch failed")
    refusal = ops._refusal("refused")
    assert refusal.changed is True and "nothing was changed" not in str(refusal)
    assert str(refusal) == (f"refused. Steps taken before this refusal: tried to fetch origin for {checkout} "
                            "(it failed; some remote-tracking refs may have moved); no checkout moved; "
                            "nothing was pulled, built or recreated")
