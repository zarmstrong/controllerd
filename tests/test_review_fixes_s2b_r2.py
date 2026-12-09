"""Review round 2 of issue #12 stage 2b (proxy trust): one regression test
per finding (and, for the second, one per kill site with the same pattern)."""

import asyncio
import dataclasses
import json
import os
import signal
import subprocess
import sys
import time

import fake_containers as fc
from controllerd import identity, procs
from controllerd.proxytrust import ProxyTrust
from test_proxy_trust import CLIENT_IP, PROXY_IP, SELECTOR


# 1. A container found by hostname (no runtime ID in mountinfo) is trusted
# only through this host's Docker socket: a remote daemon (tcp DOCKER_HOST,
# another context, by variable or in the docker config) can run a clone of
# the deployment with the same hostname, addresses and mounts.
def test_hostname_fallback_only_through_this_hosts_docker_socket(settings, tmp_path, monkeypatch):
    s = dataclasses.replace(settings, in_container=True)
    by_hostname = fc.local(runtime_ids=frozenset(), in_container=True)
    config_dir = tmp_path / "docker-config"
    config_dir.mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", str(config_dir))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    class Query(fc.FakeQuery):
        """`docker inspect <hostname>` finds the container by its ID prefix, as Docker does."""

        def __call__(self, args, *a, **kw):
            return super().__call__([fc.CONSOLE_ID if x == fc.CONSOLE_HOST else x for x in args], *a, **kw)

    def resolved(local=by_hostname):
        return identity.resolve(s, query=Query([fc.console()]), local=local)

    def lookup(local=by_hostname):
        trust = ProxyTrust(dataclasses.replace(s, trusted_proxies=[SELECTOR]),
                           query=Query([fc.console(), fc.proxy()]), local=lambda: local)
        scope = {"type": "http", "client": (PROXY_IP, 1), "headers": [(b"x-real-ip", CLIENT_IP.encode())]}
        return asyncio.run(trust.decide(scope))

    # This host's socket: no DOCKER_HOST and no config file, then an explicit unix:// one.
    assert resolved().verified, resolved().reason
    assert lookup().client == CLIENT_IP
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    assert resolved().verified, resolved().reason
    assert lookup().client == CLIENT_IP
    (config_dir / "config.json").write_text(json.dumps({"auths": {}}))  # no currentContext
    monkeypatch.delenv("DOCKER_HOST")
    assert resolved().verified, resolved().reason

    # Anything else: unverified, and the lookup refuses (503).
    for name, value in (("DOCKER_HOST", "tcp://192.0.2.20:2376"), ("DOCKER_HOST", "ssh://deploy@192.0.2.20"),
                        ("DOCKER_CONTEXT", "remote")):
        monkeypatch.setenv(name, value)
        got = resolved()
        assert got.state == identity.UNVERIFIED and "runtime ID" in got.reason, (name, value, got)
        assert lookup().status == 503, (name, value)
        monkeypatch.delenv(name)
    (config_dir / "config.json").write_text(json.dumps({"currentContext": "remote"}))
    got = resolved()
    assert got.state == identity.UNVERIFIED and "context" in got.reason, got
    assert lookup().status == 503
    # DOCKER_CONTEXT=default overrides the config's context, as in the docker CLI.
    monkeypatch.setenv("DOCKER_CONTEXT", "default")
    assert resolved().verified

    # The runtime-ID path doesn't depend on the endpoint.
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.20:2376")
    assert resolved(fc.local()).verified


# 2. Shutdown never SIGKILLs a process group by a pid whose process was
# already reaped (by its stop thread): the pid may be someone else's by
# now. A command still running (ignoring SIGTERM) is still killed.
STUBBORN = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1] + ".tmp", "w") as fh:
    fh.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(60)
"""


def _wait_for(path, limit=10.0):
    end = time.monotonic() + limit
    while not path.exists():
        assert time.monotonic() < end, f"{path} never appeared"
        time.sleep(0.02)


def _record_killpg(monkeypatch, reused):
    """os.killpg recording every call; the pids in reused answer as an
    unrelated live group would (a reused pid) without being signalled."""
    real, calls = os.killpg, []

    def killpg(pgid, sig):
        calls.append((pgid, sig))
        if pgid in reused:
            return None
        return real(pgid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    return calls


def test_wait_stopped_never_kills_a_reaped_commands_group(tmp_path, monkeypatch):
    token = procs.CancelToken(grace=30)
    pidfile = tmp_path / "stubborn.pid"
    quick = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"], start_new_session=True)
    stubborn = subprocess.Popen([sys.executable, "-I", "-c", STUBBORN, str(pidfile)], start_new_session=True)
    try:
        _wait_for(pidfile)
        token.attach(quick)
        token.attach(stubborn)
        token.cancel()
        # quick dies on SIGTERM and its stop thread reaps it.
        for t, proc in list(getattr(token, "_stops", [])):
            if proc is quick:
                t.join(10)
        end = time.monotonic() + 10
        while quick.returncode is None and time.monotonic() < end:
            time.sleep(0.02)
        assert quick.returncode == -signal.SIGTERM
        calls = _record_killpg(monkeypatch, reused={quick.pid})
        # stubborn was still running: SIGKILLed, waited for and reaped. (Round
        # 5: wait_stopped reports True once every group is really gone.)
        assert token.wait_stopped(time.monotonic() + 1.0) is True
        assert not [c for c in calls if c[0] == quick.pid], calls
        assert stubborn.returncode == -signal.SIGKILL
    finally:
        for proc in (quick, stubborn):
            if proc.returncode is None:
                proc.kill()
                proc.wait()


# 2b. Same pattern: a cancel arriving after the runner reaped its command
# (between the reap and the detach) must not signal the group by that pid.
def test_a_cancel_after_the_reap_never_signals_the_pid(monkeypatch):
    token = procs.CancelToken(grace=1)
    proc = subprocess.Popen([sys.executable, "-I", "-c", "pass"], start_new_session=True)
    try:
        proc.wait(timeout=10)
        calls = _record_killpg(monkeypatch, reused={proc.pid})
        token.attach(proc)
        token.cancel()
        for t, _p in list(getattr(token, "_stops", [])):
            t.join(5)
        assert token.wait_stopped(time.monotonic() + 1.0) is True
        assert not [c for c in calls if c[0] == proc.pid], calls
    finally:
        if proc.returncode is None:
            proc.kill()
            proc.wait()


def _pid_of(pidfd):
    """The pid a pidfd refers to (/proc/self/fdinfo "Pid:"; -1 once reaped)."""
    with open(f"/proc/self/fdinfo/{pidfd}") as fh:
        for line in fh:
            if line.startswith("Pid:"):
                return int(line.split()[1])
    return None


# 2c. Same pattern in stop_pipe_holders: a holder that died on SIGTERM (and
# was reaped) doesn't get the SIGKILL meant for the one that ignored it;
# its pid may be reused during the grace period. (Round 3: holders are
# signalled through pidfds only, never os.kill.)
def test_pipe_holders_are_signalled_only_while_they_are_the_same_process(tmp_path, monkeypatch):
    r, w = os.pipe()
    pidfile = tmp_path / "stubborn.pid"
    stubborn = subprocess.Popen([sys.executable, "-I", "-c", STUBBORN, str(pidfile)], pass_fds=(w,),
                                start_new_session=True)
    meek = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"], pass_fds=(w,),
                            start_new_session=True)
    os.close(w)
    real, calls, by_pid = signal.pidfd_send_signal, [], []

    def send(pidfd, sig, *a):
        pid = _pid_of(pidfd)
        calls.append((pid, sig))
        real(pidfd, sig, *a)
        if pid == meek.pid and sig == signal.SIGTERM:
            meek.wait(5)  # its parent reaps it: from now on the pid is free for reuse

    try:
        _wait_for(pidfile)
        monkeypatch.setattr(signal, "pidfd_send_signal", send)
        monkeypatch.setattr(os, "kill", lambda *a: by_pid.append(a))
        procs.stop_pipe_holders([r], grace=0.5)
        monkeypatch.undo()
        assert not by_pid, by_pid
        assert (meek.pid, signal.SIGTERM) in calls
        assert (meek.pid, signal.SIGKILL) not in calls and (-1, signal.SIGKILL) not in calls, calls
        assert (stubborn.pid, signal.SIGKILL) in calls
        assert stubborn.wait(timeout=10) == -signal.SIGKILL
    finally:
        os.close(r)
        for proc in (stubborn, meek):
            if proc.returncode is None:
                proc.kill()
                proc.wait()
