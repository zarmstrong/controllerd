"""The ref watch (stage 1b of issue #39; serve only, stdlib).

Every CONTROLLERD_REF_WATCH_INTERVAL seconds (default 900; 0 turns it off;
counted from the end of the previous round, the first round one interval
after the console starts), one thread asks each repo's remote where its
tracked branch is now: `git ls-remote <remote> refs/heads/<branch>` in the
checkout (gitrepo.Git.remote_tip), with the same git environment and
timeout as a check's fetch. That is one small listing per repo: no objects
are transferred and nothing in the checkout or the data directory is
written. The repos and their tracked branches are the last saved check's
rows (no discovery and no docker command).

A branch whose tip differs from the row's remote_head (or that the remote
no longer has) is a change signal (Scheduler.signal through Console.signal,
source "ref-watch"): the scheduler queues a targeted check-repos job for it,
which fetches that repo, re-reads its row and announces a new state on
Discord through the usual dedupe. The watch itself never fetches, builds,
pulls, merges or switches, and doesn't take the run lock (it runs while a
build or a CLI run does).

- Signals are edge-triggered: a repo is signalled when its upstream tip
  moved since the watch last listed it (or on its first listing since the
  console started) to a commit the saved row doesn't have. Every movement
  is a real push, worth one targeted check; an unchanged tip is never
  signalled again, whatever became of its check (a targeted check that
  failed or was refused isn't retried every round; the next full check
  covers it, as for every dropped signal).
- A repo whose ls-remote fails keeps its row as the last check left it: no
  signal, no Discord post, one log line when it starts failing (the repo's
  name only, never git's message, which can carry the remote URL). The next
  full check's fetch shows the error.
- While the console's last target verdict (stage 3c) isn't matched, rounds
  are skipped (one log line): a check would be refused anyway, and a
  blocked target means no git command in the checkouts.
- Before any check was saved there is nothing to compare with: the round
  does nothing (the first scheduled check saves one).
"""

from __future__ import annotations

import os
import threading
from typing import Callable, Dict, List, Optional, Set, Tuple

from .gitrepo import Git
from .procs import Cancelled, CancelToken
from .signals import clean_path, valid_sha

SOURCE = "ref-watch"  # the jobs' user column (signals.clean_source accepts it)
BRANCHES = ("main", "master")  # what engine records as a row's default_branch
STOP_GRACE = 1.0  # seconds between SIGTERM and SIGKILL for a listing cut short by shutdown
GONE = ""  # remembered for a tracked branch the remote no longer has

Tip = Callable[[str, str, CancelToken], Optional[str]]


class RefWatch:
    """See the module docstring.

    rows() -> the last saved check's repo rows (None: no check saved yet);
    signal(path, sha, source) -> Console.signal;
    allowed() -> whether the console's last target verdict lets checks run;
    log(line): one line for the console's log (must not raise);
    tip(path, branch, cancel) -> the remote's commit for refs/heads/branch,
        None when it has no such branch; raises GitError when it can't be
        listed (default: gitrepo.Git.remote_tip with remote and timeout).
    """

    def __init__(self, interval: int, remote: str, timeout: float,
                 rows: Callable[[], Optional[list]], signal: Callable[..., None],
                 allowed: Callable[[], bool], log: Callable[[str], None],
                 name: Callable[[str], str] = os.path.basename, tip: Optional[Tip] = None) -> None:
        self.interval = max(0, int(interval))
        self.remote = remote
        self.timeout = timeout
        self.rows = rows
        self.signal = signal
        self.allowed = allowed
        self.log = log
        self.name = name
        self.tip = tip or self._ls_remote
        self._stop = threading.Event()
        # Shared by every listing: stop() cancels the one running (SIGTERM
        # to its process group, SIGKILL STOP_GRACE later).
        self._cancel = CancelToken(grace=STOP_GRACE)
        self._last: Dict[str, str] = {}  # path -> the tip its last listing found (GONE: no branch)
        self._failing: Set[str] = set()  # paths whose last listing failed (logged once)
        self._paused = False
        self._unreadable = False

    def _ls_remote(self, path: str, branch: str, cancel: CancelToken) -> Optional[str]:
        return Git(path, timeout=self.timeout).remote_tip(self.remote, branch, timeout=self.timeout, cancel=cancel,
                                                          grace=STOP_GRACE)

    # -- the thread ------------------------------------------------------------------
    def run(self) -> None:
        """The ref watch thread: a round every interval seconds, until stop()."""
        if not self.interval:
            return
        while not self._stop.wait(self.interval):
            try:
                self.poll()
            except Cancelled:
                return
            except Exception as exc:  # noqa: BLE001 - one bad round must not end the watch
                self.log(f"controllerd: ref watch: round failed ({type(exc).__name__}); trying again next round")

    def stop(self) -> None:
        """Shutdown: the thread returns promptly; a listing running now is
        stopped (no signal comes of it)."""
        self._stop.set()
        self._cancel.cancel()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    # -- one round ---------------------------------------------------------------------
    def poll(self) -> List[Tuple[str, Optional[str]]]:
        """One round (see the module docstring). Returns the (path, sha)
        pairs it signalled, for tests. Raises Cancelled once stopped."""
        if self._stop.is_set():
            raise Cancelled()
        if not self.allowed():
            if not self._paused:
                self._paused = True
                self.log("controllerd: ref watch paused: the Compose target isn't matched (see the dashboard's "
                         "banner); it resumes once a check finds it matched")
            return []
        if self._paused:
            self._paused = False
            # Signals sent before the pause may have been refused (that is
            # what paused it): each repo's first listing now counts as the
            # first since start.
            self._last.clear()
            self.log("controllerd: ref watch resumed: the Compose target matches")
        try:
            rows = self.rows()
        except Exception as exc:  # noqa: BLE001 - skipped this round, logged once
            if not self._unreadable:
                self._unreadable = True
                self.log(f"controllerd: ref watch: the last check couldn't be read ({type(exc).__name__}); "
                         "skipping rounds until it can")
            return []
        self._unreadable = False
        if rows is None:
            return []  # no check saved yet: the first one saves what to compare with
        watched = self._watched(rows)  # (an empty list still prunes the memory below)
        signalled: List[Tuple[str, Optional[str]]] = []
        for path, branch, known in watched:
            if self._stop.is_set():
                raise Cancelled()
            name = self.name(path)
            try:
                tip = self.tip(path, branch, self._cancel)
            except Cancelled:
                raise
            except Exception:  # noqa: BLE001 - GitError or an unreadable checkout: the row stays as it is
                if self._stop.is_set():
                    raise Cancelled()  # the listing was stopped by shutdown, not a failure
                if path not in self._failing:
                    self._failing.add(path)
                    self.log(f"controllerd: ref watch: {name}: couldn't list the remote's {branch} branch; its row "
                             "keeps the last check's state (the next check's fetch shows the error)")
                continue
            if self._stop.is_set():
                raise Cancelled()  # stopped while listing: nothing comes of it
            self._failing.discard(path)
            tip = valid_sha(tip)  # (remote_tip only returns commit IDs or None)
            mark = tip if tip is not None else GONE
            # Edge-triggered: a signal when the upstream tip moved since the
            # last listing (or on the first listing since start) to anything
            # the saved row doesn't have. Every movement upstream is a real
            # push worth one targeted check; an unchanged tip is never
            # signalled twice, whatever became of the first check.
            moved = self._last.get(path) != mark
            self._last[path] = mark
            if (tip is not None and tip == known) or not moved:
                continue
            if tip is None:
                self.log(f"controllerd: ref watch: {name}: the remote has no {branch} branch now; "
                         "queued a check of it")
            else:
                self.log(f"controllerd: ref watch: {name}: {branch} is at {tip[:12]} upstream "
                         f"(the last check saw {known[:12] if known else 'nothing'}); queued a check of it")
            self.signal(path, tip, SOURCE)
            signalled.append((path, tip))
        current = {path for path, _branch, _known in watched}
        for path in list(self._last):
            if path not in current:
                del self._last[path]
        self._failing &= current
        return signalled

    @staticmethod
    def _watched(rows) -> List[Tuple[str, str, Optional[str]]]:
        """(path, tracked branch, saved remote head) of each usable row, by
        path, each path once. Rows without a tracked branch (engine found no
        main or master) or with anything unexpected are left out."""
        found: Dict[str, Tuple[str, str, Optional[str]]] = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            path = row.get("path")
            branch = row.get("default_branch")
            if not isinstance(path, str) or clean_path(path) != path or branch not in BRANCHES:
                continue
            found.setdefault(path, (path, branch, valid_sha(row.get("remote_head"))))
        return [found[p] for p in sorted(found)]


def thread_for(watch: RefWatch) -> Optional[threading.Thread]:
    """The watch's thread, not started; None when the watch is off."""
    if not watch.interval:
        return None
    return threading.Thread(target=watch.run, name="ref-watch", daemon=True)
