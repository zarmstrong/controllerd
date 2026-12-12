"""Shutdown with the audit log and the alerts stalled: their flushes and the
sign-in limits' final save run at once, each bounded, so together they
take no longer than one of them."""

import asyncio
import threading
import time

from controllerd import web
from controllerd.auth import Users
from controllerd.store import Store


def test_stalled_audit_alerts_and_limits_saves_are_waited_for_at_once(settings):
    Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
    app = web.create_app(settings, start_scheduler=False)
    console = app.state.console
    release = threading.Event()

    def stalled(*_a, **_k):
        release.wait(30)  # a stalled disk or Discord (bounded for the test)
        return False

    console.audit.flush = stalled
    console.alerts.flush = stalled
    console.saver.stop = stalled

    async def main():
        async with app.router.lifespan_context(app):
            started = time.monotonic()
        return time.monotonic() - started

    try:
        elapsed = asyncio.run(main())
    finally:
        release.set()
    # One bounded wait (about SAVE_WAIT + 0.5), not three in a row.
    assert elapsed < web.SAVE_WAIT + 0.5 + 2.0, elapsed
