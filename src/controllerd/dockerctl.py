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
from typing import Dict, List, Optional, Sequence, Tuple

from . import procs



# Every profile: a service started with --profile keeps running whatever
# profiles controllerd's own environment enables, and must stay managed.
ALL_PROFILES = ("--profile", "*")
# Seconds for `docker run -d` of the self-update helper, then at most for
# finding out what the daemon did. With procs.GRACE for stopping a timed-out
# client, all of it fits in the console's shutdown wait (jobs.SHUTDOWN_WAIT).
DETACHED_TIMEOUT = 30
RECONCILE_TIMEOUT = 20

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


class Docker:
    def __init__(self, compose_dir: Path) -> None:
        self.compose_dir = str(compose_dir)

    cancel: Optional[procs.CancelToken] = None  # set by Ops: reads stop when its job is cancelled

    def compose_env(self) -> dict:
        """The environment compose interpolates with, as compose itself reports
        it (`config --environment`): its env files (.env, COMPOSE_ENV_FILES,
        or none with COMPOSE_DISABLE_ENV_FILE) under the process environment."""
        res = self._compose("config", "--environment")
        if res.returncode != 0:
            raise DockerError("docker compose config --environment failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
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
        return procs.run(["docker", "compose", *ALL_PROFILES, *args], cwd=self.compose_dir, timeout=timeout, cancel=self.cancel)

    def compose_services(self) -> Dict[str, dict]:
        """Every service: name -> {build: {context, dockerfile, extra_contexts} | None, depends_on: [...]}."""
        res = self._compose("config", "--format", "json")
        if res.returncode != 0:
            raise DockerError("docker compose config failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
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

    def _ps(self, states: set, oneoff: bool = False) -> Dict[str, List[str]]:
        # One-off containers are listed only with --all.
        res = self._compose("ps", *(["--all"] if oneoff else []), "--format", "json")
        if res.returncode != 0:
            raise DockerError("docker compose ps failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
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
                result.setdefault(row["Service"], []).append(row.get("Name") or row.get("Names") or "")
        return {svc: sorted(names) for svc, names in result.items()}

    def images(self, containers: Sequence[str]) -> Dict[str, Tuple[str, Optional[float]]]:
        """container -> (image ID, image creation time) of what it is running."""
        containers = [c for c in containers if c]
        if not containers:
            return {}
        res = procs.run(["docker", "inspect", *containers], timeout=60, cancel=self.cancel)
        if res.returncode != 0 and not res.stdout.strip():
            return {}
        images = {}
        for item in json.loads(res.stdout or "[]"):
            images[item.get("Name", "").lstrip("/")] = item.get("Image")
        ids = sorted({i for i in images.values() if i})
        if not ids:
            return {}
        res = procs.run(["docker", "image", "inspect", *ids], timeout=60, cancel=self.cancel)
        created = {}
        for item in json.loads(res.stdout or "[]"):
            created[item.get("Id")] = parse_docker_time(item.get("Created", ""))
        return {name: (img, created.get(img)) for name, img in images.items() if img}

    def container_images(self, containers: Sequence[str]) -> Dict[str, str]:
        """container -> ID of the image it runs."""
        return {name: info["image"] for name, info in self.container_info(containers).items()}

    def container_info(self, containers: Sequence[str]) -> Dict[str, dict]:
        """container -> {image: ID, platform: {os, architecture, variant} or {}}.
        The platform is the image manifest the container runs (reported by
        the containerd image store, where one image ID can hold several)."""
        containers = [c for c in containers if c]
        if not containers:
            return {}
        res = procs.run(["docker", "inspect", "--type", "container", "--", *containers], timeout=60, cancel=self.cancel)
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
        res = procs.run(["docker", "image", "inspect", "--", *names], timeout=60, cancel=self.cancel)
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
        cmd = ["docker", "compose", *ALL_PROFILES, "pull", "--policy", "always", "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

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
        scale_args = [a for s, n in sorted((scales or {}).items()) for a in ("--scale", f"{s}={n}")]
        cmd = ["docker", "compose", *ALL_PROFILES, "up", "-d", "--no-deps", "--pull", "never", *scale_args, "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

    def up_build(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        # "--" keeps a service name from ever being read as an option.
        cmd = ["docker", "compose", *ALL_PROFILES, "up", "-d", "--build", "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

    def build_no_cache(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        cmd = ["docker", "compose", *ALL_PROFILES, "build", "--no-cache", "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

    def own_image(self) -> Optional[str]:
        """Image ID of the container this process runs in (by its hostname)."""
        res = procs.run(["docker", "inspect", "--format", "{{.Image}}", socket.gethostname()], timeout=30, cancel=self.cancel)
        image = res.stdout.strip()
        return image if res.returncode == 0 and image else None

    def run_detached(self, args: Sequence[str], log: procs.LogFn) -> int:
        cmd = ["docker", "run", "-d", "--rm", *args]
        log("$ " + " ".join(cmd))
        # Not cancellable (a half-made launch is worse than a finished one),
        # but bounded well inside the console's shutdown wait
        # (jobs.SHUTDOWN_WAIT), so a stalled docker can't outlive shutdown.
        name = args[list(args).index("--name") + 1] if "--name" in args else ""
        try:
            res = procs.run(cmd, timeout=DETACHED_TIMEOUT)
        except (KeyboardInterrupt, SystemExit):
            # Interrupted (CLI Ctrl-C/SIGTERM): the daemon may still start
            # it. It can't have built anything yet (it waits for the run
            # lock this process holds), so it is removed whatever its state.
            if name:
                procs.run(["docker", "rm", "-f", name], timeout=10)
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
            res = procs.run(["docker", "inspect", "-f", "{{.State.Status}}", name], timeout=min(5.0, left() - 5))
            state = res.stdout.strip() if res.returncode == 0 else ""
            if state in ("running", "exited", "dead", "removing", "restarting", "paused"):
                log(f"{name} started after all ({state})")
                return 0
            time.sleep(1)
        if state == "created" and left() >= 1:
            # Only then: a container inspect couldn't see (slow daemon) may be
            # running a build, and killing it half-way is worse.
            gone = procs.run(["docker", "rm", "-f", name], timeout=min(10.0, left()))
            if gone.returncode == 0:
                log(f"Removed {name}, created but not started")
        elif state == "created":
            log(f"{name} was created but not started; remove it: docker rm -f {name}")
        elif res.returncode != 0 and "no such" not in (res.stderr or "").lower():
            log(f"Couldn't tell whether {name} started; check `docker ps -a --filter name={name}`")
        return code
