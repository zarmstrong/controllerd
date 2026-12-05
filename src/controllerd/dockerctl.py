"""Docker and Compose queries against the live project."""

from __future__ import annotations

import json
import re
import socket
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import procs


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

    def _compose(self, *args: str, timeout: float = 180):
        return procs.run(["docker", "compose", *args], cwd=self.compose_dir, timeout=timeout)

    def build_services(self) -> Dict[str, dict]:
        """Services with a build section: name -> {context, dockerfile}."""
        res = self._compose("config", "--format", "json")
        if res.returncode != 0:
            raise DockerError("docker compose config failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        services = json.loads(res.stdout).get("services", {})
        result = {}
        for name, svc in services.items():
            build = svc.get("build")
            if not build:
                continue
            if isinstance(build, str):
                build = {"context": build}
            context = build.get("context")
            if not context or "://" in context:
                continue  # remote contexts (git URLs) are not local checkouts
            result[name] = {"context": context, "dockerfile": build.get("dockerfile") or "Dockerfile"}
        return result

    def running(self) -> Dict[str, str]:
        """Running services of the project: service -> container name."""
        res = self._compose("ps", "--format", "json")
        if res.returncode != 0:
            raise DockerError("docker compose ps failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        result = {}
        for row in _json_lines(res.stdout):
            if str(row.get("State", "")).lower() == "running" and row.get("Service"):
                result.setdefault(row["Service"], row.get("Name") or row.get("Names") or "")
        return result

    def image_created(self, containers: Sequence[str]) -> Dict[str, float]:
        """container -> creation time of the image it is running."""
        containers = [c for c in containers if c]
        if not containers:
            return {}
        res = procs.run(["docker", "inspect", *containers], timeout=60)
        if res.returncode != 0 and not res.stdout.strip():
            return {}
        images = {}
        for item in json.loads(res.stdout or "[]"):
            images[item.get("Name", "").lstrip("/")] = item.get("Image")
        ids = sorted({i for i in images.values() if i})
        if not ids:
            return {}
        res = procs.run(["docker", "image", "inspect", *ids], timeout=60)
        created = {}
        for item in json.loads(res.stdout or "[]"):
            t = parse_docker_time(item.get("Created", ""))
            if t is not None:
                created[item.get("Id")] = t
        return {name: created[img] for name, img in images.items() if img in created}

    def up_build(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        # "--" keeps a service name from ever being read as an option.
        cmd = ["docker", "compose", "up", "-d", "--build", "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

    def own_image(self) -> Optional[str]:
        """Image ID of the container this process runs in (by its hostname)."""
        res = procs.run(["docker", "inspect", "--format", "{{.Image}}", socket.gethostname()], timeout=30)
        image = res.stdout.strip()
        return image if res.returncode == 0 and image else None

    def run_detached(self, args: Sequence[str], log: procs.LogFn) -> int:
        cmd = ["docker", "run", "-d", "--rm", *args]
        log("$ " + " ".join(cmd))
        res = procs.run(cmd, timeout=120)
        for line in (res.stdout + res.stderr).strip().splitlines():
            log(line)
        return res.returncode
