"""Stage 3a of issue #12, review round 14, failing on the code under review
(9460d78) by its behaviour:

1. only the docker CLI's own "No such container: <id>" for an ID just listed
   counts as a container removed between `docker ps` and `docker inspect`;
   any other failed inspect ("no such file or directory" for a socket or a
   certificate, an ID nobody asked for) refuses;
2. every plain docker command a production Docker runs (label checks, image
   and container inspects, the helper launch) runs in the compose directory,
   like compose, so a relative DOCKER_CONFIG/DOCKER_CERT_PATH names the same
   directory and the checks read the daemon compose acts on."""

from __future__ import annotations

import pytest
from test_compose_target_env import Daemon, _target_dirs, container

from controllerd import procs
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker, TargetRefused


@pytest.mark.parametrize("stderr", [
    "Cannot connect to the Docker daemon: open /var/run/docker.sock: no such file or directory",
    "error during connect: open /certs/ca.pem: no such file or directory",
    "Error: No such container: somebody-else",
])
def test_only_a_listed_container_that_vanished_is_skipped(tmp_path, monkeypatch, stderr):
    compose, top = _target_dirs(tmp_path)
    d = Docker(compose, ComposeTarget("isolated", (), "", (str(top),)))
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files=top)])
    daemon.install(monkeypatch)
    daemon.inspect_error = stderr
    with pytest.raises(TargetRefused, match="docker inspect failed"):
        d.verify_target(["app"])


def test_plain_docker_commands_run_in_the_compose_directory(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    d = Docker(compose, ComposeTarget("isolated", (), "", (str(top),)))
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files=top)])
    daemon.install(monkeypatch)
    seen = []
    real = procs.run

    def spy(cmd, *a, **kw):
        seen.append((list(cmd), kw.get("cwd")))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(procs, "run", spy)
    d.verify_target(["app"])
    d.image_details(["x/app:1"])
    plain = [(cmd, cwd) for cmd, cwd in seen if cmd[:2] != ["docker", "compose"]]
    assert plain, seen
    assert all(cwd == str(compose) for _cmd, cwd in plain), plain
