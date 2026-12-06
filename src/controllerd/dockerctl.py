"""Docker and Compose queries against the live project."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import procs



# Every profile: a service started with --profile keeps running whatever
# profiles controllerd's own environment enables, and must stay managed.
ALL_PROFILES = ("--profile", "*")
# Seconds for `docker run -d` of the self-update helper, then at most for
# finding out what the daemon did. With procs.GRACE for stopping a timed-out
# client, all of it fits in the console's shutdown wait (jobs.SHUTDOWN_WAIT).
DETACHED_TIMEOUT = 30
RECONCILE_TIMEOUT = 20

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
    """Every file named by a compose file's `include:` entries (their paths,
    env files, and project directories' default .env) and `extends.file`,
    relative to that file. See _references."""
    entries, extends = _references(path, env)
    out = list(extends)
    for files, env_files, _ in entries:
        out += files + env_files
    return out


def _references(
    path: str, env: Optional[dict] = None, base: Optional[str] = None,
) -> Tuple[List[Tuple[List[str], List[str], str]], List[str]]:
    """What a compose file loads besides itself, interpolated with env:
    ([(included files, the env files their project reads)], extends files).
    Include entries are the short `- file` form, flow `[a, b]`, or long
    form with path/env_file/project_directory (a value or a list). Compose
    defaults: the project directory is the first file's, and its .env is
    the env file. A small reader for these keys, not YAML: compose YAML
    that it misreads only means a file isn't watched."""
    from .config import _interpolate
    from .fsutil import read_text

    text = _resolve_aliases(read_text(path) or "")
    # Relative paths resolve against the file's project directory (an
    # include's project_directory applies to the files it loads, nested ones
    # included); by default, the file's own directory.
    here = os.path.dirname(path)
    base = base or here

    def resolve(f: str, against: Optional[str] = None) -> str:
        f = _interpolate(f, env or {})
        return f if os.path.isabs(f) else os.path.normpath(os.path.join(against or base, f))

    items: List[dict] = []  # raw include entries: key -> [values]
    extends: List[str] = []
    inside = False
    item_indent: Optional[int] = None
    key_open: Optional[str] = None  # a key whose value continues as a list
    extends_indent: Optional[int] = None  # indent of an open `extends:` block
    for line in text.splitlines():
        bare = _strip_comment(line).rstrip()
        if not bare.strip():
            continue
        if not line[0].isspace() and not bare.startswith("-"):
            inside = bare.startswith("include:")
            item_indent, key_open = None, None
            if inside:
                items += [_include_item(v) for v in _flow_items(bare[len("include:"):])]
            continue
        indent = len(line) - len(line.lstrip())
        # extends: a service's settings (build ones included) can come from
        # another file: `extends: {file: ...}` or `file:` in an extends block.
        if extends_indent is not None and indent <= extends_indent:
            extends_indent = None
        flow = re.search(r"\bextends:\s*\{(.*)\}", bare)
        if flow:
            m = re.search(r"\bfile:\s*(\"[^\"]*\"|'[^']*'|[^,}]+)", flow.group(1))
            if m:
                extends += _scalars(m.group(1))
        elif re.match(r"\s*extends:\s*$", bare):
            extends_indent = indent
        elif extends_indent is not None:
            m = re.match(r"\s*file:\s*(.+)$", bare)
            if m:
                extends += _scalars(m.group(1))
            else:
                # a merged-in mapping: `<<: *template`, written inline above
                inline = re.search(r"\{(.*)\}", bare)
                fm = inline and re.search(r"\bfile:\s*(\"[^\"]*\"|'[^']*'|[^,}]+)", inline.group(1))
                if fm:
                    extends += _scalars(fm.group(1))
        if not inside:
            continue
        stripped = bare.strip()
        if stripped.startswith("-") and (item_indent is None or indent <= item_indent):
            item_indent = indent  # a new include entry
            items.append({})
            key_open = None
            stripped = stripped[1:].strip()
            if not stripped:
                continue
            if stripped.startswith("{"):
                items[-1] = _include_item(stripped)  # - {path: x, env_file: y}
                continue
        elif stripped.startswith("-") and key_open and items:
            items[-1].setdefault(key_open, []).extend(_scalars(stripped[1:]))  # list value
            continue
        if not items:
            continue
        m = re.match(r"([A-Za-z_]+):\s*(.*)$", stripped)
        if not m:
            items[-1].setdefault("path", []).extend(_scalars(stripped))  # short form
            continue
        key, value = m.group(1), m.group(2)
        key_open = key if not value.strip() else None
        if value.strip():
            items[-1].setdefault(key, []).extend(_scalars(value))
    entries = []
    for item in items:
        files = [resolve(f) for f in item.get("path", [])]
        if not files:
            continue
        dirs = [resolve(d) for d in item.get("project_directory", [])]
        project = dirs[0] if dirs else os.path.dirname(files[0])
        env_files = [resolve(f) for f in item.get("env_file", [])] or [os.path.join(project, ".env")]
        entries.append((files, env_files, project))
    # extends.file: watched as resolved against both directories (compose
    # versions differ; an extra watched path costs nothing).
    return entries, list(dict.fromkeys(p for f in extends for p in (resolve(f), resolve(f, here))))


_ANCHOR = r"[A-Za-z0-9_.-]+"


def _resolve_aliases(text: str) -> str:
    """text with YAML aliases (*name) of anchored scalars and lists replaced
    by their values written inline, and the anchors (&name) dropped: enough
    for the keys _references reads (include: *parts, - *one, path: *p).
    An anchored block list becomes a flow list."""
    # Quoted keys ("include": ..., {'path': x}) read like plain ones.
    text = re.sub(r"""(^|\n)(\s*(?:-\s+)?)(["'])([A-Za-z_][\w.-]*)\3(\s*):""", r"\1\2\4\5:", text)
    text = re.sub(r"""([{,]\s*)(["'])([A-Za-z_][\w.-]*)\2(\s*):""", r"\1\3\4:", text)
    lines = text.splitlines()
    anchors: dict = {}
    for k, line in enumerate(lines):
        bare = _strip_comment(line).rstrip()
        m = re.search(r"&(" + _ANCHOR + r")(?:\s+(.*))?$", bare)
        if not m:
            continue
        if m.group(2) and m.group(2).strip():
            anchors[m.group(1)] = m.group(2).strip()
            continue
        # A block value below it: a list ("- x" items) or a mapping of
        # scalars ("key: value"), written inline as a flow list or mapping.
        indent = len(line) - len(line.lstrip())
        items, pairs, child = [], [], None
        for nxt in lines[k + 1:]:
            nb = _strip_comment(nxt).rstrip()
            if not nb.strip():
                continue
            ni = len(nxt) - len(nxt.lstrip())
            stripped = nb.strip()
            if stripped.startswith("-") and ni >= indent and not pairs:
                items.append(stripped[1:].strip())
                continue
            if ni <= indent or items:
                break
            child = ni if child is None else child
            if ni == child and re.match(r"[A-Za-z_<][\w.<-]*:\s*\S", stripped):
                pairs.append(stripped)
            elif ni == child:
                break  # a nested block: beyond this reader
        if items:
            anchors[m.group(1)] = "[" + ", ".join(items) + "]"
        elif pairs:
            anchors[m.group(1)] = "{" + ", ".join(pairs) + "}"
    if not anchors:
        return text

    def swap(m):
        return m.group(1) + anchors.get(m.group(2), "*" + m.group(2))

    out = []
    for line in lines:
        line = re.sub(r"&" + _ANCHOR + r"\s*", "", line)
        out.append(re.sub(r"(^|[\s\[,{:])\*(" + _ANCHOR + r")", swap, line))
    return "\n".join(out)


def _included_env(env_files: Sequence[str], parent: dict) -> dict:
    """An included project's interpolation environment: its env files,
    under the including project's environment (which wins, as in compose)."""
    from .config import _load_env_file

    own: dict = dict(parent)  # visible to the env files' own ${VARS}
    for f in env_files:
        own = _load_env_file(Path(f), own)
    return {**own, **parent}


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


def _flow_items(value: str) -> List[str]:
    """The items of a flow list "[a, {path: b, env_file: c}]", mappings kept
    whole (commas inside braces don't split)."""
    value = value.strip()
    if not (value.startswith("[") and value.endswith("]")):
        return [value] if value else []
    items, depth, cur, quote = [], 0, "", ""
    for ch in value[1:-1]:
        if quote:
            quote = "" if ch == quote else quote  # (no escapes: rare in paths)
            cur += ch
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "," and depth == 0:
            items.append(cur.strip())
            cur = ""
            continue
        depth += {"{": 1, "[": 1, "}": -1, "]": -1}.get(ch, 0)
        cur += ch
    if cur.strip():
        items.append(cur.strip())
    return items


def _flow_mapping(value: str) -> Optional[dict]:
    """A flow mapping "{path: a, env_file: [b, c]}" -> key -> [values]."""
    value = value.strip()
    if not (value.startswith("{") and value.endswith("}")):
        return None
    out: dict = {}
    for part in _flow_items("[" + value[1:-1] + "]"):
        m = re.match(r"([A-Za-z_]+)\s*:\s*(.*)$", part)
        if m:
            out.setdefault(m.group(1), []).extend(_scalars(m.group(2)))
    return out


def _include_item(value: str) -> dict:
    """One include entry written inline: a file, or a flow mapping."""
    mapping = _flow_mapping(value)
    return mapping if mapping is not None else {"path": _scalars(value)}


def _scalars(value: str) -> List[str]:
    """The file names in a YAML value: a plain or quoted scalar, or a flow list."""
    value = value.strip()
    if not value:
        return []
    items = _flow_items(value)  # a flow list's items (quoted commas kept), or the value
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
            # compose-go's order (cli/options.go): .yml before .yaml for the
            # docker-compose names.
            for group in (("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml"),
                          ("compose.override.yaml", "compose.override.yml",
                           "docker-compose.override.yml", "docker-compose.override.yaml")):
                found = [os.path.join(self.compose_dir, n) for n in group if os.path.isfile(os.path.join(self.compose_dir, n))]
                todo += found[:1]
        files: List[str] = []
        # (file, the environment its ${VARS} resolve from, its project directory)
        top = os.path.dirname(os.path.normpath(todo[0])) if todo else self.compose_dir
        queue = [(os.path.normpath(f), project_env, top) for f in todo]
        while queue:
            f, env, base = queue.pop(0)
            if f in files:
                continue
            files.append(f)
            entries, extends = _references(f, env, base)
            queue += [(x, env, base) for x in extends]  # same project
            for included, env_files, project in entries:
                files += [e for e in env_files if e not in files]
                child = _included_env(env_files, env)
                queue += [(x, child, project) for x in included]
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
        name = args[list(args).index("--name") + 1] if "--name" in args else ""
        try:
            res = procs.run(cmd, timeout=DETACHED_TIMEOUT)
        except (KeyboardInterrupt, SystemExit):
            # Interrupted (CLI Ctrl-C/SIGTERM): the daemon may still start
            # it. It can't have built anything yet (it waits for the run
            # lock this process holds), so it is removed whatever its state.
            if name:
                procs.run(["docker", "rm", "-f", name], timeout=10)
            raise
        for line in (res.stdout + res.stderr).strip().splitlines():
            log(line)
        if res.returncode != 0 and name:
            return self._reconcile_detached(name, log, res.returncode)
        return res.returncode

    def _reconcile_detached(self, name: str, log: procs.LogFn, code: int) -> int:
        """After a failed (say, timed-out) `docker run -d`: the daemon may
        still have created or started the container. Started: it runs, so
        report it as such (0). Created only: removed, so it never starts.
        Bounded as a whole by RECONCILE_TIMEOUT (with the launch, inside
        the console's shutdown wait)."""
        deadline = time.monotonic() + RECONCILE_TIMEOUT

        def left() -> float:
            # Time a command may take: stopping one that times out takes
            # up to procs.GRACE more, kept inside the deadline too.
            return deadline - time.monotonic() - procs.GRACE

        state = ""
        res = subprocess.CompletedProcess([], 1, "", "")
        while left() >= 6:  # leaves room for the removal below
            res = procs.run(["docker", "inspect", "-f", "{{.State.Status}}", name], timeout=min(5.0, left() - 5))
            state = res.stdout.strip() if res.returncode == 0 else ""
            if state in ("running", "exited", "dead", "removing", "restarting", "paused"):
                log(f"{name} started after all ({state})")
                return 0
            time.sleep(1)
        if state == "created" and left() >= 1:
            # Only then: a container inspect couldn't see (slow daemon) may be
            # running a build, and killing it half-way is worse.
            gone = procs.run(["docker", "rm", "-f", name], timeout=min(10.0, left()))
            if gone.returncode == 0:
                log(f"Removed {name}, created but not started")
        elif state == "created":
            log(f"{name} was created but not started; remove it: docker rm -f {name}")
        elif res.returncode != 0 and "no such" not in (res.stderr or "").lower():
            log(f"Couldn't tell whether {name} started; check `docker ps -a --filter name={name}`")
        return code
