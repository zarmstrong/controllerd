"""Variables the console's self-update helper treats on its own (stdlib only).

The helper (ops.Ops._self_update) is a `docker run` of the console's image
that gets the console's process environment by name, except these: the
container's own variables (the helper container has its own values) and the
ones controllerd sets for the helper itself (different values there), and
the ones the helper's `sh -c` sets or resets before it execs (SHELL_SET). Shared
by ops.py (the helper's launch) and config.py, which refuses them in
CONTROLLERD_COMPOSE_ENV_PASSTHROUGH: a console build and a self-update build
would interpolate different values. And the helper's whole process
environment (helper_process_env: the image's, what `-e` gives it, Docker's
defaults, what its shell sets), which the console compares, after the
compose policy, with its own before launching it (parity_differences). The
helper's own script and the names of controllerd's compose settings (and
the private names the helper gets them under) are here too.
"""

import os
import re
from typing import Dict, Iterable, List, Set, Tuple

# The console container's own variables, not the environment it was given.
CONTAINER_ENV = {"HOSTNAME", "HOME", "PATH", "PWD", "OLDPWD", "SHLVL", "_", "TERM", "GPG_KEY"}
# Set by the console for the helper (`-e NAME=value`), to the helper's values.
HELPER_SET = {"CONTROLLERD_DATA_DIR", "CONTROLLERD_COMPOSE_DIR", "CONTROLLERD_SELF_SERVICE",
              "CONTROLLERD_REPO_ROOT", "CONTROLLERD_IN_CONTAINER"}

# The helper starts through `sh -c` (HELPER_SCRIPT, below) before it execs
# controllerd: /bin/sh in the image (python:*-slim, Debian) is dash, which
# like busybox ash and any POSIX sh owns these variables. dash resets IFS,
# OPTIND, PPID and PWD at startup whatever the environment says (and fails
# on a non-numeric OPTIND before running anything); the others are the
# shell's own too (prompts, LINENO, SHLVL and `_` that other shells set),
# so the helper's values are the shell's, not the console's. Not in
# CONTAINER_ENV (whose contents tests/compat freezes): config.py refuses
# them in CONTROLLERD_COMPOSE_ENV_PASSTHROUGH alongside it.
SHELL_SET = {"IFS", "OPTIND", "PPID", "PS1", "PS2", "PS4", "LINENO", "PWD", "OLDPWD", "SHLVL", "_"}

# How the helper container starts (ops.Ops._self_update runs it as
# `sh -c HELPER_SCRIPT sh <log> controllerd ...`): values travel as
# positional arguments, never inside the script text.
HELPER_SCRIPT = 'log=$1; shift; exec "$@" >"$log" 2>&1'

_SEPARATORS = ";&|\n()"
# Reserved words a command may follow (`then a=1`, `do a=1`, `! a=1 cmd`).
_RESERVED = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "case", "esac"}
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=")


def script_assignments(script: str) -> Set[str]:
    """The names a shell script assigns: the NAME= words at the start of
    each command (after any reserved words), and a `for NAME` loop's
    variable. Deliberately simple: commands split at ; & | newlines and
    parentheses outside quotes; enough for HELPER_SCRIPT, whose assignments
    the helper's process environment gets instead of the console's."""
    commands, current, quote, i = [], [], "", 0
    while i < len(script):
        ch = script[i]
        if ch == "\\" and quote != "'":
            current.append(script[i:i + 2])
            i += 2
            continue
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in _SEPARATORS:
            commands.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    commands.append("".join(current))
    names: Set[str] = set()
    for command in commands:
        words = command.split()
        while words and words[0] in _RESERVED:
            words.pop(0)
        if len(words) >= 2 and words[0] == "for" and _ASSIGNMENT.fullmatch(words[1] + "="):
            names.add(words[1])
            continue
        for word in words:
            m = _ASSIGNMENT.match(word)
            if not m:
                break
            names.add(m.group(1))
    return names


# Assigned by HELPER_SCRIPT itself before it execs controllerd (`log`): read
# from the script, so an edit of it can't leave one out. config.py refuses
# them in CONTROLLERD_COMPOSE_ENV_PASSTHROUGH alongside SHELL_SET.
SCRIPT_SET = frozenset(script_assignments(HELPER_SCRIPT))

# controllerd's own settings for the Compose target (config.Settings.from_env
# reads them from the process environment, else from controllerd's .env
# file). The helper gets the values the console used under the private
# names (HELPER_SETTING_NAMES, composeenv.ComposeTarget.helper_env): the
# console's .env file may be one the helper can't read, and under their own
# names they would reach the helper's Compose (inherit mode) where the
# console's Compose never saw them. The real names reach the helper only as
# any other variable does: when they are in the console's process environment.
SETTING_NAMES: Tuple[str, ...] = (
    "CONTROLLERD_COMPOSE_ENV_MODE", "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH",
    "CONTROLLERD_COMPOSE_PROJECT", "CONTROLLERD_COMPOSE_FILES",
)
HELPER_SETTING_NAMES: Dict[str, str] = {
    name: "CONTROLLERD_HELPER_" + name[len("CONTROLLERD_"):] for name in SETTING_NAMES
}

# Docker sets these in a container whose environment (image ENV, then
# `docker run -e`) has none (helper_value). The helper never gets the
# console's (CONTAINER_ENV).
HELPER_DEFAULTED = ("HOME", "PATH")
# What Docker gives a Linux container whose image sets no PATH
# (moby oci.DefaultPathEnv).
DOCKER_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class _Unknowable:
    """A value only the helper's container or shell knows (its HOSTNAME, a
    variable its shell sets): equal to no value the console has."""

    def __init__(self, what: str):
        self.what = what

    def __eq__(self, other):
        return False

    __hash__ = object.__hash__

    def __repr__(self):
        return f"<{self.what}>"


CONTAINER_OWN = _Unknowable("the helper container's own")
SHELL_OWN = _Unknowable("set by the helper's shell")

# Left out of the console's check that its Compose environment and the
# helper's match (parity_differences): different by design. HOSTNAME is the
# container's own; and the names controllerd itself defines, which describe
# controllerd, not the stack: HELPER_SET (the helper's values), the compose
# settings (SETTING_NAMES: they reach the helper under private names Compose
# never sees, HELPER_SETTING_NAMES, which are left out too). The callers add
# the rest of controllerd's own settings (config.CONTROLLERD_NAMES: what
# config.Settings.from_env reads). Any other CONTROLLERD_* name is compared
# like every other variable (CONTROLLERD_COMPOSE_ENV_PASSTHROUGH can't name
# one, but inherit mode hands Compose all of them).
PARITY_IGNORED = frozenset({"HOSTNAME"} | HELPER_SET | set(SETTING_NAMES) | set(HELPER_SETTING_NAMES.values()))

# What a shell variable name is (POSIX "Name"). dash, the image's /bin/sh,
# imports only environment entries whose name is one (var.c's INIT block:
# setvareq only when endofname(), parser.c, reaches the '='; is_name and
# is_in_name are `_` and isalpha/isalnum, in the C locale as dash never
# calls setlocale), and execs with only the variables it holds (exec.c
# shellexec, var.c environment/listvars). So the helper's controllerd never
# gets any other name: `APP.TAG`, `A-B`, `9X` or non-ASCII ones are gone.
SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _image_env(config: dict) -> dict:
    env = {}
    for entry in config.get("Env") or []:
        if not isinstance(entry, str):
            raise ValueError("the image's Config.Env isn't a list of NAME=value strings")
        name, sep, value = entry.partition("=")
        if sep:
            env[name] = value
    return env


def _user_home(user: str) -> str:
    """Docker's HOME for a container whose environment has none (docker run
    reference: "HOME: set based on the value of USER"; runc's user lookup):
    the user's home in the image's /etc/passwd (this console's own: the
    helper runs its image), "/" for a numeric uid it doesn't list; root
    when the image names no user."""
    import pwd

    name = (user or "").split(":", 1)[0] or "root"
    try:
        entry = pwd.getpwuid(int(name)) if name.isdigit() else pwd.getpwnam(name)
    except KeyError:
        if name.isdigit():
            return "/"
        raise LookupError(f"the image's user {name!r} isn't in /etc/passwd") from None
    return entry.pw_dir


def helper_value(name: str, config: dict) -> str:
    """The value of name (HELPER_DEFAULTED) in a container of the image
    whose `docker image inspect` Config is config, run with no -e for it:
    the image's own (ENV), else Docker's default."""
    if not isinstance(config, dict):
        raise ValueError("the image's Config isn't an object")
    env = _image_env(config)
    if name in env:
        return env[name]
    if name == "PATH":
        return DOCKER_DEFAULT_PATH
    if name == "HOME":
        user = config.get("User") or ""
        if not isinstance(user, str):
            raise ValueError("the image's Config.User isn't a string")
        return _user_home(user)
    raise ValueError(f"no Docker default for {name}")


def _dash_pwd(imported: object, workdir: str) -> str:
    """The PWD dash exports at startup (var.c init, cd.c setpwd): the one
    it was given when that is absolute and names the working directory,
    else the physical working directory. Read on the console's filesystem:
    the helper runs the console's image, with the same /opt mount."""
    if isinstance(imported, str) and imported.startswith("/"):
        try:
            a, b = os.stat(imported), os.stat(workdir)
            if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino):
                return imported
        except OSError:
            pass
    return os.path.realpath(workdir)


def helper_process_env(config: dict, given: Dict[str, str]) -> Dict[str, object]:
    """The process environment controllerd starts with in the self-update
    helper: a `docker run` of the image whose `docker image inspect` Config
    is config, with the variables its `-e` options give it (given).

    The image's Config.Env, overlaid with given; then what Docker adds:
    HOSTNAME (the container's own, CONTAINER_OWN) and HELPER_DEFAULTED when
    still unset (helper_value); then what its `sh -c` (HELPER_SCRIPT; dash
    in the image) does before it execs controllerd: it drops every name
    that isn't a shell variable name (SHELL_NAME), it exports PWD, the
    working directory (Config.WorkingDir, else "/"; _dash_pwd), and the
    variables it sets or resets (SHELL_SET) or its script assigns
    (SCRIPT_SET) get the shell's values (SHELL_OWN) when it was given them.
    ValueError: config isn't what docker reports; LookupError: its user
    isn't in /etc/passwd."""
    if not isinstance(config, dict):
        raise ValueError("the image's Config isn't an object")
    workdir = config.get("WorkingDir") or "/"
    if not isinstance(workdir, str):
        raise ValueError("the image's Config.WorkingDir isn't a string")
    env: Dict[str, object] = dict(_image_env(config))
    env.update(given)
    env["HOSTNAME"] = CONTAINER_OWN
    for name in HELPER_DEFAULTED:
        if name not in env:
            env[name] = helper_value(name, config)
    # The shell's import: only shell variable names survive it.
    env = {name: value for name, value in env.items() if SHELL_NAME.fullmatch(name)}
    for name in (SHELL_SET | SCRIPT_SET) - {"PWD"}:
        if name in env:
            env[name] = SHELL_OWN
    env["PWD"] = _dash_pwd(env.get("PWD"), workdir)
    return env


def parity_differences(console: Dict[str, object], helper: Dict[str, object],
                       ignored: Iterable[str] = ()) -> List[str]:
    """The names (sorted) whose value differs between two Compose
    environments, or that only one of them has; PARITY_IGNORED and ignored
    (controllerd's other own settings: config.CONTROLLERD_NAMES) left out,
    exactly those names."""
    skip = PARITY_IGNORED | frozenset(ignored)
    return sorted(
        n for n in set(console) | set(helper)
        if n not in skip and ((n in console) != (n in helper) or console.get(n) != helper.get(n))
    )
