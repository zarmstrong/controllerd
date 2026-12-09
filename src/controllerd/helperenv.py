"""Variables the console's self-update helper treats on its own (stdlib only).

The helper (ops.Ops._self_update) is a `docker run` of the console's image
that gets the console's process environment by name, except these: the
container's own variables (the helper container has its own values) and the
ones controllerd sets for the helper itself (different values there), and
the ones the helper's `sh -c` sets or resets before it execs (SHELL_SET). Shared
by ops.py (the helper's launch) and config.py, which refuses them in
CONTROLLERD_COMPOSE_ENV_PASSTHROUGH: a console build and a self-update build
would interpolate different values. HOME and PATH are among them, and
compose gets them in both modes anyway: the console checks that the helper's
(from its image, helper_value) equal its own before launching it. The
helper's own script and the names of controllerd's compose settings (and
the private names the helper gets them under) are here too.
"""

import re
from typing import Dict, Set, Tuple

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

# Of CONTAINER_ENV, the ones compose gets (composeenv: both modes hand them
# on) and interpolates: the helper's come from its image, else from Docker's
# defaults (helper_value), and must equal the console's
# (ops.Ops._verify_helper_env).
HELPER_DEFAULTED = ("HOME", "PATH")
# What Docker gives a Linux container whose image sets no PATH
# (moby oci.DefaultPathEnv).
DOCKER_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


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
