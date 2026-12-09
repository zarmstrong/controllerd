"""Review round 9 of issue #12 stage 2b: one regression test per finding,
each failing on 589b588 by behaviour. Both simulate other platforms on Linux.

1. without /proc (macOS, Python 3.13+), a command that leaves nothing behind
   isn't held for its whole grace by the zombie leader counting as a group
   member;
2. without os.waitid (macOS, Python before 3.13), a background child left in
   the command's group is still stopped when the command finishes."""

import os
import signal
import subprocess
import sys
import time

import pytest
from controllerd import procs
from test_review_fixes_s2b_r6 import _alive

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="simulated on Linux")


def test_no_proc_doesnt_hold_a_clean_command_for_its_grace(monkeypatch):
    real = os.listdir

    def listdir(path="."):
        if path == "/proc":
            raise FileNotFoundError(2, "No such file or directory", "/proc")
        return real(path)

    monkeypatch.setattr(procs.os, "listdir", listdir)
    started = time.monotonic()
    res = procs.run([sys.executable, "-I", "-c", "pass"], timeout=30, grace=3.0)
    took = time.monotonic() - started
    assert res.returncode == 0
    assert took < 3.0, f"a clean command took {took:.1f}s without /proc (held for its grace)"


def test_no_waitid_still_stops_a_leftover_child(tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    # A hook-like command: starts a background child in its own group, with
    # its output redirected away from ours, and exits.
    code = ("import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(60)'],\n"
            "                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n")
    monkeypatch.delattr(procs.os, "waitid")
    res = procs.run([sys.executable, "-I", "-c", code], timeout=30, grace=0.5)
    monkeypatch.undo()
    child = int(pidfile.read_text())
    try:
        assert res.returncode == 0
        deadline = time.monotonic() + 3
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _alive(child), "a leftover child outlived the command without os.waitid"
    finally:
        try:
            os.kill(child, signal.SIGKILL)
        except OSError:
            pass
