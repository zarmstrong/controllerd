"""Regression tests for the forty-second review round's findings."""

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest
from conftest import FakeDocker, git

from controllerd import engine
from controllerd.dockerctl import Docker
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a running dependency's build settings changed since discovery stop the build
def test_running_dependency_config_change_refused(settings, checkout):
    services = {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
                "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}}
    docker = FakeDocker(services, running={"app": "app_c", "dep": "dep_c"}, deps={"app": ["dep"]})
    ops, _ = make_ops(settings, docker)
    repo = ops.find("checkout")
    services["dep"]["context"] = str(checkout / "app")  # moved after discovery
    services["dep"]["config_hash"] = "other"
    with pytest.raises(ActionError):
        ops.build(repo, ["app"])
    assert docker.builds == []


class Starting(FakeDocker):
    """up_build starts the stopped dependency, like compose does."""

    def __init__(self, *a, fail=False, during=None, **kw):
        super().__init__(*a, **kw)
        self.fail, self.during = fail, during

    def up_build(self, services, log, cancel=None):
        self.builds.append(list(services))
        self.running_map["dep"] = "dep_c"
        if self.during:
            self.during()
        return 1 if self.fail else 0


def _dep_services(checkout):
    return {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
            "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}}


# 2a. a failed build leaves the dependency it started marked incomplete
def test_failed_build_marks_started_dependency(settings, checkout):
    docker = Starting(_dep_services(checkout), running={"app": "app_c"}, deps={"app": ["dep"]}, fail=True)
    ops, _ = make_ops(settings, docker)
    assert not ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["dep"]["tree"] == engine.INCOMPLETE


# 2b. a started dependency whose inputs changed during the build stays stale
def test_started_dependency_changed_during_build(settings, checkout):
    def edit():
        time.sleep(0.05)
        with open(checkout / "web" / "Dockerfile", "a") as fh:
            fh.write("# edited\n")

    docker = Starting(_dep_services(checkout), running={"app": "app_c"}, deps={"app": ["dep"]}, during=edit)
    ops, _ = make_ops(settings, docker)
    ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["dep"]["tree"] == engine.CHANGED_DURING_BUILD


# 3. a second Ctrl-C isn't swallowed by cleanup after the first
def test_interrupted_cli_skips_slow_cleanup(tmp_path):
    script = tmp_path / "run.py"
    script.write_text(textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {os.path.abspath("src")!r})
        from controllerd import cli
        from controllerd.config import Settings
        from controllerd.store import Store
        import controllerd.ops

        class Slow:
            def __init__(self, *a, **k):
                pass
            def find(self, repo):
                return repo
            def build(self, *a, **k):
                print("building", flush=True)
                time.sleep(60)

        def slow_after(*a):
            time.sleep(60)  # would hold the run lock

        cli.Ops = Slow
        cli._after_action = slow_after
        settings = Settings.from_env()
        args = cli.build_parser().parse_args(["build", "--", "x"])
        args.wait_lock = 5
        cli.cmd_build(settings, Store(settings.data_dir), args)
    """))
    env = dict(os.environ, CONTROLLERD_DATA_DIR=str(tmp_path / "data"), CONTROLLERD_ENV_FILE=str(tmp_path / "none"))
    proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, env=env, text=True)
    try:
        assert proc.stdout.readline().strip() == "building"
        started = time.monotonic()
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=10)
        assert time.monotonic() - started < 10
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# 4. extends.file paths compose accepts: interpolated, spaced, extensionless
def test_extends_file_forms(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    monkeypatch.setenv("BASE_DIR", "shared")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  a:\n"
        "    extends:\n"
        "      file: \"${BASE_DIR}/common.yml\"\n"
        "      service: base\n"
        "  b:\n"
        "    extends:\n"
        "      service: base\n"
        "      file: \"common/base file.yml\"\n"
        "  c:\n"
        "    extends: {service: base, file: common/base}\n"
        "    env_file: not-this.yml\n"
        "    build:\n"
        "      dockerfile: not-this-either\n"
    )
    files = Docker(tmp_path).config_files()
    for want in ("shared/common.yml", "common/base file.yml", "common/base"):
        assert os.path.normpath(str(tmp_path / want)) in files, want
    assert not any(f.endswith(("not-this.yml", "not-this-either")) for f in files)
