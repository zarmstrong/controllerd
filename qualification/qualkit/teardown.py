"""Scoped teardown. Removes only what this run made, never anything that
existed before the run, in this order:

1. kill the run's console and any running self-update helper, so nothing
   exec'd in them keeps changing the stack;
2. remove the run's containers (project or run label, and the helpers) with
   their anonymous volumes (`rm -v` never takes a named one);
3. `docker compose down --remove-orphans` for the fixture project, without
   -v: that would also take a pre-existing named volume compose reused;
4. remove the networks, volumes and images carrying the project or run
   label, the images the run recorded, and the image tagged
   controllerd:local if the run created it (it carries no run label).

There is no prune of any kind here, and there must never be: the daemon may
hold resources this run knows nothing about.

Residual window: killing a client does not cancel a create request Docker
already accepted, and no API tells when such requests have finished. The
teardown waits SETTLE_SECONDS and sweeps again if anything of the run
appeared; a request still pending after that could land after the scope
check. On a GitHub-hosted runner the VM is discarded after the job."""

from __future__ import annotations

import os
import time
from typing import Dict, List, Set, Tuple

from .context import Context
from .errors import CommandTimeout, DeadlineExceeded
from .layout import CONSOLE_IMAGE, HELPER_PREFIX, PROJECT_LABEL, RUN_LABEL

KINDS = ("container", "network", "volume", "image")
CONSOLE_SERVICE = "controllerd"  # its compose service name in compose.yaml
SETTLE_SECONDS = 5.0  # for requests the daemon accepted before their client was killed
RUN_TAGS = (CONSOLE_IMAGE,)  # controllerd:local, built by build.sh and the self-update helper


def _list_argv(kind: str, label: str = "", running: bool = False, extra: str = "") -> List[str]:
    flt = ["--filter", f"label={label}"] if label else []
    if extra:
        flt += ["--filter", f"label={extra}"]
    return {
        "container": ["docker", "ps", "-q" if running else "-aq", "--no-trunc", *flt],
        "network": ["docker", "network", "ls", "-q", "--no-trunc", *flt],
        "volume": ["docker", "volume", "ls", "-q", *flt],
        "image": ["docker", "image", "ls", "-aq", "--no-trunc", *flt],
    }[kind]


def _ids(ctx: Context, kind: str, label: str = "", running: bool = False, extra: str = "") -> Set[str]:
    res = ctx.runner.run(_list_argv(kind, label, running, extra), timeout=60, quiet=True)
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


def fixed_tag_ids(ctx: Context) -> Set[str]:
    """IDs of the run's fixed tags (controllerd:local) when the run made them."""
    found = set()
    for tag in RUN_TAGS:
        res = ctx.runner.run(["docker", "image", "inspect", "--format", "{{.Id}}", "--", tag], timeout=60, quiet=True)
        if not res.ok:
            if "no such image" in (res.err + res.out).lower():
                continue
            # Not "absent": unknown. The teardown reports it as a problem and
            # the scope check fails, instead of passing over an image.
            raise RuntimeError(f"cannot inspect {tag}: {res.tail(ctx.redact, 1)}")
        image_id = res.out.strip()
        if image_id and image_id not in ctx.preexisting.get("image", set()):
            found.add(image_id)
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
            ["docker", "compose", "-p", ctx.project, "down", "--remove-orphans", "--timeout", "20"],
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

    def kill_console():
        # First: commands exec'd into the console (an update still building
        # after its client timed out or was interrupted) die with it, and so
        # does a running self-update helper, so neither can recreate anything
        # while the rest of the teardown runs.
        running = _ids(ctx, "container", f"{PROJECT_LABEL}={ctx.project}", running=True,
                       extra=f"com.docker.compose.service={CONSOLE_SERVICE}")
        res = ctx.runner.run(["docker", "ps", "-q", "--no-trunc", "--filter", f"name={HELPER_PREFIX}"],
                             timeout=60, quiet=True)
        if res.ok:
            running |= {line.strip() for line in res.out.splitlines() if line.strip()}
        ids = sorted(running - ctx.preexisting.get("container", set()))
        if ids:
            res = ctx.runner.run(["docker", "kill", *ids], timeout=60)
            if not res.ok:
                problems.append(f"killing the console: exit {res.code}: {res.tail(ctx.redact, 2)}")

    def fixed_tags():
        # Images the run builds under fixed, unlabelled tags (the revision's
        # compose.yaml is used unmodified): recorded here, so they are removed
        # and checked even when the run failed before a scenario recorded
        # them (console never healthy, a self-update that failed half-way).
        # After the kills: a helper can't tag another one meanwhile.
        for image_id in fixed_tag_ids(ctx):
            ctx.note_image(image_id)

    def untag_fixed():
        # The guard refused a host where these tags existed, so after the run
        # none may remain. One can still point at a pre-existing image (a
        # cached build reusing its ID), which the removals above keep: drop
        # just the tag when the image has others, else report it.
        for tag in RUN_TAGS:
            info = ctx.inspect(tag, "image")
            if not info:
                continue
            if len(info.get("RepoTags") or []) > 1:
                res = ctx.runner.run(["docker", "image", "rm", "--no-prune", tag], timeout=60)
                if not res.ok:
                    problems.append(f"untagging {tag}: exit {res.code}: {res.tail(ctx.redact, 1)}")
            else:
                problems.append(f"{tag} still names {str(info.get('Id'))[:19]}, an image that predates the run "
                                "(left in place)")

    def removals():
        step("fixed tags", fixed_tags)
        # Containers before compose down, with their anonymous volumes (rm -v
        # never takes a named one). compose down then runs WITHOUT -v: it would
        # remove every named volume the project declares, including one that
        # existed before the run and that compose merely reused by name; named
        # volumes go through the scoped, snapshot-aware removal below instead.
        step("containers", remove("container", ["docker", "rm", "-f", "-v"]))
        step("compose down", compose_down)
        step("networks", remove("network", ["docker", "network", "rm"]))
        step("volumes", remove("volume", ["docker", "volume", "rm", "-f"]))
        # --no-prune: an untagged parent (a legacy-builder chain) that
        # predates the run must never go with a run image.
        step("images", remove("image", ["docker", "image", "rm", "-f", "--no-prune"]))
        step("fixed tags left", untag_fixed)

    step("console", kill_console)
    removals()
    # Killing a client doesn't cancel a request the daemon already accepted
    # (a container still being created when compose or the helper died): let
    # such requests land, then sweep again if anything of the run appeared.
    if SETTLE_SECONDS:
        time.sleep(SETTLE_SECONDS)
    try:
        late = any(owned(ctx, kind) for kind in KINDS) or bool(fixed_tag_ids(ctx))
    except (CommandTimeout, DeadlineExceeded, RuntimeError, OSError) as exc:
        problems.append(f"re-checking after the settle: {ctx.redact(str(exc))}")
        late = False
    if late:
        removals()
    return problems


def verify_scope(ctx: Context) -> Tuple[bool, str]:
    """After teardown: nothing of this run is left (containers, networks,
    volumes and images by label, recorded helpers), and everything that
    existed before the run still does."""
    left, missing = [], []
    for kind in KINDS:
        mine = owned(ctx, kind)
        if kind == "image":
            # Recorded (possibly unlabelled) images too: their removal errors
            # are tolerated above (an image may go with its tag), so this is
            # where one that is still there gets caught.
            present = _ids(ctx, "image")
            mine |= {i for i in ctx.images if i in present and i not in ctx.preexisting.get("image", set())}
            mine |= fixed_tag_ids(ctx)  # one tagged after the teardown looked
            for tag in RUN_TAGS:  # absent before the run (guard), so it must be gone now
                if ctx.inspect(tag, "image"):
                    left.append(f"the tag {tag}")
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
    return True, ("no container, network, volume or image of the run remains as of this check (after a "
                  f"{SETTLE_SECONDS:g}s settle and a second sweep; a create request Docker accepted before its "
                  "client was killed could still land later); every pre-existing resource is still there")
