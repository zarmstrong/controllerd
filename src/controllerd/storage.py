"""The data directory's checks, before anything is written (stdlib only).

Every entry point runs them first: each CLI command (the self-update
helper's `controllerd build` included) through preflight(), `serve`
through the same check in its startup (readiness.py), which answers 503
until it passes. Nothing here imports the console: the bare CLI uses it.

The rules:

- The directory must already exist (`install -d -m 700 <dir>`); controllerd
  never creates it, or its parents. The configured path may be a symlink to
  a directory: it is resolved once, and the resolved path is used from then
  on.
- It is owned by the process's effective user and not group- or
  world-writable (refused). A looser but safe mode (0755) is tightened to
  0700, on the directory itself, once every check has passed; a failed
  chmod refuses.
- The entries controllerd knows in it (KNOWN_FILES, `summaries*.json`,
  `*.lock`, `logs/`, `cancelled-helpers/` and what is in those two) are of
  the right type (regular file or directory), not symbolic links, owned by
  the same user and not group- or world-writable. Unknown entries are
  ignored. Checked when they are opened (O_NOFOLLOW, then fstat on the
  opened descriptor: a swap after the startup scan is caught too), and by
  the startup scan for an early, clear refusal.
- Legacy modes are accepted as they are, never chmod'ed or replaced: 0644
  logs, locks and markers, 0755 `logs/` and `cancelled-helpers/`, no
  `cancelled-helpers/` at all.
- New files are created 0600 and new directories 0700, whatever the umask.
  Lock files are opened in place (O_RDWR|O_CREAT|O_NOFOLLOW), never
  replaced, renamed or removed: an existing lock keeps its inode and mode.
- In a container (identity.read_local: a runtime ID or /.dockerenv, or
  CONTROLLERD_IN_CONTAINER=1), the directory must be on a persistent mount:
  the innermost mount point (/proc/self/mountinfo) holding it is where
  Docker mounted a bind or a volume for this container (a tmpfs, or the
  container's own filesystem, doesn't count). Docker's view comes from the
  verified self identity (identity.resolve: one bounded, read-only `docker
  inspect` through the Compose policy); the self-update helper, a plain
  `docker run` container, is verified the same way, by its runtime ID and
  mounts. Outside a container only the filesystem checks apply.

Refusals: Unverified (Docker didn't answer, or the identity isn't
verified: try again later; the CLI exits 75) and StorageError (the
directory or an entry in it isn't safe, or not on a persistent mount; the
CLI exits 2). Both are OSErrors, so code that already handles a failing
data directory handles them too.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple, Union

from . import identity

PathLike = Union[str, "os.PathLike[str]"]

KNOWN_FILES = frozenset({
    "state.json", "snapshot.json", "users.json", "session.key", "settings.json", "jobs.json", "notified.json",
    "sessions.json", "login_limits.json", "totp.json", "audit.log", "audit.log.1",
    # Stage 3c (binding.py): the adopted Compose target, and this data
    # directory's instance marker. Older images ignore both.
    "target-binding.json", "instance.json",
})
KNOWN_FILE_PATTERNS = ("summaries*.json", "*.lock")
KNOWN_DIRS = frozenset({"logs", "cancelled-helpers"})
FILE, DIR = "file", "dir"

FILE_MODE = 0o600  # files controllerd creates
DIR_MODE = 0o700  # directories controllerd creates, and the data directory itself

SESSION_KEY = "session.key"
SESSION_KEY_MIN = 32  # characters after strip()
_KEY_READ_MAX = 64 * 1024

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

# Seams (tests): whose files these must be, and what this process sees of
# itself and its mounts.
_euid: Callable[[], int] = os.geteuid
read_local = identity.read_local


def _read_mountinfo() -> Optional[str]:
    return identity._read(identity.MOUNTINFO)


class StorageError(OSError):
    """The data directory, or an entry in it, refuses to be used (exit 2)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class Unverified(StorageError):
    """The data directory's mount can't be verified now: Docker didn't
    answer, or this container's identity isn't verified (exit 75)."""


def _errname(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, type(exc).__name__)


def known_kind(name: str) -> Optional[str]:
    """FILE or DIR for an entry controllerd knows in the data directory; None otherwise."""
    if name in KNOWN_DIRS:
        return DIR
    if name in KNOWN_FILES or any(fnmatch.fnmatchcase(name, p) for p in KNOWN_FILE_PATTERNS):
        return FILE
    return None


def check_stat(st: os.stat_result, label: str, kind: str) -> None:
    """Refuse (StorageError) unless st (an lstat or fstat) is a `kind` owned
    by this process's user and not group- or world-writable."""
    if stat.S_ISLNK(st.st_mode):
        raise StorageError(f"{label} is a symbolic link; controllerd doesn't follow links in its data directory. "
                           "Replace it with the real " + ("directory" if kind == DIR else "file"))
    if kind == DIR and not stat.S_ISDIR(st.st_mode):
        raise StorageError(f"{label} is not a directory")
    if kind == FILE and not stat.S_ISREG(st.st_mode):
        raise StorageError(f"{label} is not a regular file")
    euid = _euid()
    if st.st_uid != euid:
        raise StorageError(f"{label} is owned by uid {st.st_uid}, but controllerd runs as uid {euid}: "
                           f"chown it to uid {euid}")
    if st.st_mode & 0o022:
        raise StorageError(f"{label} is group- or world-writable (mode {stat.S_IMODE(st.st_mode):04o}): "
                           "remove that with chmod go-w")


def _is_link(path: PathLike, dir_fd: Optional[int]) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path, dir_fd=dir_fd).st_mode)
    except OSError:
        return False


def _open_failed(exc: OSError, label: str, kind: str, path: PathLike = "", dir_fd: Optional[int] = None) -> StorageError:
    # O_NOFOLLOW on a link: ELOOP (EMLINK on BSD), or ENOTDIR with O_DIRECTORY.
    if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)) or (
            exc.errno == errno.ENOTDIR and path and _is_link(path, dir_fd)):
        return StorageError(f"{label} is a symbolic link; controllerd doesn't follow links in its data directory. "
                            "Replace it with the real " + ("directory" if kind == DIR else "file"))
    if exc.errno == errno.ENOTDIR:
        return StorageError(f"{label} is not a directory")
    return StorageError(f"{label} can't be opened ({_errname(exc)})")


def open_dir(path: PathLike, label: str, dir_fd: Optional[int] = None) -> int:
    """A descriptor of the directory at path (not followed if a link),
    checked (check_stat). FileNotFoundError if there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _open_failed(exc, label, DIR, path, dir_fd) from None
    try:
        check_stat(os.fstat(fd), label, DIR)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_file(path: PathLike, flags: int, label: str, create: bool = False, dir_fd: Optional[int] = None) -> int:
    """A descriptor of the regular file at path, never through a link,
    checked on the opened descriptor (check_stat). create: made if missing,
    mode FILE_MODE whatever the umask (an existing file keeps its inode and
    mode). FileNotFoundError when it's missing and not created. Never
    blocks on a special file (opened non-blocking, then made blocking)."""
    base = flags | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
    for _ in range(5):
        created = False
        fd = -1
        if create:
            try:
                fd = os.open(path, base | os.O_CREAT | os.O_EXCL, FILE_MODE, dir_fd=dir_fd)
                created = True
            except FileExistsError:
                pass
            except OSError as exc:
                raise _open_failed(exc, label, FILE) from None
        if fd < 0:
            try:
                fd = os.open(path, base, dir_fd=dir_fd)
            except FileNotFoundError:
                if create:
                    continue  # removed between the two opens: create it
                raise
            except OSError as exc:
                raise _open_failed(exc, label, FILE) from None
        try:
            if created:
                _make_private(fd, label)  # the umask may have taken bits off
            check_stat(os.fstat(fd), label, FILE)
            os.set_blocking(fd, True)
        except StorageError:
            os.close(fd)
            raise
        except OSError as exc:
            os.close(fd)
            raise StorageError(f"{label} can't be used ({_errname(exc)})") from None
        return fd
    raise StorageError(f"{label} keeps disappearing while it is opened")


def _make_private(fd: int, label: str) -> None:
    """A file just created on fd gets FILE_MODE exactly (the umask may have
    taken bits off: 0o477 leaves 0200), verified on the descriptor."""
    os.fchmod(fd, FILE_MODE)
    mode = stat.S_IMODE(os.fstat(fd).st_mode)
    if mode != FILE_MODE:
        raise StorageError(f"{label} was created with mode {mode:04o}, not {FILE_MODE:04o}")


def create_file(name: str, label: str, dir_fd: int) -> int:
    """A new, empty regular file `name` in dir_fd, mode FILE_MODE whatever
    the umask, opened for writing; created exclusively (O_EXCL, never
    through a link): FileExistsError if the name holds anything at all."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, FILE_MODE, dir_fd=dir_fd)
    try:
        _make_private(fd, label)
        check_stat(os.fstat(fd), label, FILE)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _chmod_entry(name: str, dir_fd: int, mode: int) -> None:
    """chmod name in dir_fd, not following a link where the platform can
    (Linux's fchmodat may not support that: then a plain chmod, for an
    entry this process just made in a checked directory)."""
    try:
        os.chmod(name, mode, dir_fd=dir_fd, follow_symlinks=False)
        return
    except NotImplementedError:
        pass
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)):
            raise
    os.chmod(name, mode, dir_fd=dir_fd)


def ensure_dir(parent: PathLike, name: str, label: str) -> int:
    """The checked descriptor of the directory parent/name, created (mode
    DIR_MODE whatever the umask) if missing; an existing one is kept as it
    is (a legacy 0755 included)."""
    pfd = os.open(parent, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
    try:
        created = False
        try:
            os.mkdir(name, DIR_MODE, dir_fd=pfd)
            created = True
        except FileExistsError:
            pass
        except OSError as exc:
            raise StorageError(f"{label} can't be created ({_errname(exc)})") from None
        if created:
            # Before it is opened: a umask such as 0o477 leaves it without
            # the owner's read/search bits, and opening it would fail.
            try:
                _chmod_entry(name, pfd, DIR_MODE)
            except OSError as exc:
                raise StorageError(f"{label} can't be made private ({_errname(exc)})") from None
        fd = open_dir(name, label, dir_fd=pfd)
        if created and stat.S_IMODE(os.fstat(fd).st_mode) != DIR_MODE:
            os.close(fd)
            raise StorageError(f"{label} was created, but its mode isn't {DIR_MODE:04o}")
        return fd
    finally:
        os.close(pfd)


def replaceable(path: PathLike, label: str) -> None:
    """Before a file is replaced by rename (atomic writes): what the name
    holds now, if anything, must pass check_stat. (rename never writes
    through a link; this refuses to drop one, or a foreign file, quietly.)"""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    check_stat(st, label, FILE)


# -- the data directory ----------------------------------------------------------

def missing_message(configured: str) -> str:
    return (f"the data directory {configured} doesn't exist. controllerd doesn't create it (a missing mount "
            f"must not start over with empty state): create it once with `install -d -m 700 {configured}`, "
            "or fix CONTROLLERD_DATA_DIR or the mount that should hold it")


@dataclass(frozen=True)
class Checked:
    """What inspect_dir() found: the resolved directory, and whether it needs
    tightening to 0700 (done by prepare())."""

    path: Path
    tighten: bool
    ident: Tuple[int, int] = (0, 0)  # (st_dev, st_ino) as checked; (0, 0): not recorded


def still_checked(checked: Checked) -> None:
    """Refuse (StorageError) unless checked.path is still the directory the
    check saw: not a link swapped in, the same device and inode. Before the
    first write in it (a lock file, prepare()): a replacement since the
    check gets no write at all. Whoever can swap it controls its parent, so
    this narrows the window to the open that follows; it doesn't close it."""
    label = f"the data directory {checked.path}"
    try:
        st = os.lstat(checked.path)
    except FileNotFoundError:
        raise StorageError(missing_message(str(checked.path))) from None
    except OSError as exc:
        raise StorageError(f"{label} can't be checked ({_errname(exc)})") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise StorageError(f"{label} was replaced since it was checked (it is no longer that directory)")
    if checked.ident != (0, 0) and (st.st_dev, st.st_ino) != checked.ident:
        raise StorageError(f"{label} was replaced since it was checked (another directory is there now)")


def inspect_dir(configured: PathLike) -> Checked:
    """The filesystem checks, read-only (StorageError on a refusal)."""
    shown = os.fspath(configured)
    resolved = os.path.realpath(shown)
    label = f"the data directory {shown}"
    try:
        st = os.lstat(resolved)
    except FileNotFoundError:
        raise StorageError(missing_message(shown)) from None
    except OSError as exc:
        raise StorageError(f"{label} can't be checked ({_errname(exc)})") from None
    if stat.S_ISLNK(st.st_mode):  # realpath gave up (a loop)
        raise StorageError(f"{label} is a symbolic link that doesn't lead to a directory")
    if not stat.S_ISDIR(st.st_mode):
        raise StorageError(f"{label} is not a directory")
    euid = _euid()
    if st.st_uid != euid:
        raise StorageError(f"{label} is owned by uid {st.st_uid}, but controllerd runs as uid {euid}: "
                           f"chown it to uid {euid} (or run controllerd as its owner)")
    if st.st_mode & 0o022:
        raise StorageError(f"{label} is group- or world-writable (mode {stat.S_IMODE(st.st_mode):04o}): "
                           f"make it private with chmod 700 {shown}")
    try:
        with os.scandir(resolved) as entries:
            for entry in entries:
                kind = known_kind(entry.name)
                if kind is None:
                    continue  # not controllerd's: ignored
                try:
                    est = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # removed meanwhile
                check_stat(est, f"{entry.name} in the data directory", kind)
                if kind == DIR:
                    _inspect_files(os.path.join(resolved, entry.name), entry.name)
    except StorageError:
        raise
    except OSError as exc:
        raise StorageError(f"{label} can't be read ({_errname(exc)})") from None
    return Checked(Path(resolved), bool(stat.S_IMODE(st.st_mode) & 0o077), (st.st_dev, st.st_ino))


def _inspect_files(path: str, name: str) -> None:
    """What is in logs/ or cancelled-helpers/ (one level, read-only: one
    lstat per entry): regular files, as check_stat wants them (legacy 0644
    logs and markers pass)."""
    try:
        fd = open_dir(path, f"{name}/ in the data directory")
    except FileNotFoundError:
        return  # removed meanwhile
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                try:
                    est = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue  # removed meanwhile
                check_stat(est, f"{name}/{entry.name} in the data directory", FILE)
    finally:
        os.close(fd)


def prepare(checked: Checked) -> Path:
    """The writes the checks allow, once all passed: tighten the directory
    to 0700 if it is looser (a failed chmod refuses), and create logs/
    (0700) if missing. Returns the resolved directory."""
    label = f"the data directory {checked.path}"
    try:
        fd = open_dir(checked.path, label)
    except FileNotFoundError:
        raise StorageError(missing_message(str(checked.path))) from None
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
            try:
                os.fchmod(fd, DIR_MODE)
            except OSError as exc:
                raise StorageError(f"{label} can't be made private (chmod 700: {_errname(exc)}): "
                                   "make it 0700 yourself") from None
            # Some filesystems (CIFS without Unix extensions, noperm mounts)
            # report a chmod as done and change nothing: check the result.
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            if mode & 0o077:
                raise StorageError(f"{label} is still mode {mode:04o} after chmod 700 (the filesystem "
                                   "ignored it): use storage that keeps Unix permissions")
    finally:
        os.close(fd)
    os.close(ensure_dir(checked.path, "logs", "logs/ in the data directory"))
    return checked.path


# -- the mount -------------------------------------------------------------------

VOLATILE_FS = frozenset({"tmpfs", "ramfs"})
PERSISTENT_TYPES = frozenset({"bind", "volume"})


@dataclass(frozen=True)
class MountEntry:
    point: str
    fstype: str


def parse_mounts(text: str) -> List[MountEntry]:
    """Each /proc/self/mountinfo line's mount point (unescaped) and
    filesystem type (the field after the "-" separator), in the file's
    order (later lines are mounted over earlier ones at the same point)."""
    out = []
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) < 10 or "-" not in fields[6:]:
            continue
        sep = fields.index("-", 6)
        if sep + 1 >= len(fields):
            continue
        out.append(MountEntry(identity._unescape(fields[4]), identity._unescape(fields[sep + 1])))
    return out


def under(path: str, point: str) -> bool:
    """path is point or inside it (whole path components: /opt2 is not under /opt)."""
    if point == "/":
        return path.startswith("/")
    return path == point or path.startswith(point.rstrip("/") + "/")


def mount_problem(data_dir: str, mounts: Sequence[MountEntry], docker: Sequence[identity.Mount],
                  realpath: Callable[[str], str] = os.path.realpath) -> str:
    """Why the (resolved) data directory is not on a persistent mount; ''
    when it is: the innermost mount point holding it (the longest one, the
    last mounted there if several) is not a tmpfs/ramfs, and is where
    Docker reports a bind or volume mount for this container (its
    destination, or the destination's real path), or a host submount that
    a reported bind carried along (binds are recursive)."""
    holding = [m for m in mounts if under(data_dir, m.point)]
    if not holding:
        return "/proc/self/mountinfo shows no mount holding the data directory"
    point = max((m.point for m in holding), key=len)
    top = [m for m in holding if m.point == point][-1]
    if top.fstype in VOLATILE_FS:
        return (f"the data directory {data_dir} is on a {top.fstype} at {point}, which is lost with the container: "
                "mount a host directory or a volume there")

    def real(path: str) -> str:
        try:
            return realpath(path)
        except (OSError, ValueError):
            return path

    matching = [m for m in docker if m.destination == point or real(m.destination) == point]
    if not matching and point != "/":
        # A host mount below a bind's source comes along with it (Docker's
        # binds are recursive): the innermost mount is then that submount,
        # under the destination of a bind Docker reports. It isn't a tmpfs
        # (checked above), so it is the host's persistent filesystem.
        # Where that submount comes from isn't known from in here: a bind
        # of the container's own filesystem made from inside (it needs
        # mount privileges) would pass too. Neither the type nor the device
        # tells them apart (Docker's vfs driver shares both with host disks).
        carried = [m for m in docker if (m.type or "") == "bind"
                   and any(under(point, d) and point != d for d in {m.destination, real(m.destination)})
                   and any(e.point in (m.destination, real(m.destination)) for e in mounts)]
        if carried:
            return ""
    if not matching:
        if point == "/":
            return (f"the data directory {data_dir} is in the container's own filesystem, which is lost when the "
                    "container is recreated: mount a host directory or a volume that holds it")
        return (f"the data directory {data_dir} is on {point}, which is not a bind or volume mount Docker reports "
                "for this container: mount a host directory or a volume that holds it")
    other = sorted({m.type or "unknown" for m in matching} - PERSISTENT_TYPES)
    if other:
        return (f"the data directory {data_dir} is on a {other[0]} mount at {point}, which doesn't outlive the "
                "container: mount a host directory or a volume there")
    return ""


def _resolve(settings, local: identity.Local, cancel=None) -> identity.IdentityResult:
    """identity.resolve through the Compose policy's docker, its inspect
    stopped when cancel is (serve's shutdown)."""
    try:
        from .dockerctl import Docker

        docker = Docker.from_settings(settings)
    except Exception as exc:  # noqa: BLE001 - unknown: unverified
        return identity.IdentityResult(identity.UNVERIFIED, reason=f"docker can't be set up ({type(exc).__name__})")

    def query(args, timeout):
        return docker.query(args, timeout=timeout, cancel=cancel)

    return identity.resolve(settings, query=query, local=local)


Resolver = Callable[..., identity.IdentityResult]


def check(settings, local: Optional[identity.Local] = None, resolve: Optional[Resolver] = None,
          mountinfo: Optional[Callable[[], Optional[str]]] = None, cancel=None) -> Checked:
    """Every check, read-only: the filesystem's (inspect_dir()), then in a
    container the mount's. resolve(settings, local, cancel) and mountinfo()
    are seams (tests)."""
    checked = inspect_dir(settings.data_dir)
    local = local if local is not None else read_local(getattr(settings, "in_container", False))
    if local.outside:
        return checked  # the host CLI: the filesystem checks only
    result = (resolve or _resolve)(settings, local, cancel)
    if not result.verified or result.identity is None:
        raise Unverified(f"could not verify the data directory's mount: {result.reason or 'no identity'}; "
                         "try again when Docker answers")
    text = (mountinfo or _read_mountinfo)()
    if text is None:
        raise StorageError("/proc/self/mountinfo can't be read, so the data directory's mount can't be checked")
    problem = mount_problem(str(checked.path), parse_mounts(text), result.identity.mounts, local.realpath)
    if problem:
        raise StorageError(problem)
    return checked


def preflight_checked(settings, **kw) -> Checked:
    """check(), then prepare(): what was checked (the resolved directory and
    its device/inode, for Store(ident=...)), ready for a Store. Raises
    Unverified or StorageError before anything is written."""
    checked = check(settings, **kw)
    still_checked(checked)  # replaced during the check (a restore): nothing written there
    prepare(checked)
    return checked


def preflight(settings, **kw) -> Path:
    """preflight_checked(), its resolved directory only."""
    return preflight_checked(settings, **kw).path


# -- the session key -------------------------------------------------------------

KEY_REPAIR = "delete it to generate a new one; this signs everyone out"


def read_session_key(directory: PathLike) -> Optional[str]:
    """The key in directory/session.key (stripped), None if there is none.
    Refused (StorageError, with the repair) unless it is a regular file of
    this user's, not a link, readable, holding at least SESSION_KEY_MIN
    characters. Never rewritten, and read-only: safe without
    session.key.lock (an existing key is never replaced), so the startup
    check refuses a damaged one before anything is written."""
    label = "session.key in the data directory"
    try:
        fd = open_file(os.path.join(os.fspath(directory), SESSION_KEY), os.O_RDONLY, label)
    except FileNotFoundError:
        return None
    except StorageError as exc:
        raise StorageError(f"{exc}; or {KEY_REPAIR}") from None
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_KEY_READ_MAX + 1)
    except OSError as exc:
        raise StorageError(f"{label} can't be read ({_errname(exc)}): fix it, or {KEY_REPAIR}") from None
    try:
        key = raw.decode("utf-8").strip() if len(raw) <= _KEY_READ_MAX else ""
    except UnicodeDecodeError:
        key = ""
    if len(key) < SESSION_KEY_MIN:
        raise StorageError(f"{label} is damaged (it must hold a key of at least {SESSION_KEY_MIN} characters): "
                           f"{KEY_REPAIR}")
    return key


# What os.link raises on storage that has no hard links (some FUSE, SMB/CIFS
# and vfat-style mounts): the temp file is then renamed into place instead.
_NO_LINKS = frozenset({errno.EPERM, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP), errno.EMLINK,
                       errno.EXDEV, errno.ENOSYS})


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data):]


def _sync_dir(dfd: int) -> None:
    """The new name made durable (best effort: some filesystems refuse an
    fsync on a directory; the key itself is already on disk)."""
    try:
        os.fsync(dfd)
    except OSError:
        pass


def _winner(directory: str) -> str:
    winner = read_session_key(directory)
    if winner is None:
        raise StorageError("session.key appeared and disappeared while a new one was made: try again") from None
    return winner


def create_session_key(directory: PathLike) -> str:
    """A new key in directory/session.key (secrets.token_urlsafe(48) and a
    newline), written in full and fsynced in a temp file first, then
    linked into place: never half-written, and never replacing a key
    another process put there first (then that one is returned). Call it
    under session.key.lock.

    Where the filesystem has no hard links (os.link fails with EPERM,
    ENOTSUP, EXDEV, EMLINK...), the same complete temp file is renamed into
    place instead, once session.key is seen to be absent (_rename_into_place).
    Either way a reader (read_session_key takes no lock) sees no key or the
    whole key, never a prefix. The temp file is removed on every failure."""
    directory = os.fspath(directory)
    key = secrets.token_urlsafe(48)
    data = (key + "\n").encode("ascii")
    tmp = f".{SESSION_KEY}.{secrets.token_hex(6)}"
    dfd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, FILE_MODE, dir_fd=dfd)
        try:
            try:
                # Verified, not just requested: a filesystem that ignores
                # chmod (CIFS file_mode=0644) must not get a readable key.
                _make_private(fd, "a new session.key")
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(tmp, SESSION_KEY, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            except FileExistsError:
                return _winner(directory)
            except OSError as exc:
                if exc.errno not in _NO_LINKS:
                    raise
                return _rename_into_place(directory, dfd, tmp, key)
            _sync_dir(dfd)
        finally:
            try:
                os.unlink(tmp, dir_fd=dfd)  # gone already after a rename
            except FileNotFoundError:
                pass
    finally:
        os.close(dfd)
    return key


def create_new_file(directory: PathLike, name: str, text: str) -> bool:
    """A new file directory/name holding text, mode FILE_MODE, written in
    full and fsynced in a temp file first, then linked into place (rename
    where the filesystem has no hard links, once the name is seen to be
    absent): never half-written, never replacing anything. False when
    something already holds the name (left as it is). The caller holds the
    lock every writer of that name takes (instance.json: the run lock).
    The temp file is removed on every path."""
    directory = os.fspath(directory)
    data = text.encode("utf-8")
    tmp = f".{name}.{secrets.token_hex(6)}"
    dfd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, FILE_MODE, dir_fd=dfd)
        try:
            try:
                _make_private(fd, f"a new {name}")
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.link(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in _NO_LINKS:
                    raise
                try:
                    os.lstat(name, dir_fd=dfd)
                except FileNotFoundError:
                    os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
                else:
                    return False
            _sync_dir(dfd)
            return True
        finally:
            try:
                os.unlink(tmp, dir_fd=dfd)  # gone already after a rename
            except FileNotFoundError:
                pass
    finally:
        os.close(dfd)


def _rename_into_place(directory: str, dfd: int, tmp: str, key: str) -> str:
    """create_session_key without a link: the complete, fsynced temp file
    renamed to session.key (atomic: a reader sees no key or the whole key).
    A rename replaces what is there, so it happens only once session.key is
    seen to be absent; the caller holds session.key.lock and every creator
    takes it, so no other key can appear between that check and the rename.
    One that is there already (made before the lock was taken) wins and is
    returned. On a failure the caller removes the temp file."""
    try:
        os.lstat(SESSION_KEY, dir_fd=dfd)
    except FileNotFoundError:
        pass
    else:
        return _winner(directory)
    os.rename(tmp, SESSION_KEY, src_dir_fd=dfd, dst_dir_fd=dfd)
    _sync_dir(dfd)
    return key


__all__ = ["Checked", "DIR_MODE", "FILE_MODE", "KNOWN_DIRS", "KNOWN_FILES", "MountEntry", "SESSION_KEY_MIN",
           "StorageError", "Unverified", "check", "check_stat", "create_file", "create_new_file", "create_session_key",
           "ensure_dir", "inspect_dir",
           "known_kind", "mount_problem", "open_dir", "open_file", "parse_mounts", "preflight", "prepare",
           "read_session_key", "replaceable", "under"]
