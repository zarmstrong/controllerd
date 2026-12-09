"""Review round 4 of issue #12 stage 2b (proxy trust): one regression test
per finding, each failing on 53d6c63 by behaviour.

1. a runner that comes back late to a command another stop already reaped
   and finished (say it was blocked in its log callback) never signals the
   leader's old group id, which may have been reused since;
2. a pidfd send refused with PermissionError (a seccomp policy that allows
   pidfd_open but not pidfd_send_signal) is not taken for "the process is
   gone": the stop signals the unreaped leader by pid instead and still stops
   the command, and the support probe treats such a host as having no
   usable pidfds.

Round 5 replaced round 4's "finished" marker and the runner/cancel split of
_stop_group: a stop reaps only after the group is done, and a reaped
command's group is never signalled. These tests keep their intent through
the new _stop_group(proc, grace)."""

import os
import signal
import subprocess
import sys
import time

import pytest
from controllerd import procs

pytestmark = pytest.mark.skipif(not hasattr(os, "pidfd_open") or not sys.platform.startswith("linux"),
                                reason="pidfds: Linux 5.3+")

SLEEPER = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]


def _start():
    proc = subprocess.Popen(SLEEPER, start_new_session=True)
    attach = getattr(procs, "_attach_pidfd", None)
    if attach is not None:
        attach(proc)
    return proc


def test_a_late_runner_never_signals_a_group_another_stop_finished(monkeypatch):
    proc = _start()
    try:
        # A cancel's stop kills and reaps the command and finishes with it.
        procs._stop_group(proc, 0.5)
        assert proc.returncode is not None
        # The runner comes back much later; by then the group id is reused.
        calls = []
        monkeypatch.setattr(procs.os, "killpg", lambda pgid, sig: calls.append((pgid, sig)))
        procs._stop_group(proc, 0.2)
        assert calls == [], calls
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.wait()


def test_a_refused_pidfd_send_still_stops_the_command(monkeypatch):
    proc = _start()
    assert getattr(proc, procs._PIDFD_ATTR, None) is not None, "no pidfd attached"

    def refused(fd, sig, *a):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(procs.signal, "pidfd_send_signal", refused)
    try:
        # It must not take the refusal for "already gone".
        procs._stop_group(proc, 2.0)
        assert proc.returncode is not None, "a refused pidfd send left the command running"
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.wait()


def test_the_pidfd_probe_counts_a_refused_send_as_unsupported(monkeypatch):
    def refused(fd, sig, *a):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(procs.signal, "pidfd_send_signal", refused)
    monkeypatch.setattr(procs, "_pidfd_ok", None)
    try:
        assert procs._pidfd_supported() is False
    finally:
        procs._pidfd_ok = None
