"""Regression tests for the fortieth review round's findings."""

import os
import subprocess
import time

from conftest import FakeDocker, commit, git

from controllerd import cli, engine, notify, procs
from controllerd.dockerctl import Docker
from controllerd.ops import Ops
from controllerd.store import Store


def make_ops(settings, docker, cancel=None):
    lines = []
    return Ops(settings, Store(settings.data_dir), lines.append, docker=docker, cancel=cancel), lines


# 1. COMPOSE_FILE from the project's .env selects the watched files
def test_compose_file_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    monkeypatch.delenv("COMPOSE_ENV_FILES", raising=False)
    (tmp_path / ".env").write_text("COMPOSE_FILE=production.yaml\n")
    (tmp_path / "production.yaml").write_text("include:\n  - extra.yml\n")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "production.yaml")) in files
    assert os.path.normpath(str(tmp_path / "extra.yml")) in files
    assert os.path.normpath(str(tmp_path / "docker-compose.yml")) not in files


# 2. a process holding only the read end isn't a pipe holder
def test_reader_is_not_stopped(tmp_path):
    r, w = os.pipe()
    reader = subprocess.Popen(["sleep", "30"], pass_fds=(r,))  # like another worker's starting command
    try:
        os.close(w)
        procs.stop_pipe_holders([r], grace=0.5)
        assert reader.poll() is None  # untouched
    finally:
        reader.kill()
        reader.wait()
        os.close(r)


def test_writer_is_stopped():
    r, w = os.pipe()
    writer = subprocess.Popen(["sleep", "30"], pass_fds=(w,))
    try:
        os.close(w)
        procs.stop_pipe_holders([r], grace=2)
        assert writer.wait(timeout=5) is not None
    finally:
        if writer.poll() is None:
            writer.kill()
        os.close(r)


# 3. normalized files with non-UTF-8 names are still compared
def test_non_utf8_normalized_name(checkout):
    from controllerd.gitrepo import Git

    commit(checkout, ".gitattributes", "*.sh text eol=crlf\n")
    name = b"app/caf\xe9.sh"
    path = os.path.join(os.fsencode(str(checkout)), name)
    with open(path, "wb") as fh:
        fh.write(b"echo hi\n")
    subprocess.run([b"git", b"-C", os.fsencode(str(checkout)), b"add", name], check=True)
    git(checkout, "commit", "-q", "-m", "odd name")
    os.unlink(path)
    subprocess.run([b"git", b"-C", os.fsencode(str(checkout)), b"checkout", b"--", name], check=True)
    when = time.time() + 0.5
    time.sleep(1.2)
    with open(path, "wb") as fh:
        fh.write(b"echo hi\n")  # LF instead of the checked-out CRLF
    assert Git(str(checkout)).raw_changed_after(["app"], when)


# 4. CLI repairs drop the resolved notice record, so a relapse is announced
def test_cli_build_drops_resolved_notice(settings, checkout, monkeypatch):
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(cli, "Ops", lambda s, st, log: Ops(s, st, log, docker=docker))
    store = Store(settings.data_dir)
    store.write("notified.json", {str(checkout): "rebuild:abc:app"})
    args = cli.build_parser().parse_args(["build", "--", str(checkout)])
    args.wait_lock = 5
    assert cli.cmd_build(settings, store, args) == 0
    notified = store.read("notified.json", {})
    assert str(checkout) not in notified and notified.get(notify.SEEN_AT)
