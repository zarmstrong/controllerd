"""Review round 3 of issue #12 stage 2b (proxy trust): one regression test
per finding. Each fails on c7f9451 by behaviour; names this round added are
looked up with getattr fallbacks."""

import dataclasses
import json
import os
import signal
import subprocess
import sys
import time

import fake_containers as fc
import pytest
from controllerd import identity, procs
from test_review_fixes_s2b_r2 import STUBBORN, _pid_of, _wait_for

pytestmark = pytest.mark.skipif(not hasattr(os, "pidfd_open") or not sys.platform.startswith("linux"),
                                reason="pidfds: Linux 5.3+")

SLEEPER = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]


# 1. With no DOCKER_HOST and the default context, a nonempty DOCKER_TLS or
# DOCKER_TLS_VERIFY makes the docker CLI use tcp://localhost:2376
# (docker/cli v29.0.0 opts/hosts.go ParseHost, defaultToTLS from
# cli/flags/options.go): not this host's socket, so the hostname fallback refuses.
def test_docker_tls_selects_the_default_tls_tcp_host(settings, tmp_path, monkeypatch):
    config_dir = tmp_path / "docker-config"
    config_dir.mkdir()
    base = {"DOCKER_CONFIG": str(config_dir)}

    def endpoint(**env):
        return identity.local_endpoint({**base, **env}, str(tmp_path))

    assert endpoint() == ""
    for name in ("DOCKER_TLS", "DOCKER_TLS_VERIFY"):
        for value in ("1", "0", "false"):  # nonempty is enough, as in the CLI
            assert endpoint(**{name: value}), (name, value)
            assert endpoint(**{name: value, "DOCKER_CONTEXT": "default"}), (name, value)
            assert endpoint(**{name: value, "DOCKER_HOST": "  "}), (name, value)  # trimmed: the default host
        assert endpoint(**{name: ""}) == ""
        # An explicit unix socket stays local; TLS doesn't apply to it.
        assert endpoint(**{name: "1", "DOCKER_HOST": "unix:///var/run/docker.sock"}) == ""
    (config_dir / "config.json").write_text(json.dumps({"currentContext": "default"}))
    assert endpoint(DOCKER_TLS_VERIFY="1")
    assert endpoint() == ""

    # Through identity.resolve, as the console runs it: unverified.
    s = dataclasses.replace(settings, in_container=True)
    monkeypatch.setenv("DOCKER_CONFIG", str(config_dir))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    class Query(fc.FakeQuery):
        def __call__(self, args, *a, **kw):
            return super().__call__([fc.CONSOLE_ID if x == fc.CONSOLE_HOST else x for x in args], *a, **kw)

    def resolved():
        return identity.resolve(s, query=Query([fc.console()]), local=fc.local(runtime_ids=frozenset(),
                                                                             in_container=True))

    assert resolved().verified, resolved().reason
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    got = resolved()
    assert got.state == identity.UNVERIFIED and "runtime ID" in got.reason, got


def _spy_signals(monkeypatch):
    """Record pidfd sends (pid, sig, outcome), os.kill and os.killpg calls."""
    real_send, real_killpg = signal.pidfd_send_signal, os.killpg
    log = {"pidfd": [], "kill": [], "killpg": []}

    def send(pidfd, sig, *a):
        pid = _pid_of(pidfd)
        try:
            real_send(pidfd, sig, *a)
        except ProcessLookupError:
            log["pidfd"].append((pid, sig, "gone"))
            raise
        log["pidfd"].append((pid, sig, "sent"))

    def killpg(pgid, sig):
        log["killpg"].append((pgid, sig))
        return real_killpg(pgid, sig)

    monkeypatch.setattr(signal, "pidfd_send_signal", send)
    monkeypatch.setattr(os, "kill", lambda *a: log["kill"].append(a))
    monkeypatch.setattr(os, "killpg", killpg)
    return log


def _kill(*popens):
    for proc in popens:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                proc.wait(10)
            except ChildProcessError:
                pass


# 2a. A command's leader is signalled through the pidfd opened right after
# Popen, never by pid; the group (killpg) while the leader is unreaped.
def test_leader_signals_go_through_its_group_while_unreaped(monkeypatch):
    # Round 6: the leader is signalled once, through its group (a session
    # leader can't leave it), while unreaped under the wait lock; no separate
    # pidfd send that would deliver a second SIGTERM.
    started = []
    real_popen = procs.subprocess.Popen

    def popen(*a, **kw):
        started.append(real_popen(*a, **kw))
        return started[-1]

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    log = _spy_signals(monkeypatch)
    try:
        got = procs.run(SLEEPER, timeout=0.3, grace=2)
        assert got.returncode == 124
        pid = started[0].pid
        assert not [e for e in log["pidfd"] if e[0] == pid], log
        assert (pid, signal.SIGTERM) in log["killpg"], log  # unreaped then: the group, leader included
        assert not log["kill"], log
        assert started[0].returncode == -signal.SIGTERM
        assert getattr(started[0], "_controllerd_pidfd").fd is None  # closed once reaped
    finally:
        monkeypatch.undo()
        _kill(*started)


# 2b. A leader reaped behind Popen's back (returncode still unset, the pid
# free for reuse): the pidfd send raises ProcessLookupError, so nothing is
# signalled by pid, the group included.
def test_a_reaped_leaders_pidfd_send_is_gone_and_no_killpg_follows(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"], start_new_session=True)
    getattr(procs, "_attach_pidfd", lambda p: None)(proc)
    os.waitpid(proc.pid, 0)  # reaped; Popen doesn't know
    assert proc.returncode is None
    log = _spy_signals(monkeypatch)
    send = getattr(procs, "_signal", None) or getattr(procs, "_kill_unreaped")
    send(proc, signal.SIGKILL)
    monkeypatch.undo()
    # Round 5: the reap is seen under the wait lock (waitid on the pidfd)
    # before any send; at most a pidfd send that comes back "gone".
    assert all(outcome == "gone" for _pid, _sig, outcome in log["pidfd"]), log
    assert not log["killpg"] and not log["kill"], log
    getattr(procs, "_release_pidfd", lambda p: None)(proc)


# 2c. While another thread holds Popen's wait lock (blocked in wait()), the
# reap can't be ruled out: the group is skipped (fail safe), the leader
# still gets the signal through its pidfd.
def test_group_signal_skipped_while_the_wait_lock_is_busy(tmp_path, monkeypatch):
    pidfile = tmp_path / "stubborn.pid"
    proc = subprocess.Popen([sys.executable, "-I", "-c", STUBBORN, str(pidfile)], start_new_session=True)
    try:
        _wait_for(pidfile)
        getattr(procs, "_attach_pidfd", lambda p: None)(proc)
        monkeypatch.setattr(procs, "LOCK_WAIT", 0.05, raising=False)
        log = _spy_signals(monkeypatch)
        send = getattr(procs, "_signal", None) or getattr(procs, "_kill_unreaped")
        with proc._waitpid_lock:
            send(proc, signal.SIGTERM)
        monkeypatch.undo()
        assert not log["killpg"] and not log["kill"], log
        assert log["pidfd"] == [(proc.pid, signal.SIGTERM, "sent")], log
    finally:
        _kill(proc)
        getattr(procs, "_release_pidfd", lambda p: None)(proc)


# 3. A pipe holder found by the scan and replaced before it is signalled
# (simulated: its pidfd names an exited, reaped process while a live
# process holds the pipe at that pid) gets no signal.
def test_a_replaced_pipe_holder_gets_no_signal(monkeypatch):
    r, w = os.pipe()
    holder = subprocess.Popen(SLEEPER, pass_fds=(w,), start_new_session=True)
    os.close(w)
    dead = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    stale = os.pidfd_open(dead.pid)
    dead.wait(10)
    opened = []

    def open_pidfd(pid):
        opened.append(pid)
        return os.dup(stale)  # the process the scan found, gone by now

    try:
        monkeypatch.setattr(procs, "_open_pidfd", open_pidfd, raising=False)
        log = _spy_signals(monkeypatch)
        procs.stop_pipe_holders([r], grace=0.5)
        monkeypatch.undo()
        assert holder.pid in opened
        assert not log["kill"] and not log["killpg"], log
        assert all(outcome == "gone" for _pid, _sig, outcome in log["pidfd"]), log
        time.sleep(0.1)
        assert holder.poll() is None  # never signalled
    finally:
        os.close(stale)
        os.close(r)
        _kill(holder)


# 3b. Without pidfd support pipe holders aren't signalled at all (a pid may
# be reused); they are logged instead.
def test_without_pidfds_pipe_holders_are_logged_not_signalled(monkeypatch):
    r, w = os.pipe()
    holder = subprocess.Popen(SLEEPER, pass_fds=(w,), start_new_session=True)
    os.close(w)
    lines = []
    try:
        monkeypatch.setattr(procs, "_pidfd_ok", False, raising=False)
        monkeypatch.setattr(procs, "_warn", lines.append, raising=False)
        log = _spy_signals(monkeypatch)
        procs.stop_pipe_holders([r], grace=0.5)
        monkeypatch.undo()
        assert not log["kill"] and not log["pidfd"], log
        time.sleep(0.1)
        assert holder.poll() is None
        # Round 8 rewording: says why (no pidfd) and what may happen, without
        # claiming every holder left the group.
        assert lines and "pidfd" in lines[0] and "outlive" in lines[0], lines
    finally:
        os.close(r)
        _kill(holder)
