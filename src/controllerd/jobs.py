"""Background jobs for the web console: one at a time, logged to data/logs."""

from __future__ import annotations

import secrets
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional

from .dockerctl import DockerError
from .gitrepo import GitError
from .ops import ActionError
from .procs import Cancelled, CancelToken
from .store import Busy, Store

# Failures with a clear message; anything else also logs its traceback.
EXPECTED = (ActionError, GitError, DockerError)

QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED, INTERRUPTED = (
    "queued", "running", "succeeded", "failed", "cancelled", "interrupted",
)
FINISHED = {SUCCEEDED, FAILED, CANCELLED, INTERRUPTED}
MAX_HISTORY = 200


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
        self._fh = open(manager.log_path(job.id), "a", buffering=1, errors="replace")
        self._lock = threading.Lock()

    def log(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            for part in str(line).splitlines() or [""]:
                self._fh.write(f"{stamp} {part}\n")

    def close(self) -> None:
        self._fh.close()


JobFn = Callable[[JobContext], Optional[str]]


class JobManager:
    def __init__(self, store: Store) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._current: Optional[JobContext] = None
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
        jobs = sorted(self._jobs.values(), key=lambda j: j.created)[-MAX_HISTORY:]
        self._jobs = {j.id: j for j in jobs}
        self.store.write("jobs.json", [j.to_dict() for j in jobs])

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
            if self._current is not None:
                raise Busy(f"'{self._current.job.title}' is still running")
            job = Job(id=time.strftime("%Y%m%d%H%M%S-") + secrets.token_hex(3), kind=kind, title=title, user=user, repo=repo)
            ctx = JobContext(self, job)
            self._current = ctx
            self._jobs[job.id] = job
            job.status = RUNNING
            job.started = time.time()
            self._persist()
        threading.Thread(target=self._run, args=(ctx, fn), name=f"job-{job.id}", daemon=True).start()
        return job

    def _run(self, ctx: JobContext, fn: JobFn) -> None:
        job = ctx.job
        ctx.log(f"== {job.title} (by {job.user})")
        status, summary = SUCCEEDED, ""
        try:
            with self.store.run_lock(timeout=0):
                result = fn(ctx)
            if isinstance(result, str):
                summary = result
            elif result is False:
                status = FAILED
        except Cancelled:
            status, summary = CANCELLED, "cancelled"
            ctx.log("Cancelled.")
        except Busy as exc:
            status, summary = FAILED, str(exc)
            ctx.log(f"Not started: {exc} (a CLI run may be holding the lock)")
        except Exception as exc:  # noqa: BLE001 - report every failure in the job log
            status, summary = FAILED, str(exc)
            ctx.log(f"Failed: {exc}")
            if not isinstance(exc, EXPECTED):
                ctx.log(traceback.format_exc())
        ctx.log(f"== {status}")
        ctx.close()
        with self._lock:
            job.status = status
            job.summary = summary or job.summary
            job.finished = time.time()
            self._current = None
            self._persist()

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            ctx = self._current
            if ctx is None or ctx.job.id != job_id:
                return False
        ctx.cancel.cancel()
        return True

    def read_log(self, job_id: str, offset: int = 0) -> tuple:
        try:
            with open(self.log_path(job_id), "rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except FileNotFoundError:
            return "", offset
        # Only hand out complete lines, so a stream never splits one.
        cut = data.rfind(b"\n") + 1
        return data[:cut].decode("utf-8", "replace"), offset + cut
