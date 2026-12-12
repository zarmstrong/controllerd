"""Stage 4a of issue #12: checkout ownership and Git trust.

- Every git process controllerd starts gets the protected config overlay
  (gitpolicy.py): transfer.credentialsInUrl=die always, the GitHub SSH
  rewrite only with CONTROLLERD_GITHUB_SSH_REWRITE in os.environ, and
  safe.directory from CONTROLLERD_GIT_SAFE_DIRECTORIES after a reset; inherited
  process config stays in front.
- No git spawn outside the one helper (a grep over src/ and tools/).
- Credentials never leave git's output: GitError text, job logs and
  summaries, snapshot.json, notices, the console's pages and APIs, the CLI.
- Ownership refusals are reported as such, distinct from missing / not Git.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, git

from controllerd import cli, config, engine, gitpolicy, gitrepo, jobs, notify, procs, redact
from controllerd.config import ConfigError, Settings
from controllerd.gitrepo import Git, GitError, GitPolicyError, NotACheckout
from controllerd.ops import ActionError, Ops
from controllerd.store import Store

ROOT = Path(__file__).resolve().parents[1]
SECRET = "hunter2-s3cr3t-value"
TOKEN = "ghp_tok3nValue0123456789"


def overlay_of(env):
    """The GIT_CONFIG_COUNT entries of an environment, in order."""
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"]) for i in range(int(env["GIT_CONFIG_COUNT"]))]


def with_safe(settings, *entries):
    s = Settings(**{**settings.__dict__, "git_safe_directories": tuple(entries)})
    gitpolicy.configure(s)
    return s


# -- the overlay ----------------------------------------------------------------------------

def test_overlay_always_refuses_credentials_and_resets_trust():
    env = gitpolicy.git_env()
    assert overlay_of(env) == [("transfer.credentialsInUrl", "die"), ("safe.directory", "")]
    assert "GIT_CONFIG_PARAMETERS" not in env
    # The rest is procs.base_env(): no prompts, C locale.
    base = procs.base_env()
    assert {k: v for k, v in env.items() if not k.startswith("GIT_CONFIG_")} == {
        k: v for k, v in base.items() if not k.startswith("GIT_CONFIG_")}
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["LC_ALL"] == "C"


def test_ssh_rewrite_only_from_the_process_environment(monkeypatch, tmp_path):
    # In the app's .env file only: not applied (the host CLI keeps the host's transport).
    env_file = tmp_path / "app.env"
    env_file.write_text("CONTROLLERD_GITHUB_SSH_REWRITE=1\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env_file))
    Settings.from_env()
    assert gitpolicy.GITHUB_SSH not in overlay_of(gitpolicy.git_env())
    # Not inferred from being in a container either.
    monkeypatch.setenv("CONTROLLERD_IN_CONTAINER", "1")
    Settings.from_env()
    assert gitpolicy.GITHUB_SSH not in overlay_of(gitpolicy.git_env())
    # In the process environment: applied (after credentialsInUrl, before the trust entries).
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "yes")
    assert overlay_of(gitpolicy.git_env())[:2] == [gitpolicy.CREDENTIALS_IN_URL, gitpolicy.GITHUB_SSH]
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "0")
    assert gitpolicy.GITHUB_SSH not in overlay_of(gitpolicy.git_env())


@pytest.mark.parametrize("value", ["maybe", "2", "on please", "trueish-secret-value"])
def test_an_invalid_ssh_rewrite_refuses_naming_the_variable(monkeypatch, value, capsys):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", value)
    with pytest.raises(ConfigError) as exc:
        Settings.from_env()
    assert "CONTROLLERD_GITHUB_SSH_REWRITE" in str(exc.value) and value not in str(exc.value)
    with pytest.raises(GitPolicyError) as exc:
        gitpolicy.git_env()
    assert "CONTROLLERD_GITHUB_SSH_REWRITE" in str(exc.value) and value not in str(exc.value)
    # Nothing is started: run_git refuses before any process.
    started = []
    monkeypatch.setattr(procs, "run", lambda *a, **kw: started.append(a))
    with pytest.raises(GitPolicyError):
        gitrepo.run_git(["status"])
    assert started == []
    # The CLI: a configuration error, exit 2, the value never printed.
    assert cli.main(["status", "--no-fetch"]) == 2
    err = capsys.readouterr().err
    assert "CONTROLLERD_GITHUB_SSH_REWRITE" in err and value not in err


def test_the_ssh_rewrite_reaches_real_git(monkeypatch, tmp_path):
    git(tmp_path, "init", "-q")
    url = "https://github.com/example/repo.git"
    assert Git(str(tmp_path)).out("ls-remote", "--get-url", url) == url
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    assert Git(str(tmp_path)).out("ls-remote", "--get-url", url) == "git@github.com:example/repo.git"


def test_inherited_process_config_stays_in_front(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "transfer.credentialsInUrl")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "allow")
    monkeypatch.setenv("GIT_CONFIG_KEY_7", "stale.entry")  # beyond the count: git ignores it, so do we
    monkeypatch.setenv("GIT_CONFIG_VALUE_7", "x")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'safe.directory'='*' 'log.showSignature=false'")
    env = gitpolicy.git_env()
    assert overlay_of(env) == [
        ("core.abbrev", "12"), ("transfer.credentialsInUrl", "allow"),  # GIT_CONFIG_COUNT's, first
        ("safe.directory", "*"), ("log.showSignature", "false"),  # then GIT_CONFIG_PARAMETERS', as git orders them
        ("transfer.credentialsInUrl", "die"), ("safe.directory", ""),  # controllerd's last: they win
    ]
    assert "GIT_CONFIG_PARAMETERS" not in env and "GIT_CONFIG_KEY_7" not in env


def test_inherited_config_cannot_override_the_overlay_in_real_git(monkeypatch, tmp_path):
    git(tmp_path, "init", "-q")
    # git applies GIT_CONFIG_PARAMETERS after GIT_CONFIG_COUNT: kept as it
    # was, it would turn the protection off.
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'transfer.credentialsInUrl'='allow'")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "transfer.credentialsInUrl")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "warn")
    g = Git(str(tmp_path))
    assert g.out("config", "--get", "transfer.credentialsInUrl") == "die"
    assert g.out("config", "--get-all", "transfer.credentialsInUrl").splitlines() == ["warn", "allow", "die"]


@pytest.mark.parametrize("env, name", [
    ({"GIT_CONFIG_COUNT": "x2"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "-1"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "secret-one",
      "GIT_CONFIG_VALUE_1": "secret-two"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "a.b"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "", "GIT_CONFIG_VALUE_0": "secret-one"}, "GIT_CONFIG_COUNT"),
    ({"GIT_CONFIG_PARAMETERS": "'a.b=secret-one"}, "GIT_CONFIG_PARAMETERS"),
    ({"GIT_CONFIG_PARAMETERS": "a.b=secret-one"}, "GIT_CONFIG_PARAMETERS"),
    ({"GIT_CONFIG_PARAMETERS": "'a.b'x'secret-one'"}, "GIT_CONFIG_PARAMETERS"),
])
def test_a_malformed_inherited_overlay_is_dropped_whole_with_a_warning(monkeypatch, capsys, env, name):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    got = gitpolicy.git_env()
    assert overlay_of(got) == [gitpolicy.CREDENTIALS_IN_URL, ("safe.directory", "")]
    assert not any(k in got for k in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_KEY_2"))
    err = capsys.readouterr().err
    assert name in err and "secret" not in err and "a.b" not in err
    gitpolicy.git_env()
    assert capsys.readouterr().err == ""  # once per process


def test_a_malformed_parameters_keeps_a_good_count(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "9")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'broken")
    assert overlay_of(gitpolicy.git_env())[0] == ("core.abbrev", "9")


@pytest.mark.parametrize("text, entries", [
    ("", []),
    ("'a.b=c'", [("a.b", "c")]),
    ("'a.b=c=d' 'e.f'", [("a.b", "c=d"), ("e.f", "true")]),
    ("'a.b'='c d' 'e.f'=", [("a.b", "c d"), ("e.f", "true")]),
    ("'a.b'='it'\\''s' 'x.y'='bang'\\!''", [("a.b", "it's"), ("x.y", "bang!")]),
    ("'a.b'=''", [("a.b", "")]),
    ("'a.b=c'   'd.e=f'", [("a.b", "c"), ("d.e", "f")]),
])
def test_git_config_parameters_parse_as_git_does(text, entries):
    assert gitpolicy.parse_parameters(text) == entries


@pytest.mark.parametrize("text", ["'", "'a.b'=x", "'a.b'='c'd", "x", "'=c'", " 'a.b=c'"])
def test_git_config_parameters_git_refuses(text):
    assert gitpolicy.parse_parameters(text) is None


# -- every git spawn gets it ---------------------------------------------------------------

def _record_git(monkeypatch):
    seen = []
    phase = ["?"]
    real = procs.run

    def run(cmd, *a, **kw):
        if cmd and cmd[0] == "git":
            seen.append((phase[0], list(cmd), kw.get("env")))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(procs, "run", run)
    return seen, phase


def test_every_git_spawn_gets_the_overlay(settings, docker_for, upstream, checkout, monkeypatch, tmp_path):
    monkeypatch.setenv("CONTROLLERD_GITHUB_SSH_REWRITE", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    with_safe(settings, str(tmp_path / "elsewhere"))
    seen, phase = _record_git(monkeypatch)
    docker = docker_for()
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)

    phase[0] = "discovery"
    assert [r.path for r in engine.discover(docker, str(settings.repo_root))[0]] == [str(checkout)]
    phase[0] = "check (fetch)"
    ops.check(fetch=True)
    phase[0] = "update (merge, checkout lock, build reads)"
    upstream.push("web/index.html", "v2\n")
    assert ops.update(ops.find(str(checkout)))
    phase[0] = "switch"
    git(checkout, "checkout", "-q", "-b", "feature")
    upstream.push("app/a", "a")
    assert ops.switch(ops.find(str(checkout)))
    phase[0] = "build"
    assert ops.build(ops.find(str(checkout)), ["app"])
    phase[0] = "checkout lock"
    with ops.checkout_lock(ops.find(str(checkout))):
        pass
    phase[0] = "ref watch"
    from controllerd import refwatch

    watch = refwatch.RefWatch(60, "origin", 30, rows=lambda: [], signal=lambda *a: None, allowed=lambda: True,
                              log=lambda _l: None)
    assert watch._ls_remote(str(checkout), "main", procs.CancelToken()) == git(upstream.bare, "rev-parse", "main")

    phases = {p for p, _, _ in seen}
    assert phases >= {"discovery", "check (fetch)", "update (merge, checkout lock, build reads)", "switch", "build",
                      "checkout lock", "ref watch"}
    kinds = {argv[argv.index("-C") + 2] if "-C" in argv else argv[1] for _, argv, _ in seen}
    assert {"fetch", "merge", "switch", "ls-remote", "rev-parse"} <= kinds
    expected_tail = [gitpolicy.CREDENTIALS_IN_URL, gitpolicy.GITHUB_SSH, ("safe.directory", ""),
                     ("safe.directory", str(tmp_path / "elsewhere"))]
    for where, argv, env in seen:
        assert env is not None, (where, argv)
        entries = overlay_of(env)
        assert entries[0] == ("core.abbrev", "12"), (where, argv)  # inherited, in front
        assert entries[1:] == expected_tail, (where, argv)


def test_owner_audit_child_queries_get_the_revision_overlay(monkeypatch, tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import owner_audit_child as child
    finally:
        sys.path.remove(str(ROOT / "tools"))
    git(tmp_path, "init", "-q")
    seen = []
    real = subprocess.run

    def run(cmd, *a, **kw):
        seen.append((cmd, kw.get("env")))
        return real(cmd, *a, **kw)

    monkeypatch.setattr(child.subprocess, "run", run)
    monkeypatch.setattr(child, "_GIT_ENV", gitpolicy.git_env)  # what run() sets for a stage-4a revision
    assert child._config_reasons(str(tmp_path)) == []
    assert isinstance(child._git_dirs(str(tmp_path)), list)
    assert seen and all(overlay_of(env)[0] == gitpolicy.CREDENTIALS_IN_URL for _, env in seen)
    assert all(env["LC_ALL"] == "C" and env["GIT_TERMINAL_PROMPT"] == "0" for _, env in seen)


def test_owner_audit_child_picks_up_the_audited_revisions_policy():
    text = (ROOT / "tools" / "owner_audit_child.py").read_text()
    # After the revision's settings are read (they configure its trust).
    run_body = text[text.index("def run(args)"):]
    assert run_body.index("Settings.from_env()") < run_body.index("_GIT_ENV = getattr(gitpolicy, \"git_env\", None)")


# Every place in src/ and tools/ that starts a git process; anything else
# that does is a new spawn site that must go through gitrepo.run_git (or,
# in tools/, the audited revision's gitpolicy.git_env).
GIT_SPAWN = re.compile(r"""\*\s*\(?\s*GIT(?:_GLOB)?\b|[\[(]\s*["']git["']\s*[,\]]""")
ALLOWED_SITES = {
    # (file, the line's text, stripped): what it is.
    ("src/controllerd/gitrepo.py", 'return procs.run([*(GIT_GLOB if glob else GIT), *args], env=env, **kw)'):
        "run_git: the one helper",
    ("src/controllerd/gitpolicy.py",
     'res = procs.run(["git", "version"], cwd=os.sep, timeout=VERSION_TIMEOUT, env=_version_env(),'):
        "the version check: from /, no GIT_* variable or config file (it reads no repository)",
    ("tools/owner_audit_child.py", 'return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout,'):
        "the audit's guard queries: the audited revision's git_env",
    ("tools/owner-audit.py", 'for key, cmd in (("git", ["git", "--version"]), ("docker", ["docker", "--version"]),'):
        "the audit's tool versions (no repository)",
}


def test_no_git_spawn_outside_the_helper():
    found = {}
    for path in sorted([*(ROOT / "src" / "controllerd").glob("*.py"), *(ROOT / "tools").glob("*.py")]):
        rel = path.relative_to(ROOT).as_posix()
        for no, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            if GIT_SPAWN.search(code) and not code.strip().startswith(('"', "'")):
                found[(rel, line.strip())] = no
    # The definitions themselves.
    for key in [k for k in found if k[0] == "src/controllerd/gitrepo.py" and k[1].startswith(("GIT = ", "GIT_GLOB = "))]:
        del found[key]
    unexpected = {k: v for k, v in found.items() if k not in ALLOWED_SITES}
    assert not unexpected, f"git started outside gitrepo.run_git: {unexpected}"
    assert set(ALLOWED_SITES) <= set(found), "an allowed site moved: update ALLOWED_SITES"


def test_run_git_is_what_every_git_wrapper_method_uses(monkeypatch, tmp_path):
    git(tmp_path, "init", "-q")
    calls = []
    real = gitrepo.run_git
    monkeypatch.setattr(gitrepo, "run_git", lambda *a, **kw: calls.append(a) or real(*a, **kw))
    g = Git(str(tmp_path))
    g.current_branch(), g.rev("HEAD"), g.normalizes(), g.zlist("ls-files", "-z"), Git.toplevel(str(tmp_path))
    assert len(calls) >= 5


# -- credentials in URLs --------------------------------------------------------------------

class Listener:
    """A loopback port that tells whether anything connected to it."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.setblocking(False)

    def getsockname(self):
        return self.sock.getsockname()

    def connected(self) -> bool:
        try:
            conn, _ = self.sock.accept()
        except BlockingIOError:
            return False
        conn.close()
        return True


@pytest.fixture
def listener():
    lst = Listener()
    yield lst
    lst.sock.close()


@pytest.mark.parametrize("userinfo, hidden", [
    (f"user:{SECRET}", [SECRET]),
    (f"user%40corp:{SECRET.replace('s3', 's%33')}", [SECRET.replace("s3", "s%33"), SECRET]),
])
def test_a_credential_url_is_refused_before_any_connection(tmp_path, listener, userinfo, hidden):
    port = listener.getsockname()[1]
    git(tmp_path, "init", "-q")
    git(tmp_path, "remote", "add", "origin", f"http://{userinfo}@127.0.0.1:{port}/x.git")
    g = Git(str(tmp_path), timeout=20)
    for call in (lambda: g.fetch("origin"), lambda: g.remote_tip("origin", "main"),
                 lambda: g.fetch_default("origin")):
        with pytest.raises(GitError) as exc:
            call()
        text = str(exc.value)
        assert "credentials" in text, text
        assert not any(h in text for h in hidden) and "user" not in text, text
    assert not listener.connected()
    assert g.remote_url("origin") in ("", f"http://***@127.0.0.1:{port}/x.git")


def test_a_credential_url_never_reaches_any_sink(settings, docker_for, checkout, listener, capsys, monkeypatch):
    """Through the console's check job (real git, a loopback port nothing
    may connect to): the job log, its summary, jobs.json, snapshot.json,
    the dashboard, the job APIs, the notice text and the CLI's status."""
    from fastapi.testclient import TestClient

    from controllerd.auth import Users
    from controllerd.web import create_app

    port = listener.getsockname()[1]
    git(checkout, "remote", "set-url", "origin", f"http://user:{SECRET}@127.0.0.1:{port}/x.git")
    docker = docker_for()
    Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
    app = create_app(settings, ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log, docker=docker,
                                                           cancel=ctx.cancel), start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as client:
        page = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        client.post("/login", data={"username": "zach", "password": "a long enough password", "csrf": csrf})
        token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)
        job_id = client.post("/api/check", headers={"X-CSRF-Token": token}).json()["job"]["id"]
        deadline = time.time() + 30
        while client.get(f"/api/jobs/{job_id}").json()["job"]["status"] in ("queued", "running"):
            assert time.time() < deadline
            time.sleep(0.05)
        shown = [client.get("/").text, client.get("/partials/repos").text, client.get(f"/api/jobs/{job_id}").text,
                 client.get(f"/api/jobs/{job_id}/log").text]
    assert not listener.connected()
    snap = json.loads((settings.data_dir / "snapshot.json").read_text())
    row = snap["repos"][0]
    assert row["error"].startswith("fetch failed:") and "credentials" in row["error"]
    stored = [(settings.data_dir / "snapshot.json").read_text(), (settings.data_dir / "jobs.json").read_text(),
              *[p.read_text() for p in (settings.data_dir / "logs").glob("job-*.log")]]
    notice = notify.format_message([row], "https://console.example")
    cli.print_status(snap)
    printed = capsys.readouterr().out
    for text in [*stored, *shown, notice, printed]:
        assert SECRET not in text and f"user:{SECRET}" not in text
    assert "***@127.0.0.1" in notice and "***@127.0.0.1" in printed


# -- credentials in git's output (any failing command) --------------------------------------

BAD_STDERR = ("warning: something\n"
              f"fatal: unable to access 'https://user:{SECRET}@host.example/x.git/': "
              f"also https%3A%2F%2Fbob%3A{SECRET}%40host.example%2Fy and ssh://{TOKEN}@host.example/z "
              "and bytes \ufffd\ufffd\n")


def _failing(monkeypatch, stdout=""):
    def run(cmd, *a, **kw):
        if cmd and cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 128, b"" if kw.get("binary") else stdout, BAD_STDERR)
        raise AssertionError(cmd)

    monkeypatch.setattr(procs, "run", run)


def test_stderr_credentials_are_stripped_from_every_git_error(monkeypatch, tmp_path):
    _failing(monkeypatch)
    g = Git(str(tmp_path))
    errors = []
    for call in (lambda: g.fetch(f"https://user:{SECRET}@argv.example/r"), lambda: g.out("status"),
                 lambda: g.zlist("ls-files", "-z"), lambda: g.remote_tip("origin", "main"),
                 lambda: g.fetch_default("origin"), lambda: g.tree_fingerprint(["."]),
                 lambda: g.changed("a", "b", ["."])):
        with pytest.raises(GitError) as exc:
            call()
        errors.append(str(exc.value))
    for text in errors:
        assert SECRET not in text and TOKEN not in text and "bob" not in text and "user:" not in text, text
    assert "https%3A%2F%2F***%40host.example" in errors[1] and f"ssh://***@host.example/z" in errors[1]
    assert errors[0].startswith("git fetch --quiet --prune https://***@argv.example/r:")  # argv echoed, cleaned


def test_non_utf8_credentials_in_stderr_are_stripped(monkeypatch, tmp_path):
    """procs decodes stderr with errors="replace": the bytes around the
    authority's @ still mark the user information."""
    raw = b"fatal: https://u:\xff\xfe" + SECRET.encode() + b"@h.example/x\n"
    stderr = raw.decode("utf-8", "replace")

    def run(cmd, *a, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", stderr)

    monkeypatch.setattr(procs, "run", run)
    with pytest.raises(GitError) as exc:
        Git(str(tmp_path)).out("status")
    assert SECRET not in str(exc.value) and "https://***@h.example/x" in str(exc.value)


def test_git_output_shown_as_text_is_cleaned(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "f").write_text("x")
    git(tmp_path, "add", "f")
    msg = f"fix: see https://user:{SECRET}@host.example/x\n\nbody https://{TOKEN}@host.example/y"
    git(tmp_path, "-c", f"user.name=me https://a:{SECRET}@n.example", "commit", "-q", "-m", msg)
    g = Git(str(tmp_path))
    head = g.rev("HEAD")
    shown = [g.subject("HEAD"), json.dumps(g.log("HEAD", bodies=1)), json.dumps(g.bodies([head]))]
    for text in shown:
        assert SECRET not in text and TOKEN not in text, text
    assert "https://***@host.example/x" in shown[0]


def test_failing_fetch_through_every_sink(settings, docker_for, checkout, monkeypatch, capsys):
    """procs.run returning credential-bearing stderr for fetch: snapshot,
    job log and record, notice, CLI output and the log callback."""
    real = procs.run

    def run(cmd, *a, **kw):
        if cmd[:1] == ["git"] and "fetch" in cmd:
            return subprocess.CompletedProcess(cmd, 128, "", BAD_STDERR)
        return real(cmd, *a, **kw)

    monkeypatch.setattr(procs, "run", run)
    store = Store(settings.data_dir)
    manager = jobs.JobManager(store)
    lines = []

    def fn(ctx):
        lines.append(ctx)
        snap = Ops(settings, store, ctx.log, docker=docker_for(), cancel=ctx.cancel).check(fetch=True)
        ctx.log("row: " + snap["repos"][0]["error"])
        raise ActionError(f"stop: {BAD_STDERR}")

    job = manager.submit("check", "t", "u", fn)
    deadline = time.time() + 30
    while manager.get(job.id).status not in jobs.FINISHED:
        assert time.time() < deadline
        time.sleep(0.05)
    snap = json.loads((settings.data_dir / "snapshot.json").read_text())
    texts = [(settings.data_dir / "snapshot.json").read_text(), (settings.data_dir / "jobs.json").read_text(),
             manager.read_log(job.id)[0], notify.format_message(snap["repos"], "")]
    cli.print_status(snap)
    texts.append(capsys.readouterr().out)
    assert "fetch failed" in snap["repos"][0]["error"]
    for text in texts:
        assert SECRET not in text and TOKEN not in text and "bob%3A" not in text, text


def test_configured_secrets_are_redacted_too(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTROLLERD_GITHUB_TOKEN", "plain-token-without-url-1234")
    monkeypatch.setenv("CONTROLLERD_DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/hooksecret99")
    Settings.from_env()

    def run(cmd, *a, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "fatal: token plain-token-without-url-1234 and "
                                           "https://discord.example/api/webhooks/1/hooksecret99\n")

    monkeypatch.setattr(procs, "run", run)
    with pytest.raises(GitError) as exc:
        Git(str(tmp_path)).out("status")
    text = str(exc.value)
    assert "plain-token-without-url-1234" not in text and "hooksecret99" not in text
    assert text.count(redact.SECRET_MASK) == 2


# -- legacy text already stored: cleaned when shown, never rewritten ------------------------

LEGACY = f"fetch failed: git fetch --quiet --prune origin: fatal: unable to access 'https://user:{SECRET}@h.example/x/'"


def _legacy_snapshot(settings, checkout):
    snap = {"checked_at": int(time.time()), "started_at": time.time(), "fetched": True, "skipped": [],
            "images": [], "images_error": "", "repos": [{
        **engine.RepoStatus("checkout", str(checkout), ["app"], state=engine.ERROR, branch="main",
                            default_branch="main", error=LEGACY).to_dict(),
        # As an older version saved it (to_dict cleans now).
        "error": LEGACY, "blockers": [LEGACY],
    }]}
    path = settings.data_dir / "snapshot.json"
    path.write_text(json.dumps(snap))
    return snap, path


def test_legacy_errors_are_cleaned_at_output(settings, checkout, capsys):
    from fastapi.testclient import TestClient

    from controllerd.auth import Users
    from controllerd.web import create_app

    snap, path = _legacy_snapshot(settings, checkout)
    store = Store(settings.data_dir)
    manager = jobs.JobManager(store)
    job = manager.submit("check", "legacy", "u", lambda ctx: None)
    while manager.get(job.id).status not in jobs.FINISHED:
        time.sleep(0.02)
    # A log line and a summary an older version wrote verbatim.
    log = settings.data_dir / "logs" / f"job-{job.id}.log"
    with open(log, "a") as fh:
        fh.write(f"12:00:00 {LEGACY}\n")
    raw = json.loads((settings.data_dir / "jobs.json").read_text())
    raw[-1]["summary"] = LEGACY
    (settings.data_dir / "jobs.json").write_text(json.dumps(raw))
    before = {p.name: p.read_bytes() for p in (path, log)}

    Users(Store(settings.data_dir)).set_password("zach", "a long enough password")
    app = create_app(settings, start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as client:
        page = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        client.post("/login", data={"username": "zach", "password": "a long enough password", "csrf": csrf})
        shown = [client.get("/").text, client.get("/partials/repos").text, client.get("/partials/jobs").text,
                 client.get(f"/api/jobs/{job.id}").text, client.get(f"/api/jobs/{job.id}/log").text]
        with client.stream("GET", f"/api/jobs/{job.id}/stream") as resp:
            streamed = ""
            for chunk in resp.iter_text():
                streamed += chunk
                if "== succeeded" in streamed and "fetch failed" in streamed:
                    break
        shown.append(streamed)
    shown.append(notify.format_message(snap["repos"], ""))
    cli.print_status(snap)
    shown.append(capsys.readouterr().out)
    for text in shown:
        assert SECRET not in text, text
    assert any("https://***@h.example" in t for t in shown[:2])  # (positive control: the row was shown)
    assert "https://***@h.example" in shown[3] and "https://***@h.example" in shown[4]
    # Nothing stored was rewritten (jobs.json: every console start rewrites
    # it, keeping what it holds).
    assert {p.name: p.read_bytes() for p in (path, log)} == before
    assert json.loads((settings.data_dir / "jobs.json").read_text())[-1]["summary"] == LEGACY


# -- redact itself --------------------------------------------------------------------------

@pytest.mark.parametrize("text, want", [
    ("https://user:pw@h/x", "https://***@h/x"),
    ("see https://tok@h:8/x and http://a:b@c/d.", "see https://***@h:8/x and http://***@c/d."),
    ("git+ssh://git@h/x", "git+ssh://***@h/x"),
    ("https://u:p@ss@h/x", "https://***@h/x"),  # a raw @ in the password: up to the last one
    ("https%3A%2F%2Fu%3Ap%40h%2Fx", "https%3A%2F%2F***%40h%2Fx"),
    ("https%3a%2f%2fu%3ap%40h", "https%3a%2f%2f***%40h"),
    ("https://user%40corp:p@h/x", "https://***@h/x"),
    ("https://h/x@y", "https://h/x@y"),  # @ in the path: not user information
    ("git@github.com:a/b.git", "git@github.com:a/b.git"),  # scp-like: no scheme, no password
    ("https://@h/x", "https://@h/x"),
    ("'https://u:p@h/x/': no", "'https://***@h/x/': no"),
    ("URL 'http://user:<redacted>@h:9/x.git' uses", "URL 'http://***@h:9/x.git' uses"),  # git's own form
    ("'https://u:p'q@h' x", "'https://***@h' x"),  # a quote in the password
    ("'https://h' and a@b", "'https://h' and a@b"),
    ("no url here", "no url here"),
])
def test_redact_strips_url_user_information(text, want):
    assert redact.clean(text) == want


def test_redact_known_secrets_one_pass():
    redact.remember("A", "abcdefgh-secret", "abcdefgh-secret-longer", "short", "", "  ", None)
    assert redact.clean("x abcdefgh-secret-longer y abcdefgh-secret z") == "x <redacted> y <redacted> z"
    # Review round 3: a short value is redacted too (it used to stay: under
    # 8 characters a value was ignored, so a short key leaked); an empty or
    # blank one registers nothing.
    assert redact.clean("short stays") == "<redacted> stays"
    assert redact.clean("  a b ") == "  a b "
    redact.remember("B", "p@ss/w rd:1234")
    assert redact.clean("v=p%40ss%2Fw%20rd%3A1234") == "v=<redacted>"


def test_settings_secrets_are_remembered(monkeypatch):
    monkeypatch.setenv("CONTROLLERD_AI_API_KEY", "sk-test-0123456789")
    Settings.from_env()
    assert redact.clean("key sk-test-0123456789") == "key <redacted>"


# -- safe.directory --------------------------------------------------------------------------

@pytest.mark.parametrize("entries, problem", [
    ([1], "must be a string"),
    ([""], "is empty"),
    (["*"], "would trust every directory"),
    (["/"], "would trust every directory"),
    (["/*"], "would trust every directory"),
    (["relative/path"], "must be an absolute path"),
    (["~/repo"], "must be an absolute path"),
    (["/opt/a*"], "wildcard"),
    (["/opt/*/x"], "wildcard"),
    (["/opt/a/"], "canonical"),
    (["/opt//a"], "canonical"),
    (["/opt/./a"], "canonical"),
    (["/opt/../etc"], "canonical"),
    (["/opt/a/../*"], "canonical"),
    (["/opt/a\nb"], "control character"),
    (["/opt/a\x7f"], "control character"),
    (["/opt/a", "/opt/a"], "duplicates an earlier entry"),
])
def test_safe_directories_refused(entries, problem):
    with pytest.raises(ConfigError) as exc:
        config.parse_git_safe_directories(entries)
    text = str(exc.value)
    index = len(entries) - 1
    assert f"CONTROLLERD_GIT_SAFE_DIRECTORIES[{index}]" in text and problem in text
    bad = entries[index]
    if isinstance(bad, str) and bad not in ("", "*", "/", "/*"):  # (the message names those three as the rule)
        assert bad not in text


def test_safe_directories_accepted_and_read_from_the_env_file(monkeypatch, tmp_path):
    assert config.parse_git_safe_directories(["/opt/a", "/opt/a/*", "/srv/x y"]) == ("/opt/a", "/opt/a/*", "/srv/x y")
    env_file = tmp_path / "app.env"
    env_file.write_text("CONTROLLERD_GIT_SAFE_DIRECTORIES='[\"/opt/qapp\"]'\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env_file))
    s = Settings.from_env()
    assert s.git_safe_directories == ("/opt/qapp",)
    assert overlay_of(gitpolicy.git_env())[-2:] == [("safe.directory", ""), ("safe.directory", "/opt/qapp")]
    monkeypatch.setenv("CONTROLLERD_GIT_SAFE_DIRECTORIES", '["/opt/a", "/opt/../b"]')
    with pytest.raises(ConfigError, match=r"CONTROLLERD_GIT_SAFE_DIRECTORIES\[1\]"):
        Settings.from_env()
    monkeypatch.setenv("CONTROLLERD_GIT_SAFE_DIRECTORIES", "[]")
    assert Settings.from_env().git_safe_directories == ()
    with pytest.raises(ConfigError):
        Settings(**{**s.__dict__, "git_safe_directories": ("*",)})


def test_the_setting_is_a_controllerd_name_and_helper_parity_ignores_both():
    assert {"CONTROLLERD_GIT_SAFE_DIRECTORIES", "CONTROLLERD_GITHUB_SSH_REWRITE"} <= config.CONTROLLERD_NAMES
    # Passed to the helper by name (ops._helper_env_names), not as private settings.
    from controllerd import helperenv

    assert "CONTROLLERD_GIT_SAFE_DIRECTORIES" not in helperenv.SETTING_NAMES


@pytest.mark.parametrize("output, ok", [
    ("git version 2.46.0\n", True),
    ("git version 2.47.3\n", True),
    ("git version 3.0.0\n", True),
    ("git version 2.45.2\n", False),
    ("git version 2.43.0\n", False),
    ("git version 2.46\n", True),
    ("git version 2.45.1.windows.1\n", False),
    ("git version 2.50.0 (Apple Git-155)\n", True),
    ("something else\n", None),  # (unreadable: too old for any git command, MIN_GIT)
    ("", None),
])
def test_prefix_entries_need_git_2_46(settings, monkeypatch, output, ok):
    gitpolicy.reset()  # (conftest knows the real git's version: asked again here)
    calls = []

    def run(cmd, *a, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, output, "")

    monkeypatch.setattr(procs, "run", run)
    with_safe(settings, "/opt/exact", "/opt/all/*")
    for _ in range(3):
        if ok:
            assert overlay_of(gitpolicy.git_env())[-1] == ("safe.directory", "/opt/all/*")
        elif ok is None:
            with pytest.raises(gitpolicy.GitTooOld, match="needs git 2.37 or later"):
                gitpolicy.git_env()
        else:
            with pytest.raises(GitPolicyError) as exc:
                gitpolicy.git_env()
            text = str(exc.value)
            assert "CONTROLLERD_GIT_SAFE_DIRECTORIES[1]" in text and "2.46" in text and "/opt/all" not in text
    assert calls == [["git", "version"]]  # once per process


def test_exact_entries_need_no_prefix_trust_git(settings, monkeypatch):
    # (Every git command needs MIN_GIT, 2.37; only a /* entry needs 2.46.)
    monkeypatch.setattr(gitpolicy, "git_version", lambda **kw: (2, 37, 0))
    with_safe(settings, "/opt/exact")
    assert overlay_of(gitpolicy.git_env())[-1] == ("safe.directory", "/opt/exact")


def test_the_version_check_uses_real_git():
    gitpolicy.reset()
    assert gitpolicy.git_version() == gitpolicy.parse_version(
        subprocess.run(["git", "version"], capture_output=True, text=True).stdout)


def test_a_prefix_entry_refuses_every_git_command_on_an_old_git(settings, docker_for, monkeypatch, tmp_path):
    monkeypatch.setattr(gitpolicy, "git_version", lambda **kw: (2, 43, 0))
    with_safe(settings, str(tmp_path) + "/*")
    git(tmp_path, "init", "-q")
    with pytest.raises(GitPolicyError, match=r"CONTROLLERD_GIT_SAFE_DIRECTORIES\[0\].*2\.46"):
        Git.toplevel(str(tmp_path))
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    with pytest.raises(GitPolicyError):
        ops.check(fetch=False)


# -- ownership --------------------------------------------------------------------------------

@pytest.fixture
def foreign(monkeypatch):
    """Git sees every checkout as another user's (git's own test switch)."""
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")


def test_ownership_refusal_is_its_own_kind(settings, tmp_path, foreign):
    repo = Path(os.path.realpath(tmp_path)) / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    with pytest.raises(NotACheckout) as exc:
        Git.toplevel(str(repo))
    assert exc.value.kind == gitrepo.OWNERSHIP and exc.value.path == str(repo)
    text = str(exc.value)
    assert "owned by another user" in text and "CONTROLLERD_GIT_SAFE_DIRECTORIES" in text
    assert "not a git" not in text and "safe.directory" not in text
    # Any command: a GitError of the same kind, never git's own hint.
    with pytest.raises(NotACheckout) as exc:
        Git(str(repo)).out("status")
    assert exc.value.kind == gitrepo.OWNERSHIP
    # Listed exactly: accepted.
    with_safe(settings, str(repo))
    assert Git.toplevel(str(repo)) == str(repo)
    with_safe(settings, str(tmp_path / "other"))
    with pytest.raises(NotACheckout):
        Git.toplevel(str(repo))


def test_trust_from_global_config_is_reset(settings, tmp_path, foreign):
    """safe.directory=* in the global (or system) config, as the old image
    had: controllerd's reset drops it; only its own setting counts."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    with open(os.environ["GIT_CONFIG_GLOBAL"], "a") as fh:
        fh.write("[safe]\n\tdirectory = *\n")
    assert subprocess.run(["git", "-C", str(repo), "status"], capture_output=True).returncode == 0  # git alone trusts it
    with pytest.raises(NotACheckout):
        Git.toplevel(str(repo))


def test_discovery_tells_missing_not_git_and_ownership_apart(settings, tmp_path, monkeypatch):
    root = settings.repo_root
    owned = root / "owned"
    plain = root / "plain"
    owned.mkdir(parents=True)
    plain.mkdir()
    git(owned, "init", "-q")
    docker = FakeDocker({
        "gone": {"context": str(root / "gone"), "dockerfile": "Dockerfile"},
        "plain": {"context": str(plain), "dockerfile": "Dockerfile"},
        "owned": {"context": str(owned), "dockerfile": "Dockerfile"},
    })
    # A ceiling: git must not find a repository above the root.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    repos, skipped = engine.discover(docker, str(root))
    reasons = {s.service: s.reason for s in skipped}
    assert repos == []
    assert reasons["gone"] == "build context doesn't exist"
    assert reasons["plain"] == "build context is not a git checkout"
    assert reasons["owned"].startswith(f"git checkout {owned} is owned by another user")
    assert "CONTROLLERD_GIT_SAFE_DIRECTORIES" in reasons["owned"]
    with_safe(settings, str(owned))
    repos, skipped = engine.discover(docker, str(root))
    assert [r.path for r in repos] == [str(owned)] and {s.service for s in skipped} == {"gone", "plain"}


def test_an_unreadable_context_is_its_own_kind(tmp_path, monkeypatch):
    real = os.stat

    def stat(path, *a, **kw):
        if str(path) == str(tmp_path / "locked"):
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **kw)

    monkeypatch.setattr(gitrepo.os, "stat", stat)
    with pytest.raises(NotACheckout) as exc:
        Git.toplevel(str(tmp_path / "locked"))
    assert exc.value.kind == gitrepo.INACCESSIBLE and "permission denied" in str(exc.value)


def test_actions_say_ownership(settings, docker_for, upstream, checkout, monkeypatch):
    upstream.push("app/a", "a")
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    repo = ops.find(str(checkout))
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    with pytest.raises((ActionError, GitError)) as exc:
        ops.update(repo)
    text = str(exc.value)
    assert "owned by another user" in text and "CONTROLLERD_GIT_SAFE_DIRECTORIES" in text, text
    st = ops.status(repo, fetch=True)
    assert st.state == engine.ERROR and "owned by another user" in st.error


def test_a_dependency_in_a_refused_checkout_says_why(settings, upstream, checkout, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    docker = FakeDocker({
        "app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
        "dep": {"context": str(other / "gone"), "dockerfile": "Dockerfile"},
    }, running={"app": "app_c"}, deps={"app": ["dep"]})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(ActionError, match=r"dep \(.*gone doesn't exist\)"):
        ops.build(ops.find(str(checkout)), ["app"])


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root to give a checkout another owner")
def test_a_checkout_owned_by_another_uid(settings, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for dirpath, dirnames, filenames in os.walk(repo):
        for name in [dirpath, *[os.path.join(dirpath, n) for n in dirnames + filenames]]:
            os.lchown(name, 4242, 4242)
    with pytest.raises(NotACheckout) as exc:
        Git.toplevel(str(repo))
    assert exc.value.kind == gitrepo.OWNERSHIP
    with_safe(settings, str(repo))
    assert Git.toplevel(str(repo)) == str(repo)
    if gitpolicy.git_version() and gitpolicy.git_version()[:2] >= gitpolicy.PREFIX_TRUST_GIT:
        with_safe(settings, str(tmp_path) + "/*")
        assert Git.toplevel(str(repo)) == str(repo)


# -- the image ----------------------------------------------------------------------------------

def test_the_image_git_config_trusts_and_rewrites_nothing():
    text = (ROOT / "docker" / "gitconfig").read_text()
    active = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    assert active == ["[init]", "defaultBranch = main"]
    assert "COPY docker/gitconfig /etc/gitconfig" in (ROOT / "Dockerfile").read_text()
