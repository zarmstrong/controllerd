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
import stat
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
    "started with. Set CONTROLLERD_COMPOSE_FILES to the stack's top-level compose file(s), in order (a JSON "
    "array of absolute paths), or set CONTROLLERD_COMPOSE_ENV_MODE=inherit to keep Compose's native file "
    "discovery and controllerd's process environment. Status and checks still work"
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


# compose-go's cli/options.go DefaultFileNames: what compose looks for, in
# order of preference, when neither -f nor COMPOSE_FILE names its files.
DEFAULT_FILE_NAMES: Tuple[str, ...] = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")


def _getwd(cwd: str, process_env: Optional[Dict[str, str]]) -> str:
    """os.Getwd() in compose's process, which runs in cwd: $PWD when it is
    an absolute path to that same directory, otherwise the physical path."""
    pwd = (process_env or {}).get("PWD") or ""
    try:
        if os.path.isabs(pwd) and os.path.samefile(pwd, cwd):
            return os.path.normpath(pwd)
    except OSError:
        pass
    return os.path.realpath(cwd)


def _remote(entry: str) -> bool:
    """A file compose's remote resource loaders (git, oci) would take: a URL
    or an scp-style git address (an approximation of their Accept())."""
    return "://" in entry or entry.startswith("git@")


def _found(path: str) -> bool:
    try:
        os.stat(path)  # findFiles: any os.Stat success counts
    except OSError:
        return False
    return True


class EnvUnreadable(ValueError):
    """Compose's env files can't be worked out the way compose reads them
    (it would fail itself, or controllerd can't tell): the target can't be
    verified."""


_GO_TRUE = ("1", "t", "T", "TRUE", "true", "True")
_GO_FALSE = ("0", "f", "F", "FALSE", "false", "False")


def go_parse_bool(value: str) -> Optional[bool]:
    """Go's strconv.ParseBool: None for anything else (a syntax error)."""
    if value in _GO_TRUE:
        return True
    if value in _GO_FALSE:
        return False
    return None


def string_to_bool(value: Optional[str]) -> bool:
    """compose-go's utils.StringToBool (utils/stringutils.go): trimmed and
    lower-cased, then strconv.ParseBool, errors read as false."""
    s = (value or "").strip().lower()
    return go_parse_bool(s) is True


def _expand_user(path: str, process_env: Dict[str, str]) -> str:
    """compose's paths.ExpandUser: a leading "~" is os.UserHomeDir() ($HOME;
    unset: the path as it is)."""
    home = process_env.get("HOME") or ""
    if path.startswith("~") and home:
        return os.path.join(home, path[1:].lstrip("/"))
    return path


def _first_config_dir(config_paths: Sequence[str], cwd: str) -> str:
    """GetWorkingDir with no --project-directory: the directory of the first
    config path that is not "-" (a remote one first, or none: the cwd)."""
    for entry in config_paths:
        if entry == "-":
            continue
        if _remote(entry):
            break
        # filepath.Abs: joined to the working directory and cleaned.
        return os.path.dirname(os.path.normpath(os.path.join(cwd, entry)))
    return cwd


def env_files(compose_dir: str, process_env: Dict[str, str], config_paths: Sequence[str] = ()) -> List[str]:
    """The env files compose loads before it has chosen its compose files:
    the first cli.WithEnvFiles of docker/compose's toProjectOptions (and the
    one setEnvWithDotEnv applies), as `docker compose` runs in compose_dir
    with process_env and -f config_paths (none: CONTROLLERD_COMPOSE_FILES
    unset).

    - Explicit files win: --env-file defaults to COMPOSE_ENV_FILES of the
      process environment (defaultStringArrayVar: split on ",", empty parts
      dropped), each ExpandUser'd and made absolute against the process's
      working directory (normalizeProjectOptions).
    - Otherwise COMPOSE_DISABLE_ENV_FILE (process environment, Go's
      strconv.ParseBool: anything else makes compose fail) true: none.
    - Otherwise GetWorkingDir()/.env if it exists and is not a directory:
      the first config path's directory, or os.Getwd() (compose_dir) with
      no -f. Not yet the directory COMPOSE_FILE or the parent-directory
      search find: those come after (WithConfigFileEnv, WithDefaultConfigPath).
    Raises EnvUnreadable where compose itself would fail."""
    cwd = _getwd(compose_dir, process_env)
    explicit = [f for f in (process_env.get("COMPOSE_ENV_FILES") or "").split(",") if f]
    if explicit:
        return [os.path.normpath(os.path.join(cwd, _expand_user(f, process_env))) for f in explicit]
    if "COMPOSE_DISABLE_ENV_FILE" in process_env:
        disabled = go_parse_bool(process_env["COMPOSE_DISABLE_ENV_FILE"])
        if disabled is None:
            raise EnvUnreadable("COMPOSE_DISABLE_ENV_FILE is not a boolean compose accepts")
        if disabled:
            return []
    path = os.path.join(_first_config_dir(config_paths, cwd), ".env")
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return []
    except PermissionError:
        return []  # compose warns and goes on without it
    except OSError as exc:
        raise EnvUnreadable(f"can't read {path}: {exc.strerror or exc}") from None
    return [] if stat.S_ISDIR(st.st_mode) else [path]


def first_environment(compose_dir: str, process_env: Optional[Dict[str, str]],
                      config_paths: Sequence[str] = ()) -> Dict[str, str]:
    """compose's project environment right after its first WithEnvFiles /
    WithDotEnv (toProjectOptions): WithOsEnv (the process environment, which
    always wins), PWD when the process has none, then the values of
    env_files() for names not already set (dotenv.GetEnvFromFile: later
    files win among themselves, interpolation looks in the process
    environment first; Environment.Merge keeps what is set). Values are read
    with config._load_env_file, controllerd's reader of compose's .env
    syntax (what it reads of these files is a few COMPOSE_* names)."""
    from .config import _load_env_file  # (config imports this module)
    from .fsutil import read_text

    process_env = dict(process_env or {})
    env = dict(process_env)
    if "PWD" not in env:
        env["PWD"] = _getwd(compose_dir, process_env)
    loaded: Dict[str, str] = {}
    for path in env_files(compose_dir, process_env, config_paths):
        try:
            st = os.stat(path)
        except OSError:
            raise EnvUnreadable(f"compose can't find its env file {path}") from None
        if stat.S_ISDIR(st.st_mode):
            raise EnvUnreadable(f"compose's env file {path} is a directory")
        if read_text(path) is None:
            raise EnvUnreadable(f"compose's env file {path} can't be read")
        loaded = _load_env_file(path, loaded, environ=env)
    for name, value in loaded.items():
        env.setdefault(name, value)
    return env


def orphan_removal(compose_dir: str, process_env: Dict[str, str], config_paths: Sequence[str] = ()) -> bool:
    """Whether `docker compose up` (no --remove-orphans flag) removes orphans:
    docker/compose's removeOrphansFromEnv, utils.StringToBool of
    COMPOSE_REMOVE_ORPHANS in its process environment, which
    setEnvWithDotEnv first completes with the COMPOSE_* names of env_files()
    the process doesn't have (not the project directory's .env that the
    parent-directory search or COMPOSE_FILE may pick later: setEnvWithDotEnv
    stops before those)."""
    if "COMPOSE_REMOVE_ORPHANS" in process_env:
        return string_to_bool(process_env["COMPOSE_REMOVE_ORPHANS"])
    return string_to_bool(first_environment(compose_dir, process_env, config_paths).get("COMPOSE_REMOVE_ORPHANS"))


def compose_file_dir(compose_dir: str, process_env: Optional[Dict[str, str]] = None) -> str:
    """The project working directory compose resolves without -f, ported
    from compose-go (cli/options.go) as docker/compose's toProjectOptions
    runs it in compose_dir with process_env (the environment controllerd
    hands it):

    - WithConfigFileEnv: COMPOSE_FILE set in first_environment() (the
      process environment, else the env files read before any compose file
      was chosen: compose_dir/.env, COMPOSE_ENV_FILES, or none with
      COMPOSE_DISABLE_ENV_FILE; never a parent directory's .env, read only
      later) means its entries, split on COMPOSE_PATH_SEPARATOR (default
      os.pathsep), are the files; acceptComposeFile makes a local entry
      absolute against the process's working directory (filepath.Abs).
      GetWorkingDir then takes the directory of the first entry that is not
      "-" (stdin); a remote one first, or none, means the working directory.
    - Otherwise WithDefaultConfigPath: from the working directory upwards to
      the root, the first directory where findFiles finds one of
      DEFAULT_FILE_NAMES; GetWorkingDir is that file's directory. Nothing
      found: the working directory itself.

    os.Getwd may answer $PWD of process_env. Raises EnvUnreadable where
    compose would fail reading its env files."""
    cwd = _getwd(compose_dir, process_env)
    first = first_environment(compose_dir, process_env)
    if "COMPOSE_FILE" in first:  # WithConfigFileEnv
        sep = first.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
        return _first_config_dir(first["COMPOSE_FILE"].split(sep), cwd)  # GetWorkingDir
    pwd = cwd  # WithDefaultConfigPath
    while True:
        if any(_found(os.path.join(pwd, name)) for name in DEFAULT_FILE_NAMES):  # findFiles
            return pwd
        parent = os.path.dirname(pwd)
        if parent == pwd:
            return cwd
        pwd = parent


def expected_working_dir(target: ComposeTarget, compose_dir: str,
                         process_env: Optional[Dict[str, str]] = None) -> str:
    """The working_dir label compose gives the containers it creates for this
    selection, canonicalised: the first file's directory with FILES set,
    otherwise compose_file_dir() (process_env: the environment compose gets)."""
    if target.files:
        return _real(os.path.dirname(target.files[0]))
    return _real(compose_file_dir(compose_dir, process_env))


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


def target_problems(
    target: ComposeTarget, project: str, working_dir: str, services: Sequence[str], containers: Sequence[dict],
    also: Sequence[str] = (), orphans: Optional[Iterable[str]] = None,
) -> List[str]:
    """Why the live containers don't match the selection (empty: they do).

    project: the effective project (`config --format json`'s top-level
    name); working_dir: expected_working_dir(); containers: `docker
    inspect` items (Name, Config.Labels) of every container with a compose
    service label, daemon-wide. `docker compose run` one-offs are left out
    of every rule. For the services acted on (services), every container of
    the project (running or not) must carry working_dir, and with FILES set,
    config_files naming FILES (same_files); without FILES, config_files is
    not compared (a container started directly from an included file is
    fine). also: services checked stack-wide (before an update fetches),
    with every rule but the config_files one. A container of another
    project with one of these services and the same working directory means
    the selection points at the wrong project. A service with no container
    at all is fine: compose creates it.

    orphans: when `up` removes orphans (orphan_removal()), every service
    compose reports now. Then every container of the project counts: the
    working_dir rule for all of them, and the config_files one also for
    those of services not reported (the orphans `up` would remove)."""
    full = set(services)
    wanted = full | set(also)
    configured = None if orphans is None else set(orphans)
    problems: List[str] = []
    files_label = ",".join(target.files)
    for item in containers:
        labels = (item.get("Config") or {}).get("Labels") or {}
        service = labels.get(SERVICE_LABEL)
        their_project = labels.get(PROJECT_LABEL, "")
        orphan_rule = configured is not None and their_project == project and service not in wanted
        if service not in wanted and not orphan_rule:
            continue
        if str(labels.get(ONEOFF_LABEL, "")).lower() == "true":
            continue  # `docker compose run`, of any project: up leaves it alone
        name = str(item.get("Name") or item.get("Id") or "?").lstrip("/")
        their_dir = labels.get(WORKING_DIR_LABEL, "")
        why = ""
        if orphan_rule:
            gone = configured is not None and service not in configured
            why = (" (checked because orphan removal is on, COMPOSE_REMOVE_ORPHANS: `docker compose up` would "
                   + ("remove it as an orphan, its service no longer being in the compose files)" if gone else
                      "treat every container of the project as its own)"))
        if their_project != project:
            if their_dir and _real(their_dir) == working_dir:
                problems.append(
                    f"container {name} (service {service}) belongs to Compose project {their_project!r} "
                    f"(label {PROJECT_LABEL}) and was started from the same directory {working_dir}, but the "
                    f"selection resolves to project {project!r}: it points at the wrong project. Set "
                    f"CONTROLLERD_COMPOSE_PROJECT={their_project} if that is the stack controllerd manages"
                )
            continue
        if not their_dir:
            problems.append(
                f"container {name} (service {service}) has no {WORKING_DIR_LABEL} label (expected {working_dir}): "
                f"it was not created by Compose for this selection; recreate it by hand, or fix the selection{why}"
            )
        elif _real(their_dir) != working_dir:
            fix = ("set CONTROLLERD_COMPOSE_FILES so its first file is in the directory the stack was started from"
                   if target.files else
                   "set CONTROLLERD_COMPOSE_DIR (or CONTROLLERD_COMPOSE_FILES) to how the stack was started")
            problems.append(
                f"container {name} (service {service}): label {WORKING_DIR_LABEL} is {their_dir}, expected "
                f"{working_dir}; {fix}, or CONTROLLERD_COMPOSE_PROJECT if this is another project{why}"
            )
        compare_files = service in full or (orphan_rule and configured is not None and service not in configured)
        if target.files and compare_files:
            found = labels.get(CONFIG_FILES_LABEL, "")
            if not same_files(found, target.files):
                problems.append(
                    f"container {name} (service {service}): label {CONFIG_FILES_LABEL} is {found or '(none)'}, "
                    f"expected {files_label} (CONTROLLERD_COMPOSE_FILES); set CONTROLLERD_COMPOSE_FILES to the "
                    "files it was started with, in order, or leave it unset with "
                    f"CONTROLLERD_COMPOSE_ENV_MODE=inherit{why}"
                )
    return problems
