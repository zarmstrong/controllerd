"""Thin wrapper around the git CLI for one checkout."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import stat
from typing import Dict, List, Optional, Sequence, Tuple

from . import gitpolicy, procs, redact
from .config import ConfigError
from .dockerignore import DockerIgnore
from .fsutil import open_regular
from .gitpolicy import GitError, GitPolicyError  # noqa: F401 - gitrepo.GitError/GitPolicyError for callers


# Merges and switches are never killed half-way; console shutdown waits this long.
MUTATE_TIMEOUT = 60


# Paths are paths: a directory named ":(glob)x" or "a[1]" must not turn into
# pathspec magic or a wildcard.
GIT = ("git", "--literal-pathspecs")
# The one call that wants a glob on purpose (Git.normalizes).
GIT_GLOB = ("git", "--glob-pathspecs")


def run_git(args: Sequence[str], glob: bool = False, **kw):
    """Every git process controllerd starts goes through here (stage 4a;
    tests/test_git_policy.py fails on a git spawn anywhere else in src/):
    `git --literal-pathspecs <args>` (`--glob-pathspecs` with glob) under
    gitpolicy.git_env(), the environment with controllerd's protected
    config overlay (no credentials in URLs, the opt-in GitHub SSH rewrite,
    the trusted directories). kw: procs.run's (timeout, cancel, protect,
    binary, grace). Raises GitPolicyError, starting nothing, when the
    overlay can't be built. The overlay's first `git version` read runs
    under this command's cancel token and grace (Cancelled stops it too)."""
    env = gitpolicy.git_env(cancel=kw.get("cancel"), grace=kw.get("grace", procs.GRACE))
    return procs.run([*(GIT_GLOB if glob else GIT), *args], env=env, **kw)


# What CONTROLLERD_GITHUB_SSH_REWRITE turns https://github.com/ into.
SSH_GITHUB = gitpolicy.GITHUB_SSH[0][len("url."):-len(".insteadOf")]


class RemoteRefused(GitError):
    """A remote controllerd won't contact: with CONTROLLERD_GITHUB_SSH_REWRITE
    on, another insteadOf rule sends its https://github.com/ URL elsewhere
    (Git.check_transport). The message went through redact.clean."""


# Why a path isn't a checkout git will work in (NotACheckout.kind).
MISSING, INACCESSIBLE, NOT_GIT, OWNERSHIP = "missing", "inaccessible", "not-git", "ownership"
_DUBIOUS = re.compile(r"detected dubious ownership in repository at '(.*)'")


class NotACheckout(GitError):
    """A path git won't work in, and why (kind): it doesn't exist
    (MISSING), the user controllerd runs as can't read it (INACCESSIBLE),
    it isn't inside a git checkout (NOT_GIT), or git refuses the checkout
    because another user owns it (OWNERSHIP: git's "dubious ownership"
    check; CONTROLLERD_GIT_SAFE_DIRECTORIES or the owner fixes it). reason
    is the short form (a skipped service's reason, a refused dependency's)."""

    def __init__(self, path: str, kind: str) -> None:
        self.path = path
        self.kind = kind
        shown = redact.clean(path)
        self.reason = {
            MISSING: "doesn't exist",
            INACCESSIBLE: "can't be read by the user controllerd runs as (permission denied)",
            NOT_GIT: "is not a git checkout",
            OWNERSHIP: ("is owned by another user, so git refuses it (\"dubious ownership\"): make it owned by "
                        "the user controllerd runs as, or list its exact path in CONTROLLERD_GIT_SAFE_DIRECTORIES"),
        }[kind]
        if kind == OWNERSHIP:
            message = (f"git refuses the checkout {shown}: it is owned by another user than the one controllerd "
                       "runs as (git's \"dubious ownership\" check). Make it owned by that user, or list its exact "
                       "path in CONTROLLERD_GIT_SAFE_DIRECTORIES (docs/troubleshooting.md)")
        else:
            message = f"{shown} {self.reason}"
        super().__init__(message)


def dubious_ownership(text: str) -> Optional[str]:
    """The checkout git refused for its owner ("detected dubious ownership
    in repository at '<path>'"), or None."""
    m = _DUBIOUS.search(text or "")
    return m.group(1) if m else None


def _error(what: str, res, stdout: bool = False) -> GitError:
    """The GitError for a failed command: `<what>: <git's last line>` (its
    stdout's when stderr is empty and stdout is text), credentials and
    secrets removed (redact.clean); git refusing the checkout for its owner
    is a NotACheckout (OWNERSHIP) instead, whatever the command."""
    text = res.stderr or ""
    if not text and stdout and isinstance(res.stdout, str):
        text = res.stdout
    owned = dubious_ownership(text)
    if owned is not None:
        return NotACheckout(owned, OWNERSHIP)
    lines = text.strip().splitlines()
    return GitError(redact.clean(f"{what}: {lines[-1] if lines else 'exit ' + str(res.returncode)}"))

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
    """A commit message body cut to room characters, saying so. Callers
    pass text cleaned when it came in (redact.clean: git's output here,
    GitHub's in images._GitHubCache); the cut piece is cleaned once more,
    redact's guard against user information the cut left without its @."""
    body = body.strip()
    if len(body) <= room:
        return body
    return redact.clean(body[:room].rstrip()) + "\n(cut short)"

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


class Git:
    def __init__(self, path: str, timeout: float = 60, cancel: Optional[procs.CancelToken] = None) -> None:
        self.path = path
        self.timeout = timeout
        self.cancel = cancel

    # -- plumbing -----------------------------------------------------------
    def _run(self, args: Sequence[str], timeout: Optional[float] = None, cancellable: bool = True):
        return run_git(
            ["-C", self.path, *args],
            timeout=timeout or self.timeout,
            cancel=self.cancel if cancellable else None,
            protect=not cancellable,
        )

    def mutate(self, *args: str, timeout: Optional[float] = None) -> str:
        """Run a command that changes the checkout (merge, switch).

        Never interrupted by cancellation or signals: killing git mid-checkout
        can leave a half-updated tree and a stale index.lock. Bounded by
        MUTATE_TIMEOUT, which console shutdown waits out.
        """
        if self.cancel is not None:
            self.cancel.check()
        return self.out(*args, timeout=timeout or MUTATE_TIMEOUT, cancellable=False)

    def zlist(self, *args: str) -> List[str]:
        """NUL-separated output (-z) as a list. Read as bytes and decoded with
        os.fsdecode, so any valid file name (CR, non-UTF-8 bytes) survives."""
        res = run_git(["-C", self.path, *args], timeout=self.timeout, cancel=self.cancel, binary=True)
        if res.returncode != 0:
            raise _error(f"git {' '.join(args)}", res)
        return [os.fsdecode(p) for p in res.stdout.split(b"\0") if p]

    def out(self, *args: str, timeout: Optional[float] = None, cancellable: bool = True) -> str:
        res = self._run(args, timeout, cancellable)
        if res.returncode != 0:
            raise _error(f"git {' '.join(args)}", res, stdout=True)
        return res.stdout.strip()

    def ok(self, *args: str) -> bool:
        return self._run(args).returncode == 0

    # -- queries ------------------------------------------------------------
    @staticmethod
    def toplevel(path: str, cancel: Optional[procs.CancelToken] = None) -> str:
        """The top of the checkout path is in. Stage 4a: never None; a path
        git won't work in raises NotACheckout saying why (missing,
        inaccessible, not Git, or owned by another user, which is never
        reported as "not a checkout"), any other failure GitError."""
        try:
            st = os.stat(path)
        except PermissionError:
            raise NotACheckout(path, INACCESSIBLE) from None
        except OSError:
            raise NotACheckout(path, MISSING) from None
        if not stat.S_ISDIR(st.st_mode):
            raise NotACheckout(path, MISSING)
        res = run_git(["-C", path, "rev-parse", "--show-toplevel"], timeout=30, cancel=cancel)
        # Only drop git's line terminator: whitespace can be part of a path.
        top = res.stdout[:-1] if res.stdout.endswith("\n") else res.stdout
        if res.returncode == 0 and top:
            return top
        err = res.stderr or ""
        owned = dubious_ownership(err)
        if owned is not None:
            raise NotACheckout(owned, OWNERSHIP)
        if "not a git repository" in err or "must be run in a work tree" in err or res.returncode == 0:
            raise NotACheckout(path, NOT_GIT)  # (a bare repository or a .git directory: no work tree either)
        if "cannot change to" in err:
            raise NotACheckout(path, INACCESSIBLE if "Permission denied" in err else MISSING)
        raise _error(f"git couldn't read {path}", res)

    def check_transport(self, remote: str, timeout: Optional[float] = None,
                        cancel: Optional[procs.CancelToken] = None, grace: float = procs.GRACE) -> None:
        """With CONTROLLERD_GITHUB_SSH_REWRITE on and the remote's configured
        URL (its first remote.<remote>.url) starting with https://github.com/,
        the URL git will really use (`git ls-remote --get-url`: insteadOf
        applied, nothing contacted) must be git@github.com:..., else
        RemoteRefused: another insteadOf rule (a longer prefix, or one of the
        same length read earlier: the repo's own config, an inherited process
        entry) wins over controllerd's, and git picks its rule; controllerd
        doesn't predict that choice, it reads it. Run before every command
        that contacts the remote (fetch, remote_tip, fetch_default)."""
        try:
            rewrite = gitpolicy.ssh_rewrite()
        except ConfigError as exc:
            raise GitPolicyError(str(exc)) from None
        if not rewrite:
            return
        kw = dict(timeout=timeout or self.timeout, cancel=cancel or self.cancel, grace=grace)
        res = run_git(["-C", self.path, "config", "--get-all", f"remote.{remote}.url"], **kw)
        configured = res.stdout.splitlines() if res.returncode == 0 else []
        if not configured or not configured[0].strip().startswith(gitpolicy.GITHUB_SSH[1]):
            return  # not a GitHub HTTPS remote: the rewrite isn't for it
        res = run_git(["-C", self.path, "ls-remote", "--get-url", remote], **kw)
        if res.returncode != 0:
            raise _error(f"git ls-remote --get-url {remote}", res)
        lines = res.stdout.strip().splitlines()
        used = lines[0].strip() if lines else ""
        if not used.startswith(SSH_GITHUB):
            raise RemoteRefused(redact.clean(
                f"{remote}: another insteadOf rule takes precedence over CONTROLLERD_GITHUB_SSH_REWRITE "
                f"(git would use {used or 'no URL'}, not {SSH_GITHUB}...): run `git -C {shlex.quote(self.path)} "
                "config --show-origin --get-regexp '^url\\..*\\.insteadof$'` to find it"))

    def fetch(self, remote: str, timeout: Optional[float] = None, cancel: Optional[procs.CancelToken] = None) -> None:
        self.check_transport(remote, timeout, cancel)
        args = ["fetch", "--quiet", "--prune", remote]
        res = run_git(["-C", self.path, *args], timeout=timeout or self.timeout, cancel=cancel or self.cancel)
        if res.returncode != 0:
            raise _error(f"git {' '.join(args)}", res, stdout=True)

    def current_branch(self) -> Optional[str]:
        name = self.out("branch", "--show-current")
        return name or None

    def rev(self, ref: str) -> Optional[str]:
        res = self._run(["rev-parse", "--verify", "--quiet", ref + "^{commit}"])
        sha = res.stdout.strip()
        return sha if res.returncode == 0 and sha else None

    def has_commit(self, sha: str) -> bool:
        return bool(sha) and self.ok("cat-file", "-e", sha + "^{commit}")

    def remote_tip(
        self, remote: str, branch: str, timeout: Optional[float] = None, cancel: Optional[procs.CancelToken] = None,
        grace: float = procs.GRACE,
    ) -> Optional[str]:
        """The commit refs/heads/<branch> points at on the remote now (`git
        ls-remote`: one listing, no objects transferred, nothing written in
        the checkout), with the same git environment as fetch (procs'
        base_env). None when the remote has no such branch. Raises GitError
        when the remote can't be listed (the message is git's last stderr
        line, as fetch's) or answers something that isn't a commit ID.

        ls-remote matches patterns against the tail of each ref, so only
        the exact ref name counts (refs/heads/x/refs/heads/main is not main).
        grace: seconds between SIGTERM and SIGKILL when the command's group
        is stopped (procs.run's; the ref watch's shutdown uses a short one).
        """
        self.check_transport(remote, timeout, cancel, grace)
        ref = f"refs/heads/{branch}"
        args = ["ls-remote", remote, ref]
        res = run_git(["-C", self.path, *args], timeout=timeout or self.timeout, cancel=cancel or self.cancel,
                      grace=grace)
        if res.returncode != 0:
            raise _error(f"git ls-remote {remote}", res)
        for line in res.stdout.splitlines():
            sha, sep, name = line.partition("\t")
            if sep and name == ref:
                sha = sha.strip()
                if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
                    raise GitError(redact.clean(f"git ls-remote {remote}: unexpected answer for {ref}"))
                return sha
        return None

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
        timeout = timeout or self.timeout
        cancel = cancel or self.cancel
        self.check_transport(remote, timeout, cancel)
        res = run_git(
            ["-C", self.path, "ls-remote", "--symref", remote, "HEAD", "refs/heads/main", "refs/heads/master"],
            timeout=timeout, cancel=cancel,
        )
        if res.returncode != 0:
            raise _error(f"git ls-remote {remote}", res)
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
            res = run_git(["-C", self.path, *args], timeout=timeout, cancel=cancel)
            if res.returncode != 0:
                raise _error(f"git {' '.join(args)}", res)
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
                t = Git(os.path.join(self.path, rel), timeout=self.timeout, cancel=self.cancel).newest_input_time(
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
                inner = Git(full, timeout=self.timeout, cancel=self.cancel).local_change_time(["."], {".": [""]})
                commit_t = Git(full, timeout=self.timeout, cancel=self.cancel).last_commit_time(["."])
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
        res = run_git(
            ["-C", self.path, "ls-files", "-z", "--cached", "--others", "--", "**/.gitattributes"],
            glob=True, timeout=self.timeout, cancel=self.cancel,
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
                inner = Git(os.path.join(self.path, rel), timeout=self.timeout, cancel=self.cancel)
                h.update(f"\0sub:{rel}:{inner.mode_fingerprint(['.'])}".encode("utf-8", "surrogateescape"))
        return h.hexdigest()[:32]

    def common_dir(self) -> str:
        """The git directory shared by all linked worktrees of this repo."""
        out = self.out("rev-parse", "--path-format=absolute", "--git-common-dir")
        return os.path.realpath(out)

    def initialized_submodules(self) -> List[str]:
        """The checkouts of this repo's initialized submodules, recursively
        (theirs too), as absolute paths, parents first: index gitlinks
        (mode 160000) whose directory has a .git, as mode_fingerprint
        tells them. One listed but not initialized (no .git: nothing on
        disk to read) is left out, as is one whose path leads outside the
        checkout (a symbolic link: a build doesn't follow it)."""
        top = os.path.realpath(self.path)
        out: List[str] = []
        for entry in self.zlist("ls-files", "-z", "-s"):
            meta, _, rel = entry.partition("\t")
            if not meta.startswith("160000 "):
                continue
            sub = os.path.join(self.path, rel)
            real = os.path.realpath(sub)
            if not real.startswith(top + os.sep) or os.path.islink(sub) or not os.path.isdir(sub):
                continue
            if not os.path.lexists(os.path.join(sub, ".git")):
                continue
            out.append(sub)
            out.extend(Git(sub, timeout=self.timeout, cancel=self.cancel).initialized_submodules())
        return out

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
        diff = run_git(
            ["-C", self.path, "diff", *DIFF_FLAGS, "HEAD", "--binary", "--", *paths],
            timeout=120, cancel=self.cancel, binary=True,
        )
        if diff.returncode != 0:
            raise _error("git diff failed", diff)
        # Files git is told not to look at (assume-unchanged, skip-worktree):
        # their edits are missing from the diff, so their bytes count directly.
        extra = sorted(set(self.context_files(paths, ignores)) | set(self.hidden_changes(paths)))
        # A dirty submodule shows in the parent's diff only as "<sha>-dirty":
        # further edits inside it don't change that, so its own state counts.
        subs = []
        for entry in self.zlist("ls-files", "-z", "-s", "--", *paths):
            meta, _, rel = entry.partition("\t")
            if meta.startswith("160000 ") and os.path.exists(os.path.join(self.path, rel, ".git")):
                inner = Git(os.path.join(self.path, rel), timeout=self.timeout, cancel=self.cancel)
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
                if os.path.exists(os.path.join(inner, ".git")) and Git(
                    inner, timeout=self.timeout, cancel=self.cancel
                ).raw_changed_after(["."], when):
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
            res = run_git(
                ["-C", self.path, "cat-file", "--filters", f"--path={rel}", parts[1]],
                timeout=self.timeout, cancel=self.cancel, binary=True,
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
            res = run_git(
                ["-C", self.path, "check-attr", "-z", "text", "eol", "filter", "ident",
                 "working-tree-encoding", "--", *files[i:i + 200]],
                timeout=self.timeout, cancel=self.cancel, binary=True,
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
        try:
            own = os.path.realpath(self.toplevel(self.path, self.cancel))
        except NotACheckout:
            own = os.path.realpath(self.path)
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
                # Shown and stored text (stage 4a): no URL credentials or secrets.
                commits.append({"sha": parts[0], "subject": redact.clean(parts[1]),
                                "author": redact.clean(parts[2]), "time": int(parts[3])})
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
                    found[sha] = clip_body(redact.clean(body))
        return found

    def subject(self, ref: str) -> str:
        return redact.clean(self.out("log", "-1", "--format=%s", ref))

    def changed(self, old: str, new: str, paths: Sequence[str]) -> bool:
        """True if anything under paths differs between two commits."""
        res = self._run(["diff", *DIFF_FLAGS, "--quiet", old, new, "--", *paths])
        if res.returncode not in (0, 1):
            raise _error("git diff failed", res)
        return res.returncode == 1

    def last_commit_time(self, paths: Sequence[str], ref: str = "HEAD") -> Optional[int]:
        out = self.out("log", "-1", "--format=%ct", ref, "--", *paths)
        return int(out) if out else None

    def remote_url(self, remote: str, raw: bool = False) -> str:
        """The remote's URL, its user information (credentials) removed
        (redact.clean): what may be shown or stored. raw: as git has it,
        credentials included, for parsing in memory only (engine.web_url,
        whose link never carries user information); never shown or stored.

        `git remote get-url` (insteadOf rewrites applied); when git refuses
        that (a URL with a password: transfer.credentialsInUrl=die refuses
        even to show it), the first configured remote.<remote>.url."""
        res = self._run(["remote", "get-url", remote])
        if res.returncode != 0:
            res = self._run(["config", "--get-all", f"remote.{remote}.url"])
            if res.returncode != 0:
                return ""
        lines = res.stdout.strip().splitlines()
        url = lines[0].strip() if lines else ""
        return url if raw else redact.clean(url)
