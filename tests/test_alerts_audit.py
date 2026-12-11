"""Sign-in alerts (alerts.py) and the audit log (audit.py): bounded,
non-blocking senders and writers, escaped alert text free of secrets, one
lockout alert per key per window, audit entries for every event and route,
rotation, and the readers."""

import dataclasses
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error

import pytest
from fastapi.testclient import TestClient

from controllerd import alerts, audit, cli, notify, storage, totp, web
from controllerd.auth import Users
from controllerd.store import Store

from conftest import CHILD_PYTHONPATH

PASSWORD = "a long enough password"
WEBHOOK = "https://discord.invalid/api/webhooks/123/WEBHOOK-TOKEN-abcdef"


class Sent(list):
    """A fake Discord sender: records (url, text); never touches the network."""

    def __call__(self, url, text):
        self.append((url, text))

    @property
    def texts(self):
        return [t for _, t in self]


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


@pytest.fixture
def store(settings):
    s = Store(settings.data_dir)
    Users(s).set_password("zach", PASSWORD)
    return s


def alert_app(settings, sent, **changes):
    app = web.create_app(dataclasses.replace(settings, discord_webhook_url=WEBHOOK, **changes), start_scheduler=False)
    app.state.console.alerts.sender = sent
    return app


def browser(app, ip="testclient", ua="TestBrowser/1.0"):
    return TestClient(app, base_url="http://testserver", client=(ip, 50000), headers={"User-Agent": ua})


def login_token(c):
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/login").text).group(1)


def password_step(c, user="zach", password=PASSWORD):
    return c.post("/login", data={"username": user, "password": password, "csrf": login_token(c)},
                  follow_redirects=False)


def page_csrf(c):
    return re.search(r'name="csrf-token" content="([^"]+)"', c.get("/settings").text).group(1)


def entries(app):
    console = app.state.console
    assert console.audit.flush(5)
    return list(reversed(audit.read(console.store, 1000)))


# -- alert text --------------------------------------------------------------------------------------------

def test_escape_makes_user_values_plain_one_line_and_bounded():
    raw = "**bold** _i_ `code` ~~s~~ |spoil| > quote\n# head - list [link](https://x.example) <@123> @everyone :e:"
    out = alerts.escape(raw, 500)
    for ch in "*_`~|>#-[]()<@:":
        assert all(out[i - 1] == "\\" for i, c in enumerate(out) if c == ch), ch
    assert "\n" not in out and "\r" not in out
    # Direction and zero-width marks and escapes are not printable: gone.
    assert alerts.escape("a‮b​c\x1b[31m", 50) == "a b c \\[31m"
    assert len(alerts.escape("x" * 500, 64)) == 64
    assert alerts.escape(None, 10) == ""


def test_short_user_agent():
    firefox = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
    assert alerts.short_ua(firefox) == "Firefox on Linux"
    assert alerts.short_ua("Mozilla/5.0 (Windows NT 10.0) AppleWebKit Chrome/120 Safari/537 Edg/120") == "Edge on Windows"
    assert alerts.short_ua("curl/8.0") == "curl"
    odd = alerts.short_ua("[click](https://evil.example) " + "x" * 200)
    assert len(odd.replace("\\", "")) <= alerts.UA_MAX and "\\[click\\]" in odd
    assert alerts.short_ua("") == "unknown browser"


def test_sign_in_alerts_are_escaped_and_hold_no_secrets(settings, store):
    nasty = "**evil**_@everyone"
    Users(store).set_password(nasty, PASSWORD)
    secret = totp.new_secret()
    totp.enable(store, nasty, secret, 0)
    sent = Sent()
    app = alert_app(settings, sent)
    ua = "<@123> [x](https://evil.example)\n# head " + "y" * 300
    c = browser(app, ua=ua)
    password_step(c, nasty)
    page = c.get("/login/code").text
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    code = totp.code_at(secret, time.time())
    assert c.post("/login/code", data={"code": code, "csrf": token}, follow_redirects=False).status_code == 303
    assert app.state.console.alerts.flush(5)
    (url, text), = sent
    assert url == WEBHOOK
    assert "\\*\\*evil\\*\\*\\_\\@everyone" in text and "**evil**" not in text
    assert "password and authenticator code" in text
    assert "\n" not in text.split("**controllerd: sign-in**", 1)[1]
    cookie = c.cookies.get("controllerd_session")
    for leaked in (PASSWORD, code, secret, cookie, "WEBHOOK-TOKEN", token, "https://evil", "<@123>"):
        assert leaked not in text, leaked


def test_alerts_follow_the_setting(settings):
    on = dataclasses.replace(settings, discord_webhook_url=WEBHOOK)
    assert on.signin_alerts_on()
    assert not dataclasses.replace(on, signin_alerts=False).signin_alerts_on()
    assert not dataclasses.replace(settings, signin_alerts=True).signin_alerts_on()  # no webhook: nothing to send to
    assert not settings.signin_alerts_on()


def test_the_setting_from_the_environment(monkeypatch):
    from controllerd.config import ConfigError, Settings

    monkeypatch.setenv("CONTROLLERD_DISCORD_WEBHOOK_URL", WEBHOOK)
    assert Settings.from_env().signin_alerts_on()
    monkeypatch.setenv("CONTROLLERD_SIGNIN_ALERTS", "0")
    assert not Settings.from_env().signin_alerts_on()
    monkeypatch.setenv("CONTROLLERD_SIGNIN_ALERTS", "perhaps")
    with pytest.raises(ConfigError):
        Settings.from_env()
    monkeypatch.setenv("CONTROLLERD_SIGNIN_ALERTS", "")
    monkeypatch.setenv("CONTROLLERD_REQUIRE_TOTP", "yes")
    assert Settings.from_env().require_totp


# -- the sender ----------------------------------------------------------------------------------------------

class Events:
    def __init__(self):
        self.lines = []

    def event(self, kind, key, message):
        self.lines.append((kind, key, message))


def test_a_full_queue_or_a_stuck_sender_never_blocks_and_the_drops_are_reported():
    release = threading.Event()
    sent = Sent()

    def stuck(url, text):
        release.wait(10)
        sent(url, text)

    sender = alerts.AlertSender(WEBHOOK, Events(), sender=stuck, queue_max=3, deadline=30)
    start = time.monotonic()
    for i in range(50):
        sender.send(f"alert {i}")
    assert time.monotonic() - start < 3  # the sender is stuck for 10 s
    # One taken by the (stuck) thread, 3 queued: the other 46 or 47 dropped.
    dropped = sender._dropped
    assert 46 <= dropped <= 47
    release.set()
    assert sender.flush(10)
    notes = [t for t in sent.texts if f"({dropped} earlier sign-in alerts couldn't be sent)" in t]
    assert len(notes) == 1 and len(sent) == 50 - dropped


def test_at_most_20_alerts_per_window_and_the_rest_summarized():
    now = [1000.0]
    sent = Sent()
    sender = alerts.AlertSender(WEBHOOK, Events(), sender=sent, clock=lambda: now[0], tick=0.02)
    for i in range(25):
        sender.send(f"alert {i}")
    assert wait_for(lambda: len(sent) == 20, 15)
    time.sleep(0.1)
    assert len(sent) == 20
    now[0] += alerts.WINDOW + 1
    assert wait_for(lambda: len(sent) == 21, 15)
    assert "5 more sign-in alerts weren't sent" in sent.texts[-1] and "at most 20 per 10 min" in sent.texts[-1]


def test_a_failed_send_logs_only_the_type_and_status():
    log = Events()

    def refuses(url, text):
        raise urllib.error.HTTPError(url, 404, f"Not Found: {url}", {}, None)

    sender = alerts.AlertSender(WEBHOOK, log, sender=refuses)
    sender.send("hello")
    assert wait_for(lambda: log.lines)
    (kind, _key, message), = log.lines
    assert kind == "alerts" and "HTTPError, HTTP 404" in message and "WEBHOOK-TOKEN" not in message

    def broken(url, text):
        raise urllib.error.URLError(f"cannot reach {url}")

    assert alerts.deliver(WEBHOOK, "x", broken) == "URLError"


def test_each_send_is_bounded_by_its_deadline():
    hold = threading.Event()
    start = time.monotonic()
    assert alerts.deliver(WEBHOOK, "x", lambda u, t: hold.wait(10), deadline=0.3) == "no answer within 0 s"
    assert time.monotonic() - start < 5  # the sender is stuck for 10 s
    hold.set()


def test_a_slow_discord_doesnt_slow_sign_ins(settings, store):
    release = threading.Event()

    def stuck(url, text):
        release.wait(20)

    app = alert_app(settings, stuck)
    console = app.state.console
    console.alerts.deadline = 30
    start = time.monotonic()
    for i in range(4):
        assert password_step(browser(app, f"192.0.2.{i + 1}")).status_code == 303
    assert time.monotonic() - start < 10  # the scrypt hashes, not the stuck sends
    release.set()


def test_no_alert_without_the_setting(settings, store):
    sent = Sent()
    app = alert_app(settings, sent, signin_alerts=False)
    assert password_step(browser(app)).status_code == 303
    app.state.console.alerts.flush(1)
    assert sent == []


def test_lockout_alert_once_per_key_per_window(settings, store):
    sent = Sent()
    app = alert_app(settings, sent)
    console = app.state.console
    c = browser(app, "192.0.2.80")
    for _ in range(8):  # 5 counted, then refused
        password_step(c, "zach", "wrong password!!")
    assert console.alerts.flush(5)
    lockouts = [t for t in sent.texts if "sign-in limit reached" in t]
    assert lockouts == [t for t in lockouts if "client 192.0.2.80" in t] and len(lockouts) == 1
    # The username's limit (10) from a second client: one alert for it too.
    c2 = browser(app, "192.0.2.81")
    for _ in range(8):
        password_step(c2, "zach", "wrong password!!")
    assert console.alerts.flush(5)
    lockouts = [t for t in sent.texts if "sign-in limit reached" in t]
    assert sum("username zach" in t for t in lockouts) == 1 and sum("client 192.0.2.81" in t for t in lockouts) == 1
    assert len(lockouts) == 3
    locked = [e for e in entries(app) if e["event"] == "signin_locked"]
    assert len(locked) == 3
    assert {(e["user"], e["client"]) for e in locked} == {(None, "192.0.2.80"), (None, "192.0.2.81"), ("zach", None)}


def test_the_lockout_map_is_bounded():
    now = [0.0]
    once = alerts.OncePerKey(ttl=100, max_keys=3, clock=lambda: now[0])
    assert [once.first(k) for k in "abcde"] == [True] * 5
    assert len(once) == 3 and not once.first("e")
    now[0] = 101
    assert once.first("e") and len(once) == 1


# -- the audit log ----------------------------------------------------------------------------------------------

def test_audit_entries_are_json_lines_bounded_and_private(settings):
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("signin", "u\nser" + "x" * 100, "192.0.2.1", "d" * 400, t=5)])
    path = settings.data_dir / audit.FILE
    line = path.read_text()
    assert line.endswith("\n") and line.count("\n") == 1
    item = json.loads(line)
    assert set(item) == {"t", "event", "user", "client", "detail"} and item["t"] == 5
    assert len(item["user"]) == 64 and "\n" not in item["user"] and len(item["detail"]) == 300
    assert path.stat().st_mode & 0o777 == 0o600
    assert audit.read(s) == [item]


def test_audit_refuses_a_linked_log(settings, tmp_path):
    target = tmp_path / "elsewhere.log"
    target.write_text("")
    os.symlink(target, settings.data_dir / audit.FILE)
    with pytest.raises(storage.StorageError):
        audit.append(Store(settings.data_dir), [audit.entry("signin")])
    assert target.read_text() == ""


def test_audit_rotates_once_into_one_older_generation(settings, monkeypatch):
    monkeypatch.setattr(audit, "ROTATE_AT", 400)
    s = Store(settings.data_dir)
    for i in range(40):
        audit.append(s, [audit.entry("check", "zach", None, f"n{i}", t=i)])
    path, old = settings.data_dir / audit.FILE, settings.data_dir / audit.OLD
    assert old.exists() and path.stat().st_size < 400 + 200
    assert old.stat().st_mode & 0o777 == 0o600
    newest = audit.read(s, 1000)
    assert [e["t"] for e in newest] == sorted((e["t"] for e in newest), reverse=True)
    assert newest[0]["detail"] == "n39"
    # One generation only: the oldest entries are gone.
    assert newest[-1]["t"] > 0 and not (settings.data_dir / "audit.log.2").exists()


def test_audit_reader_skips_malformed_lines_and_filters(settings):
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("signin", "zach", t=1), audit.entry("signin", "other", t=2)])
    with open(settings.data_dir / audit.FILE, "ab") as fh:
        fh.write(b"not json\n[1]\n{\"t\": true, \"event\": \"x\"}\n{\"t\": 3, \"event\": \"x\", \"user\": 5}\n\xff\n")
    audit.append(s, [audit.entry("signout", "zach", t=4)])
    assert [e["t"] for e in audit.read(s)] == [4, 2, 1]
    assert [e["t"] for e in audit.read(s, user="zach")] == [4, 1]
    assert [e["t"] for e in audit.read(s, limit=1)] == [4]


def test_a_stalled_audit_writer_never_blocks_and_counts_what_it_dropped(settings):
    release = threading.Event()
    written = []

    def stuck(items):
        release.wait(10)
        written.extend(items)

    log = audit.AuditLog(Store(settings.data_dir), Events(), write=stuck, queue_max=10)
    start = time.monotonic()
    for i in range(2000):
        log.record("check", "zach", None, str(i))
    assert time.monotonic() - start < 3  # the writer is stuck for 10 s
    release.set()
    assert log.flush(10)  # the backlog written; then a new entry gets through
    log.record("signout", "zach")
    assert log.flush(10)
    # Every entry is either written or counted in a "dropped" line; at most
    # the queue (10) and the one being written got through while stuck.
    regular = [e for e in written if e["event"] != "dropped"]
    counted = sum(int(e["detail"].split()[0]) for e in written if e["event"] == "dropped")
    assert len(regular) + counted == 2001 and counted >= 2000 - 11
    assert log.dropped == 0 and regular[-1]["event"] == "signout"


def test_a_failed_audit_write_is_counted_and_reported_later(settings):
    fail = [True]
    written = []
    log_lines = Events()

    def flaky(items):
        if fail[0]:
            raise OSError(28, "No space left on device")
        written.extend(items)

    log = audit.AuditLog(Store(settings.data_dir), log_lines, write=flaky)
    log.record("signin", "zach")
    assert log.flush(5)
    assert log.dropped == 1 and "OSError" in log_lines.lines[0][2]
    fail[0] = False
    assert log.flush(5)  # the dropped line goes out when it can
    assert [e["event"] for e in written] == ["dropped"] and written[0]["detail"] == "1 entries"


def test_the_writer_writes_through_the_checked_helpers(settings):
    s = Store(settings.data_dir)
    log = audit.AuditLog(s)
    log.record("signin", "zach", "192.0.2.1", "password only")
    assert log.flush(5)
    assert audit.read(s)[0]["event"] == "signin"


def test_requests_dont_wait_for_a_stuck_audit_writer(settings, store, monkeypatch):
    release = threading.Event()
    app = web.create_app(settings, start_scheduler=False)
    console = app.state.console
    console.audit._write = lambda items: release.wait(20)
    start = time.monotonic()
    for i in range(3):
        assert password_step(browser(app, f"192.0.2.{90 + i}"), "zach", "wrong password!!").status_code == 401
    assert time.monotonic() - start < 10
    release.set()


AUDITED_ROUTES = {"check", "update_all", "repo_build", "repo_update", "repo_switch", "image_pull", "summarize",
                  "job_cancel"}


def test_audit_entries_for_each_event_kind_and_route(settings, store, monkeypatch):
    from controllerd import summary
    from controllerd.jobs import JobManager

    class Started:
        def to_dict(self):
            return {"id": "j1"}

    monkeypatch.setattr(JobManager, "submit", lambda self, *a, **kw: Started())
    monkeypatch.setattr(JobManager, "cancel", lambda self, job_id: True)
    monkeypatch.setattr(summary, "configured", lambda s: True)
    monkeypatch.setattr(summary, "problem", lambda s: "")
    monkeypatch.setattr(summary, "find", lambda s, snap, target: ({"path": "/opt/stack", "name": "stack"}, "c", "t"))
    Store(settings.data_dir).save_snapshot({"repos": [{"path": "/opt/stack", "name": "stack", "default_branch": "main"}],
                                            "images": [{"ref": "postgres:16", "path": "image:postgres:16",
                                                        "services": ["db"]}]})
    sent = Sent()
    app = alert_app(settings, sent)
    console = app.state.console
    c = browser(app, "192.0.2.100")
    assert password_step(c, "zach", "wrong password!!").status_code == 401
    assert password_step(c).status_code == 303
    token = page_csrf(c)
    h = {"X-CSRF-Token": token}
    assert c.post("/api/check", headers=h).status_code == 202
    assert c.post("/api/update-all", headers=h).status_code == 202
    for action in ("build", "update", "switch"):
        assert c.post(f"/api/repo/{action}", json={"repo": "/opt/stack"}, headers=h).status_code == 202
    assert c.post("/api/image/pull", json={"ref": "postgres:16"}, headers=h).status_code == 202
    assert c.post("/api/summarize", json={"target": "/opt/stack"}, headers=h).status_code == 202
    assert c.post("/api/jobs/j1/cancel", headers=h).status_code == 200
    settings_body = {"ai_provider": "openai", "ai_base_url": "", "ai_model": "gpt-x", "ai_auto": False,
                     "ai_summarize_repos": False, "ai_max_per_check": 10, "ai_max_items": settings.ai_max_items,
                     "ai_max_input": settings.ai_max_input, "ai_release_chars": settings.ai_release_chars,
                     "ai_api_key_action": "keep"}
    assert c.post("/api/settings", json=settings_body, headers=h).status_code == 200
    # Two-factor: set up, confirm, new codes, turn off (with a recovery code).
    assert c.post("/api/totp/setup", json={"action": "start"}, headers=h).status_code == 200
    key = re.search(r'id="totp-secret">([^<]+)<', c.get("/settings").text).group(1).replace(" ", "")
    right = totp.code_at(key, time.time())
    wrong = str((int(right) + 1) % 1_000_000).zfill(6)
    assert c.post("/api/totp/confirm", json={"password": PASSWORD, "code": wrong}, headers=h).status_code == 403
    r = c.post("/api/totp/confirm", json={"password": PASSWORD, "code": right}, headers=h)
    assert r.status_code == 200
    codes = c.post("/api/totp/recovery-codes", json={"password": PASSWORD, "code": r.json()["recovery"][0]},
                   headers=h).json()["recovery"]
    assert c.post("/api/totp/disable", json={"password": PASSWORD, "code": codes[0]}, headers=h).status_code == 200
    # Sessions: one revoked, then sign out everywhere, then a sign-in and sign-out.
    other = browser(app, "192.0.2.101")
    password_step(other)
    other_key = [k for k, rec in console.sessions.for_user("zach") if rec["ip"] == "192.0.2.101"][0]
    assert c.post("/api/sessions/revoke", json={"key": other_key}, headers=h).status_code == 200
    assert c.post("/api/sessions/revoke-all", headers=h).status_code == 200
    again = browser(app, "192.0.2.102")
    password_step(again)
    assert again.post("/logout", data={"csrf": page_csrf(again)}, follow_redirects=False).status_code == 303
    found = entries(app)
    events = {e["event"] for e in found}
    assert AUDITED_ROUTES <= events
    assert {"signin", "signin_failed", "settings_saved", "totp_enabled", "recovery_codes_new", "recovery_used",
            "totp_disabled", "session_revoked", "signout_everywhere", "signout", "code_failed"} <= events, events
    by = {e["event"]: e for e in found}
    assert by["repo_build"]["detail"] == "/opt/stack" and by["repo_build"]["user"] == "zach"
    assert by["repo_build"]["client"] == "192.0.2.100"
    assert by["image_pull"]["detail"] == "postgres:16 (db)" and by["job_cancel"]["detail"] == "j1"
    assert by["summarize"]["detail"] == "/opt/stack"
    assert by["settings_saved"]["detail"] == "model" and "gpt-x" not in json.dumps(found)
    assert by["signin_failed"]["user"] == "zach" and by["signin_failed"]["detail"] == "wrong username or password"
    # Never a password, code, secret or cookie in the log.
    text = (settings.data_dir / audit.FILE).read_text()
    for leaked in (PASSWORD, key, codes[0], codes[1], c.cookies.get("controllerd_session") or "unused-cookie"):
        assert leaked not in text
    assert console.alerts.flush(5)
    kinds = " ".join(sent.texts)
    assert "two-factor sign-in turned on" in kinds and "two-factor sign-in turned off" in kinds
    assert "recovery code used" in kinds and "signed out everywhere" in kinds


def test_the_audit_log_is_written_at_shutdown(settings, store):
    app = web.create_app(settings, start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as c:
        password_step(c)
    assert [e["event"] for e in audit.read(Store(settings.data_dir))] == ["signin"]


def test_the_settings_page_lists_recent_activity_escaped(settings, store):
    s = Store(settings.data_dir)
    audit.append(s, [audit.entry("signin_failed", "<script>alert(1)</script>", "192.0.2.1", "<b>x</b>")])
    app = web.create_app(settings, start_scheduler=False)
    c = browser(app)
    password_step(c)
    page = c.get("/settings").text
    assert "Recent activity" in page and "<script>alert(1)" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page and "&lt;b&gt;x&lt;/b&gt;" in page


def test_the_settings_page_renders_when_the_audit_log_cant_be_read(settings, store, monkeypatch):
    app = web.create_app(settings, start_scheduler=False)
    c = browser(app)
    password_step(c)

    def broken(*a, **kw):
        raise storage.StorageError("audit.log in the data directory is not a regular file")

    monkeypatch.setattr(audit, "read", broken)
    page = c.get("/settings")
    assert page.status_code == 200 and "The audit log couldn't be read" in page.text


# -- the CLI -----------------------------------------------------------------------------------------------------

@pytest.fixture
def restore_signals():
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for s, h in saved.items():
        signal.signal(s, h)


def test_cli_alerts_are_synchronous_bounded_and_never_print_the_url(monkeypatch, capsys, restore_signals):
    monkeypatch.setenv("CONTROLLERD_DISCORD_WEBHOOK_URL", WEBHOOK)
    data = os.environ["CONTROLLERD_DATA_DIR"]
    Users(Store(data)).set_password("zach", PASSWORD)
    calls = []

    def refuses(url, text):
        calls.append(text)
        raise urllib.error.HTTPError(url, 500, f"boom at {url}", {}, None)

    monkeypatch.setattr(notify, "send_discord", refuses)
    secret = totp.new_secret()
    code = cli.main(["totp", "enable", "--username", "zach", "--secret", secret, "--code",
                     totp.code_at(secret, time.time())])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert len(calls) == 1 and "two-factor sign-in turned on" in calls[0] and "from the host CLI" in calls[0]
    assert "HTTPError, HTTP 500" in out.err and "WEBHOOK-TOKEN" not in out.err + out.out
    assert secret not in calls[0]
    assert cli.main(["totp", "disable", "--username", "zach"]) == 0
    assert len(calls) == 2 and "turned off" in calls[1]
    events = [(e["event"], e["client"]) for e in audit.read(Store(data))]
    assert events[:2] == [("totp_disabled", "cli"), ("totp_enabled", "cli")]


PROBE = """
import sys
from controllerd import cli
try:
    code = cli.main(sys.argv[1:])
except SystemExit as exc:
    code = exc.code
bad = sorted(m for m in sys.modules if m.split(".")[0] in {mods!r})
print("WEB-MODULES:" + ",".join(bad))
"""
WEB_MODULES = {"fastapi", "uvicorn", "jinja2", "itsdangerous", "multipart", "python_multipart", "starlette"}


@pytest.mark.parametrize("args", [["totp", "status"], ["totp", "enable", "--help"], ["totp", "disable", "--help"],
                                  ["totp", "recovery-codes", "--username", "nobody"], ["audit", "--json"]])
def test_the_new_commands_import_no_web_modules(args, tmp_path):
    env = dict(os.environ, PYTHONPATH=CHILD_PYTHONPATH, PYTHONDONTWRITEBYTECODE="1")
    res = subprocess.run([sys.executable, "-c", PROBE.format(mods=WEB_MODULES), *args], capture_output=True,
                         text=True, env=env, cwd=tmp_path, timeout=60)
    line = [x for x in res.stdout.splitlines() if x.startswith("WEB-MODULES:")][-1]
    assert line == "WEB-MODULES:", res.stderr
