"""The console's own container: verified self identity (stdlib only).

Which container this process runs in, verified against the Docker daemon
the Compose policy talks to (dockerctl.Docker.from_settings: the same
environment and directory as every other docker command). Proxy trust
(proxytrust.py) needs it to check that the console shares a network with a
`compose:` selector's proxy; later stages (storage checks, self-update)
reuse it.

How it is found:

1. The runtime ID, from /proc/self/mountinfo: Docker bind-mounts the
   container's own `/var/lib/docker/containers/<64 hex>/hostname` and
   `.../hosts` onto /etc/hostname and /etc/hosts, so the mount's root names
   the container (whatever the cgroup version or layout). Two different IDs
   there: unverified.
2. Without one, in a container (CONTROLLERD_IN_CONTAINER=1 or /.dockerenv):
   the hostname as a candidate, corroborated by the inspected container's
   hostname, its endpoint addresses (all of them this process's own) and its
   mounts (all of them mount points here). Only when the policy's Docker
   endpoint is this host's unix socket (local_endpoint): a daemon elsewhere
   (a tcp:// or ssh:// DOCKER_HOST, another context) can run a clone of this
   deployment with the same hostname, addresses and mounts. Otherwise an
   identity without a runtime ID is unverified.
3. Outside a container (the host CLI): identity "none". Not an error; what
   needs an identity (a compose selector) is then simply not verified.

Verification (`docker inspect`, read-only, bounded): the container is
running, its ID is the runtime ID, its .Config.Hostname is this host name,
and every mount destination Docker reports is a mount point here. Its
Compose project and service labels, networks (endpoint addresses) and
mounts are kept, with name, hostname, image tag and image ID as separate
fields.

Roles: "console" (a Compose-managed container: Compose's config-hash label,
not a one-off), "oneoff" (`docker compose run`), "helper" (a plain `docker
run` without Compose's container labels, like the self-update helper, which
runs with CONTROLLERD_IN_CONTAINER=0 and may carry the image's project and
service labels): a helper is verified by its runtime ID and mounts alone.

Read-only: inspect only; no compose, git, run.lock or markers. Callers in
the console run it off the event loop.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
from dataclasses import dataclass, field
from typing import Callable, FrozenSet, List, Mapping, Optional, Sequence, Tuple

MOUNTINFO = "/proc/self/mountinfo"
FIB_TRIE = "/proc/net/fib_trie"
IF_INET6 = "/proc/net/if_inet6"
DOCKERENV = "/.dockerenv"

VERIFIED, NONE, UNVERIFIED = "verified", "none", "unverified"
CONSOLE, HELPER, ONEOFF = "console", "helper", "oneoff"

# Compose's container labels (composeenv.py has the same; repeated so this
# module stays importable on its own).
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
ONEOFF_LABEL = "com.docker.compose.oneoff"
CONFIG_HASH_LABEL = "com.docker.compose.config-hash"

TIMEOUT = 5.0  # seconds for resolve()'s inspect

_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_ID_ROOT = re.compile(r"/containers/([0-9a-f]{64})/(?:hostname|hosts)$")
_OWN_FILES = ("/etc/hostname", "/etc/hosts")


# -- what this process sees ----------------------------------------------------

def _unescape(text: str) -> str:
    """mountinfo's octal escapes (\\040 for a space, \\011, \\012, \\134)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


def parse_mountinfo(text: str) -> List[Tuple[str, str]]:
    """(root, mount point) of each mountinfo line (proc(5)): the 4th and 5th
    fields, unescaped. Lines that don't parse are skipped."""
    out = []
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) < 10 or "-" not in fields[6:]:
            continue
        out.append((_unescape(fields[3]), _unescape(fields[4])))
    return out


def runtime_ids(text: str) -> FrozenSet[str]:
    """Container IDs named by the roots of the /etc/hostname and /etc/hosts
    bind mounts (one, normally; none outside Docker)."""
    found = set()
    for root, point in parse_mountinfo(text):
        if point in _OWN_FILES:
            m = _ID_ROOT.search(root)
            if m:
                found.add(m.group(1))
    return frozenset(found)


def mount_points(text: str) -> FrozenSet[str]:
    return frozenset(point for _root, point in parse_mountinfo(text))


def parse_fib_trie(text: str) -> FrozenSet[str]:
    """This network namespace's own IPv4 addresses (/proc/net/fib_trie:
    the entries marked "/32 host LOCAL")."""
    found, last = set(), None
    for line in text.splitlines():
        m = re.search(r"\|--\s+(\S+)", line)
        if m:
            last = m.group(1)
            continue
        if last and "/32 host LOCAL" in line:
            ip = _ip(last)
            if ip:
                found.add(ip)
    return frozenset(found)


def parse_if_inet6(text: str) -> FrozenSet[str]:
    """This network namespace's own IPv6 addresses (/proc/net/if_inet6)."""
    found = set()
    for line in text.splitlines():
        fields = line.split()
        if fields and re.fullmatch(r"[0-9a-fA-F]{32}", fields[0]):
            found.add(str(ipaddress.IPv6Address(int(fields[0], 16))))
    return frozenset(found)


def _ip(text) -> str:
    """The canonical text of an address (IPv4-mapped IPv6 as IPv4); '' if not one."""
    if not isinstance(text, str) or not text or "%" in text:
        return ""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return ""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as fh:
            return fh.read(4 * 1024 * 1024)
    except OSError:
        return None


@dataclass(frozen=True)
class Local:
    """What this process can tell about itself without Docker."""

    runtime_ids: FrozenSet[str]
    hostname: str
    # None: /proc/self/mountinfo couldn't be read.
    mount_points: Optional[FrozenSet[str]]
    addresses: FrozenSet[str] = frozenset()
    # CONTROLLERD_IN_CONTAINER, or /.dockerenv exists.
    in_container: bool = False
    # Where a path really is in this process's filesystem: Docker mounts at
    # the resolved destination (/var/run/docker.sock shows up as
    # /run/docker.sock in mountinfo where /var/run links to /run).
    realpath: Callable[[str], str] = field(default=os.path.realpath, compare=False, repr=False)

    @property
    def runtime_id(self) -> str:
        return next(iter(self.runtime_ids)) if len(self.runtime_ids) == 1 else ""

    def inspect_ref(self) -> str:
        """What to `docker inspect` for this process's container: the
        runtime ID, else the hostname in a container; '' when there is
        nothing to look up (outside a container, or ambiguous mounts)."""
        if len(self.runtime_ids) > 1:
            return ""
        if self.runtime_id:
            return self.runtime_id
        return self.hostname if self.in_container and self.hostname else ""

    @property
    def outside(self) -> bool:
        return not self.runtime_ids and not self.in_container


def read_local(in_container: bool = False) -> Local:
    """This process's view (file reads: call it off the event loop)."""
    text = _read(MOUNTINFO)
    addresses = parse_fib_trie(_read(FIB_TRIE) or "") | parse_if_inet6(_read(IF_INET6) or "")
    return Local(
        runtime_ids=runtime_ids(text or ""),
        hostname=socket.gethostname(),
        mount_points=mount_points(text) if text is not None else None,
        addresses=addresses,
        in_container=bool(in_container) or os.path.exists(DOCKERENV),
    )


# -- the verified identity -----------------------------------------------------

@dataclass(frozen=True)
class Endpoint:
    network: str
    network_id: str
    ipv4: str  # canonical, '' if none
    ipv6: str

    @property
    def addresses(self) -> FrozenSet[str]:
        return frozenset(a for a in (self.ipv4, self.ipv6) if a)


@dataclass(frozen=True)
class Mount:
    type: str
    source: str
    destination: str


@dataclass(frozen=True)
class SelfIdentity:
    id: str
    name: str
    hostname: str
    project: str  # '' when the container has no Compose project label
    service: str
    image_tag: str  # .Config.Image: what it was started from (a tag, maybe)
    image_id: str  # .Image: the image it runs
    role: str  # CONSOLE, HELPER or ONEOFF
    endpoints: Tuple[Endpoint, ...] = ()
    mounts: Tuple[Mount, ...] = ()

    def endpoint(self, network: str) -> Optional[Endpoint]:
        return next((e for e in self.endpoints if e.network == network), None)


@dataclass(frozen=True)
class IdentityResult:
    state: str  # VERIFIED, NONE or UNVERIFIED
    identity: Optional[SelfIdentity] = None
    reason: str = ""

    @property
    def verified(self) -> bool:
        return self.state == VERIFIED


def labels_of(item: dict) -> dict:
    labels = (item.get("Config") or {}).get("Labels") if isinstance(item.get("Config"), dict) else None
    return labels if isinstance(labels, dict) else {}


def endpoints_of(item: dict) -> Tuple[Endpoint, ...]:
    nets = (item.get("NetworkSettings") or {}).get("Networks") if isinstance(item.get("NetworkSettings"), dict) else None
    out = []
    for name, net in sorted((nets or {}).items()) if isinstance(nets, dict) else ():
        if not isinstance(net, dict):
            continue
        out.append(Endpoint(str(name), str(net.get("NetworkID") or ""), _ip(net.get("IPAddress")),
                            _ip(net.get("GlobalIPv6Address"))))
    return tuple(out)


def running(item: dict) -> bool:
    state = item.get("State") if isinstance(item.get("State"), dict) else {}
    return state.get("Status") == "running" and state.get("Running") is True and not state.get("Paused") \
        and not state.get("Restarting")


def role_of(labels: dict) -> str:
    if CONFIG_HASH_LABEL not in labels:
        return HELPER
    return ONEOFF if str(labels.get(ONEOFF_LABEL, "")).lower() == "true" else CONSOLE


def _mounts_of(item: dict) -> Tuple[Mount, ...]:
    mounts = item.get("Mounts")
    out = []
    for m in mounts if isinstance(mounts, list) else ():
        if isinstance(m, dict):
            out.append(Mount(str(m.get("Type") or ""), str(m.get("Source") or ""), str(m.get("Destination") or "")))
    return tuple(out)


def _real(local: Local, path: str) -> str:
    try:
        return local.realpath(path)
    except (OSError, ValueError):
        return path


_CONFIG_MAX = 4 * 1024 * 1024  # bytes of the docker config file read


def local_endpoint(env: Mapping[str, str], cwd: str) -> str:
    """Why the docker CLI, run in cwd with env, may talk to a daemon other
    than this host's over a unix socket; '' when it doesn't. The CLI's own
    precedence: DOCKER_HOST (when set, the context is ignored), then
    DOCKER_CONTEXT, then the docker config's currentContext
    ($DOCKER_CONFIG/config.json, relative to cwd; default ~/.docker); no
    context, or "default", is the unix socket unless DOCKER_TLS or
    DOCKER_TLS_VERIFY is set. Anything it can't tell is not local. Reads
    one small file.

    The default context's host follows docker/cli v29.0.0: a nonempty
    DOCKER_HOST selects the default context (cli/command/cli.go,
    resolveContextName), whose endpoint is getServerHost(hosts,
    defaultToTLS) with defaultToTLS = opts.TLSOptions != nil
    (resolveDefaultDockerEndpoint). TLSOptions is non-nil when DOCKER_TLS or
    DOCKER_TLS_VERIFY is nonempty (cli/flags/options.go: `os.Getenv(...) !=
    ""`, not a parsed bool, so "0" and "false" count too). opts/hosts.go
    ParseHost then trims the host and, when that leaves it empty, uses
    defaultTLSHost (tcp://localhost:2376) for TLS, the unix socket
    otherwise."""
    tls = bool(env.get("DOCKER_TLS")) or bool(env.get("DOCKER_TLS_VERIFY"))
    tls_host = "DOCKER_TLS or DOCKER_TLS_VERIFY selects Docker's default TLS host (tcp://localhost:2376)"
    host = env.get("DOCKER_HOST") or ""
    if host:
        host = host.strip()
        if not host:  # ParseHost's default host
            return tls_host if tls else ""
        return "" if host.startswith("unix://") else "DOCKER_HOST is not a unix socket"
    context = env.get("DOCKER_CONTEXT") or ""
    if context:
        if context != "default":
            return "DOCKER_CONTEXT selects another Docker context"
        return tls_host if tls else ""
    config_dir = env.get("DOCKER_CONFIG") or ""
    if config_dir:
        path = os.path.join(cwd, config_dir, "config.json")  # an absolute one replaces cwd
    else:
        home = env.get("HOME") or ""
        if not home:  # the CLI then asks the user database
            try:
                import pwd

                home = pwd.getpwuid(os.getuid()).pw_dir
            except (ImportError, KeyError, OSError):
                return "the docker config directory is unknown (no HOME)"
        path = os.path.join(home, ".docker", "config.json")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_CONFIG_MAX + 1)
    except FileNotFoundError:  # no config: the default context
        return tls_host if tls else ""
    except OSError:
        return "the docker config file can't be read"
    try:
        data = json.loads(raw) if len(raw) <= _CONFIG_MAX else None
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return "the docker config file isn't a JSON object"
    if data.get("currentContext") in (None, "", "default"):
        return tls_host if tls else ""
    return "the docker config selects another Docker context"


def policy_endpoint(settings) -> str:
    """local_endpoint() for the Compose policy's environment and directory
    (dockerctl.Docker.from_settings, as every docker command runs)."""
    if settings is None:
        return "the Docker endpoint is unknown"
    try:
        from .dockerctl import Docker

        docker = Docker.from_settings(settings)
        return local_endpoint(docker.env(), docker.compose_dir)
    except Exception as exc:  # noqa: BLE001 - unknown: treated as not local
        return f"the Docker endpoint can't be determined ({type(exc).__name__})"


def remote_reason(endpoint: Optional[str]) -> str:
    """The reason an identity found by hostname is unverified (endpoint: as for verify)."""
    return ("no runtime ID in /proc/self/mountinfo, and a container found by hostname is only trusted through "
            f"this host's Docker socket: {endpoint or 'the Docker endpoint was not checked'}")


def _pick(items: Sequence[dict], local: Local) -> Tuple[Optional[dict], str]:
    """The inspected item that is this process's container, or (None, why)."""
    if local.runtime_id:
        found = [it for it in items if isinstance(it, dict) and it.get("Id") == local.runtime_id]
    else:
        host = local.hostname
        found = [it for it in items if isinstance(it, dict) and host and (
            str(it.get("Name") or "").lstrip("/") == host or str(it.get("Id") or "").startswith(host))]
    if len(found) != 1:
        return None, "the console's own container was not found by docker inspect" if not found else \
            "more than one container matches the console's hostname"
    return found[0], ""


def verify(items: Sequence[dict], local: Local, endpoint: Optional[str] = None) -> IdentityResult:
    """Verify this process's container from `docker inspect` items (which
    may hold other containers too). Never raises on bad data. endpoint:
    local_endpoint()'s answer for the daemon the items came from ('' = this
    host's unix socket); without a runtime ID only that one is accepted
    (None: not checked, so refused)."""
    if local.outside:
        return IdentityResult(NONE, reason="not running in a container")
    if len(local.runtime_ids) > 1:
        return IdentityResult(UNVERIFIED, reason="/proc/self/mountinfo names more than one container")
    if local.mount_points is None:
        return IdentityResult(UNVERIFIED, reason="/proc/self/mountinfo can't be read")
    item, why = _pick(items, local)
    if item is None:
        return IdentityResult(UNVERIFIED, reason=why)
    cid = str(item.get("Id") or "")
    if not _CONTAINER_ID.fullmatch(cid):
        return IdentityResult(UNVERIFIED, reason="docker inspect reported no container ID")
    if local.runtime_id and cid != local.runtime_id:
        return IdentityResult(UNVERIFIED, reason="the inspected container is not the runtime ID")
    if not running(item):
        return IdentityResult(UNVERIFIED, reason="the console's container is not running")
    config = item.get("Config") if isinstance(item.get("Config"), dict) else {}
    hostname = str(config.get("Hostname") or "")
    if not hostname or hostname != local.hostname:
        return IdentityResult(UNVERIFIED, reason="the container's hostname is not this host name")
    mounts = _mounts_of(item)
    unseen = [m.destination for m in mounts
              if m.destination not in local.mount_points and _real(local, m.destination) not in local.mount_points]
    if unseen:
        return IdentityResult(UNVERIFIED, reason=f"{len(unseen)} of the container's mounts are not mounted here")
    endpoints = endpoints_of(item)
    if not local.runtime_id:
        # Found by hostname only: corroborated by its addresses (all of them
        # ours) and its mounts (checked above), which a clone of this
        # deployment on another daemon can match too.
        if endpoint is None or endpoint:
            return IdentityResult(UNVERIFIED, reason=remote_reason(endpoint))
        addresses = frozenset().union(*(e.addresses for e in endpoints)) if endpoints else frozenset()
        if not addresses or not addresses <= local.addresses:
            return IdentityResult(UNVERIFIED, reason="the container found by hostname has addresses this "
                                                     "process doesn't have")
    labels = labels_of(item)
    return IdentityResult(VERIFIED, SelfIdentity(
        id=cid,
        name=str(item.get("Name") or "").lstrip("/"),
        hostname=hostname,
        project=str(labels.get(PROJECT_LABEL) or ""),
        service=str(labels.get(SERVICE_LABEL) or ""),
        image_tag=str(config.get("Image") or ""),
        image_id=str(item.get("Image") or ""),
        role=role_of(labels),
        endpoints=endpoints,
        mounts=mounts,
    ))


def parse_inspect(res, asked_optional: Sequence[str] = ()) -> Tuple[Optional[List[dict]], str]:
    """`docker inspect` output: (items, '') or (None, why). A non-zero exit
    is accepted only when every error line is the CLI's "No such container:
    <x>" for one of asked_optional (containers that may have gone since
    they were listed)."""
    if res.returncode == 124 and str(res.stderr or "").startswith("timed out"):
        return None, "docker inspect timed out"
    try:
        items = json.loads(res.stdout or "[]")
    except (ValueError, RecursionError):
        items = None
    if not isinstance(items, list):
        return None, "docker inspect printed no list"
    if res.returncode != 0:
        optional = set(asked_optional)
        errors = [line for line in str(res.stderr or "").splitlines() if line.strip()]
        missing = [re.search(r"\bNo such container: (\S+)\s*$", line, re.IGNORECASE) for line in errors]
        if not errors or not all(m is not None and m.group(1) in optional for m in missing):
            return None, f"docker inspect failed (exit {res.returncode})"
    return [it for it in items if isinstance(it, dict)], ""


Query = Callable[..., object]


def resolve(settings, query: Optional[Query] = None, local: Optional[Local] = None,
            timeout: float = TIMEOUT) -> IdentityResult:
    """This process's verified identity: one bounded, read-only `docker
    inspect` through the Compose policy (dockerctl.Docker.query). query:
    (args, timeout=...) -> CompletedProcess (tests); local: read_local()'s
    answer. Blocking: run it off the event loop."""
    local = local if local is not None else read_local(getattr(settings, "in_container", False))
    if local.outside:
        return IdentityResult(NONE, reason="not running in a container")
    ref = local.inspect_ref()
    if not ref:
        return verify([], local)  # the reason (ambiguous mounts)
    endpoint = "" if local.runtime_id else policy_endpoint(settings)
    if endpoint:
        return IdentityResult(UNVERIFIED, reason=remote_reason(endpoint))
    if query is None:
        from .dockerctl import Docker

        query = Docker.from_settings(settings).query
    try:
        res = query(["inspect", "--type", "container", "--", ref], timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - any failure leaves it unverified
        return IdentityResult(UNVERIFIED, reason=f"docker inspect failed ({type(exc).__name__})")
    items, why = parse_inspect(res)
    if items is None:
        return IdentityResult(UNVERIFIED, reason=why)
    return verify(items, local, endpoint)


__all__ = ["CONSOLE", "HELPER", "IdentityResult", "Local", "NONE", "ONEOFF", "SelfIdentity", "UNVERIFIED",
           "VERIFIED", "local_endpoint", "policy_endpoint", "read_local", "resolve", "runtime_ids", "verify"]
