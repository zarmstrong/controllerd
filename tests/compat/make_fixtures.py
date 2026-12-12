#!/usr/bin/env python3
"""Regenerate tests/compat/fixtures/ from the current code (stdlib plus
controllerd's own dependencies: the session cookie comes from a real console
login, so the web stack must be importable, e.g. the project's .venv).

    .venv/bin/python tests/compat/make_fixtures.py --rewrite

ONLY for a deliberate, reviewed format change: the fixtures are the frozen
contracts of tests/compat/BASELINE, and the previous image must still read
what a new one writes (rollback). Regenerating needs an explicit
compatibility note in the PR (tests/compat/README.md). Without --rewrite
it writes into a temporary directory and lists what would change.

It runs no real docker (tests/fakes/fake_docker.py stands in), contacts no
network and writes only under the chosen output directory and a temporary
directory.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
sys.path.insert(0, str(HERE))

import layout  # noqa: E402

PASSWORD = "frozen password, 0123456789"
WRONG_PASSWORD = "frozen password, 0123456780"
SESSION_KEY = "frozen-session-key-" + "x" * 45
CSRF = "frozen-csrf-token"
SID = "frozen-session-id"  # the server-side session id a login puts in the cookie (sessions.py)


# -- itsdangerous' TimestampSigner as starlette uses it, in plain stdlib -------------
# An independent reimplementation of the old reader: the cookie a login
# issues must verify here, with the frozen key, timestamp and payload.

def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _unb64(data: bytes) -> bytes:
    return base64.urlsafe_b64decode(data + b"=" * (-len(data) % 4))


def sign_session(secret: str, payload: dict, timestamp: int) -> str:
    value = base64.b64encode(json.dumps(payload).encode("utf-8"))
    key = hashlib.sha1(b"itsdangerous.Signer" + b"signer" + secret.encode()).digest()  # django-concat
    ts = _b64(timestamp.to_bytes((timestamp.bit_length() + 7) // 8, "big"))
    signed = value + b"." + ts
    sig = _b64(hmac.new(key, signed, hashlib.sha1).digest())
    return (signed + b"." + sig).decode()


def verify_session(secret: str, cookie: str):
    """(payload, timestamp) of a session cookie, or ValueError if its
    signature doesn't verify with secret."""
    signed, _, sig = cookie.encode().rpartition(b".")
    key = hashlib.sha1(b"itsdangerous.Signer" + b"signer" + secret.encode()).digest()
    if not signed or not hmac.compare_digest(_b64(hmac.new(key, signed, hashlib.sha1).digest()), sig):
        raise ValueError("session cookie signature doesn't verify")
    value, _, ts = signed.rpartition(b".")
    return json.loads(base64.b64decode(value)), int.from_bytes(_unb64(ts), "big")


def frozen_time():
    return mock.patch("time.time", return_value=float(layout.FROZEN_TIME))


@contextlib.contextmanager
def frozen_login():
    """The clock and the random tokens a console login uses, frozen: the
    CSRF token and the session id (sessions.new_id)."""
    with frozen_time(), mock.patch("secrets.token_urlsafe", return_value=CSRF), \
            mock.patch("controllerd.sessions.new_id", return_value=SID):
        yield


def login_cookie(app, username: str, password: str) -> str:
    """The session cookie value a real console login issues (clock and CSRF
    token frozen): GET /login, then POST it with the form's token."""
    import re

    from fastapi.testclient import TestClient

    with frozen_login():
        with TestClient(app, base_url="https://testserver") as client:
            page = client.get("/login")
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
            r = client.post("/login", data={"username": username, "password": password, "csrf": csrf},
                            follow_redirects=False)
    if r.status_code != 303:
        raise RuntimeError(f"login failed: {r.status_code}")
    return r.headers["set-cookie"].partition("=")[2].split(";")[0]


def login_settings(data_dir: Path):
    from controllerd.config import Settings

    root = data_dir.parent
    return Settings(compose_dir=root / "compose", data_dir=data_dir, self_service="controllerd", in_container=False,
                    public_url="https://controllerd.example", discord_webhook_url="", check_interval=0,
                    fetch_timeout=30, cookie_secure=True, session_max_age=7 * 24 * 3600, repo_root=root / "opt",
                    allowed_hosts=["controllerd.example", "testserver"])  # TestClient's Host


def users_and_session(out: Path, tmp: Path, users_json: "Path | None" = None) -> None:
    """users.json (a new random salt), or the given one kept as it is (so
    session.json can be regenerated against the committed users.json), and
    the session cookie a login issues with it."""
    from controllerd import auth
    from controllerd.store import Store
    from controllerd.web import create_app

    store = Store(tmp / "users-data")
    if users_json is None:
        auth.Users(store).set_password("owner", PASSWORD)
    else:
        store.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(users_json, store.dir / "users.json")
        os.chmod(store.dir / "users.json", 0o600)
    (out / "users.json").write_bytes((store.dir / "users.json").read_bytes())
    (store.dir / "session.key").write_text(SESSION_KEY + "\n")
    encoded = json.loads((store.dir / "users.json").read_text())["users"]["owner"]
    fingerprint = auth._fingerprint(encoded)
    # The writer is the application's own login, not a reimplementation.
    cookie = login_cookie(create_app(login_settings(store.dir), start_scheduler=False), "owner", PASSWORD)
    payload, timestamp = verify_session(SESSION_KEY, cookie)  # the old reader accepts it
    if timestamp != layout.FROZEN_TIME or cookie != sign_session(SESSION_KEY, payload, timestamp):
        raise RuntimeError("the login cookie doesn't round-trip through the stdlib signer")
    session = {
        "username": "owner", "password": PASSWORD, "wrong_password": WRONG_PASSWORD, "fingerprint": fingerprint,
        "session_key": SESSION_KEY, "timestamp": layout.FROZEN_TIME, "payload": payload, "sid": SID,
        "cookie": cookie,
        "cookie_name": "controllerd_session", "cookie_path": "/", "samesite": "strict", "httponly": True,
        "default_max_age": 7 * 24 * 3600, "default_secure": True,
    }
    (out / "session.json").write_text(json.dumps(session, indent=2) + "\n")
    (out / "session.key").write_text(SESSION_KEY + "\n")


def state(out: Path, tmp: Path) -> None:
    from controllerd import engine
    from controllerd.store import Store

    store = Store(tmp / "state-data")
    sha = "1" * 40
    with frozen_time():
        store.record_build("app", "/fixture/opt/stack", sha, tree="", image="sha256:" + "a" * 64,
                           config="0123456789abcdef", modes="f" * 32)
        store.record_build("web", "/fixture/opt/stack", sha, assumed=True, tree="e" * 64,
                           image="sha256:" + "b" * 64, config="fedcba9876543210", modes="0" * 32)
        store.record_build("side", "/fixture/opt/side", sha, tree=engine.CHANGED_DURING_BUILD,
                           image="sha256:" + "c" * 64, config="", modes="")
        store.set_builds({"worker": {"repo": "/fixture/opt/stack", "sha": sha, "at": layout.FROZEN_TIME,
                                     "assumed": False, "tree": engine.INCOMPLETE, "image": "", "config": "",
                                     "modes": ""}})
    (out / "state.json").write_bytes((store.dir / "state.json").read_bytes())
    sentinels = {"INCOMPLETE": engine.INCOMPLETE, "CHANGED_DURING_BUILD": engine.CHANGED_DURING_BUILD}
    (out / "sentinels.json").write_text(json.dumps(sentinels, indent=2, sort_keys=True) + "\n")


def compose(out: Path) -> None:
    import subprocess

    from controllerd.dockerctl import Docker

    config = layout.compose_config()
    (out / "compose_config.json").write_text(json.dumps(config, indent=2, sort_keys=True) + "\n")
    (out / "compose_environment.txt").write_text(layout.COMPOSE_ENVIRONMENT)
    d = Docker("/fixture/compose")

    def fake(*args, **kw):
        text = layout.COMPOSE_ENVIRONMENT if "--environment" in args else json.dumps(config)
        return subprocess.CompletedProcess(args, 0, text, "")

    d._compose = fake
    services = d.compose_services()
    golden = {"services": services, "config_snapshot": d.config_snapshot(services), "environment": d.compose_env()}
    (out / "compose_services.json").write_text(json.dumps(golden, indent=2, sort_keys=True) + "\n")


def fingerprints(out: Path, tmp: Path) -> None:
    from controllerd import engine
    from controllerd.gitrepo import Git

    repo = layout.make_fingerprint_repo(tmp / "fingerprints")
    env = layout.git_env(tmp / "fingerprints" / "gitenv")
    with mock.patch.dict(os.environ, env, clear=True):
        g = Git(str(repo))
        golden = {
            "paths": layout.FINGERPRINT_PATHS,
            "tree": g.tree_fingerprint(layout.FINGERPRINT_PATHS, layout.fingerprint_ignores(repo)),
            "modes": g.mode_fingerprint(layout.FINGERPRINT_PATHS),
            "tree_clean_paths": g.tree_fingerprint(["README.md"]),
            "secrets_missing": engine._secrets_signature(["/nonexistent/fixture-secret"]),
            "secrets_none": engine._secrets_signature([]),
        }
    (out / "fingerprints.json").write_text(json.dumps(golden, indent=2, sort_keys=True) + "\n")


def snapshot_and_notices(out: Path, tmp: Path) -> None:
    from controllerd import notify
    from controllerd.config import Settings

    root = tmp / "deploy"
    paths = layout.make_deployment(root)
    layout.write_fake_docker(tmp / "fake", paths)
    layout.install_fake_docker(tmp / "fakebin")
    settings = Settings(compose_dir=root / "compose", data_dir=root / "data", self_service="controllerd",
                        in_container=False, public_url="https://controllerd.example", discord_webhook_url="",
                        check_interval=0, fetch_timeout=30, cookie_secure=True, session_max_age=3600,
                        repo_root=paths["opt"],
                        # The baseline's (and the owner's) behaviour: compose
                        # with controllerd's environment, its own file discovery.
                        compose_env_mode="inherit")
    (root / "compose").mkdir()
    env = dict(paths["env"], PATH=f"{tmp / 'fakebin'}{os.pathsep}{os.environ.get('PATH', '')}",
               FAKE_DOCKER_DIR=str(tmp / "fake"), DOCKER_HOST="unix:///nonexistent/make-fixtures.sock")
    with mock.patch.dict(os.environ, env, clear=True):
        snap = layout.check_snapshot(settings, root)
        helper(out, settings, paths, root)
    (out / "snapshot.json").write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
    old = {k: v for k, v in snap.items() if k not in ("images", "images_error")}
    # Old-style: written before commits kept their message body either.
    old["repos"] = [dict(r, incoming=[{k: v for k, v in c.items() if k != "body"} for c in r.get("incoming") or []])
                    for r in old.get("repos") or []]
    (out / "snapshot_old.json").write_text(json.dumps(old, indent=2, sort_keys=True) + "\n")
    _, record = notify.pending(snap, {})
    record[notify.SEEN_AT] = snap["started_at"]
    (out / "notified.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")


def helper(out: Path, settings, paths: dict, root: Path) -> None:
    """The self-update helper's `docker run` argv (ops.py) and the variables
    it must never pass through."""
    from controllerd import ops

    settings.in_container = True
    golden = {}
    for clean in (False, True):
        argv, _ = layout.helper_argv(settings, str(paths["stack"]), require_clean=clean)
        golden["require_clean" if clean else "plain"] = layout.normalize(argv, root)
    golden["container_env"] = sorted(ops._CONTAINER_ENV)
    golden["helper_set"] = sorted(ops._HELPER_SET)
    golden["self_update_wait"] = ops.SELF_UPDATE_WAIT
    settings.in_container = False
    (out / "helper.json").write_text(json.dumps(golden, indent=2, sort_keys=True) + "\n")


def jobs(out: Path) -> None:
    from controllerd.jobs import FAILED, RUNNING, SUCCEEDED, Job

    records = [
        Job(id="20260921090000-abc123", kind="update", title="Update stack", user="owner", repo="/fixture/opt/stack",
            status=SUCCEEDED, created=1790000000.5, started=1790000001.0, finished=1790000060.25, summary="built app"),
        Job(id="20260921100000-def456", kind="check", title="Check", user="owner", status=FAILED,
            created=1790003600.0, started=1790003600.5, finished=1790003601.0, summary="fetch failed"),
        Job(id="20260921110000-0a1b2c", kind="build", title="Build side", user="owner", repo="/fixture/opt/side",
            status=RUNNING, created=1790007200.0, started=1790007200.5),
    ]
    (out / "jobs.json").write_text(json.dumps([j.to_dict() for j in records], indent=2, sort_keys=True) + "\n")


def cli_contract() -> dict:
    import argparse as _argparse

    from controllerd import cli

    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, _argparse._SubParsersAction))
    commands = {}
    for name, sp in sub.choices.items():
        options = []
        for a in sp._actions:
            if isinstance(a, _argparse._HelpAction):
                continue
            options.append({
                "dest": a.dest, "flags": list(a.option_strings), "default": a.default, "required": a.required,
                "nargs": a.nargs, "type": getattr(a.type, "__name__", None), "kind": type(a).__name__,
                "hidden": a.help == _argparse.SUPPRESS, "handler": sp.get_default("fn").__name__,
            })
        commands[name] = options
    top = [{"dest": a.dest, "flags": list(a.option_strings)} for a in parser._actions]
    return {"prog": parser.prog, "top": top, "commands": commands}


def cli(out: Path) -> None:
    (out / "cli.json").write_text(json.dumps(cli_contract(), indent=2, sort_keys=True) + "\n")


def generate(out: Path, users_json: "Path | None" = None) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        users_and_session(out, tmp, users_json)
        state(out, tmp)
        compose(out)
        fingerprints(out, tmp)
        snapshot_and_notices(out, tmp)
        jobs(out)
        cli(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--rewrite", action="store_true", help="overwrite tests/compat/fixtures (a reviewed format change)")
    p.add_argument("--only", action="append", metavar="NAME", default=[],
                   help="consider only this fixture (repeatable); unless users.json is one of them, the committed "
                        "users.json is kept and session.json is made against it")
    args = p.parse_args(argv)
    if args.only and "users.json" in args.only and "session.json" not in args.only:
        # A new users.json has a new random salt: the committed session.json
        # (its fingerprint and cookie) must be made against it in the same run.
        print("make_fixtures: --only users.json needs --only session.json too (it is made against users.json)",
              file=sys.stderr)
        return 2
    if "PYTEST_CURRENT_TEST" in os.environ:
        print("make_fixtures: not under pytest", file=sys.stderr)
        return 3
    committed_users = layout.FIXTURES / "users.json"
    keep_users = bool(args.only) and "users.json" not in args.only and committed_users.exists()
    with tempfile.TemporaryDirectory() as t:
        new = Path(t) / "fixtures"
        with contextlib.redirect_stdout(io.StringIO()):
            generate(new, committed_users if keep_users else None)
        unknown = sorted(set(args.only) - {f.name for f in new.iterdir()})
        if unknown:
            print("make_fixtures: no such fixture: " + ", ".join(unknown), file=sys.stderr)
            return 2
        chosen = [f for f in sorted(new.iterdir()) if not args.only or f.name in args.only]
        changed = [
            f.name for f in chosen
            if not (layout.FIXTURES / f.name).exists() or (layout.FIXTURES / f.name).read_bytes() != f.read_bytes()
        ]
        print("differs from the committed fixtures: " + (", ".join(changed) or "nothing"))
        if not keep_users:
            print("(users.json and session.json differ on every run: a new random salt)")
        if args.rewrite:
            layout.FIXTURES.mkdir(exist_ok=True)
            for f in chosen:
                shutil.copyfile(f, layout.FIXTURES / f.name)
            print(f"rewrote {', '.join(f.name for f in chosen)} in {layout.FIXTURES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
