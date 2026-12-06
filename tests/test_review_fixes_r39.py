"""Regression tests for the thirty-ninth review round's findings."""

import os
import time

import pytest
from conftest import FakeDocker, commit, git

from controllerd import cli, engine, notify
from controllerd.config import _load_env_file
from controllerd.ops import ActionError, Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. a compose change while the build validates counts too
def test_config_changed_during_validation(settings, checkout, tmp_path):
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}\n")

    class Watched(FakeDocker):
        armed = False

        def config_files(self):
            return [str(compose_file)]

        def compose_services(self):
            if self.armed:
                time.sleep(0.05)
                compose_file.write_text("services: {changed: {}}\n")  # edited during the checks
            return super().compose_services()

    docker = Watched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops, _ = make_ops(settings, docker)
    repo = ops.find("checkout")
    docker.armed = True
    assert ops.build(repo, ["app"])
    assert ops.store.built()["app"]["tree"] == engine.CHANGED_DURING_BUILD


def _two_services(checkout, **dep):
    return {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
            "dep": {"context": str(checkout / "web"), "dockerfile": "Dockerfile", **dep}}


# 2. a hidden edit in a stopped dependency blocks automatic builds
def test_hidden_edit_in_stopped_dependency_blocks(settings, upstream, checkout):
    git(checkout, "config", "filter.strip.clean", "sed '/^# local/d'")
    git(checkout, "config", "filter.strip.smudge", "cat")
    upstream.push(".gitattributes", "*.conf filter=strip\n")
    upstream.push("web/dep.conf", "a=1\n")
    git(checkout, "pull", "-q", "--ff-only")
    upstream.push("app/new.py", "new\n")
    with open(checkout / "web" / "dep.conf", "a") as fh:
        fh.write("# local override\n")
    git(checkout, "add", "web/dep.conf")
    docker = FakeDocker(_two_services(checkout), running={"app": "app_c"}, deps={"app": ["dep"]})
    ops, _ = make_ops(settings, docker)
    with pytest.raises(ActionError, match="changed since the check"):
        ops.update(ops.find("checkout"))
    assert docker.builds == []


# 3. a stopped dependency's secret rotated during the build fails it
def test_stopped_dependency_secret_rotation_fails(settings, upstream, checkout, tmp_path):
    upstream.push("app/new.py", "new\n")
    secret = tmp_path / "token"
    secret.write_text("one\n")

    class Rotating(FakeDocker):
        def up_build(self, services, log, cancel=None):
            time.sleep(0.05)
            secret.write_text("two\n")
            return super().up_build(services, log, cancel)

    docker = Rotating(_two_services(checkout, secret_files=[str(secret)]),
                      running={"app": "app_c"}, deps={"app": ["dep"]})
    ops, lines = make_ops(settings, docker)
    assert ops.update(ops.find("checkout")) is False
    assert any("dep" in line and "uncommitted" in line for line in lines)


# 4. a compose file that appears (or disappears) during the build
@pytest.mark.parametrize("change", ["create", "delete"])
def test_config_file_created_or_deleted_during_build(settings, checkout, tmp_path, change):
    override = tmp_path / "docker-compose.override.yml"
    if change == "delete":
        override.write_text("services: {}\n")

    class Watched(FakeDocker):
        def config_files(self):
            return [str(override)]

        def up_build(self, services, log, cancel=None):
            if change == "create":
                override.write_text("services: {app: {build: {target: other}}}\n")
            else:
                override.unlink()
            return super().up_build(services, log, cancel)

    docker = Watched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    os.utime(override.parent, None)
    time.sleep(0.02)
    ops, _ = make_ops(settings, docker)
    assert ops.build(ops.find("checkout"), ["app"])
    assert ops.store.built()["app"]["tree"] == engine.CHANGED_DURING_BUILD


# 5. .env syntax compose accepts
def test_env_file_colon_escaped_single_quote_and_multiline(tmp_path):
    env = tmp_path / ".env"
    env.write_text("HOOK: https://example.invalid/x\nQ='it\\'s'\nM=\"one\ntwo\"\nNEXT=ok\n")
    values = _load_env_file(env)
    assert values == {"HOOK": "https://example.invalid/x", "Q": "it's", "M": "one\ntwo", "NEXT": "ok"}


# 6. retargeting a symlinked .dockerignore counts
def test_dockerignore_symlink_retarget_is_stale(settings, docker_for, checkout):
    commit(checkout, "app/a.ignore", "x.txt\n.dockerignore\n")
    commit(checkout, "app/b.ignore", "y.txt\n.dockerignore\n")
    os.symlink("a.ignore", checkout / "app" / ".dockerignore")  # untracked link
    ops, _ = make_ops(settings, docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    os.unlink(checkout / "app" / ".dockerignore")
    os.symlink("b.ignore", checkout / "app" / ".dockerignore")
    ops.repos(refresh=True)
    assert "app" in ops.status(ops.find("checkout"), fetch=False).stale_services


# 7. CLI actions outdate notices of checks that started earlier
def test_cli_action_outdates_older_checks(settings, checkout, monkeypatch):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(cli, "Ops", lambda s, st, log: Ops(s, st, log, docker=docker))
    store = Store(settings.data_dir)
    started = time.time() - 1
    args = cli.build_parser().parse_args(["build", "--", str(checkout)])
    args.wait_lock = 5
    assert cli.cmd_build(settings, store, args) == 0
    assert store.read("notified.json", {}).get(notify.SEEN_AT, 0) > started
