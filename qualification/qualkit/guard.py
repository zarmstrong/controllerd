"""The disposable-host guard. Everything here is read-only: check_host()
makes no Docker call at all, check_docker() only queries. A refusal is a
named one-line error with its own exit code (errors.REFUSALS)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Mapping

from .errors import CommandTimeout, Refusal
from .layout import CONSOLE_CONTAINER, CONSOLE_IMAGE, HELPER_PREFIX, PROJECT_LABEL, RUN_LABEL, Layout

# The local daemon's socket, as DOCKER_HOST or a context endpoint may name it.
LOCAL_SOCKETS = ("unix:///var/run/docker.sock", "unix:///run/docker.sock")


def check_host(
    env: Mapping[str, str],
    *,
    disposable_vm: bool,
    euid: int,
    layout: Layout,
    exists: Callable[[Path], bool] = os.path.lexists,
) -> None:
    """Refuse unless this is a disposable host: the explicit opt-in, a
    GitHub-hosted runner (or --disposable-vm), root, the local daemon, and
    none of the owner's or the fixture's paths present."""
    if env.get("CONTROLLERD_QUALIFICATION", "") != "disposable":
        raise Refusal(
            "not-disposable",
            "CONTROLLERD_QUALIFICATION=disposable is not set; this harness only runs on a throwaway VM/runner",
        )
    if not disposable_vm and (env.get("GITHUB_ACTIONS") != "true" or env.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise Refusal(
            "not-github-hosted",
            "not a GitHub-hosted runner (GITHUB_ACTIONS=true and RUNNER_ENVIRONMENT=github-hosted); "
            "on an owner-made throwaway VM pass --disposable-vm",
        )
    if euid != 0:
        raise Refusal("not-root", "run as root (the workflow uses sudo): the fixture lives at /opt and /root/.ssh")
    host = env.get("DOCKER_HOST", "").strip()
    if host and host not in LOCAL_SOCKETS:
        raise Refusal("remote-docker", "DOCKER_HOST points somewhere other than the local daemon's socket")
    context = env.get("DOCKER_CONTEXT", "").strip()
    if context and context != "default":
        raise Refusal("remote-docker", "DOCKER_CONTEXT selects a context other than the default one")
    found = [str(p) for p in layout.must_not_exist() if exists(p)]
    if found:
        raise Refusal("owner-paths-exist", f"already present: {', '.join(found)} (not a fresh disposable host)")


def check_docker(runner, project: str) -> None:
    """Read-only Docker checks: the CLI talks to the local socket, the daemon
    answers, and nothing of the fixture (or any qualification run, a console
    or a controllerd:local image) exists yet. A fresh VM has none of it."""

    def query(argv, refusal="docker-unavailable"):
        try:
            res = runner.run(argv, timeout=60, quiet=True)
        except CommandTimeout as exc:
            raise Refusal(refusal, f"{' '.join(argv[:3])} timed out ({exc})") from None
        except OSError as exc:
            raise Refusal(refusal, f"cannot run docker: {exc}") from None
        return res

    res = query(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if not res.ok:
        raise Refusal("docker-unavailable", "docker context inspect failed: " + res.tail(runner.redact, 1))
    endpoint = res.out.strip()
    if endpoint not in LOCAL_SOCKETS:
        raise Refusal("remote-docker", f"the current docker context's endpoint is not the local socket ({endpoint or 'empty'})")
    res = query(["docker", "version", "--format", "{{.Server.Version}}"])
    if not res.ok or not res.out.strip():
        raise Refusal("docker-unavailable", "the local Docker daemon does not answer: " + res.tail(runner.redact, 1))

    found = []
    for label in (f"{PROJECT_LABEL}={project}", RUN_LABEL):
        for kind, argv in (
            ("container", ["docker", "ps", "-aq", "--filter", f"label={label}"]),
            ("network", ["docker", "network", "ls", "-q", "--filter", f"label={label}"]),
            ("volume", ["docker", "volume", "ls", "-q", "--filter", f"label={label}"]),
        ):
            res = query(argv)
            if not res.ok:
                raise Refusal("docker-unavailable", f"listing {kind}s failed: " + res.tail(runner.redact, 1))
            if res.out.strip():
                found.append(f"{kind}s labelled {label}")
    res = query(["docker", "ps", "-aq", "--filter", f"name={HELPER_PREFIX}"])
    if not res.ok:
        raise Refusal("docker-unavailable", "listing helper containers failed: " + res.tail(runner.redact, 1))
    if res.out.strip():
        found.append(f"containers named {HELPER_PREFIX}*")
    # Only an explicit "no such container" means absent; any other failure
    # is a daemon we can't read, not a fresh host.
    res = query(["docker", "container", "inspect", "--format", "{{.Id}}", CONSOLE_CONTAINER])
    if res.ok:
        found.append(f"a container named {CONSOLE_CONTAINER}")
    elif "no such container" not in (res.err + res.out).lower():
        raise Refusal("docker-unavailable", f"cannot inspect {CONSOLE_CONTAINER}: " + res.tail(runner.redact, 1))
    # build.sh moves the controllerd:local tag to the run's build and the
    # teardown removes that image: an older image under the tag would be left
    # untagged. A fresh VM has none.
    res = query(["docker", "image", "inspect", "--format", "{{.Id}}", "--", CONSOLE_IMAGE])
    if res.ok:
        found.append(f"an image tagged {CONSOLE_IMAGE}")
    elif "no such image" not in (res.err + res.out).lower():
        raise Refusal("docker-unavailable", f"cannot inspect {CONSOLE_IMAGE}: " + res.tail(runner.redact, 1))
    if found:
        raise Refusal("existing-resources", "already present: " + "; ".join(found) + " (not a fresh disposable host)")


def check_source(runner, source: Path) -> str:
    """The revision under test: a complete (non-shallow) git checkout whose
    HEAD has the files the console is built from. Returns the commit."""

    def git(*args):
        try:
            return runner.run(["git", "-c", "safe.directory=*", "-C", str(source), *args], timeout=60, quiet=True)
        except (CommandTimeout, OSError) as exc:
            raise Refusal("source", f"git {args[0]} on --source failed: {exc}") from None

    if not source.is_dir():
        raise Refusal("source", f"--source {source} is not a directory")
    res = git("rev-parse", "--verify", "HEAD^{commit}")
    if not res.ok:
        raise Refusal("source", f"--source {source} is not a git checkout with a commit")
    sha = res.out.strip()
    shallow = git("rev-parse", "--is-shallow-repository")
    if shallow.out.strip() != "false":
        raise Refusal("source", "--source is a shallow clone; check out with full history (actions/checkout fetch-depth: 0)")
    missing = [f for f in ("compose.yaml", "Dockerfile", "build.sh", "src/controllerd/__init__.py")
               if not git("cat-file", "-e", f"{sha}:{f}").ok]
    if missing:
        raise Refusal("source", f"the revision has no {', '.join(missing)}")
    return sha
