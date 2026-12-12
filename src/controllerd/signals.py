"""The console's check scheduler (stage 1a of issue #39; serve only, stdlib).

One thread (Scheduler.run) owns everything that starts a check by itself:

- the scheduled full check, every CONTROLLERD_CHECK_INTERVAL seconds
  (counted from when a full check last started; the first one
  min(60, interval) after start; none with an interval of 0);
- change signals (Scheduler.signal): a repo path and, when known, the new
  head SHA of its tracked branch. Later stages (ref watch, webhooks) call
  it from their own threads. A repo's first signal makes it due
  CONTROLLERD_SIGNAL_DEBOUNCE seconds later (later signals don't push that
  back); once the first pending repo is due, one targeted check (the
  check-repos job) covers every repo pending at that moment.

Nothing is dropped because the console is busy: while a job runs, the
work stays pending (one flag for a full check, one entry per repo) and
starts once the job ends (JobManager.on_finish wakes the thread). While a
CLI run holds the run lock, nothing is submitted (a probe of the lock;
retried every LOCK_RETRY seconds), so the job history doesn't fill with
"Not started" jobs.

What a job covers is decided when it really starts (under the run lock):
its job function calls begin_full or begin_repos, which take the pending
work over. A job that lost the race for the run lock never began, so its
work is still pending (retried after LOCK_RETRY). A full check covers
every pending repo; a signal that arrives while a check runs is covered
by it unless that repo's fetch already started (then it is queued for
after the check). A check that began and then failed, was refused or was
cancelled takes its targets with it (logged): the next full check covers
them, with no retry loop.

The scheduler only ever starts checks: never a build, pull, merge or
switch, whatever is pending. This module imports no web stack, so it is
tested on its own (with an injected clock) and through the console.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, Iterable, Optional, Set, Union

from .store import Busy

MAX_PENDING = 200  # distinct repos pending at once; more collapse into one full check
LOCK_RETRY = 15.0  # seconds between run-lock probes while a CLI run holds it
SCHEDULED = "scheduler"  # the source of the scheduled full check
DEFAULT_SOURCE = "signal"
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_SOURCE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")


def valid_sha(sha) -> Optional[str]:
    """A full lowercase hex commit ID (SHA-1 or SHA-256), else None."""
    return sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None


def clean_path(path) -> Optional[str]:
    """An absolute checkout path as discovery reports it, normalized
    (os.path.normpath: no trailing slash, no `.`/`..` segments); None for
    anything else (relative, empty, NUL, not a string). No filesystem
    access: a path that isn't a managed repo is dropped when the job runs."""
    if not isinstance(path, str) or not path.startswith("/") or "\0" in path or len(path) > 4096:
        return None
    path = os.path.normpath(path)
    return "/" + path.lstrip("/") if path.startswith("//") else path


def clean_source(source) -> str:
    """Who sent a signal, for the job's user column: a short lowercase word."""
    return source if isinstance(source, str) and _SOURCE.fullmatch(source) else DEFAULT_SOURCE


@dataclass
class Target:
    """A pending repo: the signalled head SHA (None: unknown, so fetched
    whatever the snapshot says), when it is due, who signalled it."""

    sha: Optional[str]
    due: float
    source: str


@dataclass
class Run:
    """A check that began (begin_full / begin_repos), until its job function
    returns (end): which repos it will still fetch."""

    job_id: str
    full: bool
    # The signalled repos it took over: path -> sha (a full check: those it covers)
    targets: Dict[str, Optional[str]] = field(default_factory=dict)
    to_fetch: Optional[Set[str]] = None  # check-repos: decided (on_plan); None: not yet
    fetch_started: Set[str] = field(default_factory=set)
    ended: bool = False


Submit = Callable[..., object]


class Scheduler:
    """See the module docstring. Callbacks (all called on the scheduler's
    thread, never with its lock held):

    submit(kind, title, user, repo) -> the Job (raises store.Busy while a
        job runs or once the console is closing, or any other error);
        kind "check" (a full check) or "check-repos";
    lock_free() -> whether the run lock is free now (False also when it
        can't be probed);
    seen({path: sha}) -> the paths whose signalled sha the last saved
        check already has as remote head (engine.signal_seen against the
        snapshot, read once); None: there is no saved check yet;
    name(path) -> a repo's display name;
    log(line): one line for the console's log (must not raise)."""

    def __init__(self, interval: int, debounce: float, submit: Submit, lock_free: Callable[[], bool],
                 seen: Callable[[Dict[str, Optional[str]]], Optional[Set[str]]], log: Callable[[str], None],
                 name: Callable[[str], str] = os.path.basename, clock: Callable[[], float] = time.monotonic,
                 lock_retry: Optional[float] = None) -> None:
        self.interval = max(0, int(interval))
        self.debounce = max(0.0, float(debounce))
        self.submit = submit
        self.lock_free = lock_free
        self.seen = seen
        self.log = log
        self.name = name
        self.clock = clock
        self.lock_retry = LOCK_RETRY if lock_retry is None else lock_retry
        self._cond = threading.Condition()
        self._pending: Dict[str, Target] = {}
        self._full_due: Optional[float] = None  # a pending full check: when it is due
        self._full_source = SCHEDULED
        now = clock()
        self._next_scheduled: Optional[float] = now + min(60, self.interval) if self.interval else None
        self._retry_at: Optional[float] = None  # the run lock was held: probe again then
        self._lock_logged = False
        self._finished = 0  # jobs finished so far (JobManager.on_finish)
        self._wait_for: Optional[int] = None  # a job runs: nothing is submitted until _finished moves past this
        self._submitted: Optional[str] = None  # the id of the last job this scheduler submitted
        self._running: Optional[str] = None  # the id of our submitted job until its end (job_finished)
        self._ended: Deque[str] = deque(maxlen=32)  # ids of the jobs that ended last (job_finished)
        self._began: Set[str] = set()  # ids of jobs whose check began (only the last few matter)
        self._run: Optional[Run] = None
        self._full_began = 0  # full checks begun so far (begin_full)
        self._decided_at = 0  # _full_began when this scheduler last decided on a full check
        self._stopped = False

    # -- from other threads ------------------------------------------------------
    def signal(self, paths: Union[str, Iterable[str]], sha: Optional[str] = None, source: str = DEFAULT_SOURCE) -> None:
        """A change upstream of repos (thread-safe, never blocks on I/O,
        returns at once). paths: one absolute checkout path or several;
        sha: the tracked branch's new head if known (anything that isn't
        a full lowercase hex commit ID counts as unknown)."""
        if isinstance(paths, str):
            paths = [paths]
        sha = valid_sha(sha)
        source = clean_source(source)
        bad = 0
        with self._cond:
            if self._stopped:
                return
            now = self.clock()
            for raw in paths:
                path = clean_path(raw)
                if path is None:
                    bad += 1
                    continue
                self._add(path, sha, source, now)
            self._cond.notify_all()
        if bad:
            self.log(f"controllerd: {bad} change signal(s) ignored: not an absolute checkout path")

    def _add(self, path: str, sha: Optional[str], source: str, now: float) -> None:
        if self._full_due is not None:
            return  # a full check is pending: it fetches every repo
        run = self._run
        if run is not None and not run.ended:
            if run.full and path not in run.fetch_started:
                return  # the running check fetches it later
            if not run.full and run.to_fetch is not None and path in run.to_fetch \
                    and path not in run.fetch_started:
                return  # (as above, a targeted check's)
        old = self._pending.get(path)
        if old is not None:
            # The first signal's due time stands (bounded latency). The
            # same SHA again changes nothing; a signal without one, or a
            # different one, means "fetch it" for good: the skip rule must
            # not drop a newer head because an older SHA came in after it
            # (review round 2).
            if old.sha != sha:
                old.sha = None
            return
        if len(self._pending) >= MAX_PENDING:
            due = min([t.due for t in self._pending.values()] + [now + self.debounce])
            self._pending.clear()
            self._full_due, self._full_source = due, source
            self.log(f"controllerd: more than {MAX_PENDING} repos signalled at once: one full check instead")
            return
        self._pending[path] = Target(sha, now + self.debounce, source)

    def request_full(self, source: str = SCHEDULED) -> None:
        """A full check, as soon as nothing keeps it from starting (the
        scheduled one's way; tests use it to start one)."""
        with self._cond:
            if self._stopped:
                return
            now = self.clock()
            if self._full_due is None or self._full_due > now:
                self._full_due, self._full_source = now, clean_source(source)
            self._cond.notify_all()

    def job_finished(self, job) -> None:
        """JobManager.on_finish: whatever ran, the console is free again."""
        with self._cond:
            self._finished += 1
            self._ended.append(job.id)
            if job.id == self._running:
                self._running = None
            if self._run is not None and self._run.job_id == job.id:
                self._run.ended = True
                self._run = None
            if job.id == self._submitted and job.id not in self._began:
                # Ours, and its check never began: it lost the run lock to a
                # CLI run after the probe. The work is still pending; probe
                # again after the retry delay rather than at once.
                self._retry_at = self.clock() + self.lock_retry
            else:
                # Any other job ending frees the run lock it held (a console
                # build makes the probe fail just like a CLI run): probe again
                # at once rather than after the retry delay.
                self._retry_at = None
                self._lock_logged = False
            self._began.discard(job.id)
            self._cond.notify_all()

    def stop(self) -> None:
        """Shutdown: the thread returns promptly; pending work is discarded
        and nothing more is submitted."""
        with self._cond:
            self._stopped = True
            self._pending.clear()
            self._full_due = None
            self._cond.notify_all()

    @property
    def stopped(self) -> bool:
        return self._stopped

    # -- from a check job (under the run lock) -------------------------------------
    def begin_scheduled_full(self, job_id: str) -> Optional[Run]:
        """begin_full for a full check this scheduler submitted, unless a
        full check (the button's, say) began after this one was decided
        and no full check is pending again since: then None, and the job
        has nothing to do (review round 3: no second full check right
        after one that already covered it)."""
        with self._cond:
            due = self._full_due is not None and self._full_due <= self.clock()
            if self._full_began != self._decided_at and not due:
                self._began.add(job_id)  # it began (not a lost race): no retry delay
                return None
            return self._begin_full(job_id)

    def begin_full(self, job_id: str) -> Run:
        """A full check really started (the scheduled one, the "Check for
        updates" button's, or a targeted check without a saved snapshot):
        every pending repo is covered by it, a pending full check too, and
        the next scheduled one is interval after now."""
        with self._cond:
            return self._begin_full(job_id)

    def _begin_full(self, job_id: str) -> Run:
        """(begin_full; the caller holds the lock)"""
        now = self.clock()
        covered = {p: t.sha for p, t in self._pending.items()}
        self._pending.clear()
        self._full_due = None
        self._full_began += 1
        self._next_scheduled = now + self.interval if self.interval else None
        self._began.add(job_id)
        if self._run is not None and self._run.job_id == job_id:
            self._run.full = True  # a targeted check turned into a full one
            self._run.targets.update(covered)
        else:
            self._run = Run(job_id, full=True, targets=covered)
        self._cond.notify_all()
        return self._run

    def begin_repos(self, job_id: str) -> Run:
        """A targeted check really started: it takes every pending repo
        (those due or not; one job covers all pending at this moment)."""
        with self._cond:
            run = Run(job_id, full=False, targets={p: t.sha for p, t in self._pending.items()})
            self._pending.clear()
            self._began.add(job_id)
            self._run = run
            self._cond.notify_all()
            return run

    def planned(self, run: Run, paths: Set[str]) -> None:
        """A targeted check decided which repos it fetches (on_plan)."""
        with self._cond:
            run.to_fetch = set(paths)
            # Signals for these repos that came in after begin_repos (and
            # were queued, as nothing was decided yet) are covered: their
            # fetches haven't started.
            for path in run.to_fetch - run.fetch_started:
                self._pending.pop(path, None)

    def fetch_started(self, run: Run, path: str) -> None:
        """A check's fetch of path is about to start (on_fetch): a signal
        for it from now on is queued for after this check."""
        with self._cond:
            run.fetch_started.add(path)

    def end(self, run: Run) -> None:
        """The check's job function returned or raised: it covers nothing more."""
        with self._cond:
            run.ended = True
            if self._run is run:
                self._run = None

    # -- the thread ----------------------------------------------------------------
    def run(self) -> None:
        """The scheduler thread: until stop()."""
        while True:
            with self._cond:
                while not self._stopped:
                    wait = self._wait_time(self.clock())
                    if wait is not None and wait <= 0:
                        break
                    self._cond.wait(wait)
                if self._stopped:
                    return
            self.step()

    def _wait_time(self, now: float) -> Optional[float]:
        """Seconds until something may be due (<= 0: now; None: nothing
        until woken). Caller holds the lock."""
        if self._running is not None:
            return None  # our job runs: its end wakes us
        if self._wait_for is not None and self._finished <= self._wait_for:
            return None  # a job runs: its end wakes us
        times = []
        if self._next_scheduled is not None:
            times.append(self._next_scheduled)
        if self._full_due is not None:
            times.append(self._full_due)
        if self._pending:
            times.append(min(t.due for t in self._pending.values()))
        if not times:
            return None
        when = min(times)
        if self._retry_at is not None:
            when = max(when, self._retry_at)
        return when - now

    def step(self) -> str:
        """One pass: submit what is due, if anything may start now. Returns
        what it did (for tests): "", "busy", "locked", "skipped" or the
        kind it submitted."""
        with self._cond:
            if self._stopped:
                return ""
            now = self.clock()
            if self._running is not None:
                return "busy"
            if self._wait_for is not None and self._finished <= self._wait_for:
                return "busy"
            if self._retry_at is not None and now < self._retry_at:
                return "locked"
            if self._next_scheduled is not None and now >= self._next_scheduled:
                # Due: pending until it starts (one flag, never more).
                self._next_scheduled = None
                if self._full_due is None or self._full_due > now:
                    self._full_due, self._full_source = now, SCHEDULED
            full = self._full_due is not None and self._full_due <= now
            repos = bool(self._pending) and min(t.due for t in self._pending.values()) <= now
            if not (full or repos):
                return ""
            finished = self._finished
        if not self._lock_ok():
            return "locked"
        with self._cond:
            # Again after the probe: a full check (the button's) may have
            # begun meanwhile and covered what was due (review round 3).
            now = self.clock()
            full = self._full_due is not None and self._full_due <= now
            repos = bool(self._pending) and min(t.due for t in self._pending.values()) <= now
            if self._stopped or not (full or repos):
                return ""
            if full:
                self._decided_at = self._full_began  # begin_scheduled_full compares against it
        if full:
            return self._submit_full(finished)
        return self._submit_repos(finished)

    def _lock_ok(self) -> bool:
        try:
            free = self.lock_free()
        except Exception:  # noqa: BLE001 - as held: tried again later
            free = False
        with self._cond:
            if free:
                self._retry_at = None
                self._lock_logged = False
                return True
            self._retry_at = self.clock() + self.lock_retry
            first = not self._lock_logged
            self._lock_logged = True
        if first:
            self.log("controllerd: the run lock is held (a CLI run?): pending checks start once it is free")
        return False

    def _submit_full(self, finished: int) -> str:
        with self._cond:
            source = self._full_source
        title = "Scheduled check" if source == SCHEDULED else "Check for updates"
        return self._submit("check", title, source, "", finished, full=True)

    def _submit_repos(self, finished: int) -> str:
        with self._cond:
            pending = {p: (t.sha, t.source) for p, t in self._pending.items()}
        # The skip rule, before a job is made (no no-op jobs in the history):
        # repos whose signalled SHA the last saved check already has.
        try:
            seen = self.seen({p: sha for p, (sha, _src) in pending.items()})
        except Exception as exc:  # noqa: BLE001 - the job decides again from the snapshot
            self.log(f"controllerd: the last check couldn't be read for the signal skip rule: {type(exc).__name__}")
            seen = set()
        with self._cond:
            if seen is None:
                # No saved check yet: nothing to replace rows in. One full check.
                self._pending.clear()
                if self._full_due is None:
                    self._full_due = self.clock()
                    self._full_source = next(iter(pending.values()))[1] if pending else DEFAULT_SOURCE
                return "skipped"
            dropped = []
            for path in pending:
                target = self._pending.get(path)
                if path in seen and target is not None and target.sha == pending[path][0]:
                    del self._pending[path]  # (unless a newer signal changed it meanwhile)
                    dropped.append(path)
            left = bool(self._pending)
            paths = sorted(self._pending)
            sources = sorted({t.source for t in self._pending.values()})
        for path in dropped:
            self.log(f"controllerd: change signal for {self.name(path)}: the last check has that commit already; "
                     "nothing to fetch")
        if not left:
            return "skipped"
        if len(paths) == 1:
            title, repo = f"Check {self.name(paths[0])}", self.name(paths[0])
        else:
            title, repo = f"Check {len(paths)} repos", ""
        return self._submit("check-repos", title, ", ".join(sources), repo, finished, full=False, paths=paths)

    def _submit(self, kind: str, title: str, user: str, repo: str, finished: int, full: bool, paths=()) -> str:
        with self._cond:
            if self._stopped:
                return ""
        try:
            job = self.submit(kind, title, user, repo)
        except Busy:
            with self._cond:
                if self._finished == finished:
                    self._wait_for = finished  # the running job's end wakes us
            return "busy"
        except Exception as exc:  # noqa: BLE001 - one failure must not end the scheduler
            # Not started (say, jobs.json couldn't be written): dropped
            # rather than retried in a loop; the next scheduled check runs.
            with self._cond:
                if full:
                    self._full_due = None
                    if self.interval and self._next_scheduled is None:
                        self._next_scheduled = self.clock() + self.interval
                else:
                    for path in paths:
                        self._pending.pop(path, None)
            self.log(f"controllerd: {'scheduled check' if full else 'targeted check'} not started: {exc}")
            return ""
        with self._cond:
            self._submitted = getattr(job, "id", None)
            if getattr(job, "finished", None) is None and self._submitted not in self._ended:
                # It runs (or is starting): nothing more until its own end
                # (job_finished), also when another job ended between this
                # step's look and the submit (review round 3: the scheduler
                # must not probe the run lock while its job takes it).
                self._running = self._submitted
            elif self._finished == finished:
                self._wait_for = finished
        return kind
