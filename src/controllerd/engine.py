"""Discovery of source-built services and per-repo update status."""

from __future__ import annotations

import hashlib
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .config import Settings
from .dockerctl import Docker
from .procs import CancelToken
from .dockerignore import DockerIgnore, ignore_file_for
from .gitrepo import Git, GitError

# Repo states, in the order the dashboard lists them.
UPDATE = "update"  # on main/master, origin has new commits: pull + build
REBUILD = "rebuild"  # on main/master and current, but the running image is older than the code
OFF_DEFAULT_UPDATES = "off-default-updates"  # on another branch while main/master moved
DIVERGED = "diverged"  # local main/master has commits origin does not
ERROR = "error"
OFF_DEFAULT = "off-default"  # on another branch, nothing new on main/master
OK = "ok"

STATE_ORDER = [UPDATE, REBUILD, OFF_DEFAULT_UPDATES, DIVERGED, ERROR, OFF_DEFAULT, OK]
STATE_LABELS = {
    UPDATE: "Update available",
    REBUILD: "Needs rebuild",
    OFF_DEFAULT_UPDATES: "Not on main, updates waiting",
    DIVERGED: "Diverged",
    ERROR: "Error",
    OFF_DEFAULT: "Not on main",
    OK: "Up to date",
}


@dataclass
class ServiceInfo:
    name: str
    container: str
    context: str
    paths: List[str]  # build inputs, relative to the repo root
    image_created: Optional[float] = None
    image_id: str = ""
    config_hash: str = ""  # compose build settings (args, target, ...)
    external: List[str] = field(default_factory=list)  # build inputs outside the checkout
    ignores: Optional[Dict[str, str]] = None  # path -> ignore file docker applies ("" = none)


@dataclass
class RepoInfo:
    path: str
    services: List[ServiceInfo] = field(default_factory=list)

    @property
    def name(self) -> str:
        return repo_name(self.path)


@dataclass
class Skipped:
    service: str
    context: str
    reason: str


def repo_name(path: str) -> str:
    if path.startswith("/opt/"):
        return path[len("/opt/"):]
    return path


def _service_paths(
    top: str, context: str, dockerfile: str, extra: Sequence[str] = ()
) -> Tuple[List[str], List[str], Dict[str, str]]:
    """Build inputs relative to the repo: the context, plus a Dockerfile and
    additional contexts elsewhere in the same repo.

    Returns (paths, external, ignores). Inputs outside the checkout can't be
    checked or tracked, so they are reported instead of silently ignored.
    ignores maps each path to the ignore file docker applies to it ("" for
    none): the Dockerfile-specific or context .dockerignore for the context,
    nothing for the Dockerfile and for additional contexts (which may sit
    inside the context yet are sent whole, whatever its .dockerignore says).
    """
    base = os.path.realpath(top)
    ctx = os.path.relpath(os.path.realpath(context), base)
    df = dockerfile if os.path.isabs(dockerfile) else os.path.join(context, dockerfile)
    ignore_file = ignore_file_for(context, df)
    paths = [ctx]
    ignores = {ctx: ignore_file}
    external: List[str] = []
    matcher = DockerIgnore.load_file(ignore_file)
    # The Dockerfile is always read, even when .dockerignore excludes it; its
    # own <Dockerfile>.dockerignore (existing or not yet) decides what is sent.
    candidates = [(df, "dockerfile"), (df + ".dockerignore", "ignore")] + [(e, "context") for e in extra]
    for p, kind in candidates:
        rel = os.path.relpath(os.path.realpath(p), base)
        if rel == ".." or rel.startswith("../"):
            if kind != "ignore" or os.path.exists(p):
                external.append(p)
            continue
        if rel in paths:
            continue
        covered = ctx == "." or rel.startswith(ctx.rstrip("/") + "/")
        if covered and kind != "context":
            inner = rel if ctx == "." else rel[len(ctx.rstrip("/")) + 1:]
            if kind == "ignore" or not (matcher and matcher.excluded(inner)):
                continue  # inside the context and sent with it (an ignore file is tracked by git as part of it)
        paths.append(rel)
        ignores[rel] = ""
    return paths, external, ignores


def _build_inputs(top: str, name: str, build: Dict[str, dict]) -> Tuple[List[str], List[str], str, Dict[str, str]]:
    """A service's inputs (paths, external inputs, config hash), including those
    of services it builds FROM via `additional_contexts: {x: "service:<name>"}`:
    a change to such a base must make its consumers stale too."""
    paths: List[str] = []
    external: List[str] = []
    configs: List[str] = []
    ignores: Dict[str, str] = {}
    todo, seen = [name], set()
    while todo:
        cur = todo.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        spec = build.get(cur)
        if spec is None:
            external.append(f"service:{cur} (not built from a local checkout)")
            continue
        configs.append(spec.get("config_hash", ""))
        ctx = spec["context"]
        if cur != name and not _within(ctx, top):
            external.append(f"service:{cur} ({ctx})")
            continue
        p, e, ign = _service_paths(top, ctx, spec["dockerfile"], spec.get("extra_contexts", ()))
        for q in p:
            if q not in paths:
                paths.append(q)
                ignores[q] = ign[q]
            elif ignores.get(q) and ign[q] != ignores[q]:
                ignores[q] = ""  # used two ways: count everything rather than miss something
        external += e + [f"remote context {c}" for c in spec.get("remote_contexts", [])]
        todo += spec.get("service_contexts", [])
    config = configs[0] if len(configs) == 1 else hashlib.sha256("\0".join(configs).encode()).hexdigest()[:16]
    return paths, external, config, ignores


def _within(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip("/") + "/")


def discover(docker: Docker, root: str = "/opt", services: Optional[dict] = None) -> Tuple[List[RepoInfo], List[Skipped]]:
    """Running services that are built from a git checkout under root, grouped by repo."""
    build = docker.build_services(services)
    running = docker.running()
    repos: Dict[str, RepoInfo] = {}
    skipped: List[Skipped] = []
    tops: Dict[str, Optional[str]] = {}
    for name in sorted(build):
        if name not in running:
            continue
        ctx = build[name]["context"]
        if not _within(ctx, root):
            skipped.append(Skipped(name, ctx, f"build context is outside {root}"))
            continue
        if ctx not in tops:
            tops[ctx] = Git.toplevel(ctx) if os.path.isdir(ctx) else None
        top = tops[ctx]
        if not top:
            skipped.append(Skipped(name, ctx, "build context is not a git checkout"))
            continue
        if not _within(top, root) or os.path.realpath(top) == os.path.realpath(root):
            skipped.append(Skipped(name, ctx, f"git checkout {top} is outside {root}"))
            continue
        paths, external, config, ignores = _build_inputs(top, name, build)
        svc = ServiceInfo(name, running[name], ctx, paths, config_hash=config, external=external, ignores=ignores)
        repos.setdefault(top, RepoInfo(top)).services.append(svc)
    images = docker.images([s.container for r in repos.values() for s in r.services])
    for repo in repos.values():
        for svc in repo.services:
            svc.image_id, svc.image_created = images.get(svc.container, ("", None))
    return sorted(repos.values(), key=lambda r: r.name.lower()), skipped


@dataclass
class RepoStatus:
    name: str
    path: str
    services: List[str]
    state: str = OK
    branch: Optional[str] = None
    default_branch: Optional[str] = None
    head: Optional[str] = None
    head_subject: str = ""
    remote_head: Optional[str] = None
    behind: int = 0
    ahead: int = 0
    tracked_changes: int = 0
    untracked: int = 0
    default_elsewhere: Optional[str] = None
    stale_services: List[str] = field(default_factory=list)
    incoming: List[dict] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    error: str = ""
    web_url: str = ""

    @property
    def on_default(self) -> bool:
        return bool(self.branch) and self.branch == self.default_branch

    @property
    def auto(self) -> bool:
        """Safe to pull and build without asking."""
        return self.state in (UPDATE, REBUILD) and not self.blockers

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state, self.state)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["on_default"] = self.on_default
        data["auto"] = self.auto
        data["label"] = self.label
        return data


def web_url(remote_url: str) -> str:
    m = re.match(r"^(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)(.+?)(?:\.git)?/?$", remote_url)
    return f"https://github.com/{m.group(1)}" if m else ""


def stale_services(git: Git, repo: RepoInfo, head: str, built: dict) -> Tuple[List[str], Dict[str, dict]]:
    """Services whose running image doesn't match the checked-out code.

    Returns (stale service names, service -> build record to save as "assumed").
    A build record is trusted only while the service still runs the image it
    recorded. Then the answer is a git diff of the service's build inputs plus
    a comparison of the uncommitted state they had at build time. Without a
    usable record it falls back to comparing commit time with the image's age.
    """
    stale: List[str] = []
    assume: Dict[str, dict] = {}
    for svc in repo.services:
        rec = built.get(svc.name) or {}
        usable = (
            rec.get("repo") == repo.path
            # Records from before image/tree/config tracking can't be verified.
            and all(k in rec for k in ("tree", "image", "config"))
            and git.has_commit(rec.get("sha", ""))
        )
        if usable and not (rec["image"] and rec["image"] == svc.image_id):
            usable = False  # unknown, or replaced outside controllerd
        if usable:
            if (
                rec["config"] != svc.config_hash
                or rec["tree"] != git.tree_fingerprint(svc.paths, svc.ignores)
                or (rec["sha"] != head and git.changed(rec["sha"], head, svc.paths))
            ):
                stale.append(svc.name)
            continue
        commit_time = git.last_commit_time(svc.paths)
        if svc.image_created is None:
            stale.append(svc.name)  # the image couldn't be inspected: nothing vouches for it
            continue
        if commit_time is not None and commit_time > svc.image_created:
            stale.append(svc.name)
            continue
        if git.tree_fingerprint(svc.paths, svc.ignores):
            # Local changes with no record of building them: whether the image
            # has them is unknown, so a rebuild is the only way to be sure.
            stale.append(svc.name)
        else:
            # Only a clean tree can be tied to the image by age alone.
            assume[svc.name] = {"sha": head, "tree": "", "image": svc.image_id, "config": svc.config_hash}
    return stale, assume


def inspect_repo(
    settings: Settings, repo: RepoInfo, built: dict, fetch: bool = True, cancel: Optional[CancelToken] = None
) -> Tuple[RepoStatus, Dict[str, str]]:
    git = Git(repo.path, cancel=cancel)
    st = RepoStatus(repo.name, repo.path, [s.name for s in repo.services])
    assume: Dict[str, str] = {}
    try:
        st.web_url = web_url(git.remote_url(settings.remote))
        if fetch:
            try:
                git.fetch(settings.remote, timeout=settings.fetch_timeout, cancel=cancel)
                git.fetch_default(settings.remote, timeout=settings.fetch_timeout, cancel=cancel)
            except GitError as exc:
                st.error = f"fetch failed: {exc}"
        st.default_branch = git.default_branch(settings.remote)
        st.branch = git.current_branch()
        st.head = git.rev("HEAD")
        st.head_subject = git.subject("HEAD") if st.head else ""
        st.tracked_changes, st.untracked = git.changes()
        if not st.default_branch:
            st.state = ERROR
            st.error = st.error or f"{settings.remote} has no main or master branch"
            return st, assume
        remote_ref = f"refs/remotes/{settings.remote}/{st.default_branch}"
        short_ref = f"{settings.remote}/{st.default_branch}"
        st.remote_head = git.rev(remote_ref)
        st.behind = git.count(f"HEAD..{remote_ref}")
        st.ahead = git.count(f"{remote_ref}..HEAD")
        if st.behind:
            st.incoming = git.log(f"HEAD..{remote_ref}", limit=15)
        stale, assume = stale_services(git, repo, st.head or "", built)
        st.stale_services = stale
        if not st.on_default:
            st.default_elsewhere = git.worktree_branches().get(st.default_branch)
        has_submodules = git.has_path("HEAD", ".gitmodules") or git.has_path(remote_ref, ".gitmodules")
    except GitError as exc:
        st.state = ERROR
        st.error = str(exc)
        return st, {}

    if st.on_default:
        if st.behind and st.ahead:
            st.state = DIVERGED
            st.blockers.append(f"local {st.default_branch} has {st.ahead} commit(s) that are not on {short_ref}")
        elif st.behind:
            st.state = UPDATE
        elif st.stale_services:
            st.state = REBUILD
        else:
            st.state = OK
        if st.ahead and not st.behind:
            st.notes.append(f"{st.ahead} local commit(s) not pushed to {short_ref}")
    else:
        st.state = OFF_DEFAULT_UPDATES if st.behind else OFF_DEFAULT
        if st.default_elsewhere:
            st.blockers.append(f"{st.default_branch} is checked out in another worktree ({st.default_elsewhere})")
        if not st.branch:
            st.notes.append("HEAD is detached")
    for svc in repo.services:
        if svc.external:
            st.blockers.append(f"{svc.name} builds from files outside this checkout ({', '.join(svc.external)})")
    if has_submodules and st.state != OK:
        # merge/switch don't move submodule checkouts, so a build could ship old submodule code.
        st.blockers.append("uses git submodules, which controllerd doesn't update; pull and build by hand")
    if st.tracked_changes:
        st.blockers.append(f"{st.tracked_changes} tracked file(s) have uncommitted changes")
    if st.untracked:
        st.notes.append(f"{st.untracked} untracked file(s)")
    if st.error:
        # Without a successful fetch the refs may be stale: never act on them.
        st.blockers.append(st.error)
        if st.state == OK:
            st.state = ERROR
    return st, assume


def check_all(
    settings: Settings, docker: Docker, store, fetch: bool = True, workers: int = 6, cancel: Optional[CancelToken] = None
) -> dict:
    """Inspect every repo and return a JSON-able snapshot (also saved to the store).

    A cancelled check raises Cancelled and saves nothing.
    """
    cancel = cancel or CancelToken()
    cancel.check()
    started = time.time()
    repos, skipped = discover(docker, str(settings.repo_root))
    built = store.built()
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        results = list(pool.map(lambda r: inspect_repo(settings, r, built, fetch, cancel), repos))
    except BaseException:
        # Ctrl-C, SIGTERM or a failure: stop the other workers' commands
        # instead of waiting for them, then let the error through.
        cancel.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    cancel.check()
    for repo, (st, assume) in zip(repos, results):
        for service, rec in assume.items():
            store.record_build(service, repo.path, rec["sha"], assumed=True, tree=rec["tree"], image=rec["image"], config=rec["config"])
    statuses = [st for st, _ in results]
    statuses.sort(key=lambda s: (STATE_ORDER.index(s.state), s.name.lower()))
    snapshot = {
        "checked_at": int(time.time()),
        "started_at": started,
        "fetched": fetch,
        "repos": [s.to_dict() for s in statuses],
        "skipped": [asdict(s) for s in skipped],
    }
    store.save_snapshot(snapshot)
    return snapshot


def status_from_dict(data: dict) -> RepoStatus:
    fields = {k: v for k, v in data.items() if k in RepoStatus.__dataclass_fields__}
    return RepoStatus(**fields)
