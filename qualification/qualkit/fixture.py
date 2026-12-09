"""The synthetic owner fixture: templates under qualification/fixtures/owner,
rendered with the run's names and set up at the owner's real paths (the
host is disposable; the guard has checked that)."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Callable, Dict, List, Tuple

from .context import Context
from .errors import ScenarioFailed
from .layout import CONSOLE_CONTAINER, CONSOLE_IMAGE, Layout, placeholders

FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "owner"
_PLACEHOLDER = re.compile(r"@@[A-Z_]+@@")

# Single files: template -> (destination, mode). The console's compose.yaml
# is deliberately absent: the stack includes the revision's own file as is.
FILES: Tuple[Tuple[str, Callable[[Layout], Path], int], ...] = (
    ("docker/docker-compose.yml", lambda lay: lay.compose_dir / "docker-compose.yml", 0o644),
    ("docker/tfd.yml", lambda lay: lay.compose_dir / "tfd.yml", 0o644),
    ("docker/env", lambda lay: lay.compose_dir / ".env", 0o600),
    ("controllerd/env", lambda lay: lay.console / ".env", 0o600),
)
# Source-built fixture services: the template directory becomes the first
# commit of a git repo with a bare origin, cloned to /opt/<name>.
REPOS = ("qapp", "qproxy")
# Services of the top-level file brought up with `up -d --build` (qtfd is
# started directly from tfd.yml, the console by build.sh).
TOP_LEVEL_SERVICES = ("qproxy", "qapp", "qjob")
ENV_TEMPLATES = ("docker/env", "controllerd/env")


def render_text(text: str, values: Dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace(key, value)
    left = sorted(set(_PLACEHOLDER.findall(text)))
    if left:
        raise ValueError(f"unknown placeholders: {', '.join(left)}")
    return text


def render_all(run_id: str, proxy_port: int, root: Path = FIXTURE_ROOT) -> Dict[str, str]:
    """Every template, rendered: relative path -> text."""
    values = placeholders(run_id, proxy_port)
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            out[path.relative_to(root).as_posix()] = render_text(path.read_text(), values)
    return out


# Keys of the rendered .env files whose values are words, not secrets:
# redacting "inherit" would also mangle every line that mentions the setting.
PUBLIC_KEYS = ("CONTROLLERD_COMPOSE_ENV_MODE",)


def env_values(rendered: Dict[str, str]) -> List[str]:
    """The values of the rendered .env files (redacted from every output)."""
    values = []
    for name in ENV_TEMPLATES:
        for line in rendered[name].splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                if key.strip() not in PUBLIC_KEYS:
                    values.append(value.strip())
    return [v for v in values if v]


def _write(path: Path, text: str, mode: int) -> None:
    """Create a new file (never overwrite) with exactly this mode."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "w") as fh:
        os.fchmod(fh.fileno(), mode)
        fh.write(text)


def _mkdir(path: Path, mode: int = 0o755) -> None:
    path.mkdir(parents=True, exist_ok=False)
    os.chmod(path, mode)


def setup(ctx: Context) -> str:
    """Build the owner-shaped stack and wait until it serves. Returns a short detail."""
    lay = ctx.layout
    rendered = render_all(ctx.run_id, ctx.proxy_port)
    ctx.redact.add_all(env_values(rendered))

    # root's SSH directory, mounted read-only into the console (empty here).
    if not os.path.lexists(lay.root_ssh):
        _mkdir(lay.root_ssh, 0o700)
    _mkdir(lay.remotes)
    _mkdir(lay.work, 0o700)

    # The revision under test: a bare origin holding the commit as main, the
    # checkout the console runs from, and a work clone to push updates with.
    console_remote = lay.remote("controllerd")
    ctx.must(ctx.git("init", "--quiet", "--bare", "-b", "main", str(console_remote)), "git init (console origin)")
    ctx.must(ctx.git("-C", str(ctx.source), "push", "--quiet", "--no-verify", str(console_remote),
                     f"{ctx.sha}:refs/heads/main", timeout=300), "pushing the revision to its origin")
    ctx.must(ctx.git("clone", "--quiet", str(console_remote), str(lay.console), timeout=300), "cloning /opt/controllerd")
    ctx.must(ctx.git("clone", "--quiet", str(console_remote), str(lay.clone("controllerd")), timeout=300),
             "cloning the console's work clone")
    if ctx.head(lay.console) != ctx.sha:
        raise ScenarioFailed("/opt/controllerd is not at the revision under test")
    # The owner's data directory: root-owned, 0700, empty.
    lay.data.mkdir(mode=0o700)
    os.chmod(lay.data, 0o700)

    for name in REPOS:
        work = lay.clone(name)
        _mkdir(work, 0o700)
        for rel, text in rendered.items():
            if rel.startswith(name + "/"):
                target = work / rel[len(name) + 1:]
                target.parent.mkdir(parents=True, exist_ok=True)
                _write(target, text, 0o644)
        ctx.must(ctx.git("-C", str(work), "init", "--quiet", "-b", "main"), f"git init {name}")
        ctx.must(ctx.git("-C", str(work), "add", "-A"), f"git add {name}")
        ctx.must(ctx.git("-C", str(work), "commit", "--quiet", "-m", f"{name}: initial fixture"), f"git commit {name}")
        ctx.must(ctx.git("init", "--quiet", "--bare", "-b", "main", str(lay.remote(name))), f"git init {name} origin")
        ctx.must(ctx.git("-C", str(work), "remote", "add", "origin", str(lay.remote(name))), f"git remote add {name}")
        ctx.must(ctx.git("-C", str(work), "push", "--quiet", "origin", "main"), f"git push {name}")
        ctx.must(ctx.git("clone", "--quiet", str(lay.remote(name)), str(lay.repo(name))), f"cloning /opt/{name}")

    _mkdir(lay.compose_dir)
    for template, dest, mode in FILES:
        _write(dest(lay), rendered[template], mode)

    # The stack: top-level services, then the directly started tfd.yml
    # service (its labels name tfd.yml), then the console exactly as
    # /opt/controllerd/build.sh brings it up.
    ctx.must(ctx.compose("up", "-d", "--build", "--", *TOP_LEVEL_SERVICES, timeout=1200), "docker compose up (top-level services)")
    ctx.must(ctx.runner.run(
        ["docker", "compose", "-f", str(lay.compose_dir / "tfd.yml"), "-p", ctx.project, "up", "-d"],
        timeout=300, cwd=str(lay.compose_dir),
    ), "docker compose -f tfd.yml up")
    ctx.must(ctx.runner.run(["bash", str(lay.console / "build.sh")], timeout=1500, cwd=str(lay.console)),
             "/opt/controllerd/build.sh")
    note_console_image(ctx)
    wait_healthy(ctx, timeout=300)
    wait_exited(ctx, "qjob", timeout=120)
    return f"project {ctx.project}: console, qproxy, qapp, qjob (exited), qtfd (started from tfd.yml)"


def note_console_image(ctx: Context) -> None:
    """Record the image now tagged controllerd:local (built without a run
    label) for the teardown: every console image the run sees is recorded,
    so one superseded later (by an update or the self-update) is still
    removed and checked."""
    info = ctx.inspect(CONSOLE_IMAGE, "image") or {}
    if info.get("Id"):
        ctx.note_image(info["Id"])


def wait_healthy(ctx: Context, timeout: float, not_id: str = "") -> dict:
    """Until the console container (other than not_id) is running and healthy."""
    end = time.monotonic() + timeout
    last = "not created"
    while True:
        info = ctx.inspect(CONSOLE_CONTAINER)
        if info and info.get("Id") != not_id:
            st = info.get("State") or {}
            health = (st.get("Health") or {}).get("Status", "")
            last = f"{st.get('Status')}/{health or 'no health'}"
            if st.get("Running") and health == "healthy":
                return info
        if time.monotonic() >= end:
            raise ScenarioFailed(f"the console did not become healthy in {int(timeout)}s (last: {last})")
        ctx.deadline.sleep(3)


def wait_exited(ctx: Context, service: str, timeout: float) -> dict:
    end = time.monotonic() + timeout
    while True:
        info = ctx.service_container(service)
        st = info.get("State") or {}
        if st.get("Status") == "exited":
            if st.get("ExitCode") != 0:
                raise ScenarioFailed(f"{service} exited with {st.get('ExitCode')}")
            return info
        if time.monotonic() >= end:
            raise ScenarioFailed(f"{service} did not exit in {int(timeout)}s ({st.get('Status')})")
        ctx.deadline.sleep(2)


def push_change(ctx: Context, name: str, rel: str, text: str, message: str, append: bool = False) -> str:
    """Commit a change in the work clone of `name` and push it to its origin.
    Returns the new commit."""
    work = ctx.layout.clone(name)
    target = work / rel
    if append:
        with open(target, "a") as fh:
            fh.write(text)
    else:
        target.write_text(text)
    ctx.must(ctx.git("-C", str(work), "add", "--", rel), f"git add in {name}")
    ctx.must(ctx.git("-C", str(work), "commit", "--quiet", "-m", message), f"git commit in {name}")
    ctx.must(ctx.git("-C", str(work), "push", "--quiet", "origin", "HEAD:refs/heads/main"), f"git push in {name}")
    return ctx.head(work)
