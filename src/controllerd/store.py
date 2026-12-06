"""On-disk state shared by the CLI and the web console (data_dir)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Optional


class Busy(Exception):
    """Another controllerd run holds the lock."""


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.dir = Path(data_dir)
        self.logs = self.dir / "logs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.logs.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(PermissionError):
            os.chmod(self.dir, 0o700)

    # -- locks --------------------------------------------------------------
    @contextlib.contextmanager
    def _flock(self, name: str, timeout: Optional[float], cancel=None) -> Iterator[None]:
        """timeout None = wait forever, 0 = fail at once. cancel (a CancelToken)
        ends the wait with Cancelled."""
        fh = open(self.dir / name, "a+")
        try:
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EACCES):
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        raise Busy("another controllerd run is in progress") from None
                    if cancel is not None:
                        cancel.check()
                    time.sleep(0.25)
            yield
        finally:
            fh.close()

    def lock(self, name: str, timeout: Optional[float] = None, cancel=None):
        """A named cross-process lock (waits by default; cancel ends the wait)."""
        return self._flock(f"{name}.lock", timeout, cancel)

    # -- self-update helpers -----------------------------------------------------
    def cancel_helper(self, name: str) -> None:
        """Mark a self-update helper as called off (see helper_cancelled)."""
        path = self.dir / "cancelled-helpers"
        path.mkdir(parents=True, exist_ok=True)
        (path / os.path.basename(name)).touch()

    def helper_cancelled(self, name: str) -> bool:
        """Whether the console called this helper off (checked, and the
        marker cleared, once the helper holds the run lock)."""
        path = self.dir / "cancelled-helpers" / os.path.basename(name)
        if path.exists():
            path.unlink(missing_ok=True)
            return True
        return False

    def run_lock(self, timeout: Optional[float] = 0):
        """Serializes every git/compose operation across the CLI and the console."""
        return self._flock("run.lock", timeout)

    # -- JSON documents -------------------------------------------------------
    def _read(self, name: str, default: Any) -> Any:
        try:
            return json.loads((self.dir / name).read_text())
        except FileNotFoundError:
            return default
        except json.JSONDecodeError:
            return default

    def _write(self, name: str, data: Any) -> None:
        atomic_write(self.dir / name, json.dumps(data, indent=2, sort_keys=True))

    def update(self, name: str, default: Any, fn: Callable[[Any], Any]) -> Any:
        with self._flock(name + ".lock", None):
            data = self._read(name, default)
            new = fn(data)
            data = data if new is None else new
            self._write(name, data)
            return data

    def read(self, name: str, default: Any) -> Any:
        return self._read(name, default)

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
    def session_secret(self) -> str:
        path = self.dir / "session.key"
        with self._flock("session.key.lock", None):
            if path.exists():
                return path.read_text().strip()
            key = secrets.token_urlsafe(48)
            atomic_write(path, key + "\n")
            return key
