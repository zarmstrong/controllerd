"""Read-only access to controllerd's run lock, for owner tools (stdlib only).

controllerd's own Store.run_lock() opens <data_dir>/run.lock with "a+",
creating it and the data directory (and Store() chmods it). An audit must not
write anything, so this adapter only opens the lock file that already exists,
read-only, and takes the same flock on it: flock works on an O_RDONLY
descriptor on Linux and locks the same inode the CLI and the console lock.

Never creates, truncates, chmods or mkdirs anything.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import stat
import time
from typing import Iterator, Union

LOCK_NAME = "run.lock"


class LockMissing(Exception):
    """There is no run.lock to take (nothing is created in its place)."""


class LockBusy(Exception):
    """Another controllerd run holds the lock."""


@contextlib.contextmanager
def hold_run_lock(data_dir: Union[str, os.PathLike], wait: float = 5.0, poll: float = 0.1) -> Iterator[str]:
    """Hold an exclusive flock on the existing <data_dir>/run.lock.

    wait: seconds to keep trying while another run holds it, then LockBusy.
    """
    path = os.path.join(os.fspath(data_dir), LOCK_NAME)
    # O_NONBLOCK: a FIFO planted in its place can't block the open.
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise LockMissing(f"{path} does not exist; refusing to create it") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LockMissing(f"{path} is not a regular file")
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise LockBusy(f"another controllerd run holds {path}") from None
                time.sleep(poll)
        yield path
    finally:
        os.close(fd)  # releases the flock
