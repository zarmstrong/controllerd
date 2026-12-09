"""Named scenarios, run in registration order against the fixture.

Adding one (later stages do): write a function taking the Context and
returning a short detail string, give it a docstring saying what it proves,
and decorate it with @scenario("name", requires=(...)). Raise ScenarioFailed
for a broken expectation. `requires` names scenarios registered earlier;
if one of them didn't pass, this one is skipped with the reason. The
teardown and its scope check (`teardown_scope`) always run last, outside
the registry. See qualification/README.md.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import secrets
import stat
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Tuple

from . import rawhttp
from .context import Context
from .errors import CommandTimeout, RunAborted, ScenarioFailed
from .fixture import push_change
from .layout import CONSOLE_CONTAINER, CONSOLE_IMAGE, HELPER_PREFIX, PROJECT_LABEL

USERNAME = "qualifier"
HOST_HEADER = "controllerd.qualification.invalid"
COOKIE = "controllerd_session"
# Seconds: the console's self-update (helper waits for the lock, builds,
# recreates the console, which then has to turn healthy).
SELF_UPDATE_WAIT = 1200


@dataclass(frozen=True)
class Scenario:
    name: str
    fn: Callable[[Context], str]
    requires: Tuple[str, ...]
    doc: str


REGISTRY: List[Scenario] = []


def scenario(name: str, requires: Tuple[str, ...] = (), registry: List[Scenario] = REGISTRY):
    """Register fn as a scenario. requires: names registered before it."""

    def deco(fn: Callable[[Context], str]):
        known = {s.name for s in registry}
        if name in known:
            raise ValueError(f"scenario {name!r} is registered twice")
        missing = [r for r in requires if r not in known]
        if missing:
            raise ValueError(f"scenario {name!r} requires unknown or later scenarios: {missing}")
        doc = inspect.getdoc(fn) or ""
        if not doc:
            raise ValueError(f"scenario {name!r} needs a docstring saying what it proves")
        registry.append(Scenario(name, fn, tuple(requires), doc))
        return fn

    return deco


# -- helpers ------------------------------------------------------------------

# sha256 over a package tree (relative names and bytes, no bytecode). Run on
# the host over the checkout's src/controllerd and in the console over the
# installed package, so both sides use the same code.
DIGEST_PY = r"""
import hashlib, os, sys
if len(sys.argv) > 1:
    root = sys.argv[1]
else:
    import controllerd
    root = os.path.dirname(controllerd.__file__)
h = hashlib.sha256()
for d, dirs, files in os.walk(root):
    dirs[:] = sorted(x for x in dirs if x != "__pycache__")
    for f in sorted(files):
        if f.endswith(".pyc"):
            continue
        p = os.path.join(d, f)
        h.update(os.path.relpath(p, root).encode() + b"\0")
        with open(p, "rb") as fh:
            h.update(fh.read())
        h.update(b"\0")
print(h.hexdigest())
"""


def console_exec(ctx: Context, *args: str, timeout: float = 300, input: str = None, env: Dict[str, str] = None):
    """A command inside the console, as the README runs it (docker exec controllerd ...).
    env: variables set for this command only (`docker exec -e NAME=value`;
    synthetic values only: they are on the command line).

    Killing the local `docker exec` client on a timeout leaves the command
    running inside the container (the daemon owns it), where it could go on
    building and holding the run lock while the next scenario or the
    teardown runs. So a timeout, or the client dying of a signal, kills the
    console container, which ends every process in it; later scenarios then
    find it stopped and fail."""
    try:
        res = ctx.docker("exec", *(["-i"] if input is not None else []),
                         *[a for k, v in (env or {}).items() for a in ("-e", f"{k}={v}")], CONSOLE_CONTAINER, *args,
                         timeout=timeout, input=input)
    except CommandTimeout:
        kill_console(ctx)
        raise
    if res.code < 0 or res.code > 128:
        # Killed by a signal: the docker client itself (negative: the OOM
        # killer, say) or the command inside (128+n, which docker exec passes
        # on). Either way something may still run in the console (the command,
        # or a git/compose child it left behind), exactly as after a timeout.
        kill_console(ctx)
    return res


KILL_WAIT = 10.0  # seconds for a killed console to show as stopped


def kill_console(ctx: Context) -> None:
    """SIGKILL this run's console container (and with it every exec'd
    command). Unless Docker then confirms it is stopped (or gone), the
    command may still run: abort the run (the teardown kills it again first)
    rather than let the next scenarios run beside it."""
    try:
        res = ctx.docker("kill", CONSOLE_CONTAINER, timeout=60)
        how = f"docker kill exit {res.code}"
    except CommandTimeout:
        how = "docker kill timed out"
    end = time.monotonic() + KILL_WAIT  # SIGKILL from docker kill marks it manually stopped: no restart
    while True:
        running = _console_running(ctx)
        if running is False or time.monotonic() >= end:
            break
        time.sleep(0.5)
    if running is not False:
        state = "still running" if running else "its state could not be read"
        raise RunAborted(f"a command in the console timed out and the console was not confirmed stopped "
                         f"({how}; {state}); not running further scenarios beside it")


def _console_running(ctx: Context):
    return container_running(ctx, CONSOLE_CONTAINER)


def container_running(ctx: Context, name: str):
    """True/False from a successful inspect (False also when it no longer
    exists); None when Docker can't tell (inspect failed or timed out)."""
    try:
        res = ctx.docker("container", "inspect", "--", name, timeout=30, quiet=True)
    except CommandTimeout:
        return None
    if not res.ok:
        return False if "no such container" in (res.err + res.out).lower() else None
    try:
        items = json.loads(res.out or "[]")
    except ValueError:
        return None
    if not items:
        return None
    return bool((items[0].get("State") or {}).get("Running"))


def package_digests(ctx: Context) -> Tuple[str, str]:
    """(checkout's src/controllerd, installed package in the running console)."""
    host = ctx.must(ctx.runner.run([sys.executable, "-I", "-c", DIGEST_PY, str(ctx.layout.console / "src" / "controllerd")],
                                   timeout=60, quiet=True), "digest of the checkout").out.strip()
    inside = ctx.must(console_exec(ctx, "python", "-I", "-c", DIGEST_PY, timeout=60), "digest in the console").out.strip()
    return host, inside


def retry(fn: Callable[[], str], seconds: float, ctx: Context, every: float = 2.0) -> str:
    """fn() until it stops raising ScenarioFailed/OSError/ValueError, for at most seconds."""
    end = time.monotonic() + seconds
    while True:
        try:
            return fn()
        except (ScenarioFailed, OSError, ValueError) as exc:
            if time.monotonic() >= end:
                raise ScenarioFailed(f"{exc} (still after {int(seconds)}s)") from None
        ctx.deadline.sleep(every)


def http(host: str, port: int, raw: bytes) -> rawhttp.Response:
    return rawhttp.send(host, port, raw, timeout=15)


def expect_health(host: str, port: int, where: str) -> str:
    """/healthz with HTTP/1.1 (Host given) and a raw HTTP/1.0 request with no Host header."""
    no_host = rawhttp.build("GET", "/healthz", version="HTTP/1.0")
    if b"\r\nhost:" in no_host.lower():
        raise ScenarioFailed("the HTTP/1.0 probe would carry a Host header")
    for kind, raw in (("HTTP/1.1", rawhttp.build("GET", "/healthz", host=HOST_HEADER)), ("HTTP/1.0 without Host", no_host)):
        resp = http(host, port, raw)
        if resp.status != 200 or resp.text.strip() != "ok":
            raise ScenarioFailed(f"{where} /healthz ({kind}): {resp.status} {resp.text.strip()[:60]!r}")
    return f"{where} ok"


def proxy_get(ctx: Context, path: str, cookie: str = "") -> rawhttp.Response:
    headers = [("Cookie", f"{COOKIE}={cookie}")] if cookie else []
    return http("127.0.0.1", ctx.proxy_port, rawhttp.build("GET", path, host=HOST_HEADER, headers=headers))


def read_state(ctx: Context) -> dict:
    path = ctx.layout.data / "state.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ScenarioFailed(f"cannot read data/state.json: {exc}") from None


def file_state(path: Path) -> Tuple[str, int, int]:
    """(sha256 of the bytes, permission bits, owner): compared, never recorded."""
    st = os.stat(path)
    return hashlib.sha256(path.read_bytes()).hexdigest(), stat.S_IMODE(st.st_mode), st.st_uid


def secret_values(path: Path) -> List[str]:
    """What a data file holds that must never reach the results."""
    try:
        text = path.read_text()
    except OSError:
        return []
    if path.suffix == ".json":
        try:
            users = json.loads(text).get("users", {})
            return [str(v) for v in users.values()] + [text.strip()]
        except (ValueError, AttributeError):
            return [text.strip()]
    return [text.strip()]


# The run state that moves when a container is started, restarted or stopped
# without being recreated (same ID): an update must not do that either.
RUN_STATE = ("Status", "Running", "StartedAt", "FinishedAt", "ExitCode")
BYSTANDERS = ("qjob", "qtfd", "qproxy")


def bystanders(ctx: Context, services: Tuple[str, ...] = BYSTANDERS,
               console: bool = False) -> Dict[str, Tuple[str, dict, dict]]:
    """Container ID, labels and run state of the services an update must
    leave alone (and of the console, when it must stay up too)."""
    infos = {svc: ctx.service_container(svc) for svc in services}
    if console:
        info = ctx.inspect(CONSOLE_CONTAINER)
        if not info:
            raise ScenarioFailed("cannot inspect the controllerd container")
        infos["console"] = info
    out = {}
    for name, info in infos.items():
        state = info.get("State") or {}
        run = {k: state.get(k) for k in RUN_STATE}
        run["RestartCount"] = info.get("RestartCount")
        out[name] = (info["Id"], (info.get("Config") or {}).get("Labels") or {}, run)
    return out


def self_update_bystanders(ctx: Context) -> Tuple[str, ...]:
    """What the console's self-update must leave alone: the bystanders, and
    qapp once update_service brought it up to date (if that failed, this
    update may rightly rebuild it)."""
    return BYSTANDERS + (("qapp",) if ctx.state.get("qapp_settled") else ())


def check_bystanders(ctx: Context, before: Dict[str, Tuple[str, dict, dict]], when: str) -> None:
    after = bystanders(ctx, tuple(n for n in before if n != "console"), console="console" in before)
    for svc, (cid, labels, run) in before.items():
        now_id, now_labels, now_run = after[svc]
        if now_id != cid:
            raise ScenarioFailed(f"{svc} was recreated by {when} (it must be left alone)")
        if now_run != run:
            changed = sorted(k for k in run if run.get(k) != now_run.get(k))
            raise ScenarioFailed(f"{svc} was started, restarted or stopped by {when} ({', '.join(changed)} changed)")
        if now_labels != labels:
            changed = sorted(k for k in set(labels) | set(now_labels) if labels.get(k) != now_labels.get(k))
            raise ScenarioFailed(f"{svc}'s labels changed by {when}: {', '.join(changed)}")
    files = after["qtfd"][1].get("com.docker.compose.project.config_files", "")
    if not files.endswith("tfd.yml"):
        raise ScenarioFailed(f"qtfd's config_files label no longer names tfd.yml ({files})")


# -- baseline scenarios (stage 1a: they pin today's behaviour) -----------------

@scenario("identity")
def identity(ctx: Context) -> str:
    """The console container runs the image built from the revision under test:
    `controllerd` runs `controllerd:local` (same image ID), belongs to the
    fixture project, /opt/controllerd is at the revision with its compose.yaml
    unmodified, the installed package's files are byte-identical to the
    revision's src/controllerd, and `controllerd --version` matches its
    __version__. Records the image ID and the tool versions inside the image."""
    info = ctx.inspect(CONSOLE_CONTAINER)
    if not info or not (info.get("State") or {}).get("Running"):
        raise ScenarioFailed("the controllerd container is not running")
    image_id = info.get("Image", "")
    tagged = ctx.inspect(CONSOLE_IMAGE, "image") or {}
    if tagged.get("Id") != image_id:
        raise ScenarioFailed(f"controllerd runs {image_id[:19]}, but {CONSOLE_IMAGE} is {str(tagged.get('Id'))[:19]}")
    labels = (info.get("Config") or {}).get("Labels") or {}
    if labels.get(PROJECT_LABEL) != ctx.project or labels.get("com.docker.compose.service") != "controllerd":
        raise ScenarioFailed("the controllerd container is not the fixture project's controllerd service")
    head = ctx.head(ctx.layout.console)
    if head != ctx.sha:
        raise ScenarioFailed(f"/opt/controllerd is at {head[:12]}, not the revision {ctx.sha[:12]}")
    original = ctx.must(ctx.git("-C", str(ctx.source), "show", f"{ctx.sha}:compose.yaml"), "git show compose.yaml").out
    if (ctx.layout.console / "compose.yaml").read_text() != original:
        raise ScenarioFailed("/opt/controllerd/compose.yaml differs from the revision's")
    host, inside = package_digests(ctx)
    if not host or host != inside:
        raise ScenarioFailed("the installed controllerd package differs from the revision's src/controllerd")
    init = ctx.must(ctx.git("-C", str(ctx.source), "show", f"{ctx.sha}:src/controllerd/__init__.py"), "git show __init__.py").out
    m = re.search(r'__version__\s*=\s*"([^"]+)"', init)
    version = ctx.must(console_exec(ctx, "controllerd", "--version", timeout=60), "controllerd --version").out.strip()
    if not m or version != f"controllerd {m.group(1)}":
        raise ScenarioFailed(f"controllerd --version says {version!r}, the revision has {m.group(1) if m else '?'}")

    def inside_version(*argv: str) -> str:
        res = console_exec(ctx, *argv, timeout=60)
        return (res.out.strip() or res.err.strip()).splitlines()[0] if res.ok and (res.out or res.err).strip() else "unknown"

    ctx.facts["image_versions"] = {
        "controllerd": version,
        "git": inside_version("git", "--version"),
        "python": inside_version("python", "--version"),
        "docker_cli": inside_version("docker", "version", "--format", "{{.Client.Version}}"),
        "compose": inside_version("docker", "compose", "version", "--short"),
        "buildx": inside_version("docker", "buildx", "version"),
    }
    ctx.state.update(console_id=info["Id"], console_image=image_id)
    ctx.facts.setdefault("images", {})["console_initial"] = image_id
    ctx.note_image(image_id)
    return f"{CONSOLE_IMAGE} {image_id[:19]} built from {ctx.sha[:12]}; {version}; package files match the revision"


@scenario("health")
def health(ctx: Context) -> str:
    """GET /healthz answers 200 "ok" directly from the console (its address on
    the project network, no published port) and through the source-built
    proxy, each with an HTTP/1.1 request and with a raw HTTP/1.0 request that
    has no Host header at all (the owner's HAProxy health check sends exactly
    that)."""
    info = ctx.inspect(CONSOLE_CONTAINER) or {}
    ip = ctx.container_ip(info, ctx.default_network())
    direct = expect_health(ip, 8080, "console")
    # The proxy marks the backend up after its own checks pass.
    proxied = retry(lambda: expect_health("127.0.0.1", ctx.proxy_port, "proxy"), 60, ctx)
    return f"{direct}; {proxied} (HTTP/1.1 and HTTP/1.0 without Host)"


@scenario("bootstrap_login", requires=("health",))
def bootstrap_login(ctx: Context) -> str:
    """`controllerd set-password` through `docker compose exec` (the password
    fed on stdin twice, as getpass reads it without a terminal) creates the
    first user (users.json, mode 0600); then a browser-style login through
    the proxy: fetch the form and its CSRF token, POST it with the session
    cookie, follow the new cookie to an authenticated dashboard. The
    password is random and never printed."""
    password = secrets.token_urlsafe(24)
    ctx.redact.add(password)
    res = ctx.compose("exec", "-T", "controllerd", "controllerd", "set-password", "--username", USERNAME,
                      input=f"{password}\n{password}\n", timeout=120)
    ctx.must(res, "controllerd set-password")
    if "Saved." not in res.out:
        raise ScenarioFailed("set-password did not report the user as saved")
    users = ctx.layout.data / "users.json"
    key = ctx.layout.data / "session.key"
    for path in (users, key):
        if not path.exists():
            raise ScenarioFailed(f"data/{path.name} does not exist")
        ctx.redact.add_all(secret_values(path))
    if stat.S_IMODE(users.stat().st_mode) != 0o600:
        raise ScenarioFailed(f"users.json has mode {oct(stat.S_IMODE(users.stat().st_mode))}, not 0600")

    form = proxy_get(ctx, "/login")
    first = form.cookie(COOKIE) or ""
    m = re.search(r'name="csrf" value="([^"]+)"', form.text)
    if form.status != 200 or not first or not m:
        raise ScenarioFailed(f"GET /login through the proxy: {form.status}, cookie {'set' if first else 'missing'}, "
                             f"csrf {'found' if m else 'missing'}")
    ctx.redact.add_all([first, m.group(1)])
    body = rawhttp.form({"username": USERNAME, "password": password, "csrf": m.group(1)})
    post = http("127.0.0.1", ctx.proxy_port, rawhttp.build(
        "POST", "/login", host=HOST_HEADER, body=body,
        headers=[("Cookie", f"{COOKIE}={first}"), ("Content-Type", "application/x-www-form-urlencoded")],
    ))
    session = post.cookie(COOKIE) or ""
    ctx.redact.add(session)
    if post.status != 303 or post.header("location") != "/" or not session:
        raise ScenarioFailed(f"POST /login through the proxy: {post.status} to {post.header('location')!r}, "
                             f"cookie {'set' if session else 'missing'}")
    page = proxy_get(ctx, "/", session)
    if page.status != 200 or USERNAME not in page.text:
        raise ScenarioFailed(f"the dashboard with the session cookie: {page.status} (expected 200 for {USERNAME})")
    ctx.state["session_cookie"] = session
    return f"user {USERNAME} created via compose exec; signed in through the proxy; dashboard 200"


OTHER_SITE = "https://elsewhere.qualification.invalid"
UNLISTED_HOST = "unlisted.qualification.invalid"


def _declared_only(path: str, declared: int, headers: List[Tuple[str, str]]) -> bytes:
    """A POST that declares a body of `declared` bytes and sends none of it:
    an answer proves the console refused it without reading the body."""
    lines = [f"POST {path} HTTP/1.1", f"Host: {HOST_HEADER}", "Connection: close"]
    lines += [f"{k}: {v}" for k, v in headers]
    lines += ["Content-Type: application/json", f"Content-Length: {declared}"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


@scenario("browser_boundaries", requires=("bootstrap_login",))
def browser_boundaries(ctx: Context) -> str:
    """The console's browser boundaries through the proxy (which forwards the
    Host header unchanged): an unlisted Host gets 400; with the signed-in
    session cookie and the page's CSRF token, a POST with another site's
    Origin and one with `Origin: null` get 403, and one declaring a
    20000-byte body (none of it sent) gets 413 at once; POST /logout with a
    wrong token gets 403 and the session still works afterwards; a
    same-origin POST passes the boundary (cancelling a job that isn't
    running: 409, nothing started); /healthz over HTTP/1.0 without a Host
    header still answers 200 through the proxy."""
    session = str(ctx.state.get("session_cookie") or "")
    if not session:
        raise ScenarioFailed("no session cookie from bootstrap_login")
    cookie = ("Cookie", f"{COOKIE}={session}")
    port = ctx.proxy_port

    unlisted = http("127.0.0.1", port, rawhttp.build("GET", "/login", host=UNLISTED_HOST))
    if unlisted.status != 400:
        raise ScenarioFailed(f"GET /login with an unlisted Host: {unlisted.status}, expected 400")

    page = proxy_get(ctx, "/", session)
    m = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    if page.status != 200 or not m:
        raise ScenarioFailed(f"the dashboard with the session cookie: {page.status}, csrf token "
                             f"{'found' if m else 'missing'}")
    token = m.group(1)
    ctx.redact.add(token)
    action = [cookie, ("X-CSRF-Token", token)]

    for what, origin in (("another site's Origin", OTHER_SITE), ("Origin: null", "null")):
        resp = http("127.0.0.1", port, rawhttp.build("POST", "/api/check", host=HOST_HEADER,
                                                      headers=action + [("Origin", origin)]))
        if resp.status != 403:
            raise ScenarioFailed(f"POST /api/check with {what}: {resp.status}, expected 403")

    try:
        # Only the head: the proxy keeps the client side open waiting for the
        # declared body after relaying the answer, so EOF never comes.
        big = rawhttp.send_head("127.0.0.1", port, _declared_only("/api/check", 20000, action), timeout=15)
    except OSError as exc:  # e.g. a timeout: the console waited for the body
        raise ScenarioFailed(f"POST /api/check declaring 20000 bytes got no answer ({type(exc).__name__})") from None
    if big.status != 413:
        raise ScenarioFailed(f"POST /api/check declaring 20000 bytes: {big.status}, expected 413")

    wrong = rawhttp.form({"csrf": "wrong-" + secrets.token_hex(8)})
    out = http("127.0.0.1", port, rawhttp.build(
        "POST", "/logout", host=HOST_HEADER, body=wrong,
        headers=[cookie, ("Content-Type", "application/x-www-form-urlencoded")]))
    if out.status != 403:
        raise ScenarioFailed(f"POST /logout with a wrong token: {out.status}, expected 403")
    again = proxy_get(ctx, "/", session)
    if again.status != 200 or USERNAME not in again.text:
        raise ScenarioFailed(f"after a refused logout the session gets {again.status}, not the dashboard")

    job = "qualification-" + secrets.token_hex(6)
    same = http("127.0.0.1", port, rawhttp.build(
        "POST", f"/api/jobs/{job}/cancel", host=HOST_HEADER, headers=action + [("Origin", f"https://{HOST_HEADER}")]))
    if same.status != 409:
        raise ScenarioFailed(f"a same-origin POST with the CSRF token: {same.status}, expected 409 (no such job)")

    expect_health("127.0.0.1", port, "proxy")
    return ("unlisted Host 400; cross-site and null Origin 403; declared 20000-byte body 413 unread; "
            "wrong logout token 403, session kept; same-origin POST passes (409); /healthz without Host 200")


def _stat_sig(path: Path) -> Tuple[int, int, int]:
    try:
        st = path.stat()
    except FileNotFoundError:
        return (0, 0, 0)
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def snapshot_problems(snap: dict, expected: Tuple[str, ...], what: str) -> None:
    """Raise unless every expected repo is in the snapshot, up to date, with
    no error or blocker, and nothing was skipped."""
    repos = {r.get("name"): r for r in snap.get("repos", [])}
    missing = [n for n in expected if n not in repos]
    if missing:
        raise ScenarioFailed(f"{what} does not list {', '.join(missing)} (found {', '.join(sorted(map(str, repos)))})")
    bad = [f"{n}: {repos[n].get('state')} {repos[n].get('error') or ''} {'; '.join(repos[n].get('blockers') or [])}".strip()
           for n in expected
           if repos[n].get("state") != "ok" or repos[n].get("error") or repos[n].get("blockers")]
    if bad:
        raise ScenarioFailed(f"not up to date after setup ({what}): " + " | ".join(bad))
    if snap.get("skipped"):
        raise ScenarioFailed(f"{what} skipped services: " + ", ".join(str(s.get("service", "?")) for s in snap["skipped"]))


@scenario("status")
def status(ctx: Context) -> str:
    """`controllerd status --json` and `controllerd check` inside the console
    find the three source-built fixture repos (qapp, qproxy, controllerd),
    each up to date with no error or blocker, and skip nothing; check writes
    a new snapshot.json (the one the console shows) that says the same."""
    res = ctx.must(console_exec(ctx, "controllerd", "status", "--json", "--wait-lock", "120", timeout=600),
                   "controllerd status --json")
    try:
        snap = json.loads(res.out)
    except ValueError:
        raise ScenarioFailed("controllerd status --json printed no JSON") from None
    repos = {r.get("name"): r for r in snap.get("repos", [])}
    expected = ("controllerd", "qapp", "qproxy")
    snapshot_problems(snap, expected, "status")
    path = ctx.layout.data / "snapshot.json"
    # status --json saves a snapshot too: check must write a new one.
    was = _stat_sig(path)
    ctx.must(console_exec(ctx, "controllerd", "check", "--wait-lock", "120", timeout=600), "controllerd check")
    if _stat_sig(path) == was:
        raise ScenarioFailed("controllerd check did not write snapshot.json")
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ScenarioFailed(f"check saved no readable snapshot.json: {exc}") from None
    if sorted(str(r.get("name")) for r in saved.get("repos", [])) != sorted(map(str, repos)):
        raise ScenarioFailed("snapshot.json lists other repos than status")
    snapshot_problems(saved, expected, "the snapshot check saved")
    return "status and check list controllerd, qapp, qproxy: up to date, no errors, nothing skipped"


@scenario("update_service", requires=("status",))
def update_service(ctx: Context) -> str:
    """A commit pushed to qapp's origin is deployed by `controllerd update
    --no-prompt` inside the console: the checkout fast-forwards to it, qapp is
    rebuilt and recreated on a new image that serves the new code, its build
    record in state.json names the commit and image, and nothing else is
    recreated, started, restarted or stopped: not the console or the proxy,
    and neither the exited service nor the tfd.yml service, whose container
    IDs, run state (status, start and finish times, restart count) and
    (mixed) labels stay as they were."""
    qapp = ctx.service_container("qapp")
    before = bystanders(ctx, console=True)
    ctx.note_image((ctx.inspect(CONSOLE_CONTAINER) or {}).get("Image", ""))
    ctx.note_image(qapp.get("Image", ""))
    new = push_change(ctx, "qapp", "VERSION", "2\n", "qapp: version 2")
    ctx.must(console_exec(ctx, "controllerd", "update", "--no-prompt", "--wait-lock", "120", timeout=1200),
             "controllerd update --no-prompt")
    head = ctx.head(ctx.layout.repo("qapp"))
    if head != new:
        raise ScenarioFailed(f"/opt/qapp is at {head[:12]}, not the pushed {new[:12]} (no fast-forward)")
    after = ctx.service_container("qapp")
    if after["Id"] == qapp["Id"]:
        raise ScenarioFailed("qapp was not recreated")
    if after.get("Image") == qapp.get("Image"):
        raise ScenarioFailed("qapp runs the same image as before the update")
    ctx.note_image(after.get("Image", ""))
    ctx.facts.setdefault("images", {}).update(qapp_before=qapp.get("Image"), qapp_after=after.get("Image"))
    rec = (read_state(ctx).get("built") or {}).get("qapp") or {}
    if rec.get("sha") != new or rec.get("image") != after.get("Image") or rec.get("repo") != str(ctx.layout.repo("qapp")):
        raise ScenarioFailed(f"state.json's qapp record is not the new build (sha {str(rec.get('sha'))[:12]})")
    ip = ctx.container_ip(after, ctx.default_network())
    served = retry(lambda: _expect_qapp(ip, "2"), 30, ctx)
    check_bystanders(ctx, before, "the update")
    ctx.state["qapp_settled"] = True  # up to date: later updates must leave it alone
    return f"qapp fast-forwarded to {new[:12]}, rebuilt and recreated ({served}); qjob, qtfd, qproxy, console untouched"


def _expect_qapp(ip: str, version: str) -> str:
    resp = http(ip, 8000, rawhttp.build("GET", "/", host="qapp"))
    if resp.status != 200 or resp.text.strip() != f"qapp {version}":
        raise ScenarioFailed(f"qapp answers {resp.status} {resp.text.strip()[:40]!r}")
    return f"serves qapp {version}"


@scenario("self_update_helper", requires=("identity", "bootstrap_login", "status"))
def self_update_helper(ctx: Context) -> str:
    """A commit to the console's own origin (README.md only, inside the build
    context) deployed by `controllerd update --no-prompt` inside the console:
    it hands the rebuild to a detached `docker run` helper
    (controllerd-self-update-*), which waits for the run lock, rebuilds and
    recreates the console. The console comes back healthy on a new image
    built from that commit (its README and package match the checkout), with
    users.json and session.key byte-identical with the same modes, the same
    run.lock inode, the session cookie from bootstrap_login still accepted
    through the proxy (the detail says whether the console's address
    changed, i.e. whether the proxy's DNS re-resolution was exercised), its
    build record naming the commit, and the other services (qjob, qtfd,
    qproxy, and qapp once update_service passed) untouched. A
    tar of data/ from before the update is kept as the rollback archive."""
    data = ctx.layout.data
    kept = {name: file_state(data / name) for name in ("users.json", "session.key")}
    lock = data / "run.lock"
    if not lock.exists():
        raise ScenarioFailed("data/run.lock does not exist before the self-update")
    lock_inode = lock.stat().st_ino
    old = ctx.inspect(CONSOLE_CONTAINER) or {}
    old_id, old_image = old.get("Id", ""), old.get("Image", "")
    ctx.note_image(old_image)  # superseded below: the teardown removes it too
    old_ip = ctx.container_ip(old, ctx.default_network())
    watched = self_update_bystanders(ctx)
    before = bystanders(ctx, watched)

    archive = ctx.layout.work / "rollback" / "data-before-self-update.tar"
    archive.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(archive, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh, tarfile.open(fileobj=fh, mode="w") as tar:
        tar.add(str(data), arcname="data")
    ctx.facts["rollback"] = {"archive": str(archive), "bytes": archive.stat().st_size,
                             "console_image": old_image, "revision": ctx.sha}

    marker = f"<!-- controllerd qualification {ctx.run_id}: self-update probe -->"
    new = push_change(ctx, "controllerd", "README.md", f"\n{marker}\n", "docs: qualification self-update probe", append=True)
    res = ctx.must(console_exec(ctx, "controllerd", "update", "--no-prompt", "--wait-lock", "120", timeout=900),
                   "controllerd update --no-prompt (console)")
    names = set(re.findall(r"--name (" + re.escape(HELPER_PREFIX) + r"[0-9A-Za-z-]+)", res.out))
    listed = ctx.docker("ps", "-a", "--filter", f"name={HELPER_PREFIX}", "--format", "{{.Names}}", quiet=True)
    names |= {n for n in listed.out.split() if n.startswith(HELPER_PREFIX)}
    ctx.helpers.extend(sorted(n for n in names if n not in ctx.helpers))
    if not names:
        raise ScenarioFailed("the update did not launch a self-update helper")

    def done() -> str:
        for n in ctx.helpers:
            running = container_running(ctx, n)
            if running is None:  # an inspect error is not "gone"
                raise ScenarioFailed(f"cannot tell whether {n} has finished")
            if running:
                raise ScenarioFailed("the helper is still running")
        info = ctx.inspect(CONSOLE_CONTAINER) or {}
        if info.get("Id") == old_id or info.get("Image") == old_image:
            raise ScenarioFailed("the console was not recreated on a new image")
        st = info.get("State") or {}
        if not st.get("Running") or (st.get("Health") or {}).get("Status") != "healthy":
            raise ScenarioFailed(f"the new console is {st.get('Status')}/{(st.get('Health') or {}).get('Status')}")
        return info.get("Image", "")

    try:
        new_image = retry(done, SELF_UPDATE_WAIT, ctx, every=5)
    except ScenarioFailed as exc:
        raise ScenarioFailed(f"{exc}; helper log: {_helper_log_tail(ctx)}") from None
    ctx.note_image(new_image)
    ctx.facts.setdefault("images", {}).update(console_before_self_update=old_image, console_after_self_update=new_image)
    log = _helper_log_tail(ctx, lines=200)
    if "Built and restarted: controllerd" not in log:
        raise ScenarioFailed(f"the helper's log does not report the rebuild: {_helper_log_tail(ctx)}")
    if ctx.head(ctx.layout.console) != new:
        raise ScenarioFailed("/opt/controllerd is not at the pushed commit")
    if (ctx.inspect(CONSOLE_IMAGE, "image") or {}).get("Id") != new_image:
        raise ScenarioFailed(f"{CONSOLE_IMAGE} is not the image the console now runs")
    readme = console_exec(ctx, "python", "-I", "-c", "print(open('/app/README.md').read())", timeout=60)
    if marker not in readme.out:
        raise ScenarioFailed("the new image's README.md is not the pushed commit's")
    host, inside = package_digests(ctx)
    if host != inside:
        raise ScenarioFailed("the new console's package differs from the checkout's src/controllerd")
    rec = (read_state(ctx).get("built") or {}).get("controllerd") or {}
    if rec.get("sha") != new or rec.get("image") != new_image:
        raise ScenarioFailed(f"state.json's controllerd record is not the new build (sha {str(rec.get('sha'))[:12]})")
    for name, was in kept.items():
        if file_state(data / name) != was:
            raise ScenarioFailed(f"data/{name} changed across the self-update (bytes, mode or owner)")
    if lock.stat().st_ino != lock_inode:
        raise ScenarioFailed("data/run.lock was replaced (another inode): a lock holder would not exclude the new one")
    page = retry(lambda: _expect_dashboard(ctx), 60, ctx)
    ip = ctx.container_ip(ctx.inspect(CONSOLE_CONTAINER) or {}, ctx.default_network())
    expect_health(ip, 8080, "console")
    retry(lambda: expect_health("127.0.0.1", ctx.proxy_port, "proxy"), 60, ctx)
    # Docker may give the new container the old address; then the proxy's
    # DNS re-resolution was not exercised, and the result must say so.
    moved = ip != old_ip
    ctx.facts["console_address_changed"] = moved
    address = ("console address changed, the proxy reached the new one" if moved else
               "console kept its address (proxy DNS re-resolution not exercised)")
    check_bystanders(ctx, before, "the self-update")
    return (f"helper {', '.join(sorted(names))} rebuilt the console at {new[:12]}: image {old_image[:19]} -> "
            f"{new_image[:19]}, healthy; data files, modes and run.lock inode unchanged; {page}; {address}; "
            f"{', '.join(watched)} untouched" + ("" if "qapp" in watched else " (qapp not checked: update_service did not pass)"))


def _expect_dashboard(ctx: Context) -> str:
    page = proxy_get(ctx, "/", str(ctx.state.get("session_cookie") or ""))
    if page.status != 200 or USERNAME not in page.text:
        raise ScenarioFailed(f"the session cookie from before the update gets {page.status}, not the dashboard")
    return "the earlier session is still signed in"


def _helper_log_tail(ctx: Context, lines: int = 8) -> str:
    logs = sorted((ctx.layout.data / "logs").glob("self-update-*.log"))
    if not logs:
        return "(no self-update log)"
    try:
        text = logs[-1].read_text(errors="replace")
    except OSError as exc:
        return f"(unreadable: {exc})"
    return ctx.redact(" | ".join(text.strip().splitlines()[-lines:]))


# -- stage 3a: the Compose target and environment --------------------------------

ENV_MODE = "CONTROLLERD_COMPOSE_ENV_MODE"
ENV_PASSTHROUGH = "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH"
COMPOSE_PROJECT = "CONTROLLERD_COMPOSE_PROJECT"
COMPOSE_FILES = "CONTROLLERD_COMPOSE_FILES"
# qapp's interpolation probes (fixtures/owner/docker/docker-compose.yml).
PROCESS_ONLY_PROBE = "QUAL_PROCESS_ONLY_PROBE"
PASSTHROUGH_PROBE = "QUAL_PASSTHROUGH_PROBE"
# An extra compose file none of the containers was started with.
EXTRA_FILE = "qual-extra.yml"
UPDATE = ("controllerd", "update", "--no-prompt", "--wait-lock", "120")


def container_env(info: dict) -> Dict[str, str]:
    return dict(str(e).split("=", 1) for e in (info.get("Config") or {}).get("Env") or [] if "=" in str(e))


def expect_refusal(ctx: Context, res, what: str, needles: Tuple[str, ...]) -> str:
    """An update that must have been refused (exit 1) with a message naming needles."""
    text = res.out + "\n" + res.err
    if res.ok:
        raise ScenarioFailed(f"{what}: the update succeeded; it must refuse")
    missing = [n for n in needles if n not in text]
    if res.code != 1 or missing:
        raise ScenarioFailed(f"{what}: exit {res.code}, the refusal does not name {', '.join(missing) or '?'}: "
                             f"{res.tail(ctx.redact, 4)}")
    return what


@scenario("compose_target_env", requires=("status", "update_service"))
def compose_target_env(ctx: Context) -> str:
    """The Compose target and environment settings (CONTROLLERD_COMPOSE_*),
    set per command with `docker exec -e` while the console's own .env says
    inherit (the owner's mode), against a commit pushed to qapp's origin:
    (c) isolated mode without CONTROLLERD_COMPOSE_FILES refuses the update
    before the checkout moves; (b) a selection the live labels disagree with
    (another project name; an extra compose file) refuses, naming the label,
    with the checkout unmoved; through both, qapp, qjob, qtfd, qproxy and the
    console keep their container IDs, run state and labels; (a) isolated mode
    with the fixture's project and top-level file deploys the commit: qapp
    is recreated on a new image, and of two variables set only in the
    console's process environment for that command, the one named in
    CONTROLLERD_COMPOSE_ENV_PASSTHROUGH reaches compose's interpolation (in
    qapp's environment) and the other does not; nothing else is touched."""
    repo = ctx.layout.repo("qapp")
    top = str(ctx.layout.compose_dir / "docker-compose.yml")
    extra = ctx.layout.compose_dir / EXTRA_FILE
    watched = BYSTANDERS + ("qapp",)
    before = bystanders(ctx, watched, console=True)
    head = ctx.head(repo)
    new = push_change(ctx, "qapp", "VERSION", "3\n", "qapp: version 3")

    def unmoved(what: str) -> None:
        now = ctx.head(repo)
        if now != head:
            raise ScenarioFailed(f"{what}: /opt/qapp moved to {now[:12]} although the update was refused")
        check_bystanders(ctx, before, what)

    # (c) isolated without files: refused before the fetch and merge.
    res = console_exec(ctx, *UPDATE, timeout=600, env={ENV_MODE: "isolated"})
    done = [expect_refusal(ctx, res, "isolated without files", (COMPOSE_FILES, f"{ENV_MODE}=inherit"))]
    unmoved("the isolated update without files")

    # (b) selections that disagree with the live containers' labels.
    fd = os.open(extra, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w") as fh:
        fh.write("# compose_target_env: a file no container was started with\nservices: {}\n")
    selection = {ENV_MODE: "isolated", COMPOSE_FILES: json.dumps([top])}
    other = f"{ctx.project}-other"
    for what, env, needles in (
        ("another project", {**selection, COMPOSE_PROJECT: other},
         (f"belongs to Compose project {ctx.project!r}", f"{COMPOSE_PROJECT}={ctx.project}")),
        ("an extra file", {**selection, COMPOSE_FILES: json.dumps([top, str(extra)])},
         ("com.docker.compose.project.config_files", COMPOSE_FILES)),
    ):
        res = console_exec(ctx, *UPDATE, timeout=600, env=env)
        done.append(expect_refusal(ctx, res, what, needles + ("nothing was changed",)))
        unmoved(f"the update with {what}")

    # (a) isolated, matching selection, one variable passed through.
    token = secrets.token_hex(6)
    qapp = ctx.service_container("qapp")
    ctx.note_image(qapp.get("Image", ""))
    others = bystanders(ctx, BYSTANDERS, console=True)
    env = {ENV_MODE: "isolated", COMPOSE_FILES: json.dumps([top]), COMPOSE_PROJECT: ctx.project,
           ENV_PASSTHROUGH: json.dumps([PASSTHROUGH_PROBE]),
           PROCESS_ONLY_PROBE: f"leaked-{token}", PASSTHROUGH_PROBE: f"passed-{token}"}
    ctx.must(console_exec(ctx, *UPDATE, timeout=1200, env=env), "controllerd update --no-prompt (isolated)")
    if ctx.head(repo) != new:
        raise ScenarioFailed(f"/opt/qapp is not at the pushed {new[:12]} after the isolated update")
    after = ctx.service_container("qapp")
    ctx.note_image(after.get("Image", ""))
    if after["Id"] == qapp["Id"] or after.get("Image") == qapp.get("Image"):
        raise ScenarioFailed("the isolated update did not recreate qapp on a new image")
    seen = container_env(after)
    if seen.get("QUAL_PROCESS_ONLY") != "unset":
        raise ScenarioFailed("a variable only in the console's process environment reached compose's interpolation "
                             f"in isolated mode (QUAL_PROCESS_ONLY={seen.get('QUAL_PROCESS_ONLY')!r})")
    if seen.get("QUAL_PASSED") != f"passed-{token}":
        raise ScenarioFailed(f"the pass-through variable did not reach compose (QUAL_PASSED={seen.get('QUAL_PASSED')!r})")
    labels = (after.get("Config") or {}).get("Labels") or {}
    if labels.get(PROJECT_LABEL) != ctx.project or labels.get("com.docker.compose.project.config_files") != top:
        raise ScenarioFailed("the recreated qapp carries another project or files label than the selection")
    rec = (read_state(ctx).get("built") or {}).get("qapp") or {}
    if rec.get("sha") != new or rec.get("image") != after.get("Image"):
        raise ScenarioFailed(f"state.json's qapp record is not the isolated build (sha {str(rec.get('sha'))[:12]})")
    served = retry(lambda: _expect_qapp(ctx.container_ip(after, ctx.default_network()), "3"), 30, ctx)
    check_bystanders(ctx, others, "the isolated update")
    return (f"refused with the checkout unmoved and nothing touched: {'; '.join(done)}; isolated update with "
            f"project and file deployed {new[:12]}: qapp recreated ({served}), pass-through variable reached "
            "interpolation, process-only one did not; qjob, qtfd, qproxy, console untouched")
