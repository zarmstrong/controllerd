"""One revision's side of tools/owner-audit.py (stdlib only; never run it directly).

Runs as `python -I -B owner_audit_child.py --src <tree>/src --mode settings|audit`
with the parent holding the run lock (the marker variable says so; this
process takes no lock of its own). It imports controllerd from that tree only
and prints one JSON document on stdout:

  settings: the paths Settings.from_env() resolves, made absolute (realpath)
            from the directory the owner runs the audit in (the parent locks
            data_dir and pins all of them for both revisions)
  audit:    what this revision computes for the live deployment, read-only:
            compose services (`docker compose config --format json` and
            `config --environment`), running containers (`compose ps`),
            container/image inspect, discover() and, per eligible repo,
            inspect_repo(..., fetch=False), whose "assume" records are dropped.
            Besides "computed" it returns, for the parent only (never
            written): "secrets" (values to redact everywhere) and "git_dirs"
            (every repo's git dirs and common dirs, its submodules' included,
            blocked repos too, which --out must stay out of; see
            protected_git_dirs: filesystem reads only, no git command).

Never called: check_all, Store (its constructor mkdirs and chmods), the web
modules, notify, or any fetch/pull/switch/build. Build records are read from
state.json as plain JSON.

Before any git command that could run a filter driver, fsmonitor or a hook in
a repo, the repo must have none of filter.*, core.fsmonitor or core.hooksPath
set in any scope (system, global, local, worktree, includes; the parent
refuses any inherited process config), and must not be a partial clone
(remote.*.promisor=true, remote.*.partialclonefilter, extensions.partialClone,
or a *.promisor pack): reading a missing object there would fetch it and
write a pack. The same holds, recursively (up to MAX_DEPTH levels), for every
initialized submodule: each gitlink in the index (`git ls-files -s`, which
reads the index without refreshing it or running filters, and runs only after
the repo itself passed) plus each path in .gitmodules. A repo that fails is
skipped and reported; the parent then marks the whole audit as blocked.

If the audit fails, the traceback is printed with every secret value learned
so far replaced: before anything is imported or resolved, every possible
secret among the CONTROLLERD_* variables and the env file Settings would read
(any key, as written and decoded both by env_file_values and by the
revision's own loader; also as repr() shows each), then controllerd's own settings and compose's
environment. The first group only redacts error output (it can hold
non-secrets such as a service name); the report redacts the second.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import subprocess
import sys
import traceback
from dataclasses import asdict

MARKER = "CONTROLLERD_AUDIT_PARENT_HOLDS_LOCK"
# Keys whose presence makes git commands run configured programs, or fetch.
GUARD_REGEXP = (r"^(filter\..*|core\.fsmonitor|core\.hookspath"
                r"|remote\..*\.promisor|remote\..*\.partialclonefilter|extensions\.partialclone)$")
MAX_DEPTH = 10  # submodule nesting levels checked; deeper blocks the audit
REDACTED = "<redacted>"
# compose environment names that are never secrets (or that the audit sets itself)
NOT_SECRET = {"PATH", "HOME", "PWD", "OLDPWD", "COMPOSE_PROJECT_NAME", "DOCKER_HOST", "DOCKER_CONFIG", "LC_ALL",
              "LANG", "USER", "SHELL", "TERM", "HOSTNAME", "PYTHONDONTWRITEBYTECODE", MARKER,
              "CONTROLLERD_DATA_DIR", "CONTROLLERD_COMPOSE_DIR", "CONTROLLERD_REPO_ROOT", "CONTROLLERD_ENV_FILE"}
NOT_SECRET_PREFIXES = ("DOCKER_CLI_PLUGIN_", "GIT_CONFIG_", "GIT_TRACE", "GIT_OPTIONAL_LOCKS", "GIT_NO_LAZY_FETCH")

_secrets: dict = {}  # name -> value, everything learned so far
_error_secrets: dict = {}  # value -> name: possible secrets, redacted from error output only
_listdir = os.listdir  # (tests make a directory unreadable through this)


# The audited revision's git environment builder (controllerd.gitpolicy.
# git_env, stage 4a and later), set once its settings are read: the guard's
# own git queries then see the checkouts as that revision's console does
# (its safe.directory overlay, no credentials in URLs). None: a revision
# without one (it relied on the image's git config), plain environment.
_GIT_ENV = None


def _git(args, timeout: float = 30) -> subprocess.CompletedProcess:
    env = dict(os.environ, LC_ALL="C", GIT_TERMINAL_PROMPT="0")
    if _GIT_ENV is not None:
        env = _GIT_ENV(env)
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, env=env)


# -- secrets ---------------------------------------------------------------------------

def secret_values(mapping) -> dict:
    """name -> value of the entries that may be secrets: at least 6
    characters, not true/false/digits, not an existing directory, and not
    one of the standard (or audit-set) variables."""
    out = {}
    for name, value in mapping.items():
        if not isinstance(value, str) or name in NOT_SECRET or name.startswith(NOT_SECRET_PREFIXES):
            continue
        if len(value) < 6 or value.lower() in ("true", "false") or value.isdigit():
            continue
        if os.path.isabs(value) and os.path.isdir(value):
            continue
        out[name] = value
    return out


def learn_secrets(mapping) -> None:
    _secrets.update(secret_values(mapping))


def learn_error_secrets(pairs) -> None:
    """(name, value) pairs that may be secrets, for error output only; each
    also as repr() shows it (a traceback's "invalid literal ... 'x\\ny'")."""
    for name, value in pairs:
        for found in secret_values({name: value}).values():
            _error_secrets.setdefault(found, name)
            shown = repr(found)[1:-1]
            if shown != found:
                _error_secrets.setdefault(shown, name)


PREFIX_MIN = 16  # a shown prefix this long of a known value is redacted too


def redact_values(text: str, known) -> str:
    """Replace known values (value -> name) in text. Values of PREFIX_MIN or
    more characters are also redacted where only a prefix of them shows:
    Python cuts long values in messages (int()'s "invalid literal ...
    '<first 200 chars>"). Every match is found in the original text and the
    union of the matched spans is redacted, so values that overlap or share a
    prefix can't shield each other. Same rule as owner-audit.py's."""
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


def redact_known(text: str) -> str:
    known = dict(_error_secrets)
    known.update({value: name for name, value in _secrets.items()})
    return redact_values(text, known)


def _read_small(path: str, limit: int = 1 << 20):
    """A regular file's text (up to limit bytes), or None. Never blocks on a FIFO."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while size < limit:
            chunk = os.read(fd, limit - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def _closing_quote(value: str, quote: str) -> int:
    """Index of the unescaped quote closing value[0], or -1 (as config.py:
    in "..." a backslash escapes anything, in '...' only a quote)."""
    i = 1
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value) and (quote == '"' or value[i + 1] == "'"):
            i += 2
            continue
        if value[i] == quote:
            return i
        i += 1
    return -1


_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "$": "$"}


def _unquote(value: str, quote: str) -> str:
    """The body of a quoted value, decoded as config.py decodes it (\\$ is a
    literal $ here: there is no interpolation step); text after the closing
    quote is ignored."""
    end = _closing_quote(value, quote)
    body = value[1:end] if end > 0 else value[1:]
    if quote == "'":
        return body.replace("\\'", "'")
    out, i = [], 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            out.append(_ESCAPES.get(body[i + 1], body[i:i + 2]))
            i += 2
            continue
        out.append(body[i])
        i += 1
    return "".join(out)


def env_file_values(path: str) -> list:
    """(KEY, value) candidates of a compose-style .env file, read like
    controllerd.config._load_env_file reads them (a BOM, comments, `export`,
    KEY=VALUE or KEY: VALUE, quotes with backslash escapes, quoted values
    spanning lines, " #" comments), each both as written and decoded; no
    interpolation (the revision's own loader adds that: run())."""
    text = _read_small(path)
    out = []
    lines = (text or "").removeprefix("﻿").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        m = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*[=:]\s*(.*)$", line)
        if not m:
            continue
        key, raw = m.group(1), m.group(2).strip()
        quote = raw[:1] if raw[:1] in ("'", '"') else ""
        if quote:
            while _closing_quote(raw, quote) < 0 and i < len(lines):
                raw += "\n" + lines[i]
                i += 1
            forms = [raw, _unquote(raw, quote)]
        else:
            forms = [raw, re.split(r"[ \t]#", raw, maxsplit=1)[0].rstrip()]
        out.extend((key, f) for f in forms)
        out.extend((key, f.strip()) for f in forms if f.strip() != f)
    return out


def revision_env_file_values(config, path: str) -> list:
    """(KEY, value) of the env file as the audited revision's own loader
    (config._load_env_file, if it has one) reads it, interpolation included;
    [] if it has none or it fails (Settings.from_env() then fails the same
    way, with the stdlib forms above already learned)."""
    loader = getattr(config, "_load_env_file", None)
    if not callable(loader):
        return []
    try:
        from pathlib import Path

        values = loader(Path(path))
        return [(str(k), v) for k, v in dict(values).items() if isinstance(v, str)]
    except Exception:  # noqa: BLE001 - its message is never shown
        return []


# -- git directories, from the filesystem only ---------------------------------------

def _with_common_dir(gitdir: str) -> list:
    """[git dir, common dir (its commondir file's target)]; the common dir only if different."""
    dirs = [os.path.realpath(gitdir)]
    text = _read_small(os.path.join(gitdir, "commondir"), 4096)
    if text and text.strip():
        common = os.path.realpath(os.path.join(gitdir, text.strip()))
        if common not in dirs:
            dirs.append(common)
    return dirs


def worktree_git_dirs(worktree: str) -> list:
    """The git dir of a work tree (its .git directory, or a .git file's
    `gitdir:` target, relative to the work tree) and its common dir; [] if
    it has neither."""
    dotgit = os.path.join(worktree, ".git")
    if os.path.isdir(dotgit):
        return _with_common_dir(dotgit)
    text = _read_small(dotgit, 4096)
    first = (text or "").splitlines()[0] if text else ""
    if not first.startswith("gitdir:") or not first[len("gitdir:"):].strip():
        return []
    return _with_common_dir(os.path.join(worktree, first[len("gitdir:"):].strip()))


def _gitmodules_paths(worktree: str) -> list:
    """Every `path = ...` value in the work tree's .gitmodules, read as text."""
    out = []
    for line in (_read_small(os.path.join(worktree, ".gitmodules")) or "").splitlines():
        m = re.match(r"\s*path\s*=\s*(.*?)\s*$", line, re.I)
        if m and m.group(1):
            value = m.group(1)
            out.append(value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value)
    return out


def _core_worktree(gitdir: str):
    """core.worktree of a git dir's config file (relative to the git dir), or None."""
    section = ""
    for line in (_read_small(os.path.join(gitdir, "config")) or "").splitlines():
        s = line.strip()
        if s.startswith("["):
            section = s.strip("[]").strip().lower()
            continue
        m = re.match(r"worktree\s*=\s*(.*?)\s*$", s, re.I)
        if section == "core" and m and m.group(1):
            value = m.group(1)
            value = value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value
            return os.path.join(gitdir, value)
    return None


def _module_git_dirs(gitdir: str, limit: int = 64) -> list:
    """Git dirs under <gitdir>/modules, at any nesting (a submodule named
    a/b lives in modules/a/b; its own submodules in modules/a/b/modules)."""
    found, seen = [], set()
    pending = [(os.path.join(gitdir, "modules"), 0)]
    while pending:
        path, depth = pending.pop()
        real = os.path.realpath(path)
        if real in seen or depth > limit:
            continue
        seen.add(real)
        try:
            names = sorted(os.listdir(real))
        except OSError:
            continue
        for name in names:
            sub = os.path.join(real, name)
            if not os.path.isdir(sub):
                continue
            if os.path.isfile(os.path.join(sub, "HEAD")):  # a git dir
                found.append(sub)
                pending.append((os.path.join(sub, "modules"), depth + 1))
            else:
                pending.append((sub, depth + 1))
    return found


def protected_git_dirs(worktree: str, max_depth: int = None) -> list:
    """Every git dir and common dir of worktree's repo and, recursively, of
    its submodules: the .git directory or `gitdir:` file of each work tree,
    the paths in each .gitmodules, every git dir under each git dir's and
    common dir's modules/ (and their core.worktree work trees). Filesystem
    reads only (no git command runs), so this works for repos the guard
    blocked: --out must stay out of all of them."""
    max_depth = MAX_DEPTH if max_depth is None else max_depth
    found, seen = [], set()
    pending = [(worktree, 0)]
    while pending:
        path, depth = pending.pop(0)
        real = os.path.realpath(path)
        if real in seen or depth > max_depth:
            continue
        seen.add(real)
        dirs = worktree_git_dirs(real)
        found.extend(d for d in dirs if d not in found)
        pending.extend((os.path.join(real, rel), depth + 1) for rel in _gitmodules_paths(real))
        for gitdir in list(dirs):
            for module in _module_git_dirs(gitdir):
                found.extend(d for d in _with_common_dir(module) if d not in found)
                wt = _core_worktree(module)
                if wt:
                    pending.append((wt, depth + 1))
    return found


# -- the git execution guard ----------------------------------------------------------

def _submodule_paths(repo: str) -> list:
    """Paths listed in the work tree's .gitmodules (read as a config file only)."""
    gitmodules = os.path.join(repo, ".gitmodules")
    if not os.path.isfile(gitmodules):
        return []
    res = _git(["config", "--file", gitmodules, "--get-regexp", r"^submodule\..*\.path$"])
    paths = []
    for line in res.stdout.splitlines():
        _, _, rel = line.partition(" ")
        if rel:
            paths.append(rel)
    return paths


def _config_reasons(path: str) -> list:
    """Guarded keys set for path's repo, in any scope; [] if none.
    `git config --get-regexp` only reads configuration."""
    res = _git(["-C", path, "config", "--show-origin", "--show-scope", "-z", "--get-regexp", GUARD_REGEXP])
    if res.returncode == 1 and not res.stdout.strip("\0"):
        return []  # nothing set
    if res.returncode != 0:
        return [f"{path}: couldn't read git config (exit {res.returncode}): {res.stderr.strip()[-200:]}"]
    reasons = []
    items = res.stdout.split("\0")
    # -z with --show-scope --show-origin: scope NUL origin NUL key LF value NUL
    for i in range(0, len(items) - 2, 3):
        scope, origin, entry = items[i], items[i + 1], items[i + 2]
        key, _, value = entry.partition("\n")
        if re.fullmatch(r"remote\..*\.promisor", key, re.I) and value.strip().lower() not in ("true", "yes", "on", "1", ""):
            continue  # promisor=false
        reasons.append(f"{path}: {scope} {origin}: {key}={value}")
    return reasons


def _git_dirs(path: str):
    """(git dir, common dir) of path's repo, or an error string."""
    res = _git(["-C", path, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"])
    lines = res.stdout.splitlines()
    if res.returncode != 0 or len(lines) != 2:
        return f"couldn't find its git directory (exit {res.returncode}): {res.stderr.strip()[-200:]}"
    return [os.path.realpath(p) for p in lines]


def _promisor_packs(common_dir: str) -> list:
    try:
        return sorted(n for n in os.listdir(os.path.join(common_dir, "objects", "pack")) if n.endswith(".promisor"))
    except FileNotFoundError:
        return []


def _gitlinks(path: str):
    """Paths of the gitlinks (mode 160000) in path's index, or an error string.
    ls-files reads the index as it is: no refresh, no filters."""
    res = _git(["-C", path, "-c", "core.fsmonitor=false", "ls-files", "--stage", "-z"])
    if res.returncode != 0:
        return f"couldn't list its index (exit {res.returncode}): {res.stderr.strip()[-200:]}"
    links = []
    for entry in res.stdout.split("\0"):
        meta, _, rel = entry.partition("\t")
        if meta.split(" ")[0] == "160000" and rel not in links:
            links.append(rel)
    return links


def check_repo(repo: str, max_depth: int = None):
    """(reasons the repo is unsafe to inspect, its git dirs). Checks the repo,
    then recursively each initialized submodule (gitlinks in the index and
    .gitmodules paths), each one only after its parent passed."""
    max_depth = MAX_DEPTH if max_depth is None else max_depth
    reasons, git_dirs, seen = [], [], set()
    pending = [(repo, 0)]
    while pending:
        path, depth = pending.pop(0)
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        # Read from the filesystem first: kept even if this repo is blocked.
        git_dirs.extend(d for d in worktree_git_dirs(real) if d not in git_dirs)
        if depth > max_depth:
            reasons.append(f"{path}: submodules nested more than {max_depth} levels deep")
            continue
        found = _config_reasons(path)
        if found:
            reasons.extend(found)
            continue  # nothing else runs there
        dirs = _git_dirs(path)
        if isinstance(dirs, str):
            reasons.append(f"{path}: {dirs}")
            continue
        git_dirs.extend(d for d in dirs if d not in git_dirs)
        packs = _promisor_packs(dirs[1])
        if packs:
            reasons.append(f"{path}: partial clone (promisor packs {', '.join(packs)}): reading would fetch")
            continue
        links = _gitlinks(path)
        if isinstance(links, str):
            reasons.append(f"{path}: {links}")
            continue
        for rel in links + [p for p in _submodule_paths(path) if p not in links]:
            full = os.path.join(path, rel)
            try:
                if not stat.S_ISDIR(os.stat(full).st_mode):
                    continue  # not a checked-out submodule: git doesn't enter it
                entries = _listdir(full)
            except FileNotFoundError:
                continue  # not checked out
            except OSError as exc:
                reasons.append(f"{full}: can't read the submodule's directory: {exc}")
                continue
            if ".git" in entries:
                pending.append((full, depth + 1))
    return reasons, git_dirs


def unsafe_git_config(repo: str) -> str:
    """Why git commands in repo could execute configured programs or fetch ("" = none)."""
    return "; ".join(check_repo(repo)[0])


# -- the audit ---------------------------------------------------------------------------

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


def run(args) -> int:
    sys.dont_write_bytecode = True
    src = os.path.realpath(args.src)
    # Before anything can fail with a setting's value in its message: every
    # CONTROLLERD_* value and every value of the env file Settings.from_env()
    # reads (config.REPO_ROOT is <tree>, the parent of src).
    env_path = os.environ.get("CONTROLLERD_ENV_FILE", os.path.join(os.path.dirname(src), ".env"))
    learn_error_secrets((k, v) for k, v in os.environ.items() if k.startswith("CONTROLLERD_"))
    learn_error_secrets(env_file_values(env_path))
    sys.path.insert(0, src)
    import controllerd

    if not os.path.realpath(controllerd.__file__).startswith(src + "/"):
        print(f"owner_audit_child: imported controllerd from {controllerd.__file__}, not {src}", file=sys.stderr)
        return 3
    from controllerd import config, engine, procs
    from controllerd.config import Settings
    from controllerd.dockerctl import Docker

    # The values as this revision decodes them (escapes, interpolation), in
    # case its parsing differs from env_file_values: before from_env() can fail.
    learn_error_secrets(revision_env_file_values(config, env_path))
    _install_signals(procs)
    settings = Settings.from_env()
    global _GIT_ENV
    try:
        from controllerd import gitpolicy
    except ImportError:  # an older revision: no git policy of its own
        gitpolicy = None
    _GIT_ENV = getattr(gitpolicy, "git_env", None)
    learn_secrets({"CONTROLLERD_DISCORD_WEBHOOK_URL": settings.discord_webhook_url or "",
                   "CONTROLLERD_GITHUB_TOKEN": settings.github_token or "",
                   # (getattr: an older revision under audit has no AI settings)
                   "CONTROLLERD_AI_API_KEY": getattr(settings, "ai_api_key", "") or ""})
    if args.mode == "settings":
        # Absolute from the owner's working directory (this process runs there),
        # so the parent locks and both revisions read the same directories.
        env_file = os.environ.get("CONTROLLERD_ENV_FILE", str(config.REPO_ROOT / ".env"))
        json.dump({"data_dir": os.path.realpath(str(settings.data_dir)),
                   "compose_dir": os.path.realpath(str(settings.compose_dir)),
                   "repo_root": os.path.realpath(str(settings.repo_root)),
                   "env_file": os.path.realpath(env_file)}, sys.stdout, sort_keys=True)
        return 0

    # The revision's own Compose target and environment policy (an older
    # revision under audit has none: it ran compose with its whole environment).
    from_settings = getattr(Docker, "from_settings", None)
    docker = from_settings(settings) if from_settings is not None else Docker(settings.compose_dir)
    environment = docker.compose_env()  # first: its values are what to redact
    learn_secrets(environment)
    services = docker.compose_services()
    running = docker.running()
    repos, skipped = engine.discover(docker, str(settings.repo_root), services)
    containers = sorted({c for cs in running.values() for c in (cs if isinstance(cs, list) else [cs])})
    images = docker.images(containers)
    built = _read_built(str(settings.data_dir))
    statuses, blocked, git_dirs = {}, {}, {}
    for repo in repos:
        reasons, dirs = check_repo(repo.path)
        # Blocked or not: --out stays out of all of them.
        git_dirs[repo.path] = dirs + [d for d in protected_git_dirs(repo.path) if d not in dirs]
        if reasons:
            blocked[repo.path] = "; ".join(reasons)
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
        # For the parent only: it redacts these values and drops them.
        "secrets": dict(sorted(_secrets.items())),
        "git_dirs": git_dirs,
    }
    json.dump(out, sys.stdout, sort_keys=True, default=str)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--src", required=True)
    p.add_argument("--mode", choices=("settings", "audit"), required=True)
    args = p.parse_args(argv)
    if os.environ.get(MARKER) != "1":
        print("owner_audit_child: run tools/owner-audit.py instead (it holds the run lock)", file=sys.stderr)
        return 3
    try:
        return run(args)
    except Exception:  # noqa: BLE001 - reported, secrets replaced
        sys.stderr.write(redact_known(traceback.format_exc()))
        return 1


if __name__ == "__main__":
    sys.exit(main())
