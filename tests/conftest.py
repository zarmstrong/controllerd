import ipaddress
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from controllerd.config import Settings

FAKES = Path(__file__).parent / "fakes"
if FAKES.is_dir():  # tests/fakes: fake_docker (some tests copy this file elsewhere)
    sys.path.insert(0, str(FAKES))

# A controllerd child process (`python -m controllerd`, a `-c` script running
# cli.main or serve) gets PYTHONPATH=CHILD_PYTHONPATH: the bare suite's site
# guard (tests/bare/guard/sitecustomize.py) first, so its storage preflight
# sees the host as outside a container (the monkeypatched read_local below
# doesn't reach children) whatever the machine running the suite is.
CHILD_GUARD = Path(__file__).parent / "bare" / "guard"
CHILD_PYTHONPATH = os.pathsep.join([str(CHILD_GUARD), str(Path(__file__).resolve().parents[1] / "src")])

# Hermetic tests (AGENTS.md, "Tests and real Docker"): every test runs with a
# sanitized environment, a `docker` on PATH that refuses and reports any call,
# no connections beyond loopback and sockets under the pytest temp root, and
# settings that can only resolve to temporary directories.

# Exit code of the docker guard stub (the same code the fake docker uses to refuse).
DOCKER_STUB_EXIT = 97
_SANITIZED_PREFIXES = ("CONTROLLERD_", "COMPOSE_", "DOCKER_", "GIT_")
_SANITIZED_NAMES = {"SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                    # git reads its global attributes file from here (Git.normalizes)
                    "XDG_CONFIG_HOME"}
_PROXY_NAMES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}


def fake_probe_env(args, image_config):
    """What Docker.probe_env returns for the self-update helper's
    environment probe (`docker run --rm` args), from a fake daemon whose
    image(s) image_config(image) describes (raising DockerError: the probe
    fails as when the image can't be run): tests/fakes/fake_docker.probe,
    which runs the probe's own `sh -c` script through the host's /bin/sh,
    with the container environment Docker would give it. The docker CLI's
    environment is the console's launch environment (dockerctl.launch_env)
    under procs.base_env(), as a bare Docker's."""
    import fake_docker

    from controllerd import dockerctl, procs

    _options, image, _command = fake_docker.parse_run(list(args))
    images = [{"Id": image, "Config": image_config(image)}]
    try:
        return fake_docker.probe_environment(list(args), dockerctl.launch_env(args, procs.base_env(), None), images)
    except RuntimeError as exc:
        raise dockerctl.DockerError(str(exc)) from None


def sanitize_env(monkeypatch) -> None:
    """Remove every variable that could point a test at production, Docker,
    credentials or a proxy (the fixture then sets the safe ones)."""
    for name in list(os.environ):
        if name.startswith(_SANITIZED_PREFIXES) or name in _SANITIZED_NAMES or name.lower() in _PROXY_NAMES:
            monkeypatch.delenv(name, raising=False)


def write_docker_stub(bin_dir: Path, log: Path) -> Path:
    """An executable `docker` that logs its argv and refuses (exit 97)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / "docker"
    stub.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        "echo \"controllerd tests: real docker is not allowed (docker $*)\" >&2\n"
        f"exit {DOCKER_STUB_EXIT}\n"
    )
    stub.chmod(0o755)
    return stub


def _loopback(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    host = str(host).split("%", 1)[0]
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # a name to resolve: anything but localhost may leave the host
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def connect_allowed(family, address, tmp_root: str) -> bool:
    """Loopback (127.0.0.0/8, ::1) or a unix socket under the pytest temp root."""
    if family == getattr(socket, "AF_UNIX", None):
        path = os.fsdecode(address) if isinstance(address, (str, bytes)) else ""
        if not path or path.startswith("\0"):
            return False  # abstract namespace: not a path under the temp root
        real = os.path.realpath(path)
        return real == tmp_root or real.startswith(tmp_root.rstrip("/") + "/")
    if family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple) and address:
        return _loopback(address[0])
    return False


def install_network_guard(monkeypatch, tmp_root: str) -> None:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def check(sock, address):
        if not connect_allowed(sock.family, address, tmp_root):
            raise AssertionError(f"test tried to connect to {address!r} (family {sock.family!r})")

    def connect(self, address):
        check(self, address)
        return real_connect(self, address)

    def connect_ex(self, address):
        check(self, address)
        return real_connect_ex(self, address)

    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def create_connection(address, *a, **kw):
        # Checked before name resolution, which would already leave the host.
        if not _loopback(address[0]):
            raise AssertionError(f"test tried to connect to {address!r}")
        return real_create_connection(address, *a, **kw)

    def getaddrinfo(host, *a, **kw):
        if host is not None and not _loopback(host):
            raise AssertionError(f"test tried to resolve {host!r}")
        return real_getaddrinfo(host, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


_GIT_VERSION = []


def _real_git_version():
    """The installed git's version, as gitpolicy.git_version reads it (once
    per session)."""
    if not _GIT_VERSION:
        from controllerd import gitpolicy

        gitpolicy.reset()
        _GIT_VERSION.append(gitpolicy.git_version())
    return _GIT_VERSION[0]


@pytest.fixture(autouse=True)
def git_env(tmp_path_factory, monkeypatch, request):
    sanitize_env(monkeypatch)
    # Stage 4a: process-wide state a test may set (trusted directories, the
    # cached git version, secret values to redact) starts empty each time.
    from controllerd import gitpolicy, redact

    # The installed git's version is known from the start (read once per
    # session, as a process reads it once): a test that fakes procs.run for
    # its git commands doesn't see the `git version` read. Tests of the
    # version check itself call gitpolicy.reset() (unknown) or fake it.
    version = _real_git_version()
    gitpolicy.reset()
    if version is not None:
        gitpolicy._version["value"] = version
    redact.forget_all()
    request.addfinalizer(gitpolicy.reset)
    request.addfinalizer(redact.forget_all)
    home = tmp_path_factory.mktemp("home")
    cfg = home / ".gitconfig"
    cfg.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(home))
    # Never the real .env: it holds the live Discord webhook.
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(home / "no.env"))
    # Never /opt or the repo's data/: Settings.from_env() resolves only temp dirs.
    env_root = home / "controllerd"
    (env_root / "opt").mkdir(parents=True)
    # Stage 3b: every entry point refuses a missing data directory (it is
    # created once at install, `install -d -m 700`), so the CLI's is made here.
    (env_root / "data").mkdir(mode=0o700)
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(env_root / "data"))
    # Stage 3b: in a container the data directory must be on a bind/volume
    # mount, checked through the verified self identity (a docker inspect).
    # Tests see "outside a container" by default (the filesystem checks
    # only), whatever the host or Settings.in_container say; the in-container
    # check has its own tests (tests/test_storage.py) with fake views.
    from controllerd import identity, storage

    monkeypatch.setattr(storage, "read_local",
                        lambda in_container=False: identity.Local(frozenset(), "controllerd-tests", frozenset()))
    monkeypatch.setenv("CONTROLLERD_COMPOSE_DIR", str(env_root / "compose"))
    monkeypatch.setenv("CONTROLLERD_REPO_ROOT", str(env_root / "opt"))
    # Compose gets controllerd's whole environment and finds its own files,
    # as in the owner's deployment (CONTROLLERD_COMPOSE_ENV_MODE=inherit,
    # no project or files set); the default (isolated) is tested on its own
    # (test_compose_target_env.py). The sanitizer above removed every other
    # CONTROLLERD_COMPOSE_* variable.
    monkeypatch.setenv("CONTROLLERD_COMPOSE_ENV_MODE", "inherit")
    # The console as its container runs it: controllerd is the image's
    # entrypoint, with no shell's variables (SHLVL, _, OLDPWD, ...) and none
    # of the container's own beyond HOME/PATH, which its image sets
    # (FakeDocker.image_config), and no PWD (no shell exported one; the
    # compose policy sets the one Compose gets, composeenv.compose_pwd). In
    # inherit mode Compose gets all of them, so the console's self-update
    # check (Ops._verify_helper_env) compares them with the helper's; its
    # refusals: tests/test_review_fixes_s3a_r5.py and _r11.py.
    from controllerd import helperenv

    for name in (helperenv.CONTAINER_ENV | helperenv.SHELL_SET | helperenv.SCRIPT_SET) - {"HOME", "PATH", "HOSTNAME"}:
        monkeypatch.delenv(name, raising=False)
    # Never a Docker daemon or its credentials.
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/controllerd-tests.sock")
    (home / "docker-config").mkdir()
    monkeypatch.setenv("DOCKER_CONFIG", str(home / "docker-config"))
    # Never the real docker CLI: a stub that refuses and reports any call.
    stub_log = home / "docker-stub.log"
    write_docker_stub(home / "bin", stub_log)
    monkeypatch.setenv("PATH", f"{home / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}")
    # Never an outside network connection (loopback and temp sockets only).
    tmp_root = os.path.realpath(str(tmp_path_factory.getbasetemp()))
    install_network_guard(monkeypatch, tmp_root)
    # Never a real registry or GitHub: tests use fakes (test_images.py).
    import controllerd.registry

    def no_network(url, *a, **kw):
        raise AssertionError(f"test tried to reach {url}")

    monkeypatch.setattr(controllerd.registry, "_request", no_network)
    # Production-path guard: what the CLI would resolve is temporary.
    resolved = Settings.from_env()
    for name in ("data_dir", "compose_dir", "repo_root"):
        value = os.path.realpath(str(getattr(resolved, name)))
        assert value.startswith(tmp_root + "/"), f"Settings.from_env().{name} resolves outside the test temp root: {value}"
    yield
    if stub_log.exists() and request.node.get_closest_marker("allow_docker_stub") is None:
        calls = stub_log.read_text().strip()
        pytest.fail(
            "the test ran the real `docker` CLI (caught by the conftest stub; use FakeDocker, a fake "
            f"`_compose`, or tests/fakes/fake_docker.py):\n{calls}",
            pytrace=False,
        )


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


_JOIN_KEYS = ("network_mode", "ipc", "pid", "volumes_from")


def _raw_joins(entry: dict) -> dict:
    """A FakeDocker compose_services() entry as `config --format json`
    gives its joins (what dockerctl.recreation_check reads): its own
    network_mode/ipc/pid/volumes_from when it sets any; otherwise from its
    "shares" list (dockerctl._shared_with's form): the first service named
    as network_mode `service:<it>`, the others as volumes_from, a
    `container:<ref>` entry as network_mode `container:<ref>` when the
    network_mode is free (else volumes_from)."""
    if any(k in entry for k in _JOIN_KEYS):
        return dict(entry)
    raw = dict(entry)
    for share in entry.get("shares") or []:
        value = share if share.startswith("container:") else f"service:{share}"
        if "network_mode" not in raw:
            raw["network_mode"] = value
        else:
            raw.setdefault("volumes_from", []).append(share)
    return raw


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
        self.verified = []  # services of each verify_target call, in order
        self.verified_also = []  # and the services it checked stack-wide (also=)
        self.last_scales = None  # what the last up was told to keep (Docker.last_scales; stage 3d)
        self.last_one_shots = frozenset()  # (Docker.last_one_shots: stage 3d review round 2)

    # Stage 3c (binding.py): what Docker.binding_facts reads from the
    # daemon. Fixed values, so one binding (adopt_fixture) matches every
    # FakeDocker, and the fake daemon behind procs.run in its defaults
    # (test_compose_target_env.Daemon: project "stack", this daemon ID);
    # tests that change the target set self.facts.
    DAEMON_ID = "fake-daemon-id"
    PROJECT = "stack"

    def binding_facts(self):
        facts = {"daemon": self.DAEMON_ID, "project": self.PROJECT, "environment": {}, "service_env_files": [],
                 "containers": [], "remote": ""}
        facts.update(getattr(self, "facts", {}))
        return facts

    def verify_target(self, services, also=()):
        """The live containers match the Compose selection (Docker.verify_target
        refuses otherwise; test_compose_target_env.py covers that)."""
        self.__dict__.setdefault("verified", []).append(sorted(services))
        self.__dict__.setdefault("verified_also", []).append(sorted(also))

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

    def running_with_ids(self):
        """Docker.running_with_ids over this fake: running() and each
        container's ID (container_info's: derived from the name and the
        image it runs), from that one running() call."""
        found = self.running()
        names = [c for v in found.values() for c in ([v] if isinstance(v, str) else list(v or []))]
        return found, {c: (self.container_info([c]).get(c) or {}).get("id", "") for c in names}

    def _known_containers(self):
        """Every container name this fake has (any state)."""
        out = set()
        for mapping in (self.running_map, getattr(self, "restarting", {}), getattr(self, "paused", {}),
                        getattr(self, "oneoffs", {}), getattr(self, "exited", {})):
            for cs in mapping.values():
                out.update([cs] if isinstance(cs, str) else list(cs or []))
        for pairs in getattr(self, "finished", {}).values():
            out.update(n for n, _code in pairs)
        out.update(getattr(self, "run_map", {}) or {})
        return sorted(out)

    def container_images_by_id(self, ids):
        """Docker.container_images_by_id over this fake: ID -> image of the
        containers it has now; an ID none has (removed, or recreated: a new
        ID) is left out. by_id_reads: the IDs of each call."""
        self.__dict__.setdefault("by_id_reads", []).append(sorted(ids))
        out = {}
        for c in self._known_containers():
            info = self.container_info([c]).get(c)
            if info and info.get("id") in ids:
                out[info["id"]] = info.get("image", "")
        return out

    def active(self, oneoff=False):
        """running() plus containers in restart backoff (self.restarting) or
        paused (self.paused)."""
        out = {k: list(v) if isinstance(v, list) else [v] for k, v in self.running_map.items()}
        for svc, cs in [*getattr(self, "restarting", {}).items(), *getattr(self, "paused", {}).items()]:
            out[svc] = out.get(svc, []) + list(cs)
        if oneoff:
            for svc, cs in getattr(self, "oneoffs", {}).items():  # `docker compose run` containers
                out[svc] = out.get(svc, []) + list(cs)
        if not getattr(self, "restarting", None) and not getattr(self, "paused", None) and not (
                oneoff and getattr(self, "oneoffs", None)):
            return dict(self.running_map)  # as running() gives it
        return out

    def _image_of(self, c):
        """The image ID container c runs: image_ids', else one per service
        (stage 3d review round 12: Compose creates a service's replicas
        from one image), sha256:<its first container> (running, then
        restarting, paused, exited); a container of no service, its own."""
        if c in self.image_ids:
            return self.image_ids[c]
        groups = {}
        for mapping in (self.running_map, getattr(self, "restarting", {}), getattr(self, "paused", {}),
                        getattr(self, "exited", {})):
            for svc, cs in mapping.items():
                groups.setdefault(svc, []).extend([cs] if isinstance(cs, str) else list(cs or []))
        for cs in groups.values():
            if c in cs:
                return f"sha256:{cs[0]}"
        return f"sha256:{c}"

    def images(self, containers):
        return {c: (self._image_of(c), self.created.get(c, time.time() + 3600)) for c in containers}

    # -- stage 3d: what an `up` may recreate, as Docker.recreation reads it ----------------
    # foreign: `docker inspect` items of other containers on the daemon
    # (other projects, none, one-offs given in full; fake_containers-style
    # dicts with HostConfig); exited: service -> this project's exited
    # containers of it; host_config: container -> its HostConfig
    # (otherwise its joins, as ImageDocker's, are VolumesFrom entries);
    # lose_replicas: up leaves one replica of each service it acted on.
    def container_info(self, containers):
        """container -> {id, image, joins, platform}; the ID derived from the
        name and the image ID it runs (a recreation on another image, a new ID)."""
        import hashlib

        out = {}
        for c in containers:
            image = self._image_of(c)
            out[c] = {"id": hashlib.sha256(f"{c}\0{image}".encode()).hexdigest(), "image": image,
                      "joins": list(getattr(self, "joins", {}).get(c, [])), "platform": {}}
        return out

    def live_items(self):
        """Every container on the fake daemon as `docker inspect` gives it:
        this project's (running, restarting, paused; one-offs), then foreign."""
        items = []
        groups = [(self.running_map, "running", False), (getattr(self, "restarting", {}), "restarting", False),
                  (getattr(self, "paused", {}), "paused", False), (getattr(self, "oneoffs", {}), "running", True),
                  (getattr(self, "exited", {}), "exited", False)]  # stopped replicas: never counted, still recreated
        for mapping, state, oneoff in groups:
            for svc, cs in mapping.items():
                for c in ([cs] if isinstance(cs, str) else list(cs)):
                    info = self.container_info([c]).get(c) or {}
                    host = getattr(self, "host_config", {}).get(c)
                    if host is None:
                        host = {"VolumesFrom": list(info.get("joins") or [])}
                    items.append({
                        "Id": info.get("id") or c, "Name": "/" + c, "Image": info.get("image", ""),
                        # (one instant for all, started a second later: every join current)
                        "Created": "2026-01-01T00:00:00.123456789Z",
                        "State": {"Status": state, "Running": state != "exited",
                                  "StartedAt": "2026-01-01T00:00:01.123456789Z"}, "HostConfig": host,
                        "Config": {"Labels": {"com.docker.compose.project": self.PROJECT,
                                              "com.docker.compose.service": svc,
                                              "com.docker.compose.config-hash": "0" * 64,
                                              "com.docker.compose.oneoff": "True" if oneoff else "False"}}})
        return items + list(getattr(self, "foreign", []))

    def _acted(self, cmd, services):
        """What an `up` (cmd) of services acts on, as dockerctl.up_closure:
        the services and their depends_on, transitively, unless --no-deps;
        never a service: build context only (Compose builds those, but
        doesn't recreate them; stage 3d review round 1)."""
        cfg = self.compose_services()
        seen, stack = set(services), list(services)
        while stack and "--no-deps" not in cmd:
            entry = cfg.get(stack.pop()) or {}
            for dep in list(entry.get("depends_on") or []):
                if dep not in seen:
                    seen.add(dep)
                    stack.append(dep)
        return sorted(seen)

    def recreation(self, cmd, services, floor=None):
        """Docker.recreation over this fake daemon (the real check,
        dockerctl.recreation_check). recreation_reads: each call's cmd."""
        from controllerd import dockerctl

        self.__dict__.setdefault("recreation_reads", []).append(list(cmd))
        fail = getattr(self, "recreation_error", None)
        if fail is not None:
            raise dockerctl.TargetRefused(fail)
        return dockerctl.recreation_check(self.live_items(), self.PROJECT, self._acted(cmd, services),
                                          {n: _raw_joins(s) for n, s in self.compose_services().items()}, floor)

    def _keep(self, acted, scales):
        """What `up` leaves running of the services it acted on: scales'
        count of each (`--scale`), else the compose file's (1); restarting
        and paused replicas recreated running. Services that ran one
        replica stay as they were (their running_map entry untouched)."""
        for svc in acted:
            before = [*(lambda v: [v] if isinstance(v, str) else list(v or []))(self.running_map.get(svc)),
                      *getattr(self, "restarting", {}).get(svc, []), *getattr(self, "paused", {}).get(svc, [])]
            if not before:
                continue
            n = 1 if getattr(self, "lose_replicas", False) else int(scales.get(svc) or 1)
            if len(before) == 1 and n == 1 and not isinstance(self.running_map.get(svc), list) \
                    and svc in self.running_map:
                continue
            names = (before + [f"{svc}_c{i}" for i in range(len(before) + 1, n + 1)])[:n]
            self.running_map[svc] = names
            getattr(self, "restarting", {}).pop(svc, None)
            getattr(self, "paused", {}).pop(svc, None)

    # One-shots (stage 3d review round 2): conditions: dependant -> {dep:
    # its depends_on condition} (default service_started); exits: service
    # -> the exit code its replicas exit with during an `up` that acts on
    # it (a migration: 0, or 1 when it fails); one_shot_error: the message
    # a failed one_shot_replicas read raises.
    def raw_config(self):
        """The services as `config --format json` gives their depends_on."""
        conditions = getattr(self, "conditions", {})
        return {n: {"depends_on": {d: {"condition": conditions.get(n, {}).get(d, "service_started")}
                                   for d in s.get("depends_on") or []}}
                for n, s in self.compose_services().items()}

    def _run_one_shots(self, acted):
        """As the `up` that acts on them runs: each service of exits stops
        with its code (Docker.one_shot_replicas reads them afterwards)."""
        from controllerd import dockerctl

        self.last_one_shots = dockerctl.completion_deps(acted, self.raw_config())
        for svc, code in getattr(self, "exits", {}).items():
            if svc in acted and svc in self.running_map:
                found = self.running_map.pop(svc)
                names = [found] if isinstance(found, str) else list(found)
                self.__dict__.setdefault("finished", {})[svc] = [(n, code) for n in names]

    def one_shot_containers(self, services):
        """Docker.one_shot_containers over this fake: running replicas and
        those that exited 0 during the last `up`, by name."""
        from controllerd import dockerctl

        self.__dict__.setdefault("one_shot_reads", []).append(sorted(services))
        if getattr(self, "one_shot_error", None):
            raise dockerctl.DockerError(self.one_shot_error)
        out = {}
        for svc in services:
            found = self.running_map.get(svc)
            got = {"running": sorted([found] if isinstance(found, str) else list(found or [])),
                   "completed": sorted(n for n, code in getattr(self, "finished", {}).get(svc, []) if code == 0)}
            # (Docker's: each one's ID and image from that same read.)
            info = self.container_info([*got["running"], *got["completed"]])
            got["ids"] = {c: i["id"] for c, i in info.items()}
            got["images"] = {c: i["image"] for c, i in info.items()}
            out[svc] = got
        return out

    def one_shot_replicas(self, services):
        """Docker.one_shot_replicas over this fake: the counts of
        one_shot_containers."""
        return {s: len(got["running"]) + len(got["completed"]) for s, got in self.one_shot_containers(services).items()}

    def up_build(self, services, log, cancel=None):
        # As Docker.up_build: its guard's recreation check right before the
        # command (stage 3d: refused, nothing runs), then `--scale` for every
        # replica it counted.
        scales = self.recreation(["up", "-d", "--build"], services)
        self.last_scales = dict(scales)
        self.__dict__.setdefault("scaled", []).append(dict(scales))
        self.builds.append(list(services))
        log("$ docker compose up -d --build " + " ".join(services))
        acted = self._acted(["up"], services)
        self._keep(acted, scales)
        self._run_one_shots(acted)
        return self.build_code

    def build_no_cache(self, services, log, cancel=None):
        self.no_cache_builds.append(list(services))
        return self.build_code

    def own_image(self):
        return "sha256:self"

    def image_config(self, image):
        """The fake daemon's console image (its Config, which probe_env
        runs): it sets the HOME and PATH the console runs with, so the
        self-update helper gets the same (a mismatch's refusal:
        tests/test_review_fixes_s3a_r5.py)."""
        return {"Env": [f"{n}={os.environ[n]}" for n in ("HOME", "PATH") if n in os.environ], "User": ""}

    def probe_env(self, args):
        """Docker.probe_env, answered by the host's /bin/sh running the
        probe's script (fake_probe_env)."""
        self.__dict__.setdefault("probed", []).append(list(args))
        return fake_probe_env(args, self.image_config)

    def run_detached(self, args, log):
        self.detached.append(list(args))
        return 0


@pytest.fixture
def upstream(tmp_path):
    return Upstream(tmp_path / "up")


ADOPTED: dict = {}  # data dir -> {name: bytes} of what adopt_fixture last wrote there


def adopt_fixture(settings, docker=None):
    """Stage 3c: bind settings' Compose target in its data directory, as
    `controllerd adopt --show` then `--confirm` do (binding.plan, then
    binding.apply: the real code path; the target checks are left to the
    tests of each action), against a FakeDocker (default: any; their
    binding facts are fixed) or the Docker a test uses. Without
    CONTROLLERD_COMPOSE_FILES the compose directory gets a
    docker-compose.yml first if it has no compose file (adopt binds a file
    selection; tests that write their own overwrite it, a content edit).
    Returns the binding written."""
    from controllerd import binding
    from controllerd.store import Store

    compose_dir = Path(settings.compose_dir)
    compose_dir.mkdir(parents=True, exist_ok=True)
    if not settings.compose_files and not any(
            (compose_dir / n).is_file() for n in binding.DEFAULT_FILES + binding.OVERRIDE_FILES):
        (compose_dir / "docker-compose.yml").write_text("services: {}\n")
    store = Store(settings.data_dir)
    written = binding.apply(store, binding.plan(settings, store, docker or FakeDocker({}), undo=False))
    data = Path(settings.data_dir)
    ADOPTED[str(data)] = {n: (data / n).read_bytes() for n in (binding.BINDING, binding.INSTANCE)}
    return written


def adoption_kept(data_dir, files: dict) -> dict:
    """files (name -> bytes, as data_files() lists a data directory) without
    the binding adopt_fixture wrote there, when it is still byte for byte
    what it wrote: "nothing written" assertions then hold as before stage
    3c, and a changed binding still shows."""
    kept = ADOPTED.get(str(Path(data_dir)), {})
    return {n: b for n, b in files.items() if not (n in kept and kept[n] == b)}


def _fixture_settings(tmp_path) -> Settings:
    # Stage 3b: the data directory exists before anything uses it.
    (tmp_path / "data").mkdir(mode=0o700, exist_ok=True)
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
        # TestClient's Host (base_url http://testserver) besides the public URL's.
        allowed_hosts=["controllerd.example", "testserver"],
        # The owner's deployment: compose with controllerd's environment and
        # its own file discovery (the default, isolated, refuses actions
        # without CONTROLLERD_COMPOSE_FILES; test_compose_target_env.py).
        compose_env_mode="inherit",
    )


@pytest.fixture
def pristine_settings(tmp_path):
    """The settings fixture's values with nothing written yet: an empty data
    directory and no compose directory (tests of a fresh data directory's
    startup, stage 3b, and of an unadopted target, stage 3c)."""
    return _fixture_settings(tmp_path)


@pytest.fixture
def settings(tmp_path):
    # Stage 3c: checks and actions need an adopted Compose target (a fresh
    # data directory's checks are blocked until `controllerd adopt`). The shared
    # fixture's data directory is adopted for the FakeDocker target, through
    # the real adopt path (adopt_fixture: a compose.yaml in the compose
    # directory, then target-binding.json and instance.json, and logs/ from
    # the Store). Tests that need nothing written use pristine_settings.
    made = _fixture_settings(tmp_path)
    adopt_fixture(made)
    return made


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


__all__ = ["git", "commit", "FakeDocker", "Upstream", "adopt_fixture", "adoption_kept", "os"]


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
