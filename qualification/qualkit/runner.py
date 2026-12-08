"""The one way the harness runs commands: argv lists (never a shell), a
timeout bounded by the run's deadline, captured output, redacted logging."""

from __future__ import annotations

import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence
from urllib.parse import quote, quote_plus

from .errors import CommandTimeout, DeadlineExceeded

REDACTED = "[redacted]"


class _Shield:
    depth = 0
    pending: Optional[BaseException] = None


def defer(exc: BaseException) -> bool:
    """Called by the signal handlers: inside shielded(), keep exc (the first
    one) to raise when the section ends and return True; else False."""
    if _Shield.depth:
        if _Shield.pending is None:
            _Shield.pending = exc
        return True
    return False


@contextmanager
def shielded():
    """A section the signal handlers must not interrupt (starting a child
    process): what they raise is deferred to its end."""
    _Shield.depth += 1
    try:
        yield
    finally:
        _Shield.depth -= 1
        if _Shield.depth == 0 and _Shield.pending is not None:
            exc, _Shield.pending = _Shield.pending, None
            raise exc


class _BackgroundWriter:
    """Lines to a file descriptor (stderr for the log, stdout for the
    summary) from a daemon thread through a bounded queue, so a pipe nobody
    drains (a stalled reader) never blocks the run, its teardown or its exit:
    when the queue is full, lines are dropped. The thread writes with
    os.write on the raw descriptor, never through sys.stderr/sys.stdout: a
    thread stuck inside a buffered stream's write holds its lock, and the
    interpreter aborts at exit when it finds that lock taken."""

    def __init__(self, fd: int, maxsize: int = 10000, write: Callable[[int, bytes], int] = os.write) -> None:
        self._fd = fd
        self._write = write
        self._queue: "queue.Queue[bytes]" = queue.Queue(maxsize=maxsize)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def __call__(self, line: str) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._drain, name=f"qualify-out-{self._fd}", daemon=True)
                self._thread.start()
        try:
            self._queue.put_nowait((line + "\n").encode("utf-8", "replace"))
        except queue.Full:
            pass

    def _drain(self) -> None:
        while True:
            data = self._queue.get()
            try:
                view = memoryview(data)
                while view:
                    n = self._write(self._fd, view)
                    if n <= 0:
                        break
                    view = view[n:]
            except (OSError, ValueError):
                pass
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 5.0) -> None:
        """Wait (bounded) for queued lines to be written, e.g. before exit."""
        end = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < end:
            time.sleep(0.05)


STDERR_LOG = _BackgroundWriter(2)
STDOUT_OUT = _BackgroundWriter(1)


def _never_raises(log: Callable[[str], None]) -> Callable[[str], None]:
    """Logging must never stop the run or its teardown (stderr closed, a
    broken pipe when the output is piped through head, ...)."""
    if getattr(log, "_never_raises", False):
        return log

    def safe(line: str) -> None:
        try:
            log(line)
        except (OSError, ValueError):
            pass

    safe._never_raises = True  # type: ignore[attr-defined]
    return safe


class Deadline:
    """A monotonic deadline. budget() bounds a command's timeout by what is
    left, and raises DeadlineExceeded once nothing is."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = float(seconds)
        self._clock = clock
        self._end = clock() + self.seconds

    def remaining(self) -> float:
        return self._end - self._clock()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def check(self, what: str = "") -> None:
        if self.expired():
            raise DeadlineExceeded(f"deadline of {int(self.seconds)}s exceeded" + (f" ({what})" if what else ""))

    def budget(self, timeout: float, what: str = "") -> float:
        self.check(what)
        return max(0.1, min(float(timeout), self.remaining()))

    def sleep(self, seconds: float) -> None:
        """Sleep, but never past the deadline (and raise once it is reached)."""
        self.check()
        time.sleep(max(0.0, min(seconds, self.remaining())))
        self.check()


class Redactor:
    """Replaces values the harness generated or read (passwords, cookies,
    CSRF tokens, session.key, env values) with [redacted], plus patterns for
    the session cookie, CSRF fields and password fields whatever their value."""

    MIN_LEN = 6  # shorter values ("0", "UTC") would redact ordinary words

    _PATTERNS = (
        (re.compile(r"(controllerd_session=)[^;\s\"'&]+"), r"\1" + REDACTED),
        (re.compile(r"""(name=["']csrf["']\s+value=["'])[^"']*"""), r"\1" + REDACTED),
        (re.compile(r"(\bcsrf=)[^&\s\"']+"), r"\1" + REDACTED),
        (re.compile(r"(\bx-csrf-token:\s*)\S+", re.IGNORECASE), r"\1" + REDACTED),
        (re.compile(r"(\bpassword=)[^&\s\"']+", re.IGNORECASE), r"\1" + REDACTED),
        (re.compile(r"(\bcookie:\s*)[^\r\n]+", re.IGNORECASE), r"\1" + REDACTED),
        (re.compile(r"(\bset-cookie:\s*)[^\r\n]+", re.IGNORECASE), r"\1" + REDACTED),
        (re.compile(r"scrypt\$[^\s\"',}]+"), "scrypt$" + REDACTED),
    )

    def __init__(self) -> None:
        self._values: set = set()

    def add(self, value: Optional[str]) -> None:
        if not value:
            return
        value = str(value)
        for v in {value, value.strip(), quote(value, safe=""), quote_plus(value)}:
            if len(v) >= self.MIN_LEN:
                self._values.add(v)
                # As JSON would write it.
                esc = v.replace("\\", "\\\\").replace('"', '\\"')
                if esc != v:
                    self._values.add(esc)

    def add_all(self, values: Iterable[str]) -> None:
        for v in values:
            self.add(v)

    def __contains__(self, value: str) -> bool:
        return value in self._values

    def __call__(self, text) -> str:
        if text is None:
            return ""
        text = str(text)
        for v in sorted(self._values, key=len, reverse=True):
            if v in text:
                text = text.replace(v, REDACTED)
        for pattern, repl in self._PATTERNS:
            text = pattern.sub(repl, text)
        return text

    def scrub(self, obj):
        """A copy of a JSON-able structure with every string redacted (keys included)."""
        if isinstance(obj, dict):
            return {self(k): self.scrub(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.scrub(v) for v in obj]
        if isinstance(obj, str):
            return self(obj)
        return obj

    def leaks(self, text: str) -> List[str]:
        """Which generated values (if any) still occur in text (for the final check)."""
        return [v for v in self._values if v in text]


@dataclass
class Result:
    argv: List[str]
    code: int
    out: str
    err: str
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.code == 0

    def tail(self, redact: Callable[[str], str], lines: int = 12) -> str:
        text = (self.err.strip() or self.out.strip())
        return redact("\n".join(text.splitlines()[-lines:]))


def clean_env(base: Optional[Dict[str, str]] = None, home: str = "/root") -> Dict[str, str]:
    """The environment for every command: an allowlist. No DOCKER_*,
    COMPOSE_*, GIT_* (beyond the two set here), tokens or proxies reach
    docker or git; git ignores system/global config."""
    base = dict(os.environ if base is None else base)
    env = {k: base[k] for k in ("PATH", "LANG", "LC_ALL", "TERM") if k in base}
    env.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    env["HOME"] = home
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


class Runner:
    """Runs argv lists with a timeout bounded by the deadline. Output is kept
    as produced (callers parse it); everything logged or recorded goes
    through the redactor. A command that outlives its timeout, or is
    interrupted, is stopped with its whole process group."""

    GRACE = 10.0

    def __init__(
        self,
        deadline: Deadline,
        redact: Redactor,
        env: Optional[Dict[str, str]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.deadline = deadline
        self.redact = redact
        self.env = clean_env() if env is None else env
        self.log = _never_raises(log or STDERR_LOG)

    def with_deadline(self, deadline: Deadline) -> "Runner":
        return Runner(deadline, self.redact, self.env, self.log)

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float = 120.0,
        input: Optional[str] = None,
        cwd: Optional[str] = None,
        quiet: bool = False,
        log_input: bool = False,
    ) -> Result:
        if isinstance(argv, (str, bytes)) or not all(isinstance(a, str) for a in argv):
            raise TypeError("argv must be a list of strings (never a shell string)")
        argv = list(argv)
        budget = self.deadline.budget(timeout, argv[0] if argv else "")
        if not quiet:
            self.log("$ " + self.redact(shlex.join(argv)) + (f"  (in {cwd})" if cwd else ""))
        started = time.monotonic()
        proc: Optional[subprocess.Popen] = None
        try:
            # A signal (or the deadline alarm) landing while Popen starts the
            # child would raise before `proc` is bound, and the child would
            # escape _stop(): the handlers defer it until `proc` is set.
            with shielded():
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=self.env,
                    start_new_session=True,  # its own group: stopped as a whole
                )
            out, err = proc.communicate(input=input.encode() if input is not None else None, timeout=budget)
        except subprocess.TimeoutExpired:
            self._stop(proc)
            self.deadline.check(f"while running {argv[0]}")
            raise CommandTimeout(f"{self.redact(shlex.join(argv[:4]))} ... timed out after {int(budget)}s") from None
        except BaseException:
            if proc is not None:
                self._stop(proc)
            raise
        res = Result(argv, proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"),
                     time.monotonic() - started)
        if not res.ok and not quiet:
            self.log(f"  exit {res.code}: {res.tail(self.redact, 6)}")
        return res

    def _stop(self, proc: subprocess.Popen) -> None:
        """Stop the command's whole process group: SIGTERM, then SIGKILL to
        the group once the grace period ends, even if the group leader has
        already exited. A descendant that ignores SIGTERM keeps the group
        alive after its leader is gone, and must not go on changing fixture
        resources while teardown runs."""
        pgid = proc.pid  # start_new_session: the leader's pid is the group id
        try:
            self._signal_group(pgid, signal.SIGTERM)
            end = time.monotonic() + self.GRACE
            try:
                proc.wait(timeout=self.GRACE)
            except subprocess.TimeoutExpired:
                pass
            while self._group_alive(pgid) and time.monotonic() < end:
                time.sleep(0.1)
        finally:
            # Also when a signal (Interrupted) or the alarm lands during the
            # grace wait: the group is killed before that propagates. The
            # handlers raise only once, so this part is not interrupted.
            self._signal_group(pgid, signal.SIGKILL)
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                pass
            try:
                proc.communicate(timeout=1)
            except Exception:  # noqa: BLE001 - pipes of a killed group
                pass

    @staticmethod
    def _signal_group(pgid: int, sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    @staticmethod
    def _group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
