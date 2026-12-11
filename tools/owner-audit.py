#!/usr/bin/env python3
"""Compare what two controllerd revisions compute for the live deployment.

The owner runs this before every deploy-upstream merge: an "incumbent" and a
"candidate" source tree (say, two git worktrees) each compute, read-only, the
compose services, running containers, image inspection, discovery and per-repo
status (without fetching). The output is redacted, key-sorted JSON per
revision plus a diff (added/removed/changed keys).

  tools/owner-audit.py --incumbent PATH --candidate PATH [--data-dir DIR]
      [--compose-dir DIR] [--repo-root DIR] [--env-file FILE] [--out FILE]

Defaults come from the CONTROLLERD_* settings the CLI uses, as the
incumbent's Settings.from_env() resolves them from the current directory
(relative values included); both revisions then run with exactly those
paths, made absolute.

Safety (stdlib only; see AGENTS.md, "Tests and real Docker"):
- The whole audit holds <data_dir>/run.lock, through a read-only adapter
  (runlock_ro.py): the existing file is opened O_RDONLY and flocked. A
  missing lock file is refused, never created.
- Each revision runs in its own subprocess (owner_audit_child.py, python -I -B)
  with GIT_OPTIONAL_LOCKS=0, GIT_NO_LAZY_FETCH=1 (git >= 2.44 and the 2024
  security backports, e.g. Ubuntu's 2.43.0; the partial-clone block below
  doesn't depend on it),
  PYTHONDONTWRITEBYTECODE=1, every GIT_TRACE* destination off (GIT_TRACE*=0
  also overrides trace2.*Target in the system/global config) and, as its only
  process git config, CHILD_GIT_CONFIG: read-only git commands write no index,
  commit-graph or gc output, and run no gpg. It takes no lock of its own.
- No inherited GIT_* variable reaches any git command (the children's, or
  the version probe) but GIT_CONFIG_NOSYSTEM, passed through as is (it only
  removes the system config, for the guard and the commands alike). Inherited
  ones are an allowlist (check_git_env): those that only steer tracing,
  prompts, pagers, editors, ssh/http and other programs or the network
  (GIT_DROPPED: GIT_TRACE*, GIT_PAGER, GIT_EDITOR, GIT_SSH_COMMAND,
  GIT_HTTP_*, GIT_SSL_*, ...) are dropped silently; any other one refuses
  the audit up front, naming it (never its value): repository location and
  discovery (GIT_DIR, GIT_WORK_TREE, GIT_CEILING_DIRECTORIES, ...; passed on,
  they'd also make a submodule's guard read its parent's config), what git
  reads (GIT_INDEX_FILE, GIT_NO_REPLACE_OBJECTS, GIT_OBJECT_DIRECTORY,
  GIT_CONFIG_GLOBAL, GIT_CONFIG_SYSTEM, GIT_CONFIG, GIT_ATTR_*, ...),
  process git config (GIT_CONFIG_PARAMETERS, GIT_CONFIG_COUNT/KEY_n/VALUE_n,
  whatever keys it sets), pathspec modes, unknown ones: dropping them would
  audit something else than the owner's git and the CLI compute, passing
  them on could run programs or defeat the guard. Unset them (put config in
  $HOME/.gitconfig or /etc/gitconfig instead).
- Repos (and, recursively, their initialized submodules) with filter.*,
  core.fsmonitor or core.hooksPath set anywhere, or that are partial clones
  (promisor remotes or packs: reading would fetch), are skipped before any
  git command that could run them, and the audit is BLOCKED.
- Secrets: compose's environment values and controllerd's webhook and token
  are replaced by <redacted:NAME> everywhere in the report and on stderr;
  build args, environment and secrets in compose_services keep only keys.
  Error output (a failed revision's stderr, refusals) also hides every
  possible secret among this process's CONTROLLERD_* values (and each child
  those of the env file it reads), learned before settings are resolved.
- Nothing is written to the data dir, the compose dir, the repo root, the two
  source trees, the audited repos, their submodules or any of their git
  directories: --out's directory is opened once at the start and pinned (a
  symlink or rename later can't redirect it); what it really is
  (/proc/self/fd, so Linux only) is checked against all of those before and
  after the revisions run, and the report is created in it exclusively
  (never overwriting or following an existing path). A blocked audit never
  writes --out (a skipped repo's git directories may be incomplete): its
  report goes to stdout, and stderr says so. Failures to open, check or write
  --out are refusals; no error ever prints a raw traceback.

Exit codes: 0 identical, 1 differences, 2 blocked (repos skipped by the git
config guard; the report is on stdout, --out is not written), 3 refused
(missing or busy run lock, bad arguments, --out exists, is in a protected
place or can't be opened, checked or written, an inherited GIT_* variable
other than the dropped ones and GIT_CONFIG_NOSYSTEM, including any process
git config, a non-absolute resolved path), 4 a revision failed to compute
(see stderr) or an unexpected error (one redacted line), 128+N cancelled by
signal N.
"""

from __future__ import annotations

import sys

# Before any import: the tool may run from an audited checkout, which it must
# not write to (no tools/__pycache__), whatever -B / PYTHONDONTWRITEBYTECODE say.
sys.dont_write_bytecode = True

import argparse  # noqa: E402
import errno  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import signal  # noqa: E402
import subprocess  # noqa: E402
from typing import Any, Dict, List, Optional  # noqa: E402

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)

from owner_audit_child import protected_git_dirs, secret_values  # noqa: E402
from runlock_ro import LockBusy, LockMissing, hold_run_lock  # noqa: E402

CHILD = os.path.join(TOOLS, "owner_audit_child.py")
MARKER = "CONTROLLERD_AUDIT_PARENT_HOLDS_LOCK"
EXIT_IDENTICAL, EXIT_DIFFERENT, EXIT_BLOCKED, EXIT_REFUSED, EXIT_FAILED = 0, 1, 2, 3, 4
# The only process git config of the children's git commands: no index
# refresh, no signature checks (gpg), no gc, maintenance or commit-graph writes.
CHILD_GIT_CONFIG = (
    ("diff.autoRefreshIndex", "false"),
    ("log.showSignature", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("fetch.writeCommitGraph", "false"),
)
# Every git trace destination, off (=0 also overrides trace2.*Target in config).
GIT_TRACE_OFF = ("GIT_TRACE", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF", "GIT_TRACE_PACKET",
                 "GIT_TRACE_PERFORMANCE", "GIT_TRACE_SETUP", "GIT_TRACE_CURL", "GIT_TRACE_PACK_ACCESS",
                 "GIT_TRACE_SHALLOW", "GIT_TRACE_FSMONITOR", "GIT_TRACE_REFS")
STOP_GRACE = 15.0
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# compose_services keys whose values can be secrets: only their keys are kept.
SENSITIVE_KEYS = ("args", "environment", "env_args", "secrets")

_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")
_WEBHOOK = re.compile(r"(?i)https://(?:[a-z]+\.)?discord(?:app)?\.com/api/webhooks/[^\s\"']+")
_TOKEN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)")


class Refused(Exception):
    pass


class ChildFailed(Exception):
    pass


class Cancelled(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# -- redaction and diff -------------------------------------------------------------

_secrets: Dict[str, str] = {}  # value -> name, from the children; never written
# value -> name: every possible secret among the owner's CONTROLLERD_* values.
# Error output only (it can hold non-secrets, such as a service name).
_error_secrets: Dict[str, str] = {}


def add_secrets(found: Dict[str, str]) -> None:
    for name, value in sorted(found.items()):
        if isinstance(value, str) and value:
            _secrets.setdefault(value, name)


def learn_owner_env(environ: Dict[str, str]) -> None:
    found = secret_values({k: v for k, v in environ.items() if k.startswith("CONTROLLERD_")})
    for name, value in sorted(found.items()):
        _error_secrets.setdefault(value, name)


PREFIX_MIN = 16  # a shown prefix this long of a known value is redacted too


def redact_values(text: str, known: Dict[str, str]) -> str:
    """Replace known values (value -> name) in text. Values of PREFIX_MIN or
    more characters are also redacted where only a prefix of them shows:
    Python cuts long values in messages (int()'s "invalid literal ...
    '<first 200 chars>"). Every match is found in the original text and the
    union of the matched spans is redacted, so values that overlap or share a
    prefix can't shield each other. Same rule as owner_audit_child.py's."""
    spans = []
    for value, name in known.items():
        if not value:
            continue
        head = value[:PREFIX_MIN]
        at = text.find(head)
        while at >= 0:
            end = at + len(head)
            while end < len(text) and end - at < len(value) and text[end] == value[end - at]:
                end += 1
            if end - at == len(value) or len(head) == PREFIX_MIN:
                spans.append((at, end, name))
            at = text.find(head, at + 1)
    merged = []  # [start, end, name, -length of the naming match]: overlapping spans join; the longest match names it
    for start, end, name in sorted(spans):
        if merged and start <= merged[-1][1]:
            last = merged[-1]
            if (start - end, name) < (last[3], last[2]):
                last[2], last[3] = name, start - end
            last[1] = max(last[1], end)
        else:
            merged.append([start, end, name, start - end])
    out, pos = [], 0
    for start, end, name, _ in merged:
        out += [text[pos:start], f"<redacted:{name}>"]
        pos = end
    return "".join(out) + text[pos:]


def _replace(text: str, known: Dict[str, str]) -> str:
    text = redact_values(text, known)
    text = _WEBHOOK.sub("https://discord.com/api/webhooks/<redacted>", text)
    text = _URL_USERINFO.sub(r"\1<redacted>@", text)
    return _TOKEN.sub("<redacted-token>", text)


def redact_text(text: str) -> str:
    return _replace(text, _secrets)


def redact_error(text: str) -> str:
    """redact_text, plus the owner's possible secrets: for error output."""
    return _replace(text, {**_error_secrets, **_secrets})


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {redact_text(str(k)): redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def _mask(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "<redacted>" for k in value}
    if isinstance(value, (list, tuple)):
        return [f"{str(v).partition('=')[0]}=<redacted>" if isinstance(v, str) and "=" in v else "<redacted>"
                for v in value]
    return value if value in (None, "") else "<redacted>"


def mask_sensitive(value: Any) -> Any:
    """Values under SENSITIVE_KEYS replaced, keys kept (hashes stay)."""
    if isinstance(value, dict):
        return {k: (_mask(v) if k in SENSITIVE_KEYS else mask_sensitive(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_sensitive(v) for v in value]
    return value


def _pointer(parts: List[str]) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def flatten(value: Any, parts: Optional[List[str]] = None, out: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """JSON pointer -> leaf value (empty containers are leaves)."""
    parts = parts or []
    out = {} if out is None else out
    if isinstance(value, dict) and value:
        for k in sorted(value):
            flatten(value[k], parts + [k], out)
    elif isinstance(value, list) and value:
        for i, v in enumerate(value):
            flatten(v, parts + [str(i)], out)
    else:
        out[_pointer(parts)] = value
    return out


def diff(incumbent: Any, candidate: Any) -> Dict[str, Dict[str, Any]]:
    a, b = flatten(incumbent), flatten(candidate)
    return {
        "added": {k: b[k] for k in sorted(set(b) - set(a))},
        "removed": {k: a[k] for k in sorted(set(a) - set(b))},
        "changed": {k: {"incumbent": a[k], "candidate": b[k]} for k in sorted(set(a) & set(b)) if a[k] != b[k]},
    }


# -- git environment -------------------------------------------------------------------

# Inherited GIT_* variables, by what the audit does with them (check_git_env).
# src/controllerd/gitrepo.py keeps a copy for read-only git (GIT_DROPPED,
# GIT_DROPPED_PREFIXES, GIT_PASSED, GIT_TRACE_OFF, inherited_git_problem):
# keep the two in sync (neither imports the other: this tool runs
# standalone, and its child imports controllerd from the audited revision).
# dropped silently: they only steer tracing, prompts, pagers, editors, programs
# and the network, none of which the audit uses (it sets its own values for
# the ones it needs); they can't change what git computes from a repo.
GIT_DROPPED = ("GIT_TERMINAL_PROMPT", "GIT_PAGER", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_ASKPASS", "GIT_SSH",
               "GIT_SSH_COMMAND", "GIT_SSH_VARIANT", "GIT_PROTOCOL_FROM_USER", "GIT_ALLOW_PROTOCOL",
               "GIT_OPTIONAL_LOCKS", "GIT_NO_LAZY_FETCH", "GIT_PROGRESS_DELAY", "GIT_MERGE_VERBOSITY",
               "GIT_CURL_VERBOSE")
GIT_DROPPED_PREFIXES = ("GIT_TRACE", "GIT_HTTP_", "GIT_SSL_")
# Passed on as is: it only removes the system config, for the guard and the commands alike.
GIT_PASSED = ("GIT_CONFIG_NOSYSTEM",)
# Everything else refuses the audit: repository location and discovery,
# object/ref/index/attribute/config sources, pathspec semantics and inherited
# process config all change what git computes (dropping them would audit
# something else than the owner's git and the CLI see), and unknown ones may too.


def _process_config_var(name: str) -> bool:
    return name in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT") or name.startswith(("GIT_CONFIG_KEY_",
                                                                                     "GIT_CONFIG_VALUE_"))


def _dropped(name: str) -> bool:
    return name in GIT_DROPPED or name.startswith(GIT_DROPPED_PREFIXES)


def check_git_env(environ: Dict[str, str]) -> None:
    """Refuse inherited GIT_* variables that change what git computes (names
    only in the message, never values)."""
    names = sorted(k for k in environ if k.startswith("GIT_") and k not in GIT_PASSED and not _dropped(k))
    process = [k for k in names if _process_config_var(k)]
    other = [k for k in names if not _process_config_var(k)]
    problems = []
    if process:
        problems.append("inherited process git config (" + ", ".join(process) + ") is set: unset it (put that "
                        "config in $HOME/.gitconfig or the system config)")
    if other:
        problems.append(", ".join(other) + " set: they change what git reads or computes, so the audit would "
                        "differ from your git and the CLI; unset them")
    if problems:
        raise Refused("; ".join(problems))


def child_env(overrides: Dict[str, str]) -> Dict[str, str]:
    """os.environ without any GIT_* variable (but GIT_CONFIG_NOSYSTEM), plus
    overrides and the audit's own git settings. (check_git_env has refused
    every other inherited GIT_* variable that matters before this runs.)"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in GIT_PASSED}
    env.update(overrides)
    env.update({k: "0" for k in GIT_TRACE_OFF})
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
                "PYTHONDONTWRITEBYTECODE": "1", MARKER: "1"})
    for n, (key, value) in enumerate(CHILD_GIT_CONFIG):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    env["GIT_CONFIG_COUNT"] = str(len(CHILD_GIT_CONFIG))
    return env


# -- children -------------------------------------------------------------------------

_current: Optional[subprocess.Popen] = None
# While a child is being started, a cancelling signal is deferred here and
# raised once _current is set (so its cleanup always knows the child).
_starting = False
_pending: Optional[int] = None


def stop_child(proc: subprocess.Popen) -> None:
    """SIGTERM to the child's process group (it stops its own commands),
    SIGKILL after STOP_GRACE."""
    if proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGTERM, STOP_GRACE), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _take_pending() -> None:
    global _pending
    signum, _pending = _pending, None
    if signum is not None:
        raise Cancelled(signum)


def run_child(tree: str, mode: str, env: Dict[str, str], timeout: float, cwd: str = "/") -> dict:
    global _current, _starting
    cmd = [sys.executable, "-I", "-B", CHILD, "--src", os.path.join(tree, "src"), "--mode", mode]
    _starting = True
    try:
        proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
        _current = proc
    except BaseException:
        _starting = False
        _take_pending()  # a signal during a failed start still wins
        raise
    try:  # from here on the cleanup below knows proc
        _starting = False
        _take_pending()
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_child(proc)
        raise ChildFailed(f"{tree}: timed out after {timeout:.0f}s") from None
    except BaseException:
        stop_child(proc)
        proc.communicate()
        raise
    finally:
        _current = None
    if proc.returncode != 0:
        tail = "\n".join(redact_error(err).strip().splitlines()[-15:])
        raise ChildFailed(f"{tree} ({mode}): exited {proc.returncode}\n{tail}")
    try:
        result = json.loads(out)
    except ValueError as exc:
        raise ChildFailed(f"{tree} ({mode}): unreadable output: {exc}") from None
    add_secrets(result.pop("secrets", None) or {})
    return result


def tool_versions(env: Dict[str, str]) -> Dict[str, str]:
    out = {}
    for key, cmd in (("git", ["git", "--version"]), ("docker", ["docker", "--version"]),
                     ("compose", ["docker", "compose", "version", "--short"])):
        try:
            res = subprocess.run(cmd, env=env, cwd="/", capture_output=True, text=True, timeout=30,
                                 stdin=subprocess.DEVNULL)
            out[key] = res.stdout.strip() if res.returncode == 0 else f"unavailable (exit {res.returncode})"
        except (OSError, subprocess.TimeoutExpired) as exc:
            out[key] = f"unavailable ({exc.__class__.__name__})"
    return out


# -- --out ----------------------------------------------------------------------------------

def _inside(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip("/") + "/")


def git_dirs_of(path: str) -> List[str]:
    """Every git dir and common dir of the checkout containing path (the
    nearest ancestor with a .git) and, recursively, of its submodules, read
    from the filesystem (protected_git_dirs; no git command)."""
    cur = os.path.realpath(path)
    while not os.path.lexists(os.path.join(cur, ".git")):
        parent = os.path.dirname(cur)
        if parent == cur:
            return []
        cur = parent
    return protected_git_dirs(cur)


class OutDir:
    """--out's directory, pinned: opened once (O_DIRECTORY), checked by what
    the open descriptor really is (/proc/self/fd), and the report created in
    it relative to that descriptor. A symlink or rename along the path after
    the start can't redirect the report."""

    FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC

    def __init__(self, out: str) -> None:
        self.shown = out
        path = os.path.abspath(out)
        self.name = os.path.basename(path)
        if not self.name or self.name in (".", "..") or "/" in self.name:
            raise Refused(f"--out {out}: not a file name")
        if not os.path.isdir("/proc/self/fd"):
            raise Refused("--out needs /proc/self/fd (Linux) to pin its directory; write to stdout instead")
        self.fd = -1
        try:
            self.fd = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except (FileNotFoundError, NotADirectoryError):
            raise Refused(f"--out {out}: its directory doesn't exist") from None
        except OSError as exc:
            raise self._refused("can't open its directory", exc) from None
        try:
            os.lstat(self.name, dir_fd=self.fd)
        except FileNotFoundError:
            return
        except OSError as exc:
            self.close()
            raise self._refused("can't check it", exc) from None
        self.close()
        raise Refused(f"--out {out} already exists; it is never overwritten")

    def _refused(self, what: str, exc: OSError) -> Refused:
        """An I/O failure as a refusal: errno name and text only (str(exc)
        repeats the path unredacted; main() redacts self.shown)."""
        name = errno.errorcode.get(exc.errno, type(exc).__name__) if exc.errno else type(exc).__name__
        return Refused(f"--out {self.shown}: {what}: {name} ({exc.strerror or 'error'})")

    def real(self) -> str:
        """Where the pinned directory is now; refused if it was removed."""
        try:
            link = os.readlink(f"/proc/self/fd/{self.fd}")
            fst = os.fstat(self.fd)
        except OSError as exc:
            raise self._refused("can't read its pinned directory", exc) from None
        try:
            st = os.stat(link) if os.path.isabs(link) else None
        except OSError:
            st = None
        if st is None or (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
            raise Refused(f"--out {self.shown}: its directory was moved away or removed ({link})")
        return link

    def check(self, protected: List[str], what: str) -> None:
        real = self.real()
        for root in protected:
            if root and _inside(real, root):
                raise Refused(f"--out {self.shown} is inside {what} ({root})")

    def write(self, text: str) -> None:
        """Create the report exclusively: an existing path (file, link,
        hardlink to anything) is never opened for writing."""
        try:
            fd = os.open(self.name, self.FLAGS, 0o600, dir_fd=self.fd)
        except FileExistsError:
            raise Refused(f"--out {self.shown} already exists; it is never overwritten") from None
        except OSError as exc:
            raise self._refused("can't create it", exc) from None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as exc:
            try:  # created exclusively above, so it is ours: no partial report stays
                os.unlink(self.name, dir_fd=self.fd)
            except OSError:
                pass
            raise self._refused("can't write it", exc) from None

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


# -- main --------------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message):  # bad arguments are a refusal (3), not argparse's 2
        self.print_usage(sys.stderr)
        print(f"owner-audit: refused: {message}", file=sys.stderr)
        raise SystemExit(EXIT_REFUSED)


def _tree(path: str) -> str:
    tree = os.path.realpath(path)
    if not os.path.isfile(os.path.join(tree, "src", "controllerd", "__init__.py")):
        raise Refused(f"{path} is not a controllerd source tree (no src/controllerd/__init__.py)")
    return tree


def _on_signal(signum, _frame):
    global _pending
    for sig in SIGNALS:
        signal.signal(sig, signal.SIG_IGN)  # one cancellation; cleanup runs undisturbed
    if _starting:
        _pending = signum  # raised by run_child once the child is known
        return
    raise Cancelled(signum)


def audit(args) -> int:
    learn_owner_env(dict(os.environ))
    incumbent, candidate = _tree(args.incumbent), _tree(args.candidate)
    check_git_env(dict(os.environ))
    out = OutDir(args.out) if args.out else None
    try:
        return _audit(args, incumbent, candidate, out)
    finally:
        if out:
            out.close()


def _audit(args, incumbent: str, candidate: str, out: Optional[OutDir]) -> int:
    overrides = {}
    for opt, var in (("data_dir", "CONTROLLERD_DATA_DIR"), ("compose_dir", "CONTROLLERD_COMPOSE_DIR"),
                     ("repo_root", "CONTROLLERD_REPO_ROOT"), ("env_file", "CONTROLLERD_ENV_FILE")):
        if getattr(args, opt):
            overrides[var] = os.path.abspath(getattr(args, opt))
    try:
        here = os.getcwd()
    except OSError as exc:
        raise Refused(f"the current directory is gone: {exc}") from None
    # Relative settings resolve from where the owner runs the audit, as the CLI's would.
    resolved = run_child(incumbent, "settings", child_env(overrides), args.child_timeout, cwd=here)
    for key in ("data_dir", "compose_dir", "repo_root", "env_file"):
        if not isinstance(resolved.get(key), str) or not os.path.isabs(resolved[key]):
            raise Refused(f"the incumbent resolved {key} to {resolved.get(key)!r}, not an absolute path")
    # Both revisions see the same deployment: the incumbent's resolution, pinned.
    pinned = {"CONTROLLERD_DATA_DIR": resolved["data_dir"], "CONTROLLERD_COMPOSE_DIR": resolved["compose_dir"],
              "CONTROLLERD_REPO_ROOT": resolved["repo_root"], "CONTROLLERD_ENV_FILE": resolved["env_file"]}
    env = child_env(pinned)
    protected = [resolved["data_dir"], resolved["compose_dir"], resolved["repo_root"], incumbent, candidate,
                 *git_dirs_of(incumbent), *git_dirs_of(candidate)]
    if out:
        out.check(protected, "the deployment, a source tree or its git directory")
    with hold_run_lock(resolved["data_dir"], wait=args.lock_wait):
        versions = tool_versions(env)
        results = {}
        for role, tree in (("incumbent", incumbent), ("candidate", candidate)):
            results[role] = run_child(tree, "audit", env, args.child_timeout)
    repos = {p for r in results.values() for p in r.get("computed", {}).get("repos", {})}
    repos |= {p for r in results.values() for p in r.get("blocked", {})}
    git_dirs = {d for r in results.values() for ds in (r.pop("git_dirs", None) or {}).values() for d in ds}
    git_dirs |= {d for p in repos for d in git_dirs_of(p)}
    blocked = {role: r.get("blocked", {}) for role, r in results.items()}
    # A blocked repo's protection is incomplete (no git command ran there, so
    # e.g. a submodule's external git dir may be unknown): never write --out then.
    if out and not any(blocked.values()):  # the pinned directory as it is now, against everything protected
        out.check(protected, "the deployment, a source tree or its git directory")
        out.check(sorted(repos | git_dirs), "an audited repo or its git directory")
    for r in results.values():
        if isinstance(r.get("computed"), dict) and "compose_services" in r["computed"]:
            r["computed"]["compose_services"] = mask_sensitive(r["computed"]["compose_services"])
    changes = diff(results["incumbent"].get("computed"), results["candidate"].get("computed"))
    if any(blocked.values()):
        code, status = EXIT_BLOCKED, "blocked"
    elif any(changes.values()):
        code, status = EXIT_DIFFERENT, "different"
    else:
        code, status = EXIT_IDENTICAL, "identical"
    report = redact({
        "tool": "controllerd owner-audit",
        "status": status,
        "exit_code": code,
        "settings": {k: resolved[k] for k in ("data_dir", "compose_dir", "repo_root")},
        "versions": versions,
        "incumbent": {"path": incumbent, **results["incumbent"]},
        "candidate": {"path": candidate, **results["candidate"]},
        "blocked": blocked,
        "diff": changes,
    })
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if out and code != EXIT_BLOCKED:
        out.write(text)
    else:
        sys.stdout.write(text)
    counts = ", ".join(f"{len(v)} {k}" for k, v in changes.items())
    print(f"owner-audit: {status} ({counts})", file=sys.stderr)
    if out and code == EXIT_BLOCKED:
        print(f"owner-audit: --out {redact_error(out.shown)} was not written because the audit is blocked "
              "(its protected places are incomplete); the report is on stdout", file=sys.stderr)
    for role, items in blocked.items():
        for path, reason in items.items():
            print(f"owner-audit: BLOCKED ({role}): skipped {redact_text(path)}: {redact_text(reason)}",
                  file=sys.stderr)
    return code


def main(argv: Optional[List[str]] = None) -> int:
    p = _Parser(prog="owner-audit", description=__doc__.split("\n\n")[0])
    p.add_argument("--incumbent", required=True, help="source tree of the revision running now")
    p.add_argument("--candidate", required=True, help="source tree of the revision to deploy")
    p.add_argument("--data-dir")
    p.add_argument("--compose-dir")
    p.add_argument("--repo-root")
    p.add_argument("--env-file")
    p.add_argument("--out", help="write the report here (a new file) instead of stdout")
    p.add_argument("--lock-wait", type=float, default=5.0, metavar="SECONDS",
                   help="wait this long for a busy run lock (default 5)")
    p.add_argument("--child-timeout", type=float, default=1800.0, metavar="SECONDS")
    args = p.parse_args(argv)
    for sig in SIGNALS:
        signal.signal(sig, _on_signal)
    try:
        return audit(args)
    except Refused as exc:
        print(f"owner-audit: refused: {redact_error(str(exc))}", file=sys.stderr)
        return EXIT_REFUSED
    except LockMissing as exc:
        print(f"owner-audit: refused: run lock missing: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except LockBusy as exc:
        print(f"owner-audit: refused: busy: {exc}; try again when the run finishes (or --lock-wait)",
              file=sys.stderr)
        return EXIT_REFUSED
    except ChildFailed as exc:
        print(f"owner-audit: failed: {redact_error(str(exc))}", file=sys.stderr)
        return EXIT_FAILED
    except Cancelled as exc:
        if _current is not None:
            stop_child(_current)
        print(f"owner-audit: cancelled by signal {exc.signum}; nothing was written", file=sys.stderr)
        return 128 + exc.signum
    except Exception as exc:  # noqa: BLE001 - never a raw traceback (it can hold paths and values)
        print(f"owner-audit: failed: {type(exc).__name__}: {redact_error(str(exc))}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
