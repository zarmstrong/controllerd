"""Command line interface. Everything except `serve` uses only the standard library."""

from __future__ import annotations

import argparse
import errno
import getpass
import json
import os
import signal
import sys
import threading
import time
from typing import Callable, List, Optional

from . import __version__, binding, engine, images, procs, notify, redact, storage, summary
from .checkoutlock import CheckoutBusy
from .config import ConfigError, Settings
from .dockerctl import DockerError
from .gitrepo import GitError
from .ops import ActionError, CheckBlocked, Ops, require_actions, stop_summary
from .store import Busy, Store

COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
STATE_COLORS = {
    engine.UPDATE: "36", engine.REBUILD: "36", engine.OFF_DEFAULT_UPDATES: "33",
    engine.DIVERGED: "31", engine.ERROR: "31", engine.OFF_DEFAULT: "2", engine.OK: "32",
}


def c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def log(line: str) -> None:
    # Stage 4a: git's output and errors without URL credentials or secrets.
    print(redact.clean(line), flush=True)


def ask(question: str) -> bool:
    try:
        return input(f"{question} [y/N] ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def print_status(snap: dict) -> None:
    # Stage 4a: shown cleaned (an older version saved errors verbatim).
    snap = redact.clean_tree(snap)
    repos = snap["repos"]
    width = max([len(r["name"]) for r in repos] + [4])
    for r in repos:
        branch = r["branch"] or "(detached)"
        if not r["on_default"]:
            branch = c(branch, "33")
        extra = []
        if r["behind"]:
            extra.append(f"{r['behind']} new on {r['default_branch']}")
        if r["stale_services"] and r["state"] == engine.REBUILD:
            extra.append("stale: " + ", ".join(r["stale_services"]))
        extra += r["blockers"] + ([r["error"]] if r["error"] else [])
        label = c(f"{r['label']:<29}", STATE_COLORS.get(r["state"], "0"))
        print(f"{r['name']:<{width}}  {label} {branch:<12} {'; '.join(extra)}")
    for s in snap["skipped"]:
        print(c(f"skipped {s['service']}: {s['reason']}", "2"))
    print_images(snap)


IMAGE_COLORS = {
    images.UPDATE: "36", images.RESTART: "36", images.ERROR: "31", images.NEWER_TAG: "35",
    images.LOCAL: "2", images.NOT_PUBLIC: "2", images.OK: "32",
}


def print_images(snap: dict) -> None:
    snap = redact.clean_tree(snap)
    rows = snap.get("images") or []
    if snap.get("images_error"):
        print()
        print(c(snap["images_error"], "31"))
    if not rows:
        return
    print()
    print(c("Registry images:", "1"))
    width = max([len(r["ref"]) for r in rows] + [4])
    for r in rows:
        extra = []
        cl = r.get("changelog") or {}
        if r["state"] in (images.UPDATE, images.RESTART):
            if cl.get("from") or cl.get("to"):
                extra.append(f"{cl.get('from') or '?'} -> {cl.get('to') or '?'}")
            if cl.get("releases"):
                extra.append(f"{len(cl['releases'])} version(s)")  # (not all have a GitHub release)
            if cl.get("total_commits"):
                extra.append(f"{cl['total_commits']} commit(s)")
            extra.append("services: " + ", ".join(r.get("stale_services") or r["services"]))
        if r.get("newer_tags"):
            extra.append("newer tags: " + ", ".join(r["newer_tags"][:3]) + (" ..." if r.get("newer_count", 0) > 3 else ""))
        extra += r.get("blockers") or []
        if r.get("error"):
            extra.append(r["error"])
        label = c(f"{r['label']:<29}", IMAGE_COLORS.get(r["state"], "0"))
        print(f"{r['ref']:<{width}}  {label} {'; '.join(extra)}")


def print_changelog(row: dict, ai: Optional[dict] = None) -> None:
    """ai: which changelog (summary.CHANGELOG, .TAG_CHANGELOG) -> its cached AI summary."""
    row, ai = redact.clean_tree(row), redact.clean_tree(ai)
    for which, title, cl in ((summary.CHANGELOG, "Changelog", row.get("changelog")),
                             (summary.TAG_CHANGELOG, f"Up to {(row.get('newer_tags') or ['?'])[0]}", row.get("tag_changelog"))):
        if not cl:
            continue
        print(c(f"{title}: {cl.get('from') or '?'} -> {cl.get('to') or '?'}", "1"))
        for i, line in enumerate(summary.lines((ai or {})[which]) if (ai or {}).get(which) else []):
            print(c(f"  {line}", "35") if i == 0 else f"    - {line}")
        for n in ([cl["error"]] if cl.get("error") else []) + cl.get("notes", []):
            print(f"  ({n})")
        for rel in cl.get("releases", []):
            print(c(f"  == {rel['name'] or rel['tag']}  {rel.get('url', '')}", "36"))
            for line in (rel.get("body") or "").splitlines()[:40]:
                print("     " + line)
        if cl.get("commits"):
            print(f"  {cl.get('total_commits')} commit(s) in the image's source: {cl.get('compare_url', '')}")
            for cmt in cl["commits"][:15]:
                print(f"    {cmt['sha'][:8]} {cmt['subject']}")


def _ai_summaries(settings: Settings, store: Store, row: dict) -> dict:
    """The cached AI summaries of an image row's changelogs (never asks the model)."""
    try:
        rows = summary.view(settings, store, {"images": [row]})["rows"]
    except Exception:  # noqa: BLE001 - the changelog prints without them
        return {}
    return {which: (rows.get(summary.target_id(row, which)) or {}).get("summary")
            for which in (summary.CHANGELOG, summary.TAG_CHANGELOG)}


def cmd_status(settings: Settings, store: Store, args) -> int:
    """Not matched (stage 3c), the check is blocked (Ops.check raises
    CheckBlocked: main prints it, exit 1); with --json, a JSON object with
    the target's state and reason (no repos) on stdout first, still exit 1."""
    ops = Ops(settings, store, log if not args.json else (lambda _l: None))
    with store.run_lock(timeout=args.wait_lock):
        if args.json:
            # The target first (stage 3c): not matched, nothing else is read.
            verdict = ops.target_gate(action=False)
            if not verdict.matched:
                blocked = CheckBlocked(verdict)
                print(json.dumps(redact.clean_tree({"target": verdict.to_dict(), "error": blocked.reason}), indent=2))
                raise blocked
            snap = engine.check_all(settings, ops.docker, store, fetch=not args.no_fetch)
        else:
            snap = ops.check(fetch=not args.no_fetch)
    if args.json:
        print(json.dumps(redact.clean_tree(snap), indent=2))
    else:
        print()
        print_status(snap)
    return 0


def cmd_update(settings: Settings, store: Store, args) -> int:
    """The original build.sh-style flow: build what's on main, then offer to switch the rest."""
    ops = Ops(settings, store, log)
    ops.defer_self_update = True
    failures = 0
    raised: Optional[BaseException] = None
    if not args.dry_run:
        require_actions(settings)  # before the check's fetch (a dry run only reads)
    _lock_budget(ops, args)
    with store.run_lock(timeout=args.wait_lock):
        try:
            if not args.dry_run:
                # The whole stack against the selection, before the check
                # fetches, records or saves anything (Ops.update_all too);
                # first, the target against its binding (stage 3c).
                ops.verify_stack()
            snap = ops.check(fetch=True)
            statuses = [engine.status_from_dict(r) for r in snap["repos"]]
            auto = [s for s in statuses if s.auto]
            print()
            if not auto:
                print("Nothing to build on main/master.")
            done: list = []  # (name, result) of the repos updated, for a stop's summary
            for n, st in enumerate(auto):
                print(c(f"== {st.name}: {st.label.lower()}", "1"))
                if args.dry_run:
                    what = f"pull {st.behind} commit(s) and rebuild" if st.behind else "rebuild " + ", ".join(st.stale_services)
                    print(f"   would {what}")
                    continue
                ops.begin_repo()
                try:
                    # As update all (Ops.update_one): the console's own
                    # rebuild is only queued here (QUEUED), never "built".
                    result = ops.update_one(st.path)
                    if result == "failed":
                        failures += 1
                    done.append((st.name, result))
                except (ActionError, GitError, CheckoutBusy) as exc:
                    # (CheckoutBusy, stage 3d: another process acts on this
                    # checkout; skipped as update all does, the rest go on.)
                    print(c(f"   skipped: {redact.clean(str(exc))}", "31"))
                    failures += 1
                    done.append((st.name, "skipped"))
                if ops.binding_refused:
                    # A recheck found the target changed: stop here (as
                    # Ops.update_all; review round 5).
                    rest = [s.name for s in auto[n + 1:]]
                    failures += len(rest)
                    print(c(stop_summary(st.name, done, rest, ops.repo_steps_of()), "31"))
                    break

            blocked = [s for s in statuses if s.state in (engine.UPDATE, engine.REBUILD) and s.blockers]
            attention = [s for s in statuses if s.state in (engine.DIVERGED, engine.ERROR)]
            off = [s for s in statuses if s.state == engine.OFF_DEFAULT_UPDATES]
            # Same policy as the console's "update all": a repo that should be on
            # main/master but couldn't be checked is a failure, not a quiet skip.
            failures += sum(
                1 for s in statuses
                if (s.error or s.state == engine.ERROR) and not (s.default_branch and not s.on_default)
            )
            if blocked or attention:
                print()
                print(c("Needs a look (not built):", "1"))
                for s in blocked + attention:
                    print(f"  {s.name}: " + "; ".join(s.blockers + ([s.error] if s.error and s.error not in s.blockers else [])))
            if off:
                print()
                print(c("Updates waiting on main/master, but the checkout is on another branch:", "1"))
                for s in off:
                    why = f" ({'; '.join(s.blockers)})" if s.blockers else ""
                    print(f"  {s.name}: on {s.branch or 'detached HEAD'}, {s.behind} new commit(s) on {s.default_branch}{why}")
                interactive = sys.stdin.isatty() and not args.no_prompt and not args.dry_run
                if not interactive:
                    print("Run interactively (without --no-prompt/--dry-run) to switch them, or use: controllerd switch <repo>")
                for s in off if interactive else []:
                    if s.blockers:
                        print(f"  {s.name}: can't switch: {'; '.join(s.blockers)}")
                        continue
                    if not ask(f"Switch {s.name} from {s.branch or 'detached HEAD'} to {s.default_branch} and build?"):
                        continue
                    # A refusal describes this repo's steps only, not the
                    # repos built or switched before it (review round 8).
                    ops.begin_repo()
                    try:
                        if not ops.switch(ops.find(s.path)):
                            failures += 1
                    except (ActionError, GitError, CheckoutBusy) as exc:
                        print(c(f"  {s.name}: {redact.clean(str(exc))}", "31"))
                        failures += 1
            if ops.run_deferred_self_update() is False:
                failures += 1
        except BaseException as exc:
            raised = exc
            raise
        finally:
            # Still under the run lock: a check started after this action
            # must not be outdated by it (_end_action).
            _end_action(ops, store, raised, lambda: _after_action(ops, store, None))
    return 1 if failures else 0


def _end_action(ops: Ops, store: Store, raised: Optional[BaseException], refresh: Callable[[], None]) -> None:
    """The end of a CLI action, still under the run lock. raised: what the
    action ended with (None: it returned). refresh: its after-action
    refresh (the dashboard shows what the action did, notice records of
    what it resolved are dropped, and checks started earlier are outdated).

    Whether it runs is decided by what the action attempted (Ops.attempted,
    the record refusals name their steps from), not by what it raised: an
    action that ended before any step (a refusal, a Docker or config error
    in discovery, Ctrl-C or SIGTERM while it was still looking) changed
    nothing and resolved nothing, so there is nothing to refresh and no
    notify write (notified.json stays as it was). Once a step was attempted:
    after Ctrl-C or SIGTERM only the bounded notify write (_outdate_quickly:
    no new git or compose work once asked to stop, and a busy notify lock
    must not hold up the exit), else the full refresh.

    Nor when the target gate didn't match (stage 3c, Ops.binding_refused):
    the action was refused before any step, or the run (`update
    --dry-run`) was a blocked check, which reads, saves and resolves
    nothing, so no snapshot, notify or other write follows either. And the
    refresh itself first compares the target fresh (_refresh_gate): not
    matched now, it reads and writes nothing."""
    if ops.binding_refused:
        return
    if raised is not None and not ops.attempted():
        return
    if isinstance(raised, (KeyboardInterrupt, SystemExit)):
        _outdate_quickly(store)
        return
    refresh()


def _refresh_images(ops: Ops, store: Store) -> None:
    """cmd_pull's after-action refresh: the image rows (no registry requests),
    once the target, compared fresh, still matches (_refresh_gate)."""
    if not _refresh_gate(ops):
        return
    try:
        ops.refresh_images()  # (compared already: Ops.refresh_gate)
    except Exception:  # noqa: BLE001 - the pull's own outcome stands
        notify.outdate(store)


def _refresh_gate(ops: Ops) -> bool:
    """Before an after-action refresh reads anything: the target compared
    with its binding again, fresh (Ops.refresh_gate; review round 6: the
    action may have failed after the target changed, before its next
    re-check). Not matched, or not comparable now: nothing is read or
    written (no snapshot, notify or other write)."""
    if ops.binding_refused:
        return False  # nothing ran (_end_action)
    try:
        return ops.refresh_gate()
    except Exception:  # noqa: BLE001 - can't tell whether it matches: read and write nothing
        return False


def _outdate_quickly(store: Store) -> None:
    """notify.outdate after Ctrl-C/SIGTERM: bounded, since a check holding
    the notify lock (sending to Discord) must not keep an interrupted
    command, which ignores further signals while it unwinds, from exiting."""
    try:
        notify.outdate(store, timeout=5)
    except Exception:  # noqa: BLE001 - busy: at worst one notice from an older check
        pass


def _after_action(ops: Ops, store: Store, targets) -> None:
    """Like the console after an action: drop notice records of what the
    action resolved (so a relapse is news), and outdate checks that started
    earlier. targets: repo arguments, or None for every repo. Only once the
    target, compared fresh, still matches (_refresh_gate)."""
    if not _refresh_gate(ops):
        return
    try:
        repos = ops.repos(refresh=True) if targets is None else [ops.find(t) for t in targets]
        previous = {r["path"]: r for r in (store.snapshot() or {}).get("repos", [])}
        if store.snapshot():
            # The dashboard shows what this action did (and notice records
            # of what it resolved are dropped), as after console actions.
            # Every repo after update (rows of repos gone meanwhile dropped).
            ops.refresh_snapshot(None if targets is None else {r.path for r in repos})
            notify.outdate(store)
            return
        rows = []
        for r in repos:
            row = ops.status(r, fetch=False).to_dict()
            old = (previous.get(r.path) or {}).get("error") or ""
            if old.startswith("fetch failed") and not ops.fetched_ok(r.path) and not row.get("error"):
                row["error"] = old  # unresolved: a local action can't clear an outage
            rows.append(row)
        notify.forget_resolved(store, {"repos": rows}, [r.path for r in repos])
    except Exception:  # noqa: BLE001 - at least keep older checks quiet
        notify.outdate(store)


def _lock_budget(ops: Ops, args) -> None:
    """--wait-lock bounds the wait for both locks an action takes (stage 3d):
    the run lock, then the checkout lock with what is left of it (0: no
    wait). The self-update helper's build waits SELF_UPDATE_WAIT this way."""
    wait = float(getattr(args, "wait_lock", 0) or 0)
    ops.checkout_wait_until = time.monotonic() + wait if wait > 0 else 0.0


def cmd_build(settings: Settings, store: Store, args) -> int:
    ops = Ops(settings, store, log)
    raised: Optional[BaseException] = None
    _lock_budget(ops, args)
    with store.run_lock(timeout=args.wait_lock):
        if getattr(args, "helper", "") and store.helper_cancelled(args.helper):
            print("This self-update was called off by the console; not building.")
            return 1
        require_actions(settings)  # before discovery (the self-update helper's build included)
        try:
            # Stage 3c: the target against its binding, before anything else
            # (the self-update helper validates it too, in its own process).
            ops.target_gate(action=True)
            repo = ops.find_for_action(args.repo)
            services = args.services.split(",") if args.services else None
            try:
                built = ops.build(repo, services, require_clean=args.require_clean,
                                  expect_head=getattr(args, "expect_head", ""))
            except ActionError as exc:
                raised = exc  # handled here, but the action ended with it (_end_action)
                print(str(exc))
                return 1
            return 0 if built else 1
        except BaseException as exc:
            raised = exc
            raise
        finally:
            # Still under the run lock: a check started after this action
            # must not be outdated by it (_end_action).
            _end_action(ops, store, raised, lambda: _after_action(ops, store, [args.repo]))


def cmd_switch(settings: Settings, store: Store, args) -> int:
    ops = Ops(settings, store, log)
    raised: Optional[BaseException] = None
    require_actions(settings)  # before the status's fetch
    _lock_budget(ops, args)
    with store.run_lock(timeout=args.wait_lock):
        try:
            ops.target_gate(action=True)  # stage 3c: before anything else
            repo = ops.find_for_action(args.repo)
            # Stage 3d: the checkout lock from before the status's fetch
            # through the switch's last compose command (switch takes it
            # again, within this hold).
            with ops.checkout_lock(repo):
                ops.verify_repo(repo)  # before the status's fetch (switch checks again)
                st = ops.status(repo)
                if not args.yes and sys.stdin.isatty():
                    if not ask(f"Switch {repo.name} from {st.branch or 'detached HEAD'} to {st.default_branch} "
                               "and build?"):
                        return 1
                return 0 if ops.switch(repo) else 1
        except BaseException as exc:
            raised = exc
            raise
        finally:
            # Still under the run lock: a check started after this action
            # must not be outdated by it (_end_action).
            _end_action(ops, store, raised, lambda: _after_action(ops, store, [args.repo]))


def cmd_pull(settings: Settings, store: Store, args) -> int:
    """Pull a registry image and restart the services that run it."""
    ops = Ops(settings, store, log)
    if args.changelog:  # read-only: the last check's answer, no lock needed
        row = ops.find_image(args.image)
        print(f"{row['ref']}: {row['label']}")
        print_changelog(row, _ai_summaries(settings, store, row))
        return 0
    raised: Optional[BaseException] = None
    require_actions(settings)  # before a first check's fetch
    with store.run_lock(timeout=args.wait_lock):
        try:
            # As before update: the whole stack, before anything else (a
            # first check's fetch and save, resolving the image against the
            # snapshot), whether or not a snapshot exists: a selection naming
            # a project with no containers refuses here, unchanged, instead of
            # finding no service that runs the image. pull_images checks its
            # services again. (verify_stack checks the target against its
            # binding first, stage 3c.)
            ops.verify_stack()
            if not store.snapshot():
                ops.check(fetch=True)
            row = ops.find_image(args.image)
            if not args.yes:
                print(f"{row['ref']}: {row['label']}")
                print_changelog(row, _ai_summaries(settings, store, row))
                if sys.stdin.isatty() and not ask(f"Pull {row['ref']} and restart {', '.join(row['services'])}?"):
                    return 1
            return 0 if ops.pull_images(row["ref"]) else 1
        except BaseException as exc:
            raised = exc
            raise
        finally:
            # As after the other actions: the dashboard shows what runs now,
            # and checks that started earlier don't announce what this
            # resolved (_end_action).
            _end_action(ops, store, raised, lambda: _refresh_images(ops, store))


def cmd_check(settings: Settings, store: Store, args) -> int:
    ops = Ops(settings, store, log)
    with store.run_lock(timeout=args.wait_lock):
        # Not matched (stage 3c): CheckBlocked, exit 1 (main), before any
        # repo is read; no AI summary or notice follows.
        snap = ops.check(fetch=True)
        # The summaries and the notice stay under the run lock (issue #39,
        # stage 1a): a console's targeted check that ran in between would
        # announce its repos first and mark every older check's notice as
        # stale, so this check's other news would wait for the next check.
        try:
            # With CONTROLLERD_AI_AUTO_SUMMARIZE=1, before the notice that
            # shows them.
            summary.auto_summarize(settings, store, snap, log)
        except procs.Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - the check's own outcome stands
            log(f"AI summaries skipped: {type(exc).__name__}")
        if args.notify:
            notify.notify(settings, store, snap, log)
    return 0


def cmd_adopt(settings: Settings, store: Store, args) -> int:
    """`controllerd adopt`: show the Compose target (and the digest of what
    was shown), or confirm exactly that digest, binding the target
    (target-binding.json; binding.py). --undo: put back the binding before
    the current one. Under the run lock (Busy: exit 75); --show writes
    nothing. Exit 1: a refusal (a digest that no longer matches, target
    checks that fail, a daemon that isn't local, nothing to undo, inputs
    that can't be computed, a binding too large to read back); 2: a
    malformed digest."""
    confirm = args.confirm
    if confirm is not None and not binding.DIGEST_RE.match(confirm):
        print("controllerd: --confirm takes the 64-character digest `controllerd adopt "
              f"{'--undo ' if args.undo else ''}--show` printed", file=sys.stderr)
        return 2
    ops = Ops(settings, store, log)
    with store.run_lock(timeout=args.wait_lock):
        try:
            p = binding.plan(settings, store, ops.docker, undo=args.undo)
        except binding.BindingError as exc:
            print(f"controllerd: {exc}", file=sys.stderr)
            return 1
        refused = ""
        if p.action == binding.ADOPT and not p.remote:
            # The target checks an update runs (read-only): adopt binds only
            # a target whose live containers match the selection.
            try:
                ops.verify_stack_target()
            except ActionError as exc:
                refused = str(getattr(exc, "reason", "") or exc)
        if confirm is None:
            for line in binding.render(p, refused):
                print(line)
            return 0
        if p.digest != confirm:
            print("controllerd: not adopted: the digest doesn't match what controllerd reads now. The target, its "
                  "containers or the binding changed since that `--show` (the target now is below). Run "
                  f"`controllerd adopt {'--undo ' if args.undo else ''}--show` again and review it.", file=sys.stderr)
            for line in binding.render(p, refused):
                print(line)
            return 1
        if p.action == binding.ADOPT and p.remote:
            print(f"controllerd: not adopted: Docker isn't reached through this host's unix socket ({p.remote}); "
                  "controllerd binds local daemons only.", file=sys.stderr)
            return 1
        if p.action == binding.ADOPT and refused:
            print(f"controllerd: not adopted: the target checks fail: {refused}", file=sys.stderr)
            return 1
        try:
            written = binding.apply(store, p)
        except binding.BindingError as exc:  # too large to read back: nothing written
            print(f"controllerd: not {'undone' if args.undo else 'adopted'}: {exc}", file=sys.stderr)
            return 1
    if written["state"] == binding.BOUND and p.action == binding.ADOPT:
        print(f"Adopted: generation {written['generation']} binds project {p.inputs['project']} in "
              f"{p.inputs['compose_dir']} on daemon {p.inputs['daemon']}. Checks and actions use it from now on.")
    elif written["state"] == binding.BOUND:
        print(f"Undone: generation {written['generation']} puts back generation "
              f"{(p.restore or {}).get('generation')}'s binding. `controllerd adopt --show` compares it with the "
              "target now.")
    else:
        print(f"Undone: generation {written['generation']} leaves the data directory unbound. Checks are blocked "
              "and actions are refused until the next `controllerd adopt` (there is no automatic adoption: "
              "instance.json stays).")
    return 0


def cmd_set_password(settings: Settings, store: Store, args) -> int:
    from .auth import MIN_PASSWORD, Users

    username = args.username or input("Username: ").strip()
    if not username:
        print("A username is required.", file=sys.stderr)
        return 2
    password = getpass.getpass(f"New password for {username} (min {MIN_PASSWORD} chars): ")
    if password != getpass.getpass("Repeat it: "):
        print("The passwords don't match.", file=sys.stderr)
        return 2
    try:
        Users(store).set_password(username, password)
    except ValueError as exc:
        print(f"Not saved: {exc}", file=sys.stderr)
        return 2
    # The new password signs the old sessions out (each record holds the
    # fingerprint of the password it signed in with). Their records aren't
    # deleted here: they no longer sign in, the Settings list hides them,
    # the caps drop them first, and they lapse by their own times.
    # (Deleting them raced sign-ins with the new password; owner's call in
    # PR #43 review.)
    _audit(store, "password_set", username)
    print(f"Saved. Existing sessions for {username} are signed out.")
    return 0


def _audit(store: Store, event: str, user: Optional[str] = None, detail: Optional[str] = None) -> None:
    """An audit entry from the CLI (client "cli"), written now. A failure
    only prints a warning: it never fails the command."""
    from . import audit

    try:
        audit.append(store, [audit.entry(event, user, "cli", detail)])
    except Exception as exc:  # noqa: BLE001 - the command's own outcome stands
        print(f"controllerd: warning: the audit log wasn't written ({type(exc).__name__})", file=sys.stderr)


def _alert(settings: Settings, text: str) -> None:
    """A sign-in alert from the CLI, sent now (bounded like the console's);
    a failure only prints a warning (the exception's type and HTTP status,
    never its message, which can carry the webhook URL)."""
    if not settings.signin_alerts_on():
        return
    from . import alerts

    why = alerts.deliver(settings.discord_webhook_url, text)
    if why is not None:
        print(f"controllerd: warning: the Discord alert wasn't sent ({why})", file=sys.stderr)


def cmd_sign_out(settings: Settings, store: Store, args) -> int:
    """End console sessions server-side: one user's, or everyone's."""
    from .sessions import Sessions

    found = Sessions(store)
    try:
        count = found.delete_all() if args.all else found.delete_user(args.username)
    except OSError as exc:  # the data directory's own refusals are StorageError (main)
        print(f"controllerd: couldn't update sessions.json: {type(exc).__name__}: {exc.strerror or exc}",
              file=sys.stderr)
        return 1
    whose = "every user" if args.all else args.username
    _audit(store, "signout_everywhere", None if args.all else args.username,
           f"{'all users, ' if args.all else ''}{count} session{'s' if count != 1 else ''}")
    print(f"Signed out {count} session{'s' if count != 1 else ''} of {whose}.")
    return 0


def cmd_unlock(settings: Settings, store: Store, args) -> int:
    """Ask the console to forget a username's or client's sign-in attempts
    (or all of them): recorded in login_limits.json, applied by a running
    console within seconds, or by the next one at its start."""
    from .auth import SAVE_EVERY, UnlockQueueFull, request_unlock, unlock_key

    kind, value = ("all", "") if args.all else ("user", args.username) if args.username is not None \
        else ("client", args.client)
    try:
        key = unlock_key(kind, value, settings.login_ipv6_prefix)
    except ValueError as exc:
        print(f"controllerd: can't unlock {kind} {value!r}: {exc}", file=sys.stderr)
        return 2
    try:
        request_unlock(store, kind, key)
    except UnlockQueueFull as exc:
        print(f"controllerd: nothing recorded: {exc.waiting} unlock requests are still waiting for the console "
              "to apply them (is it running?). `controllerd unlock --all` replaces them all.", file=sys.stderr)
        return 1
    except OSError as exc:  # the data directory's own refusals are StorageError (main)
        print(f"controllerd: couldn't record the unlock: {type(exc).__name__}: {exc.strerror or exc}",
              file=sys.stderr)
        return 1
    what = "every username and client" if kind == "all" else key.partition(":")[2]
    _audit(store, "unlock", key.partition(":")[2] if kind == "user" else None,
           "all" if kind == "all" else f"{kind} {key.partition(':')[2]}")
    print(f"Unlock recorded for {what}. A running console normally applies it within about {int(SAVE_EVERY)} "
          "seconds (one that logged it couldn't start its saver thread: when it next starts); a stopped one when it "
          "starts.")
    return 0


# -- two-factor sign-in ---------------------------------------------------------------

def _totp_problem(exc: BaseException) -> int:
    from . import totp

    if isinstance(exc, totp.TooLarge):
        # Nothing written: totp.json would be larger than every reader takes.
        print(f"controllerd: too many users with two-factor sign-in: {exc}. Turn it off for users who no longer "
              "need it (`controllerd totp disable --username NAME`), then try again.", file=sys.stderr)
        return 1
    print(f"controllerd: {exc}. Nothing was changed. Fix or remove totp.json in the data directory "
          "(removing it turns two-factor sign-in off for every user).", file=sys.stderr)
    return 1


def _sign_out_for_totp(store: Store, username: str) -> str:
    """Enabling, replacing or disabling two-factor sign-in changes how a
    user's sessions were signed in: they all end. Called only AFTER
    totp.json was written (totp.json first, sessions second): a console
    sign-in recording its session meanwhile is then either deleted here,
    or re-reads totp.json after its record exists and sees the change
    (web.signed_in). Never call it before the totp.json write. Prints
    nothing (a closed stdout must not stop the sign-out, the audit entry or
    the alert, so callers do those first and print afterwards): returns the
    line to show, a warning starting "controllerd: warning:" when it failed."""
    from .sessions import Sessions

    try:
        count = Sessions(store).delete_user(username)
    except OSError as exc:
        return (f"controllerd: warning: {username}'s sessions weren't signed out ({type(exc).__name__}); "
                f"run `controllerd sign-out --username {username}`")
    return f"Signed out {count} session{'s' if count != 1 else ''} of {username}."


def _show_sign_out(line: str) -> None:
    print(line, file=sys.stderr if line.startswith("controllerd: warning:") else sys.stdout)


def _read_code(prompt: str) -> Optional[str]:
    try:
        return input(prompt)
    except EOFError:
        return None


def cmd_totp(settings: Settings, store: Store, args) -> int:
    return args.totp_fn(settings, store, args)


def cmd_totp_enable(settings: Settings, store: Store, args) -> int:
    """Generate a secret, show it, and enable it only once a code from the
    app verifies (an unverified secret is never stored); then the recovery
    codes, once."""
    from . import alerts, totp
    from .auth import Users

    username = args.username
    if Users(store).fingerprint(username) is None:
        print(f"controllerd: there is no user {username!r} (create one with `controllerd set-password`)",
              file=sys.stderr)
        return 2
    if args.code is not None and args.secret is None:
        print("controllerd: --code needs --secret (a code can only match a key you already know)", file=sys.stderr)
        return 2
    try:
        found = totp.status(store).get(username)
    except totp.Unreadable as exc:
        return _totp_problem(exc)
    if found is not None and not args.replace:
        print(f"controllerd: {username} has two-factor sign-in already; --replace makes a new key "
              "(the old one, and its recovery codes, stop working)", file=sys.stderr)
        return 2
    if args.secret is not None:
        if totp.secret_key(args.secret) is None:
            print("controllerd: --secret must be a base32 key of at least 16 characters", file=sys.stderr)
            return 2
        secret = "".join(args.secret.split()).upper()
    else:
        secret = totp.new_secret()
        print(f"Add this key to your authenticator app for {username} (time-based, 6 digits, 30 seconds):")
        print()
        print(f"    {totp.grouped(secret)}")
        print()
        print("Or the setup link, for apps that take one (there's no QR code):")
        print(f"    {totp.otpauth_uri(username, secret)}")
        print(flush=True)
    step = None
    tries = 1 if args.code is not None else 3
    for _ in range(tries):
        code = args.code if args.code is not None else _read_code("Code the app shows now: ")
        if code is None:
            break
        step = totp.matching_step(secret, code, time.time(), -1)
        if step is not None:
            break
        if args.code is None:
            print("That code doesn't match. Check the key and the device's clock, then try the next code.",
                  flush=True)
    if step is None:
        print("controllerd: no matching code: two-factor sign-in was NOT turned on (no key was stored)",
              file=sys.stderr)
        return 1
    try:
        codes, replaced = totp.enable(store, username, secret, step, replace=args.replace)
    except totp.Exists:
        print(f"controllerd: {username} got two-factor sign-in meanwhile; run again with --replace", file=sys.stderr)
        return 1
    except totp.Unreadable as exc:
        return _totp_problem(exc)
    what = "replaced" if replaced else "turned on"
    # Everything that must happen runs before anything is printed.
    signed_out = _sign_out_for_totp(store, username)
    _audit(store, "totp_enabled", username, "replaced" if replaced else None)
    _alert(settings, alerts.totp_text(username, what, "from the host CLI"))
    print(f"Two-factor sign-in {what} for {username}.")
    _show_sign_out(signed_out)
    print()
    print("Recovery codes (each works once in place of a code; they aren't shown again):")
    for c in codes:
        print(f"    {c}")
    return 0


def cmd_totp_disable(settings: Settings, store: Store, args) -> int:
    from . import alerts, totp

    try:
        removed = totp.disable(store, args.username)
    except totp.Unreadable as exc:
        return _totp_problem(exc)
    if not removed:
        print(f"{args.username} has no two-factor sign-in; nothing changed.")
        return 0
    # Everything that must happen runs before anything is printed.
    signed_out = _sign_out_for_totp(store, args.username)
    _audit(store, "totp_disabled", args.username)
    _alert(settings, alerts.totp_text(args.username, "turned off", "from the host CLI"))
    print(f"Two-factor sign-in turned off for {args.username}.")
    if settings.require_totp:
        print(f"CONTROLLERD_REQUIRE_TOTP is on: {args.username} can't sign in until it is set up again.")
    _show_sign_out(signed_out)
    return 0


def cmd_totp_recovery_codes(settings: Settings, store: Store, args) -> int:
    from . import totp

    try:
        codes = totp.replace_recovery(store, args.username)
    except totp.Unreadable as exc:
        return _totp_problem(exc)
    except totp.NotEnabled:
        print(f"controllerd: {args.username} has no two-factor sign-in", file=sys.stderr)
        return 2
    except totp.Damaged:
        print(f"controllerd: {args.username}'s two-factor entry is damaged; replace it with "
              f"`controllerd totp enable --replace --username {args.username}`", file=sys.stderr)
        return 1
    _audit(store, "recovery_codes_new", args.username)  # before printing: a closed stdout can't skip it
    print(f"New recovery codes for {args.username} (the old ones no longer work; they aren't shown again):")
    for c in codes:
        print(f"    {c}")
    return 0


def cmd_totp_status(settings: Settings, store: Store, args) -> int:
    """Users and their two-factor state, never secrets."""
    from . import totp
    from .auth import Users

    try:
        found = totp.status(store)
    except totp.Unreadable as exc:
        print(f"controllerd: {exc}: nobody can sign in until it is fixed or removed", file=sys.stderr)
        return 1
    names = sorted(set(Users(store)._load()) | set(found))
    if not names:
        print("No users.")
    for name in names:
        state = found.get(name)
        if state is None:
            line = "off"
        elif state[0] == totp.MALFORMED:
            line = f"DAMAGED entry: can't sign in; fix with `controllerd totp enable --replace --username {name}`"
        else:
            try:  # totp.entry_of bounds enabled_at to 0..MAX_TIME, which formats; never raise on output anyway
                since = time.strftime(" since %Y-%m-%d", time.localtime(state[2])) if state[2] else ""
            except (TypeError, ValueError, OverflowError, OSError):
                since = ""
            line = f"on{since}, {state[1]} recovery code{'s' if state[1] != 1 else ''} left"
        if Users(store).fingerprint(name) is None:
            line += " (no such user)"
        print(f"{name}: {line}")
    if settings.require_totp:
        print("CONTROLLERD_REQUIRE_TOTP is on: users without two-factor sign-in can't sign in.")
    return 0


def cmd_audit(settings: Settings, store: Store, args) -> int:
    """The audit log, newest first (audit.log, then audit.log.1)."""
    from . import audit

    try:
        found = audit.read(store, args.limit, args.user)
    except OSError as exc:  # the data directory's own refusals are StorageError (main)
        print(f"controllerd: couldn't read the audit log: {type(exc).__name__}", file=sys.stderr)
        return 1
    if not getattr(found, "complete", True):
        print(f"controllerd: warning: {audit.INCOMPLETE}", file=sys.stderr)
    if args.json:
        for item in found:
            print(json.dumps(item, ensure_ascii=True))
        return 0
    if not found:
        print("No audit entries.")
    for item in found:
        print(audit.format_entry(item))
    return 0


# Seconds uvicorn waits for open responses before the lifespan shutdown
# (Console.stop: jobs.SHUTDOWN_WAIT, then proxytrust.CLOSE_WAIT); all of it
# fits in compose.yaml's stop_grace_period.
GRACEFUL_SHUTDOWN = 15


def console_server(config, early: Optional["_EarlyStop"] = None):
    """A uvicorn server that starts the console's shutdown on the first signal.

    early: serve's provisional signal handlers, still installed while
    server.run() sets up its event loop (uvicorn installs its own only in
    serve(), Server.capture_signals). A stop they caught sets should_exit,
    and uvicorn checks that only after its startup (lifespan startup, the
    listening socket, "Uvicorn running"), so startup() here does nothing
    then: the server never listens and run() returns.

    request_restart(): cold mode's check passed (readiness.Checker, from
    its thread): the server exits as on a stop (should_exit, a plain
    attribute uvicorn's main loop polls) and serve re-execs itself, unless
    a stop was requested (stop_signal: the signal uvicorn's handler got)."""
    import uvicorn

    class Server(uvicorn.Server):
        restart_requested = False
        stop_signal: Optional[int] = None
        _signalled = False

        def request_restart(self) -> None:
            # Thread-safe: two attribute stores, restart first, so a signal
            # handler that sees should_exit set by this sees why.
            self.restart_requested = True
            self.should_exit = True

        async def startup(self, sockets=None) -> None:
            # Runs inside capture_signals: uvicorn's handlers are in, and it
            # restores (then re-raises into) whatever it replaced, i.e. the
            # provisional ones, which from now on act as the previous handlers.
            if early is not None:
                early.handoff()
            if self.should_exit:
                # Stopped (or a restart requested) before the handoff: never
                # listen. The lifespan never runs either, so the cold app's
                # shutdown (stopping the check thread and its docker inspect)
                # is done here, bounded, before uvicorn re-raises the stop.
                checker = getattr(self.config.app.state, "checker", None)
                if checker is not None:
                    import asyncio

                    await asyncio.to_thread(_stop_checker, checker, early.token if early is not None else None)
                return
            await super().startup(sockets=sockets)

        def handle_exit(self, sig, frame) -> None:
            # Uvicorn waits for open responses (log streams follow the running
            # job) before lifespan shutdown, so cancel the job right away. Runs
            # in signal context: only poke the watcher thread, take no locks.
            console = getattr(self.config.app.state, "console", None)  # none in cold mode
            if console is not None:
                console.request_shutdown()
            self.stop_signal = sig  # a stop: serve never re-execs after it
            if self.should_exit and (self._signalled or not self.restart_requested):
                # A repeat would make uvicorn force-exit, skipping the lifespan
                # shutdown that waits for a merge/switch to finish. Docker's
                # SIGKILL after stop_grace_period remains the hard stop. (Also
                # a stop the provisional handlers already caught.)
                return
            self._signalled = True
            # The first signal, possibly after a restart request set
            # should_exit: uvicorn records it (and re-raises it after run(),
            # as on any stop) as the first one, which never force-exits,
            # also if the check thread sets should_exit meanwhile.
            self.should_exit = False
            super().handle_exit(sig, frame)
            self.force_exit = False

    return Server(config)


class _EarlyStop:
    """serve's SIGTERM/SIGINT before uvicorn installs its own handlers: serve
    waits for the first storage check (readiness.Checker; a docker inspect,
    up to identity.TIMEOUT plus the kill grace, waited for at most
    readiness.FIRST_CHECK_WAIT), does the writes it allows and builds the
    console, then server.run() sets up its event loop. Without these, SIGTERM is lost when serve is PID 1 with no
    init (the kernel drops signals PID 1 has no handler for) and kills the
    process mid-check otherwise. A signal is recorded (`requested`), stops
    the server once there is one (attach(): should_exit, before it listens)
    and cancels `token` (the check's: its docker inspect is stopped, and a
    wait for session.key.lock ends) from a watcher thread: the handler itself takes no locks, it only sets flags
    and writes a byte to a pipe.

    They stay installed through the handoff to uvicorn, which saves them as
    the handlers to restore after run() and re-raises the signals it caught
    into them. After handoff() a signal therefore gets exactly the previous
    handlers' behaviour (they are put back and the signal raised again):
    a SIGTERM while serving ends the process as it did before these
    existed."""

    SIGNALS = (signal.SIGTERM, signal.SIGINT)

    def __init__(self) -> None:
        self.token = procs.CancelToken()
        self.requested = False
        self._previous: dict = {}
        self._r = self._w = -1
        self._thread: Optional[threading.Thread] = None
        self._server = None
        self._handed_off = False

    def attach(self, server) -> None:
        """The uvicorn server: a stop from now on also sets its should_exit."""
        self._server = server

    def handoff(self) -> None:
        """uvicorn's handlers are installed (console_server's startup())."""
        self._handed_off = True

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return  # handlers can only be set there (a test calling serve off it)
        self._r, self._w = os.pipe()
        os.set_blocking(self._w, False)
        self._thread = threading.Thread(target=self._watch, args=(self._r,), name="serve-early-stop", daemon=True)
        self._thread.start()
        for sig in self.SIGNALS:
            self._previous[sig] = signal.signal(sig, self._handle)

    def _handle(self, signum, _frame) -> None:
        if self._handed_off:
            # uvicorn restored us after serving and re-raises what it caught
            # (or a signal came after that): what the previous handler does.
            # Recorded first: where that is to ignore it (PID 1 without an
            # init), serve goes on, and must still know a stop came (no re-exec).
            server = self._server
            if server is not None:
                server.stop_signal = signum
            self._put_back()
            signal.raise_signal(signum)
            return
        self.requested = True
        # Seen by the startup's cancel checks at once, before the watcher
        # thread below gets to run cancel() (which stops the docker inspect).
        self.token.request()
        server = self._server
        if server is not None:
            server.should_exit = True
        if self._w >= 0:
            try:
                os.write(self._w, b"x")
            except OSError:
                pass

    def _watch(self, r: int) -> None:
        procs.block_stop_signals()  # stops go to the main thread (and survive a re-exec)
        try:
            got = os.read(r, 1)
        except OSError:
            return
        if got:  # b"": restore() closed the pipe, no signal came
            self.token.cancel()

    def _put_back(self) -> None:
        for sig, previous in self._previous.items():
            signal.signal(sig, previous if previous is not None else signal.SIG_DFL)
        self._previous = {}

    def restore(self) -> None:
        """The previous handlers back (once the server has run, or serve
        stops); the pipe and its watcher closed. `requested` stays as it is."""
        self._put_back()
        if self._w >= 0:
            os.close(self._w)  # the watcher reads the byte a signal wrote, or EOF
            self._w = -1
        if self._thread is not None:
            self._thread.join(1.0)
            self._thread = None
        if self._r >= 0:
            os.close(self._r)
            self._r = -1


# How long serve's early stop waits for its last log line to be written: a
# stderr that doesn't drain (a full pipe, a stalled log driver) drops it.
STOP_LOG_WAIT = 1.0


def _stop_checker(checker, token: Optional[procs.CancelToken]) -> None:
    """Stop the check thread and the docker inspect it may be running,
    waited for at most procs.GRACE + 1 s. The thread is joined first: a
    docker inspect it spawned just before the cancel is registered (and
    stopped) only when that thread reaches cancel.attach(); waiting on the
    token alone could return before then and leave the client running. Past
    the bound serve goes on regardless (a bounded stop comes first; the
    client is a read-only inspect that ends on its own)."""
    checker.stop()
    deadline = time.monotonic() + procs.GRACE + 1.0
    checker.join(max(0.0, deadline - time.monotonic()))
    if token is not None:
        token.wait_stopped(deadline)


def _stopped_before_start(checker, early: _EarlyStop) -> int:
    """A stop requested before the server ran: the check thread is stopped
    (its docker inspect cancelled, and waited for, bounded), nothing more
    is written or built, and serve exits 0 without starting the server.
    The last line goes through the check's log (a daemon writer behind a
    bounded queue, after its earlier lines), never a synchronous write to
    stderr, and is waited for at most STOP_LOG_WAIT: a stuck stderr can't
    hold the exit."""
    _stop_checker(checker, early.token)
    try:
        checker.log("controllerd: stopped before start (a stop was requested during the startup check)")
    except Exception:  # noqa: BLE001 - logging never fails the stop
        pass
    flush = getattr(checker.log, "flush", None)
    if flush is not None:
        flush(STOP_LOG_WAIT)
    return 0


# How long the restart waits for its log line, and then for stdout/stderr,
# to be written: a stderr that doesn't drain doesn't hold the restart.
RESTART_FLUSH_WAIT = 1.0
# serve's exit status when it can't re-exec itself: Docker's restart policy
# starts it again (EX_TEMPFAIL, as for "Docker didn't answer").
RESTART_FAILED = 75


def _flush_streams(timeout: float) -> None:
    """stdout and stderr flushed from a daemon thread, waited for at most
    timeout: a thread stuck in a write is dropped by the exec anyway."""
    def flush() -> None:
        procs.block_stop_signals()
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:  # noqa: BLE001 - a closed or broken stream
                pass

    thread = threading.Thread(target=flush, name="restart-flush", daemon=True)
    thread.start()
    thread.join(timeout)


def _restart(log, stopped: Callable[[], Optional[int]] = lambda: None, argv: Optional[List[str]] = None) -> int:
    """Cold mode's check passed and the server has stopped with no stop
    requested: exec this same command line (sys.orig_argv, run by
    sys.executable). The same PID, a fresh interpreter, which starts the
    normal way (or goes cold again). Every descriptor controllerd opens is
    close-on-exec (Python's default, O_CLOEXEC in storage.py); the
    listening socket is closed by uvicorn's shutdown.

    A stop still wins here: SIGTERM/SIGINT are recorded from now on, then
    blocked just before the exec. One recorded, or pending once blocked,
    means no exec: the previous handlers are put back and the signal raised
    again, ending the process as that stop would have. One arriving after
    that last look stays pending across the exec (the blocked mask and
    pending signals survive it), and the new process's serve takes it as a
    stop before start (it unblocks them once its own handlers are in). If
    the exec itself fails, the reason is logged and serve exits
    RESTART_FAILED (Docker's restart policy starts it again)."""
    from .readiness import RESTART_LINE

    signals = _EarlyStop.SIGNALS
    main = threading.current_thread() is threading.main_thread()
    stops: List[int] = []
    previous: dict = {}
    blocked = False
    failure: Optional[OSError] = None

    def record(signum, _frame) -> None:
        stops.append(signum)  # no locks in a handler: a list append

    flush = getattr(log, "flush", None)
    try:
        if main:
            for sig in signals:
                previous[sig] = signal.signal(sig, record)
        # A stop the previous (serve's provisional) handlers took just before
        # these were in: recorded there (stopped()), it is one here too.
        earlier = stopped()
        if earlier is not None:
            stops.append(earlier)
        # Everything logged so far reaches stderr first (bounded), then the
        # restart line, unless a stop came meanwhile.
        if flush is not None:
            flush(RESTART_FLUSH_WAIT)
        _flush_streams(RESTART_FLUSH_WAIT)
        if not stops:
            try:
                log(RESTART_LINE)
            except Exception:  # noqa: BLE001 - logging never stops the restart
                pass
            if flush is not None:
                flush(RESTART_FLUSH_WAIT)
        pending: set = set()
        if main:
            signal.pthread_sigmask(signal.SIG_BLOCK, signals)
            blocked = True
            pending = set(signal.sigpending()) & set(signals)
        if not stops and not pending:
            try:
                os.execv(sys.executable, list(sys.orig_argv) if argv is None else argv)
            except OSError as exc:  # not found, not executable, E2BIG...
                failure = exc
    finally:
        # Reached only when the exec didn't happen. A stop pending while
        # blocked is delivered to record() as they are unblocked.
        if blocked:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, signals)
        for sig, handler in previous.items():
            signal.signal(sig, handler if handler is not None else signal.SIG_DFL)
    if stops:
        signal.raise_signal(stops[0])  # the previous handler: SIGTERM ends the process, SIGINT raises
        return 0  # ignored (PID 1 without a handler): serve ends as on main
    reason = errno.errorcode.get(failure.errno, type(failure).__name__) if failure is not None else "unknown"
    try:
        log(f"controllerd: the restart failed ({reason}): exiting so that Docker starts the console again")
    except Exception:  # noqa: BLE001 - logging never fails the exit
        pass
    if flush is not None:
        flush(RESTART_FLUSH_WAIT)
    # Straight out: a flush thread stuck in a write holds its stream's lock,
    # which interpreter shutdown would wait for forever.
    _hard_exit(RESTART_FAILED)
    return RESTART_FAILED  # reached only where _hard_exit is replaced (tests)


_hard_exit = os._exit


def cmd_serve(settings: Settings, store: Optional[Store], args) -> int:
    """store: unused (None): serve checks and opens the data directory
    itself (readiness.py). The first check runs on the check thread, waited
    for at most readiness.FIRST_CHECK_WAIT. Passed: the writes it allows
    and the console are done here, before the server listens, and the
    console serves as it always did. Failed, too slow, or the writes
    failed: cold mode (web.create_cold_app: /healthz 200, everything else
    503, nothing built or written), whose check thread retries; once a
    check passes, the server stops and serve re-execs itself (_restart),
    unless a stop was requested."""
    import uvicorn

    from . import readiness
    from .web import create_app, create_cold_app

    problems = settings.serve_problems()
    if problems:
        raise ConfigError("; ".join(problems))
    # Provisional SIGTERM/SIGINT handlers for the first storage check, the
    # writes and the handoff, until uvicorn's own are installed inside
    # server.run(); they are put back once it returns.
    early = _EarlyStop()
    early.install()
    if threading.current_thread() is threading.main_thread():
        # A stop that arrived during a restart's exec (_restart blocked
        # them) is pending: delivered now, to the handlers above.
        signal.pthread_sigmask(signal.SIG_UNBLOCK, _EarlyStop.SIGNALS)
    checker = readiness.Checker(lambda cancel: readiness.check_storage(settings, cancel), token=early.token)
    server = None
    try:
        checker.start()
        wait = readiness.first_check_wait(getattr(args, "first_check_wait", None))
        first = checker.first(wait, stopped=lambda: early.requested)
        if early.requested:
            return _stopped_before_start(checker, early)
        app, retry = None, readiness.RETRY_FIRST
        if first is not None and first.passed:
            # The writes and the console, here on the main thread, before
            # the server listens: nothing can interleave with them.
            try:
                app = create_app(settings, opened=readiness.open_storage(settings, first.value, early.token),
                                 cancel=early.token)
            except procs.Cancelled:
                return _stopped_before_start(checker, early)
            except Exception as exc:  # noqa: BLE001 - cold mode, retried
                checker.failed(readiness.failure_reason(exc))
                # The read-only check would pass again at once: wait the
                # longest before the restart that tries these writes again.
                retry = readiness.RETRY_MAX
        if early.requested:
            return _stopped_before_start(checker, early)
        cold = app is None
        if cold:
            app = create_cold_app(settings, checker)
        else:
            checker.started()
            app.state.console.install_shutdown_watcher()
        config = uvicorn.Config(
            app, host=args.host, port=args.port, proxy_headers=False, access_log=False,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN,
        )
        server = console_server(config, early)
        early.attach(server)  # a stop from now on also keeps the server from listening
        if cold:
            def on_pass() -> bool:
                if readiness.restart_would_loop(checker.passed_in):
                    # The restarted process would time out on the same check
                    # and restart again: not this pass; keep checking (a
                    # faster one restarts) and say why.
                    checker.log(f"controllerd: the storage check passed but took {checker.passed_in:.0f} s, more "
                                f"than a restarted console waits for it ({readiness.FIRST_CHECK_WAIT_MAX:.0f} s at "
                                "most): still not ready, checking again")
                    return False
                server.request_restart()
                return True

            checker.go_cold(on_pass, retry)
        if not early.requested:
            server.run()
    finally:
        # Kept through the restart: put back before _restart installs its
        # own, a stop in between would meet the previous disposition, which
        # for PID 1 without an init ignores it, unrecorded (then re-exec).
        if not _restart_pending(server, early):
            early.restore()
    if early.requested:  # arrived before uvicorn's handlers were in
        return _stopped_before_start(checker, early)
    # Explicit, although uvicorn re-raised any stop it caught (normally
    # ending the process above): after a stop, never an exec.
    if _restart_pending(server, early):
        try:
            return _restart(checker.log, stopped=lambda: server.stop_signal,
                            argv=readiness.restart_argv(list(sys.orig_argv), checker.passed_in))
        finally:
            early.restore()
    return 0


def _restart_pending(server, early: "_EarlyStop") -> bool:
    return (server is not None and server.restart_requested and server.stop_signal is None
            and not early.requested)


def _positive(text: str) -> int:
    if not text.strip().isdigit() or not 1 <= int(text) <= 100_000:
        raise argparse.ArgumentTypeError("must be a whole number from 1 to 100000")
    return int(text)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="controllerd", description=__doc__)
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, help_: str, lock: bool = True):
        sp = sub.add_parser(name, help=help_, description=help_)
        if lock:
            sp.add_argument("--wait-lock", type=float, default=0, metavar="SECONDS",
                            help="wait this long if another run holds the lock (default: fail at once)")
        return sp

    sp = add("status", "Fetch every repo and show what needs building")
    sp.add_argument("--no-fetch", action="store_true", help="use the refs already fetched")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(fn=cmd_status)

    sp = add("update", "Build repos on main/master that have updates, then offer to switch the rest")
    sp.add_argument("--dry-run", action="store_true", help="fetch and report, change nothing")
    sp.add_argument("--no-prompt", action="store_true", help="never ask to switch branches")
    sp.set_defaults(fn=cmd_update)

    sp = add("build", "Rebuild a repo's running services from its current checkout")
    sp.add_argument("repo", help="path, name under /opt, or directory name")
    sp.add_argument("--services", help="comma-separated subset of the repo's services")
    sp.add_argument(
        "--require-clean", action="store_true",
        help="refuse if tracked files have uncommitted changes (automatic self-updates use this)",
    )
    sp.add_argument("--helper", default="", help=argparse.SUPPRESS)  # the console's self-update helper's name
    sp.add_argument("--expect-head", default="", help=argparse.SUPPRESS)  # build only if HEAD is still this commit
    sp.set_defaults(fn=cmd_build)

    sp = add("switch", "Check out main/master in a repo, fast-forward it and build")
    sp.add_argument("repo")
    sp.add_argument("--yes", "-y", action="store_true")
    sp.set_defaults(fn=cmd_switch)

    sp = add("pull", "Pull a registry image and restart the services that run it (see `status` for images)")
    sp.add_argument("image", help="image reference as in the compose file, or a service name")
    sp.add_argument("--yes", "-y", action="store_true")
    sp.add_argument("--changelog", action="store_true", help="only show the changelog of the last check")
    sp.set_defaults(fn=cmd_pull)

    sp = add("check", "Fetch and save a snapshot for the console (and optionally notify Discord)")
    sp.add_argument("--notify", action="store_true")
    sp.set_defaults(fn=cmd_check)

    sp = add("adopt", "Show the Compose target, or adopt exactly what --show printed (target-binding.json)")
    which = sp.add_mutually_exclusive_group(required=True)
    which.add_argument("--show", action="store_true", help="print the target, the current binding and a digest; "
                                                           "writes nothing")
    which.add_argument("--confirm", metavar="DIGEST", help="adopt what `--show` printed, if this digest still matches")
    sp.add_argument("--undo", action="store_true", help="put back the binding before the current one "
                                                        "(with --show, then --confirm)")
    sp.set_defaults(fn=cmd_adopt)

    sp = add("set-password", "Create a console user or change its password", lock=False)
    sp.add_argument("--username")
    sp.set_defaults(fn=cmd_set_password)

    sp = add("sign-out", "End console sessions on the server: one user's, or everyone's", lock=False)
    who = sp.add_mutually_exclusive_group(required=True)
    who.add_argument("--username", help="sign out this user's sessions")
    who.add_argument("--all", action="store_true", help="sign out every session")
    sp.set_defaults(fn=cmd_sign_out)

    sp = add("unlock", "Clear the sign-in limits for a username, a client address, or everyone", lock=False)
    who = sp.add_mutually_exclusive_group(required=True)
    who.add_argument("--username", help="forget this username's failed sign-ins (any case)")
    who.add_argument("--client", metavar="ADDRESS",
                     help="forget this client's failed sign-ins (an IP address; IPv6: its CONTROLLERD_LOGIN_IPV6_PREFIX network)")
    who.add_argument("--all", action="store_true", help="forget every counted sign-in attempt")
    sp.set_defaults(fn=cmd_unlock)

    sp = add("totp", "Two-factor sign-in for console users: enable, disable, recovery-codes, status", lock=False)
    sp.set_defaults(fn=cmd_totp)
    tsub = sp.add_subparsers(dest="totp_cmd", required=True, metavar="{enable,disable,recovery-codes,status}")
    tp = tsub.add_parser("enable", help="set up two-factor sign-in for a user (shows a new key, asks for a code)",
                         description="Generate a key, show it, and turn two-factor sign-in on once a code from the "
                                     "app matches; then show the recovery codes once. Signs the user's sessions out.")
    tp.add_argument("--username", required=True)
    tp.add_argument("--replace", action="store_true", help="replace an existing key (and its recovery codes)")
    tp.add_argument("--code", help="the app's current code, instead of asking (needs --secret)")
    tp.add_argument("--secret", metavar="KEY",
                    help="use this base32 key instead of a new one (e.g. one already in your app; visible to other "
                         "local users in the process list)")
    tp.set_defaults(totp_fn=cmd_totp_enable)
    tp = tsub.add_parser("disable", help="turn two-factor sign-in off for a user (signs its sessions out)")
    tp.add_argument("--username", required=True)
    tp.set_defaults(totp_fn=cmd_totp_disable)
    tp = tsub.add_parser("recovery-codes", help="make a user's recovery codes anew (the old ones stop working)")
    tp.add_argument("--username", required=True)
    tp.set_defaults(totp_fn=cmd_totp_recovery_codes)
    tp = tsub.add_parser("status", help="which users have two-factor sign-in, and recovery codes left (no secrets)")
    tp.set_defaults(totp_fn=cmd_totp_status)

    sp = add("audit", "Show the audit log (sign-ins, sign-outs, two-factor changes, settings, actions), newest first",
             lock=False)
    sp.add_argument("--limit", type=_positive, default=50, metavar="N", help="at most N entries (default 50)")
    sp.add_argument("--user", metavar="NAME", help="only this user's entries")
    sp.add_argument("--json", action="store_true", help="one JSON object per line")
    sp.set_defaults(fn=cmd_audit)

    sp = add("serve", "Run the web console", lock=False)
    sp.add_argument("--host", default="0.0.0.0")
    sp.add_argument("--port", type=int, default=8080)
    sp.set_defaults(fn=cmd_serve)
    return p


def _on_sigterm(signum, _frame) -> None:
    # Unwind like Ctrl-C, so running commands are stopped (procs.stop_group)
    # before the run lock is released. procs defers it while a child starts.
    procs.deliver(SystemExit(128 + signum))


def _on_sigint(_signum, _frame) -> None:
    procs.deliver(KeyboardInterrupt())


def _config_error(exc: ConfigError) -> int:
    """One line, no traceback (the message never carries the value)."""
    text = " ".join(str(exc).split())
    print(f"controllerd: configuration error: {text}", file=sys.stderr, flush=True)
    return 2


def _storage_error(exc: storage.StorageError) -> int:
    """75: the data directory's mount couldn't be verified now (Docker
    didn't answer; try again later). 2: it, or an entry in it, refuses to
    be used (named, with the fix)."""
    print(f"controllerd: {exc}", file=sys.stderr, flush=True)
    return 75 if isinstance(exc, storage.Unverified) else 2


# Added by serve's own re-exec only (readiness.restart_argv): how long the
# restarted process waits for its first storage check. Taken off before
# parsing, so the CLI's parser (a frozen contract) doesn't change.
FIRST_CHECK_WAIT_ARG = "--first-check-wait="


def _take_first_check_wait(argv: List[str]):
    """argv without serve's re-exec argument, and its value (None if absent
    or not a number)."""
    if "serve" not in argv:
        return argv, None
    value = None
    kept = []
    for item in argv:
        if item.startswith(FIRST_CHECK_WAIT_ARG):
            try:
                value = float(item[len(FIRST_CHECK_WAIT_ARG):])
            except ValueError:
                value = None
            continue
        kept.append(item)
    return kept, value


def main(argv: Optional[List[str]] = None) -> int:
    argv, first_check_wait = _take_first_check_wait(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(argv)
    args.first_check_wait = first_check_wait
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        return _config_error(exc)
    if args.cmd == "serve":
        # uvicorn installs its own handlers; serve checks the data directory
        # itself, answering 503 until it passes (readiness.py).
        try:
            return cmd_serve(settings, None, args)
        except ConfigError as exc:
            return _config_error(exc)
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGHUP, _on_sigterm)
    signal.signal(signal.SIGINT, _on_sigint)
    try:
        # Before anything is written (stage 3b): the data directory exists,
        # is this user's and private, its entries are safe, and in a
        # container it is on a persistent mount (storage.py).
        try:
            checked = storage.preflight_checked(settings)
        except storage.StorageError as exc:
            return _storage_error(exc)
        data_dir = checked.path
        # The resolved directory for everything from now on (Store, the
        # settings' readers, the self-update helper's CONTROLLERD_DATA_DIR):
        # a configured link retargeted later can't split the state.
        settings.data_dir = data_dir
        # Gone or replaced since the check (another directory there now):
        # refused, never recreated or used.
        store = Store(data_dir, create=False, ident=checked.ident)
        return args.fn(settings, store, args)
    except ConfigError as exc:
        return _config_error(exc)
    except storage.StorageError as exc:  # an entry refused when it was opened
        return _storage_error(exc)
    except Busy as exc:
        print(f"controllerd: {exc}. Try again, or pass --wait-lock SECONDS.", file=sys.stderr)
        return 75
    except (ActionError, GitError, DockerError, binding.BindingError) as exc:
        print(f"controllerd: {redact.clean(str(exc))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
