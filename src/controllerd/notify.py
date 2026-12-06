"""Discord notifications for newly found updates."""

from __future__ import annotations

import json
import urllib.request
from typing import List, Tuple

from . import engine
from .config import Settings
from .procs import LogFn
from .store import Store

SEEN_AT = "__snapshot_started_at__"  # when the check behind the saved record began
NOTIFY_STATES = {engine.UPDATE, engine.REBUILD, engine.OFF_DEFAULT_UPDATES, engine.DIVERGED, engine.ERROR}


def _key(repo: dict) -> str:
    if repo["state"] == engine.REBUILD:
        return f"{repo['state']}:{repo['head']}:{','.join(sorted(repo['stale_services']))}"
    if repo["state"] == engine.ERROR:
        return engine.ERROR
    return f"{repo['state']}:{repo['remote_head']}"


def pending(snapshot: dict, notified: dict) -> Tuple[List[dict], dict]:
    """Repos whose state is new since the last notice, and the updated notice record."""
    items = []
    record = {}
    for repo in snapshot["repos"]:
        if repo["state"] not in NOTIFY_STATES:
            continue
        key = _key(repo)
        record[repo["path"]] = key
        if notified.get(repo["path"]) != key:
            items.append(repo)
    return items, record


def _line(repo: dict) -> str:
    name = f"`{repo['name']}`"
    state = repo["state"]
    if state == engine.UPDATE:
        what = f"{repo['behind']} new commit(s) on {repo['default_branch']}"
        if repo["blockers"]:
            what += " (blocked: " + "; ".join(repo["blockers"]) + ")"
        return f"- {name}: {what}"
    if state == engine.REBUILD:
        return f"- {name}: running image is older than {repo['default_branch']} ({', '.join(repo['stale_services'])})"
    if state == engine.OFF_DEFAULT_UPDATES:
        return f"- {name}: on `{repo['branch'] or 'detached HEAD'}`, {repo['behind']} new commit(s) on {repo['default_branch']}"
    if state == engine.DIVERGED:
        return f"- {name}: local {repo['default_branch']} has diverged from origin"
    return f"- {name}: {repo['error'] or 'check failed'}"


def format_message(items: List[dict], public_url: str) -> str:
    lines = ["**controllerd: updates available**"]
    lines += [_line(r) for r in items]
    if public_url:
        lines.append(f"Build from the console: <{public_url}>")
    text = "\n".join(lines)
    return text if len(text) <= 1900 else text[:1880] + "\n... (truncated)"


def send_discord(url: str, content: str) -> None:
    body = json.dumps({"content": content, "username": "controllerd", "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "controllerd"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def notify(settings: Settings, store: Store, snapshot: dict, log: LogFn, sender=send_discord) -> int:
    """Post repos with new updates. Returns how many were announced.

    Holds a lock from reading the notice record to writing it back, so two
    concurrent checks can't both announce the same state.
    """
    with store.lock("notify"):
        return _notify(settings, store, snapshot, log, sender)


def _notify(settings: Settings, store: Store, snapshot: dict, log: LogFn, sender) -> int:
    notified = store.read("notified.json", {})
    taken = snapshot.get("started_at", snapshot.get("checked_at", 0))
    if notified.get(SEEN_AT, 0) > taken:
        return 0  # a newer check already announced (or cleared) these states
    items, record = pending(snapshot, notified)
    record[SEEN_AT] = taken
    if items:
        if not settings.discord_webhook_url:
            log(f"{len(items)} repo(s) with new updates; Discord notifications are not configured")
            return 0
        try:
            sender(settings.discord_webhook_url, format_message(items, settings.public_url))
        except Exception as exc:  # noqa: BLE001 - a failed notice must not fail the check
            log(f"Discord notification failed: {exc}")
            return 0
        log(f"Notified Discord about {len(items)} repo(s)")
    store.update("notified.json", {}, lambda _old: record)
    return len(items)
