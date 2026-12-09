"""Review round 7 of issue #12 stage 2b: one regression test per finding,
each failing on 089af4e by behaviour.

1. after the group's final SIGKILL, the reap waits for every member to
   finish dying (one the /proc scan missed included): when a stop returns
   reaped and clean, nothing of the group is still alive;
2. a pipe holder whose SIGTERM is refused (a policy that allows SIGKILL)
   still gets the SIGKILL; a refusal isn't "gone"."""

import os
import signal
import subprocess
import sys
import time

import pytest
from controllerd import procs
from test_review_fixes_s2b_r6 import _alive

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux") or not hasattr(os, "pidfd_open"),
                                reason="Linux process groups, /proc and pidfds")


def test_a_clean_reap_leaves_no_member_alive(tmp_path, monkeypatch):
    pidfile = tmp_path / "member.pid"
    code = ("import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n")
    proc = subprocess.Popen([sys.executable, "-I", "-c", code], start_new_session=True)
    getattr(procs, "_attach_pidfd", lambda p: None)(proc)
    while not procs._exited(proc):
        time.sleep(0.01)
    member = int(pidfile.read_text())
    real = procs._members_left
    scans = []

    def members_left(pgid):
        scans.append(pgid)
        return False if len(scans) == 1 else real(pgid)  # the first scan misses it

    monkeypatch.setattr(procs, "_members_left", members_left)
    # Make dying visible: the member's SIGKILL is delivered only after a
    # moment, as a process busy in the kernel would take to die.
    real_killpg = os.killpg

    def killpg(pgid, sig):
        real_killpg(pgid, sig)
        if sig == signal.SIGKILL:
            time.sleep(0)  # (delivery is asynchronous; the reap must wait for it)

    monkeypatch.setattr(procs.os, "killpg", killpg)
    try:
        assert procs._stop_group(proc, 1.0) is True
        assert proc.returncode is not None
        assert not _alive(member), "the stop reported a clean group with a member still alive"
    finally:
        try:
            os.kill(member, signal.SIGKILL)
        except OSError:
            pass


def test_a_refused_sigterm_still_escalates_to_sigkill(monkeypatch):
    r, w = os.pipe()
    holder = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"], pass_fds=(w,),
                              start_new_session=True)
    os.close(w)
    real = signal.pidfd_send_signal

    def send(pidfd, sig, *a):
        if sig == signal.SIGTERM:
            raise PermissionError(1, "Operation not permitted")
        return real(pidfd, sig, *a)

    try:
        time.sleep(0.2)
        monkeypatch.setattr(signal, "pidfd_send_signal", send)
        monkeypatch.setattr(procs, "_pidfd_ok", True)
        procs.stop_pipe_holders([r], grace=0.3)
        monkeypatch.undo()
        assert holder.wait(timeout=5) == -signal.SIGKILL
    finally:
        os.close(r)
        if holder.returncode is None:
            holder.kill()
            holder.wait()
