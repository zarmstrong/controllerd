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
        self.assertEqual(self.mutations(), [["compose", "--profile", "*", "up", "-d", "--build", "--", "app"]])
        built = json.loads((self.box.data / "state.json").read_text())["built"]
        self.assertEqual(built["app"]["sha"], sha)

    def test_build(self):
        res = self.box.run("build", "stack", "--services", "web")
        self.assertOk(res)
        self.assertEqual(self.mutations(), [["compose", "--profile", "*", "up", "-d", "--build", "--", "web"]])

    def test_switch(self):
        self.box.git(self.co, "switch", "-q", "-c", "feature")
        self.box.push("app/x.txt", "new\n")
        res = self.box.run("switch", "stack", "--yes")
        self.assertOk(res)
        self.assertEqual(self.box.git(self.co, "branch", "--show-current"), "main")
        self.assertEqual(self.mutations()[-1][:6], ["compose", "--profile", "*", "up", "-d", "--build"])

    def test_pull(self):
        snapshot = json.loads((REPO / "tests" / "compat" / "fixtures" / "snapshot.json").read_text())
        self.box.data.mkdir()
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


class RunLock(SandboxTest):
    """A second process holding run.lock makes every acting command refuse."""

    def test_actions_refuse_while_another_run_holds_the_lock(self):
        co = self.box.upstream()
        self.box.data.mkdir()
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


if __name__ == "__main__":
    unittest.main()
