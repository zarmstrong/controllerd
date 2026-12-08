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
- Inherited process git config (GIT_CONFIG_PARAMETERS, GIT_CONFIG_COUNT/
  KEY_n/VALUE_n) is never passed on. If it sets a guarded key (see below), the
  audit is BLOCKED up front: nothing runs.
- Repos (and, recursively, their initialized submodules) with filter.*,
  core.fsmonitor or core.hooksPath set anywhere, or that are partial clones
  (promisor remotes or packs: reading would fetch), are skipped before any
  git command that could run them, and the audit is BLOCKED.
- Secrets: compose's environment values and controllerd's webhook and token
  are replaced by <redacted:NAME> everywhere in the report and on stderr;
  build args, environment and secrets in compose_services keep only keys.
- Nothing is written to the data dir, the compose dir, the repo root, the two
  source trees, the audited repos or any of their git directories: --out
  refuses paths inside them, and refuses an existing path (it is created
  exclusively, never overwritten or followed).

Exit codes: 0 identical, 1 differences, 2 blocked (repos skipped by the git
config guard, or guarded keys in inherited process git config), 3 refused
(missing or busy run lock, bad arguments, --out exists or is in a protected
place, unreadable process git config, a non-absolute resolved path), 4 a
revision failed to compute (see stderr), 128+N cancelled by signal N.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from typing import Any, Dict, List, Optional

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)

from owner_audit_child import GUARD_REGEXP  # noqa: E402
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


class Blocked(Exception):
    pass


class ChildFailed(Exception):
    pass


class Cancelled(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# -- redaction and diff -------------------------------------------------------------

_secrets: Dict[str, str] = {}  # value -> name, from the children; never written


def add_secrets(found: Dict[str, str]) -> None:
    for name, value in sorted(found.items()):
        if isinstance(value, str) and value:
            _secrets.setdefault(value, name)


def redact_text(text: str) -> str:
    for value in sorted(_secrets, key=lambda v: (-len(v), v)):  # longest first
        text = text.replace(value, f"<redacted:{_secrets[value]}>")
    text = _WEBHOOK.sub("https://discord.com/api/webhooks/<redacted>", text)
    text = _URL_USERINFO.sub(r"\1<redacted>@", text)
    return _TOKEN.sub("<redacted-token>", text)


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

def _process_config_var(name: str) -> bool:
    return name in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT") or name.startswith(("GIT_CONFIG_KEY_",
                                                                                     "GIT_CONFIG_VALUE_"))


def inherited_process_config(environ: Dict[str, str]) -> List[tuple]:
    """(key, value) of the process git config in environ, as git parses it.
    `git config --list` only reads configuration; it runs with nothing but
    those variables (no system or global config, traces off)."""
    passed = {k: v for k, v in environ.items() if _process_config_var(k)}
    if not passed:
        return []
    env = {"PATH": environ.get("PATH", os.defpath), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, **{k: "0" for k in GIT_TRACE_OFF}, **passed}
    try:
        res = subprocess.run(["git", "config", "--list", "--show-scope", "-z"], env=env, cwd="/",
                             capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(f"couldn't read the inherited process git config: {exc}") from None
    if res.returncode != 0:
        raise Refused(f"couldn't read the inherited process git config: {res.stderr.strip()[-300:]}")
    items = res.stdout.split("\0")
    out = []
    for scope, entry in zip(items[0::2], items[1::2]):
        if scope == "command":
            key, _, value = entry.partition("\n")
            out.append((key, value))
    return out


def check_process_config(environ: Dict[str, str]) -> None:
    guarded = [f"{k}={v}" for k, v in inherited_process_config(environ) if re.match(GUARD_REGEXP, k, re.I)]
    if guarded:
        raise Blocked("the inherited process git config (GIT_CONFIG_PARAMETERS / GIT_CONFIG_COUNT) sets "
                      + ", ".join(guarded) + "; run the audit without it")


def child_env(overrides: Dict[str, str]) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not (k.startswith("GIT_TRACE") or _process_config_var(k))}
    env.update(overrides)
    env.update({k: "0" for k in GIT_TRACE_OFF})
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "PYTHONDONTWRITEBYTECODE": "1", MARKER: "1"})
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
        tail = "\n".join(redact_text(err).strip().splitlines()[-15:])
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
    """The git dir and common dir of the checkout containing path, read from
    its .git file/directory and commondir (no git command)."""
    cur = os.path.realpath(path)
    while True:
        dotgit = os.path.join(cur, ".git")
        if os.path.isdir(dotgit):
            gitdir = dotgit
            break
        if os.path.isfile(dotgit):
            try:
                with open(dotgit, encoding="utf-8", errors="replace") as fh:
                    text = fh.read(4096)
            except OSError:
                return []
            if not text.startswith("gitdir:"):
                return []
            gitdir = os.path.join(cur, text[len("gitdir:"):].strip())
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return []
        cur = parent
    dirs = [os.path.realpath(gitdir)]
    commondir = os.path.join(gitdir, "commondir")
    if os.path.isfile(commondir):
        try:
            with open(commondir, encoding="utf-8", errors="replace") as fh:
                dirs.append(os.path.realpath(os.path.join(gitdir, fh.read(4096).strip())))
        except OSError:
            pass
    return dirs


def check_out_path(out: str, protected: List[str], what: str) -> None:
    parent = os.path.realpath(os.path.dirname(out))
    for root in protected:
        if root and _inside(parent, root):
            raise Refused(f"--out {out} is inside {what} ({root})")


def write_out(out: str, text: str) -> None:
    """Create out exclusively: an existing path (file, link, hardlink to
    anything) is never opened for writing."""
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        raise Refused(f"--out {out} already exists; it is never overwritten") from None
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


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
    incumbent, candidate = _tree(args.incumbent), _tree(args.candidate)
    check_process_config(dict(os.environ))
    out = os.path.abspath(args.out) if args.out else None
    if out:
        if os.path.lexists(out):
            raise Refused(f"--out {args.out} already exists; it is never overwritten")
        if not os.path.isdir(os.path.dirname(out)):
            raise Refused(f"--out {args.out}: its directory doesn't exist")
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
    if out:
        protected = [resolved["data_dir"], resolved["compose_dir"], resolved["repo_root"], incumbent, candidate,
                     *git_dirs_of(incumbent), *git_dirs_of(candidate)]
        check_out_path(out, protected, "the deployment, a source tree or its git directory")
    with hold_run_lock(resolved["data_dir"], wait=args.lock_wait):
        versions = tool_versions(env)
        results = {}
        for role, tree in (("incumbent", incumbent), ("candidate", candidate)):
            results[role] = run_child(tree, "audit", env, args.child_timeout)
    repos = {p for r in results.values() for p in r.get("computed", {}).get("repos", {})}
    repos |= {p for r in results.values() for p in r.get("blocked", {})}
    git_dirs = {d for r in results.values() for ds in (r.pop("git_dirs", None) or {}).values() for d in ds}
    git_dirs |= {d for p in repos for d in git_dirs_of(p)}
    if out:
        check_out_path(out, sorted(repos | git_dirs), "an audited repo or its git directory")
    for r in results.values():
        if isinstance(r.get("computed"), dict) and "compose_services" in r["computed"]:
            r["computed"]["compose_services"] = mask_sensitive(r["computed"]["compose_services"])
    blocked = {role: r.get("blocked", {}) for role, r in results.items()}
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
    if out:
        write_out(out, text)
    else:
        sys.stdout.write(text)
    counts = ", ".join(f"{len(v)} {k}" for k, v in changes.items())
    print(f"owner-audit: {status} ({counts})", file=sys.stderr)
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
        print(f"owner-audit: refused: {redact_text(str(exc))}", file=sys.stderr)
        return EXIT_REFUSED
    except Blocked as exc:
        print(f"owner-audit: BLOCKED: {redact_text(str(exc))}", file=sys.stderr)
        return EXIT_BLOCKED
    except LockMissing as exc:
        print(f"owner-audit: refused: run lock missing: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except LockBusy as exc:
        print(f"owner-audit: refused: busy: {exc}; try again when the run finishes (or --lock-wait)",
              file=sys.stderr)
        return EXIT_REFUSED
    except ChildFailed as exc:
        print(f"owner-audit: failed: {redact_text(str(exc))}", file=sys.stderr)
        return EXIT_FAILED
    except Cancelled as exc:
        if _current is not None:
            stop_child(_current)
        print(f"owner-audit: cancelled by signal {exc.signum}; nothing was written", file=sys.stderr)
        return 128 + exc.signum


if __name__ == "__main__":
    sys.exit(main())
