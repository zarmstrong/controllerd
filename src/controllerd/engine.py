"""Discovery of source-built services and per-repo update status."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, ClassVar, Dict, List, Optional, Sequence, Tuple, Union

from . import redact
from .config import Settings
from .dockerctl import Docker
from .procs import CancelToken
from .dockerignore import DockerIgnore, ignore_file_for
from .gitrepo import NOT_GIT, OWNERSHIP, Git, GitError, GitPolicyError, NotACheckout

# Repo states, in the order the dashboard lists them.
UPDATE = "update"  # on main/master, origin has new commits: pull + build
REBUILD = "rebuild"  # on main/master and current, but the running image is older than the code
OFF_DEFAULT_UPDATES = "off-default-updates"  # on another branch while main/master moved
DIVERGED = "diverged"  # local main/master has commits origin does not
ERROR = "error"
OFF_DEFAULT = "off-default"  # on another branch, nothing new on main/master
OK = "ok"

# A fetch's outcome (RepoStatus.fetch_outcome), as inspect_repo's fetch step
# records it.
FETCHED = "fetched"
FETCH_FAILED = "failed"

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


# Build record of a build that started but never finished (see Ops.build).
INCOMPLETE = "build-incomplete"
# Build record of a build whose inputs changed while docker read them.
CHANGED_DURING_BUILD = "changed-during-build"

# Incoming commits kept per repo for the console, which pages through them.
# A checkout further behind lists the newest ones and says how many in total.
INCOMING_LIMIT = 300
# The newest incoming commits that also keep their message body (cut to
# gitrepo.BODY_CHARS), for the AI summary: what a fix! commit breaks is in its
# body. Bounded, so snapshot.json stays small with hundreds of commits behind.
INCOMING_BODIES = 50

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
    ignores: Optional[Dict[str, List[str]]] = None  # path -> ignore files of the ways it is sent ("" = none)
    containers: List[str] = field(default_factory=list)  # every replica
    secret_files: List[str] = field(default_factory=list)  # file-backed build secrets


@dataclass
class RepoInfo:
    path: str
    services: List[ServiceInfo] = field(default_factory=list)
    # Shared by linked worktrees of one repo (see check_all).
    fetch_lock: Optional[Any] = field(default=None, repr=False, compare=False)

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
) -> Tuple[List[str], List[str], Dict[str, List[str]]]:
    """Build inputs relative to the repo: the context, plus the Dockerfile,
    ignore files and additional contexts.

    Returns (paths, external, ignores). Inputs outside the checkout can't be
    checked or tracked, so they are reported instead of silently ignored.
    ignores maps each path to the ignore files of the ways docker sends it
    ("" = unfiltered): the context goes through the Dockerfile-specific or
    context .dockerignore, an additional context through its own
    .dockerignore (BuildKit named contexts), and the Dockerfile and the ignore
    files themselves are read whatever any .dockerignore says.
    """
    base = os.path.realpath(top)

    def rel_of(p: str) -> str:
        return os.path.relpath(os.path.realpath(p), base)

    def links_of(p: str) -> List[str]:
        """Symlinks inside the repo that resolving p goes through, following
        chains (a link whose target is itself a link, or sits under one):
        retargeting any of them changes what docker reads without changing
        the file it pointed to."""
        top_abs = os.path.abspath(top).rstrip("/") + "/"
        found: List[str] = []
        parts = [x for x in os.path.abspath(p).split("/") if x]
        cur, hops = "/", 0
        while parts:
            nxt = os.path.join(cur, parts.pop(0))
            if os.path.islink(nxt) and hops < 40:
                hops += 1
                if nxt.startswith(top_abs):
                    found.append(os.path.relpath(nxt, top))
                target = os.readlink(nxt)
                resolved = os.path.normpath(target if os.path.isabs(target) else os.path.join(cur, target))
                parts = [x for x in resolved.split("/") if x] + parts
                cur = "/"
                continue
            cur = nxt
        return found

    def outside(rel: str) -> bool:
        return rel == ".." or rel.startswith("../")

    # dockerfile "" = inline recipe: only the context's .dockerignore applies.
    df = (dockerfile if os.path.isabs(dockerfile) else os.path.join(context, dockerfile)) if dockerfile else ""
    ctx = rel_of(context)
    ignore_file = ignore_file_for(context, df) if df else os.path.join(context, ".dockerignore")
    paths = [ctx]
    ignores: Dict[str, List[str]] = {ctx: [ignore_file]}
    external: List[str] = []

    def add(rel: str, ignore: str) -> None:
        if rel not in paths:
            paths.append(rel)
            ignores[rel] = []
        if ignore not in ignores[rel]:
            ignores[rel].append(ignore)

    for e in extra:
        rel = rel_of(e)
        if outside(rel):
            external.append(e)
        else:
            add(rel, os.path.join(e, ".dockerignore"))
    ignore_paths = [*([df + ".dockerignore"] if df else []), os.path.join(context, ".dockerignore"),
                    *[os.path.join(e, ".dockerignore") for e in extra]]
    for p in [context, *([df] if df else []), *extra, *ignore_paths]:
        for link in links_of(p):
            add(link, "")
    # Read by the builder no matter what .dockerignore excludes, and (for the
    # ignore files) existing or not yet: creating one changes what is sent.
    for p in (*([df, df + ".dockerignore"] if df else []), os.path.join(context, ".dockerignore"),
              *[os.path.join(e, ".dockerignore") for e in extra]):
        rel = rel_of(p)
        if outside(rel):
            if os.path.exists(p):
                external.append(p)
            continue
        add(rel, "")
    return paths, external, ignores


def _build_inputs(
    top: str, name: str, build: Dict[str, dict]
) -> Tuple[List[str], List[str], str, Dict[str, List[str]], List[str]]:
    """A service's inputs (paths, external inputs, config hash), including those
    of services it builds FROM via `additional_contexts: {x: "service:<name>"}`:
    a change to such a base must make its consumers stale too."""
    paths: List[str] = []
    external: List[str] = []
    configs: List[str] = []
    ignores: Dict[str, List[str]] = {}
    secrets: List[str] = []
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
        configs.append(spec.get("config_hash", "") + _secrets_signature(spec.get("secret_files", [])))
        secrets += [f for f in spec.get("secret_files", []) if f not in secrets]
        ctx = spec["context"]
        if cur != name and not _within(ctx, top):
            external.append(f"service:{cur} ({ctx})")
            continue
        p, e, ign = _service_paths(top, ctx, spec["dockerfile"], spec.get("extra_contexts", ()))
        for q in p:
            if q not in paths:
                paths.append(q)
                ignores[q] = []
            ignores[q] += [i for i in ign[q] if i not in ignores[q]]
        external += e + [f"remote context {c}" for c in spec.get("remote_contexts", [])]
        todo += spec.get("service_contexts", [])
    config = configs[0] if len(configs) == 1 else hashlib.sha256("\0".join(configs).encode()).hexdigest()[:16]
    return paths, external, config, ignores, secrets


def _changed_after(files: Sequence[str], when: float) -> bool:
    for f in files:
        try:
            st = os.stat(f)
        except OSError:
            return True  # gone: whatever the image used, it isn't this
        if max(st.st_mtime, st.st_ctime) > when:
            return True
    return False


def _secrets_signature(files: Sequence[str]) -> str:
    """Build secrets by file metadata (never content, which would put a
    guessable hash of the secret into state.json): replacing one changes it."""
    if not files:
        return ""
    parts = []
    for f in files:
        try:
            st = os.stat(f)
            parts.append(f"{f}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}")
        except OSError:
            parts.append(f"{f}:missing")
    return ":" + hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def _within(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip("/") + "/")


def skip_reason(exc: GitError) -> str:
    """A skipped service's reason when git won't work in its build context."""
    if isinstance(exc, NotACheckout):
        if exc.kind == NOT_GIT:
            return "build context is not a git checkout"
        if exc.kind == OWNERSHIP:
            return f"git checkout {redact.clean(exc.path)} {exc.reason}"
        return f"build context {exc.reason}"
    return f"build context can't be read by git: {exc}"


def discover(
    docker: Docker, root: str = "/opt", services: Optional[dict] = None, cancel: Optional[CancelToken] = None
) -> Tuple[List[RepoInfo], List[Skipped]]:
    """Running services that are built from a git checkout under root, grouped by repo."""
    build = docker.build_services(services)
    running = docker.running()
    repos: Dict[str, RepoInfo] = {}
    skipped: List[Skipped] = []
    tops: Dict[str, Union[str, GitError]] = {}
    for name in sorted(build):
        if name not in running:
            continue
        ctx = build[name]["context"]
        if not _within(ctx, root):
            skipped.append(Skipped(name, ctx, f"build context is outside {root}"))
            continue
        if ctx not in tops:
            if cancel is not None:
                cancel.check()
            try:
                tops[ctx] = Git.toplevel(ctx, cancel)
            except GitPolicyError:
                raise  # controllerd's git policy can't be applied: nothing can be checked
            except GitError as exc:
                tops[ctx] = exc
        top = tops[ctx]
        if isinstance(top, GitError):
            # Stage 4a: why, kept apart: missing, unreadable, not Git, and a
            # checkout git refuses for its owner (never "not a checkout").
            skipped.append(Skipped(name, ctx, skip_reason(top)))
            continue
        if not _within(top, root) or os.path.realpath(top) == os.path.realpath(root):
            skipped.append(Skipped(name, ctx, f"git checkout {top} is outside {root}"))
            continue
        paths, external, config, ignores, secret_files = _build_inputs(top, name, build)
        containers = running[name] if isinstance(running[name], list) else [running[name]]
        svc = ServiceInfo(name, containers[0], ctx, paths, config_hash=config, external=external, ignores=ignores)
        svc.containers = list(containers)
        svc.secret_files = secret_files
        repos.setdefault(top, RepoInfo(top)).services.append(svc)
    images = docker.images([c for r in repos.values() for s in r.services for c in s.containers])
    for repo in repos.values():
        for svc in repo.services:
            seen = {images.get(c, ("", None)) for c in svc.containers}
            if len(seen) == 1:
                svc.image_id, svc.image_created = seen.pop()
            else:
                # Replicas run different images (a partly failed recreate):
                # nothing vouches for all of them, so the service counts as stale.
                svc.image_id, svc.image_created = "", None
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
    remote_default: Optional[str] = None  # the default branch the remote last reported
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
    # Set on the instance by inspect_repo's fetch step itself, as it ends:
    # FETCHED or FETCH_FAILED ("": no fetch finished), and a failed fetch's
    # error. Never inferred from error, which a later git error replaces.
    # ClassVars, not fields: the snapshot (to_dict) doesn't change.
    fetch_outcome: ClassVar[str] = ""
    fetch_error: ClassVar[str] = ""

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
        # What is saved (snapshot.json) and shown: its text without URL
        # credentials or secrets (stage 4a; git's own text is cleaned where
        # it is read too, this covers what was built from it).
        for key in ("error", "blockers", "notes", "head_subject", "incoming"):
            data[key] = redact.clean_tree(data[key])
        data["on_default"] = self.on_default
        data["auto"] = self.auto
        data["label"] = self.label
        return data


# A GitHub remote: https://, ssh:// or git+ssh:// with any user information
# (skipped: everything up to the authority's last @) and an optional port,
# or scp-like [user@]github.com:path.
_GITHUB_REMOTE = re.compile(
    r"^(?:(?:https|ssh|git\+ssh)://(?:[^/?#]*@)?github\.com(?::[0-9]*)?/|(?:[^@/:]+@)?github\.com:)"
    r"(.+?)(?:\.git)?/?$")


def web_url(remote_url: str) -> str:
    """The GitHub page of a remote, or "". Stage 4a: remote_url is the raw
    URL (Git.remote_url(raw=True), in memory only): its user information,
    whatever it is, is skipped here and never part of the link, so the link
    doesn't depend on how the URL is shown (redact.clean)."""
    m = _GITHUB_REMOTE.match(remote_url or "")
    return redact.clean(f"https://github.com/{m.group(1)}") if m else ""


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
        if rec.get("repo") and rec["repo"] != repo.path and (not rec.get("image") or rec["image"] == svc.image_id):
            # The running image was built (or a build started) from another
            # checkout: the service has moved here since, so nothing runs
            # this checkout's code. (The age fallback could "adopt" it.)
            stale.append(svc.name)
            continue
        if rec.get("repo") == repo.path and rec.get("tree") in (INCOMPLETE, CHANGED_DURING_BUILD):
            # A build that never finished, or whose inputs moved while docker
            # read them: nothing vouches for the image, whatever runs now.
            stale.append(svc.name)
            continue
        usable = (
            rec.get("repo") == repo.path
            # Records from before image/tree/config tracking can't be verified.
            and all(k in rec for k in ("tree", "image", "config", "modes"))
            and git.has_commit(rec.get("sha", ""))
        )
        if usable and not (rec["image"] and rec["image"] == svc.image_id):
            usable = False  # unknown, or replaced outside controllerd
        if usable:
            if (
                rec["config"] != svc.config_hash
                or rec["tree"] != git.tree_fingerprint(svc.paths, svc.ignores)
                or rec["modes"] != git.mode_fingerprint(svc.paths)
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
        if _changed_after(svc.secret_files, svc.image_created):
            stale.append(svc.name)  # a build secret was replaced since the image
            continue
        # No record says what went into the image: it can only have the
        # local changes if they predate it.
        tree = git.tree_fingerprint(svc.paths, svc.ignores)
        if tree:
            changed_at = git.local_change_time(svc.paths, svc.ignores)
            if changed_at is None or changed_at > svc.image_created:
                stale.append(svc.name)
                continue
        if git.raw_changed_after(svc.paths, svc.image_created):
            stale.append(svc.name)  # bytes git normalizes away changed after the image
            continue
        assume[svc.name] = {
            "sha": head, "tree": tree, "image": svc.image_id, "config": svc.config_hash,
            "modes": git.mode_fingerprint(svc.paths),
        }
    return stale, assume


def inspect_repo(
    settings: Settings,
    repo: RepoInfo,
    built: dict,
    fetch: bool = True,
    cancel: Optional[CancelToken] = None,
    remote_default: Optional[str] = None,
    fetch_error: str = "",
    on_fetch: Optional[Callable[[], None]] = None,
) -> Tuple[RepoStatus, Dict[str, str]]:
    """remote_default: the default branch the remote reported earlier (used
    when not fetching, so the answer doesn't fall back to a stale origin/HEAD).
    on_fetch: called right before `git fetch` starts (whatever its outcome,
    even a failed fetch may have moved some remote-tracking refs)."""
    git = Git(repo.path, cancel=cancel)
    st = RepoStatus(repo.name, repo.path, [s.name for s in repo.services])
    assume: Dict[str, str] = {}
    if not fetch and fetch_error:
        st.error = fetch_error  # still unresolved: upstream's state is unknown
    try:
        st.web_url = web_url(git.remote_url(settings.remote, raw=True))  # the link only, never the URL
        if fetch:
            try:
                with repo.fetch_lock or contextlib.nullcontext():
                    if on_fetch is not None:
                        on_fetch()  # about to start: counts as done from here (Ops' refusals)
                    git.fetch(settings.remote, timeout=settings.fetch_timeout, cancel=cancel)
                    reported = git.fetch_default(settings.remote, timeout=settings.fetch_timeout, cancel=cancel)
                    if reported is None:
                        # Upstream has neither main nor master now: refs cached
                        # from an earlier fetch must not be offered as one.
                        raise GitError(f"{settings.remote} has no main or master branch")
                    remote_default = reported
            except GitError as exc:
                st.error = st.fetch_error = f"fetch failed: {exc}"
                st.fetch_outcome = FETCH_FAILED
            else:
                st.fetch_outcome = FETCHED
        st.remote_default = remote_default
        st.default_branch = git.default_branch(settings.remote, prefer=remote_default)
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
        # Count against that commit, not the ref: a linked worktree's fetch
        # can move the shared ref mid-inspection.
        upstream = st.remote_head or remote_ref
        st.behind = git.count(f"HEAD..{upstream}")
        st.ahead = git.count(f"{upstream}..HEAD")
        if st.behind:
            st.incoming = git.log(f"HEAD..{upstream}", limit=INCOMING_LIMIT, bodies=INCOMING_BODIES)
        stale, assume = stale_services(git, repo, st.head or "", built)
        st.stale_services = stale
        if not st.on_default:
            st.default_elsewhere = git.worktree_branches().get(st.default_branch)
        has_submodules = git.has_path("HEAD", ".gitmodules") or git.has_path(upstream, ".gitmodules")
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


def signal_seen(row: Optional[dict], sha: Optional[str]) -> bool:
    """Whether a change signal reporting sha as the tracked branch's head
    is already known from a saved snapshot row (stage 1a): the row's
    remote_head is sha and the row has no error (a failed fetch or other
    error means its refs may be stale). A signal without a SHA, or a repo
    with no row, is never known: it gets fetched."""
    return bool(sha) and row is not None and row.get("remote_head") == sha and not row.get("error")


def inspect_all(
    settings: Settings, repos: List[RepoInfo], store, fetch: bool = True, workers: int = 6,
    cancel: Optional[CancelToken] = None, on_fetch: Optional[Callable[[str], None]] = None,
    fetch_outcomes: Optional[dict] = None,
) -> List[RepoStatus]:
    """inspect_repo for each of repos (discovered just now), in parallel,
    and their assumed build records saved: a full check's way (check_all)
    and a targeted one's (Ops.check_repos, stage 1a). Statuses in repos'
    order. on_fetch, fetch_outcomes: as check_all's.

    Linked worktrees share remote-tracking refs: concurrent fetches into one
    git dir fail each other's ref updates, so they take turns (one lock per
    common git dir). A cancelled run raises Cancelled and saves nothing."""
    cancel = cancel or CancelToken()
    built = store.built()
    fetch_locks: Dict[str, threading.Lock] = {}
    for r in repos:
        cancel.check()
        try:
            key = Git(r.path, cancel=cancel).common_dir()
        except GitError:
            key = r.path
        r.fetch_lock = fetch_locks.setdefault(key, threading.Lock())
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        results = list(pool.map(lambda r: inspect_repo(
            settings, r, built, fetch, cancel,
            **({"on_fetch": lambda p=r.path: on_fetch(p)} if on_fetch is not None else {})), repos))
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
            store.record_build(
                service, repo.path, rec["sha"], assumed=True, tree=rec["tree"], image=rec["image"],
                config=rec["config"], modes=rec["modes"],
            )
    statuses = [st for st, _ in results]
    if fetch_outcomes is not None:
        fetch_outcomes.update((st.path, (st.fetch_outcome, st.fetch_error)) for st in statuses if st.fetch_outcome)
    return statuses


def check_all(
    settings: Settings, docker: Docker, store, fetch: bool = True, workers: int = 6, cancel: Optional[CancelToken] = None,
    on_fetch: Optional[Callable[[str], None]] = None, fetch_outcomes: Optional[dict] = None,
) -> dict:
    """Inspect every repo and return a JSON-able snapshot (also saved to the store).

    on_fetch: called with a repo's path right before its `git fetch` starts
    (from the worker threads; see inspect_repo). fetch_outcomes: filled with
    repo path -> (fetch_outcome, fetch_error) of each repo whose fetch ended
    (RepoStatus), once every repo was inspected.

    A cancelled check raises Cancelled and saves nothing.
    """
    cancel = cancel or CancelToken()
    cancel.check()
    started = time.time()
    services = docker.compose_services()  # one read for the repos and the images
    repos, skipped = discover(docker, str(settings.repo_root), services, cancel=cancel)
    statuses = inspect_all(settings, repos, store, fetch=fetch, workers=workers, cancel=cancel,
                           on_fetch=on_fetch, fetch_outcomes=fetch_outcomes)
    statuses.sort(key=lambda s: (STATE_ORDER.index(s.state), s.name.lower()))
    image_rows, images_error = check_images(settings, docker, store, services, remote=fetch, cancel=cancel)
    cancel.check()
    snapshot = {
        "checked_at": int(time.time()),
        "started_at": started,
        "fetched": fetch,
        "repos": [s.to_dict() for s in statuses],
        "skipped": [asdict(s) for s in skipped],
        "images": image_rows,
        "images_error": images_error,
    }
    store.save_snapshot(snapshot)
    return snapshot


def check_images(
    settings: Settings, docker: Docker, store, services: Optional[dict] = None, remote: bool = True,
    cancel: Optional[CancelToken] = None,
) -> Tuple[List[dict], str]:
    """Rows of the services that run registry images (see images.py), and an
    error that kept them from being checked. remote=False asks no registry:
    the last check's answers are compared with what runs now."""
    from . import images
    from .dockerctl import DockerError
    from .registry import GitHub

    if not settings.check_images:
        return [], "Registry images aren't checked (CONTROLLERD_CHECK_IMAGES=0)"
    previous = (store.snapshot() or {}).get("images") or []
    try:
        rows = images.check_images(
            docker, docker.compose_services() if services is None else services, previous=previous, remote=remote,
            cancel=cancel, github=GitHub(settings.github_token, cancel=cancel), self_service=settings.self_service,
        )
    except DockerError as exc:
        return previous, f"images not checked: {exc}"
    return rows, ""


def status_from_dict(data: dict) -> RepoStatus:
    fields = {k: v for k, v in data.items() if k in RepoStatus.__dataclass_fields__}
    return RepoStatus(**fields)
