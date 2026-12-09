"""Stage 3a of issue #12, review round 13, failing on the code under review
(a0215b9) by its behaviour: a remote COMPOSE_FILE entry anywhere in the list
(a remote override after a local file, too) means compose works in the
downloaded copy's directory, so no working directory is predicted and the
project's containers must share one working_dir label instead."""

from __future__ import annotations

from test_compose_target_env import Daemon, container
from test_review_fixes_s3a_r4 import refusal

from controllerd import composeenv
from controllerd.composeenv import ComposeTarget
from controllerd.dockerctl import Docker


def test_a_remote_override_after_a_local_file_predicts_no_directory(tmp_path, monkeypatch):
    compose = tmp_path / "docker"
    stack = tmp_path / "stack"
    compose.mkdir()
    stack.mkdir()
    (stack / "compose.yaml").write_text("services: {}\n")
    monkeypatch.setenv("COMPOSE_PATH_SEPARATOR", ";")
    monkeypatch.setenv("COMPOSE_FILE", f"{stack / 'compose.yaml'};oci://registry.example/override:1")
    d = Docker(compose, ComposeTarget("inherit"))
    cache = "/root/.cache/docker-compose/0123abcd"
    services = {"app": {"image": "x/app:1"}, "web": {"image": "x/web:1"}}

    # Containers compose created carry the download directory: no refusal.
    Daemon(containers=[container("stack-app-1", "app", working_dir=cache),
                       container("stack-web-1", "web", working_dir=cache)],
           services=services).install(monkeypatch)
    assert refusal(d, ["app", "web"]) == ""
    assert composeenv.expected_working_dir(d.target, str(compose), d.env()) is None

    # Still one shared label wanted.
    Daemon(containers=[container("stack-app-1", "app", working_dir=cache),
                       container("stack-web-1", "web", working_dir=str(stack))],
           services=services).install(monkeypatch)
    assert "different com.docker.compose.project.working_dir labels" in refusal(d, ["app", "web"])

    # An all-local list still predicts the first file's directory.
    monkeypatch.setenv("COMPOSE_FILE", f"{stack / 'compose.yaml'}")
    assert composeenv.expected_working_dir(d.target, str(compose), d.env()) is not None
