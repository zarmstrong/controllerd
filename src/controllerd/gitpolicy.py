"""The git configuration controllerd imposes on every git process (stage 4a;
stdlib only, the bare CLI uses it).

Every git command controllerd runs (gitrepo.py: discovery, checks, fetches,
merges, switches, build reads, the checkout lock's common-dir read, the ref
watch's ls-remote; tools/owner_audit_child.py's own queries) gets its
environment from git_env(): procs.base_env() (no prompts, the strict
GIT_SSH_COMMAND where the image sets it, LC_ALL=C) plus a protected config
overlay passed as GIT_CONFIG_COUNT / GIT_CONFIG_KEY_<n> / GIT_CONFIG_VALUE_<n>.
It is built here in code, so the console, `docker exec controllerd
controllerd ...`, the host CLI and the self-update helper all get it,
whatever their entrypoint or image config (docker/gitconfig no longer trusts
or rewrites anything).

The installed git must be MIN_GIT (2.37) or later: transfer.credentialsInUrl
is that version's, and an older git ignores it and connects with the
credentials. git_env() asks `git version` once per process (git_version:
from the root directory, no GIT_* variable or config file, within
VERSION_TIMEOUT, under the cancel token and grace of the git command that
needs it; a cancelled read caches nothing; one read at a time, others wait
for it) and refuses (GitTooOld, a GitPolicyError) with an older or
unreadable one: no git command runs.

The overlay:
- transfer.credentialsInUrl=die, always: git refuses to use a remote URL
  that carries a password (before connecting anywhere).
- url.git@github.com:.insteadOf=https://github.com/, only when
  CONTROLLERD_GITHUB_SSH_REWRITE is true in this process's environment
  (os.environ, never the .env file: the console gets it from its compose
  env_file; the host CLI keeps the host's own transport unless the owner
  exports it in the shell).
- safe.directory: an empty value first, then one entry per
  CONTROLLERD_GIT_SAFE_DIRECTORIES entry (config.Settings, handed over by
  configure()). Git reads safe.directory only from protected config
  (system, global and command-line, which this overlay is) and an empty
  value resets the list collected so far, so the reset drops whatever the
  system or global config (or an inherited overlay) trusted, `*` included:
  what controllerd trusts is exactly its setting. With the setting empty,
  git's own ownership rule applies (the checkout must belong to the user
  controllerd runs as). An entry ending in /* (everything under a
  directory) needs git 2.46 or later: with an older git every git command
  refuses (GitPolicyError) rather than pass an entry git would misread.

"Protected": process config already in the environment (GIT_CONFIG_COUNT
entries, then GIT_CONFIG_PARAMETERS, which is how `git -c` passes config
on, in the order git itself applies them) is kept, but moved in front of
controllerd's entries, all in GIT_CONFIG_COUNT form; GIT_CONFIG_PARAMETERS is
removed (git applies it after GIT_CONFIG_COUNT, so it would win). Later
entries win for single-valued keys, so an inherited entry can't override
controllerd's. An inherited overlay that is malformed (a count that isn't a
number, a missing key or value, a key git rejects: no section or variable
name, a character git doesn't allow there (valid_key, git's own rules), a
GIT_CONFIG_PARAMETERS git couldn't parse) is dropped as a whole, with a
warning naming the variable (never a value): git would refuse to run at all
with it.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple

from . import procs
from .config import GIT_SAFE_DIRECTORIES, ConfigError, parse_bool

SSH_REWRITE = "CONTROLLERD_GITHUB_SSH_REWRITE"
# The oldest git controllerd runs: transfer.credentialsInUrl (the overlay's
# refusal of remote URLs with a password) is git 2.37's; an older git
# ignores the key and connects with the credentials.
MIN_GIT = (2, 37)
# Git whose safe.directory understands a trailing /* (everything under it).
PREFIX_TRUST_GIT = (2, 46)
# Seconds `git version` may run (git_version); it reads nothing, so a slow
# one is stalled.
VERSION_TIMEOUT = 10.0
# Seconds a caller waits for another caller's running probe: VERSION_TIMEOUT
# plus a timed-out probe's cleanup with procs' default grace (the group's
# SIGTERM-to-SIGKILL grace, then pipe holders, at most 2 * 5 + 2), and margin.
VERSION_WAIT = VERSION_TIMEOUT + procs.GRACE + 12.0 + 8.0
# How often such a waiter checks its own cancel token.
WAIT_SLICE = 0.05
# Upper bound for an inherited GIT_CONFIG_COUNT (git's own is INT_MAX).
MAX_INHERITED = 1000

CREDENTIALS_IN_URL = ("transfer.credentialsInUrl", "die")
GITHUB_SSH = ("url.git@github.com:.insteadOf", "https://github.com/")

COUNT = "GIT_CONFIG_COUNT"
PARAMETERS = "GIT_CONFIG_PARAMETERS"
_KEY = "GIT_CONFIG_KEY_"
_VALUE = "GIT_CONFIG_VALUE_"


class GitError(Exception):
    """A git command failed (gitrepo.GitError is this class). Its message
    went through redact.clean: no URL credentials or secret values."""


class GitPolicyError(GitError):
    """controllerd's git policy can't be applied (an invalid
    CONTROLLERD_GITHUB_SSH_REWRITE, a git older than MIN_GIT, a /* entry
    on a git that doesn't understand it): no git command runs. Names
    settings, never values."""


class GitTooOld(GitPolicyError):
    """The installed git is older than MIN_GIT (or its version can't be
    read): controllerd runs no git command with it."""


_state: Dict[str, object] = {"safe": ()}
_version_lock = threading.Lock()
_version: Dict[str, object] = {}  # "value": the installed git's (major, minor, patch) or None
_warned: set = set()


def configure(settings) -> None:
    """Adopt settings' CONTROLLERD_GIT_SAFE_DIRECTORIES for every later git
    command of this process, and check CONTROLLERD_GITHUB_SSH_REWRITE now
    (config.Settings.from_env calls this: ConfigError, naming the variable,
    on an invalid value)."""
    _state["safe"] = tuple(settings.git_safe_directories)
    ssh_rewrite()


def reset() -> None:
    """Back to the defaults (tests): no trusted directories, version unknown."""
    _state["safe"] = ()
    with _version_lock:
        _version.clear()
    _warned.clear()


def safe_directories() -> Tuple[str, ...]:
    return tuple(_state["safe"])  # type: ignore[arg-type]


def ssh_rewrite() -> bool:
    """CONTROLLERD_GITHUB_SSH_REWRITE, from this process's environment only
    (deliberately not config._get: the app's .env file never turns it on).
    ConfigError on a value that isn't a boolean."""
    return parse_bool(os.environ.get(SSH_REWRITE), SSH_REWRITE, False)


# -- the installed git's version ------------------------------------------------------

_VERSION_RE = re.compile(r"git version (\d+)\.(\d+)(?:\.(\d+))?")


def parse_version(text: str) -> Optional[Tuple[int, int, int]]:
    """(major, minor, patch) from `git version` output ("git version
    2.43.0", "git version 2.39.5 (Apple Git-154)", "2.45.1.windows.1");
    None when it can't be read (treated as too old)."""
    m = _VERSION_RE.match((text or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def _version_env() -> Dict[str, str]:
    """The environment `git version` runs in: procs.base_env() with no GIT_*
    variable (no repository, work tree, index, object store, trace file or
    process config from outside) and no config file (system or global)
    read. `git version` needs none of them, and it runs before the version
    is known to handle controllerd's overlay."""
    env = {k: v for k, v in procs.base_env().items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def _probe(cancel: Optional[procs.CancelToken], grace: float) -> Optional[Tuple[int, int, int]]:
    """One `git version` run (see git_version). Raises Cancelled."""
    try:
        res = procs.run(["git", "version"], cwd=os.sep, timeout=VERSION_TIMEOUT, env=_version_env(),
                        cancel=cancel, grace=grace)
    except OSError:
        return None
    return parse_version(res.stdout) if res.returncode == 0 and isinstance(res.stdout, str) else None


def git_version(cancel: Optional[procs.CancelToken] = None,
                grace: float = procs.GRACE) -> Optional[Tuple[int, int, int]]:
    """The installed git's version, asked once per process: `git version`
    from the root directory (no checkout around it to discover) with
    _version_env (no repository or config file), within VERSION_TIMEOUT.
    None when it can't be read (treated as too old).

    The probe runs under the cancel token and grace of the git call that
    needs it (review round 3): a job's Cancel or the ref watcher's shutdown
    stops it (procs.Cancelled raised, nothing cached: a later call probes
    again). One probe at a time: a caller that finds one running waits for
    it (in short slices, checking its own token: Cancelled), at most
    VERSION_WAIT; when the probe ends with a version, that's the answer;
    when it was cancelled, the waiter runs its own probe. A waiter whose
    wait runs out gets GitPolicyError (nothing cached; the probe goes on
    and caches its result)."""
    while True:
        with _version_lock:
            if "value" in _version:
                return _version["value"]  # type: ignore[return-value]
            running = _version.get("probe")
            if running is None:
                running = _version["probe"] = threading.Event()
                mine = True
            else:
                mine = False
        if not mine:
            give_up = time.monotonic() + VERSION_WAIT
            while not running.wait(min(WAIT_SLICE, max(0.0, give_up - time.monotonic()))):
                if cancel is not None:
                    cancel.check()
                if time.monotonic() >= give_up:
                    raise GitPolicyError(
                        f"git's version is still being read (`git version`, started by another git command, "
                        f"for more than {VERSION_WAIT:.0f}s): no git command runs until it is known; try again")
            if cancel is not None:
                cancel.check()
            continue  # its result is cached, or it was cancelled: probe again
        try:
            found = _probe(cancel, grace)
        except BaseException:
            # Cancelled (or interrupted): nothing cached, a later call probes again.
            with _version_lock:
                _version.pop("probe", None)
            running.set()
            raise
        with _version_lock:
            _version["value"] = found
            _version.pop("probe", None)
        running.set()
        return found


def _shown_version(found: Optional[Tuple[int, int, int]]) -> str:
    return ".".join(map(str, found)) if found else "of a version controllerd can't read"


def check_git(cancel: Optional[procs.CancelToken] = None, grace: float = procs.GRACE) -> None:
    """GitTooOld unless the installed git is MIN_GIT or later (asked once
    per process, git_version, under cancel and grace: those of the git
    command about to run): before any git command that could reach a
    remote or read a checkout, which is every one git_env() is built for."""
    found = git_version(cancel=cancel, grace=grace)
    if found is None or found[:2] < MIN_GIT:
        need = ".".join(map(str, MIN_GIT))
        raise GitTooOld(
            f"controllerd needs git {need} or later and this git is {_shown_version(found)}: older git ignores "
            f"transfer.credentialsInUrl, which keeps it from using a remote URL with a password in it. "
            f"Install git {need} or later (docs/getting-started.md, Requirements)")


def _check_prefix_trust(safe: Sequence[str], cancel: Optional[procs.CancelToken] = None,
                        grace: float = procs.GRACE) -> None:
    first = next((i for i, e in enumerate(safe) if e.endswith("/*")), None)
    if first is None:
        return
    found = git_version(cancel=cancel, grace=grace)
    if found is None or found[:2] < PREFIX_TRUST_GIT:
        have = _shown_version(found)
        need = ".".join(map(str, PREFIX_TRUST_GIT))
        raise GitPolicyError(
            f"{GIT_SAFE_DIRECTORIES}[{first}] ends in /* (everything under a directory), which needs git {need} "
            f"or later, and this git is {have}: list each checkout's exact path instead")


# -- the overlay ---------------------------------------------------------------------------

def overlay(cancel: Optional[procs.CancelToken] = None, grace: float = procs.GRACE) -> List[Tuple[str, str]]:
    """controllerd's own (key, value) entries, in order (GitPolicyError
    when they can't be built, GitTooOld on a git older than MIN_GIT;
    Cancelled when cancel fires while the version is read)."""
    try:
        rewrite = ssh_rewrite()
    except ConfigError as exc:
        raise GitPolicyError(str(exc)) from None
    check_git(cancel, grace)  # (before any entry: an older git ignores CREDENTIALS_IN_URL)
    entries = [CREDENTIALS_IN_URL]
    if rewrite:
        entries.append(GITHUB_SSH)
    safe = safe_directories()
    _check_prefix_trust(safe, cancel, grace)
    # The reset first (see the module docstring), then the setting's.
    entries.append(("safe.directory", ""))
    entries.extend(("safe.directory", entry) for entry in safe)
    return entries


def _warn(name: str) -> None:
    if name in _warned:
        return
    _warned.add(name)
    try:
        print(f"controllerd: ignoring the inherited {name}: git couldn't parse it (dropped as a whole; "
              "its values aren't shown)", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # a closed stderr must not stop the git command


def _keychar(c: str) -> bool:
    # git's iskeychar(): an ASCII letter or digit (git's ctype is ASCII
    # only), or '-'.
    return c == "-" or (c.isascii() and c.isalnum())


def valid_key(key: str) -> bool:
    """Whether git accepts key as a config key, as git_config_parse_key()
    (config.c) decides: a section of letters, digits and '-' up to the first
    '.'; an optional subsection, anything but a newline (NUL can't be in an
    environment), up to the last '.'; then a variable name, a letter, then
    letters, digits and '-' (the section and name are matched without
    regard to case). No '.', a '.' first or last: refused. git refuses to
    run at all with a process config entry it rejects ("unable to parse
    command-line config")."""
    last = key.rfind(".")
    if last <= 0 or last == len(key) - 1:
        return False  # no section, or no variable name
    dot = False
    for i, c in enumerate(key):
        if c == ".":
            dot = True
        if not dot or i > last:
            if not _keychar(c) or (i == last + 1 and not c.isalpha()):
                return False
        elif c == "\n":
            return False
    return True


def _count_entries(env: Dict[str, str]) -> Optional[List[Tuple[str, str]]]:
    """GIT_CONFIG_COUNT's entries as git reads them; None when git would
    refuse them (a count that isn't a number, a missing or empty key, a key
    git rejects: valid_key, a missing value)."""
    raw = env.get(COUNT, "")
    if raw == "":
        return []  # git reads an empty count as 0
    if not re.fullmatch(r"[0-9]{1,9}", raw) or int(raw) > MAX_INHERITED:
        return None
    out = []
    for i in range(int(raw)):
        key, value = env.get(f"{_KEY}{i}"), env.get(f"{_VALUE}{i}")
        if not key or value is None or not valid_key(key):
            return None
        out.append((key, value))
    return out


def _sq_step(text: str, i: int) -> Tuple[Optional[str], int]:
    """git's sq_dequote_step: a single-quoted word starting at i (with
    '\\'' and '\\!' resuming the quote). Returns (word, index after it) or
    (None, _) when malformed; index len(text) at the end of the string."""
    if i >= len(text) or text[i] != "'":
        return None, i
    out = []
    i += 1
    while True:
        if i >= len(text):
            return None, i  # unterminated
        c = text[i]
        if c != "'":
            out.append(c)
            i += 1
            continue
        i += 1  # out of the quote
        if i + 2 < len(text) and text[i] == "\\" and text[i + 1] in "'!" and text[i + 2] == "'":
            out.append(text[i + 1])
            i += 3
            continue
        return "".join(out), i


def parse_parameters(text: str) -> Optional[List[Tuple[str, str]]]:
    """GIT_CONFIG_PARAMETERS ('key=value' words, or 'key'='value' and
    'key'= since git 2.31) as git parses it; None when git would refuse it.
    A key without a value (git's implicit true) becomes "true": a COUNT
    entry has no such form, and for the boolean keys that allow it "true"
    means the same."""
    out = []
    i = 0
    while i < len(text):
        key, i = _sq_step(text, i)
        if key is None:
            return None
        if i >= len(text) or text[i].isspace():
            name, sep, value = key.partition("=")  # old style: 'key=value' (or 'key')
            # git trims the key of this form (strbuf_trim: its isspace is
            # space, tab, CR and LF), not of the 'key'='value' one.
            out.append((name.strip(" \t\r\n"), value if sep else "true"))
        elif text[i] == "=":
            i += 1
            if i < len(text) and text[i] == "'":
                value, i = _sq_step(text, i)
                if value is None or (i < len(text) and not text[i].isspace()):
                    return None
                out.append((key, value))
            elif i >= len(text) or text[i].isspace():
                out.append((key, "true"))  # 'key'= : implicit true
            else:
                return None
        else:
            return None
        while i < len(text) and text[i].isspace():
            i += 1
    if any(not k or not valid_key(k) for k, _ in out):
        return None  # an empty key, or one git rejects (valid_key)
    return out


def _inherited(env: Dict[str, str]) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    if COUNT in env:
        entries = _count_entries(env)
        if entries is None:
            _warn(f"{COUNT}/{_KEY}<n>/{_VALUE}<n>")
        else:
            found.extend(entries)
    if PARAMETERS in env:
        entries = parse_parameters(env[PARAMETERS])
        if entries is None:
            _warn(PARAMETERS)
        else:
            found.extend(entries)
    return found


def _environment(entries: Sequence[Tuple[str, str]], source: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = procs.base_env() if source is None else dict(source)
    inherited = _inherited(env)
    for name in [k for k in env if k in (COUNT, PARAMETERS) or k.startswith((_KEY, _VALUE))]:
        del env[name]
    every = inherited + list(entries)
    for n, (key, value) in enumerate(every):
        env[f"{_KEY}{n}"] = key
        env[f"{_VALUE}{n}"] = value
    env[COUNT] = str(len(every))
    return env


def git_env(source: Optional[Dict[str, str]] = None, cancel: Optional[procs.CancelToken] = None,
            grace: float = procs.GRACE) -> Dict[str, str]:
    """The whole environment of a git command: source (default
    procs.base_env(): this process's environment, no prompts, LC_ALL=C)
    with its process config kept in front and controllerd's overlay after
    it. Raises GitPolicyError when the overlay can't be built. cancel and
    grace: the git command's own, for the first `git version` read
    (git_version: Cancelled when cancel fires during it)."""
    return _environment(overlay(cancel, grace), source)
