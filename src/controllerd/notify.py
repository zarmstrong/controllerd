"""Discord notifications for newly found updates."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Optional, List, Tuple

from . import engine, images, redact, summary
from .config import Settings
from .procs import CancelToken, LogFn
from .store import Store

ERROR_SUFFIX = "#error"  # record key: this repo's check failure was announced
SEEN_AT = "__snapshot_started_at__"  # when the check behind the saved record began
NOTIFY_STATES = {engine.UPDATE, engine.REBUILD, engine.OFF_DEFAULT_UPDATES, engine.DIVERGED, engine.ERROR}


def _rows(snapshot: dict) -> List[dict]:
    """Repo rows and image rows (whose path is images.row_path(ref))."""
    return list(snapshot.get("repos") or []) + list(snapshot.get("images") or [])


def _announced(row: dict) -> bool:
    states = images.NOTIFY_STATES if row.get("kind") == "image" else NOTIFY_STATES
    return row["state"] in states


def _key(repo: dict) -> str:
    if repo.get("kind") == "image":
        if repo["state"] == engine.ERROR:
            return engine.ERROR
        # The digest alone: pulling it (RESTART) is not news once announced.
        return f"image:{(repo.get('remote') or {}).get('digest', '')}"
    if repo["state"] == engine.REBUILD:
        return f"{repo['state']}:{repo['head']}:{','.join(sorted(repo['stale_services']))}"
    if repo["state"] == engine.ERROR:
        return engine.ERROR
    return f"{repo['state']}:{repo['remote_head']}"


def pending(snapshot: dict, notified: dict) -> Tuple[List[dict], dict]:
    """Repos whose state is new since the last notice, and the updated notice record."""
    items = []
    record = {}
    images_failed = bool(snapshot.get("images_error"))
    for repo in _rows(snapshot):
        previous = str(notified.get(repo["path"], ""))
        if repo.get("kind") == "image" and images_failed:
            # The image check failed: these rows are the last check's, kept
            # for the dashboard; they are not news (they may be resolved).
            if previous:
                record[repo["path"]] = previous
            continue
        if repo.get("kind") == "image" and repo["state"] == images.NOT_PUBLIC and previous.startswith("image:"):
            # The registry refusing anonymous access (for now) says nothing
            # about the announced digest either: keep it.
            record[repo["path"]] = previous
            continue
        # A failed check is news in any state (say, on a feature branch).
        if not _announced(repo) and not repo.get("error"):
            continue
        key = _key(repo)
        if repo.get("kind") == "image" and repo["state"] == engine.ERROR and previous.startswith("image:"):
            # A failed check says nothing about the announced digest: keep it,
            # so recovering to the same update isn't announced again.
            key = previous
        record[repo["path"]] = key
        new = notified.get(repo["path"]) != key
        if repo.get("error"):
            # A failed check is news when it starts, even if the state (say,
            # an update already announced) is unchanged; recovering is not.
            err_key = repo["path"] + ERROR_SUFFIX
            record[err_key] = "1"
            new = new or err_key not in notified
        if new:
            items.append(repo)
    return items, record


def outdate(store: Store, cancel: Optional[CancelToken] = None, timeout: Optional[float] = None) -> None:
    """After an action: checks that started before it must not announce
    what they saw (the action may have resolved it)."""
    now = time.time()

    def bump(notified: dict) -> dict:
        notified[SEEN_AT] = max(notified.get(SEEN_AT, 0), now)
        return notified

    with store.lock("notify", timeout=timeout, cancel=cancel or CancelToken()):
        store.update("notified.json", {}, bump)


def forget_resolved(store: Store, snapshot: dict, paths, cancel: Optional[CancelToken] = None) -> None:
    """Drop notice records of the given repos whose announced state (or
    check failure) is gone from the snapshot, as notify() does for a check."""
    rows = {r["path"]: r for r in _rows(snapshot)}
    now = time.time()

    def prune(notified: dict) -> dict:
        for path in paths:
            row = rows.get(path)
            if row is not None and row.get("kind") == "image" and row["state"] == images.NOT_PUBLIC \
                    and str(notified.get(path, "")).startswith("image:"):
                continue  # refused access says nothing about the announced digest (as in pending())
            if row is None or (not _announced(row) and not row.get("error")):
                notified.pop(path, None)
                notified.pop(path + ERROR_SUFFIX, None)
            elif not row.get("error"):
                notified.pop(path + ERROR_SUFFIX, None)
        # Always, pruned or not: a check that started earlier saw the old
        # state (maybe an update this action just deployed, never announced
        # yet) and must not announce it, nor write its record back over this.
        # Its other news goes out with the next check.
        notified[SEEN_AT] = max(notified.get(SEEN_AT, 0), now)
        return notified

    with store.lock("notify", cancel=cancel or CancelToken()):
        record = store.update("notified.json", {}, prune)
        # The record of summaries sent goes with the notice record it belongs
        # to: an update that comes back (a rollback) is announced afresh.
        _mark_sent(store, {}, [], record, lambda _line: None)


def _line(repo: dict, ai: Optional[dict] = None, room: int = 0) -> str:
    line = _state_line(repo)
    error = repo.get("error") or ""
    if error and error not in line:
        line += f" (check failed: {error})"
    if ai:
        # The AI summary as sub-bullets under the row's own line. With room
        # short, whole bullets go from the end (notable changes come after
        # the warnings), saying so, rather than the row being cut mid-text.
        bullets = [f"\n  - {_plain(text)}" for text in summary.lines(ai)]
        more = "\n  - (the rest of the AI summary is in the console)"
        full = line + "".join(bullets)
        if not room or len(full) <= room:
            return full
        if len(line) + len(bullets[0]) + len(more) > room:
            # Even the hint doesn't fit (an image run by dozens of services):
            # the state line gives way, so the summary that's recorded as
            # sent really went out.
            line = line[: max(0, room - len(bullets[0]) - len(more) - 3)] + "..."
        while len(bullets) > 1 and len(line) + sum(map(len, bullets)) + len(more) > room:
            bullets.pop()
        line += "".join(bullets) + more
    return line


def _plain(text: str) -> str:
    """Model-written text for a notice: one line, no code spans or mentions
    (allowed_mentions blocks pings; this keeps the text readable too)."""
    text = " ".join(str(text).split()).replace("`", "'")
    return text.replace("@", "@\u200b")


def _state_line(repo: dict) -> str:
    name = f"`{repo['name']}`"
    state = repo["state"]
    if repo.get("kind") == "image":
        if state in (images.UPDATE, images.RESTART):
            cl = repo.get("changelog") or {}
            what = "new image" if state == images.UPDATE else "new image pulled, restart needed:"
            if cl.get("from") and cl.get("to") and cl["from"] != cl["to"]:
                what += f" {cl['from']} -> {cl['to']}"
            if cl.get("releases"):
                what += f", {len(cl['releases'])} version(s)"  # (tags without a release count too)
            return f"- {name}: {what} ({', '.join(repo.get('stale_services') or repo['services'])})"
        return f"- {name}: {repo['error'] or 'check failed'}"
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


MAX_MESSAGE = 1900  # Discord allows 2000 characters


LATE_HEADER = "**controllerd: AI summaries of updates announced earlier**"


def format_messages(items: List[dict], public_url: str, summaries: Optional[dict] = None,
                    header: str = "**controllerd: updates available**") -> List[Tuple[str, List[dict]]]:
    """Messages of at most MAX_MESSAGE characters, each with the repos it
    covers. summaries: path -> AI summary, shown under the row's line."""
    footer = f"Build from the console: <{public_url}>" if public_url else ""
    room = MAX_MESSAGE - len(header) - len(footer) - 2
    messages: List[Tuple[str, List[dict]]] = []
    lines: List[str] = []
    repos: List[dict] = []
    size = 0

    def flush() -> None:
        if lines:
            messages.append(("\n".join([header, *lines] + ([footer] if footer else [])), list(repos)))
            lines.clear()
            repos.clear()

    for repo in items:
        # Stage 4a: the row's text without URL credentials or secrets (an
        # older version saved fetch errors verbatim), cleaned before the
        # line is measured.
        line = _line(redact.clean_tree(repo), redact.clean_tree((summaries or {}).get(repo["path"])), room)
        if len(line) > room:
            line = line[: room - 3] + "..."
        if size + len(line) + 1 > room:
            flush()
            size = 0
        lines.append(line)
        repos.append(repo)
        size += len(line) + 1
    flush()
    return messages


def format_message(items: List[dict], public_url: str, summaries: Optional[dict] = None) -> str:
    return "\n\n".join(text for text, _ in format_messages(items, public_url, summaries))


def send_discord(url: str, content: str) -> None:
    body = json.dumps({"content": content, "username": "controllerd", "allowed_mentions": {"parse": []}}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "User-Agent": "controllerd"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


SEND_DEADLINE = 45.0  # seconds for one notice, the whole request included


def _send(sender, url: str, text: str, cancel: CancelToken) -> None:
    """sender(url, text) in a helper thread, given up on when the job is
    cancelled or SEND_DEADLINE passes: urlopen's timeout bounds each socket
    operation, not the request, so a server trickling bytes could otherwise
    hold the job (and the run lock) indefinitely. A send given up on may
    still arrive; it is then announced again with the next check."""
    done = threading.Event()
    failure: list = []

    def run() -> None:
        try:
            sender(url, text)
        except BaseException as exc:  # noqa: BLE001 - reported below
            failure.append(exc)
        finally:
            done.set()

    threading.Thread(target=run, daemon=True, name="discord-send").start()
    deadline = time.monotonic() + SEND_DEADLINE
    while not done.wait(0.2):
        if cancel.cancelled:
            raise RuntimeError("cancelled while sending")
        if time.monotonic() > deadline:
            raise RuntimeError(f"no answer within {SEND_DEADLINE:.0f}s")
    if failure:
        raise failure[0]


def notify(
    settings: Settings, store: Store, snapshot: dict, log: LogFn, sender=send_discord, cancel: Optional[CancelToken] = None
) -> int:
    """Post repos with new updates. Returns how many were announced.

    Holds a lock from reading the notice record to writing it back, so two
    concurrent checks can't both announce the same state.
    """
    cancel = cancel or CancelToken()
    with store.lock("notify", cancel=cancel):
        # The AI settings as saved now (the Settings page may have changed
        # them since this process started, say during a long CLI check).
        return _notify(summary.current(settings), store, snapshot, log, sender, cancel)


def notify_rows(
    settings: Settings, store: Store, rows: List[dict], started_at: float, log: LogFn, sender=None,
    cancel: Optional[CancelToken] = None,
) -> int:
    """A targeted check's notice (stage 1a, the console's check-repos job):
    notify() for just these repo rows, as seen by a check that started at
    started_at. The notice records of every other row are kept as they
    are (neither announced nor pruned: their rows weren't checked).

    Staleness works as for a full check: an action (forget_resolved,
    outdate) or a check that began after started_at has moved SEEN_AT past
    it, and nothing is announced. Otherwise SEEN_AT becomes started_at,
    so a check that started earlier and notifies later (whatever it saw
    of these rows is older) announces nothing either."""
    cancel = cancel or CancelToken()
    sender = sender or send_discord  # (looked up now)
    paths = {r["path"] for r in rows}
    with store.lock("notify", cancel=cancel):
        return _notify(summary.current(settings), store, {"repos": list(rows), "started_at": started_at}, log,
                       sender, cancel, only=paths)


def _notify(settings: Settings, store: Store, snapshot: dict, log: LogFn, sender, cancel: CancelToken,
            only: Optional[set] = None) -> int:
    """only: the paths of a targeted check's rows (notify_rows): other
    paths' records are carried over unchanged."""
    notified = store.read("notified.json", {})
    taken = snapshot.get("started_at", snapshot.get("checked_at", 0))
    if notified.get(SEEN_AT, 0) > taken:
        return 0  # a newer check already announced (or cleared) these states
    items, record = pending(snapshot, notified)
    items_pending = {r["path"] for r in items}
    if only is not None:
        owned = only | {p + ERROR_SUFFIX for p in only}
        record = {**{k: v for k, v in notified.items() if k not in owned and k != SEEN_AT}, **record}
    record[SEEN_AT] = taken
    if items:
        if not settings.discord_webhook_url:
            log(f"{len(items)} repo(s) with new updates; Discord notifications are not configured")
            return 0
        sent: List[dict] = []
        ai: dict = {}  # what the sent messages carried: path -> (cache key, summary)
        remaining = list(items)
        while remaining:
            if cancel.cancelled:
                log("Cancelled: the remaining notices go out with the next check")
                break
            # Per message, the AI settings as saved now: a save while an
            # earlier message was being sent applies to the next one.
            batch_ai = _summaries(summary.current(settings), store, remaining, log)
            text, repos = format_messages(remaining, settings.public_url,
                                          {p: s for p, (_k, s) in batch_ai.items()})[0]
            try:
                _send(sender, settings.discord_webhook_url, text, cancel)
            except Exception as exc:  # noqa: BLE001 - a failed notice must not fail the check
                log(f"Discord notification failed: {exc}")
                break
            sent += repos
            ai.update({r["path"]: batch_ai[r["path"]] for r in repos if r["path"] in batch_ai})
            done = {r["path"] for r in repos}
            remaining = [r for r in remaining if r["path"] not in done]
        unsent = {r["path"] for r in items} - {r["path"] for r in sent}
        for path in unsent:
            # Not announced: keep the old record so the next check tries again.
            for key in (path, path + ERROR_SUFFIX):
                if key in notified:
                    record[key] = notified[key]
                else:
                    record.pop(key, None)
        _mark_sent(store, ai, sent, record, log)
        if sent:
            log(f"Notified Discord about {len(sent)} repo(s)")
        # Written even when nothing went out: other repos' recoveries (their
        # keys dropping out) must be remembered, or a later relapse to the
        # same state would match the stale key and go unannounced.
        items = sent
    store.update("notified.json", {}, lambda _old: record)
    if not items:
        _mark_sent(store, {}, [], record, log)  # forget resolved rows
    if settings.discord_webhook_url and not cancel.cancelled:
        # Read again: the notice above may have taken a while, and automatic
        # summaries may have been turned off meanwhile.
        _late_summaries(summary.current(settings), store, snapshot, items_pending, record, log, sender, cancel)
    cancel.check()  # what was sent is recorded either way
    return len(items)


def _summaries(settings: Settings, store: Store, rows: List[dict], log: LogFn) -> dict:
    """path -> (cache key, AI summary) for a notice; only with automatic
    summaries on. Never fails the notice."""
    try:
        return summary.for_rows(settings, store, rows)
    except Exception as exc:  # noqa: BLE001 - a notice goes out without them
        log(f"AI summaries left out of the notice: {type(exc).__name__}")
        return {}


def _sent_key(row: dict, ai: dict) -> str:
    """Which summary of which announced update a notice carried: a new
    update with the same changelog is a new announcement."""
    return f"{_key(row)}|{ai[row['path']][0]}"


def _mark_sent(store: Store, ai: dict, sent: List[dict], record: dict, log: LogFn) -> None:
    """Each announcement sets what its row's notice carried: the summary,
    or none (an announcement without one, say with auto summaries off,
    clears an older record, so the summary follows later). A row's record
    lives as long as the notice record keeps its announced key (through a
    failed or refused check too): once that goes, a relapse is news again."""
    try:
        done = summary.sent(store)
    except Exception:  # noqa: BLE001 - treated as nothing sent yet
        done = {}
    carried = {}
    for r in sent:
        if r["path"] in ai:
            carried[r["path"]] = _sent_key(r, ai)
        elif not done.get(r["path"], "").startswith(f"{record.get(r['path'])}|"):
            # Announced without a summary: what it announced has none sent.
            # (A failed check's notice keeps the announced update, and with
            # it the summary already sent for that.)
            carried[r["path"]] = ""
    live = [p for p in record if p != SEEN_AT and not p.endswith(ERROR_SUFFIX)]
    try:
        summary.mark_sent(store, carried, live)
    except Exception as exc:  # noqa: BLE001 - at worst a summary is posted twice
        log(f"AI summaries sent weren't recorded: {type(exc).__name__}")


def _late_summaries(settings: Settings, store: Store, snapshot: dict, pending_paths: set, record: dict,
                    log: LogFn, sender, cancel: CancelToken) -> None:
    """Summaries made after their row was announced (the per-check cap, a
    failed request retried later): posted once, under their own header.
    Only rows still in the state their notice announced."""
    if not (settings.ai_auto and summary.enabled(settings)):
        return
    images_failed = bool(snapshot.get("images_error"))
    rows = [r for r in _rows(snapshot)
            if r["path"] not in pending_paths and _announced(r) and not r.get("error")
            and not (r.get("kind") == "image" and images_failed) and record.get(r["path"]) == _key(r)]
    try:
        done = summary.sent(store)
    except Exception:  # noqa: BLE001 - treated as nothing sent yet
        done = {}
    sent: List[dict] = []
    ai: dict = {}  # what the sent messages carried
    remaining = rows
    while remaining and not cancel.cancelled:
        # Per message, the AI settings as saved now (a save while the last
        # message was sent applies): which rows have a summary to follow,
        # and which summary, are worked out again.
        now = summary.current(settings) if sent else settings
        if not (now.ai_auto and summary.enabled(now)):
            log("AI summaries turned off meanwhile; the rest of the follow-ups aren't sent")
            break
        batch_ai = _summaries(now, store, remaining, log)
        late = [r for r in remaining if r["path"] in batch_ai and done.get(r["path"]) != _sent_key(r, batch_ai)]
        if not late:
            break
        text, repos = format_messages(late, settings.public_url,
                                      {p: s for p, (_k, s) in batch_ai.items()}, LATE_HEADER)[0]
        try:
            _send(sender, settings.discord_webhook_url, text, cancel)
        except Exception as exc:  # noqa: BLE001 - tried again with the next check
            log(f"Discord notification (AI summaries) failed: {exc}")
            break
        sent += repos
        ai.update({r["path"]: batch_ai[r["path"]] for r in repos})
        gone = {r["path"] for r in repos}
        remaining = [r for r in late if r["path"] not in gone]
    if sent:
        log(f"Sent AI summaries of {len(sent)} update(s) announced earlier")
    _mark_sent(store, ai, sent, record, log)
