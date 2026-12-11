"""Deterministic inputs shared by make_fixtures.py and the compat tests (stdlib only).

Everything that feeds a golden value is pinned here: git identities and
dates (so commit IDs are stable), file contents and permission bits (so
fingerprints are umask-independent), the compose JSON and the fake docker
answers.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
FAKE_DOCKER = HERE.parent / "fakes" / "fake_docker.py"
# Placeholder the temporary root is rewritten to in frozen documents.
ROOT_PLACEHOLDER = "/fixture"
FROZEN_TIME = 1_790_000_000  # 2026-09-21: "now" for every frozen record

GOLDEN_MESSAGE = (
    "Compatibility contract changed: {contract}.\n"
    "tests/compat/ freezes the on-disk formats and CLI/helper contracts of baseline {baseline}: "
    "the previous image must still read what this one writes, or a rollback breaks. "
    "If this change is deliberate, follow tests/compat/README.md (regenerate with make_fixtures.py "
    "and add an explicit compatibility note to the PR)."
)


def baseline() -> str:
    return (HERE / "BASELINE").read_text().split()[0][:10]


def git_env(base: Path) -> dict:
    """An environment for deterministic git: its own global config, no
    system config, fixed identities and dates."""
    cfg = base / "gitconfig"
    if not cfg.exists():
        base.mkdir(parents=True, exist_ok=True)
        cfg.write_text("[user]\n\tname = Fixture\n\temail = fixture@example.com\n"
                       "[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "XDG_CONFIG_HOME"}
    env.update({
        "GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.com",
        "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.com",
        "GIT_AUTHOR_DATE": "2026-01-02T03:04:05+00:00", "GIT_COMMITTER_DATE": "2026-01-02T03:04:05+00:00",
    })
    return env


def git(path, *args, env) -> str:
    res = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {res.stderr}")
    return res.stdout.strip()


def write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def chmod_dirs(top: Path) -> None:
    for dirpath, dirnames, _ in os.walk(top):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        os.chmod(dirpath, 0o755)


# -- fingerprints ------------------------------------------------------------------

def make_fingerprint_repo(root: Path) -> Path:
    """A checkout with committed inputs, then a tracked edit, untracked files
    the build sends, and untracked files .dockerignore keeps out."""
    env = git_env(root / "gitenv")
    repo = root / "fp"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main", env=env)
    write(repo / "app" / "Dockerfile", "FROM scratch\nCOPY . /app\n")
    write(repo / "app" / ".dockerignore", "*.log\n")
    write(repo / "app" / "run.sh", "#!/bin/sh\necho run\n", 0o755)
    write(repo / "app" / "lib" / "util.txt", "util\n")
    write(repo / "README.md", "outside the context\n")
    chmod_dirs(repo)
    git(repo, "add", "-A", env=env)
    git(repo, "commit", "-q", "-m", "init", env=env)
    write(repo / "app" / "lib" / "util.txt", "util, edited\n")  # tracked change
    write(repo / "app" / "new.txt", "untracked, sent\n", 0o640)
    write(repo / "app" / "extra" / "data.bin", "\x00\x01binary\n")
    write(repo / "app" / "debug.log", "ignored by .dockerignore\n")
    chmod_dirs(repo)
    return repo


FINGERPRINT_PATHS = ["app"]


def fingerprint_ignores(repo: Path) -> dict:
    return {"app": [str(repo / "app" / ".dockerignore")]}


# -- compose -------------------------------------------------------------------------

def compose_config() -> dict:
    """compose `config --format json` exercising every shaping input."""
    r = "/fixture/stack"
    return {
        "name": "stack",
        "services": {
            "app": {
                "build": {"context": f"{r}/app", "dockerfile": "Dockerfile", "args": {"FLAVOR": None, "MODE": "x"},
                          "target": "prod", "secrets": [{"source": "filesecret"}, {"source": "envsecret"}],
                          "additional_contexts": {"base": "service:base", "assets": f"{r}/assets",
                                                  "remote": "https://example.com/r.git"}},
                "depends_on": {"db": {"condition": "service_started"}},
                "labels": ["a=b", "controllerd.source=https://github.com/example/app"],
            },
            "base": {"build": {"context": f"{r}/base", "dockerfile_inline": "FROM scratch\n"}, "platform": "linux/arm64"},
            "plain": {"build": f"{r}/plain"},
            "remote": {"build": {"context": "https://github.com/example/remote.git"}},
            "db": {"image": "postgres:16", "pull_policy": "always", "network_mode": "service:app",
                   "volumes_from": ["base", "container:other:ro"]},
            "dollar": {"image": "registry.example.com/x:$$1"},
        },
        "secrets": {"filesecret": {"file": f"{r}/secret.txt"}, "envsecret": {"environment": "API_KEY"}},
    }


COMPOSE_ENVIRONMENT = "DOCKER_DEFAULT_PLATFORM=linux/amd64\nFLAVOR=from-env\nMULTI=line one\nline two\n"


# -- a deployment for check_all ---------------------------------------------------

def make_deployment(root: Path) -> dict:
    """Two checkouts under root/opt: `stack` on main, one commit behind its
    origin (fetched), and `side` on a feature branch. Returns paths."""
    env = git_env(root / "gitenv")
    bare, seed = root / "up" / "origin.git", root / "up" / "seed"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True, env=env)
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, env=env, capture_output=True)
    for rel in ("app/Dockerfile", "web/Dockerfile"):
        write(seed / rel, "FROM scratch\n")
    git(seed, "add", "-A", env=env)
    git(seed, "commit", "-q", "-m", "init", env=env)
    git(seed, "push", "-q", "origin", "main", env=env)
    opt = root / "opt"
    stack, side = opt / "stack", opt / "side"
    for dest in (stack, side):
        subprocess.run(["git", "clone", "-q", str(bare), str(dest)], check=True, env=env, capture_output=True)
    write(seed / "app" / "main.txt", "new upstream\n")
    git(seed, "add", "-A", env=env)
    git(seed, "commit", "-q", "-m", "Upstream change", env=env)
    git(seed, "push", "-q", "origin", "main", env=env)
    git(stack, "fetch", "-q", "origin", env=env)
    git(side, "switch", "-q", "-c", "feature", env=env)
    return {"root": root, "opt": opt, "stack": stack, "side": side, "env": env}


def write_fake_docker(fake_dir: Path, paths: dict) -> None:
    """Canned answers of tests/fakes/fake_docker.py for make_deployment."""
    fake_dir.mkdir(parents=True, exist_ok=True)
    stack, side = paths["stack"], paths["side"]
    config = {"name": "stack", "services": {
        "app": {"build": {"context": f"{stack}/app", "dockerfile": "Dockerfile"}},
        "web": {"build": {"context": f"{stack}/web", "dockerfile": "Dockerfile"}, "depends_on": {"app": {}}},
        "side": {"build": {"context": f"{side}/app", "dockerfile": "Dockerfile"}},
        "db": {"image": "postgres:16"},
    }}
    (fake_dir / "config.json").write_text(json.dumps(config))
    (fake_dir / "environment.txt").write_text("")
    images = {"app": "sha256:" + "a" * 64, "web": "sha256:" + "b" * 64, "side": "sha256:" + "c" * 64,
              "db": "sha256:" + "d" * 64}
    (fake_dir / "ps.json").write_text("\n".join(json.dumps(
        {"Service": s, "Name": f"stack-{s}-1", "State": "running", "Labels": "com.docker.compose.oneoff=False"})
        for s in images))
    (fake_dir / "inspect.json").write_text(json.dumps([
        {"Name": f"/stack-{s}-1", "Id": f"{s}-container-id", "Image": i, "HostConfig": {}} for s, i in images.items()]))
    details = []
    for s, i in images.items():
        item = {"Id": i, "Created": "2099-01-01T00:00:00.000000001Z", "Os": "linux", "Architecture": "amd64",
                "RepoTags": [], "RepoDigests": [], "Config": {"Labels": {}}}
        if s == "db":
            item.update(RepoTags=["postgres:16"], RepoDigests=["postgres@sha256:" + "e" * 64],
                        Config={"Labels": {"org.opencontainers.image.version": "16.4"}})
        details.append(item)
    (fake_dir / "images.json").write_text(json.dumps(details))


def install_fake_docker(bin_dir: Path) -> None:
    sys.path.insert(0, str(FAKE_DOCKER.parent))
    import fake_docker

    fake_docker.install(str(bin_dir))


def normalize(value, root: Path):
    """Rewrite the temporary root to ROOT_PLACEHOLDER everywhere in a document."""
    text = json.dumps(value, sort_keys=True)
    for r in {str(root), os.path.realpath(root)}:
        text = text.replace(r, ROOT_PLACEHOLDER)
    return json.loads(text)


class HelperDocker:
    """Just what Ops._self_update asks of docker."""

    cancel = None

    def __init__(self):
        self.detached = []
        self.verified = []
        self.probed = []

    def compose_services(self):
        return {"controllerd": {"build": None, "depends_on": []}}

    def binding_facts(self):
        """Stage 3c: the target this fake daemon reports (binding.py), which
        helper_argv adopts before the self-update."""
        return {"daemon": "compat-daemon-id", "project": "stack", "environment": {}, "service_env_files": [],
                "containers": [], "remote": ""}

    def verify_target(self, services, also=()):
        """The console's live container matches the Compose selection (its
        refusals are covered by tests/test_compose_target_env.py)."""
        self.verified.append(sorted(services))

    def own_image(self):
        return "sha256:" + "9" * 64

    def image_config(self, image):
        """The console's image sets the HOME and PATH the console runs with,
        so the self-update helper gets the same (a mismatch's refusal:
        tests/test_review_fixes_s3a_r5.py)."""
        return {"Env": [f"{n}={os.environ[n]}" for n in ("HOME", "PATH") if n in os.environ], "User": ""}

    def probe_env(self, args):
        """Docker.probe_env: tests/fakes/fake_docker.probe runs the probe's
        own `sh -c` script through the host's /bin/sh (as conftest's
        fake_probe_env; the CLI's environment: the console's launch
        environment under procs.base_env())."""
        from controllerd import dockerctl, procs

        sys.path.insert(0, str(FAKE_DOCKER.parent))
        import fake_docker

        self.probed.append(list(args))
        _options, image, _command = fake_docker.parse_run(list(args))
        images = [{"Id": image, "Config": self.image_config(image)}]
        try:
            return fake_docker.probe_environment(list(args), dockerctl.launch_env(args, procs.base_env(), None), images)
        except RuntimeError as exc:
            raise dockerctl.DockerError(str(exc)) from None

    def run_detached(self, args, log):
        self.detached.append(list(args))
        return 0


def adopt(settings, docker) -> None:
    """Stage 3c: actions need an adopted Compose target. Bind settings'
    target in its data directory as `controllerd adopt --show` then
    `--confirm` do (binding.plan, binding.apply) against docker, unless it
    is bound already; a native file selection gets a docker-compose.yml in
    the compose directory first. Changes no argv or file the goldens pin."""
    from controllerd import binding
    from controllerd.store import Store

    store = Store(settings.data_dir)
    if binding.read_binding(store)[0] is not None:
        return
    compose = Path(settings.compose_dir)
    if not settings.compose_files and not any((compose / n).is_file() for n in binding.DEFAULT_FILES):
        compose.mkdir(parents=True, exist_ok=True)
        (compose / "docker-compose.yml").write_text("services: {}" + "\n")
    binding.apply(store, binding.plan(settings, store, docker))


def helper_argv(settings, repo_path: str, require_clean: bool):
    """The self-update helper's `docker run` arguments, with the values that
    vary per run (name, log file, passed-through variable names) replaced by
    placeholders; returns (argv, passed-through names)."""
    from controllerd import engine
    from controllerd.ops import Ops
    from controllerd.store import Store

    docker = HelperDocker()
    adopt(settings, docker)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = engine.RepoInfo(repo_path)
    assert ops._self_update(repo, require_clean=require_clean)
    args = docker.detached[0]
    name = args[args.index("--name") + 1]
    out, passed, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a == "-e" and "=" not in args[i + 1]:
            passed.append(args[i + 1])
            if "<passed-through env names>" not in out:
                out.append("<passed-through env names>")
            i += 2
            continue
        a = a.replace(name, "<name>")
        if a.startswith(f"{settings.data_dir}/logs/self-update-"):
            a = "<data_dir>/logs/self-update-<stamp>.log"
        out.append(a)
        i += 1
    return out, passed


def check_snapshot(settings, root: Path) -> dict:
    """engine.check_all without fetching (and so without any registry), as
    frozen: the temporary root rewritten, the clock fields fixed."""
    from controllerd import engine
    from controllerd.dockerctl import Docker
    from controllerd.store import Store

    snap = engine.check_all(settings, Docker(settings.compose_dir), Store(settings.data_dir), fetch=False)
    snap["checked_at"] = FROZEN_TIME
    snap["started_at"] = float(FROZEN_TIME)
    for row in snap.get("images") or []:
        for key in ("checked_at", "remote_checked_at"):
            if key in row:
                row[key] = FROZEN_TIME
    return normalize(snap, root)
