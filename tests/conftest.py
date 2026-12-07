import os
import subprocess
import time
from pathlib import Path

import pytest

from controllerd.config import Settings


@pytest.fixture(autouse=True)
def git_env(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    cfg = home / ".gitconfig"
    cfg.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(home))
    # Never the real .env: it holds the live Discord webhook.
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(home / "no.env"))
    # Never a real registry or GitHub: tests use fakes (test_images.py).
    import controllerd.registry

    def no_network(url, *a, **kw):
        raise AssertionError(f"test tried to reach {url}")

    monkeypatch.setattr(controllerd.registry, "_request", no_network)


def git(path, *args):
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def commit(path, rel, text, msg=None):
    f = Path(path) / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    git(path, "add", rel)
    git(path, "commit", "-q", "-m", msg or f"change {rel}")
    return git(path, "rev-parse", "HEAD")


class Upstream:
    """A bare origin plus a seed clone used to push new commits to it."""

    def __init__(self, root: Path, branch: str = "main"):
        self.bare = root / "origin.git"
        self.seed = root / "seed"
        self.branch = branch
        subprocess.run(["git", "init", "-q", "--bare", "-b", branch, str(self.bare)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.seed)], check=True, capture_output=True)
        git(self.seed, "checkout", "-q", "-b", branch)
        commit(self.seed, "app/Dockerfile", "FROM scratch\n", "init app")
        commit(self.seed, "web/Dockerfile", "FROM scratch\n", "init web")
        git(self.seed, "push", "-q", "origin", branch)
        git(self.bare, "symbolic-ref", "HEAD", f"refs/heads/{branch}")

    def push(self, rel, text, msg=None):
        sha = commit(self.seed, rel, text, msg)
        git(self.seed, "push", "-q", "origin", self.branch)
        return sha

    def clone(self, dest: Path) -> Path:
        subprocess.run(["git", "clone", "-q", str(self.bare), str(dest)], check=True, capture_output=True)
        return dest


class FakeDocker:
    def __init__(self, services, running=None, created=None, deps=None, image_only=(), image_ids=None):
        self.services = services  # name -> {context, dockerfile}
        self.running_map = running if running is not None else {n: f"{n}_c" for n in services}
        self.created = created or {}
        self.deps = deps or {}
        self.image_only = list(image_only)
        self.image_ids = image_ids if image_ids is not None else {}
        self.builds = []
        self.no_cache_builds = []
        self.detached = []
        self.build_code = 0
        self.compose_dir = "/tmp"

    def compose_services(self):
        result = {n: {"build": {"extra_contexts": [], **spec}, "depends_on": self.deps.get(n, [])} for n, spec in self.services.items()}
        for n in self.image_only:
            result[n] = {"build": None, "depends_on": self.deps.get(n, [])}
        return result

    def build_services(self, services=None):
        services = self.compose_services() if services is None else services
        return {n: s["build"] for n, s in services.items() if s["build"]}

    def config_snapshot(self, services=None):
        from controllerd.dockerctl import Docker

        return Docker.config_snapshot(self, services)  # the real digest of compose_services()

    def running(self):
        return dict(self.running_map)

    def active(self, oneoff=False):
        """running() plus containers in restart backoff (self.restarting)."""
        out = {k: list(v) if isinstance(v, list) else [v] for k, v in self.running_map.items()}
        for svc, cs in getattr(self, "restarting", {}).items():
            out[svc] = out.get(svc, []) + list(cs)
        if oneoff:
            for svc, cs in getattr(self, "oneoffs", {}).items():  # `docker compose run` containers
                out[svc] = out.get(svc, []) + list(cs)
        if not getattr(self, "restarting", None) and not (oneoff and getattr(self, "oneoffs", None)):
            return dict(self.running_map)  # as running() gives it
        return out

    def images(self, containers):
        return {c: (self.image_ids.get(c, f"sha256:{c}"), self.created.get(c, time.time() + 3600)) for c in containers}

    def up_build(self, services, log, cancel=None):
        self.builds.append(list(services))
        log("$ docker compose up -d --build " + " ".join(services))
        return self.build_code

    def build_no_cache(self, services, log, cancel=None):
        self.no_cache_builds.append(list(services))
        return self.build_code

    def own_image(self):
        return "sha256:self"

    def run_detached(self, args, log):
        self.detached.append(list(args))
        return 0


@pytest.fixture
def upstream(tmp_path):
    return Upstream(tmp_path / "up")


@pytest.fixture
def settings(tmp_path):
    return Settings(
        compose_dir=tmp_path / "compose",
        data_dir=tmp_path / "data",
        self_service="controllerd",
        in_container=False,
        public_url="https://controllerd.example",
        discord_webhook_url="",
        check_interval=0,
        fetch_timeout=30,
        cookie_secure=False,
        session_max_age=3600,
        repo_root=tmp_path,
    )


@pytest.fixture
def checkout(upstream, tmp_path):
    return upstream.clone(tmp_path / "checkout")


@pytest.fixture
def docker_for(checkout):
    def make(**kw):
        services = {
            "app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
            "web": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"},
        }
        services.update(kw.pop("extra", {}))
        return FakeDocker(services, **kw)

    return make


__all__ = ["git", "commit", "FakeDocker", "Upstream", "os"]


def fake_compose(cfg, env=None):
    """A Docker._compose stand-in: `config --format json` gives cfg, and
    `config --environment` reports env (what compose would interpolate with)."""
    import json as _json
    import subprocess as _subprocess

    def run(*args, **kw):
        if "--environment" in args:
            text = "".join(f"{k}={v}\n" for k, v in (env or {}).items())
            return _subprocess.CompletedProcess(args, 0, text, "")
        return _subprocess.CompletedProcess(args, 0, _json.dumps(cfg), "")

    return run
