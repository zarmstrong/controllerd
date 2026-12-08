"""The web console (FastAPI)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, engine, images, notify, settings_page, summary
from .auth import MAX_USERNAME, RateLimiter, Users
from .config import Settings
from .jobs import FINISHED, JobContext, JobManager, JobResult
from .ops import Ops
from .procs import Cancelled, CancelToken
from .store import Busy, Store

HERE = Path(__file__).resolve().parent

AUTH_RECHECK = 5.0  # seconds between session checks on an open log stream

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


def reltime(ts: Optional[float]) -> str:
    if not ts:
        return "never"
    delta = max(0, int(time.time() - ts))
    if delta < 60:
        return "just now"
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if delta >= size:
            return f"{delta // size}{unit} ago"
    return "just now"


def clocktime(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""


class Console:
    """Everything the routes share."""

    def __init__(self, settings: Settings, ops_factory=None) -> None:
        self.settings = settings
        self.store = Store(settings.data_dir)
        self.users = Users(self.store)
        self.jobs = JobManager(self.store)
        self.ip_limiter = RateLimiter(limit=5, window=900)
        self.user_limiter = RateLimiter(limit=10, window=900)
        self.ops_factory = ops_factory or (lambda ctx: Ops(settings, self.store, ctx.log, cancel=ctx.cancel))
        self._stop = threading.Event()
        self._wake_w: Optional[int] = None

    # -- shutdown --------------------------------------------------------------
    def install_shutdown_watcher(self) -> None:
        """Lets a signal handler start shutdown safely: the handler only writes
        to a pipe, and this thread does the work that takes locks (the handler
        may interrupt the main thread while it holds them)."""
        r, w = os.pipe()
        os.set_blocking(w, False)
        self._wake_w = w

        def watch() -> None:
            try:
                os.read(r, 1)
            except OSError:
                return
            self.begin_shutdown()

        threading.Thread(target=watch, name="shutdown-watcher", daemon=True).start()

    def request_shutdown(self) -> None:
        """Async-signal-safe."""
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass

    # -- jobs ----------------------------------------------------------------
    def _refresh_after(self, ctx: JobContext, ops: Ops, paths) -> None:
        """_refresh after an action, also when it was cancelled or failed: the
        dashboard must not keep showing a state the action invalidated (say,
        "Up to date" for a build cancelled half-way). A cancelled job gets
        a short refresh of its own, unless the console is shutting down."""
        try:
            if not ctx.cancel.cancelled:
                self._refresh(ops, paths)  # None: every repo
                return
        except Exception as exc:  # noqa: BLE001 - try again below, uncancelled
            if not ctx.cancel.cancelled:
                ctx.log(f"Refreshing the status failed: {type(exc).__name__}")
        if self._stop.is_set():
            return

        class _Fresh:
            def __init__(self, ctx):
                self.job, self.log, self.cancel = ctx.job, ctx.log, CancelToken()

        fresh = _Fresh(ctx)
        timer = threading.Timer(30, fresh.cancel.cancel)  # a bounded refresh
        timer.daemon = True
        timer.start()
        try:
            again = self.ops_factory(fresh)
            self._refresh(again, paths)
        except Exception as exc:  # noqa: BLE001 - the action's own outcome stands
            ctx.log(f"Refreshing the status failed: {type(exc).__name__}")
        finally:
            timer.cancel()

    def _refresh(self, ops: Ops, paths) -> None:
        """Re-inspect repos after an action so the dashboard shows the result."""
        ops.refresh_snapshot(paths)

    def job_check(self, ctx: JobContext) -> str:
        ops = self.ops_factory(ctx)
        snap = ops.check(fetch=True)
        self._auto_summarize(ctx, snap)
        notify.notify(self.settings, self.store, snap, ctx.log, cancel=ctx.cancel)
        summary = f"{sum(1 for r in snap['repos'] if r['state'] != engine.OK)} repo(s) need attention"
        new_images = sum(1 for r in snap.get("images") or [] if r["state"] in (images.UPDATE, images.RESTART))
        if new_images:
            summary += f", {new_images} new image(s)"
        return summary

    def _auto_summarize(self, ctx: JobContext, snap: dict) -> None:
        """AI summaries at check time (CONTROLLERD_AI_AUTO_SUMMARIZE=1),
        before the notice that shows them. Never fails the check."""
        try:
            summary.auto_summarize(self.settings, self.store, snap, ctx.log, cancel=ctx.cancel)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - the check's own outcome stands
            ctx.log(f"AI summaries skipped: {type(exc).__name__}")

    def job_summarize(self, target: str):
        def fn(ctx: JobContext):
            snap = self.store.snapshot() or {}
            now = summary.current(self.settings)  # summarize() checks again right before sending
            found = summary.find(now, snap, target)
            if found is None:
                return JobResult(False, "nothing to summarize for it in the last check")
            row, which, text = found
            ctx.log(f"Asking {now.ai_model} for a summary of {row.get('name') or row['path']} "
                    f"({len(text)} characters of changelog) ...")
            try:
                entry = summary.summarize(self.settings, self.store, row, which, text, cancel=ctx.cancel)
            except summary.SummaryError as exc:
                ctx.log(f"Failed: {exc}")
                return JobResult(False, str(exc))
            for line in summary.lines(entry["summary"]):
                ctx.log("  " + line)
            return "summarized"

        return fn

    def job_update_all(self, ctx: JobContext) -> JobResult:
        ops = self.ops_factory(ctx)
        try:
            results = ops.update_all()
        finally:
            # Also after a failure part-way: earlier repos may be updated.
            self._refresh_after(ctx, ops, None)
        if not results:
            return JobResult(True, "nothing to update")
        built = sum(1 for _, r in results if r == "built")
        pulled = sum(1 for _, r in results if r == "pulled; nothing to rebuild")
        summary = f"{built} of {len(results)} repo(s) built"
        if pulled:
            summary += f", {pulled} pulled with nothing to rebuild"
        handoff = [r for _, r in results if r in ("console rebuild started", "failed: console rebuild not started")]
        if handoff:
            # Not counted as built: the helper builds once this job is over.
            started = handoff[0] == "console rebuild started"
            summary += "; console rebuild " + ("started in the background (see its log)" if started else "not started")
        ok = all(r in ("built", "pulled; nothing to rebuild", "console rebuild started") for _, r in results)
        return JobResult(ok, summary)

    def job_repo(self, action: str, path: str):
        def fn(ctx: JobContext):
            ops = self.ops_factory(ctx)
            repo = ops.find(path)
            try:
                ok = {"build": ops.build, "update": ops.update, "switch": ops.switch}[action](repo)
            finally:
                self._refresh_after(ctx, ops, {repo.path})
            return ok if not ok else None

        return fn

    def job_image(self, ref: str):
        def fn(ctx: JobContext):
            ops = self.ops_factory(ctx)
            try:
                ok = ops.pull_images(ref)
            finally:
                self._refresh_images_after(ctx, ops)
            return ok if not ok else None

        return fn

    def _refresh_images_after(self, ctx: JobContext, ops: Ops) -> None:
        """Like _refresh_after, for the image rows (no registry requests)."""
        try:
            if not ctx.cancel.cancelled:
                ops.refresh_images()
                return
        except Exception as exc:  # noqa: BLE001 - try again below, uncancelled
            if not ctx.cancel.cancelled:
                ctx.log(f"Refreshing the status failed: {type(exc).__name__}")
        if self._stop.is_set():
            return

        class _Fresh:
            def __init__(self, ctx):
                self.job, self.log, self.cancel = ctx.job, ctx.log, CancelToken()

        fresh = _Fresh(ctx)
        timer = threading.Timer(30, fresh.cancel.cancel)
        timer.daemon = True
        timer.start()
        try:
            self.ops_factory(fresh).refresh_images()
        except Exception as exc:  # noqa: BLE001 - the action's own outcome stands
            ctx.log(f"Refreshing the status failed: {type(exc).__name__}")
        finally:
            timer.cancel()

    # -- scheduler -------------------------------------------------------------
    def scheduler(self) -> None:
        interval = self.settings.check_interval
        if self._stop.wait(min(60, interval)):
            return
        while not self._stop.is_set():
            try:
                self.jobs.submit("check", "Scheduled check", "scheduler", self.job_check)
            except Busy:
                pass
            except Exception as exc:  # noqa: BLE001 - one bad interval must not end the schedule
                print(f"controllerd: scheduled check not started: {exc}", file=sys.stderr, flush=True)
            if self._stop.wait(interval):
                return

    def begin_shutdown(self) -> None:
        """Stop scheduling, end log streams and cancel the running job, without waiting."""
        self._stop.set()
        self.jobs.cancel_current("Console is shutting down: cancelling.", close=True)

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()
        self.jobs.shutdown()


def client_ip(request: Request) -> str:
    # The container has no published port: only haproxy reaches it, and haproxy
    # replaces X-Real-IP with the real client address on the LAN frontend.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


# The GitHub release release-please creates for each version (tag vX.Y.Z).
RELEASE_URL = "https://github.com/zarmstrong/controllerd/releases/tag/v{version}"


def asset_version() -> str:
    """A short hash of the console's stylesheet and scripts."""
    digest = hashlib.sha256()
    for name in ("app.css", "app.js", "settings.js"):
        digest.update((HERE / "static" / name).read_bytes())
    return digest.hexdigest()[:12]


def create_app(settings: Optional[Settings] = None, ops_factory=None, start_scheduler: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    console = Console(settings, ops_factory)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["reltime"] = reltime
    templates.env.filters["clocktime"] = clocktime
    templates.env.globals["version"] = __version__
    templates.env.globals["release_url"] = RELEASE_URL.format(version=__version__)
    # Cache-busts the stylesheet and script by their content, not the package
    # version (which doesn't change between deploys): a browser holding the
    # old app.css would render the new markup unstyled.
    templates.env.globals["asset_version"] = asset_version()
    templates.env.globals["labels"] = engine.STATE_LABELS
    settings.apply_saved()  # the Settings page's values (from_env applied them already)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_scheduler and settings.check_interval > 0:
            threading.Thread(target=console.scheduler, name="scheduler", daemon=True).start()
        yield
        console.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.console = console
    app.state.console = console
    app.add_middleware(
        SessionMiddleware,
        secret_key=console.store.session_secret(),
        session_cookie="controllerd_session",
        max_age=settings.session_max_age,
        same_site="strict",
        https_only=settings.cookie_secure,
    )
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if request.method == "POST":
            origin = request.headers.get("origin")
            if origin and origin != "null" and urlsplit(origin).netloc != request.headers.get("host", ""):
                return PlainTextResponse("Cross-origin request refused", status_code=403)
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # -- auth helpers ----------------------------------------------------------
    def current_user(request: Request) -> Optional[str]:
        user = request.session.get("u")
        if not user:
            return None
        fp = console.users.fingerprint(user)
        if fp is None or not hmac.compare_digest(fp, request.session.get("fp", "")):
            request.session.clear()
            return None
        if not isinstance(request.session.get("t"), int):
            request.session["t"] = int(time.time())  # older session: re-signed with this response
        return user

    def require_user(request: Request) -> str:
        user = current_user(request)
        if not user:
            raise HTTPException(status_code=401, detail="Sign in again")
        return user

    def require_csrf(request: Request) -> None:
        token = request.headers.get("x-csrf-token", "")
        expected = request.session.get("csrf", "")
        if not expected or not hmac.compare_digest(token, expected):
            raise HTTPException(status_code=403, detail="Invalid CSRF token; reload the page")

    def login_page(request: Request, error: str = "", status: int = 200, username: str = ""):
        request.session["login_csrf"] = secrets.token_urlsafe(24)
        request.session["t"] = int(time.time())  # the cookie is re-signed now
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": error, "csrf": request.session["login_csrf"], "configured": console.users.configured(), "username": username},
            status_code=status,
        )

    # -- pages -------------------------------------------------------------------
    @app.get("/healthz")
    def healthz():
        return PlainTextResponse("ok")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        # Browsers ask for it at the root whatever the page links.
        return FileResponse(HERE / "static" / "favicon.ico", media_type="image/x-icon")

    @app.get("/login")
    def login_form(request: Request):
        if current_user(request):
            return RedirectResponse("/", status_code=303)
        return login_page(request)

    @app.post("/login")
    def login(request: Request, username: str = Form(""), password: str = Form(""), csrf: str = Form("")):
        expected = request.session.pop("login_csrf", "")
        if not expected or not hmac.compare_digest(csrf, expected):
            return login_page(request, "Your session expired. Try again.", 400, username[:MAX_USERNAME])
        ip_key = "ip:" + client_ip(request)
        # Reserve the attempt before checking the password: concurrent requests
        # can't all pass the limit, and a blocked IP adds no per-user entries.
        wait = console.ip_limiter.reserve(ip_key)
        if not wait and len(username) <= MAX_USERNAME:
            wait = console.user_limiter.reserve("user:" + username.lower())
        if wait:
            return login_page(request, f"Too many attempts. Try again in {int(wait // 60) + 1} min.", 429, username[:MAX_USERNAME])
        fingerprint = console.users.authenticate(username, password)
        if not fingerprint:
            return login_page(request, "Wrong username or password.", 401, username[:MAX_USERNAME])
        console.ip_limiter.reset(ip_key)
        console.user_limiter.reset("user:" + username.lower())
        request.session.clear()
        request.session.update({
            "u": username,
            "fp": fingerprint,
            "csrf": secrets.token_urlsafe(32),
            # When the cookie was (re)signed: it lapses session_max_age later.
            # Set wherever the session changes (the cookie is only re-signed then).
            "t": int(time.time()),
        })
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form("")):
        if hmac.compare_digest(csrf, request.session.get("csrf", "")):
            request.session.clear()
        return RedirectResponse("/login", status_code=303)

    def page_context(request: Request, user: str) -> dict:
        snap = console.store.snapshot()
        repos = snap["repos"] if snap else []
        image_rows = (snap or {}).get("images") or []
        image_updates = [r for r in image_rows if r["state"] in (images.UPDATE, images.RESTART)]
        counts = {
            # Ready means actionable: blocked ones are counted under attention.
            "updates": sum(1 for r in repos if r.get("auto")),
            "images": sum(1 for r in image_updates if not r.get("blockers")),
            "off_main": sum(1 for r in repos if r["state"] == engine.OFF_DEFAULT_UPDATES),
            "attention": sum(1 for r in repos if r["state"] in (engine.DIVERGED, engine.ERROR) or (r["blockers"] and r["state"] != engine.OK))
            + sum(1 for r in image_rows if r["state"] == images.ERROR or (r.get("blockers") and r in image_updates)),
            "ok": sum(1 for r in repos if r["state"] in (engine.OK, engine.OFF_DEFAULT))
            + sum(1 for r in image_rows if r["state"] in (images.OK, images.NEWER_TAG)),
            # Not compared at all (local or private images): not "up to date".
            "unchecked": sum(1 for r in image_rows if r["state"] in (images.LOCAL, images.NOT_PUBLIC)),
            "newer_tags": sum(1 for r in image_rows if r.get("newer_tags")),
        }
        tabs = {
            "all": len(repos) + len(image_rows),
            "source": len(repos),
            "images": len(image_rows),
            # Before the first image check (right after a deploy that added
            # it), the tab says "not checked yet" rather than 0.
            # A failed or disabled image check saves an error and no rows
            # (or the last check's): that isn't "0 images" either.
            "images_checked": bool(snap) and snap.get("images") is not None and bool(image_rows or not snap.get("images_error")),
            "images_error": (snap or {}).get("images_error") or "",
            # Rows with something to act on, per tab (the badge on each tab).
            "source_todo": sum(1 for r in repos if r["state"] not in (engine.OK, engine.OFF_DEFAULT)),
            "images_todo": sum(1 for r in image_rows if r["state"] in (images.UPDATE, images.RESTART, images.ERROR)),
        }
        current = console.jobs.current()
        return {
            "user": user,
            "snap": snap,
            "repos": repos,
            "images": image_rows,
            "counts": counts,
            "tabs": tabs,
            "auto_count": sum(1 for r in repos if r["auto"]),
            "jobs": console.jobs.list(),
            "current": current,
            "csrf": request.session.get("csrf", ""),
            "self_service": settings.self_service,
            "check_interval": settings.check_interval,
            # As saved now: the file may have changed (repaired, removed) since
            # the console last applied it.
            "ai": summary.view(summary.current(settings), console.store, snap),
        }

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request, "dashboard.html", page_context(request, user))

    @app.get("/settings", response_class=HTMLResponse)
    def settings_view(request: Request):
        user = current_user(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(request, "settings.html", {
            "user": user, "csrf": request.session.get("csrf", ""), "page": "settings",
            "s": settings_page.view(settings, console.store)})

    @app.post("/api/settings")
    async def api_settings(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = None

        def act():
            user = require_user(request)
            require_csrf(request)
            try:
                changed = settings_page.save(settings, console.store, body, user)
            except settings_page.Invalid as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
            except OSError as exc:  # the data directory: never the values
                return JSONResponse({"error": f"Couldn't save the settings: {type(exc).__name__}"}, status_code=500)
            if changed:
                # Which settings, never their values (the key is one of them).
                try:
                    print(f"controllerd: settings changed by {user}: {', '.join(changed)}", file=sys.stderr, flush=True)
                except (OSError, ValueError):
                    pass  # a log that can't be written mustn't turn a done save into an error
            return JSONResponse({"ok": True, "changed": changed})

        return await asyncio.to_thread(act)

    @app.get("/partials/{name}", response_class=HTMLResponse)
    def partial(request: Request, name: str):
        user = require_user(request)
        if name not in {"repos", "jobs", "summary", "checked-at", "tabs"}:
            raise HTTPException(status_code=404)
        return templates.TemplateResponse(request, f"_{name}.html", page_context(request, user))

    # -- API ---------------------------------------------------------------------
    def start(request: Request, kind: str, title: str, fn, repo: str = ""):
        user = require_user(request)
        require_csrf(request)
        try:
            job = console.jobs.submit(kind, title, user, fn, repo=repo)
        except Busy as exc:
            return JSONResponse({"error": f"Busy: {exc}"}, status_code=409)
        return JSONResponse({"job": job.to_dict()}, status_code=202)

    @app.post("/api/check")
    def api_check(request: Request):
        return start(request, "check", "Check for updates", console.job_check)

    @app.post("/api/update-all")
    def api_update_all(request: Request):
        return start(request, "update-all", "Update everything on main/master", console.job_update_all)

    @app.post("/api/repo/{action}")
    async def api_repo(request: Request, action: str):
        if action not in {"build", "update", "switch"}:
            raise HTTPException(status_code=404)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = {}

        def act():
            # Sync work (session lookup, snapshot read, jobs.json write) runs
            # in a thread so a slow disk can't stall the event loop.
            require_user(request)
            path = str(body.get("repo", "")) if isinstance(body, dict) else ""
            snap = console.store.snapshot() or {"repos": []}
            repo = next((r for r in snap["repos"] if r["path"] == path), None)
            if repo is None:
                return JSONResponse({"error": "Unknown repo; run a check first"}, status_code=404)
            verb = {"build": "Rebuild", "update": "Pull and build", "switch": f"Switch to {repo['default_branch'] or 'main'} and build"}[action]
            return start(request, action, f"{verb}: {repo['name']}", console.job_repo(action, path), repo=repo["name"])

        return await asyncio.to_thread(act)

    @app.post("/api/image/pull")
    async def api_image_pull(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = {}

        def act():
            require_user(request)
            ref = str(body.get("ref", "")) if isinstance(body, dict) else ""
            snap = console.store.snapshot() or {}
            row = next((r for r in snap.get("images") or [] if r.get("ref") == ref), None)
            if row is None:
                return JSONResponse({"error": "Unknown image; run a check first"}, status_code=404)
            return start(request, "pull", f"Pull and restart: {ref}", console.job_image(ref), repo=row["path"])

        return await asyncio.to_thread(act)

    @app.post("/api/summarize")
    async def api_summarize(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = {}

        def act():
            require_user(request)
            now = summary.current(settings)  # as saved now (a repaired or removed file counts)
            if not summary.configured(now):
                return JSONResponse({"error": "AI summaries aren't set up (Settings, or CONTROLLERD_AI_MODEL)"}, status_code=409)
            if summary.problem(now):
                return JSONResponse({"error": summary.problem(now)}, status_code=409)
            target = str(body.get("target", "")) if isinstance(body, dict) else ""
            found = summary.find(now, console.store.snapshot(), target)
            if found is None:
                return JSONResponse({"error": "Nothing to summarize there; run a check first"}, status_code=404)
            row = found[0]
            return start(request, "summarize", f"AI summary: {row.get('name') or row['path']}",
                         console.job_summarize(target), repo=row["path"])

        return await asyncio.to_thread(act)

    @app.post("/api/jobs/{job_id}/cancel")
    def api_cancel(request: Request, job_id: str):
        require_user(request)
        require_csrf(request)
        if not console.jobs.cancel(job_id):
            return JSONResponse({"error": "That job is not running"}, status_code=409)
        return JSONResponse({"ok": True})

    @app.get("/api/jobs/{job_id}")
    def api_job(request: Request, job_id: str):
        require_user(request)
        job = console.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404)
        return {"job": job.to_dict()}

    @app.get("/api/jobs/{job_id}/log")
    def api_job_log(request: Request, job_id: str):
        require_user(request)
        if console.jobs.get(job_id) is None:
            raise HTTPException(status_code=404)
        text, _ = console.jobs.read_log(job_id)
        return PlainTextResponse(text)

    @app.get("/api/jobs/{job_id}/stream")
    async def api_stream(request: Request, job_id: str):
        # Off the event loop like the reads below: both can touch the disk.
        await asyncio.to_thread(require_user, request)
        if await asyncio.to_thread(console.jobs.get, job_id) is None:
            raise HTTPException(status_code=404)
        # EventSource reconnects on its own (for example after a proxy timeout)
        # and sends the last id it saw: the byte offset into the log.
        last_id = request.headers.get("last-event-id", "")
        start_offset = int(last_id) if last_id.isdigit() else 0

        user = request.session.get("u", "")
        fingerprint = request.session.get("fp", "")

        async def still_signed_in() -> bool:
            # A password change signs sessions out: open streams included.
            fp = await asyncio.to_thread(console.users.fingerprint, user)
            return fp is not None and hmac.compare_digest(fp, fingerprint)

        # A stream must not outlive the cookie it was opened with, which
        # lapses session_max_age after it was last signed (request.session
        # "t"); the reconnect then has to sign in. (Reading the session
        # doesn't renew the cookie.)
        signed = request.session.get("t")
        signed = signed if isinstance(signed, int) else 0
        expires = time.monotonic() + (signed + settings.session_max_age - time.time())

        async def events():
            offset = start_offset
            beat = time.monotonic()
            vetted = time.monotonic()
            yield "retry: 3000\n\n"
            while True:
                if time.monotonic() >= expires:
                    return
                if time.monotonic() - vetted >= AUTH_RECHECK:
                    vetted = time.monotonic()
                    if not await still_signed_in():
                        return  # the reconnect then gets a 401
                # Lock-taking and disk work run in a thread: a slow disk must
                # not stall every other request (cancel, health check).
                job = await asyncio.to_thread(console.jobs.get, job_id)
                finished = job is None or job.status in FINISHED
                text, _ = await asyncio.to_thread(console.jobs.read_log, job_id, offset)
                for line in text.splitlines(keepends=True):
                    offset += len(line.encode("utf-8"))
                    yield f"id: {offset}\ndata: {json.dumps(line.rstrip(chr(10)))}\n\n"
                if finished:
                    payload = job.to_dict() if job else {}
                    yield f"event: done\ndata: {json.dumps(payload)}\n\n"
                    return
                if await request.is_disconnected() or console.stopping:
                    return
                if time.monotonic() - beat >= 15:
                    beat = time.monotonic()
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(events(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith(("/api/", "/partials/")):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        if exc.status_code == 401:
            return RedirectResponse("/login", status_code=303)
        return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    return app
