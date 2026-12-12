"""Frozen on-disk formats of data_dir: users.json, session.key and the session
cookie, state.json build records, snapshot.json, jobs.json, notified.json,
plus the hashes and fingerprints stored in them. See tests/compat/README.md."""

import base64
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from controllerd import auth, cli, engine, notify
from controllerd.config import Settings
from controllerd.dockerctl import Docker
from controllerd.gitrepo import Git
from controllerd.jobs import FINISHED, INTERRUPTED, Job, JobManager
from controllerd.store import Store

from . import layout
from ._golden import check, check_true, fixture_path, load

STATE_KEYS = {"repo", "sha", "at", "assumed", "tree", "image", "config", "modes"}


def data_settings(tmp_path, **kw):
    values = dict(compose_dir=tmp_path / "compose", data_dir=tmp_path / "data", self_service="controllerd",
                  in_container=False, public_url="https://controllerd.example", discord_webhook_url="",
                  check_interval=0, fetch_timeout=30, cookie_secure=True, session_max_age=7 * 24 * 3600,
                  repo_root=tmp_path / "opt",
                  # The Host TestClient sends (base_url https://testserver), besides the public URL's.
                  allowed_hosts=["controllerd.example", "testserver"],
                  # As the owner runs it: compose with controllerd's environment
                  # and its own file discovery (the baseline's behaviour).
                  compose_env_mode="inherit")
    values.update(kw)
    return Settings(**values)


def frozen_data_dir(tmp_path) -> Path:
    data = tmp_path / "data"
    data.mkdir(mode=0o700, parents=True)
    for name in ("users.json", "session.key"):
        shutil.copyfile(fixture_path(name), data / name)
    return data


# -- users.json ---------------------------------------------------------------------

def test_users_json_frozen_hash_verifies(tmp_path):
    session = load("session.json")
    data = frozen_data_dir(tmp_path)
    users = auth.Users(Store(data))
    check("users.json: frozen scrypt hash verifies with the frozen password",
          users.authenticate(session["username"], session["password"]), session["fingerprint"])
    check("users.json: a wrong password is rejected", users.authenticate(session["username"], session["wrong_password"]), None)
    check("users.json: session fingerprint of the stored hash", users.fingerprint(session["username"]),
          session["fingerprint"])


def test_users_json_shape_and_hash_format(tmp_path):
    frozen = load("users.json")
    check("users.json wrapper: {\"users\": {name: hash}}", sorted(frozen), ["users"])
    store = Store(tmp_path / "data")
    auth.Users(store).set_password("someone", "a new password of length")
    written = json.loads((store.dir / "users.json").read_text())
    check("users.json wrapper written by set_password", sorted(written), sorted(frozen))
    fmt = re.compile(r"^scrypt\$32768\$8\$1\$[A-Za-z0-9+/]{22}==\$[A-Za-z0-9+/]{43}=$")
    for name, encoded in [*frozen["users"].items(), *written["users"].items()]:
        check_true("users.json hash encoding scrypt$N$r$p$salt$digest (N=2^15, r=8, p=1)", bool(fmt.match(encoded)),
                   f"{name}: {encoded}")
    check("users.json file mode", (store.dir / "users.json").stat().st_mode & 0o777, 0o600)
    check("users.json is written key-sorted with indent=2",
          (store.dir / "users.json").read_text(), json.dumps(written, indent=2, sort_keys=True))


def test_password_change_revokes_sessions(tmp_path):
    session = load("session.json")
    users = auth.Users(Store(frozen_data_dir(tmp_path)))
    users.set_password(session["username"], "another password, long enough")
    check_true("password change changes the session fingerprint (signs sessions out)",
               users.fingerprint(session["username"]) != session["fingerprint"])
    check("old password no longer verifies", users.authenticate(session["username"], session["password"]), None)


# -- session.key and the session cookie ----------------------------------------------

def _app(tmp_path, **kw):
    from controllerd.web import create_app

    frozen_data_dir(tmp_path)
    return create_app(data_settings(tmp_path, **kw), start_scheduler=False)


def seed_session(tmp_path, session, created=None):
    """The server-side record of the frozen cookie's session (sessions.json),
    signed in now (or at `created`), made through the console's own API:
    the cookie is only accepted while its record exists."""
    from controllerd import sessions

    store = Store(tmp_path / "data")
    with mock.patch("controllerd.sessions.new_id", return_value=session["sid"]):
        sid = sessions.Sessions(store, clock=(lambda: created) if created is not None else None).create(
            session["username"], session["fingerprint"], "127.0.0.1", "frozen")
    assert sid == session["payload"]["sid"]
    return sessions.key_of(sid)


@contextlib.contextmanager
def signer_clock(ts):
    with mock.patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=ts):
        yield


def test_session_key_file_is_read_as_is(tmp_path):
    session = load("session.json")
    store = Store(frozen_data_dir(tmp_path))
    check("session.key: one line, the key", store.session_secret(), session["session_key"])
    check("session.key unchanged by reading", (store.dir / "session.key").read_bytes(),
          fixture_path("session.key").read_bytes())


def test_frozen_cookie_is_accepted(tmp_path):
    from fastapi.testclient import TestClient

    session = load("session.json")
    app = _app(tmp_path)
    seed_session(tmp_path, session)
    with TestClient(app, base_url="https://testserver") as client:
        client.cookies.set(session["cookie_name"], session["cookie"])
        with signer_clock(session["timestamp"] + 60):
            page = client.get("/", follow_redirects=False)
        check("frozen session cookie signs in (key, signer, payload keys u/fp/csrf/t/sid)", page.status_code, 200)
        with signer_clock(session["timestamp"] + session["default_max_age"] + 10):
            expired = client.get("/", follow_redirects=False)
        check("session cookie lapses after max-age", expired.status_code, 303)
    tampered = session["cookie"][:-2] + ("AA" if not session["cookie"].endswith("AA") else "BB")
    tampered_app = _app(tmp_path / "2")
    seed_session(tmp_path / "2", session)
    with TestClient(tampered_app, base_url="https://testserver") as client:
        client.cookies.set(session["cookie_name"], tampered)
        with signer_clock(session["timestamp"] + 60):
            check("a tampered cookie is refused", client.get("/", follow_redirects=False).status_code, 303)


def test_frozen_cookie_rejected_after_password_change(tmp_path):
    from fastapi.testclient import TestClient

    session = load("session.json")
    app = _app(tmp_path)
    seed_session(tmp_path, session)
    auth.Users(Store(tmp_path / "data")).set_password(session["username"], "another password, long enough")
    with TestClient(app, base_url="https://testserver") as client:
        client.cookies.set(session["cookie_name"], session["cookie"])
        with signer_clock(session["timestamp"] + 60):
            check("password change signs out existing cookies", client.get("/", follow_redirects=False).status_code, 303)


def test_same_payload_same_cookie_serialization(tmp_path):
    from starlette.middleware.sessions import SessionMiddleware

    session = load("session.json")
    app = _app(tmp_path)
    mw = next(m for m in app.user_middleware if m.cls is SessionMiddleware)
    kwargs = dict(mw.kwargs)
    check("session middleware settings", {k: kwargs[k] for k in ("session_cookie", "max_age", "same_site", "https_only")},
          {"session_cookie": session["cookie_name"], "max_age": session["default_max_age"],
           "same_site": session["samesite"], "https_only": session["default_secure"]})
    signer = SessionMiddleware(None, **kwargs).signer
    data = base64.b64encode(json.dumps(session["payload"]).encode("utf-8"))
    with signer_clock(session["timestamp"]):
        check("session cookie serialization for the frozen payload", signer.sign(data).decode(), session["cookie"])


def test_login_issues_the_frozen_cookie(tmp_path):
    """The application's own writer: a real console login (clock, random
    CSRF token and session id frozen) issues exactly the committed cookie,
    which the old reader (an independent stdlib TimestampSigner) verifies to
    the committed payload and timestamp. The payload keeps the keys the
    previous image reads (u, fp, csrf, t) exactly as they were, and adds sid,
    which the previous image ignores."""
    from controllerd import sessions

    from .make_fixtures import login_cookie, verify_session

    session = load("session.json")
    cookie = login_cookie(_app(tmp_path), session["username"], session["password"])
    check("session cookie issued by a console login (payload fields, serialization, signature)",
          cookie, session["cookie"])
    check("login cookie as the old reader decodes it (payload u/fp/csrf/t/sid, timestamp)",
          verify_session(session["session_key"], cookie), (session["payload"], session["timestamp"]))
    payload = session["payload"]
    check("the previous image's keys, unchanged", {k: payload[k] for k in ("u", "fp", "csrf", "t")},
          {"u": session["username"], "fp": session["fingerprint"], "csrf": "frozen-csrf-token",
           "t": session["timestamp"]})
    check("the session id the cookie carries", payload["sid"], session["sid"])
    # The login wrote the session's record: only the hash of the id, never the id.
    raw = (tmp_path / "data" / sessions.FILE).read_text()
    check_true("sessions.json holds the id's hash, not the id",
               sessions.key_of(session["sid"]) in raw and session["sid"] not in raw, raw)


def test_cookie_without_a_session_id_is_signed_out(tmp_path):
    """Every cookie from before server-side sessions (u/fp/csrf/t, no sid)
    is signed out by this console, though its signature and fingerprint
    are still good (one sign-in after the deploy); the previous image's
    reader still accepts it (rollback)."""
    from fastapi.testclient import TestClient

    from .make_fixtures import sign_session, verify_session

    session = load("session.json")
    old_payload = {k: v for k, v in session["payload"].items() if k != "sid"}
    old_cookie = sign_session(session["session_key"], old_payload, session["timestamp"])
    check("the old reader accepts a cookie without sid", verify_session(session["session_key"], old_cookie),
          (old_payload, session["timestamp"]))
    app = _app(tmp_path)
    seed_session(tmp_path, session)  # a live record exists, but this cookie names none
    with TestClient(app, base_url="https://testserver") as client:
        client.cookies.set(session["cookie_name"], old_cookie)
        with signer_clock(session["timestamp"] + 60):
            r = client.get("/", follow_redirects=False)
        check("a cookie without sid is signed out", (r.status_code, r.headers.get("location")), (303, "/login"))


def test_stdlib_session_verifier():
    from .make_fixtures import sign_session, verify_session

    payload = {"u": "x", "t": 5}
    cookie = sign_session("key", payload, 1_790_000_000)
    assert verify_session("key", cookie) == (payload, 1_790_000_000)
    with pytest.raises(ValueError):
        verify_session("other key", cookie)
    with pytest.raises(ValueError):
        verify_session("key", cookie[:-1] + ("A" if cookie[-1] != "A" else "B"))


def test_cookie_attributes(tmp_path):
    from fastapi.testclient import TestClient

    session = load("session.json")
    with TestClient(_app(tmp_path), base_url="https://testserver") as client:
        page = client.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        r = client.post("/login", data={"username": session["username"], "password": session["password"],
                                        "csrf": csrf}, follow_redirects=False)
    check("login with the frozen credentials", r.status_code, 303)
    cookie = r.headers["set-cookie"]
    name, _, rest = cookie.partition("=")
    attrs = sorted(a.strip().lower() for a in rest.split(";")[1:])
    check("session cookie name", name, session["cookie_name"])
    check("session cookie attributes",
          attrs, sorted([f"path={session['cookie_path']}", f"max-age={session['default_max_age']}", "httponly",
                         f"samesite={session['samesite']}", "secure"]))


def test_cookie_settings_defaults(monkeypatch):
    session = load("session.json")
    for name in ("CONTROLLERD_COOKIE_SECURE", "CONTROLLERD_SESSION_MAX_AGE"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    check("cookie defaults (Secure, 7-day max-age)", (s.cookie_secure, s.session_max_age),
          (session["default_secure"], session["default_max_age"]))


# -- state.json -------------------------------------------------------------------------

def test_sentinels():
    check("state.json tree sentinels", {"INCOMPLETE": engine.INCOMPLETE, "CHANGED_DURING_BUILD": engine.CHANGED_DURING_BUILD},
          load("sentinels.json"))


def test_state_json_bytes(tmp_path):
    frozen = load("state.json")
    store = Store(tmp_path / "data")
    with mock.patch("time.time", return_value=float(layout.FROZEN_TIME)):
        for service, rec in frozen["built"].items():
            if rec["tree"] == engine.INCOMPLETE:
                store.set_builds({service: dict(rec)})
            else:
                store.record_build(service, rec["repo"], rec["sha"], assumed=rec["assumed"], tree=rec["tree"],
                                   image=rec["image"], config=rec["config"], modes=rec["modes"])
    check("state.json bytes (records keyed by plain service name, key-sorted, indent=2)",
          (store.dir / "state.json").read_text(), fixture_path("state.json").read_text())
    check("state.json file mode", (store.dir / "state.json").stat().st_mode & 0o777, 0o600)
    check("frozen records read back", Store(store.dir).built(), frozen["built"])
    for service, rec in frozen["built"].items():
        check(f"state.json record fields ({service})", set(rec), STATE_KEYS)


def test_build_writes_frozen_record_shape(settings, docker_for):
    from controllerd.ops import Ops

    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker_for())
    assert ops.build(ops.find("checkout"), ["app"])
    built = store.built()
    check("state.json keys are plain service names", sorted(built), ["app"])
    check("state.json record fields written by a build", set(built["app"]), STATE_KEYS)


OLD_IMAGE = 1.0  # an image older than every commit: without a usable record, it's stale
NEW_IMAGE = 4_102_444_800.0  # 2100: without a record, the age fallback calls it current


def test_frozen_records_are_used_by_staleness(tmp_path, monkeypatch):
    """stale_services() on the frozen layout repo, fed the records an old
    image wrote (state.json, fields as frozen; only the checkout path and
    commit are this run's, and the tree/modes fingerprints are the frozen
    ones of this layout from fingerprints.json)."""
    if os.path.isfile("/etc/gitattributes"):
        pytest.skip("/etc/gitattributes makes git normalize: the frozen layout assumes it doesn't")
    golden, built = load("fingerprints.json"), load("state.json")["built"]
    repo = layout.make_fingerprint_repo(tmp_path)
    for k, v in layout.git_env(tmp_path / "gitenv").items():
        monkeypatch.setenv(k, v)
    g = Git(str(repo))
    head = g.rev("HEAD")

    def record(name, **fields):
        rec = dict(built[name], repo=str(repo), sha=head)
        rec.update(fields)
        return rec

    def stale(rec, image_created, image_id=None):
        svc = engine.ServiceInfo(name="app", container="app_c", context=str(repo / "app"), paths=golden["paths"],
                                 ignores=layout.fingerprint_ignores(repo), image_created=image_created,
                                 image_id=image_id or built["app"]["image"], config_hash=built["app"]["config"])
        names, _assume = engine.stale_services(g, engine.RepoInfo(str(repo), [svc]), head,
                                               {"app": rec} if rec is not None else {})
        return names == ["app"]

    usable = record("app", tree=golden["tree"], modes=golden["modes"])
    check("a frozen record matching the image, config, tree and modes vouches for an old image",
          (stale(usable, OLD_IMAGE), stale(None, OLD_IMAGE)), (False, True))
    other_image = "sha256:" + "0" * 64
    check_true("control: without a usable record, a new image passes the age fallback",
               not stale(None, NEW_IMAGE) and not stale(dict(usable, tree=""), NEW_IMAGE, other_image))
    for name, sentinel in (("side", engine.CHANGED_DURING_BUILD), ("worker", engine.INCOMPLETE)):
        check(f"frozen sentinel record ({name}: tree {sentinel!r}) makes the service stale",
              (built[name]["tree"], stale(record(name), NEW_IMAGE, other_image)), (sentinel, True))
    for field, value in (("config", built["web"]["config"]), ("tree", built["web"]["tree"]),
                         ("modes", built["app"]["modes"])):
        check_true(f"a frozen record whose {field} doesn't match makes the service stale",
                   value != usable[field] and stale(dict(usable, **{field: value}), NEW_IMAGE))
    check_true("a frozen record of another image makes an older image stale",
               stale(usable, OLD_IMAGE, built["web"]["image"]))


# -- compose config hash ------------------------------------------------------------------

def test_compose_services_and_config_hash():
    config = load("compose_config.json")
    env_text = fixture_path("compose_environment.txt").read_text()
    golden = load("compose_services.json")
    d = Docker("/fixture/compose")

    def fake(*args, **kw):
        return subprocess.CompletedProcess(args, 0, env_text if "--environment" in args else json.dumps(config), "")

    d._compose = fake
    services = d.compose_services()
    check("compose_services() output (config_hash, build, depends_on, image, shares ...)",
          json.loads(json.dumps(services)), golden["services"])
    check("config_snapshot digest", d.config_snapshot(services), golden["config_snapshot"])
    check("compose_env() parsing", d.compose_env(), golden["environment"])


# -- fingerprints ---------------------------------------------------------------------------

def test_tree_mode_and_secret_fingerprints(tmp_path, monkeypatch):
    if os.path.isfile("/etc/gitattributes"):
        pytest.skip("/etc/gitattributes makes git normalize: the frozen layout assumes it doesn't")
    golden = load("fingerprints.json")
    repo = layout.make_fingerprint_repo(tmp_path)
    for k, v in layout.git_env(tmp_path / "gitenv").items():
        monkeypatch.setenv(k, v)
    g = Git(str(repo))
    paths = golden["paths"]
    check("tree_fingerprint of the frozen layout", g.tree_fingerprint(paths, layout.fingerprint_ignores(repo)),
          golden["tree"])
    check("mode_fingerprint of the frozen layout", g.mode_fingerprint(paths), golden["modes"])
    check("tree_fingerprint of clean inputs", g.tree_fingerprint(["README.md"]), golden["tree_clean_paths"])
    check("secrets signature of a missing file", engine._secrets_signature(["/nonexistent/fixture-secret"]),
          golden["secrets_missing"])
    check("secrets signature without secrets", engine._secrets_signature([]), golden["secrets_none"])
    secret = tmp_path / "secret.txt"
    secret.write_text("s3cret")
    st = secret.stat()
    import hashlib

    part = f"{secret}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_ino}"
    check("secrets signature formula (path:size:mtime_ns:ctime_ns:inode, never content)",
          engine._secrets_signature([str(secret)]), ":" + hashlib.sha256(part.encode()).hexdigest()[:16])


# -- snapshot.json -------------------------------------------------------------------------

@pytest.fixture
def deployment(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    paths = layout.make_deployment(root)
    layout.write_fake_docker(tmp_path / "fake", paths)
    layout.install_fake_docker(tmp_path / "fakebin")
    for k, v in paths["env"].items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("PATH", f"{tmp_path / 'fakebin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_DIR", str(tmp_path / "fake"))
    (root / "compose").mkdir()
    settings = data_settings(root, cookie_secure=True, session_max_age=3600, repo_root=paths["opt"])
    return settings, root


def test_snapshot_from_current_check_matches_frozen(deployment):
    settings, root = deployment
    snap = layout.check_snapshot(settings, root)
    check("snapshot.json from a check (fakes, no fetch)", snap, load("snapshot.json"))


@pytest.mark.parametrize("name", ["snapshot.json", "snapshot_old.json"])
def test_frozen_snapshots_are_read(tmp_path, name):
    snap = load(name)
    for row in snap["repos"]:
        st = engine.status_from_dict(row)
        check(f"{name}: status_from_dict round trip ({row['name']})",
              {k: v for k, v in st.to_dict().items() if k in row}, {k: v for k, v in row.items() if k in st.to_dict()})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli.print_status(snap)
    check_true(f"{name}: CLI status printer", "stack" in out.getvalue() and "side" in out.getvalue(), out.getvalue())


@pytest.mark.parametrize("name", ["snapshot.json", "snapshot_old.json"])
def test_frozen_snapshots_render_in_console(tmp_path, name):
    from fastapi.testclient import TestClient

    session = load("session.json")
    app = _app(tmp_path)
    seed_session(tmp_path, session)
    Store(tmp_path / "data").save_snapshot(load(name))
    with TestClient(app, base_url="https://testserver") as client:
        client.cookies.set(session["cookie_name"], session["cookie"])
        with signer_clock(session["timestamp"] + 60):
            for path in ("/", "/partials/repos"):
                r = client.get(path, follow_redirects=False)
                check(f"{name}: console renders {path}", r.status_code, 200)
                check_true(f"{name}: console shows the frozen repos on {path}", "stack" in r.text, r.text[:500])


# -- notices ---------------------------------------------------------------------------------

def test_notified_json_dedup():
    snap, frozen = load("snapshot.json"), load("notified.json")
    check("notice record constants", (notify.ERROR_SUFFIX, notify.SEEN_AT), ("#error", "__snapshot_started_at__"))
    _, record = notify.pending(snap, {})
    record[notify.SEEN_AT] = snap["started_at"]
    check("notified.json record for the frozen snapshot", record, frozen)
    items, _ = notify.pending(snap, frozen)
    check("a frozen notice record dedups the same snapshot", items, [])


# -- jobs.json ----------------------------------------------------------------------------------

def test_jobs_json_records(tmp_path):
    frozen = load("jobs.json")
    for raw in frozen:
        check(f"jobs.json record loads as Job ({raw['id']})", Job(**raw).to_dict(), raw)
        with pytest.raises(TypeError):
            Job(**raw, unknown_field=1)  # strictness is part of the contract
    data = tmp_path / "data"
    data.mkdir()
    (data / "jobs.json").write_text(json.dumps(frozen))
    jobs = {j.id: j for j in JobManager(Store(data)).list()}
    for raw in frozen:
        job = jobs[raw["id"]]
        expected = raw["status"] if raw["status"] in FINISHED else INTERRUPTED
        check(f"jobs.json status after a restart ({raw['id']})", job.status, expected)
    check("jobs.json record fields", sorted(frozen[0]), sorted(Job(id="x", kind="k", title="t", user="u").to_dict()))
