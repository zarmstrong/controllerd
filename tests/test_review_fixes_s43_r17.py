"""Regressions from review round 17 of PR #43: every step of the job
stream is bounded by the session's lifetime, and make_fixtures refuses an
inconsistent users.json/session.json pair."""

import asyncio
import dataclasses
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from controllerd import sessions, web
from controllerd.auth import Users
from controllerd.store import Store

PASSWORD = "a long enough password"


def make_app(settings, **changes):
    s = dataclasses.replace(settings, session_idle_timeout=3600, **changes)
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    return web.create_app(s, start_scheduler=False)


def scope_for(path, cookie):
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": b"", "client": ("testclient", 50000), "server": ("testserver", 80),
            "headers": [(b"host", b"testserver"), (b"cookie", f"controllerd_session={cookie}".encode())]}


# A read stalled inside the stream (read_log) held it open with no checks.
def test_a_stalled_read_inside_the_stream_ends_it(settings, monkeypatch):
    from test_sessions import sign_in

    app = make_app(settings)
    monkeypatch.setattr(web, "STREAM_STEP_WAIT", 0.5, raising=False)
    c = sign_in(app)
    console = app.state.console
    done, unstall = threading.Event(), threading.Event()
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(30) and "done")
    real_read = console.jobs.read_log
    reads = []

    def stalled(job_id, offset):
        reads.append(1)
        if len(reads) > 1:
            unstall.wait(15)  # a stalled disk (bounded for the old code)
        return real_read(job_id, offset)

    monkeypatch.setattr(console.jobs, "read_log", stalled)
    try:
        with TestClient(app, base_url="http://testserver") as tc:
            tc.cookies.set("controllerd_session", c.cookies.get("controllerd_session"))
            t0 = time.monotonic()
            with tc.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
                "".join(resp.iter_text())
            took = time.monotonic() - t0
            unstall.set()
            done.set()
    finally:
        unstall.set()
        done.set()
    assert took < 6


# A stalled send ran its whole 10 s wait past the session's lifetime.
def test_a_stalled_send_ends_at_the_sessions_lifetime(settings, monkeypatch):
    from test_sessions import sign_in

    app = make_app(settings)
    monkeypatch.setattr(web, "STREAM_SEND_WAIT", 10.0, raising=False)
    c = sign_in(app)
    console = app.state.console
    key = next(iter(console.sessions._load()))

    def nearly_lapsed(doc):
        doc["sessions"][key]["created"] = int(time.time()) - settings.session_max_age + 2
        return doc

    Store(settings.data_dir).update(sessions.FILE, {}, nearly_lapsed)
    done = threading.Event()
    job = console.jobs.submit("check", "Long", "zach", lambda ctx: done.wait(30) and "done")
    scope = scope_for(f"/api/jobs/{job.id}/stream", c.cookies.get("controllerd_session"))

    async def receive():
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            await asyncio.Event().wait()  # the client stopped reading

    async def run():
        await asyncio.wait_for(app(scope, receive, send), 15)

    try:
        t0 = time.monotonic()
        asyncio.run(run())
        took = time.monotonic() - t0
    finally:
        done.set()
    assert took < 6  # the session's lifetime (about 2 s), not the 10 s send wait


# `--only users.json` made a new salted users.json and kept the session.json
# made against the old one.
def test_make_fixtures_refuses_users_json_without_session_json(monkeypatch):
    import importlib.util

    path = Path(__file__).parent / "compat" / "make_fixtures.py"
    spec = importlib.util.spec_from_file_location("make_fixtures_under_test", path)
    mf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mf)
    generated = []
    monkeypatch.setattr(mf, "generate", lambda *a, **k: generated.append(a))
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    try:
        rc = mf.main(["--only", "users.json"])
    except SystemExit as exc:
        rc = exc.code
    assert rc == 2 and generated == []


# Round 18: a lifetime that lapsed before the first send meant no response
# at all, and the server's own 500 (no security headers) in its place.
def test_a_lapsed_stream_still_sends_its_headers_then_ends():
    async def events():
        yield "data: x\n\n"

    response = web.BoundedStream(events(), media_type="text/event-stream")
    response.deadline = time.monotonic() - 1  # already lapsed
    sent = []

    async def send(message):
        sent.append(message)

    asyncio.run(response.stream_response(send))
    assert sent and sent[0]["type"] == "http.response.start" and sent[0]["status"] == 200
    assert not any(m.get("body") for m in sent[1:])  # no event after the lifetime
