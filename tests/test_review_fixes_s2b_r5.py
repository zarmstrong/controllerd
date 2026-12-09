"""Review round 5 of issue #12 stage 2b (proxy trust): process-group cleanup
redesigned around one rule. A process group ID is only ever signalled while
the group's leader is unreaped (an unreaped leader pins its pid, and so the
group ID); the leader is reaped only after its group is stopped.

1. cancel() then wait_stopped() before the grace ends, on a command whose
   leader dies on SIGTERM while a child in its group ignores it: when
   wait_stopped() returns True, the child is really gone (on 108a429 the
   stop thread's poll() reaped the leader and wait_stopped() skipped it);
2. a command that completes normally while a child in its group lives on,
   run by a delayed runner: no group signal after the leader's reap (on
   108a429 the runner signalled the group ID after its own reap);
3. the order in general: over run(), a timed-out run(), stream(), and
   cancel + wait_stopped(), every killpg(pgid) comes before the leader's reap.

Each test fails on 108a429 by behaviour."""

import os
import signal
import subprocess
import sys
import threading
import time

import pytest
from controllerd import procs

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc and process groups")

# The command: a leader that starts a child in its own group (output to
# /dev/null, so no pipe-holder scan finds it), waits for the child's pid
# file, prints two lines and then exits ("exit") or sleeps ("wait", dying on
# SIGTERM). "stubborn": the child ignores SIGTERM.
COMMAND = r"""
import os, subprocess, sys, time
mode, pidfile = sys.argv[1], sys.argv[2]
child = ("import os, signal, sys, time\n"
         + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if "stubborn" in mode else "")
         + "open(sys.argv[1] + '.tmp', 'w').write(str(os.getpid()))\n"
         + "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
         + "time.sleep(60)\n")
subprocess.Popen([sys.executable, "-I", "-c", child, pidfile], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not os.path.exists(pidfile):
    time.sleep(0.01)
print("line 1")
print("line 2", flush=True)
if "exit" in mode:
    sys.exit(0)
time.sleep(60)
"""


def _cmd(mode, pidfile):
    return [sys.executable, "-I", "-c", COMMAND, mode, str(pidfile)]


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] not in ("Z", "X")
    except OSError:
        return False


def _wait_pid(path, limit=15.0):
    end = time.monotonic() + limit
    while not path.exists():
        assert time.monotonic() < end, f"{path} never appeared"
        time.sleep(0.02)
    return int(path.read_text())


def _kill_child(path):
    """Teardown: SIGKILL the child named in path if it is still ours."""
    try:
        pid = int(path.read_text())
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            if str(path).encode() not in fh.read():
                return
        os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass


class Recorder:
    """Records, in one sequence, every os.killpg and every reap of a child
    (os.waitpid returning it, or Popen._internal_poll setting returncode:
    poll() and __del__ use their own bound waitpid), and the Popens started."""

    def __init__(self, monkeypatch):
        self.events, self.started = [], []
        lock = threading.Lock()
        real_killpg, real_waitpid = os.killpg, os.waitpid
        popen_cls = subprocess.Popen
        real_poll = popen_cls._internal_poll

        def add(event):
            with lock:
                self.events.append(event)

        def killpg(pgid, sig):
            add(("killpg", pgid, sig))
            return real_killpg(pgid, sig)

        def waitpid(pid, options):
            got = real_waitpid(pid, options)
            if got[0] > 0:
                add(("reap", got[0]))
            return got

        def internal_poll(self, *a, **kw):
            before = self.returncode
            got = real_poll(self, *a, **kw)
            if before is None and self.returncode is not None:
                add(("reap", self.pid))
            return got

        def popen(*a, **kw):
            proc = popen_cls(*a, **kw)
            self.started.append(proc)
            return proc

        monkeypatch.setattr(os, "killpg", killpg)
        monkeypatch.setattr(os, "waitpid", waitpid)
        monkeypatch.setattr(popen_cls, "_internal_poll", internal_poll)
        monkeypatch.setattr(procs.subprocess, "Popen", popen)

    def leader(self):
        assert len(self.started) == 1, self.started
        return self.started[0].pid

    def check_order(self, pid, signalled=True):
        """The leader was reaped, and no killpg of its group came after that."""
        with_pid = [e for e in self.events if e[1] == pid]
        reaps = [i for i, e in enumerate(with_pid) if e[0] == "reap"]
        assert reaps, f"leader {pid} never reaped: {with_pid}"
        late = [e for e in with_pid[reaps[0]:] if e[0] == "killpg"]
        assert not late, f"group {pid} signalled after its leader was reaped: {with_pid}"
        if signalled:
            assert [e for e in with_pid if e[0] == "killpg" and e[2] != 0], with_pid


def _run_in_thread(target):
    box = {}

    def body():
        try:
            box["result"] = target()
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            box["error"] = exc

    t = threading.Thread(target=body, daemon=True)
    t.start()
    return t, box


# 1. Round 5 finding 1: wait_stopped() never reports True while a member of
# a cancelled command's group is alive.
def test_wait_stopped_true_only_when_the_group_is_really_gone(tmp_path):
    pidfile = tmp_path / "child.pid"
    token = procs.CancelToken(grace=30)
    t, box = _run_in_thread(lambda: procs.run(_cmd("wait stubborn", pidfile), timeout=60, cancel=token, grace=30))
    try:
        child = _wait_pid(pidfile)
        time.sleep(0.3)  # the leader is in its sleep
        token.cancel()
        time.sleep(0.5)  # the leader dies on SIGTERM; the child ignores it
        t0 = time.monotonic()
        gone = token.wait_stopped(time.monotonic() + 1.0)  # long before the 30s grace ends
        took = time.monotonic() - t0
        child_alive = _alive(child)
        assert not (gone and child_alive), "wait_stopped() returned True with a group member alive"
        assert gone is True and not child_alive, (gone, child_alive)
        assert took < 10, took
        t.join(15)
        assert not t.is_alive()
        assert isinstance(box.get("error"), procs.Cancelled), box
    finally:
        _kill_child(pidfile)
        t.join(35)


# 2. Round 5 finding 2: a runner, delayed in its output copy, finishing a
# command that exited normally with a child left in its group: the group is
# stopped before the leader is reaped, and never signalled after.
def test_a_delayed_runner_never_signals_the_group_after_the_reap(tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    rec = Recorder(monkeypatch)
    lines = []

    def slow_log(line):
        time.sleep(0.4)  # a blocked log write: the runner is delayed
        lines.append(line)

    try:
        code = procs.stream(_cmd("exit", pidfile), slow_log)
        child = int(pidfile.read_text())
        monkeypatch.undo()
        assert code == 0 and lines == ["line 1", "line 2"], (code, lines)
        rec.check_order(rec.leader())
        assert not _alive(child), "the leftover child outlived the command"
    finally:
        monkeypatch.undo()
        _kill_child(pidfile)


# 3. In general: every killpg(pgid) comes before the leader's reap.
def _scenario_run(pidfile):
    got = procs.run(_cmd("exit", pidfile), timeout=30, grace=2)
    assert got.returncode == 0 and got.stdout == "line 1\nline 2\n", got


def _scenario_run_stubborn(pidfile):
    got = procs.run(_cmd("exit stubborn", pidfile), timeout=30, grace=0.5)  # SIGKILL needed
    assert got.returncode == 0, got


def _scenario_timeout(pidfile):
    got = procs.run(_cmd("wait stubborn", pidfile), timeout=1.5, grace=0.5)
    assert got.returncode == 124, got


def _scenario_stream(pidfile):
    lines = []
    assert procs.stream(_cmd("exit", pidfile), lines.append) == 0
    assert lines == ["line 1", "line 2"], lines


def _scenario_cancel(pidfile):
    token = procs.CancelToken(grace=0.5)
    t, box = _run_in_thread(lambda: procs.run(_cmd("wait stubborn", pidfile), timeout=60, cancel=token, grace=0.5))
    _wait_pid(pidfile)
    time.sleep(0.3)
    token.cancel()
    assert token.wait_stopped(time.monotonic() + 5.0) is True
    t.join(15)
    assert isinstance(box.get("error"), procs.Cancelled), box


@pytest.mark.parametrize("scenario", [_scenario_run, _scenario_run_stubborn, _scenario_timeout, _scenario_stream,
                                      _scenario_cancel], ids=lambda f: f.__name__[len("_scenario_"):])
def test_every_group_signal_comes_before_the_leaders_reap(tmp_path, monkeypatch, scenario):
    pidfile = tmp_path / "child.pid"
    rec = Recorder(monkeypatch)
    try:
        scenario(pidfile)
        child = _wait_pid(pidfile, 1.0)
        leader = rec.leader()
        monkeypatch.undo()
        rec.check_order(leader)
        assert not _alive(child), "a group member outlived the command"
    finally:
        monkeypatch.undo()
        _kill_child(pidfile)
