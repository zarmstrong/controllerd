"""Stage 3a of issue #12, review round 8: one regression test per finding,
each failing on the code under review (e08e90c) by its behaviour:

1. an image pull with a status snapshot already saved checks the whole
   stack first (CLI `pull` and the console's image job): a selection naming
   a project with no containers, beside the stack's started from the same
   directory, refuses with the wrong-project reason and writes nothing (an
   ordinary ActionError before any step no longer refreshes either);
2. (ParseGitRef, ported: removed when controllerd stopped predicting
   Compose's file selection);
3. ("~name" in COMPOSE_ENV_FILES: removed with it);
4. a failed fetch stays failed in the refusal's record when a later git
   query of the same inspection fails too.

Fake-backed only (a fake daemon behind procs.run, git on temporary repos)."""

from __future__ import annotations

import types

import pytest
from conftest import git
from test_compose_target_env import container, data_files
from test_review_fixes_s3a_r1 import _wrong_project, console_for, ctx_for

from controllerd import cli
from controllerd.gitrepo import Git, GitError
from controllerd.ops import Ops, TargetRefusal
from controllerd.store import Store


# -- 1. a pull from a cached snapshot checks the whole stack first ---------------------------

def _snapshot_with_image(store):
    store.save_snapshot({
        "checked_at": 1, "started_at": 1, "fetched": True, "repos": [], "skipped": [], "images_error": "",
        "images": [{"ref": "postgres:16", "services": ["db"], "label": "Update available", "state": "update",
                    "error": "", "remote": {"digest": "sha256:" + "2" * 64}, "changelog": {}}],
    })
    store.update("notified.json", {}, lambda n: {**n, "seen_at": 1})


@pytest.mark.parametrize("entry", ["cli", "console"])
def test_a_pull_with_a_snapshot_refuses_a_project_with_no_containers_unchanged(entry, settings, tmp_path,
                                                                               monkeypatch):
    s, daemon = _wrong_project(settings, tmp_path, monkeypatch, lambda compose: [
        container("zachs_stack-db-1", "db", project="zachs_stack", working_dir=compose, config_files="x"),
    ])
    store = Store(s.data_dir)
    _snapshot_with_image(store)
    if entry == "console":
        console, refreshed = console_for(s, None, monkeypatch)  # Ops with the settings' Docker
    before = data_files(s.data_dir)
    with pytest.raises(TargetRefusal) as exc:
        if entry == "cli":
            args = types.SimpleNamespace(wait_lock=0, image="postgres:16", changelog=False, yes=True)
            cli.cmd_pull(s, store, args)
        else:
            try:
                console.job_image("postgres:16")(ctx_for())
            finally:
                assert refreshed == []  # no refresh after the refusal
    msg = str(exc.value)
    assert "belongs to Compose project 'zachs_stack'" in msg and "points at the wrong project" in msg
    assert "nothing was changed" in msg and exc.value.changed is False
    after = data_files(s.data_dir)
    for files in (before, after):
        files.pop("run.lock", None)
        files.pop("snapshot.json.lock", None)
        files.pop("notified.json.lock", None)
    assert after == before  # snapshot and notification state byte-for-byte unchanged
    assert "stream" not in daemon.kinds()  # nothing pulled or recreated


# -- 4. a failed fetch stays failed -------------------------------------------------------------

@pytest.mark.parametrize("via", ["status", "check"])
def test_a_failed_fetch_then_a_failing_status_query_is_reported_as_failed(via, settings, checkout, docker_for,
                                                                          monkeypatch):
    def fetch_fails(self, *a, **kw):
        raise GitError("could not read from remote repository")

    def status_fails(self, *a, **kw):
        raise GitError("git status failed: unreadable index")

    monkeypatch.setattr(Git, "fetch", fetch_fails)
    monkeypatch.setattr(Git, "changes", status_fails)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    if via == "status":
        st = ops.status(ops.find("checkout"), fetch=True)
        assert st.error == "git status failed: unreadable index"  # the later error is the row's
    else:
        ops.check(fetch=True)
    assert ops.fetch_error(str(checkout)).startswith("fetch failed: could not read from remote repository")
    assert not ops.fetched_ok(str(checkout))
    text = str(ops._refusal("refused"))
    assert (f"tried to fetch origin for {checkout} (it failed; some remote-tracking refs may have moved)"
            in text), text
    assert f"fetched origin for {checkout}" not in text
    assert git(checkout, "branch", "--show-current") == "main"
