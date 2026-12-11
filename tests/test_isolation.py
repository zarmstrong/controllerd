"""Self-tests of the conftest guards: each one must actually bite."""

import os
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from conftest import DOCKER_STUB_EXIT, connect_allowed, sanitize_env

from controllerd.config import REPO_ROOT, Settings

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"


# -- environment ----------------------------------------------------------------

def test_environment_is_sanitized(tmp_path_factory):
    env = os.environ
    root = os.path.realpath(str(tmp_path_factory.getbasetemp()))
    assert sorted(n for n in env if n.startswith("CONTROLLERD_")) == [
        "CONTROLLERD_COMPOSE_DIR", "CONTROLLERD_COMPOSE_ENV_MODE", "CONTROLLERD_DATA_DIR", "CONTROLLERD_ENV_FILE",
        "CONTROLLERD_REPO_ROOT"]
    # The owner's mode, set by the fixture; no project, files or pass-through.
    assert env["CONTROLLERD_COMPOSE_ENV_MODE"] == "inherit"
    assert not os.path.exists(env["CONTROLLERD_ENV_FILE"])
    assert sorted(n for n in env if n.startswith("GIT_")) == ["GIT_CONFIG_NOSYSTEM"]  # ($HOME/.gitconfig: global)
    assert sorted(n for n in env if n.startswith("DOCKER_")) == ["DOCKER_CONFIG", "DOCKER_HOST"]
    assert env["DOCKER_HOST"] == "unix:///nonexistent/controllerd-tests.sock"
    assert os.path.realpath(env["DOCKER_CONFIG"]).startswith(root + "/")
    assert not [n for n in env if n.startswith("COMPOSE_")]
    for name in ("SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        assert name not in env
    assert not [n for n in env if n.lower() in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")]


def test_sanitize_env_removes_what_it_must(monkeypatch):
    planted = {"GH_TOKEN": "x", "GITHUB_TOKEN": "x", "GH_ENTERPRISE_TOKEN": "x", "SSH_AUTH_SOCK": "/x",
               "HTTPS_PROXY": "http://p", "http_proxy": "http://p", "No_Proxy": "*", "ALL_PROXY": "x",
               "CONTROLLERD_GITHUB_TOKEN": "x", "COMPOSE_FILE": "x", "DOCKER_CONTEXT": "x", "GIT_DIR": "/x",
               "CONTROLLERD_COMPOSE_ENV_MODE": "isolated", "CONTROLLERD_COMPOSE_FILES": "[]",
               "CONTROLLERD_COMPOSE_PROJECT": "x", "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH": "[]",
               "COMPOSE_PROJECT_NAME": "x", "UNRELATED": "kept"}
    for k, v in planted.items():
        monkeypatch.setenv(k, v)
    sanitize_env(monkeypatch)
    assert [k for k in planted if k in os.environ] == ["UNRELATED"]


def test_settings_from_env_resolve_temp_dirs(tmp_path_factory, monkeypatch):
    root = os.path.realpath(str(tmp_path_factory.getbasetemp()))
    s = Settings.from_env()
    for value in (s.data_dir, s.compose_dir, s.repo_root):
        assert os.path.realpath(str(value)).startswith(root + "/")
    # Without the fixture's variables the defaults are production paths,
    # which is what the fixture's assertion exists to catch.
    for name in ("CONTROLLERD_DATA_DIR", "CONTROLLERD_COMPOSE_DIR", "CONTROLLERD_REPO_ROOT"):
        monkeypatch.delenv(name)
    s = Settings.from_env()
    assert (s.data_dir, s.compose_dir, s.repo_root) == (REPO_ROOT / "data", Path("/opt/docker"), Path("/opt"))


# -- network --------------------------------------------------------------------

def test_external_connect_raises():
    for family, addr in ((socket.AF_INET, ("192.0.2.1", 9)), (socket.AF_INET6, ("2001:db8::1", 9, 0, 0))):
        with socket.socket(family, socket.SOCK_STREAM) as s:
            with pytest.raises(AssertionError, match="192.0.2.1|2001:db8::1"):
                s.connect(addr)
            with pytest.raises(AssertionError):
                s.connect_ex(addr)
    # Reserved names and documentation addresses only: should the guard ever
    # break, these reach no real host.
    with pytest.raises(AssertionError, match="controllerd-tests.invalid"):
        socket.create_connection(("controllerd-tests.invalid", 443), timeout=1)
    with pytest.raises(AssertionError, match="controllerd-tests.invalid"):
        socket.getaddrinfo("controllerd-tests.invalid", 443)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        with pytest.raises(AssertionError, match="nonexistent"):
            s.connect("/nonexistent/docker.sock")


def test_loopback_and_temp_unix_sockets_are_allowed(tmp_path):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=5):
            pass
    path = str(tmp_path / "s.sock")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(path)


def test_connect_allowed_predicate(tmp_path):
    root = str(tmp_path)
    assert connect_allowed(socket.AF_INET, ("127.0.0.5", 1), root)
    assert connect_allowed(socket.AF_INET6, ("::1", 1, 0, 0), root)
    assert connect_allowed(socket.AF_INET6, ("::ffff:127.0.0.1", 1, 0, 0), root)
    assert not connect_allowed(socket.AF_INET, ("10.0.0.1", 1), root)
    assert not connect_allowed(socket.AF_INET, ("github.com", 443), root)
    assert not connect_allowed(socket.AF_UNIX, "/var/run/docker.sock", root)
    assert not connect_allowed(socket.AF_UNIX, "\0abstract", root)
    assert connect_allowed(socket.AF_UNIX, str(tmp_path / "x.sock"), root)


# -- docker ---------------------------------------------------------------------

@pytest.mark.allow_docker_stub
def test_docker_on_path_is_the_refusing_stub():
    found = shutil.which("docker")
    assert found and Path(found).parent.parent == Path(os.environ["HOME"])
    res = subprocess.run(["docker", "compose", "ps"], capture_output=True, text=True)
    assert res.returncode == DOCKER_STUB_EXIT
    assert "real docker is not allowed" in res.stderr
    assert (Path(os.environ["HOME"]) / "docker-stub.log").read_text() == "compose ps\n"


def test_stub_invocation_fails_the_test(tmp_path):
    """Runs a tiny suite with this conftest: a test that reaches `docker`
    fails at teardown, unless it carries the allow_docker_stub marker."""
    (tmp_path / "conftest.py").write_text((HERE / "conftest.py").read_text())
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    allow_docker_stub: may call the stub\n")
    (tmp_path / "test_inner.py").write_text(textwrap.dedent("""
        import subprocess
        import pytest

        def test_reaches_docker():
            subprocess.run(["docker", "info"], capture_output=True)

        @pytest.mark.allow_docker_stub
        def test_allowed():
            subprocess.run(["docker", "info"], capture_output=True)

        def test_clean():
            pass
    """))
    env = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTEST_ADDOPTS", None)
    res = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rA", "-c", str(tmp_path / "pytest.ini"),
         "--rootdir", str(tmp_path), str(tmp_path)],
        capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120,
    )
    assert res.returncode != 0, res.stdout
    assert "ERROR test_inner.py::test_reaches_docker" in res.stdout, res.stdout
    assert "ran the real `docker` CLI" in res.stdout and "info" in res.stdout
    assert "PASSED test_inner.py::test_allowed" in res.stdout
    assert "PASSED test_inner.py::test_clean" in res.stdout
