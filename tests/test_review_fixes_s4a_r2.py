"""Review round 2 of stage 4a (PR #53): text cut before it was cleaned, the
git version controllerd needs, and insteadOf rules that win over the
GitHub SSH rewrite.

1. Text from outside (GitHub answers, git output, the model's answer) is
   cleaned where it comes in, before anything cuts it: a cut through a
   URL's user information (`https://user:hunt`, its @ cut off) would leave
   a part no later clean can tell. images._GitHubCache cleans GitHub's
   answers; each cut piece is cleaned once more, and redact.clean masks a
   text that ends in such cut user information (its second guard), never
   an ordinary `https://host:port/path` URL.
2. git >= 2.37 (transfer.credentialsInUrl is that version's; an older git
   ignores it and connects with the credentials): an older or unreadable
   version refuses every git command, nothing else run; the version read
   itself runs from / with no GIT_* variable or config file.
3. With CONTROLLERD_GITHUB_SSH_REWRITE on, the URL git will really use for
   an https://github.com/ remote (`git ls-remote --get-url`) must be
   git@github.com:..., else the remote is refused before it is contacted.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess

import pytest
from conftest import git
from test_ai_summary import REAL_REQUEST, FakeModel, image_row

from controllerd import gitpolicy, gitrepo, images, procs, redact, registry, summary
from controllerd.gitrepo import Git, GitError
from controllerd.ops import Ops
from controllerd.store import Store

SECRET = "hunter2-s3cr3t-value"
CUT = "https://user:hunt"  # what a cut through f"https://user:{SECRET}@..." leaves


def filler(n: int) -> str:
    """n characters of ordinary text (short words: no long letter runs)."""
    return ("ab " * (n // 3 + 1))[:n]


# -- 1. cleaned where it comes in, before any cut -----------------------------------------------

@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(registry, "_request", REAL_REQUEST)
    fake = FakeModel()
    yield fake
    fake.close()


@pytest.fixture
def ai(settings, model):
    settings.ai_base_url = model.url
    settings.ai_api_key = "sk-test-0123456789abcdef"
    settings.ai_model = "gpt-4o-mini"
    return settings


def _rel(tag, body="notes"):
    return {"tag_name": tag, "name": tag, "html_url": f"https://github.com/o/r/releases/tag/{tag}",
            "published_at": "2026-11-01T00:00:00Z", "body": body, "prerelease": False}


class GitHubFake:
    """GitHub's answers for o/r: two releases, and a compare with commits."""

    def __init__(self, releases, commits=()):
        self.rel = releases
        self.commits = list(commits)

    def tags(self, repo):
        return [r["tag_name"] for r in self.rel]

    def releases(self, repo, per_page=100, page=1):
        return self.rel[(page - 1) * per_page: page * per_page]

    def release(self, repo, tag):
        return next((r for r in self.rel if r["tag_name"] == tag), None)

    def raw_file(self, repo, tag, path):
        return None

    def compare(self, repo, a, b):
        return {"total_commits": len(self.commits), "html_url": "https://github.com/o/r/compare/x",
                "commits": [{"sha": f"{i:040x}", "html_url": "", "commit": {"message": m, "author": {"name": "dev"}}}
                            for i, m in enumerate(self.commits, 1)]}


def _compile(gh) -> dict:
    return images.changelog(images._GitHubCache(gh), "https://github.com/o/r",
                            {"version": "1.0.0", "revision": "1" * 40}, {"version": "1.1.0", "revision": "2" * 40})


def _sent_for(ai, model, cl) -> str:
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    summary.ask_model(ai, text)
    return json.dumps(model.requests[-1]["body"])


def test_a_commit_subject_cut_through_a_credential_reaches_the_model_without_it(ai, model):
    subject = filler(200 - len("see " + CUT)) + "see " + f"https://user:{SECRET}@ci.example/r"
    assert subject[:200].endswith(CUT)  # the 200-character cut falls inside the password
    gh = GitHubFake([_rel("v1.1.0"), _rel("v1.0.0")], commits=[subject + "\n\nbody"])
    cl = _compile(gh)
    leaks = {"compiled": "hunt" in json.dumps(cl) or "user:" in json.dumps(cl)}
    sent = _sent_for(ai, model, cl)
    leaks["sent"] = "hunt" in sent or "user:" in sent
    assert leaks == {"compiled": False, "sent": False}, sent
    assert "https://***@ci.example/r" not in cl["commits"][0]["subject"]  # (cut before the host)
    assert cl["commits"][0]["subject"].startswith("ab ab")


def test_a_commit_body_cut_through_a_credential_reaches_the_model_without_it(ai, model):
    body = filler(gitrepo.BODY_CHARS - len("see " + CUT)) + "see " + f"https://user:{SECRET}@ci.example/r"
    gh = GitHubFake([_rel("v1.1.0"), _rel("v1.0.0")], commits=["fix: a thing\n\n" + body])
    cl = _compile(gh)
    sent = _sent_for(ai, model, cl)
    assert {"compiled": "hunt" in json.dumps(cl), "sent": "hunt" in sent} == {"compiled": False, "sent": False}


def test_release_notes_clipped_through_a_credential_reach_the_model_without_it(ai, model):
    # images.MAX_BODY cuts the notes when the release is compiled; the AI
    # setting's own cut (at its maximum) doesn't cut them again.
    ai.ai_release_chars = images.MAX_BODY
    body = filler(images.MAX_BODY - len("see " + CUT)) + "see " + f"https://user:{SECRET}@h.example/x"
    gh = GitHubFake([_rel("v1.1.0", body=body), _rel("v1.0.0")])
    cl = _compile(gh)
    assert cl["releases"][0]["truncated"] is True
    sent = _sent_for(ai, model, cl)
    assert {"compiled": "hunt" in json.dumps(cl), "sent": "hunt" in sent} == {"compiled": False, "sent": False}


def test_markup_that_joins_a_credential_is_cleaned_once_plain(ai, model):
    # `<b></b>` (a / ends the authority) hides the @ from a clean of the raw
    # notes; made plain text they join: cleaned again after plain_notes.
    body = f"mirror: https://user:{SECRET}<b></b>@h.example/x"
    gh = GitHubFake([_rel("v1.1.0", body=body), _rel("v1.0.0")])
    cl = _compile(gh)
    assert SECRET not in json.dumps(cl) and "https://***@h.example/x" in cl["releases"][0]["body"]


def test_the_models_answer_is_cleaned_before_it_is_clipped():
    item = filler(summary.MAX_ITEM - len("see " + CUT) - 1) + "see " + f"https://user:{SECRET}@h.example/x"
    out = summary.parse_answer(json.dumps({"notable": [item], "hint": item, "safe": "yes"}))
    assert "hunt" not in json.dumps(out)


@pytest.mark.parametrize("cut", [
    lambda t: gitrepo.clip_body(t, 40),
    lambda t: summary._clip(t, 40),
    lambda t: summary._cut(t, 40 + len("\n(changelog cut short here; the rest wasn't sent)")),
])
def test_every_cut_piece_is_cleaned_again(cut):
    # Text that reached a cut uncleaned (whatever the caller): the piece is.
    text = filler(40 - len("see " + CUT) - 1) + "see " + f"https://user:{SECRET}@h.example/x " + filler(100)
    shown = cut(text)
    assert len(shown) < len(text) and "hunt" not in shown, shown


@pytest.mark.parametrize("text", [
    "see https://user:hunt",
    "https://user:hunt",
    "see https://ghp_token:",  # (a token as the user name, cut after its colon)
    "see https://user:hunt\u2026",  # (summary._clip's mark)
    "see https%3A%2F%2Fuser%3Ahunt",
    "see https%3A//user%3Ahunt",
    "see git+ssh://user:hunt",
    "x https://a:b:c",
])
def test_a_text_ending_in_cut_user_information_is_masked(text):
    shown = redact.clean(text)
    assert "hunt" not in shown and "user" not in shown and "ghp_token" not in shown and "a:b" not in shown, shown
    assert shown.endswith(redact.MASK)


@pytest.mark.parametrize("text", [
    "see https://host.example:8080/path",
    "see https://host.example:8080",
    "see https://host.example",
    "see https://[::1]:8080",
    "see https://[::1]",
    "see https://[2001:db8::1]/x",
    "https://host.example:8080 and more",
    "see https://host.example/a:b",
    "see https://user:hunt and more",  # (not the end of the text: no claim)
    "see https%3A%2F%2Fhost.example%3A8080",
    "see https%3A%2F%2Fhost.example%3A8080%2Fpath",
    "time 10:30, ratio 1:2",
])
def test_ordinary_urls_stay(text):
    assert redact.clean(text) == text


_OLD_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*(://|%3[Aa]%2[Ff]%2[Ff]|%3[Aa]//)")


def test_the_scheme_search_finds_what_the_old_regex_found():
    rnd = random.Random(4)
    alphabet = ["a", "Z", "1", "+", ".", "-", ":", "/", "%3A", "%2F", "%3a", "://", "%3A%2F%2F", "%3A//", " ", "@", "F"]
    for _ in range(5000):
        text = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 14)))
        old = [(m.start(), m.end()) for m in _OLD_SCHEME.finditer(text)]
        new = [(start, m.end()) for start, m in redact._schemes(text)]
        assert new == old, text


def test_cleaning_a_long_run_of_letters_is_linear():
    import time

    # (A regex for the whole scheme took about 7 s here: 30,000 characters,
    # a release's notes are up to 20,000 and a changelog file more.)
    text = "a" * 30000 + " https://user:pw@h/ x://y"
    began = time.monotonic()
    shown = redact.clean(text)
    assert time.monotonic() - began < 1 and "user:pw" not in shown


# -- 2. git 2.37 or later --------------------------------------------------------------------

def _fake_version(monkeypatch, output):
    """procs.run answers `git version` with output; every other command
    runs for real, and every command is recorded."""
    gitpolicy.reset()
    real = procs.run
    calls = []

    def run(cmd, *a, **kw):
        calls.append(list(cmd))
        if list(cmd) == ["git", "version"]:
            return subprocess.CompletedProcess(cmd, 0, output, "")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(procs, "run", run)
    return calls


@pytest.mark.parametrize("output", ["git version 2.34.1\n", "git version 2.36.6\n", "not a version\n", ""])
def test_an_older_or_unreadable_git_refuses_with_nothing_else_run(settings, docker_for, checkout, monkeypatch, output):
    calls = _fake_version(monkeypatch, output)
    shown = gitpolicy.parse_version(output)
    have = ".".join(map(str, shown)) if shown else "can't read"
    got = {}
    for name, attempt in (
            ("toplevel", lambda: Git.toplevel(str(checkout))),
            ("fetch", lambda: Git(str(checkout)).fetch("origin")),
            ("remote_tip", lambda: Git(str(checkout)).remote_tip("origin", "main")),
            ("check", lambda: Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for()).check(fetch=True))):
        try:
            attempt()
            got[name] = "ran"
        except GitError as exc:
            got[name] = (type(exc).__name__, "needs git 2.37 or later" in str(exc), have in str(exc))
    assert got == dict.fromkeys(("toplevel", "fetch", "remote_tip", "check"), ("GitTooOld", True, True))
    assert [c for c in calls if c[:1] == ["git"]] == [["git", "version"]]  # once, and nothing else


@pytest.mark.parametrize("output", ["git version 2.37.0\n", "git version 2.43.0\n"])
def test_git_2_37_and_later_run(checkout, monkeypatch, output):
    calls = _fake_version(monkeypatch, output)
    assert Git.toplevel(str(checkout)) == str(checkout)
    Git(str(checkout)).fetch("origin")
    assert Git(str(checkout)).remote_tip("origin", "main")
    assert calls[0] == ["git", "version"] and calls.count(["git", "version"]) == 1


def test_the_version_read_reads_no_repository_or_config(tmp_path, monkeypatch):
    # A broken repository and config around, and trace variables: `git
    # version` reads none of them (from /, no GIT_* variable, no config file).
    bad = tmp_path / "bad"
    bad.mkdir()
    git(bad, "init", "-q")
    (bad / ".git" / "config").write_text("[core\n\tbroken\n")
    trace = tmp_path / "trace"
    monkeypatch.chdir(bad)
    monkeypatch.setenv("GIT_DIR", str(bad / ".git"))
    monkeypatch.setenv("GIT_TRACE", str(trace))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(bad / ".git" / "config"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "not a key")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "x")
    gitpolicy.reset()
    found = gitpolicy.git_version()
    assert found == gitpolicy.parse_version(subprocess.run(
        ["git", "version"], capture_output=True, text=True, cwd="/",
        env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}).stdout)
    assert found is not None and not trace.exists()


def test_the_version_read_runs_from_the_root_without_git_variables(monkeypatch):
    seen = {}

    def run(cmd, *a, **kw):
        seen.update(cmd=list(cmd), cwd=kw.get("cwd"), env=dict(kw.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, "git version 2.43.0\n", "")

    monkeypatch.setenv("GIT_DIR", "/nowhere/.git")
    monkeypatch.setenv("GIT_TRACE", "/nowhere/trace")
    monkeypatch.setattr(procs, "run", run)
    gitpolicy.reset()
    assert gitpolicy.git_version() == (2, 43, 0)
    assert seen["cmd"] == ["git", "version"] and seen["cwd"] == os.sep
    git_vars = {k: v for k, v in seen["env"].items() if k.startswith("GIT_")}
    assert git_vars == {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0"}


# -- 3. an insteadOf rule that wins over the SSH rewrite --------------------------------------

@pytest.fixture
def github_checkout(tmp_path):
    repo = tmp_path / "gh"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "https://github.com/o/r.git")
    return repo


@pytest.fixture
def spy(monkeypatch):
    real = gitrepo.run_git
    calls = []

    def run_git(args, *a, **kw):
        calls.append(list(args))
        return real(args, *a, **kw)

    monkeypatch.setattr(gitrepo, "run_git", run_git)
    return calls


def _contacting(calls):
    """The commands that would contact a remote (anything but the checks)."""
    return [c for c in calls if ("fetch" in c or "ls-remote" in c) and "--get-url" not in c]


def _inherit(monkeypatch, *pairs):
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
    for i, (k, v) in enumerate(pairs):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", k)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", v)


# Where the competing rules send the remote: a path that doesn't exist, or
# a closed loopback port (nothing outside the machine, whatever happens).
MIRROR = "/nonexistent-mirror/"
LOOPBACK = "ssh://user@127.0.0.1:1/"


def _refused_everywhere(repo, calls):
    """Every command that contacts a remote refuses (RemoteRefused, saying
    how to find the rule), and none of them ran. Returns a message."""
    got = {}
    for name, attempt in (("fetch", lambda g: g.fetch("origin")),
                          ("remote_tip", lambda g: g.remote_tip("origin", "main")),
                          ("fetch_default", lambda g: g.fetch_default("origin"))):
        try:
            attempt(Git(str(repo)))
            got[name] = "ran"
        except GitError as exc:
            text = str(exc)
            got[name] = (type(exc).__name__,
                         "another insteadOf rule takes precedence over CONTROLLERD_GITHUB_SSH_REWRITE" in text,
                         f"git -C {repo} config --show-origin --get-regexp '^url\\..*\\.insteadof$'" in text)
    assert got == {name: ("RemoteRefused", True, True) for name in ("fetch", "remote_tip", "fetch_default")}
    assert _contacting(calls) == []
    return text


def test_an_inherited_rule_that_wins_refuses_the_remote(github_checkout, spy, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    # Same length as controllerd's own, read first: git keeps the first.
    _inherit(monkeypatch, (f"url.{MIRROR}.insteadOf", "https://github.com/"))
    text = _refused_everywhere(github_checkout, spy)
    assert f"{MIRROR}o/r.git" in text


def test_a_repo_config_rule_that_wins_refuses_the_remote(github_checkout, spy, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    git(github_checkout, "config", f"url.{MIRROR}.insteadOf", "https://github.com/")
    _refused_everywhere(github_checkout, spy)


def test_a_longer_rule_wins_and_refuses_the_remote(github_checkout, spy, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    git(github_checkout, "config", f"url.{LOOPBACK}.insteadOf", "https://github.com/o/")
    text = _refused_everywhere(github_checkout, spy)
    assert "ssh://***@127.0.0.1:1/r.git" in text and "user@" not in text  # shown cleaned


def test_a_winning_rule_with_a_password_never_shows_it(github_checkout, spy, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    # (git refuses the URL before connecting: transfer.credentialsInUrl=die.)
    git(github_checkout, "config", "url.https://user:" + SECRET + "@127.0.0.1:1/.insteadOf", "https://github.com/")
    with pytest.raises(GitError) as exc:
        Git(str(github_checkout)).fetch("origin")
    assert SECRET not in str(exc.value) and "user:" not in str(exc.value)
    assert _contacting(spy) == []


def test_no_competing_rule_resolves_to_ssh(github_checkout, spy, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    Git(str(github_checkout)).check_transport("origin")  # passes
    assert ["-C", str(github_checkout), "ls-remote", "--get-url", "origin"] in spy
    res = gitrepo.run_git(["-C", str(github_checkout), "ls-remote", "--get-url", "origin"])
    assert res.stdout.strip() == "git@github.com:o/r.git"


def test_with_the_rewrite_off_nothing_changes(github_checkout, spy, monkeypatch, upstream, tmp_path):
    # The other rule applies as git decides, unchecked: the fetch runs (and
    # fails: the mirror path doesn't exist), nothing asked before it.
    git(github_checkout, "config", f"url.{MIRROR}.insteadOf", "https://github.com/")
    with pytest.raises(GitError) as exc:
        Git(str(github_checkout)).fetch("origin")
    assert type(exc.value) is GitError and "insteadOf" not in str(exc.value)
    assert spy == [["-C", str(github_checkout), "fetch", "--quiet", "--prune", "origin"]]
    # A remote fetched as before (a local one here: no network in tests).
    local = upstream.clone(tmp_path / "local")
    Git(str(local)).fetch("origin")
    assert not [c for c in spy if "--get-url" in c or "config" in c]


def test_a_remote_that_isnt_github_https_isnt_checked(tmp_path, spy, monkeypatch, upstream):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    local = upstream.clone(tmp_path / "local")
    git(local, "config", f"url.{MIRROR}.insteadOf", "https://github.com/")
    Git(str(local)).fetch("origin")  # a local path: the rewrite isn't for it
    assert not [c for c in spy if "--get-url" in c]
