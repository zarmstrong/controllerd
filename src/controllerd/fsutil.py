"""Opening files that a check reads, without ever blocking on special files."""

from __future__ import annotations

import os
import stat
from typing import Optional


def open_regular(path: str, follow: bool = False) -> Optional[int]:
    """A blocking read descriptor for path if it is a regular file, else None.

    Opened non-blocking and checked with fstat on the open descriptor, so a
    file swapped for a FIFO between an earlier stat and this open can't block
    the caller. follow=False refuses symlinks (O_NOFOLLOW).
    """
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    if not follow:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        os.set_blocking(fd, True)
        return fd
    except OSError:
        os.close(fd)
        return None


def read_text(path: str) -> Optional[str]:
    """Contents of a regular file (symlinks followed), or None."""
    fd = open_regular(path, follow=True)
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as fh:
        return fh.read().decode("utf-8", "replace")
