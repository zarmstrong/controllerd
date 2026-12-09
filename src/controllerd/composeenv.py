"""The Compose target and environment every docker/compose command uses (stdlib only).

Settings (config.py) choose:

- the environment: `inherit` hands docker/compose what git gets
  (procs.base_env(): controllerd's whole process environment, LC_ALL=C and
  the non-interactive git/ssh defaults) with PWD set to the compose
  directory; `isolated` hands it only the names in ISOLATED_NAMES, the
  values the policy forces (FORCED, and PWD) and the names listed in
  CONTROLLERD_COMPOSE_ENV_PASSTHROUGH, all taken from the process
  environment (os.environ). PWD is the directory every compose command runs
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
import stat
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import composedotenv, gitref, helperenv, procs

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


# docker/compose pkg/remote/oci.go: the prefix ociRemoteLoader.Accept takes.
OCI_PREFIX = "oci://"


def _git_remote(entry: str) -> bool:
    """docker/compose's gitRemoteLoader.Accept: buildkit's
    dfgitutil.ParseGitRef(entry) succeeds (gitref: ParseGitRef, its
    gitutil/sshutil helpers and Go's url.Parse, which decodes the path
    before the ".git" suffix is checked)."""
    return gitref.is_git_ref(entry)


def _remote(entry: str) -> bool:
    """Whether one of compose's remote resource loaders takes this compose
    file (docker/compose ProjectOptions.remoteLoaders: git then oci, never
    --offline for controllerd), as acceptComposeFile and GetWorkingDir ask
    them: ociRemoteLoader.Accept (the "oci://" prefix) or
    gitRemoteLoader.Accept (_git_remote). Whether the loader is enabled
    (COMPOSE_EXPERIMENTAL_*_REMOTE) only matters when it loads: a disabled
    one makes compose fail, and the check with it."""
    return entry.startswith(OCI_PREFIX) or _git_remote(entry)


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


def _go_clean(path: str) -> str:
    """Go's filepath.Clean (Unix): posixpath.normpath, except that Go also
    reduces a leading "//" to "/"."""
    cleaned = os.path.normpath(path)
    return cleaned[1:] if cleaned.startswith("//") else cleaned


def _is_home_path(p: str) -> bool:
    """compose-go paths.isHomePath: p is "~", or "~" then a path separator
    ("/" on Unix, where filepath.Separator is "/" too)."""
    if not p.startswith("~"):
        return False
    if len(p) == 1:
        return True
    return p[1] == "/" or p[1] == os.sep


def expand_user(p: str, process_env: Dict[str, str]) -> str:
    """compose-go paths.ExpandUser (paths/home.go), ported: only "~" alone or
    "~/..." (isHomePath) is the home directory, os.UserHomeDir() (Unix: $HOME
    of process_env; empty or unset is an error, and the path stays as it
    is), filepath.Join(home, p[1:]). "~name/..." is left untouched (no other
    user's home is looked up)."""
    if _is_home_path(p):
        home = process_env.get("HOME") or ""
        if not home:
            return p  # compose warns: "cannot expand '~', because the environment lacks HOME"
        return _go_clean(home + "/" + p[1:]) if p[1:] else _go_clean(home)  # filepath.Join
    return p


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


def _explicit_env_files(process_env: Dict[str, str]) -> List[str]:
    """--env-file's default: defaultStringArrayVar(COMPOSE_ENV_FILES), read
    from the process environment when compose registers its flags, before
    setEnvWithDotEnv (so never a COMPOSE_ENV_FILES from .env): split on ",",
    empty parts dropped (strings.FieldsFunc)."""
    return [f for f in (process_env.get("COMPOSE_ENV_FILES") or "").split(",") if f]


def env_files(compose_dir: str, process_env: Dict[str, str], config_paths: Sequence[str] = (),
              explicit: Optional[Sequence[str]] = None, normalized: bool = True) -> List[str]:
    """The env files of compose-go's cli.WithEnvFiles before compose has
    chosen its compose files, as `docker compose` runs in compose_dir with
    process_env (the process environment at that point) and -f config_paths
    (none: CONTROLLERD_COMPOSE_FILES unset): the first WithEnvFiles of
    docker/compose's toProjectOptions, or (normalized=False) the one of
    setEnvWithDotEnv, which runs before normalizeProjectOptions.

    - Explicit files win (explicit; default _explicit_env_files(process_env)),
      made absolute against the process's working directory (filepath.Abs,
      dotenv.GetEnvFromFile); normalized: ExpandUser'd first
      (normalizeProjectOptions).
    - Otherwise COMPOSE_DISABLE_ENV_FILE (os.LookupEnv: process_env; Go's
      strconv.ParseBool, anything else makes compose fail) true: none.
    - Otherwise GetWorkingDir()/.env if it exists and is not a directory:
      the first config path's directory, or os.Getwd() (compose_dir) with
      no -f. Not yet the directory COMPOSE_FILE or the parent-directory
      search find: those come after (WithConfigFileEnv, WithDefaultConfigPath).
    Raises EnvUnreadable where compose itself would fail."""
    cwd = _getwd(compose_dir, process_env)
    explicit = _explicit_env_files(process_env) if explicit is None else list(explicit)
    if explicit:
        # filepath.Abs (normalizeProjectOptions, dotenv.GetEnvFromFile):
        # joined to the working directory and cleaned.
        return [_go_clean(os.path.join(cwd, expand_user(f, process_env) if normalized else f))
                for f in explicit]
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


def _read_env_files(paths: Sequence[str], environ: Dict[str, str]) -> Dict[str, str]:
    """dotenv.GetEnvFromFile(environ, paths), ported with compose-go's
    dotenv parser and variable substitution (composedotenv): later files win
    among themselves; interpolation looks in environ first, then in what was
    read so far. paths are absolute (env_files). A file that is missing, a
    directory or unreadable, or one compose can't parse (or whose ${VAR:?}
    fails), makes compose fail: EnvUnreadable."""
    try:
        return composedotenv.get_env_from_file(environ, paths)
    except composedotenv.DotenvError as exc:
        raise EnvUnreadable(f"compose can't read its env files: {exc}") from None


def dotenv_process_env(compose_dir: str, process_env: Optional[Dict[str, str]],
                       config_paths: Sequence[str] = ()) -> Dict[str, str]:
    """compose's process environment once its root command's
    PersistentPreRunE has run setEnvWithDotEnv (docker/compose cmd/compose/
    compose.go), before any project is loaded: process_env, plus the
    COMPOSE_* names of the local .env (or of the explicit env files) that
    process_env doesn't set (os.Setenv).

    - It returns early, changing nothing, when one of the -f config_paths
      is remote (a remote loader Accepts it, _remote). Without
      CONTROLLERD_COMPOSE_FILES there are no -f paths (opts.ConfigPaths is
      empty: COMPOSE_FILE is read only later, by WithConfigFileEnv), so it
      always runs then.
    - Its env files: cli.NewProjectOptions(ConfigPaths, WithWorkingDirectory
      (--project-directory: never set), WithOsEnv, WithEnvFiles(opts.EnvFiles
      as given: not yet ExpandUser'd, normalizeProjectOptions runs after),
      WithDotEnv): env_files(normalized=False).
    - Their values: dotenv.GetEnvFromFile(os.Environ(), files), expanded
      against the process environment as it is: no PWD is synthesized here
      (that is toProjectOptions'), so ${PWD:-default} takes the default when
      the process has no PWD.
    Raises EnvUnreadable where compose would fail."""
    process_env = dict(process_env or {})
    if any(_remote(p) for p in config_paths):
        return process_env
    files = env_files(compose_dir, process_env, config_paths, normalized=False)
    env = dict(process_env)
    for name, value in _read_env_files(files, process_env).items():
        if name.startswith("COMPOSE_") and name not in process_env:
            env[name] = value
    return env


def first_environment(compose_dir: str, process_env: Optional[Dict[str, str]],
                      config_paths: Sequence[str] = ()) -> Dict[str, str]:
    """The project environment of docker/compose's toProjectOptions (cmd/
    compose/compose.go) right after its first cli.WithEnvFiles /
    cli.WithDotEnv, before WithConfigFileEnv picks the compose files: what
    file selection (compose_file_dir) reads. It runs after setEnvWithDotEnv
    changed the process environment (dotenv_process_env: the .env's COMPOSE_*
    names, expanded without a synthesized PWD), so: cli.WithOsEnv (that
    environment, which always wins), PWD when the process has none
    (toProjectOptions' cli.WithEnv(PWD=os.Getwd())), then the values of
    env_files() for names not already set (the explicit files of the
    original process environment's COMPOSE_ENV_FILES, ExpandUser'd;
    COMPOSE_DISABLE_ENV_FILE as setEnvWithDotEnv may have set it;
    dotenv.GetEnvFromFile with this environment, PWD included;
    Environment.Merge keeps what is set)."""
    process_env = dict(process_env or {})
    os_env = dotenv_process_env(compose_dir, process_env, config_paths)
    env = dict(os_env)
    if "PWD" not in env:
        env["PWD"] = _getwd(compose_dir, os_env)
    files = env_files(compose_dir, os_env, config_paths, explicit=_explicit_env_files(process_env))
    for name, value in _read_env_files(files, env).items():
        env.setdefault(name, value)
    return env


def compose_file_dir(compose_dir: str, process_env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The project working directory compose resolves without -f, ported
    from compose-go (cli/options.go) as docker/compose's toProjectOptions
    runs it in compose_dir with process_env (the environment controllerd
    hands it), after setEnvWithDotEnv:

    - WithConfigFileEnv: COMPOSE_FILE set in first_environment() (the
      process environment and the COMPOSE_* names setEnvWithDotEnv copied
      into it, else the env files read before any compose file was chosen:
      compose_dir/.env, COMPOSE_ENV_FILES, or none with
      COMPOSE_DISABLE_ENV_FILE; never a parent directory's .env, read only
      later) means its entries, split on COMPOSE_PATH_SEPARATOR (default
      os.pathsep), are the files; acceptComposeFile makes a local entry
      absolute against the process's working directory (filepath.Abs).
      GetWorkingDir then takes the directory of the first entry that is not
      "-" (stdin); none means the working directory. Any remote entry
      (_remote), first or later, answers None: the remote loader makes the
      downloaded copy's directory (a cache directory) the project's working
      directory, which can't be predicted.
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
        entries = first["COMPOSE_FILE"].split(sep)
        if any(_remote(e) for e in entries if e != "-"):
            # compose-go's loader takes the project's working directory from
            # a remote file's downloaded copy wherever it sits in the list
            # (a remote override after a local file too): unpredictable.
            return None  # the remote loader's download directory
        return _first_config_dir(entries, cwd)  # GetWorkingDir
    pwd = cwd  # WithDefaultConfigPath
    while True:
        if any(_found(os.path.join(pwd, name)) for name in DEFAULT_FILE_NAMES):  # findFiles
            return pwd
        parent = os.path.dirname(pwd)
        if parent == pwd:
            return cwd
        pwd = parent


def expected_working_dir(target: ComposeTarget, compose_dir: str,
                         process_env: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The working_dir label compose gives the containers it creates for this
    selection, canonicalised: the first file's directory with FILES set,
    otherwise compose_file_dir() (process_env: the environment compose gets).
    None: COMPOSE_FILE's first file is remote, so it can't be predicted
    (target_problems then wants one label shared by the project's containers)."""
    if target.files:
        return _real(os.path.dirname(target.files[0]))
    found = compose_file_dir(compose_dir, process_env)
    return None if found is None else _real(found)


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


def _unclaimed_services(project: str, wanted: set, containers: Sequence[dict], problems: List[str]) -> set:
    """With COMPOSE_FILE's first file remote, the real stack's containers
    carry the download cache's directory as their working_dir, which
    controllerd can't predict. When the effective project has no container
    Compose manages at all, Compose containers of another project with one
    of the wanted services mean the selection points at the wrong project:
    appended to problems, one per such project; returns those projects. A
    fresh stack whose services no other project has passes."""
    if any(labels.get(PROJECT_LABEL, "") == project for _n, _s, labels in _managed(containers)):
        return set()
    others: Dict[str, List[str]] = {}
    for name, service, labels in _checked(containers, wanted):
        others.setdefault(labels.get(PROJECT_LABEL, ""), []).append(f"{name} (service {service})")
    for other, found in sorted(others.items()):
        problems.append(
            f"project {project!r} has no containers Compose manages, but {', '.join(sorted(found))} "
            f"belong{'s' if len(found) == 1 else ''} to Compose project {other!r} (label {PROJECT_LABEL}): "
            "COMPOSE_FILE's first file is remote, so Compose works in the directory of its downloaded copy, which "
            "doesn't tell the projects apart: the selection points at the wrong project. Set "
            f"CONTROLLERD_COMPOSE_PROJECT={other} if that is the stack controllerd manages"
        )
    return set(others)


def target_problems(
    target: ComposeTarget, project: str, working_dir: Optional[str], services: Sequence[str],
    containers: Sequence[dict], also: Sequence[str] = (), compose_dir: str = "",
) -> List[str]:
    """Why the live containers don't match the selection (empty: they do).

    project: the effective project (`config --format json`'s top-level
    name); working_dir: expected_working_dir(); containers: `docker
    inspect` items (Name, Config.Labels) of every container with a compose
    service label, daemon-wide. Only containers carrying CONFIG_HASH_LABEL
    count, for every rule (docker/compose's getDefaultFilters: the ones it
    manages and acts on; a `docker run` of an image Compose built, like the
    self-update helper, inherits the image's project and service labels but
    not that one), and `docker compose run` one-offs are left out of every
    rule. Containers of other services are not looked at: `up` never
    removes orphans for controllerd (NO_ORPHAN_REMOVAL), so it leaves them
    alone. For the services acted on (services), every container of
    the project (running or not) must carry working_dir, and with FILES set,
    config_files naming FILES (same_files); without FILES, config_files is
    not compared (a container started directly from an included file is
    fine). also: services checked stack-wide (before an update fetches),
    with every rule but the config_files one. A container of another
    project with one of these services and the same working directory means
    the selection points at the wrong project. A service with no container
    at all is fine: compose creates it.

    working_dir None (COMPOSE_FILE's first file is remote, so compose's
    working directory is the downloaded copy's, see compose_file_dir):
    instead of an expected directory, every container of the project for
    these services must carry the same working_dir label, and the
    wrong-project rule looks for compose_dir and that label; and when the
    project has no container Compose manages at all, any Compose container
    of another project with one of these services refuses
    (_unclaimed_services)."""
    full = set(services)
    wanted = full | set(also)
    problems: List[str] = []
    files_label = ",".join(target.files)
    remote = working_dir is None
    if remote:
        shared: Dict[str, List[str]] = {}  # canonical working_dir label -> containers
        for name, _service, labels in _checked(containers, wanted):
            their_dir = labels.get(WORKING_DIR_LABEL, "")
            if labels.get(PROJECT_LABEL, "") == project and their_dir:
                shared.setdefault(_real(their_dir), []).append(name)
        if len(shared) > 1:
            found = "; ".join(f"{d} ({', '.join(sorted(n))})" for d, n in sorted(shared.items()))
            problems.append(
                f"the containers of project {project!r} carry different {WORKING_DIR_LABEL} labels ({found}): "
                "COMPOSE_FILE's first file is remote, so Compose works in the directory of its downloaded copy "
                "and controllerd can only check that they all share one; recreate them from one selection, or "
                "name local files (COMPOSE_FILE or CONTROLLERD_COMPOSE_FILES)"
            )
        look_for = set(shared) | ({_real(compose_dir)} if compose_dir else set())
        expected = "one directory shared by the project's containers (COMPOSE_FILE's first file is remote)"
        reported = _unclaimed_services(project, wanted, containers, problems)
    else:
        look_for = {working_dir}
        expected = working_dir
        reported = set()
    for name, service, labels in _checked(containers, wanted):
        their_project = labels.get(PROJECT_LABEL, "")
        their_dir = labels.get(WORKING_DIR_LABEL, "")
        if their_project != project:
            if their_project in reported:
                continue  # named by _unclaimed_services
            if their_dir and _real(their_dir) in look_for:
                problems.append(
                    f"container {name} (service {service}) belongs to Compose project {their_project!r} "
                    f"(label {PROJECT_LABEL}) and was started from the same directory {_real(their_dir)}, but the "
                    f"selection resolves to project {project!r}: it points at the wrong project. Set "
                    f"CONTROLLERD_COMPOSE_PROJECT={their_project} if that is the stack controllerd manages"
                )
            continue
        if not their_dir:
            problems.append(
                f"container {name} (service {service}) has no {WORKING_DIR_LABEL} label (expected {expected}): "
                "it was not created by Compose for this selection; recreate it by hand, or fix the selection"
            )
        elif not remote and _real(their_dir) != working_dir:
            fix = ("set CONTROLLERD_COMPOSE_FILES so its first file is in the directory the stack was started from"
                   if target.files else
                   "set CONTROLLERD_COMPOSE_DIR (or CONTROLLERD_COMPOSE_FILES) to how the stack was started")
            problems.append(
                f"container {name} (service {service}): label {WORKING_DIR_LABEL} is {their_dir}, expected "
                f"{working_dir}; {fix}, or CONTROLLERD_COMPOSE_PROJECT if this is another project"
            )
        if target.files and service in full:
            found = labels.get(CONFIG_FILES_LABEL, "")
            if not same_files(found, target.files):
                problems.append(
                    f"container {name} (service {service}): label {CONFIG_FILES_LABEL} is {found or '(none)'}, "
                    f"expected {files_label} (CONTROLLERD_COMPOSE_FILES); set CONTROLLERD_COMPOSE_FILES to the "
                    "files it was started with, in order, or leave it unset with "
                    "CONTROLLERD_COMPOSE_ENV_MODE=inherit"
                )
    return problems
