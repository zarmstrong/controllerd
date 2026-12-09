"""Review round 1 of issue #12 stage 2b (proxy trust): one regression test
per finding."""

import asyncio
import dataclasses
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

import fake_containers as fc
from controllerd import cli, config, jobs, procs, proxytrust
from controllerd.config import ComposeSelector, ConfigError
from controllerd.proxytrust import ProxyTrust, TrustLog
from test_qualification import FakeDaemon, errors, make_ctx, rawhttp, scenarios
from test_qualification import Result as QResult

ROOT = Path(__file__).resolve().parents[1]


# 1. Compose service names may start with '.', '-' or '_' (compose-spec:
# ^[a-zA-Z0-9._-]+$); projects and networks keep their own rules, and the
# selector still splits one way only.
def test_selectors_accept_every_compose_service_name_and_refuse_the_rest():
    got = config.parse_trusted_proxies(["compose:p/_proxy@p_default", "compose:p/.x@p_default",
                                        "compose:p/-x@p_default", "compose:p/x.y-z_1@p_default"])
    assert got == (ComposeSelector("p", "_proxy", "p_default"), ComposeSelector("p", ".x", "p_default"),
                   ComposeSelector("p", "-x", "p_default"), ComposeSelector("p", "x.y-z_1", "p_default"))
    for bad in ("compose:_p/x@p_default",  # a project never starts with '_' or '-'
                "compose:-p/x@p_default",
                "compose:P/x@p_default",  # nor holds capitals
                "compose:p.q/x@p_default",  # nor '.'
                "compose:/x@p_default",
                "compose:p/@p_default",
                "compose:p/x@",
                "compose:p/x@_net",  # a network starts with a letter or digit
                "compose:p/x@.net",
                "compose:p/x y@p_default",
                "compose:p/*@p_default",
                "compose:p/a/b@p_default",  # '/' and '@' belong to the syntax
                "compose:p/x@n@m",
                "compose:p/a@b@p_default",
                "compose:p/x@p_default\n"):
        with pytest.raises(ConfigError):
            config.parse_trusted_proxies([bad])


# 2. proxy_trust: a probe removal that times out still restores .env (and
# recreates the console), and the original failure stays what's reported.
def test_proxy_trust_restores_env_when_the_probe_removal_times_out(tmp_path, monkeypatch):
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    env = ctx.layout.console / ".env"
    env.parent.mkdir(parents=True)
    original = b"CONTROLLERD_CHECK_INTERVAL=0\nCONTROLLERD_COMPOSE_ENV_MODE=inherit\n"
    env.write_bytes(original)
    ups = []

    def compose_up(argv, _input):
        ups.append((argv[-1], env.read_bytes()))
        return QResult(argv, 0, "", "")

    def removal(argv, _input):
        raise errors.CommandTimeout("docker rm -f ... timed out after 60s")

    d.handlers += [
        (lambda a: a[1:3] == ["compose", "up"], compose_up),
        (lambda a: a[1:2] in (["stop"], ["run"]), lambda a, _i: QResult(a, 0, "", "")),
        (lambda a: a[1:2] == ["exec"], lambda a, _i: QResult(a, 1, "", "probe broke")),
        (lambda a: a[1:2] == ["rm"], removal),
    ]
    # The console and qproxy answer as the scenario expects up to the probe.
    proxies = iter(range(100))
    monkeypatch.setattr(ctx, "service_container", lambda svc: {"Id": f"qproxy-{next(proxies)}"}, raising=False)
    monkeypatch.setattr(ctx, "container_ip", lambda info, net: "172.30.0.9", raising=False)
    monkeypatch.setattr(ctx, "inspect", lambda ref, kind="container": {"Id": ref}, raising=False)
    monkeypatch.setattr(scenarios, "_ready", lambda ctx, what: "ready")
    monkeypatch.setattr(scenarios, "expect_health", lambda *a: "200")
    monkeypatch.setattr(scenarios, "container_running", lambda ctx, cid: True)
    limit = scenarios.LOGIN_LIMIT
    answers = iter([[401] * limit + [429, 401], [401] * limit + [429, 429], [401] * limit + [429, 401]])
    monkeypatch.setattr(scenarios, "_bucket", lambda *a: next(answers))
    monkeypatch.setattr(scenarios, "http", lambda *a: rawhttp.parse(
        b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\nContent-Length: 0\r\n\r\n"))

    with pytest.raises(errors.ScenarioFailed) as info:
        scenarios.proxy_trust(ctx)
    assert str(info.value).startswith("the probe's sign-ins failed"), str(info.value)
    assert "removing the probe" in str(info.value)  # the cleanup problem, as a note after it
    assert env.read_bytes() == original
    assert any(a[1:2] == ["rm"] for a in d.calls)
    # The console was recreated after the removal, with the original .env.
    assert ups[-1] == ("controllerd", original)


# 3. close() waits for a lookup's docker process to be gone, even one that
# ignores SIGTERM, within a bound that fits the console's shutdown budget.
CHILD = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1] + ".tmp", "w") as fh:
    fh.write(str(os.getpid()))
os.replace(sys.argv[1] + ".tmp", sys.argv[1])
time.sleep(60)
"""


def _alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def test_close_waits_until_a_lookup_that_ignores_sigterm_is_gone(settings, tmp_path):
    pidfile = tmp_path / "lookup.pid"

    def query(args, timeout, cancel=None, grace=procs.GRACE):
        return procs.run([sys.executable, "-I", "-c", CHILD, str(pidfile)], timeout=timeout, cancel=cancel,
                         grace=grace)

    s = dataclasses.replace(settings, trusted_proxies=["compose:zachs_stack/haproxy_server@zachs_stack_default"])
    trust = ProxyTrust(s, query=query, local=fc.local, log=TrustLog(write=lambda line: None))
    scope = {"type": "http", "client": ("172.18.0.5", 40000), "headers": []}
    decided = []
    t = threading.Thread(target=lambda: decided.append(asyncio.run(trust.decide(scope))), daemon=True)
    t.start()
    pid = None
    try:
        for _ in range(200):
            if pidfile.exists():
                pid = int(pidfile.read_text())
                break
            time.sleep(0.05)
        assert pid, "the lookup's process never started"
        t0 = time.monotonic()
        trust.close()
        took = time.monotonic() - t0
        assert not _alive(pid), "a lookup process that ignores SIGTERM outlived close()"
        close_wait = getattr(proxytrust, "CLOSE_WAIT", float("inf"))
        assert took <= close_wait
        t.join(10)
        assert decided and decided[0].status == 503
    finally:
        if pid and _alive(pid):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    mine = str(pidfile).encode() in fh.read()
            except OSError:
                mine = False
            if mine:
                os.kill(pid, 9)
    # The wait is bounded by the batch's deadline and kill grace, and fits in
    # the console's shutdown: jobs, then the proxy, after uvicorn's graceful
    # wait, all inside compose.yaml's stop_grace_period.
    # Round 8: close() also covers the bounded stop of detached output
    # holders (2 * KILL_GRACE + 2) and the post-SIGKILL sweep; the compose
    # budget check below is what bounds it from above.
    assert proxytrust.DEADLINE + proxytrust.KILL_GRACE <= close_wait <= (
        proxytrust.DEADLINE + 4 * proxytrust.KILL_GRACE + procs.SWEEP_WAIT + 3)
    grace = re.search(r"stop_grace_period:\s*(\d+)s", (ROOT / "compose.yaml").read_text())
    assert grace and jobs.SHUTDOWN_WAIT + close_wait + getattr(cli, "GRACEFUL_SHUTDOWN", 15) + 5 <= int(
        grace.group(1))
