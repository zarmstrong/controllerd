"""Review round 6 of issue #12 stage 2b: one regression test per finding,
each failing on ab7f394 by behaviour.

1. the "nothing left in the group" check is a /proc snapshot: a member that
   forks after it and exits before being looked at must not leave its child
   running once the leader is reaped (one SIGKILL to the group, sent while
   the zombie leader still pins its ID, reaches whatever is there);
2. one stop step delivers SIGTERM to the leader once, not through its pidfd
   and again through the group;
3. exit detection doesn't depend on waitid(P_PIDFD) (Linux 5.4; pidfds
   themselves only need 5.3): with it refused, a timed-out command is still
   stopped and reaped."""

import os
import signal
import subprocess
import sys
import time

import pytest
from controllerd import procs

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process groups and /proc")


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def test_a_member_the_proc_scan_missed_doesnt_outlive_the_reap(tmp_path, monkeypatch):
    pidfile = tmp_path / "member.pid"
    # The leader leaves a member in its group (no setsid) and exits.
    code = ("import os, subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n")
    proc = subprocess.Popen([sys.executable, "-I", "-c", code], start_new_session=True)
    getattr(procs, "_attach_pidfd", lambda p: None)(proc)
    while not procs._exited(proc):
        time.sleep(0.01)
    member = int(pidfile.read_text())
    # The /proc snapshot misses it (as it misses a process forked right after
    # the scan by a member that then exits).
    monkeypatch.setattr(procs, "_members_left", lambda pgid: False)
    try:
        procs._stop_group(proc, 1.0)
        assert proc.returncode is not None
        deadline = time.monotonic() + 3
        while _alive(member) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _alive(member), "a group member the scan missed outlived the leader's reap"
    finally:
        try:
            os.kill(member, signal.SIGKILL)
        except OSError:
            pass


def test_one_stop_step_sends_the_leader_one_sigterm(tmp_path):
    count = tmp_path / "count"
    ready = tmp_path / "ready"
    code = ("import os, signal, sys, time\n"
            f"path = {str(count)!r}\n"
            "def on(sig, frame):\n"
            "    with open(path, 'a') as fh: fh.write('x')\n"
            "signal.signal(signal.SIGTERM, on)\n"
            f"open({str(ready)!r}, 'w').close()\n"
            "time.sleep(5)\n")
    proc = subprocess.Popen([sys.executable, "-I", "-c", code], start_new_session=True)
    attach = getattr(procs, "_attach_pidfd", None)
    if attach is not None:
        attach(proc)
    try:
        while not ready.exists():
            time.sleep(0.01)
        assert procs._signal(proc, signal.SIGTERM) == procs._SENT
        time.sleep(0.5)
        assert count.read_text() == "x", f"the leader got {len(count.read_text())} SIGTERMs from one stop step"
    finally:
        proc.kill()
        proc.wait()


def test_exit_detection_without_waitid_on_pidfds(monkeypatch):
    real = os.waitid

    def waitid(idtype, ident, options):
        if idtype == getattr(os, "P_PIDFD", object()):
            raise OSError(22, "Invalid argument")  # Linux 5.3: pidfds, but no P_PIDFD
        return real(idtype, ident, options)

    monkeypatch.setattr(procs.os, "waitid", waitid)
    started = time.monotonic()
    res = procs.run([sys.executable, "-I", "-c", "import time; time.sleep(30)"], timeout=0.5)
    assert res.returncode != 0
    assert time.monotonic() - started < 15, "the timed-out command wasn't stopped"
