"""Stage 1a of issue #39, review round 3: a full check (the "Check for
updates" button's) that begins and ends while the scheduler decides on a
full check of its own covers it: no second full check right after. Found
while chasing a load flake: the scheduler waits for its own submitted job's
end (not only a job count), and its run-lock probe can't overlap a console
job taking the run lock."""

from __future__ import annotations

import time

from test_signals import Fake, stack  # noqa: F401 - stack is a fixture

from controllerd.jobs import RUNNING, SUCCEEDED, Job, JobManager
from controllerd.store import Store


def _manual_check(f, job_id="manual"):
    run = f.sched.begin_full(job_id)
    f.sched.end(run)
    f.sched.job_finished(Job(id=job_id, kind="check", title="Check for updates", user="zach"))


def test_a_manual_check_during_the_run_lock_probe_covers_the_scheduled_one():
    f = Fake(interval=3600, debounce=0)
    f.now += 60  # the first scheduled check is due

    def probe():
        _manual_check(f)  # the button's check runs while the scheduler probes
        return True

    f.sched.lock_free = probe
    assert f.sched.step() == "" and f.submitted == []
    f.sched.lock_free = lambda: True
    f.now += 1
    assert f.sched.step() == ""  # next one: interval after the manual check
    f.now += 3599
    assert f.sched.step() == "check"


def test_a_manual_check_between_the_decision_and_the_job_start_covers_it():
    f = Fake(interval=3600, debounce=0)
    f.now += 60
    real_submit = f.submit

    def submit(*a):
        _manual_check(f)  # began and ended right before this submit
        return real_submit(*a)

    f.sched.submit = submit
    assert f.sched.step() == "check"
    assert f.sched.begin_scheduled_full(f.submitted[0].id) is None  # nothing to do
    f.finish(f.submitted[0])
    assert f.sched.step() == ""  # it began (not a lost race): no retry delay, nothing due
    f.now += 1
    assert f.sched.step() == "" and len(f.submitted) == 1


def test_a_scheduled_check_still_runs_when_nothing_covered_it():
    f = Fake(interval=3600, debounce=0)
    f.now += 60
    f.sched.signal("/opt/a")  # pending: the scheduled check covers it
    assert f.sched.step() == "check"
    run = f.sched.begin_scheduled_full(f.submitted[0].id)
    assert run is not None and run.full and run.targets == {"/opt/a": None}


def test_a_new_request_after_the_manual_check_is_served_by_the_scheduled_job():
    f = Fake(interval=0, debounce=0)
    f.sched.request_full("signal")
    real_submit = f.submit

    def submit(*a):
        _manual_check(f)
        f.sched.request_full("signal")  # asked for again after the manual check began
        return real_submit(*a)

    f.sched.submit = submit
    assert f.sched.step() == "check"
    assert f.sched.begin_scheduled_full(f.submitted[0].id) is not None


def test_a_job_ending_during_the_submit_doesnt_unblock_the_scheduler():
    """Another job's end between the step's look and the submit must not let
    the scheduler go on (probing the run lock, submitting again) while its
    own job is starting."""
    f = Fake(debounce=0)
    f.sched.signal("/opt/a")
    real_submit = f.submit

    def submit(*a):
        job = real_submit(*a)
        f.sched.job_finished(Job(id="build", kind="build", title="Slow build", user="zach"))
        return job

    f.sched.submit = submit
    probes = []
    f.sched.lock_free = lambda: probes.append(1) or True
    assert f.sched.step() == "check-repos"
    f.sched.signal("/opt/b")
    assert f.sched.step() == "busy" and len(f.submitted) == 1 and len(probes) == 1
    assert f.sched._wait_time(f.now) is None  # sleeps until its job ends
    run = f.sched.begin_repos(f.submitted[0].id)  # (it takes b along: pending when it began)
    assert run.targets == {"/opt/a": None, "/opt/b": None}
    f.sched.end(run)
    f.finish(f.submitted[0])
    assert f.sched.step() == "" and len(f.submitted) == 1


def test_a_job_that_ended_before_the_submit_returned_doesnt_block():
    f = Fake(debounce=0)
    f.sched.signal("/opt/a")
    real_submit = f.submit

    def submit(*a):
        job = real_submit(*a)
        f.sched.begin_repos(job.id)
        f.finish(job)  # done before the scheduler even saw the job
        return job

    f.sched.submit = submit
    assert f.sched.step() == "check-repos"
    f.sched.signal("/opt/b")
    f.sched.submit = real_submit
    assert f.sched.step() == "check-repos"


def test_a_job_taking_the_run_lock_waits_for_the_probe(tmp_path):
    """The scheduler's probe and a starting job's run-lock take are
    serialized (JobManager.run_lock_gate): the probe's brief hold can't make
    a console job fail "Not started"."""
    store = Store(tmp_path / "data")
    manager = JobManager(store)
    with manager.run_lock_gate, store.run_lock(timeout=0):  # a probe in progress
        job = manager.submit("build", "Build", "zach", lambda ctx: True)
        time.sleep(0.2)
        assert manager.get(job.id).status == RUNNING  # waiting, not failed
    deadline = time.monotonic() + 10
    while manager.current() is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert manager.get(job.id).status == SUCCEEDED


def test_the_console_probe_takes_the_gate(stack):  # noqa: F811
    st = stack
    held = []

    class Gate:
        def __enter__(self):
            held.append("in")

        def __exit__(self, *exc):
            held.append("out")

    st.console.jobs.run_lock_gate = Gate()
    assert st.console._run_lock_free() is True and held == ["in", "out"]
