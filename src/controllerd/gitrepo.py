"""Thin wrapper around the git CLI for one checkout."""

from __future__ import annotations

import hashlib
import os
from typing import Dict, List, Optional, Sequence, Tuple

from . import procs


# Untracked files larger than this are fingerprinted by size and mtime only.
FINGERPRINT_MAX_BYTES = 8 << 20


class GitError(Exception):
    pass


class Git:
    def __init__(self, path: str, timeout: float = 60) -> None:
        self.path = path
        self.timeout = timeout

    # -- plumbing -----------------------------------------------------------
    def _run(self, args: Sequence[str], timeout: Optional[float] = None):
        return procs.run(["git", "-C", self.path, *args], timeout=timeout or self.timeout)

    def out(self, *args: str, timeout: Optional[float] = None) -> str:
        res = self._run(args, timeout)
        if res.returncode != 0:
            msg = (res.stderr or res.stdout or "").strip().splitlines()
            raise GitError(f"git {' '.join(args)}: {msg[-1] if msg else 'exit ' + str(res.returncode)}")
        return res.stdout.strip()

    def ok(self, *args: str) -> bool:
        return self._run(args).returncode == 0

    # -- queries ------------------------------------------------------------
    @staticmethod
    def toplevel(path: str) -> Optional[str]:
        res = procs.run(["git", "-C", path, "rev-parse", "--show-toplevel"], timeout=30)
        # Only drop git's line terminator: whitespace can be part of a path.
        top = res.stdout[:-1] if res.stdout.endswith("\n") else res.stdout
        return top if res.returncode == 0 and top else None

    def fetch(self, remote: str, timeout: Optional[float] = None, cancel: Optional[procs.CancelToken] = None) -> None:
        args = ["fetch", "--quiet", "--prune", remote]
        res = procs.run(["git", "-C", self.path, *args], timeout=timeout or self.timeout, cancel=cancel)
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

    def default_branch(self, remote: str) -> Optional[str]:
        """main or master on the remote, preferring the remote's HEAD.

        Refs are always fully qualified: a tag named "origin/main" must never
        stand in for the remote branch.
        """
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

    def build_untracked(self, paths: Sequence[str]) -> List[str]:
        """Untracked files under paths that a docker build would send.

        Skips what .gitignore (and git's other excludes) ignore, and what a
        .dockerignore in the path's directories ignores. git applies
        .dockerignore patterns the gitignore way, so an unanchored "*.log" also
        matches in subdirectories where docker would still send the file; such
        files are missed, which errs toward "up to date".
        """
        if not paths:
            return []

        def listing(*opts: str) -> set:
            out = self.out("ls-files", "-z", "--others", *opts, "--", *paths)
            return {p for p in out.split("\0") if p}

        files = listing("--exclude-standard")
        if files and any(os.path.exists(os.path.join(self.path, p, ".dockerignore")) for p in paths):
            files &= listing("--exclude-per-directory=.dockerignore")
        return sorted(files)

    def tree_fingerprint(self, paths: Sequence[str]) -> str:
        """Identifies uncommitted state under paths ("" when there is none).

        Covers tracked changes (their diff against HEAD) and the untracked
        files a build would include (names and contents), since both end up
        in an image built from the working tree.
        """
        diff = self._run(["diff", "HEAD", "--binary", "--", *paths], timeout=120)
        if diff.returncode != 0:
            raise GitError((diff.stderr or "").strip() or "git diff failed")
        untracked = self.build_untracked(paths)
        if not diff.stdout and not untracked:
            return ""
        h = hashlib.sha256(diff.stdout.encode("utf-8", "surrogateescape"))
        for rel in untracked:
            h.update(b"\0" + rel.encode("utf-8", "surrogateescape") + b"\0")
            full = os.path.join(self.path, rel)
            try:
                st = os.lstat(full)
                if os.path.islink(full):
                    h.update(b"link:" + os.readlink(full).encode("utf-8", "surrogateescape"))
                elif st.st_size > FINGERPRINT_MAX_BYTES:
                    h.update(f"big:{st.st_size}:{st.st_mtime_ns}".encode())
                else:
                    with open(full, "rb") as fh:
                        for chunk in iter(lambda: fh.read(1 << 20), b""):
                            h.update(chunk)
            except OSError:
                h.update(b"unreadable")
        return h.hexdigest()

    def count(self, rev_range: str) -> int:
        return int(self.out("rev-list", "--count", rev_range) or 0)

    def changes(self) -> Tuple[int, int]:
        """(tracked files with changes, untracked files)."""
        out = self.out("status", "--porcelain")
        tracked = untracked = 0
        for line in out.splitlines():
            if line.startswith("??"):
                untracked += 1
            elif line.strip():
                tracked += 1
        return tracked, untracked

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

    def log(self, rev_range: str, limit: int = 20) -> List[dict]:
        sep = "\x1f"
        out = self.out("log", f"--max-count={limit}", f"--format=%H{sep}%s{sep}%an{sep}%ct", rev_range)
        commits = []
        for line in out.splitlines():
            parts = line.split(sep)
            if len(parts) == 4:
                commits.append({"sha": parts[0], "subject": parts[1], "author": parts[2], "time": int(parts[3])})
        return commits

    def subject(self, ref: str) -> str:
        return self.out("log", "-1", "--format=%s", ref)

    def changed(self, old: str, new: str, paths: Sequence[str]) -> bool:
        """True if anything under paths differs between two commits."""
        res = self._run(["diff", "--quiet", old, new, "--", *paths])
        if res.returncode not in (0, 1):
            raise GitError((res.stderr or "").strip() or "git diff failed")
        return res.returncode == 1

    def last_commit_time(self, paths: Sequence[str], ref: str = "HEAD") -> Optional[int]:
        out = self.out("log", "-1", "--format=%ct", ref, "--", *paths)
        return int(out) if out else None

    def remote_url(self, remote: str) -> str:
        res = self._run(["remote", "get-url", remote])
        return res.stdout.strip() if res.returncode == 0 else ""
