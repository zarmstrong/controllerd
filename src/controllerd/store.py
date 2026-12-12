"""On-disk state shared by the CLI and the web console (data_dir).

Every entry point checks the directory first (storage.preflight, or
serve's startup) and builds a Store only once it passed. Each file is
checked again as it is opened (storage.open_file: no links, this user's,
not group- or world-writable), so a swap after the check is refused too.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import fnmatch
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Tuple

from . import storage

# The most bytes read_bytes reads of a data file by default (target-binding.json
# and instance.json among them): a larger one is refused, never read.
READ_LIMIT = 4 << 20


def encode(data: Any) -> str:
    """A JSON document as Store writes it (ASCII: its length is its size in bytes)."""
    return json.dumps(data, indent=2, sort_keys=True)


# Store.update's fn returns this when nothing changed: no write.
UNCHANGED = object()


class Busy(Exception):
    """Another controllerd run holds the lock."""


class TooLarge(storage.StorageError):
    """read_bytes: a data file larger than what is read back (label: the
    file as messages name it; size: its size in bytes; limit: the bound).
    binding.py reads it as a damaged binding or instance.json."""

    def __init__(self, label: str, size: int, limit: int) -> None:
        super().__init__(f"{label} is larger than {limit} bytes ({size} bytes)")
        self.label, self.size, self.limit = label, size, limit


# A data file's text as Store.write writes it (callers that bound a file's
# size measure this): encode() itself.
dumps = encode


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    """Replace path with text (a temp file in the same directory, renamed
    over it). The directory must exist; what path holds now must be a
    regular file of this user's (storage.replaceable), never a link."""
    path = Path(path)
    storage.replaceable(path, f"{path.name} in the data directory")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".")
    try:
        os.fchmod(fd, mode)
        # A chmod some filesystems report as done but ignore (CIFS without
        # Unix extensions): never write a file looser than asked.
        got = stat.S_IMODE(os.fstat(fd).st_mode)
        if got != mode:
            raise storage.StorageError(f"{path.name} in the data directory would be mode {got:04o}, not "
                                       f"{mode:04o} (the filesystem ignored chmod)")
        fh = os.fdopen(fd, "w")
        fd = -1  # fh owns (and closes) it now
        with fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:  # failed before fh owned it: never leak the descriptor
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _flock_at(path: str, label: str, timeout: Optional[float], cancel=None, shared: bool = False) -> Iterator[None]:
    """Store._flock's lock (path: the lock file), without a Store. shared:
    a shared (LOCK_SH) lock, which other shared holders may hold at once
    and an exclusive one excludes."""
    fd = storage.open_file(path, os.O_RDWR, label, create=True)
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    try:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if deadline is not None and time.monotonic() >= deadline:
                    raise Busy("another controllerd run is in progress") from None
                if cancel is not None:
                    cancel.check()
                pause = 0.25 if deadline is None else max(0.0, min(0.25, deadline - time.monotonic()))
                wait = getattr(cancel, "wait", None)
                if wait is not None:
                    wait(pause)  # a cancel ends the pause at once (checked above next round)
                else:
                    time.sleep(pause)
        if cancel is not None and cancel.cancelled:
            # Cancelled while waiting, and the holder let go before the next
            # try: the lock is ours, but the caller must not go on (shutdown
            # began). Released (here, and by the close below) as the wait would.
            fcntl.flock(fd, fcntl.LOCK_UN)
            cancel.check()
        yield
    finally:
        os.close(fd)


KEY_LOCK_BUSY = "session.key.lock is held by another process; the session key can't be created yet"


@contextlib.contextmanager
def session_key_lock(data_dir, timeout: Optional[float] = None, cancel=None) -> Iterator[None]:
    """session.key.lock in data_dir, held (no Store, so nothing else is
    created: serve's startup takes it before storage.prepare() writes
    anything). Opening it creates the file only when it is missing, and
    then nobody holds it. Past timeout: StorageError (KEY_LOCK_BUSY);
    cancel ends the wait with procs.Cancelled, also when the lock was got
    after the cancel (released again, the body never runs)."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(_flock_at(os.path.join(os.fspath(data_dir), "session.key.lock"),
                                         "session.key.lock in the data directory", timeout, cancel))
        except Busy:
            raise storage.StorageError(KEY_LOCK_BUSY) from None
        yield


class Store:
    def __init__(self, data_dir: Path, create: bool = True, ident: Tuple[int, int] = (0, 0)) -> None:
        self.dir = Path(data_dir)
        self.logs = self.dir / "logs"
        # The entry points refuse a missing data directory before a Store
        # exists (storage.preflight), and build theirs with create=False: a
        # directory gone since the check (renamed during a restore) is
        # refused, never recreated empty. A Store built directly (tests,
        # tools) still gets the last component, never its parents (stage 3b).
        if not create:
            # lstat, not isdir: the checked (resolved) path replaced since by
            # a link, or by a directory that isn't this user's private one,
            # is refused, never followed (stage 3b). Whoever can replace it
            # controls its parent; this narrows the window to the open below.
            try:
                st = os.lstat(self.dir)
            except FileNotFoundError:
                raise storage.StorageError(storage.missing_message(str(self.dir))) from None
            storage.check_stat(st, f"the data directory {self.dir}", storage.DIR)
            if ident != (0, 0) and (st.st_dev, st.st_ino) != ident:
                raise storage.StorageError(f"the data directory {self.dir} was replaced since it was checked "
                                           "(another directory is there now)")
            if stat.S_IMODE(st.st_mode) & 0o077:
                raise storage.StorageError(f"the data directory {self.dir} is no longer private "
                                           f"(mode {stat.S_IMODE(st.st_mode):04o}) since it was checked")
        else:
            try:
                os.mkdir(self.dir, storage.DIR_MODE)
                os.chmod(self.dir, storage.DIR_MODE)
            except FileExistsError:
                pass
            except FileNotFoundError:
                raise storage.StorageError(storage.missing_message(str(self.dir))) from None
        os.close(storage.ensure_dir(self.dir, "logs", "logs/ in the data directory"))

    def _path(self, name: str) -> str:
        return os.path.join(str(self.dir), name)

    @staticmethod
    def _label(name: str) -> str:
        return f"{name} in the data directory"

    # -- locks --------------------------------------------------------------
    def _flock(self, name: str, timeout: Optional[float], cancel=None, shared: bool = False):
        """timeout None = wait forever, 0 = fail at once. cancel (a CancelToken)
        ends the wait with Cancelled. The lock file is opened in place (made
        0600 if missing), never replaced or removed."""
        return _flock_at(self._path(name), self._label(name), timeout, cancel, shared)

    def lock(self, name: str, timeout: Optional[float] = None, cancel=None, shared: bool = False):
        """A named cross-process lock (waits by default; cancel ends the
        wait). shared: held with other shared holders, excluded by an
        exclusive holder (audit.log's appends against its rotation)."""
        return self._flock(f"{name}.lock", timeout, cancel, shared)

    # -- logs --------------------------------------------------------------------
    def open_log(self, name: str, flags: int, create: bool = False) -> int:
        """A descriptor of logs/<name> (checked as every entry; made 0600 if
        create and missing). FileNotFoundError if missing and not created."""
        dfd = storage.ensure_dir(self.dir, "logs", "logs/ in the data directory")
        try:
            return storage.open_file(os.path.basename(name), flags, f"logs/{os.path.basename(name)} in the data directory",
                                     create=create, dir_fd=dfd)
        finally:
            os.close(dfd)

    def open_logs(self) -> int:
        """The checked descriptor of logs/ (made if missing; never through a
        link, this user's and private, as every entry). The caller closes it."""
        return storage.ensure_dir(self.dir, "logs", "logs/ in the data directory")

    def remove_log(self, name: str) -> None:
        """Remove logs/<name> if it is a regular file, through the checked
        logs/ descriptor (open_logs): a logs/ replaced by a link is refused,
        and nothing is removed through it; anything but a regular file under
        that name is left alone."""
        dfd = self.open_logs()
        try:
            name = os.path.basename(name)
            try:
                st = os.lstat(name, dir_fd=dfd)
            except FileNotFoundError:
                return
            if stat.S_ISREG(st.st_mode):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=dfd)
        finally:
            os.close(dfd)

    def create_log(self, name: str, dir_fd: Optional[int] = None) -> None:
        """Create logs/<name> empty, mode 0600 whatever the umask, exclusively:
        FileExistsError if the name holds anything (a file, a link), which is
        left as it is. dir_fd: logs/ as already opened (open_logs), so the
        file lands in the directory the caller checked and listed."""
        dfd = self.open_logs() if dir_fd is None else dir_fd
        try:
            name = os.path.basename(name)
            os.close(storage.create_file(name, f"logs/{name} in the data directory", dfd))
        finally:
            if dir_fd is None:
                os.close(dfd)

    @staticmethod
    def prune_logs(dir_fd: int, pattern: str, keep: int, spare: str = "") -> None:
        """Remove all but the last `keep` names (sorted) matching pattern in
        dir_fd (logs/ as opened by open_logs): only regular files, looked at
        and unlinked relative to dir_fd, never through a link (anything else
        under such a name is left alone, though it still counts). spare: a
        name left out (never removed, not counted), say the log just made."""
        names = sorted(n for n in os.listdir(dir_fd) if fnmatch.fnmatchcase(n, pattern) and n != spare)
        for name in names[:max(0, len(names) - keep)]:
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=dir_fd)

    # -- self-update helpers -----------------------------------------------------
    def cancel_helper(self, name: str) -> None:
        """Mark a self-update helper as called off (see helper_cancelled)."""
        dfd = storage.ensure_dir(self.dir, "cancelled-helpers", "cancelled-helpers/ in the data directory")
        try:
            marker = os.path.basename(name)
            fd = storage.open_file(marker, os.O_WRONLY, f"cancelled-helpers/{marker} in the data directory",
                                   create=True, dir_fd=dfd)
            os.close(fd)
        finally:
            os.close(dfd)

    def helper_cancelled(self, name: str) -> bool:
        """Whether the console called this helper off (checked, and the
        marker cleared, once the helper holds the run lock)."""
        label = "cancelled-helpers/ in the data directory"
        try:
            dfd = storage.open_dir(self._path("cancelled-helpers"), label)
        except FileNotFoundError:
            return False  # never one called off (a legacy directory has none)
        try:
            marker = os.path.basename(name)
            try:
                st = os.lstat(marker, dir_fd=dfd)
            except FileNotFoundError:
                return False
            storage.check_stat(st, f"cancelled-helpers/{marker} in the data directory", storage.FILE)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(marker, dir_fd=dfd)
            return True
        finally:
            os.close(dfd)

    def run_lock(self, timeout: Optional[float] = 0):
        """Serializes every git/compose operation across the CLI and the console."""
        return self._flock("run.lock", timeout)

    # -- JSON documents -------------------------------------------------------
    def _read(self, name: str, default: Any) -> Any:
        try:
            fd = storage.open_file(self._path(name), os.O_RDONLY, self._label(name))
        except FileNotFoundError:
            return default
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read()
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:  # not JSON (or not UTF-8): as if missing
            return default

    def _write(self, name: str, data: Any) -> None:
        atomic_write(self.dir / name, encode(data))

    def update(self, name: str, default: Any, fn: Callable[[Any], Any], timeout: Optional[float] = None) -> Any:
        """Locked read-modify-write. timeout: how long to wait for the lock
        (None: as long as it takes; Busy once it passes). fn returning
        UNCHANGED writes nothing."""
        with self._flock(name + ".lock", timeout):
            data = self._read(name, default)
            new = fn(data)
            if new is UNCHANGED:
                return data
            data = data if new is None else new
            self._write(name, data)
            return data

    def read(self, name: str, default: Any) -> Any:
        return self._read(name, default)

    def read_bytes(self, name: str, limit: int = READ_LIMIT) -> Optional[bytes]:
        """A data file's bytes as they are (checked as every entry), None
        when it is missing; TooLarge (a StorageError) when it is larger
        than limit."""
        try:
            fd = storage.open_file(self._path(name), os.O_RDONLY, self._label(name))
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(limit + 1)
            size = os.fstat(fh.fileno()).st_size if len(raw) > limit else 0
        if len(raw) > limit:
            raise TooLarge(self._label(name), max(size, len(raw)), limit)
        return raw

    def exists(self, name: str) -> bool:
        """Whether anything at all holds name in the data directory (lstat)."""
        try:
            os.lstat(self._path(name))
        except FileNotFoundError:
            return False
        return True

    def create(self, name: str, data: Any) -> bool:
        """Write a new JSON document exclusively (storage.create_new_file:
        whole or not at all, mode 0600, never replacing anything): False
        when something already holds name."""
        return storage.create_new_file(self.dir, name, encode(data))

    def write(self, name: str, data: Any) -> None:
        self._write(name, data)

    # -- build records --------------------------------------------------------
    def built(self) -> dict:
        return self.read("state.json", {}).get("built", {})

    def record_build(
        self,
        service: str,
        repo: str,
        sha: str,
        assumed: bool = False,
        tree: str = "",
        image: str = "",
        config: str = "",
        modes: str = "",
    ) -> None:
        def fn(state: dict) -> None:
            state.setdefault("built", {})[service] = {
                "repo": repo,
                "sha": sha,
                "at": int(time.time()),
                "assumed": assumed,
                "tree": tree,  # fingerprint of uncommitted build inputs ("" = clean)
                "image": image,  # image ID the service ran right after the build
                "config": config,  # hash of the compose build settings
                "modes": modes,  # hash of the tracked inputs' permission bits
            }

        self.update("state.json", {}, fn)

    def set_builds(self, records: dict) -> None:
        """Replace build records as they are: service -> record, or None to
        remove one (restoring what was there before a build)."""
        def fn(state: dict) -> None:
            built = state.setdefault("built", {})
            for service, record in records.items():
                if record is None:
                    built.pop(service, None)
                else:
                    built[service] = record

        self.update("state.json", {}, fn)

    # -- snapshot of the last check --------------------------------------------
    def save_snapshot(self, snapshot: dict) -> None:
        self._write("snapshot.json", snapshot)

    def snapshot(self) -> Optional[dict]:
        return self.read("snapshot.json", None)

    # -- secrets ---------------------------------------------------------------
    def session_secret(self, timeout: Optional[float] = None, cancel=None) -> str:
        """The session signing key. An existing session.key is used as it is
        (never replaced or regenerated), and refused (StorageError, with the
        repair) when it is a link, not this user's, unreadable or shorter
        than storage.SESSION_KEY_MIN characters. Only a missing one is
        generated, created exclusively (storage.create_session_key). An
        existing key is read without the lock (it is never replaced), so a
        refused one writes nothing, not even session.key.lock.

        timeout/cancel bound the wait for session.key.lock (serve's startup:
        readiness.KEY_LOCK_WAIT and its cancel token): another process
        holding it past timeout refuses with StorageError (nothing written;
        serve runs cold and restarts once its check passes again), a cancel
        raises procs.Cancelled."""
        key = storage.read_session_key(self.dir)
        if key is not None:
            return key
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(self._flock("session.key.lock", timeout, cancel))
            except Busy:
                raise storage.StorageError(KEY_LOCK_BUSY) from None
            key = storage.read_session_key(self.dir)
            if key is not None:
                return key
            return storage.create_session_key(self.dir)
