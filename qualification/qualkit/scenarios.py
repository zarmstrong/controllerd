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
import shutil
import stat
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import rawhttp
from .context import Context
from .errors import CommandTimeout, DeadlineExceeded, Interrupted, RunAborted, ScenarioFailed
from .fixture import push_change
from .layout import CONSOLE_CONTAINER, CONSOLE_IMAGE, HELPER_PREFIX, PROJECT_LABEL, RUN_LABEL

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


# -- stage 2b: proxy trust ---------------------------------------------------------

TRUSTED_PROXIES = "CONTROLLERD_TRUSTED_PROXIES"
LOGIN_LIMIT = 5  # failed sign-ins per client address before 429 (web.Console.ip_limiter)
# The probe container that takes the proxy's former address if Docker hands
# it out again: a public image with no Compose labels (not the console's or
# a fixture service's image, which carry their project/service labels).
PROBE_IMAGE = "python:3.12-slim"
# Run inside the probe: LOGIN_LIMIT + 1 sign-ins straight to the console,
# each with its own X-Real-IP (argv[4:]); prints the probe's own address and
# the statuses (and each 429's Retry-After) as JSON.
PROBE_PY = r"""
import http.client, json, re, sys, urllib.parse
host, header_host, user = sys.argv[1], sys.argv[2], sys.argv[3]
statuses, retry_after, me = [], [], ""
for spoof in sys.argv[4:]:
    c = http.client.HTTPConnection(host, 8080, timeout=15)
    c.request("GET", "/login", headers={"Host": header_host, "X-Real-IP": spoof})
    r = c.getresponse()
    page = r.read().decode("utf-8", "replace")
    me = c.sock.getsockname()[0] if c.sock else me
    cookie = (r.getheader("Set-Cookie") or "").split(";", 1)[0]
    m = re.search(r'name="csrf" value="([^"]+)"', page)
    c.close()
    if r.status != 200 or not cookie or not m:
        statuses.append(-r.status)
        continue
    body = urllib.parse.urlencode({"username": user, "password": "wrong-password-probe", "csrf": m.group(1)})
    c = http.client.HTTPConnection(host, 8080, timeout=15)
    c.request("POST", "/login", body=body, headers={
        "Host": header_host, "Cookie": cookie, "X-Real-IP": spoof,
        "Content-Type": "application/x-www-form-urlencoded"})
    r = c.getresponse()
    r.read()
    me = c.sock.getsockname()[0] if c.sock else me
    c.close()
    statuses.append(r.status)
    if r.status == 429:
        retry_after.append(r.getheader("Retry-After"))
print(json.dumps({"ip": me, "statuses": statuses, "retry_after": retry_after}))
"""


def valid_retry_after(value: Optional[str]) -> bool:
    """A Retry-After of whole seconds, at least 1 (what every sign-in 429 carries)."""
    return value is not None and re.fullmatch(r"[1-9][0-9]{0,5}", value) is not None


def _sign_in_attempt(ctx: Context, host: str, port: int, headers: List[Tuple[str, str]], username: str) -> int:
    """One failed sign-in (a valid login token, a wrong password): its
    status. A 429 must carry a valid Retry-After (stage 2c)."""
    form_page = http(host, port, rawhttp.build("GET", "/login", host=HOST_HEADER, headers=headers))
    cookie = form_page.cookie(COOKIE) or ""
    m = re.search(r'name="csrf" value="([^"]+)"', form_page.text)
    if form_page.status != 200 or not cookie or not m:
        raise ScenarioFailed(f"GET /login ({host}): {form_page.status}, cookie {'set' if cookie else 'missing'}")
    ctx.redact.add_all([cookie, m.group(1)])
    body = rawhttp.form({"username": username, "password": "wrong-" + secrets.token_hex(8), "csrf": m.group(1)})
    post = http(host, port, rawhttp.build(
        "POST", "/login", host=HOST_HEADER, body=body,
        headers=headers + [("Cookie", f"{COOKIE}={cookie}"), ("Content-Type", "application/x-www-form-urlencoded")]))
    if post.status == 429 and not valid_retry_after(post.header("retry-after")):
        raise ScenarioFailed(f"a sign-in 429 ({host}) without a valid Retry-After: {post.header('retry-after')!r}")
    return post.status


def _bucket(ctx: Context, host: str, port: int, header: str, first: str, second: str, what: str) -> List[int]:
    """LOGIN_LIMIT failed sign-ins claiming `first` (in `header`), then one
    more claiming `first` and one claiming `second`: the statuses. Keyed on
    the header: 401 x LIMIT, 429, 401. Keyed on the connection: the last is
    429 too. Every 429 must carry a valid Retry-After (_sign_in_attempt).
    The first attempt is retried while the console answers 503 (a proxy
    selector not verified yet, after a restart).

    Stage 2c's atomic reservation leaves these sequences as they were: all
    seven attempts use one fresh username (10 allowed), so the username
    limit never answers; the sixth is refused by the client check before
    the body is read; the seventh, from another client, reserves both keys
    (username count 6)."""
    user = "qual-ptrust-" + secrets.token_hex(4)

    def first_try() -> str:
        status = _sign_in_attempt(ctx, host, port, [(header, first)], user)
        if status == 503:
            raise ScenarioFailed(f"{what}: sign-in answers 503 (proxy not verified)")
        return str(status)

    statuses = [int(retry(first_try, 90, ctx))]
    statuses += [_sign_in_attempt(ctx, host, port, [(header, first)], user) for _ in range(LOGIN_LIMIT)]
    statuses.append(_sign_in_attempt(ctx, host, port, [(header, second)], user))
    return statuses


def _ready(ctx: Context, what: str) -> str:
    """The console answers /healthz directly and the sign-in page through the proxy."""
    def check() -> str:
        info = ctx.inspect(CONSOLE_CONTAINER) or {}
        expect_health(ctx.container_ip(info, ctx.default_network()), 8080, "console")
        page = proxy_get(ctx, "/login")
        if page.status != 200:
            raise ScenarioFailed(f"{what}: GET /login through the proxy: {page.status}")
        return "ready"

    return retry(check, 180, ctx)


def _recreate(ctx: Context, service: str) -> None:
    ctx.must(ctx.compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--force-recreate", service,
                         timeout=300), f"recreating {service}")


@scenario("proxy_trust", requires=("health",))
def proxy_trust(ctx: Context) -> str:
    """CONTROLLERD_TRUSTED_PROXIES with the fixture's compose selector
    (compose:<project>/qproxy@<project>_default, the owner's recipe), set in
    the console's .env and the console recreated: (1) sign-ins through
    qproxy count against the address qproxy forwards (it replaces X-Real-IP
    from CF-Connecting-IP, as the owner's HAProxy does): five failures
    claiming one address lock out that address, not another; (2) direct
    sign-ins to the console with a spoofed X-Real-IP count against the
    connection's own address (the spoofed one changes nothing); (3) with
    qproxy stopped, every sign-in answers 503 with Retry-After while
    /healthz stays 200; (4) qproxy recreated on a new address (a probe
    container started meanwhile may take the old one) is trusted at once
    (as in (1)), and a probe holding the former address is keyed on it,
    its X-Real-IP ignored (the detail says whether Docker handed the former
    address out again, i.e. whether that case was exercised). Every sign-in
    429 in (1), (2) and (4) must carry a valid Retry-After. Afterwards
    the console's .env is restored byte for byte, the console recreated
    without the setting and qproxy left running."""
    env_file = ctx.layout.console / ".env"
    original = env_file.read_bytes()
    selector = f"compose:{ctx.project}/qproxy@{ctx.default_network()}"
    probe = f"qual-ptrust-probe-{ctx.run_id}"
    probe_started = False
    done: List[str] = []
    failure = None
    try:
        line = f"\n{TRUSTED_PROXIES}='{json.dumps([selector])}'\n".encode()
        env_file.write_bytes(original + line)  # in place: same inode and mode
        _recreate(ctx, "controllerd")
        _ready(ctx, "with the selector")
        console_ip = ctx.container_ip(ctx.inspect(CONSOLE_CONTAINER) or {}, ctx.default_network())

        # (1) Through the proxy: keyed on the address it forwards.
        got = _bucket(ctx, "127.0.0.1", ctx.proxy_port, "CF-Connecting-IP", "198.51.100.21", "198.51.100.22",
                      "through qproxy")
        if got != [401] * LOGIN_LIMIT + [429, 401]:
            raise ScenarioFailed(f"sign-ins through qproxy are not keyed on the forwarded address: {got}")
        done.append("through qproxy keyed on the forwarded address")

        # (2) Direct, spoofing X-Real-IP: keyed on the connection.
        got = _bucket(ctx, console_ip, 8080, "X-Real-IP", "198.51.100.31", "198.51.100.32", "direct")
        if got != [401] * LOGIN_LIMIT + [429, 429]:
            raise ScenarioFailed(f"direct sign-ins with a spoofed X-Real-IP are not keyed on the peer: {got}")
        done.append("direct spoofed X-Real-IP ignored (keyed on the peer)")

        # (3) The proxy stopped: no verified endpoint, 503 for everyone.
        old = ctx.service_container("qproxy")
        old_ip = ctx.container_ip(old, ctx.default_network())
        ctx.must(ctx.docker("stop", old["Id"], timeout=60), "docker stop qproxy")
        body = rawhttp.form({"username": "x", "password": "y", "csrf": "z"})
        stopped = http(console_ip, 8080, rawhttp.build(
            "POST", "/login", host=HOST_HEADER, body=body,
            headers=[("Content-Type", "application/x-www-form-urlencoded"), ("X-Real-IP", "198.51.100.41")]))
        if stopped.status != 503 or not (stopped.header("retry-after") or "").isdigit():
            raise ScenarioFailed(f"sign-in with qproxy stopped: {stopped.status}, Retry-After "
                                 f"{stopped.header('retry-after')!r} (expected 503 with Retry-After)")
        expect_health(console_ip, 8080, "console (proxy stopped)")
        done.append("proxy stopped: sign-in 503 + Retry-After, /healthz 200")

        # (4) A probe on the network (it may get the former address), then
        # the proxy recreated.
        ctx.must(ctx.docker("run", "-d", "--rm", "--pull", "missing", "--name", probe,
                            "--label", f"{RUN_LABEL}={ctx.run_id}", "--network", ctx.default_network(),
                            "--entrypoint", "sleep", PROBE_IMAGE, "600", timeout=300), "starting the probe")
        probe_started = True
        _recreate(ctx, "qproxy")
        new = ctx.service_container("qproxy")
        new_ip = ctx.container_ip(new, ctx.default_network())
        if new["Id"] == old["Id"]:
            raise ScenarioFailed("qproxy was not recreated")
        _ready(ctx, "after qproxy was recreated")
        got = _bucket(ctx, "127.0.0.1", ctx.proxy_port, "CF-Connecting-IP", "198.51.100.51", "198.51.100.52",
                      "through the recreated qproxy")
        if got != [401] * LOGIN_LIMIT + [429, 401]:
            raise ScenarioFailed(f"the recreated qproxy ({'new' if new_ip != old_ip else 'same'} address) is not "
                                 f"trusted: {got}")
        res = ctx.docker("exec", probe, "python", "-I", "-c", PROBE_PY, console_ip, HOST_HEADER,
                         "qual-ptrust-" + secrets.token_hex(4), *(["198.51.100.61"] * (LOGIN_LIMIT + 1)),
                         "198.51.100.62", timeout=120)
        try:
            seen = json.loads(ctx.must(res, "the probe's sign-ins").out)
        except ValueError:
            raise ScenarioFailed("the probe printed no JSON") from None
        if seen.get("statuses") != [401] * LOGIN_LIMIT + [429, 429]:
            raise ScenarioFailed(f"the probe's spoofed X-Real-IP was not ignored: {seen.get('statuses')}")
        probe_retry = seen.get("retry_after")
        if not isinstance(probe_retry, list) or len(probe_retry) != 2 or not all(
                isinstance(v, str) and valid_retry_after(v) for v in probe_retry):
            raise ScenarioFailed(f"the probe's 429s without a valid Retry-After: {probe_retry!r}")
        reused = new_ip != old_ip and seen.get("ip") == old_ip
        ctx.facts["proxy_old_address_reused"] = reused
        done.append(f"qproxy recreated ({'address changed' if new_ip != old_ip else 'same address'}) and trusted")
        done.append("the probe holding qproxy's former address is keyed on it, X-Real-IP ignored" if reused else
                    "the probe did not get qproxy's former address (former-address reuse not exercised; its "
                    "spoofed X-Real-IP was ignored)")
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _proxy_trust_cleanup(ctx, env_file, original, probe if probe_started else "", failure)
    done.append("every sign-in 429 carried a valid Retry-After")
    return "; ".join(done) + "; .env restored, console recreated without the setting"


def _proxy_trust_cleanup(ctx: Context, env_file: Path, original: bytes, probe: str, failure) -> None:
    """proxy_trust's restoration, every step whatever the others did: .env
    back byte for byte (first: it is local and can't hang on Docker), the
    probe removed, the console recreated, qproxy running, both answering.
    A step's failure (a CommandTimeout included) becomes a note and the
    rest still run. With an original failure, that failure is what the
    scenario reports, the notes appended to it; otherwise the notes fail it.
    The run's deadline, RunAborted or a signal ends the chain (the teardown,
    which runs next, removes what the run started); a signal then wins over
    the original failure, since it stops the run."""

    def remove_probe() -> None:
        res = ctx.docker("rm", "-f", probe, timeout=60, quiet=True)
        if not res.ok and "no such container" not in (res.err + res.out).lower():
            raise ScenarioFailed(f"exit {res.code} (the teardown removes it by its run label)")

    def proxy_running() -> None:
        if container_running(ctx, ctx.service_container("qproxy")["Id"]) is not True:
            _recreate(ctx, "qproxy")

    steps: List[Tuple[str, Callable[[], object]]] = [
        ("restoring the console's .env", lambda: env_file.write_bytes(original)),
        *([("removing the probe", remove_probe)] if probe else []),
        ("recreating the console without the setting", lambda: _recreate(ctx, "controllerd")),
        ("checking qproxy is running", proxy_running),
        ("waiting for the console and proxy", lambda: _ready(ctx, "after restoring")),
    ]
    problems: List[str] = []
    stop = None  # what ended the chain early
    for what, fn in steps:
        try:
            fn()
        except (DeadlineExceeded, RunAborted) as exc:
            problems.append(f"{what}: {exc}")
            stop = exc
            break
        except Exception as exc:  # noqa: BLE001 - a note; the next step still runs
            problems.append(f"{what}: {_describe(exc)}")
        except BaseException as exc:  # Interrupted
            stop = exc
            break
    if problems:
        ctx.runner.log("proxy_trust cleanup: " + "; ".join(problems))
    if failure is not None:
        _add_cleanup_notes(failure, problems)
    if stop is not None and (failure is None or not isinstance(stop, Exception)):
        raise stop
    if failure is None and problems:
        raise ScenarioFailed("cleanup failed: " + "; ".join(problems))


def _describe(exc: BaseException) -> str:
    if isinstance(exc, (ScenarioFailed, CommandTimeout)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def _add_cleanup_notes(failure: BaseException, problems: List[str]) -> None:
    """Append the cleanup's notes to the failure the scenario raises: its
    own message, which the results record, stays first."""
    if not problems or isinstance(failure, Interrupted):
        return
    note = "cleanup also failed: " + "; ".join(problems)
    if len(failure.args) == 1 and isinstance(failure.args[0], str):
        failure.args = (f"{failure.args[0]}; {note}",)
    elif not failure.args:
        failure.args = (note,)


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


# -- stage 3c: the target binding -------------------------------------------------

ADOPT = ("controllerd", "adopt")
DIGEST_LINE = re.compile(r"^Digest: ([0-9a-f]{64})$", re.M)


def parse_digest(text: str) -> str:
    """The digest `controllerd adopt --show` printed ('' if none, or several)."""
    found = DIGEST_LINE.findall(text or "")
    return found[0] if len(found) == 1 else ""


def adopt(ctx: Context, env: Optional[Dict[str, str]] = None, undo: bool = False, what: str = "adopt") -> str:
    """Stage 3c: `controllerd adopt [--undo] --show` in the console, then
    `--confirm` with exactly the digest it printed (env: per command, as
    console_exec takes it). Returns the digest."""
    extra = ("--undo",) if undo else ()
    show = ctx.must(console_exec(ctx, *ADOPT, *extra, "--show", "--wait-lock", "120", timeout=300, env=env),
                    f"{what}: controllerd adopt --show")
    digest = parse_digest(show.out)
    if not digest:
        raise ScenarioFailed(f"{what}: controllerd adopt --show printed no digest")
    ctx.must(console_exec(ctx, *ADOPT, *extra, "--confirm", digest, "--wait-lock", "120", timeout=300, env=env),
             f"{what}: controllerd adopt --confirm")
    return digest


@scenario("status")
def status(ctx: Context) -> str:
    """The fixture's fresh data directory is adopted first (stage 3c:
    `controllerd adopt --show`, then `--confirm` with its digest; unadopted,
    checks are blocked: exit 1, no repo read, no check result saved). Then `controllerd status --json`
    and `controllerd check` inside the console find the three source-built
    fixture repos (qapp, qproxy, controllerd), each up to date with no error
    or blocker, and skip nothing; check writes a new snapshot.json (the one
    the console shows) that says the same."""
    adopt(ctx, what="the fixture's target")  # stage 3c: a fresh data directory, adopted as an operator would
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
    tar of data/ from before the update is kept as the rollback archive.
    (Stage 3b: the helper runs the revision's image, whose `controllerd
    build` checks the data directory first, verifying the helper by its
    runtime ID and its /opt bind: a refusal there means no rebuild.)"""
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

    # (b) selections that disagree with the live containers' labels. Stage
    # 3c: such a selection can't be adopted (adopt --confirm runs these label
    # checks and refuses, naming the label), and an update with it is
    # refused before anything (it isn't the adopted target).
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
        show = ctx.must(console_exec(ctx, *ADOPT, "--show", "--wait-lock", "120", timeout=300, env=env),
                        f"adopt --show with {what}")
        res = console_exec(ctx, *ADOPT, "--confirm", parse_digest(show.out) or "0" * 64, "--wait-lock", "120",
                           timeout=300, env=env)
        done.append(expect_refusal(ctx, res, f"adopting {what}", needles))
        res = console_exec(ctx, *UPDATE, timeout=600, env=env)
        done.append(expect_refusal(ctx, res, what, ("controllerd adopt --show", "nothing was changed")))
        unmoved(f"the update with {what}")

    # (a) isolated, matching selection, one variable passed through.
    token = secrets.token_hex(6)
    qapp = ctx.service_container("qapp")
    ctx.note_image(qapp.get("Image", ""))
    others = bystanders(ctx, BYSTANDERS, console=True)
    env = {ENV_MODE: "isolated", COMPOSE_FILES: json.dumps([top]), COMPOSE_PROJECT: ctx.project,
           ENV_PASSTHROUGH: json.dumps([PASSTHROUGH_PROBE]),
           PROCESS_ONLY_PROBE: f"leaked-{token}", PASSTHROUGH_PROBE: f"passed-{token}"}
    # Stage 3c: this selection (mode, project, file, pass-through names) is
    # adopted first; then the update acts on it.
    adopt(ctx, env=env, what="the isolated selection")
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
    # Stage 3c: the owner's selection (the console's own .env: inherit, no
    # files) adopted again for the scenarios after this one.
    adopt(ctx, what="the owner's selection again")
    return (f"refused with the checkout unmoved and nothing touched: {'; '.join(done)}; isolated update with "
            f"project and file (adopted first) deployed {new[:12]}: qapp recreated ({served}), pass-through "
            "variable reached interpolation, process-only one did not; qjob, qtfd, qproxy, console untouched; "
            "the owner's selection adopted again")


# Data directories of the target_binding scenario: under /opt (the console
# mounts it, so they are on a bind mount as the storage checks want), named
# per run, removed afterwards.
BINDING_ROOT = "qual-binding-"
BINDING_INCLUDE = "qual-binding-include.yml"
BUILD_QAPP = ("controllerd", "build", "qapp", "--services", "qapp", "--wait-lock", "120")
DATA_DIR_ENV = "CONTROLLERD_DATA_DIR"


def expect_refused(ctx: Context, res, what: str, needles: Tuple[str, ...]) -> str:
    """A command that must have been refused (exit 1) with a message naming needles."""
    text = res.out + "\n" + res.err
    missing = [n for n in needles if n not in text]
    if res.ok or res.code != 1 or missing:
        raise ScenarioFailed(f"{what}: exit {res.code}; it must refuse (exit 1) naming "
                             f"{', '.join(missing) or 'its reason'}: {res.tail(ctx.redact, 4)}")
    return what


def with_include(text: str, path: str) -> str:
    """A top-level compose file's text with one more entry at the start of
    its block-style `include:` list (ScenarioFailed if it has none)."""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.rstrip() == "include:":
            return "\n".join(lines[:i + 1] + [f"  - {path}"] + lines[i + 1:])
    raise ScenarioFailed("the fixture's top-level compose file has no block-style include: list")


def _new_data_dir(root: Path, name: str) -> Path:
    path = root / name
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)  # whatever the umask: the storage checks want it private
    return path


def _binding(data: Path) -> dict:
    try:
        return json.loads((data / "target-binding.json").read_text())
    except (OSError, ValueError) as exc:
        raise ScenarioFailed(f"cannot read {data.name}/target-binding.json: {exc}") from None


def _binding_fresh(ctx: Context, root: Path) -> str:
    data = _new_data_dir(root, "fresh")
    env = {DATA_DIR_ENV: str(data)}
    qapp = ctx.service_container("qapp")
    # Blocked (the owner's "narrow blocked checks" decision, issue #12):
    # exit 1 naming the verdict and the adopt hint, no repo read, nothing saved.
    res = console_exec(ctx, "controllerd", "check", "--wait-lock", "120", timeout=600, env=env)
    expect_refused(ctx, res, "check on a fresh data directory",
                   ("check blocked: the Compose target isn't adopted", "controllerd adopt --show",
                    "docker exec -it controllerd controllerd adopt --show"))
    wrote = [n for n in ("snapshot.json", "state.json", "notified.json", "target-binding.json", "instance.json")
             if (data / n).exists()]
    if wrote:
        raise ScenarioFailed(f"the blocked check wrote {', '.join(wrote)}")
    before = tree_state(data)
    res = console_exec(ctx, *BUILD_QAPP, timeout=600, env=env)
    expect_refused(ctx, res, "build on a fresh data directory", ("controllerd adopt --show", "nothing was changed"))
    if tree_changes(before, tree_state(data)):
        raise ScenarioFailed(f"the refused build wrote {', '.join(tree_changes(before, tree_state(data)))}")
    if ctx.service_container("qapp")["Id"] != qapp["Id"]:
        raise ScenarioFailed("the refused build recreated qapp")
    show = ctx.must(console_exec(ctx, *ADOPT, "--show", "--wait-lock", "120", timeout=300, env=env), "adopt --show")
    if tree_changes(before, tree_state(data)):
        raise ScenarioFailed(f"adopt --show wrote {', '.join(tree_changes(before, tree_state(data)))}")
    digest = parse_digest(show.out)
    if not digest or ctx.project not in show.out:
        raise ScenarioFailed("adopt --show printed no digest, or not the fixture's project")
    ctx.must(console_exec(ctx, *ADOPT, "--confirm", digest, "--wait-lock", "120", timeout=300, env=env),
             "adopt --confirm")
    for name in ("target-binding.json", "instance.json"):
        mode = stat.S_IMODE(os.stat(data / name).st_mode)
        if mode != 0o600:
            raise ScenarioFailed(f"{name} was written with mode {oct(mode)}")
    if _binding(data).get("how") != "confirm":
        raise ScenarioFailed("the binding doesn't say it was confirmed")
    ctx.must(console_exec(ctx, *BUILD_QAPP, timeout=1200, env=env), "build after adopting")
    ctx.note_image(ctx.service_container("qapp").get("Image", ""))
    return ("fresh data dir: check blocked (exit 1, nothing saved), build refused (qapp untouched); adopt --show wrote "
            "nothing; --confirm bound it (0600); the build then ran")


def _binding_stale(ctx: Context, root: Path) -> str:
    data = root / "fresh"
    env = {DATA_DIR_ENV: str(data)}
    show = ctx.must(console_exec(ctx, *ADOPT, "--show", "--wait-lock", "120", timeout=300, env=env), "adopt --show")
    digest = parse_digest(show.out)
    kept = file_state(data / "target-binding.json")
    qtfd = ctx.service_container("qtfd")
    # The evidence changes between show and confirm: qtfd stops (started
    # again right after, whatever happens).
    ctx.must(ctx.docker("stop", "-t", "5", qtfd["Id"], timeout=60), "stopping qtfd")
    try:
        res = console_exec(ctx, *ADOPT, "--confirm", digest, "--wait-lock", "120", timeout=300, env=env)
        expect_refused(ctx, res, "a stale digest", ("digest doesn't match", "adopt --show` again"))
        if file_state(data / "target-binding.json") != kept:
            raise ScenarioFailed("the refused confirm changed target-binding.json")
    finally:
        ctx.must(ctx.docker("start", qtfd["Id"], timeout=60), "starting qtfd again")
    return "a digest shown before qtfd stopped was refused, the binding unchanged (qtfd started again)"


def _binding_include(ctx: Context, root: Path, top: Path, extra: Path, original: bytes) -> str:
    data = root / "fresh"
    env = {DATA_DIR_ENV: str(data)}
    fd = os.open(extra, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w") as fh:
        fh.write("# target_binding: an included file (no services)\nservices: {}\n")
    top.write_text(with_include(original.decode("utf-8"), str(extra)))
    qapp = ctx.service_container("qapp")
    res = console_exec(ctx, *BUILD_QAPP, timeout=600, env=env)
    expect_refused(ctx, res, "build after an include was added",
                   ("doesn't match its binding", "include section", "controllerd adopt --show"))
    if ctx.service_container("qapp")["Id"] != qapp["Id"]:
        raise ScenarioFailed("the refused build recreated qapp")
    adopt(ctx, env=env, what="the added include")
    ctx.must(console_exec(ctx, *BUILD_QAPP, timeout=1200, env=env), "build after adopting the include")
    ctx.note_image(ctx.service_container("qapp").get("Image", ""))
    return "an added include made it mismatched (build refused); adopted again, the build ran"


def _binding_legacy_and_undo(ctx: Context, root: Path) -> str:
    data = _new_data_dir(root, "legacy")
    env = {DATA_DIR_ENV: str(data)}
    # Data from before stage 3c: the fixture's own build records.
    records = (ctx.layout.data / "state.json").read_bytes()
    fd = os.open(data / "state.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(records)
    res = ctx.must(console_exec(ctx, "controllerd", "check", "--wait-lock", "120", timeout=600, env=env),
                   "controllerd check on legacy data")
    if "Adopted the Compose target automatically" not in res.out:
        raise ScenarioFailed(f"the first check on legacy data didn't adopt it: {res.tail(ctx.redact, 3)}")
    first = _binding(data)
    if (first.get("how"), first.get("generation"), first.get("state")) != ("auto-legacy", 1, "bound"):
        raise ScenarioFailed(f"the automatic binding is {first.get('how')}/{first.get('generation')}/{first.get('state')}")
    if not (data / "snapshot.json").exists():
        raise ScenarioFailed("the check that adopted legacy data saved no snapshot (it should run as matched)")
    adopt(ctx, env=env, undo=True, what="undo of the first adoption")
    undone = _binding(data)
    if (undone.get("state"), undone.get("generation")) != ("unbound", 2) or not (data / "instance.json").exists():
        raise ScenarioFailed("undoing the first adoption didn't leave it unbound with instance.json kept")
    res = console_exec(ctx, *BUILD_QAPP, timeout=600, env=env)
    expect_refused(ctx, res, "build after undoing the first adoption",
                   ("the first adoption was undone", "controllerd adopt --show"))
    return "legacy data adopted by its first check (auto-legacy); undoing it left actions refused"


def _binding_cleanup(ctx: Context, root: Path, top: Path, extra: Path, original: bytes, failure) -> None:
    """The top-level compose file put back byte for byte, the extra include
    and the scenario's data directories removed; failures become notes."""
    problems: List[str] = []
    try:
        if top.read_bytes() != original:
            top.write_bytes(original)
    except OSError as exc:
        problems.append(f"restoring {top}: {_describe(exc)}")
    try:
        extra.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        problems.append(f"removing {extra}: {_describe(exc)}")
    try:
        shutil.rmtree(root)  # never follows a link
    except FileNotFoundError:
        pass
    except OSError as exc:
        problems.append(f"removing {root}: {_describe(exc)}")
    if problems:
        ctx.runner.log("target_binding cleanup: " + "; ".join(problems))
    if failure is not None:
        _add_cleanup_notes(failure, problems)
    elif problems:
        raise ScenarioFailed("cleanup failed: " + "; ".join(problems))


@scenario("target_binding", requires=("status", "update_service"))
def target_binding(ctx: Context) -> str:
    """Stage 3c (controllerd adopt, target-binding.json), with data
    directories of its own under /opt (CONTROLLERD_DATA_DIR per command) and
    the fixture's real stack: (1) a fresh data directory: `controllerd
    check` is blocked (exit 1 with the adopt hint; no snapshot, state,
    notice or binding written),
    `controllerd build qapp` is refused naming `controllerd adopt --show`
    with nothing written and qapp untouched, `adopt --show` writes nothing,
    `adopt --confirm <its digest>` writes target-binding.json and
    instance.json 0600, and the build then runs; (2) a digest shown before
    the evidence changed (qtfd stopped, then started again) is refused and
    the binding is unchanged; (3) an include added to the top-level compose
    file makes the target mismatched (the build refused, qapp untouched);
    adopted again, the build runs; (4) a legacy data directory (the
    fixture's build records, inherit, no FILES, no binding) is adopted by
    its first `controllerd check` (auto-legacy, saved snapshot); undoing
    that first adoption leaves it unbound with instance.json kept and the
    build refused. The top-level file is put back byte for byte and the
    directories removed afterwards."""
    root = ctx.layout.opt / f"{BINDING_ROOT}{ctx.run_id}"
    top = ctx.layout.compose_dir / "docker-compose.yml"
    extra = ctx.layout.compose_dir / BINDING_INCLUDE
    original = top.read_bytes()
    os.mkdir(root, 0o700)
    done: List[str] = []
    failure = None
    try:
        done.append(_binding_fresh(ctx, root))
        done.append(_binding_stale(ctx, root))
        done.append(_binding_include(ctx, root, top, extra, original))
        done.append(_binding_legacy_and_undo(ctx, root))
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _binding_cleanup(ctx, root, top, extra, original, failure)
    return "; ".join(done)


# -- stage 3d: replicas, joined containers and the checkout lock ----------------------

# Containers this scenario starts with `docker run` (run-labelled, so the
# teardown finds one its cleanup missed): JOINER + what it joins + run id.
JOINER = "qual-joiner-"
CHECKOUT_LOCK = "controllerd.lock"  # in the checkout's common git directory (checkoutlock.py)
BUSYBOX = "busybox:1.37"  # qtfd's image (qjob's too, but it ran and exited: not a running service)
PULL_BUSYBOX = ("controllerd", "pull", BUSYBOX, "--yes", "--wait-lock", "120")
CHECK = ("controllerd", "check", "--wait-lock", "120")
# The fixture's console has registry image checks off (its env file:
# CONTROLLERD_CHECK_IMAGES=0, so it never reaches a registry on its own), and
# a check then saves no image rows: `controllerd pull` finds no image of a
# running service. The commands that resolve and pull qtfd's image turn
# them on for themselves only (docker exec -e): the check that saves the
# row, and the pull, whose refresh afterwards keeps it. The pull needs the
# registry anyway (Docker Hub, as the fixture's own image pulls).
IMAGES_ON = {"CONTROLLERD_CHECK_IMAGES": "1"}
# No --wait-lock: a held checkout lock refuses at once (Busy, exit 75).
BUILD_QAPP_NOW = ("controllerd", "build", "qapp", "--services", "qapp")
BUSY_EXIT = 75


# How the line controllerd logs once an `up` has ended starts: the replicas
# it passed as --scale (controllerd.ops.KEPT_REPLICAS, written by
# ops.kept_replicas_line; tests keep them equal). The `up`'s own command
# line shows a placeholder there, counted right before the start.
KEPT_REPLICAS = "Kept the replicas: "
KEPT_PASSED = " (passed as --scale)"


def kept_replicas(output: str) -> Optional[Dict[str, int]]:
    """The replicas the last `up` in a command's output was told to keep
    (service -> count), from its "Kept the replicas" line: {} when it
    passed none, None when there is no such line (or it can't be read)."""
    lines = [line.strip() for line in (output or "").splitlines() if line.strip().startswith(KEPT_REPLICAS)]
    if not lines:
        return None
    text = lines[-1][len(KEPT_REPLICAS):]
    if not text.endswith(KEPT_PASSED):
        return {} if text.startswith("none was running") else None
    out: Dict[str, int] = {}
    for part in text[:-len(KEPT_PASSED)].split(", "):
        service, _, count = part.rpartition(" ")
        if not service or not count.isdigit():
            return None
        out[service] = int(count)
    return out


def joiner_name(target: str, run_id: str) -> str:
    """The name of the container that joins target's network namespace."""
    return f"{JOINER}{target}-{run_id}"


def running_replicas(items: List[Optional[dict]]) -> List[str]:
    """The IDs of the running ones of `docker inspect` items, sorted;
    ScenarioFailed for an item that couldn't be read (None or no Id)."""
    out = []
    for item in items:
        if not isinstance(item, dict) or not item.get("Id"):
            raise ScenarioFailed("a container of the service couldn't be inspected")
        if (item.get("State") or {}).get("Running"):
            out.append(str(item["Id"]))
    return sorted(out)


def _replicas(ctx: Context, service: str) -> List[str]:
    return running_replicas([ctx.inspect(i) for i in ctx.service_containers(service)])


def _scale(ctx: Context, service: str, count: int, tfd: bool = False) -> None:
    """The owner's way to scale a service (`docker compose up --scale`, no
    rebuild or recreation of what runs); qtfd from tfd.yml directly, as the
    fixture started it (its labels name that file)."""
    files = ("-f", str(ctx.layout.compose_dir / "tfd.yml"), "-p", ctx.project) if tfd else ()
    ctx.must(ctx.compose(*files, "up", "-d", "--no-deps", "--no-build", "--pull", "never", "--no-recreate",
                         "--scale", f"{service}={count}", service, timeout=300),
             f"docker compose up --scale {service}={count}")


def _expect_replicas(ctx: Context, service: str, count: int, when: str) -> List[str]:
    found = _replicas(ctx, service)
    if len(found) != count:
        raise ScenarioFailed(f"{service} runs {len(found)} replica(s) {when}, not {count}")
    return found


def image_lines(snap: object, output: str = "") -> List[str]:
    """What a check said about registry images, for a failure message: the
    lines of its output (output) that mention an image, then its saved
    snapshot's images_error and one line per image row (ref, label,
    services, error), as `controllerd status` shows them."""
    lines = [line.strip() for line in (output or "").splitlines() if "image" in line.lower() and line.strip()]
    snap = snap if isinstance(snap, dict) else {}
    if snap.get("images_error"):
        lines.append(f"images_error: {snap['images_error']}")
    rows = snap.get("images")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        extra = [f"services {', '.join(map(str, row.get('services') or [])) or '-'}"]
        if row.get("error"):
            extra.append(str(row["error"]))
        lines.append(f"{row.get('ref')}: {row.get('label') or row.get('state') or '?'} ({'; '.join(extra)})")
    if not (isinstance(rows, list) and rows) and not snap.get("images_error"):
        lines.append("no image rows")
    return lines


def image_row(snap: object, ref: str) -> Optional[dict]:
    """The snapshot's image row for ref (None when it has none)."""
    rows = snap.get("images") if isinstance(snap, dict) else None
    hits = [r for r in rows if isinstance(r, dict) and r.get("ref") == ref] if isinstance(rows, list) else []
    return hits[0] if len(hits) == 1 else None


def _check_images(ctx: Context, ref: str) -> List[str]:
    """`controllerd check` with image checks on (IMAGES_ON), then the row
    it saved for ref (snapshot.json); ScenarioFailed naming what the check
    said about images when it fails or has no such row. Returns those
    lines (for a later failure message)."""
    res = console_exec(ctx, *CHECK, timeout=600, env=IMAGES_ON)
    try:
        snap = json.loads((ctx.layout.data / "snapshot.json").read_text())
    except (OSError, ValueError):
        snap = None
    said = image_lines(snap, res.out + "\n" + res.err)
    if not res.ok or image_row(snap, ref) is None:
        why = f"failed (exit {res.code}): {res.tail(ctx.redact, 4)}" if not res.ok else f"saved no row for {ref}"
        raise ScenarioFailed(f"controllerd check (image checks on) {why}; its images: "
                             + ctx.redact(" | ".join(said)))
    return said


def _start_joiner(ctx: Context, target: str, container_id: str) -> str:
    name = joiner_name(target, ctx.run_id)
    ctx.must(ctx.docker("run", "-d", "--name", name, "--label", f"{RUN_LABEL}={ctx.run_id}",
                        "--network", f"container:{container_id}", "busybox:1.37", "sleep", "3600", timeout=120),
             f"starting {name}")
    return name


def _recreation_replicas(ctx: Context) -> str:
    """qapp and qtfd scaled to 2 keep both replicas through an update's
    build (qapp recreated on a new image) and through a pull of qtfd's image."""
    _scale(ctx, "qapp", 2)
    before = _expect_replicas(ctx, "qapp", 2, "after `docker compose up --scale qapp=2`")
    for cid in before:
        ctx.note_image((ctx.inspect(cid) or {}).get("Image", ""))
    new = push_change(ctx, "qapp", "VERSION", "4\n", "qapp: version 4")
    ctx.must(console_exec(ctx, *UPDATE, timeout=1200), "controllerd update --no-prompt (qapp scaled to 2)")
    if ctx.head(ctx.layout.repo("qapp")) != new:
        raise ScenarioFailed(f"/opt/qapp is not at the pushed {new[:12]} after the update")
    after = _expect_replicas(ctx, "qapp", 2, "after the update's build")
    if set(after) & set(before):
        raise ScenarioFailed("the update did not recreate both qapp replicas on the new image")
    for cid in after:
        ctx.note_image((ctx.inspect(cid) or {}).get("Image", ""))
    lock = ctx.layout.repo("qapp") / ".git" / CHECKOUT_LOCK
    try:
        st = os.lstat(lock)
    except OSError as exc:
        raise ScenarioFailed(f"the update left no checkout lock at {lock}: {_describe(exc)}") from None
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode) != 0o600:
        raise ScenarioFailed(f"{lock} is not a regular file of mode 0600 ({oct(st.st_mode)})")

    _scale(ctx, "qtfd", 2, tfd=True)
    tfd_before = _expect_replicas(ctx, "qtfd", 2, "after `docker compose up --scale qtfd=2`")
    said = _check_images(ctx, BUSYBOX)
    res = console_exec(ctx, *PULL_BUSYBOX, timeout=900, env=IMAGES_ON)
    if not res.ok:
        raise ScenarioFailed(f"controllerd pull {BUSYBOX} failed (exit {res.code}): {res.tail(ctx.redact, 4)}; "
                             "the check's images: " + ctx.redact(" | ".join(said)))
    tfd_after = _expect_replicas(ctx, "qtfd", 2, "after the pull")
    how = "recreated on the pulled image" if set(tfd_after).isdisjoint(tfd_before) else (
        "already on the pulled image, left running" if tfd_after == tfd_before else "partly recreated")
    # (The replica count above is the evidence; this is what the pull says it
    # passed: logged once its `up` ended, the command line has a placeholder.)
    told = kept_replicas(res.out)
    if not told or told.get("qtfd") != 2:
        raise ScenarioFailed(f"the pull's `up` didn't pass --scale qtfd=2 (it logged {told!r} as kept): "
                             f"{res.tail(ctx.redact, 4)}")
    return (f"qapp scaled to 2: the update built {new[:12]} and recreated both (2 running, --scale kept); "
            f"{lock.name} created 0600; qtfd scaled to 2 kept both through a pull ({how})")


def _recreation_joiners(ctx: Context, joiners: List[str]) -> str:
    """A container that joined qapp's (qtfd's) network namespace makes the
    build (the pull) refuse, naming it, with the services' containers left
    as they were."""
    qapp = _expect_replicas(ctx, "qapp", 2, "before the joiner")
    name = _start_joiner(ctx, "qapp", qapp[0])
    joiners.append(name)
    res = console_exec(ctx, *BUILD_QAPP, timeout=600)
    expect_refused(ctx, res, "build with a container joined to qapp", (name, "Update them together by hand"))
    if _replicas(ctx, "qapp") != qapp:
        raise ScenarioFailed("the refused build recreated qapp")
    tfd = _expect_replicas(ctx, "qtfd", 2, "before the joiner")
    other = _start_joiner(ctx, "qtfd", tfd[0])
    joiners.append(other)
    # The actions since the last pull (the refused build among them) may
    # have refreshed the snapshot with image checks off (no image rows):
    # check again with them on, so the pull resolves the image and reaches
    # the joiner check.
    said = _check_images(ctx, BUSYBOX)
    res = console_exec(ctx, *PULL_BUSYBOX, timeout=600, env=IMAGES_ON)
    try:
        expect_refused(ctx, res, "pull with a container joined to qtfd", (other, "Update them together by hand"))
    except ScenarioFailed as exc:
        raise ScenarioFailed(f"{exc}; the check's images: " + ctx.redact(" | ".join(said))) from None
    if _replicas(ctx, "qtfd") != tfd:
        raise ScenarioFailed("the refused pull recreated qtfd")
    _remove_joiners(ctx, joiners)
    return f"{name} refused the build and {other} the pull, naming them; qapp and qtfd untouched"


def _recreation_busy(ctx: Context) -> str:
    """Another process holding qapp's checkout lock (this harness, as a
    second controllerd instance with its own data directory would) makes a
    build of it refuse Busy (exit 75) with qapp untouched; released, the
    same build runs and keeps both replicas."""
    import fcntl

    lock = ctx.layout.repo("qapp") / ".git" / CHECKOUT_LOCK
    qapp = _expect_replicas(ctx, "qapp", 2, "before the lock is held")
    fd = os.open(lock, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))  # never created here
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = console_exec(ctx, *BUILD_QAPP_NOW, timeout=600)
        text = res.out + "\n" + res.err
        if res.code != BUSY_EXIT or "is busy" not in text or "another controllerd instance" not in text:
            raise ScenarioFailed(f"the build while another process held {lock.name}: exit {res.code}, not Busy "
                                 f"({BUSY_EXIT}): {res.tail(ctx.redact, 4)}")
        if _replicas(ctx, "qapp") != qapp:
            raise ScenarioFailed("the build refused as Busy recreated qapp")
    finally:
        os.close(fd)
    ctx.must(console_exec(ctx, *BUILD_QAPP_NOW, timeout=1200), "the build once the lock was released")
    _expect_replicas(ctx, "qapp", 2, "after the build once the lock was released")
    return f"with {lock.name} held elsewhere the build refused Busy (exit {BUSY_EXIT}), qapp untouched; released, it ran"


def _remove_joiners(ctx: Context, joiners: List[str]) -> List[str]:
    """`docker rm -f` each joiner; the problems, as notes."""
    problems = []
    for name in list(joiners):
        try:
            res = ctx.docker("rm", "-f", name, timeout=60, quiet=True)
        except CommandTimeout:
            problems.append(f"removing {name}: timed out")
            continue
        if res.ok or "no such container" in (res.err + res.out).lower():
            joiners.remove(name)
        else:
            problems.append(f"removing {name}: exit {res.code}")
    return problems


def _recreation_cleanup(ctx: Context, joiners: List[str], failure) -> None:
    """Joiners removed; qapp and qtfd back to one replica each (no
    recreation); failures become notes."""
    problems = _remove_joiners(ctx, joiners)
    for service, tfd in (("qapp", False), ("qtfd", True)):
        try:
            _scale(ctx, service, 1, tfd=tfd)
        except (ScenarioFailed, CommandTimeout) as exc:
            problems.append(f"scaling {service} back to 1: {_describe(exc)}")
    if problems:
        ctx.runner.log("recreation_safety cleanup: " + "; ".join(problems))
    if failure is not None:
        _add_cleanup_notes(failure, problems)
    elif problems:
        raise ScenarioFailed("cleanup failed: " + "; ".join(problems))


@scenario("recreation_safety", requires=("status", "update_service"))
def recreation_safety(ctx: Context) -> str:
    """Stage 3d, on the fixture's real stack: (1) qapp scaled to 2 with the
    owner's `docker compose up --scale` keeps both replicas through
    `controllerd update` (a pushed commit: both recreated on the new image),
    which creates qapp's .git/controllerd.lock 0600; qtfd scaled to 2 keeps
    both through `controllerd pull busybox:1.37` (its `up` passes --scale
    qtfd=2); (2) a `docker run --network container:<qapp replica>` makes
    `controllerd build qapp` refuse naming it, and one joined to qtfd makes
    the pull refuse, the services' container IDs unchanged; (3) while
    another process holds qapp's checkout lock, `controllerd build qapp`
    refuses Busy (exit 75) with qapp untouched, and runs once it is
    released. The joiners are removed and both services scaled back to one."""
    joiners: List[str] = []
    done: List[str] = []
    failure = None
    try:
        done.append(_recreation_replicas(ctx))
        done.append(_recreation_joiners(ctx, joiners))
        done.append(_recreation_busy(ctx))
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _recreation_cleanup(ctx, joiners, failure)
    return "; ".join(done)


# -- stage 3b: storage checks, cold outage and readiness ----------------------------

STORAGE_PROBE = "qual-storage-"  # + case + run id: run-labelled console containers
DATA_ENV = "CONTROLLERD_DATA_DIR"
NOT_ON_MOUNT = "/var/lib/qual-data"  # in the probe's own filesystem: no bind or volume holds it
COLD_DATA, COLD_SOCK = "/qualdata", "/qualsock"  # the cold probe's bind mounts
READY_WAIT = 120.0  # seconds: the retry backs off to 30 s between attempts, then the console re-execs
# What the console logs when its cold-mode check passes and it re-execs
# itself (controllerd.readiness.RESTART_LINE; tests keep them equal).
RESTART_LINE = "controllerd: storage verified; restarting the console to start normally"


def run_state(info: dict) -> Dict[str, object]:
    """A container's run state from its inspect: what moves when it is
    started, restarted or stopped (RUN_STATE, RestartCount), and its main
    process's PID. A re-exec inside the container changes none of it."""
    state = info.get("State") or {}
    out: Dict[str, object] = {k: state.get(k) for k in RUN_STATE}
    out["Pid"] = state.get("Pid")
    out["RestartCount"] = info.get("RestartCount")
    return out


def run_state_changes(before: Dict[str, object], after: Dict[str, object]) -> List[str]:
    """What differs between two run_state()s ("Key: old -> new"); [] when
    the container ran on (no restart, no new process)."""
    return [f"{key}: {before.get(key)!r} -> {after.get(key)!r}"
            for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]


def count_lines(logs: str, text: str) -> int:
    """How many log lines contain text."""
    return sum(1 for line in logs.splitlines() if text in line)
LEGACY_LOCK_MODE, LEGACY_LOGS_MODE, LEGACY_LOG_MODE = 0o644, 0o755, 0o644


def tree_state(root: Path, skip: Tuple[str, ...] = ()) -> Dict[str, Tuple[int, ...]]:
    """Everything under root (root included, links not followed): kind,
    permission bits, inode, size, mtime and ctime per relative name. Equal
    before and after means nothing was written, chmod'ed (even to the same
    mode), replaced or added. skip: names (relative) left out."""
    out = {}
    for path in [root, *sorted(root.rglob("*"))]:
        rel = str(path.relative_to(root))
        if rel in skip:
            continue
        st = os.lstat(path)
        out[rel] = (stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), st.st_ino, st.st_size, st.st_mtime_ns,
                    st.st_ctime_ns)
    return out


def tree_changes(before: dict, after: dict) -> List[str]:
    """What differs between two tree_state()s, by name only."""
    names = sorted(set(before) | set(after))
    return [n for n in names if before.get(n) != after.get(n)]


def expect_not_ready(host: str, port: int, where: str) -> str:
    """/healthz 200 (with and without Host), GET /readyz 503 "not ready" with
    no Host at all (as a health check sends it), and pages 503 with a valid
    Retry-After and no session cookie."""
    expect_health(host, port, where)
    ready = http(host, port, rawhttp.build("GET", "/readyz", version="HTTP/1.0"))
    if ready.status != 503 or ready.text.strip() != "not ready" or not valid_retry_after(ready.header("retry-after")):
        raise ScenarioFailed(f"{where} /readyz: {ready.status} {ready.text.strip()[:40]!r} (expected 503 not ready "
                             "with Retry-After)")
    for path in ("/", "/login"):
        page = http(host, port, rawhttp.build("GET", path, host=HOST_HEADER))
        cookie = "set" if page.cookie(COOKIE) else "none"
        if page.status != 503 or not valid_retry_after(page.header("retry-after")) or cookie == "set":
            raise ScenarioFailed(f"{where} GET {path}: {page.status}, Retry-After {page.header('retry-after')!r}, "
                                 f"cookie {cookie} (expected 503 with Retry-After, no cookie)")
    return f"{where}: /healthz 200, /readyz 503, pages 503 with Retry-After"


def expect_ready(host: str, port: int, where: str) -> str:
    ready = http(host, port, rawhttp.build("GET", "/readyz", version="HTTP/1.0"))
    if ready.status != 200 or ready.text.strip() != "ready":
        raise ScenarioFailed(f"{where} /readyz: {ready.status} {ready.text.strip()[:40]!r}")
    return f"{where} ready"


def sign_in(ctx: Context, host: str, port: int, password: str) -> str:
    """A browser-style sign-in as USERNAME directly against host:port; the
    dashboard must then answer 200. Returns the session cookie (redacted)."""
    form = http(host, port, rawhttp.build("GET", "/login", host=HOST_HEADER))
    first = form.cookie(COOKIE) or ""
    m = re.search(r'name="csrf" value="([^"]+)"', form.text)
    if form.status != 200 or not first or not m:
        raise ScenarioFailed(f"GET /login: {form.status}, csrf {'found' if m else 'missing'}")
    ctx.redact.add_all([first, m.group(1)])
    fields = rawhttp.form({"username": USERNAME, "password": password, "csrf": m.group(1)})
    post = http(host, port, rawhttp.build(
        "POST", "/login", host=HOST_HEADER, body=fields,
        headers=[("Cookie", f"{COOKIE}={first}"), ("Content-Type", "application/x-www-form-urlencoded")]))
    session = post.cookie(COOKIE) or ""
    ctx.redact.add(session)
    if post.status != 303 or not session:
        raise ScenarioFailed(f"POST /login: {post.status}, cookie {'set' if session else 'missing'}")
    page = http(host, port, rawhttp.build("GET", "/", host=HOST_HEADER, headers=[("Cookie", f"{COOKIE}={session}")]))
    if page.status != 200 or USERNAME not in page.text:
        raise ScenarioFailed(f"the dashboard after signing in: {page.status}")
    return session


def _probe_logs(ctx: Context, name: str) -> str:
    res = ctx.docker("logs", name, timeout=60, quiet=True)
    return ctx.redact(res.out + "\n" + res.err)


def _start_probe(ctx: Context, name: str, *args: str) -> dict:
    """A console container from the run's console image (`docker run`, run
    label, the fixture's network and .env; args: more options, then the
    image and its command); returns its inspect."""
    ctx.must(ctx.docker("run", "-d", "--name", name, "--label", f"{RUN_LABEL}={ctx.run_id}",
                        "--network", ctx.default_network(), "--env-file", str(ctx.layout.console / ".env"),
                        # Docker is only queried read-only (identity's inspect); compose
                        # never runs in a probe, so its directory needn't exist there.
                        "-e", "CONTROLLERD_COMPOSE_DIR=/tmp", *args, timeout=120), f"starting {name}")
    info = ctx.inspect(name)
    if not info:
        raise ScenarioFailed(f"cannot inspect {name}")
    return info


def _storage_wrong_mount(ctx: Context, image: str, probes: List[str]) -> str:
    name = f"{STORAGE_PROBE}mount-{ctx.run_id}"
    probes.append(name)
    # The image's own HEALTHCHECK command, run often so docker shows the result soon.
    info = _start_probe(ctx, name, "-e", f"{DATA_ENV}={NOT_ON_MOUNT}",
                        "-v", "/var/run/docker.sock:/var/run/docker.sock",
                        "--health-interval", "2s", "--health-start-period", "1s", "--health-retries", "1",
                        "--entrypoint", "sh", image, "-c",
                        f"install -d -m 700 {NOT_ON_MOUNT} && exec controllerd serve --host 0.0.0.0 --port 8080")
    ip = ctx.container_ip(info, ctx.default_network())
    detail = retry(lambda: expect_not_ready(ip, 8080, "wrong-mount console"), 60, ctx)

    def refused() -> str:
        logs = _probe_logs(ctx, name)
        if "is in the container's own filesystem" not in logs:
            raise ScenarioFailed(f"the wrong-mount console's log doesn't name the mount: {logs.strip()[-300:]!r}")
        return "refusal logged"

    retry(refused, 30, ctx)
    listed = ctx.must(ctx.docker("exec", name, "python", "-I", "-c",
                                 "import os, stat, sys; p = sys.argv[1]; "
                                 "print(oct(stat.S_IMODE(os.stat(p).st_mode)), sorted(os.listdir(p)))",
                                 NOT_ON_MOUNT, timeout=60), "listing the wrong-mount data directory").out.strip()
    if listed != "0o700 []":
        raise ScenarioFailed(f"the wrong-mount console wrote to its data directory: {listed}")

    def unhealthy() -> str:
        health = ((ctx.inspect(name) or {}).get("State") or {}).get("Health") or {}
        if health.get("Status") != "unhealthy":
            raise ScenarioFailed(f"docker shows the wrong-mount console as {health.get('Status')!r}, not unhealthy")
        return "unhealthy"

    retry(unhealthy, 60, ctx)
    return f"{detail}; the refusal names the mount; nothing written (no session.key, state.json or logs/); unhealthy"


def _storage_cold_outage(ctx: Context, image: str, probes: List[str], forwarders: list) -> str:
    from .sockfwd import UnixForwarder

    name = f"{STORAGE_PROBE}cold-{ctx.run_id}"
    scratch = ctx.layout.work / f"storage-{ctx.run_id}"
    data, sockdir = scratch / "data", scratch / "sock"
    for path in (scratch, data, sockdir):
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
    probes.append(name)
    info = _start_probe(ctx, name, "-e", f"{DATA_ENV}={COLD_DATA}", "-e", f"DOCKER_HOST=unix://{COLD_SOCK}/docker.sock",
                        "-v", f"{data}:{COLD_DATA}", "-v", f"{sockdir}:{COLD_SOCK}", image)
    ip = ctx.container_ip(info, ctx.default_network())
    before = tree_state(data)
    detail = retry(lambda: expect_not_ready(ip, 8080, "console without Docker"), 60, ctx)

    def unverified() -> str:
        if "could not verify the data directory's mount" not in _probe_logs(ctx, name):
            raise ScenarioFailed("the console without Docker doesn't log the unverified mount")
        return "logged"

    retry(unverified, 30, ctx)
    ctx.deadline.sleep(5)  # a few more retries
    expect_not_ready(ip, 8080, "console without Docker (later)")
    changed = tree_changes(before, tree_state(data))
    if changed:
        raise ScenarioFailed(f"the console without Docker wrote to its data directory: {', '.join(changed)}")
    if count_lines(_probe_logs(ctx, name), RESTART_LINE):
        raise ScenarioFailed("the console without Docker logged a restart")
    running = run_state(ctx.inspect(name) or {})
    if running.get("Status") != "running" or not running.get("Pid"):
        raise ScenarioFailed(f"the console without Docker isn't running: {running}")
    # Docker comes back: its socket appears where the console's DOCKER_HOST
    # points. The console re-execs itself (same container, same PID) and
    # starts normally.
    forwarders.append(UnixForwarder(str(sockdir / "docker.sock"), "/var/run/docker.sock").start())
    retry(lambda: expect_ready(ip, 8080, "console after Docker came back"), READY_WAIT, ctx, every=3)
    moved = run_state_changes(running, run_state(ctx.inspect(name) or {}))
    if moved:
        raise ScenarioFailed("the console was restarted instead of re-exec'ing itself: " + "; ".join(moved))

    def restart_logged() -> str:
        count = count_lines(_probe_logs(ctx, name), RESTART_LINE)
        if count != 1:
            raise ScenarioFailed(f"the console logged its restart {count} times, not once")
        return "restart logged once"

    retry(restart_logged, 30, ctx)
    password = secrets.token_urlsafe(24)
    ctx.redact.add(password)
    res = ctx.docker("exec", "-i", name, "controllerd", "set-password", "--username", USERNAME,
                     input=f"{password}\n{password}\n", timeout=120)
    ctx.must(res, "controllerd set-password (recovered console)")
    sign_in(ctx, ip, 8080, password)
    key = data / "session.key"
    if not key.is_file() or stat.S_IMODE(key.stat().st_mode) != 0o600:
        raise ScenarioFailed("the recovered console's session.key is missing or not 0600")
    ctx.redact.add_all(secret_values(key))
    return (f"{detail}; nothing written while Docker was away; Docker back: re-exec'd in place (StartedAt, "
            "RestartCount and PID unchanged, restart logged once), /readyz 200, set-password and sign-in work")


def _storage_legacy_modes(ctx: Context) -> str:
    data = ctx.layout.data
    for path in data.glob("*.lock"):
        os.chmod(path, LEGACY_LOCK_MODE)
    logs = data / "logs"
    os.chmod(logs, LEGACY_LOGS_MODE)
    for path in logs.iterdir():
        if path.is_file() and not path.is_symlink():
            os.chmod(path, LEGACY_LOG_MODE)
    helpers = data / "cancelled-helpers"
    if helpers.is_dir() and not any(helpers.iterdir()):
        helpers.rmdir()  # the owner's has none
    key = data / "session.key"
    kept = file_state(key)
    # jobs.json: rewritten by every console start (interrupted jobs marked),
    # which also changes the directory's own times: it is compared by kind,
    # mode and inode.
    skip = (".", "jobs.json")
    before, top = tree_state(data, skip=skip), tree_state(data)["."][:3]
    _recreate(ctx, "controllerd")
    ip = ctx.container_ip(ctx.inspect(CONSOLE_CONTAINER) or {}, ctx.default_network())
    retry(lambda: expect_ready(ip, 8080, "console on legacy modes"), READY_WAIT, ctx)
    changed = tree_changes(before, tree_state(data, skip=skip))
    if tree_state(data)["."][:3] != top:
        changed.insert(0, "data/ itself")
    if changed:
        raise ScenarioFailed(f"the console changed legacy entries on startup: {', '.join(changed)}")
    if file_state(key) != kept:
        raise ScenarioFailed("session.key changed across the restart")
    jobs = data / "jobs.json"
    if jobs.exists() and stat.S_IMODE(jobs.stat().st_mode) != 0o600:
        raise ScenarioFailed(f"jobs.json was written with mode {oct(stat.S_IMODE(jobs.stat().st_mode))}")
    page = retry(lambda: _expect_dashboard(ctx), 60, ctx)
    locks = len(list(data.glob("*.lock")))
    return (f"legacy modes ({locks} locks 0644, logs/ 0755, logs 0644, no cancelled-helpers/): console ready, "
            f"inodes, modes and session.key unchanged; {page}")


# Stage 4a, run inside the console (`docker exec controllerd python3 -c`):
# the image's own git and controllerd code. argv[1]: "credential" (a scratch
# repo whose origin URL carries a password generated here, never on a
# command line, and a loopback listener inside the container: a console job
# fetches it), "owned" (a scratch checkout chowned to another uid, made once,
# then Git.toplevel under Settings.from_env(): CONTROLLERD_GIT_SAFE_DIRECTORIES
# as `docker exec -e` gives it) or "cleanup". Prints one JSON object; never
# the password.
GIT_TRUST_DIR = "/tmp/qual-gittrust"
GIT_TRUST_PY = r"""
import json, os, secrets, shutil, socket, subprocess, sys, tempfile, time
ROOT = sys.argv[2]
out = {}
if sys.argv[1] == "cleanup":
    shutil.rmtree(ROOT, ignore_errors=True)
    print(json.dumps({"removed": not os.path.exists(ROOT)}))
    sys.exit(0)
from controllerd import gitpolicy, gitrepo, jobs
from controllerd.config import Settings
from controllerd.store import Store
settings = Settings.from_env()
os.makedirs(ROOT, mode=0o700, exist_ok=True)
if sys.argv[1] == "credential":
    work = tempfile.mkdtemp(dir=ROOT)
    password = secrets.token_hex(16)
    lst = socket.socket()
    lst.bind(("127.0.0.1", 0))
    lst.listen(4)
    lst.setblocking(False)
    repo = os.path.join(work, "cred")
    subprocess.run(["git", "init", "-q", repo], check=True)
    url = "http://qualuser:%s@127.0.0.1:%d/x.git" % (password, lst.getsockname()[1])
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", url], check=True)
    data = os.path.join(work, "data")
    os.mkdir(data, 0o700)
    manager = jobs.JobManager(Store(data))
    job = manager.submit("check", "credential URL", "qualification",
                         lambda ctx: gitrepo.Git(repo, timeout=30, cancel=ctx.cancel).fetch("origin"))
    deadline = time.time() + 60
    while manager.get(job.id).status not in jobs.FINISHED and time.time() < deadline:
        time.sleep(0.1)
    log = manager.read_log(job.id)[0]
    stored = log + open(os.path.join(data, "jobs.json")).read()
    try:
        lst.accept()
        connected = True
    except BlockingIOError:
        connected = False
    out = {"status": manager.get(job.id).status, "refused": "plaintext credentials" in log,
           "masked": "http://***@127.0.0.1" in log, "connected": connected,
           "leaked": password in stored or "qualuser" in stored}
else:
    owned = os.path.join(ROOT, "owned")
    if not os.path.isdir(owned):
        subprocess.run(["git", "init", "-q", owned], check=True)
        for d, dirs, files in os.walk(owned):
            for n in [d] + [os.path.join(d, x) for x in dirs + files]:
                os.lchown(n, 4242, 4242)
    try:
        out = {"result": "ok", "top": gitrepo.Git.toplevel(owned)}
    except gitrepo.NotACheckout as exc:
        out = {"result": exc.kind, "message": str(exc)}
    out.update(path=owned, setting=list(settings.git_safe_directories),
               git=".".join(map(str, gitpolicy.git_version() or ())))
print(json.dumps(out))
"""


def _git_trust(ctx: Context, phase: str, env: Optional[Dict[str, str]] = None) -> dict:
    res = ctx.must(console_exec(ctx, "python3", "-c", GIT_TRUST_PY, phase, GIT_TRUST_DIR, env=env, timeout=180),
                   f"git trust probe ({phase})")
    try:
        return json.loads(res.out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise ScenarioFailed(f"git trust probe ({phase}) printed no JSON") from None


@scenario("git_trust", requires=("health", "status"))
def git_trust(ctx: Context) -> str:
    """Stage 4a (checkout ownership and Git trust) against the real image,
    inside the console: (1) the image's system git config trusts and
    rewrites nothing (no safe.directory, no url.*.insteadOf), and the
    fixture's checkouts (root-owned, as the console runs) passed `status`
    without it; (2) a console job fetching a repo whose origin URL carries a
    password fails before any connection (a loopback listener in the
    container sees none) with git's plaintext-credentials refusal, and
    neither the password nor the user name is in the job log or jobs.json;
    (3) a checkout chowned to another uid is refused as ownership (not "not
    a git checkout") while CONTROLLERD_GIT_SAFE_DIRECTORIES (docker exec -e)
    doesn't list it, accepted once its exact path is listed, and under a
    trailing /* entry (the image's git is 2.46 or later). The scratch
    directory is removed afterwards."""
    for key in ("safe.directory", r"^url\."):
        args = ("--get-all", key) if key == "safe.directory" else ("--get-regexp", key)
        res = console_exec(ctx, "git", "config", "--system", *args, timeout=60)
        if res.code != 1:
            raise ScenarioFailed(f"the image's system git config sets {key} (exit {res.code})")
    done = ["the image trusts and rewrites nothing"]
    failure = None
    try:
        cred = _git_trust(ctx, "credential")
        if cred.get("status") != "failed" or not cred.get("refused") or not cred.get("masked"):
            raise ScenarioFailed(f"the credential URL fetch was not refused as expected: {cred}")
        if cred.get("connected"):
            raise ScenarioFailed("git connected to the credential URL's port")
        if cred.get("leaked"):
            raise ScenarioFailed("the password or user name of the credential URL is in the job log or jobs.json")
        done.append("a credential URL is refused before connecting, nothing leaks into the job log")
        unlisted = _git_trust(ctx, "owned")
        owned = str(unlisted.get("path"))
        message = str(unlisted.get("message", ""))
        if unlisted.get("result") != "ownership" or "owned by another user" not in message \
                or "not a git" in message or "CONTROLLERD_GIT_SAFE_DIRECTORIES" not in message:
            raise ScenarioFailed(f"a checkout owned by another uid was not refused as ownership: {unlisted}")
        exact = _git_trust(ctx, "owned", env={"CONTROLLERD_GIT_SAFE_DIRECTORIES": json.dumps([owned])})
        if exact.get("result") != "ok" or exact.get("setting") != [owned]:
            raise ScenarioFailed(f"listing the exact path didn't make git accept it: {exact}")
        prefix = _git_trust(ctx, "owned", env={"CONTROLLERD_GIT_SAFE_DIRECTORIES": json.dumps([GIT_TRUST_DIR + "/*"])})
        if prefix.get("result") != "ok":
            raise ScenarioFailed(f"a /* entry didn't make git {prefix.get('git')} accept it: {prefix}")
        done.append(f"another uid's checkout refused as ownership until listed (exact path, /*; git {exact.get('git')})")
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            _git_trust(ctx, "cleanup")
        except Exception as exc:  # noqa: BLE001 - a note; the console's /tmp goes with its container
            ctx.runner.log(f"git_trust cleanup: {_describe(exc)}")
            if failure is None:
                raise
    return "; ".join(done)


@scenario("storage_readiness", requires=("health", "bootstrap_login"))
def storage_readiness(ctx: Context) -> str:
    """Stage 3b (storage checks, cold outage, readiness), with console
    containers started from the run's console image (`docker run`,
    run-labelled, on the fixture network, the console's .env): (1) a data
    directory in the container's own filesystem (no bind or volume):
    /healthz 200 with and without Host, /readyz 503, pages 503 with
    Retry-After and no cookie, the log names the mount, nothing is written
    there (no session.key, state.json or logs/), and docker shows it
    unhealthy (the image's HEALTHCHECK checks /readyz); (2) a data directory
    on a bind mount but Docker unreachable (DOCKER_HOST names a socket in a
    bind-mounted scratch directory where nothing listens): the same 503s,
    the log says the mount couldn't be verified, nothing written; then a
    unix-socket forwarder to the daemon starts there and within 120 s
    /readyz is 200 after the console re-exec'd itself (the container's
    StartedAt, RestartCount and PID unchanged; the restart line logged
    once), set-password works and a sign-in reaches the dashboard;
    (3) the fixture console's own data directory set to the owner's legacy
    modes (locks and logs 0644, logs/ 0755, no cancelled-helpers/) and the
    console recreated: ready, every entry's inode and mode and the session
    key unchanged (jobs.json aside: every start rewrites it, 0600), the
    earlier session still signed in. The probes and the forwarder are
    removed afterwards (the teardown removes run-labelled leftovers)."""
    image = (ctx.inspect(CONSOLE_CONTAINER) or {}).get("Image") or ""
    if not image:
        raise ScenarioFailed("cannot tell the console's image")
    check = ((ctx.inspect(image, "image") or {}).get("Config") or {}).get("Healthcheck")
    if "/readyz" not in json.dumps(check):
        raise ScenarioFailed("the console image's HEALTHCHECK does not check /readyz")
    probes: List[str] = []
    forwarders: list = []
    done: List[str] = []
    failure = None
    try:
        done.append(_storage_wrong_mount(ctx, image, probes))
        done.append(_storage_cold_outage(ctx, image, probes, forwarders))
        done.append(_storage_legacy_modes(ctx))
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _storage_cleanup(ctx, probes, forwarders, failure)
    return "; ".join(done)


def _storage_cleanup(ctx: Context, probes: List[str], forwarders: list, failure) -> None:
    """The forwarders stopped first (local: can't hang on Docker), then the
    probes removed; failures become notes, as in proxy_trust's cleanup."""
    problems: List[str] = []
    for fwd in forwarders:
        try:
            fwd.stop()
            if fwd.alive():
                problems.append("the socket forwarder's threads did not stop")
        except Exception as exc:  # noqa: BLE001 - a note
            problems.append(f"stopping the socket forwarder: {_describe(exc)}")
    stop = None
    for name in probes:
        try:
            res = ctx.docker("rm", "-f", name, timeout=60, quiet=True)
            if not res.ok and "no such container" not in (res.err + res.out).lower():
                problems.append(f"removing {name}: exit {res.code} (the teardown removes it by its run label)")
        except (DeadlineExceeded, RunAborted) as exc:
            problems.append(f"removing {name}: {exc}")
            stop = exc
            break
        except Exception as exc:  # noqa: BLE001 - a note; the next one still runs
            problems.append(f"removing {name}: {_describe(exc)}")
        except BaseException as exc:  # Interrupted
            stop = exc
            break
    if problems:
        ctx.runner.log("storage_readiness cleanup: " + "; ".join(problems))
    if failure is not None:
        _add_cleanup_notes(failure, problems)
    if stop is not None and (failure is None or not isinstance(stop, Exception)):
        raise stop
    if failure is None and problems:
        raise ScenarioFailed("cleanup failed: " + "; ".join(problems))
