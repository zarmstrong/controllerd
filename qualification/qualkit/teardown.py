"""Scoped teardown. Removes only what this run made: the fixture project
(`docker compose down -v --remove-orphans`), then containers, networks,
volumes and images carrying the project or run label, the console's
self-update helpers (recorded, or by name and new since the run started)
and the images it recorded, never anything that existed before the run. There is no prune of any kind here, and there must never be: the
daemon may hold resources this run knows nothing about."""

from __future__ import annotations

import os
from typing import Dict, List, Set, Tuple

from .context import Context
from .errors import CommandTimeout, DeadlineExceeded
from .layout import HELPER_PREFIX, PROJECT_LABEL, RUN_LABEL

KINDS = ("container", "network", "volume", "image")


def _list_argv(kind: str, label: str = "") -> List[str]:
    flt = ["--filter", f"label={label}"] if label else []
    return {
        "container": ["docker", "ps", "-aq", "--no-trunc", *flt],
        "network": ["docker", "network", "ls", "-q", "--no-trunc", *flt],
        "volume": ["docker", "volume", "ls", "-q", *flt],
        "image": ["docker", "image", "ls", "-aq", "--no-trunc", *flt],
    }[kind]


def _ids(ctx: Context, kind: str, label: str = "") -> Set[str]:
    res = ctx.runner.run(_list_argv(kind, label), timeout=60, quiet=True)
    if not res.ok:
        raise RuntimeError(f"listing {kind}s failed: {res.tail(ctx.redact, 1)}")
    return {line.strip() for line in res.out.splitlines() if line.strip()}


def snapshot(ctx: Context) -> Dict[str, Set[str]]:
    """Every resource ID on the daemon before the run (read-only)."""
    return {kind: _ids(ctx, kind) for kind in KINDS}


def labels(ctx: Context) -> Tuple[str, str]:
    return f"{PROJECT_LABEL}={ctx.project}", f"{RUN_LABEL}={ctx.run_id}"


def owned(ctx: Context, kind: str) -> Set[str]:
    """This run's resources of a kind: labelled with its project or run id
    (containers also: self-update helpers by name, see helper_ids), minus
    anything that existed before it."""
    found: Set[str] = set()
    for label in labels(ctx):
        found |= _ids(ctx, kind, label)
    if kind == "container":
        found |= helper_ids(ctx)
    return found - ctx.preexisting.get(kind, set())


def helper_ids(ctx: Context) -> Set[str]:
    """Self-update helpers (controllerd-self-update-*) the console under test
    started: the ones the run recorded, and any by that name that did not
    exist before the run (the guard refuses a host that already has one, so
    a new one can only come from this run's console, even if the scenario
    that triggered it failed before recording it)."""
    res = ctx.runner.run(["docker", "ps", "-aq", "--no-trunc", "--filter", f"name={HELPER_PREFIX}"], timeout=60, quiet=True)
    if not res.ok:
        raise RuntimeError(f"listing helper containers failed: {res.tail(ctx.redact, 1)}")
    found = {line.strip() for line in res.out.splitlines() if line.strip()}
    for name in ctx.helpers:
        info = ctx.inspect(name)
        if info and info.get("Id"):
            found.add(info["Id"])
    return found


def teardown(ctx: Context) -> List[str]:
    """Remove this run's resources. Every step runs even if one before it
    failed. Returns the problems met (empty = clean)."""
    problems: List[str] = []

    def step(what, fn):
        try:
            fn()
        except (CommandTimeout, DeadlineExceeded, RuntimeError, OSError) as exc:
            problems.append(f"{what}: {ctx.redact(str(exc))}")

    def compose_down():
        # Run from /opt/docker when the fixture got that far (compose reads
        # the includes), else from / by project name alone (labels).
        cwd = str(ctx.layout.compose_dir) if os.path.isfile(ctx.layout.compose_dir / "docker-compose.yml") else "/"
        res = ctx.runner.run(
            ["docker", "compose", "-p", ctx.project, "down", "-v", "--remove-orphans", "--timeout", "20"],
            timeout=240, cwd=cwd,
        )
        if not res.ok:
            problems.append(f"compose down: exit {res.code}: {res.tail(ctx.redact, 2)}")

    def remove(kind: str, argv_head: List[str]):
        def fn():
            ids = sorted(owned(ctx, kind))
            if kind == "image":
                ids += [i for i in ctx.images if i not in ctx.preexisting.get("image", set()) and i not in ids]
            if not ids:
                return
            res = ctx.runner.run([*argv_head, *sorted(set(ids))], timeout=180)
            if not res.ok and kind != "image":  # an image already gone with its tag is fine
                problems.append(f"removing {kind}s: exit {res.code}: {res.tail(ctx.redact, 2)}")
        return fn

    step("compose down", compose_down)
    step("containers", remove("container", ["docker", "rm", "-f", "-v"]))
    step("networks", remove("network", ["docker", "network", "rm"]))
    step("volumes", remove("volume", ["docker", "volume", "rm", "-f"]))
    step("images", remove("image", ["docker", "image", "rm", "-f"]))
    return problems


def verify_scope(ctx: Context) -> Tuple[bool, str]:
    """After teardown: nothing of this run is left (containers, networks,
    volumes and images by label, recorded helpers), and everything that
    existed before the run still does."""
    left, missing = [], []
    for kind in KINDS:
        mine = owned(ctx, kind)
        if mine:
            left.append(f"{len(mine)} {kind}(s)")
        if ctx.preexisting.get(kind):
            now = _ids(ctx, kind)
            gone = ctx.preexisting[kind] - now
            if gone:
                missing.append(f"{len(gone)} pre-existing {kind}(s)")
    if left or missing:
        return False, "; ".join(
            ([f"left behind: {', '.join(left)}"] if left else [])
            + ([f"removed although they predate the run: {', '.join(missing)}"] if missing else [])
        )
    return True, "no container, network, volume or image of the run remains; every pre-existing resource is still there"
