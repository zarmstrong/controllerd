"""Background jobs for the web console: one at a time, logged to data/logs."""

from __future__ import annotations

import contextlib
import os
import secrets
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional

from . import redact
from .checkoutlock import CheckoutBusy
from .dockerctl import DockerError
from .gitrepo import MUTATE_TIMEOUT, GitError
from .ops import ActionError
from .procs import GRACE, Cancelled, CancelToken
from .store import Busy, Store

# Failures with a clear message; anything else also logs its traceback.
EXPECTED = (ActionError, GitError, DockerError)

QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED, INTERRUPTED = (
    "queued", "running", "succeeded", "failed", "cancelled", "interrupted",
)
FINISHED = {SUCCEEDED, FAILED, CANCELLED, INTERRUPTED}
MAX_HISTORY = 200
LINE_SCAN = 64 * 1024  # bytes read per step looking back for a line's start


def _line_start(fh, offset: int) -> int:
    """The start of the line of fh (binary, seekable) that byte offset is
    in: offset when the byte before it is a newline (or it is 0). An offset
    past the end counts from the end."""
    pos = max(0, min(offset, os.fstat(fh.fileno()).st_size))
    while pos > 0:
        step = min(LINE_SCAN, pos)
        fh.seek(pos - step)
        chunk = fh.read(step)
        nl = chunk.rfind(b"\n")
        if nl >= 0:
            return pos - step + nl + 1
        pos -= step
    return 0
# Long enough for a merge/switch that is never killed half-way, plus the
# SIGTERM-to-SIGKILL grace of whatever runs after it. compose.yaml's
# stop_grace_period must stay above this.
SHUTDOWN_WAIT = MUTATE_TIMEOUT + GRACE + 10


@dataclass
class Job:
    id: str
    kind: str
    title: str
    user: str
    repo: str = ""
    status: str = QUEUED
    created: float = field(default_factory=time.time)
    started: Optional[float] = None
    finished: Optional[float] = None
    summary: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class JobContext:
    def __init__(self, manager: "JobManager", job: Job) -> None:
        self.job = job
        self.cancel = CancelToken()
        # logs/job-<id>.log, opened as every data file is (storage.open_file:
        # no link, this user's; made 0600 if new).
        fd = manager.store.open_log(manager.log_path(job.id).name, os.O_WRONLY | os.O_APPEND, create=True)
        self._fh = os.fdopen(fd, "a", buffering=1, errors="replace")
        self._lock = threading.Lock()

    def log(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            try:
                for part in str(line).splitlines() or [""]:
                    # Stage 4a: no URL credentials or secret values in the
                    # log (git's and compose's output, errors), line by line.
                    self._fh.write(f"{stamp} {redact.clean(part)}\n")
            except (OSError, ValueError):
                pass  # a full disk or closed log must not break the job itself

    def close(self) -> None:
        try:
            self._fh.close()
        except OSError:
            pass


class JobResult:
    """What a job function may return to set the outcome and summary explicitly."""

    def __init__(self, ok: bool, summary: str = "") -> None:
        self.ok = ok
        self.summary = summary


JobFn = Callable[[JobContext], object]


class JobManager:
    def __init__(self, store: Store) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._current: Optional[JobContext] = None
        self._closed = False
        # Called with each finished job (its status and summary set), on the
        # job's thread, after the job stopped being current and without this
        # manager's lock held: a waiting scheduler (signals.py) may submit
        # the next job from it at once. Must not raise (errors are ignored).
        self.on_finish: Optional[Callable[[Job], None]] = None
        # Held while a job takes the run lock, and by the scheduler's probe
        # of it (web.Console._run_lock_free): the probe's brief hold must
        # never make a starting job fail "Not started" (issue #39 stage 1a).
        self.run_lock_gate = threading.Lock()
        self._jobs: Dict[str, Job] = {}
        for raw in store.read("jobs.json", []):
            job = Job(**raw)
            if job.status not in FINISHED:
                job.status = INTERRUPTED
                job.finished = job.finished or time.time()
            self._jobs[job.id] = job
        self._persist()

    def log_path(self, job_id: str):
        return self.store.logs / f"job-{job_id}.log"

    def _persist(self) -> None:
        jobs = sorted(self._jobs.values(), key=lambda j: j.created)
        dropped, jobs = jobs[:-MAX_HISTORY], jobs[-MAX_HISTORY:]
        self._jobs = {j.id: j for j in jobs}
        self.store.write("jobs.json", [j.to_dict() for j in jobs])
        for job in dropped:
            try:
                # Through the checked logs/ descriptor, never a link
                # swapped in for logs/ (stage 3b).
                self.store.remove_log(f"job-{job.id}.log")
            except OSError:
                pass

    def list(self, limit: int = 30) -> List[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)[:limit]

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def current(self) -> Optional[Job]:
        with self._lock:
            return self._current.job if self._current else None

    def submit(self, kind: str, title: str, user: str, fn: JobFn, repo: str = "") -> Job:
        """Start fn in a thread. Raises Busy if a job is running."""
        with self._lock:
            if self._closed:
                raise Busy("the console is shutting down")
            if self._current is not None:
                raise Busy(f"'{self._current.job.title}' is still running")
            job = Job(id=time.strftime("%Y%m%d%H%M%S-") + secrets.token_hex(3), kind=kind, title=title, user=user, repo=repo)
            ctx = JobContext(self, job)
            self._current = ctx
            self._jobs[job.id] = job
            job.status = RUNNING
            job.started = time.time()
            try:
                self._persist()
                threading.Thread(target=self._run, args=(ctx, fn), name=f"job-{job.id}", daemon=True).start()
            except BaseException:
                # Roll back, or every later submit would see a phantom running job.
                self._current = None
                self._jobs.pop(job.id, None)
                ctx.close()
                raise
        return job

    def _run(self, ctx: JobContext, fn: JobFn) -> None:
        job = ctx.job
        status, summary = FAILED, ""
        try:
            ctx.log(f"== {job.title} (by {job.user})")
            status = SUCCEEDED
            with contextlib.ExitStack() as held:
                with self.run_lock_gate:
                    held.enter_context(self.store.run_lock(timeout=0))
                result = fn(ctx)
            if isinstance(result, JobResult):
                status = SUCCEEDED if result.ok else FAILED
                summary = result.summary
            elif isinstance(result, str):
                summary = result
            elif result is False:
                status = FAILED
        except Cancelled:
            status, summary = CANCELLED, "cancelled"
            ctx.log("Cancelled.")
        except CheckoutBusy as exc:
            # Stage 3d: the run lock was this job's; a repo's checkout lock
            # wasn't (another controllerd instance or process acts on it).
            status, summary = FAILED, str(exc)
            ctx.log(f"Busy: {exc}")
        except Busy as exc:
            status, summary = FAILED, str(exc)
            ctx.log(f"Not started: {exc} (a CLI run may be holding the lock)")
        except BaseException as exc:  # noqa: BLE001 - report every failure in the job log
            status, summary = FAILED, str(exc) or exc.__class__.__name__
            ctx.log(f"Failed: {summary}")
            if not isinstance(exc, EXPECTED):
                ctx.log(traceback.format_exc())
        finally:
            ctx.log(f"== {status}")
            ctx.close()
            with self._lock:
                job.status = status
                job.summary = redact.clean(summary) or job.summary  # saved in jobs.json (stage 4a)
                job.finished = time.time()
                self._current = None
                try:
                    self._persist()
                except OSError:
                    pass
            hook = self.on_finish
            if hook is not None:
                try:
                    hook(job)
                except Exception:  # noqa: BLE001 - the job's outcome is recorded already
                    pass

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            ctx = self._current
            if ctx is None or ctx.job.id != job_id:
                return False
        ctx.cancel.cancel()
        return True

    def cancel_current(self, reason: str = "", close: bool = False) -> Optional[JobContext]:
        with self._lock:
            if close:
                self._closed = True  # no job may start after shutdown began
            ctx = self._current
        if ctx is not None and not ctx.cancel.cancelled:
            ctx.cancel.cancel()
            if reason:
                # A stalled log write must not hold up shutdown.
                threading.Thread(target=ctx.log, args=(reason,), daemon=True).start()
        return ctx

    def shutdown(self, timeout: float = SHUTDOWN_WAIT) -> None:
        """Refuse new jobs, cancel the running one and wait for it, so its
        commands are stopped (or, for a merge/switch, finished) before the
        process exits and releases the run lock."""
        deadline = time.monotonic() + timeout
        ctx = self.cancel_current("Console is shutting down: cancelling.", close=True)
        if ctx is None:
            return
        while time.monotonic() < deadline:
            with self._lock:
                if self._current is not ctx:
                    return
            time.sleep(0.1)

    def read_log(self, job_id: str, offset: int = 0) -> tuple:
        """(the complete lines from offset on, the offset after them). An
        offset inside a line (a stream resumed at an id it didn't send, or
        past the end) is moved back to that line's start first (line_start),
        so that line comes whole: redact.clean works on whole lines, and a
        line's tail alone can hide what makes it a credential (stage 4a)."""
        try:
            fd = self.store.open_log(self.log_path(job_id).name, os.O_RDONLY)
        except FileNotFoundError:
            return "", offset
        with os.fdopen(fd, "rb") as fh:
            start = _line_start(fh, offset)
            fh.seek(start)
            data = fh.read()
        # Only hand out complete lines, so a stream never splits one.
        cut = data.rfind(b"\n") + 1
        return data[:cut].decode("utf-8", "replace"), start + cut

    def line_start(self, job_id: str, offset: int) -> int:
        """Where the line holding byte offset of the job's log starts (offset
        itself when a line starts there; the end of the log's last complete
        line for an offset past it): where a resumed stream reads from."""
        try:
            fd = self.store.open_log(self.log_path(job_id).name, os.O_RDONLY)
        except FileNotFoundError:
            return 0
        with os.fdopen(fd, "rb") as fh:
            return _line_start(fh, offset)
