"""The Compose target and environment every docker/compose command uses (stdlib only).

Settings (config.py) choose:

- the environment: `inherit` hands docker/compose exactly what git gets
  (procs.base_env(): controllerd's whole process environment, LC_ALL=C and
  the non-interactive git/ssh defaults); `isolated` hands it only the names
  in ISOLATED_NAMES, the values the policy forces (FORCED) and the names
  listed in CONTROLLERD_COMPOSE_ENV_PASSTHROUGH, all taken from the process
  environment (os.environ). controllerd's own .env file is never exported.
- the project and files: `-p <project>` and one `-f <file>` per file, in
  order, on every compose command (none when unset: compose's own
  discovery in compose_dir, as before).

Before compose pulls, builds or recreates anything, the live containers must
match that selection (target_problems): see README.md, "Compose target and
environment". Environment values are never logged or stored.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import procs

ISOLATED = "isolated"
INHERIT = "inherit"
MODES = (ISOLATED, INHERIT)

# The isolated environment: these names, when set in controllerd's process
# environment, and nothing else (plus FORCED and the pass-through names).
# Kept in one place; tests enumerate it.
ISOLATED_NAMES: Tuple[str, ...] = (
    # What docker, compose, buildx and ssh (git build contexts) need to run.
    "PATH", "HOME", "SSH_AUTH_SOCK",
    # Docker connection, client configuration and platform.
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "DOCKER_TLS",
    "DOCKER_API_VERSION", "DOCKER_DEFAULT_PLATFORM", "DOCKER_BUILDKIT", "BUILDKIT_PROGRESS", "BUILDX_BUILDER",
    "BUILDX_CONFIG",
    # Compose's own file, project, env-file, profile and output controls.
    "COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_PATH_SEPARATOR", "COMPOSE_ENV_FILES",
    "COMPOSE_DISABLE_ENV_FILE", "COMPOSE_PROFILES", "COMPOSE_PARALLEL_LIMIT", "COMPOSE_IGNORE_ORPHANS",
    "COMPOSE_REMOVE_ORPHANS", "COMPOSE_BAKE", "COMPOSE_ANSI", "COMPOSE_PROGRESS", "COMPOSE_STATUS_STDOUT",
)
# Set by the policy itself, exactly as procs.base_env() sets them (a C
# locale; git and ssh never prompt); never taken from the pass-through list.
FORCED: Tuple[str, ...] = ("LC_ALL", "GIT_TERMINAL_PROMPT", "GIT_SSH_COMMAND")

# Compose's container labels.
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"
ONEOFF_LABEL = "com.docker.compose.oneoff"


def environment(mode: str, passthrough: Iterable[str] = ()) -> Dict[str, str]:
    """The environment docker/compose commands run with (see the module doc)."""
    base = procs.base_env()
    if mode == INHERIT:
        return base
    if mode != ISOLATED:
        raise ValueError(f"unknown compose environment mode: {mode!r}")
    source = os.environ
    env = {name: source[name] for name in ISOLATED_NAMES if name in source}
    for name in FORCED:
        env[name] = base[name]
    for name in passthrough:
        if name in source and name not in FORCED:
            env[name] = source[name]
    return env


FILES_REFUSAL = (
    "CONTROLLERD_COMPOSE_ENV_MODE is isolated (the default) but CONTROLLERD_COMPOSE_FILES is not set, so "
    "Compose would find its files on its own, with an environment that may not be the one the stack was "
    "started with; not pulling, building or recreating anything. Set CONTROLLERD_COMPOSE_FILES to the "
    "stack's top-level compose file(s), in order (a JSON array of absolute paths), or set "
    "CONTROLLERD_COMPOSE_ENV_MODE=inherit to keep Compose's native file discovery and controllerd's process "
    "environment. Status and checks still work"
)


@dataclass(frozen=True)
class ComposeTarget:
    """What settings select: env mode, pass-through names, project, files."""

    mode: str = INHERIT
    passthrough: Tuple[str, ...] = ()
    project: str = ""
    files: Tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, settings) -> "ComposeTarget":
        return cls(
            mode=settings.compose_env_mode,
            passthrough=tuple(settings.compose_env_passthrough),
            project=settings.compose_project,
            files=tuple(settings.compose_files),
        )

    def environment(self) -> Dict[str, str]:
        return environment(self.mode, self.passthrough)

    def selection_args(self) -> List[str]:
        """-p/-f for every compose command (before --profile)."""
        args: List[str] = ["-p", self.project] if self.project else []
        for f in self.files:
            args += ["-f", f]
        return args

    def actions_refused(self) -> str:
        """Why compose may not pull/build/recreate at all ('' = it may)."""
        if self.mode == ISOLATED and not self.files:
            return FILES_REFUSAL
        return ""


def _real(path: str) -> str:
    return os.path.realpath(path) if path else ""


def compose_file_dir(compose_dir: str, compose_env: Dict[str, str]) -> str:
    """The directory compose works in without -f: compose_dir, or, when
    COMPOSE_FILE is set in compose's environment (the process environment
    it gets, or the .env file in compose_dir; `config --environment` reports
    both), the directory of its first entry, relative to compose_dir (the
    directory compose runs in). Entries are separated by
    COMPOSE_PATH_SEPARATOR, ':' by default (Linux)."""
    files = (compose_env.get("COMPOSE_FILE") or "").strip()
    if not files:
        return compose_dir
    sep = compose_env.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
    first = next((f for f in files.split(sep) if f.strip()), "")
    if not first:
        return compose_dir
    return os.path.dirname(os.path.join(compose_dir, first.strip()))


def expected_working_dir(target: ComposeTarget, compose_dir: str, compose_env: Optional[Dict[str, str]]) -> str:
    """The working_dir label compose gives the containers it creates for this
    selection, canonicalised: the first file's directory with FILES set,
    otherwise compose_file_dir()."""
    if target.files:
        return _real(os.path.dirname(target.files[0]))
    return _real(compose_file_dir(compose_dir, compose_env or {}))


def target_problems(
    target: ComposeTarget, project: str, working_dir: str, services: Sequence[str], containers: Sequence[dict],
) -> List[str]:
    """Why the live containers don't match the selection (empty: they do).

    project: the effective project (`config --format json`'s top-level
    name); working_dir: expected_working_dir(); containers: `docker
    inspect` items (Name, Config.Labels) of every container with a compose
    service label. For the services acted on, every container of the
    project (running or not; `docker compose run` one-offs excluded) must
    carry working_dir, and with FILES set, config_files equal to FILES as
    compose joins them; without FILES, config_files is not compared (a
    container started directly from an included file is fine). A container
    of another project with one of these services and the same working
    directory means the selection points at the wrong project. A service
    with no container at all is fine: compose creates it."""
    wanted = set(services)
    problems: List[str] = []
    files_label = ",".join(target.files)
    files_label_real = ",".join(_real(f) for f in target.files)
    for item in containers:
        labels = (item.get("Config") or {}).get("Labels") or {}
        service = labels.get(SERVICE_LABEL)
        if service not in wanted:
            continue
        name = str(item.get("Name") or item.get("Id") or "?").lstrip("/")
        their_project = labels.get(PROJECT_LABEL, "")
        their_dir = labels.get(WORKING_DIR_LABEL, "")
        oneoff = str(labels.get(ONEOFF_LABEL, "")).lower() == "true"
        if their_project != project:
            if their_dir and _real(their_dir) == working_dir:
                problems.append(
                    f"container {name} (service {service}) belongs to Compose project {their_project!r} "
                    f"(label {PROJECT_LABEL}) and was started from the same directory {working_dir}, but the "
                    f"selection resolves to project {project!r}: it points at the wrong project. Set "
                    f"CONTROLLERD_COMPOSE_PROJECT={their_project} if that is the stack controllerd manages"
                )
            continue
        if oneoff:
            continue
        if not their_dir:
            problems.append(
                f"container {name} (service {service}) has no {WORKING_DIR_LABEL} label (expected {working_dir}): "
                "it was not created by Compose for this selection; recreate it by hand, or fix the selection"
            )
        elif _real(their_dir) != working_dir:
            fix = ("set CONTROLLERD_COMPOSE_FILES so its first file is in the directory the stack was started from"
                   if target.files else
                   "set CONTROLLERD_COMPOSE_DIR (or CONTROLLERD_COMPOSE_FILES) to how the stack was started")
            problems.append(
                f"container {name} (service {service}): label {WORKING_DIR_LABEL} is {their_dir}, expected "
                f"{working_dir}; {fix}, or CONTROLLERD_COMPOSE_PROJECT if this is another project"
            )
        if target.files:
            found = labels.get(CONFIG_FILES_LABEL, "")
            if found not in (files_label, files_label_real):
                problems.append(
                    f"container {name} (service {service}): label {CONFIG_FILES_LABEL} is {found or '(none)'}, "
                    f"expected {files_label} (CONTROLLERD_COMPOSE_FILES); set CONTROLLERD_COMPOSE_FILES to the "
                    "files it was started with, in order, or leave it unset with "
                    "CONTROLLERD_COMPOSE_ENV_MODE=inherit"
                )
    return problems
