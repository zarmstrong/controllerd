"""Docker and Compose queries against the live project."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import composeenv, procs
from .composeenv import ComposeTarget


# Every profile: a service started with --profile keeps running whatever
# profiles controllerd's own environment enables, and must stay managed.
ALL_PROFILES = ("--profile", "*")
# Seconds for `docker run -d` of the self-update helper, then at most for
# finding out what the daemon did. With procs.GRACE for stopping a timed-out
# client, all of it fits in the console's shutdown wait (jobs.SHUTDOWN_WAIT).
DETACHED_TIMEOUT = 30
# The docker CLI's error for a container that doesn't exist (any more):
# "Error: No such container: <id>" / "Error response from daemon: No such container: <id>".
_NO_SUCH_CONTAINER = re.compile(r"\bNo such container: (\S+)\s*$", re.IGNORECASE)
RECONCILE_TIMEOUT = 20
# Seconds for the self-update helper's environment probe (Docker.probe_env):
# a container of a local image that prints its environment and exits. With
# its removal (10s) and procs.GRACE, inside the console's shutdown wait.
PROBE_TIMEOUT = 30

def _secret_envs(build: dict, top: dict) -> List[str]:
    names = []
    for item in build.get("secrets") or []:
        source = item.get("source") if isinstance(item, dict) else str(item)
        spec = top.get(source) or {}
        if isinstance(spec, dict) and spec.get("environment"):
            names.append(str(spec["environment"]))
    return sorted(set(names))


def _secret_files(build: dict, top: dict) -> List[str]:
    files = []
    for item in build.get("secrets") or []:
        source = item.get("source") if isinstance(item, dict) else str(item)
        spec = top.get(source) or {}
        if isinstance(spec, dict) and spec.get("file"):
            files.append(str(spec["file"]))
    return sorted(set(files))


def _shared_with(svc: dict) -> List[str]:
    found = set()
    """What this service joins: service names, and "container:<name>" for a
    container joined by name (network_mode: container:gluetun)."""
    for key in ("network_mode", "ipc", "pid"):
        value = str(svc.get(key) or "")
        if value.startswith("service:"):
            found.add(value[len("service:"):])
        elif value.startswith("container:"):
            found.add(value)
    for item in svc.get("volumes_from") or []:
        item = str(item)
        if item.startswith("container:"):
            found.add("container:" + item[len("container:"):].split(":", 1)[0])
        elif item.split(":", 1)[0]:
            found.add(item.split(":", 1)[0])
    return sorted(found)


class DockerError(Exception):
    pass


# Stage 3d: the states in which a container is a replica of its service (and
# still holds what it joined): running, in restart backoff, or paused, as
# Docker.active() counts them.
ACTIVE_STATES = frozenset({"running", "restarting", "paused"})
# What a container's HostConfig joins, as a refusal names it.
_JOIN_KEYS = (("NetworkMode", "the network namespace"), ("IpcMode", "the IPC namespace"),
              ("PidMode", "the PID namespace"))


def _labels(item: dict) -> dict:
    labels = (item.get("Config") or {}).get("Labels") if isinstance(item.get("Config"), dict) else None
    return labels if isinstance(labels, dict) else {}


def _live(item) -> tuple:
    """(ID, name, state, labels, host config) of a `docker inspect` item;
    ValueError when it lacks one of them (a read that can't be trusted)."""
    if not isinstance(item, dict):
        raise ValueError("docker inspect gave something other than a container")
    cid = item.get("Id")
    state = item.get("State")
    host = item.get("HostConfig")
    if not isinstance(cid, str) or not cid or not isinstance(state, dict) or not isinstance(state.get("Status"), str) \
            or not isinstance(host, dict):
        raise ValueError("docker inspect gave a container without its ID, state or host configuration")
    name = str(item.get("Name") or cid).lstrip("/")
    return cid, name, state["Status"].lower(), _labels(item), host


def _joined_refs(host: dict) -> List[Tuple[str, str, str]]:
    """What a container joined, from its HostConfig: (key, what, the
    container's name or ID as given) for each of NetworkMode, IpcMode,
    PidMode `container:<ref>` (joined at each start: moby v28.0.0
    daemon/oci_linux.go withNamespaces), and each VolumesFrom entry
    (`<ref>[:ro|rw]`; copied at create: daemon/volumes.go
    registerMountPoints)."""
    out = []
    for key, what in _JOIN_KEYS:
        value = str(host.get(key) or "")
        if value.startswith("container:") and value[len("container:"):]:
            out.append((key, what, value[len("container:"):]))
    volumes = host.get("VolumesFrom") or []
    if not isinstance(volumes, list):
        raise ValueError("docker inspect gave a VolumesFrom that isn't a list")
    for entry in volumes:
        ref = str(entry).split(":", 1)[0]
        if ref:
            out.append((_VOLUMES_KEY, "the volumes", ref))
    return out


_VOLUMES_KEY = "VolumesFrom"
# How many containers a join is followed through (C -> B -> A is two hops)
# before the check gives up and refuses as can't verify.
MAX_JOIN_HOPS = 16


def _when(value) -> Optional[float]:
    """A `docker inspect` time (Created, State.StartedAt: RFC 3339 with
    nanoseconds) as a timestamp; None when it is missing, unparsable or
    Docker's zero time ("0001-01-01T00:00:00Z": never started)."""
    found = parse_docker_time(value) if isinstance(value, str) else None
    return found if found is not None and found > 0 else None


def _times(item: dict) -> Tuple[Optional[float], Optional[float]]:
    """(Created, State.StartedAt) of a `docker inspect` item (_when)."""
    state = item.get("State") if isinstance(item.get("State"), dict) else {}
    return _when(item.get("Created")), _when(state.get("StartedAt"))


def _compose_managed(item) -> bool:
    """Whether a `docker inspect` item is one Docker._labelled_containers
    lists (`docker ps -a --filter label=<service> --filter
    label=<config-hash>`: both labels present, any value)."""
    labels = _labels(item) if isinstance(item, dict) else {}
    return composeenv.SERVICE_LABEL in labels and composeenv.CONFIG_HASH_LABEL in labels


def _is_replica(labels: dict, project: str) -> bool:
    """A container Compose counts as a replica of its service in project:
    project and service labels, Compose's config-hash label (Compose lists
    only those, getDefaultFilters; a `docker run` of an image Compose built,
    the self-update helper, inherits the project and service labels but not
    that one), and not a `docker compose run` one-off (isNotOneOff: no
    oneoff label, or "False"). docker/compose v5.8.0 pkg/compose/containers.go."""
    return (labels.get(composeenv.PROJECT_LABEL) == project and bool(labels.get(composeenv.SERVICE_LABEL))
            and composeenv.CONFIG_HASH_LABEL in labels
            and labels.get("com.docker.compose.oneoff", "False") == "False")


def _who(name: str, labels: dict) -> str:
    """A container as a refusal names it: its name and whose it is."""
    project = labels.get(composeenv.PROJECT_LABEL) or ""
    service = labels.get(composeenv.SERVICE_LABEL) or ""
    if str(labels.get("com.docker.compose.oneoff", "")).lower() == "true":
        return f"{name} (a `docker compose run` container" + (f" of project {project}" if project else "") + ")"
    if project:
        return f"{name} (project {project}" + (f", service {service}" if service else "") + ")"
    return f"{name} (no Compose project)"


# A compose-file key and the HostConfig key Compose writes it to.
_CONFIG_KEYS = (("network_mode", "NetworkMode"), ("ipc", "IpcMode"), ("pid", "PidMode"))


def _service_joins(svc) -> Dict[str, frozenset]:
    """What a service's compose-file entry (raw `config --format json`)
    joins by `service:` reference, per HostConfig key: network_mode, ipc,
    pid `service:x` -> {"NetworkMode": {x}, ...}, and volumes_from entries
    naming a service (`x`, `x:ro`; not `container:<ref>`) -> {"VolumesFrom":
    {x, ...}}. Fixed `container:<ref>` entries aren't in it: Compose passes
    those to Docker as given, and never re-resolves them (docker/compose
    v5.8.0 pkg/compose/service_containers.go resolveReferences;
    reconcile.go parentNamespaceRecreated)."""
    out: Dict[str, frozenset] = {}
    if not isinstance(svc, dict):
        return out
    for config_key, host_key in _CONFIG_KEYS:
        value = str(svc.get(config_key) or "")
        if value.startswith("service:") and value[len("service:"):]:
            out[host_key] = frozenset({value[len("service:"):]})
    volumes = svc.get("volumes_from") or []
    named = {str(v).split(":", 1)[0] for v in (volumes if isinstance(volumes, list) else [])
             if not str(v).startswith("container:")}
    named.discard("")
    if named:
        out[_VOLUMES_KEY] = frozenset(named)
    return out


def _service_volumes(svc) -> Tuple[Dict[str, int], bool]:
    """A service's compose-file volumes_from (raw `config --format json`):
    (service name -> how many entries name it (`x`, `x:ro`), whether any
    entry is a fixed `container:<ref>` one, in any form: name, full ID or
    ID prefix)."""
    counts: Dict[str, int] = {}
    fixed = False
    volumes = svc.get("volumes_from") if isinstance(svc, dict) else None
    for item in volumes if isinstance(volumes, list) else []:
        item = str(item)
        if item.startswith("container:"):
            fixed = True
        elif item.split(":", 1)[0]:
            counts[item.split(":", 1)[0]] = counts.get(item.split(":", 1)[0], 0) + 1
    return counts, fixed


def recreation_check(items: Sequence[dict], project: str, acted: Sequence[str], config: Dict[str, dict],
                     floor: Optional[Dict[str, int]] = None) -> Dict[str, int]:
    """Stage 3d, before a compose `up` that may recreate the services acted
    (what it acts on: Docker.recreation) in project, from a fresh
    daemon-wide `docker inspect` of every container (items, any state):

    The replicas `up` keeps: for each service acted, its running,
    restarting or paused replicas (_is_replica: not `docker compose run`
    one-offs), at least floor's count (pull's earlier reads); returned as
    service -> count for those with one or more (`up --scale`). Without
    --scale, Compose scales a service back to its compose-file count
    (docker/compose v5.8.0 reconcileService/getScale).

    Refused (TargetRefused, naming each joiner, what it joins and whose it
    is; nothing runs): an active container anywhere on the daemon (another
    project, none, a one-off of any project, this one's included) that
    joined the network, IPC or PID namespace or the volumes (HostConfig
    NetworkMode/IpcMode/PidMode `container:<ref>`, VolumesFrom) of a
    container of a service acted (_is_replica, in ANY state: `up` recreates
    or starts an exited or created one as a new container too, and removes
    the ones above the scale whatever their state; review round 1 of 3d):
    a recreated container is a new one, and the joiner stays on the old
    one's. A ref is resolved against every container in items as the
    daemon resolves it: full ID, current name (with or without its
    leading "/"), unique ID prefix. An active joiner whose ref resolves to
    nothing (a target renamed since it joined: Docker never rewrites the
    ref; review round 2 of 3d), or to an ID prefix several containers
    share, whichever they are (the daemon refuses an ambiguous prefix, so
    what the joiner took it from was renamed or removed since; review
    round 9 of 3d), refuses too, as can't verify (only when `up` acts on
    some container; no rename tracking). So does a stale ref
    (review round 3 of 3d): one that resolves to a container created after
    the joiner took the join (its State.StartedAt for a namespace, joined
    at each start; its Created for volumes, copied at create), which can't
    be the one it joined (the original was renamed or removed and another
    took the name); and one whose times can't be read, unless it resolves
    to a target (refused as a joiner anyway).

    A known limit (review round 4 of 3d; docs/how-it-works.md, "A known
    limit: a swapped name"): Docker keeps no rename history, so a NAME
    SWAP passes. C joined `container:vpn` (A); A is renamed and an OLDER
    container B is renamed to `vpn`: C's ref resolves to B, created before
    C took the join, so it counts as current, nothing refuses, and
    recreating A leaves C on the old A's namespace. Nothing in `docker
    inspect` tells it apart from a real join of B. A ref by full ID can't
    be swapped (IDs aren't reused, and a full ID is looked up before any
    name); a ref by name or ID prefix can (a name wins over a prefix),
    whenever the container that took it is older than the joiner. So this
    refuses the joiners it can see, not every container joined to a
    target. A join is followed through
    the container it resolves to, in any state, while that one joins the
    same way in turn (C -> B -> A: C took B's namespace, which was A's,
    and keeps it after B exits; VolumesFrom copies B's mounts, those from
    B's own VolumesFrom included), each hop resolved by the same rules, B
    restarted after C joined it, a cycle (stops) and more than
    MAX_JOIN_HOPS hops (can't verify) included; follow(). Stopped joiners
    don't count.

    No namespace join is exempt (review round 8 of 3d, owner decision): a
    network/IPC/PID join of a container of a service acted refuses
    whoever the joiner is, a replica of a service acted whose compose-file
    entry is `service:x` (x acted, the live ref the full ID Compose wrote)
    included, whether x's container runs or not. Compose recreates such a
    joiner along with x when it recreates x (reconcile.go
    parentNamespaceRecreated), but it also restarts x under the same ID,
    in a new namespace, without recreating the joiner: a stopped x it
    starts again (rounds 5 and 7), a changed network of x
    (planRecreateNetworks), a `depends_on: {restart: true}` cascade from a
    recreated dependency of x (planStopDependents; round 8). Every count
    after the `up` passes then, with the joiner cut off. Predicting
    Compose's cascade isn't attempted. When the joiner is a replica of
    this project whose compose-file entry for that key (config: the raw
    `config --format json` services, read with the items; _service_joins)
    is `service:x` and its own ref names a container of x, the refusal
    says controllerd doesn't update containers that share a namespace
    together with it, and gives the by-hand remedy: `docker compose up -d
    --force-recreate <x> <joiner's service>` in the compose directory.

    volumes_from is outside that decision and unchanged (a restart keeps
    the mounts, which VolumesFrom copied at create): a VolumesFrom ref of a
    replica of a service acted (_is_replica, any state; one-offs never
    are) whose volumes_from names service x, x acted, and that is the full
    ID of a container of x (_is_replica, any state; what Compose writes,
    resolveServiceReferences) is exempt, whatever x's state: at most one
    live ref per entry naming x, and none when the entry also has a fixed
    `container:` volumes_from entry (review round 9 of 3d; volumes_budget);
    every other VolumesFrom ref goes through follow(). And by the compose file: an
    active service outside acted whose volumes_from names one of acted
    refuses when a live join above didn't already name its running
    containers (one created before its compose file said so). Named
    volumes several services mount aren't joins: the volume outlives the
    recreation. ValueError for an item it can't read (the caller refuses:
    can't verify)."""
    acted = sorted(set(acted))
    parsed = [_live(item) for item in items]
    stamps = {cid: _times(item) for (cid, *_rest), item in zip(parsed, items)}  # ID -> (Created, StartedAt)
    replicas: Dict[str, List[Tuple[str, str]]] = {}  # service -> [(ID, name)] of its active replicas (any service)
    members: Dict[str, List[Tuple[str, str]]] = {}  # service -> [(ID, name)] of its containers in any state
    for cid, name, state, labels, _host in parsed:
        if _is_replica(labels, project):
            members.setdefault(labels[composeenv.SERVICE_LABEL], []).append((cid, name))
            if state in ACTIVE_STATES:
                replicas.setdefault(labels[composeenv.SERVICE_LABEL], []).append((cid, name))
    # What a joiner may not be attached to: every container of a service
    # acted, whatever its state (the counts below stay active-only).
    targets = {cid: (name, svc) for svc in acted for cid, name in members.get(svc) or []}
    # Every container on the daemon (items: any state), by ID and by name.
    every_id = [cid for cid, *_rest in parsed]
    by_name = {name: cid for cid, name, *_rest in parsed}

    def resolve(ref: str) -> Tuple[str, List[str]]:
        """What the daemon would resolve ref to now (moby GetContainer:
        a full ID, a current name, with or without its leading "/", or
        an ID prefix): ("one", [ID]), ("none", []) or ("ambiguous", the
        IDs the prefix matches). Docker keeps `container:<ref>` in the
        joiner's HostConfig as given: `docker rename` changes the renamed
        container's own name only (moby daemon/rename.go
        ContainerRename), and the namespace was taken when the joiner
        started (daemon/oci_linux.go: /proc/<pid>/ns of the container
        getNetworkedContainer/getIPCContainer/getPIDContainer resolved
        then), so a running joiner can still be in a target's namespace
        under a ref that names nothing now."""
        ref = ref.strip()
        if ref in every_id:
            return "one", [ref]
        if ref.lstrip("/") in by_name:
            return "one", [by_name[ref.lstrip("/")]]
        hits = [cid for cid in every_id if cid.startswith(ref)] if ref else []
        if len(hits) == 1:
            return "one", hits
        return ("ambiguous", hits) if hits else ("none", [])

    names = {cid: name for cid, name, *_rest in parsed}
    hosts = {cid: host for cid, _n, _s, _l, host in parsed}
    refs_of: Dict[str, List[Tuple[str, str, str]]] = {}  # ID -> _joined_refs, read when a chain reaches it

    def joined(cid: str) -> List[Tuple[str, str, str]]:
        if cid not in refs_of:
            refs_of[cid] = _joined_refs(hosts[cid])
        return refs_of[cid]

    def joined_at(cid: str, key: str) -> Optional[float]:
        """When cid took what key joins: its volumes when it was created,
        a namespace when it (last) started."""
        created, started = stamps[cid]
        return created if key == _VOLUMES_KEY else started

    def follow(cid: str, key: str, what: str, first: str) -> List[Tuple[str, str]]:
        """What the active container cid joins through its key ref first,
        followed from container to container (any state) while each one
        reached joins the same way (key) in turn: a network/IPC/PID
        namespace a container joined is the one its donor had when it
        started, and VolumesFrom copies every mount of the donor, those it
        got by its own VolumesFrom included (moby daemon/volumes.go
        registerMountPoints). Each hop is resolved as the daemon resolves
        it now (resolve) and must be current: the container it resolves
        to was created no later than the hop's holder took it (joined_at;
        Docker keeps the ref as given and never tracks renames; a swapped
        name to an older container passes: the known limit above). Returns
        the findings: ("joins", the target's ID when cid's own ref names
        it, else None, text) when the chain reaches a target,
        ("unverified", None, text) when a hop can't be told apart from one."""
        out: List[Tuple[str, Optional[str], str]] = []
        steps = 0
        # (holder ID, when it took the join, the ref it joined, the chain's IDs so far)
        stack = [(cid, joined_at(cid, key), first, [cid])]
        while stack:
            holder, since, ref, chain = stack.pop()
            steps += 1
            path = " -> ".join(names[c] for c in chain)

            def tail(detail: str) -> str:
                if len(chain) == 1:
                    return f"of {detail}"
                return f"through {path}, and {names[holder]} joins that of {detail}"

            if len(chain) > MAX_JOIN_HOPS or steps > MAX_JOIN_HOPS * 16:
                out.append(("unverified", None,f"through {path}, more containers joined in turn than controllerd "
                                          f"follows ({MAX_JOIN_HOPS})"))
                break
            kind, hits = resolve(ref)
            if kind == "none":
                out.append(("unverified", None,tail(f"\"{ref}\", which no container on the daemon has as its ID, an "
                                               "ID prefix or its name (the container may have been renamed)")))
                continue
            if kind == "ambiguous":
                # (Always: the daemon refuses an ambiguous prefix (GetContainer:
                # full ID, exact name, unique prefix), so the container holder
                # joined by it has been renamed or removed since, and which
                # one it was can't be told; review round 9 of 3d.)
                found = sorted(targets[h][0] for h in hits if h in targets)
                if found:
                    out.append(("unverified", None,tail(f"\"{ref}\", an ID prefix of several containers, "
                                                   f"{', '.join(found)} among them")))
                else:
                    out.append(("unverified", None,tail(
                        f"\"{ref}\", an ID prefix of several containers, which Docker doesn't resolve: the "
                        "container it named has been renamed or removed since, and which one it was can't be told")))
                continue
            hit = hits[0]
            created = stamps[hit][0]
            took = "was created" if key == _VOLUMES_KEY else "started"
            if created is not None and since is not None and created > since:
                out.append(("unverified", None,tail(
                    f"\"{ref}\", but {names[hit]}, the container with that name or ID now, was created after "
                    f"{names[holder]} {took}: the container it named was replaced or renamed since")))
                continue
            if hit in targets:
                via = "" if len(chain) == 1 else f" through {' -> '.join(names[c] for c in [*chain, hit])}"
                out.append(("joins", hit if len(chain) == 1 else None,
                            f"{what} of {targets[hit][0]} (service {targets[hit][1]}){via}"))
                continue
            if created is None or since is None:
                out.append(("unverified", None,tail(
                    f"\"{ref}\" ({names[hit]}), whose Created time, or the "
                    f"{'Created' if key == _VOLUMES_KEY else 'StartedAt'} time of {names[holder]}, can't be read: "
                    f"whether {names[hit]} is the container it joined, or one that replaced it or took its name "
                    "since, can't be told")))
                continue
            onward = [r for k, _w, r in joined(hit) if k == key]
            if not onward or hit in chain:
                continue  # (it holds its own namespace or volumes; or a cycle, already followed)
            hit_since = joined_at(hit, key)
            if hit_since is None or hit_since > since:
                # (A namespace: hit restarted after holder joined it, and
                # took its namespace again then; which one holder got
                # can't be told.)
                when = (f"started again after {names[holder]} {took}" if hit_since is not None
                        else "has a StartedAt time that can't be read")
                out.append(("unverified", None,f"through {' -> '.join(names[c] for c in [*chain, hit])}, but "
                                          f"{names[hit]} {when}, and what it was joined to then can't be told"))
                continue
            for nxt in reversed(onward):
                stack.append((hit, hit_since, nxt, [*chain, hit]))
        return out

    service_joins = {str(s): _service_joins(entry) for s, entry in (config or {}).items()}
    service_volumes = {str(s): _service_volumes(entry) for s, entry in (config or {}).items()}
    acted_set = set(acted)

    def volumes_budget(cid: str) -> Dict[str, int]:
        """How many of the replica cid's VolumesFrom refs may still be
        exempt, per service acted: one per volumes_from entry of its
        compose-file entry naming that service. None at all when that entry
        also has a fixed `container:` one (review round 9 of 3d): its live
        ref may be the very ID Compose writes for a service entry
        (`volumes_from: [app, "container:<app's full ID>"]`), and which live
        ref is which can't be told, so every one of them that reaches a
        target refuses (conservative: a fixed entry naming some other
        container costs the exemption too)."""
        if cid not in targets:
            return {}  # (not a replica of a service acted; one-offs never are replicas)
        counts, fixed = service_volumes.get(targets[cid][1], ({}, False))
        return {} if fixed else {svc: n for svc, n in counts.items() if svc in acted_set}

    def volumes_exempt(budget: Dict[str, int], ref: str) -> bool:
        """Whether a VolumesFrom ref of the replica budget belongs to is one
        Compose wrote for a volumes_from entry naming a service acted (see
        above): the full ID of a container of that service, while that
        service's entries aren't all used up (each exempts one live ref)."""
        for svc in sorted(budget):
            if budget[svc] > 0 and ref.strip() in {c for c, _n in members.get(svc) or []}:
                budget[svc] -= 1
                return True
        return False

    joiners: List[str] = []
    unverified: List[str] = []  # joiners whose ref can't be told apart from a target's
    shared: List[str] = []  # `service:` namespace joins (review round 8 of 3d)
    remedies: List[Tuple[str, str]] = []  # (donor service, joiner service) of each, in order
    reported = set()  # names of the containers reported live
    # (Without a target nothing `up` replaces can be joined, renamed or replaced.)
    for cid, name, state, labels, host in parsed if targets else ():
        if state not in ACTIVE_STATES:
            continue
        mine = labels[composeenv.SERVICE_LABEL] if _is_replica(labels, project) else None
        budget = volumes_budget(cid)
        for key, what, ref in _joined_refs(host):
            if key == _VOLUMES_KEY and volumes_exempt(budget, ref):
                continue
            for found, hit, text in follow(cid, key, what, ref):
                if found == "unverified":
                    unverified.append(f"{_who(name, labels)} joins {what} {text}, so it may be joined to a "
                                      "container `docker compose up` may recreate")
                elif hit is not None and key != _VOLUMES_KEY and mine is not None \
                        and targets[hit][1] in service_joins.get(mine, {}).get(key, ()):
                    shared.append(f"{_who(name, labels)} joins {text}")
                    if (targets[hit][1], mine) not in remedies:
                        remedies.append((targets[hit][1], mine))
                else:
                    joiners.append(f"{_who(name, labels)} joins {text}")
                reported.add(name)
    running = {svc: [name for _cid, name in cs] for svc, cs in replicas.items()}
    # The compose file's volumes_from entries naming a service acted, of the
    # active services outside acted, as far as a live join above didn't
    # already name the service's containers. (Container refs are resolved
    # live only: follow.)
    for svc in sorted(running):
        if svc in acted_set or not any(s in acted_set for s in service_joins.get(svc, {}).get(_VOLUMES_KEY, ())):
            continue
        if not set(running.get(svc) or []) <= reported:
            joiners.append(f"service {svc} of project {project} (its compose volumes_from names one of them)")
    # (Once each: a joiner may hold the same ref twice, `volumes_from` above.)
    joiners, unverified = list(dict.fromkeys(joiners)), list(dict.fromkeys(unverified))
    parts = []
    if unverified:
        parts.append(f"{_JOINS_UNVERIFIED}: {'; '.join(unverified)}.")
    if joiners:
        parts.append(
            f"{'; '.join(joiners)}. `docker compose up` may recreate "
            + (f"service {acted[0]}" if len(acted) == 1 else f"services {', '.join(acted)}")
            + ", which would cut off what joined the containers it replaces (they stay on the old ones). Update "
              "them together by hand" + ("." if shared else ""))
    if shared:
        parts.append(
            f"{'; '.join(shared)}. controllerd doesn't update a container that shares another container's "
            "network, IPC or PID namespace (`network_mode: service:...`, likewise `ipc` and `pid`) together with "
            "that container: `docker compose up` may replace or restart the other one, which gets a new namespace, "
            "and leave the one sharing it in the old one, cut off. Update them together by hand, in the compose "
            "directory: " + " and ".join(f"`docker compose up -d --force-recreate {donor} {joiner}`"
                                         for donor, joiner in remedies))
    if parts:
        raise TargetRefused(" ".join(parts))
    floor = floor or {}
    counts = {svc: max(len(replicas.get(svc) or []), int(floor.get(svc) or 0)) for svc in acted}
    return {svc: n for svc, n in counts.items() if n >= 1}


_JOINS_UNVERIFIED = "can't verify which containers join the ones `docker compose up` may recreate"


def with_scales(cmd: Sequence[str], scales: Dict[str, int]) -> List[str]:
    """cmd (a compose `up`) with `--scale <service>=<count>` for each of
    scales, sorted, among its options: before --remove-orphans=false (or
    the "--" that ends them)."""
    return _insert_options(cmd, [a for s, n in sorted(scales.items()) for a in ("--scale", f"{s}={n}")])


# Where an `up`'s log line, written before the replicas are counted (right
# before the binding's last re-check and the start, Docker._stream), shows the --scale options
# with_scales adds; Ops logs the values passed once the process has ended
# (stage 3d review round 3).
SCALE_PLACEHOLDER = "[--scale <service>=<replicas counted right before the start>...]"


def _with_scale_placeholder(cmd: Sequence[str]) -> List[str]:
    return _insert_options(cmd, [SCALE_PLACEHOLDER])


def _insert_options(cmd: Sequence[str], args: Sequence[str]) -> List[str]:
    """cmd with args among its options, as with_scales places them."""
    cmd = list(cmd)
    at = cmd.index(composeenv.NO_ORPHAN_REMOVAL) if composeenv.NO_ORPHAN_REMOVAL in cmd else (
        cmd.index("--") if "--" in cmd else len(cmd))
    return [*cmd[:at], *args, *cmd[at:]]


class TargetRefused(DockerError):
    """The Compose selection doesn't match the live project (or may not be
    used for actions at all): the compose command was not run. What the
    action had already done is for its caller to say (ops.TargetRefusal)."""


def parse_docker_time(value: str) -> Optional[float]:
    """Docker timestamps carry nanoseconds; Python parses at most microseconds."""
    if not value:
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", value.strip())
    if not m:
        return None
    frac = (m.group(2) or ".0")[:7]
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz).timestamp()
    except ValueError:
        return None


def _env_args(args) -> List[str]:
    """Build args whose value compose takes from the environment."""
    if isinstance(args, dict):
        return sorted(k for k, v in args.items() if v is None)
    if isinstance(args, list):
        return sorted(str(a) for a in args if "=" not in str(a))
    return []


REMOTE_REFUSAL = "can't verify: the compose files use a remote reference, which controllerd can't bind"
# Compose's own error when a remote loader is off (composeenv.NO_REMOTE_LOADERS):
# docker/compose v5.8.0 pkg/remote/git.go / oci.go Load.
_REMOTE_DISABLED = re.compile(r'(git|OCI) remote resource is disabled by "COMPOSE_EXPERIMENTAL_(GIT|OCI)_REMOTE"')


def compose_failure(what: str, stderr: str) -> str:
    """The message of a failed compose read (what: the command): its last
    stderr line, or, when Compose refused to load a remote reference
    (git or OCI; its loaders are off in controllerd's environment), that
    controllerd can't bind it (REMOTE_REFUSAL), naming which kind."""
    text = (stderr or "").strip()
    found = _REMOTE_DISABLED.search(text)
    if found:
        return f"{REMOTE_REFUSAL} (`{what}`: Compose's {found.group(1)} remote loader is off, so nothing was fetched)"
    return f"{what} failed: " + (text.splitlines() or ["?"])[-1]


def launch_env(args: Sequence[str], policy_env: Dict[str, str], target: Optional[ComposeTarget]) -> Dict[str, str]:
    """Docker.launch_env, for the policy environment policy_env and target."""
    args = list(args)
    names = [args[i + 1] for i in range(len(args) - 1) if args[i] == "-e" and "=" not in args[i + 1]]
    env = {n: os.environ[n] for n in names if n in os.environ}
    env.update(policy_env)
    if target is not None:
        env.update({n: v for n, v in target.helper_env().items() if n in names})
    return env


def container_env(args: Sequence[str], client_env: Dict[str, str]) -> Dict[str, str]:
    """The variables the `-e` options of `docker run` args give the
    container: `-e NAME=value` as written; `-e NAME` the value in the docker
    CLI's environment (client_env), none when unset there (the image's own,
    if any, stays)."""
    args = list(args)
    env: Dict[str, str] = {}
    for i in range(len(args) - 1):
        if args[i] != "-e":
            continue
        name, sep, value = args[i + 1].partition("=")
        if sep:
            env[name] = value
        elif name in client_env:
            env[name] = client_env[name]
    return env


def _unescape(value):
    """Undo compose config's "$$" escaping of a literal "$"."""
    return value.replace("$$", "$") if isinstance(value, str) else value


def _json_lines(text: str) -> List[dict]:
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class _Unverifiable:
    """Turns any failure while verifying the target (a docker command that
    fails or times out, unparsable output) into a TargetRefused, so nothing
    runs after it. A cancel stays a cancel."""

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, tb):
        if exc is None or not isinstance(exc, Exception) or isinstance(exc, (TargetRefused, procs.Cancelled)):
            return False
        raise TargetRefused(f"can't verify the Compose target: {exc}") from None


def _service_names(value) -> List[str]:
    """Names of a depends_on map or list."""
    if isinstance(value, dict):
        return [str(k) for k in value]
    if isinstance(value, list):
        return [str(v) for v in value]
    return []


def _context_services(build) -> List[str]:
    """Services a build uses as a context (additional_contexts "service:x")."""
    if not isinstance(build, dict):
        return []
    extra = build.get("additional_contexts") or {}
    values = extra.values() if isinstance(extra, dict) else [str(e).split("=", 1)[-1] for e in extra]
    return [str(v)[len("service:"):] for v in values if str(v).startswith("service:")]


def command_closure(cmd: Sequence[str], services: Sequence[str], config: dict) -> frozenset:
    """What a compose pull/build/up of services acts on (cmd: the
    subcommand and its options, as after `docker compose -p .. -f ..`), from the raw
    `config --format json` services read now (config), by Ops._closure's
    rule (depends_on and service: build contexts, transitively; compose-go
    also fills depends_on from network_mode/volumes_from/links, read here
    from those keys too), as far as cmd's subcommand goes: `up` starts the
    dependencies unless cmd really passes --no-deps (and builds what it
    must, service: contexts included); `build` builds service: contexts
    (dependencies only with --with-dependencies); `pull` pulls the services
    named (dependencies only with --include-deps)."""
    sub, opts = _subcommand(cmd)
    if sub == "up":
        deps, contexts = "--no-deps" not in opts, True
    elif sub == "build":
        deps, contexts = "--with-dependencies" in opts, True
    else:
        deps, contexts = "--include-deps" in opts, False
    return _walk(services, config, deps, contexts)


def up_closure(cmd: Sequence[str], services: Sequence[str], config: dict) -> frozenset:
    """What a compose `up` (cmd: the subcommand and its options) of
    services may recreate, start or scale (stage 3d: the replicas kept,
    `--scale`, the joiners' targets, the count checked after it): the
    services named plus their runtime dependencies, transitively, unless
    cmd passes --no-deps; never a `service:` build context only. `up
    --build` builds those (docker/compose v5.8.0 internal/build
    addBuildDependencies adds them to the services BUILT), but acts on the
    selected services and their depends_on only (`config --format json`
    already lists compose-go's implicit ones there: links,
    network_mode/ipc/pid/uts/cgroup `service:`, volumes_from; loader
    Normalize; read from those keys too, as command_closure does)."""
    _sub, opts = _subcommand(cmd)
    return _walk(services, config, "--no-deps" not in opts, False)


COMPLETED_SUCCESSFULLY = "service_completed_successfully"


def completion_deps(acted, config: dict) -> frozenset:
    """The services one of acted depends on with `condition:
    service_completed_successfully`, from the raw config's services
    (config): one-shots Compose waits on to exit 0 before it starts the
    dependant (docker/compose v5.8.0 pkg/compose/dependency_wait.go
    checkDependencyCompleted/isServiceCompleted: an exited container, exit
    code 0, whatever its restart policy; start.go getDependencyCondition
    applies that condition to `--wait` too, "or --wait will never finish
    waiting for one-shot containers"). Their replicas may have exited by
    the time Ops counts what runs after the `up` (one_shot_replicas)."""
    out = set()
    for name in acted:
        svc = config.get(name)
        deps = svc.get("depends_on") if isinstance(svc, dict) else None
        if not isinstance(deps, dict):
            continue  # (a list: every condition is service_started)
        for dep, spec in deps.items():
            if isinstance(spec, dict) and spec.get("condition") == COMPLETED_SUCCESSFULLY:
                out.add(str(dep))
    return frozenset(out)


def _run_times(item: dict) -> Tuple[str, str]:
    """A container's State.StartedAt and State.FinishedAt as the daemon
    gave them (strings, compared as they are: never parsed, never set
    against controllerd's clock)."""
    status = item.get("State")
    status = status if isinstance(status, dict) else {}
    return str(status.get("StartedAt") or ""), str(status.get("FinishedAt") or "")


def one_shot_times(items: Sequence[dict], project: str, services) -> Dict[str, Tuple[str, str]]:
    """Of `docker inspect` items (the `up`'s last check: every container),
    the containers of project's services (completion_deps; _is_replica,
    any state): ID -> _run_times. After the `up`, a container that exited
    0 counts as completed during it when it isn't here, or its times
    differ (Docker.one_shot_replicas; review round 4 of 3d)."""
    wanted = set(services)
    out: Dict[str, Tuple[str, str]] = {}
    if not wanted:
        return out
    for item in items:
        cid, _name, _state, labels, _host = _live(item)
        if labels.get(composeenv.SERVICE_LABEL) in wanted and _is_replica(labels, project):
            out[cid] = _run_times(item)
    return out


def _subcommand(cmd: Sequence[str]) -> Tuple[str, List[str]]:
    """A compose command's subcommand and its options (before "--")."""
    args = list(cmd)  # the subcommand and its options: `docker compose -p .. -f ..` left out
    if "--" in args:
        args = args[:args.index("--")]
    return (args[0], args[1:]) if args else ("up", [])


def _walk(services: Sequence[str], config: dict, deps: bool, contexts: bool) -> frozenset:
    """services and, transitively, their dependencies (deps: depends_on,
    links, service: namespaces and volumes_from) and service: build
    contexts (contexts), from the raw config's services (config)."""
    seen = set(services)
    stack = list(services)
    while stack:
        svc = config.get(stack.pop())
        if not isinstance(svc, dict):
            continue
        found: List[str] = []
        if deps:
            found += _service_names(svc.get("depends_on"))
            found += [s for s in _shared_with(svc) if not s.startswith("container:")]
            found += [str(link).split(":", 1)[0] for link in svc.get("links") or [] if str(link)]
        if contexts:
            found += _context_services(svc.get("build"))
        for dep in found:
            if dep and dep not in seen:
                seen.add(dep)
                stack.append(dep)
    return frozenset(seen)


class Docker:
    """Every docker and compose command controllerd runs.

    Production code builds it with from_settings(): the settings' Compose
    environment (composeenv.py) for every command, -p/-f on every compose
    command, and no pull/build/up unless the selection may act and
    verify_target() passed for those services. A bare Docker(compose_dir)
    (tests) behaves as before that existed: procs.base_env(), no -p/-f,
    no refusals."""

    def __init__(self, compose_dir: Path, target: Optional[ComposeTarget] = None) -> None:
        self.compose_dir = str(compose_dir)
        self.target = target
        # Services the last verify_target() found matching (None: not run).
        self._verified: Optional[frozenset] = None
        # Whether the last pull/build/up's process was started (procs.stream's on_start).
        self.command_started = False
        # Called once a pull/build/up's process exists, inside procs.stream's
        # deferred-signal window (Ops records the change there: see
        # Ops._compose_action). None: nothing to call.
        self.on_command_start: Optional[Callable[[], None]] = None
        # Called right before a pull/build/up's process starts, after the
        # guard's reads (_guard) and every other step, an up's late read
        # included (Ops: the binding's last re-check, stage 3c, review
        # round 6; kept last in review round 6 of 3d), and likewise right
        # before run_detached's launch (the self-update hand-off, review
        # round 9). What it raises ends the command before its process
        # exists. None: nothing to call.
        self.before_start: Optional[Callable[[], None]] = None
        # The replicas the last `up` was told to keep (`--scale`, service ->
        # count; stage 3d), set right before its process starts (once
        # before_start passed); None when no up got that far.
        self.last_scales: Optional[Dict[str, int]] = None
        # Of the services the last `up` acted on, those another one waits
        # on with `condition: service_completed_successfully` (from the
        # config its last check read; completion_deps), and their
        # containers as that check read them (one_shot_times: ID ->
        # (State.StartedAt, State.FinishedAt) as the daemon gave them; None
        # when no up got that far): one_shot_replicas (review rounds 2 and
        # 4 of 3d).
        self.last_one_shots: frozenset = frozenset()
        self.last_one_shot_times: Optional[Dict[str, Tuple[str, str]]] = None
        self._up_project = ""

    # Ops._compose_action hands its last re-check to before_start (a Docker
    # that doesn't say so, a test's fake, gets it called right before).
    CALLS_BEFORE_START = True
    # Likewise Ops._hand_off, for run_detached (review round 9). Separate:
    # a fake whose pull/build/up go through _stream but whose run_detached
    # is its own says only CALLS_BEFORE_START, and keeps the call before.
    DETACHED_CALLS_BEFORE_START = True

    @classmethod
    def from_settings(cls, settings) -> "Docker":
        return cls(settings.compose_dir, ComposeTarget.from_settings(settings))

    cancel: Optional[procs.CancelToken] = None  # set by Ops: reads stop when its job is cancelled

    def env(self) -> dict:
        """The environment of every docker/compose command (values never logged)."""
        return procs.base_env() if self.target is None else self.target.environment(self.compose_dir)

    def compose_argv(self) -> List[str]:
        """`docker compose`, the selection's -p/-f, every profile: the start
        of every compose command (and of its log line)."""
        selection = self.target.selection_args() if self.target is not None else []
        return ["docker", "compose", *selection, *ALL_PROFILES]

    def _run(self, cmd: Sequence[str], **kw):
        # Every docker command runs where compose runs (compose_dir): a
        # relative DOCKER_CONFIG / DOCKER_CERT_PATH then names the same
        # directory for `docker inspect` as for `docker compose`, so the
        # label checks read the daemon compose will act on. (A bare
        # Docker(compose_dir), used by tests only, keeps the caller's cwd.)
        if self.target is not None:
            kw.setdefault("cwd", str(self.compose_dir))
        return procs.run(cmd, env=self.env(), **kw)

    # The read-only commands query() runs (identity.py, proxytrust.py).
    QUERIES = ("ps", "inspect")

    def query(self, args: Sequence[str], timeout: float, cancel: Optional[procs.CancelToken] = None,
              grace: float = procs.GRACE):
        """`docker <args>` for a read-only query (`ps` or `inspect` only),
        in the policy's environment and directory like every other docker
        command; bounded by timeout (the process group is stopped then,
        SIGTERM and SIGKILL after grace seconds; procs.run returns 124)."""
        args = list(args)
        if not args or args[0] not in self.QUERIES:
            raise ValueError(f"not a read-only docker query: {args[:1]}")
        return self._run(["docker", *args], timeout=timeout, cancel=cancel, grace=grace)

    def _guard(self, services: Sequence[str], what: str, cmd: Sequence[str] = (),
               floor: Optional[Dict[str, int]] = None) -> Optional[Callable[[], Dict[str, int]]]:
        """Right before compose pulls, builds or recreates: the selection may
        act, verify_target() covered these services (callers verify before
        they change anything), and the live labels still match, read again
        now: for what this command acts on according to the compose config
        read now (command_closure() of cmd) and the services the caller
        verified with them (another client may have recreated a container
        since, say during a long build). Fails closed: services nobody
        verified are refused, and so is anything it can't read (a docker
        command that fails or times out, unparsable output): a TargetRefused, raised before the command starts.

        For an `up` (stage 3d), returns the late read _stream makes right
        before before_start, the binding's last re-check (after the log
        line and the environment, review round 1 of 3d; before
        before_start, review round 6 of 3d): from a fresh
        config read and a fresh read of every container, this check again
        (round 3: the project too), a service this guard didn't verify
        refuses (round 2), a container that
        joined one `up` may recreate refuses, and the replicas to keep are
        counted (service -> count, at least floor's). None for a pull or
        build. A bare Docker's returns floor as it is, reading nothing."""
        sub = list(cmd)[len(self.compose_argv()):] if cmd else ["up"]
        is_up = sub[:1] == ["up"]
        if self.target is None:
            kept = {s: n for s, n in (floor or {}).items() if n}
            return (lambda: dict(kept)) if is_up else None
        refused = self.target.actions_refused()
        if refused:
            raise TargetRefused(refused)
        verified = self._verified or frozenset()
        missing = sorted(set(services) - verified)
        if missing:
            raise TargetRefused(f"not running docker compose {what}: the live containers of "
                                f"{', '.join(missing)} were not checked against the Compose selection first")
        self._verified = None  # until this check passes, nothing counts as verified
        with _Unverifiable():
            data = self._config_data()
            # What this command acts on per the config read now (a depends_on
            # added during a long build counts), with what was verified before.
            checked = sorted(verified | command_closure(sub, services, data["services"]))
            self._check_target(self.target, checked, [], data)
        self._verified = frozenset(checked)
        if not is_up:
            return None
        guarded = frozenset(checked)
        return lambda: self._late_recreation(sub, services, floor, guarded)

    def _late_recreation(self, sub: Sequence[str], services: Sequence[str], floor: Optional[Dict[str, int]],
                         guarded: frozenset) -> Dict[str, int]:
        """The replicas an `up` keeps and the joiner refusal: _stream's
        step right before the binding's last re-check (before_start, then
        the spawn; review round 6 of 3d). It reads the compose config
        again (never _guard's copy: the log line and env() ran since, and
        a content edit, a `depends_on: [db]` added, passes the binding's
        re-check; review round 2 of 3d), then every
        container on the daemon (`docker ps -a` + `docker inspect`), and
        from those two reads only, in this order (review round 3 of 3d):
        _guard's target check again (_check_target: the project per that
        config, a top-level `name:` changed since included, working dir,
        config files, the labels of what _guard verified and of everything
        the command acts on per that config, command_closure; on the
        Compose-managed containers among those read, as
        _labelled_containers lists them); what it acts on must lie within
        what _guard verified (guarded): otherwise it refuses ("the Compose
        file changed since the check"); then the replicas and the joiners
        (_recreation_from). Records what Ops checks after the `up`
        (last_one_shots: the services an acted one waits on to complete,
        from this config; last_one_shot_times: their containers' IDs and
        start/finish times from this read, one_shot_times; review round 4
        of 3d). Anything it can't read refuses (can't verify);
        a refusal leaves nothing counted as verified."""
        try:
            with _Unverifiable():
                data = self._config_data()
                items = self._inspect_listed([], _JOINS_UNVERIFIED)
                closure = command_closure(sub, services, data["services"])
                self._check_target(self.target, sorted(guarded | closure), [], data,
                                   containers=[item for item in items if _compose_managed(item)])
                unchecked = sorted(closure - guarded)
                if unchecked:
                    raise TargetRefused(
                        f"the Compose file changed since the check: {', '.join(unchecked)} "
                        + ("wasn't" if len(unchecked) == 1 else "weren't") + " checked; nothing was started")
                scales = self._recreation_from(sub, services, floor, data, items)
                one_shots = completion_deps(up_closure(sub, services, data["services"]), data["services"])
                times = one_shot_times(items, data["name"], one_shots)
                self.last_one_shots = one_shots
                self.last_one_shot_times = times
                self._up_project = data["name"]
                return scales
        except BaseException:
            self._verified = None
            raise

    def verify_target(self, services: Sequence[str], also: Sequence[str] = ()) -> None:
        """Refuse (TargetRefused) unless the live containers of services match
        the selection: composeenv.target_problems against the project compose
        resolves with this argv and environment, from `docker inspect` label
        maps. also: services checked stack-wide, every rule but config_files
        (they are not acted on, so not counted as verified). Containers of
        other services are left out: controllerd's `up` never removes
        orphans (composeenv.NO_ORPHAN_REMOVAL). Read-only; anything it can't
        read refuses too."""
        self._verified = None
        services = sorted(set(services))
        also = sorted(set(also) - set(services))
        target = self.target or ComposeTarget()
        refused = target.actions_refused()
        if refused:
            raise TargetRefused(refused)
        if not services and not also:
            self._verified = frozenset()
            return
        with _Unverifiable():
            self._check_target(target, services, also, self._config_data())
        self._verified = frozenset(services)

    def _config_data(self) -> dict:
        """`config --format json`, checked: {name, services: {...}}."""
        res = self._compose("config", "--format", "json")
        if res.returncode != 0:
            failed = compose_failure("docker compose config", res.stderr)
            raise TargetRefused(failed if failed.startswith(REMOTE_REFUSAL)
                                else "can't verify the Compose target: " + failed)
        try:
            data = json.loads(res.stdout)
        except (ValueError, RecursionError):
            data = None
        project = str(data.get("name") or "") if isinstance(data, dict) else ""
        if not project:
            raise TargetRefused("can't verify the Compose target: docker compose config reported no project name")
        services = data.get("services") or {}
        if not isinstance(services, dict):
            raise TargetRefused("can't verify the Compose target: docker compose config reported no services map")
        return {"name": project, "services": services}

    def _check_target(self, target: ComposeTarget, services: Sequence[str], also: Sequence[str], data: dict,
                      containers: Optional[List[dict]] = None) -> None:
        """target_problems for services/also against the config read (data),
        and the Compose-managed containers (_labelled_containers, read now
        unless containers gives them)."""
        working_dir = composeenv.expected_working_dir(target)
        containers = self._labelled_containers() if containers is None else containers
        problems = composeenv.target_problems(target, data["name"], working_dir, services,
                                              containers, also=also, compose_dir=self.compose_dir)
        if problems:
            raise TargetRefused("the Compose selection doesn't match the running stack: " + "; ".join(problems))

    def _labelled_containers(self) -> List[dict]:
        """`docker inspect` of every container (any state) with a compose
        service label and Compose's config-hash label, daemon-wide: the
        containers Compose manages (docker/compose getDefaultFilters adds
        `label=com.docker.compose.config-hash` to every listing), not a
        `docker run` of an image Compose built, which inherits the image's
        project and service labels (the self-update helper). target_problems
        applies the same rule to what inspect returns. One removed in between
        is skipped; any other failure refuses."""
        return self._inspect_listed(["--filter", f"label={composeenv.SERVICE_LABEL}",
                                     "--filter", f"label={composeenv.CONFIG_HASH_LABEL}"],
                                    "can't verify the Compose target")

    def _inspect_listed(self, filters: Sequence[str], why: str) -> List[dict]:
        """`docker inspect` of every container `docker ps -a -q --no-trunc
        <filters>` lists (any state). One removed in between is skipped;
        any other failure refuses (TargetRefused, starting with why)."""
        res = self._run(["docker", "ps", "-a", "-q", "--no-trunc", *filters], timeout=60, cancel=self.cancel)
        if res.returncode != 0:
            raise TargetRefused(f"{why}: docker ps failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        ids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        if not ids:
            return []
        res = self._run(["docker", "inspect", "--type", "container", "--", *ids], timeout=60, cancel=self.cancel)
        try:
            items = json.loads(res.stdout or "[]")
        except (ValueError, RecursionError):
            items = None
        errors = [line for line in res.stderr.strip().splitlines() if line.strip()]
        # Only the docker CLI's own "No such container: <id>" for one of the
        # IDs just listed means it was removed in between; anything else
        # ("no such file or directory" for a socket or certificate, ...)
        # is a failed read and refuses.
        asked = set(ids)
        missing = [_NO_SUCH_CONTAINER.search(line) for line in errors]
        gone = bool(errors) and all(m is not None and m.group(1) in asked for m in missing)
        if not isinstance(items, list) or (res.returncode != 0 and not gone):
            raise TargetRefused(f"{why}: docker inspect failed: " + (errors or ["?"])[-1])
        return [item for item in items if isinstance(item, dict)]

    # -- what an `up` may recreate (stage 3d) -------------------------------------------
    def recreation(self, cmd: Sequence[str], services: Sequence[str], floor: Optional[Dict[str, int]] = None,
                   data: Optional[dict] = None) -> Dict[str, int]:
        """recreation_check for a compose `up` (cmd: the subcommand and its
        options, as command_closure takes them) of services: what it acts
        on (up_closure) from the compose config read now (data: that read, when the
        caller just made it), and every container on the daemon from a
        fresh `docker ps -a` + `docker inspect` (no caching between
        commands). Returns the replicas to keep (service -> count, at least
        floor's); TargetRefused when something joined one of them, or when
        anything can't be read (can't verify). Read-only.

        A bare Docker(compose_dir) (tests) reads nothing and refuses
        nothing, as its _guard: floor is returned as it is."""
        if self.target is None:
            return {s: n for s, n in (floor or {}).items() if n}
        with _Unverifiable():
            data = self._config_data() if data is None else data
            return self._recreation_from(cmd, services, floor, data, self._inspect_listed([], _JOINS_UNVERIFIED))

    def one_shot_replicas(self, services: Sequence[str]) -> Dict[str, int]:
        """After the last `up` (_stream) exited 0: for each of services
        (of last_one_shots), how many of its replicas (_is_replica, in the
        project that `up`'s last check read) run, plus how many exited
        with code 0 (State.ExitCode) during the `up`: what Compose waited
        for. One in restart backoff after such an exit counts too (a
        restart policy restarts a one-shot that completed). One that
        exited non-zero doesn't, nor one that had exited before the `up`.

        "During the `up`" compares the daemon's own values, never a time
        with controllerd's clock (the daemon may be another host's, its
        clock behind or ahead; review round 4 of 3d): against the `up`'s
        last check (last_one_shot_times, one_shot_times), a container that
        wasn't there then (Compose created it), or whose State.StartedAt or
        State.FinishedAt changed since (it ran, or finished, during the
        `up`). One that already had exited, with the same times, doesn't
        count. From one `docker ps -a` + `docker inspect` of the project's
        containers; DockerError (TargetRefused) when that read fails or
        gives an item it can't read. The containers it counts:
        one_shot_containers."""
        found = self.one_shot_containers(services)
        return {s: len(got["running"]) + len(got["completed"]) for s, got in found.items()}

    def one_shot_containers(self, services: Sequence[str]) -> Dict[str, Dict[str, List[str]]]:
        """What one_shot_replicas counts, by name, from the same one read:
        service -> {"running": its running replicas, "completed": those
        that exited 0 during the `up` (in restart backoff after it
        included)}. Ops checks the image of every one of them, a completed
        one's too (review round 7 of 3d: `docker inspect` reads an exited
        container's image as well), from this same read: each entry also
        has "ids" (name -> container ID) and "images" (name -> the image
        ID that inspect gave), so nothing is read again by name (review
        round 10: the name may be another container's by then)."""
        wanted = set(services)
        out: Dict[str, Dict[str, Any]] = {s: {"running": [], "completed": [], "ids": {}, "images": {}}
                                          for s in sorted(wanted)}
        before = self.last_one_shot_times
        if not wanted or before is None or not self._up_project:
            return out
        project = self._up_project
        items = self._inspect_listed(["--filter", f"label={composeenv.PROJECT_LABEL}={project}"],
                                     "can't read what runs after `docker compose up`")
        for item in items:
            try:
                cid, name, state, labels, _host = _live(item)
            except ValueError as exc:
                raise DockerError(f"can't read what runs after `docker compose up`: {exc}") from None
            service = labels.get(composeenv.SERVICE_LABEL)
            if service not in wanted or not _is_replica(labels, project):
                continue
            if state == "running":
                out[service]["running"].append(name)
            elif state in ("exited", "restarting"):
                status = item.get("State") or {}
                ran = cid not in before or before[cid] != _run_times(item)
                if not (status.get("ExitCode") == 0 and ran):
                    continue
                out[service]["completed"].append(name)
            else:
                continue
            out[service]["ids"][name] = cid
            out[service]["images"][name] = str(item.get("Image") or "")
        for got in out.values():
            got["running"].sort()
            got["completed"].sort()
        return out

    def _recreation_from(self, cmd: Sequence[str], services: Sequence[str], floor: Optional[Dict[str, int]],
                         data: dict, items: List[dict]) -> Dict[str, int]:
        """recreation() from a config read (data) and `docker inspect` items
        of every container (items) the caller just read. What `up` acts on
        is up_closure (runtime dependencies, never build-only contexts)."""
        acted = up_closure(cmd, services, data["services"])
        try:
            return recreation_check(items, data["name"], sorted(acted), data["services"], floor)
        except ValueError as exc:  # an item it can't read
            raise TargetRefused(f"{_JOINS_UNVERIFIED}: {exc}") from None

    # -- the target binding's facts (binding.py, stage 3c) --------------------------
    def daemon_id(self) -> str:
        """The ID of the daemon docker talks to (`docker info`), in the
        policy's environment and directory like every docker command; bounded.
        DockerError when it fails or reports none."""
        res = self._run(["docker", "info", "--format", "{{json .ID}}"], timeout=30, cancel=self.cancel)
        if res.returncode != 0:
            raise DockerError("docker info failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        try:
            found = json.loads(res.stdout.strip() or '""')
        except (ValueError, RecursionError):
            found = None
        if not isinstance(found, str) or not found.strip():
            raise DockerError("docker info reported no daemon ID")
        return found.strip()

    def service_env_files(self) -> Optional[List[str]]:
        """The services' env_file paths as compose resolves them
        (`config --format json --no-env-resolution`: paths only, sorted,
        unique; never their contents). None when this compose doesn't know
        the flag (then they are left out of the binding); any other failure
        raises DockerError."""
        res = self._compose("config", "--format", "json", "--no-env-resolution")
        if res.returncode != 0:
            text = res.stderr.strip()
            if "unknown flag" in text and "--no-env-resolution" in text:
                return None
            raise DockerError(compose_failure("docker compose config --no-env-resolution", text))
        try:
            data = json.loads(res.stdout)
        except (ValueError, RecursionError):
            raise DockerError("docker compose config --no-env-resolution printed something other than JSON") from None
        found = set()
        services = data.get("services") if isinstance(data, dict) else None
        for svc in (services or {}).values() if isinstance(services, dict) else []:
            entries = svc.get("env_file") if isinstance(svc, dict) else None
            if isinstance(entries, (str, dict)):
                entries = [entries]
            for entry in entries or []:
                path = entry.get("path") if isinstance(entry, dict) else entry
                if isinstance(path, str) and path:
                    found.add(_unescape(path))
        return sorted(found)

    def binding_facts(self) -> dict:
        """What binding.py computes the target's inputs and evidence from,
        read now (read-only; every failure raises DockerError):

        daemon: the daemon ID; project: `config --format json`'s name (as
        the target checks read it); environment: `config --environment`
        (binding.py only looks at which of the four file-selection controls
        it names, never at a value: its lines are unescaped, so a multi-line
        value can look like a control; binding.SELECTION_CONTROLS); service_env_files: see service_env_files();
        containers: `docker inspect` items of the project's Compose-managed
        containers (composeenv._managed: config-hash label, no one-offs),
        running or not; remote: why docker may reach a daemon that isn't
        this host's over its unix socket ('' when it doesn't;
        identity.local_endpoint, no docker command)."""
        from . import identity

        daemon = self.daemon_id()
        project = self._config_data()["name"]
        environment = self.compose_env()
        service_env_files = self.service_env_files()
        containers = [item for item in self._labelled_containers()
                      if ((item.get("Config") or {}).get("Labels") or {}).get(composeenv.PROJECT_LABEL) == project]
        managed = {name for name, _service, _labels in composeenv._managed(containers)}
        containers = [item for item in containers
                      if str(item.get("Name") or item.get("Id") or "?").lstrip("/") in managed]
        return {"daemon": daemon, "project": project, "environment": environment,
                "service_env_files": service_env_files, "containers": containers,
                "remote": identity.local_endpoint(self.env(), self.compose_dir)}

    def compose_env(self) -> dict:
        """The environment compose interpolates with, as compose itself reports
        it (`config --environment`): its env files (.env, COMPOSE_ENV_FILES,
        or none with COMPOSE_DISABLE_ENV_FILE) under the process environment.
        Compose prints each K=V unescaped, so a value with a newline in it
        can yield a line that reads as another name: what selects Compose's
        files is never taken from here (binding.SELECTION_CONTROLS)."""
        res = self._compose("config", "--environment")
        if res.returncode != 0:
            raise DockerError(compose_failure("docker compose config --environment", res.stderr))
        env: dict = {}
        last = None
        for line in res.stdout.split("\n"):
            m = re.match(r"([A-Za-z_][A-Za-z0-9_.-]*)=(.*)$", line)
            if m:
                last = m.group(1)
                env[last] = m.group(2)
            elif last is not None and line:
                env[last] += "\n" + line  # a value spanning lines
        return env

    def config_snapshot(self, services: Optional[Dict[str, dict]] = None) -> str:
        """A digest of the build settings compose resolves now (every service's
        build section, config hash, secrets and dependencies, from compose's own
        reading of its files and environment). Compared before and after a
        build: a difference means compose may have built with other settings.
        (A change made and undone entirely within a build can't be seen.)"""
        services = self.compose_services() if services is None else services
        return hashlib.sha256(json.dumps(services, sort_keys=True).encode()).hexdigest()

    def _compose(self, *args: str, timeout: float = 180):
        return self._run([*self.compose_argv(), *args], cwd=self.compose_dir, timeout=timeout, cancel=self.cancel)

    def compose_services(self) -> Dict[str, dict]:
        """Every service: name -> {build: {context, dockerfile, extra_contexts} | None, depends_on: [...]}."""
        res = self._compose("config", "--format", "json")
        if res.returncode != 0:
            raise DockerError(compose_failure("docker compose config", res.stderr))
        data = json.loads(res.stdout)
        services = data.get("services", {})
        top_secrets = data.get("secrets") or {}
        env = self.compose_env()  # compose's own view: .env edits count on the next call
        result = {}
        for name, svc in services.items():
            deps = svc.get("depends_on") or {}
            labels = svc.get("labels") or {}
            if isinstance(labels, list):  # ["key=value", ...]
                pairs = [str(x).partition("=") for x in labels]
                labels = {k: v for k, _, v in pairs}
            if not isinstance(labels, dict):
                labels = {}
            entry = {
                "build": None,
                "remote_build": False,
                "config_hash": "",
                "depends_on": sorted(deps if isinstance(deps, (dict, list)) else []),
                # For services that run a registry image (see images.py).
                "image": _unescape(svc.get("image") or ""),
                "pull_policy": str(svc.get("pull_policy") or ""),
                "source": _unescape(str(labels.get("controllerd.source") or "")),
                # Services whose namespaces or volumes this one joins
                # (network_mode: service:x, volumes_from: [x]): recreating x
                # alone leaves this one attached to x's old container.
                "shares": _shared_with(svc),
            }
            build = svc.get("build")
            if isinstance(build, str):
                build = {"context": build}
            if build:
                # Everything that shapes the image besides the files: args, target, ...
                # The service-level platform picks the build platform too.
                shaping = {"build": build, "platform": svc.get("platform")}
                # Without one, compose builds for DOCKER_DEFAULT_PLATFORM.
                # Only counted when set, so unset keeps earlier records valid.
                default_platform = (env.get("DOCKER_DEFAULT_PLATFORM") or "").strip()
                # (build.platforms doesn't stop it: up --build builds the
                # default platform's image out of that list.)
                if default_platform and not svc.get("platform"):
                    shaping["default_platform"] = default_platform
                # `args: [NAME]` renders as NAME: null; compose takes the value
                # from its environment when building. Only those are added, so
                # other services' hashes (and records) stay as they were.
                unresolved = _env_args(build.get("args"))
                if unresolved:
                    shaping["env_args"] = {k: env.get(k) for k in unresolved}
                entry["config_hash"] = hashlib.sha256(json.dumps(shaping, sort_keys=True).encode()).hexdigest()[:16]
            # compose config escapes "$" as "$$" in its output, paths included.
            context = _unescape((build or {}).get("context"))
            if build and (not context or "://" in context):
                entry["remote_build"] = True  # built, but not from a local checkout
            elif context:
                extra = build.get("additional_contexts") or {}
                extra = list(extra.values() if isinstance(extra, dict) else [str(e).split("=", 1)[-1] for e in extra])
                extra = [_unescape(str(c)) for c in extra]
                entry["build"] = {
                    "context": context,
                    # dockerfile_inline: buildx writes the recipe to a temporary
                    # directory, so no Dockerfile in the context (nor its
                    # Dockerfile-specific ignore file) is used. "" says so.
                    "dockerfile": "" if build.get("dockerfile_inline") else (_unescape(build.get("dockerfile")) or "Dockerfile"),
                    "extra_contexts": [c for c in extra if c and "://" not in c and ":" not in c.split("/", 1)[0]],
                    # Remote sources (git or HTTP URLs) can't be checked or tracked.
                    "remote_contexts": [
                        str(c) for c in extra
                        if str(c).startswith("git@") or ("://" in str(c) and not str(c).startswith("docker-image://"))
                    ],
                    # "service:<name>": built from another service's image, so a build dependency.
                    "service_contexts": sorted({c[len("service:"):] for c in extra if str(c).startswith("service:")}),
                    "config_hash": entry["config_hash"],
                    # File-backed build secrets: inputs too, tracked by file metadata.
                    "secret_files": [_unescape(f) for f in _secret_files(build, top_secrets)],
                    # Environment-backed build secrets: their values can't be
                    # tracked, but the build still has to bypass the cache.
                    "secret_envs": _secret_envs(build, top_secrets),
                }
            result[name] = entry
        return result

    def build_services(self, services: Optional[Dict[str, dict]] = None) -> Dict[str, dict]:
        """Services with a local build context: name -> {context, dockerfile, extra_contexts}."""
        services = self.compose_services() if services is None else services
        return {name: s["build"] for name, s in services.items() if s.get("build")}

    def running(self) -> Dict[str, List[str]]:
        """Running services of the project: service -> its containers (every replica)."""
        return self._ps({"running"})

    def active(self, oneoff: bool = False) -> Dict[str, List[str]]:
        """Like running(), with containers in restart backoff or paused: they
        are still replicas of the service, and still hold what they joined.
        oneoff: also `docker compose run` containers (not replicas, but they
        join namespaces like the service's own)."""
        return self._ps({"running", "restarting", "paused"}, oneoff=oneoff)

    def running_with_ids(self) -> Tuple[Dict[str, List[str]], Dict[str, str]]:
        """running() and, from the same one `docker compose ps --no-trunc`,
        each container's full ID (name -> ID; "" when the row gave none).
        What runs after an `up` is checked by these IDs (Ops.after_up;
        review round 10 of 3d): a name can be taken by another container
        meanwhile, an ID can't."""
        ids: Dict[str, str] = {}
        return self._ps({"running"}, ids=ids), ids

    def _ps(self, states: set, oneoff: bool = False, ids: Optional[Dict[str, str]] = None) -> Dict[str, List[str]]:
        # One-off containers are listed only with --all.
        res = self._compose("ps", *(["--all"] if oneoff else []), *(["--no-trunc"] if ids is not None else []),
                            "--format", "json")
        if res.returncode != 0:
            raise DockerError(compose_failure("docker compose ps", res.stderr))
        result = {}
        for row in _json_lines(res.stdout):
            labels = row.get("Labels")
            if isinstance(labels, dict):
                is_oneoff = str(labels.get("com.docker.compose.oneoff", ""))
            else:  # "k=v,k=v"
                is_oneoff = next((kv.partition("=")[2] for kv in str(labels or "").split(",")
                                  if kv.startswith("com.docker.compose.oneoff=")), "")
            if not oneoff and is_oneoff.lower() == "true":
                continue
            if str(row.get("State", "")).lower() in states and row.get("Service"):
                name = row.get("Name") or row.get("Names") or ""
                result.setdefault(row["Service"], []).append(name)
                if ids is not None:
                    ids[name] = str(row.get("ID") or "")
        return {svc: sorted(names) for svc, names in result.items()}

    def images(self, containers: Sequence[str]) -> Dict[str, Tuple[str, Optional[float]]]:
        """container -> (image ID, image creation time) of what it is running."""
        containers = [c for c in containers if c]
        if not containers:
            return {}
        res = self._run(["docker", "inspect", *containers], timeout=60, cancel=self.cancel)
        if res.returncode != 0 and not res.stdout.strip():
            return {}
        images = {}
        for item in json.loads(res.stdout or "[]"):
            images[item.get("Name", "").lstrip("/")] = item.get("Image")
        ids = sorted({i for i in images.values() if i})
        if not ids:
            return {}
        res = self._run(["docker", "image", "inspect", *ids], timeout=60, cancel=self.cancel)
        created = {}
        for item in json.loads(res.stdout or "[]"):
            created[item.get("Id")] = parse_docker_time(item.get("Created", ""))
        return {name: (img, created.get(img)) for name, img in images.items() if img}

    def container_images(self, containers: Sequence[str]) -> Dict[str, str]:
        """container -> ID of the image it runs."""
        return {name: info["image"] for name, info in self.container_info(containers).items()}

    def container_images_by_id(self, ids: Sequence[str]) -> Dict[str, str]:
        """container ID -> ID of the image it runs, read by ID (review round
        10 of 3d: never by a name another container may have taken since).
        An ID no container has any more is left out (the caller treats it
        as not verified); any other failure: DockerError."""
        asked = sorted({i for i in ids if i})
        if not asked:
            return {}
        res = self._run(["docker", "inspect", "--type", "container", "--", *asked], timeout=60, cancel=self.cancel)
        try:
            items = json.loads(res.stdout or "[]")
        except (ValueError, RecursionError):
            items = None
        errors = [line for line in res.stderr.strip().splitlines() if line.strip()]
        missing = [_NO_SUCH_CONTAINER.search(line) for line in errors]
        gone = bool(errors) and all(m is not None and m.group(1) in asked for m in missing)
        if not isinstance(items, list) or (res.returncode != 0 and not gone):
            raise DockerError("docker inspect failed: " + (errors or ["?"])[-1])
        out: Dict[str, str] = {}
        for item in items:
            cid = str(item.get("Id") or "") if isinstance(item, dict) else ""
            for want in asked:
                if cid and (cid == want or cid.startswith(want)):
                    out[want] = str(item.get("Image") or "")
        return out

    def container_info(self, containers: Sequence[str]) -> Dict[str, dict]:
        """container -> {image: ID, platform: {os, architecture, variant} or {}}.
        The platform is the image manifest the container runs (reported by
        the containerd image store, where one image ID can hold several)."""
        containers = [c for c in containers if c]
        if not containers:
            return {}
        res = self._run(["docker", "inspect", "--type", "container", "--", *containers], timeout=60, cancel=self.cancel)
        if res.returncode != 0 and not res.stdout.strip():
            raise DockerError("docker inspect failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        out = {}
        for item in json.loads(res.stdout or "[]"):
            platform = ((item.get("ImageManifestDescriptor") or {}).get("platform") or {})
            host = item.get("HostConfig") or {}
            joins = [str(host.get(k) or "") for k in ("NetworkMode", "IpcMode", "PidMode")]
            joins = [j[len("container:"):] for j in joins if j.startswith("container:")]
            joins += [str(v).split(":", 1)[0] for v in host.get("VolumesFrom") or []]
            out[item.get("Name", "").lstrip("/")] = {
                "id": item.get("Id", ""),
                "image": item.get("Image", ""),
                # Containers (ID or name) whose namespaces or volumes this one
                # joined when it was created, whatever the compose file says now.
                "joins": [j for j in joins if j],
                "platform": {k: platform.get(k, "") for k in ("os", "architecture", "variant")} if platform else {},
            }
        return out

    def image_details(self, names: Sequence[str]) -> List[dict]:
        """`docker image inspect` of image IDs or references; ones that don't
        exist locally are left out. Each: id, repo_tags, repo_digests,
        created (epoch), labels, os, architecture, variant."""
        names = sorted({n for n in names if n})
        if not names:
            return []
        res = self._run(["docker", "image", "inspect", "--", *names], timeout=60, cancel=self.cancel)
        try:
            items = json.loads(res.stdout or "[]")
        except ValueError:
            items = []
        if res.returncode != 0 and not items and "no such image" not in res.stderr.lower():
            raise DockerError("docker image inspect failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        return [
            {
                "id": item.get("Id", ""),
                "repo_tags": item.get("RepoTags") or [],
                "repo_digests": item.get("RepoDigests") or [],
                "created": parse_docker_time(item.get("Created", "")),
                "labels": (item.get("Config") or {}).get("Labels") or {},
                "os": item.get("Os", ""),
                "architecture": item.get("Architecture", ""),
                "variant": item.get("Variant", ""),
            }
            for item in items
        ]

    def pull(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        # --policy always: pull_policy missing/if_not_present would skip a
        # tag that is present locally, however old.
        cmd = [*self.compose_argv(), "pull", "--policy", "always", "--", *services]
        return self._stream(cmd, services, "pull", log, cancel)

    def up_no_deps(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None,
                   scales: Optional[Dict[str, int]] = None) -> int:
        """Recreate just these services on the image their tag points at now
        (dependencies are left as they are). scales: service -> how many
        replicas run now, kept as they are (one started with `up --scale`
        would otherwise go back to the compose file's count)."""
        # --pull never: the image the tag points at locally (just pulled), not
        # a newer one a service's pull_policy (always) would fetch again.
        # Compose resolves the tag when it creates the containers; another
        # client retagging meanwhile is caught by the check afterwards.
        # (scales: at least these; _stream counts the replicas again right
        # before the binding's last re-check and the process start, and
        # passes the larger count, stage 3d.)
        cmd = [*self.compose_argv(), "up", "-d", "--no-deps", "--pull", "never",
               composeenv.NO_ORPHAN_REMOVAL, "--", *services]
        return self._stream(cmd, services, "up", log, cancel, floor=scales)

    def up_build(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        """Rebuild and recreate services and what compose starts along with
        them (depends_on; service: build contexts are built, not recreated).
        Every replica that runs (or restarts, or is paused) now of what it
        recreates (up_closure) is kept: `--scale` for each of them, counted
        right before the binding's last re-check and the process start
        (_stream; stage 3d;
        without it, Compose scales a service back to its compose-file
        count)."""
        # "--" keeps a service name from ever being read as an option.
        cmd = [*self.compose_argv(), "up", "-d", "--build", composeenv.NO_ORPHAN_REMOVAL, "--", *services]
        return self._stream(cmd, services, "up --build", log, cancel)

    def build_no_cache(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        cmd = [*self.compose_argv(), "build", "--no-cache", "--", *services]
        return self._stream(cmd, services, "build", log, cancel)

    def _stream(self, cmd: List[str], services: Sequence[str], what: str, log: procs.LogFn,
                cancel: Optional[procs.CancelToken], floor: Optional[Dict[str, int]] = None) -> int:
        """A compose pull/build/up: guarded, logged (never its environment),
        streamed. command_started: whether the compose process was actually
        started, set by procs.stream right after Popen (inside its deferred-
        signal window), where on_command_start is called too. A refusal, a
        cancel during the guard's reads or after them but before the start,
        or a failed start ran nothing; so does a refusal of before_start,
        called last, after the command's log line (a log write can block),
        the environment and an up's late read are done: only the process
        spawn follows it (stage 3c's order, restored in review round 6 of
        3d).

        An `up` (stage 3d) gets `--scale` for the replicas counted by the
        guard's late read (floor: at least these), and last_scales says
        which (the caller checks them after it; last_one_shots and
        last_one_shot_times, which of them may have exited 0 during it). The
        order: the guard (labels), the log line, env(), that late read (the
        compose config, then every container: the target check again, the
        closure, the replicas, the joiner refusal; review round 1 of 3d, so
        a replica added or a joiner started while the log line and env()
        ran is seen), with_scales (pure), then before_start (the binding's
        last re-check: the include/env-file closure, the file selection,
        the project), then the spawn. before_start's own reads separate
        the late read from the spawn: a replica added or a container
        joining one while they run isn't seen, as in the moment before
        Compose's own read (review round 6 of 3d: the binding's re-check
        stays last, so an include or env file changed during the late
        read is refused). Nothing that can block (a log write, another
        docker or compose read) sits between before_start and the spawn,
        nor in the on_start hook, which runs before procs.stream registers
        the process with the cancel token (review round 3 of 3d): the log
        line before it shows SCALE_PLACEHOLDER where --scale goes, and the
        values passed (last_scales, set once before_start passed) are
        logged by Ops once the process has ended (Ops._up_kept). No line
        runs here after procs.stream returns, so an interrupt landing then
        is still Ops' "outcome unknown"."""
        self.command_started = False
        self.last_scales = None
        self.last_one_shots = frozenset()
        self.last_one_shot_times = None
        late = self._guard(services, what, cmd, floor)
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd if late is None else _with_scale_placeholder(cmd)))
        env = self.env()
        hook = self.on_command_start

        def started() -> None:  # (nothing here may block: see above)
            self.command_started = True
            if hook is not None:
                hook()

        scales: Optional[Dict[str, int]] = None
        if late is not None:
            # The replicas and the joiners, read now: right before the
            # binding's last re-check (before_start), never after it (review
            # round 6 of 3d: 3c's re-check of the include/env-file closure,
            # the file selection and the project stays the very last step).
            # A replica added or a container joining one while before_start
            # reads, or in the moment between the spawn and Compose's own
            # read, isn't seen (docs/how-it-works.md, "Replicas, joined
            # containers and the checkout lock").
            # (It records last_one_shot_times too: one_shot_replicas.)
            scales = late()
            cmd = with_scales(cmd, scales)
        if self.before_start is not None:
            try:
                self.before_start()
            except BaseException:
                # Refused (or stopped) after the late read: nothing starts,
                # so nothing it recorded counts (one_shot_replicas).
                self.last_one_shots = frozenset()
                self.last_one_shot_times = None
                raise
        if scales is not None:
            self.last_scales = dict(scales)
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel, env=env, on_start=started)

    def own_image(self) -> Optional[str]:
        """Image ID of the container this process runs in (by its hostname)."""
        res = self._run(["docker", "inspect", "--format", "{{.Image}}", socket.gethostname()], timeout=30, cancel=self.cancel)
        image = res.stdout.strip()
        return image if res.returncode == 0 and image else None

    def launch_env(self, args: Sequence[str]) -> dict:
        """The environment of a `docker run` whose args pass variables by
        name (`-e NAME`: docker takes the value from its own environment, so
        none is on a command line): the policy's environment, plus those
        names' values from this process where the policy leaves them out
        (isolated mode). The policy's own values win (LC_ALL, the git/ssh
        defaults, as base_env() gives them), so the container gets what
        inherit mode gives it. The private names of controllerd's compose
        settings (composeenv.HELPER_SETTING_NAMES) get the values this
        Docker's target was built from, wherever they were read (environment
        or .env file)."""
        return launch_env(args, self.env(), self.target)

    def probe_env(self, args: Sequence[str], timeout: float = PROBE_TIMEOUT) -> Dict[str, str]:
        """Run a throwaway container (`docker run --rm` with args: its
        options, `--name` among them, its image and command) whose command
        prints its process environment as a JSON object on stdout, and
        return that environment. Launched as run_detached launches (the
        launch environment, in the compose directory), cancellable, bounded
        by timeout. The values are only returned: never logged, nor in an
        error (no output is quoted). DockerError when it fails, times out
        or prints anything else; the container (by name) is then removed,
        as it is when this is interrupted."""
        args = list(args)
        name = args[args.index("--name") + 1]
        # --log-driver none: the probe prints the environment (credentials
        # included) to stdout. `docker run` still receives it attached, but
        # the daemon's logging driver (json-file, journald, a remote one)
        # never records it, so no copy outlives the container.
        cmd = ["docker", "run", "--rm", "--log-driver", "none", *args]
        try:
            res = procs.run(cmd, timeout=timeout, cancel=self.cancel, env=self.launch_env(args),
                            cwd=str(self.compose_dir) if self.target is not None else None)
        except BaseException:
            self._remove(name)
            raise
        error, env = "", None
        if res.returncode == 124 and (res.stderr or "").startswith("timed out after"):
            error = f"{name} didn't finish within {timeout:g}s"
        elif res.returncode != 0:
            error = f"{name} failed (docker run exited with {res.returncode})"
        else:
            try:
                env = json.loads(res.stdout or "")
            except ValueError:
                env = None
            if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
                error, env = f"{name} printed something other than an environment", None
        if error:
            self._remove(name)
            raise DockerError(error)
        return env

    def _remove(self, name: str) -> None:
        """`docker rm -f` a container controllerd started, bounded; its
        outcome isn't reported (gone already is the usual one)."""
        self._run(["docker", "rm", "-f", name], timeout=10)

    def run_detached(self, args: Sequence[str], log: procs.LogFn) -> int:
        """`docker run -d --rm` with args (the self-update helper): logged,
        its environment made, then before_start, then the launch. As in
        _stream, before_start (the binding's last re-check) comes after the
        log line (a log write can block; review round 9), so only the
        process spawn follows it; what it raises launches nothing (and
        removes nothing: no container exists)."""
        cmd = ["docker", "run", "-d", "--rm", *args]
        log("$ " + " ".join(cmd))
        # Not cancellable (a half-made launch is worse than a finished one),
        # but bounded well inside the console's shutdown wait
        # (jobs.SHUTDOWN_WAIT), so a stalled docker can't outlive shutdown.
        name = args[list(args).index("--name") + 1] if "--name" in args else ""
        env = self.launch_env(args)
        cwd = str(self.compose_dir) if self.target is not None else None
        if self.before_start is not None:
            self.before_start()
        try:
            res = procs.run(cmd, timeout=DETACHED_TIMEOUT, env=env, cwd=cwd)
        except (KeyboardInterrupt, SystemExit):
            # Interrupted (CLI Ctrl-C/SIGTERM): the daemon may still start
            # it. It can't have built anything yet (it waits for the run
            # lock this process holds), so it is removed whatever its state.
            if name:
                self._run(["docker", "rm", "-f", name], timeout=10)
            raise
        for line in (res.stdout + res.stderr).strip().splitlines():
            log(line)
        if res.returncode != 0 and name:
            return self._reconcile_detached(name, log, res.returncode)
        return res.returncode

    def _reconcile_detached(self, name: str, log: procs.LogFn, code: int) -> int:
        """After a failed (say, timed-out) `docker run -d`: the daemon may
        still have created or started the container. Started: it runs, so
        report it as such (0). Created only: removed, so it never starts.
        Bounded as a whole by RECONCILE_TIMEOUT (with the launch, inside
        the console's shutdown wait)."""
        deadline = time.monotonic() + RECONCILE_TIMEOUT

        def left() -> float:
            # Time a command may take: stopping one that times out takes
            # up to procs.GRACE more, kept inside the deadline too.
            return deadline - time.monotonic() - procs.GRACE

        state = ""
        res = subprocess.CompletedProcess([], 1, "", "")
        while left() >= 6:  # leaves room for the removal below
            res = self._run(["docker", "inspect", "-f", "{{.State.Status}}", name], timeout=min(5.0, left() - 5))
            state = res.stdout.strip() if res.returncode == 0 else ""
            if state in ("running", "exited", "dead", "removing", "restarting", "paused"):
                log(f"{name} started after all ({state})")
                return 0
            time.sleep(1)
        if state == "created" and left() >= 1:
            # Only then: a container inspect couldn't see (slow daemon) may be
            # running a build, and killing it half-way is worse.
            gone = self._run(["docker", "rm", "-f", name], timeout=min(10.0, left()))
            if gone.returncode == 0:
                log(f"Removed {name}, created but not started")
        elif state == "created":
            log(f"{name} was created but not started; remove it: docker rm -f {name}")
        elif res.returncode != 0 and "no such" not in (res.stderr or "").lower():
            log(f"Couldn't tell whether {name} started; check `docker ps -a --filter name={name}`")
        return code
