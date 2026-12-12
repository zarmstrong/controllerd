"""Stage 1a of issue #39: targeted checks (the check-repos job) and the
console's check scheduler (signals.py): change signals, the debounce, the
skip rule, the pending set that replaces dropping work when the console is
busy, the run-lock probe, coverage by a running full check, shutdown.

Fake-backed: temporary git repos and a FakeDocker, no real docker,
registry, GitHub or Discord."""

from __future__ import annotations

import dataclasses
import re
import threading
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, git

from controllerd import binding, engine, gitrepo, jobs as jobs_mod, notify, procs, signals, web
from controllerd.jobs import FINISHED, Job, JobManager
from controllerd.ops import Ops
from controllerd.store import Busy, Store

NAMES = ("alpha", "beta", "gamma")


def wait_for(pred, timeout=20.0, what="the condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


# -- the scheduler on its own (an injected clock and fake callbacks) ---------------------------------

class Fake:
    """A Scheduler with a settable clock, recording what it submits."""

    def __init__(self, interval=0, debounce=10, seen=None, lock=True):
        self.now = 1000.0
        self.submitted = []
        self.busy = False
        self.lock = lock
        self.lines = []
        self._seen = seen
        self.n = 0
        self.sched = signals.Scheduler(
            interval, debounce, submit=self.submit, lock_free=lambda: self.lock,
            seen=lambda targets: set() if self._seen is None else self._seen(targets),
            log=self.lines.append, name=lambda p: p.rsplit("/", 1)[-1], clock=lambda: self.now, lock_retry=15)

    def submit(self, kind, title, user, repo):
        if self.busy:
            raise Busy("'Slow build' is still running")
        self.n += 1
        job = Job(id=f"j{self.n}", kind=kind, title=title, user=user, repo=repo)
        self.submitted.append(job)
        return job

    def finish(self, job, status=jobs_mod.SUCCEEDED):
        job.status = status
        self.sched.job_finished(job)


def test_a_burst_within_the_debounce_becomes_one_job():
    f = Fake(debounce=10)
    f.sched.signal("/opt/a", "a" * 40, source="webhook")
    f.now += 5
    f.sched.signal(["/opt/b/"], None)  # normalized
    f.now += 4.5
    f.sched.signal("/opt/a", "b" * 40)  # doesn't push a's due time back
    assert f.sched.step() == ""
    f.now += 0.5  # a's first signal + 10 s
    assert f.sched.step() == "check-repos"
    [job] = f.submitted
    assert (job.kind, job.title, job.user, job.repo) == ("check-repos", "Check 2 repos", "signal, webhook", "")
    run = f.sched.begin_repos(job.id)
    # Every repo pending at that moment. a had two different SHAs: a
    # must-fetch (review round 2; it used to keep the newest SHA, which let
    # a late older SHA make the skip rule drop the newer head).
    assert run.targets == {"/opt/a": None, "/opt/b": None}
    assert f.sched.step() == "busy"  # it runs: nothing more until it ends


def test_one_repo_job_title_and_a_sha_less_signal_sticks():
    f = Fake(debounce=0)
    f.sched.signal("/opt/a", None)
    f.sched.signal("/opt/a", "c" * 64)  # SHA-256 IDs are valid too; but "fetch it" stands
    assert f.sched.step() == "check-repos"
    assert (f.submitted[0].title, f.submitted[0].repo) == ("Check a", "a")
    assert f.sched.begin_repos("j1").targets == {"/opt/a": None}


@pytest.mark.parametrize("sha", ["A" * 40, "a" * 39, "a" * 41, "g" * 40, " " + "a" * 40, 5, b"a" * 40, ""])
def test_an_invalid_sha_counts_as_unknown(sha):
    assert signals.valid_sha(sha) is None
    f = Fake(debounce=0)
    f.sched.signal("/opt/a", sha)
    f.sched.step()
    assert f.sched.begin_repos("j1").targets == {"/opt/a": None}


@pytest.mark.parametrize("path", ["opt/a", "", "/opt/\0a", None, 7, "x" * 5000])
def test_a_path_that_isnt_absolute_is_dropped(path):
    f = Fake(debounce=0)
    f.sched.signal([path])
    assert f.sched.step() == "" and f.submitted == []
    assert any("not an absolute checkout path" in line for line in f.lines)


def test_too_many_repos_collapse_into_one_full_check():
    f = Fake(debounce=0)
    f.sched.signal([f"/opt/r{i}" for i in range(signals.MAX_PENDING + 1)])
    assert f.sched.step() == "check"
    [job] = f.submitted
    assert (job.kind, job.title, job.user) == ("check", "Check for updates", "signal")


def test_the_skip_rule_runs_before_a_job_is_made():
    f = Fake(debounce=0, seen=lambda targets: {p for p, sha in targets.items() if sha == "a" * 40})
    f.sched.signal("/opt/a", "a" * 40)
    assert f.sched.step() == "skipped" and f.submitted == []
    assert any("nothing to fetch" in line for line in f.lines)
    f.sched.signal("/opt/a", "b" * 40)
    assert f.sched.step() == "check-repos"


def test_no_saved_check_yet_turns_signals_into_a_full_check():
    f = Fake(debounce=0, seen=lambda targets: None)
    f.sched.signal("/opt/a", "a" * 40)
    assert f.sched.step() == "skipped"
    assert f.sched.step() == "check"
    assert f.submitted[0].kind == "check"


def test_work_that_meets_a_running_job_waits_for_its_end():
    """Old (Console.scheduler): a Busy submit was dropped silently."""
    f = Fake(interval=3600, debounce=0)
    f.busy = True
    f.now += 60
    assert f.sched.step() == "busy"  # the scheduled check: pending
    f.sched.request_full()  # due again meanwhile: still one flag
    f.sched.signal("/opt/a", None)
    assert f.sched.step() == "busy" and f.submitted == []
    f.busy = False
    assert f.sched.step() == "busy"  # nothing more until a job ends
    f.sched.job_finished(Job(id="build", kind="build", title="Slow build", user="zach"))
    assert f.sched.step() == "check"
    f.sched.begin_full("j1")  # covers the pending repo
    f.finish(f.submitted[0])
    assert f.sched.step() == "" and len(f.submitted) == 1


def test_the_next_scheduled_check_counts_from_when_one_started():
    f = Fake(interval=3600)
    f.now += 59
    assert f.sched.step() == ""
    f.now += 1  # min(60, interval) after start
    assert f.sched.step() == "check" and f.submitted[0].title == "Scheduled check"
    f.busy = True  # (a long build took the console right after)
    f.finish(f.submitted[0], jobs_mod.FAILED)  # lost the run lock: never began
    f.now += 5000  # past the next due time, held up all along
    f.sched.job_finished(Job(id="build", kind="build", title="b", user="u"))
    f.busy = False
    assert f.sched.step() == "check"
    f.sched.begin_full("j2")
    f.finish(f.submitted[1])
    f.now += 1
    assert f.sched.step() == ""  # not back to back
    f.now += 3599
    assert f.sched.step() == "check" and len(f.submitted) == 3


def test_no_scheduled_check_with_an_interval_of_0():
    f = Fake(interval=0, debounce=0)
    f.now += 10 ** 7
    assert f.sched.step() == "" and f.submitted == []
    f.sched.signal("/opt/a")
    assert f.sched.step() == "check-repos"


def test_a_held_run_lock_submits_nothing_until_it_is_free():
    f = Fake(debounce=0, lock=False)
    f.sched.signal("/opt/a")
    for _ in range(5):
        assert f.sched.step() == "locked"
    f.now += 14
    f.lock = True
    assert f.sched.step() == "locked"  # the retry delay first
    f.now += 1
    assert f.sched.step() == "check-repos"
    assert sum("run lock is held" in line for line in f.lines) == 1  # logged once per hold


def test_a_lost_race_for_the_run_lock_keeps_the_work_pending():
    f = Fake(debounce=0)
    f.sched.signal("/opt/a", "a" * 40)
    assert f.sched.step() == "check-repos"
    f.finish(f.submitted[0], jobs_mod.FAILED)  # "Not started": its check never began
    assert f.sched.step() == "locked"  # probed again only after the retry delay
    f.now += 15
    assert f.sched.step() == "check-repos"
    assert f.sched.begin_repos("j2").targets == {"/opt/a": "a" * 40}


def test_a_refused_or_failed_check_takes_its_targets_with_it():
    f = Fake(debounce=0)
    f.sched.signal("/opt/a")
    f.sched.step()
    run = f.sched.begin_repos("j1")
    f.sched.end(run)
    f.finish(f.submitted[0], jobs_mod.FAILED)
    f.now += 100
    assert f.sched.step() == "" and len(f.submitted) == 1  # no retry loop


def test_a_signal_during_a_full_check():
    f = Fake(debounce=0)
    f.sched.request_full("scheduler")
    f.sched.step()
    run = f.sched.begin_full("j1")
    f.sched.fetch_started(run, "/opt/a")
    f.sched.signal(["/opt/a", "/opt/b"])  # a: fetched already; b: not yet, covered
    f.sched.end(run)
    f.finish(f.submitted[0])
    assert f.sched.step() == "check-repos"
    assert f.sched.begin_repos("j2").targets == {"/opt/a": None}


def test_a_signal_during_a_targeted_check():
    f = Fake(debounce=0)
    f.sched.signal(["/opt/a", "/opt/b"])
    f.sched.step()
    run = f.sched.begin_repos("j1")
    f.sched.signal("/opt/c")  # not decided yet: queued
    f.sched.planned(run, {"/opt/a", "/opt/b"})
    f.sched.fetch_started(run, "/opt/a")
    f.sched.signal(["/opt/a", "/opt/b"])  # a: fetch started (queued); b: covered
    f.sched.end(run)
    f.finish(f.submitted[0])
    assert f.sched.step() == "check-repos"
    assert f.sched.begin_repos("j2").targets == {"/opt/a": None, "/opt/c": None}


def test_a_submit_error_drops_the_work_without_a_loop():
    f = Fake(interval=60, debounce=0)

    def broken(*_a):
        raise OSError("disk full")

    f.sched.submit = broken
    f.sched.signal("/opt/a")
    assert f.sched.step() == ""
    f.now += 60
    assert f.sched.step() == ""
    assert sum("not started: disk full" in line for line in f.lines) == 2
    f.sched.submit = f.submit
    assert f.sched.step() == ""  # nothing pending; the next scheduled check in 60 s
    f.now += 60
    assert f.sched.step() == "check"


def test_stop_ends_the_thread_and_discards_pending_work():
    f = Fake(interval=3600, debounce=3600)
    f.sched.signal("/opt/a")
    thread = threading.Thread(target=f.sched.run, daemon=True)
    thread.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    f.sched.stop()
    thread.join(2)
    assert not thread.is_alive() and time.monotonic() - t0 < 1
    f.now += 10 ** 6
    f.sched.signal("/opt/b")
    f.sched.request_full()
    assert f.sched.step() == "" and f.submitted == []


def test_the_job_manager_calls_on_finish_once_the_job_is_over(settings):
    manager = JobManager(Store(settings.data_dir))
    seen = []

    def hook(job):
        # Not current any more, and nothing held: the next job can start here.
        seen.append((job.status, manager.current()))
        if len(seen) == 1:
            manager.submit("check", "next", "u", lambda ctx: None)

    manager.on_finish = hook
    first = manager.submit("check", "first", "u", lambda ctx: "done")
    wait_for(lambda: len(seen) == 2, what="both jobs' hooks")
    assert seen[0] == (jobs_mod.SUCCEEDED, None)
    assert manager.get(first.id).summary == "done"


# -- through the console: temporary repos, a FakeDocker -----------------------------------------------

class Stack:
    pass


@pytest.fixture
def stack(settings, tmp_path, monkeypatch):
    """Three managed repos (alpha, beta, gamma), a full check saved, and a
    Console whose scheduler thread runs (debounce 0, a 0.2 s lock retry).
    Records every git fetch (by repo path), every process started, and the
    registry/image checks."""
    s = dataclasses.replace(settings, signal_debounce=0, discord_webhook_url="https://discord.example/hook")
    st = Stack()
    st.settings, st.data = s, Path(s.data_dir)
    st.up, st.repo = {}, {}
    services = {}
    for name in NAMES:
        up = Upstream(tmp_path / f"up-{name}")
        co = up.clone(tmp_path / "repos" / name)
        st.up[name] = up
        services[name] = {"context": str(co / "app"), "dockerfile": "Dockerfile"}
    st.docker = FakeDocker(services)
    st.fetched = []
    real_fetch = gitrepo.Git.fetch

    def fetch(self, *a, **kw):
        st.fetched.append(self.path)
        return real_fetch(self, *a, **kw)

    monkeypatch.setattr(gitrepo.Git, "fetch", fetch)
    st.argv = []
    real_popen = procs.subprocess.Popen

    def popen(*a, **kw):
        st.argv.append(list(a[0]) if not isinstance(a[0], str) else [a[0]])
        return real_popen(*a, **kw)

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    st.image_checks = []
    real_images = engine.check_images
    monkeypatch.setattr(engine, "check_images", lambda *a, **kw: st.image_checks.append(1) or real_images(*a, **kw))
    st.sent = []
    monkeypatch.setattr(notify, "send_discord", lambda url, text: st.sent.append(text))
    st.up["beta"].push("app/b.txt", "beta 1\n")  # beta has an update waiting, announced below
    store = Store(s.data_dir)
    snap = Ops(s, store, lambda _l: None, docker=st.docker).check(fetch=True)
    notify.notify(s, store, snap, lambda _l: None, sender=lambda url, text: st.sent.append(text))
    st.path = {Path(r["path"]).name: r["path"] for r in snap["repos"]}
    assert sorted(st.path) == sorted(NAMES)
    with store.run_lock():
        pass  # run.lock exists, as after any earlier job
    st.fetched.clear()
    st.image_checks.clear()
    st.argv.clear()
    st.sent.clear()
    st.console = web.Console(s, ops_factory=lambda ctx: Ops(s, Store(s.data_dir), ctx.log, docker=st.docker,
                                                             cancel=ctx.cancel))
    st.console.signals.lock_retry = 0.2
    st.console.scheduler_thread = threading.Thread(target=st.console.scheduler, name="test-scheduler", daemon=True)
    st.console.scheduler_thread.start()
    yield st
    st.console.stop()
    assert not st.console.scheduler_thread.is_alive()


def row(st, name) -> dict:
    return next(r for r in Store(st.data).snapshot()["repos"] if r["path"] == st.path[name])


def all_jobs(st, kind=None):
    return [j for j in st.console.jobs.list(500) if kind is None or j.kind == kind]


def done(st, kind, count=1):
    """Wait for count jobs of kind to have finished; returns them, oldest first."""
    found = wait_for(lambda: (lambda js: js if len(js) >= count and all(j.status in FINISHED for j in js) else None)(
        all_jobs(st, kind)), what=f"{count} {kind} job(s)")
    return sorted(found, key=lambda j: j.created)


def log_of(st, job) -> str:
    return (st.data / "logs" / f"job-{job.id}.log").read_text()


def no_actions(st):
    """A signal never builds, pulls, merges or switches."""
    assert st.docker.builds == [] and st.docker.no_cache_builds == [] and st.docker.detached == []
    gits = [a for a in st.argv if a[:1] == ["git"]]
    assert not [a for a in gits if {"merge", "switch", "pull", "checkout", "reset"} & set(a)]


def test_a_burst_of_signals_is_one_targeted_check_of_those_repos(stack):
    st = stack
    st.console.signals.debounce = 0.4  # a burst within it
    before = Store(st.data).snapshot()
    new_alpha = st.up["alpha"].push("app/a.txt", "alpha 1\n")
    new_gamma = st.up["gamma"].push("app/g.txt", "gamma 1\n")
    st.console.signal(st.path["alpha"], new_alpha, source="webhook")
    st.console.signal(st.path["gamma"] + "/")  # no SHA; a trailing slash is normalized
    st.console.signal(st.path["alpha"], new_alpha, source="webhook")
    [job] = done(st, "check-repos")
    assert (job.status, job.title, job.user) == ("succeeded", "Check 2 repos", "signal, webhook")
    assert job.summary == "2 repo(s) checked, 2 need attention"
    assert sorted(st.fetched) == sorted([st.path["alpha"], st.path["gamma"]])  # beta not fetched
    assert st.image_checks == []  # no registry, GitHub or image requests (the conftest guard refuses them too)
    after = Store(st.data).snapshot()
    for key in ("checked_at", "started_at", "images", "images_error", "skipped", "fetched"):
        assert after.get(key) == before.get(key)  # "Last check" is still the last full check
    assert row(st, "alpha")["remote_head"] == new_alpha and row(st, "alpha")["state"] == engine.UPDATE
    assert row(st, "gamma")["remote_head"] == new_gamma and row(st, "gamma")["state"] == engine.UPDATE
    assert row(st, "beta") == next(r for r in before["repos"] if r["path"] == st.path["beta"])
    assert all_jobs(st) == [job]
    no_actions(st)


def test_the_skip_rule_unknown_paths_and_invalid_shas(stack):
    st = stack
    known = row(st, "alpha")["remote_head"]
    st.console.signal(st.path["alpha"], known)  # the snapshot has it: no fetch, no job
    time.sleep(0.3)
    assert all_jobs(st) == [] and st.fetched == []
    # Uppercase isn't a commit ID: unknown, so fetched (not compared case-blind).
    st.console.signal(st.path["alpha"], known.upper())
    [job] = done(st, "check-repos")
    assert st.fetched == [st.path["alpha"]] and job.summary == "1 repo(s) checked, 0 need attention"
    # A new SHA: fetched and the row updated; an unknown path is ignored.
    new = st.up["alpha"].push("app/a.txt", "alpha 2\n")
    st.fetched.clear()
    st.console.signal([st.path["alpha"], str(st.data.parent / "not-a-repo")], new)
    second = done(st, "check-repos", 2)[1]
    assert st.fetched == [st.path["alpha"]] and row(st, "alpha")["remote_head"] == new
    assert "not-a-repo: not a managed repo; ignored" in log_of(st, second)
    no_actions(st)


def test_a_targeted_check_announces_its_rows_once(stack, monkeypatch):
    st = stack
    record = Store(st.data).read("notified.json", {})
    beta_key = record[st.path["beta"]]
    assert beta_key.startswith("update:")
    new = st.up["alpha"].push("app/a.txt", "alpha 1\n")
    st.console.signal(st.path["alpha"], new)
    done(st, "check-repos")
    [text] = st.sent
    assert "/alpha`" in text and "/beta`" not in text and "/gamma`" not in text
    record = Store(st.data).read("notified.json", {})
    assert record[st.path["alpha"]] == f"update:{new}"
    assert record[st.path["beta"]] == beta_key  # other rows' records untouched
    # The same signal again: skipped (nothing fetched, no job, no notice);
    # a SHA-less one: fetched, but the state is announced already.
    st.console.signal(st.path["alpha"], new)
    time.sleep(0.3)
    assert len(all_jobs(st, "check-repos")) == 1
    st.console.signal(st.path["alpha"])
    done(st, "check-repos", 2)
    assert len(st.sent) == 1
    # An action whose notice bookkeeping (outdate, as forget_resolved does)
    # happened after the targeted check started: its notice is suppressed.
    newer = st.up["alpha"].push("app/a.txt", "alpha 2\n")
    real = engine.inspect_all

    def action_meanwhile(*a, **kw):
        notify.outdate(Store(st.data))
        return real(*a, **kw)

    monkeypatch.setattr(engine, "inspect_all", action_meanwhile)
    st.console.signal(st.path["alpha"], newer)
    done(st, "check-repos", 3)
    assert row(st, "alpha")["remote_head"] == newer and len(st.sent) == 1
    assert Store(st.data).read("notified.json", {})[st.path["alpha"]] == f"update:{new}"  # not written
    # Positive control: without the action, the next update is announced.
    monkeypatch.setattr(engine, "inspect_all", real)
    newest = st.up["alpha"].push("app/a.txt", "alpha 3\n")
    st.console.signal(st.path["alpha"], newest)
    done(st, "check-repos", 4)
    assert len(st.sent) == 2 and "/alpha`" in st.sent[1]


def test_a_signal_during_a_build_runs_right_after_it(stack):
    """Old: a job running meant the scheduled check was dropped (and a
    signal would have been)."""
    st = stack
    gate = threading.Event()
    build = st.console.jobs.submit("build", "Slow build", "zach", lambda ctx: gate.wait(10))
    st.console.signal(st.path["alpha"])
    time.sleep(0.3)
    assert [j.kind for j in all_jobs(st)] == ["build"] and st.fetched == []
    gate.set()
    [job] = done(st, "check-repos")
    assert job.started >= st.console.jobs.get(build.id).finished
    assert st.fetched == [st.path["alpha"]]
    no_actions(st)


def test_a_scheduled_check_that_meets_a_build_runs_after_it(stack):
    """Old (Console.scheduler): a Busy submit was dropped until the next interval."""
    st = stack
    gate = threading.Event()
    st.console.jobs.submit("build", "Slow build", "zach", lambda ctx: gate.wait(10))
    st.console.signals.request_full("scheduler")
    time.sleep(0.2)
    st.console.signals.request_full("scheduler")  # due again meanwhile: one flag
    time.sleep(0.2)
    assert [j.kind for j in all_jobs(st)] == ["build"]
    gate.set()
    [job] = done(st, "check")
    assert (job.title, job.user, job.status) == ("Scheduled check", "scheduler", "succeeded")
    time.sleep(0.3)
    assert len(all_jobs(st, "check")) == 1


def test_a_cli_run_holding_the_run_lock(stack):
    st = stack
    with Store(st.data).run_lock():
        st.console.signal(st.path["alpha"])
        time.sleep(0.8)  # four retry periods
        assert all_jobs(st) == []  # no "Not started" jobs piling up
    [job] = done(st, "check-repos")
    assert job.status == "succeeded" and st.fetched == [st.path["alpha"]]


def test_a_lost_race_for_the_run_lock_puts_the_targets_back(stack):
    st = stack
    real = st.console.signals.lock_free
    probes = []

    def free_once():
        probes.append(1)
        return True if len(probes) == 1 else real()  # the CLI takes it right after the probe

    st.console.signals.lock_free = free_once
    with Store(st.data).run_lock():
        st.console.signal(st.path["alpha"])
        [lost] = done(st, "check-repos")
        assert lost.status == "failed" and "Not started" in log_of(st, lost)
        time.sleep(0.5)
        assert len(all_jobs(st)) == 1
    later = done(st, "check-repos", 2)[1]
    assert later.status == "succeeded" and st.fetched == [st.path["alpha"]]


def test_a_signal_during_a_full_check(stack, monkeypatch):
    """A repo whose fetch hasn't started is covered by the running check;
    one whose fetch started is checked again afterwards (once)."""
    st = stack
    sent = threading.Event()
    real_inspect = engine.inspect_repo

    def inspect(settings, repo, *a, **kw):
        if repo.path == st.path["gamma"]:
            assert sent.wait(10)  # gamma's fetch starts only once the signal is in
        return real_inspect(settings, repo, *a, **kw)

    monkeypatch.setattr(engine, "inspect_repo", inspect)
    recording = gitrepo.Git.fetch

    def fetch(self, *a, **kw):
        if self.path == st.path["alpha"] and not sent.is_set():
            st.console.signal([st.path["alpha"], st.path["gamma"]])
            sent.set()
        return recording(self, *a, **kw)

    monkeypatch.setattr(gitrepo.Git, "fetch", fetch)
    st.console.jobs.submit("check", "Check for updates", "zach", st.console.job_check)  # the button's job
    [full] = done(st, "check")
    assert full.status == "succeeded" and sent.is_set()
    [job] = done(st, "check-repos")
    assert log_of(st, job).count("Change signal(s) for") == 1 and "gamma" not in log_of(st, job).split(
        "Change signal(s) for")[1].splitlines()[0]
    assert st.fetched.count(st.path["alpha"]) == 2 and st.fetched.count(st.path["gamma"]) == 1
    time.sleep(0.3)
    assert len(all_jobs(st, "check-repos")) == 1


def test_a_blocked_target_refuses_the_targeted_check(stack):
    st = stack
    store = Store(st.data)
    binding.apply(store, binding.plan(st.settings, store, st.docker, undo=True))
    new = st.up["alpha"].push("app/a.txt", "x\n")
    st.argv.clear()  # (the push's own git commands)
    before = files(st.data)
    st.console.signal(st.path["alpha"], new)
    [job] = done(st, "check-repos")
    assert job.status == "failed" and job.summary.startswith("check blocked: the Compose target isn't adopted")
    log = log_of(st, job)
    assert "Change signals dropped (the next full check covers them)" in log and "Traceback" not in log
    assert st.fetched == [] and [a for a in st.argv if a[:1] == ["git"]] == [] and st.sent == []
    changed = {k for k in set(before) | set(files(st.data)) if before.get(k) != files(st.data).get(k)}
    assert changed == {"jobs.json", f"logs/job-{job.id}.log"}
    time.sleep(0.5)
    assert all_jobs(st) == [job]  # no retry loop


def files(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_no_saved_check_runs_a_full_check_instead(stack):
    st = stack
    (st.data / "snapshot.json").unlink()
    st.console.signal(st.path["alpha"])
    [job] = done(st, "check")
    assert (job.title, job.user, job.status) == ("Check for updates", "signal", "succeeded")
    assert all_jobs(st, "check-repos") == []
    assert sorted(st.fetched) == sorted(st.path.values())


def test_the_scheduler_runs_with_an_interval_of_0_and_stops_with_the_app(settings, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    up = Upstream(tmp_path / "up")
    co = up.clone(tmp_path / "repos" / "solo")
    docker = FakeDocker({"solo": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    s = dataclasses.replace(settings, check_interval=0, signal_debounce=0)
    Ops(s, Store(s.data_dir), lambda _l: None, docker=docker).check(fetch=True)
    path = Store(s.data_dir).snapshot()["repos"][0]["path"]
    app = web.create_app(s, ops_factory=lambda ctx: Ops(s, Store(s.data_dir), ctx.log, docker=docker,
                                                         cancel=ctx.cancel))
    console = app.state.console
    with TestClient(app, base_url="http://testserver"):
        thread = console.scheduler_thread
        assert thread is not None and thread.is_alive()
        real = console.signals.clock
        console.signals.clock = lambda: real() + 10 ** 7  # no scheduled check, however long
        assert console.signals.step() == ""
        new = up.push("app/x.txt", "x\n")
        console.signal(path, new)
        job = wait_for(lambda: next((j for j in console.jobs.list() if j.status in FINISHED), None))
        assert (job.kind, job.status) == ("check-repos", "succeeded")
        assert Store(s.data_dir).snapshot()["repos"][0]["remote_head"] == new
    assert not thread.is_alive() and [j.kind for j in console.jobs.list()] == ["check-repos"]


def test_shutdown_with_pending_signals(stack):
    st = stack
    st.console.signals.debounce = 3600
    st.console.signal([st.path["alpha"], st.path["beta"]])
    time.sleep(0.1)
    t0 = time.monotonic()
    st.console.begin_shutdown()
    st.console.scheduler_thread.join(2)
    assert not st.console.scheduler_thread.is_alive() and time.monotonic() - t0 < 1
    st.console.signals.debounce = 0
    st.console.signal(st.path["gamma"])
    st.console.signals.request_full()
    assert st.console.signals.step() == ""
    with pytest.raises(Busy, match="shutting down"):
        st.console.jobs.submit("check", "t", "u", lambda ctx: None)
    assert all_jobs(st) == [] and st.fetched == []


def test_the_scheduler_join_fits_the_shutdown_budget():
    """The scheduler's join is counted from the start of Console.stop, so it
    overlaps the job's wind-down (jobs.SHUTDOWN_WAIT) rather than adding to
    it: the shutdown budget tests (test_readiness, test_sessions) hold as
    they are."""
    from controllerd import cli, proxytrust

    grace = re.search(r"stop_grace_period:\s*(\d+)s", (Path(__file__).parents[1] / "compose.yaml").read_text())
    assert web.SCHEDULER_JOIN <= jobs_mod.SHUTDOWN_WAIT
    assert grace and (jobs_mod.SHUTDOWN_WAIT + proxytrust.CLOSE_WAIT + cli.GRACEFUL_SHUTDOWN
                      + 5 <= int(grace.group(1)))


def test_the_scheduler_join_overlaps_the_job_wind_down(stack, monkeypatch):
    st = stack
    joins = []
    monkeypatch.setattr(st.console.jobs, "shutdown", lambda *a, **k: time.sleep(web.SCHEDULER_JOIN + 0.2))

    class Thread:
        def join(self, timeout=None):
            joins.append(timeout)

    real = st.console.scheduler_thread
    st.console.scheduler_thread = Thread()
    st.console.stop()
    st.console.scheduler_thread = real
    real.join(5)
    assert joins == [0.0]  # its time was spent while the job wound down


def test_check_repos_needs_no_job(stack):
    """Ops.check_repos on its own: only the targets' rows change; the
    linked-worktree fetch lock and the snapshot's order are a full check's."""
    st = stack
    new = st.up["beta"].push("app/b.txt", "beta 2\n")
    ops = Ops(st.settings, Store(st.data), lambda _l: None, docker=st.docker)
    result = ops.check_repos({st.path["beta"]: new, st.path["alpha"]: row(st, "alpha")["remote_head"]})
    assert [r["path"] for r in result["rows"]] == [st.path["beta"]] and result["skipped"] == [st.path["alpha"]]
    assert st.fetched == [st.path["beta"]] and row(st, "beta")["remote_head"] == new
    assert ops.fetched_ok(st.path["beta"]) and not ops.fetched_ok(st.path["alpha"])
    states = [r["state"] for r in Store(st.data).snapshot()["repos"]]
    assert states == sorted(states, key=engine.STATE_ORDER.index)
    assert git(st.path["beta"], "rev-parse", "HEAD") != new  # fetched, never merged
