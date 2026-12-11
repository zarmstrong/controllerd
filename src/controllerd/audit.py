"""The audit log: who did what, as JSON lines in `audit.log` in the data
directory (stdlib only: the bare CLI appends its own entries and reads the
log for `controllerd audit`; nothing here starts a thread at import).

One line per entry:

    {"t": unix time, "event": str, "user": str or null, "client": str or null,
     "detail": str or null}

Values are printable text only, cut to fixed lengths. Written through the
data directory's checks (the directory opened and checked, the file opened
in it with O_NOFOLLOW, this user's, made 0600), appended with one write per
line (O_APPEND: lines from the console and the CLI don't mix within a line).
At ROTATE_AT bytes the file becomes `audit.log.1` (one older generation,
replacing the previous one) under `audit.log.lock` held exclusive; every
append opens and writes audit.log under that lock held shared, so no entry
lands on a file rotated away meanwhile. Both waits are bounded: a rotation
that can't get the lock is skipped (the next append tries again), an
append that can't get it raises Busy and its entries count as dropped. An
append also flocks audit.log itself (bounded) while it looks at the last
byte and writes: a file left without a final newline by a write cut short
gets one first, so an entry never merges with a partial line. Readers
hold audit.log.lock shared across both files (bounded; past the wait they
read anyway and say the result may be incomplete). A line whose "t" is
outside 0..MAX_TIME (sessions.MAX_TIME) is malformed and skipped.

The console writes through AuditLog: a daemon writer thread fed by a bounded
queue, so a request never waits for the disk; a full queue or a failed
write drops the entry and counts it, and the count is written as a
`dropped` entry when a write next succeeds (it stays counted until that
line is written whole). The log is not tamper-proof: whoever can write the
data directory can change it.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import queue
import threading
import time
from typing import Callable, List, Optional

from . import storage
from .sessions import MAX_TIME
from .store import Busy as StoreBusy

FILE = "audit.log"
OLD = "audit.log.1"
ROTATE_AT = 5 * 1024 * 1024  # bytes
ROTATE_LOCK_WAIT = 2.0  # seconds a rotation waits for audit.log.lock (else it appends and tries next time)
APPEND_LOCK_WAIT = 2.0  # seconds an append waits for audit.log.lock shared (else its entries count as dropped)
READ_LOCK_WAIT = 2.0  # seconds a read waits for audit.log.lock shared (else it reads anyway: may be incomplete)
QUEUE_MAX = 1000  # entries waiting for the writer; more are dropped and counted
FLUSH_WAIT = 3.0  # seconds the shutdown waits for queued entries
READ_MAX = 6 * 1024 * 1024  # bytes read from the end of each file
EVENT_MAX, USER_MAX, CLIENT_MAX, DETAIL_MAX = 40, 64, 100, 300

_LABEL = "the data directory"


def _text(value, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return text[:limit]


def entry(event: str, user=None, client=None, detail=None, t: Optional[float] = None) -> dict:
    """One audit entry, cleaned (printable, bounded)."""
    return {"t": int(time.time() if t is None else t), "event": _text(event, EVENT_MAX) or "unknown",
            "user": _text(user, USER_MAX), "client": _text(client, CLIENT_MAX), "detail": _text(detail, DETAIL_MAX)}


def line_of(item: dict) -> bytes:
    return (json.dumps(item, ensure_ascii=True, separators=(",", ":"), sort_keys=False) + "\n").encode("ascii")


def _open_dir(store) -> int:
    return storage.open_dir(str(store.dir), f"{_LABEL} {store.dir}")


def _open_log(dfd: int) -> int:
    # Read and write: the append looks at the file's last byte (pread).
    return storage.open_file(FILE, os.O_RDWR | os.O_APPEND, f"{FILE} in the data directory", create=True,
                             dir_fd=dfd)


class Busy(OSError):
    """audit.log.lock was held (by a rotation) past APPEND_LOCK_WAIT, or
    audit.log itself by another append that long: the entries weren't
    written (the caller counts them as dropped)."""


class ShortWrite(OSError):
    """An append failed after `written` entries were written whole: the
    next line was written only in part (a full disk, a size limit) or not
    at all, and the rest weren't. A partial line never merges with the next
    append's entry (that one starts on a new line)."""

    def __init__(self, written: int) -> None:
        super().__init__(errno.EIO, "short write to the audit log")
        self.written = written


class Entries(list):
    """What read() found, newest first. complete: False when audit.log.lock
    stayed held past READ_LOCK_WAIT and the files were read anyway (a
    rotation meanwhile can repeat or leave out entries)."""

    complete = True


def _lock_tail(fd: int) -> None:
    """flock audit.log's open description exclusively (each append opens
    its own, so this excludes other threads and processes), bounded by
    APPEND_LOCK_WAIT: the look at the last byte and the writes are one step
    against other appends. Busy when it stays held."""
    deadline = time.monotonic() + APPEND_LOCK_WAIT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
        if time.monotonic() >= deadline:
            raise Busy(errno.EAGAIN, f"{FILE} was held by another append past {APPEND_LOCK_WAIT:g} s; "
                                     "the entries weren't written")
        time.sleep(0.01)


def _ends_mid_line(fd: int) -> bool:
    """Whether audit.log ends without a newline (a write cut short)."""
    size = os.fstat(fd).st_size
    return size > 0 and os.pread(fd, 1, size - 1) != b"\n"


def _rotate(store, dfd: int) -> None:
    """audit.log -> audit.log.1 (replacing it), under audit.log.lock held
    EXCLUSIVE (no append is between opening audit.log and writing to it
    meanwhile), if audit.log is still over the size once the lock is held.
    A busy lock skips the rotation (the next append tries again)."""
    try:
        with store.lock(FILE, timeout=ROTATE_LOCK_WAIT):
            try:
                st = os.lstat(FILE, dir_fd=dfd)
            except FileNotFoundError:
                return
            if st.st_size < ROTATE_AT:
                return  # another process rotated it meanwhile
            try:
                old = os.lstat(OLD, dir_fd=dfd)
            except FileNotFoundError:
                old = None
            if old is not None:
                storage.check_stat(old, f"{OLD} in the data directory", storage.FILE)
            storage.check_stat(st, f"{FILE} in the data directory", storage.FILE)
            os.replace(FILE, OLD, src_dir_fd=dfd, dst_dir_fd=dfd)
    except StoreBusy:
        return


def _size(dfd: int) -> int:
    try:
        return os.lstat(FILE, dir_fd=dfd).st_size
    except FileNotFoundError:
        return 0


def append(store, items: List[dict]) -> None:
    """Append entries to audit.log (one write per line), rotating it first
    when it has reached ROTATE_AT. The descriptor is opened and written
    under audit.log.lock held SHARED (appends from the console and the CLI
    at once; a rotation takes it exclusive): no rotation can move audit.log
    away between the open and the write, so a written entry is never left
    on an unlinked file by two rotations meanwhile. An entry never merges
    with a line an earlier write left incomplete: with audit.log itself
    flocked (other appends wait, bounded), a file that doesn't end in a
    newline gets one before the first entry. Raises OSError
    (storage.StorageError included; Busy when a lock stayed held past
    APPEND_LOCK_WAIT; ShortWrite, which says how many entries were written
    whole) when it can't: the caller counts the entries as dropped or says
    so, never loses them silently."""
    if not items:
        return
    dfd = _open_dir(store)
    try:
        if _size(dfd) >= ROTATE_AT:
            _rotate(store, dfd)  # exclusive, bounded; a busy lock skips it
        try:
            with store.lock(FILE, timeout=APPEND_LOCK_WAIT, shared=True):
                fd = _open_log(dfd)
                try:
                    lines = [line_of(item) for item in items]
                    _lock_tail(fd)  # released with the descriptor
                    for i, data in enumerate(lines):
                        if i == 0 and _ends_mid_line(fd):
                            data = b"\n" + data
                        try:
                            n = os.write(fd, data)
                        except OSError as exc:
                            if i == 0:
                                raise
                            raise ShortWrite(i) from exc  # the earlier ones are written whole
                        if n != len(data):
                            raise ShortWrite(i)
                finally:
                    os.close(fd)
        except StoreBusy:
            raise Busy(errno.EAGAIN, f"{FILE}.lock was held past {APPEND_LOCK_WAIT:g} s; "
                                     "the entries weren't written") from None
    finally:
        os.close(dfd)


# -- reading -----------------------------------------------------------------------------

def _tail(store, dfd: int, name: str) -> List[bytes]:
    """The complete lines of the last READ_MAX bytes of name (oldest first)."""
    try:
        fd = storage.open_file(name, os.O_RDONLY, f"{name} in the data directory", dir_fd=dfd)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        start = max(0, size - READ_MAX)
        fh.seek(start)
        data = fh.read(READ_MAX)
    lines = data.split(b"\n")
    if start > 0 and lines:
        lines = lines[1:]  # cut mid-line
    return [line for line in lines if line.strip()]


def parse(raw: bytes) -> Optional[dict]:
    """One line as an entry, or None if it isn't a well-formed one."""
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    t, event = value.get("t"), value.get("event")
    if isinstance(t, bool) or not isinstance(t, int) or not 0 <= t <= MAX_TIME or not isinstance(event, str) \
            or not event:
        return None  # a time outside 0..MAX_TIME is malformed (it may not even format as a date)
    out = {"t": t, "event": _text(event, EVENT_MAX)}
    for name, limit in (("user", USER_MAX), ("client", CLIENT_MAX), ("detail", DETAIL_MAX)):
        v = value.get(name)
        if v is not None and not isinstance(v, str):
            return None
        out[name] = _text(v, limit)
    return out


def read(store, limit: int = 50, user: Optional[str] = None) -> Entries:
    """The newest entries first (audit.log, then audit.log.1), at most
    limit, only user's if given; malformed lines are skipped. Both files
    are read under audit.log.lock held SHARED (as appends hold it), so no
    rotation moves audit.log to audit.log.1 between the two reads (which
    would show one generation twice and leave out the one before). If the
    lock stays held past READ_LOCK_WAIT (a rotation stuck elsewhere), or
    can't be opened, the files are read anyway and the result's
    `complete` is False: callers say it may be incomplete."""
    out = Entries()
    if limit <= 0:
        return out
    dfd = _open_dir(store)
    try:
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(store.lock(FILE, timeout=READ_LOCK_WAIT, shared=True))
            except storage.StorageError:
                raise  # an unsafe lock entry: refused, as every data file is
            except (StoreBusy, OSError):
                out.complete = False
            for name in (FILE, OLD):
                for raw in reversed(_tail(store, dfd, name)):
                    item = parse(raw)
                    if item is None or (user is not None and item["user"] != user):
                        continue
                    out.append(item)
                    if len(out) >= limit:
                        return out
    finally:
        os.close(dfd)
    return out


INCOMPLETE = ("audit.log.lock was held by another process (a rotation), so the log was read without it: "
              "entries may be missing or repeated")


def format_entry(item: dict) -> str:
    """One entry as the CLI prints it (the values are printable already)."""
    try:  # parse() bounds t to 0..MAX_TIME, which formats; never raise on output anyway
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item["t"]))
    except (TypeError, ValueError, OverflowError, OSError):
        when = str(item.get("t"))
    parts = [when, item["event"]]
    if item.get("user") is not None:
        parts.append(f"user={item['user']}")
    if item.get("client") is not None:
        parts.append(f"client={item['client']}")
    if item.get("detail") is not None:
        parts.append(f"({item['detail']})")
    return "  ".join(parts)


# -- the console's writer ------------------------------------------------------------------

class AuditLog:
    """The console's audit entries: record() never blocks and never raises;
    a daemon thread appends them (see the module docstring)."""

    def __init__(self, store, log=None, write: Optional[Callable[[List[dict]], None]] = None,
                 queue_max: int = QUEUE_MAX, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.log = log
        self._write = write if write is not None else (lambda items: append(store, items))
        self._clock = clock
        self._queue: "queue.Queue[Optional[dict]]" = queue.Queue(maxsize=queue_max)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._dropped = 0
        self.written = 0  # entries written (tests)

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    def record(self, event: str, user=None, client=None, detail=None) -> None:
        try:
            item = entry(event, user, client, detail, self._clock())
        except Exception:  # noqa: BLE001 - never fails a request
            with self._lock:
                self._dropped += 1
            return
        with self._lock:
            if not self._ensure_thread():
                self._dropped += 1
                return
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                self._dropped += 1

    def _ensure_thread(self) -> bool:
        if self._thread is not None:
            return True
        thread = threading.Thread(target=self._run, name="audit-log", daemon=True)
        try:
            thread.start()
        except RuntimeError:  # no thread to be had: counted, tried again with the next entry
            return False
        self._thread = thread
        return True

    def _run(self) -> None:
        from .procs import block_stop_signals

        block_stop_signals()  # stops go to the main thread
        while True:
            item = self._queue.get()
            try:
                self._one(item)
            except Exception:  # noqa: BLE001 - the writer outlives any one entry
                pass
            finally:
                self._queue.task_done()

    def _one(self, item: Optional[dict]) -> None:
        """One write: the entry, after a `dropped` line for what is counted.
        The count is taken off only once its line was written whole (a
        write that failed part-way says how many lines were: ShortWrite);
        entries counted meanwhile stay counted."""
        with self._lock:
            dropped = self._dropped
        batch = [] if item is None else [item]
        if dropped:
            batch.insert(0, entry("dropped", detail=f"{dropped} entries", t=self._clock()))
        if not batch:
            return
        try:
            self._write(batch)
            done, failure = len(batch), None
        except Exception as exc:  # noqa: BLE001 - counted, never raised
            done, failure = (exc.written if isinstance(exc, ShortWrite) else 0), exc
        with self._lock:
            if dropped and done >= 1:
                self._dropped -= dropped  # its line is in the file
            if item is not None and done < len(batch):
                self._dropped += 1  # the entry (the batch's last line) isn't
        self.written += done
        if failure is not None and self.log is not None:
            self.log.event("audit", "write", f"couldn't write {FILE} ({type(failure).__name__}); entries counted "
                                              "as dropped")

    def flush(self, timeout: float = FLUSH_WAIT) -> bool:
        """Wait at most timeout seconds for the queued entries (and a
        `dropped` line for any counted) to be written; at shutdown, off the
        event loop. False if the writer is still busy then."""
        end = time.monotonic() + timeout
        # Twice: a write that fails while the first pass waits counts a drop
        # the first pass couldn't see; the second pass writes its line.
        for _ in range(2):
            with self._lock:
                if self._dropped and self._thread is not None:
                    try:
                        self._queue.put_nowait(None)  # the dropped line, when it can be written
                    except queue.Full:
                        pass
            while self._queue.unfinished_tasks:
                if time.monotonic() >= end:
                    return False
                time.sleep(0.01)
            with self._lock:
                if not self._dropped:
                    return True
        # Drained: False is only for a writer still busy. A count left here
        # (the writes keep failing) is still reported when one succeeds.
        return True


__all__ = ["AuditLog", "Busy", "Entries", "FILE", "INCOMPLETE", "OLD", "ROTATE_AT", "ShortWrite", "append", "entry",
           "format_entry", "parse", "read"]
