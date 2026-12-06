"""Regression tests for the forty-ninth review round's findings."""

import os
import sys
import threading

import pytest
from conftest import FakeDocker

from controllerd import procs
from controllerd.dockerctl import Docker
from controllerd.dockerignore import DockerIgnore
from controllerd.ops import Ops
from controllerd.store import Store


# 1. quoted keys
def test_quoted_include_keys(tmp_path, monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "docker-compose.yml").write_text(
        '"include":\n'
        '  - {"path": a.yml, \'env_file\': b.env}\n'
        "  - 'path': c.yml\n"
        "services: {}\n"
    )
    files = Docker(tmp_path).config_files()
    for want in ("a.yml", "b.env", "c.yml"):
        assert os.path.normpath(str(tmp_path / want)) in files, want


# 2. "**" and "(.*/)?" don't cross a newline, as in Go (and the old regex)
def test_newline_names_follow_docker():
    ig = DockerIgnore(["x/**/y", "z/**"])
    assert not ig.excluded("x/a\nb/y")
    assert ig.excluded("x/a/b/y")
    assert ig.excluded("z/any")


# 3. a retry right after a called-off launch gets a name of its own
def test_retry_does_not_inherit_called_off_marker(settings, checkout, monkeypatch):
    class Launch(FakeDocker):
        names = []
        outcome = "interrupt"

        def own_image(self):
            return "sha256:img"

        def run_detached(self, args, log):
            self.names.append(args[args.index("--name") + 1])
            if self.outcome == "interrupt":
                raise KeyboardInterrupt()
            return 0

    docker = Launch({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    monkeypatch.setattr("controllerd.ops.time.strftime", lambda _f: "20261206-120000")  # same second
    repo = ops.find("checkout")
    with pytest.raises(KeyboardInterrupt):
        ops._self_update(repo)
    docker.outcome = 0
    assert ops._self_update(repo) is True
    first, second = docker.names
    assert first != second
    assert not ops.store.helper_cancelled(second)


# 4. a cancel during a timed-out command's cleanup is a cancel, not a timeout
def test_cancel_during_timeout_cleanup_raises_cancelled(tmp_path):
    token = procs.CancelToken()
    real_stop = procs.stop_group

    def slow_stop(proc, *a, **kw):
        token.cancel()  # arrives while the timed-out command is being stopped
        return real_stop(proc, *a, **kw)

    procs.stop_group, original = slow_stop, procs.stop_group
    try:
        with pytest.raises(procs.Cancelled):
            procs.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3, cancel=token)
    finally:
        procs.stop_group = original
