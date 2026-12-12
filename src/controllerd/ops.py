"""Actions: pull, switch branches and rebuild. Every action holds the run lock."""

from __future__ import annotations

import contextlib
import os
import threading
import time
from typing import Callable, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import binding, checkoutlock, engine, helperenv, procs
from .config import CONTROLLERD_NAMES, Settings
from .composeenv import ComposeTarget
from .dockerctl import Docker, DockerError, TargetRefused
from .engine import RepoInfo, RepoStatus
from .gitrepo import MUTATE_TIMEOUT, Git, GitError, GitPolicyError, NotACheckout
from .helperenv import CONTAINER_ENV as _CONTAINER_ENV
from .helperenv import HELPER_SCRIPT as _HELPER_SCRIPT
from .helperenv import HELPER_SET as _HELPER_SET
from .helperenv import HELPER_SETTING_NAMES as _HELPER_SETTING_NAMES
from .procs import CancelToken, LogFn
from .store import Store


def _changed_after(files: Sequence[str], when: float) -> bool:
    for f in files:
        try:
            st = os.stat(f)
        except OSError:
            return True  # gone
        if max(st.st_mtime, st.st_ctime) > when:
            return True
    return False


SELF_UPDATE_LOGS = 10
INCOMPLETE = engine.INCOMPLETE

# The `up` commands controllerd runs, as Docker.recreation reads what they
# act on (dockerctl.up_closure): a build's (the services and what compose
# starts along: depends_on, not build-only contexts) and a pull's (the
# services only).
UP_BUILD = ("up", "-d", "--build")
UP_NO_DEPS = ("up", "-d", "--no-deps")

# How the line Ops logs once an `up` has ended (_log_scales) starts: the
# replicas it was told to keep. The qualification scenario reads it back
# (qualification/qualkit/scenarios.py KEPT_REPLICAS; tests keep them equal).
KEPT_REPLICAS = "Kept the replicas: "

# How many times Ops.checkout_lock takes a checkout's locks when the set it
# needs keeps changing while it waits (review round 11 of 3d): then it refuses.
CHECKOUT_LOCK_TRIES = 5


def kept_replicas_line(told: Dict[str, int]) -> str:
    """The line logged for the replicas an `up` was told to keep (service ->
    count, passed as `--scale`; empty: none ran, nothing passed)."""
    if told:
        return KEPT_REPLICAS + ", ".join(f"{s} {n}" for s, n in sorted(told.items())) + " (passed as --scale)"
    return KEPT_REPLICAS + "none was running, so no --scale was passed"


def _replicas(found) -> List[str]:
    """A running()/active() entry as a list of containers (a test's fake may
    give one name as a string)."""
    if not found:
        return []
    return [found] if isinstance(found, str) else list(found)


class AfterUp(NamedTuple):
    """Ops.after_up: one read of what runs after an `up`, and its verdict."""

    short: List[str]  # the services short of what `up` was told to keep
    running: Optional[Dict[str, List[str]]]  # service -> its running containers (None: the read failed)
    completed: Dict[str, List[str]]  # one-shot service -> its containers that exited 0 during the `up`
    note: str  # what to log ("" when nothing is short)
    # (Review rounds 10 and 12 of 3d.) Each service's counted containers
    # (running and completed) as the read that counted them gave them:
    # service -> [(name, ID, image ID or "" where that read gave none (the
    # one-shot read's `docker inspect` does))]. Per service, so a recount
    # replaces only that service's entries; what is checked afterwards is
    # checked by these IDs. Never mutated: the default is shared.
    entries: Dict[str, List[Tuple[str, str, str]]] = {}


# _CONTAINER_ENV (the console container's own variables, not the environment
# it was given) and _HELPER_SET (set for the helper itself): helperenv.py.


def _helper_env_names() -> List[str]:
    """The names the helper gets from the console (`-e NAME`): its process
    environment's (controllerd's compose settings among them only when they
    are in it, as any other variable), and the private names of those
    settings (helperenv.HELPER_SETTING_NAMES), always: Docker.launch_env
    gives them the values the console used, as a .env file the console
    read may be one the helper can't."""
    return sorted(
        {n for n in os.environ
         # The helper runs the same image, so the image's own variables
         # (PYTHON_VERSION, ...) pass through unchanged; only per-container ones are left out.
         if n not in _CONTAINER_ENV and n not in _HELPER_SET and n.isidentifier()}
        | set(_HELPER_SETTING_NAMES.values())
    )


# How the helper container starts (helperenv.py, which reads the names it
# assigns, SCRIPT_SET). The shell sets or resets some variables before its
# exec (helperenv.SHELL_SET).
HELPER_SCRIPT = _HELPER_SCRIPT
HELPER_PREFIX = "controllerd-self-update-"
# What the helper mounts: the docker socket, the deployment, git's ssh keys.
HELPER_VOLUMES = ("/var/run/docker.sock:/var/run/docker.sock", "/opt:/opt", "/root/.ssh:/root/.ssh:ro")


def helper_container_args(name: str, image: str, env_args: Sequence[str], log: str,
                          volumes: Sequence[str] = ()) -> List[str]:
    """How a container of the console's image starts as the self-update
    helper does (`docker run` options, image, `sh -c` HELPER_SCRIPT and its
    log file), before the command the script execs: shared by the helper
    (Ops._self_update) and its environment probe (Ops._verify_helper_env),
    so the probe's process environment is the helper's."""
    return [
        "--name", name,
        "--init",  # reaps what the build's commands leave behind
        *[a for v in volumes for a in ("-v", v)],
        *env_args,
        "--entrypoint", "sh",
        image, "-c", HELPER_SCRIPT, "sh", log,
    ]


# How long the self-update helper waits for the run lock (owner's choice).
# It is started last in a run, so it normally gets the lock within seconds.
SELF_UPDATE_WAIT = 600


class ActionError(Exception):
    pass


# Kinds of step an Ops records (Ops._done), for the refusal's wording.
# CHECK: a fetch (started, whatever its outcome) or a check (the status
# snapshot, assumed build records). RECORD: a write to the build records or
# the snapshot by an action. Neither moves a checkout or touches a container.
GIT, PULL, BUILD, UP, CHECK, RECORD = "git", "pull", "build", "up", "check", "record"

# What each kind of compose command runs, as a refusal names it.
COMPOSE_COMMANDS = {PULL: "docker compose pull", BUILD: "docker compose build --no-cache", UP: "docker compose up"}


def refusal_message(reason: str, done: Sequence[tuple] = ()) -> str:
    """reason, and what the run had attempted when it was refused: nothing,
    or each step (a fetch, a write, a merge/switch, a compose command) with
    its known outcome, and what no step did."""
    if not done:
        return f"{reason}; nothing was changed (no checkout moved; nothing pulled, built or recreated)"
    kinds = {kind for kind, _ in done}
    if UP in kinds:
        rest = "nothing further was pulled, built or recreated"
    elif kinds & {PULL, BUILD}:
        rest = "no container was recreated"
    elif kinds <= {CHECK, RECORD}:
        rest = "no checkout moved; nothing was pulled, built or recreated"
    else:
        rest = "no container was pulled, built or recreated"
    return f"{reason}. Steps taken before this refusal: {'; '.join(text for _, text in done)}; {rest}"


def _services(names: Sequence[str]) -> str:
    return ("service " if len(names) == 1 else "services ") + ", ".join(names)


def _compose_phrase(fact: dict) -> str:
    """What one compose command (Ops._compose_action's record) did."""
    kind, names, command, outcome = fact["kind"], list(fact["names"]), fact["command"], fact["outcome"]
    if kind == PULL:
        return "the images pulled stay"
    if kind == BUILD:
        if outcome == "succeeded":
            return "the images built without the cache stay"
        # Final review: a multi-service build can export some images before
        # another service fails; which ones isn't recorded.
        how = {"stopped": "was stopped part-way", None: "its outcome is unknown"}.get(
            outcome, f"failed with exit {outcome}")
        return (f"`{command}` for {', '.join(names)} was started and {how}, so images of some of "
                f"{', '.join(names)} may have been built")
    rebuilt = "--build" in command.split()
    if outcome == "succeeded":
        return f"{_services(names)} {'was' if len(names) == 1 else 'were'} " + (
            "rebuilt and started" if rebuilt else "recreated on the pulled images")
    how = {"stopped": "was stopped part-way", None: "its outcome is unknown"}.get(
        outcome, f"failed with exit {outcome}")
    return (f"`{command}` for {', '.join(names)} was started and {how}, so containers of {', '.join(names)} may "
            f"have been {'rebuilt and ' if rebuilt else ''}recreated")


def describe_steps(steps: Sequence[tuple], facts: Sequence[Optional[dict]], whose: str = "its",
                   helper: Optional[str] = None, tail: bool = True) -> str:
    """What a repo's (or an action's) recorded steps did, as one clause, for
    every message that summarizes them (review round 7: a recheck counted
    only pulls and builds, and said "nothing was built or started" after
    `up --build` had rebuilt and started services): steps, its (kind, text)
    entries of Ops._done, and facts beside them (the compose commands';
    None for the others); whose: "its" or "this action's". helper: that
    controllerd's own rebuild was due and not started, and why (None: it
    wasn't due; '' no reason given):
    "its git change was already applied and stays; service a was rebuilt
    and started, but controllerd's own rebuild was not started". tail:
    False leaves out what wasn't done ("but nothing further ...") when
    something was and helper is None (stop_summary's list of what was)."""
    kinds = {kind for kind, _ in steps}
    git_steps = [text for kind, text in steps if kind == GIT]
    if git_steps and all(t.startswith(("fast-forwarded", "switched")) for t in git_steps):
        kept = [f"{whose} git change was already applied and stays"]
    elif git_steps:
        kept = [f"{whose} git step was attempted (files may have changed) and its result stays"]
    else:
        kept = []
    kept += [_compose_phrase(f) for f in facts if f is not None]
    if kept and not tail and helper is None:
        return "; ".join(kept)
    for_it = " for it" if whose == "its" else ""
    if UP in kinds:
        rest = f"nothing further was built or started{for_it}"
    elif kinds & {PULL, BUILD}:
        rest = f"no container was recreated{for_it}"
    else:
        rest = f"nothing was built or started{for_it}"
    if helper is not None:
        own = f"controllerd's own rebuild was not started{helper}"
        rest = own if UP in kinds else f"{rest}, and {own}"
    return (f"{'; '.join(kept)}, but " if kept else "") + rest


# A multi-repo run's result for a repo whose rebuild was the console's own,
# queued to be handed off once the other repos are done (Ops.update_one).
QUEUED = "console rebuild queued"


def stop_summary(at: str, results: Sequence[tuple], rest: Sequence[str],
                 steps: Optional[Mapping[str, tuple]] = None) -> str:
    """A multi-repo run that stopped at repo at on a recheck refusal (the
    Compose target changed with its git step or before its Compose step):
    which repos were rebuilt (or pulled with nothing to rebuild) before
    it, from results ((name, result) so far), and which weren't attempted
    (rest). Review round 5: the refusal's own message is about at only.
    A console rebuild that was only queued (QUEUED) isn't rebuilt: the
    stopped run never hands it off (review round 6). Its repo's other
    services may have been rebuilt and started before it was queued: from
    steps (name -> (entries, facts), Ops.repo_steps_of), they are named
    as describe_steps says (review round 7).

    Review round 9: every earlier repo whose recorded steps include a
    completed build or a started service (`up`, whatever its outcome) is
    named with what they did, whatever its result: a repo whose
    `up --build` restarted some services and then failed (or that was
    skipped part-way) was a partial deployment, not "nothing was
    rebuilt". Shared by update all and the CLI's update."""
    done = [(n, r) for n, r in results if n != at]
    steps = steps or {}
    rebuilt: List[str] = []
    partial: List[str] = []
    for n, r in done:
        entries, facts = steps.get(n) or ((), ())
        # Final review: any build or up whose process started counts, whatever
        # its outcome (a failed one may still have built images or recreated
        # containers); the wording for those below says "may", not "did".
        if not any(f is not None and f["kind"] in (UP, BUILD) for f in facts):
            if r == "built":  # (no steps recorded for it: named, as before)
                rebuilt.append(n)
            continue
        what = describe_steps(entries, facts, helper=" because the run stopped" if r == QUEUED else None,
                              tail=False)
        if r in ("built", QUEUED):
            rebuilt.append(f"{n} ({what})")
        else:
            ended = "failed" if r.startswith("failed") else "stopped with an error"
            partial.append(f"{n} (its update {ended}; {what})")
    pulled = [n for n, r in done if r == "pulled; nothing to rebuild"]
    queued = [n for n, r in done if r == QUEUED]
    text = (f"Update all stopped at {at}" + (f", after {done[-1][0]}" if done else "")
            + ": the Compose target no longer matches its binding (see the refusal above), so no later repo was "
              "fetched, merged, built or started. ")
    said = []
    if rebuilt:
        said.append(f"Rebuilt before that: {', '.join(rebuilt)}")
    if partial:
        said.append(("earlier" if rebuilt else "Earlier") + " updates that ran Compose and didn't finish (they may "
                    f"have changed images or containers): {', '.join(partial)}")
    text += "; ".join(said) if said else "Nothing was rebuilt before that"
    if pulled:
        text += f"; pulled with nothing to rebuild: {', '.join(pulled)}"
    if queued:
        text += (f"; queued: the console's rebuild ({', '.join(queued)}); its rebuild was not started because the "
                 "run stopped")
    if rest:
        text += f". Not attempted: {', '.join(rest)}"
    return text + "."


class CheckBlocked(ActionError):
    """A check while the Compose target isn't adopted or doesn't match its
    binding (Ops.check, stage 3c: the owner's "narrow blocked checks"
    decision on issue #12): nothing was read or written beyond the target's
    own inputs (binding.evaluate). verdict: what the gate found."""

    def __init__(self, verdict: "binding.Verdict") -> None:
        self.verdict = verdict
        self.reason = verdict.blocked_check()
        super().__init__(self.reason)


class TargetRefusal(ActionError):
    """The Compose selection may not act, or doesn't match the live stack.
    changed: whether this run had already attempted a step that may have
    changed something (a fetch, failed or not; a write to the snapshot or the
    build records; a merge or switch; a compose command whose process
    started) when it was refused. Only when it hadn't was nothing written.
    Callers decide on their after-action refresh from Ops.attempted, the
    same record, whatever ended the action (cli._end_action). done: those steps,
    (kind, text) each, with their known outcome; the message names them
    (refusal_message)."""

    def __init__(self, reason: str, changed: bool = False, done: Sequence[tuple] = ()) -> None:
        self.reason = reason
        self.done = tuple(done)
        self.changed = bool(changed or self.done)
        super().__init__(refusal_message(reason, self.done))


def require_actions(settings: Settings, changed: bool = False) -> None:
    """At the start of every action that may run compose pull/build/up:
    refuse when the settings' selection may not act at all (isolated
    environment without CONTROLLERD_COMPOSE_FILES)."""
    refused = ComposeTarget.from_settings(settings).actions_refused()
    if refused:
        raise TargetRefusal(refused, changed=changed)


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
        # Every docker/compose command with the settings' Compose target and
        # environment (tests may pass a fake).
        self.docker = docker or Docker.from_settings(settings)
        self.cancel = cancel or CancelToken()
        self.docker.cancel = self.cancel
        self._repos: Optional[List[RepoInfo]] = None
        self._services: Optional[dict] = None
        self._remote_defaults: dict = {}  # repo path -> default branch the remote reported
        self.nothing_built = False  # set by update() when nothing needed rebuilding
        self._dep_inputs: dict = {}  # dependency service -> (paths, ignores), from _check_dependencies
        self._dep_secrets: dict = {}  # dependency service -> its file-backed build secrets
        self._prior_records: dict = {}  # build records replaced by the incomplete marker
        self._fetch_errors: dict = {}  # repo path -> error of this Ops' failed fetch
        # Multi-repo runs (update all, CLI update) hand the console's own
        # rebuild off last, so its helper doesn't wait out the rest of the run.
        self.defer_self_update = False
        self._pending_self_update: Optional[tuple] = None  # (repo, require_clean)
        # A step that may have changed something was attempted (see TargetRefusal).
        self._changed = False
        # Those steps, (kind, text) each: refusals name them. An entry is
        # written as its step starts and rewritten with its outcome.
        self._done: List[tuple] = []
        self._done_lock = threading.Lock()  # a check's fetches note theirs from its worker threads
        # Stage 3c: what target_gate found (None: not run yet), once per Ops
        # (one CLI command, one console job).
        self.binding_verdict: Optional[binding.Verdict] = None
        self._steps_from = 0  # _done's first entry of the current repo (begin_repo)
        # The current repo's entries before _steps_from (a deferred hand-off:
        # its repo's steps, taken before the later repos'; run_deferred_self_update).
        self._steps_before: List[int] = []
        self._pending_steps: List[int] = []  # the queued hand-off's repo's entries
        # What each compose command's entry in _done was (index -> kind, names,
        # command, outcome), for describe_steps.
        self._facts: dict = {}
        # update_one's repos: name -> their entries in _done (stop_summary).
        self.repo_steps: dict = {}
        self._refresh_compared = False  # refresh_gate found the target matched (fresh)
        # Set when update_all stopped on a recheck refusal: what it says
        # (which repo, what was rebuilt before it, what wasn't attempted).
        self.stopped: str = ""
        # Stage 3d: the checkout locks this Ops holds (the held file's
        # (st_dev, st_ino) -> the path it was taken at; review round 12),
        # and until when (time.monotonic()) taking one may wait (0: one try;
        # the CLI sets it from --wait-lock, the self-update helper's included).
        self._checkout_locks: Dict[Tuple[int, int], str] = {}
        self.checkout_wait_until: float = 0.0
        # What the last `up` was told to keep (_up_kept): service -> replicas.
        self.kept_replicas: Dict[str, int] = {}

    # -- the target binding (stage 3c) ----------------------------------------------
    def target_gate(self, action: bool) -> binding.Verdict:
        """Compare the Compose target now with its binding (binding.evaluate;
        the caller holds the run lock), first thing in every check and
        action, once per Ops. Legacy data may be adopted here
        (binding.auto_eligible, then the target checks an update runs).
        action: refuse (a TargetRefusal, before any git or compose change)
        unless the target matches. A check that doesn't match is blocked
        instead (check: CheckBlocked, before it reads any repo)."""
        if self.binding_verdict is None:
            self.cancel.check()
            self.binding_verdict = binding.evaluate(self.settings, self.store, self.docker, log=self.log, auto=True,
                                                    verify=self.verify_project_target)
        verdict = self.binding_verdict
        if action and not verdict.matched:
            raise self._refusal(verdict.refusal())
        return verdict

    @property
    def binding_refused(self) -> bool:
        """Whether target_gate ran and didn't match, or a recheck_binding
        found the target changed since: this Ops' checks are blocked and
        its actions are refused, and it writes nothing more (no after-action
        refresh or notify write; after a recheck refusal, the steps taken
        before it stand, as the refusal names them). False when the gate
        hasn't run."""
        return self.binding_verdict is not None and not self.binding_verdict.matched

    def recheck_binding(self, step: str, then: str = "build", repo: str = "", when: str = "right before it",
                        helper: bool = False) -> None:
        """Right before an action's compose pull/build/up (or the self-update
        hand-off), and right after every git step that moves a checkout
        (recheck_after_git): compare the Compose target with its binding
        again, fresh (binding.evaluate with the inputs read now, never
        target_gate's cached verdict, no legacy adoption). An update's or
        switch's merge can change the selection (an include, an override
        file, COMPOSE_FILE in a tracked file) after the gate passed. Not
        matched: a TargetRefusal naming the differences, before compose or
        the helper runs (step: what is refused, as "building"; then: what to
        run once adopted; when: when it was checked). One more target read
        (a few seconds) per call.

        What the message says was kept or not done is this repo's (repo: its
        name) or this action's: the steps since begin_repo() (review round
        5: update all's earlier repos were built and recreated, and "nothing
        was built or started" read as the whole run's).

        The fresh verdict then replaces target_gate's for the rest of this
        Ops (review round 4): every later gate refuses (update all's next
        repos: no fetch or merge), checks are blocked, binding_refused
        holds (no after-action refresh or notify write), and the console's
        banner follows it (web.Console._note_target after the job)."""
        self.cancel.check()
        verdict = binding.evaluate(self.settings, self.store, self.docker, log=self.log, auto=False)
        if verdict.matched:
            return
        self.binding_verdict = verdict
        entries, facts = self._steps_of(self._current_steps())
        raise self._refusal(
            f"not {step}: checked again {when}, {verdict.describe()}; " + (f"{repo}: " if repo else "")
            + describe_steps(entries, facts, "its" if repo else "this action's", helper="" if helper else None)
            + f". Run `controllerd adopt --show` to review the selection, adopt it (`controllerd adopt "
              f"--confirm <digest>`), then {then}")

    def _current_steps(self) -> List[int]:
        """The current repo's entries in _done (begin_repo; a deferred
        hand-off's: its repo's, then its own), or this action's."""
        return [*self._steps_before, *range(self._steps_from, len(self._done))]

    def _steps_of(self, indices: Sequence[int]) -> tuple:
        """(entries, facts) of those _done entries, for describe_steps."""
        with self._done_lock:
            return [self._done[i] for i in indices], [self._facts.get(i) for i in indices]

    def repo_steps_of(self) -> dict:
        """update_one's repos: name -> (entries, facts) (stop_summary)."""
        return {name: self._steps_of(indices) for name, indices in self.repo_steps.items()}

    def refresh_gate(self) -> bool:
        """First thing in every after-action refresh (the CLI's and the
        console's, its retry's fresh Ops included): whether the refresh may
        read and save anything. Not after a refusal (binding_refused: the
        cached verdict stands); otherwise the target is compared with its
        binding again, fresh (binding.evaluate, no legacy adoption, never
        target_gate's cached verdict: an action can fail after the target
        changed and before its next re-check, say a pull that fails once an
        override appeared, review round 6), and that verdict becomes this
        Ops' (the console's banner follows it: web.Console._note_target).
        Not matched: False, and the refresh reads and writes nothing.
        Once per refresh: a matched comparison stands for the rest of this
        Ops (refresh_snapshot's image rows, the CLI's refresh after its own
        gate), which is the end of its action."""
        if self.binding_refused:
            return False
        if self._refresh_compared:
            return True
        self.cancel.check()
        self.binding_verdict = binding.evaluate(self.settings, self.store, self.docker, log=self.log, auto=False)
        self._refresh_compared = self.binding_verdict.matched
        return self.binding_verdict.matched

    def recheck_after_git(self, repo: str) -> None:
        """recheck_binding right after a git step that moved (or may have
        moved) repo's checkout: a merge or fast-forward, a switch (review
        round 5: a merge needing no rebuild, an added include or override
        outside every build input, went on with the gate's cached
        "matched", so update all fetched and merged the next repos and the
        after-action refresh saved a snapshot of an unadopted selection).
        Whether or not a build follows; the recheck before each Compose
        step stays."""
        self.recheck_binding(f"going on with {repo}", then=f"build {repo} if it needs it", repo=repo,
                             when="right after its git step")

    def begin_repo(self) -> None:
        """A multi-repo run (update all, the CLI's update) starts on its next
        repo: recheck_binding's message names that repo's steps only."""
        self._steps_from = len(self._done)
        self._steps_before = []

    # -- the Compose target ------------------------------------------------------
    def require_actions(self) -> None:
        """require_actions() for this Ops' settings (see there)."""
        refused = ComposeTarget.from_settings(self.settings).actions_refused()
        if refused:
            raise self._refusal(refused)

    def attempted(self) -> bool:
        """Whether this Ops has attempted a step that may have changed
        something (see TargetRefusal). An action that ends, however, before
        any did changed nothing: the CLI and the console skip their
        after-action refresh and notify write then."""
        return self._changed

    def _refusal(self, reason: str) -> TargetRefusal:
        """A TargetRefusal saying what this run had attempted by now."""
        return TargetRefusal(reason, changed=self._changed, done=self._done)

    def _note_change(self, kind: str, text: str) -> int:
        """Record a step that may change something, as it starts (text: what
        is known by then); its index in _done, for _note_outcome."""
        with self._done_lock:
            self._changed = True
            self._done.append((kind, text))
            return len(self._done) - 1

    def _note_outcome(self, at: int, text: str) -> None:
        """Rewrite step at's entry once its outcome is known."""
        with self._done_lock:
            self._done[at] = (self._done[at][0], text)

    def _closure(self, names: Sequence[str], services: Optional[dict] = None) -> List[str]:
        """names and everything compose starts or builds along: depends_on
        and service: build contexts, transitively."""
        if services is None:
            services = self._services if self._services is not None else self.docker.compose_services()
        seen = set(names)
        stack = list(names)
        while stack:
            entry = services.get(stack.pop()) or {}
            for dep in list(entry.get("depends_on", [])) + list((entry.get("build") or {}).get("service_contexts", [])):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        return sorted(seen)

    def _verify_target(self, names: Sequence[str], also: Sequence[str] = ()) -> None:
        """Before compose pulls, builds or recreates names: the live containers
        must match the Compose selection (Docker.verify_target; also: checked
        stack-wide, see there). Read-only; a refusal names the container,
        the label and the fix."""
        self.require_actions()
        self.cancel.check()
        try:
            if also:
                self.docker.verify_target(sorted(set(names)), also=sorted(set(also)))
            else:
                self.docker.verify_target(sorted(set(names)))
        except TargetRefused as exc:
            raise self._refusal(str(exc)) from None
        except DockerError as exc:
            raise self._refusal(f"can't verify the Compose target: {exc}") from None

    def verify_repo(self, repo: RepoInfo) -> None:
        """The repo's services, and what compose starts or builds along, must
        match the selection: before an action on it fetches or changes anything."""
        self.require_actions()  # the settings' own refusal first, as in every action
        self.target_gate(action=True)
        self._verify_target(self._closure([s.name for s in repo.services]))

    def verify_stack(self) -> None:
        """require_actions, target_gate (an action), then verify_stack_target."""
        self.require_actions()  # the settings' own refusal first, as in every action
        self.target_gate(action=True)
        self.verify_stack_target()

    def verify_stack_target(self) -> None:
        """Before update / update-all fetch: every service compose reports must
        match the selection (the project, working directory and label rules;
        with CONTROLLERD_COMPOSE_FILES, config_files too for every service an
        update could act on: the discovered repos' services and what compose
        starts or builds along). A selection naming a project with no
        containers, beside the stack's, refuses here instead of finding
        nothing to update. Read-only."""
        self.require_actions()
        self.cancel.check()
        try:
            repos = self.repos(refresh=True)
        except DockerError as exc:
            raise self._refusal(f"can't verify the Compose target: {exc}") from None
        services = self._services or {}
        acted = self._closure([s.name for r in repos for s in r.services], services)
        self._verify_target(acted, also=sorted(services))

    def verify_project_target(self) -> None:
        """Legacy auto-adoption's target checks (binding.evaluate's verify,
        from target_gate): every service `docker compose config` reports,
        each with every rule (Docker.verify_target, as for a whole-project
        update), without repo discovery: no git command runs, so a check
        this refuses is blocked having read no repo, as its message says
        (review round 5; verify_stack_target discovered the repos first).
        Auto-adoption needs CONTROLLERD_COMPOSE_FILES unset
        (binding.auto_eligible), where checking every service fully is
        verify_stack_target's check: the config_files rule, the only one
        that tells acted-on services from the rest, applies with FILES
        only. Read-only."""
        self.require_actions()
        self.cancel.check()
        try:
            services = self.docker.compose_services()
        except DockerError as exc:
            raise self._refusal(f"can't verify the Compose target: {exc}") from None
        self._verify_target(sorted(services))

    def _compose_action(self, kind: str, names: Sequence[str], run: Callable[[], int], command: str = "",
                        recheck: Optional[Callable[[], None]] = None) -> int:
        """A compose pull/build/up; Docker's last-line refusal (a mismatch, or
        anything its check couldn't read) as a TargetRefusal: the command
        never started. command: what runs (default COMPOSE_COMMANDS[kind]).

        recheck: the binding's re-check before this command (stage 3c),
        run as late as it can be (review round 6): by Docker right before
        the process starts, after its own label checks and an up's last
        read of the replicas and joiners (Docker.before_start; kept last in
        review round 6 of 3d);
        with a Docker that doesn't call it (a test's fake), right before
        run(). Its refusal: the command never started. Compose still reads
        the files itself a moment later; a change in that moment isn't caught.

        The step is recorded (_done, one entry) the moment the compose
        process exists, as started (its outcome unknown): Docker.on_command_start
        runs inside procs.stream's deferred-signal window, so a SIGINT/SIGTERM
        can't fall between the start and the record (build() reads it to keep
        its incomplete markers). The entry then gets the outcome: compose's
        exit status once it returns, or "stopped part-way" on an interrupt or
        cancel while it runs; one landing after it returned, before its status
        was read, leaves "outcome unknown". Never "built" or "pulled": a
        command that exited 0 "succeeded"."""
        cmd = f"`{command or COMPOSE_COMMANDS[kind]}` for {', '.join(names)}"
        at: List[int] = []  # index of this command's entry in _done, once recorded

        def started() -> None:
            if not at:
                at.append(self._note_change(kind, f"started {cmd} (its outcome is unknown)"))
                # (outcome: "succeeded", the exit status, "stopped" part-way, None unknown)
                self._facts[at[0]] = {"kind": kind, "names": list(names),
                                      "command": command or COMPOSE_COMMANDS[kind], "outcome": None}

        def outcome(value) -> None:
            if at:
                self._facts[at[0]]["outcome"] = value

        hooked = recheck is not None and getattr(type(self.docker), "CALLS_BEFORE_START", False)
        if recheck is not None and not hooked:
            recheck()
        self.docker.on_command_start = started
        if hooked:
            self.docker.before_start = recheck
        try:
            code = run()
        except TargetRefused as exc:
            if at:  # (Docker refuses before its process starts)
                self._note_outcome(at[0], f"started {cmd} (stopped part-way)")
                outcome("stopped")
            raise self._refusal(str(exc)) from None
        except TargetRefusal:
            if at:  # (the re-check refuses before the process starts)
                self._note_outcome(at[0], f"started {cmd} (stopped part-way)")
                outcome("stopped")
            raise
        except BaseException:
            # Cancelled or interrupted. A Docker that doesn't report its start
            # (on_command_start never called) may have started it: counted,
            # unless it says its process never started (stopped in the check
            # before it, or cancelled before the start).
            if not at and getattr(self.docker, "command_started", True):
                started()
            if at:
                self._note_outcome(at[0], f"started {cmd} (stopped part-way)")
                outcome("stopped")
            raise
        finally:
            self.docker.on_command_start = None
            if hooked:
                self.docker.before_start = None
        started()  # (already done by Docker, which reports its start)
        self._note_outcome(at[0], f"ran {cmd} (succeeded)" if code == 0 else f"ran {cmd} (it failed with exit {code})")
        outcome("succeeded" if code == 0 else code)
        return code

    # -- recreation safety (stage 3d) ------------------------------------------------
    def _check_recreation(self, cmd: Sequence[str], names: Sequence[str],
                          floor: Optional[Dict[str, int]] = None) -> Dict[str, int]:
        """Before an `up` (cmd: its subcommand and options, UP_BUILD or
        UP_NO_DEPS) of names, early and read-only (before any marker write;
        Docker checks again right before the binding's last re-check and
        the process start, Docker._stream):
        Docker.recreation, from the compose config and every container on
        the daemon read now. A container that joined one `up` may recreate
        refuses (a TargetRefusal naming it and saying what this run did
        so far), and so does a read that fails. Returns the replicas `up`
        is to keep (service -> count, at least floor's)."""
        self.cancel.check()
        try:
            return dict(self.docker.recreation(list(cmd), sorted(set(names)), floor))
        except TargetRefused as exc:
            raise self._refusal(str(exc)) from None
        except DockerError as exc:
            raise self._refusal("can't verify which containers join the ones `docker compose up` may recreate: "
                                f"{exc}") from None

    def _up_kept(self, names: Sequence[str], run: Callable[[], int], command: str,
                 recheck: Optional[Callable[[], None]], early: Dict[str, int]) -> int:
        """A compose `up` (run) of names through _compose_action, keeping
        replicas (stage 3d; shared by pull and build): Docker counts them
        again in its last check, right before the binding's last re-check
        and the command, and passes
        `--scale` for each (Docker.last_scales); early: _check_recreation's
        count, what is checked afterwards when the Docker doesn't say (a
        test's fake). self.kept_replicas: what `up` was told to keep, for
        short_of_replicas once it exits 0.

        The values passed are logged here, once the compose process has
        ended (it exited, whatever its status, or a cancel stopped it):
        Docker logs the command before the count, with
        dockerctl.SCALE_PLACEHOLDER where they go, and logs nothing while
        the process starts (a log write that blocks there would hold off
        the cancel's hold on the process; stage 3d review round 3)."""
        if hasattr(self.docker, "last_scales"):
            self.docker.last_scales = None  # (set again by this up, if it gets that far)
        if hasattr(self.docker, "last_one_shots"):
            self.docker.last_one_shots = frozenset()  # (likewise)
        self.kept_replicas = dict(early)
        try:
            code = self._compose_action(UP, names, run, command=command, recheck=recheck)
        except procs.Cancelled:
            self._log_scales()  # (stopped part-way: still what it was told)
            raise
        told = self._log_scales()
        if told is not None:
            self.kept_replicas = dict(told)
        return code

    def _log_scales(self) -> Optional[Dict[str, int]]:
        """Log the replicas the last `up` was told to keep (Docker.last_scales,
        `--scale`), when it got as far as being told; returns them."""
        told = getattr(self.docker, "last_scales", None)
        if told is None:
            return None
        told = dict(told)
        self.log(kept_replicas_line(told))
        return told

    def short_of_replicas(self, must_run: Sequence[str] = ()) -> List[str]:
        """after_up(must_run), its note logged: the services short."""
        after = self.after_up(must_run)
        if after.note:
            self.log(after.note)
        return after.short

    def after_up(self, must_run: Sequence[str] = ()) -> "AfterUp":
        """After an `up` that exited 0 (_up_kept): one read of what runs
        now, and from it the services with fewer running replicas than it
        was told to keep (and those of must_run with none), noted with the
        `docker compose logs` to read (AfterUp.note: the caller logs it).
        A read that fails counts them all as short (can't tell).

        What it read is returned with the verdict (review round 7 of 3d),
        so whatever the caller checks afterwards (a pull's image check and
        restart detection, a build's records) looks at exactly the
        containers counted, never at a second read in which one may have
        exited meanwhile: AfterUp.running (service -> its running
        containers; None when the read failed) and AfterUp.completed
        (service -> its one-shot containers counted because they exited 0
        during the `up`). Each counted container's name, ID and image
        (where the read gave one), per service, from the read that counted
        it (AfterUp.entries): what is checked afterwards is checked by
        those IDs, never by name, which another container may have taken
        since (review round 10 of 3d; counted_images), and never by an
        identity another service's read gave under that name (round 12).

        A one-shot (Docker.last_scales' companion last_one_shots: a
        service an acted one waits on with `condition:
        service_completed_successfully`, per the config the `up`'s last
        check read) is meant to exit: Compose starts the dependant once it
        exited 0. Such a service found short is counted again from one
        read of its replicas (Docker.one_shot_replicas): those running
        plus those that exited 0 during the `up` (review round 2 of 3d):
        created by it, or started or finished since its last check read
        them, by the daemon's own times (round 4: never controllerd's
        clock). One that exited non-zero, had already exited before, or
        is missing, is still short. For such a service, what it counted
        (running and completed) replaces the first read's entry, its
        entries included, and only that service's (review round 12: a
        container of another service that took a counted name in between
        never changes that one's identity). Two services whose counted
        entries share a name or an ID (the reads disagree): can't verify,
        every service wanted short, as when the read fails; never one of
        them picked."""
        kept = dict(self.kept_replicas)
        wanted = {s: max(kept.get(s) or 0, 1 if s in must_run else 0) for s in set(kept) | set(must_run)}
        wanted = {s: n for s, n in wanted.items() if n}
        self.cancel.check()

        def unreadable(exc, lead: str = "Couldn't read what runs after the restart") -> AfterUp:
            note = (f"{lead} ({exc}); can't tell whether "
                    f"{', '.join(sorted(wanted))} run as before") if wanted else ""
            return AfterUp(sorted(wanted), None, {}, note)

        try:
            found_running, read_ids = self.docker.running_with_ids()
            running = {s: _replicas(found) for s, found in found_running.items()}
        except DockerError as exc:
            return unreadable(exc)
        entries = {s: [(c, read_ids.get(c) or "", "") for c in cs] for s, cs in running.items()}
        completed: Dict[str, List[str]] = {}
        counts = {s: len(running.get(s) or []) for s in wanted}
        one_shots = getattr(self.docker, "last_one_shots", None) or frozenset()
        recount = sorted(s for s, n in wanted.items() if counts[s] < n and s in one_shots)
        if recount:
            self.cancel.check()
            try:
                found = self.docker.one_shot_containers(recount)
            except DockerError as exc:
                return unreadable(exc)
            for s in recount:
                got = found.get(s) or {}
                running[s] = list(got.get("running") or [])
                if got.get("completed"):
                    completed[s] = list(got["completed"])
                counts[s] = len(running[s]) + len(completed.get(s) or [])
                ids, images = got.get("ids") or {}, got.get("images") or {}
                entries[s] = [(c, ids.get(c) or "", images.get(c) or "")
                              for c in [*running[s], *(completed.get(s) or [])]]
        # Each name and ID counted under one service only (round 12).
        owner: Dict[Tuple[str, str], str] = {}
        for s in sorted(entries):
            for name, cid, _image in entries[s]:
                for key in [("name", name), *([("ID", cid)] if cid else [])]:
                    if owner.setdefault(key, s) != s:
                        shown = key[1] if key[0] == "name" else key[1][:12]
                        return unreadable(f"container {key[0]} {shown} was counted for both {owner[key]} and {s}",
                                          lead="Can't verify what runs after the restart")
        down = sorted(s for s, n in wanted.items() if counts[s] < n)
        note = ""
        if down:
            what = ", ".join(f"{s} ({counts[s]} of {wanted[s]})" for s in down)
            note = f"Not (fully) running after the restart: {what}; check `docker compose logs {' '.join(down)}`"
        return AfterUp(down, running, completed, note, entries)

    def counted_images(self, after: AfterUp, services: Sequence[str]
                       ) -> Tuple[Dict[str, Dict[str, str]], List[str]]:
        """The image ID each counted container of services (after.entries:
        the read that counted it) runs: the one that read gave, else read
        by the ID it gave (Docker.container_images_by_id), never by name
        (review round 10 of 3d: the name may be another container's by
        now, its exit and image not the counted one's). Returns (service
        -> {container -> image ID}, the containers it couldn't verify: the
        read gave no ID, or no container has it any more). DockerError
        when the read fails."""
        got: Dict[str, Dict[str, str]] = {s: {} for s in services}
        by_id: List[Tuple[str, str, str]] = []
        for s in services:
            for name, cid, image in after.entries.get(s) or ():
                if image:
                    got[s][name] = image
                else:
                    by_id.append((s, name, cid))
        wanted_ids = sorted({cid for _s, _n, cid in by_id if cid})
        found = self.docker.container_images_by_id(wanted_ids) if wanted_ids else {}
        lost = []
        for s, name, cid in by_id:
            if cid and found.get(cid):
                got[s][name] = found[cid]
            else:
                lost.append(name)
        return got, sorted(set(lost))

    def verified_images(self, after: AfterUp, services: Sequence[str]
                        ) -> Tuple[Dict[str, str], List[str], List[str], List[str]]:
        """The one rule a build records a service's image by (review round
        12 of 3d, and round 13 for the dependencies it starts along): every
        container after counted for it (running and completed) is verified
        by the ID that read gave (counted_images), and all must run one
        image. Returns (service -> that image, the services with a counted
        container it couldn't verify, those whose counted containers run
        different images). A service after counted nothing of is in none of
        them. Each service is read on its own (focused review of round 13):
        one whose read fails is returned in a fourth list (logged; the
        callers treat it as a failed inspection was treated before: no
        image), and the others are still checked."""
        running = after.running or {}
        counted = {s: [*_replicas(running.get(s)), *(after.completed.get(s) or [])] for s in services}
        counted = {s: cs for s, cs in counted.items() if cs}
        image_of: Dict[str, str] = {}
        lost: List[str] = []
        mixed: List[str] = []
        unreadable: List[str] = []
        if not counted:
            return image_of, lost, mixed, unreadable
        for s, cs in sorted(counted.items()):
            # One service at a time: a read that fails for one (e.g. its
            # inspection denied) leaves it unverified without hiding what
            # the others' reads show (focused review of round 13 of 3d).
            try:
                read, gone = self.counted_images(after, [s])
            except DockerError as exc:
                self.log(f"Can't inspect what {s} runs after the restart: {exc}")
                unreadable.append(s)
                continue
            on = read.get(s) or {}
            if any(c in gone or c not in on for c in cs):
                lost.append(s)
            elif len({on[c] for c in cs}) > 1:
                mixed.append(s)
            else:
                image_of[s] = on[cs[0]]
        return image_of, lost, mixed, unreadable

    # -- the checkout lock (stage 3d) ----------------------------------------------
    @contextlib.contextmanager
    def checkout_lock(self, repo: RepoInfo) -> Iterator[None]:
        """Hold repo's checkout lock (checkoutlock.py: `controllerd.lock` in
        its common git directory, shared by its worktrees and by every
        controllerd instance) for the body, on top of the run lock the
        caller holds. Re-entrant within this Ops (switch -> update ->
        build -> the hand-off take it once). Waits up to
        checkout_wait_until (time.monotonic(); 0: no wait, one try),
        cancellably. Held elsewhere: checkoutlock.CheckoutBusy (a
        store.Busy). The file can't be used, or the git directory can't be
        found: ActionError. Released when the body ends, whatever ends it.

        With it, the checkout locks of what a build of repo reads that
        another instance may act on as a repo of its own (review round 10
        of 3d; checkout_lock_set): every initialized submodule,
        recursively (its lock is in its own git directory,
        parent/.git/modules/<name>), and every other repo this Ops
        discovered whose checkout is inside repo's working tree. All
        taken in one order, sorted by lock path (two instances never each
        hold one the other waits for), a lock this Ops holds already
        skipped, and all released together. One held elsewhere:
        CheckoutBusy naming that checkout; the ones taken before it are
        released.

        The set is computed before the wait, and the tree may change while
        it waits (another instance's switch brings back an initialized
        submodule's gitlink): once all are held it is computed again
        (review round 11 of 3d). Locks it now needs that aren't held: all
        are released and taken again, in order, from that new set (never
        one out of order), within the same wait and cancellable; at most
        CHECKOUT_LOCK_TRIES times, then ActionError (the submodules kept
        changing). A set that only shrank is fine: the extra locks are
        held until the end.

        A lock this Ops holds is recognized by the file, not only by the
        path it was taken at (review round 12 of 3d): what is at a lock
        path now (lstat: its st_dev, st_ino) is held when it is a file
        this Ops holds (checkoutlock.Held's identity, from the open
        descriptor). A git directory moved while its lock is held (git
        absorbing an old-form submodule's .git into the superproject's
        .git/modules/ during a recursive checkout) keeps the inode: the
        nested take skips it instead of flocking it again through a new
        descriptor (which would conflict with itself). Another file at a
        held path (another inode) is taken."""
        wanted = self.checkout_lock_set(repo)
        for attempt in range(CHECKOUT_LOCK_TRIES):
            todo = [(path, common, label) for path, (common, label) in sorted(wanted.items())
                    if not self._holds_lock_at(path)]
            if not todo:
                yield  # (held by this Ops already: released by the outer one)
                return
            if attempt:
                self.cancel.check()
                self.log(f"{repo.name}: its submodules or the repos inside it changed while waiting for the "
                         "checkout lock; taking the checkout locks again")
            with contextlib.ExitStack() as held:
                for path, common, label in todo:
                    wait = max(0.0, self.checkout_wait_until - time.monotonic()) if self.checkout_wait_until else 0.0
                    try:
                        got = held.enter_context(checkoutlock.hold(common, label, timeout=wait, cancel=self.cancel))
                    except checkoutlock.LockRefused as exc:
                        raise ActionError(f"{repo.name}: {exc}") from None
                    key = got.identity  # (checkoutlock.Held: the file held, from its descriptor)
                    self._checkout_locks[key] = path
                    held.callback(self._checkout_locks.pop, key, None)
                # Again, now that no other instance can change what it reads.
                wanted = self.checkout_lock_set(repo)
                if all(self._holds_lock_at(path) for path in wanted):
                    yield
                    return
            # (Released: taken again from the new set, in order.)
        raise ActionError(f"{repo.name}: its submodules (or the repos inside it) kept changing while controllerd "
                          "took the checkout locks; try again once they settle")

    def _holds_lock_at(self, path: str) -> bool:
        """Whether the file at path now is a checkout lock this Ops holds
        (by (st_dev, st_ino), wherever it was taken; checkout_lock)."""
        if not self._checkout_locks:
            return False
        key = checkoutlock.identity_at(path)
        return key is not None and key in self._checkout_locks

    def checkout_lock_set(self, repo: RepoInfo) -> Dict[str, Tuple[str, str]]:
        """The checkout locks checkout_lock takes for repo: lock path ->
        (common git directory, the checkout as CheckoutBusy names it).
        repo's own; its initialized submodules' (Git.initialized_submodules,
        recursive: one listed but not initialized has nothing on disk to
        read, and no lock); and those of every other repo this Ops
        discovered (repos(), which every action resolves its repo through)
        inside repo's working tree, with their initialized submodules.
        A worktree or a submodule shared by several of them: one lock.
        ActionError when a git directory or the submodules can't be read."""
        def common_of(path: str, what: str) -> str:
            try:
                return Git(path, cancel=self.cancel).common_dir()
            except (NotACheckout, GitPolicyError) as exc:
                raise ActionError(f"{what}: {exc}") from None  # stage 4a: said as it is (an owner, say)
            except GitError as exc:
                raise ActionError(f"{what}: can't find its git directory for the checkout lock ({exc})") from None

        def submodules(path: str, what: str) -> List[str]:
            try:
                return Git(path, cancel=self.cancel).initialized_submodules()
            except (NotACheckout, GitPolicyError) as exc:
                raise ActionError(f"{what}: {exc}") from None
            except GitError as exc:
                raise ActionError(f"{what}: can't list its submodules for the checkout lock ({exc})") from None

        out: Dict[str, Tuple[str, str]] = {}
        common = common_of(repo.path, repo.name)
        out[checkoutlock.lock_path(common)] = (common, repo.path)
        top = os.path.realpath(repo.path)
        nested = sorted(r.path for r in self._repos or [] if os.path.realpath(r.path).startswith(top + os.sep))
        for sub in submodules(repo.path, repo.name):
            common = common_of(sub, f"{repo.name}: its submodule {sub}")
            out.setdefault(checkoutlock.lock_path(common), (common, f"{sub} (a submodule of {repo.path})"))
        for path in nested:
            common = common_of(path, path)
            out.setdefault(checkoutlock.lock_path(common), (common, f"{path} (inside {repo.path})"))
            for sub in submodules(path, path):
                common = common_of(sub, f"{path}: its submodule {sub}")
                out.setdefault(checkoutlock.lock_path(common), (common, f"{sub} (a submodule of {path})"))
        return out

    # -- discovery ------------------------------------------------------------
    def repos(self, refresh: bool = False) -> List[RepoInfo]:
        if self._repos is None or refresh:
            self._services = self.docker.compose_services()
            self._repos, _ = engine.discover(self.docker, str(self.settings.repo_root), self._services, cancel=self.cancel)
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

    def find_for_action(self, ref: str) -> RepoInfo:
        """find() for an action (build, switch, a console repo job). A repo
        it can't find may be the selection's doing (a project with no
        containers beside the stack's): the stack check then refuses with
        that reason instead.

        The settings' refusal and the target gate first, before discovery
        (review round 8: a `compose config` or Docker failure in discovery
        ended a console job before its gate, so the banner kept an older
        verdict; the gate's Docker failure is its "unverified" verdict)."""
        self.require_actions()
        self.target_gate(action=True)
        try:
            return self.find(ref)
        except ActionError:
            self.verify_stack()
            raise

    def fetched_ok(self, path: str) -> bool:
        """Whether this Ops fetched the repo successfully (the remote reported
        its default branch): a fetch error from before is resolved."""
        return path in self._remote_defaults

    def remote_default(self, path: str) -> Optional[str]:
        """The default branch the remote reported to this Ops' last fetch."""
        return self._remote_defaults.get(path)

    def _refind(self, repo: RepoInfo) -> RepoInfo:
        """Re-discover a repo after git changed its files (compose config included)."""
        self.repos(refresh=True)
        return self.find(repo.path)

    def _fetch_started(self, name: str) -> int:
        """Record a `git fetch` of repo name as it starts: whatever its
        outcome, remote-tracking refs may have moved (git fetch isn't atomic)."""
        return self._note_change(CHECK, self._fetch_text(name, ""))

    def _fetch_text(self, name: str, outcome: str) -> str:
        """A fetch's entry: outcome as inspect_repo's fetch step recorded it
        (RepoStatus.fetch_outcome; "": unknown, still running or interrupted)."""
        remote = self.settings.remote
        if outcome == engine.FETCH_FAILED:
            return f"tried to fetch {remote} for {name} (it failed; some remote-tracking refs may have moved)"
        if outcome == engine.FETCHED:
            return f"fetched {remote} for {name}"
        return (f"started to fetch {remote} for {name} "
                "(its outcome is unknown; some remote-tracking refs may have moved)")

    def status(self, repo: RepoInfo, fetch: bool = True) -> RepoStatus:
        at: List[int] = []  # the fetch's entry in _done, once it started

        def fetching() -> None:
            at.append(self._fetch_started(repo.name))

        st, _ = engine.inspect_repo(
            self.settings, repo, self.store.built(), fetch=fetch, cancel=self.cancel,
            remote_default=self._remote_defaults.get(repo.path),
            **({"on_fetch": fetching} if fetch else {}),
        )
        if fetch and st.default_branch and not st.error:
            self._remote_defaults[repo.path] = st.default_branch
        if fetch:
            self._note_fetch(repo.path, st.fetch_outcome, st.fetch_error)
        if at:
            # Every fetch that started counts, failed or not (callers refresh
            # the dashboard after a later refusal). The same outcome for the
            # same repo again (update after switch's fetch) is named once.
            text = self._fetch_text(repo.name, st.fetch_outcome)
            with self._done_lock:
                if at[0] == len(self._done) - 1 and (CHECK, text) in self._done[:at[0]]:
                    self._done.pop()
                else:
                    self._done[at[0]] = (CHECK, text)
        self.cancel.check()
        return st

    def _note_fetch(self, path: str, outcome: str, error: str) -> None:
        """A fetch's outcome and error, as inspect_repo's fetch step recorded
        them (RepoStatus.fetch_outcome / fetch_error)."""
        if outcome == engine.FETCH_FAILED:
            self._fetch_errors[path] = error
        else:
            self._fetch_errors.pop(path, None)

    def fetch_error(self, path: str) -> str:
        """The error of this Ops' last fetch of the repo, if it failed."""
        return self._fetch_errors.get(path, "")

    def check(self, fetch: bool = True, on_fetch: Optional[Callable[[str], None]] = None) -> dict:
        """Check every repo (and image); saved as the dashboard's snapshot.

        The target against its binding first (target_gate; legacy data may
        be adopted there, then the check runs as usual). While it isn't
        adopted or doesn't match (stage 3c, the owner's "narrow blocked
        checks" decision on issue #12), the check is blocked: CheckBlocked
        naming the verdict and the adopt hint, before any git command,
        registry or GitHub request or write (no snapshot, build record,
        cache or notice). A console job is still recorded in its job
        history, with its log, as every job is.

        on_fetch: called with a repo's path right before its `git fetch`
        starts (from the check's worker threads; the console's signal
        scheduler, signals.py, learns which repos this check still covers)."""
        verdict = self.target_gate(action=False)
        if not verdict.matched:
            raise CheckBlocked(verdict)
        self.log("Checking repos" + (" (fetching from GitHub)" if fetch else "") + " ...")
        self.cancel.check()
        built_before = self.store.built()
        # What the check does, for a later refusal's message (and so callers
        # refresh after it): every fetch that started, recorded as it starts
        # (from check_all's workers) and given its outcome below; assumed
        # build records; the snapshot (check_all returned: saved).
        first = len(self._done)
        tried: dict = {}  # repo path -> its fetch's entry in _done
        outcomes: dict = {}  # repo path -> (outcome, error) of its fetch, as the fetch step recorded them

        def fetching(path: str) -> None:
            tried[path] = self._fetch_started(engine.repo_name(path))
            if on_fetch is not None:
                on_fetch(path)

        try:
            snap = engine.check_all(self.settings, self.docker, self.store, fetch=fetch, cancel=self.cancel,
                                    **({"on_fetch": fetching, "fetch_outcomes": outcomes} if fetch else {}))
        except BaseException:
            # Stopped part-way: the fetches that started keep their "outcome
            # unknown" entries; assumed records it wrote count too.
            self._note_assumed(built_before)
            raise
        if fetch:
            self._note_fetches(snap["repos"], tried, outcomes, first)
        self._note_assumed(built_before)
        self._note_change(CHECK, "saved the status snapshot")
        counts: dict = {}
        for r in snap["repos"]:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
            if r["state"] != engine.OK:
                self.log(f"  {r['name']}: {r['label']}" + (f" ({r['behind']} new)" if r["behind"] else ""))
        summary = ", ".join(f"{n} {engine.STATE_LABELS[s].lower()}" for s, n in sorted(counts.items(), key=lambda kv: engine.STATE_ORDER.index(kv[0])))
        self.log(f"Checked {len(snap['repos'])} repos: {summary or 'none found'}")
        for s in snap["skipped"]:
            self.log(f"  skipped {s['service']}: {s['reason']} ({s['context']})")
        self._log_images(snap)
        return snap

    def _note_fetches(self, rows: List[dict], tried: dict, outcomes: dict, first: int) -> None:
        """After a check's fetches (check, check_repos): what each remote
        reported, each fetch's outcome (fetch_error), and their entries in
        _done from first on."""
        for r in rows:
            if r.get("default_branch") and not r.get("error"):
                self._remote_defaults[r["path"]] = r["default_branch"]
            self._note_fetch(r["path"], *outcomes.get(r["path"], ("", "")))
        if tried:
            # The fetches' outcomes, in the rows' order: one entry for
            # those that succeeded, one per failed one (the fetch step's own
            # record, never the row's error, which a later git error replaces).
            ended = [r for r in rows if r["path"] in tried and r["path"] in outcomes]
            ok = [r["name"] for r in ended if outcomes[r["path"]][0] == engine.FETCHED]
            failed = [(CHECK, self._fetch_text(r["name"], engine.FETCH_FAILED)) for r in ended
                      if outcomes[r["path"]][0] == engine.FETCH_FAILED]
            with self._done_lock:
                unknown = [self._done[at] for p, at in tried.items() if p not in {r["path"] for r in ended}]
                self._done[first:] = [
                    *([(CHECK, f"fetched {self.settings.remote} for {', '.join(ok)}")] if ok else []),
                    *failed, *unknown,
                ]

    def check_repos(self, targets: Mapping[str, Optional[str]],
                    on_fetch: Optional[Callable[[str], None]] = None,
                    on_plan: Optional[Callable[[set], None]] = None) -> Optional[dict]:
        """A targeted check (stage 1a, the console's check-repos job): fetch
        and re-inspect only the repos at targets' paths (path -> the head
        SHA a change signal reported for the tracked branch, or None), and
        replace just their rows in the saved snapshot.

        The target gate first, as check() (not matched: CheckBlocked, before
        any git command or write). Then repos are discovered again: a path
        that isn't a managed repo is ignored (logged). A repo whose snapshot
        row already has the signalled SHA as remote_head, with no error on
        the row, is skipped (engine.signal_seen): nothing new to fetch.
        The rest are fetched and inspected as a full check does
        (engine.inspect_all: the same fetch step, per-common-dir fetch
        locks, assumed build records), and the same bookkeeping
        (_note_fetches). The snapshot's top-level fields (checked_at,
        started_at, images, skipped) and the other rows stay as they were:
        the dashboard's "Last check" is still the last full check's. No
        registry or GitHub request; nothing is built, pulled, merged or
        switched.

        on_plan: called with the paths that will be fetched, once decided.
        on_fetch: as check()'s.

        Returns None when no check was saved yet (nothing to replace rows
        in: the caller runs a full check), else a dict: "snapshot" (as
        saved), "rows" (the replaced rows), "started_at" (this check's
        start, for notify.notify_rows), "skipped" and "unknown" (paths)."""
        verdict = self.target_gate(action=False)
        if not verdict.matched:
            raise CheckBlocked(verdict)
        started = time.time()
        self.cancel.check()
        snap = self.store.snapshot()
        if not snap:
            return None
        previous = {r["path"]: r for r in snap.get("repos") or []}
        current = {r.path: r for r in self.repos(refresh=True)}
        todo: List[RepoInfo] = []
        skipped: List[str] = []
        unknown: List[str] = []
        for path in sorted(targets):
            sha = targets[path]
            if path not in current:
                unknown.append(path)
                self.log(f"  {path}: not a managed repo; ignored")
            elif engine.signal_seen(previous.get(path), sha):
                skipped.append(path)
                self.log(f"  {current[path].name}: already checked at {sha[:12]}; not fetched")
            else:
                todo.append(current[path])
        if on_plan is not None:
            on_plan({r.path for r in todo})
        result = {"snapshot": snap, "rows": [], "started_at": started, "skipped": skipped, "unknown": unknown}
        if not todo:
            self.log("Nothing new to check.")
            return result
        self.log(f"Checking {', '.join(r.name for r in todo)} (fetching from GitHub) ...")
        built_before = self.store.built()
        first = len(self._done)
        tried: dict = {}  # repo path -> its fetch's entry in _done
        outcomes: dict = {}  # repo path -> (outcome, error) of its fetch

        def fetching(path: str) -> None:
            tried[path] = self._fetch_started(engine.repo_name(path))
            if on_fetch is not None:
                on_fetch(path)

        try:
            statuses = engine.inspect_all(self.settings, todo, self.store, fetch=True, cancel=self.cancel,
                                          on_fetch=fetching, fetch_outcomes=outcomes)
        except BaseException:
            self._note_assumed(built_before)  # (as check)
            raise
        rows = [st.to_dict() for st in statuses]
        self._note_fetches(rows, tried, outcomes, first)
        self._note_assumed(built_before)
        replaced = {r["path"]: r for r in rows}
        snap["repos"] = [replaced.pop(r["path"], r) for r in snap.get("repos") or []] + list(replaced.values())
        snap["repos"].sort(key=lambda r: (engine.STATE_ORDER.index(r["state"]), r["name"].lower()))
        self.store.save_snapshot(snap)
        self._note_change(CHECK, "saved the status snapshot")
        for r in rows:
            self.log(f"  {r['name']}: {r['label']}" + (f" ({r['behind']} new)" if r["behind"] else ""))
        result["rows"] = rows
        return result

    def _note_assumed(self, built_before: dict) -> None:
        """Record the assumed build records a check wrote (see check)."""
        assumed = sorted(s for s, rec in self.store.built().items()
                         if rec.get("assumed") and rec != built_before.get(s))
        if assumed:
            self._note_change(CHECK, "recorded assumed builds for " + ", ".join(assumed))

    def _log_images(self, snap: dict) -> None:
        from . import images

        rows = snap.get("images") or []
        if snap.get("images_error"):
            self.log(snap["images_error"])
        if not rows:
            return
        counts: dict = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
            if r["state"] in (images.UPDATE, images.RESTART, images.ERROR):
                what = r["error"] or ""
                cl = r.get("changelog") or {}
                if cl.get("from") or cl.get("to"):
                    what = f"{cl.get('from') or '?'} -> {cl.get('to') or '?'}"
                self.log(f"  {r['ref']}: {r['label']}" + (f" ({what})" if what else ""))
        summary = ", ".join(
            f"{n} {images.STATE_LABELS[s].lower()}"
            for s, n in sorted(counts.items(), key=lambda kv: images.STATE_ORDER.index(kv[0]))
        )
        self.log(f"Checked {len(rows)} images: {summary}")

    # -- registry images ---------------------------------------------------------
    def find_image(self, ref: str) -> dict:
        """An image row of the last check, by image reference or service name."""
        rows = (self.store.snapshot() or {}).get("images") or []
        for key in ("ref", "services"):
            hits = [r for r in rows if (ref in r[key] if key == "services" else r[key] == ref)]
            if len(hits) == 1:
                return hits[0]
        raise ActionError(f"{ref!r} is not an image of a running service in the last check; run a check first")

    def pull_images(self, ref: str) -> bool:
        """docker compose pull, then recreate the services that run ref
        (only those: --no-deps), so they start on the image the tag points at now."""
        from . import images

        self.require_actions()
        self.target_gate(action=True)
        self.cancel.check()
        services = self.docker.compose_services()
        self._services = services
        running = self.docker.running()
        # Replicas as the action starts, also those in restart backoff: one
        # that gives up during the pull is still one to bring back.
        active_before = self.docker.active()
        group = images.discover(self.docker, services, running).get(ref)
        if not group:
            raise ActionError(f"no running service uses {ref} as its image now; run a check")
        names = group["services"]
        if self.settings.self_service in names:
            raise ActionError(f"{ref} runs this console ({self.settings.self_service}); update it by hand")
        held = sorted(p for p in group["pull_policy"] if p in ("never", "build"))
        if held:
            raise ActionError(f"{ref}: pull_policy {'/'.join(held)} in the compose file says not to pull it")
        # Stage 3d: what `up --no-deps` recreates afterwards, early and
        # read-only: a container that joined one of them (anywhere on the
        # daemon, one-offs included) refuses before anything is pulled.
        self._check_recreation(UP_NO_DEPS, names, {
            n: max(len(_replicas(group["containers"].get(n))), len(_replicas(active_before.get(n)))) for n in names})
        row = next((r for r in (self.store.snapshot() or {}).get("images") or [] if r.get("ref") == ref), None)
        expected = ((row or {}).get("remote") or {}).get("digest", "")
        # The containers compose recreates after the pull must be this selection's.
        self._verify_target(names)
        self.log(f"{ref}: pulling for {', '.join(names)}")
        # --policy always: a service's pull_policy missing/if_not_present
        # would otherwise skip a tag that is present locally, however old.
        # The binding, fresh, right before compose (stage 3c; last, review
        # round 6: _compose_action).
        code = self._compose_action(PULL, names, lambda: self.docker.pull(names, self.log, cancel=self.cancel),
                                    recheck=lambda: self.recheck_binding("pulling", then="pull again"))
        if code != 0:
            self.log(f"docker compose pull exited with {code}")
            return False
        self.cancel.check()
        # The compose file may have changed while the pull ran: `up` reads it
        # again, so it must still say ref for every one of these services.
        now = self.docker.compose_services()
        moved = [n for n in names if (now.get(n) or {}).get("image") != ref or (now.get(n) or {}).get("build")]
        if moved:
            raise ActionError(f"the compose file changed during the pull ({', '.join(moved)} no longer run {ref}); "
                              "run a check, then update")
        # Every replica, also one in restart backoff: --scale is what stays.
        active = self.docker.active()
        scales = {n: max(len(_replicas(group["containers"].get(n))), len(_replicas(active_before.get(n))),
                         len(_replicas(active.get(n)))) for n in names}
        # And what runs now: a container that joins these may have (re)started
        # during the pull (stage 3d: read again, before the snapshot write
        # below; Docker's guard checks once more right before up, and counts
        # the replicas then too).
        early = self._check_recreation(UP_NO_DEPS, names, scales)
        pulled = images.local_tag(self.docker, ref)
        if pulled is not None:
            # A pull asks the registry too: what it got is the newest answer,
            # also when the tag moved on since the check.
            self._note_pulled(ref, pulled)
            digest = (images.digests_for(pulled, ref) or [""])[0]
            if expected and digest and digest != expected:
                self.log(f"Note: {ref} changed on the registry since the check; pulled {digest[:19]}..., "
                         "not the image the changelog shown describes (newer, or rolled back)")
        before_ids = {n: set(self._container_ids([n], active_before)) for n in names}
        # Again right before up: containers may have been recreated meanwhile.
        self._verify_target(names)
        # And the binding, fresh, right before up: the selection may have
        # changed during the pull (stage 3c, review rounds 4 and 6).
        code = self._up_kept(names, lambda: self.docker.up_no_deps(
            names, self.log, cancel=self.cancel, scales={n: c for n, c in scales.items() if c}),
            "docker compose up --no-deps",
            lambda: self.recheck_binding("recreating the pulled services", then="pull again"), early)
        if code != 0:
            self.log(f"docker compose exited with {code}")
            return False
        self.cancel.check()
        # Every replica that ran before (or was restarting) must run again,
        # and each of these at least once. One read (review round 7 of 3d):
        # the image check and the restart detection below look at exactly
        # the containers it counted, a one-shot's that completed included.
        after = self.after_up(must_run=names)
        if after.note:
            self.log(after.note)
        if after.short:
            return False
        running = after.running or {}
        counted = {n: [*(running.get(n) or []), *(after.completed.get(n) or [])] for n in names}
        missing = [n for n in names if not counted[n]]
        if missing:  # (short above already; nothing below may pass a service it found no container of)
            self.log(f"Not running after the restart: {', '.join(missing)}; "
                     f"check `docker compose logs {' '.join(missing)}`")
            return False
        pinned = images.pinned_digest(ref)
        verified = pulled is not None or bool(pinned)
        if verified:
            # The images of exactly the containers counted: from that read,
            # or by the IDs it gave (review round 10 of 3d): a container
            # removed since, its name maybe another's, isn't verified.
            # Per service, from its own entries (round 12).
            on, lost = self.counted_images(after, names)
            if lost:
                self.log(f"After the restart, can't check which image {', '.join(lost)} ran: "
                         "the container counted is gone (removed or replaced since); not verified")
                return False
            if pulled is not None:
                behind = sorted({n for n in names for i in on[n].values() if i != pulled["id"]})
            else:
                # Pinned by digest: what runs must carry that digest (the
                # compose file may have changed again just before up).
                details = {d["id"]: d for d in self.docker.image_details(
                    sorted({i for n in names for i in on[n].values() if i}))}
                behind = sorted({n for n in names for i in on[n].values()
                                 if pinned not in images.digests_for(details.get(i or ""), ref)})
                pulled = {"id": pinned}
            if behind:
                # Compose starts what the tag names when it creates the
                # containers; there is no pinning it to an image ID. Another
                # client retagging meanwhile shows up here.
                self.log(f"After the restart, {', '.join(behind)} run(s) another image than the one pulled "
                         f"({pulled['id'][:19]}...): an older one, or the tag was moved meanwhile")
                return False
        # A one-shot that only completed (nothing of it runs) ran on the
        # pulled image (checked above): it isn't "left running", whatever
        # its ID.
        done = [n for n in names if after.completed.get(n) and not running.get(n)]
        # up recreates only what changed: a service already on the pulled
        # image (or all of them, when the pull got what ran) stays as it is.
        # (The IDs the one read gave.)
        ids = {n: {cid for _c, cid, _i in after.entries.get(n) or ()} - {""} for n in names}
        restarted = [n for n in names if n not in done and (not before_ids[n] or ids[n] - before_ids[n])]
        kept = [n for n in names if n not in restarted and n not in done]
        if not restarted and not done:
            self.log(f"{ref}: the pull got the image that already runs; nothing to restart ({', '.join(names)})")
            return True
        parts = [f"Pulled and restarted: {', '.join(restarted)}"] if restarted else [f"{ref}: pulled"]
        if done:
            parts.append(f"{', '.join(done)} ran to completion "
                         + ("on the pulled image" if verified else "after the pull (its image couldn't be checked)"))
        if kept:
            parts.append(f"already on it, left running: {', '.join(kept)}")
        self.log("; ".join(parts))
        return True

    def _container_ids(self, names: List[str], running: dict) -> List[str]:
        info = self.docker.container_info([c for n in names for c in running.get(n) or []])
        return [i.get("id", "") for i in info.values() if i.get("id")]

    def _note_pulled(self, ref: str, pulled: dict) -> None:
        """Record what a pull got as the registry's latest answer for ref."""
        from . import images

        snap = self.store.snapshot()
        if not snap:
            return
        digest = (images.digests_for(pulled, ref) or [""])[0]
        if not digest:
            return
        for row in snap.get("images") or []:
            if row.get("ref") == ref:
                remote = row.get("remote") or {}
                want = remote.get("platform") or {}
                mine = images._platform_of(pulled)
                if want.get("architecture") and mine.get("architecture") and not images._same_platform(want, mine):
                    # The labels pulled are the daemon's platform's; the row
                    # describes another (an emulated container's). Same image:
                    # those stand; a moved tag: unknown until the next check.
                    if remote.get("digest") != digest:
                        row["remote"] = {"digest": digest, "platform": want}
                else:
                    meta = images.image_meta(pulled)
                    meta.pop("id", None)
                    row["remote"] = {"digest": digest, **meta, "platform": want or mine}
                row["remote_checked_at"] = int(time.time())
                if row.get("state") == images.ERROR:
                    row["error"] = ""  # the registry answered the pull
        self._note_change(RECORD, f"saved what the pull of {ref} got to the status snapshot")
        self.store.save_snapshot(snap)

    def refresh_images(self) -> None:
        """Re-read what the image services run (no registry requests) and
        save it to the snapshot, as after a pull. The target compared fresh
        first (refresh_gate)."""
        from . import notify

        if not self.refresh_gate():
            return  # not matched (now, or a recheck since): blocked, no repo or image read, nothing saved
        snap = self.store.snapshot()
        if not snap:
            self.check(fetch=False)
            return
        rows, error = engine.check_images(self.settings, self.docker, self.store, remote=False, cancel=self.cancel)
        self.cancel.check()
        old_paths = {r["path"] for r in snap.get("images") or []}
        snap["images"], snap["images_error"] = rows, error
        self.store.save_snapshot(snap)
        notify.forget_resolved(self.store, snap, old_paths | {r["path"] for r in rows}, cancel=self.cancel)

    # -- building -------------------------------------------------------------
    def _check_dependencies(self, repo: RepoInfo, names: Sequence[str]) -> set:
        """`up --build` also builds what names depend on: refuse what it shouldn't touch.

        Walks depends_on and service build contexts. Refused: this console
        (it must never be rebuilt in place), remote build contexts, other
        checkouts (they haven't passed this repo's checks) and same-repo
        services that build from files outside the checkout. Reads the
        compose config fresh, so a just-merged compose change counts.
        """
        services = self.docker.compose_services()
        self._services = services

        def edges(svc: str) -> List[str]:
            entry = services.get(svc, {})
            return list(entry.get("depends_on", [])) + list((entry.get("build") or {}).get("service_contexts", []))

        seen: set = set()
        stack = list(names)
        while stack:
            for dep in edges(stack.pop()):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        refused = []
        self._dep_inputs = {}
        for dep in sorted(seen):
            self.cancel.check()
            entry = services.get(dep, {})
            if dep == self.settings.self_service and self.settings.in_container:
                refused.append(f"{dep} (this console; rebuild it on its own)")
                continue
            if dep in names:
                continue  # selected: validated by the caller
            if entry.get("remote_build"):
                refused.append(f"{dep} (remote build context)")
                continue
            build = entry.get("build")
            if not build:
                continue  # image-only: compose just starts it
            try:
                top = Git.toplevel(build["context"], cancel=self.cancel)
            except NotACheckout as exc:
                # Stage 4a: why git won't read it (missing, unreadable, not
                # Git, owned by another user), not just where it is.
                refused.append(f"{dep} ({build['context']} {exc.reason})")
                continue
            if os.path.realpath(top) != os.path.realpath(repo.path):
                refused.append(f"{dep} ({build['context']})")
                continue
            dep_paths, external, dep_ignores = engine._service_paths(
                top, build["context"], build["dockerfile"], build.get("extra_contexts", ())
            )
            external += build.get("remote_contexts", [])
            if external:
                refused.append(f"{dep} (builds from {', '.join(external)})")
            else:
                # Compose rebuilds it too: its inputs are watched during the build.
                self._dep_inputs[dep] = (dep_paths, dep_ignores)
                self._dep_secrets[dep] = list(build.get("secret_files", []))
        if refused:
            raise ActionError(
                f"{repo.name}: building {', '.join(names)} would also build dependencies it can't vouch for: "
                + ", ".join(refused) + "; build those first, or by hand"
            )
        return seen

    def _record_started(
        self, repo: RepoInfo, names: Sequence[str], head: str, moved: Sequence[str], config_moved: bool,
        started: float = 0.0, *, after: AfterUp, lost: List[str], mixed: List[str],
    ) -> None:
        """Build records for dependencies that were stopped and that compose
        built and started along: like any other, changed-during-build if
        their inputs moved. One the read counted nothing of (not running, and
        no one-shot container of it counted as completed) gets its record
        from before back: nothing runs that it vouches for.
        after: the build's one read of what runs (after_up; review round 7
        of 3d); the same rule as the selected services' (verified_images;
        review rounds 10, 12 and 13): every counted container of it,
        running and completed, verified by the ID that read gave; one gone
        since adds it to lost, counted containers on different images to
        mixed (its marker stands, the build fails)."""
        if not names:
            return
        git = Git(repo.path, cancel=self.cancel)
        if after.running is None:
            return  # can't see what runs: the incomplete markers stand (rebuild to clear)
        running = after.running
        counted = [n for n in names if _replicas(running.get(n)) or after.completed.get(n)]
        try:
            image_of, unverified, differing, unreadable = self.verified_images(after, counted)
        except DockerError:
            image_of, unverified, differing, unreadable = None, [], [], []  # can't inspect: their markers stand
        build = self.docker.build_services(self._services)
        for name in names:
            container = name in counted
            image = ""
            if container:
                if image_of is None or name in unreadable:
                    continue  # its incomplete marker stands
                if name in unverified:
                    lost.append(name)
                    continue  # (so does it here)
                if name in differing:
                    mixed.append(name)
                    continue  # (and here)
                image = image_of.get(name, "")
            if name not in build:
                self.store.set_builds({name: self._prior_records.get(name)})
                continue
            paths, _, config, ignores, secrets = engine._build_inputs(repo.path, name, build)
            # All its inputs, those of services it builds FROM included: a
            # base edited during the build may be in this image or not.
            touched = started and (
                (git.newest_input_time(paths, ignores) or 0) > started or _changed_after(secrets, started)
            )
            if not image:
                if container or name in moved or config_moved or touched:
                    continue  # running but not inspectable, or built unreliably: the marker stands
                self.store.set_builds({name: self._prior_records.get(name)})  # not running: nothing to vouch for
                continue
            tree = (engine.CHANGED_DURING_BUILD if (name in moved or config_moved or touched)
                    else git.tree_fingerprint(paths, ignores))
            self.store.record_build(name, repo.path, head, tree=tree, image=image, config=config,
                                    modes=git.mode_fingerprint(paths))

    def _check_unchanged_config(self, repo: RepoInfo, names: Sequence[str]) -> None:
        """The compose config just read (by _check_dependencies) must still
        describe the selected services as checked: the shared compose file
        can change meanwhile, and compose builds what it says now."""
        build = self.docker.build_services(self._services)
        changed = []
        for svc in repo.services:
            if svc.name not in names:
                continue
            if svc.name not in build:
                changed.append(f"{svc.name} (no longer built from a local checkout)")
                continue
            paths, external, config, ignores, _ = engine._build_inputs(repo.path, svc.name, build)
            # The ignore files too: one created since (Dockerfile.dockerignore)
            # changes what docker sends, and what to fingerprint.
            if (build[svc.name]["context"], paths, external, config, ignores) != (
                svc.context, svc.paths, svc.external, svc.config_hash, svc.ignores
            ):
                changed.append(svc.name)
        if changed:
            raise ActionError(
                f"{repo.name}: the compose configuration changed since the check ({', '.join(changed)}); "
                "run a new check, then build"
            )

    def _config_changed(self, before: str) -> bool:
        """Whether compose's resolved build settings differ from `before` (the
        snapshot validated for this build): compose may have built with other
        settings. Unreadable now counts as changed."""
        try:
            now = self.docker.config_snapshot()
        except Exception:  # noqa: BLE001 - can't tell: assume the worst
            self.log("Couldn't read the compose configuration after the build; it will show as needing a rebuild")
            return True
        if now != before:
            self.log("The compose configuration changed during the build")
            return True
        return False

    def _record(
        self, repo: RepoInfo, names: Sequence[str], head: str, before: dict, started: float = 0.0,
        along: Sequence[str] = (), config_moved: bool = False, *, after: AfterUp, lost: List[str],
        mixed: List[str],
    ) -> List[str]:
        """Save what was built. before holds each service's fingerprint from
        before the build: if the tree changed while docker read it, the image
        matches neither state, so the record is made never to match.
        after: the build's one read of what runs (after_up; review round 7
        of 3d): a service's counted containers (running, and the one-shot
        ones it counted as completed) give the image recorded (none
        counted: the discovered container, as before). Each counted
        container's image is the one that read gave, else read by the ID it
        gave, never by name (counted_images; review round 10), and every
        one of them is verified (round 12; verified_images): one gone since
        adds the service to lost, counted containers on different images
        to mixed; either way unrecorded (its marker stands; the build
        fails). Only called when that read can be trusted (after.running
        isn't None; review round 13: otherwise _build records nothing)."""
        git = Git(repo.path, cancel=self.cancel)
        svcs = [s for s in repo.services if s.name in names]
        # A pulled compose change can rename containers: what runs now.
        running = after.running or {}
        now = {s: [*running.get(s, []), *after.completed.get(s, [])] for s in {*running, *after.completed}}
        moved: List[str] = []  # services whose inputs changed during the build
        counted = {s.name for s in svcs if now.get(s.name)}
        # Not counted by a read that succeeded (the build fails: missing):
        # the discovered container, by name, as before.
        uncounted = {s.name: s.container for s in svcs if s.name not in counted}
        by_name = self.docker.images(list(uncounted.values()))
        image_of = {n: by_name[c][0] for n, c in uncounted.items() if c in by_name}
        unverified: Sequence[str] = ()
        differing: Sequence[str] = ()
        try:
            read, unverified, differing, _unreadable = self.verified_images(after, sorted(counted))
            image_of.update(read)  # (an unreadable one: no image, as when the whole read failed)
        except DockerError:
            pass  # can't inspect: no image, as when docker.images() reads none
        for s in svcs:
            image = image_of.get(s.name, "")
            tree, modes = git.tree_fingerprint(s.paths, s.ignores), git.mode_fingerprint(s.paths)
            touched = started and (git.newest_input_time(s.paths, s.ignores) or 0) > started
            for secret in s.secret_files:  # outside the checkout, but inputs too
                try:
                    st = os.stat(secret)
                    touched = touched or (started and max(st.st_mtime, st.st_ctime) > started)
                except OSError:
                    touched = True  # gone during the build
            if (tree, modes) != before.get(s.name) or touched or config_moved:
                # Same fingerprints but touched: edited and put back (an undo)
                # while docker read it, so the image may hold the other version.
                self.log(f"{s.name}: files changed during the build; it will show as needing a rebuild")
                tree = engine.CHANGED_DURING_BUILD
                moved.append(s.name)
            if s.name in unverified:
                lost.append(s.name)
                continue  # its incomplete marker stands
            if s.name in differing:
                mixed.append(s.name)
                continue  # (so does this one's)
            if s.name in along and (not image or image == s.image_id):
                # A dependency compose built (say, for a service: context) but
                # didn't recreate: its container still runs the old image, so
                # its record from before the build stands.
                self.store.set_builds({s.name: self._prior_records.get(s.name)})
                continue
            self.store.record_build(s.name, repo.path, head, tree=tree, image=image, config=s.config_hash, modes=modes)
        return moved

    def build(
        self, repo: RepoInfo, services: Optional[Sequence[str]] = None, require_clean: bool = False,
        expect_head: str = "",
    ) -> bool:
        """docker compose up -d --build for the repo's running services (or a subset).

        require_clean: part of an automatic update or switch, which only ever
        deploys committed code; a manual rebuild may include local edits.

        Under the repo's checkout lock (stage 3d; checkout_lock), taken
        before anything else reads or builds from it."""
        self.require_actions()
        self.target_gate(action=True)
        with self.checkout_lock(repo):
            return self._build(repo, services, require_clean, expect_head)

    def _build(self, repo: RepoInfo, services: Optional[Sequence[str]], require_clean: bool,
               expect_head: str) -> bool:
        """build(), its checkout lock held."""
        names = list(services) if services is not None else [s.name for s in repo.services]
        unknown = set(names) - {s.name for s in repo.services}
        if unknown:
            raise ActionError(f"not running services of {repo.name}: {', '.join(sorted(unknown))}")
        if not names:
            self.log(f"{repo.name}: nothing to build")
            return True
        self.cancel.check()
        external = [f"{s.name}: {', '.join(s.external)}" for s in repo.services if s.name in names and s.external]
        if external:
            raise ActionError(f"{repo.name}: builds from files outside the checkout ({'; '.join(external)})")
        git = Git(repo.path, cancel=self.cancel)
        own = [n for n in names if n == self.settings.self_service and self.settings.in_container]
        others = [n for n in names if n not in own]
        if others:
            # Only what compose runs here; the console's own build is checked by its helper.
            deps = self._check_dependencies(repo, others)
            # Running dependencies compose rebuilds along too: theirs as well.
            self._check_unchanged_config(repo, [*others, *[s.name for s in repo.services if s.name in deps]])
            # What was just validated, as compose resolved it: compared again
            # after the build (see _config_changed).
            config_before = self.docker.config_snapshot(self._services)
        else:
            deps = set()
        # The watch starts before HEAD is read: a switch from here on rewrites
        # files after `started`, so it counts as a change during the build.
        started = time.time()
        head = git.rev("HEAD") or ""
        if expect_head and head != expect_head:
            # A handed-off automatic build: only the commit that was approved.
            raise ActionError(
                f"{repo.name}: the checkout moved to {head[:10] or 'an unreadable commit'} since "
                f"{expect_head[:10]} was approved; not building automatically"
            )
        dirty = git.changes()[0] > 0
        if dirty and require_clean:
            # Clean when the update was checked: edited since (an editor, a
            # script). Refused rather than deployed unseen.
            raise ActionError(
                f"{repo.name}: tracked files changed since the check; not building automatically. "
                "Review them, then rebuild by hand"
            )
        if not others:
            self._dep_inputs = {}
        running = {s.name for s in repo.services}
        # Running dependencies compose rebuilds along get a build record like
        # the selected services (so a change during the build keeps them
        # stale); the others are only watched for the job's result.
        rebuilt_along = [d for d in self._dep_inputs if d in running and d not in others and d not in own]
        # Stopped ones compose builds and starts: marked too, recorded once running.
        started_along = [d for d in self._dep_inputs if d not in running and d not in others and d not in own]
        deps_before = {
            d: (git.tree_fingerprint(p, ign), git.mode_fingerprint(p))
            for d, (p, ign) in self._dep_inputs.items() if d not in others and d not in running
        }
        before = {
            s.name: (git.tree_fingerprint(s.paths, s.ignores), git.mode_fingerprint(s.paths))
            for s in repo.services if s.name in others or s.name in rebuilt_along
        }
        ok = True
        if others:
            self.log(f"Building {repo.name}: {', '.join(others)} at {head[:10]}" + (" with uncommitted changes" if dirty else ""))
            # BuildKit keeps secret contents out of its cache keys: a step using
            # a changed secret would be reused from cache, so those services
            # are built without the cache first.
            services = self._services or {}
            # Including dependencies compose builds along (depends_on, service: contexts).
            def uses_secrets(n: str) -> bool:
                build = (services.get(n) or {}).get("build") or {}
                return bool(build.get("secret_files") or build.get("secret_envs"))

            with_secrets = sorted(n for n in set(others) | deps if uses_secrets(n))
            if with_secrets and any(n in deps for n in with_secrets):
                # A dependency's secret-derived layers flow into the selected
                # services' builds, whose own cache keys don't see the change.
                with_secrets = sorted(set(with_secrets) | set(others))
            code = 0
            # Last read-only step: the containers compose may build or
            # recreate (these, and dependencies it starts along) must be the
            # selection's. Before the markers below, so a refusal writes nothing.
            self._verify_target([*others, *deps])
            # Stage 3d, also read-only and before the markers: a container
            # that joined one `up --build` may recreate (these and what it
            # starts along) refuses with nothing written. Docker's guard
            # checks again right before `up`, from a fresh read, and counts
            # the replicas to keep (--scale) there.
            early = self._check_recreation(UP_BUILD, others)
            # The binding again, fresh, is checked right before each compose
            # command below (stage 3c; there, after the markers, the last git
            # checks and Docker's own label checks: review round 6), so a
            # selection change made meanwhile is caught as late as it can be.

            def recheck() -> None:
                self.recheck_binding("building")

            # Until _record replaces them, the services compose may recreate
            # count as needing a rebuild: a build that fails or is cancelled
            # part-way may already have restarted containers with images
            # nobody verified. One write for all, done before the last check.
            marked = [*others, *rebuilt_along, *started_along]
            self._prior_records = {n: self.store.built().get(n) for n in marked}
            incomplete = {"repo": repo.path, "sha": head, "at": int(time.time()), "assumed": False,
                          "tree": INCOMPLETE, "image": "", "config": "", "modes": ""}
            ups_before = sum(1 for kind, _ in self._done if kind == UP)
            records = f"the build records of {', '.join(marked)}"
            # From the marker write on, every exception (a refusal below, a
            # cancel or interrupt in the last git checks or before compose's
            # process exists) puts the records back unless `up` started.
            # Recorded first: a refusal after it names the write.
            marking = self._note_change(RECORD, f"marked {records} as incomplete")
            try:
                self.store.set_builds({n: dict(incomplete) for n in marked})
                # Everything compose reads: the selected services, and every
                # dependency at the inputs found for this build (not discovery's).
                selected_paths = [p for s in repo.services if s.name in others for p in s.paths]
                selected_paths += [p for dp, _ in self._dep_inputs.values() for p in dp]
                if (require_clean or expect_head) and (git.rev("HEAD") or "") != head:
                    # Re-checked last, with the edits below: a clean switch since
                    # HEAD was read would otherwise build another commit.
                    raise ActionError(
                        f"{repo.name}: the checkout moved off {head[:10]} while the build was prepared; "
                        "not building automatically"
                    )
                if require_clean and (git.changes()[0] or git.raw_changed_after(selected_paths, 0.0)):
                    # Re-checked last, right before docker reads the files:
                    # edits made since the update's check were never vetted.
                    raise ActionError(
                        f"{repo.name}: tracked files changed since the check; not building automatically. "
                        "Review them, then rebuild by hand"
                    )
                if with_secrets:
                    code = self._compose_action(BUILD, with_secrets, lambda: self.docker.build_no_cache(
                        with_secrets, self.log, cancel=self.cancel), recheck=recheck)
                if code == 0:
                    # Again after the no-cache build (it can take minutes),
                    # right before `up` (review rounds 4 and 6).
                    # Every replica kept (stage 3d: --scale, shared with pull).
                    code = self._up_kept(others, lambda: self.docker.up_build(others, self.log, cancel=self.cancel),
                                         "docker compose up --build", recheck, early)
            except BaseException as exc:
                # `up` never started: a refusal of the last git checks above,
                # a cancel or interrupt there (git.rev, git.changes), Docker's
                # last-line refusal (a mismatch, or a read its check couldn't
                # make), the binding's re-check before a compose command (the
                # markers were written by then: put back here), or a cancel
                # before or during the check, after it but
                # before compose's process started, or during the no-cache
                # build. No container was
                # recreated (`build` alone recreates none): the records stand
                # as they were. Once `up` started, the markers stay: its UP
                # entry is in _done from the moment its process exists
                # (_compose_action), even if an interrupt lands right after
                # compose returned.
                if sum(1 for kind, _ in self._done if kind == UP) == ups_before:
                    self.store.set_builds(self._prior_records)
                    self._note_outcome(marking, f"marked {records} as incomplete, then put them back "
                                                "(`docker compose up` never started)")
                    if isinstance(exc, TargetRefusal):
                        # Raised before the records were put back: says so now.
                        raise self._refusal(exc.reason) from None
                raise
            if code == 0:
                # One read of what runs after `up` (review round 7 of 3d):
                # the records below and the replica check use the same
                # containers. (A cancel here leaves the markers, as the
                # entry says: `up` has run.) Each service built and
                # restarted must run at least once, as after a pull (review
                # round 11 of 3d): one that exited between discovery and
                # the late check had no replica to keep, and one that `up`
                # started and that exited at once would otherwise pass. A
                # one-shot that completed during the `up` counts (after_up).
                # Dependencies compose builds or starts along aren't held
                # to it (as before: only watched, and recorded).
                after = self.after_up(must_run=others)
                # Services whose counted container is gone when its image is
                # read by ID (review round 10 of 3d), and those whose counted
                # containers run different images (round 12): not recorded,
                # the build fails.
                lost: List[str] = []
                mixed: List[str] = []
                moved: List[str] = []
                if after.running is None:
                    # The read failed, or two services counted one container
                    # (review round 13 of 3d): nothing it says can be
                    # trusted, so no service of the build is recorded (by a
                    # container name, the wrong container's image could
                    # replace a marker). Every marker stands: the next update
                    # rebuilds. after.short names them all: the build fails
                    # with after.note.
                    self._note_outcome(marking, f"marked {records} as incomplete, and left them so: what runs "
                                                "after the build can't be verified")
                    ok = False
                else:
                    # (Otherwise the markers stay, as the entry says.)
                    self._note_outcome(marking, f"marked {records} as incomplete, then started updating them "
                                                "after the build")
                    config_moved = self._config_changed(config_before)
                    moved = self._record(
                        repo, [*others, *rebuilt_along], head, before, started, along=rebuilt_along,
                        config_moved=config_moved, after=after, lost=lost, mixed=mixed,
                    )
                    for dep, (p, ign) in self._dep_inputs.items():
                        if dep in deps_before and (
                            (git.tree_fingerprint(p, ign), git.mode_fingerprint(p)) != deps_before[dep]
                            or (git.newest_input_time(p, ign) or 0) > started
                            or _changed_after(self._dep_secrets.get(dep, []), started)
                        ):
                            moved.append(dep)  # rebuilt along as a dependency
                    self._record_started(repo, started_along, head, moved, config_moved, started, after=after,
                                         lost=lost, mixed=mixed)
                    self._note_outcome(marking, f"marked {records} as incomplete, then updated them after the "
                                                "build")
                # A one-shot that only completed (nothing of it runs) wasn't
                # "restarted": it ran to completion.
                done = [n for n in others if after.completed.get(n) and not (after.running or {}).get(n)
                        and n not in lost and n not in mixed]
                # One the read found nothing of (running or completed) wasn't
                # restarted: short below, the build fails (review round 11).
                missing = [n for n in others if after.running is not None and not (after.running.get(n)
                                                                                    or after.completed.get(n))]
                # A read that can't be trusted shows nothing restarted.
                restarted = [n for n in others if after.running is not None
                             and n not in done and n not in lost and n not in mixed and n not in missing]
                self.log("; ".join([*([f"Built and restarted: {', '.join(restarted)}"] if restarted else ["Built"]),
                                    *([f"{', '.join(done)} ran to completion after the build"] if done else [])]))
                if lost:
                    self.log(f"After the restart, can't check which image {', '.join(sorted(set(lost)))} ran: "
                             "the container counted is gone (removed or replaced since); not verified, "
                             "left marked incomplete")
                    ok = False
                if mixed:
                    self.log(f"After the restart, the containers of {', '.join(sorted(set(mixed)))} run different "
                             "images; can't tell which one the build made: not recorded, left marked incomplete")
                    ok = False
                # Every replica that ran (or restarted, or was paused) before
                # `up` runs again (stage 3d, as after a pull): otherwise the
                # build failed, naming them.
                if after.note:
                    self.log(after.note)
                if after.short:
                    ok = False
                unnoted = [n for n in missing if n not in after.short]
                if unnoted:  # (short above already; nothing may pass a service it found no container of)
                    self.log(f"Not running after the restart: {', '.join(unnoted)}; "
                             f"check `docker compose logs {' '.join(unnoted)}`")
                    ok = False
                if require_clean and moved:
                    # Can't be undone (the containers are restarted), but an
                    # automatic update must not report success for it.
                    self.log(
                        f"Files changed while docker read them ({', '.join(moved)}); the running image may "
                        "include uncommitted edits. Review the checkout, then rebuild by hand"
                    )
                    ok = False
            else:
                self.log(f"docker compose exited with {code}")
                ok = False
        if own and ok:
            self.cancel.check()
            if self.defer_self_update:
                self._pending_self_update = (repo, require_clean, head)
                self._pending_steps = self._current_steps()  # what its hand-off's refusal describes
                self.log("The console's own rebuild is handed off once the other repos are done.")
            else:
                ok = self._self_update(repo, require_clean, head)
        return ok

    def refresh_snapshot(self, paths=None) -> None:
        """Re-inspect repos after an action (console or CLI) and save their
        rows to the dashboard snapshot, so it shows the result. paths None:
        every repo, those shown before included (one that left management
        meanwhile loses its row). The target compared fresh first
        (refresh_gate)."""
        from . import notify

        if not self.refresh_gate():
            return  # not matched (now, or a recheck since): blocked, no repo or image read, nothing saved
        snap = self.store.snapshot()
        if not snap:
            self.check(fetch=False)
            return
        built = self.store.built()
        found = set()
        previous = {r["path"]: r for r in snap["repos"]}
        current = self.repos(refresh=True)
        if paths is None:
            paths = set(previous) | {r.path for r in current}
        for repo in current:
            found.add(repo.path)
            if repo.path in paths:
                # A fetch failure from the last check stays until a fetch succeeds.
                old_error = (previous.get(repo.path) or {}).get("error") or ""
                unresolved = old_error.startswith("fetch failed") and not self.fetched_ok(repo.path)
                if self.fetch_error(repo.path):
                    old_error, unresolved = self.fetch_error(repo.path), True  # this action's fetch failed
                st, _ = engine.inspect_repo(
                    self.settings, repo, built, fetch=False, cancel=self.cancel,
                    # A new job's Ops hasn't fetched: use what the last check heard.
                    remote_default=self.remote_default(repo.path) or (previous.get(repo.path) or {}).get("remote_default"),
                    fetch_error=old_error if unresolved else "",
                )
                self.cancel.check()
                row = st.to_dict()
                if repo.path in previous:
                    snap["repos"] = [row if r["path"] == repo.path else r for r in snap["repos"]]
                else:
                    snap["repos"].append(row)
        # An action can take a repo out of management (its services moved or
        # stopped): drop its row rather than keep stale actions on it.
        snap["repos"] = [r for r in snap["repos"] if r["path"] not in paths or r["path"] in found]
        snap["repos"].sort(key=lambda r: (engine.STATE_ORDER.index(r["state"]), r["name"].lower()))
        self.store.save_snapshot(snap)
        # What an action resolved is no longer "announced": a relapse to the
        # same state before the next scheduled check is news again.
        notify.forget_resolved(self.store, snap, paths, cancel=self.cancel)
        # `up --build` can recreate image-only services it depends on: their
        # rows are re-read too (no registry requests).
        if snap.get("images") is not None:
            self.refresh_images()  # (refresh_gate: compared above already)

    def _self_update(self, repo: RepoInfo, require_clean: bool = False, approved: str = "") -> bool:
        """Rebuild this console from a helper container that outlives it.
        require_clean carries an automatic action's rule over to the helper,
        which builds later: it refuses edits made in the meantime.

        Called with the repo's checkout lock held (stage 3d): by build(),
        or by run_deferred_self_update for update all's deferred hand-off,
        which takes it (held by another process: the hand-off is refused,
        CheckoutBusy). The order of the two locks: this process holds the
        run lock, then the checkout lock; it launches the helper, then lets
        go of the checkout lock (when the build or the deferred hand-off
        returns) and of the run lock (when its CLI command or console job
        ends). The helper (`controllerd build --wait-lock=SELF_UPDATE_WAIT`)
        takes the run lock first, waiting for it, then the checkout lock,
        waiting at most what is left of the same SELF_UPDATE_WAIT; so the
        console never holds the checkout lock when its helper needs it."""
        self.require_actions()
        self.target_gate(action=True)
        image = self.docker.own_image()
        self.cancel.check()
        if not image:
            self.log("Cannot find this container's image; rebuild the console from the host: /opt/controllerd/build.sh")
            return False
        # The helper builds under the same settings (passed to it by name
        # below) and checks again before its compose up; refused here,
        # nothing is launched or written.
        self._verify_target(self._closure([self.settings.self_service]))
        # The binding again, fresh (a merge or switch this action made may
        # have changed the selection since its gate): before the probe,
        # the log or the launch.
        # (What the message says was done: this repo's steps, its other
        # services' `up --build` included; review round 7.)
        self.recheck_binding("handing off the console's rebuild", repo=repo.name, helper=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        # Unique: a retry within the same second must not inherit the
        # called-off marker (or the log) of the launch before it.
        suffix = os.urandom(3).hex()
        name = f"{HELPER_PREFIX}{stamp}-{suffix}"
        # Compose interpolates ${NAME} from its environment: the helper's
        # Compose must get what the console's does, or a self-update builds otherwise.
        env_args = self._helper_env_args()
        self._verify_helper_env(image, env_args, name)
        # (Once more after the probe, a container run of up to PROBE_TIMEOUT:
        # right before the launch, below; review rounds 4 and 6.)
        logs = self.store.logs  # the data directory as checked (resolved once)
        # Creating the log and pruning the old ones go through one descriptor
        # of logs/ (opened without following a link, checked as every entry):
        # a logs/ replaced by a link since the startup check refuses here,
        # before anything is removed or created anywhere.
        try:
            logs_fd = self.store.open_logs()
        except OSError as exc:  # StorageError included: a link, not ours, ...
            self.log(f"Cannot use the data directory's logs/ ({exc}); not launching the self-update")
            return False
        try:
            return self._hand_off(repo, require_clean, approved, image, name, env_args, stamp, suffix,
                                  logs, logs_fd)
        finally:
            os.close(logs_fd)

    def _hand_off(self, repo: RepoInfo, require_clean: bool, approved: str, image: str, name: str,
                  env_args: List[str], stamp: str, suffix: str, logs: str, logs_fd: int) -> bool:
        """_self_update's last steps, with logs/ open (logs_fd, closed by the
        caller): the helper's log, the last re-check, the launch, then the
        pruning of the old logs. Nothing is removed before the launch is
        attempted (review round 8): a refused or cancelled hand-off leaves
        every old log as it was (its own new log goes again)."""
        logfile = f"{logs}/self-update-{stamp}-{suffix}.log"
        # The commit the automatic action validated (passed in: by now, say
        # after update-all built the other repos, HEAD may have moved).
        expected = (approved or Git(repo.path, cancel=self.cancel).rev("HEAD") or "") if require_clean else ""
        if require_clean:
            now = Git(repo.path, cancel=self.cancel).rev("HEAD") or ""
            if not expected or now != expected:
                self.log(f"{repo.name}: the checkout moved since {expected[:10]} was checked; not handing off the rebuild")
                return False
        # The console creates the helper's log first, empty, 0600 and
        # exclusively (never through a link), in the logs/ it opened.
        # The helper's shell then reopens it by path with `>`
        # (HELPER_SCRIPT, which follows a link and is pinned by the
        # helper contract): someone who can already write the data
        # directory (0700, this user's) could swap it in between. That
        # residual window is documented (docs/data-directory.md).
        try:
            self.store.create_log(os.path.basename(logfile), dir_fd=logs_fd)
        except FileExistsError:
            self.log(f"{logfile} already exists (a file or a link left there); not launching the self-update. "
                     "Remove it and try again")
            return False
        except OSError as exc:
            self.log(f"Cannot create the helper's log {logfile} ({exc}); not launching the self-update")
            return False
        args = [
            *helper_container_args(name, image, env_args, logfile, volumes=HELPER_VOLUMES),
            "controllerd", "build", f"--services={self.settings.self_service}", f"--helper={name}",
            f"--wait-lock={SELF_UPDATE_WAIT}",
            # An automatic update approved this commit: the helper builds it
            # only if the checkout is still there (and clean) when it runs.
            *(["--require-clean", f"--expect-head={expected}"] if require_clean else []), "--", repo.path,
        ]
        # Last point to back out: once started, the helper outlives this job.
        # The binding again, fresh, as the last step before the launch
        # (review round 6: after the probe, the log and the git reads): by
        # Docker right before it spawns `docker run`, after the command's log
        # line, a write that can block (Docker.before_start, review round 9);
        # with a Docker that doesn't call it (a test's fake), right before
        # run_detached. checked: it passed, so the launch is attempted.
        checked: List[bool] = []

        def recheck() -> None:
            self.recheck_binding("handing off the console's rebuild", repo=repo.name, helper=True)
            checked.append(True)

        hooked = getattr(type(self.docker), "DETACHED_CALLS_BEFORE_START", False)
        try:
            self.cancel.check()
            if not hooked:
                recheck()
        except BaseException:
            # Not launched: the log just created (empty) goes again.
            with contextlib.suppress(OSError):
                self.store.remove_log(logfile)
            raise
        if hooked:
            self.docker.before_start = recheck
        try:
            code = self.docker.run_detached(args, self.log)
        except BaseException:
            if not checked:
                # Refused (or stopped) before the launch: nothing was
                # started, so no helper to call off, and the log just
                # created (empty) goes again; no old log is pruned below.
                with contextlib.suppress(OSError):
                    self.store.remove_log(logfile)
                raise
            # Interrupted: run_detached tries to remove the helper, but that
            # can fail; the marker makes one that starts anyway stand down.
            self.store.cancel_helper(name)
            raise
        finally:
            if hooked:
                self.docker.before_start = None
            # Once the launch was attempted (whatever its outcome, as before
            # this moved here): the last SELF_UPDATE_LOGS - 1 old logs stay,
            # this one aside, so it and they make SELF_UPDATE_LOGS. Not
            # before (or on a refusal of) the last re-check (review rounds 8
            # and 9): a refusal there says nothing was changed, and no old
            # log is gone.
            if checked:
                with contextlib.suppress(OSError):
                    Store.prune_logs(logs_fd, "self-update-*.log", SELF_UPDATE_LOGS - 1,
                                     spare=os.path.basename(logfile))
        if code != 0:
            # Reported as not started: one the daemon starts later must not
            # deploy behind that report.
            self.store.cancel_helper(name)
            return False
        if self.cancel.cancelled:
            # Cancelled while docker started it: it waits for this job's lock,
            # so calling it off now means it never builds.
            self.store.cancel_helper(name)
            self.log(f"Cancelled: {name} was called off and won't rebuild the console")
            self.cancel.check()
        self.log(f"The console rebuilds itself in a helper container once this job ends; it will restart in a minute or two. Log: {logfile}")
        return True

    def _helper_env_args(self) -> List[str]:
        """The self-update helper's `-e` options: the values controllerd sets
        for it (helperenv.HELPER_SET), and by name the console's variables
        and the compose settings the console used. Compose resolves build
        args, env-backed secrets and the default platform from its own
        environment. "-e NAME" takes the value from the launch's environment
        (Docker.launch_env), so none is on a command line."""
        return [
            "-e", f"CONTROLLERD_DATA_DIR={self.settings.data_dir}",
            "-e", f"CONTROLLERD_COMPOSE_DIR={self.settings.compose_dir}",
            "-e", f"CONTROLLERD_SELF_SERVICE={self.settings.self_service}",
            "-e", f"CONTROLLERD_REPO_ROOT={self.settings.repo_root}",
            "-e", "CONTROLLERD_IN_CONTAINER=0",
            *[a for name in _helper_env_names() for a in ("-e", name)],
        ]

    def _verify_helper_env(self, image: str, env_args: Sequence[str], name: str) -> None:
        """The environment the self-update helper's Compose gets must be the
        one the console's gets. What the helper's process environment is
        (image ENV, what env_args give it, Docker's defaults, what its `sh
        -c` keeps, sets or drops) is read back, not predicted: a throwaway
        container (name + helperenv.PROBE_SUFFIX, `--rm`, no network)
        started as the helper is (helper_container_args: the same image,
        `-e` options and launch environment, entrypoint and script) prints
        it (helperenv.PROBE_COMMAND; Docker.probe_env). The compose policy
        applied to both (for the compose directory, so PWD is the compose
        directory on both sides: composeenv.compose_pwd) must give the same
        names and values (helperenv.parity_differences: HOSTNAME and the
        names controllerd defines, config.CONTROLLERD_NAMES, left out; any
        other CONTROLLERD_* name is compared). Refused (names only, never
        values; the probed values are only compared, never logged or kept)
        before anything is launched or written, and when the probe fails or
        times out (its container is removed)."""
        target = ComposeTarget.from_settings(self.settings)
        where = str(self.settings.compose_dir)
        probe = ["--network", "none",
                 *helper_container_args(name + helperenv.PROBE_SUFFIX, image, env_args, helperenv.PROBE_LOG),
                 *helperenv.PROBE_COMMAND]
        self.cancel.check()
        try:
            probed = self.docker.probe_env(probe)
        except DockerError as exc:
            raise self._refusal(
                f"can't verify the helper's environment (what the self-update helper's Compose gets must equal "
                f"what the console's does, which Compose interpolates): its probe container {exc}; not launching "
                "the self-update") from None
        # Both Composes run in the compose directory (the helper gets the
        # console's, CONTROLLERD_COMPOSE_DIR), so both get the same PWD.
        console = target.environment(where)
        helper = target.environment(where, probed)
        differ = helperenv.parity_differences(console, helper, CONTROLLERD_NAMES)
        if not differ:
            return
        # Names only, never values. Why a name differs is what the probe
        # can't say; the notes say what can make it so.
        which = " and ".join(differ)
        unset = [n for n in differ if n not in console]
        missing = [n for n in differ if n not in helper]
        script = [n for n in differ if n in helperenv.SCRIPT_SET]
        note = ""
        if unset:
            note += (f" (the console has no {' and no '.join(unset)}, which its helper gets from the image or "
                     "its shell: `docker run` can't unset a variable)")
        if missing:
            note += (f" (its helper has no {' and no '.join(missing)}: what the console doesn't pass on, and a "
                     "name that is not a shell variable name, [A-Za-z_][A-Za-z0-9_]* (say APP.TAG), which the "
                     "helper's `sh -c` drops, never reaches it)")
        if script:
            note += (f" ({' and '.join(script)}: the helper's script sets {'them' if len(script) > 1 else 'it'} "
                     "before it runs controllerd)")
        raise self._refusal(
            f"the console's {which} differ{'s' if len(differ) == 1 else ''} from what its self-update helper "
            f"would get{note} (the image's own, else Docker's default, then what the console passes on and "
            f"what the helper's shell keeps or sets), so a self-update build would interpolate another "
            f"${{{differ[0]}}} than a console build; not launching the self-update. Don't override {which} "
            f"in the console's environment (its compose `environment:` or `docker run -e`), or set "
            f"{'them' if len(differ) > 1 else 'it'} in the image (ENV), so both match"
            + (", or rename a variable the helper can't get" if missing else "")
            + (", or leave the name out of what Compose gets (CONTROLLERD_COMPOSE_ENV_PASSTHROUGH, or isolated "
               "mode)" if unset or missing or script else ""))

    # -- actions ----------------------------------------------------------------
    def _remote_ref(self, branch: str) -> str:
        # Fully qualified: a tag called "origin/main" must never be merged instead.
        return f"refs/remotes/{self.settings.remote}/{branch}"

    def _fast_forward(self, git: Git, st: RepoStatus) -> None:
        self.cancel.check()
        # The commit that was inspected, not the ref: a linked worktree's
        # fetch can move the shared ref to a commit nobody checked.
        target = st.remote_head or self._remote_ref(st.default_branch or "")
        self.log(f"$ git -C {git.path} merge --ff-only {target}")
        short = st.remote_head[:10] if st.remote_head else target
        # Recorded as it starts (a failed or interrupted merge may have
        # changed files too), then given its outcome.
        at = self._note_change(GIT, f"started to fast-forward the checkout of {st.name} to {short} "
                                    "(its outcome is unknown; files may have changed)")
        try:
            out = git.mutate("merge", "--ff-only", "--quiet", target)
        except GitError:
            self._note_outcome(at, f"tried to fast-forward the checkout of {st.name} to {short} "
                                   "(it failed; files may have changed)")
            self.recheck_after_git(st.name)  # (files may have changed: the refusal wins)
            raise
        self._note_outcome(at, f"fast-forwarded the checkout of {st.name} to {short}")
        if out:
            self.log(out)
        # Right after the merge, whatever follows (review round 5).
        self.recheck_after_git(st.name)

    def _refuse_hook_changes(self, git: Git, repo: RepoInfo) -> None:
        """The checkout was clean before the merge/switch (a blocker otherwise):
        tracked changes now came from a git hook, and aren't deployed unseen."""
        tracked, _ = git.changes()
        if tracked:
            raise ActionError(
                f"{repo.name}: a git hook changed {tracked} tracked file(s) during the merge/switch; "
                "not building. Review them, then build by hand"
            )

    def update(self, repo: RepoInfo, force_build: bool = False) -> bool:
        """On main/master: fast-forward to origin and rebuild what changed.
        Under the repo's checkout lock (stage 3d) from before its fetch
        through its last compose command."""
        self.require_actions()
        self.target_gate(action=True)
        with self.checkout_lock(repo):
            return self._update(repo, force_build)

    def _update(self, repo: RepoInfo, force_build: bool) -> bool:
        """update(), its checkout lock held."""
        self.cancel.check()
        # Before the fetch and merge: a selection that doesn't match the live
        # containers refuses with the checkout untouched (build checks again).
        self.verify_repo(repo)
        st = self.status(repo)
        if st.state == engine.ERROR:
            raise ActionError(f"{repo.name}: {st.error}")
        if not st.on_default:
            raise ActionError(f"{repo.name} is on {st.branch or 'a detached HEAD'}, not {st.default_branch}; use switch")
        if st.blockers:
            raise ActionError(f"{repo.name}: " + "; ".join(st.blockers))
        git = Git(repo.path, cancel=self.cancel)
        old = st.head or ""
        if st.behind:
            self.log(f"{repo.name}: {st.behind} new commit(s) on {st.default_branch}")
            for c in st.incoming[:10]:
                self.log(f"  {c['sha'][:8]} {c['subject']}")
            self._fast_forward(git, st)
            self._refuse_hook_changes(git, repo)
        self.cancel.check()
        new = git.rev("HEAD") or ""
        # What this update inspected: main/master's head, or the merged one.
        approved = (st.remote_head or "") if st.behind else old
        if new != approved:
            raise ActionError(
                f"{repo.name}: the checkout moved to {new[:10] or 'an unreadable commit'} during the update "
                f"(expected {approved[:10]}); not building automatically"
            )
        if old != new:
            repo = self._refind(repo)  # the merge may have changed the compose setup
        if force_build:
            targets = [s.name for s in repo.services]
        else:
            changed = {s.name for s in repo.services if old != new and git.changed(old, new, s.paths)}
            stale, _ = engine.stale_services(git, repo, new, self.store.built())
            targets = [s.name for s in repo.services if s.name in changed or s.name in stale]
        if not targets:
            # Existing records stay valid: their sha..HEAD diff touches no inputs.
            self.log(f"{repo.name}: no running service's build inputs changed; nothing to rebuild")
            self.nothing_built = True
            return True
        # Built only if HEAD is still that commit where the build reads it (a
        # switch while compose's config is validated would build something else).
        return self.build(repo, targets, require_clean=True, expect_head=approved)

    def switch(self, repo: RepoInfo) -> bool:
        """Check out main/master, fast-forward it and rebuild every running
        service. Under the repo's checkout lock (stage 3d), as update()."""
        self.require_actions()
        self.target_gate(action=True)
        with self.checkout_lock(repo):
            return self._switch(repo)

    def _switch(self, repo: RepoInfo) -> bool:
        """switch(), its checkout lock held."""
        self.cancel.check()
        self.verify_repo(repo)  # as in update()
        st = self.status(repo)
        if st.state == engine.ERROR:
            raise ActionError(f"{repo.name}: {st.error}")
        if st.on_default:
            self.log(f"{repo.name} is already on {st.default_branch}")
            return self.update(repo)
        if st.blockers:
            raise ActionError(f"{repo.name}: " + "; ".join(st.blockers))
        git = Git(repo.path, cancel=self.cancel)
        branch = st.default_branch or ""
        remote_ref = self._remote_ref(branch)
        local = git.rev(f"refs/heads/{branch}")
        if local and git.count(f"{remote_ref}..{local}"):
            # Checked before switching, so a refusal leaves the checkout untouched.
            raise ActionError(f"{repo.name}: local {branch} has commits that are not on {self.settings.remote}/{branch}; resolve it by hand")
        self.log(f"{repo.name}: switching {st.branch or 'detached HEAD'} -> {branch}")
        if local:
            cmd = ["switch", "--quiet", branch]
        else:
            # Create it from the configured remote explicitly, never by git's
            # remote guessing. Upstream is set by hand: --track refuses refs a
            # single-branch clone's fetch refspec doesn't map (fetch_default
            # fetches them anyway).
            # From the commit that was inspected: another worktree's fetch can
            # have moved the ref since.
            cmd = ["switch", "--quiet", "--no-guess", "--no-track", "-c", branch, st.remote_head or remote_ref]
        self.log(f"$ git -C {repo.path} " + " ".join(cmd))
        self.cancel.check()
        try:
            # One budget for the switch and its upstream setup together, so
            # shutdown's wait (jobs.SHUTDOWN_WAIT) covers the whole sequence.
            deadline = time.monotonic() + MUTATE_TIMEOUT

            def left() -> float:
                return max(1.0, deadline - time.monotonic())

            # Ctrl-C/SIGTERM wait for the whole sequence: interrupted after
            # the switch, a new branch would be left without its upstream
            # (and a retry takes the already-on-default path).
            with procs._Shield():
                # Recorded as it starts (a failed or interrupted switch may
                # have changed files too), then given its outcome.
                frm = st.branch or "a detached HEAD"
                step = self._note_change(GIT, f"started to switch the checkout of {repo.name} from {frm} to "
                                              f"{branch} (its outcome is unknown; files may have changed)")
                try:
                    git.mutate(*cmd, timeout=left())
                except GitError:
                    self._note_outcome(step, f"tried to switch the checkout of {repo.name} from {frm} to {branch} "
                                             "(it failed; files may have changed)")
                    raise
                at = (local or st.remote_head or "")[:10]  # an existing branch: its own commit
                self._note_outcome(step, f"switched the checkout of {repo.name} from {frm} to {branch}"
                                         + (f" at {at}" if at else ""))
                if not local:
                    # Part of the switch: done even if a cancel arrived meanwhile.
                    remote = self.settings.remote
                    specs = git.out("config", "--get-all", f"remote.{remote}.fetch", cancellable=False, timeout=left()).split()
                    wanted = f"refs/heads/{branch}:refs/remotes/{remote}/{branch}"
                    if not any(s.lstrip("+") in (wanted, f"refs/heads/*:refs/remotes/{remote}/*") for s in specs):
                        # Single-branch clone: also fetch this branch from now on
                        # (what `git remote set-branches --add` does).
                        git.out("remote", "set-branches", "--add", remote, branch, cancellable=False, timeout=left())
                    git.out("config", f"branch.{branch}.remote", self.settings.remote, cancellable=False, timeout=left())
                    git.out("config", f"branch.{branch}.merge", f"refs/heads/{branch}", cancellable=False, timeout=left())
        except GitError as exc:
            # The switch (or its upstream setup) failed: files may have
            # changed, so the binding first (a refusal wins).
            self.recheck_after_git(repo.name)
            raise ActionError(str(exc)) from None
        # Right after the switch, before anything else reads the checkout
        # (review round 5).
        self.recheck_after_git(repo.name)
        self._refuse_hook_changes(git, repo)  # the precise reason, if a hook made changes
        st = self.status(repo, fetch=False)
        if st.blockers:
            # Re-inspected after the switch: what was checked out, and what a
            # fast-forward would bring in, must pass the same checks.
            raise ActionError(f"{repo.name}: switched to {branch}, but not building: " + "; ".join(st.blockers))
        approved = (st.remote_head or "") if st.behind else (st.head or "")
        if st.behind:
            self._fast_forward(git, st)
        self._refuse_hook_changes(git, repo)
        self.cancel.check()
        return self.build(self._refind(repo), require_clean=True, expect_head=approved)

    def update_one(self, path: str) -> str:
        """One repo of a multi-repo run (update all, the CLI's update; the
        caller called begin_repo): update() it, and say what came of it:
        "built", "pulled; nothing to rebuild", "failed", or QUEUED when its
        rebuild was the console's own, only queued (defer_self_update) for
        run_deferred_self_update to start, or not (review round 6: the CLI
        reported it as built). ActionError/GitError propagate."""
        queued = self._pending_self_update
        self.nothing_built = False
        repo = self.find(path)
        try:
            ok = self.update(repo)
        finally:
            # Its steps, for stop_summary (review round 7).
            self.repo_steps[repo.name] = self._current_steps()
        if ok and self._pending_self_update is not queued:
            return QUEUED
        return ("pulled; nothing to rebuild" if self.nothing_built else "built") if ok else "failed"

    def run_deferred_self_update(self) -> Optional[bool]:
        """Start the console's rebuild queued during this run (None if none)."""
        pending, self._pending_self_update = self._pending_self_update, None
        if pending is None:
            return None
        repo, require_clean, head = pending
        if self.binding_refused:
            # Queued before a recheck found the target changed (a later
            # repo's git step): not handed off (review round 5).
            self.log(f"{repo.name}: the console's rebuild is not handed off: the Compose target no longer matches "
                     "its binding (see the refusal above)")
            return False
        self.cancel.check()
        self.log("")
        # Its refusal describes its repo's steps (taken before the later
        # repos'), then its own (review round 7).
        self._steps_before, self._pending_steps = self._pending_steps, []
        self._steps_from = len(self._done)
        try:
            # The checkout lock again (stage 3d): its update let go of it.
            with self.checkout_lock(repo):
                return self._self_update(repo, require_clean, head)
        except checkoutlock.CheckoutBusy as exc:
            # Stage 3d: another process acts on the console's checkout now.
            # Not launched; the run's other results stand (its caller
            # reports "console rebuild not started").
            self.log(f"{repo.name}: the console's rebuild is not handed off: {exc}")
            return False

    def update_all(self, on_result: Optional[Callable[[str, str], None]] = None) -> List[tuple]:
        """Pull and rebuild every repo that is on main/master and safe to update.

        Repos on other branches are left alone on purpose; repos that couldn't
        be checked (fetch or git errors) count as failures, and so do those
        whose checkout lock another process holds (stage 3d: skipped, the
        rest go on).
        """
        # Before the check's fetch: the whole stack must match the selection
        # (refused, nothing is fetched, recorded or saved).
        self.verify_stack()
        snap = self.check(fetch=True)
        results = []
        console_repo = self.settings.self_service
        statuses = [engine.status_from_dict(r) for r in snap["repos"]]
        for st in statuses:
            off_default = bool(st.default_branch) and not st.on_default
            if (st.error or st.state == engine.ERROR) and not off_default:
                results.append((st.name, f"failed: {st.error or 'check failed'}"))
                self.log(f"{st.name}: not checked: {st.error or 'check failed'}")
        todo = [s for s in statuses if s.auto]
        if not todo:
            self.log("Nothing to update on main/master.")
        self.defer_self_update = True
        first = len(results)  # the repos this loop updates
        for n, st in enumerate(todo):
            self.cancel.check()
            self.log("")
            self.log(f"== {st.name} ({st.label.lower()})")
            self.begin_repo()
            try:
                result = self.update_one(st.path)
                if result == QUEUED:
                    console_repo = st.name  # settled below
            except (ActionError, GitError, checkoutlock.CheckoutBusy) as exc:
                # (CheckoutBusy, stage 3d: another process acts on this
                # repo's checkout; the other repos go on.)
                self.log(f"skipped: {exc}")
                result = f"skipped: {exc}"
            results.append((st.name, result))
            if on_result:
                on_result(st.name, result)
            if self.binding_refused:
                # A recheck found the target changed (this repo's git step,
                # or a Compose step for it): the run stops here, nothing
                # more is fetched, merged, built or handed off (review
                # round 5).
                self.stopped = stop_summary(st.name, results[first:], [s.name for s in todo[n + 1:]],
                                            self.repo_steps_of())
                self.log("")
                self.log(self.stopped)
                for later in todo[n + 1:]:
                    results.append((later.name, "not attempted: the run stopped (the Compose target changed)"))
                break
        handed_off = self.run_deferred_self_update()
        if handed_off is not None:
            result = "console rebuild started" if handed_off else "failed: console rebuild not started"
            results = [(n, result if r == QUEUED else r) for n, r in results]
            if on_result:
                on_result(console_repo, result)
        return results
