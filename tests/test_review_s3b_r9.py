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


def test_r12_1_a_stop_re_raised_after_the_handoff_is_recorded_where_it_is_ignored():
    # PID 1 without an init ignores a default-disposition SIGTERM: modelled
    # by SIG_IGN as the previous handler. serve must still see the stop, or
    # a restart requested just before would re-exec despite it.
    import os
    import signal

    class FakeServer:
        should_exit = False
        stop_signal = None

    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    early = cli._EarlyStop()
    try:
        early.install()
        server = FakeServer()
        early.attach(server)
        early.handoff()  # uvicorn's run() is over and gave the handlers back
        os.kill(os.getpid(), signal.SIGTERM)  # handled on the main thread
        assert server.stop_signal == signal.SIGTERM
    finally:
        early.restore()
        signal.signal(signal.SIGTERM, previous)


def test_r12_2_a_persistent_host_submount_carried_by_a_bind_qualifies():
    from controllerd import identity, storage

    docker = [identity.Mount("bind", "/opt", "/opt")]
    base = [storage.MountEntry("/", "overlay"), storage.MountEntry("/opt", "ext4")]
    assert storage.mount_problem("/opt/controllerd/data",
                                 base + [storage.MountEntry("/opt/controllerd/data", "xfs")],
                                 docker, realpath=lambda p: p) == ""
    # A tmpfs there is still lost with the container.
    assert "tmpfs" in storage.mount_problem("/opt/controllerd/data",
                                            base + [storage.MountEntry("/opt/controllerd/data", "tmpfs")],
                                            docker, realpath=lambda p: p)
    # Only a bind carries submounts; /opt2 is not under /opt.
    assert storage.mount_problem("/opt/controllerd/data",
                                 base + [storage.MountEntry("/opt/controllerd/data", "xfs")],
                                 [identity.Mount("volume", "v", "/opt")], realpath=lambda p: p) != ""
    assert storage.mount_problem("/opt2/data", base + [storage.MountEntry("/opt2", "xfs")],
                                 docker, realpath=lambda p: p) != ""


def test_r13_1_a_stop_taken_before_the_restart_handlers_prevents_the_exec(monkeypatch):
    # serve's provisional handlers record a stop (server.stop_signal) that,
    # for PID 1 without an init, the previous disposition then ignores:
    # _restart must see it and never exec.
    import os
    import signal

    calls = []
    monkeypatch.setattr(os, "execv", lambda *a: calls.append(a))
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)  # PID 1 without an init
    try:
        cli._restart(lambda line: None, stopped=lambda: signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert calls == []


def test_r13_2_the_checked_data_dir_replaced_by_a_link_is_refused(tmp_path):
    import os

    import pytest

    from controllerd import storage
    from controllerd.store import Store

    real = tmp_path / "elsewhere"
    real.mkdir(mode=0o700)
    data = tmp_path / "data"
    data.symlink_to(real)  # the checked path, replaced by a link since
    with pytest.raises(storage.StorageError, match="symbolic link"):
        Store(data, create=False)
    loose = tmp_path / "loose"
    loose.mkdir()
    os.chmod(loose, 0o755)  # a directory, but not the private one checked
    with pytest.raises(storage.StorageError):
        Store(loose, create=False)
    assert os.listdir(real) == [] and os.listdir(loose) == []


def test_r14_1_a_data_dir_replaced_after_the_check_gets_no_lock_file(settings, tmp_path):
    import os

    import pytest

    from controllerd import storage

    data = tmp_path / "d14"
    data.mkdir(mode=0o700)
    checked = storage.inspect_dir(data)
    os.rename(data, tmp_path / "moved14")
    target = tmp_path / "target14"
    target.mkdir(mode=0o700)
    data.symlink_to(target)  # swapped in after the read-only check
    with pytest.raises(storage.StorageError, match="replaced"):
        readiness.open_storage(settings, checked, procs.CancelToken())
    assert os.listdir(target) == []  # no session.key.lock (nor anything) written through the link


def test_r14_2_a_failed_exec_exits_without_interpreter_shutdown(monkeypatch):
    import os

    exits = []
    monkeypatch.setattr(os, "execv", lambda *a: (_ for _ in ()).throw(PermissionError(13, "denied")))
    monkeypatch.setattr(cli, "_hard_exit", exits.append, raising=False)
    cli._restart(lambda line: None)
    assert exits == [cli.RESTART_FAILED]


def test_r14_3_a_log_thread_that_cant_start_doesnt_kill_the_caller(monkeypatch):
    def no_threads(self):
        raise RuntimeError("can't start new thread")

    log = readiness.LineLog(write=lambda line: None)
    monkeypatch.setattr(threading.Thread, "start", no_threads)
    log("a failed check")  # must not raise: the check thread would die with it
    monkeypatch.undo()
    log("the next line")  # a thread can be had again: the writer starts
    assert log._writer is not None


def test_r15_1_a_slow_but_passing_check_gets_a_longer_wait_after_the_restart():
    # Valid storage whose check takes longer than FIRST_CHECK_WAIT went cold,
    # passed, re-exec'd and timed out again forever: the restart now passes
    # on how long the passing check took.
    import time

    argv = ["/usr/bin/python3", "/usr/local/bin/controllerd", "serve", "--port", "8080"]
    slow = readiness.FIRST_CHECK_WAIT + 10
    out = readiness.restart_argv(argv + ["--first-check-wait=40.0"], slow)
    assert out == argv + [f"--first-check-wait={2 * slow + 2:.1f}"]
    assert readiness.restart_argv(argv, 0.5) == argv  # a fast check: the command line as it was
    assert readiness.first_check_wait(2 * slow + 2) == 2 * slow + 2
    assert readiness.first_check_wait(None) == readiness.FIRST_CHECK_WAIT
    assert readiness.first_check_wait(10_000) == readiness.FIRST_CHECK_WAIT_MAX
    # Taken off before parsing: the CLI parser's contract (tests/compat) is unchanged.
    assert cli._take_first_check_wait(["serve", "--port", "1", "--first-check-wait=62.0"]) == (
        ["serve", "--port", "1"], 62.0)
    assert cli.FIRST_CHECK_WAIT_ARG == readiness.WAIT_OPTION + "="

    def check(cancel):
        time.sleep(0.05)
        return "ok"

    checker = readiness.Checker(check, log=lambda line: None)
    assert checker.attempt().passed and checker.passed_in >= 0.05


def test_r15_2_the_cli_refuses_a_data_dir_replaced_during_its_check(settings, tmp_path, monkeypatch):
    import os
    import stat as stat_mod

    import pytest

    from controllerd import storage

    data = tmp_path / "d15"
    data.mkdir(mode=0o700)
    real_check = storage.check

    def check(s, **kw):
        checked = real_check(s, **kw)
        os.rename(data, tmp_path / "moved15")  # a restore, while Docker was asked
        data.mkdir()
        os.chmod(data, 0o755)
        return checked

    monkeypatch.setattr(storage, "check", check)
    s = settings
    s.data_dir = data
    with pytest.raises(storage.StorageError, match="replaced"):
        storage.preflight(s)
    assert stat_mod.S_IMODE(os.stat(data).st_mode) == 0o755 and os.listdir(data) == []


def test_r16_1_a_host_disk_of_the_roots_type_is_not_the_containers_own_filesystem():
    from controllerd import identity, storage

    text = ("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"          # vfs driver: an ext4 root
            "2 1 8:2 /opt /opt rw - ext4 /dev/sda2 rw\n"
            "3 2 8:17 / /opt/controllerd/data rw - ext4 /dev/sdb1 rw\n")
    mounts = storage.parse_mounts(text)
    docker = [identity.Mount("bind", "/opt", "/opt")]
    # Round 17: neither type nor device tells a host disk from the container's
    # own filesystem bound there from inside, so neither refuses it.
    assert storage.mount_problem("/opt/controllerd/data", mounts, docker, realpath=lambda p: p) == ""
    same_dev = mounts[:2] + [storage.MountEntry("/opt/controllerd/data", "ext4")]
    assert storage.mount_problem("/opt/controllerd/data", same_dev, docker, realpath=lambda p: p) == ""


def test_r16_2_a_check_too_slow_for_any_restart_wait_doesnt_restart():
    assert not readiness.restart_would_loop(None)
    assert not readiness.restart_would_loop(50.0)
    # Round 17: a 60-110 s check fits the restarted process's 120 s wait.
    assert not readiness.restart_would_loop(100.0)
    assert readiness.restart_would_loop(readiness.FIRST_CHECK_WAIT_MAX)


def test_r17_1_a_declined_pass_keeps_checking_and_a_later_one_restarts(monkeypatch):
    monkeypatch.setattr(readiness, "RETRY_FIRST", 0.01)
    monkeypatch.setattr(readiness, "RETRY_MAX", 0.01)
    answers = [False, True]  # too slow once, then fine
    calls = []

    def on_pass():
        calls.append(1)
        return answers.pop(0)

    checker = readiness.Checker(lambda cancel: "ok", log=lambda line: None)
    checker.start()
    checker.first(10)
    checker.go_cold(on_pass, 0.01)
    checker._thread.join(10)
    assert calls == [1, 1] and checker.passed


def test_r16_3_a_stop_during_prepare_makes_no_session_key(settings, tmp_path, monkeypatch):
    import os

    import pytest

    from controllerd import storage

    data = tmp_path / "d16"
    data.mkdir(mode=0o700)
    checked = storage.inspect_dir(data)
    token = procs.CancelToken()
    real_prepare = storage.prepare

    def prepare(c):
        path = real_prepare(c)
        token.cancel()  # SIGTERM while prepare() was stuck on a slow filesystem
        return path

    monkeypatch.setattr(storage, "prepare", prepare)
    with pytest.raises(procs.Cancelled):
        readiness.open_storage(settings, checked, token)
    assert not (data / "session.key").exists()


def test_r18_2_a_stop_during_the_key_lookups_writes_nothing(settings, tmp_path, monkeypatch):
    import os

    import pytest

    from controllerd import storage

    for when in ("first", "second"):
        data = tmp_path / f"d18{when}"
        data.mkdir(mode=0o700)
        checked = storage.inspect_dir(data)
        token = procs.CancelToken()
        real_read = storage.read_session_key
        calls = []

        def read(path, _when=when, _token=token, _calls=calls):
            _calls.append(1)
            value = real_read(path)
            if (_when == "first" and len(_calls) == 1) or (_when == "second" and len(_calls) == 2):
                _token.cancel()  # SIGTERM while the lookup was stuck on the filesystem
            return value

        monkeypatch.setattr(storage, "read_session_key", read)
        with pytest.raises(procs.Cancelled):
            readiness.open_storage(settings, checked, token)
        monkeypatch.undo()
        assert not (data / "session.key").exists(), when
        if when == "first":
            assert os.listdir(data) == []  # not even session.key.lock


def test_r19_1_a_data_dir_replaced_during_the_key_read_is_refused(settings, tmp_path, monkeypatch):
    import os

    import pytest

    from controllerd import storage

    data = tmp_path / "d19"
    data.mkdir(mode=0o700)
    (data / "session.key").write_text("k" * 64 + "\n")
    os.chmod(data / "session.key", 0o600)
    checked = storage.inspect_dir(data)
    real_read = storage.read_session_key

    swapped = []

    def read(path):
        value = real_read(path)  # read through its open file...
        if not swapped:
            swapped.append(1)
            os.rename(data, tmp_path / "moved19")  # ...while a restore swaps the directory
            data.mkdir(mode=0o700)
        return value

    monkeypatch.setattr(storage, "read_session_key", read)
    with pytest.raises(storage.StorageError, match="replaced"):
        readiness.open_storage(settings, checked, procs.CancelToken())
    assert os.listdir(data) == []  # no logs/, no new key: never started over with empty state


def test_r19_2_a_stop_during_the_settings_read_builds_no_console(settings, tmp_path, monkeypatch):
    import os

    import pytest

    from controllerd import storage
    from controllerd.web import create_app

    data = tmp_path / "d19b"
    data.mkdir(mode=0o700)
    token = procs.CancelToken()
    opened = readiness.open_storage(settings, storage.inspect_dir(data), token)
    real_apply = type(settings).apply_saved

    def apply_saved(self):
        real_apply(self)
        token.cancel()  # SIGTERM while data/settings.json was being read

    monkeypatch.setattr(type(settings), "apply_saved", apply_saved)
    with pytest.raises(procs.Cancelled):
        create_app(settings, opened=opened, cancel=token)
    assert "jobs.json" not in os.listdir(data)


def test_r20_1_the_cli_refuses_a_dir_replaced_after_its_preflight(tmp_path, monkeypatch):
    import os

    from controllerd import storage

    data = tmp_path / "d20"
    data.mkdir(mode=0o700)
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(data))
    real = storage.prepare

    def prepare(checked):
        path = real(checked)
        os.rename(data, tmp_path / "moved20")  # a restore, right after the preflight
        data.mkdir(mode=0o700)  # another valid directory there now
        return path

    monkeypatch.setattr(storage, "prepare", prepare)
    ran = []
    monkeypatch.setattr(cli, "cmd_status", lambda settings, store, args: ran.append(1) or 0)
    assert cli.main(["status", "--no-fetch"]) == 2
    assert ran == [] and os.listdir(data) == []


def test_r20_2_a_stop_during_the_dir_recheck_prevents_prepare(settings, tmp_path, monkeypatch):
    import os
    import stat as stat_mod

    import pytest

    from controllerd import storage

    for keyed in (True, False):
        data = tmp_path / f"d20{keyed}"
        data.mkdir()
        os.chmod(data, 0o755)  # prepare() would tighten it and make logs/
        if keyed:
            (data / "session.key").write_text("k" * 64 + "\n")
            os.chmod(data / "session.key", 0o600)
        checked = storage.inspect_dir(data)
        token = procs.CancelToken()
        real = storage.still_checked
        calls = []

        def still(c, _token=token, _calls=calls):
            real(c)
            _calls.append(1)
            if len(_calls) == 2:
                _token.cancel()  # SIGTERM while the re-check's lstat was stuck

        monkeypatch.setattr(storage, "still_checked", still)
        with pytest.raises(procs.Cancelled):
            readiness.open_storage(settings, checked, token)
        monkeypatch.undo()
        assert stat_mod.S_IMODE(os.stat(data).st_mode) == 0o755, keyed
        assert not (data / "logs").exists(), keyed


def test_r21_1_a_recorded_stop_is_seen_by_cancel_checks_before_the_watcher_runs():
    import os
    import signal

    import pytest

    early = cli._EarlyStop()
    early.install()
    try:
        w, early._w = early._w, -1  # the watcher never hears of it: the worst scheduling
        os.kill(os.getpid(), signal.SIGTERM)  # handled on this (main) thread
        assert early.requested
        with pytest.raises(procs.Cancelled):
            early.token.check()  # open_storage's checks between writes
        early._w = w
    finally:
        early.restore()
