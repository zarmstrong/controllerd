"""Stage 1b of issue #39: the ref watch (refwatch.py, gitrepo.Git.remote_tip).

Every CONTROLLERD_REF_WATCH_INTERVAL seconds the console lists each saved
row's tracked branch on its remote (git ls-remote) and turns a branch that
moved into a change signal (stage 1a's targeted check). Fake-backed:
temporary git repos (file remotes), a FakeDocker; no network, registry or
Discord.
"""

from __future__ import annotations

import dataclasses
import os
import threading
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, git
from test_signals import Stack, all_jobs, done, log_of, no_actions, row, stack, wait_for  # noqa: F401 (fixture)

from controllerd import binding, gitrepo, jobs as jobs_mod, procs, refwatch, web
from controllerd.gitrepo import Git, GitError
from controllerd.jobs import FINISHED
from controllerd.ops import Ops
from controllerd.procs import Cancelled
from controllerd.store import Store

A, B, C = "a" * 40, "b" * 40, "c" * 40


def tree_state(root: Path) -> dict:
    """Every file under root: (size, mtime_ns, bytes)."""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            out[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns, p.read_bytes())
    return out


# -- Git.remote_tip against real repos ---------------------------------------------------------------

def test_remote_tip_lists_the_branch_and_writes_nothing(tmp_path):
    up = Upstream(tmp_path / "up")
    co = up.clone(tmp_path / "co")
    first = git(co, "rev-parse", "HEAD")
    assert Git(str(co)).remote_tip("origin", "main") == first
    new = up.push("app/x.txt", "x\n")
    before = tree_state(co / ".git")
    assert Git(str(co)).remote_tip("origin", "main") == new
    assert tree_state(co / ".git") == before  # no FETCH_HEAD, refs, objects or index change
    assert git(co, "rev-parse", "refs/remotes/origin/main") == first  # nothing fetched
    assert Git(str(co)).remote_tip("origin", "master") is None  # no such branch upstream


def test_remote_tip_takes_only_the_exact_ref(tmp_path):
    """ls-remote matches its pattern against the tail of each ref: a branch
    named x/refs/heads/main must not count as main (nor stand in for a
    missing master)."""
    up = Upstream(tmp_path / "up")
    co = up.clone(tmp_path / "co")
    old = git(co, "rev-parse", "HEAD")
    new = up.push("app/x.txt", "x\n")
    git(up.bare, "update-ref", "refs/heads/x/refs/heads/main", old)
    git(up.bare, "update-ref", "refs/heads/y/refs/heads/master", old)
    res = procs.run(["git", "-C", str(co), "ls-remote", "origin", "refs/heads/master"])
    assert old in res.stdout  # (what the tail match lists)
    assert Git(str(co)).remote_tip("origin", "main") == new
    assert Git(str(co)).remote_tip("origin", "master") is None


def test_remote_tip_failure_is_a_git_error(tmp_path):
    up = Upstream(tmp_path / "up")
    co = up.clone(tmp_path / "co")
    git(co, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    with pytest.raises(GitError, match="git ls-remote origin"):
        Git(str(co)).remote_tip("origin", "main")


def test_remote_tip_runs_with_the_fetch_environment(tmp_path, monkeypatch):
    """The same git environment as a check's fetch (procs.base_env): the
    process environment, git/ssh never prompting, the C locale."""
    up = Upstream(tmp_path / "up")
    co = up.clone(tmp_path / "co")
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /keys/deploy -o BatchMode=yes")
    envs = {}
    real = procs.subprocess.Popen

    def popen(cmd, *a, **kw):
        for word in ("fetch", "ls-remote"):
            if word in cmd:
                envs[word] = dict(kw["env"])
        return real(cmd, *a, **kw)

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    Git(str(co)).fetch("origin")
    Git(str(co)).remote_tip("origin", "main")
    assert envs["ls-remote"] == envs["fetch"]
    assert envs["ls-remote"]["GIT_SSH_COMMAND"] == "ssh -i /keys/deploy -o BatchMode=yes"
    assert envs["ls-remote"]["GIT_TERMINAL_PROMPT"] == "0" and envs["ls-remote"]["LC_ALL"] == "C"


# -- RefWatch on its own (fake rows, listings and signals) ---------------------------------------------

class W:
    def __init__(self, rows=None, allowed=True, interval=900):
        self.rows = rows if rows is not None else []
        self.tips = {}  # path -> sha, None (no branch) or an exception
        self.calls = []
        self.signals = []
        self.lines = []
        self.ok = allowed
        self.watch = refwatch.RefWatch(
            interval, "origin", 30, rows=self._rows, signal=lambda p, s, src: self.signals.append((p, s, src)),
            allowed=lambda: self.ok, log=self.lines.append, name=lambda p: p.rsplit("/", 1)[-1], tip=self.tip)

    def _rows(self):
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows

    def tip(self, path, branch, cancel):
        self.calls.append((path, branch))
        value = self.tips.get(path)
        if isinstance(value, BaseException):
            raise value
        return value


def r(path, head, branch="main", **kw):
    return {"path": path, "default_branch": branch, "remote_head": head, **kw}


def test_a_moved_branch_is_signalled_and_an_unchanged_one_is_not():
    w = W([r("/opt/a", A), r("/opt/b", B, branch="master")])
    w.tips = {"/opt/a": C, "/opt/b": B}
    assert w.watch.poll() == [("/opt/a", C)]
    assert w.signals == [("/opt/a", C, "ref-watch")]
    assert w.calls == [("/opt/a", "main"), ("/opt/b", "master")]
    assert len(w.lines) == 1 and "a: main is at cccccccccccc upstream" in w.lines[0]


def test_signals_follow_movements_of_the_upstream_tip():
    """Edge-triggered: each movement upstream to a commit the saved row
    doesn't have is one signal; an unchanged tip is never signalled again
    (a failed or refused targeted check isn't retried every round)."""
    w = W([r("/opt/a", A)])
    w.tips = {"/opt/a": C}
    w.watch.poll()
    w.watch.poll()  # unchanged (its check failed: the row still says A)
    assert w.signals == [("/opt/a", C, "ref-watch")]
    w.tips["/opt/a"] = B  # moved again: B, then back to C, then B: each a push
    w.watch.poll()
    w.tips["/opt/a"] = C
    w.watch.poll()
    w.tips["/opt/a"] = B
    w.watch.poll()
    assert [s[1] for s in w.signals] == [C, B, C, B]
    w.tips["/opt/a"] = A  # back to what the row has: nothing to check
    w.watch.poll()
    assert len(w.signals) == 4
    w.tips["/opt/a"] = C  # moved off it again: signalled
    w.watch.poll()
    assert w.signals[-1] == ("/opt/a", C, "ref-watch") and len(w.signals) == 5
    w.rows = [r("/opt/a", C)]  # the check saved it
    w.watch.poll()
    assert len(w.signals) == 5


def test_an_empty_saved_check_forgets_what_it_listed():
    w = W([r("/opt/a", A), r("/opt/b", A)])
    w.tips = {"/opt/a": C, "/opt/b": GitError("unreachable")}
    w.watch.poll()
    w.rows = []  # a check saved with no repos (all removed from Compose)
    w.watch.poll()
    w.rows = [r("/opt/a", A), r("/opt/b", A)]  # back again, unchanged upstream
    w.watch.poll()
    assert w.signals == [("/opt/a", C, "ref-watch")] * 2
    assert len([line for line in w.lines if "b: couldn't list" in line]) == 2


def test_resuming_after_a_pause_lists_afresh():
    """The signal that led to the pause was refused: after the pause a tip
    that differs from the saved row is signalled again."""
    w = W([r("/opt/a", A)])
    w.tips = {"/opt/a": C}
    w.watch.poll()
    w.ok = False
    w.watch.poll()
    w.ok = True
    w.watch.poll()
    assert w.signals == [("/opt/a", C, "ref-watch")] * 2


def test_a_branch_the_remote_no_longer_has_is_signalled_without_a_sha():
    w = W([r("/opt/a", A)])
    w.tips = {"/opt/a": None}
    assert w.watch.poll() == [("/opt/a", None)]
    w.watch.poll()
    assert w.signals == [("/opt/a", None, "ref-watch")]
    assert "the remote has no main branch now" in w.lines[0]


def test_a_failing_listing_keeps_the_row_and_logs_once_without_gits_message():
    w = W([r("/opt/a", A), r("/opt/b", A)])
    secret = "https://user:tok3n@git.example/b.git"
    w.tips = {"/opt/a": C, "/opt/b": GitError(f"git ls-remote origin: fatal: unable to access '{secret}'")}
    w.watch.poll()
    w.watch.poll()
    assert w.signals == [("/opt/a", C, "ref-watch")]  # b: nothing
    fails = [line for line in w.lines if "couldn't list" in line]
    assert len(fails) == 1 and "b: couldn't list the remote's main branch" in fails[0]
    assert not any("tok3n" in line or "git.example" in line for line in w.lines)
    w.tips["/opt/b"] = B  # it answers again, moved: signalled
    w.watch.poll()
    assert w.signals[-1] == ("/opt/b", B, "ref-watch")
    w.tips["/opt/b"] = OSError("checkout gone")  # failing again later: logged again once
    w.watch.poll()
    w.watch.poll()
    assert len([line for line in w.lines if "couldn't list" in line]) == 2


def test_rounds_pause_while_the_target_isnt_matched():
    w = W([r("/opt/a", A)], allowed=False)
    w.tips = {"/opt/a": C}
    assert w.watch.poll() == [] and w.watch.poll() == []
    assert w.calls == [] and w.signals == []
    assert len(w.lines) == 1 and "ref watch paused" in w.lines[0]
    w.ok = True
    w.watch.poll()
    assert w.signals == [("/opt/a", C, "ref-watch")] and "ref watch resumed" in w.lines[1]


def test_no_saved_check_or_an_unreadable_one_lists_nothing():
    w = W(None)
    w.rows = None
    assert w.watch.poll() == [] and w.calls == [] and w.lines == []
    w.rows = ValueError("damaged snapshot.json")
    w.watch.poll()
    w.watch.poll()
    assert w.calls == [] and len(w.lines) == 1 and "couldn't be read (ValueError)" in w.lines[0]


@pytest.mark.parametrize("bad", [
    "not a row",
    {"path": "relative/a", "default_branch": "main", "remote_head": A},
    {"path": "/opt/../etc", "default_branch": "main", "remote_head": A},
    {"path": "/opt/a/", "default_branch": "main", "remote_head": A},
    {"path": "/opt/a", "default_branch": "dev", "remote_head": A},
    {"path": "/opt/a", "default_branch": "--upload-pack=touch /tmp/x", "remote_head": A},
    {"path": "/opt/a", "default_branch": None, "remote_head": None},
    {"path": 7, "default_branch": "main", "remote_head": A},
])
def test_rows_it_cant_use_are_left_out(bad):
    w = W([bad, r("/opt/z", A)])
    w.tips = {"/opt/z": A}
    w.watch.poll()
    assert w.calls == [("/opt/z", "main")]


def test_a_row_without_a_saved_head_is_signalled_once():
    w = W([r("/opt/a", None), r("/opt/b", "not a sha")])
    w.tips = {"/opt/a": C, "/opt/b": C}
    w.watch.poll()
    w.watch.poll()
    assert w.signals == [("/opt/a", C, "ref-watch"), ("/opt/b", C, "ref-watch")]


def test_a_stop_during_a_listing_signals_nothing():
    w = W([r("/opt/a", A), r("/opt/b", A)])

    def tip(path, branch, cancel):
        w.watch.stop()  # shutdown begins while this repo is listed
        return C

    w.watch.tip = tip
    with pytest.raises(Cancelled):
        w.watch.poll()
    assert w.signals == []
    with pytest.raises(Cancelled):
        w.watch.poll()


def test_the_thread_runs_rounds_and_ends_on_stop():
    w = W([r("/opt/a", A)], interval=1)
    w.watch.interval = 0.05  # (rounds every 50 ms here)
    w.tips = {"/opt/a": A}
    thread = refwatch.thread_for(w.watch)
    thread.start()
    wait_for(lambda: len(w.calls) >= 3, what="three rounds")
    t0 = time.monotonic()
    w.watch.stop()
    thread.join(2)
    assert not thread.is_alive() and time.monotonic() - t0 < 1


def test_a_failing_round_doesnt_end_the_thread():
    w = W([r("/opt/a", A)], interval=1)
    w.watch.interval = 0.05
    rounds = []

    def allowed():
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("boom")
        return True

    w.watch.allowed = allowed
    thread = refwatch.thread_for(w.watch)
    thread.start()
    wait_for(lambda: len(rounds) >= 3, what="rounds after the failure")
    w.watch.stop()
    thread.join(2)
    assert "round failed (RuntimeError)" in w.lines[0]


def test_an_interval_of_0_is_off():
    w = W([r("/opt/a", A)], interval=0)
    assert refwatch.thread_for(w.watch) is None
    w.watch.run()  # returns at once
    assert w.calls == []


# -- through the console: temporary repos, a FakeDocker ------------------------------------------------

def test_a_push_becomes_one_targeted_check_of_that_repo(stack, capsys):
    st = stack
    new = st.up["alpha"].push("app/a.txt", "alpha 1\n")
    st.argv.clear()
    assert st.console.ref_watch.poll() == [(st.path["alpha"], new)]
    listings = [a for a in st.argv if "ls-remote" in a and "--symref" not in a]  # (the check's own has --symref)
    assert len(listings) == 3  # one listing per repo
    assert st.fetched == [] or st.fetched == [st.path["alpha"]]  # the watch fetches nothing (the job may have begun)
    [job] = done(st, "check-repos")
    assert (job.status, job.title, job.user) == ("succeeded", "Check " + st.path["alpha"], "ref-watch")
    assert st.fetched == [st.path["alpha"]]
    assert row(st, "alpha")["remote_head"] == new
    [text] = st.sent
    assert "/alpha`" in text and "/beta`" not in text
    assert "ref watch: " + st.path["alpha"] + ": main is at " + new[:12] in capsys.readouterr().err
    # The next round: nothing moved, no job.
    assert st.console.ref_watch.poll() == []
    time.sleep(0.3)
    assert len(all_jobs(st)) == 1 and len(st.sent) == 1
    no_actions(st)


def test_the_watch_doesnt_take_the_run_lock(stack):
    """A CLI run holds the run lock: the listing still runs; the targeted
    check waits for the lock (stage 1a's pending set)."""
    st = stack
    new = st.up["gamma"].push("app/g.txt", "gamma 1\n")
    with Store(st.data).run_lock():
        assert st.console.ref_watch.poll() == [(st.path["gamma"], new)]
        time.sleep(0.5)
        assert all_jobs(st) == []
    [job] = done(st, "check-repos")
    assert job.status == "succeeded" and row(st, "gamma")["remote_head"] == new


def test_a_repo_whose_remote_cant_be_listed_keeps_its_row(stack, capsys):
    st = stack
    before = row(st, "beta")
    git(st.path["beta"], "remote", "set-url", "origin", str(st.data.parent / "missing.git"))
    new = st.up["alpha"].push("app/a.txt", "alpha 1\n")
    assert st.console.ref_watch.poll() == [(st.path["alpha"], new)]
    done(st, "check-repos")
    assert st.console.ref_watch.poll() == []
    time.sleep(0.3)
    assert row(st, "beta") == before and len(all_jobs(st)) == 1
    assert len(st.sent) == 1 and "/beta`" not in st.sent[0]  # no Discord post for beta
    err = capsys.readouterr().err
    assert err.count("beta: couldn't list") == 1 and "missing.git" not in err


def test_rounds_pause_while_the_last_verdict_isnt_matched(stack):
    st = stack
    st.up["alpha"].push("app/a.txt", "alpha 1\n")
    st.console.target = {"state": binding.MISMATCHED, "reason": "x", "differences": []}
    st.argv.clear()
    assert st.console.ref_watch.poll() == []
    assert [a for a in st.argv if a[:1] == ["git"]] == [] and all_jobs(st) == []
    st.console.target = {"state": binding.MATCHED, "reason": "", "differences": []}
    assert len(st.console.ref_watch.poll()) == 1


def test_a_blocked_target_pauses_the_watch_after_one_refused_check(stack):
    st = stack
    store = Store(st.data)
    binding.apply(store, binding.plan(st.settings, store, st.docker, undo=True))
    new = st.up["alpha"].push("app/a.txt", "alpha 1\n")
    assert st.console.target is None  # no job ran yet: the job's own gate decides
    assert st.console.ref_watch.poll() == [(st.path["alpha"], new)]
    [job] = done(st, "check-repos")
    assert job.status == "failed" and job.summary.startswith("check blocked")
    st.up["beta"].push("app/b.txt", "beta 2\n")
    st.argv.clear()  # (the push's own git commands)
    assert st.console.ref_watch.poll() == []
    assert [a for a in st.argv if a[:1] == ["git"]] == []  # paused: no listing
    assert st.fetched == [] and st.sent == []


def test_shutdown_stops_a_hanging_listing(stack, tmp_path):
    """A remote that never answers (an upload-pack that sleeps): stopping the
    console stops the listing's process and the thread within the join."""
    st = stack
    pidfile = tmp_path / "upload-pack.pid"
    script = tmp_path / "slow-upload-pack"
    script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n")
    script.chmod(0o755)
    git(st.path["alpha"], "config", "remote.origin.uploadpack", str(script))
    st.console.ref_watch.interval = 0.01
    st.console.ref_watch_thread = refwatch.thread_for(st.console.ref_watch)
    st.console.ref_watch_thread.start()
    wait_for(lambda: pidfile.exists() and pidfile.read_text().strip(), what="the listing to start")
    pid = int(pidfile.read_text())
    t0 = time.monotonic()
    st.console.stop()
    assert not st.console.ref_watch_thread.is_alive()
    assert time.monotonic() - t0 < web.SCHEDULER_JOIN + 1

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(gone, timeout=5, what="the stopped listing's process to end")
    assert all_jobs(st, "check-repos") == []


def test_shutdown_stops_a_listings_leftover_that_ignores_sigterm(stack, tmp_path):
    """A helper of the listing that ignores SIGTERM and closed its pipes:
    git has exited, and procs.run's cleanup of the leftover (no longer
    attached to the cancel token) escalates to SIGKILL within the watch's
    short grace, not the default 10 s, so the thread still ends within the
    shutdown join (review round 1)."""
    st = stack
    pidfile = tmp_path / "leftover.pid"
    script = tmp_path / "upload-pack-with-leftover"
    script.write_text("#!/bin/sh\n"
                      f"(trap '' TERM; exec sleep 30) </dev/null >/dev/null 2>&1 &\necho $! > {pidfile}\n"
                      "exit 1\n")
    script.chmod(0o755)
    git(st.path["alpha"], "config", "remote.origin.uploadpack", str(script))
    st.console.ref_watch.interval = 0.01
    st.console.ref_watch_thread = refwatch.thread_for(st.console.ref_watch)
    st.console.ref_watch_thread.start()
    wait_for(lambda: pidfile.exists() and pidfile.read_text().strip(), what="the listing to start")
    time.sleep(0.2)  # git has exited; the cleanup waits for the leftover
    t0 = time.monotonic()
    st.console.stop()
    assert time.monotonic() - t0 < web.SCHEDULER_JOIN + 1
    assert not st.console.ref_watch_thread.is_alive()
    pid = int(pidfile.read_text())

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(gone, timeout=5, what="the leftover to be killed")


def test_shutdown_waits_out_a_detached_pipe_holder(stack, tmp_path):
    """A helper that left the listing's session (setsid), keeps its stderr
    pipe and ignores SIGTERM: procs.run reads the pipe for procs.DRAIN after
    git exited, then stops the holder with the watch's grace. Console.stop
    waits for that (REF_WATCH_JOIN) and returns with the thread ended and
    the holder gone (review round 2)."""
    st = stack
    pidfile = tmp_path / "holder.pid"
    script = tmp_path / "upload-pack-with-holder"
    script.write_text("#!/bin/sh\n"
                      f"setsid sh -c 'trap \"\" TERM; echo $$ > {pidfile}; exec sleep 30' >/dev/null &\n"
                      "exit 1\n")
    script.chmod(0o755)
    git(st.path["alpha"], "config", "remote.origin.uploadpack", str(script))
    st.console.ref_watch.interval = 0.01
    st.console.ref_watch_thread = refwatch.thread_for(st.console.ref_watch)
    st.console.ref_watch_thread.start()
    wait_for(lambda: pidfile.exists() and pidfile.read_text().strip(), timeout=10, what="the holder to start")
    pid = int(pidfile.read_text())
    t0 = time.monotonic()
    st.console.stop()
    assert time.monotonic() - t0 < web.REF_WATCH_JOIN + 1
    assert not st.console.ref_watch_thread.is_alive()

    def gone():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(gone, timeout=2, what="the holder to be gone (killed, then reaped by init)")


def test_shutdown_waits_out_a_holder_that_hands_the_pipe_on(stack, tmp_path):
    """The detached holder answers SIGTERM by starting a process that
    inherits the pipe and ignores SIGTERM: stop_pipe_holders kills the
    holder after the grace, finds the new holder and stops it too, all
    within REF_WATCH_JOIN (review round 3)."""
    st = stack
    holder_pid, child_pid = tmp_path / "holder.pid", tmp_path / "child.pid"
    child = tmp_path / "child.sh"
    child.write_text(f"trap '' TERM\necho $$ > {child_pid}\nexec sleep 30\n")
    holder = tmp_path / "holder.sh"
    holder.write_text(f"trap 'sh {child} &' TERM\necho $$ > {holder_pid}\nwhile :; do sleep 0.1; done\n")
    script = tmp_path / "upload-pack-with-handoff"
    script.write_text(f"#!/bin/sh\nsetsid sh {holder} >/dev/null &\nexit 1\n")
    script.chmod(0o755)
    git(st.path["alpha"], "config", "remote.origin.uploadpack", str(script))
    st.console.ref_watch.interval = 0.01
    st.console.ref_watch_thread = refwatch.thread_for(st.console.ref_watch)
    st.console.ref_watch_thread.start()
    wait_for(lambda: holder_pid.exists() and holder_pid.read_text().strip(), timeout=10, what="the holder to start")
    t0 = time.monotonic()
    st.console.stop()
    assert time.monotonic() - t0 < web.REF_WATCH_JOIN + 1
    assert not st.console.ref_watch_thread.is_alive()
    pids = [int(holder_pid.read_text())] + ([int(child_pid.read_text())] if child_pid.exists() else [])

    def gone():
        for pid in pids:
            try:
                os.kill(pid, 0)
                return False
            except ProcessLookupError:
                pass
        return True

    wait_for(gone, timeout=2, what="the holder and its handoff to be gone")


def test_the_ref_watch_join_fits_the_shutdown_budget():
    # procs.run after a stopped listing: DRAIN, stop_pipe_holders' budget
    # (2 * grace + 2), the group's grace.
    assert web.REF_WATCH_JOIN > procs.DRAIN + (2 * refwatch.STOP_GRACE + 2.0) + refwatch.STOP_GRACE
    assert web.REF_WATCH_JOIN <= jobs_mod.SHUTDOWN_WAIT  # overlaps the job wind-down (test_signals' budget)


def test_the_ref_watch_join_overlaps_the_job_wind_down(stack, monkeypatch):
    st = stack
    joins = []
    monkeypatch.setattr(st.console.jobs, "shutdown", lambda *a, **k: time.sleep(web.REF_WATCH_JOIN + 0.2))

    class Thread:
        def __init__(self, name):
            self.name = name

        def join(self, timeout=None):
            joins.append((self.name, timeout))

    real = st.console.scheduler_thread
    st.console.scheduler_thread = Thread("scheduler")
    st.console.ref_watch_thread = Thread("ref-watch")
    st.console.stop()
    st.console.scheduler_thread, st.console.ref_watch_thread = real, None
    real.join(5)
    assert joins == [("scheduler", 0.0), ("ref-watch", 0.0)]  # both spent while the job wound down
    assert st.console.ref_watch.stopped


def test_the_app_starts_the_watch_and_stops_it(settings, tmp_path):
    from fastapi.testclient import TestClient

    up = Upstream(tmp_path / "up")
    co = up.clone(tmp_path / "repos" / "solo")
    docker = FakeDocker({"solo": {"context": str(co / "app"), "dockerfile": "Dockerfile"}})
    s = dataclasses.replace(settings, check_interval=0, signal_debounce=0, ref_watch_interval=3600)
    Ops(s, Store(s.data_dir), lambda _l: None, docker=docker).check(fetch=True)
    app = web.create_app(s, ops_factory=lambda ctx: Ops(s, Store(s.data_dir), ctx.log, docker=docker,
                                                         cancel=ctx.cancel))
    console = app.state.console
    with TestClient(app, base_url="http://testserver"):
        thread = console.ref_watch_thread
        assert thread is not None and thread.is_alive() and thread.name == "ref-watch"
        new = up.push("app/x.txt", "x\n")
        console.ref_watch.poll()
        job = wait_for(lambda: next((j for j in console.jobs.list() if j.status in FINISHED), None))
        assert (job.kind, job.status, job.user) == ("check-repos", "succeeded", "ref-watch")
        assert Store(s.data_dir).snapshot()["repos"][0]["remote_head"] == new
    assert not thread.is_alive()


def test_an_interval_of_0_starts_no_watch(settings):
    from fastapi.testclient import TestClient

    s = dataclasses.replace(settings, ref_watch_interval=0)
    app = web.create_app(s)
    with TestClient(app, base_url="http://testserver"):
        assert app.state.console.ref_watch_thread is None
        assert app.state.console.scheduler_thread is not None
