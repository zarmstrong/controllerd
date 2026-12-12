"""Review round 3 of stage 4a (PR #53): short secrets, the order of a
settings save, and the first `git version` read under the caller's token.

1. Every non-empty registered secret value is redacted, however short (a
   value under 8 characters used to be ignored, so a short AI key reached
   snapshots, job logs and model requests).
2. Settings.apply_saved registers the new secret values with redact BEFORE
   it publishes them (the one dict update): no thread can read a new key
   while the sanitizer knows only the old one.
3. The first `git version` read runs under the cancel token and grace of
   the git call that needs it, within its own short timeout: a cancelled
   read raises Cancelled at once and caches nothing (a later call reads
   again); concurrent first callers share one read, each waiting with its
   own token.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time

import pytest
from conftest import commit, git
from test_ai_summary import REAL_REQUEST, FakeModel, image_row
from test_review_fixes_s4a_r2 import GitHubFake, _compile, _rel
from test_settings_page import form

from controllerd import gitpolicy, jobs, procs, redact, registry, settings_page, summary
from controllerd.engine import discover, inspect_repo
from controllerd.gitrepo import Git
from controllerd.store import Store

KEY = "Qz7"  # a 3-character AI key: the settings accept it


# -- 1. a short secret is redacted everywhere ----------------------------------------------------

@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(registry, "_request", REAL_REQUEST)
    fake = FakeModel()
    yield fake
    fake.close()


def test_a_three_character_ai_key_is_masked_in_the_snapshot_the_job_log_and_the_model_request(
        settings, model, upstream, checkout, docker_for):
    settings.ai_base_url = model.url
    settings.ai_model = "gpt-4o-mini"
    settings.ai_api_key = KEY
    settings.apply_saved()  # registers it, as Settings.from_env and every save do
    subject = f"ci: rotate the {KEY} key"
    upstream.push("web/y.txt", "y\n", subject)  # an incoming commit's subject

    # The snapshot row (what snapshot.json saves and the dashboard shows).
    repos, _ = discover(docker_for(), str(settings.repo_root))
    st, _ = inspect_repo(settings, repos[0], {}, fetch=True)
    snapshot = json.dumps(st.to_dict())
    assert "ci: rotate the" in snapshot  # (the premise: the subject is there)

    # A job log line built from it.
    manager = jobs.JobManager(Store(settings.data_dir))
    job = manager.submit("check", "check", "u", lambda ctx: ctx.log(f"incoming: {subject}"))
    while manager.get(job.id).status not in jobs.FINISHED:
        time.sleep(0.02)
    log = (settings.data_dir / "logs" / f"job-{job.id}.log").read_text()
    assert "incoming: ci: rotate the" in log

    # A changelog (a commit subject and release notes) sent to the model.
    gh = GitHubFake([_rel("v1.1.0", body=f"- the {KEY} key was rotated"), _rel("v1.0.0")],
                    commits=[subject + "\n\nbody"])
    cl = _compile(gh)
    summary.ask_model(settings, summary.source_text(settings, image_row(changelog=cl), summary.CHANGELOG))
    sent = json.dumps(model.requests[-1]["body"])
    assert "ci: rotate the" in sent

    leaks = {"snapshot": KEY in snapshot, "job log": KEY in log, "changelog": KEY in json.dumps(cl),
             "model request": KEY in sent}
    assert leaks == dict.fromkeys(leaks, False), leaks
    assert redact.SECRET_MASK in snapshot and redact.SECRET_MASK in log and redact.SECRET_MASK in sent


# -- 2. registered before published ---------------------------------------------------------------

def test_a_saved_key_is_redacted_before_it_becomes_readable(settings):
    old, new = "sk-old-0123456789", "sk-new-9876543210"
    settings.ai_model = "gpt-4o-mini"
    settings.ai_api_key = old
    settings.apply_saved()
    seen = []

    class Publish(dict):
        """The live settings' __dict__: its update() is the moment new
        values become readable (Settings.apply_saved's one dict update)."""

        def update(self, *a, **kw):
            values = dict(*a, **kw)
            if values.get("ai_api_key"):
                key = values["ai_api_key"]
                seen.append((key, redact.clean(f"k={key}"), redact.clean(f"k={old}")))
            super().update(*a, **kw)

    settings.__dict__ = Publish(settings.__dict__)
    settings_page.save(settings, Store(settings.data_dir), form(ai_api_key_action="set", ai_api_key=new), "zach")
    assert settings.ai_api_key == new  # (the premise: published through the intercepted update)
    at_new = [s for s in seen if s[0] == new]
    assert at_new, seen
    # At the moment the new key became readable: it was redacted already,
    # and the old one still is (retired).
    assert all(shown == "k=<redacted>" and old_shown == "k=<redacted>" for _, shown, old_shown in at_new), seen


# -- 3. the first `git version` read under the caller's token -------------------------------------

class StalledProbe:
    """procs.run with a `git version` that hangs: it ends only when the
    token it was given is cancelled (Cancelled, as procs.run raises) or
    when released (by the test, or a timer bounding the old code)."""

    def __init__(self, monkeypatch, answer="git version 2.43.0\n"):
        self.real = procs.run
        self.answer = answer
        self.release = threading.Event()
        self.started = threading.Event()
        self.tokens = []
        monkeypatch.setattr(procs, "run", self.run)

    def run(self, cmd, *a, **kw):
        if list(cmd) != ["git", "version"]:
            return self.real(cmd, *a, **kw)
        token = kw.get("cancel")
        self.tokens.append(token)
        assert kw.get("timeout") is not None and kw["timeout"] <= 30
        self.started.set()
        while not self.release.wait(0.01):
            if token is not None and token.cancelled:
                raise procs.Cancelled()
        return subprocess.CompletedProcess(list(cmd), 0, self.answer, "")


@pytest.fixture
def stalled(monkeypatch):
    gitpolicy.reset()  # (conftest knows the real git's version: unknown again here)
    probe = StalledProbe(monkeypatch)
    bound = threading.Timer(5.0, probe.release.set)  # bounds the old code's hang
    bound.start()
    yield probe
    bound.cancel()
    probe.release.set()


def test_a_stalled_first_probe_is_cancelled_through_the_jobs_token(settings, stalled, tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    commit(repo, "f", "x\n")
    manager = jobs.JobManager(Store(settings.data_dir))
    job = manager.submit("check", "check", "u", lambda ctx: Git(str(repo), cancel=ctx.cancel).out("rev-parse", "HEAD"))
    assert stalled.started.wait(5)
    t0 = time.monotonic()
    manager.cancel(job.id)
    while manager.get(job.id).status not in jobs.FINISHED:
        time.sleep(0.01)
    took = time.monotonic() - t0
    outcome = {"status": manager.get(job.id).status, "prompt": took < 2.0,
               "cached": "value" in gitpolicy._version, "probe left": "probe" in gitpolicy._version}
    assert outcome == {"status": jobs.CANCELLED, "prompt": True, "cached": False, "probe left": False}, (took, outcome)
    assert isinstance(stalled.tokens[0], procs.CancelToken)  # the job's own token
    # A later call reads the version again (nothing was cached).
    stalled.release.set()
    assert Git(str(repo)).out("rev-parse", "--git-dir") == ".git"
    assert len(stalled.tokens) == 2 and gitpolicy._version["value"] == (2, 43, 0)


def test_concurrent_first_callers_share_one_probe(stalled):
    got = []
    threads = [threading.Thread(target=lambda: got.append(gitpolicy.git_version())) for _ in range(4)]
    for t in threads:
        t.start()
    assert stalled.started.wait(5)
    time.sleep(0.2)  # every caller is in by now: one runs the probe, the others wait for it
    stalled.release.set()
    for t in threads:
        t.join(5)
    assert got == [(2, 43, 0)] * 4 and len(stalled.tokens) == 1


def test_a_waiter_leaves_on_its_own_cancel_and_probes_itself_after_a_cancelled_probe(stalled):
    first, waiter = procs.CancelToken(), procs.CancelToken()
    outcome = {}

    def call(name, token):
        try:
            outcome[name] = gitpolicy.git_version(cancel=token)
        except procs.Cancelled:
            outcome[name] = "cancelled"

    a = threading.Thread(target=call, args=("first", first))
    a.start()
    assert stalled.started.wait(5)
    b = threading.Thread(target=call, args=("waiter", waiter))
    b.start()
    time.sleep(0.2)
    t0 = time.monotonic()
    waiter.cancel()  # the waiter's own token: it leaves at once, the probe goes on
    b.join(2)
    assert outcome.get("waiter") == "cancelled" and time.monotonic() - t0 < 1.0
    assert a.is_alive() and len(stalled.tokens) == 1
    # Another waiter; the probe it waits for is cancelled: it probes itself.
    third = procs.CancelToken()
    c = threading.Thread(target=call, args=("third", third))
    c.start()
    time.sleep(0.2)
    first.cancel()
    a.join(2)
    assert outcome.get("first") == "cancelled"
    deadline = time.monotonic() + 2
    while len(stalled.tokens) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert stalled.tokens[1] is third  # its own probe, under its own token
    stalled.release.set()
    c.join(5)
    assert outcome.get("third") == (2, 43, 0) and gitpolicy._version["value"] == (2, 43, 0)
