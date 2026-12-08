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
from conftest import Upstream, git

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

    def write_fake(self):
        co = self.checkout
        config = {"name": "stack", "services": {
            "app": {"build": {"context": f"{co}/app", "dockerfile": "Dockerfile"}},
            "web": {"build": {"context": f"{co}/web", "dockerfile": "Dockerfile"},
                    "labels": {"controllerd.source": "https://bob:hunter2@example.com/web"}},
            "db": {"image": "postgres:16"},
        }}
        (self.fake / "config.json").write_text(json.dumps(config))
        (self.fake / "environment.txt").write_text(f"PLAIN=value\nSECRET_TOKEN={SECRET}\n")
        ps = [{"Service": s, "Name": f"{s}_c", "State": "running", "Labels": "com.docker.compose.oneoff=False"}
              for s in ("app", "web", "db")]
        (self.fake / "ps.json").write_text("\n".join(json.dumps(r) for r in ps))
        images = {"app": "sha256:aaa", "web": "sha256:bbb", "db": "sha256:ccc"}
        (self.fake / "inspect.json").write_text(json.dumps(
            [{"Name": f"/{s}_c", "Id": f"id-{s}", "Image": i} for s, i in images.items()]))
        (self.fake / "images.json").write_text(json.dumps(
            [{"Id": i, "Created": "2026-01-01T00:00:00.123456789Z"} for i in images.values()]))

    def state(self):
        return tree_state(self.data, self.compose, self.opt)

    def argv(self, *extra):
        return [sys.executable, str(AUDIT), "--incumbent", str(self.inc), "--candidate", str(self.cand),
                "--data-dir", str(self.data), "--compose-dir", str(self.compose), "--repo-root", str(self.opt),
                "--out", str(self.out), *extra]

    def run(self, *extra, env=None, timeout=180):
        return subprocess.run(self.argv(*extra), capture_output=True, text=True, timeout=timeout,
                              env=env or dict(os.environ), cwd=self.tmp)

    def report(self):
        return json.loads(self.out.read_text())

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
    assert res.returncode == 3 and "inside the data or compose directory" in res.stderr
    assert not (deploy.data / "report.json").exists()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_cancel_releases_lock_without_writes(deploy, monkeypatch, sig):
    monkeypatch.setenv("FAKE_DOCKER_SLEEP", "ps:60")
    before = deploy.state()
    proc = subprocess.Popen(deploy.argv(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env=dict(os.environ), cwd=deploy.tmp)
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
    report = deploy.report()
    assert report["status"] == "blocked"
    for role in ("incumbent", "candidate"):
        assert str(co) in report["blocked"][role]
        assert str(co) not in report[role]["computed"]["repos"]


@pytest.mark.parametrize("key", ["filter.sentinel.clean", "core.fsmonitor"])
def test_process_git_config_blocks_the_audit(deploy, key):
    co, sentinel = deploy.checkout, deploy.tmp / "SENTINEL"
    script = _sentinel_script(deploy.tmp / "sentinel.sh", sentinel, "cat\n" if "filter" in key else "exit 1\n")
    (co / ".gitattributes").write_text("* filter=sentinel\n")  # untracked, still read by git
    os.utime(co / "app" / "Dockerfile", (time.time() - 5000, time.time() - 5000))
    before = deploy.state()
    env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=key, GIT_CONFIG_VALUE_0=str(script))
    res = deploy.run(env=env)
    assert not sentinel.exists(), f"{key} program ran"
    assert res.returncode == 2, res.stderr
    assert deploy.state() == before
    reason = deploy.report()["blocked"]["incumbent"][str(co)]
    assert "command" in reason and key.lower() in reason.lower()


def test_redaction_and_diff_helpers():
    import importlib.util

    spec = importlib.util.spec_from_file_location("owner_audit", AUDIT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.redact_text("https://user:pw@github.com/x") == "https://<redacted>@github.com/x"
    assert mod.redact_text("https://discord.com/api/webhooks/123/abc") == "https://discord.com/api/webhooks/<redacted>"
    assert mod.redact_text("t=gho_abc github_pat_11_x ghp_y") == "t=<redacted-token> <redacted-token> <redacted-token>"
    assert mod.redact({"https://a:b@h": ["ghp_z"]}) == {"https://<redacted>@h": ["<redacted-token>"]}
    d = mod.diff({"a": {"x/y": 1, "k": []}, "b": 2}, {"a": {"x/y": 3, "k": [1]}, "c": 4})
    assert d == {"added": {"/a/k/0": 1, "/c": 4}, "removed": {"/a/k": [], "/b": 2},
                 "changed": {"/a/x~1y": {"incumbent": 1, "candidate": 3}}}
