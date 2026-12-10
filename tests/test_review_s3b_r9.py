"""Review round 9 of stage 3b (#12): an early stop waits for the check
thread, so a docker inspect spawned just before the cancel is registered
(and stopped) before serve exits."""

import threading

from controllerd import cli, procs, readiness


def test_r9_2_early_stop_waits_for_the_check_thread_to_register_its_child():
    spawned, gate = threading.Event(), threading.Event()
    events = []

    def check(cancel):
        # Between Popen and cancel.attach(): the child exists, the token
        # doesn't know it yet, and the cancel arrives in this window.
        spawned.set()
        gate.wait(30)
        events.append("attached")  # attach() on a cancelled token stops the child
        raise procs.Cancelled()

    checker = readiness.Checker(check)
    checker.start()
    assert spawned.wait(10)
    result = []

    def stop():
        result.append(cli._stopped_before_start(checker, cli._EarlyStop()))
        events.append("returned")

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    try:
        stopper.join(0.5)
        # The stop is bounded (procs.GRACE + 1 s), but must not return while
        # the check thread may still be about to register a running child.
        assert stopper.is_alive(), "the early stop returned before the check thread registered its child"
    finally:
        gate.set()
        stopper.join(30)
    assert result == [0]
    assert events == ["attached", "returned"]


def test_r10_1_a_stop_before_uvicorn_listens_stops_the_cold_check(settings):
    # A stop caught by uvicorn's own handlers during its setup sets
    # should_exit, so startup() never listens and the lifespan never runs:
    # the cold app's check thread (and its docker inspect) must still stop.
    import asyncio

    import uvicorn

    from controllerd.web import create_cold_app

    started = threading.Event()

    def check(cancel):
        started.set()
        cancel.wait(30)  # stands in for a docker inspect, stopped by the cancel
        raise procs.Cancelled()

    checker = readiness.Checker(check)
    checker.start()
    assert started.wait(10)
    app = create_cold_app(settings, checker)
    server = cli.console_server(uvicorn.Config(app, host="127.0.0.1", port=0))
    server.should_exit = True  # the stop uvicorn's handler recorded during setup
    try:
        asyncio.run(server.startup())
        assert not checker._thread.is_alive(), "the check thread outlived a stop before listening"
    finally:
        checker.stop()
        checker.join(10)


def test_r11_1_children_of_the_check_thread_get_stop_signals_unblocked(tmp_path):
    # The check thread blocks SIGTERM/SIGINT (procs.block_stop_signals);
    # a docker it runs (a shell or Python wrapper included) must not inherit
    # that, or the cancel's SIGTERM waits for the SIGKILL after the grace.
    import signal
    import sys

    script = ("import re\n"
              "print(re.search(r'SigBlk:\\s*([0-9a-f]+)', open('/proc/self/status').read()).group(1))\n")
    out = []

    def worker():
        procs.block_stop_signals()
        res = procs.run([sys.executable, "-c", script], timeout=30)
        out.append(res)
        out.append(signal.pthread_sigmask(signal.SIG_BLOCK, []))

    t = threading.Thread(target=worker)
    t.start()
    t.join(60)
    res, mask_after = out
    blocked = int(res.stdout.strip(), 16)
    for sig in (signal.SIGTERM, signal.SIGINT):
        assert not blocked & (1 << (sig - 1)), f"the child inherited {sig!r} blocked"
        assert sig in mask_after  # the thread itself keeps them blocked


def test_r11_2_job_history_pruning_never_deletes_through_a_swapped_logs_dir(settings, tmp_path):
    import os

    from controllerd import jobs as jobs_mod
    from controllerd.store import Store

    store = Store(settings.data_dir)
    manager = jobs_mod.JobManager(store)
    old = jobs_mod.Job(id="old", kind="check", title="t", user="u", created=1.0)
    manager._jobs = {"old": old}
    for i in range(jobs_mod.MAX_HISTORY):
        manager._jobs[f"j{i}"] = jobs_mod.Job(id=f"j{i}", kind="check", title="t", user="u", created=2.0 + i)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "job-old.log").write_text("not controllerd's\n")
    logs = store.logs
    for p in logs.iterdir():
        p.unlink()
    logs.rmdir()
    logs.symlink_to(elsewhere)  # logs/ swapped for a link after the console started
    manager._persist()
    assert (elsewhere / "job-old.log").read_text() == "not controllerd's\n"
    assert "old" not in manager._jobs
    assert os.path.islink(logs)
