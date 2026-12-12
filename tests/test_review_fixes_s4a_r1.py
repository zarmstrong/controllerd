"""Review round 1 of stage 4a (PR #53): what reaches a model request, links
from remotes with user information, secrets registered per setting,
inherited git config keys git rejects, and resumed log streams.

1. Every text of an AI request goes through redact.clean where the request
   is put together (summary._request_for), image changelogs included, and
   before anything is cut.
2. engine.web_url works from the raw remote URL (in memory) and skips its
   user information itself: the link no longer depends on how the URL is
   shown. A URL git refuses to show (a password, credentialsInUrl=die)
   still gives its link.
3. redact.remember registers values per name: a new value replaces the old
   one, which stays redacted as retired; no limit ever drops a current one.
4. Inherited GIT_CONFIG_COUNT / GIT_CONFIG_PARAMETERS keys git rejects
   (git_config_parse_key's rules) drop their whole family, with the warning.
5. A resumed log stream starts at a line's start: redact.clean always sees
   whole lines.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time

import pytest
from conftest import git
from test_ai_summary import REAL_REQUEST, FakeModel, changelog, image_row

from controllerd import engine, gitpolicy, jobs, redact, registry, summary
from controllerd.config import Settings
from controllerd.engine import discover, inspect_repo
from controllerd.gitrepo import Git
from controllerd.store import Store

SECRET = "hunter2-s3cr3t-value"
TOKEN = "ghp_tok3nValue0123456789"


# -- 1. everything a model request carries is cleaned -----------------------------------------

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


def _sent(model) -> str:
    return json.dumps(model.requests[-1]["body"])


def test_an_image_changelog_reaches_the_model_without_credentials_or_secrets(ai, model):
    redact.remember("CONTROLLERD_GITHUB_TOKEN", TOKEN)
    cl = changelog(
        releases=[{"tag": "v1.1.0", "name": f"Widget {TOKEN}",
                   "body": f"- mirror at https://user:{SECRET}@git.example/x.git\n- token {TOKEN} rotated",
                   "url": "", "published": None, "prerelease": False, "truncated": False}],
        commits=[{"sha": "a" * 40, "subject": f"ci: push to https://bot:{SECRET}@ci.example/r", "author": "dev",
                  "url": "", "body": f"uses {TOKEN}"}],
        notes=[f"tag list from https://{TOKEN}@registry.example/v2"])
    for which in (summary.CHANGELOG, summary.TAG_CHANGELOG):
        row = image_row(**{which: cl})
        summary.ask_model(ai, summary.source_text(ai, row, which))
        sent = _sent(model)
        assert SECRET not in sent and TOKEN not in sent, sent
        assert "https://***@git.example/x.git" in sent and "- mirror at" in sent  # (the rest was sent)
        assert redact.SECRET_MASK in sent


def test_the_request_itself_cleans_whatever_text_it_is_given(ai, model):
    # A path that built its text without cleaning (or a future one): the
    # request is where it's caught. Both APIs.
    redact.remember("CONTROLLERD_GITHUB_TOKEN", TOKEN)
    raw = f"notes: https://user:{SECRET}@h.example/x and {TOKEN}"
    for provider in ("openai", "anthropic"):
        ai.ai_provider = provider
        summary.ask_model(ai, raw)
        sent = _sent(model)
        assert SECRET not in sent and TOKEN not in sent and "user:" not in sent, sent
        assert "https://***@h.example/x" in sent


def test_release_notes_cut_through_a_credential_leave_none_of_it(ai, model):
    # The cut (ai_release_chars) falls inside the password: cleaned before
    # the cut, not after (a cut "https://user:hunt" has no @ left to tell).
    ai.ai_release_chars = 1000
    head = "x" * (1000 - len("see https://user:hunt")) + "see "
    cl = changelog(releases=[{"tag": "v1.1.0", "name": "x", "body": head + f"https://user:{SECRET}@h.example/x"}])
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    summary.ask_model(ai, text)
    sent = _sent(model)
    assert "hunt" not in sent and "user:" not in sent, sent


# -- 2. links from remotes, whatever their user information ------------------------------------

LINK = "https://github.com/o/r"


@pytest.mark.parametrize("url", [
    "ssh://git@github.com/o/r.git",
    "git@github.com:o/r.git",
    "https://github.com/o/r.git",
    f"https://user:{SECRET}@github.com/o/r.git",
    f"https://{TOKEN}@github.com/o/r.git",
    "git+ssh://git@github.com/o/r.git",
    f"ssh://user:{SECRET}@github.com:22/o/r",
])
def test_every_remote_form_gives_its_link_and_shows_no_credentials(settings, docker_for, checkout, url):
    git(checkout, "remote", "set-url", "origin", url)
    repos, _ = discover(docker_for(), str(settings.repo_root))
    st, _ = inspect_repo(settings, repos[0], {}, fetch=False)
    assert st.web_url == LINK
    shown = Git(str(checkout)).remote_url("origin")
    stored = json.dumps(st.to_dict())
    for text in (shown, stored, st.web_url):
        assert SECRET not in text and TOKEN not in text, text
    if url.startswith("https://") and "@" in url:
        assert shown == "https://***@github.com/o/r.git"  # an https user name is masked too
    assert Git(str(checkout)).remote_url("origin", raw=True) == url  # (in memory only)


@pytest.mark.parametrize("url", [
    "https://github.com@evil.example/o/r.git",  # github.com as the user name: not GitHub
    "https://evil.example#@github.com/o/r",
    "/srv/git/r.git",
    "https://gitlab.com/o/r.git",
])
def test_lookalike_remotes_give_no_link(url):
    assert engine.web_url(url) == ""


# -- 3. secrets registered per setting ----------------------------------------------------------

def test_a_rotated_key_is_always_redacted():
    redact.remember("CONTROLLERD_GITHUB_TOKEN", TOKEN)
    redact.remember("CONTROLLERD_DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/hooksecret99")
    for i in range(100):
        redact.remember("CONTROLLERD_AI_API_KEY", f"sk-rotated-{i:04d}-value")
    current = "sk-rotated-0099-value"
    assert redact.clean(f"key {current}") == f"key {redact.SECRET_MASK}"
    assert redact.clean("prev sk-rotated-0098-value") == f"prev {redact.SECRET_MASK}"  # retired, still redacted
    assert redact.clean(f"t {TOKEN} h https://discord.example/api/webhooks/1/hooksecret99") == (
        f"t {redact.SECRET_MASK} h {redact.SECRET_MASK}")
    # Bounded: the oldest retired values went first, never a current one.
    assert redact.clean("sk-rotated-0000-value") == "sk-rotated-0000-value"


def test_a_key_rotated_through_the_settings_is_redacted(monkeypatch):
    monkeypatch.setenv("CONTROLLERD_GITHUB_TOKEN", TOKEN)
    for i in range(100):
        monkeypatch.setenv("CONTROLLERD_AI_API_KEY", f"sk-settings-{i:04d}-value")
        Settings.from_env()
    assert redact.clean("sk-settings-0099-value") == redact.SECRET_MASK
    assert redact.clean(TOKEN) == redact.SECRET_MASK


# -- 4. inherited config keys git rejects --------------------------------------------------------

KEYS = [
    # (key, git accepts it)
    ("a.b", True), ("A-1.B-2", True), ("-a.b", True), ("1a.b", True), ("a.b-", True),
    ("a.b.c.d", True), ("a..b", True), (".a.b", True), ("a.ä x/y.b", True),
    ("url.https://x y.insteadOf", True),
    ("nosection", False), (".a", False), ("a.", False), ("a_b.c", False), ("a b.c", False),
    ("ä.b", False), ("a.b_c", False), ("a.b c", False), ("a.1b", False), ("a.-b", False),
    ("a.b\t", False), ("a.x\ny.c", False), ("a.b.ä", False),
]


def _raw_git(cwd, extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(extra)
    return subprocess.run(["git", "-C", str(cwd), "rev-parse", "--git-dir"], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("key, accepted", KEYS)
def test_key_rules_are_gits_own(tmp_path, key, accepted):
    git(tmp_path, "init", "-q")
    res = _raw_git(tmp_path, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": "v"})
    assert (res.returncode == 0) is accepted, res.stderr  # the premise, from real git
    assert gitpolicy.valid_key(key) is accepted


@pytest.mark.parametrize("env, name", [
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "nosection", "GIT_CONFIG_VALUE_0": "secret-v"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.abbrev", "GIT_CONFIG_VALUE_0": "12",
      "GIT_CONFIG_KEY_1": "a_b.c", "GIT_CONFIG_VALUE_1": "secret-v"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.1b", "GIT_CONFIG_VALUE_0": "secret-v"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.", "GIT_CONFIG_VALUE_0": "secret-v"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.x\ny.c", "GIT_CONFIG_VALUE_0": "secret-v"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "ä.b", "GIT_CONFIG_VALUE_0": "secret-v"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_PARAMETERS": "'nosection=secret-v'"}, "GIT_CONFIG_PARAMETERS"),
    ({"GIT_CONFIG_PARAMETERS": "'core.abbrev=9' 'a.b c'='secret-v'"}, "GIT_CONFIG_PARAMETERS"),
    ({"GIT_CONFIG_PARAMETERS": "'a.b '='secret-v'"}, "GIT_CONFIG_PARAMETERS"),  # not trimmed in this form
    ({"GIT_CONFIG_PARAMETERS": "'a.-b=secret-v'"}, "GIT_CONFIG_PARAMETERS"),
])
def test_a_key_git_rejects_drops_its_family_and_git_runs(tmp_path, monkeypatch, capsys, env, name):
    git(tmp_path, "init", "-q")
    assert _raw_git(tmp_path, env).returncode != 0  # git itself refuses to run with it
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    g = Git(str(tmp_path))
    assert g.out("rev-parse", "--git-dir") == ".git"  # runs
    assert g.out("config", "--get", "transfer.credentialsInUrl") == "die"
    assert g.ok("config", "--get", "core.abbrev") is False  # the whole family went
    err = capsys.readouterr().err
    assert name in err and "secret-v" not in err


def test_valid_inherited_entries_apply_and_controllerds_win(tmp_path, monkeypatch, capsys):
    git(tmp_path, "init", "-q")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "3")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.https://x y/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "short:")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "Core.Abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "11")
    monkeypatch.setenv("GIT_CONFIG_KEY_2", "transfer.credentialsInUrl")
    monkeypatch.setenv("GIT_CONFIG_VALUE_2", "allow")
    # The old form's key is trimmed by git: accepted.
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "' log.showSignature =false' 'safe.directory'='*'")
    g = Git(str(tmp_path))
    assert g.out("config", "--get", "core.abbrev") == "11"
    assert g.out("config", "--get", "log.showsignature") == "false"
    assert g.out("ls-remote", "--get-url", "short:r") == "https://x y/r"
    assert g.out("config", "--get", "transfer.credentialsInUrl") == "die"
    assert g.out("config", "--get", "safe.directory") == ""  # the reset comes after the inherited "*"
    assert capsys.readouterr().err == ""


# -- 5. resumed log streams: whole lines only -----------------------------------------------------

LINE = f"12:00:00 fetch failed: unable to access 'https://user:{SECRET}@h.example/x/'\n"


@pytest.fixture
def legacy_job(settings):
    store = Store(settings.data_dir)
    manager = jobs.JobManager(store)
    job = manager.submit("check", "legacy", "u", lambda ctx: ctx.log("before"))
    while manager.get(job.id).status not in jobs.FINISHED:
        time.sleep(0.02)
    log = settings.data_dir / "logs" / f"job-{job.id}.log"
    start = log.stat().st_size
    with open(log, "a") as fh:  # as an older version wrote it: verbatim
        fh.write(LINE)
        fh.write("12:00:01 after\n")
    return manager, job, start


def _offsets(start):
    """Every offset from the line's start through its @."""
    return range(start, start + LINE.index("@") + 2)


def test_read_log_starts_at_a_lines_start(legacy_job):
    manager, job, start = legacy_job
    for offset in _offsets(start):
        text, end = manager.read_log(job.id, offset)
        assert text.startswith(LINE), (offset, text)  # the whole line, for redact.clean to see
        assert manager.line_start(job.id, offset) == start
        assert text.endswith("after\n") and end == start + len(LINE) + len("12:00:01 after\n")
    # Past the end: from the end (nothing more), never inside a line.
    assert manager.read_log(job.id, 10 ** 9)[0] == ""


def test_a_resumed_stream_never_shows_part_of_a_credential(settings, legacy_job):
    from fastapi.testclient import TestClient

    from controllerd.auth import Users
    from controllerd.web import create_app

    _, job, start = legacy_job
    Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
    app = create_app(settings, start_scheduler=False)
    scheme = start + len(LINE.split("https")[0])  # where "https" begins
    points = {
        "in the scheme": scheme + 2, "in the separator": scheme + len("https:/"),
        "in the user name": scheme + len("https://us"), "in the password": scheme + len("https://user:hunt"),
    }
    got = {}
    with TestClient(app, base_url="http://testserver") as client:
        page = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        client.post("/login", data={"username": "zach", "password": "a long enough password", "csrf": csrf})
        for what, offset in list(points.items()) + [(f"at {o}", o) for o in _offsets(start)]:
            with client.stream("GET", f"/api/jobs/{job.id}/stream", headers={"Last-Event-ID": str(offset)}) as resp:
                streamed = ""
                for chunk in resp.iter_text():
                    streamed += chunk
                    if "event: done" in streamed:
                        break
            got[what] = streamed
    leaks = {what: [p for p in (SECRET, SECRET[4:], SECRET[-8:], "user:") if p in s] for what, s in got.items()}
    assert {w: p for w, p in leaks.items() if p} == {}
    for what, streamed in got.items():
        assert "https://***@h.example" in streamed, (what, streamed)  # the line, whole and cleaned
        ids = [int(i) for i in re.findall(r"^id: (\d+)$", streamed, re.M)]
        assert ids[-1] == start + len(LINE) + len("12:00:01 after\n")
