"""The CLI on a bare interpreter: no third-party packages, no web imports,
no real Docker or network (stdlib unittest only; see tests/bare/__init__.py)."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest

from .support import REPO, Sandbox

WEB = ("fastapi", "jinja2", "uvicorn", "itsdangerous")


class SandboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.cleanup)

    def tearDown(self) -> None:
        if self.box.network_log.exists():
            self.fail("a controllerd process tried to reach the network:\n" + self.box.network_log.read_text())

    def assertOk(self, res, code=0):
        self.assertEqual(res.returncode, code, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}")


class BareInterpreter(SandboxTest):
    def test_web_stack_is_not_installed(self):
        found = [m for m in WEB if importlib.util.find_spec(m) is not None]
        if found:
            self.skipTest(f"{', '.join(found)} importable: not a bare interpreter (dev venv); the CLI tests still run")
        self.assertEqual(found, [])

    def test_network_guard_bites(self):
        code = "import socket; socket.create_connection(('192.0.2.1', 9), timeout=1)"
        res = subprocess.run([sys.executable, "-c", code], env=self.box.env(), capture_output=True, text=True,
                             timeout=30)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("network guard: refused", res.stderr)
        self.assertIn("192.0.2.1", self.box.network_log.read_text())
        self.box.network_log.unlink()  # expected here; tearDown checks the others

    def test_help_and_version(self):
        self.assertOk(self.box.run("--help"))
        res = self.box.run("--version")
        self.assertOk(res)
        self.assertIn("controllerd", res.stdout)


class CliDispatch(SandboxTest):
    def setUp(self) -> None:
        super().setUp()
        self.co = self.box.upstream()
        # Stage 3c: actions (and saved checks) need the target adopted,
        # through the CLI on this interpreter (TargetBinding tests it).
        self.box.adopt()

    def mutations(self):
        return [c for c in self.box.docker_calls() if c[:3] == ["compose", "--profile", "*"] and c[3:4] in (["up"], ["build"], ["pull"])]

    def test_status(self):
        res = self.box.run("status")
        self.assertOk(res)
        self.assertIn("stack", res.stdout)
        self.assertIn("Up to date", res.stdout)
        self.assertEqual(self.mutations(), [])

    def test_status_json_and_check(self):
        res = self.box.run("status", "--json", "--no-fetch")
        self.assertOk(res)
        self.assertEqual([r["name"] for r in json.loads(res.stdout)["repos"]], [str(self.co)])
        self.box.push("app/x.txt", "new\n")
        self.assertOk(self.box.run("check"))
        snap = json.loads((self.box.data / "snapshot.json").read_text())
        self.assertEqual(snap["repos"][0]["state"], "update")
        self.assertEqual(self.mutations(), [])

    def test_update_pulls_and_builds(self):
        sha = self.box.push("app/x.txt", "new\n")
        res = self.box.run("update", "--no-prompt")
        self.assertOk(res)
        self.assertEqual(self.box.git(self.co, "rev-parse", "HEAD"), sha)
        # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
        # --scale app=1: stage 3d, the replicas running now are kept (one here).
        self.assertEqual(self.mutations(),
                         [["compose", "--profile", "*", "up", "-d", "--build", "--scale", "app=1",
                           "--remove-orphans=false", "--", "app"]])
        built = json.loads((self.box.data / "state.json").read_text())["built"]
        self.assertEqual(built["app"]["sha"], sha)

    def test_build(self):
        res = self.box.run("build", "stack", "--services", "web")
        self.assertOk(res)
        # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
        # --scale web=1: stage 3d, the replicas running now are kept (one here).
        self.assertEqual(self.mutations(),
                         [["compose", "--profile", "*", "up", "-d", "--build", "--scale", "web=1",
                           "--remove-orphans=false", "--", "web"]])

    def test_a_held_checkout_lock_refuses_build_busy(self):
        # Stage 3d: another process (here this test) holds the checkout's
        # lock (<git common dir>/controllerd.lock): Busy, exit 75, no compose
        # command; released, the same build runs.
        import os

        path = self.co / ".git" / "controllerd.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = self.box.run("build", "stack", "--services", "web")
        finally:
            os.close(fd)
        self.assertOk(res, 75)
        self.assertIn(f"the checkout {self.co} is busy", res.stderr)
        self.assertIn("another controllerd instance", res.stderr)
        self.assertEqual(self.mutations(), [])
        self.assertOk(self.box.run("build", "stack", "--services", "web"))
        self.assertEqual(len(self.mutations()), 1)

    def test_switch(self):
        self.box.git(self.co, "switch", "-q", "-c", "feature")
        self.box.push("app/x.txt", "new\n")
        res = self.box.run("switch", "stack", "--yes")
        self.assertOk(res)
        self.assertEqual(self.box.git(self.co, "branch", "--show-current"), "main")
        self.assertEqual(self.mutations()[-1][:6], ["compose", "--profile", "*", "up", "-d", "--build"])

    def test_pull(self):
        snapshot = json.loads((REPO / "tests" / "compat" / "fixtures" / "snapshot.json").read_text())
        # The sandbox made it already (stage 3b: the CLI never creates it).
        (self.box.data / "snapshot.json").write_text(json.dumps(snapshot))
        res = self.box.run("pull", "db", "--changelog")
        self.assertOk(res)
        self.assertIn("postgres:16", res.stdout)
        res = self.box.run("pull", "nope", "--yes")
        self.assertOk(res, 1)
        self.assertIn("not an image of a running service", res.stderr)
        self.assertEqual(self.mutations(), [])

    def test_set_password(self):
        res = self.box.run("set-password", "--username", "owner", input="a long enough password\n" * 2)
        self.assertOk(res)
        users = json.loads((self.box.data / "users.json").read_text())["users"]
        self.assertRegex(users["owner"], r"^scrypt\$32768\$8\$1\$")
        res = self.box.run("set-password", "--username", "owner", input="a long enough password\nanother one\n")
        self.assertOk(res, 2)
        self.assertIn("don't match", res.stderr)
        res = self.box.run("set-password", "--username", "owner", input="short\nshort\n")
        self.assertOk(res, 2)
        self.assertEqual(json.loads((self.box.data / "users.json").read_text())["users"], users)
        self.assertEqual(self.box.docker_calls(), [])


class ComposeTargetEnv(SandboxTest):
    """CONTROLLERD_COMPOSE_* on a bare interpreter (issue #12 stage 3a)."""

    def setUp(self) -> None:
        super().setUp()
        self.co = self.box.upstream()
        self.top = str(self.box.compose / "docker-compose.yml")
        # Isolated mode hands compose an allowlist: the fake docker's own
        # variables have to be passed through by name.
        self.isolated = {
            "CONTROLLERD_COMPOSE_ENV_MODE": "isolated",
            "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH": json.dumps(["FAKE_DOCKER_DIR", "FAKE_DOCKER_LOG",
                                                               "FAKE_DOCKER_MUTATIONS"]),
        }

    def test_settings_parse(self):
        code = ("from controllerd.config import Settings; s = Settings.from_env(); "
                "print(s.compose_env_mode, s.compose_project, ','.join(s.compose_files), "
                "','.join(s.compose_env_passthrough))")
        env = self.box.env(CONTROLLERD_COMPOSE_ENV_MODE="ISOLATED", CONTROLLERD_COMPOSE_PROJECT="stack",
                           CONTROLLERD_COMPOSE_FILES=json.dumps([self.top, "/srv/b/./x.yml"]),
                           CONTROLLERD_COMPOSE_ENV_PASSTHROUGH='["A", "B_2"]')
        res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertOk(res)
        self.assertEqual(res.stdout.split(), ["isolated", "stack", f"{self.top},/srv/b/x.yml", "A,B_2"])
        env = self.box.env()
        del env["CONTROLLERD_COMPOSE_ENV_MODE"]
        res = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertOk(res)
        self.assertEqual(res.stdout.split(), ["isolated"])  # the default; nothing selected

    def test_bad_settings_exit_2_naming_the_setting(self):
        for name, value, message in (
            ("CONTROLLERD_COMPOSE_ENV_MODE", "loose", "CONTROLLERD_COMPOSE_ENV_MODE must be one of: isolated, inherit"),
            ("CONTROLLERD_COMPOSE_ENV_PASSTHROUGH", '["GIT_SSH_COMMAND"]', "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH[0] names GIT_SSH_COMMAND"),
            ("CONTROLLERD_COMPOSE_ENV_PASSTHROUGH", '["A", "A"]', "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH[1] duplicates an earlier entry"),
            ("CONTROLLERD_COMPOSE_PROJECT", "Stack", "CONTROLLERD_COMPOSE_PROJECT must be a Compose project name"),
            ("CONTROLLERD_COMPOSE_FILES", '["compose-secretish.yml"]', "CONTROLLERD_COMPOSE_FILES[0] must be an absolute path"),
            ("CONTROLLERD_COMPOSE_FILES", '["/a/../b.yml"]', "CONTROLLERD_COMPOSE_FILES[0] must not contain '..'"),
        ):
            with self.subTest(name=name, value=value):
                res = self.box.run("status", "--no-fetch", **{name: value})
                self.assertOk(res, 2)
                self.assertIn(f"controllerd: configuration error: {message}", res.stderr)
                self.assertNotIn("secretish", res.stderr)
        self.assertEqual(self.box.docker_calls(), [])

    def test_isolated_without_files_refuses_before_fetching(self):
        head = self.box.git(self.co, "rev-parse", "HEAD")
        remote = self.box.git(self.co, "rev-parse", "refs/remotes/origin/main")
        self.box.push("app/x.txt", "new\n")
        for args in (["update", "--no-prompt"], ["build", "stack"], ["switch", "stack", "--yes"]):
            with self.subTest(cmd=args[0]):
                res = self.box.run(*args, **self.isolated)
                self.assertOk(res, 1)
                self.assertIn("CONTROLLERD_COMPOSE_FILES", res.stdout + res.stderr)
                self.assertIn("CONTROLLERD_COMPOSE_ENV_MODE=inherit", res.stdout + res.stderr)
        self.assertEqual(self.box.git(self.co, "rev-parse", "HEAD"), head)
        self.assertEqual(self.box.git(self.co, "rev-parse", "refs/remotes/origin/main"), remote)
        self.assertEqual(self.box.docker_calls(), [])
        # A check on this fresh (unadopted) data directory is blocked before
        # it reads anything (the owner's "narrow blocked checks" decision,
        # issue #12; it used to run read-only and exit 0).
        res = self.box.run("status", "--no-fetch", **self.isolated)
        self.assertOk(res, 1)
        self.assertIn("check blocked: the Compose target isn't adopted", res.stderr)
        self.assertEqual(self.box.docker_calls(), [])

    def test_isolated_update_with_project_and_files(self):
        sha = self.box.push("app/x.txt", "new\n")
        selection = dict(CONTROLLERD_COMPOSE_FILES=json.dumps([self.top]), CONTROLLERD_COMPOSE_PROJECT="stack",
                         **self.isolated)
        self.box.adopt(**selection)  # stage 3c: this selection, adopted first
        res = self.box.run("update", "--no-prompt", **selection)
        self.assertOk(res)
        self.assertEqual(self.box.git(self.co, "rev-parse", "HEAD"), sha)
        calls = self.box.docker_calls()
        compose = [c for c in calls if c[:1] == ["compose"]]
        prefix = ["compose", "-p", "stack", "-f", self.top, "--profile", "*"]
        self.assertTrue(compose and all(c[:len(prefix)] == prefix for c in compose), compose)
        # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
        # --scale app=1: stage 3d, the replicas running now are kept (one here).
        up = prefix + ["up", "-d", "--build", "--scale", "app=1", "--remove-orphans=false", "--", "app"]
        self.assertIn(up, compose)
        # The live labels were read before the build.
        # Only containers Compose manages (config-hash: its getDefaultFilters).
        ps = ["ps", "-a", "-q", "--no-trunc", "--filter", "label=com.docker.compose.service",
              "--filter", "label=com.docker.compose.config-hash"]
        self.assertLess(calls.index(ps), calls.index(up))
        self.assertIn("Built and restarted: app", res.stdout)

    def test_labels_that_disagree_refuse(self):
        """Stage 3c: rewritten to the new contract. A selection whose labels
        disagree can't be adopted (adopt --confirm runs the target checks),
        and is never acted on; an adopted selection whose containers were
        recreated elsewhere since is refused by the same label checks before
        the fetch. (Before 3c the update and build were refused by the label
        checks directly.)"""
        head = self.box.git(self.co, "rev-parse", "HEAD")
        remote = self.box.git(self.co, "rev-parse", "refs/remotes/origin/main")
        self.box.push("app/x.txt", "new\n")
        elsewhere = str(self.box.tmp / "elsewhere" / "docker-compose.yml")
        wrong = dict(CONTROLLERD_COMPOSE_FILES=json.dumps([elsewhere]), **self.isolated)
        show = self.box.run("adopt", "--show", **wrong)
        self.assertOk(show)
        self.assertIn("adopt --confirm would refuse", show.stdout)
        self.assertIn("com.docker.compose.project.working_dir", show.stdout)
        res = self.box.run("adopt", "--confirm", self.box.digest(show.stdout), **wrong)
        self.assertOk(res, 1)
        self.assertIn("com.docker.compose.project.working_dir", res.stderr)
        self.assertFalse((self.box.data / "target-binding.json").exists())
        res = self.box.run("update", "--no-prompt", **wrong)
        self.assertOk(res, 1)
        self.assertIn("run `controllerd adopt --show`", res.stderr)
        self.assertIn("nothing was changed", res.stderr)
        # Adopted while the labels matched; then recreated from elsewhere.
        right = dict(CONTROLLERD_COMPOSE_FILES=json.dumps([self.top]), **self.isolated)
        self.box.adopt(**right)
        original = (self.box.fake / "inspect.json").read_text()
        inspect = json.loads(original)
        for item in inspect:
            item["Config"]["Labels"]["com.docker.compose.project.working_dir"] = str(self.box.tmp / "elsewhere")
        (self.box.fake / "inspect.json").write_text(json.dumps(inspect))
        res = self.box.run("update", "--no-prompt", **right)
        self.assertOk(res, 1)
        # The whole stack is checked before the fetch: the update itself is refused.
        self.assertIn("com.docker.compose.project.working_dir", res.stderr)
        self.assertIn("nothing was changed", res.stderr)
        self.assertEqual(self.box.git(self.co, "rev-parse", "HEAD"), head)
        self.assertEqual(self.box.git(self.co, "rev-parse", "refs/remotes/origin/main"), remote)
        (self.box.fake / "inspect.json").write_text(original)  # the stack as it was started
        other = dict(CONTROLLERD_COMPOSE_PROJECT="other", CONTROLLERD_COMPOSE_FILES=json.dumps([self.top]),
                     **self.isolated)
        show = self.box.run("adopt", "--show", **other)
        self.assertOk(show)
        self.assertIn("belongs to Compose project 'stack'", show.stdout)
        res = self.box.run("build", "stack", "--services", "app", **other)
        self.assertOk(res, 1)
        self.assertIn("run `controllerd adopt --show`", res.stderr)
        mutations = [c for c in self.box.docker_calls() if c[:1] == ["compose"] and
                     any(sub in c for sub in ("up", "build", "pull"))]
        self.assertEqual(mutations, [])


class RunLock(SandboxTest):
    """A second process holding run.lock makes every acting command refuse."""

    def test_actions_refuse_while_another_run_holds_the_lock(self):
        co = self.box.upstream()
        self.box.adopt()  # stage 3c: the released build below acts
        # The sandbox made it already (stage 3b: the CLI never creates it).
        (self.box.data / "run.lock").touch()
        self.box.push("app/x.txt", "new\n")
        head = self.box.git(co, "rev-parse", "HEAD")
        with open(self.box.data / "run.lock") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # another controllerd run, as far as the CLI can tell
            for args in (["update", "--no-prompt"], ["build", "stack"], ["switch", "stack", "--yes"],
                         ["pull", "db", "--yes"], ["check"], ["status"], ["adopt", "--show"]):
                with self.subTest(cmd=args[0]):
                    res = self.box.run(*args)
                    self.assertOk(res, 75)
                    self.assertIn("another controllerd run is in progress", res.stderr)
        self.assertEqual(self.box.git(co, "rev-parse", "HEAD"), head)
        self.assertEqual(self.box.docker_calls(), [])
        # Released: the same command goes through.
        self.assertOk(self.box.run("build", "stack", "--services", "app"))


class TargetBinding(SandboxTest):
    """Stage 3c on a bare interpreter: `controllerd adopt` (--show writes
    nothing, --confirm binds exactly what was shown, --undo), checks
    blocked and actions refused until then (the owner's "narrow blocked
    checks" decision, issue #12), legacy data adopted by the first check."""

    def setUp(self) -> None:
        super().setUp()
        self.co = self.box.upstream()

    def listing(self):
        import os

        root = self.box.data
        out = {}
        for p in [root, *sorted(root.rglob("*"))]:
            st = os.lstat(p)
            out[str(p.relative_to(root))] = (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns,
                                             p.read_bytes() if p.is_file() and not p.is_symlink() else None)
        return out

    def mutations(self):
        return [c for c in self.box.docker_calls() if c[:1] == ["compose"] and any(s in c for s in ("up", "build", "pull"))]

    def test_unadopted_checks_blocked_and_actions_refuse_until_adopted(self):
        # Rewritten for the owner's "narrow blocked checks" decision (issue
        # #12): blocked (exit 1, the reason and the adopt hint), not read-only.
        self.assertOk(self.box.run("status", "--no-fetch"), 1)  # the preflight's own first writes
        remote = self.box.git(self.co, "rev-parse", "refs/remotes/origin/main")
        self.box.push("app/x.txt", "new\n")
        before = self.listing()
        for args in (["check"], ["check", "--notify"], ["status"], ["status", "--no-fetch"]):
            res = self.box.run(*args)
            self.assertOk(res, 1)
            self.assertIn("check blocked: the Compose target isn't adopted", res.stderr)
            self.assertIn("docker exec -it controllerd controllerd adopt --show", res.stderr)
        res = self.box.run("status", "--json")
        self.assertOk(res, 1)
        self.assertEqual(json.loads(res.stdout)["target"]["state"], "unbound")
        self.assertNotIn("repos", json.loads(res.stdout))
        self.assertFalse((self.box.data / "snapshot.json").exists())
        res = self.box.run("build", "stack", "--services", "app")
        self.assertOk(res, 1)
        self.assertIn("run `controllerd adopt --show`", res.stderr)
        self.assertEqual(self.listing(), before)
        self.assertEqual(self.box.git(self.co, "rev-parse", "refs/remotes/origin/main"), remote)  # no fetch
        self.assertEqual(self.mutations(), [])
        # --show writes nothing; --confirm binds, 0600.
        res = self.box.run("adopt", "--show")
        self.assertOk(res)
        self.assertIn("Docker daemon ID:  FAKE:DAEMON:0000", res.stdout)
        self.assertIn("Current binding: no binding yet.", res.stdout)
        # (running: stage 3d's fake inspect items carry their State, which
        # the check before an `up` needs; the items had none before.)
        self.assertIn("stack-app-1 (app, running)", res.stdout)
        self.assertEqual(self.listing(), before)
        digest = self.box.digest(res.stdout)
        res = self.box.run("adopt", "--confirm", digest)
        self.assertOk(res)
        self.assertIn("Adopted: generation 1", res.stdout)
        for name in ("target-binding.json", "instance.json"):
            self.assertEqual((self.box.data / name).stat().st_mode & 0o777, 0o600)
        self.assertOk(self.box.run("build", "stack", "--services", "app"))
        self.assertEqual(len(self.mutations()), 1)
        self.assertOk(self.box.run("check"))
        self.assertTrue((self.box.data / "snapshot.json").exists())

    def test_a_stale_digest_refuses(self):
        res = self.box.run("adopt", "--show")
        self.assertOk(res)
        (self.box.fake / "daemon-id").write_text("FAKE:DAEMON:1111")  # another daemon since
        before = self.listing()
        res = self.box.run("adopt", "--confirm", self.box.digest(res.stdout))
        self.assertOk(res, 1)
        self.assertIn("digest doesn't match", res.stderr)
        self.assertEqual(self.listing(), before)

    def test_undo_of_the_first_adoption_leaves_actions_refused(self):
        self.box.adopt()
        res = self.box.run("adopt", "--undo", "--show")
        self.assertOk(res)
        self.assertIn("leave the data directory unbound", res.stdout)
        res = self.box.run("adopt", "--undo", "--confirm", self.box.digest(res.stdout))
        self.assertOk(res)
        doc = json.loads((self.box.data / "target-binding.json").read_text())
        self.assertEqual((doc["state"], doc["generation"], doc["how"]), ("unbound", 2, "undo"))
        self.assertTrue((self.box.data / "instance.json").exists())
        res = self.box.run("build", "stack", "--services", "app")
        self.assertOk(res, 1)
        self.assertIn("the first adoption was undone", res.stderr)
        self.assertEqual(self.mutations(), [])

    def test_a_compose_without_no_env_resolution_still_adopts(self):
        env = {"FAKE_DOCKER_NO_ENV_RESOLUTION": "unknown"}
        res = self.box.run("adopt", "--show", **env)
        self.assertOk(res)
        self.assertIn("services' env_file paths: (unknown", res.stdout)
        self.assertOk(self.box.run("adopt", "--confirm", self.box.digest(res.stdout), **env))
        self.assertOk(self.box.run("build", "stack", "--services", "app", **env))

    def test_legacy_data_is_adopted_by_the_first_check(self):
        head = self.box.git(self.co, "rev-parse", "HEAD")
        (self.box.data / "state.json").write_text(json.dumps({"built": {"app": {
            "repo": str(self.co), "sha": head, "at": 1, "assumed": False, "tree": "", "image": "sha256:" + "a" * 64,
            "config": "", "modes": ""}}}))
        res = self.box.run("adopt", "--show")  # never adopts
        self.assertOk(res)
        self.assertFalse((self.box.data / "target-binding.json").exists())
        res = self.box.run("check")
        self.assertOk(res)
        self.assertIn("Adopted the Compose target automatically", res.stdout)
        doc = json.loads((self.box.data / "target-binding.json").read_text())
        self.assertEqual((doc["how"], doc["generation"]), ("auto-legacy", 1))
        self.assertTrue((self.box.data / "snapshot.json").exists())


class StorageChecks(SandboxTest):
    """Stage 3b on a bare interpreter: every command checks the data
    directory first and refuses (exit 2, named) before writing anything;
    outside a container nothing asks Docker."""

    def listing(self):
        import os

        root = self.box.data
        return {str(p.relative_to(root)): (os.lstat(p).st_mode, os.lstat(p).st_ino, os.lstat(p).st_mtime_ns)
                for p in [root, *sorted(root.rglob("*"))]}

    def test_unsafe_or_missing_data_directory_refuses_before_any_write(self):
        import os

        (self.box.data / "state.json").write_text("{}")
        os.chmod(self.box.data, 0o770)
        before = self.listing()
        for args in (["status", "--no-fetch"], ["set-password", "--username", "x"], ["build", "stack"],
                     ["sign-out", "--all"], ["unlock", "--all"]):
            with self.subTest(cmd=args[0]):
                res = self.box.run(*args, input="")
                self.assertOk(res, 2)
                self.assertIn("group- or world-writable", res.stderr)
        self.assertEqual(self.listing(), before)
        os.chmod(self.box.data, 0o700)
        os.symlink(self.box.data / "state.json", self.box.data / "users.json")
        res = self.box.run("set-password", "--username", "x", input="")
        self.assertOk(res, 2)
        self.assertIn("users.json in the data directory is a symbolic link", res.stderr)
        res = self.box.run("status", "--no-fetch", CONTROLLERD_DATA_DIR=str(self.box.tmp / "missing" / "data"))
        self.assertOk(res, 2)
        self.assertIn("install -d -m 700", res.stderr)
        self.assertFalse((self.box.tmp / "missing").exists())
        self.assertEqual(self.box.docker_calls(), [])


class SessionsAndLimits(SandboxTest):
    """sign-out and unlock (and set-password leaving session records alone)
    on a bare interpreter: stdlib only, through the data directory's checks."""

    KEY_A, KEY_B, KEY_C = "a" * 64, "b" * 64, "c" * 64

    def write(self, name, doc) -> None:
        path = self.box.data / name
        path.write_text(json.dumps(doc))
        path.chmod(0o600)

    def write_sessions(self) -> None:
        rec = {"fp": "f", "created": 1, "seen": 1, "ip": "192.0.2.1", "ua": "x"}
        self.write("sessions.json", {"sessions": {
            self.KEY_A: dict(rec, u="owner"), self.KEY_B: dict(rec, u="owner"), self.KEY_C: dict(rec, u="other"),
            "not-a-key": dict(rec, u="owner"), "d" * 64: "malformed"}})

    def sessions(self) -> dict:
        return json.loads((self.box.data / "sessions.json").read_text())["sessions"]

    def limits(self) -> dict:
        return json.loads((self.box.data / "login_limits.json").read_text())

    def mode(self, name) -> int:
        return (self.box.data / name).stat().st_mode & 0o777

    def test_sign_out_one_user_then_everyone(self):
        self.write_sessions()
        res = self.box.run("sign-out", "--username", "owner")
        self.assertOk(res)
        self.assertIn("Signed out 2 sessions of owner.", res.stdout)
        self.assertEqual(sorted(self.sessions()), [self.KEY_C])  # malformed records dropped too
        self.assertEqual(self.mode("sessions.json"), 0o600)
        res = self.box.run("sign-out", "--all")
        self.assertOk(res)
        self.assertIn("Signed out 1 session of every user.", res.stdout)
        self.assertEqual(self.sessions(), {})
        self.assertEqual(self.box.docker_calls(), [])

    def test_sign_out_without_a_file_and_bad_options(self):
        res = self.box.run("sign-out", "--username", "nobody")
        self.assertOk(res)
        self.assertIn("Signed out 0 sessions of nobody.", res.stdout)
        for args in ([], ["--all", "--username", "owner"]):
            with self.subTest(args=args):
                self.assertOk(self.box.run("sign-out", *args), 2)
        self.assertEqual(self.box.docker_calls(), [])

    def test_set_password_leaves_the_records_to_lapse(self):
        # PR #43 (owner's call): set-password no longer deletes session
        # records; the new password's fingerprint already signs them out.
        self.write_sessions()
        before = (self.box.data / "sessions.json").read_bytes()
        res = self.box.run("set-password", "--username", "owner", input="a long enough password\n" * 2)
        self.assertOk(res)
        self.assertEqual((self.box.data / "sessions.json").read_bytes(), before)

    def test_unlock_records_normalized_requests(self):
        res = self.box.run("unlock", "--username", "Owner")
        self.assertOk(res)
        self.assertIn("within about 5 seconds", res.stdout)
        self.assertOk(self.box.run("unlock", "--client", "2001:db8::1"))
        self.assertOk(self.box.run("unlock", "--client", "2001:db8:1:2::1", CONTROLLERD_LOGIN_IPV6_PREFIX="48"))
        self.assertOk(self.box.run("unlock", "--client", "::ffff:192.0.2.7"))
        cleared = [(e["kind"], e["key"]) for e in self.limits()["cleared"]]
        self.assertEqual(cleared, [("user", "user:owner"), ("client", "ip:2001:db8::/64"),
                                   ("client", "ip:2001:db8:1::/48"), ("client", "ip:192.0.2.7")])
        self.assertEqual(self.mode("login_limits.json"), 0o600)
        self.assertOk(self.box.run("unlock", "--all"))
        self.assertEqual(self.limits()["cleared"][-1]["kind"], "all")
        self.assertEqual(self.box.docker_calls(), [])

    def test_unlock_drops_the_named_keys_saved_attempts(self):
        self.write("login_limits.json", {"version": 1, "clients": {"ip:192.0.2.7": [1.0], "ip:192.0.2.8": [1.0]},
                                         "users": {"user:owner": [1.0], "user:other": [1.0]}})
        self.assertOk(self.box.run("unlock", "--username", "OWNER"))
        self.assertOk(self.box.run("unlock", "--client", "192.0.2.7"))
        saved = self.limits()
        self.assertEqual((sorted(saved["users"]), sorted(saved["clients"])), (["user:other"], ["ip:192.0.2.8"]))
        self.assertOk(self.box.run("unlock", "--all"))
        saved = self.limits()
        self.assertEqual((saved["users"], saved["clients"]), ({}, {}))

    def test_unlock_refuses_bad_input(self):
        for args in ([], ["--all", "--client", "192.0.2.1"], ["--client", "not an address"],
                     ["--username", "x" * 200], ["--username", ""]):
            with self.subTest(args=args):
                self.assertOk(self.box.run("unlock", *args), 2)
        self.assertFalse((self.box.data / "login_limits.json").exists())


def _code(secret: str, t: float) -> str:
    """RFC 6238 (SHA1, 6 digits, 30 s), written here independently of controllerd."""
    import base64
    import hashlib
    import hmac
    import struct

    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", int(t // 30)), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    return str((struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000).zfill(6)


class TwoFactorAndAudit(SandboxTest):
    """controllerd totp and controllerd audit on a bare interpreter."""

    PASSWORD = "a long enough password"
    SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"

    def setUp(self) -> None:
        super().setUp()
        self.assertOk(self.box.run("set-password", "--username", "owner", input=f"{self.PASSWORD}\n" * 2))

    def totp_doc(self) -> dict:
        return json.loads((self.box.data / "totp.json").read_text())

    def write(self, name, text) -> None:
        path = self.box.data / name
        path.write_text(text)
        path.chmod(0o600)

    def audit(self, *args) -> list:
        res = self.box.run("audit", "--json", *args)
        self.assertOk(res)
        return [json.loads(line) for line in res.stdout.splitlines()]

    def enable_with_secret(self, *extra):
        import time

        return self.box.run("totp", "enable", "--username", "owner", "--secret", self.SECRET,
                            "--code", _code(self.SECRET, time.time()), *extra)

    def test_enable_asks_for_a_code_on_the_terminal_and_prints_recovery_codes_once(self):
        import time

        self.write("sessions.json", json.dumps({"sessions": {"a" * 64: {
            "u": "owner", "fp": "f", "created": 1, "seen": 1, "ip": "192.0.2.1", "ua": "x"}}}))
        proc = subprocess.Popen([sys.executable, "-m", "controllerd", "totp", "enable", "--username", "owner"],
                                cwd=self.box.tmp, env=self.box.env(), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            uri = ""
            while not uri:
                line = proc.stdout.readline()
                self.assertTrue(line, "no setup link printed")
                if "otpauth://totp/" in line:
                    uri = line.strip()
            self.assertRegex(uri, r"^otpauth://totp/controllerd:owner\?secret=[A-Z2-7]{32}&issuer=controllerd$")
            secret = uri.split("secret=")[1].split("&")[0]
            out, err = proc.communicate(_code(secret, time.time()) + "\n", timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("Two-factor sign-in turned on for owner.", out)
        self.assertIn("Signed out 1 session of owner.", out)
        codes = re.findall(r"^\s+([2-9a-z]{5}-[2-9a-z]{5})$", out, re.M)
        self.assertEqual(len(codes), 10)
        entry = self.totp_doc()["users"]["owner"]
        self.assertEqual(entry["secret"], secret)
        self.assertEqual(len(entry["recovery"]), 10)
        raw = (self.box.data / "totp.json").read_text()
        for code in codes:
            self.assertNotIn(code, raw)
        self.assertEqual((self.box.data / "totp.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.box.data / "sessions.json").read_text())["sessions"], {})
        # status never shows the secret or the codes
        res = self.box.run("totp", "status")
        self.assertOk(res)
        self.assertIn("owner: on since", res.stdout)
        self.assertIn("10 recovery codes left", res.stdout)
        self.assertNotIn(secret, res.stdout)
        self.assertEqual(self.box.docker_calls(), [])

    def test_a_wrong_code_stores_nothing(self):
        res = self.box.run("totp", "enable", "--username", "owner", input="000000\n111111\n222222\n")
        self.assertOk(res, 1)
        self.assertIn("NOT turned on", res.stderr)
        self.assertFalse((self.box.data / "totp.json").exists())
        res = self.box.run("totp", "enable", "--username", "owner", "--secret", self.SECRET, "--code", "abc")
        self.assertOk(res, 1)
        self.assertFalse((self.box.data / "totp.json").exists())

    def test_enable_refusals(self):
        for args, code in ((["--username", "nobody"], 2), (["--username", "owner", "--code", "123456"], 2),
                           (["--username", "owner", "--secret", "not base32!", "--code", "123456"], 2)):
            with self.subTest(args=args):
                self.assertOk(self.box.run("totp", "enable", *args), code)
        self.assertOk(self.enable_with_secret())
        res = self.box.run("totp", "enable", "--username", "owner", input="")
        self.assertOk(res, 2)
        self.assertIn("--replace", res.stderr)
        import time

        other = "KRSXG5CTMVRXEZLUKRSXG5CTMVRXEZLU"
        res = self.box.run("totp", "enable", "--username", "owner", "--replace", "--secret", other, "--code",
                           _code(other, time.time()))
        self.assertOk(res)
        self.assertIn("Two-factor sign-in replaced for owner.", res.stdout)
        self.assertEqual(self.totp_doc()["users"]["owner"]["secret"], other)

    def test_recovery_codes_disable_and_status(self):
        self.assertOk(self.enable_with_secret())
        before = self.totp_doc()["users"]["owner"]["recovery"]
        res = self.box.run("totp", "recovery-codes", "--username", "owner")
        self.assertOk(res)
        self.assertEqual(len(re.findall(r"^\s+[2-9a-z]{5}-[2-9a-z]{5}$", res.stdout, re.M)), 10)
        self.assertFalse(set(before) & set(self.totp_doc()["users"]["owner"]["recovery"]))
        self.assertOk(self.box.run("totp", "recovery-codes", "--username", "nobody"), 2)
        self.assertOk(self.box.run("totp", "disable", "--username", "owner"))
        self.assertNotIn("owner", self.totp_doc()["users"])
        res = self.box.run("totp", "disable", "--username", "owner")
        self.assertOk(res)
        self.assertIn("nothing changed", res.stdout)
        res = self.box.run("totp", "status")
        self.assertIn("owner: off", res.stdout)

    def test_a_damaged_entry_and_an_unreadable_file(self):
        self.write("totp.json", json.dumps({"users": {"owner": {"secret": "x"}}}))
        res = self.box.run("totp", "status")
        self.assertOk(res)
        self.assertIn("owner: DAMAGED entry", res.stdout)
        self.assertOk(self.box.run("totp", "recovery-codes", "--username", "owner"), 1)
        self.assertOk(self.box.run("totp", "enable", "--username", "owner", input=""), 2)  # needs --replace
        self.write("totp.json", "{not json")
        for args in (["status"], ["disable", "--username", "owner"], ["recovery-codes", "--username", "owner"]):
            with self.subTest(args=args):
                res = self.box.run("totp", *args)
                self.assertOk(res, 1)
                self.assertIn("not valid JSON", res.stderr)
        self.assertEqual((self.box.data / "totp.json").read_text(), "{not json")  # never rewritten

    def test_the_audit_log_on_a_bare_interpreter(self):
        self.assertOk(self.enable_with_secret())
        self.assertOk(self.box.run("sign-out", "--username", "owner"))
        self.assertOk(self.box.run("unlock", "--all"))
        self.assertOk(self.box.run("totp", "disable", "--username", "owner"))
        with open(self.box.data / "audit.log", "ab") as fh:
            fh.write(b"not json\n{\"t\": \"x\"}\n")
        self.assertOk(self.box.run("set-password", "--username", "other", input=f"{self.PASSWORD}\n" * 2))
        found = self.audit()
        self.assertEqual([e["event"] for e in found],
                         ["password_set", "totp_disabled", "unlock", "signout_everywhere", "totp_enabled",
                          "password_set"])
        self.assertTrue(all(e["client"] == "cli" for e in found))
        self.assertEqual(found[0]["user"], "other")
        self.assertEqual([e["event"] for e in self.audit("--user", "other")], ["password_set"])
        self.assertEqual(len(self.audit("--limit", "2")), 2)
        res = self.box.run("audit")
        self.assertOk(res)
        self.assertIn("totp_enabled  user=owner  client=cli", res.stdout)
        self.assertNotIn(self.SECRET, (self.box.data / "audit.log").read_text())
        self.assertEqual((self.box.data / "audit.log").stat().st_mode & 0o777, 0o600)
        for bad in ("0", "-1", "x"):
            with self.subTest(limit=bad):
                self.assertOk(self.box.run("audit", "--limit", bad), 2)
        self.assertEqual(self.box.docker_calls(), [])

    def test_audit_without_a_log(self):
        (self.box.data / "audit.log").unlink()  # setUp's set-password wrote one entry
        res = self.box.run("audit")
        self.assertOk(res)
        self.assertIn("No audit entries.", res.stdout)


class GitTrust(SandboxTest):
    """Stage 4a on a bare interpreter: the git overlay, credential URLs and
    the two settings, through the CLI (no third-party imports)."""

    SECRET = "bare-s3cr3t-password"

    def setUp(self) -> None:
        super().setUp()
        self.co = self.box.upstream()
        self.box.adopt()

    def test_the_overlay_needs_only_the_standard_library(self):
        code = ("import sys; from controllerd import gitpolicy, redact; env = gitpolicy.git_env(); "
                "keys = [env[f'GIT_CONFIG_KEY_{i}'] for i in range(int(env['GIT_CONFIG_COUNT']))]; "
                "print(' '.join(keys)); print(redact.clean('https://u:p@h/x')); "
                f"print(sorted(m for m in sys.modules if m.split('.')[0] in {WEB!r}))")
        res = subprocess.run([sys.executable, "-c", code], env=self.box.env(CONTROLLERD_GITHUB_SSH_REWRITE="1"),
                             capture_output=True, text=True, timeout=60)
        self.assertOk(res)
        keys, cleaned, web = res.stdout.splitlines()
        self.assertEqual(keys.split(), ["transfer.credentialsInUrl", "url.git@github.com:.insteadOf", "safe.directory"])
        self.assertEqual(cleaned, "https://***@h/x")
        self.assertEqual(web, "[]")

    def test_a_credential_url_is_refused_and_never_shown(self):
        self.box.git(self.co, "remote", "set-url", "origin", f"http://user:{self.SECRET}@127.0.0.1:9/x.git")
        res = self.box.run("check")
        self.assertOk(res)
        res2 = self.box.run("status", "--json")
        self.assertOk(res2)
        row = json.loads(res2.stdout)["repos"][0]
        self.assertIn("plaintext credentials", row["error"])
        for text in (res.stdout, res.stderr, res2.stdout, res2.stderr, (self.box.data / "snapshot.json").read_text()):
            self.assertNotIn(self.SECRET, text)
            self.assertNotIn("user:", text)

    def test_bad_git_settings_exit_2_naming_the_setting(self):
        for name, value, message in (
            ("CONTROLLERD_GITHUB_SSH_REWRITE", "sometimes-secretish", "CONTROLLERD_GITHUB_SSH_REWRITE must be a boolean"),
            ("CONTROLLERD_GIT_SAFE_DIRECTORIES", '["/opt/a", "secretish"]',
             "CONTROLLERD_GIT_SAFE_DIRECTORIES[1] must be an absolute path"),
            ("CONTROLLERD_GIT_SAFE_DIRECTORIES", '["*"]', "CONTROLLERD_GIT_SAFE_DIRECTORIES[0] would trust every"),
        ):
            with self.subTest(name=name, value=value):
                res = self.box.run("status", "--no-fetch", **{name: value})
                self.assertOk(res, 2)
                self.assertIn(f"controllerd: configuration error: {message}", res.stderr)
                self.assertNotIn("secretish", res.stderr)

    def test_ownership_is_reported_and_the_exact_path_trusts_it(self):
        foreign = {"GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
        res = self.box.run("status", "--json", "--no-fetch", **foreign)
        self.assertOk(res)
        skipped = json.loads(res.stdout)["skipped"]
        self.assertTrue(skipped and all("owned by another user" in s["reason"] for s in skipped), skipped)
        self.assertTrue(all("CONTROLLERD_GIT_SAFE_DIRECTORIES" in s["reason"] for s in skipped))
        res = self.box.run("status", "--json", "--no-fetch",
                           CONTROLLERD_GIT_SAFE_DIRECTORIES=json.dumps([os.path.realpath(self.co)]), **foreign)
        self.assertOk(res)
        snap = json.loads(res.stdout)
        self.assertEqual((snap["skipped"], [r["name"] for r in snap["repos"]]), ([], [str(self.co)]))


if __name__ == "__main__":
    unittest.main()
