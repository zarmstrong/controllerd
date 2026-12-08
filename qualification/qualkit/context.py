"""State shared by the fixture, the scenarios and the teardown of one run."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set

from .errors import ScenarioFailed
from .layout import PROJECT_LABEL, Layout, project_name
from .runner import Deadline, Redactor, Result

GIT_IDENTITY = ("-c", "user.name=controllerd qualification", "-c", "user.email=qualification@controllerd.invalid")


@dataclass
class Context:
    layout: Layout
    runner: object  # runner.Runner, or a test fake with the same run()
    redact: Redactor
    deadline: Deadline
    source: Path
    sha: str
    run_id: str
    proxy_port: int
    # Shared between scenarios (never written to the results as such).
    state: Dict[str, object] = field(default_factory=dict)
    # Resource IDs per kind ("container", "network", "volume", "image") that
    # existed before the run: never removed, and checked to still exist.
    preexisting: Dict[str, Set[str]] = field(default_factory=dict)
    # What the run created beyond its labels: helper container names the
    # console under test started, image IDs it recorded.
    helpers: List[str] = field(default_factory=list)
    images: List[str] = field(default_factory=list)
    # Facts for the results file (image IDs, versions); redacted on output.
    facts: Dict[str, object] = field(default_factory=dict)

    @property
    def project(self) -> str:
        return project_name(self.run_id)

    # -- commands -----------------------------------------------------------
    def docker(self, *args: str, timeout: float = 60, input: Optional[str] = None, quiet: bool = False) -> Result:
        return self.runner.run(["docker", *args], timeout=timeout, input=input, quiet=quiet)

    def compose(self, *args: str, timeout: float = 300, input: Optional[str] = None) -> Result:
        """docker compose in /opt/docker, the way the owner (and build.sh) runs it."""
        return self.runner.run(["docker", "compose", *args], timeout=timeout, input=input, cwd=str(self.layout.compose_dir))

    def git(self, *args: str, timeout: float = 120, quiet: bool = True) -> Result:
        return self.runner.run(["git", "-c", "safe.directory=*", *GIT_IDENTITY, *args], timeout=timeout, quiet=quiet)

    def must(self, res: Result, what: str) -> Result:
        if not res.ok:
            raise ScenarioFailed(f"{what} failed (exit {res.code}): {res.tail(self.redact, 4)}")
        return res

    def head(self, repo: Path) -> str:
        return self.must(self.git("-C", str(repo), "rev-parse", "HEAD"), f"git rev-parse in {repo}").out.strip()

    # -- docker queries -------------------------------------------------------
    def inspect(self, ref: str, kind: str = "container") -> Optional[dict]:
        res = self.docker(kind, "inspect", "--", ref, quiet=True)
        if not res.ok:
            return None
        try:
            items = json.loads(res.out or "[]")
        except ValueError:
            return None
        return items[0] if items else None

    def service_containers(self, service: str) -> List[str]:
        """Container IDs of a fixture service (any state), by its compose labels."""
        res = self.docker(
            "ps", "-aq", "--no-trunc",
            "--filter", f"label={PROJECT_LABEL}={self.project}",
            "--filter", f"label=com.docker.compose.service={service}",
            quiet=True,
        )
        self.must(res, f"listing {service} containers")
        return [line for line in res.out.split() if line]

    def service_container(self, service: str) -> dict:
        ids = self.service_containers(service)
        if len(ids) != 1:
            raise ScenarioFailed(f"expected one {service} container, found {len(ids)}")
        info = self.inspect(ids[0])
        if not info:
            raise ScenarioFailed(f"cannot inspect the {service} container")
        return info

    def container_ip(self, info: dict, network: str) -> str:
        nets = ((info.get("NetworkSettings") or {}).get("Networks") or {})
        ip = (nets.get(network) or {}).get("IPAddress") or ""
        if not ip:
            raise ScenarioFailed(f"{info.get('Name', '?')} has no address on {network}")
        return ip

    def default_network(self) -> str:
        return f"{self.project}_default"

    def note_image(self, image_id: str) -> None:
        if image_id and image_id not in self.images:
            self.images.append(image_id)
