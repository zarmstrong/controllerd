"""A sandboxed deployment for the bare suite (stdlib only).

Every controllerd process runs as `python -m controllerd` with an
environment built from scratch (nothing inherited): temporary data, compose
and repo dirs, a git config of its own, the fake docker
(tests/fakes/fake_docker.py) first on PATH, an invalid DOCKER_HOST, no
credentials or proxies, and the site guard (guard/sitecustomize.py: the
network guard, and the host seen as outside a container, so the suite gives
the same results when it runs inside one; BARE_IN_CONTAINER=1 opts out).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"
FAKES = REPO / "tests" / "fakes"
GUARD = Path(__file__).resolve().parent / "guard"

sys.path.insert(0, str(FAKES))
import fake_docker  # noqa: E402


class Sandbox:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="controllerd-bare-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.gitconfig = self.home / ".gitconfig"
        self.gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
        self.data = self.tmp / "data"
        # Stage 3b: the CLI refuses a missing data directory (created once at
        # install, `install -d -m 700`).
        self.data.mkdir(mode=0o700)
        self.compose = self.tmp / "compose"
        self.compose.mkdir()
        # The top-level file the fake stack's labels name (Compose's native
        # discovery finds it; stage 3c's adopt binds it).
        (self.compose / "docker-compose.yml").write_text("services: {}\n")
        self.opt = self.tmp / "opt"
        self.opt.mkdir()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        (self.home / "docker-config").mkdir()
        fake_docker.install(str(self.tmp / "bin"))
        self.docker_log = self.tmp / "docker.log"
        self.network_log = self.tmp / "network.log"
        self.bare = self.tmp / "up" / "origin.git"
        self.seed = self.tmp / "up" / "seed"
        self.checkout = self.opt / "stack"

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **extra) -> dict:
        env = {
            "PATH": f"{self.tmp / 'bin'}{os.pathsep}/usr/local/bin:/usr/bin:/bin",
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "CONTROLLERD_ENV_FILE": str(self.tmp / "no.env"),
            "CONTROLLERD_DATA_DIR": str(self.data),
            "CONTROLLERD_COMPOSE_DIR": str(self.compose),
            "CONTROLLERD_REPO_ROOT": str(self.opt),
            "CONTROLLERD_CHECK_IMAGES": "0",
            "CONTROLLERD_FETCH_TIMEOUT": "30",
            # As the owner runs it: compose with controllerd's environment
            # (which carries FAKE_DOCKER_* to the fake) and its own file discovery.
            "CONTROLLERD_COMPOSE_ENV_MODE": "inherit",
            "DOCKER_HOST": "unix:///nonexistent/controllerd-bare.sock",
            "DOCKER_CONFIG": str(self.home / "docker-config"),
            "FAKE_DOCKER_DIR": str(self.fake),
            "FAKE_DOCKER_LOG": str(self.docker_log),
            "FAKE_DOCKER_MUTATIONS": "1",
            "NETWORK_GUARD_ROOT": str(self.tmp),
            "NETWORK_GUARD_LOG": str(self.network_log),
            "PYTHONPATH": f"{GUARD}{os.pathsep}{SRC}",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        env.update(extra)
        return env

    # -- git --------------------------------------------------------------------
    def git(self, path, *args) -> str:
        res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, env=self.env())
        if res.returncode != 0:
            raise AssertionError(f"git {' '.join(args)}: {res.stderr}")
        return res.stdout.strip()

    def commit(self, path, rel, text, msg=None) -> str:
        f = Path(path) / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        self.git(path, "add", rel)
        self.git(path, "commit", "-q", "-m", msg or f"change {rel}")
        return self.git(path, "rev-parse", "HEAD")

    def upstream(self) -> Path:
        """A bare origin, a seed clone that pushes to it, and opt/stack cloned from it."""
        env = self.env()
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True, env=env)
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.seed)], check=True, env=env, capture_output=True)
        self.commit(self.seed, "app/Dockerfile", "FROM scratch\n", "init app")
        self.commit(self.seed, "web/Dockerfile", "FROM scratch\n", "init web")
        self.git(self.seed, "push", "-q", "origin", "main")
        subprocess.run(["git", "clone", "-q", str(self.bare), str(self.checkout)], check=True, env=env,
                       capture_output=True)
        self.write_fake()
        return self.checkout

    def push(self, rel, text) -> str:
        sha = self.commit(self.seed, rel, text)
        self.git(self.seed, "push", "-q", "origin", "main")
        return sha

    # -- docker ---------------------------------------------------------------------
    def write_fake(self) -> None:
        co = self.checkout
        config = {"name": "stack", "services": {
            "app": {"build": {"context": f"{co}/app", "dockerfile": "Dockerfile"}},
            "web": {"build": {"context": f"{co}/web", "dockerfile": "Dockerfile"}},
            "db": {"image": "postgres:16"},
        }}
        (self.fake / "config.json").write_text(json.dumps(config))
        (self.fake / "environment.txt").write_text("")
        ids = {"app": "sha256:" + "a" * 64, "web": "sha256:" + "b" * 64, "db": "sha256:" + "d" * 64}
        (self.fake / "ps.json").write_text("\n".join(json.dumps(
            {"Service": s, "Name": f"stack-{s}-1", "ID": f"{s}-id", "State": "running",
             "Labels": "com.docker.compose.oneoff=False"})
            for s in ids))
        # Compose's labels as `docker compose up` in the compose dir gives them
        # (checked before every pull/build/up; composeenv.target_problems).
        labels = {"com.docker.compose.project": "stack", "com.docker.compose.oneoff": "False",
                  "com.docker.compose.config-hash": "0" * 64,
                  "com.docker.compose.project.working_dir": str(self.compose),
                  "com.docker.compose.project.config_files": str(self.compose / "docker-compose.yml")}
        # (State: stage 3d's check before an `up` counts the running replicas
        # and refuses an item without one, as a read it can't trust.)
        (self.fake / "inspect.json").write_text(json.dumps(
            [{"Name": f"/stack-{s}-1", "Id": f"{s}-id", "Image": i, "HostConfig": {},
              "State": {"Status": "running", "Running": True},
              "Config": {"Labels": {**labels, "com.docker.compose.service": s}}} for s, i in ids.items()]))
        # Created long after any test commit: the images count as current.
        (self.fake / "images.json").write_text(json.dumps(
            [{"Id": i, "Created": "2099-01-01T00:00:00Z", "RepoTags": ["postgres:16"] if s == "db" else []}
             for s, i in ids.items()]))

    # -- stage 3c: the target binding ----------------------------------------------------
    def adopt(self, undo: bool = False, **env) -> str:
        """`controllerd adopt --show`, then `--confirm` with the digest it
        printed (the real CLI on this interpreter); returns that digest. The
        docker calls they made are then forgotten (docker_calls() lists what
        the test's own commands run)."""
        extra = ["--undo"] if undo else []
        show = self.run("adopt", *extra, "--show", **env)
        if show.returncode != 0:
            raise AssertionError(f"adopt --show failed:\n{show.stdout}\n{show.stderr}")
        digest = self.digest(show.stdout)
        done = self.run("adopt", *extra, "--confirm", digest, **env)
        if done.returncode != 0:
            raise AssertionError(f"adopt --confirm failed:\n{done.stdout}\n{done.stderr}")
        if self.docker_log.exists():
            self.docker_log.unlink()
        return digest

    @staticmethod
    def digest(text: str) -> str:
        """The digest `adopt --show` printed."""
        found = [line.split(":", 1)[1].strip() for line in text.splitlines() if line.startswith("Digest:")]
        if len(found) != 1:
            raise AssertionError(f"no digest in:\n{text}")
        return found[0]

    def docker_calls(self) -> list:
        if not self.docker_log.exists():
            return []
        return [json.loads(line)["argv"] for line in self.docker_log.read_text().splitlines()]

    # -- controllerd ---------------------------------------------------------------------
    def run(self, *args, input=None, timeout=120, **env) -> subprocess.CompletedProcess:
        # A new session: no controlling terminal, so getpass reads stdin.
        return subprocess.run([sys.executable, "-m", "controllerd", *args], cwd=self.tmp, env=self.env(**env),
                              input=input, capture_output=True, text=True, timeout=timeout, start_new_session=True)
