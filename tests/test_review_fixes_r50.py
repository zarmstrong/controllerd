"""Regression tests for the fiftieth review round's findings."""

import os
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import cli, procs
from controllerd.dockerctl import Docker
from controllerd.gitrepo import Git
from controllerd.ops import Ops
from controllerd.store import Store


class Launch(FakeDocker):
    def own_image(self):
        return "sha256:img"

    def run_detached(self, args, log):
        self.args = list(args)
        self.name = args[args.index("--name") + 1]
        if self.during:
            self.during()
        return 0

    during = None


# 1. a cancel while docker starts the helper calls it off
def test_cancel_during_launch_calls_helper_off(settings, checkout):
    token = procs.CancelToken()
    docker = Launch({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    docker.during = token.cancel
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker, cancel=token)
    repo = ops.find("checkout")
    with pytest.raises(procs.Cancelled):
        ops._self_update(repo)
    assert ops.store.helper_cancelled(docker.name)


# 2. a directory that appeared after the image (its files ignored) counts
def test_new_directory_of_ignored_files_is_a_change(checkout):
    commit(checkout, "app/.dockerignore", "**/*.log\n")
    image_created = time.time()
    time.sleep(1.1)
    os.makedirs(checkout / "app" / "logs")
    (checkout / "app" / "logs" / "run.log").write_text("x\n")
    changed = Git(str(checkout)).local_change_time(["app"], {"app": [str(checkout / "app" / ".dockerignore")]})
    assert changed is not None and changed > image_created


def test_old_directory_of_ignored_files_is_not(checkout):
    commit(checkout, "app/.dockerignore", "**/*.log\n")
    os.makedirs(checkout / "app" / "logs")
    (checkout / "app" / "logs" / "run.log").write_text("x\n")
    time.sleep(1.1)
    image_created = time.time()
    changed = Git(str(checkout)).local_change_time(["app"], {"app": [str(checkout / "app" / ".dockerignore")]})
    assert changed is not None and changed < image_created


# 3. quoted commas stay in the file name
def test_quoted_comma_in_include(tmp_path, monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "docker-compose.yml").write_text('include: ["child,one.yaml", {path: "a,b.yml"}]\n')
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "child,one.yaml")) in files
    assert os.path.normpath(str(tmp_path / "a,b.yml")) in files
    assert not any(f.endswith(("/child", "one.yaml\"")) for f in files)


# 4. an automatic helper builds only the commit it was handed
def test_automatic_helper_pins_the_commit(settings, checkout, monkeypatch):
    docker = Launch({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    head = git(checkout, "rev-parse", "HEAD").strip()
    assert ops._self_update(ops.find("checkout"), require_clean=True)
    assert f"--expect-head={head}" in docker.args
    # Meanwhile the checkout moves to a clean feature branch.
    git(checkout, "switch", "-q", "-c", "feature")
    commit(checkout, "app/feature.py", "f\n")
    builder = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(cli, "Ops", lambda s, st, log: Ops(s, st, log, docker=builder))
    args = cli.build_parser().parse_args(
        ["build", "--require-clean", f"--expect-head={head}", f"--helper={docker.name}", "--", str(checkout)]
    )
    args.wait_lock = 5
    assert cli.cmd_build(settings, Store(settings.data_dir), args) == 1
    assert builder.builds == []
