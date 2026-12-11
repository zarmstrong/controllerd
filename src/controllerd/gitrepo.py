"""Thin wrapper around the git CLI for one checkout."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from typing import Dict, List, Optional, Sequence, Tuple

from . import procs
from .dockerignore import DockerIgnore
from .fsutil import open_regular


# Merges and switches are never killed half-way; console shutdown waits this long.
MUTATE_TIMEOUT = 60


# Paths are paths: a directory named ":(glob)x" or "a[1]" must not turn into
# pathspec magic or a wildcard.
GIT = ("git", "--literal-pathspecs")

# Diffs as git computes them itself: no external diff programs or textconv
# (they can print nothing for a real change) and submodule changes shown
# whatever submodule.<name>.ignore / diff.ignoreSubmodules say.
DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--ignore-submodules=none")

# Largest file raw_changed_after compares; bigger ones count as changed.
RAW_COMPARE_MAX = 16 << 20
# Characters of a commit's message body kept (engine.INCOMING_BODIES of a
# repo's incoming commits carry one, for the AI summary of them).
BODY_CHARS = 2000
# A commit object larger than this (bytes, headers and signature included)
# isn't read at all: its body says so. What one read of bodies may hold is
# then bounded by count * BODY_MAX_BYTES, whatever the messages contain.
BODY_MAX_BYTES = 64 * 1024
BODY_TOO_LONG = "(this commit's message is too long; it wasn't read)"


def clip_body(body: str, room: int = BODY_CHARS) -> str:
    """A commit message body cut to room characters, saying so."""
    body = body.strip()
    if len(body) <= room:
        return body
    return body[:room].rstrip() + "\n(cut short)"

def _parent_dirs(files: Sequence[str], paths: Sequence[str]) -> set:
    """Directories between each file and the input path containing it."""
    roots = [p.rstrip("/") for p in paths if p not in (".", "")]
    whole_repo = any(p in (".", "") for p in paths)
    dirs = set()
    for f in files:
        d = os.path.dirname(f)
        while d and d not in dirs:
            if not whole_repo and not any(d == r or d.startswith(r + "/") for r in roots):
                break
            dirs.add(d)
            d = os.path.dirname(d)
    return dirs


class GitError(Exception):
    pass


# Process git config of read-only git commands (as tools/owner-audit.py's
# CHILD_GIT_CONFIG): porcelain `git diff` refreshes the index and writes it
# back (refresh_index_quietly) whatever GIT_OPTIONAL_LOCKS says, unless
# diff.autoRefreshIndex is false (its output is the same: stat-only changes
# still aren't shown); and no automatic gc or maintenance.
READ_ONLY_CONFIG = (
    ("diff.autoRefreshIndex", "false"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
)


# Inherited GIT_* variables in read-only mode, by what happens to them
# (inherited_git_problem, read_only_env). A copy of tools/owner-audit.py's
# GIT_DROPPED / GIT_DROPPED_PREFIXES / GIT_PASSED / check_git_env: keep the
# two in sync (that tool runs standalone, and owner_audit_child.py imports
# controllerd from the audited revision, so neither side imports the other).
# Dropped: they only steer tracing, prompts, pagers, editors, programs and
# the network, none of which a read-only inspection uses; they can't change
# what git computes from a repo.
GIT_DROPPED = ("GIT_TERMINAL_PROMPT", "GIT_PAGER", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_ASKPASS", "GIT_SSH",
               "GIT_SSH_COMMAND", "GIT_SSH_VARIANT", "GIT_PROTOCOL_FROM_USER", "GIT_ALLOW_PROTOCOL",
               "GIT_OPTIONAL_LOCKS", "GIT_NO_LAZY_FETCH", "GIT_PROGRESS_DELAY", "GIT_MERGE_VERBOSITY",
               "GIT_CURL_VERBOSE")
GIT_DROPPED_PREFIXES = ("GIT_TRACE", "GIT_HTTP_", "GIT_SSL_")
# Passed on as is: it only removes the system config, for the guard and the commands alike.
GIT_PASSED = ("GIT_CONFIG_NOSYSTEM",)
# Every other inherited GIT_* variable makes read-only git refuse to read
# repos (named, never its value): repository location and discovery, what
# git reads (index, objects, replace refs, config files, attributes), process
# config (GIT_CONFIG_PARAMETERS, which git applies after GIT_CONFIG_COUNT and
# so would override READ_ONLY_CONFIG; GIT_CONFIG_COUNT/KEY_n/VALUE_n),
# pathspec modes, unknown ones.
# tools/owner-audit.py's GIT_TRACE_OFF: GIT_TRACE*=0 also overrides
# trace2.*Target in the system/global config (no trace files written).
GIT_TRACE_OFF = ("GIT_TRACE", "GIT_TRACE2", "GIT_TRACE2_EVENT", "GIT_TRACE2_PERF", "GIT_TRACE_PACKET",
                 "GIT_TRACE_PERFORMANCE", "GIT_TRACE_SETUP", "GIT_TRACE_CURL", "GIT_TRACE_PACK_ACCESS",
                 "GIT_TRACE_SHALLOW", "GIT_TRACE_FSMONITOR", "GIT_TRACE_REFS")


def _process_config_var(name: str) -> bool:
    return name in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT") or name.startswith(("GIT_CONFIG_KEY_",
                                                                                     "GIT_CONFIG_VALUE_"))


def _dropped(name: str) -> bool:
    return name in GIT_DROPPED or name.startswith(GIT_DROPPED_PREFIXES)


def inherited_git_problem(environ=None) -> str:
    """Why read-only git can't run in this process's environment ('' when
    it can): inherited GIT_* variables that change what git reads, computes
    or runs (tools/owner-audit.py check_git_env; names only, never values)."""
    environ = os.environ if environ is None else environ
    names = sorted(k for k in environ if k.startswith("GIT_") and k not in GIT_PASSED and not _dropped(k))
    process = [k for k in names if _process_config_var(k)]
    other = [k for k in names if not _process_config_var(k)]
    problems = []
    if process:
        problems.append("inherited process git config (" + ", ".join(process) + ") is set, and it would override "
                        "the read-only protections: unset it (put that config in $HOME/.gitconfig or the system "
                        "config)")
    if other:
        problems.append(", ".join(other) + " set: they change what git reads or computes; unset them")
    return "; ".join(problems)


def read_only_env() -> dict:
    """git's environment in read-only mode (stage 3c: a check while the
    Compose target isn't adopted): procs.base_env() without any inherited
    GIT_* variable but GIT_PASSED (Git refuses to run at all while one that
    matters is set: inherited_git_problem), with GIT_OPTIONAL_LOCKS=0, so
    `git status` and friends don't write the index's refreshed stat data
    back, READ_ONLY_CONFIG as the only process config, so `git diff`
    doesn't either, GIT_NO_LAZY_FETCH=1, so a missing object in a partial
    clone is an error rather than a fetch (git >= 2.44 and the 2024
    security backports honour it; older gits don't, hence the partial-clone
    refusal too), and tracing off. Child gits (status in submodules)
    inherit all of it."""
    env = {k: v for k, v in procs.base_env().items() if not k.startswith("GIT_") or k in GIT_PASSED}
    env.update({k: "0" for k in GIT_TRACE_OFF})
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    for n, (key, value) in enumerate(READ_ONLY_CONFIG):
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
    env["GIT_CONFIG_COUNT"] = str(len(READ_ONLY_CONFIG))
    return env


# The config keys read-only git refuses a repo for, in any scope (system,
# global, local, worktree, and the includes git resolves): the ones that make
# git commands run configured programs (filter drivers such as git LFS run on
# status, diff and cat-file --filters and can download; core.fsmonitor runs
# a hook program; core.hooksPath), and the ones that make it a partial
# clone, where reading a missing object fetches it. A copy of
# tools/owner_audit_child.py's GUARD_REGEXP (check_repo): keep the two in
# sync (that tool runs on revisions without this module's).
GUARD_KEYS = (r"^(filter\..*|core\.fsmonitor|core\.hookspath"
              r"|remote\..*\.promisor|remote\..*\.partialclonefilter|extensions\.partialclone)$")
PARTIAL_CLONE_KEYS = r"^(remote\..*\.promisor|remote\..*\.partialclonefilter|extensions\.partialclone)$"
PARTIAL_CLONE = "partial clone: reading it read-only could fetch"
RUNS_PROGRAMS = "is set: reading it read-only could run it"
MAX_SUBMODULE_DEPTH = 10  # submodule nesting levels checked (owner_audit_child.MAX_DEPTH); deeper refuses


class Git:
    def __init__(self, path: str, timeout: float = 60, cancel: Optional[procs.CancelToken] = None,
                 read_only: bool = False) -> None:
        self.path = path
        self.timeout = timeout
        self.cancel = cancel
        # read_only: every command runs with GIT_OPTIONAL_LOCKS=0 and
        # GIT_NO_LAZY_FETCH=1, fetch/mutate refuse (the check that uses it
        # may not change the checkout or its refs), and a partial clone is
        # refused before its first query (partial_clone). None:
        # procs.base_env(), as always.
        self.read_only = read_only
        self._env = read_only_env() if read_only else None
        # read-only: why this repo can't be read (inherited GIT_* variables,
        # guarded config or a partial clone here or in a submodule; '' when
        # it can), once asked (_guard)
        self._blocked: Optional[str] = None

    def sub(self, path: str) -> "Git":
        """A Git for a repo nested in this one (a submodule), run the same
        way: timeout, cancel token and read-only mode."""
        return Git(path, timeout=self.timeout, cancel=self.cancel, read_only=self.read_only)

    def _refuse_writes(self, what: str) -> None:
        if self.read_only:
            raise GitError(f"git {what} refused: this is a read-only inspection of {self.path}")

    # -- the read-only guard (a port of tools/owner_audit_child.py check_repo;
    # keep the two in sync) ---------------------------------------------------
    def _plain(self, path: str, *args: str):
        """A git command of the guard itself: one that reads configuration
        or the index as it is (no refresh, filter, fsmonitor or hook), in
        read-only git's environment."""
        return procs.run([*GIT, "-C", path, *args], timeout=self.timeout, cancel=self.cancel, env=self._env)

    def _config_problem(self, path: str) -> str:
        """Why path's repo can't be read read-only for its config ('' when
        it can): a GUARD_KEYS key set in any scope. `git config
        --show-scope --get-regexp` only reads configuration (includes
        resolved); remote.*.promisor=false doesn't count."""
        res = self._plain(path, "config", "--show-scope", "-z", "--get-regexp", GUARD_KEYS)
        if res.returncode == 1 and not res.stdout.strip("\0"):
            return ""  # nothing set
        if res.returncode != 0:
            return (f"{path}: couldn't read its git config (exit {res.returncode}), so a read-only inspection can't "
                    "tell that reading it runs no filter, fsmonitor or hook and fetches nothing")
        programs, partial = [], []
        items = res.stdout.split("\0")
        # -z with --show-scope: scope NUL key LF value NUL
        for i in range(0, len(items) - 1, 2):
            scope, (key, _, value) = items[i], items[i + 1].partition("\n")
            if not key:
                continue
            if re.fullmatch(PARTIAL_CLONE_KEYS, key, re.I):
                if re.fullmatch(r"remote\..*\.promisor", key, re.I) and \
                        value.strip().lower() not in ("true", "yes", "on", "1", ""):
                    continue  # promisor=false
                partial.append(key)
            else:
                programs.append(f"{key} ({scope} config)")
        if programs:
            return f"{path}: {', '.join(programs)} {RUNS_PROGRAMS}"
        if partial:
            return f"{PARTIAL_CLONE} ({path}: {', '.join(partial)})"
        return ""

    def _submodule_dirs(self, path: str):
        """The initialized submodules of path's repo (gitlinks in its index,
        which `ls-files --stage` reads as it is, plus .gitmodules' paths,
        read as a config file only): their directories holding a .git; or
        an error string."""
        res = self._plain(path, "-c", "core.fsmonitor=false", "ls-files", "--stage", "-z")
        if res.returncode != 0:
            return f"{path}: couldn't list its index (exit {res.returncode})"
        links: List[str] = []
        for entry in res.stdout.split("\0"):
            meta, _, rel = entry.partition("\t")
            if meta.split(" ")[0] == "160000" and rel not in links:
                links.append(rel)
        if os.path.isfile(os.path.join(path, ".gitmodules")):
            res = self._plain(path, "config", "--file", ".gitmodules", "-z", "--get-regexp", r"^submodule\..*\.path$")
            for item in res.stdout.split("\0"):
                _, _, rel = item.partition("\n")
                if rel and rel not in links:
                    links.append(rel)
        found = []
        for rel in links:
            full = os.path.join(path, rel)
            try:
                if not stat.S_ISDIR(os.stat(full).st_mode):
                    continue  # not a checked-out submodule: git doesn't enter it
                entries = os.listdir(full)
            except FileNotFoundError:
                continue  # not checked out
            except OSError as exc:
                return f"{full}: can't read the submodule's directory ({type(exc).__name__})"
            if ".git" in entries:
                found.append(full)
        return found

    def unsafe(self) -> str:
        """Why a read-only inspection can't read this repo ('' when it can),
        found before any git command that could run a configured program or
        fetch: inherited GIT_* variables that matter (inherited_git_problem),
        or, in the repo and recursively in each initialized submodule (each
        only after its parent passed: `git status` and `git diff` enter
        them), a GUARD_KEYS key set in any scope or *.promisor packs."""
        problem = inherited_git_problem()
        if problem:
            return f"{self.path}: can't be read read-only: {problem}"
        seen = set()
        pending = [(self.path, 0)]
        while pending:
            path, depth = pending.pop(0)
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            if depth > MAX_SUBMODULE_DEPTH:
                return f"{path}: submodules nested more than {MAX_SUBMODULE_DEPTH} levels deep"
            found = self._config_problem(path)
            if found:
                return found
            res = self._plain(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
            common = res.stdout.strip()
            if res.returncode != 0 or not common:
                return f"{path}: couldn't find its git directory (exit {res.returncode})"
            try:
                packs = sorted(n for n in os.listdir(os.path.join(common, "objects", "pack"))
                               if n.endswith(".promisor"))
            except FileNotFoundError:
                packs = []
            except OSError as exc:
                return f"{path}: couldn't list its packs ({type(exc).__name__})"
            if packs:
                return f"{PARTIAL_CLONE} ({path}: promisor packs {', '.join(packs)})"
            subs = self._submodule_dirs(path)
            if isinstance(subs, str):
                return subs
            pending.extend((sub, depth + 1) for sub in subs)
        return ""

    def _guard(self) -> None:
        """Read-only mode: refuse (GitError, the repo's error) before any
        query that could run a filter, fsmonitor or hook, or read (and so
        fetch) a missing object (unsafe)."""
        if not self.read_only:
            return
        if self._blocked is None:
            self._blocked = self.unsafe()
        if self._blocked:
            raise GitError(self._blocked)

    # -- plumbing -----------------------------------------------------------
    def _run(self, args: Sequence[str], timeout: Optional[float] = None, cancellable: bool = True):
        self._guard()
        return procs.run(
            [*GIT, "-C", self.path, *args],
            timeout=timeout or self.timeout,
            cancel=self.cancel if cancellable else None,
            protect=not cancellable,
            env=self._env,
        )

    def mutate(self, *args: str, timeout: Optional[float] = None) -> str:
        """Run a command that changes the checkout (merge, switch).

        Never interrupted by cancellation or signals: killing git mid-checkout
        can leave a half-updated tree and a stale index.lock. Bounded by
        MUTATE_TIMEOUT, which console shutdown waits out.
        """
        self._refuse_writes(args[0] if args else "mutate")
        if self.cancel is not None:
            self.cancel.check()
        return self.out(*args, timeout=timeout or MUTATE_TIMEOUT, cancellable=False)

    def zlist(self, *args: str) -> List[str]:
        """NUL-separated output (-z) as a list. Read as bytes and decoded with
        os.fsdecode, so any valid file name (CR, non-UTF-8 bytes) survives."""
        self._guard()
        res = procs.run([*GIT, "-C", self.path, *args], timeout=self.timeout, cancel=self.cancel, binary=True,
                         env=self._env)
        if res.returncode != 0:
            msg = (res.stderr or "").strip().splitlines()
            raise GitError(f"git {' '.join(args)}: {msg[-1] if msg else 'exit ' + str(res.returncode)}")
        return [os.fsdecode(p) for p in res.stdout.split(b"\0") if p]

    def out(self, *args: str, timeout: Optional[float] = None, cancellable: bool = True) -> str:
        res = self._run(args, timeout, cancellable)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip().splitlines()
            raise GitError(f"git {' '.join(args)}: {msg[-1] if msg else 'exit ' + str(res.returncode)}")
        return res.stdout.strip()

    def ok(self, *args: str) -> bool:
        return self._run(args).returncode == 0

    # -- queries ------------------------------------------------------------
    @staticmethod
    def toplevel(path: str, cancel: Optional[procs.CancelToken] = None, read_only: bool = False) -> Optional[str]:
        res = procs.run([*GIT, "-C", path, "rev-parse", "--show-toplevel"], timeout=30, cancel=cancel,
                        env=read_only_env() if read_only else None)
        # Only drop git's line terminator: whitespace can be part of a path.
        top = res.stdout[:-1] if res.stdout.endswith("\n") else res.stdout
        return top if res.returncode == 0 and top else None

    def fetch(self, remote: str, timeout: Optional[float] = None, cancel: Optional[procs.CancelToken] = None) -> None:
        self._refuse_writes("fetch")
        args = ["fetch", "--quiet", "--prune", remote]
        res = procs.run([*GIT, "-C", self.path, *args], timeout=timeout or self.timeout, cancel=cancel or self.cancel)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip().splitlines()
            raise GitError(f"git {' '.join(args)}: {msg[-1] if msg else 'exit ' + str(res.returncode)}")

    def current_branch(self) -> Optional[str]:
        name = self.out("branch", "--show-current")
        return name or None

    def rev(self, ref: str) -> Optional[str]:
        res = self._run(["rev-parse", "--verify", "--quiet", ref + "^{commit}"])
        sha = res.stdout.strip()
        return sha if res.returncode == 0 and sha else None

    def has_commit(self, sha: str) -> bool:
        return bool(sha) and self.ok("cat-file", "-e", sha + "^{commit}")

    def fetch_default(
        self, remote: str, timeout: Optional[float] = None, cancel: Optional[procs.CancelToken] = None
    ) -> Optional[str]:
        """Ask the remote which of main/master is its default branch now, and
        fetch that branch explicitly when the fetch refspecs leave it out (a
        --single-branch clone, or a negative refspec). Returns the branch.

        The local refs/remotes/<remote>/HEAD is set at clone time and plain
        fetches keep it, so after upstream switches master -> main it would
        go on pointing at master; asking the remote avoids following that.
        """
        self._refuse_writes("fetch")  # it may fetch the branch (and asks the remote)
        timeout = timeout or self.timeout
        cancel = cancel or self.cancel
        res = procs.run(
            [*GIT, "-C", self.path, "ls-remote", "--symref", remote, "HEAD", "refs/heads/main", "refs/heads/master"],
            timeout=timeout, cancel=cancel,
        )
        if res.returncode != 0:
            msg = (res.stderr or "").strip().splitlines()
            raise GitError(f"git ls-remote {remote}: {msg[-1] if msg else 'exit ' + str(res.returncode)}")
        head, tips = None, {}
        for line in res.stdout.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                head = line[len("ref: refs/heads/"):].split("\t", 1)[0]
            elif "\trefs/heads/" in line:
                sha, name = line.split("\trefs/heads/", 1)
                tips[name] = sha.strip()
        heads = set(tips)
        branch = head if head in {"main", "master"} and head in heads else next((b for b in ("main", "master") if b in heads), None)
        if not branch:
            return None
        specs = self._run(["config", "--get-all", f"remote.{remote}.fetch"]).stdout.split()
        wildcard = any(s.lstrip("+") == f"refs/heads/*:refs/remotes/{remote}/*" for s in specs)
        # Also when our ref is missing or behind what the remote just
        # reported: the branch may have appeared (or moved) after the fetch.
        have = self._run(["rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{branch}"]).stdout.strip()
        if not wildcard or any(s.startswith("^") for s in specs) or have != tips.get(branch):
            args = ["fetch", "--quiet", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"]
            res = procs.run([*GIT, "-C", self.path, *args], timeout=timeout, cancel=cancel)
            if res.returncode != 0:
                msg = (res.stderr or "").strip().splitlines()
                raise GitError(f"git {' '.join(args)}: {msg[-1] if msg else 'exit ' + str(res.returncode)}")
        return branch

    def newest_input_time(self, paths: Sequence[str], ignores: Optional[Dict[str, Sequence[str]]] = None) -> Optional[float]:
        """Newest mtime/ctime among every tracked and untracked input file and
        their directories: a file edited and restored has unchanged content
        but a new ctime, and a file created and removed again leaves only its
        directory's times behind. (Directories also move for ignored files
        created or removed in them, so this errs towards "changed".)"""
        files = set(self.zlist("ls-files", "-z", "--", *paths)) | set(self.context_files(paths, ignores))
        # The repo root only when an input is the whole repo: unrelated files
        # created there must not invalidate a build of a subdirectory.
        root = {"."} if any(p in (".", "") for p in paths) else set()
        # Input paths that are files (a Dockerfile outside the context, its
        # <Dockerfile>.dockerignore, which may not exist yet): a transient one
        # shows only in its directory's times.
        file_dirs = {
            os.path.dirname(p) or "." for p in paths
            if p not in (".", "") and not os.path.isdir(os.path.join(self.path, p))
        }
        names = files | _parent_dirs(sorted(files), paths) | {p for p in paths if p not in (".", "")} | root | file_dirs
        newest: Optional[float] = None
        for entry in self.zlist("ls-files", "-z", "-s", "--", *paths):
            meta, _, rel = entry.partition("\t")
            if meta.startswith("160000 ") and os.path.exists(os.path.join(self.path, rel, ".git")):
                # A submodule: in-place edits inside it don't touch its
                # directory, so look at its own files.
                t = self.sub(os.path.join(self.path, rel)).newest_input_time(
                    ["."], {".": [""]}
                )
                if t is not None:
                    newest = t if newest is None else max(newest, t)
        for rel in names:
            if self.cancel is not None:
                self.cancel.check()
            try:
                st = os.lstat(os.path.join(self.path, rel))
            except OSError:
                continue
            t = max(st.st_mtime, st.st_ctime)
            newest = t if newest is None else max(newest, t)
        return newest

    def local_change_time(self, paths: Sequence[str], ignores: Optional[Dict[str, Sequence[str]]] = None) -> Optional[float]:
        """When the uncommitted inputs last changed: the newest ctime among
        changed tracked files and untracked inputs (a deleted file counts by
        its directory). ctime, unlike mtime, can't be set back by cp -p or tar,
        so a file copied in later never looks older than it is.

        Unchanged tracked files don't count: checkouts and pulls rewrite them
        (same content, new ctime), so their ctime routinely postdates images
        built from that very content; commit time is the signal for them.
        Directories don't count either: their ctime moves whenever anything
        inside is created or removed, ignored files included.
        """
        names = set(self.zlist("diff", *DIFF_FLAGS, "--name-only", "-z", "HEAD", "--", *paths))
        names |= set(self.context_files(paths, ignores))
        names |= set(self.hidden_changes(paths))  # edits git status doesn't show
        newest: Optional[float] = None
        for rel in names:
            if self.cancel is not None:
                self.cancel.check()
            full = os.path.join(self.path, rel)
            if os.path.isdir(full) and os.path.exists(os.path.join(full, ".git")):
                # A changed submodule: its directory's times say nothing about
                # edits to files inside; ask the submodule itself.
                sub = self.sub(full)
                inner = sub.local_change_time(["."], {".": [""]})
                commit_t = sub.last_commit_time(["."])
                for t in (inner, commit_t):
                    if t is not None:
                        newest = t if newest is None else max(newest, t)
                continue
            if os.path.isdir(full) and not os.path.islink(full) and os.listdir(full):
                # A directory docker sends (its files may all be ignored): its
                # ctime moves with files written inside, so it only bounds
                # when it appeared. Older than the image: it was there. Newer:
                # nothing shows the image has it, so it counts as a change.
                try:
                    t = os.lstat(full).st_ctime
                except OSError:
                    continue
                newest = t if newest is None else max(newest, t)
                continue
            for candidate in (full, os.path.dirname(full)):
                try:
                    st = os.lstat(candidate)
                except OSError:
                    continue
                t = max(st.st_mtime, st.st_ctime)
                newest = t if newest is None else max(newest, t)
                break
        return newest

    def normalizes(self) -> bool:
        """Whether git may convert files (line endings, filters), so that its
        diff can call files clean whose bytes differ from what was built."""
        res = self._run(["config", "--get", "core.autocrlf"])
        if res.returncode == 0 and res.stdout.strip().lower() not in ("", "false"):
            return True
        if self._run(["config", "--get", "core.attributesFile"]).returncode == 0:
            return True
        info = os.path.join(self.out("rev-parse", "--path-format=absolute", "--git-common-dir"), "info", "attributes")
        if os.path.isfile(info):
            return True
        # git's global and system attribute files (git var knows them from 2.42;
        # older gits use the XDG location and /etc/gitattributes).
        for var, fallback in (
            ("GIT_ATTR_GLOBAL", os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "git", "attributes")),
            ("GIT_ATTR_SYSTEM", "/etc/gitattributes"),
        ):
            res = self._run(["var", var])
            path = res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else fallback
            if os.path.isfile(path):
                return True
        # .gitattributes files take effect tracked, untracked or even ignored.
        self._guard()
        res = procs.run(
            ["git", "--glob-pathspecs", "-C", self.path, "ls-files", "-z", "--cached", "--others",
             "--", "**/.gitattributes"],
            timeout=self.timeout, cancel=self.cancel, env=self._env,
        )
        return res.returncode == 0 and bool(res.stdout.strip("\0"))

    def mode_fingerprint(self, paths: Sequence[str]) -> str:
        """Hash of tracked inputs' metadata git doesn't see.

        The full permission bits of files and directories (git records only
        the executable bit, but COPY keeps the mode), and, where git converts
        files (autocrlf, .gitattributes), their exact bytes: a CRLF -> LF fix
        is "clean" to git but changes what COPY puts in the image.
        """
        files = self.zlist("ls-files", "-z", "--", *paths)
        entries = set(files) | _parent_dirs(files, paths) | {p for p in paths if p not in (".", "")}
        raw = self.normalizes()
        h = hashlib.sha256()
        for rel in sorted(entries):
            full = os.path.join(self.path, rel)
            try:
                st = os.lstat(full)
                mode = st.st_mode
            except OSError:
                mode = 0  # deleted: the diff part of the fingerprint covers it
            h.update(rel.encode("utf-8", "surrogateescape") + f"\0{mode:o}\0".encode())
            if raw and mode and stat.S_ISREG(mode):
                self._hash_file(h, full)
        # Submodules: their own permission bits (and bytes, if they normalize).
        for entry in self.zlist("ls-files", "-z", "-s", "--", *paths):
            meta, _, rel = entry.partition("\t")
            if meta.startswith("160000 ") and os.path.exists(os.path.join(self.path, rel, ".git")):
                inner = self.sub(os.path.join(self.path, rel))
                h.update(f"\0sub:{rel}:{inner.mode_fingerprint(['.'])}".encode("utf-8", "surrogateescape"))
        return h.hexdigest()[:32]

    def common_dir(self) -> str:
        """The git directory shared by all linked worktrees of this repo."""
        out = self.out("rev-parse", "--path-format=absolute", "--git-common-dir")
        return os.path.realpath(out)

    def default_branch(self, remote: str, prefer: Optional[str] = None) -> Optional[str]:
        """main or master on the remote: prefer (what the remote reported just
        now), else the remote's HEAD as last recorded, else whichever exists.

        Refs are always fully qualified: a tag named "origin/main" must never
        stand in for the remote branch.
        """
        if prefer in {"main", "master"} and self.rev(f"refs/remotes/{remote}/{prefer}"):
            return prefer
        res = self._run(["symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD"])
        if res.returncode == 0:
            name = res.stdout.strip().rsplit("/", 1)[-1]
            if name in {"main", "master"} and self.rev(f"refs/remotes/{remote}/{name}"):
                return name
        for name in ("main", "master"):
            if self.rev(f"refs/remotes/{remote}/{name}"):
                return name
        return None

    def has_path(self, ref: str, path: str) -> bool:
        return self.ok("cat-file", "-e", f"{ref}:{path}")

    def context_files(self, paths: Sequence[str], ignores: Optional[Dict[str, Sequence[str]]] = None) -> List[str]:
        """Untracked files under paths that a docker build would send.

        ignores maps a path to the ignore files of the ways docker sends it
        ("" = unfiltered); by default each path's own .dockerignore. A file
        counts when any of them sends it. Untracked nested git checkouts are
        listed file by file (git reports them as one directory entry).
        Git-ignored files are left out on purpose: in practice they are
        runtime data, dependencies, caches and agent worktrees that live in
        build contexts (often by the thousand) without being COPYed, and
        counting them would flag images as stale forever. Build output made
        on the host and git-ignored is therefore not tracked.
        """
        if ignores is None:
            ignores = {p: [os.path.join(self.path, p, ".dockerignore")] for p in paths}
        untracked: List[str] = []
        for entry in self.zlist("ls-files", "-z", "--others", "--exclude-standard", "--", *paths):
            if not entry.endswith("/"):
                untracked.append(entry)
                continue
            for dirpath, dirnames, filenames in os.walk(os.path.join(self.path, entry)):
                dirnames.sort()
                for f in filenames + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
                    untracked.append(os.path.relpath(os.path.join(dirpath, f), self.path).replace(os.sep, "/"))
        # Empty untracked directories (COPY creates them). git collapses an
        # untracked tree to its top "dir/", so look inside for empty ones.
        for entry in self.zlist("ls-files", "-z", "--others", "--exclude-standard", "--directory", "--", *paths):
            full = os.path.join(self.path, entry)
            if not entry.endswith("/") or not os.path.isdir(full) or os.path.islink(full.rstrip("/")):
                continue
            for dirpath, dirnames, filenames in os.walk(full):
                if os.path.exists(os.path.join(dirpath, ".git")) and dirpath != full.rstrip("/"):
                    dirnames[:] = []
                    continue  # a nested checkout: its files are listed above
                if not dirnames and not filenames:
                    untracked.append(os.path.relpath(dirpath, self.path).replace(os.sep, "/"))
        matchers = {
            p: [DockerIgnore.load_file(f) if f else None for f in (ignores.get(p) or [""])] for p in paths
        }
        def sent(rel: str) -> bool:
            for base, ways in matchers.items():
                if base in (".", ""):
                    inner = rel
                elif rel == base:
                    return True  # an input that is a single file, like a Dockerfile
                elif rel.startswith(base.rstrip("/") + "/"):
                    inner = rel[len(base.rstrip("/")) + 1:]
                else:
                    continue
                if any(m is None or not m.excluded(inner) for m in ways):
                    return True
            return False

        found = [rel for rel in untracked if sent(rel)]
        # A directory docker doesn't exclude is sent (and created by COPY)
        # even when every file in it is excluded: add those directories.
        covered = _parent_dirs(found, paths) | set(found)
        roots = {p.rstrip("/") for p in paths}
        for rel in set(untracked) - set(found):
            d = os.path.dirname(rel)
            while d and d not in roots and d not in covered:
                covered.add(d)
                if os.path.isdir(os.path.join(self.path, d)) and any(
                    d.startswith(r + "/") or r in (".", "") for r in roots
                ) and sent(d):
                    found.append(d)
                d = os.path.dirname(d)
        return sorted(set(found))

    def tree_fingerprint(self, paths: Sequence[str], ignores: Optional[Dict[str, Sequence[str]]] = None) -> str:
        """Identifies the uncommitted state of a build's inputs ("" = none).

        Covers tracked changes (diff against HEAD, mode changes included) and
        the untracked files a docker build would send (see context_files), by
        name, permission bits and content, since COPY keeps all three.
        """
        # Raw bytes: decoding would fold CRLF into LF and invalid UTF-8 into
        # U+FFFD, making different edits look the same.
        self._guard()
        diff = procs.run(
            [*GIT, "-C", self.path, "diff", *DIFF_FLAGS, "HEAD", "--binary", "--", *paths],
            timeout=120, cancel=self.cancel, binary=True, env=self._env,
        )
        if diff.returncode != 0:
            raise GitError((diff.stderr or "").strip() or "git diff failed")
        # Files git is told not to look at (assume-unchanged, skip-worktree):
        # their edits are missing from the diff, so their bytes count directly.
        extra = sorted(set(self.context_files(paths, ignores)) | set(self.hidden_changes(paths)))
        # A dirty submodule shows in the parent's diff only as "<sha>-dirty":
        # further edits inside it don't change that, so its own state counts.
        subs = []
        for entry in self.zlist("ls-files", "-z", "-s", "--", *paths):
            meta, _, rel = entry.partition("\t")
            if meta.startswith("160000 ") and os.path.exists(os.path.join(self.path, rel, ".git")):
                inner = self.sub(os.path.join(self.path, rel))
                fp = inner.tree_fingerprint(["."], {".": [""]})
                if fp:
                    subs.append(f"{rel}\0{fp}".encode("utf-8", "surrogateescape"))
        if not diff.stdout and not extra and not subs:
            return ""
        h = hashlib.sha256(diff.stdout)
        for sub in subs:
            h.update(b"\0sub:" + sub)
        for rel in sorted(_parent_dirs(extra, paths)):
            try:
                h.update(f"\0dir:{rel}:{os.lstat(os.path.join(self.path, rel)).st_mode:o}".encode("utf-8", "surrogateescape"))
            except OSError:
                pass
        for rel in extra:
            h.update(b"\0" + rel.encode("utf-8", "surrogateescape") + b"\0")
            full = os.path.join(self.path, rel)
            try:
                st = os.lstat(full)
                h.update(f"mode:{st.st_mode:o}:".encode())
                if stat.S_ISLNK(st.st_mode):
                    h.update(b"link:" + os.readlink(full).encode("utf-8", "surrogateescape"))
                elif not stat.S_ISREG(st.st_mode):
                    h.update(b"special")  # FIFO, socket, device: opening could block forever
                else:
                    self._hash_file(h, full)
            except OSError:
                h.update(b"unreadable")
        return h.hexdigest()

    def _hash_file(self, h, full: str) -> None:
        """Feed a regular file's bytes into h. Opened so that a file replaced
        by a FIFO after the caller's lstat can't block (see fsutil)."""
        fd = open_regular(full)
        if fd is None:
            h.update(b"special-or-unreadable")
            return
        with os.fdopen(fd, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                if self.cancel is not None:
                    self.cancel.check()  # large files on slow disks
                h.update(chunk)

    def count(self, rev_range: str) -> int:
        return int(self.out("rev-list", "--count", rev_range) or 0)

    def changes(self) -> Tuple[int, int]:
        """(tracked files with changes, untracked files). Tracked changes
        include edits git status hides because of assume-unchanged or
        skip-worktree flags."""
        out = self.out("status", "--porcelain", "--ignore-submodules=none")
        tracked = untracked = 0
        for line in out.splitlines():
            if line.startswith("??"):
                untracked += 1
            elif line.strip():
                tracked += 1
        return tracked + len(self.hidden_changes()), untracked

    def _blob_id(self, data: bytes) -> str:
        """git's object id for a blob holding data (sha1 or sha256 repos)."""
        algo = self._run(["rev-parse", "--show-object-format"]).stdout.strip() or "sha1"
        return hashlib.new(algo, b"blob %d\0" % len(data) + data).hexdigest()

    def raw_changed_after(self, paths: Sequence[str], when: float) -> bool:
        """Whether a tracked input touched after `when` has bytes other than
        a fresh checkout would write, although git calls it unchanged: where
        git converts line endings or runs filters, its diff can't see a
        CRLF<->LF edit, but COPY takes the raw bytes. (The reference is the
        checkout form, `git cat-file --filters`, since that's what an image
        built from a clean checkout contains.)"""
        normalizes = self.normalizes()
        transformed: Optional[set] = None
        for entry in self.zlist("ls-files", "-z", "-s", "--", *paths):
            meta, _, rel = entry.partition("\t")
            parts = meta.split()
            if len(parts) > 1 and parts[0] == "160000":
                # A submodule: its own attributes decide; check its files.
                inner = os.path.join(self.path, rel)
                if os.path.exists(os.path.join(inner, ".git")) and self.sub(inner).raw_changed_after(["."], when):
                    return True
                continue
            if not normalizes:
                continue
            if len(parts) < 2 or parts[0] not in ("100644", "100755"):
                continue
            if transformed is None:
                transformed = self._transformed(paths)
            if rel not in transformed:
                continue  # stored and checked out byte for byte: the diff sees it
            if self.cancel is not None:
                self.cancel.check()
            full = os.path.join(self.path, rel)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or max(st.st_mtime, st.st_ctime) <= when:
                continue
            if st.st_size > RAW_COMPARE_MAX:
                return True  # too big to compare in memory: can't vouch for it
            self._guard()
            res = procs.run(
                [*GIT, "-C", self.path, "cat-file", "--filters", f"--path={rel}", parts[1]],
                timeout=self.timeout, cancel=self.cancel, binary=True, env=self._env,
            )
            if res.returncode != 0 or len(res.stdout) != st.st_size:
                return True
            fd = open_regular(full)
            if fd is None:
                continue
            with os.fdopen(fd, "rb") as fh:
                offset = 0
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    if self.cancel is not None:
                        self.cancel.check()
                    if chunk != res.stdout[offset:offset + len(chunk)]:
                        return True
                    offset += len(chunk)
                if offset != len(res.stdout):
                    return True
        return False

    def _transformed(self, paths: Sequence[str]) -> set:
        """Tracked files under paths whose bytes git converts between the
        worktree and the repository (line endings, filters, ident, encoding)."""
        files = self.zlist("ls-files", "-z", "--", *paths)
        autocrlf = self._run(["config", "--get", "core.autocrlf"]).stdout.strip().lower()
        if autocrlf in ("true", "input"):
            return set(files)
        out: set = set()
        for i in range(0, len(files), 200):
            self._guard()
            res = procs.run(
                [*GIT, "-C", self.path, "check-attr", "-z", "text", "eol", "filter", "ident",
                 "working-tree-encoding", "--", *files[i:i + 200]],
                timeout=self.timeout, cancel=self.cancel, binary=True, env=self._env,
            )
            # Bytes, decoded like the file names above: names that aren't
            # valid UTF-8 must still match.
            fields = [os.fsdecode(f) for f in res.stdout.split(b"\0")]
            for j in range(0, len(fields) - 2, 3):
                if fields[j + 2] not in ("unspecified", "unset", ""):
                    out.add(fields[j])
        return out

    def hidden_changes(self, paths: Sequence[str] = ()) -> List[str]:
        """Tracked files flagged assume-unchanged or skip-worktree whose
        working copy differs from the index (git status won't say so).
        A skip-worktree file absent from the worktree (sparse checkout) isn't
        a change: docker can't send it either way."""
        flagged, changed = [], []
        for entry in self.zlist("ls-files", "-z", "-v", "--", *paths):
            tag, _, rel = entry.partition(" ")
            # "S" skip-worktree; lowercase when assume-unchanged is set too.
            skip_worktree = tag in ("S", "s")
            if not (skip_worktree or (len(tag) == 1 and tag.islower())):
                continue
            if os.path.lexists(os.path.join(self.path, rel)):
                flagged.append(rel)
            elif not skip_worktree:
                changed.append(rel)  # assume-unchanged but deleted: a real change
        if not flagged:
            return changed
        # git compares the executable bit unless core.fileMode is off.
        filemode = self._run(["config", "--type=bool", "--get", "core.fileMode"]).stdout.strip() != "false"
        index = {}
        for entry in self.zlist("ls-files", "-z", "-s", "--", *flagged):
            meta, _, rel = entry.partition("\t")
            parts = meta.split()
            index[rel] = (parts[0], parts[1]) if len(parts) > 1 else ("", "")
        for rel in flagged:
            full = os.path.join(self.path, rel)
            mode, blob = index.get(rel, ("", ""))
            if os.path.islink(full):
                # A symlink's blob is its target text; unchanged if both agree.
                if mode != "120000" or self._blob_id(os.fsencode(os.readlink(full))) != blob:
                    changed.append(rel)
                continue
            if mode == "120000" or not os.path.isfile(full):
                changed.append(rel)  # a type change; hashed as such
                continue
            if filemode and mode in ("100644", "100755"):
                executable = bool(os.lstat(full).st_mode & 0o100)
                if executable != (mode == "100755"):
                    changed.append(rel)  # only the executable bit changed
                    continue
            res = self._run(["hash-object", "--", rel])  # same filters as git add
            if res.returncode != 0 or res.stdout.strip() != blob:
                changed.append(rel)
        return changed

    def worktree_branches(self) -> Dict[str, str]:
        """branch -> path for branches checked out in *other* worktrees."""
        out = self.out("worktree", "list", "--porcelain")
        result: Dict[str, str] = {}
        own = os.path.realpath(self.toplevel(self.path) or self.path)
        path = None
        for line in out.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):]
            elif line.startswith("branch ") and path and os.path.realpath(path) != own:
                ref = line[len("branch "):]
                if ref.startswith("refs/heads/"):
                    result[ref[len("refs/heads/"):]] = path
        return result

    def log(self, rev_range: str, limit: int = 20, bodies: int = 0) -> List[dict]:
        """Commits in rev_range, newest first. bodies: the newest this many
        also carry their message body ("body", cut to BODY_CHARS): where a
        commit says what it changes (a BREAKING CHANGE footer, for one)."""
        sep = "\x1f"
        out = self.out("log", f"--max-count={limit}", f"--format=%H{sep}%s{sep}%an{sep}%ct", rev_range)
        commits = []
        for line in out.splitlines():
            parts = line.split(sep)
            if len(parts) == 4:
                commits.append({"sha": parts[0], "subject": parts[1], "author": parts[2], "time": int(parts[3])})
        if bodies and commits:
            try:
                found = self.bodies([c["sha"] for c in commits[:bodies]])
            except GitError:
                found = {}  # the bodies are extra: never a failed check, just not read
            for commit in commits[:bodies]:
                if commit["sha"] in found:
                    # "" when read and empty; no key: not read (a reader
                    # must say so, not take it for an empty message).
                    commit["body"] = found[commit["sha"]]
        return commits

    def bodies(self, shas: Sequence[str]) -> Dict[str, str]:
        """sha -> message body (cut to BODY_CHARS, "" for none) of these
        commits. Each commit's object size is asked first: one larger than
        BODY_MAX_BYTES isn't read (BODY_TOO_LONG), so the output read here
        is bounded in bytes. A body may hold any byte but NUL: each record
        is NUL-terminated (-z) and starts with its sha on a line of its own."""
        found: Dict[str, str] = {}
        small = []
        for sha in shas:
            size = self.out("cat-file", "-s", sha)
            if not size.isdigit():
                continue
            if int(size) > BODY_MAX_BYTES:
                found[sha] = BODY_TOO_LONG
            else:
                small.append(sha)
        if small:
            # --no-show-signature: log.showSignature would print each
            # signed commit's check ahead of its sha.
            out = self.out("log", "-z", "--no-show-signature", "--no-walk=unsorted", "--format=%H%n%b", *small)
            wanted = set(small)
            for record in out.split("\0"):
                sha, _, body = record.lstrip("\n").partition("\n")
                if sha in wanted:
                    found[sha] = clip_body(body)
        return found

    def subject(self, ref: str) -> str:
        return self.out("log", "-1", "--format=%s", ref)

    def changed(self, old: str, new: str, paths: Sequence[str]) -> bool:
        """True if anything under paths differs between two commits."""
        res = self._run(["diff", *DIFF_FLAGS, "--quiet", old, new, "--", *paths])
        if res.returncode not in (0, 1):
            raise GitError((res.stderr or "").strip() or "git diff failed")
        return res.returncode == 1

    def last_commit_time(self, paths: Sequence[str], ref: str = "HEAD") -> Optional[int]:
        out = self.out("log", "-1", "--format=%ct", ref, "--", *paths)
        return int(out) if out else None

    def remote_url(self, remote: str) -> str:
        res = self._run(["remote", "get-url", remote])
        return res.stdout.strip() if res.returncode == 0 else ""
