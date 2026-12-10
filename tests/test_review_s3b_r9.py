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
