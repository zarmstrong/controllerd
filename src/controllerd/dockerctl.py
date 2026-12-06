"""Docker and Compose queries against the live project."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import procs



# Every profile: a service started with --profile keeps running whatever
# profiles controllerd's own environment enables, and must stay managed.
ALL_PROFILES = ("--profile", "*")
DETACHED_TIMEOUT = 45  # seconds for `docker run -d` of the self-update helper

def _secret_envs(build: dict, top: dict) -> List[str]:
    names = []
    for item in build.get("secrets") or []:
        source = item.get("source") if isinstance(item, dict) else str(item)
        spec = top.get(source) or {}
        if isinstance(spec, dict) and spec.get("environment"):
            names.append(str(spec["environment"]))
    return sorted(set(names))


def _secret_files(build: dict, top: dict) -> List[str]:
    files = []
    for item in build.get("secrets") or []:
        source = item.get("source") if isinstance(item, dict) else str(item)
        spec = top.get(source) or {}
        if isinstance(spec, dict) and spec.get("file"):
            files.append(str(spec["file"]))
    return sorted(set(files))


class DockerError(Exception):
    pass


def parse_docker_time(value: str) -> Optional[float]:
    """Docker timestamps carry nanoseconds; Python parses at most microseconds."""
    if not value:
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", value.strip())
    if not m:
        return None
    frac = (m.group(2) or ".0")[:7]
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.fromisoformat(m.group(1) + frac + tz).timestamp()
    except ValueError:
        return None


def _includes(path: str, env: Optional[dict] = None) -> List[str]:
    """Files named in a compose file's top-level `include:` (short `- file`,
    long `path:`/`env_file:` with a value or a list, flow `[a, b]`, quoted
    or not), relative to that file. A small reader for this one key, not
    YAML: compose YAML that it misreads only means a file isn't watched."""
    from .fsutil import read_text

    text = read_text(path) or ""
    base = os.path.dirname(path)
    found: List[str] = []
    inside = False
    extends_indent: Optional[int] = None  # indent of an open `extends:` block
    for line in text.splitlines():
        bare = _strip_comment(line).rstrip()
        if not bare.strip():
            continue
        if not line[0].isspace() and not bare.startswith("-"):
            inside = bare.startswith("include:")
            if inside:
                found += _scalars(bare[len("include:"):])
            continue
        # extends: a service's settings (build ones included) can come from
        # another file: `extends: {file: ...}` or `file:` in an extends block.
        indent = len(line) - len(line.lstrip())
        if extends_indent is not None and (indent <= extends_indent):
            extends_indent = None
        flow = re.search(r"\bextends:\s*\{(.*)\}", bare)
        if flow:
            m = re.search(r"\bfile:\s*(\"[^\"]*\"|'[^']*'|[^,}]+)", flow.group(1))
            if m:
                found += _scalars(m.group(1))
        elif re.match(r"\s*extends:\s*$", bare):
            extends_indent = indent
        elif extends_indent is not None:
            m = re.match(r"\s*file:\s*(.+)$", bare)
            if m:
                found += _scalars(m.group(1))
        if not inside:
            continue
        m = re.match(r"\s*(?:-\s*)?(?:([A-Za-z_]+):)?\s*(.*)$", bare)
        key, value = m.group(1), m.group(2)
        if key in (None, "path", "env_file"):
            found += _scalars(value)
        elif key == "project_directory":
            # The included project reads its default .env from there.
            found += [os.path.join(d, ".env") for d in _scalars(value)]
    from .config import _interpolate

    found = [_interpolate(f, env or {}) for f in found]
    return [f if os.path.isabs(f) else os.path.normpath(os.path.join(base, f)) for f in found]


def _included_env(path: str) -> dict:
    from .config import _load_env_file

    return {**_load_env_file(Path(os.path.dirname(path)) / ".env", {}), **os.environ}


def _strip_comment(line: str) -> str:
    """line without a trailing # comment (one outside quotes)."""
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _scalars(value: str) -> List[str]:
    """The file names in a YAML value: a plain or quoted scalar, or a flow list."""
    value = value.strip()
    if not value:
        return []
    items = value[1:-1].split(",") if value.startswith("[") and value.endswith("]") else [value]
    out = []
    for item in items:
        item = item.strip().strip("'\"").strip()
        if item and not item.endswith(":"):
            out.append(item)
    return out


def _env_args(args) -> List[str]:
    """Build args whose value compose takes from the environment."""
    if isinstance(args, dict):
        return sorted(k for k, v in args.items() if v is None)
    if isinstance(args, list):
        return sorted(str(a) for a in args if "=" not in str(a))
    return []


def _unescape(value):
    """Undo compose config's "$$" escaping of a literal "$"."""
    return value.replace("$$", "$") if isinstance(value, str) else value


def _json_lines(text: str) -> List[dict]:
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class Docker:
    def __init__(self, compose_dir: Path) -> None:
        self.compose_dir = str(compose_dir)

    cancel: Optional[procs.CancelToken] = None  # set by Ops: reads stop when its job is cancelled

    def _project_env(self) -> dict:
        """What compose resolves variables from: the project's .env file,
        overridden by the process environment."""
        from .config import _load_env_file

        env: dict = {}
        for f in self.env_files():
            # Later files win, and see the earlier ones' values when they
            # interpolate, as in compose.
            env = _load_env_file(Path(f), env)
        return {**env, **os.environ}

    def env_files(self) -> List[str]:
        """The env files compose reads: COMPOSE_ENV_FILES if set, else .env."""
        listed = [f.strip() for f in os.environ.get("COMPOSE_ENV_FILES", "").split(",") if f.strip()]
        return [os.path.join(self.compose_dir, f) for f in (listed or [".env"])]

    def config_files(self) -> List[str]:
        """Files compose builds the project configuration from: the compose
        files (COMPOSE_FILE, or the default names and override), what they
        include (`include:` entries, recursively) and the env files. Used to
        notice the configuration changing while a build runs."""
        # COMPOSE_FILE may come from the shell or the project's env files.
        project_env = self._project_env()
        separator = project_env.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
        listed = [f for f in (project_env.get("COMPOSE_FILE") or "").split(separator) if f.strip()]
        if listed:
            todo = [os.path.join(self.compose_dir, f) for f in listed]
        else:
            todo = []
            for group in (("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml"),
                          ("compose.override.yaml", "compose.override.yml",
                           "docker-compose.override.yaml", "docker-compose.override.yml")):
                found = [os.path.join(self.compose_dir, n) for n in group if os.path.isfile(os.path.join(self.compose_dir, n))]
                todo += found[:1]
        files: List[str] = []
        env = self._project_env()  # include paths may use ${VARS}
        main = {os.path.normpath(f) for f in todo}
        while todo:
            f = os.path.normpath(todo.pop(0))
            if f in files:
                continue
            files.append(f)
            if f not in main and f.endswith((".yml", ".yaml")):
                # An included project reads the .env next to it on its own.
                files.append(os.path.join(os.path.dirname(f), ".env"))
            # An included file is interpolated with its own project's
            # environment: the .env beside it, under the process environment.
            own_env = env if f in main else _included_env(f)
            todo += [i for i in _includes(f, own_env) if i not in files]
        return list(dict.fromkeys(files + self.env_files()))

    def _compose(self, *args: str, timeout: float = 180):
        return procs.run(["docker", "compose", *ALL_PROFILES, *args], cwd=self.compose_dir, timeout=timeout, cancel=self.cancel)

    def compose_services(self) -> Dict[str, dict]:
        """Every service: name -> {build: {context, dockerfile, extra_contexts} | None, depends_on: [...]}."""
        res = self._compose("config", "--format", "json")
        if res.returncode != 0:
            raise DockerError("docker compose config failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        data = json.loads(res.stdout)
        services = data.get("services", {})
        top_secrets = data.get("secrets") or {}
        env = self._project_env()  # read once per call: .env edits count on the next one
        result = {}
        for name, svc in services.items():
            deps = svc.get("depends_on") or {}
            entry = {
                "build": None,
                "remote_build": False,
                "config_hash": "",
                "depends_on": sorted(deps if isinstance(deps, (dict, list)) else []),
            }
            build = svc.get("build")
            if isinstance(build, str):
                build = {"context": build}
            if build:
                # Everything that shapes the image besides the files: args, target, ...
                # The service-level platform picks the build platform too.
                shaping = {"build": build, "platform": svc.get("platform")}
                # Without one, compose builds for DOCKER_DEFAULT_PLATFORM.
                # Only counted when set, so unset keeps earlier records valid.
                default_platform = (env.get("DOCKER_DEFAULT_PLATFORM") or "").strip()
                # (build.platforms doesn't stop it: up --build builds the
                # default platform's image out of that list.)
                if default_platform and not svc.get("platform"):
                    shaping["default_platform"] = default_platform
                # `args: [NAME]` renders as NAME: null; compose takes the value
                # from its environment when building. Only those are added, so
                # other services' hashes (and records) stay as they were.
                unresolved = _env_args(build.get("args"))
                if unresolved:
                    shaping["env_args"] = {k: env.get(k) for k in unresolved}
                entry["config_hash"] = hashlib.sha256(json.dumps(shaping, sort_keys=True).encode()).hexdigest()[:16]
            # compose config escapes "$" as "$$" in its output, paths included.
            context = _unescape((build or {}).get("context"))
            if build and (not context or "://" in context):
                entry["remote_build"] = True  # built, but not from a local checkout
            elif context:
                extra = build.get("additional_contexts") or {}
                extra = list(extra.values() if isinstance(extra, dict) else [str(e).split("=", 1)[-1] for e in extra])
                extra = [_unescape(str(c)) for c in extra]
                entry["build"] = {
                    "context": context,
                    # dockerfile_inline: buildx writes the recipe to a temporary
                    # directory, so no Dockerfile in the context (nor its
                    # Dockerfile-specific ignore file) is used. "" says so.
                    "dockerfile": "" if build.get("dockerfile_inline") else (_unescape(build.get("dockerfile")) or "Dockerfile"),
                    "extra_contexts": [c for c in extra if c and "://" not in c and ":" not in c.split("/", 1)[0]],
                    # Remote sources (git or HTTP URLs) can't be checked or tracked.
                    "remote_contexts": [
                        str(c) for c in extra
                        if str(c).startswith("git@") or ("://" in str(c) and not str(c).startswith("docker-image://"))
                    ],
                    # "service:<name>": built from another service's image, so a build dependency.
                    "service_contexts": sorted({c[len("service:"):] for c in extra if str(c).startswith("service:")}),
                    "config_hash": entry["config_hash"],
                    # File-backed build secrets: inputs too, tracked by file metadata.
                    "secret_files": [_unescape(f) for f in _secret_files(build, top_secrets)],
                    # Environment-backed build secrets: their values can't be
                    # tracked, but the build still has to bypass the cache.
                    "secret_envs": _secret_envs(build, top_secrets),
                }
            result[name] = entry
        return result

    def build_services(self, services: Optional[Dict[str, dict]] = None) -> Dict[str, dict]:
        """Services with a local build context: name -> {context, dockerfile, extra_contexts}."""
        services = self.compose_services() if services is None else services
        return {name: s["build"] for name, s in services.items() if s.get("build")}

    def running(self) -> Dict[str, List[str]]:
        """Running services of the project: service -> its containers (every replica)."""
        res = self._compose("ps", "--format", "json")
        if res.returncode != 0:
            raise DockerError("docker compose ps failed: " + (res.stderr.strip().splitlines() or ["?"])[-1])
        result = {}
        for row in _json_lines(res.stdout):
            if str(row.get("State", "")).lower() == "running" and row.get("Service"):
                result.setdefault(row["Service"], []).append(row.get("Name") or row.get("Names") or "")
        return {svc: sorted(names) for svc, names in result.items()}

    def images(self, containers: Sequence[str]) -> Dict[str, Tuple[str, Optional[float]]]:
        """container -> (image ID, image creation time) of what it is running."""
        containers = [c for c in containers if c]
        if not containers:
            return {}
        res = procs.run(["docker", "inspect", *containers], timeout=60, cancel=self.cancel)
        if res.returncode != 0 and not res.stdout.strip():
            return {}
        images = {}
        for item in json.loads(res.stdout or "[]"):
            images[item.get("Name", "").lstrip("/")] = item.get("Image")
        ids = sorted({i for i in images.values() if i})
        if not ids:
            return {}
        res = procs.run(["docker", "image", "inspect", *ids], timeout=60, cancel=self.cancel)
        created = {}
        for item in json.loads(res.stdout or "[]"):
            created[item.get("Id")] = parse_docker_time(item.get("Created", ""))
        return {name: (img, created.get(img)) for name, img in images.items() if img}

    def up_build(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        # "--" keeps a service name from ever being read as an option.
        cmd = ["docker", "compose", *ALL_PROFILES, "up", "-d", "--build", "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

    def build_no_cache(self, services: Sequence[str], log: procs.LogFn, cancel: Optional[procs.CancelToken] = None) -> int:
        cmd = ["docker", "compose", *ALL_PROFILES, "build", "--no-cache", "--", *services]
        log("$ cd " + self.compose_dir + " && " + " ".join(cmd))
        return procs.stream(cmd, log, cwd=self.compose_dir, cancel=cancel)

    def own_image(self) -> Optional[str]:
        """Image ID of the container this process runs in (by its hostname)."""
        res = procs.run(["docker", "inspect", "--format", "{{.Image}}", socket.gethostname()], timeout=30, cancel=self.cancel)
        image = res.stdout.strip()
        return image if res.returncode == 0 and image else None

    def run_detached(self, args: Sequence[str], log: procs.LogFn) -> int:
        cmd = ["docker", "run", "-d", "--rm", *args]
        log("$ " + " ".join(cmd))
        # Not cancellable (a half-made launch is worse than a finished one),
        # but bounded well inside the console's shutdown wait
        # (jobs.SHUTDOWN_WAIT), so a stalled docker can't outlive shutdown.
        res = procs.run(cmd, timeout=DETACHED_TIMEOUT)
        for line in (res.stdout + res.stderr).strip().splitlines():
            log(line)
        return res.returncode
