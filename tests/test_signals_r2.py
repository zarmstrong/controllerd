"""Stage 1a of issue #39, review round 2: coalescing two different SHAs for
one repo keeps it a must-fetch (an older SHA arriving after a newer one
can't make the skip rule drop the newer head); shutdown closes job
admission before the scheduler stops, so a scheduler submit already past
its own stop check is refused rather than started."""

from __future__ import annotations

import pytest
from test_signals import Fake, stack  # noqa: F401 - stack is a fixture

from controllerd.store import Busy

A, B = "a" * 40, "b" * 40


def test_an_older_sha_after_a_newer_one_still_fetches():
    # The last check has A; B is pushed, then a late delivery says A again.
    f = Fake(debounce=10, seen=lambda targets: {p for p, sha in targets.items() if sha == A})
    f.sched.signal("/opt/a", B)
    f.sched.signal("/opt/a", A)
    f.now += 10
    assert f.sched.step() == "check-repos"
    assert f.sched.begin_repos("j1").targets == {"/opt/a": None}


def test_the_same_sha_twice_stays_skippable():
    f = Fake(debounce=10, seen=lambda targets: {p for p, sha in targets.items() if sha == A})
    f.sched.signal("/opt/a", A)
    f.sched.signal("/opt/a", A)
    f.now += 10
    assert f.sched.step() == "skipped" and f.submitted == []


@pytest.mark.parametrize("how", ["begin_shutdown", "stop"])
def test_shutdown_refuses_a_submit_that_raced_the_scheduler_stop(stack, monkeypatch, how):  # noqa: F811
    st = stack
    real_stop = st.console.signals.stop
    outcome = []

    def stop():
        real_stop()
        if outcome:
            return  # (the fixture's own stop at teardown)
        # The scheduler thread's submit, right after the scheduler stopped
        # but already past its own stop check.
        try:
            st.console._submit_scheduled("check", "Scheduled check", "scheduler", "")
            outcome.append("submitted")
        except Busy:
            outcome.append("refused")

    monkeypatch.setattr(st.console.signals, "stop", stop)
    getattr(st.console, how)()
    assert outcome == ["refused"]
    assert [j for j in st.console.jobs.list() if j.kind == "check"] == [] and st.fetched == []
