"""One revision's side of tools/owner-audit.py (stdlib only; never run it directly).

Runs as `python -I -B owner_audit_child.py --src <tree>/src --mode settings|audit`
with the parent holding the run lock (the marker variable says so; this
process takes no lock of its own). It imports controllerd from that tree only
and prints one JSON document on stdout:

  settings: the paths Settings.from_env() resolves (the parent locks data_dir)
  audit:    what this revision computes for the live deployment, read-only:
            compose services (`docker compose config --format json` and
            `config --environment`), running containers (`compose ps`),
            container/image inspect, discover() and, per eligible repo,
            inspect_repo(..., fetch=False), whose "assume" records are dropped.

Never called: check_all, Store (its constructor mkdirs and chmods), the web
modules, notify, or any fetch/pull/switch/build. Build records are read from
state.json as plain JSON.

Before any git command that could run a filter driver, fsmonitor or a hook in
a repo, the repo (and each submodule path in its .gitmodules) must have none
of filter.*, core.fsmonitor or core.hooksPath set in any scope (system,
global, local, worktree, includes, or process config such as
GIT_CONFIG_COUNT/GIT_CONFIG_PARAMETERS). A repo that does is skipped and
reported; the parent then marks the whole audit as blocked.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
from dataclasses import asdict

MARKER = "CONTROLLERD_AUDIT_PARENT_HOLDS_LOCK"
GUARD_REGEXP = r"^(filter\..*|core\.fsmonitor|core\.hookspath)$"
REDACTED = "<redacted>"


def _git(args, timeout: float = 30) -> subprocess.CompletedProcess:
    env = dict(os.environ, LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, env=env)


def _submodule_paths(repo: str) -> list:
    """Paths listed in the work tree's .gitmodules (read as a config file only)."""
    gitmodules = os.path.join(repo, ".gitmodules")
    if not os.path.isfile(gitmodules):
        return []
    res = _git(["config", "--file", gitmodules, "--get-regexp", r"^submodule\..*\.path$"])
    top = os.path.realpath(repo).rstrip("/") + "/"
    paths = []
    for line in res.stdout.splitlines():
        _, _, rel = line.partition(" ")
        full = os.path.realpath(os.path.join(repo, rel))
        if rel and os.path.isdir(full) and full.startswith(top):
            paths.append(full)
    return paths


def unsafe_git_config(repo: str) -> str:
    """Why git commands in repo could execute configured programs ("" = none).
    `git config --get-regexp` only reads configuration."""
    reasons = []
    for path in [repo, *_submodule_paths(repo)]:
        res = _git(["-C", path, "config", "--show-origin", "--show-scope", "--get-regexp", GUARD_REGEXP])
        if res.returncode == 1 and not res.stdout.strip():
            continue  # nothing set
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                reasons.append(f"{path}: {line.strip()}")
        else:
            reasons.append(f"{path}: couldn't read git config (exit {res.returncode}): {res.stderr.strip()[-200:]}")
    return "; ".join(reasons)


def _read_built(data_dir: str) -> dict:
    """state.json's build records, read as plain JSON (never through Store)."""
    try:
        with open(os.path.join(data_dir, "state.json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, ValueError):
        return {}
    built = data.get("built", {}) if isinstance(data, dict) else {}
    return built if isinstance(built, dict) else {}


def _install_signals(procs) -> None:
    deliver = getattr(procs, "deliver", None)

    def handler(signum, _frame):
        exc = SystemExit(128 + signum)
        if deliver is not None:
            deliver(exc)  # stops the running command's process group on the way out
        else:
            raise exc

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, handler)


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--src", required=True)
    p.add_argument("--mode", choices=("settings", "audit"), required=True)
    args = p.parse_args(argv)
    if os.environ.get(MARKER) != "1":
        print("owner_audit_child: run tools/owner-audit.py instead (it holds the run lock)", file=sys.stderr)
        return 3
    sys.dont_write_bytecode = True
    src = os.path.realpath(args.src)
    sys.path.insert(0, src)
    import controllerd

    if not os.path.realpath(controllerd.__file__).startswith(src + "/"):
        print(f"owner_audit_child: imported controllerd from {controllerd.__file__}, not {src}", file=sys.stderr)
        return 3
    from controllerd import config, engine, procs
    from controllerd.config import Settings
    from controllerd.dockerctl import Docker

    _install_signals(procs)
    settings = Settings.from_env()
    if args.mode == "settings":
        env_file = os.environ.get("CONTROLLERD_ENV_FILE", str(config.REPO_ROOT / ".env"))
        json.dump({"data_dir": str(settings.data_dir), "compose_dir": str(settings.compose_dir),
                   "repo_root": str(settings.repo_root), "env_file": env_file}, sys.stdout, sort_keys=True)
        return 0

    docker = Docker(settings.compose_dir)
    services = docker.compose_services()
    environment = docker.compose_env()
    running = docker.running()
    repos, skipped = engine.discover(docker, str(settings.repo_root), services)
    containers = sorted({c for cs in running.values() for c in (cs if isinstance(cs, list) else [cs])})
    images = docker.images(containers)
    built = _read_built(str(settings.data_dir))
    statuses, blocked = {}, {}
    for repo in repos:
        reason = unsafe_git_config(repo.path)
        if reason:
            blocked[repo.path] = reason
            continue
        status, _assume = engine.inspect_repo(settings, repo, built, fetch=False)
        del _assume  # what a check would record as "assumed": never kept here
        statuses[repo.path] = status.to_dict()
    computed = {
        "settings": {
            "data_dir": str(settings.data_dir), "compose_dir": str(settings.compose_dir),
            "repo_root": str(settings.repo_root), "remote": settings.remote,
            "self_service": settings.self_service, "in_container": settings.in_container,
            "check_images": settings.check_images,
            "discord_webhook_set": bool(settings.discord_webhook_url),
            "github_token_set": bool(settings.github_token),
        },
        "compose_services": services,
        "config_snapshot": docker.config_snapshot(services),
        # Names only: values can be secrets.
        "compose_environment": {k: REDACTED for k in sorted(environment)},
        "running": running,
        "images": {c: list(v) for c, v in images.items()},
        "discover": {
            "repos": [{"path": r.path, "name": r.name, "services": [asdict(s) for s in r.services]} for r in repos],
            "skipped": [asdict(s) for s in skipped],
        },
        "repos": statuses,
    }
    out = {
        "meta": {"controllerd_version": getattr(controllerd, "__version__", "?"), "src": src},
        "computed": computed,
        "blocked": blocked,
    }
    json.dump(out, sys.stdout, sort_keys=True, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
