"""Where the synthetic owner fixture lives, and the run's unique names."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Tuple

# Every resource the harness creates carries this label (value: the run id).
RUN_LABEL = "controllerd.qualification.run"
PROJECT_LABEL = "com.docker.compose.project"
# Owner-fixed names the revision's own files use (compose.yaml, ops.py).
CONSOLE_CONTAINER = "controllerd"
CONSOLE_IMAGE = "controllerd:local"
HELPER_PREFIX = "controllerd-self-update-"


@dataclass(frozen=True)
class Layout:
    """The owner's real paths (the VM is disposable), plus the harness's own.

    opt/docker            top-level compose project (like /opt/docker)
    opt/controllerd       the revision under test, a git checkout with an origin
    opt/qapp, opt/qproxy  source-built fixture services, git checkouts
    opt/qual-remotes      their bare origins (under /opt: the console fetches
                          them from inside its container, which mounts /opt)
    work                  the harness's clones for pushing new commits
    """

    opt: Path = Path("/opt")
    root_ssh: Path = Path("/root/.ssh")
    work: Path = Path("/srv/qual-work")

    @property
    def compose_dir(self) -> Path:
        return self.opt / "docker"

    @property
    def console(self) -> Path:
        return self.opt / "controllerd"

    @property
    def data(self) -> Path:
        return self.console / "data"

    @property
    def remotes(self) -> Path:
        return self.opt / "qual-remotes"

    def repo(self, name: str) -> Path:
        return self.opt / name

    def remote(self, name: str) -> Path:
        return self.remotes / f"{name}.git"

    def clone(self, name: str) -> Path:
        return self.work / name

    def must_not_exist(self) -> Tuple[Path, ...]:
        """Paths a fresh VM doesn't have; any of them existing means this is
        not the disposable host the run expects (or a run already happened)."""
        return (self.compose_dir, self.console, self.repo("qapp"), self.repo("qproxy"), self.remotes, self.work)


_RUN_ID = re.compile(r"^[a-z0-9][a-z0-9-]{2,40}$")


def make_run_id(env: Mapping[str, str]) -> str:
    """Unique per run: the GitHub run id and attempt when present (digits
    only), always with random hex, so two runs never share a name."""
    rid, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
    suffix = secrets.token_hex(3)
    if rid.isdigit() and attempt.isdigit():
        run_id = f"{rid}-{attempt}-{suffix}"
    else:
        run_id = f"local-{secrets.token_hex(4)}-{suffix}"
    assert _RUN_ID.match(run_id), run_id
    return run_id


def project_name(run_id: str) -> str:
    """The fixture's Compose project (lowercase, digits, dashes: valid for compose)."""
    return f"qual-{run_id}"


def placeholders(run_id: str, proxy_port: int) -> Dict[str, str]:
    return {
        "@@RUN_ID@@": run_id,
        "@@PROJECT@@": project_name(run_id),
        "@@PROXY_PORT@@": str(int(proxy_port)),
    }


def free_loopback_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
