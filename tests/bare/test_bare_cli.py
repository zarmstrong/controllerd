"""The CLI on a bare interpreter: no third-party packages, no web imports,
no real Docker or network (stdlib unittest only; see tests/bare/__init__.py)."""

from __future__ import annotations

import fcntl
import importlib.util
import json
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
        self.assertEqual(self.mutations(),
                         [["compose", "--profile", "*", "up", "-d", "--build", "--remove-orphans=false", "--", "app"]])
        built = json.loads((self.box.data / "state.json").read_text())["built"]
        self.assertEqual(built["app"]["sha"], sha)

    def test_build(self):
        res = self.box.run("build", "stack", "--services", "web")
        self.assertOk(res)
        # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
        self.assertEqual(self.mutations(),
                         [["compose", "--profile", "*", "up", "-d", "--build", "--remove-orphans=false", "--", "web"]])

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
        # Reads still work, with the isolated environment.
        self.assertOk(self.box.run("status", "--no-fetch", **self.isolated))

    def test_isolated_update_with_project_and_files(self):
        sha = self.box.push("app/x.txt", "new\n")
        res = self.box.run("update", "--no-prompt", CONTROLLERD_COMPOSE_FILES=json.dumps([self.top]),
                           CONTROLLERD_COMPOSE_PROJECT="stack", **self.isolated)
        self.assertOk(res)
        self.assertEqual(self.box.git(self.co, "rev-parse", "HEAD"), sha)
        calls = self.box.docker_calls()
        compose = [c for c in calls if c[:1] == ["compose"]]
        prefix = ["compose", "-p", "stack", "-f", self.top, "--profile", "*"]
        self.assertTrue(compose and all(c[:len(prefix)] == prefix for c in compose), compose)
        # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
        up = prefix + ["up", "-d", "--build", "--remove-orphans=false", "--", "app"]
        self.assertIn(up, compose)
        # The live labels were read before the build.
        # Only containers Compose manages (config-hash: its getDefaultFilters).
        ps = ["ps", "-a", "-q", "--no-trunc", "--filter", "label=com.docker.compose.service",
              "--filter", "label=com.docker.compose.config-hash"]
        self.assertLess(calls.index(ps), calls.index(up))
        self.assertIn("Built and restarted: app", res.stdout)

    def test_labels_that_disagree_refuse(self):
        head = self.box.git(self.co, "rev-parse", "HEAD")
        remote = self.box.git(self.co, "rev-parse", "refs/remotes/origin/main")
        self.box.push("app/x.txt", "new\n")
        elsewhere = str(self.box.tmp / "elsewhere" / "docker-compose.yml")
        res = self.box.run("update", "--no-prompt", CONTROLLERD_COMPOSE_FILES=json.dumps([elsewhere]), **self.isolated)
        self.assertOk(res, 1)
        # The whole stack is checked before the fetch: the update itself is refused.
        self.assertIn("com.docker.compose.project.working_dir", res.stderr)
        self.assertIn("nothing was changed", res.stderr)
        self.assertEqual(self.box.git(self.co, "rev-parse", "HEAD"), head)
        self.assertEqual(self.box.git(self.co, "rev-parse", "refs/remotes/origin/main"), remote)
        res = self.box.run("build", "stack", "--services", "app", CONTROLLERD_COMPOSE_PROJECT="other",
                           CONTROLLERD_COMPOSE_FILES=json.dumps([self.top]), **self.isolated)
        self.assertOk(res, 1)
        self.assertIn("belongs to Compose project 'stack'", res.stdout)
        mutations = [c for c in self.box.docker_calls() if c[:1] == ["compose"] and
                     any(sub in c for sub in ("up", "build", "pull"))]
        self.assertEqual(mutations, [])


class RunLock(SandboxTest):
    """A second process holding run.lock makes every acting command refuse."""

    def test_actions_refuse_while_another_run_holds_the_lock(self):
        co = self.box.upstream()
        # The sandbox made it already (stage 3b: the CLI never creates it).
        (self.box.data / "run.lock").touch()
        self.box.push("app/x.txt", "new\n")
        head = self.box.git(co, "rev-parse", "HEAD")
        with open(self.box.data / "run.lock") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # another controllerd run, as far as the CLI can tell
            for args in (["update", "--no-prompt"], ["build", "stack"], ["switch", "stack", "--yes"],
                         ["pull", "db", "--yes"], ["check"], ["status"]):
                with self.subTest(cmd=args[0]):
                    res = self.box.run(*args)
                    self.assertOk(res, 75)
                    self.assertIn("another controllerd run is in progress", res.stderr)
        self.assertEqual(self.box.git(co, "rev-parse", "HEAD"), head)
        self.assertEqual(self.box.docker_calls(), [])
        # Released: the same command goes through.
        self.assertOk(self.box.run("build", "stack", "--services", "app"))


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
    """sign-out and unlock (and set-password's cleanup of session records)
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

    def test_set_password_deletes_that_users_records(self):
        self.write_sessions()
        res = self.box.run("set-password", "--username", "owner", input="a long enough password\n" * 2)
        self.assertOk(res)
        self.assertEqual(sorted(self.sessions()), [self.KEY_C])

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


if __name__ == "__main__":
    unittest.main()
