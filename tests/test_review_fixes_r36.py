"""Regression tests for the thirty-sixth review round's findings."""

import os
import time

from controllerd import engine, notify
from controllerd.dockerctl import Docker
from controllerd.store import Store


# 1. an action resolving a never-announced update still outdates older checks
def test_older_snapshot_without_record_is_not_announced(settings):
    settings.discord_webhook_url = "https://discord.invalid/hook"
    store = Store(settings.data_dir)
    older = {"started_at": time.time() - 5, "repos": [{
        "path": "/opt/x", "name": "x", "state": engine.UPDATE, "remote_head": "h2", "behind": 1,
        "default_branch": "main", "blockers": [], "head": "a", "stale_services": [], "branch": "main", "error": ""}]}
    # no notice record exists yet; a web update deploys it meanwhile
    notify.forget_resolved(store, {"repos": [{"path": "/opt/x", "state": engine.OK}]}, ["/opt/x"])
    sent = []
    assert notify.notify(settings, store, older, lambda _l: None, lambda u, c: sent.append(c)) == 0
    assert not sent

