"""Entry point: guard, fixture, scenarios, teardown (always), results."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import signal
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import fixture, guard, teardown
from .context import Context
from .errors import (
    EXIT_DEADLINE,
    EXIT_FAIL,
    EXIT_INTERRUPTED,
    EXIT_PASS,
    DeadlineExceeded,
    Interrupted,
    Refusal,
    RunAborted,
    ScenarioFailed,
    ScenarioSkipped,
)
from .layout import Layout, free_loopback_port, make_run_id, project_name
from .results import FAIL, PASS, SKIP, Results, now
from .runner import STDERR_LOG, STDOUT_OUT, Deadline, Redactor, Runner, clean_env, defer
from .scenarios import REGISTRY, Scenario

TEARDOWN_DOC = ("Runs last, always (after failures, the deadline or a signal): kills the console and "
                "running helpers, removes the run's containers, runs compose down --remove-orphans (no -v) "
                "for the fixture project, then removes only the networks, volumes and images labelled with "
                "the project or run id and the images the run recorded; never anything from before the run.")
SCOPE_DOC = ("After the teardown, no container, network, volume or image with the run's project or run "
             "label (nor a recorded helper) remains, and every resource that existed before the run still does.")


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="qualify.py",
        description="Qualify a controllerd revision against a synthetic owner stack on a DISPOSABLE host "
                    "(GitHub-hosted runner or --disposable-vm). Refuses anywhere else.",
    )
    p.add_argument("--source", help="git checkout of the revision under test (full history)")
    p.add_argument("--results", help="results JSON to create (must not exist)")
    p.add_argument("--deadline-minutes", type=float, default=40.0, help="global deadline (default 40)")
    p.add_argument("--teardown-minutes", type=float, default=6.0, help="the teardown's own budget (default 6)")
    p.add_argument("--disposable-vm", action="store_true",
                   help="an owner-made throwaway VM instead of a GitHub-hosted runner "
                        "(CONTROLLERD_QUALIFICATION=disposable is still required)")
    p.add_argument("--list-scenarios", action="store_true", help="print the scenarios and exit (no checks, no changes)")
    args = p.parse_args(argv)
    if not args.list_scenarios and (not args.source or not args.results):
        p.error("--source and --results are required")
    if args.deadline_minutes <= 0 or args.teardown_minutes <= 0:
        p.error("deadlines must be positive")
    return args


class Signals:
    """SIGTERM/SIGINT/SIGHUP raise Interrupted once; during the teardown they
    are noted and ignored so it can finish. SIGALRM backs up the deadline."""

    NAMES = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def __init__(self) -> None:
        self.armed = True
        self.received: Optional[int] = None
        self._saved: Dict[int, object] = {}

    def handler(self, signum, _frame) -> None:
        if self.received is None:
            self.received = signum
        if self.armed:
            self.armed = False
            exc = Interrupted(signum)
            if not defer(exc):  # starting a child: raised once it is tracked
                raise exc

    def alarm(self, _signum, _frame) -> None:
        if self.armed:
            self.armed = False
            exc = DeadlineExceeded("deadline exceeded (alarm)")
            if not defer(exc):
                raise exc

    def install(self, deadline_seconds: float) -> None:
        for s in self.NAMES:
            self._saved[s] = signal.signal(s, self.handler)
        self._saved[signal.SIGALRM] = signal.signal(signal.SIGALRM, self.alarm)
        signal.alarm(int(math.ceil(deadline_seconds)) + 30)

    def disarm(self) -> None:
        self.armed = False
        signal.alarm(0)

    def restore(self) -> None:
        signal.alarm(0)
        for s, h in self._saved.items():
            signal.signal(s, h)


def describe(exc: BaseException) -> str:
    if isinstance(exc, (ScenarioFailed, ScenarioSkipped, DeadlineExceeded, RunAborted)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"


def run_scenarios(ctx: Context, results: Results, registry: List[Scenario], ready: bool) -> None:
    """Each scenario in order; a failed requirement skips it. DeadlineExceeded,
    Interrupted and RunAborted stop the run: the current one fails, the rest
    are skipped."""
    for i, sc in enumerate(registry):
        blocked = [r for r in sc.requires if (results.get(r) or None) is None or results.get(r).status != PASS]
        if not ready:
            results.record(sc.name, SKIP, 0, "fixture setup failed", sc.doc)
            continue
        if blocked:
            why = ", ".join(f"{r} {(results.get(r).status if results.get(r) else 'not run')}" for r in blocked)
            results.record(sc.name, SKIP, 0, f"requires {why}", sc.doc)
            continue
        t0 = time.monotonic()
        ctx.runner.log(f"== {sc.name}")
        try:
            ctx.deadline.check(sc.name)
            detail = sc.fn(ctx)
            results.record(sc.name, PASS, time.monotonic() - t0, detail or "", sc.doc)
        except ScenarioSkipped as exc:
            results.record(sc.name, SKIP, time.monotonic() - t0, str(exc), sc.doc)
        except (DeadlineExceeded, Interrupted, RunAborted) as exc:
            what = "interrupted by a signal" if isinstance(exc, Interrupted) else describe(exc)
            results.record(sc.name, FAIL, time.monotonic() - t0, what, sc.doc)
            for rest in registry[i + 1:]:
                results.record(rest.name, SKIP, 0, f"not run: {what}", rest.doc)
            raise
        except Exception as exc:  # noqa: BLE001 - any error fails this scenario only
            results.record(sc.name, FAIL, time.monotonic() - t0, describe(exc), sc.doc)


def execute(
    ctx: Context,
    results: Results,
    registry: List[Scenario],
    *,
    setup: Callable[[Context], str] = fixture.setup,
    snapshot: Callable[[Context], dict] = teardown.snapshot,
    remove: Callable[[Context], List[str]] = teardown.teardown,
    verify: Callable[[Context], tuple] = teardown.verify_scope,
    teardown_seconds: float = 360.0,
    signals: Optional[Signals] = None,
) -> int:
    """Run everything; the teardown runs whatever happens before it. Returns the exit code."""
    outcome = "completed"
    have_snapshot = False
    finished = False

    def finish() -> int:
        nonlocal outcome, finished
        # A signal (or the alarm) landing here must not skip the teardown:
        # the handlers raise only once, so retry the disarm.
        while True:
            try:
                if signals is not None:
                    signals.disarm()
                break
            except Interrupted:
                outcome = "interrupted"
            except DeadlineExceeded:
                outcome = "deadline"
        # The teardown gets its own budget: the run's deadline may be spent.
        budget = Deadline(teardown_seconds)
        ctx.deadline = budget
        ctx.runner = ctx.runner.with_deadline(budget)
        ctx.runner.log("== teardown")
        t0 = time.monotonic()
        if not have_snapshot:
            # The snapshot is taken before setup: without it nothing was
            # created, and nothing could tell the run's resources from older
            # ones (an existing controllerd:local), so nothing is removed.
            results.record("teardown", PASS, 0.0, "nothing to remove: the run stopped before the pre-run "
                           "snapshot, so before creating anything", TEARDOWN_DOC)
        else:
            try:
                problems = remove(ctx)
            except Exception as exc:  # noqa: BLE001 - recorded; the scope check still runs
                problems = [describe(exc)]
            results.record("teardown", FAIL if problems else PASS, time.monotonic() - t0,
                           "; ".join(problems) or "fixture project and labelled resources removed", TEARDOWN_DOC)
        t0 = time.monotonic()
        if have_snapshot:
            try:
                ok, detail = verify(ctx)
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, describe(exc)
        else:
            ok, detail = False, "no snapshot of the daemon from before the run: cannot prove the scope"
        results.record("teardown_scope", PASS if ok else FAIL, time.monotonic() - t0, detail, SCOPE_DOC)
        if signals is not None and signals.received is not None and outcome == "completed":
            outcome = "interrupted"
        verdict = PASS if outcome == "completed" and all(s.status == PASS for s in results.steps) else FAIL
        if results.write_error:
            # An earlier write failed: what the file held meanwhile was not
            # the run's full record, so the run can't pass.
            verdict = FAIL
            results.doc["results_write_error"] = results.write_error
        code = {"deadline": EXIT_DEADLINE, "interrupted": EXIT_INTERRUPTED}.get(
            outcome, EXIT_PASS if verdict == PASS else EXIT_FAIL)
        results.doc.update(
            outcome=outcome, verdict=verdict, exit_code=code, finished_at=now(),
            images=ctx.facts.get("images", {}), image_versions=ctx.facts.get("image_versions", {}),
            rollback=ctx.facts.get("rollback", {}),
        )
        written_before = results.write_error
        results.write_error = ""
        results.write()
        if results.write_error:
            # The final write failed: the file keeps the last document written
            # in full (without this verdict); the exit code says fail.
            code = EXIT_FAIL if code == EXIT_PASS else code
            results.doc.update(verdict=FAIL, exit_code=code)  # for the summary below
            ctx.runner.log(f"qualify: could not write the results file: {results.write_error}")
        results.write_error = results.write_error or written_before
        STDOUT_OUT(results.summary())  # never blocks: a stalled stdout drops it
        finished = True
        return code

    try:
        t0 = time.monotonic()
        try:
            ctx.preexisting = snapshot(ctx)
            have_snapshot = True
            detail = setup(ctx)
            results.record("fixture", PASS, time.monotonic() - t0, detail, fixture.__doc__ or "")
            ready = True
        except (DeadlineExceeded, Interrupted):
            results.record("fixture", FAIL, time.monotonic() - t0, "stopped during setup", fixture.__doc__ or "")
            for sc in registry:
                results.record(sc.name, SKIP, 0, "not run: stopped during setup", sc.doc)
            raise
        except Exception as exc:  # noqa: BLE001
            results.record("fixture", FAIL, time.monotonic() - t0, describe(exc), fixture.__doc__ or "")
            ready = False
        run_scenarios(ctx, results, registry, ready)
    except DeadlineExceeded:
        outcome = "deadline"
    except Interrupted:
        outcome = "interrupted"
    except RunAborted:
        outcome = "aborted"  # exits EXIT_FAIL: the verdict is fail
    finally:
        try:
            code = finish()
        except (Interrupted, DeadlineExceeded) as exc:
            # The one raise the handlers allow landed as finish() began,
            # before it could disarm them: finish now (nothing raises any
            # more). CPython runs handlers at calls and backward jumps, so the
            # call above is the first point one can land after the try body.
            if finished:
                raise
            outcome = "interrupted" if isinstance(exc, Interrupted) else "deadline"
            code = finish()
    return code


def host_versions(runner) -> dict:
    """Read-only version facts about the host."""

    def first(argv, fmt=None) -> str:
        try:
            res = runner.run(argv, timeout=60, quiet=True)
        except Exception:  # noqa: BLE001 - a fact, not a check
            return "unknown"
        text = (res.out.strip() or res.err.strip()) if res.ok else ""
        return text.splitlines()[0] if text else "unknown"

    engine = first(["docker", "version", "--format", "{{json .}}"])
    try:
        info = json.loads(engine)
        engine_v, cli_v = (info.get("Server") or {}).get("Version", "unknown"), (info.get("Client") or {}).get("Version", "unknown")
    except ValueError:
        engine_v = cli_v = "unknown"
    os_name = "unknown"
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip('"')
    except OSError:
        pass
    return {
        "docker_engine": engine_v,
        "docker_cli": cli_v,
        "compose": first(["docker", "compose", "version", "--short"]),
        "buildx": first(["docker", "buildx", "version"]),
        "git": first(["git", "--version"]),
        "python": platform.python_version(),
        "kernel": platform.release(),
        "os": os_name,
    }


def _say(line: str) -> None:
    """One line on stderr through the background writer (never blocks on a
    stalled reader), then a bounded wait for it to go out."""
    STDERR_LOG(line)
    STDERR_LOG.flush()


def main(argv: Optional[List[str]] = None) -> int:
    """One line on stderr for anything unexpected, never a traceback (the
    teardown has run by then: execute() does it in a finally)."""
    try:
        return _main(argv)
    except Interrupted as exc:  # before the fixture started: nothing to tear down
        _say(f"qualify: interrupted ({exc}) before the fixture was set up")
        return EXIT_INTERRUPTED
    except DeadlineExceeded as exc:  # in the guard's or the version queries: nothing to tear down
        _say(f"qualify: {exc} before the fixture was set up")
        return EXIT_DEADLINE
    except Exception as exc:  # noqa: BLE001
        _say(f"qualify: internal error: {type(exc).__name__}: {exc}")
        return EXIT_FAIL


def _main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.list_scenarios:
        for sc in REGISTRY:
            req = f" (requires {', '.join(sc.requires)})" if sc.requires else ""
            print(f"{sc.name}{req}\n    " + sc.doc.replace("\n", "\n    "))
        print("teardown_scope (always, last)\n    " + SCOPE_DOC)
        return EXIT_PASS
    env = dict(os.environ)
    redact = Redactor()
    deadline = Deadline(args.deadline_minutes * 60)
    runner = Runner(deadline, redact, clean_env(env))
    layout = Layout()
    run_id = make_run_id(env)
    # Handlers first: SIGTERM/SIGINT/the alarm during the startup checks
    # raise Interrupted/DeadlineExceeded through the runner, which stops the
    # check's command group, instead of killing Python around it.
    signals = Signals()
    signals.install(deadline.seconds)
    results: Optional[Results] = None
    try:
        try:
            guard.check_host(env, disposable_vm=args.disposable_vm, euid=os.geteuid(), layout=layout)
            guard.check_docker(runner, project_name(run_id))
            source = Path(args.source).resolve()
            sha = guard.check_source(runner, source)
            results = Results.create(Path(args.results), redact)
        except Refusal as refusal:
            _say(refusal.line())
            return refusal.code
        ctx = Context(layout=layout, runner=runner, redact=redact, deadline=deadline, source=source, sha=sha,
                      run_id=run_id, proxy_port=free_loopback_port())
        results.doc.update(
            tool="controllerd qualification (qualification/qualify.py)",
            run_id=run_id, project=ctx.project, started_at=now(),
            deadline_seconds=int(deadline.seconds),
            revision={"sha": sha, "source": str(source)},
            runner={"github_actions": env.get("GITHUB_ACTIONS") == "true",
                    "runner_environment": env.get("RUNNER_ENVIRONMENT", ""),
                    "disposable_vm_flag": bool(args.disposable_vm),
                    "github_run": f"{env.get('GITHUB_RUN_ID', '')}/{env.get('GITHUB_RUN_ATTEMPT', '')}"},
            host=host_versions(runner),
        )
        results.write()
        return execute(ctx, results, REGISTRY, teardown_seconds=args.teardown_minutes * 60, signals=signals)
    finally:
        signals.restore()
        if results is not None:
            results.close()
        STDERR_LOG.flush()  # bounded: lines a stalled reader can't take are dropped
        STDOUT_OUT.flush()
