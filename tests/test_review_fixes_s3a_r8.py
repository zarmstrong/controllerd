"""Stage 3a of issue #12, review round 8: one regression test per finding,
each failing on the code under review (e08e90c) by its behaviour:

1. an image pull with a status snapshot already saved checks the whole
   stack first (CLI `pull` and the console's image job): a selection naming
   a project with no containers, beside the stack's started from the same
   directory, refuses with the wrong-project reason and writes nothing (an
   ordinary ActionError before any step no longer refreshes either);
2. compose's git remote loader is buildkit's dfgitutil.ParseGitRef, which
   sees the path url.Parse decoded: "https://example.com/stack%2egit" is a
   git remote (the table follows ParseGitRef's branches and its helpers');
3. "~name/..." in COMPOSE_ENV_FILES is not the home directory (compose-go's
   paths.ExpandUser expands only "~" and "~/..."): both env-file stages
   read the literal ./~name directory;
4. a failed fetch stays failed in the refusal's record when a later git
   query of the same inspection fails too.

Fake-backed only (a fake daemon behind procs.run, git on temporary repos)."""

from __future__ import annotations

import types

import pytest
from conftest import git
from test_compose_target_env import container, data_files
from test_review_fixes_s3a_r1 import _wrong_project, console_for, ctx_for

from controllerd import cli, composeenv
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


# -- 2. ParseGitRef, with Go's url.Parse -------------------------------------------------------

@pytest.mark.parametrize("entry, remote", [
    # ParseGitRef: "./" and "../" are local (ErrInvalidArgument).
    ("./stack.git", False), ("../stack.git", False),
    # "github.com/...": url.Parse, then loadQuery.
    ("github.com/acme/stack", True), ("github.com/acme/stack#main:deploy", True),
    ("github.com/acme/stack?ref=main", True), ("github.com/acme/stack?foo=1", False),  # unexpected query
    ("github.com/acme/st%zzack", False),  # url.Parse: invalid escape
    # ParseURL: a git protocol (ErrInvalidProtocol otherwise), url.Parse, FromURL.
    ("ftp://example.com/stack.git", False), ("file:///srv/stack.git", False),
    ("git://example.com/acme/stack", True), ("ssh://git@example.com/acme/stack", True),
    ("ssh://git@example.com:x/acme/stack", False),  # parseHost: invalid port
    # http(s): the decoded path must end in ".git".
    ("https://example.com/stack%2egit", True), ("https://example.com/stack%2Egit", True),
    ("http://example.com/stack.git", True), ("HTTPS://example.com/acme/stack.git#main:deploy", True),
    ("https://example.com/a%2fstack.git", True), ("https://example.com/stack.git/", False),
    ("https://example.com/compose.yaml", False), ("https://example.com", False),
    ("https://example.com/stack%2", False), ("https://example.com/stack%zz.git", False),  # PathUnescape fails
    ("https://example.com/stack.git#ma%zz", False),  # setFragment fails
    ("https://ex%41mple.com/stack.git", False),  # %-escaped ASCII in the host
    ("https://ex%c3%a9.com/stack.git", True),  # non-ASCII may be escaped in the host
    ("https://us er@example.com/stack.git", False),  # invalid userinfo
    ("https://user:p%zz@example.com/stack.git", False),
    ("https://example.com/stack.git\x01", False),  # control character
    # loadQuery's branches.
    ("https://example.com/stack.git?ref=main", True), ("https://example.com/stack.git?ref=a&ref=b", False),
    ("https://example.com/stack.git?ref=", False), ("https://example.com/stack.git?submodules", True),
    ("https://example.com/stack.git?submodules=maybe", False), ("https://example.com/stack.git?keep-git-dir=1", True),
    ("https://example.com/stack.git?fetch-by-commit=false", True), ("https://example.com/stack.git?mtime=commit", True),
    ("https://example.com/stack.git?mtime=now", False), ("https://example.com/stack.git?tag=v1&branch=main", False),
    ("https://example.com/stack.git?tag=v1&ref=refs/tags/v1", True), ("https://example.com/stack.git?tag=v1&ref=v1", False),
    ("https://example.com/stack.git?ref=main#dev", False), ("https://example.com/stack.git?subdir=a#:b", False),
    ("https://example.com/stack.git?checksum=abc&branch=main", True),
    ("https://example.com/stack.git?a=%zz", True),  # URL.Query() drops what it can't read
    # Not a URL: sshutil.ParseSCPStyleURL (ErrUnknownProtocol otherwise).
    ("git@github.com:acme/stack.git", True), ("git@github.com:acme/stack?ref=main", True),
    ("git@github.com:acme/stack?foo=1", False), ("git@github.com:acme/stack?a=1;b=2", False),  # ParseQuery error
    ("git@github.com:acme/st\nack", False),  # Go's "." doesn't match a newline
    ("compose.yaml", False), ("/srv/stack/compose.yaml", False),
])
def test_git_remotes_follow_buildkit_parse_git_ref(entry, remote):
    assert composeenv._remote(entry) is remote


def test_a_percent_encoded_git_compose_file_is_remote(tmp_path):
    compose = tmp_path / "docker"
    compose.mkdir()
    env = {"COMPOSE_FILE": "https://example.com/stack%2egit", "COMPOSE_PATH_SEPARATOR": ";", "PWD": str(compose)}
    assert composeenv.compose_file_dir(str(compose), env) is None  # the remote loader's directory


# -- 3. "~name" in COMPOSE_ENV_FILES ---------------------------------------------------------

def test_a_named_tilde_env_file_is_read_from_the_same_literal_path_in_both_stages(tmp_path):
    compose = tmp_path / "docker"
    (compose / "~deploy").mkdir(parents=True)
    (compose / "sub").mkdir()
    (compose / "~deploy" / "settings.env").write_text("COMPOSE_FILE=sub/compose.yaml\nSTAGE=local\n")
    home = tmp_path / "home"
    (home / "deploy").mkdir(parents=True)
    (home / "deploy" / "settings.env").write_text("STAGE=home\n")
    env = {"COMPOSE_ENV_FILES": "~deploy/settings.env", "HOME": str(home), "PWD": str(compose)}
    literal = str(compose / "~deploy" / "settings.env")
    # setEnvWithDotEnv (not ExpandUser'd) and toProjectOptions (ExpandUser'd): the same file.
    assert composeenv.env_files(str(compose), env, normalized=False) == [literal]
    assert composeenv.env_files(str(compose), env, normalized=True) == [literal]
    assert composeenv.dotenv_process_env(str(compose), env)["COMPOSE_FILE"] == "sub/compose.yaml"
    first = composeenv.first_environment(str(compose), env)
    assert first["STAGE"] == "local"
    assert composeenv.compose_file_dir(str(compose), env) == str(compose / "sub")
    # "~/..." stays different between the stages, as in compose: only toProjectOptions expands it.
    env["COMPOSE_ENV_FILES"] = "~/deploy/settings.env"
    assert composeenv.env_files(str(compose), env, normalized=False) == [str(compose / "~" / "deploy" / "settings.env")]
    assert composeenv.env_files(str(compose), env, normalized=True) == [str(home / "deploy" / "settings.env")]
    # paths.ExpandUser's cases: "~" alone, "~/...", "~name", no HOME, not leading.
    expand = getattr(composeenv, "expand_user", None) or getattr(composeenv, "_expand_user")
    assert [expand(p, {"HOME": "/home/u/"}) for p in ("~", "~/", "~/a//b", "~u", "~u/x", "a/~/b", "/~")] == [
        "/home/u", "/home/u", "/home/u/a/b", "~u", "~u/x", "a/~/b", "/~"]
    assert expand("~/x", {}) == "~/x" and expand("~/x", {"HOME": ""}) == "~/x"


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
