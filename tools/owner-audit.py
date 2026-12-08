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
incumbent's Settings.from_env() resolves them; both revisions then run with
exactly those paths.

Safety (stdlib only; see AGENTS.md, "Tests and real Docker"):
- The whole audit holds <data_dir>/run.lock, through a read-only adapter
  (runlock_ro.py): the existing file is opened O_RDONLY and flocked. A
  missing lock file is refused, never created.
- Each revision runs in its own subprocess (owner_audit_child.py, python -I -B)
  with GIT_OPTIONAL_LOCKS=0, PYTHONDONTWRITEBYTECODE=1 and process git config
  diff.autoRefreshIndex=false / log.showSignature=false, so read-only git
  commands write no index and run no gpg. It takes no lock of its own.
- Repos (and their submodules) with filter.*, core.fsmonitor or
  core.hooksPath set anywhere are skipped before any git command that could
  run them, and the audit is BLOCKED.
- Nothing is written to the data dir, the compose dir or the repos; --out
  refuses paths inside them.

Exit codes: 0 identical, 1 differences, 2 blocked (repos skipped by the git
config guard), 3 refused (missing or busy run lock, bad arguments), 4 a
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

from runlock_ro import LockBusy, LockMissing, hold_run_lock  # noqa: E402

CHILD = os.path.join(TOOLS, "owner_audit_child.py")
MARKER = "CONTROLLERD_AUDIT_PARENT_HOLDS_LOCK"
EXIT_IDENTICAL, EXIT_DIFFERENT, EXIT_BLOCKED, EXIT_REFUSED, EXIT_FAILED = 0, 1, 2, 3, 4
# Process git config for every git command of the children (see the docstring).
CHILD_GIT_CONFIG = (("diff.autoRefreshIndex", "false"), ("log.showSignature", "false"))
STOP_GRACE = 15.0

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

def redact_text(text: str) -> str:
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


# -- children -------------------------------------------------------------------------

def add_git_config(env: Dict[str, str], items) -> None:
    raw = env.get("GIT_CONFIG_COUNT", "") or "0"
    if not raw.isdigit():
        raise Refused(f"GIT_CONFIG_COUNT={raw!r} is not a number")
    n = int(raw)
    for key, value in items:
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)


def child_env(overrides: Dict[str, str]) -> Dict[str, str]:
    env = dict(os.environ)
    env.update(overrides)
    env.update({"GIT_OPTIONAL_LOCKS": "0", "PYTHONDONTWRITEBYTECODE": "1", MARKER: "1"})
    add_git_config(env, CHILD_GIT_CONFIG)
    return env


_current: Optional[subprocess.Popen] = None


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


def run_child(tree: str, mode: str, env: Dict[str, str], timeout: float) -> dict:
    global _current
    cmd = [sys.executable, "-I", "-B", CHILD, "--src", os.path.join(tree, "src"), "--mode", mode]
    proc = subprocess.Popen(cmd, env=env, cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    _current = proc
    try:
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
        return json.loads(out)
    except ValueError as exc:
        raise ChildFailed(f"{tree} ({mode}): unreadable output: {exc}") from None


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


# -- main --------------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message):  # bad arguments are a refusal (3), not argparse's 2
        self.print_usage(sys.stderr)
        print(f"owner-audit: refused: {message}", file=sys.stderr)
        raise SystemExit(EXIT_REFUSED)


def _inside(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip("/") + "/")


def _tree(path: str) -> str:
    tree = os.path.realpath(path)
    if not os.path.isfile(os.path.join(tree, "src", "controllerd", "__init__.py")):
        raise Refused(f"{path} is not a controllerd source tree (no src/controllerd/__init__.py)")
    return tree


def _on_signal(signum, _frame):
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)  # one cancellation; cleanup runs undisturbed
    raise Cancelled(signum)


def audit(args) -> int:
    incumbent, candidate = _tree(args.incumbent), _tree(args.candidate)
    overrides = {}
    for opt, var in (("data_dir", "CONTROLLERD_DATA_DIR"), ("compose_dir", "CONTROLLERD_COMPOSE_DIR"),
                     ("repo_root", "CONTROLLERD_REPO_ROOT"), ("env_file", "CONTROLLERD_ENV_FILE")):
        if getattr(args, opt):
            overrides[var] = os.path.abspath(getattr(args, opt))
    resolved = run_child(incumbent, "settings", child_env(overrides), args.child_timeout)
    # Both revisions see the same deployment: the incumbent's resolution, pinned.
    pinned = {"CONTROLLERD_DATA_DIR": resolved["data_dir"], "CONTROLLERD_COMPOSE_DIR": resolved["compose_dir"],
              "CONTROLLERD_REPO_ROOT": resolved["repo_root"], "CONTROLLERD_ENV_FILE": resolved["env_file"]}
    env = child_env(pinned)
    protected = [resolved["data_dir"], resolved["compose_dir"]]
    if args.out and any(_inside(args.out, p) for p in protected):
        raise Refused(f"--out {args.out} is inside the data or compose directory")
    with hold_run_lock(resolved["data_dir"], wait=args.lock_wait):
        versions = tool_versions(env)
        results = {}
        for role, tree in (("incumbent", incumbent), ("candidate", candidate)):
            results[role] = run_child(tree, "audit", env, args.child_timeout)
    repos = {p for r in results.values() for p in r.get("computed", {}).get("repos", {})}
    repos |= {p for r in results.values() for p in r.get("blocked", {})}
    if args.out and any(_inside(args.out, p) for p in repos):
        raise Refused(f"--out {args.out} is inside an audited repo")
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
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    counts = ", ".join(f"{len(v)} {k}" for k, v in changes.items())
    print(f"owner-audit: {status} ({counts})", file=sys.stderr)
    for role, items in blocked.items():
        for path, reason in items.items():
            print(f"owner-audit: BLOCKED ({role}): skipped {path}: {redact_text(reason)}", file=sys.stderr)
    return code


def main(argv: Optional[List[str]] = None) -> int:
    p = _Parser(prog="owner-audit", description=__doc__.split("\n\n")[0])
    p.add_argument("--incumbent", required=True, help="source tree of the revision running now")
    p.add_argument("--candidate", required=True, help="source tree of the revision to deploy")
    p.add_argument("--data-dir")
    p.add_argument("--compose-dir")
    p.add_argument("--repo-root")
    p.add_argument("--env-file")
    p.add_argument("--out", help="write the report here instead of stdout")
    p.add_argument("--lock-wait", type=float, default=5.0, metavar="SECONDS",
                   help="wait this long for a busy run lock (default 5)")
    p.add_argument("--child-timeout", type=float, default=1800.0, metavar="SECONDS")
    args = p.parse_args(argv)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_signal)
    try:
        return audit(args)
    except Refused as exc:
        print(f"owner-audit: refused: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except LockMissing as exc:
        print(f"owner-audit: refused: run lock missing: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except LockBusy as exc:
        print(f"owner-audit: refused: busy: {exc}; try again when the run finishes (or --lock-wait)",
              file=sys.stderr)
        return EXIT_REFUSED
    except ChildFailed as exc:
        print(f"owner-audit: failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except Cancelled as exc:
        if _current is not None:
            stop_child(_current)
        print(f"owner-audit: cancelled by signal {exc.signum}; nothing was written", file=sys.stderr)
        return 128 + exc.signum


if __name__ == "__main__":
    sys.exit(main())
