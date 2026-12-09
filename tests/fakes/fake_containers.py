"""`docker inspect` items and an in-process `docker ps`/`inspect` for the
identity and proxy-trust tests (stdlib only). FakeQuery answers the calls
dockerctl.Docker.query would run, from a list of items the test may change
between calls (a recreated proxy), and records them."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple

PROJECT = "com.docker.compose.project"
SERVICE = "com.docker.compose.service"
CONFIG_HASH = "com.docker.compose.config-hash"
ONEOFF = "com.docker.compose.oneoff"
PS_FORMAT = '{{.ID}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}}'

CONSOLE_ID = "c0" * 32
CONSOLE_HOST = CONSOLE_ID[:12]
# Docker v20+ on a cgroup v2 host (overlay2 on ext4): the console's own
# mounts as /proc/self/mountinfo lists them (abridged lower/upper dirs).
MOUNTINFO = f"""\
1290 1167 0:205 / / rw,relatime master:582 - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/QX2:/var/lib/docker/overlay2/l/7HD,upperdir=/var/lib/docker/overlay2/9f1/diff,workdir=/var/lib/docker/overlay2/9f1/work
1291 1290 0:208 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw
1292 1290 0:209 / /dev rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755,inode64
1293 1292 0:210 / /dev/pts rw,nosuid,noexec,relatime - devpts devpts rw,gid=5,mode=620,ptmxmode=666
1294 1290 0:211 / /sys ro,nosuid,nodev,noexec,relatime - sysfs sysfs ro
1295 1294 0:30 / /sys/fs/cgroup ro,nosuid,nodev,noexec,relatime - cgroup2 cgroup rw,nsdelegate,memory_recursiveprot
1296 1292 0:207 / /dev/mqueue rw,nosuid,nodev,noexec,relatime - mqueue mqueue rw
1297 1292 0:212 / /dev/shm rw,nosuid,nodev,noexec,relatime - tmpfs shm rw,size=65536k,inode64
1298 1290 259:2 /var/lib/docker/containers/{CONSOLE_ID}/resolv.conf /etc/resolv.conf rw,relatime - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
1299 1290 259:2 /var/lib/docker/containers/{CONSOLE_ID}/hostname /etc/hostname rw,relatime - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
1300 1290 259:2 /var/lib/docker/containers/{CONSOLE_ID}/hosts /etc/hosts rw,relatime - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
1301 1290 259:2 /opt /opt rw,relatime - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
1302 1290 0:26 /docker.sock /run/docker.sock rw,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,size=3264524k,mode=755,inode64
1303 1290 259:2 /root/.ssh /root/.ssh ro,relatime - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
1304 1290 259:2 /usr/bin/docker-init /sbin/docker-init ro,relatime - ext4 /dev/nvme0n1p2 rw,errors=remount-ro
1168 1291 0:208 /bus /proc/bus ro,nosuid,nodev,noexec,relatime - proc proc rw
1169 1291 0:209 /null /proc/kcore rw,nosuid - tmpfs tmpfs rw,size=65536k,mode=755,inode64
"""

DEFAULT_NET = "zachs_stack_default"
NET_IDS = {DEFAULT_NET: "n1" * 32, "edge": "n2" * 32, "media": "n3" * 32}


def realpath(path: str) -> str:
    """The console image's (Debian) /var/run -> /run link."""
    return "/run" + path[len("/var/run"):] if path.startswith("/var/run/") else path


def local(**changes):
    """identity.Local for the console of MOUNTINFO."""
    from controllerd import identity

    fields = dict(runtime_ids=frozenset({CONSOLE_ID}), hostname=CONSOLE_HOST,
                  mount_points=identity.mount_points(MOUNTINFO), addresses=frozenset({"172.18.0.2"}),
                  in_container=True, realpath=realpath)
    fields.update(changes)
    return identity.Local(**fields)


def container(cid: str, name: str, *, project: str = "", service: str = "", config_hash: bool = True,
              oneoff: bool = False, running: bool = True, status: Optional[str] = None,
              hostname: Optional[str] = None, networks: Optional[Dict[str, str]] = None,
              network_ids: Optional[Dict[str, str]] = None, mounts: Sequence[Tuple[str, str, str]] = (),
              image: str = "sha256:" + "a1" * 32, image_tag: str = "controllerd:local",
              ipv6: Optional[Dict[str, str]] = None, extra_labels: Optional[dict] = None) -> dict:
    labels = dict(extra_labels or {})
    if project:
        labels[PROJECT] = project
    if service:
        labels[SERVICE] = service
    if config_hash and (project or service):
        labels[CONFIG_HASH] = "f" * 64
        labels[ONEOFF] = "True" if oneoff else "False"
    ids = dict(NET_IDS, **(network_ids or {}))
    return {
        "Id": cid,
        "Name": "/" + name,
        "Image": image,
        "State": {"Status": status or ("running" if running else "exited"), "Running": running,
                  "Paused": False, "Restarting": False},
        "Config": {"Hostname": hostname if hostname is not None else cid[:12], "Image": image_tag,
                   "Labels": labels},
        "Mounts": [{"Type": t, "Source": s, "Destination": d} for t, s, d in mounts],
        "NetworkSettings": {"Networks": {
            net: {"NetworkID": ids.get(net, "n9" * 32), "IPAddress": ip,
                  "GlobalIPv6Address": (ipv6 or {}).get(net, "")}
            for net, ip in (networks or {}).items()}},
    }


CONSOLE_MOUNTS = (("bind", "/var/run/docker.sock", "/var/run/docker.sock"), ("bind", "/opt", "/opt"),
                  ("bind", "/root/.ssh", "/root/.ssh"))


def console(**kw) -> dict:
    fields = dict(project="zachs_stack", service="controllerd", networks={DEFAULT_NET: "172.18.0.2"},
                  mounts=CONSOLE_MOUNTS)
    fields.update(kw)
    return container(CONSOLE_ID, "controllerd", **fields)


def proxy(cid: str = "p1" * 32, ip: str = "172.18.0.5", **kw) -> dict:
    fields = dict(project="zachs_stack", service="haproxy_server", image_tag="haproxy_server:local",
                  networks={DEFAULT_NET: ip, "edge": "10.20.0.3", "media": "10.30.0.3"})
    fields.update(kw)
    return container(cid, "haproxy_server", **fields)


class FakeQuery:
    """Docker.query in-process: `ps --no-trunc --filter label=... --format
    PS_FORMAT` (running items only) and `inspect --type container -- refs`.
    calls: every argv. gate: a threading.Event each call waits for first.
    fail: {"ps"|"inspect": (code, stderr)}."""

    def __init__(self, items: List[dict]) -> None:
        self.items = items
        self.calls: List[List[str]] = []
        self.gate: Optional[threading.Event] = None
        self.fail: Dict[str, Tuple[int, str]] = {}
        self.delay = 0.0
        self.lock = threading.Lock()
        self.timeouts: List[float] = []

    def ps_count(self) -> int:
        return sum(1 for c in self.calls if c[0] == "ps")

    def __call__(self, args, timeout=None, cancel=None, grace=None):
        args = list(args)
        with self.lock:
            self.calls.append(args)
            self.timeouts.append(timeout)
        if self.gate is not None:
            assert self.gate.wait(30), "the test never opened the gate"
        if self.delay:
            time.sleep(self.delay)
        if args[0] in self.fail:
            code, err = self.fail[args[0]]
            return subprocess.CompletedProcess(["docker", *args], code, "", err)
        if args[0] == "ps":
            assert args[1] == "--no-trunc" and args[-2] == "--format" and args[-1] == PS_FORMAT, args
            filters = [args[i + 1][len("label="):] for i in range(len(args) - 1) if args[i] == "--filter"]
            out = []
            for it in self.items:
                labels = it["Config"]["Labels"]
                if not it["State"]["Running"]:
                    continue
                if all(k in labels and (not eq or labels[k] == v)
                       for k, eq, v in (f.partition("=") for f in filters)):
                    out.append(f"{it['Id']} {labels.get(PROJECT, '')} {labels.get(SERVICE, '')}")
            return subprocess.CompletedProcess(["docker", *args], 0, "".join(line + "\n" for line in out), "")
        if args[0] == "inspect":
            assert args[1:4] == ["--type", "container", "--"], args
            refs = args[4:]
            found, errors = [], []
            for ref in refs:
                match = [it for it in self.items if it["Id"] == ref or it["Name"].lstrip("/") == ref]
                if match:
                    found.append(match[0])
                else:
                    errors.append(f"Error: No such container: {ref}")
            return subprocess.CompletedProcess(["docker", *args], 1 if errors else 0, json.dumps(found),
                                               "\n".join(errors))
        raise AssertionError(f"not a read-only query: {args}")
