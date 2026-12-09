"""Variables the console's self-update helper treats on its own (stdlib only).

The helper (ops.Ops._self_update) is a `docker run` of the console's image
that gets the console's process environment by name, except these: the
container's own variables (the helper container has its own values) and the
ones controllerd sets for the helper itself (different values there), and
the ones the helper's `sh -c` sets or resets before it execs (SHELL_SET). Shared
by ops.py (the helper's launch) and config.py, which refuses them in
CONTROLLERD_COMPOSE_ENV_PASSTHROUGH: a console build and a self-update build
would interpolate different values. The helper's own script, the
environment probe that runs it in place of the helper (ops.Ops.
_verify_helper_env: what the helper's process environment really is, read
back from a throwaway container), how the probed environment is compared
with the console's (parity_differences), and the names of controllerd's
compose settings (and the private names the helper gets them under) are
here too.
"""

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
# so the helper's values may be the shell's, not the console's: an isolated
# console never names them for Compose. Not in CONTAINER_ENV (whose
# contents tests/compat freezes): config.py refuses them in
# CONTROLLERD_COMPOSE_ENV_PASSTHROUGH alongside it. Inherit mode hands
# Compose whatever the console has: the console then compares the value the
# helper really gets (the environment probe, ops.Ops._verify_helper_env).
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

# The environment probe (ops.Ops._verify_helper_env): a throwaway container
# started exactly as the helper is (ops.helper_container_args: image, `-e`
# options, `--entrypoint sh`, HELPER_SCRIPT), whose script gets PROBE_LOG as
# its log file (so the command's output is docker run's) and execs
# PROBE_COMMAND instead of controllerd: the process environment the
# helper's controllerd would start with, as a JSON object. Its name is the
# helper's with PROBE_SUFFIX (the helper prefix, so whatever finds helpers
# by name finds a probe left behind too).
PROBE_LOG = "/dev/stdout"
PROBE_COMMAND: Tuple[str, ...] = (
    "python3", "-c", "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))")
PROBE_SUFFIX = "-envprobe"


def parity_differences(console: Dict[str, str], helper: Dict[str, str],
                       ignored: Iterable[str] = ()) -> List[str]:
    """The names (sorted) whose value differs between the console's Compose
    environment and the helper's (the probed one, after the same policy),
    or that only one of them has; PARITY_IGNORED and ignored (controllerd's
    other own settings: config.CONTROLLERD_NAMES) left out, exactly those
    names. A name HELPER_SCRIPT assigns (SCRIPT_SET) differs whenever both
    have it: the script sets it from its own arguments, which the probe's
    (PROBE_LOG) and the helper's (its log file) don't share."""
    skip = PARITY_IGNORED | frozenset(ignored)
    return sorted(
        n for n in set(console) | set(helper)
        if n not in skip and ((n in console) != (n in helper) or console.get(n) != helper.get(n)
                              or n in SCRIPT_SET)
    )
