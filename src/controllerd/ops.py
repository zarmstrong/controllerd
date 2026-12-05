"""Actions: pull, switch branches and rebuild. Every action holds the run lock."""

from __future__ import annotations

import time
from typing import Callable, List, Optional, Sequence

from . import engine
from .config import Settings
from .dockerctl import Docker
from .engine import RepoInfo, RepoStatus
from .gitrepo import Git, GitError
from .procs import CancelToken, LogFn
from .store import Store


class ActionError(Exception):
    pass


class Ops:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        log: LogFn,
        docker: Optional[Docker] = None,
        cancel: Optional[CancelToken] = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.log = log
        self.docker = docker or Docker(settings.compose_dir)
        self.cancel = cancel or CancelToken()
        self._repos: Optional[List[RepoInfo]] = None

    # -- discovery ------------------------------------------------------------
    def repos(self, refresh: bool = False) -> List[RepoInfo]:
        if self._repos is None or refresh:
            self._repos, _ = engine.discover(self.docker, str(self.settings.repo_root))
        return self._repos

    def find(self, ref: str) -> RepoInfo:
        """Resolve a repo by path, name relative to /opt, or basename."""
        ref = ref.rstrip("/")
        repos = self.repos()
        for key in (lambda r: r.path, lambda r: r.name, lambda r: r.path.rsplit("/", 1)[-1]):
            hits = [r for r in repos if key(r) == ref]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                raise ActionError(f"{ref!r} is ambiguous: " + ", ".join(h.name for h in hits))
        raise ActionError(f"{ref!r} is not a repo with running source-built services")

    def status(self, repo: RepoInfo, fetch: bool = True) -> RepoStatus:
        st, _ = engine.inspect_repo(self.settings, repo, self.store.built(), fetch=fetch)
        return st

    def check(self, fetch: bool = True) -> dict:
        self.log("Checking repos" + (" (fetching from GitHub)" if fetch else "") + " ...")
        snap = engine.check_all(self.settings, self.docker, self.store, fetch=fetch)
        counts: dict = {}
        for r in snap["repos"]:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
            if r["state"] != engine.OK:
                self.log(f"  {r['name']}: {r['label']}" + (f" ({r['behind']} new)" if r["behind"] else ""))
        summary = ", ".join(f"{n} {engine.STATE_LABELS[s].lower()}" for s, n in sorted(counts.items(), key=lambda kv: engine.STATE_ORDER.index(kv[0])))
        self.log(f"Checked {len(snap['repos'])} repos: {summary or 'none found'}")
        for s in snap["skipped"]:
            self.log(f"  skipped {s['service']}: {s['reason']} ({s['context']})")
        return snap

    # -- building -------------------------------------------------------------
    def build(self, repo: RepoInfo, services: Optional[Sequence[str]] = None) -> bool:
        """docker compose up -d --build for the repo's running services (or a subset)."""
        names = list(services) if services is not None else [s.name for s in repo.services]
        unknown = set(names) - {s.name for s in repo.services}
        if unknown:
            raise ActionError(f"not running services of {repo.name}: {', '.join(sorted(unknown))}")
        if not names:
            self.log(f"{repo.name}: nothing to build")
            return True
        git = Git(repo.path)
        head = git.rev("HEAD") or ""
        dirty = git.changes()[0] > 0
        own = [n for n in names if n == self.settings.self_service and self.settings.in_container]
        others = [n for n in names if n not in own]
        ok = True
        if others:
            self.log(f"Building {repo.name}: {', '.join(others)} at {head[:10]}" + (" with uncommitted changes" if dirty else ""))
            code = self.docker.up_build(others, self.log, cancel=self.cancel)
            if code == 0:
                for n in others:
                    self.store.record_build(n, repo.path, head, dirty=dirty)
                self.log(f"Built and restarted: {', '.join(others)}")
            else:
                self.log(f"docker compose exited with {code}")
                ok = False
        if own and ok:
            ok = self._self_update(repo)
        return ok

    def _self_update(self, repo: RepoInfo) -> bool:
        """Rebuild this console from a helper container that outlives it."""
        image = self.docker.own_image()
        if not image:
            self.log("Cannot find this container's image; rebuild the console from the host: /opt/controllerd/build.sh")
            return False
        stamp = time.strftime("%Y%m%d-%H%M%S")
        logfile = f"{self.settings.data_dir}/logs/self-update-{stamp}.log"
        # Values travel as positional arguments, never inside the script text.
        script = 'log=$1; shift; exec "$@" >"$log" 2>&1'
        args = [
            "--name", f"controllerd-self-update-{stamp}",
            "-v", "/var/run/docker.sock:/var/run/docker.sock",
            "-v", "/opt:/opt",
            "-v", "/root/.ssh:/root/.ssh:ro",
            "-e", f"CONTROLLERD_DATA_DIR={self.settings.data_dir}",
            "-e", f"CONTROLLERD_COMPOSE_DIR={self.settings.compose_dir}",
            "-e", f"CONTROLLERD_SELF_SERVICE={self.settings.self_service}",
            "-e", f"CONTROLLERD_REPO_ROOT={self.settings.repo_root}",
            "-e", "CONTROLLERD_IN_CONTAINER=0",
            "--entrypoint", "sh",
            image, "-c", script, "sh", logfile,
            "controllerd", "build", f"--services={self.settings.self_service}", "--wait-lock=600", "--", repo.path,
        ]
        code = self.docker.run_detached(args, self.log)
        if code != 0:
            return False
        self.log(f"The console rebuilds itself in a helper container once this job ends; it will restart in a minute or two. Log: {logfile}")
        return True

    # -- actions ----------------------------------------------------------------
    def _fast_forward(self, git: Git, st: RepoStatus) -> None:
        remote_ref = f"{self.settings.remote}/{st.default_branch}"
        self.log(f"$ git -C {git.path} merge --ff-only {remote_ref}")
        out = git.out("merge", "--ff-only", "--quiet", remote_ref)
        if out:
            self.log(out)

    def update(self, repo: RepoInfo, force_build: bool = False) -> bool:
        """On main/master: fast-forward to origin and rebuild what changed."""
        st = self.status(repo)
        if st.state == engine.ERROR:
            raise ActionError(f"{repo.name}: {st.error}")
        if not st.on_default:
            raise ActionError(f"{repo.name} is on {st.branch or 'a detached HEAD'}, not {st.default_branch}; use switch")
        if st.blockers:
            raise ActionError(f"{repo.name}: " + "; ".join(st.blockers))
        git = Git(repo.path)
        old = st.head or ""
        if st.behind:
            self.log(f"{repo.name}: {st.behind} new commit(s) on {st.default_branch}")
            for c in st.incoming[:10]:
                self.log(f"  {c['sha'][:8]} {c['subject']}")
            self._fast_forward(git, st)
        self.cancel.check()
        new = git.rev("HEAD") or ""
        if force_build:
            targets = [s.name for s in repo.services]
        else:
            changed = {s.name for s in repo.services if old != new and git.changed(old, new, s.paths)}
            stale, _ = engine.stale_services(git, repo, new, self.store.built())
            targets = [s.name for s in repo.services if s.name in changed or s.name in stale]
        if not targets:
            self.log(f"{repo.name}: no running service's build inputs changed; nothing to rebuild")
            for s in repo.services:
                self.store.record_build(s.name, repo.path, new)
            return True
        return self.build(repo, targets)

    def switch(self, repo: RepoInfo) -> bool:
        """Check out main/master, fast-forward it and rebuild every running service."""
        st = self.status(repo)
        if st.state == engine.ERROR:
            raise ActionError(f"{repo.name}: {st.error}")
        if st.on_default:
            self.log(f"{repo.name} is already on {st.default_branch}")
            return self.update(repo)
        if st.tracked_changes:
            raise ActionError(f"{repo.name}: commit or stash the {st.tracked_changes} changed tracked file(s) on {st.branch} first")
        if st.error:
            raise ActionError(f"{repo.name}: {st.error}")
        if st.default_elsewhere:
            raise ActionError(f"{repo.name}: {st.default_branch} is checked out in {st.default_elsewhere}; remove that worktree or switch it first")
        git = Git(repo.path)
        remote_ref = f"{self.settings.remote}/{st.default_branch}"
        local = git.rev(f"refs/heads/{st.default_branch}")
        if local and git.count(f"{remote_ref}..{local}"):
            # Checked before switching, so a refusal leaves the checkout untouched.
            raise ActionError(f"{repo.name}: local {st.default_branch} has commits that are not on {remote_ref}; resolve it by hand")
        self.log(f"{repo.name}: switching {st.branch or 'detached HEAD'} -> {st.default_branch}")
        self.log(f"$ git -C {repo.path} switch {st.default_branch}")
        try:
            git.out("switch", "--quiet", st.default_branch)
        except GitError as exc:
            raise ActionError(str(exc)) from None
        st = self.status(repo, fetch=False)
        if st.behind:
            self._fast_forward(git, st)
        self.cancel.check()
        return self.build(repo)

    def update_all(self, on_result: Optional[Callable[[str, str], None]] = None) -> List[tuple]:
        """Pull and rebuild every repo that is on main/master and safe to update."""
        snap = self.check(fetch=True)
        results = []
        todo = [engine.status_from_dict(r) for r in snap["repos"]]
        todo = [s for s in todo if s.auto]
        if not todo:
            self.log("Nothing to update on main/master.")
        for st in todo:
            self.cancel.check()
            self.log("")
            self.log(f"== {st.name} ({st.label.lower()})")
            try:
                ok = self.update(self.find(st.path))
                result = "built" if ok else "failed"
            except (ActionError, GitError) as exc:
                self.log(f"skipped: {exc}")
                result = f"skipped: {exc}"
            results.append((st.name, result))
            if on_result:
                on_result(st.name, result)
        return results
