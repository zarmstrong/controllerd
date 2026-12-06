"""Regression tests for the fifty-first review round's findings."""

import os
import subprocess
import sys
import threading
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import procs
from controllerd.dockerctl import Docker
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


# 1. a holder that hands the pipe to a child and exits mid-scan is still found
def test_handoff_during_scan_is_stopped(monkeypatch):
    r, w = os.pipe()
    # A: detached, holds the write end, and will fork B (which inherits it) and exit.
    a = subprocess.Popen(
        [sys.executable, "-c",
         "import os, sys, time\n"
         "sys.stdin.read(1)\n"  # wait for the go signal
         "if os.fork() == 0:\n"
         "    os.setsid(); time.sleep(60)\n"
         "os._exit(0)\n"],
        stdin=subprocess.PIPE, pass_fds=(w,), start_new_session=True,
    )
    os.close(w)
    real = procs._pipe_holders
    calls = []

    def racing(inodes):
        if not calls:
            calls.append(1)
            a.stdin.write(b"x")
            a.stdin.flush()
            a.wait()  # A exits right after forking B: this scan sees neither
            return set()
        return real(inodes)

    monkeypatch.setattr(procs, "_pipe_holders", racing)
    try:
        procs.stop_pipe_holders([r], grace=1)
        # B is gone too: the pipe reads EOF
        os.set_blocking(r, False)
        assert os.read(r, 10) == b""
    finally:
        os.close(r)


# 2. a deferred console update hands off the commit that was validated
def test_deferred_self_update_keeps_the_approved_commit(settings, checkout):
    class Launch(FakeDocker):
        launched = []

        def own_image(self):
            return "sha256:img"

        def run_detached(self, args, log):
            self.launched.append(list(args))
            return 0

    docker = Launch({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    approved = git(checkout, "rev-parse", "HEAD").strip()
    ops._pending_self_update = (ops.find("checkout"), True, approved)
    # Meanwhile (other repos building), the checkout moves to a clean feature commit.
    git(checkout, "switch", "-q", "-c", "feature")
    commit(checkout, "app/feature.py", "f\n")
    assert ops.run_deferred_self_update() is False
    assert docker.launched == []


# 3. the helper's commit check holds through validation
def test_expect_head_checked_where_build_reads_head(settings, checkout):
    approved = git(checkout, "rev-parse", "HEAD").strip()

    class Switching(FakeDocker):
        def compose_services(self):
            # A clean switch while the build validates the compose config.
            if git(checkout, "rev-parse", "--abbrev-ref", "HEAD").strip() != "feature":
                git(checkout, "switch", "-q", "-c", "feature")
                commit(checkout, "app/feature.py", "f\n")
            return super().compose_services()

    docker = Switching({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    with pytest.raises(ActionError, match="approved"):
        ops.build(repo, ["app"], require_clean=True, expect_head=approved)
    assert docker.builds == []


# 4. a block-mapping alias used for extends
def test_mapping_alias_extends(tmp_path, monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "docker-compose.yml").write_text(
        "x-template: &template\n"
        "  file: shared/base.yml\n"
        "  service: base\n"
        "x-other: &other\n"
        "  file: shared/other.yml\n"
        "services:\n"
        "  app:\n"
        "    extends: *template\n"
        "  b:\n"
        "    extends:\n"
        "      <<: *other\n"
        "      service: x\n"
    )
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "shared" / "base.yml")) in files
    assert os.path.normpath(str(tmp_path / "shared" / "other.yml")) in files
