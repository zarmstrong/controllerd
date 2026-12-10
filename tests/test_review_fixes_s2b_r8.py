"""Review round 8 of issue #12 stage 2b: one regression test per finding,
each failing on b3816e7 by behaviour.

1. the stop of detached processes still holding a command's output uses the
   command's own grace (a proxy lookup's is 1 s), not a fixed 5 s, so a
   lookup's whole cleanup fits proxytrust.CLOSE_WAIT;
2. without pidfd support, the warning about output holders doesn't claim
   they all left the process group or weren't stopped (the group's own are
   stopped by stop_group)."""

import os
import signal
import subprocess
import sys
import time

import pytest
from controllerd import procs
from test_review_fixes_s2b_r2 import STUBBORN

LINUX = sys.platform.startswith("linux") and hasattr(os, "pidfd_open")


@pytest.mark.skipif(not LINUX, reason="pidfds, /proc")
def test_a_detached_holder_is_stopped_within_the_commands_grace(tmp_path):
    pidfile = tmp_path / "holder.pid"
    # The command starts a detached (setsid) child that keeps its output
    # open and ignores SIGTERM, then exits.
    code = ("import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, '-I', '-c', {STUBBORN!r}, {str(pidfile)!r}], start_new_session=True)\n"
            f"import os, time\n"
            f"while not os.path.exists({str(pidfile)!r}): time.sleep(0.01)\n")
    started = time.monotonic()
    res = procs.run([sys.executable, "-I", "-c", code], timeout=30, grace=0.5)
    took = time.monotonic() - started
    holder = int(pidfile.read_text())
    try:
        assert res.returncode == 0
        # DRAIN (2 s) + SIGTERM grace 0.5 + SIGKILL: well under the old fixed 5 s grace.
        assert took < procs.DRAIN + 3.5, f"output holders took {took:.1f}s to stop with a 0.5s grace"
    finally:
        try:
            os.kill(holder, signal.SIGKILL)
        except OSError:
            pass


def test_the_no_pidfd_warning_doesnt_overstate(monkeypatch):
    lines = []
    monkeypatch.setattr(procs, "_pidfd_supported", lambda: False)
    monkeypatch.setattr(procs, "_warn", lines.append)
    r, w = os.pipe()
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"], pass_fds=(w,))
    os.close(w)
    try:
        procs.stop_pipe_holders([r], grace=0.2)
        assert lines, "no warning for an output holder without pidfd support"
        text = lines[0]
        assert "left the command's process group" not in text and "were not stopped" not in text, text
    finally:
        os.close(r)
        child.kill()
        child.wait()
