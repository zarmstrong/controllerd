"""Stage 3c of issue #12: the owner's "narrow blocked checks" decision.

While the Compose target isn't matched (unbound, mismatched, damaged,
unverified), a check doesn't read the repos at all: no git command, no
registry or GitHub request, no AI summary, no Discord notice and no check
result written. It only evaluates the verdict (binding.evaluate: docker
info, the compose config reads, the files) and reports it:

- CLI `status`, `status --no-fetch`, `status --json`, `check`, `check
  --notify`: the reason and the adopt hint (`controllerd adopt --show`, and
  its container form) on stderr, exit 1; `status --json` prints the
  target's state and reason, no repos.
- Console: a manual or scheduled check job ends refused with the reason,
  recorded in the job history with its log (nothing else written); the
  dashboard shows the last saved snapshot under the banner, with "Showing
  the last saved check from <time>", or the banner and no rows.

This replaced the read-only check mode (read-only git, its git-config and
partial-clone guards, the in-memory snapshot). A matched data directory
checks as before, and legacy data is still adopted by its first locked check,
which then runs normally.

Real git on temporary repos; FakeDocker (Docker.from_settings replaced in
the CLI); no real docker."""

from __future__ import annotations

import json
import os
import threading
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, adopt_fixture, git
from test_target_binding import Target, legacy, listing, run_cli, services_of, show_digest

from controllerd import binding, engine, notify, procs, summary, web
from controllerd.ops import Ops
from controllerd.store import Store

HINTS = ("controllerd adopt --show", "docker exec -it controllerd controllerd adopt --show")
STATES = {"unbound": binding.NOT_ADOPTED, "mismatched": binding.MISMATCHED, "damaged": binding.DAMAGED}
REASONS = {"unbound": "isn't adopted (no binding yet)", "mismatched": "doesn't match its binding (Compose project: bound stack, now other)",
           "damaged": "can't be compared with its binding"}


class Spy:
    """What a run did that a blocked check must not: processes started (any
    argv; git ones are argv[0] == "git"), repo/image reads, summaries and
    notices."""

    def __init__(self, monkeypatch):
        self.argv: list = []
        self.calls: list = []
        real_popen = procs.subprocess.Popen

        def popen(*a, **kw):
            self.argv.append(list(a[0]) if not isinstance(a[0], str) else [a[0]])
            return real_popen(*a, **kw)

        # subprocess.Popen itself (procs.subprocess is the module): every
        # process anything starts, procs.run's and subprocess.run's alike.
        monkeypatch.setattr(procs.subprocess, "Popen", popen)
        for mod, name in ((engine, "check_all"), (engine, "check_images"), (engine, "inspect_repo"),
                          (summary, "auto_summarize")):
            real = getattr(mod, name)
            monkeypatch.setattr(mod, name, self._wrap(name, real))
        monkeypatch.setattr(notify, "notify", lambda *a, **k: self.calls.append("notify"))

    def _wrap(self, name, real):
        def call(*a, **kw):
            self.calls.append(name)
            return real(*a, **kw)
        return call

    @property
    def gits(self) -> list:
        return [argv for argv in self.argv if argv[:1] == ["git"]]


# -- the CLI ------------------------------------------------------------------------------------

@pytest.fixture
def cli_stack(monkeypatch, upstream):
    """The CLI's settings (conftest's temporary ones), a compose file, a
    managed repo under the repo root with an update waiting, and a
    FakeDocker target; returns (data dir, checkout, docker)."""
    data = Path(os.environ["CONTROLLERD_DATA_DIR"])
    compose = Path(os.environ["CONTROLLERD_COMPOSE_DIR"])
    compose.mkdir(exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    checkout = upstream.clone(Path(os.environ["CONTROLLERD_REPO_ROOT"]) / "stack")
    docker = FakeDocker(services_of(checkout), image_only=["db"])
    Target(monkeypatch, docker)
    upstream.push("app/x.txt", "new\n")
    return data, checkout, docker


def _make(state: str, capsys, data: Path, docker) -> None:
    """The data directory in state (a fresh one is unbound)."""
    if state == "unbound":
        return
    digest, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0
    if state == "mismatched":
        docker.facts = {"project": "other"}
    elif state == "damaged":
        (data / binding.BINDING).write_text("{not json")


@pytest.mark.parametrize("state", ["unbound", "mismatched", "damaged"])
@pytest.mark.parametrize("args", [["status"], ["status", "--no-fetch"], ["status", "--json"], ["check"],
                                  ["check", "--notify"]])
def test_cli_checks_are_blocked(state, args, cli_stack, monkeypatch, capsys):
    data, checkout, docker = cli_stack
    _make(state, capsys, data, docker)
    run_cli(capsys, "adopt", "--show")  # the preflight's entries and the run lock's file, as earlier commands leave them
    before, refs = listing(data), (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "origin/main"))
    spy = Spy(monkeypatch)
    code, out, err = run_cli(capsys, *args)
    assert code == 1, out + err
    assert f"controllerd: check blocked: the Compose target {REASONS[state]}" in err
    assert "No repo was read and no check result was saved" in err
    for hint in HINTS:
        assert hint in err, hint
    if args == ["status", "--json"]:
        doc = json.loads(out)
        assert doc["target"]["state"] == STATES[state] and doc["target"]["reason"] and "repos" not in doc
        assert doc["error"] in err
    else:
        assert out == ""  # no status table, no "Checking repos"
    assert spy.gits == [] and spy.calls == []  # no git, repo or image read, summary or notice
    # (FakeDocker has no pull or up --no-deps: such a call would fail the run)
    assert docker.builds == [] and docker.no_cache_builds == [] and docker.detached == []
    assert listing(data) == before  # bytes, modes, inodes, mtimes
    assert (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "origin/main")) == refs


def test_cli_a_matched_data_dir_checks_as_before(cli_stack, monkeypatch, capsys):
    data, checkout, docker = cli_stack
    _make("adopted", capsys, data, docker)
    spy = Spy(monkeypatch)
    code, out, err = run_cli(capsys, "check", "--notify")
    assert code == 0, out + err
    assert "check blocked" not in err
    assert [a for a in spy.gits if "fetch" in a]  # the fetch ran
    assert "notify" in spy.calls and "check_all" in spy.calls
    assert Store(data).snapshot()["repos"][0]["state"] == engine.UPDATE
    code, out, _err = run_cli(capsys, "status", "--json", "--no-fetch")
    assert code == 0 and json.loads(out)["repos"][0]["path"] == str(checkout)


def test_cli_legacy_data_is_adopted_then_checked_in_the_same_run(cli_stack, monkeypatch, capsys):
    data, checkout, docker = cli_stack
    legacy(types.SimpleNamespace(data_dir=data))
    spy = Spy(monkeypatch)
    code, out, err = run_cli(capsys, "check")
    assert code == 0, out + err
    assert "Adopted the Compose target automatically" in out + err and "check blocked" not in err
    doc = json.loads((data / binding.BINDING).read_text())
    assert (doc["how"], doc["state"], doc["generation"]) == ("auto-legacy", "bound", 1)
    assert [a for a in spy.gits if "fetch" in a] and "check_all" in spy.calls  # checked normally, same run
    assert Store(data).snapshot()["repos"][0]["state"] == engine.UPDATE


# -- the console --------------------------------------------------------------------------------

@pytest.fixture
def console_app(pristine_settings, checkout, monkeypatch):
    """An unadopted data directory (a fresh one, or, with undone=True, one
    whose first adoption was undone after a matched check saved a
    snapshot), its console signed in; yields a namespace."""
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login, page_csrf

    from controllerd.auth import Users

    s = pristine_settings
    Path(s.compose_dir).mkdir()
    (Path(s.compose_dir) / "docker-compose.yml").write_text("services: {}\n")
    docker = FakeDocker(services_of(checkout))
    data = Path(s.data_dir)

    def undo_after_a_saved_check():
        adopt_fixture(s, docker)
        Ops(s, Store(data), lambda _l: None, docker=docker).check(fetch=False)
        store = Store(data)
        binding.apply(store, binding.plan(s, store, docker, undo=True))
        assert Store(data).snapshot() and binding.evaluate(s, Store(data), docker).state == binding.NOT_ADOPTED

    Users(Store(data)).set_password("zach", PASSWORD)
    app = web.create_app(s, start_scheduler=False, ops_factory=lambda ctx: Ops(
        s, Store(data), ctx.log, docker=docker, cancel=ctx.cancel))
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        with Store(data).run_lock():
            pass  # run.lock exists, as after any earlier job
        yield types.SimpleNamespace(client=client, console=app.state.console, data=data, docker=docker,
                                    checkout=checkout, headers={"X-CSRF-Token": page_csrf(client)},
                                    undo_after_a_saved_check=undo_after_a_saved_check)


def _finished(data: Path, job_id: str) -> dict:
    """The job as jobs.json records it once it ended (the record is written
    right after the status changes)."""
    import time

    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            jobs = json.loads((data / "jobs.json").read_text())
        except (OSError, ValueError):
            jobs = []
        found = [j for j in jobs if j.get("id") == job_id and j.get("status") not in ("queued", "running")]
        if found:
            return found[0]
        time.sleep(0.05)
    raise AssertionError("the job's record wasn't written")


def audit_events(data) -> list:
    """The audit log's events, oldest first."""
    from controllerd import audit
    return [e["event"] for e in reversed(audit.read(Store(data), limit=10_000))]


def _changed(before: dict, after: dict) -> set:
    return {k for k in set(before) | set(after) if before.get(k) != after.get(k)}


def _scheduled_check(console) -> None:
    """One pass of the console's scheduler (the job it submits, exactly as
    it submits it). Stage 1a: the scheduler (signals.Scheduler) keeps a due
    scheduled check pending until it can start, instead of a loop of
    waits; request_full is how the interval makes it due, and step() is
    one pass of Console.scheduler's thread."""
    console.signals.request_full("scheduler")
    assert console.signals.step() == "check"


@pytest.mark.parametrize("how", ["manual", "scheduled"])
@pytest.mark.parametrize("saved", [False, True])
def test_console_checks_are_blocked(how, saved, console_app, monkeypatch):
    c = console_app
    if saved:
        c.undo_after_a_saved_check()
    snap_before = Store(c.data).snapshot()
    sessions_before = Store(c.data).read("sessions.json", {})
    # PR #47: the audit writer is asynchronous; settle it (the fixture's
    # sign-in entry) before listing, and again before comparing.
    assert c.console.audit.flush(5)
    audited_before = len(audit_events(c.data))
    before = listing(c.data)
    spy = Spy(monkeypatch)
    if how == "manual":
        job_id = c.client.post("/api/check", headers=c.headers).json()["job"]["id"]
    else:
        submitted = []
        real_submit = c.console.jobs.submit
        monkeypatch.setattr(c.console.jobs, "submit", lambda *a, **k: submitted.append(real_submit(*a, **k)))
        thread = threading.Thread(target=_scheduled_check, args=(c.console,))
        thread.start()
        thread.join(10)
        [job] = submitted
        job_id = job.id
        assert (job.title, job.user) == ("Scheduled check", "scheduler")
    job = _finished(c.data, job_id)
    reason = "the Compose target isn't adopted (" + ("the first adoption was undone" if saved else "no binding yet")
    assert job["status"] == "failed" and job["summary"].startswith(f"check blocked: {reason}")
    for hint in HINTS:
        assert hint in job["summary"]
    log = (c.data / "logs" / f"job-{job_id}.log").read_text()
    assert f"Failed: check blocked: {reason}" in log and "Traceback" not in log
    assert spy.gits == [] and spy.calls == []
    assert c.docker.builds == [] and c.docker.no_cache_builds == [] and c.docker.detached == []
    # Only the job record and its log were written; and (PR #43: server-side
    # sessions) a console action records its session's last activity, so
    # sessions.json may change in "seen" only, when the action landed in a
    # later second than the sign-in.
    assert c.console.audit.flush(5)
    changed = _changed(before, listing(c.data))
    if "sessions.json" in changed:
        assert how == "manual"
        after_sessions = Store(c.data).read("sessions.json", {})
        strip = lambda doc: {k: {f: v for f, v in r.items() if f != "seen"}  # noqa: E731
                             for k, r in doc.get("sessions", {}).items()}
        assert strip(after_sessions) == strip(sessions_before)
        changed.discard("sessions.json")
    # PR #44 (audit log): the console action is audited, exactly one
    # "check" entry; the scheduler's run isn't a console action.
    for name in ("audit.log", "audit.log.lock"):
        if name in changed:
            assert how == "manual"
            changed.discard(name)
    new_events = audit_events(c.data)[audited_before:]
    assert new_events == (["check"] if how == "manual" else [])
    assert changed == {".", "jobs.json", "logs", f"logs/job-{job_id}.log"}
    assert Store(c.data).snapshot() == snap_before
    # The dashboard: the banner (the latest verdict), and the last saved
    # check, or no rows.
    page = c.client.get("/").text
    assert 'data-target-state="unbound"' in page and "Checks are blocked: the Compose target isn't adopted" in page
    assert "docker exec -it controllerd controllerd adopt --show" in page
    if saved:
        assert f"Showing the last saved check from <time>{web.clocktime(snap_before['checked_at'])}</time>" in page
        assert c.checkout.name in page  # its rows
    else:
        assert snap_before is None and "No check has been saved yet" in page and "Showing the last saved" not in page
        assert c.checkout.name not in page  # no rows
    # The action endpoints answer with the binding refusal (round 2, E).
    r = c.client.post("/api/repo/build", json={"repo": str(c.checkout)}, headers=c.headers)
    assert r.status_code == 409 and "run `controllerd adopt --show`" in r.json()["error"]


def test_console_a_matched_check_saves_as_before(settings, checkout, monkeypatch):
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login, page_csrf, wait_job

    from controllerd.auth import Users

    docker = FakeDocker(services_of(checkout))
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(settings, start_scheduler=False, ops_factory=lambda ctx: Ops(
        settings, Store(settings.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    spy = Spy(monkeypatch)
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        headers = {"X-CSRF-Token": page_csrf(client)}
        job = wait_job(client, client.post("/api/check", headers=headers).json()["job"]["id"])
        assert job["status"] == "succeeded", job
        assert [a for a in spy.gits if "fetch" in a] and "notify" in spy.calls
        assert Store(settings.data_dir).snapshot()["repos"][0]["path"] == str(checkout)
        page = client.get("/").text
        assert "data-target-state" not in page and checkout.name in page
