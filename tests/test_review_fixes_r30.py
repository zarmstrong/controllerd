"""Regression tests for the thirtieth review round's findings."""

import os
import signal
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import procs
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a signal during timeout cleanup still lets the detached pipe holder be stopped
def test_signal_during_timeout_cleanup_stops_detached_child(tmp_path, monkeypatch):
    pidfile = tmp_path / "detached.pid"
    script = f"setsid sh -c 'echo $$ > {pidfile}; exec sleep 30' & sleep 30"
    real = procs._stop_group

    def stop_and_signal(proc, grace):
        procs.deliver(SystemExit(143))  # SIGTERM lands during the group stop
        real(proc, 0.5)

    monkeypatch.setattr(procs, "_stop_group", stop_and_signal)
    try:
        with pytest.raises(SystemExit):
            procs.run(["sh", "-c", script], timeout=0.5)
        pid = int(pidfile.read_text())
        assert not procs._alive(pid)
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


# 2. without a record, a line-ending edit git calls clean is not adopted as built
def test_fallback_sees_normalized_byte_change(settings, checkout):
    commit(checkout, ".gitattributes", "*.sh text eol=crlf\n")  # checkout writes CRLF
    commit(checkout, "app/run.sh", "echo hi\n")
    (checkout / "app" / "run.sh").unlink()
    git(checkout, "checkout", "--", "app/run.sh")  # CRLF, as a clone would have it
    built_at = time.time() + 0.5
    time.sleep(1.2)
    (checkout / "app" / "run.sh").write_bytes(b"echo hi\n")  # an editor saves LF ...
    git(checkout, "add", "app/run.sh")  # ... and the index is refreshed: git says clean
    assert git(checkout, "status", "--porcelain").strip() == ""
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": built_at})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == ["app"]


def test_fallback_still_adopts_untouched_normalizing_repo(settings, checkout):
    commit(checkout, ".gitattributes", "*.sh text eol=lf\n")
    commit(checkout, "app/run.sh", "echo hi\n")
    time.sleep(1.1)
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}},
                        created={"app_c": time.time()})
    ops, _ = make_ops(settings, docker)
    assert ops.status(ops.find("checkout"), fetch=False).stale_services == []
