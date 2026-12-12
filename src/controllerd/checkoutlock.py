"""The checkout lock (stage 3d): one exclusive flock per git repository,
shared by every controllerd instance (and every process) that acts on it.

Two controllerd instances with different data directories hold different
run locks (Store.run_lock), so without this both could fetch, merge, switch
or build the same checkout at once. Every action that changes a checkout
or builds from it (update, switch, build, the self-update's hand-off and
its helper's build; update all per repo) takes `controllerd.lock` in the
repository's common git directory (`git rev-parse --git-common-dir`, so a
main checkout and its linked worktrees share one lock), in addition to the
run lock, and holds it until its last compose command for that checkout
has ended. Checks (a fetch only) and image pulls (no checkout) don't.

The file is created on first use (O_CREAT|O_NOFOLLOW|O_CLOEXEC, mode 0600
whatever the umask) and never removed, truncated or replaced, so every
holder locks the same inode (as the run lock). Anything else there (a
symbolic link, a directory or other non-regular file, a file that can't be
created or opened, say on a read-only .git) refuses: fail closed, naming
the path.

A controllerd (console or self-update helper) from before stage 3d doesn't
know this lock and never takes it; that is accepted (issue #12, stage 3d):
the lock guards instances of this version and later.

stdlib only (the bare CLI uses it)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import stat
import time
from typing import Iterator

from .store import Busy

LOCK_NAME = "controllerd.lock"
MODE = 0o600

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class CheckoutBusy(Busy):
    """Another process holds the checkout's lock: the action refused, as a
    run-lock Busy does (the CLI's exit 75; a console job ends failed with
    it). checkout: the checkout acted on; path: the lock file."""

    def __init__(self, checkout: str, path: str) -> None:
        self.checkout, self.path = checkout, path
        super().__init__(
            f"the checkout {checkout} is busy: another controllerd instance (one with a different data "
            f"directory) or another process is acting on it (it holds {path})")


class LockRefused(Exception):
    """The checkout lock file can't be used (a link, not a regular file,
    can't be created or opened): nothing was done to the checkout."""


def lock_path(common_dir: str) -> str:
    """The lock file of the repository whose common git directory is common_dir."""
    return os.path.join(common_dir, LOCK_NAME)


def _errname(exc: OSError) -> str:
    return os.strerror(exc.errno) if exc.errno else str(exc)


def open_lock(path: str) -> int:
    """A descriptor of the lock file at path, created (mode MODE whatever the
    umask) if missing, never through a link and never truncated; checked
    on the descriptor (a regular file). LockRefused otherwise."""
    flags = os.O_RDWR | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
    for _ in range(5):
        created = False
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, MODE)
            created = True
        except FileExistsError:
            try:
                fd = os.open(path, flags)
            except FileNotFoundError:
                continue  # removed between the two opens: create it
            except OSError as exc:
                raise _refused(path, exc) from None
        except OSError as exc:
            raise _refused(path, exc) from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LockRefused(f"the checkout lock {path} is not a regular file; controllerd won't use it. "
                                  "Remove it (controllerd creates the file again)")
            if created:
                # The umask may have taken bits off (0o477 leaves 0200):
                # the mode is set on the descriptor, then verified.
                os.fchmod(fd, MODE)
                got = stat.S_IMODE(os.fstat(fd).st_mode)
                if got != MODE:
                    raise LockRefused(f"the checkout lock {path} was created with mode {got:04o}, not "
                                      f"{MODE:04o} (the filesystem ignored chmod)")
        except LockRefused:
            os.close(fd)
            raise
        except OSError as exc:
            os.close(fd)
            raise LockRefused(f"the checkout lock {path} can't be used ({_errname(exc)})") from None
        return fd
    raise LockRefused(f"the checkout lock {path} keeps disappearing while it is opened")


def _refused(path: str, exc: OSError) -> LockRefused:
    if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
        return LockRefused(f"the checkout lock {path} is a symbolic link; controllerd doesn't follow it. "
                           "Remove the link (controllerd creates the file again)")
    if exc.errno == errno.EISDIR:
        return LockRefused(f"the checkout lock {path} is not a regular file (a directory); controllerd won't "
                           "use it. Remove it (controllerd creates the file again)")
    return LockRefused(f"the checkout lock {path} can't be created or opened ({_errname(exc)}); controllerd "
                       "needs to write to the checkout's git directory")


class Held(str):
    """What hold yields: the lock file's path (a str, as before), with the
    held file's identity, (st_dev, st_ino) of the open descriptor
    (os.fstat): the same file under another path (its git directory moved
    while held: git absorbing a submodule's .git into the superproject's
    .git/modules/) is the same lock (review round 12 of 3d)."""

    identity: tuple

    def __new__(cls, path: str, identity: tuple) -> "Held":
        out = super().__new__(cls, path)
        out.identity = tuple(identity)
        return out


def identity_at(path: str):
    """(st_dev, st_ino) of what is at path now, never through a final link
    (os.lstat: a link there is refused when opened anyway); None when
    nothing can be read there."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


@contextlib.contextmanager
def hold(common_dir: str, checkout: str, timeout: float = 0, cancel=None) -> Iterator[Held]:
    """Hold the checkout lock of the repository whose common git directory
    is common_dir (checkout: the checkout acted on, for the message) for
    the body; yields the lock file's path (Held: with the held file's
    (st_dev, st_ino), from the descriptor). Taken without blocking: one try,
    then, while timeout (seconds) lasts, one every 0.25 s (cancel ends that
    wait: procs.Cancelled). Held by another process past it: CheckoutBusy.
    The file can't be used: LockRefused. Released when the body ends,
    whatever ends it."""
    path = lock_path(common_dir)
    fd = open_lock(path)
    try:
        deadline = time.monotonic() + max(0.0, timeout or 0.0)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES):
                    raise LockRefused(f"the checkout lock {path} can't be locked ({_errname(exc)})") from None
            if time.monotonic() >= deadline:
                raise CheckoutBusy(checkout, path)
            if cancel is not None:
                cancel.check()
            pause = max(0.0, min(0.25, deadline - time.monotonic()))
            wait = getattr(cancel, "wait", None)
            if wait is not None:
                wait(pause)  # a cancel ends the pause at once (checked above next round)
            else:
                time.sleep(pause)
        if cancel is not None and cancel.cancelled:
            # Got after a cancel: the caller must not go on (as store._flock_at).
            fcntl.flock(fd, fcntl.LOCK_UN)
            cancel.check()
        st = os.fstat(fd)
        yield Held(path, (st.st_dev, st.st_ino))
    finally:
        os.close(fd)
