"""Stage 1a of issue #39, review round 1: signals that arrive before a
targeted check decided its fetches are covered by it; a console job's end
lets queued checks start at once (not after the CLI retry delay); the
CLI's `check --notify` summarizes and notifies under the run lock, so a
console's targeted check can't run in between and make its notice stale."""

from __future__ import annotations

from test_review_s3c_narrow import _make, cli_stack  # noqa: F401 - cli_stack is a fixture
from test_signals import Fake
from test_target_binding import run_cli

from controllerd import notify, summary
from controllerd.jobs import Job
from controllerd.store import Busy, Store


def test_a_signal_before_the_plan_is_covered_by_it():
    f = Fake(debounce=0)
    f.sched.signal("/opt/a", "a" * 40)
    assert f.sched.step() == "check-repos"
    run = f.sched.begin_repos("j1")
    f.sched.signal("/opt/a")  # nothing decided yet: queued for now
    f.sched.planned(run, {"/opt/a"})  # it fetches a, and that fetch hasn't started
    f.sched.end(run)
    f.finish(f.submitted[0])
    f.now += 100
    assert f.sched.step() == "" and len(f.submitted) == 1  # no second fetch of a


def test_a_planned_repo_whose_fetch_started_stays_queued():
    f = Fake(debounce=0)
    f.sched.signal("/opt/a")
    f.sched.step()
    run = f.sched.begin_repos("j1")
    f.sched.fetch_started(run, "/opt/a")
    f.sched.signal("/opt/a", "b" * 40)  # after its fetch started: queued
    f.sched.planned(run, {"/opt/a"})
    f.sched.end(run)
    f.finish(f.submitted[0])
    assert f.sched.step() == "check-repos"


def test_a_console_job_ending_lets_queued_work_start_at_once():
    f = Fake(debounce=0, lock=False)  # a console build holds the run lock
    f.sched.signal("/opt/a")
    assert f.sched.step() == "locked"
    f.lock = True
    f.sched.job_finished(Job(id="build", kind="build", title="Slow build", user="zach"))
    assert f.sched.step() == "check-repos"  # no 15 s retry delay after the build


def test_cli_check_summarizes_and_notifies_under_the_run_lock(cli_stack, monkeypatch, capsys):  # noqa: F811
    data, _checkout, docker = cli_stack
    _make("adopted", capsys, data, docker)
    held = {}

    def probe(name):
        def call(*_a, **_kw):
            try:
                with Store(data).run_lock(timeout=0):
                    held[name] = False
            except Busy:
                held[name] = True
            return 0
        return call

    monkeypatch.setattr(summary, "auto_summarize", probe("summary"))
    monkeypatch.setattr(notify, "notify", probe("notify"))
    code, out, err = run_cli(capsys, "check", "--notify")
    assert code == 0, out + err
    assert held == {"summary": True, "notify": True}
