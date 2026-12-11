"""The Compose target and environment every docker/compose command uses (stdlib only).

Settings (config.py) choose:

- the environment: `inherit` hands docker/compose what git gets
  (procs.base_env(): controllerd's whole process environment, LC_ALL=C and
  the non-interactive git/ssh defaults) with PWD set to the compose
  directory; `isolated` hands it only the names in ISOLATED_NAMES, the
  values the policy forces (FORCED, and PWD) and the names listed in
  CONTROLLERD_COMPOSE_ENV_PASSTHROUGH, all taken from the process
  environment (os.environ). Both modes turn Compose's git and OCI remote
  loaders off (NO_REMOTE_LOADERS: nothing remote is fetched). PWD is the directory every compose command runs
  in (compose_pwd), the value Compose would use itself when PWD is unset,
  whatever PWD controllerd's own process has (none in the console, the
  helper shell's in a self-update helper). controllerd's own .env file is
  never exported. Neither mode hands on PRIVATE_NAMES (a self-update
  helper's copy of the console's settings).
- the project and files: `-p <project>` and one `-f <file>` per file, in
  order, on every compose command (none when unset: compose's own
  discovery in compose_dir, as before).

Before compose pulls, builds or recreates anything, the live containers must
match that selection (target_problems): see README.md, "Compose target and
environment". Environment values are never logged or stored.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import helperenv, procs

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
    # No COMPOSE_REMOVE_ORPHANS: every `up` passes --remove-orphans=false
    # (NO_ORPHAN_REMOVAL), which compose's removeOrphansFromEnv prefers.
    "COMPOSE_DISABLE_ENV_FILE", "COMPOSE_PROFILES", "COMPOSE_PARALLEL_LIMIT", "COMPOSE_IGNORE_ORPHANS",
    "COMPOSE_BAKE", "COMPOSE_ANSI", "COMPOSE_PROGRESS", "COMPOSE_STATUS_STDOUT",
)
# Among the options of every `docker compose up` controllerd runs: Compose
# never removes orphan containers for controllerd. docker/compose's
# removeOrphansFromEnv returns the flag's value whenever the flag was given,
# so COMPOSE_REMOVE_ORPHANS (environment or .env) has no effect;
# resolveIgnoreOrphans errors only when removal is on, so
# COMPOSE_IGNORE_ORPHANS keeps working.
NO_ORPHAN_REMOVAL = "--remove-orphans=false"
# Set by the policy itself, exactly as procs.base_env() sets them (a C
# locale; git and ssh never prompt); never taken from the pass-through list.
FORCED: Tuple[str, ...] = ("LC_ALL", "GIT_TERMINAL_PROMPT", "GIT_SSH_COMMAND")
# Set to "false" in every docker/compose command's environment, both modes,
# over any inherited or passed-through value. docker/compose v5.8.0
# pkg/remote/git.go and oci.go: Load checks COMPOSE_EXPERIMENTAL_GIT_REMOTE /
# COMPOSE_EXPERIMENTAL_OCI_REMOTE (os.Getenv, the process environment; a
# .env file doesn't set them) before fetching, and fails with
# `git remote resource is disabled by "COMPOSE_EXPERIMENTAL_GIT_REMOTE"` (or
# `OCI remote resource ...`): a remote include or COMPOSE_FILE entry is then
# never fetched (dockerctl.compose_failure maps that error).
NO_REMOTE_LOADERS: Dict[str, str] = {"COMPOSE_EXPERIMENTAL_GIT_REMOTE": "false",
                                     "COMPOSE_EXPERIMENTAL_OCI_REMOTE": "false"}

# Compose's container labels.
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"
WORKING_DIR_LABEL = "com.docker.compose.project.working_dir"
CONFIG_FILES_LABEL = "com.docker.compose.project.config_files"
ONEOFF_LABEL = "com.docker.compose.oneoff"
# The containers Compose manages, and the only ones it acts on: docker/compose
# (v5.8.0) pkg/compose/containers.go getDefaultFilters lists only containers
# that carry this label (with its project and oneoff filters). Compose stamps
# the project, service and version labels on the images it builds too, so a
# plain `docker run` of such an image (the self-update helper is one) carries
# project and service labels but never this one: it is not Compose's.
CONFIG_HASH_LABEL = "com.docker.compose.config-hash"


def compose_pwd(compose_dir: str) -> str:
    """The PWD every docker/compose command gets: compose_dir, the
    directory those commands run in (their cwd), as os.Getwd() names it in
    a process that has no $PWD (the physical path). That is the PWD
    docker/compose's toProjectOptions synthesizes when it has none
    (cli.WithEnv(PWD=os.Getwd())), so Compose interpolates ${PWD} as it
    always did for a console started without a shell, and the same in
    the console and its self-update helper (whose shell exports its own)."""
    return os.path.realpath(compose_dir)


def environment(mode: str, passthrough: Iterable[str] = (),
                source: Optional[Mapping[str, str]] = None, *, compose_dir: str) -> Dict[str, str]:
    """The environment docker/compose commands run with (see the module doc),
    commands that run in compose_dir. source: the process environment it is
    taken from (default os.environ; the self-update helper's, for the
    console's check that both match)."""
    source = os.environ if source is None else source
    base = procs.base_env(source)
    if mode == INHERIT:
        env = base
    elif mode == ISOLATED:
        env = {name: source[name] for name in ISOLATED_NAMES if name in source}
        for name in FORCED:
            env[name] = base[name]
        for name in passthrough:
            if name in source and name not in FORCED:
                env[name] = source[name]
    else:
        raise ValueError(f"unknown compose environment mode: {mode!r}")
    env["PWD"] = compose_pwd(compose_dir)
    for name in PRIVATE_NAMES:  # a helper's own (see PRIVATE_NAMES)
        env.pop(name, None)
    # Compose's git and OCI remote loaders are off (whatever the process
    # environment or a pass-through name says): controllerd can't bind a
    # remote reference (binding.py), and those loaders fetch while the
    # files load, before its own reader could refuse one.
    env.update(NO_REMOTE_LOADERS)
    return env


# controllerd's own settings for the target, and the private names the
# self-update helper gets the console's values under (helperenv.py;
# ComposeTarget.helper_env, dockerctl.Docker.launch_env).
SETTING_NAMES: Tuple[str, ...] = helperenv.SETTING_NAMES
HELPER_SETTING_NAMES: Dict[str, str] = dict(helperenv.HELPER_SETTING_NAMES)
# Never in docker/compose's environment, in either mode: they exist only in
# a helper's process (from its launch) and describe controllerd's
# selection, not the stack, so the helper's Compose interpolates what the
# console's did. The console never has them: its inherit environment is
# procs.base_env() with PWD set to the compose directory.
PRIVATE_NAMES = frozenset(HELPER_SETTING_NAMES.values())


FILES_REFUSAL = (
    "CONTROLLERD_COMPOSE_ENV_MODE is isolated (the default) but CONTROLLERD_COMPOSE_FILES is not set, so "
    "Compose would find its files on its own, with an environment that may not be the one the stack was "
    "started with. Set CONTROLLERD_COMPOSE_FILES to the stack's top-level compose file(s), in order (a JSON "
    "array of absolute paths), or set CONTROLLERD_COMPOSE_ENV_MODE=inherit to keep Compose's native file "
    "discovery and controllerd's process environment. This configuration can't be adopted: until "
    "CONTROLLERD_COMPOSE_FILES is set (or the mode is inherit) and the target adopted (`controllerd adopt "
    "--show`, then `controllerd adopt --confirm <digest>`), actions refuse and checks are blocked"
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

    def environment(self, compose_dir: str, source: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        """The environment of docker/compose commands that run in compose_dir."""
        return environment(self.mode, self.passthrough, source, compose_dir=str(compose_dir))

    def helper_env(self) -> Dict[str, str]:
        """The values that select this target, under the private names a
        self-update helper's config.Settings.from_env reads first
        (HELPER_SETTING_NAMES; values never logged)."""
        values = {
            "CONTROLLERD_COMPOSE_ENV_MODE": self.mode,
            "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH": json.dumps(list(self.passthrough)),
            "CONTROLLERD_COMPOSE_PROJECT": self.project,
            "CONTROLLERD_COMPOSE_FILES": json.dumps(list(self.files)),
        }
        return {HELPER_SETTING_NAMES[name]: value for name, value in values.items()}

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


def expected_working_dir(target: ComposeTarget) -> Optional[str]:
    """The working_dir label compose gives the containers it creates for this
    selection, canonicalised: the first file's directory with FILES set.
    None without FILES: controllerd doesn't predict where Compose's own file
    selection lands (target_problems then checks that the live containers
    agree with each other instead)."""
    return _real(os.path.dirname(target.files[0])) if target.files else None


def same_files(found: str, files: Sequence[str]) -> bool:
    """Whether a config_files label names files (FILES), canonically: either
    side may go through a symlink. Compose joins the paths with ",", so a
    path holding a comma can't be split back out: the label is first
    compared whole (as written, then with FILES canonicalised), so identical
    spellings always pass; only then is it split on "," and, when that gives
    as many entries as FILES, compared entry by entry after realpath (a
    comma path spelled differently on the two sides refuses)."""
    if found in (",".join(files), ",".join(_real(f) for f in files)):
        return True
    parts = found.split(",")
    return len(parts) == len(files) and all(p and _real(p) == _real(f) for p, f in zip(parts, files))


def _managed(containers: Sequence[dict]):
    """(name, service, labels) of the containers Compose manages
    (CONFIG_HASH_LABEL, as getDefaultFilters selects them), of any service,
    `docker compose run` one-offs left out."""
    for item in containers:
        labels = (item.get("Config") or {}).get("Labels") or {}
        if CONFIG_HASH_LABEL not in labels:
            continue  # not Compose's (say, a `docker run` of an image it built): it never acts on it
        if str(labels.get(ONEOFF_LABEL, "")).lower() == "true":
            continue  # `docker compose run`, of any project: up leaves it alone
        yield str(item.get("Name") or item.get("Id") or "?").lstrip("/"), labels.get(SERVICE_LABEL), labels


def _checked(containers: Sequence[dict], wanted: set):
    """_managed's containers of the wanted services."""
    for name, service, labels in _managed(containers):
        if service in wanted:
            yield name, service, labels


def _at_or_above(path: str, directory: str) -> bool:
    """Whether path is directory or one of its parents (both canonical):
    where Compose's default file discovery, which searches upwards from the
    directory it runs in, can find a compose file."""
    return path == directory or directory.startswith(path.rstrip("/") + "/")


def target_problems(
    target: ComposeTarget, project: str, working_dir: Optional[str], services: Sequence[str],
    containers: Sequence[dict], also: Sequence[str] = (), compose_dir: str = "",
) -> List[str]:
    """Why the live containers don't match the selection (empty: they do).

    project: the effective project (`config --format json`'s top-level
    name); working_dir: expected_working_dir() (None without FILES);
    containers: `docker inspect` items (Name, Config.Labels) of every
    container with a compose service label, daemon-wide. Only containers
    carrying CONFIG_HASH_LABEL count, for every rule (docker/compose's
    getDefaultFilters: the ones it manages and acts on; a `docker run` of an
    image Compose built, like the self-update helper, inherits the image's
    project and service labels but not that one), and `docker compose run`
    one-offs are left out of every rule. Containers of other services are
    not looked at: `up` never removes orphans for controllerd
    (NO_ORPHAN_REMOVAL), so it leaves them alone. A service with no
    container at all is fine: compose creates it. also: services checked
    stack-wide (before an update fetches), with every rule but the
    config_files one.

    With FILES set, every container of the project for these services
    (running or not) must carry working_dir, and those of services
    config_files naming FILES (same_files); a container of another project
    with one of these services started from working_dir means the
    selection points at the wrong project.

    Without FILES (working_dir None), Compose's file selection isn't
    predicted; instead:
    1. every container of the project for these services carries a
       working_dir label, and they all carry the same one (config_files is
       not compared: a container started from an included file is fine);
    2. a container of another project with one of these services means the
       wrong project when it was started from that shared directory, or
       from compose_dir or one of its parents (where Compose's discovery,
       searching upwards, finds its file);
    3. a project with no containers of these services passes, unless 2."""
    full = set(services)
    wanted = full | set(also)
    problems: List[str] = []
    checked = list(_checked(containers, wanted))
    if working_dir is None:
        shared: Dict[str, List[str]] = {}  # canonical working_dir label -> containers
        for name, _service, labels in checked:
            their_dir = labels.get(WORKING_DIR_LABEL, "")
            if labels.get(PROJECT_LABEL, "") == project and their_dir:
                shared.setdefault(_real(their_dir), []).append(name)
        if len(shared) > 1:
            found = "; ".join(f"{d} ({', '.join(sorted(n))})" for d, n in sorted(shared.items()))
            problems.append(
                f"the containers of project {project!r} carry different {WORKING_DIR_LABEL} labels ({found}): "
                "without CONTROLLERD_COMPOSE_FILES controllerd can only check that they all share one; recreate "
                "them from one selection, or set CONTROLLERD_COMPOSE_FILES to the files the stack was started with"
            )
        top = _real(compose_dir) if compose_dir else ""

        def started_from(their_dir: str) -> str:
            if their_dir in shared:
                return f"the directory {their_dir} the project's containers were started from"
            if top and _at_or_above(their_dir, top):
                where = "the compose directory" if their_dir == top else "a parent of the compose directory"
                return f"{where} {their_dir} (where Compose's file discovery finds its file)"
            return ""
        expected = "one directory shared by the project's containers"
    else:
        def started_from(their_dir: str) -> str:
            return f"the same directory {their_dir}" if their_dir == working_dir else ""
        expected = working_dir
    for name, service, labels in checked:
        their_project = labels.get(PROJECT_LABEL, "")
        their_dir = labels.get(WORKING_DIR_LABEL, "")
        if their_project != project:
            where = started_from(_real(their_dir)) if their_dir else ""
            if where:
                problems.append(
                    f"container {name} (service {service}) belongs to Compose project {their_project!r} "
                    f"(label {PROJECT_LABEL}) and was started from {where}, but the selection resolves to "
                    f"project {project!r}: it points at the wrong project. Set "
                    f"CONTROLLERD_COMPOSE_PROJECT={their_project} if that is the stack controllerd manages"
                )
            continue
        if not their_dir:
            problems.append(
                f"container {name} (service {service}) has no {WORKING_DIR_LABEL} label (expected {expected}): "
                "it was not created by Compose for this selection; recreate it by hand, or fix the selection"
            )
        elif working_dir is not None and _real(their_dir) != working_dir:
            problems.append(
                f"container {name} (service {service}): label {WORKING_DIR_LABEL} is {their_dir}, expected "
                f"{working_dir}; set CONTROLLERD_COMPOSE_FILES so its first file is in the directory the stack "
                "was started from, or CONTROLLERD_COMPOSE_PROJECT if this is another project"
            )
        if target.files and service in full:
            found = labels.get(CONFIG_FILES_LABEL, "")
            if not same_files(found, target.files):
                problems.append(
                    f"container {name} (service {service}): label {CONFIG_FILES_LABEL} is {found or '(none)'}, "
                    f"expected {','.join(target.files)} (CONTROLLERD_COMPOSE_FILES); set CONTROLLERD_COMPOSE_FILES "
                    "to the files it was started with, in order, or leave it unset with "
                    "CONTROLLERD_COMPOSE_ENV_MODE=inherit"
                )
    return problems
