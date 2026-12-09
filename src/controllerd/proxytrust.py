"""Which client a request comes from: the raw peer, or the X-Real-IP a
trusted proxy sent (CONTROLLERD_TRUSTED_PROXIES).

Uvicorn runs with proxy_headers=False, so the ASGI scope's client is the
TCP peer. A peer is a trusted proxy when it matches an IP or CIDR entry, or
when it is the current address of a `compose:<project>/<service>@<network>`
selector's container on that network:

- the one running container with exactly that project and service label,
  Compose's config-hash label (Compose-managed: a `docker run` of the same
  image doesn't count) and not a one-off;
- attached to the named network, which the console's own container
  (identity.py, verified) is attached to as well (the same network ID);
- trusted only at its address on that network.

Selectors are resolved for every decision that needs them (no success
cache): one Docker batch at a time (`docker ps`, then one `docker inspect`
of the candidates and the console, through the Compose policy's
environment and directory) serves every decision waiting while it runs, at
most MAX_WAITERS of them, within DEADLINE seconds (then its process group
is stopped). A decision joins the batch in progress or starts one; a
finished batch's answer is never reused. Only a denial is remembered, for
DENY_FOR seconds. While any configured selector is unverified (or the batch
is full or overran its deadline), every peer is refused with 503 and
Retry-After: the caller must ask before any rate counter, queue or password
hash.

A trusted peer must send exactly one X-Real-IP header holding one IP
address (no list, port or brackets); anything else refuses with 400, never
falling back to the proxy's own address. An untrusted peer is its own
client; X-Real-IP from it is ignored. No other forwarded header
(X-Forwarded-For, Forwarded, X-Forwarded-Proto, ...) is ever read.
Warnings are rate-limited and never quote a header's value.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, List, Optional, Tuple

from . import identity, procs
from .boundary import ReportLog
from .config import ComposeSelector, canonical_ip
from .urlpolicy import escape_for_log

MAX_WAITERS = 8  # decisions waiting on one batch
DEADLINE = 5.0  # seconds for a batch, from its start
DENY_FOR = 1.0  # seconds an unverified answer is remembered (it only ever denies)
KILL_GRACE = 1.0  # seconds between SIGTERM and SIGKILL for a batch's docker process
MAX_CANDIDATES = 32  # containers a batch inspects besides the console
# Seconds close() waits for a batch to end: the batch's whole deadline, then
# its docker process's group stop (SIGTERM, SIGKILL after KILL_GRACE, and
# procs.SWEEP_WAIT for the killed to die), then the bounded stop of any
# detached processes still holding its output (procs.stop_pipe_holders:
# 2 * KILL_GRACE + 2), and a margin. Console.stop() spends it beside
# jobs.SHUTDOWN_WAIT, inside the stop_grace_period in compose.yaml
# (cli.GRACEFUL_SHUTDOWN on top).
CLOSE_WAIT = DEADLINE + 2 * KILL_GRACE + procs.SWEEP_WAIT + (2 * KILL_GRACE + 2.0) + 1.0
RETRY_AFTER = "5"

HEADER = b"x-real-ip"
# `docker ps` line: ID, project label, service label (a missing label prints
# nothing; names that match a selector contain no spaces).
PS_FORMAT = '{{.ID}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}}'

UNAVAILABLE = "The console can't verify its proxy right now; try again in a few seconds."
BAD_HEADER = "Bad request: the proxy did not send one valid client address."


@dataclass(frozen=True)
class Verdict:
    """A batch's answer: ok and the selectors' trusted addresses, or why not."""

    ok: bool
    trusted: FrozenSet[str] = frozenset()
    reason: str = ""


@dataclass(frozen=True)
class Decision:
    """client: the address rate limits key on (when status is 0). status:
    0 to go on, else the answer to give (400 or 503) with text and headers."""

    client: str = ""
    status: int = 0
    text: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    trusted_peer: bool = False


class TrustLog(ReportLog):
    """Proxy-trust warnings, bounded like the report-mode log (per key, per
    window, a writer thread that never blocks the event loop)."""

    def _event_line(self, kind: str, key: str, message: str) -> str:
        return f"controllerd: proxy trust: {message}"

    def _summary_line(self, count: int, when: str) -> str:
        return f"controllerd: proxy trust: {count} more warning(s) not logged{when}"


def canonical(text) -> str:
    ip = canonical_ip(text)
    return str(ip) if ip is not None else ""


def header_ip(raw: bytes) -> str:
    """The canonical address of one X-Real-IP value; '' unless the value is
    exactly one IP address (ASCII, no spaces, commas, ports or brackets)."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return ""
    if not text or text != text.strip() or "," in text:
        return ""
    return canonical(text)


class _Batch:
    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.future: "concurrent.futures.Future[Verdict]" = concurrent.futures.Future()
        # Running: cancelling a waiter's wrapper can't cancel the shared answer.
        self.future.set_running_or_notify_cancel()
        self.waiters = 0
        self.running = True
        self.cancel = procs.CancelToken(grace=KILL_GRACE)
        self.thread: Optional[threading.Thread] = None


Query = Callable[..., object]


class ProxyTrust:
    """The trust decision for one console (create_app makes one)."""

    def __init__(self, settings, query: Optional[Query] = None,
                 local: Optional[Callable[[], identity.Local]] = None,
                 log: Optional[ReportLog] = None, clock: Callable[[], float] = time.monotonic) -> None:
        entries = tuple(settings.trusted_proxies)
        self.addresses = frozenset(str(e) for e in entries if isinstance(e, (ipaddress.IPv4Address,
                                                                               ipaddress.IPv6Address)))
        self.networks = tuple(e for e in entries if isinstance(e, (ipaddress.IPv4Network, ipaddress.IPv6Network)))
        self.selectors: Tuple[ComposeSelector, ...] = tuple(e for e in entries if isinstance(e, ComposeSelector))
        self._settings = settings
        self._query = query
        self._local = local or (lambda: identity.read_local(settings.in_container))
        self.log = log if log is not None else TrustLog()
        self._clock = clock
        self._lock = threading.Lock()
        self._batch: Optional[_Batch] = None
        self._denied_until = 0.0
        self._closed = False
        self.batches = 0  # batches started (tests)

    # -- the decision ------------------------------------------------------------
    async def decide(self, scope) -> Decision:
        """Who the request in scope comes from. Ask before anything counts or
        reads (rate limits, the body, password hashes)."""
        client = scope.get("client") or None
        raw_peer = str(client[0]) if client else ""
        peer = canonical(raw_peer)
        trusted_addresses = self.addresses
        if self.selectors:
            verdict = await self._resolve()
            if not verdict.ok:
                self._warn("unverified", verdict.reason,
                           f"compose selector unverified ({verdict.reason}): logins answer 503 for every client")
                return Decision(status=503, text=UNAVAILABLE, headers={"Retry-After": RETRY_AFTER})
            trusted_addresses = trusted_addresses | verdict.trusted
        values = [v for k, v in scope.get("headers") or () if k.lower() == HEADER]
        if not self._trusted(peer, trusted_addresses):
            if values:
                self._warn("ignored", peer or raw_peer,
                           f"ignored X-Real-IP from {escape_for_log(peer or raw_peer or '?')}, not a trusted proxy")
            return Decision(client=peer or raw_peer or "?")
        if len(values) != 1:
            what = "no" if not values else "more than one"
            self._warn("bad", peer, f"trusted proxy {peer} sent {what} X-Real-IP header: refused with 400")
            return Decision(status=400, text=BAD_HEADER, trusted_peer=True)
        forwarded = header_ip(values[0])
        if not forwarded:
            self._warn("bad", peer, f"trusted proxy {peer} sent a malformed X-Real-IP header: refused with 400")
            return Decision(status=400, text=BAD_HEADER, trusted_peer=True)
        return Decision(client=forwarded, trusted_peer=True)

    def _trusted(self, peer: str, addresses: FrozenSet[str]) -> bool:
        if not peer:
            return False
        if peer in addresses:
            return True
        ip = ipaddress.ip_address(peer)
        return any(ip in net for net in self.networks)

    def _warn(self, kind: str, key: str, message: str) -> None:
        try:
            self.log.event(kind, key, message)
        except Exception:  # noqa: BLE001 - a warning never fails a request
            pass

    # -- resolving the selectors -----------------------------------------------
    async def _resolve(self) -> Verdict:
        now = self._clock()
        start = False
        with self._lock:
            if self._closed:
                return Verdict(False, reason="the console is shutting down")
            if now < self._denied_until:
                return Verdict(False, reason="unverified a moment ago")
            batch = self._batch
            if batch is not None and batch.running and not batch.future.done():
                if now >= batch.deadline:
                    return Verdict(False, reason="the Docker lookup overran its deadline")
            else:
                batch = self._batch = _Batch(now + DEADLINE)
                start = True
                self.batches += 1
            if batch.waiters >= MAX_WAITERS:
                return Verdict(False, reason=f"more than {MAX_WAITERS} decisions waiting")
            batch.waiters += 1
        try:
            if start:
                self._start(batch)
            left = batch.deadline - self._clock()
            if left <= 0:
                return Verdict(False, reason="the Docker lookup overran its deadline")
            try:
                return await asyncio.wait_for(asyncio.wrap_future(batch.future), left)
            except asyncio.TimeoutError:
                return Verdict(False, reason=f"the Docker lookup took longer than {DEADLINE:g}s")
        finally:
            with self._lock:
                batch.waiters -= 1

    def _start(self, batch: _Batch) -> None:
        try:
            batch.thread = threading.Thread(target=self._run_batch, args=(batch,), name="proxy-trust", daemon=True)
            batch.thread.start()
        except BaseException as exc:  # noqa: BLE001 - no thread: this batch is over, unverified
            self._finish(batch, Verdict(False, reason=f"the Docker lookup could not start ({type(exc).__name__})"))
            if not isinstance(exc, Exception):
                raise

    def _finish(self, batch: _Batch, verdict: Verdict) -> None:
        with self._lock:
            batch.running = False
            if not verdict.ok:
                self._denied_until = max(self._denied_until, self._clock() + DENY_FOR)
        batch.future.set_result(verdict)

    def _run_batch(self, batch: _Batch) -> None:
        verdict = Verdict(False, reason="the Docker lookup failed")
        try:
            verdict = self._lookup(batch)
        except BaseException as exc:  # noqa: BLE001 - any failure is a denial; never escapes the thread
            verdict = Verdict(False, reason=f"the Docker lookup failed ({type(exc).__name__})")
        finally:
            self._finish(batch, verdict)

    def _docker(self, batch: _Batch, args: List[str]):
        left = batch.deadline - self._clock()
        if left <= 0:
            return None
        query = self._query
        if query is None:
            from .dockerctl import Docker

            query = self._query = Docker.from_settings(self._settings).query
        return query(args, timeout=left, cancel=batch.cancel, grace=KILL_GRACE)

    def _lookup(self, batch: _Batch) -> Verdict:
        """One batch: the console's identity and every selector's endpoint
        (blocking; on the batch's thread)."""
        local = self._local()
        if local.outside:
            return Verdict(False, reason="the console doesn't run in a container, so it can't share a network "
                                         "with a compose selector's proxy")
        ref = local.inspect_ref()
        if not ref:
            return Verdict(False, reason=identity.verify([], local).reason or "the console's identity is unknown")
        # Found by hostname only: trusted through this host's Docker socket alone.
        endpoint = "" if local.runtime_id else identity.policy_endpoint(self._settings)
        if endpoint:
            return Verdict(False, reason=f"the console's identity is {identity.UNVERIFIED}: "
                                         f"{identity.remote_reason(endpoint)}")
        res = self._docker(batch, self._ps_args())
        if res is None or res.returncode == 124:
            return Verdict(False, reason=f"docker ps took longer than {DEADLINE:g}s")
        if res.returncode != 0:
            return Verdict(False, reason=f"docker ps failed (exit {res.returncode})")
        wanted = {(s.project, s.service) for s in self.selectors}
        candidates: List[str] = []
        for line in str(res.stdout or "").splitlines():
            fields = line.strip().split(" ")
            if len(fields) == 3 and (fields[1], fields[2]) in wanted and fields[0] not in candidates:
                candidates.append(fields[0])
        if len(candidates) > MAX_CANDIDATES:
            return Verdict(False, reason=f"more than {MAX_CANDIDATES} containers match the selectors")
        res = self._docker(batch, ["inspect", "--type", "container", "--", ref, *candidates])
        if res is None:
            return Verdict(False, reason=f"docker inspect took longer than {DEADLINE:g}s")
        items, why = identity.parse_inspect(res, asked_optional=candidates)
        if items is None:
            return Verdict(False, reason=why)
        me = identity.verify(items, local, endpoint)
        if not me.verified:
            return Verdict(False, reason=f"the console's identity is {me.state}: {me.reason}")
        trusted = set()
        listed = set(candidates)
        for sel in self.selectors:
            eligible = [it for it in items if it.get("Id") in listed and _eligible(it, sel)]
            if len(eligible) != 1:
                return Verdict(False, reason=f"{sel}: {len(eligible)} running Compose-managed containers "
                                             "(exactly one needed)")
            theirs = next((e for e in identity.endpoints_of(eligible[0]) if e.network == sel.network), None)
            if theirs is None:
                return Verdict(False, reason=f"{sel}: the container is not attached to {sel.network}")
            mine = me.identity.endpoint(sel.network)
            if mine is None:
                return Verdict(False, reason=f"{sel}: the console is not attached to {sel.network}")
            if not theirs.network_id or theirs.network_id != mine.network_id:
                return Verdict(False, reason=f"{sel}: the console and the container are on different networks "
                                             f"named {sel.network}")
            if not theirs.addresses:
                return Verdict(False, reason=f"{sel}: the container has no address on {sel.network}")
            trusted |= theirs.addresses
        return Verdict(True, frozenset(trusted))

    def _ps_args(self) -> List[str]:
        args = ["ps", "--no-trunc", "--filter", f"label={identity.CONFIG_HASH_LABEL}"]
        projects = {s.project for s in self.selectors}
        services = {s.service for s in self.selectors}
        if len(projects) == 1:
            args += ["--filter", f"label={identity.PROJECT_LABEL}={next(iter(projects))}"]
        if len(services) == 1:
            args += ["--filter", f"label={identity.SERVICE_LABEL}={next(iter(services))}"]
        return args + ["--format", PS_FORMAT]

    def open(self) -> None:
        """Decide again after close() (the app's startup)."""
        with self._lock:
            self._closed = False

    def cancel(self) -> None:
        """Refuse from now on and start stopping a running batch's docker
        process (SIGTERM, SIGKILL after KILL_GRACE), without waiting."""
        with self._lock:
            self._closed = True
            batch = self._batch
        if batch is not None and not batch.cancel.cancelled:
            batch.cancel.cancel()

    def close(self, timeout: float = CLOSE_WAIT) -> None:
        """Shutdown: cancel(), then wait (at most timeout seconds) for the
        batch's thread and the SIGTERM-to-SIGKILL escalation, and SIGKILL the
        docker process group if it is still alive then. Both run on daemon
        threads, which the interpreter doesn't wait for: without this a docker
        process that ignores SIGTERM could outlive the console."""
        deadline = time.monotonic() + timeout
        self.cancel()
        with self._lock:
            batch = self._batch
        if batch is None:
            return
        if batch.thread is not None:
            try:
                batch.thread.join(max(0.0, deadline - time.monotonic()))
            except RuntimeError:  # it never started: nothing ran
                pass
        # It waits at least KILL_WAIT for a SIGKILLed group to empty: keep that inside timeout.
        batch.cancel.wait_stopped(deadline - procs.KILL_WAIT)


def _eligible(item: dict, sel: ComposeSelector) -> bool:
    labels = identity.labels_of(item)
    return (labels.get(identity.PROJECT_LABEL) == sel.project
            and labels.get(identity.SERVICE_LABEL) == sel.service
            and identity.CONFIG_HASH_LABEL in labels
            and str(labels.get(identity.ONEOFF_LABEL, "")).lower() != "true"
            and identity.running(item))


__all__ = ["DEADLINE", "DENY_FOR", "Decision", "MAX_WAITERS", "ProxyTrust", "TrustLog", "Verdict", "header_ip"]
