"""The results file: created exclusively at the start, replaced atomically
after every step (so a cancelled run still leaves what it got to), redacted
twice: every string as it is recorded, and the serialized document as a
whole before it is written."""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .errors import Refusal
from .runner import REDACTED, Redactor

PASS, FAIL, SKIP = "pass", "fail", "skip"
SCHEMA = 1


@dataclass
class StepResult:
    name: str
    status: str
    seconds: float
    detail: str
    doc: str = ""


@dataclass
class Results:
    path: Path
    redact: Redactor
    fd: int
    doc: Dict[str, object] = field(default_factory=dict)
    steps: List[StepResult] = field(default_factory=list)
    write_error: str = ""  # the last failed write, if any (the file keeps the previous document)

    @classmethod
    def create(cls, path: Path, redact: Redactor) -> "Results":
        """Open --results exclusively: an existing file (or symlink) is refused."""
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        except FileExistsError:
            raise Refusal("results-path", f"{path} already exists; results are never overwritten") from None
        except OSError as exc:
            raise Refusal("results-path", f"cannot create {path}: {exc.strerror}") from None
        return cls(Path(path), redact, fd)

    def record(self, name: str, status: str, seconds: float, detail: str, doc: str = "") -> StepResult:
        step = StepResult(name, status, round(seconds, 1), self.redact(detail)[:2000], doc.strip())
        self.steps.append(step)
        self.write()
        return step

    def get(self, name: str) -> Optional[StepResult]:
        for s in self.steps:
            if s.name == name:
                return s
        return None

    def render(self) -> str:
        doc = dict(self.doc)
        doc["schema"] = SCHEMA
        doc["steps"] = [asdict(s) for s in self.steps]
        text = json.dumps(self.redact.scrub(doc), indent=2, sort_keys=True)
        # Belt and braces: nothing the harness generated survives, however
        # it got into the document (escaping, a key, a nested value).
        for value in sorted(self.redact.leaks(text), key=len, reverse=True):
            text = text.replace(value, REDACTED)
        return text + "\n"

    def write(self) -> None:
        """Replace the file atomically (a temporary file in the same
        directory, then rename): a failed or interrupted write leaves the
        previous complete document, never a truncated one. A failure is
        remembered (write_error), not raised: the run, and above all its
        teardown, go on, and the verdict turns to fail."""
        data = self.render().encode()
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            try:
                os.unlink(tmp)  # a leftover of an earlier failed write of ours
            except FileNotFoundError:
                pass
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
            try:
                view = memoryview(data)
                while view:  # os.write may write only a prefix (disk full, quota): finish it or raise
                    n = os.write(fd, view)
                    if n <= 0:
                        raise OSError(f"writing {tmp} made no progress")
                    view = view[n:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
        except OSError as exc:
            self.write_error = f"{type(exc).__name__}: {exc}"
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass

    def summary(self) -> str:
        lines = [f"controllerd qualification {self.doc.get('run_id', '?')} at {str(self.doc.get('revision', {}).get('sha', '?'))[:12]}"]
        for s in self.steps:
            lines.append(f"  {s.status.upper():4}  {s.name:<20} {s.seconds:7.1f}s  {s.detail.splitlines()[0] if s.detail else ''}")
        lines.append(f"verdict: {self.doc.get('verdict', '?')} (exit {self.doc.get('exit_code', '?')}); results: {self.path}")
        return self.redact("\n".join(lines))


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
