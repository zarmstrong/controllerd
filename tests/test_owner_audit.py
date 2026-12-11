"""tools/owner-audit.py, run as a real subprocess against a temporary deployment:
temp data dir, temp git repos and the fake `docker` (tests/fakes/fake_docker.py).
Whatever happens (success, a crashing revision, a busy lock, cancellation, a
refused repo), the data dir, the compose dir and the repos (.git included)
keep their bytes, modes, inodes and times."""

import fcntl
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import Upstream, commit, git

REPO = Path(__file__).resolve().parents[1]
AUDIT = REPO / "tools" / "owner-audit.py"
sys.path.insert(0, str(REPO / "tests" / "fakes"))
import fake_docker  # noqa: E402

SECRET = "ghp_" + "abcdefghij0123456789"


def tree_state(*roots):
    """path -> (mode, inode, size, mtime, ctime, content hash / link target) of
    every entry under roots, directories included."""
    out = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            for p in [dirpath] + [os.path.join(dirpath, n) for n in dirnames + filenames]:
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode):
                    extra = hashlib.sha256(Path(p).read_bytes()).hexdigest()
                elif stat.S_ISLNK(st.st_mode):
                    extra = os.readlink(p)
                else:
                    extra = ""
                out[p] = (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, extra)
    return out


def owner_env(**extra):
    """The environment an owner runs the audit with: the test's, minus
    GIT_CONFIG_GLOBAL (the audit refuses it; $HOME/.gitconfig is the same
    file, conftest's) and keeping GIT_CONFIG_NOSYSTEM=1 (passed through, so no
    /etc/gitconfig reaches the test)."""
    env = dict(os.environ, **extra)
    env.pop("GIT_CONFIG_GLOBAL", None)
    assert Path(env["HOME"], ".gitconfig").is_file() and env["GIT_CONFIG_NOSYSTEM"] == "1"
    return env


def copy_src(dest: Path) -> Path:
    shutil.copytree(REPO / "src", dest / "src", ignore=shutil.ignore_patterns("__pycache__"))
    return dest


class Deployment:
    def __init__(self, tmp: Path, monkeypatch):
        self.tmp = tmp
        root = tmp / "deploy"
        self.opt = root / "opt"
        self.data = root / "data"
        self.compose = root / "compose"
        self.opt.mkdir(parents=True)
        self.up = Upstream(tmp / "up")
        self.checkout = self.up.clone(self.opt / "stack")
        (self.checkout / "app" / "notes.txt").write_text("untracked\n")  # an untracked input
        head = git(self.checkout, "rev-parse", "HEAD")
        self.data.mkdir(mode=0o700)
        (self.data / "logs").mkdir()
        (self.data / "logs" / "job-1.log").write_text("log\n")
        (self.data / "run.lock").touch(mode=0o600)
        (self.data / "session.key").write_text("k" * 64 + "\n")
        (self.data / "users.json").write_text('{"users": {}}')
        (self.data / "state.json").write_text(json.dumps({"built": {"app": {
            "repo": str(self.checkout), "sha": head, "at": 1, "assumed": False, "tree": "",
            "image": "sha256:aaa", "config": "0" * 16, "modes": "0" * 32}}}, indent=2, sort_keys=True))
        self.compose.mkdir()
        (self.compose / "docker-compose.yml").write_text("services: {}\n")
        (self.compose / ".env").write_text("SECRET_TOKEN=" + SECRET + "\n")
        self.fake = tmp / "fake"
        self.fake.mkdir()
        self.write_fake()
        self.log = tmp / "docker.log"
        fake_docker.install(str(tmp / "fakebin"))
        monkeypatch.setenv("PATH", f"{tmp / 'fakebin'}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_DOCKER_DIR", str(self.fake))
        monkeypatch.setenv("FAKE_DOCKER_LOG", str(self.log))
        monkeypatch.setenv("FAKE_DOCKER_PIDS", str(tmp / "docker.pids"))
        self.inc = copy_src(tmp / "incumbent")
        self.cand = copy_src(tmp / "candidate")
        self.out = tmp / "report.json"

    def write_fake(self, extra_services=None, extra_env=""):
        """extra_services: name -> compose service (each runs, image sha256:<name>)."""
        co = self.checkout
        config = {"name": "stack", "services": {
            "app": {"build": {"context": f"{co}/app", "dockerfile": "Dockerfile"}},
            "web": {"build": {"context": f"{co}/web", "dockerfile": "Dockerfile"},
                    "labels": {"controllerd.source": "https://bob:hunter2@example.com/web"}},
            "db": {"image": "postgres:16"},
            **(extra_services or {}),
        }}
        (self.fake / "config.json").write_text(json.dumps(config))
        (self.fake / "environment.txt").write_text(f"PLAIN=value\nSECRET_TOKEN={SECRET}\n{extra_env}")
        names = ["app", "web", "db", *(extra_services or {})]
        ps = [{"Service": s, "Name": f"{s}_c", "State": "running", "Labels": "com.docker.compose.oneoff=False"}
              for s in names]
        (self.fake / "ps.json").write_text("\n".join(json.dumps(r) for r in ps))
        images = {"app": "sha256:aaa", "web": "sha256:bbb", "db": "sha256:ccc",
                  **{s: f"sha256:{s}" for s in extra_services or {}}}
        (self.fake / "inspect.json").write_text(json.dumps(
            [{"Name": f"/{s}_c", "Id": f"id-{s}", "Image": i} for s, i in images.items()]))
        (self.fake / "images.json").write_text(json.dumps(
            [{"Id": i, "Created": "2026-01-01T00:00:00.123456789Z"} for i in images.values()]))

    def state(self):
        return tree_state(self.data, self.compose, self.opt)

    def argv(self, *extra, data_dir=True, out=True):
        return [sys.executable, str(AUDIT), "--incumbent", str(self.inc), "--candidate", str(self.cand),
                *(["--data-dir", str(self.data)] if data_dir else []), "--compose-dir", str(self.compose),
                "--repo-root", str(self.opt), *(["--out", str(self.out)] if out else []), *extra]

    def run(self, *extra, env=None, timeout=180, cwd=None, **kw):
        return subprocess.run(self.argv(*extra, **kw), capture_output=True, text=True, timeout=timeout,
                              env=owner_env() if env is None else env, cwd=cwd or self.tmp)

    def report(self):
        return json.loads(self.out.read_text())

    def blocked_report(self, res, out=None):
        """A blocked audit's report: on stdout, --out never written."""
        out = self.out if out is None else out
        assert res.returncode == 2, res.stderr
        assert not out.exists(), "a blocked audit wrote --out"
        assert "was not written because the audit is blocked" in res.stderr, res.stderr
        report = json.loads(res.stdout)
        assert report["status"] == "blocked"
        return report

    def lock_free(self) -> bool:
        with open(self.data / "run.lock") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    return Deployment(tmp_path, monkeypatch)


def test_identical_revisions_exit_0_and_write_nothing(deploy):
    # A tracked file whose stat no longer matches the index: git status would
    # refresh (rewrite) the index without GIT_OPTIONAL_LOCKS=0.
    os.utime(deploy.checkout / "app" / "Dockerfile", (time.time() - 5000, time.time() - 5000))
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 0, res.stderr
    assert deploy.state() == before
    report = deploy.report()
    assert report["status"] == "identical" and report["diff"] == {"added": {}, "removed": {}, "changed": {}}
    inc = report["incumbent"]
    assert inc["meta"]["controllerd_version"] == report["candidate"]["meta"]["controllerd_version"]
    computed = inc["computed"]
    assert set(computed["repos"]) == {str(deploy.checkout)}
    assert computed["repos"][str(deploy.checkout)]["services"] == ["app", "web"]
    assert computed["compose_environment"] == {"PLAIN": "<redacted>", "SECRET_TOKEN": "<redacted>"}
    assert report["versions"]["docker"].startswith("Docker version 0.0.0-fake")
    text = deploy.out.read_text()
    assert SECRET not in text and "hunter2" not in text and "<redacted>@example.com" in text
    # Only read-only docker commands ran.
    calls = [json.loads(line)["argv"] for line in deploy.log.read_text().splitlines()]
    assert {tuple(c[:4]) for c in calls if c[0] == "compose"} == {("compose", "--profile", "*", "config"),
                                                                  ("compose", "--profile", "*", "ps"),
                                                                  ("compose", "version", "--short")}
    assert deploy.lock_free()


def test_the_audit_never_adopts_the_target(deploy):
    """Stage 3c: this deployment's data is what the first locked check or
    action adopts automatically (a build record from before bindings,
    inherit mode, CONTROLLERD_COMPOSE_FILES unset); the audit, which only
    reads, never does: no target-binding.json, no instance.json, nothing
    else written, and it never even asks for the daemon's ID."""
    assert json.loads((deploy.data / "state.json").read_text())["built"]
    assert os.environ.get("CONTROLLERD_COMPOSE_ENV_MODE") == "inherit"
    assert "CONTROLLERD_COMPOSE_FILES" not in os.environ
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 0, res.stderr
    assert deploy.state() == before
    assert not (deploy.data / "target-binding.json").exists() and not (deploy.data / "instance.json").exists()
    calls = [json.loads(line)["argv"] for line in deploy.log.read_text().splitlines()]
    assert not [c for c in calls if c[:1] == ["info"]]


def test_changed_hash_function_shows_in_diff(deploy):
    path = deploy.cand / "src" / "controllerd" / "dockerctl.py"
    text = path.read_text()
    old = 'entry["config_hash"] = hashlib.sha256(json.dumps(shaping, sort_keys=True).encode()).hexdigest()[:16]'
    assert old in text
    path.write_text(text.replace(old, old.replace("[:16]", "[:12]")))
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 1, res.stderr
    assert deploy.state() == before
    changed = deploy.report()["diff"]["changed"]
    assert "/compose_services/app/config_hash" in changed
    assert len(changed["/compose_services/app/config_hash"]["candidate"]) == 12


def test_crashing_revision_fails_without_writes(deploy):
    path = deploy.cand / "src" / "controllerd" / "dockerctl.py"
    path.write_text(path.read_text().replace(
        "    def running(self) -> Dict[str, List[str]]:\n",
        "    def running(self) -> Dict[str, List[str]]:\n        raise RuntimeError('candidate boom')\n"))
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 4
    assert "candidate boom" in res.stderr
    assert deploy.state() == before
    assert not deploy.out.exists()
    assert deploy.lock_free()


def test_busy_lock_refuses(deploy):
    before = deploy.state()
    with open(deploy.data / "run.lock") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # another controllerd run
        res = deploy.run("--lock-wait", "0.3")
    assert res.returncode == 3
    assert "busy" in res.stderr
    assert deploy.state() == before
    assert not deploy.log.exists() or "ps" not in deploy.log.read_text()  # no revision ran


def test_missing_lock_refuses_without_creating_it(deploy):
    (deploy.data / "run.lock").unlink()
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 3
    assert "run lock missing" in res.stderr
    assert not (deploy.data / "run.lock").exists()
    assert deploy.state() == before


def test_bad_arguments_refuse(deploy, tmp_path):
    res = subprocess.run([sys.executable, str(AUDIT), "--incumbent", str(tmp_path)], capture_output=True, text=True)
    assert res.returncode == 3
    res = deploy.run("--out", str(deploy.data / "report.json"))
    assert res.returncode == 3 and "is inside the deployment" in res.stderr
    assert not (deploy.data / "report.json").exists()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_cancel_releases_lock_without_writes(deploy, monkeypatch, sig):
    monkeypatch.setenv("FAKE_DOCKER_SLEEP", "ps:60")
    before = deploy.state()
    proc = subprocess.Popen(deploy.argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env=owner_env(), cwd=deploy.tmp)
    try:
        deadline = time.monotonic() + 60
        while not (deploy.log.exists() and '"ps"' in deploy.log.read_text()):
            assert proc.poll() is None, proc.communicate()
            assert time.monotonic() < deadline, "the audit never reached `compose ps`"
            time.sleep(0.05)
        assert not deploy.lock_free()  # held during the audit
        proc.send_signal(sig)
        _, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 128 + sig, err
    assert "cancelled" in err
    assert deploy.lock_free()
    assert deploy.state() == before
    assert not deploy.out.exists()
    for pid in (deploy.tmp / "docker.pids").read_text().split():
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            continue
        assert state == "Z", f"fake docker {pid} still running after cancel"


def _sentinel_script(path: Path, sentinel: Path, body: str = "") -> Path:
    path.write_text(f"#!/bin/sh\ntouch '{sentinel}'\n{body}")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("kind", ["filter", "fsmonitor", "hooksPath"])
def test_repo_with_executable_git_config_is_skipped(deploy, kind):
    co, sentinel = deploy.checkout, deploy.tmp / "SENTINEL"
    script = _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n" if kind == "filter" else "exit 1\n")
    if kind == "filter":
        (co / ".gitattributes").write_text("* filter=sentinel\n")
        git(co, "add", ".gitattributes")
        git(co, "commit", "-q", "-m", "attributes")
        git(co, "config", "filter.sentinel.clean", str(script))
        git(co, "config", "filter.sentinel.smudge", str(script))
    elif kind == "fsmonitor":
        git(co, "config", "core.fsmonitor", str(script))
    else:
        hooks = deploy.tmp / "hooks"
        hooks.mkdir()
        for name in ("post-checkout", "post-merge", "pre-commit", "reference-transaction", "post-index-change"):
            _sentinel_script(hooks / name, sentinel)
        git(co, "config", "core.hooksPath", str(hooks))
    os.utime(co / "app" / "Dockerfile", (time.time() - 5000, time.time() - 5000))  # stat-dirty
    before = deploy.state()
    res = deploy.run()
    assert not sentinel.exists(), f"{kind} program ran"
    assert res.returncode == 2, res.stderr
    assert "BLOCKED" in res.stderr
    assert deploy.state() == before
    report = deploy.blocked_report(res)
    for role in ("incumbent", "candidate"):
        assert str(co) in report["blocked"][role]
        assert str(co) not in report[role]["computed"]["repos"]


@pytest.mark.parametrize("mechanism", ["count", "parameters"])
@pytest.mark.parametrize("key", ["filter.sentinel.clean", "core.fsmonitor", "core.hooksPath",
                                 "remote.origin.promisor"])
def test_process_git_config_refuses_the_audit_up_front(deploy, key, mechanism):
    """Finding 4 (round 3: any inherited process config refuses, exit 3):
    guarded keys in either mechanism refuse the whole audit before anything
    runs, and the message names the variables, never their values."""
    co, sentinel = deploy.checkout, deploy.tmp / "SENTINEL"
    script = _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n" if "filter" in key else "exit 1\n")
    (co / ".gitattributes").write_text("* filter=sentinel\n")  # untracked, still read by git
    os.utime(co / "app" / "Dockerfile", (time.time() - 5000, time.time() - 5000))
    before = deploy.state()
    value = "true" if "promisor" in key else str(script)
    if mechanism == "count":
        env = owner_env(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=key, GIT_CONFIG_VALUE_0=value)
    else:
        env = owner_env(GIT_CONFIG_PARAMETERS=f"'{key}'='{value}'")
    res = deploy.run(env=env)
    assert not sentinel.exists(), f"{key} program ran"
    assert res.returncode == 3, res.stderr
    assert "refused" in res.stderr and "process git config" in res.stderr
    assert ("GIT_CONFIG_COUNT" if mechanism == "count" else "GIT_CONFIG_PARAMETERS") in res.stderr
    assert key.lower() not in res.stderr.lower() and value not in res.stderr  # names only
    assert deploy.state() == before
    assert not deploy.out.exists()
    assert not deploy.log.exists()  # nothing ran: no revision, no docker


def test_unreadable_process_git_config_refuses(deploy):
    before = deploy.state()
    res = deploy.run(env=owner_env(GIT_CONFIG_COUNT="abc"))
    assert res.returncode == 3 and "process git config" in res.stderr, res.stderr
    assert deploy.state() == before and not deploy.out.exists()


def test_redaction_and_diff_helpers():
    mod = load_audit()
    assert mod.redact_text("https://user:pw@github.com/x") == "https://<redacted>@github.com/x"
    assert mod.redact_text("https://discord.com/api/webhooks/123/abc") == "https://discord.com/api/webhooks/<redacted>"
    assert mod.redact_text("t=gho_abc github_pat_11_x ghp_y") == "t=<redacted-token> <redacted-token> <redacted-token>"
    assert mod.redact({"https://a:b@h": ["ghp_z"]}) == {"https://<redacted>@h": ["<redacted-token>"]}
    d = mod.diff({"a": {"x/y": 1, "k": []}, "b": 2}, {"a": {"x/y": 3, "k": [1]}, "c": 4})
    assert d == {"added": {"/a/k/0": 1, "/c": 4}, "removed": {"/a/k": [], "/b": 2},
                 "changed": {"/a/x~1y": {"incumbent": 1, "candidate": 3}}}


# -- helpers for in-process tests of the tools -------------------------------------------

TOOLS = REPO / "tools"


def load_audit():
    """A fresh copy of tools/owner-audit.py (its secrets and signal state start empty)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("owner_audit", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    _exec_without_bytecode(spec, mod)
    return mod


def load_child():
    import importlib.util

    spec = importlib.util.spec_from_file_location("owner_audit_child_t", TOOLS / "owner_audit_child.py")
    mod = importlib.util.module_from_spec(spec)
    _exec_without_bytecode(spec, mod)
    return mod


def _exec_without_bytecode(spec, mod) -> None:
    """Load a tool without a tools/__pycache__ in the checkout, and leave this
    process's bytecode setting as it was (owner-audit.py sets it for its own)."""
    saved = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = saved


def _old(path: Path):
    os.utime(path, (time.time() - 5000, time.time() - 5000))  # stat-dirty: status re-hashes it


# -- finding 1: submodules, recursively ------------------------------------------------------

FILE_PROTO = ("-c", "protocol.file.allow=always")


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    commit(path, "README", "readme\n", "init")
    return path


def _add_submodule(repo: Path, source: Path, rel: str) -> None:
    git(repo, *FILE_PROTO, "submodule", "add", "-q", str(source), rel)
    git(repo, "commit", "-q", "-m", f"add {rel}")


def _arm_filter(repo: Path, script: Path) -> None:
    (repo / ".gitattributes").write_text("* filter=sentinel\n")  # untracked, still read by git
    git(repo, "config", "filter.sentinel.clean", str(script))
    git(repo, "config", "filter.sentinel.smudge", str(script))
    _old(repo / "README")


def _nested(deploy) -> Path:
    """checkout/sub (a submodule) / g (its submodule): returns the grandchild."""
    grand = _repo(deploy.tmp / "src-grand")
    child = _repo(deploy.tmp / "src-child")
    _add_submodule(child, grand, "g")
    _add_submodule(deploy.checkout, child, "sub")
    git(deploy.checkout, *FILE_PROTO, "submodule", "update", "-q", "--init", "--recursive")
    return deploy.checkout / "sub" / "g"


def _assert_blocked_without_sentinel(deploy, before, sentinel, path, env=None):
    res = deploy.run(env=env)
    assert not sentinel.exists(), "a submodule's filter ran"
    assert res.returncode == 2, res.stderr
    assert deploy.state() == before
    report = deploy.blocked_report(res)
    for role in ("incumbent", "candidate"):
        reason = report["blocked"][role][str(deploy.checkout)]
        assert str(path) in reason and "filter.sentinel" in reason
        assert str(deploy.checkout) not in report[role]["computed"]["repos"]


def test_nested_submodule_filter_blocks(deploy):
    sentinel = deploy.tmp / "SENTINEL"
    grand = _nested(deploy)
    _arm_filter(grand, _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n"))
    before = deploy.state()
    _assert_blocked_without_sentinel(deploy, before, sentinel, grand)


def test_gitlink_without_gitmodules_entry_blocks(deploy):
    sentinel = deploy.tmp / "SENTINEL"
    child = _repo(deploy.tmp / "src-child")
    _add_submodule(deploy.checkout, child, "sub")
    git(deploy.checkout, "rm", "-q", ".gitmodules")
    git(deploy.checkout, "commit", "-q", "-m", "drop .gitmodules (the gitlink stays)")
    assert "160000" in git(deploy.checkout, "ls-files", "-s", "sub")
    sub = deploy.checkout / "sub"
    _arm_filter(sub, _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n"))
    before = deploy.state()
    _assert_blocked_without_sentinel(deploy, before, sentinel, sub)


def test_submodule_depth_limit_blocks(deploy):
    child_mod = load_child()
    grand = _nested(deploy)
    reasons, dirs = child_mod.check_repo(str(deploy.checkout), max_depth=1)
    assert reasons == [f"{grand}: submodules nested more than 1 levels deep"]
    reasons, dirs = child_mod.check_repo(str(deploy.checkout), max_depth=2)
    assert reasons == [] and os.path.realpath(deploy.checkout / ".git") in dirs
    assert child_mod.MAX_DEPTH == 10


def test_unreadable_submodule_directory_blocks(deploy, monkeypatch):
    child_mod = load_child()
    child = _repo(deploy.tmp / "src-child")
    _add_submodule(deploy.checkout, child, "sub")
    sub = str(deploy.checkout / "sub")
    real = os.listdir

    def listdir(path):
        if os.path.realpath(path) == os.path.realpath(sub):
            raise PermissionError(13, "Permission denied", path)
        return real(path)

    monkeypatch.setattr(child_mod, "_listdir", listdir)
    reasons, _ = child_mod.check_repo(str(deploy.checkout))
    assert len(reasons) == 1 and reasons[0].startswith(f"{sub}: can't read the submodule's directory")


# -- finding 2: partial clones ------------------------------------------------------------------

# The test's own clone and fetch run no automatic maintenance: newer git runs
# `git maintenance run --auto` detached after a fetch, which takes
# objects/maintenance.lock (and may gc) after the snapshot below, moving
# objects/'s mtime as if the audit had written there (a CI flake).
NO_MAINTENANCE = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")


def make_partial_clone(deploy):
    """A blob-filtered clone of the upstream under deploy.opt, fetched once
    after upstream gained a .gitmodules whose blob it lacks."""
    bare = deploy.up.bare
    git(bare, "config", "uploadpack.allowFilter", "true")
    deploy.up.push("app/old.txt", "an old blob\n")
    deploy.up.push("app/old.txt", "a newer blob\n")  # the filtered clone lacks the old one
    pc = deploy.opt / "partial"
    subprocess.run(["git", *NO_MAINTENANCE, "clone", "-q", "--filter=blob:none", f"file://{bare}", str(pc)],
                   check=True, capture_output=True)
    # Upstream gains a .gitmodules; the filtered fetch leaves its blob out, and
    # inspection asks `git cat-file -e origin/main:.gitmodules` (a lazy fetch).
    deploy.up.push(".gitmodules", "# no submodules yet\n")
    git(pc, *NO_MAINTENANCE, "fetch", "-q", "origin")
    return pc


@pytest.mark.parametrize("detected_by", ["config", "promisor-pack"])
def test_partial_clone_blocks_without_fetching(deploy, detected_by):
    pc = make_partial_clone(deploy)
    if detected_by == "promisor-pack":
        for key in ("remote.origin.promisor", "remote.origin.partialclonefilter", "extensions.partialclone"):
            subprocess.run(["git", "-C", str(pc), "config", "--unset", key], capture_output=True)
        assert subprocess.run(["git", "-C", str(pc), "config", "--get-regexp", "promisor|partialclone"],
                              capture_output=True).returncode == 1
    packs = os.listdir(pc / ".git" / "objects" / "pack")
    assert any(p.endswith(".promisor") for p in packs)
    _old(pc / "app" / "Dockerfile")
    deploy.write_fake({"pc": {"build": {"context": f"{pc}/app", "dockerfile": "Dockerfile"}}})
    objects = tree_state(pc / ".git" / "objects")
    before = deploy.state()
    res = deploy.run()
    assert tree_state(pc / ".git" / "objects") == objects, "the audit fetched objects into the partial clone"
    assert res.returncode == 2, res.stderr
    assert deploy.state() == before
    reason = deploy.blocked_report(res)["blocked"]["incumbent"][str(pc)]
    assert ("promisor" in reason) if detected_by == "config" else ("partial clone" in reason), reason


def test_promisor_false_is_not_a_partial_clone(deploy):
    child_mod = load_child()
    git(deploy.checkout, "config", "remote.origin.promisor", "false")
    assert child_mod.check_repo(str(deploy.checkout))[0] == []
    git(deploy.checkout, "config", "remote.origin.promisor", "true")
    assert "remote.origin.promisor=true" in child_mod.check_repo(str(deploy.checkout))[0][0]


# -- finding 3: git tracing ---------------------------------------------------------------------

def test_git_tracing_writes_nothing(deploy):
    co = deploy.checkout
    targets = {
        "env-event": deploy.data / "trace-env.json", "env-plain": deploy.data / "trace.txt",
        "env-trace2": co / "trace2.txt", "env-perf": deploy.data / "trace-perf.txt",
        "global-event": deploy.data / "trace-global.json", "global-normal": co / "trace-global.txt",
        "global-perf": deploy.data / "trace-global-perf.txt", "local-event": co / "trace-local.json",
    }
    git(co, "config", "trace2.eventTarget", str(targets["local-event"]))
    _old(co / "app" / "Dockerfile")
    # The owner's global config (after the test's own git commands).
    glob = Path(os.environ["HOME"]) / ".gitconfig"
    glob.write_text(glob.read_text() + f"[trace2]\n\teventTarget = {targets['global-event']}\n"
                    f"\tnormalTarget = {targets['global-normal']}\n\tperfTarget = {targets['global-perf']}\n")
    before = deploy.state()
    env = owner_env(GIT_TRACE2_EVENT=str(targets["env-event"]), GIT_TRACE=str(targets["env-plain"]),
                    GIT_TRACE2=str(targets["env-trace2"]), GIT_TRACE_PERFORMANCE=str(targets["env-perf"]))
    res = deploy.run(env=env)
    assert res.returncode == 0, res.stderr
    assert {k: str(p) for k, p in targets.items() if p.exists()} == {}
    assert deploy.state() == before


# -- finding 4: inherited process config never reaches the children ----------------------------

def _git_get(env, key, cwd="/"):
    return subprocess.run(["git", "config", "--get", key], env=env, cwd=cwd, capture_output=True,
                          text=True).stdout.strip()


def test_child_env_replaces_inherited_process_config(monkeypatch, tmp_path):
    """Inherited process config refuses up front (check_git_env); child_env
    never passes it on either (defense in depth)."""
    mod = load_audit()
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'log.showsignature'='true'")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "log.showSignature")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "user.name")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "inherited")
    monkeypatch.setenv("GIT_CONFIG_KEY_7", "stray.key")
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(tmp_path / "trace.json"))
    assert _git_get(dict(os.environ), "log.showSignature") == "true"  # what the parent inherits
    (tmp_path / "trace.json").unlink()  # (that git traced, with the inherited environment)
    with pytest.raises(mod.Refused, match="process git config") as exc:
        mod.check_git_env(dict(os.environ))
    for name in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_KEY_7"):
        assert name in str(exc.value)
    assert "showsignature" not in str(exc.value).lower() and "stray.key" not in str(exc.value)  # names only
    env = mod.child_env({})
    assert "GIT_CONFIG_PARAMETERS" not in env and "GIT_CONFIG_KEY_7" not in env
    assert _git_get(env, "log.showSignature") == "false"
    assert _git_get(env, "user.name") == "Test"  # the global config's, not the inherited override
    assert _git_get(env, "gc.auto") == "0" and _git_get(env, "diff.autoRefreshIndex") == "false"
    assert env["GIT_TRACE2_EVENT"] == "0" and env["GIT_NO_LAZY_FETCH"] == "1"
    # Our own process config sets no guarded key (the child's guard reads it too).
    listed = subprocess.run(["git", "config", "--list", "--show-scope"], env=env, cwd="/", capture_output=True,
                            text=True).stdout.splitlines()
    assert sorted(line.split("\t", 1)[1] for line in listed if line.startswith("command\t")) == \
        sorted(f"{k.lower()}={v}" for k, v in mod.CHILD_GIT_CONFIG)
    res = subprocess.run(["git", "config", "--get-regexp", load_child().GUARD_REGEXP], env=env, cwd="/",
                         capture_output=True)
    assert res.returncode == 1 and not res.stdout
    assert not (tmp_path / "trace.json").exists()


def test_inherited_harmless_process_config_refuses(deploy):
    """Stripping it would audit with other config than the owner's git reads."""
    before = deploy.state()
    res = deploy.run(env=owner_env(GIT_CONFIG_PARAMETERS="'log.showsignature'='true'"))
    assert res.returncode == 3 and "GIT_CONFIG_PARAMETERS" in res.stderr, res.stderr
    assert "showsignature" not in res.stderr.lower()
    assert deploy.state() == before and not deploy.out.exists() and not deploy.log.exists()


# -- finding 5: a signal while a child starts ----------------------------------------------------

def test_signal_while_starting_a_child_stops_it(tmp_path, monkeypatch):
    mod = load_audit()
    tree = tmp_path / "tree"
    (tree / "src" / "controllerd").mkdir(parents=True)
    (tree / "src" / "controllerd" / "__init__.py").write_text("import time\ntime.sleep(120)\n")
    started = []
    real_popen = subprocess.Popen

    def popen(*a, **kw):
        proc = real_popen(*a, **kw)
        started.append(proc)
        os.kill(os.getpid(), signal.SIGTERM)  # arrives before run_child has seen proc
        return proc

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    saved = {s: signal.getsignal(s) for s in mod.SIGNALS}
    try:
        for s in mod.SIGNALS:
            signal.signal(s, mod._on_signal)
        with pytest.raises(mod.Cancelled) as exc:
            mod.run_child(str(tree), "settings", mod.child_env({}), 60)
        assert exc.value.signum == signal.SIGTERM
        assert len(started) == 1
        assert started[0].poll() is not None, "the child outlived the cancellation"
        assert mod._current is None and mod._pending is None and not mod._starting
    finally:
        for s, h in saved.items():
            signal.signal(s, h)
        for proc in started:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def test_signal_during_a_failed_start_still_cancels(tmp_path, monkeypatch):
    mod = load_audit()

    def popen(*a, **kw):
        os.kill(os.getpid(), signal.SIGTERM)
        for _ in range(1000):  # bytecodes: the handler runs (and defers) here
            pass
        raise OSError("cannot start")

    monkeypatch.setattr(mod.subprocess, "Popen", popen)
    saved = {s: signal.getsignal(s) for s in mod.SIGNALS}
    try:
        for s in mod.SIGNALS:
            signal.signal(s, mod._on_signal)
        with pytest.raises(mod.Cancelled):  # the signal wins over the start error
            mod.run_child(str(tmp_path), "settings", mod.child_env({}), 60)
        assert mod._current is None and mod._pending is None and not mod._starting
    finally:
        for s, h in saved.items():
            signal.signal(s, h)


# -- finding 6: plain secrets from compose's environment --------------------------------------------

PLAIN_SECRET = "s3cr3t-plain-value"


def _plain_secret_fake(deploy):
    co = deploy.checkout
    deploy.write_fake({"api": {"build": {"context": f"{co}/app", "dockerfile": "Dockerfile",
                                         "args": {"API_KEY": PLAIN_SECRET}},
                               "labels": {"controllerd.source": f"https://example.com/?key={PLAIN_SECRET}"}}},
                      extra_env=f"API_KEY={PLAIN_SECRET}\n")


def test_plain_secret_is_redacted_everywhere(deploy):
    _plain_secret_fake(deploy)
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 0, res.stderr
    text = deploy.out.read_text()
    assert PLAIN_SECRET not in text + res.stdout + res.stderr
    report = deploy.report()
    api = report["incumbent"]["computed"]["compose_services"]["api"]
    assert api["source"] == "https://example.com/?key=<redacted:API_KEY>"
    assert report["incumbent"]["computed"]["compose_environment"]["API_KEY"] == "<redacted>"
    assert "secrets" not in report["incumbent"] and "git_dirs" not in report["incumbent"]
    res = deploy.run(out=False)  # the report on stdout
    assert res.returncode == 0, res.stderr
    assert PLAIN_SECRET not in res.stdout + res.stderr and "<redacted:API_KEY>" in res.stdout
    assert deploy.state() == before


@pytest.mark.parametrize("role,where", [("incumbent", "running"), ("candidate", "running"),
                                        ("candidate", "compose_env")])
def test_plain_secret_is_redacted_when_a_revision_fails(deploy, role, where):
    _plain_secret_fake(deploy)
    path = getattr(deploy, "inc" if role == "incumbent" else "cand") / "src" / "controllerd" / "dockerctl.py"
    text = path.read_text()
    if where == "running":  # after this revision read compose's environment
        old = "    def running(self) -> Dict[str, List[str]]:\n"
        new = old + "        raise RuntimeError('boom ' + self.compose_env()['API_KEY'])\n"
    else:  # before: only the parent (from the incumbent) knows the value
        old = "    def compose_env(self) -> dict:\n"
        new = old + "        raise RuntimeError('boom ' + self._compose('config', '--environment').stdout)\n"
    assert old in text
    path.write_text(text.replace(old, new))
    before = deploy.state()
    res = deploy.run()
    assert res.returncode == 4, res.stderr
    assert "boom" in res.stderr and "<redacted:API_KEY>" in res.stderr
    assert PLAIN_SECRET not in res.stdout + res.stderr
    assert not deploy.out.exists() and deploy.state() == before


def test_secret_selection_and_masking():
    child_mod = load_child()
    found = child_mod.secret_values({
        "API_KEY": PLAIN_SECRET, "SHORT": "abc12", "FLAG": "TRUE", "PORT": "123456", "PATH": "/usr/bin:/bin",
        "HOME": "/root/x", "DIR": "/", "DOCKER_CLI_PLUGIN_SOCKET": "@docker_cli_1234", "GIT_CONFIG_KEY_0": "gc.auto",
        "CONTROLLERD_DATA_DIR": "/data/dir", "PLATFORM": "linux/amd64",
    })
    assert found == {"API_KEY": PLAIN_SECRET, "PLATFORM": "linux/amd64"}
    mod = load_audit()
    mod.add_secrets({"A": "value-one", "AB": "value-one-longer"})
    assert mod.redact_text("x value-one-longer y value-one") == "x <redacted:AB> y <redacted:A>"
    services = {"app": {"build": {"args": {"K": "v"}, "context": "/c", "secrets": ["s"]},
                        "environment": ["A=1", "B"], "env_args": {"F": None}, "config_hash": "abc"}}
    assert mod.mask_sensitive(services) == {"app": {
        "build": {"args": {"K": "<redacted>"}, "context": "/c", "secrets": ["<redacted>"]},
        "environment": ["A=<redacted>", "<redacted>"], "env_args": {"F": "<redacted>"}, "config_hash": "abc"}}


# -- finding 7: --out never touches anything that exists or is protected ---------------------------

def test_existing_out_hardlinked_to_state_is_untouched(deploy):
    state = deploy.data / "state.json"
    os.link(state, deploy.out)  # an external path, hardlinked to live state
    data, nlink = state.read_bytes(), state.stat().st_nlink
    before = deploy.state()
    res = deploy.run()
    assert state.read_bytes() == data and state.stat().st_nlink == nlink == 2, "state.json was overwritten"
    assert res.returncode == 3 and "already exists" in res.stderr, res.stderr
    assert deploy.state() == before
    assert not deploy.log.exists()  # refused before anything ran


def test_write_out_is_exclusive(tmp_path):
    mod = load_audit()
    target = tmp_path / "target"
    target.write_text("keep")
    (tmp_path / "file").write_text("keep")
    (tmp_path / "link").symlink_to(target)
    for existing in (tmp_path / "file", tmp_path / "link"):
        with pytest.raises(mod.Refused, match="already exists"):
            mod.OutDir(str(existing))  # up front
        assert existing.read_text() == "keep"
    late = mod.OutDir(str(tmp_path / "late"))
    (tmp_path / "late").symlink_to(target)  # appears after the start
    with pytest.raises(mod.Refused, match="already exists"):
        late.write("report")
    late.close()
    assert target.read_text() == "keep"
    out = mod.OutDir(str(tmp_path / "new"))
    out.write("report")
    out.close()
    assert (tmp_path / "new").read_text() == "report" and (tmp_path / "new").stat().st_mode & 0o777 == 0o600
    for bad in ("/", str(tmp_path / "missing" / "x")):
        with pytest.raises(mod.Refused):
            mod.OutDir(bad)


@pytest.mark.parametrize("where", ["incumbent", "candidate", "repo_root", "compose"])
def test_out_in_a_protected_tree_is_refused(deploy, where):
    out = {"incumbent": deploy.inc, "candidate": deploy.cand / "src", "repo_root": deploy.opt,
           "compose": deploy.compose}[where] / "report.json"
    before = deploy.state()
    res = deploy.run("--out", str(out))
    assert res.returncode == 3 and "is inside" in res.stderr, res.stderr
    assert not out.exists() and deploy.state() == before
    assert not deploy.log.exists()  # refused before anything ran


def test_out_in_an_external_git_dir_is_refused(deploy):
    main = deploy.up.clone(deploy.tmp / "elsewhere" / "main")
    wt = deploy.opt / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(wt))
    deploy.write_fake({"wtapp": {"build": {"context": f"{wt}/app", "dockerfile": "Dockerfile"}}})
    out = main / ".git" / "report.json"
    before = deploy.state()
    res = deploy.run("--out", str(out))
    assert res.returncode == 3 and "git directory" in res.stderr, res.stderr
    assert not out.exists()
    assert deploy.state() == before


def test_git_dirs_of_reads_worktree_links(deploy):
    mod = load_audit()
    main = deploy.up.clone(deploy.tmp / "elsewhere" / "main")
    wt = deploy.opt / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(wt))
    gitdir = os.path.realpath(main / ".git" / "worktrees" / "wt")
    assert mod.git_dirs_of(str(wt / "app")) == [gitdir, os.path.realpath(main / ".git")]
    assert mod.git_dirs_of(str(main)) == [os.path.realpath(main / ".git")]
    # A plain directory: the nearest enclosing checkout, wherever the temp dir
    # lives (a controlled one here, so an enclosing checkout of tmp can't answer).
    outer = deploy.tmp / "outer"
    (outer / ".git").mkdir(parents=True)
    (outer / "inner" / "deeper").mkdir(parents=True)
    assert mod.git_dirs_of(str(outer / "inner" / "deeper")) == [os.path.realpath(outer / ".git")]
    (outer / "inner" / ".git").write_text("gitdir: ../linked\n")
    assert mod.git_dirs_of(str(outer / "inner" / "deeper")) == [os.path.realpath(outer / "linked")]


# -- finding 8: relative settings ---------------------------------------------------------------

@pytest.mark.parametrize("how", ["env", "dotenv"])
def test_relative_settings_lock_and_read_the_same_directory(deploy, how):
    root = deploy.data.parent
    env = owner_env()
    env.pop("CONTROLLERD_DATA_DIR", None)
    if how == "env":
        env["CONTROLLERD_DATA_DIR"] = "data"
    else:
        (root / "ctl.env").write_text("CONTROLLERD_DATA_DIR=data\n")
        env["CONTROLLERD_ENV_FILE"] = "ctl.env"  # relative too
    before = deploy.state()
    with open(deploy.data / "run.lock") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # the absolute directory's lock
        res = deploy.run("--lock-wait", "0.3", env=env, cwd=root, data_dir=False)
    assert res.returncode == 3 and "busy" in res.stderr, res.stderr
    res = deploy.run(env=env, cwd=root, data_dir=False)
    assert res.returncode == 0, res.stderr
    report = deploy.report()
    real = os.path.realpath(deploy.data)
    assert report["settings"]["data_dir"] == real
    for role in ("incumbent", "candidate"):
        assert report[role]["computed"]["settings"]["data_dir"] == real
    assert deploy.state() == before


def test_non_absolute_resolved_path_refuses(deploy, monkeypatch):
    import argparse

    mod = load_audit()
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)  # (refused; $HOME/.gitconfig is the same file)
    monkeypatch.setattr(mod, "run_child", lambda *a, **kw: {"data_dir": "data", "compose_dir": "/c",
                                                            "repo_root": "/o", "env_file": "/e"})
    args = argparse.Namespace(incumbent=str(deploy.inc), candidate=str(deploy.cand), data_dir=None, compose_dir=None,
                              repo_root=None, env_file=None, out=None, lock_wait=0.1, child_timeout=10)
    with pytest.raises(mod.Refused, match="data_dir to 'data', not an absolute path"):
        mod.audit(args)

    def gone():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(mod.os, "getcwd", gone)
    with pytest.raises(mod.Refused, match="current directory is gone"):
        mod.audit(args)


def test_out_in_a_missing_directory_is_refused(deploy):
    out = deploy.tmp / "missing" / "report.json"
    res = deploy.run("--out", str(out))
    assert res.returncode == 3 and "directory doesn't exist" in res.stderr, res.stderr
    assert not out.parent.exists() and not deploy.log.exists()


@pytest.mark.parametrize("failing", ["rev-parse", "ls-files"])
def test_guard_blocks_when_git_cannot_answer(deploy, monkeypatch, failing):
    child_mod = load_child()
    real = child_mod._git

    def git_(args, timeout=30):
        if failing in args:
            return subprocess.CompletedProcess(args, 128, "", "fatal: broken")
        return real(args, timeout)

    monkeypatch.setattr(child_mod, "_git", git_)
    reasons, dirs = child_mod.check_repo(str(deploy.checkout))
    assert len(reasons) == 1 and "exit 128" in reasons[0] and "fatal: broken" in reasons[0]
    assert dirs == [os.path.realpath(deploy.checkout / ".git")]  # read from the filesystem either way


# -- round 2, finding 1: inherited repository variables never reach git ------------------------

def test_inherited_git_dir_does_not_bypass_the_submodule_guard(deploy):
    """GIT_DIR / GIT_WORK_TREE pointing at the parent would make the
    grandchild's config check read the parent's config (and find nothing).
    Round 3: they refuse the audit up front; nothing runs."""
    sentinel = deploy.tmp / "SENTINEL"
    grand = _nested(deploy)
    _arm_filter(grand, _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n"))
    before = deploy.state()
    env = owner_env(GIT_DIR=str(deploy.checkout / ".git"), GIT_WORK_TREE=str(deploy.checkout))
    res = deploy.run(env=env)
    assert not sentinel.exists(), "a submodule's filter ran"
    assert res.returncode == 3 and "GIT_DIR, GIT_WORK_TREE set" in res.stderr, res.stderr
    assert deploy.state() == before and not deploy.out.exists() and not deploy.log.exists()


def test_child_env_drops_every_inherited_git_variable(monkeypatch):
    mod = load_audit()
    inherited = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES",
                 "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR", "GIT_REPLACE_REF_BASE",
                 "GIT_NO_REPLACE_OBJECTS", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_QUARANTINE_PATH",
                 "GIT_ATTR_SOURCE", "GIT_ATTR_NOSYSTEM", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS",
                 "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PROXY_COMMAND",
                 "GIT_PROTOCOL_FROM_USER", "GIT_TERMINAL_PROMPT", "GIT_SOMETHING_NEW")
    for name in inherited:
        monkeypatch.setenv(name, "/inherited")
    # (conftest sets only GIT_CONFIG_NOSYSTEM since review round 2 of stage 3c; a GIT_CONFIG_GLOBAL is set here)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(Path(os.environ["HOME"]) / ".gitconfig"))
    assert os.environ["GIT_CONFIG_NOSYSTEM"] == "1"  # (conftest's)
    env = mod.child_env({})
    own = {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": str(len(mod.CHILD_GIT_CONFIG)),
           **{k: "0" for k in mod.GIT_TRACE_OFF}}
    for n, (key, value) in enumerate(mod.CHILD_GIT_CONFIG):
        own.update({f"GIT_CONFIG_KEY_{n}": key, f"GIT_CONFIG_VALUE_{n}": value})
    assert {k: v for k, v in env.items() if k.startswith("GIT_")} == own


@pytest.mark.parametrize("var", ["GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG"])
def test_config_file_variables_refuse_up_front(deploy, var):
    before = deploy.state()
    env = owner_env()
    env[var] = str(Path(os.environ["HOME"]) / ".gitconfig")
    res = deploy.run(env=env)
    assert res.returncode == 3 and var in res.stderr and "refused" in res.stderr, res.stderr
    assert deploy.state() == before and not deploy.out.exists()
    assert not deploy.log.exists()  # nothing ran


# -- round 2, finding 2: --out's directory is pinned ---------------------------------------------

def _hook_candidate(deploy, code: str) -> None:
    """The candidate revision runs code when it lists the running containers
    (after the parent's first --out check, before its last)."""
    path = deploy.cand / "src" / "controllerd" / "dockerctl.py"
    text = path.read_text()
    old = "    def running(self) -> Dict[str, List[str]]:\n"
    assert old in text
    path.write_text(text.replace(old, old + "".join(f"        {line}\n" for line in code.splitlines())))


def test_out_parent_symlink_swapped_during_the_audit_cannot_redirect(deploy):
    safe, link, new = deploy.tmp / "safe", deploy.tmp / "outlink", deploy.tmp / "outlink.new"
    safe.mkdir()
    link.symlink_to(safe)
    data = str(deploy.data)
    _hook_candidate(deploy, "\n".join([
        "import os",
        f"if os.readlink({str(link)!r}) != {data!r}:",
        f"    os.symlink({data!r}, {str(new)!r})",
        f"    os.replace({str(new)!r}, {str(link)!r})",
    ]))
    before = deploy.state()
    res = deploy.run("--out", str(link / "report.json"))
    assert os.readlink(link) == data, "the swap didn't happen"
    assert res.returncode == 0, res.stderr
    assert not (deploy.data / "report.json").exists(), "the report followed the swapped symlink"
    assert json.loads((safe / "report.json").read_text())["status"] == "identical"
    assert deploy.state() == before


def test_out_directory_moved_into_the_deployment_is_refused(deploy):
    safe, moved = deploy.tmp / "safe", deploy.data / "moved"
    safe.mkdir()
    _hook_candidate(deploy, "\n".join([
        "import os",
        f"if os.path.isdir({str(safe)!r}):",
        f"    os.rename({str(safe)!r}, {str(moved)!r})",
    ]))
    before = deploy.state()
    res = deploy.run("--out", str(safe / "report.json"))
    assert moved.is_dir() and not safe.exists(), "the move didn't happen"
    assert res.returncode == 3 and "is inside the deployment" in res.stderr, res.stderr
    assert os.listdir(moved) == []
    after = deploy.state()
    del after[str(moved)]
    # Everything else as it was (the data dir's own times changed with the test's rename).
    assert {p: s for p, s in after.items() if p != str(deploy.data)} == \
        {p: s for p, s in before.items() if p != str(deploy.data)}


# -- round 2, finding 3: blocked submodules' git directories stay protected -----------------------

def _external_submodule(deploy, rel="extsub"):
    """checkout/<rel>: a submodule whose git dir lives outside both work trees
    (tmp/ext/<rel>.git, linked by its .git file; core.worktree points back)."""
    child = _repo(deploy.tmp / f"src-{rel}")
    _add_submodule(deploy.checkout, child, rel)
    sub, ext = deploy.checkout / rel, deploy.tmp / "ext" / f"{rel}.git"
    ext.parent.mkdir(exist_ok=True)
    shutil.move(str(deploy.checkout / ".git" / "modules" / rel), str(ext))
    (sub / ".git").write_text(f"gitdir: {ext}\n")
    git(deploy.tmp, "config", "--file", str(ext / "config"), "core.worktree", str(sub))
    assert git(sub, "rev-parse", "--absolute-git-dir") == str(ext)
    return sub, ext


def _arm_parent_filter(deploy, script: Path) -> None:
    co = deploy.checkout
    (co / ".gitattributes").write_text("* filter=sentinel\n")
    git(co, "config", "filter.sentinel.clean", str(script))
    git(co, "config", "filter.sentinel.smudge", str(script))
    _old(co / "app" / "Dockerfile")


@pytest.mark.parametrize("guarded", ["submodule", "parent"])
def test_out_in_a_blocked_submodules_external_git_dir_is_not_written(deploy, guarded):
    sentinel = deploy.tmp / "SENTINEL"
    sub, ext = _external_submodule(deploy)
    script = _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n")
    if guarded == "submodule":
        _arm_filter(sub, script)
    else:
        _arm_parent_filter(deploy, script)
    out = ext / "report.json"
    before, ext_before = deploy.state(), tree_state(ext)
    res = deploy.run("--out", str(out))
    assert not sentinel.exists()
    deploy.blocked_report(res, out)  # round 3: a blocked audit never writes --out
    assert tree_state(ext) == ext_before and deploy.state() == before


def test_out_in_an_absorbed_git_dir_of_a_blocked_submodule_is_refused(deploy):
    sentinel = deploy.tmp / "SENTINEL"
    grand = _nested(deploy)
    _arm_filter(grand, _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n"))
    absorbed = deploy.checkout / ".git" / "modules" / "sub" / "modules" / "g"
    assert git(grand, "rev-parse", "--absolute-git-dir") == str(absorbed)
    before = deploy.state()
    res = deploy.run("--out", str(absorbed / "report.json"))
    assert not sentinel.exists()
    assert res.returncode == 3 and "git directory" in res.stderr, res.stderr  # (under the repo root: up front)
    assert not (absorbed / "report.json").exists() and deploy.state() == before


def test_protected_git_dirs_reads_the_filesystem_only(deploy, monkeypatch):
    child_mod = load_child()
    grand = _nested(deploy)
    sub, ext = _external_submodule(deploy)
    # A blocked parent: check_repo stops at its config check, yet keeps what it read.
    git(deploy.checkout, "config", "core.hooksPath", str(deploy.tmp / "hooks"))
    reasons, dirs = child_mod.check_repo(str(deploy.checkout))
    assert reasons and dirs == [os.path.realpath(deploy.checkout / ".git")]
    modules = deploy.checkout / ".git" / "modules"
    assert git(grand, "rev-parse", "--absolute-git-dir") == str(modules / "sub" / "modules" / "g")

    def no_git(*a, **kw):
        raise AssertionError(f"a command ran: {a}")

    monkeypatch.setattr(child_mod, "_git", no_git)
    monkeypatch.setattr(child_mod.subprocess, "run", no_git)
    found = child_mod.protected_git_dirs(str(deploy.checkout))
    assert set(found) == {os.path.realpath(p) for p in (deploy.checkout / ".git", modules / "sub",
                                                        modules / "sub" / "modules" / "g", ext)}
    # Without .gitmodules, the modules/ walk still finds the absorbed ones.
    (deploy.checkout / ".gitmodules").unlink()
    assert set(child_mod.protected_git_dirs(str(deploy.checkout))) >= {
        os.path.realpath(modules / "sub"), os.path.realpath(modules / "sub" / "modules" / "g")}


# -- round 2, finding 4: secrets in failing settings ---------------------------------------------

PLAIN_TOKEN = "plain-Tok3n-" + "q8Zx41LmNa"  # no known token prefix: only learned values redact it


def leaky_int_settings(deploy) -> None:
    """Give both revisions the baseline's int settings (`int(raw)`, whose
    traceback shows the value). This revision's ConfigError never repeats a
    value, but the incumbent under audit may be an older revision that does,
    and that is what the audit's redaction is for."""
    for rev in (deploy.inc, deploy.cand):
        path = rev / "src" / "controllerd" / "config.py"
        text = path.read_text()
        marker = "    text = raw.strip()\n    if not re.fullmatch(r\"[0-9]{1,12}\", text)"
        assert marker in text, "config._env_int changed: update leaky_int_settings"
        path.write_text(text.replace(marker, "    return int(raw)\n" + marker, 1))


@pytest.fixture
def leaky_deploy(deploy):
    leaky_int_settings(deploy)
    return deploy


@pytest.mark.parametrize("where", ["env", "dotenv", "both"])
def test_settings_failure_redacts_the_value(leaky_deploy, where):
    deploy = leaky_deploy
    env_file = deploy.tmp / "ctl.env"
    env_file.write_text(f'export CONTROLLERD_CHECK_INTERVAL="{PLAIN_TOKEN}"  # oops\n'
                        if where in ("dotenv", "both") else "# nothing\n")
    env = owner_env(CONTROLLERD_ENV_FILE=str(env_file))
    if where in ("env", "both"):
        env["CONTROLLERD_CHECK_INTERVAL"] = PLAIN_TOKEN
    before = deploy.state()
    res = deploy.run(env=env)
    assert res.returncode == 4, res.stderr
    assert "invalid literal for int()" in res.stderr and "<redacted:CONTROLLERD_CHECK_INTERVAL>" in res.stderr
    assert PLAIN_TOKEN not in res.stdout + res.stderr
    assert not deploy.out.exists() and deploy.state() == before


def test_raw_stderr_of_a_failing_revision_is_redacted_by_the_parent(deploy):
    """The first child (the incumbent's settings) writes an owner's value
    straight to stderr: only the parent's own CONTROLLERD_* values hide it."""
    init = deploy.inc / "src" / "controllerd" / "__init__.py"
    init.write_text(init.read_text() + "\nimport os as _os\n_os.write(2, ('leak ' + _os.environ"
                                       "['CONTROLLERD_GITHUB_TOKEN'] + '\\n').encode())\n_os._exit(7)\n")
    before = deploy.state()
    res = deploy.run(env=owner_env(CONTROLLERD_GITHUB_TOKEN=PLAIN_TOKEN))
    assert res.returncode == 4, res.stderr
    assert "leak <redacted:CONTROLLERD_GITHUB_TOKEN>" in res.stderr
    assert PLAIN_TOKEN not in res.stdout + res.stderr
    assert not deploy.out.exists() and deploy.state() == before


def test_env_file_values_reads_like_config():
    from controllerd import config

    child_mod = load_child()
    path = Path(os.environ["HOME"]) / "sample.env"
    path.write_text("\ufeff# comment\nexport A=plain-value-1 # c\nB: 'single-quoted-2'\nC=\"double-quoted-3\"\n"
                    "D = spaced-value-4  \nE=#not-a-comment-5\n")
    pairs = child_mod.env_file_values(str(path))
    parsed = config._load_env_file(path)
    assert set(parsed) == set("ABCDE")
    for key, value in parsed.items():
        assert (key, value) in pairs, (key, value)
    assert child_mod.env_file_values(str(path.parent / "missing.env")) == []


# -- round 3, finding 1: no bytecode in the tool's checkout -------------------------------------

def test_tool_writes_no_bytecode_into_its_checkout(tmp_path):
    """A plain `python3 tools/owner-audit.py` (no -B, no PYTHONDONTWRITEBYTECODE)
    must not create tools/__pycache__: it may run from an audited checkout."""
    tools = tmp_path / "checkout" / "tools"
    shutil.copytree(TOOLS, tools, ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    assert "PYTHONDONTWRITEBYTECODE" not in env
    for script, argv in (("owner-audit.py", ["--incumbent", str(tmp_path)]), ("capture-compose.py", ["--help"])):
        res = subprocess.run([sys.executable, str(tools / script), *argv], env=env, capture_output=True,
                             text=True, timeout=60, cwd=tmp_path)
        assert res.returncode in (0, 3), res.stderr  # the imports ran either way
    found = [str(p) for p in tools.rglob("*") if p.name == "__pycache__" or p.suffix == ".pyc"]
    assert found == []


# -- round 3, finding 2: a blocked audit never writes --out --------------------------------------

def _external_submodule_without_gitmodules(deploy):
    sub, ext = _external_submodule(deploy)
    git(deploy.checkout, "rm", "-q", "--cached", ".gitmodules")
    (deploy.checkout / ".gitmodules").unlink()
    git(deploy.checkout, "commit", "-q", "-m", "drop .gitmodules (the gitlink stays)")
    assert "160000" in git(deploy.checkout, "ls-files", "-s", "extsub")
    # The filesystem walk alone can't find it: no .gitmodules, not under modules/.
    assert os.path.realpath(ext) not in load_child().protected_git_dirs(str(deploy.checkout))
    return sub, ext


def test_blocked_parent_hiding_an_external_submodule_git_dir_never_writes_out(deploy):
    sentinel = deploy.tmp / "SENTINEL"
    sub, ext = _external_submodule_without_gitmodules(deploy)
    _arm_parent_filter(deploy, _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n"))
    out = ext / "report.json"
    before, ext_before = deploy.state(), tree_state(ext)
    res = deploy.run("--out", str(out))
    assert not sentinel.exists()
    report = deploy.blocked_report(res, out)
    assert str(deploy.checkout) in report["blocked"]["incumbent"]
    assert SECRET not in res.stdout + res.stderr  # stdout gets the same redacted report
    assert tree_state(ext) == ext_before and deploy.state() == before


def test_clean_parent_protects_a_gitlink_only_external_submodule_git_dir(deploy):
    """Unblocked: the index's gitlinks find the submodule, and its .git file
    names the external git dir, so --out there is refused."""
    sub, ext = _external_submodule_without_gitmodules(deploy)
    child_mod = load_child()
    reasons, dirs = child_mod.check_repo(str(deploy.checkout))
    assert reasons == [] and os.path.realpath(ext) in dirs
    out = ext / "report.json"
    before, ext_before = deploy.state(), tree_state(ext)
    res = deploy.run("--out", str(out))
    assert res.returncode == 3 and "git directory" in res.stderr and str(ext) in res.stderr, res.stderr
    assert not out.exists() and tree_state(ext) == ext_before and deploy.state() == before


# -- round 3, finding 3: escaped and multiline quoted settings -----------------------------------

ENV_FILE_CASES = [
    'A="plain-Tok3n-\\"q8Zx41LmNa"',  # an escaped double quote
    "B='single-\\'quoted-value'",  # an escaped single quote
    "export C=exported-value-3",
    "D=unquoted-value-4 # a comment",
    "E=#not-a-comment-5",
    'F="double \\t tab \\n newline \\\\ backslash \\x other"',
    'G="multi-line-start\nmiddle-line\nend-line" ignored after the quote',
    "H='single multi\nline value'",
    'I: "colon-separated-9" # comment',
    "J=  spaced-value-10  ",
    'K="unterminated-at-eof\nstill going',
]


def test_env_file_values_reads_like_config_table(tmp_path):
    from controllerd import config

    child_mod = load_child()
    path = tmp_path / "table.env"
    path.write_text("﻿# comment\n" + "\n".join(ENV_FILE_CASES) + "\n")
    pairs = child_mod.env_file_values(str(path))
    parsed = config._load_env_file(path)
    assert set(parsed) == set("ABCDEFGHIJK")
    for key, value in parsed.items():
        assert (key, value) in pairs, (key, value, [p for p in pairs if p[0] == key])


@pytest.mark.parametrize("written", [
    'CONTROLLERD_CHECK_INTERVAL="plain-Tok3n-\\"q8Zx41LmNa"\n',  # the finding's example
    'CONTROLLERD_CHECK_INTERVAL="plain-Tok3n-\nq8Zx41LmNa"\n',  # a quoted value spanning lines
    "CONTROLLERD_CHECK_INTERVAL='plain-Tok3n-\\'q8Zx41LmNa'\n",
    # Interpolated: only the revision's own loader knows the final value.
    'BASE=interp-base\nCONTROLLERD_CHECK_INTERVAL="${BASE}-q8Zx41LmNa"\n',
])
def test_escaped_and_multiline_settings_are_redacted(leaky_deploy, written):
    deploy = leaky_deploy
    env_file = deploy.tmp / "ctl.env"
    env_file.write_text(written)
    before = deploy.state()
    res = deploy.run(env=owner_env(CONTROLLERD_ENV_FILE=str(env_file)))
    assert res.returncode == 4, res.stderr
    assert "invalid literal for int()" in res.stderr and "<redacted:CONTROLLERD_CHECK_INTERVAL>" in res.stderr
    # Neither the value as written nor decoded, nor any part of it after the quote/newline.
    assert "q8Zx41LmNa" not in res.stdout + res.stderr
    assert not deploy.out.exists() and deploy.state() == before


# -- round 4: long values that Python's messages truncate ---------------------------------------

LONG_TOKEN = "long-Tok3n-" + "q8Zx41LmNa" * 31  # 321 chars: int() shows only the first ~200


@pytest.mark.parametrize("where", ["env", "dotenv"])
def test_truncated_long_setting_is_redacted(leaky_deploy, where):
    deploy = leaky_deploy
    env_file = deploy.tmp / "ctl.env"
    env_file.write_text(f"CONTROLLERD_CHECK_INTERVAL={LONG_TOKEN}\n" if where == "dotenv" else "# nothing\n")
    env = owner_env(CONTROLLERD_ENV_FILE=str(env_file))
    if where == "env":
        env["CONTROLLERD_CHECK_INTERVAL"] = LONG_TOKEN
    before = deploy.state()
    res = deploy.run(env=env)
    assert res.returncode == 4, res.stderr
    assert "invalid literal for int()" in res.stderr and "<redacted:CONTROLLERD_CHECK_INTERVAL>" in res.stderr
    assert "q8Zx41LmNa" not in res.stdout + res.stderr  # not even the shown prefix
    assert not deploy.out.exists() and deploy.state() == before


@pytest.mark.parametrize("load", [load_audit, load_child])
def test_redact_values(load):
    mod = load()
    secret = "abcdefghijklmnop-rest-of-the-secret"
    known = {secret: "NAME"}
    text = f"x '{secret[:20]}' y {secret} z abcdefghijklmno"
    out = mod.redact_values(text, known)
    assert out == "x '<redacted:NAME>' y <redacted:NAME> z abcdefghijklmno"  # 15 chars: below PREFIX_MIN
    assert mod.redact_values("a short-secret b", {"short-secret": "S"}) == "a <redacted:S> b"
    assert mod.redact_values("a short-secr b", {"short-secret": "S"}) == "a short-secr b"  # short: exact only
    assert mod.redact_values("nothing here", known) == "nothing here"


# -- round 5: values that overlap or share a prefix can't shield each other ----------------------

TAIL = "q8Zx41LmNa-tail-" + "0123456789" * 25  # long: int() shows only a prefix of the value


@pytest.mark.parametrize("load", [load_audit, load_child])
def test_shared_prefix_values_both_redact(load):
    """The raw and the interpolated form of one setting share a prefix; the
    longer raw form must not consume it and leave the interpolated tail."""
    mod = load()
    raw = "long-setting-prefix-${BASE}-" + TAIL
    interpolated = "long-setting-prefix-abc-" + TAIL
    known = {raw: "RAW", interpolated: "INTERP"}
    for text in (f"bad: '{interpolated}'", f"bad: '{interpolated[:200]}'", f"{raw} and {interpolated}"):
        out = mod.redact_values(text, known)
        assert "q8Zx41LmNa" not in out and "abc-" not in out, out
    # Overlapping matches (one value inside another's span) collapse to one marker.
    assert mod.redact_values("<abcdefghijklmnopqrstuvwxyz>", {"abcdefghijklmnopqrst": "A", "klmnopqrstuvwxyz": "B"}) \
        == "<<redacted:A>>"


def test_interpolated_long_setting_is_redacted_end_to_end(leaky_deploy):
    deploy = leaky_deploy
    env_file = deploy.tmp / "ctl.env"
    env_file.write_text("BASE=abc\nCONTROLLERD_CHECK_INTERVAL=\"long-setting-prefix-${BASE}-" + TAIL + "\"\n")
    before = deploy.state()
    res = deploy.run(env=owner_env(CONTROLLERD_ENV_FILE=str(env_file)))
    assert res.returncode == 4, res.stderr
    assert "<redacted:CONTROLLERD_CHECK_INTERVAL>" in res.stderr
    assert "q8Zx41LmNa" not in res.stdout + res.stderr
    assert not deploy.out.exists() and deploy.state() == before


def test_revision_loader_values_are_learned(tmp_path):
    """The revision's own loader (interpolation included) adds its decoding;
    a loader that fails or is missing adds nothing."""
    from controllerd import config

    child_mod = load_child()
    path = tmp_path / "interp.env"
    path.write_text("BASE=interp-base\nFULL=\"${BASE}-q8Zx41LmNa\"\n")
    assert ("FULL", "interp-base-q8Zx41LmNa") in child_mod.revision_env_file_values(config, str(path))
    assert ("FULL", "interp-base-q8Zx41LmNa") not in child_mod.env_file_values(str(path))

    class Broken:
        @staticmethod
        def _load_env_file(path):
            raise ValueError("boom")

    assert child_mod.revision_env_file_values(Broken, str(path)) == []
    assert child_mod.revision_env_file_values(object(), str(path)) == []


# -- round 3, finding 4: inherited GIT_* variables: drop, pass or refuse ----------------------------

GIT_VALUE_MARK = "inherited-VALUE-mark"


@pytest.mark.parametrize("names", [
    ("GIT_INDEX_FILE",), ("GIT_NO_REPLACE_OBJECTS",), ("GIT_REPLACE_REF_BASE",), ("GIT_DIR", "GIT_WORK_TREE"),
    ("GIT_OBJECT_DIRECTORY",), ("GIT_ALTERNATE_OBJECT_DIRECTORIES",), ("GIT_COMMON_DIR",), ("GIT_NAMESPACE",),
    ("GIT_CEILING_DIRECTORIES",), ("GIT_DISCOVERY_ACROSS_FILESYSTEM",), ("GIT_CONFIG_GLOBAL",),
    ("GIT_CONFIG_SYSTEM",), ("GIT_CONFIG",), ("GIT_ATTR_SOURCE",), ("GIT_ATTR_NOSYSTEM",), ("GIT_GRAFT_FILE",),
    ("GIT_SHALLOW_FILE",), ("GIT_EXEC_PATH",), ("GIT_TEMPLATE_DIR",), ("GIT_LITERAL_PATHSPECS",),
    ("GIT_ICASE_PATHSPECS",), ("GIT_DEFAULT_HASH",), ("GIT_QUARANTINE_PATH",), ("GIT_EXTERNAL_DIFF",),
    ("GIT_SOMETHING_NEW",), ("GIT_CONFIG_PARAMETERS",), ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"),
    ("GIT_CONFIG_KEY_7",),
])
def test_inherited_git_variables_refuse_up_front(deploy, names):
    before = deploy.state()
    env = owner_env()
    env.update({n: f"{GIT_VALUE_MARK}-{n}" for n in names})  # (after owner_env, which drops GIT_CONFIG_GLOBAL)
    res = deploy.run(env=env)
    assert res.returncode == 3 and "refused" in res.stderr, res.stderr
    for name in names:
        assert name in res.stderr
    assert GIT_VALUE_MARK not in res.stderr  # names only, never values
    assert deploy.state() == before and not deploy.out.exists()
    assert not deploy.log.exists()  # nothing ran


def test_index_file_and_replace_objects_would_change_the_status(deploy):
    """Why GIT_INDEX_FILE / GIT_NO_REPLACE_OBJECTS refuse instead of being
    dropped: each changes what git computes for the same checkout."""
    co = deploy.checkout

    def run_git(*args, **extra):
        return subprocess.run(["git", "-C", str(co), *args], capture_output=True, text=True,
                              env={**os.environ, **extra}).stdout.strip()

    assert run_git("status", "--porcelain", "--untracked-files=no") == ""
    assert run_git("status", "--porcelain", "--untracked-files=no", GIT_INDEX_FILE=str(deploy.tmp / "other.index"))
    head = git(co, "rev-parse", "HEAD")
    other = git(co, "commit-tree", "-m", "replacement", git(co, "rev-parse", "HEAD^{tree}"))
    git(co, "replace", head, other)
    assert run_git("log", "-1", "--format=%s") == "replacement"
    assert run_git("log", "-1", "--format=%s", GIT_NO_REPLACE_OBJECTS="1") != "replacement"


GIT_DROPPED_SAMPLE = {
    "GIT_TRACE": "1", "GIT_TRACE2_EVENT": "/dev/null", "GIT_TERMINAL_PROMPT": "1", "GIT_EDITOR": "x",
    "GIT_SEQUENCE_EDITOR": "x", "GIT_SSH": "x", "GIT_SSH_VARIANT": "ssh", "GIT_PROTOCOL_FROM_USER": "1",
    "GIT_ALLOW_PROTOCOL": "file", "GIT_OPTIONAL_LOCKS": "1", "GIT_NO_LAZY_FETCH": "0", "GIT_PROGRESS_DELAY": "1",
    "GIT_MERGE_VERBOSITY": "5", "GIT_HTTP_USER_AGENT": "x", "GIT_HTTP_LOW_SPEED_LIMIT": "1",
    "GIT_CURL_VERBOSE": "1", "GIT_SSL_NO_VERIFY": "1", "GIT_SSL_CAINFO": "/nonexistent",
}


def test_dropped_git_variables_neither_refuse_nor_reach_the_children(deploy):
    sentinel = deploy.tmp / "SENTINEL"
    script = str(_sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "exit 1\n"))
    seen = deploy.tmp / "child-git-env.json"
    _hook_candidate(deploy, "\n".join([
        "import json, os",
        f"with open({str(seen)!r}, 'w') as fh:",
        "    json.dump({k: v for k, v in os.environ.items() if k.startswith('GIT_')}, fh)",
    ]))
    env = owner_env(GIT_PAGER=script, GIT_ASKPASS=script, GIT_SSH_COMMAND=script, **GIT_DROPPED_SAMPLE)
    mod = load_audit()
    mod.check_git_env(env)  # no refusal
    before = deploy.state()
    res = deploy.run(env=env)
    assert res.returncode == 0, res.stderr
    assert not sentinel.exists() and deploy.state() == before
    own = {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_COUNT": str(len(mod.CHILD_GIT_CONFIG)), **{k: "0" for k in mod.GIT_TRACE_OFF}}
    for n, (key, value) in enumerate(mod.CHILD_GIT_CONFIG):
        own.update({f"GIT_CONFIG_KEY_{n}": key, f"GIT_CONFIG_VALUE_{n}": value})
    assert json.loads(seen.read_text()) == own


# -- round 3, finding 5: --out I/O failures are sanitized refusals -----------------------------------

def test_out_permission_failure_is_a_refusal(tmp_path, monkeypatch):
    mod = load_audit()
    mod.learn_owner_env({"CONTROLLERD_GITHUB_TOKEN": PLAIN_TOKEN})
    out = mod.OutDir(str(tmp_path / f"report-{PLAIN_TOKEN}.json"))
    real_open = os.open

    def deny(path, flags, *a, dir_fd=None, **kw):
        if dir_fd is not None:
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, flags, *a, dir_fd=dir_fd, **kw)

    monkeypatch.setattr(mod.os, "open", deny)
    with pytest.raises(mod.Refused) as exc:
        out.write("report")
    out.close()
    message = mod.redact_error(str(exc.value))
    assert "EACCES" in message and "Permission denied" in message and "can't create it" in message
    assert PLAIN_TOKEN not in message and "<redacted:CONTROLLERD_GITHUB_TOKEN>" in message
    assert list(tmp_path.iterdir()) == []


def test_out_write_failure_leaves_no_partial_report(tmp_path, monkeypatch):
    mod = load_audit()
    out = mod.OutDir(str(tmp_path / "report.json"))

    def full(fd, *a, **kw):
        os.close(fd)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mod.os, "fdopen", full)
    with pytest.raises(mod.Refused, match="can't write it: ENOSPC"):
        out.write("report")
    out.close()
    assert list(tmp_path.iterdir()) == []


def _assert_sanitized_refusal(res, out):
    assert res.returncode == 3, res.stderr
    assert "refused" in res.stderr and "EACCES" in res.stderr
    assert "Traceback" not in res.stderr and PLAIN_TOKEN not in res.stdout + res.stderr
    assert "<redacted:CONTROLLERD_GITHUB_TOKEN>" in res.stderr
    assert not out.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a 0o500 directory")
def test_out_in_an_unwritable_directory_refuses_without_traceback(deploy):
    outdir = deploy.tmp / "readonly"
    outdir.mkdir(mode=0o500)
    out = outdir / f"report-{PLAIN_TOKEN}.json"
    try:
        res = deploy.run("--out", str(out), env=owner_env(CONTROLLERD_GITHUB_TOKEN=PLAIN_TOKEN))
    finally:
        outdir.chmod(0o700)
    _assert_sanitized_refusal(res, out)


def test_out_permission_failure_in_the_real_tool_refuses_without_traceback(deploy):
    """The same end to end, as root too: the tool's own process (not the -I
    children) gets EACCES creating the report, through a sitecustomize."""
    site = deploy.tmp / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import os\n_open = os.open\n"
        "def _deny(path, flags, *a, dir_fd=None, **kw):\n"
        "    if dir_fd is not None and flags & os.O_CREAT and str(path).startswith('report-'):\n"
        "        raise PermissionError(13, 'Permission denied', path)\n"
        "    return _open(path, flags, *a, dir_fd=dir_fd, **kw)\n"
        "os.open = _deny\n")
    out = deploy.tmp / f"report-{PLAIN_TOKEN}.json"
    before = deploy.state()
    res = deploy.run("--out", str(out), env=owner_env(CONTROLLERD_GITHUB_TOKEN=PLAIN_TOKEN, PYTHONPATH=str(site)))
    _assert_sanitized_refusal(res, out)
    assert deploy.state() == before


def test_unexpected_errors_print_one_redacted_line(deploy, monkeypatch, capsys):
    mod = load_audit()
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)  # (refused; $HOME/.gitconfig is the same file)
    monkeypatch.setenv("CONTROLLERD_GITHUB_TOKEN", PLAIN_TOKEN)

    def boom(*a, **kw):
        raise KeyError(f"lost {PLAIN_TOKEN}")

    monkeypatch.setattr(mod, "_audit", boom)
    saved = {s: signal.getsignal(s) for s in mod.SIGNALS}
    try:
        code = mod.main(["--incumbent", str(deploy.inc), "--candidate", str(deploy.cand)])
    finally:
        for s, h in saved.items():
            signal.signal(s, h)
    err = capsys.readouterr().err
    assert code == 4
    assert err.startswith("owner-audit: failed: KeyError: ") and len(err.strip().splitlines()) == 1, err
    assert PLAIN_TOKEN not in err and "<redacted:CONTROLLERD_GITHUB_TOKEN>" in err and "Traceback" not in err
