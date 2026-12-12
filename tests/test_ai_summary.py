"""AI summaries of changelogs (summary.py): opt-in, input limited to the
changelog, cached by content, never failing a check; the console button and
the Discord bullets."""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from controllerd import cli, config, engine, images, notify, registry, summary
from controllerd.config import Settings
from controllerd.procs import Cancelled, CancelToken
from controllerd.store import Store

ANSWER = {"notable": ["Faster replication", "New `--foo` flag"], "breaking": ["Drops the old config format"],
          "security": ["Fixes CVE-2026-1234"], "safe": "caution", "hint": "Read the migration notes first"}
SECRET = "sk-test-0123456789abcdef"


class FakeModel:
    """An OpenAI- or Anthropic-style API on loopback that records requests."""

    def __init__(self):
        self.requests = []
        self.status = 200
        self.reply = None  # a dict (sent as JSON) or bytes
        self.answer = json.dumps(ANSWER)
        self.redirect = ""
        self.delay = 0.0  # seconds before the answer's first byte
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 - the base class's name
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                fake.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                      "body": json.loads(body or b"{}")})
                time.sleep(fake.delay)
                if fake.redirect:
                    self.send_response(307)
                    self.send_header("Location", fake.redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if fake.reply is not None:
                    out = fake.reply if isinstance(fake.reply, bytes) else json.dumps(fake.reply).encode()
                elif self.path.endswith("/messages"):
                    out = json.dumps({"content": [{"type": "text", "text": fake.answer}]}).encode()
                else:
                    out = json.dumps({"choices": [{"message": {"role": "assistant", "content": fake.answer}}]}).encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


# The real request function, bound before conftest's guard replaces it: these
# tests talk to loopback fake APIs only (conftest's socket guard still applies).
REAL_REQUEST = registry._request


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(registry, "_request", REAL_REQUEST)
    fake = FakeModel()
    yield fake
    fake.close()


@pytest.fixture
def ai(settings, model):
    """settings with AI summaries on (on demand), pointed at the fake model."""
    settings.ai_base_url = model.url
    settings.ai_api_key = SECRET
    settings.ai_model = "gpt-4o-mini"
    return settings


def changelog(**kw):
    cl = {"from": "1.0.0", "to": "1.1.0", "source": "https://github.com/acme/widget", "compiled_at": 1, "key": "k",
          "releases": [{"tag": "v1.1.0", "name": "Widget 1.1.0", "body": "- Faster replication\n- BREAKING: drops the old config",
                        "url": "", "published": None, "prerelease": False, "truncated": False}],
          "commits": [{"sha": "a" * 40, "subject": "fix: replication lag", "author": "dev", "url": ""}],
          "total_commits": 1, "compare_url": "", "notes": [], "error": "", "complete": True}
    cl.update(kw)
    return cl


def image_row(state=images.UPDATE, **kw):
    row = {"kind": "image", "ref": "registry.internal.example/team/widget:1", "name": "registry.internal.example/team/widget:1",
           "path": "image:registry.internal.example/team/widget:1", "state": state, "label": "New image available",
           "remote": {"digest": "sha256:" + "b" * 64}, "services": ["widget"], "stale_services": ["widget"],
           "error": "", "blockers": [], "notes": ["Pinned somewhere secret"], "installed": {"version": "1.0.0"},
           "newer_tags": [], "newer_count": 0, "tag_changelog": None, "web_url": "", "source_url": "",
           "changelog": changelog()}
    row.update(kw)
    return row


def repo_row(state=engine.UPDATE, **kw):
    row = {"name": "private-app", "path": "/opt/private-app", "state": state, "label": "Update available",
           "head": "h1", "remote_head": "r1", "behind": 2, "default_branch": "main", "branch": "main",
           "blockers": [], "stale_services": [], "error": "", "services": ["app"], "notes": [], "auto": False,
           "on_default": True, "ahead": 0, "web_url": "", "head_subject": "", "tracked_changes": False,
           "incoming": [{"sha": "c" * 40, "subject": "feat: secret project codename", "author": "me", "time": 1}]}
    row.update(kw)
    return row


# -- settings --------------------------------------------------------------------------------------
def test_settings_from_env_and_the_key_stays_out_of_repr(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(f"CONTROLLERD_AI_PROVIDER=Anthropic\nCONTROLLERD_AI_API_KEY= {SECRET} \n"
                   "CONTROLLERD_AI_MODEL=claude-haiku\nCONTROLLERD_AI_AUTO_SUMMARIZE=1\n"
                   "CONTROLLERD_AI_BASE_URL=http://llm.lan:8000/v1/\nCONTROLLERD_AI_MAX_PER_CHECK=3\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env))
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(tmp_path / "data"))
    s = Settings.from_env()
    assert (s.ai_provider, s.ai_api_key, s.ai_model, s.ai_auto, s.ai_base_url, s.ai_max_per_check) == (
        "anthropic", SECRET, "claude-haiku", True, "http://llm.lan:8000/v1", 3)
    assert s.ai_summarize_repos is False
    assert SECRET not in repr(s)


def test_off_by_default_and_needs_a_model_plus_a_key_or_an_endpoint(settings):
    assert not summary.configured(settings) and not summary.enabled(settings)
    settings.ai_model = "gpt-4o-mini"
    assert not summary.configured(settings)  # no key, no endpoint: nothing to talk to
    settings.ai_base_url = "http://ollama:11434/v1"
    assert summary.enabled(settings)  # a local model needs no key
    settings.ai_base_url, settings.ai_api_key = "", SECRET
    assert summary.enabled(settings) and summary.base_url(settings) == "https://api.openai.com/v1"
    settings.ai_provider = "anthropic"
    assert summary.base_url(settings) == "https://api.anthropic.com/v1"
    settings.ai_provider = "cohere"
    assert summary.configured(settings) and not summary.enabled(settings) and "openai, anthropic" in summary.problem(settings)
    settings.ai_provider, settings.ai_base_url = "openai", "https://user:pw@llm.example/v1"
    assert "credentials" in summary.problem(settings)


# -- what the model sees -------------------------------------------------------------------------------
def test_only_the_compiled_changelog_is_sent(ai):
    row = image_row()
    text = summary.source_text(ai, row, summary.CHANGELOG)
    assert "acme/widget" in text and "1.0.0 -> 1.1.0" in text
    assert "Widget 1.1.0" in text and "Faster replication" in text and "fix: replication lag" in text
    # Nothing of the host: not the image reference (a private registry), services or notes.
    for private in ("registry.internal.example", "widget:1", "Pinned somewhere secret", "sha256:"):
        assert private not in text
    long = changelog(releases=[{"tag": "v1.1.0", "name": "x", "body": "y" * 100000}])
    assert len(summary.source_text(ai, image_row(changelog=long), summary.CHANGELOG)) <= summary.MAX_INPUT
    # Nothing to summarize: no releases and no commits.
    assert summary.source_text(ai, image_row(changelog=changelog(releases=[], commits=[])), summary.CHANGELOG) == ""


def test_repo_commits_are_sent_only_when_allowed(ai):
    row = repo_row()
    assert summary.source_text(ai, row, summary.INCOMING) == ""
    assert summary.targets(ai, {"repos": [row]}) == []
    ai.ai_summarize_repos = True
    text = summary.source_text(ai, row, summary.INCOMING)
    assert "feat: secret project codename" in text and "private-app" in text
    assert [t[0] for t in summary.targets(ai, {"repos": [row]})] == ["/opt/private-app#incoming"]


def test_the_cache_key_is_the_content_and_the_model(ai):
    a = summary.source_text(ai, image_row(), summary.CHANGELOG)
    # Compiled again with the same content (new compiled_at, new key): the same summary.
    b = summary.source_text(ai, image_row(changelog=changelog(compiled_at=999, key="other")), summary.CHANGELOG)
    assert summary.cache_key(ai, a) == summary.cache_key(ai, b)
    c = summary.source_text(ai, image_row(changelog=changelog(to="1.2.0")), summary.CHANGELOG)
    assert summary.cache_key(ai, a) != summary.cache_key(ai, c)
    key = summary.cache_key(ai, a)
    ai.ai_model = "gpt-4o"
    assert summary.cache_key(ai, a) != key


# -- the two APIs ------------------------------------------------------------------------------------------
def test_openai_compatible_request_and_answer(ai, model):
    got = summary.ask_model(ai, "the changelog")
    assert got == {**ANSWER, "notable": ["Faster replication", "New `--foo` flag"]}
    req = model.requests[0]
    assert req["path"] == "/v1/chat/completions"
    assert req["headers"]["authorization"] == f"Bearer {SECRET}"
    assert "x-api-key" not in req["headers"]
    assert req["body"]["model"] == "gpt-4o-mini"
    roles = [m["role"] for m in req["body"]["messages"]]
    assert roles == ["system", "user"] and "the changelog" in req["body"]["messages"][1]["content"]


def test_anthropic_messages_request_and_answer(ai, model):
    ai.ai_provider, ai.ai_model = "anthropic", "claude-haiku"
    model.answer = "```json\n" + json.dumps(ANSWER) + "\n```"  # fenced: still read
    assert summary.ask_model(ai, "the changelog")["safe"] == "caution"
    req = model.requests[0]
    assert req["path"] == "/v1/messages"
    assert req["headers"]["x-api-key"] == SECRET and req["headers"]["anthropic-version"] == summary.ANTHROPIC_VERSION
    assert "authorization" not in req["headers"]
    assert req["body"]["system"] == summary.system_prompt(10) and req["body"]["max_tokens"] == 4000  # (PR 21 r1: room for adaptive thinking)
    assert req["body"]["messages"] == [{"role": "user", "content": req["body"]["messages"][0]["content"]}]


def test_requests_go_through_the_guarded_request_function(ai, monkeypatch):
    """(self-check) Looked up at call time: conftest's no-network guard covers it."""
    seen = []

    def guard(url, *a, **kw):
        seen.append(url)
        raise AssertionError("blocked")

    monkeypatch.setattr(registry, "_request", guard)
    with pytest.raises(AssertionError):
        summary.ask_model(ai, "x")
    assert seen and seen[0].endswith("/chat/completions")


def test_auto_stays_within_its_time_budget(ai, model, monkeypatch):
    """(self-check) The whole run, the last request included, ends by AUTO_BUDGET."""
    ai.ai_auto = True
    clock = [1000.0]
    monkeypatch.setattr(summary.time, "monotonic", lambda: clock[0])
    deadlines = []

    def slow(settings, text, cancel=None, deadline=summary.DEADLINE):
        deadlines.append(deadline)
        clock[0] += deadline  # each request takes all the time it is given
        raise summary.SummaryError("timed out")

    monkeypatch.setattr(summary, "ask_model", slow)
    rows = [image_row(path=f"image:{i}", name=f"img{i}", changelog=changelog(to=f"1.{i}")) for i in range(9)]
    logs = []
    summary.auto_summarize(ai, Store(ai.data_dir), snap_of(*rows), logs.append)
    assert sum(deadlines) <= summary.AUTO_BUDGET
    assert deadlines[:2] == [summary.DEADLINE, summary.DEADLINE] and deadlines[2] == summary.AUTO_BUDGET - 2 * summary.DEADLINE
    assert any("out of time" in line for line in logs)


def test_a_local_endpoint_gets_no_key(ai, model):
    ai.ai_api_key = ""
    summary.ask_model(ai, "x")
    assert "authorization" not in model.requests[0]["headers"]


def test_errors_never_show_the_key_or_the_url(ai, model):
    model.status = 401
    model.reply = {"error": {"message": f"Incorrect API key provided: {SECRET}"}}
    with pytest.raises(summary.SummaryError) as exc:
        summary.ask_model(ai, "x")
    message = str(exc.value)
    assert "HTTP 401" in message and "Incorrect API key" in message
    assert SECRET not in message and "/v1" not in message
    model.status, model.reply = 200, b"<html>not json"
    with pytest.raises(summary.SummaryError, match="isn't JSON"):
        summary.ask_model(ai, "x")
    model.reply = None
    model.answer = "Sure! Here's a summary: it's fine."
    with pytest.raises(summary.SummaryError, match="JSON asked for"):
        summary.ask_model(ai, "x")
    ai.ai_base_url = "http://127.0.0.1:9/v1"  # nothing listens there
    with pytest.raises(summary.SummaryError) as exc:
        summary.ask_model(ai, "x")
    assert SECRET not in str(exc.value) and "/v1" not in str(exc.value)


def test_credentials_are_not_sent_on_to_another_host(ai, model):
    other = FakeModel()
    try:
        for provider, path in (("openai", "/chat/completions"), ("anthropic", "/messages")):
            ai.ai_provider = provider
            model.redirect = other.url + path
            summary.ask_model(ai, "x")
            seen = other.requests[-1]["headers"]
            assert "authorization" not in seen and "x-api-key" not in seen
    finally:
        other.close()


def test_answers_are_checked_and_trimmed():
    got = summary.parse_answer(json.dumps({"notable": ["  many   spaces ", 7, {"x": 1}, "none"] + ["n"] * 10,
                                           "breaking": "One string", "security": None, "safe": "MAYBE",
                                           "hint": "h" * 500}))
    assert got["notable"][:2] == ["many spaces", "7"] and len(got["notable"]) == summary.MAX_ITEMS
    assert got["breaking"] == ["One string"] and got["security"] == []
    assert got["safe"] == "caution"  # unknown: the careful answer
    assert len(got["hint"]) == summary.MAX_ITEM
    with pytest.raises(summary.SummaryError, match="empty"):
        summary.parse_answer('{"notable": [], "hint": ""}')


# -- the cache ----------------------------------------------------------------------------------------------
def test_a_summary_is_asked_for_once_per_content(ai, model):
    store = Store(ai.data_dir)
    row = image_row()
    text = summary.source_text(ai, row, summary.CHANGELOG)
    first = summary.summarize(ai, store, row, summary.CHANGELOG, text)
    again = summary.summarize(ai, store, row, summary.CHANGELOG, text)
    assert first == again and len(model.requests) == 1
    assert first["summary"]["hint"] == ANSWER["hint"] and first["model"] == "gpt-4o-mini"
    assert (ai.data_dir / summary.FILE).stat().st_mode & 0o777 == 0o600
    assert SECRET not in (ai.data_dir / summary.FILE).read_text()


def test_a_failure_is_remembered_and_retried_on_request(ai, model):
    store = Store(ai.data_dir)
    row = image_row()
    text = summary.source_text(ai, row, summary.CHANGELOG)
    model.status, model.reply = 500, {"error": "overloaded"}
    with pytest.raises(summary.SummaryError, match="HTTP 500: overloaded"):
        summary.summarize(ai, store, row, summary.CHANGELOG, text)
    view = summary.view(ai, store, {"images": [row]})
    assert "HTTP 500" in view["rows"][f"{row['path']}#changelog"]["error"]
    model.status, model.reply = 200, None
    assert summary.summarize(ai, store, row, summary.CHANGELOG, text)["summary"]
    assert len(model.requests) == 2


def test_the_cache_keeps_the_newest_entries(ai, monkeypatch):
    store = Store(ai.data_dir)
    monkeypatch.setattr(summary, "MAX_ENTRIES", 3)
    for i in range(5):
        summary._save(store, f"k{i}", {"at": i, "summary": {}})
    assert sorted(store.read(summary.FILE, {})) == ["k2", "k3", "k4"]


# -- at check time ---------------------------------------------------------------------------------------------
def snap_of(*rows):
    return {"repos": [r for r in rows if r.get("kind") != "image"], "images": [r for r in rows if r.get("kind") == "image"]}


def test_nothing_is_sent_without_the_auto_setting(ai, model):
    assert summary.auto_summarize(ai, Store(ai.data_dir), snap_of(image_row()), print) == 0
    assert model.requests == []


def test_auto_summarizes_announced_rows_only(ai, model):
    ai.ai_auto = True
    store = Store(ai.data_dir)
    newer = image_row(images.NEWER_TAG, path="image:b", name="b", changelog=None, newer_tags=["2"],
                      tag_changelog=changelog(to="2.0.0"))
    snap = snap_of(image_row(), image_row(images.RESTART, path="image:c", changelog=changelog(to="1.0.1")), newer,
                   image_row(images.OK, path="image:d", changelog=changelog(to="9")), repo_row())
    logs = []
    assert summary.auto_summarize(ai, store, snap, logs.append) == 2  # not the newer tag, nor the repo
    assert len(model.requests) == 2
    assert summary.auto_summarize(ai, store, snap, logs.append) == 0  # cached
    ai.ai_summarize_repos = True
    assert summary.auto_summarize(ai, store, snap, logs.append) == 1
    assert "secret project codename" in model.requests[-1]["body"]["messages"][1]["content"]


def test_auto_respects_the_cap_and_failures_never_fail_the_check(ai, model):
    ai.ai_auto, ai.ai_max_per_check = True, 2
    store = Store(ai.data_dir)
    rows = [image_row(path=f"image:{i}", name=f"img{i}", changelog=changelog(to=f"1.{i}")) for i in range(4)]
    logs = []
    assert summary.auto_summarize(ai, store, snap_of(*rows), logs.append) == 2
    assert any("4 wanted, 2 per check" in line for line in logs)
    model.status, model.reply = 429, {"error": {"message": "rate limited"}}
    logs.clear()
    assert summary.auto_summarize(ai, store, snap_of(*rows), logs.append) == 0
    assert any("failed: " in line and "HTTP 429: rate limited" in line for line in logs)
    asked = len(model.requests)
    # A failure isn't asked for again at every check, only after RETRY_AFTER.
    assert summary.auto_summarize(ai, store, snap_of(*rows), logs.append) == 0 and len(model.requests) == asked


def test_auto_stops_when_the_check_is_cancelled(ai, model):
    ai.ai_auto = True
    cancel = CancelToken()
    cancel.cancel()
    with pytest.raises(Cancelled):
        summary.auto_summarize(ai, Store(ai.data_dir), snap_of(image_row()), print, cancel=cancel)
    assert model.requests == []


def test_a_misconfigured_provider_is_logged_not_raised(ai, model):
    ai.ai_auto, ai.ai_provider = True, "cohere"
    logs = []
    assert summary.auto_summarize(ai, Store(ai.data_dir), snap_of(image_row()), logs.append) == 0
    assert logs and "CONTROLLERD_AI_PROVIDER" in logs[0] and model.requests == []


# -- Discord -----------------------------------------------------------------------------------------------------------
def test_notices_carry_the_bullets_only_with_auto_summaries(ai, model):
    store = Store(ai.data_dir)
    row = image_row()
    summary.summarize(ai, store, row, summary.CHANGELOG, summary.source_text(ai, row, summary.CHANGELOG))
    ai.discord_webhook_url = "https://discord.example/hook"
    sent = []
    assert notify.notify(ai, store, snap_of(row), print, sender=lambda u, t: sent.append(t)) == 1
    assert "AI summary" not in sent[0]  # on demand only: notices are unchanged

    ai.ai_auto = True
    store.write("notified.json", {})
    assert notify.notify(ai, store, snap_of(row), print, sender=lambda u, t: sent.append(t)) == 1
    text = sent[1]
    assert "new image 1.0.0 -> 1.1.0" in text
    assert "\n  - AI summary (safe to update: caution): Read the migration notes first" in text
    assert "\n  - Notable: Faster replication" in text and "\n  - Notable: New '--foo' flag" in text
    assert "\n  - Breaking: Drops the old config format" in text and "\n  - Security: Fixes CVE-2026-1234" in text
    assert len(text) <= notify.MAX_MESSAGE


def test_model_text_cannot_mention_anyone():
    text = notify.format_message([image_row()], "", {"image:registry.internal.example/team/widget:1": {
        "safe": "yes", "hint": "@everyone update now", "notable": ["a\nb"], "breaking": [], "security": []}})
    assert "@everyone" not in text and "@\u200beveryone" in text and "- Notable: a b" in text


def test_many_summaries_still_fit_discords_limit():
    rows = [image_row(path=f"image:{i}", name=f"img{i}") for i in range(12)]
    long = {"safe": "caution", "hint": "h" * 200, "notable": ["n" * 200] * 5, "breaking": ["b" * 200] * 5,
            "security": ["s" * 200] * 5}
    messages = notify.format_messages(rows, "https://c.example", {r["path"]: long for r in rows})
    assert all(len(text) <= notify.MAX_MESSAGE for text, _ in messages)
    assert sum(len(covered) for _, covered in messages) == 12


# -- CLI ------------------------------------------------------------------------------------------------------------------
def test_the_cli_prints_a_cached_summary_with_the_changelog(ai, model, capsys):
    store = Store(ai.data_dir)
    row = image_row()
    cli.print_changelog(row, cli._ai_summaries(ai, store, row))
    assert "AI summary" not in capsys.readouterr().out
    summary.summarize(ai, store, row, summary.CHANGELOG, summary.source_text(ai, row, summary.CHANGELOG))
    cli.print_changelog(row, cli._ai_summaries(ai, store, row))
    out = capsys.readouterr().out
    assert "AI summary (safe to update: caution)" in out and "Breaking: Drops the old config format" in out


# -- console --------------------------------------------------------------------------------------------------------------
@pytest.fixture
def console(ai, docker_for):
    from fastapi.testclient import TestClient

    from controllerd.auth import Users
    from controllerd.ops import Ops
    from controllerd.web import create_app
    from test_web import PASSWORD, login

    docker = docker_for()
    Users(Store(ai.data_dir)).set_password("zach", PASSWORD)
    app = create_app(ai, ops_factory=lambda ctx: Ops(ai, Store(ai.data_dir), ctx.log, docker=docker, cancel=ctx.cancel),
                     start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client


def save(settings, *rows):
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "skipped": [], "images_error": "", **snap_of(*rows)})


def test_console_button_summarizes_on_demand(console, ai, model):
    from test_web import page_csrf, wait_job

    row = image_row()
    save(ai, row)
    page = console.get("/partials/repos").text
    target = f"{row['path']}#changelog"
    assert re.search(r'data-endpoint="/api/summarize" data-target="' + re.escape(target) + '"', page)
    assert model.requests == []  # nothing is sent until asked
    token = page_csrf(console)
    assert console.post("/api/summarize", json={"target": target}).status_code == 403  # CSRF
    assert console.post("/api/summarize", json={"target": "image:nope#changelog"},
                        headers={"X-CSRF-Token": token}).status_code == 404
    r = console.post("/api/summarize", json={"target": target}, headers={"X-CSRF-Token": token})
    assert r.status_code == 202
    job = wait_job(console, r.json()["job"]["id"])
    assert job["status"] == "succeeded" and job["kind"] == "summarize"
    page = console.get("/partials/repos").text
    assert "AI summary" in page and "Safe to update: caution" in page and "Drops the old config format" in page
    assert 'data-target="' + target + '"' not in page  # summarized: no button
    assert page.index("AI summary") < page.index("Widget 1.1.0")  # above the raw notes, which stay
    assert SECRET not in console.get(f"/api/jobs/{job['id']}/log").text


def test_console_shows_a_failure_and_offers_to_retry(console, ai, model):
    from test_web import page_csrf, wait_job

    row = image_row()
    save(ai, row)
    model.status, model.reply = 503, {"error": {"message": "down for maintenance"}}
    r = console.post("/api/summarize", json={"target": f"{row['path']}#changelog"}, headers={"X-CSRF-Token": page_csrf(console)})
    job = wait_job(console, r.json()["job"]["id"])
    assert job["status"] == "failed" and "HTTP 503" in job["summary"]
    page = console.get("/partials/repos").text
    assert "AI summary failed: " in page and "down for maintenance" in page and ">Try again<" in page


def test_newer_tags_and_repos_get_buttons(console, ai):
    newer = image_row(images.NEWER_TAG, label="Newer version tag", changelog=None, newer_tags=["2"], newer_count=1,
                      tag_changelog=changelog(to="2.0.0"))
    save(ai, newer, repo_row())
    page = console.get("/partials/repos").text
    assert f'data-target="{newer["path"]}#tag_changelog"' in page
    assert "/opt/private-app#incoming" not in page  # repos only with CONTROLLERD_AI_SUMMARIZE_REPOS=1
    ai.ai_summarize_repos = True
    assert 'data-target="/opt/private-app#incoming"' in console.get("/partials/repos").text


def test_console_without_ai_settings_is_unchanged(console, ai):
    ai.ai_model = ""
    save(ai, image_row())
    page = console.get("/partials/repos").text
    assert "/api/summarize" not in page and "AI summary" not in page
    r = console.post("/api/summarize", json={"target": "x"}, headers={"X-CSRF-Token": __import__("test_web").page_csrf(console)})
    assert r.status_code == 409


def test_check_job_summarizes_before_it_notifies(ai, model):
    """Console.job_check: summaries first (with auto on), so the notice has them."""
    from controllerd.web import Console

    ai.ai_auto = True
    ai.discord_webhook_url = "https://discord.example/hook"
    row = image_row()
    order = []

    class FakeOps:
        # Stage 1a: the console passes on_fetch (which repos the check still covers).
        def check(self, fetch=True, on_fetch=None):
            Store(ai.data_dir).save_snapshot(snap_of(row))
            return snap_of(row)

    class Ctx:
        log = staticmethod(lambda line: order.append(("log", line)))
        cancel = CancelToken()

    console = Console(ai, ops_factory=lambda ctx: FakeOps())
    real = notify.notify

    def fake_notify(settings, store, snap, log, sender=None, cancel=None):
        order.append(("notify", bool(summary.for_rows(settings, store, [row]))))
        return 0

    notify.notify = fake_notify
    try:
        console.job_check(Ctx())
    finally:
        notify.notify = real
    assert ("notify", True) in order and len(model.requests) == 1


# -- review round 1 ------------------------------------------------------------------------------------------
def test_r1_a_model_that_thinks_longer_than_a_socket_timeout(ai, model, monkeypatch):
    """(r1) A model sends nothing until it has finished: the per-read timeout
    must be the request's deadline, not the registries' 15s."""
    monkeypatch.setattr(registry, "TIMEOUT", 0.3)  # stands in for 15s
    model.delay = 1.0
    assert summary.ask_model(ai, "x")["hint"] == ANSWER["hint"]


def test_r1_concurrent_requests_for_one_changelog_ask_once(ai, model):
    """(r1) Two runs at once (a CLI check and a console job): one request,
    and both get the summary."""
    model.delay = 0.5
    row = image_row()
    text = summary.source_text(ai, row, summary.CHANGELOG)
    got = []

    def run():
        got.append(summary.summarize(ai, Store(ai.data_dir), row, summary.CHANGELOG, text)["summary"]["hint"])

    threads = [threading.Thread(target=run) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(10)
    assert got == [ANSWER["hint"]] * 2 and len(model.requests) == 1


def test_r1_a_failure_never_replaces_a_summary(ai):
    store = Store(ai.data_dir)
    summary._save(store, "k", {"at": 1, "summary": ANSWER})
    summary._save(store, "k", {"at": 2, "error": "HTTP 500"})
    assert store.read(summary.FILE, {})["k"]["summary"] == ANSWER


def test_r1_a_malformed_base_url_turns_summaries_off_not_the_dashboard(console, ai, model):
    ai.ai_base_url = "http://[::1:11434/v1"
    assert "valid URL" in summary.problem(ai)
    assert summary.view(ai, Store(ai.data_dir), snap_of(image_row()))["problem"]
    save(ai, image_row())
    page = console.get("/partials/repos")
    assert page.status_code == 200 and "AI summaries are off" in page.text
    ai.ai_base_url = "http://localhost:notaport/v1"
    assert "valid URL" in summary.problem(ai)


def test_r1_unread_release_notes_are_not_sent_as_empty(ai):
    cl = changelog(releases=[{"tag": "v1.0.5", "name": "v1.0.5", "body": "", "unresolved": True},
                             {"tag": "v1.1.0", "name": "v1.1.0", "body": "", "unresolved": False}],
                   notes=["Release notes of 1 older version(s) weren't looked up"], error="github: HTTP 403",
                   complete=False)
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    assert "## v1.0.5\n(release notes not looked up" in text
    assert "## v1.1.0\n(no release notes)" in text  # read, and really empty
    assert "weren't looked up" in text and "Error: github: HTTP 403" in text and "may be incomplete" in text
    assert "don't answer \"yes\"" in summary.system_prompt()


# -- review round 2 ------------------------------------------------------------------------------------------
def test_r2_cut_release_notes_say_so(ai):
    cl = changelog(releases=[{"tag": "v1.1.0", "name": "v1.1.0", "body": "x" * 50, "truncated": True}])
    assert "x" * 50 + "\n(release notes cut short here" in summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    # (Limits PR: each release is cut to ai_release_chars first, so it takes several to fill the input.)
    long = changelog(releases=[{"tag": f"v1.{i}.0", "name": "x", "body": "y" * 100000} for i in range(12)])
    text = summary.source_text(ai, image_row(changelog=long), summary.CHANGELOG)
    assert len(text) <= summary.MAX_INPUT and text.endswith("(changelog cut short here; the rest wasn't sent)")


def test_r2_a_long_notice_keeps_the_warnings(ai):
    long = {"safe": "caution", "hint": "h" * 200, "notable": ["n" * 200] * 5, "breaking": ["b" * 200] * 5,
            "security": ["s" * 200] * 5}
    rows = [image_row()]
    (text, covered), = notify.format_messages(rows, "https://c.example", {rows[0]["path"]: long})
    assert len(text) <= notify.MAX_MESSAGE and covered == rows
    assert text.count("Breaking: ") == 5 and text.count("Security: ") >= 1
    assert "(the rest of the AI summary is in the console)" in text
    assert not text.rstrip().endswith("...")  # whole bullets, not a row cut mid-text
    # Short summaries are unchanged.
    short = notify.format_message(rows, "", {rows[0]["path"]: ANSWER})
    assert "the rest of the AI summary" not in short and "Notable: Faster replication" in short


def test_r2_auto_does_not_resend_a_changelog_that_just_failed(ai, model):
    """(r2) Two images with the same changelog: the first fails, the second
    must not ask again within the cooldown."""
    ai.ai_auto = True
    model.status, model.reply = 429, {"error": {"message": "rate limited"}}
    rows = [image_row(path="image:a", name="a"), image_row(path="image:b", name="b")]
    logs = []
    summary.auto_summarize(ai, Store(ai.data_dir), snap_of(*rows), logs.append)
    assert len(model.requests) == 1
    assert any("failed shortly before" in line for line in logs)
    # The console's button still retries at once.
    row = rows[1]
    with pytest.raises(summary.SummaryError):
        summary.summarize(ai, Store(ai.data_dir), row, summary.CHANGELOG, summary.source_text(ai, row, summary.CHANGELOG))
    assert len(model.requests) == 2


# -- review round 3 ------------------------------------------------------------------------------------------
def test_r3_a_summary_made_after_the_notice_follows_once(ai, model):
    """(r3) The cap (or a failed request) leaves a row announced without its
    summary: it follows once at a later check, under its own header."""
    ai.ai_auto, ai.ai_max_per_check = True, 1
    ai.discord_webhook_url = "https://discord.example/hook"
    store = Store(ai.data_dir)
    a = image_row(path="image:a", name="a")
    b = image_row(path="image:b", name="b", changelog=changelog(to="1.2.0"), remote={"digest": "sha256:" + "c" * 64})
    sent = []

    def check(at):
        snap = {**snap_of(a, b), "started_at": at}
        summary.auto_summarize(ai, store, snap, print)
        notify.notify(ai, store, snap, print, sender=lambda u, t: sent.append(t))

    check(1)
    assert len(sent) == 1 and sent[0].count("AI summary (safe") == 1  # one summarized, both announced
    check(2)
    assert len(sent) == 2 and sent[1].startswith(notify.LATE_HEADER) and sent[1].count("AI summary (safe") == 1
    assert "`b`" in sent[1] and "`a`" not in sent[1]
    check(3)
    assert len(sent) == 2  # once only


def test_r3_failed_image_check_spends_nothing_on_old_rows(ai, model):
    """(r3) The image check failed: its rows are the last check's (maybe
    resolved), which notify.pending skips; so do summaries."""
    ai.ai_auto = True
    snap = {**snap_of(image_row()), "images_error": "images not checked: docker is down"}
    assert summary.auto_summarize(ai, Store(ai.data_dir), snap, print) == 0 and model.requests == []


# -- review round 4 ------------------------------------------------------------------------------------------
def test_r4_a_new_update_with_the_same_changelog_still_gets_its_summary(ai, model):
    """(r4) D1 announced with summary A; auto off while D2 (same changelog) is
    announced bare; auto back on: D2's summary follows."""
    ai.ai_auto = True
    ai.discord_webhook_url = "https://discord.example/hook"
    store = Store(ai.data_dir)
    sent = []
    d1 = image_row()
    summary.auto_summarize(ai, store, snap_of(d1), print)
    notify.notify(ai, store, {**snap_of(d1), "started_at": 1}, print, sender=lambda u, t: sent.append(t))
    ai.ai_auto = False
    d2 = image_row(remote={"digest": "sha256:" + "d" * 64})
    notify.notify(ai, store, {**snap_of(d2), "started_at": 2}, print, sender=lambda u, t: sent.append(t))
    assert "AI summary" not in sent[1]
    ai.ai_auto = True
    notify.notify(ai, store, {**snap_of(d2), "started_at": 3}, print, sender=lambda u, t: sent.append(t))
    assert len(sent) == 3 and sent[2].startswith(notify.LATE_HEADER)


def test_r4_capped_commit_lists_say_so(ai):
    ai.ai_summarize_repos = True
    commits = [{"sha": "c" * 40, "subject": f"fix {i}"} for i in range(300)]
    text = summary.source_text(ai, repo_row(incoming=commits, behind=301), summary.INCOMING)
    assert "301 total" in text and "only the newest 300 are listed" in text
    cl = changelog(commits=[{"sha": "a" * 40, "subject": "x"}] * 30, total_commits=95)
    assert "only the newest 30 are listed" in summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    assert "only the newest" not in summary.source_text(ai, image_row(), summary.CHANGELOG)


def test_r4_no_host_path_goes_to_the_model(ai):
    ai.ai_summarize_repos = True
    row = repo_row(name="/srv/private-user/services/app", path="/srv/private-user/services/app")
    text = summary.source_text(ai, row, summary.INCOMING)
    assert "Project: app" in text and "/srv" not in text and "private-user" not in text


# -- review round 5 ------------------------------------------------------------------------------------------
def test_r5_reasoning_models_get_the_request_they_take(ai, model):
    """(r5) o-series/GPT-5 refuse max_tokens and temperature with a 400: asked
    again once with max_completion_tokens; other servers keep max_tokens."""
    summary.ask_model(ai, "x")
    assert "max_tokens" in model.requests[0]["body"] and len(model.requests) == 1
    calls = []
    real = REAL_REQUEST

    def picky(url, **kw):
        body = json.loads(kw["body"])
        calls.append(body)
        if "max_tokens" in body or "temperature" in body:
            return registry._Response(400, {}, json.dumps({"error": {
                "message": "Unsupported parameter: 'max_tokens' is not supported with this model. "
                           "Use 'max_completion_tokens' instead.", "param": "max_tokens",
                "code": "unsupported_parameter"}}).encode())
        return real(url, **kw)

    registry._request = picky
    try:
        assert summary.ask_model(ai, "x")["hint"] == ANSWER["hint"]
    finally:
        registry._request = real
    assert len(calls) == 2 and calls[1]["max_completion_tokens"] == summary.MAX_REASONING_TOKENS
    assert "temperature" not in calls[1] and "max_tokens" not in calls[1]


def test_r5_other_400s_are_not_repeated(ai, model):
    model.status, model.reply = 400, {"error": {"message": "context length exceeded", "param": "messages"}}
    with pytest.raises(summary.SummaryError, match="HTTP 400"):
        summary.ask_model(ai, "x")
    assert len(model.requests) == 1


def test_r5_a_summary_marked_sent_went_out_even_for_a_long_state_line(ai):
    names = [f"a-rather-long-service-name-{i:02d}" for i in range(70)]  # the state line alone is over the room
    rows = [image_row(services=names, stale_services=names)]
    assert len(notify._line(rows[0])) > notify.MAX_MESSAGE
    (text, _), = notify.format_messages(rows, "https://c.example", {rows[0]["path"]: ANSWER})
    assert len(text) <= notify.MAX_MESSAGE
    assert "AI summary (safe to update: caution): Read the migration notes first" in text


def test_r5_a_reannounced_update_gets_its_summary_again(ai, model):
    """(r5) D announced with its summary, resolved, auto off, D back (a
    rollback) and announced bare, auto on: the summary follows."""
    ai.discord_webhook_url = "https://discord.example/hook"
    store = Store(ai.data_dir)
    sent = []
    d = image_row()
    ai.ai_auto = True
    summary.auto_summarize(ai, store, snap_of(d), print)
    send = lambda snap: notify.notify(ai, store, snap, print, sender=lambda u, t: sent.append(t))  # noqa: E731
    send({**snap_of(d), "started_at": 1})
    assert "AI summary" in sent[0]
    send({**snap_of(image_row(images.OK)), "started_at": 2})  # resolved
    ai.ai_auto = False
    send({**snap_of(d), "started_at": 3})  # back, announced without it
    assert len(sent) == 2 and "AI summary" not in sent[1]
    ai.ai_auto = True
    send({**snap_of(d), "started_at": 4})
    assert len(sent) == 3 and sent[2].startswith(notify.LATE_HEADER)


# -- review round 6 ------------------------------------------------------------------------------------------
def test_r6_rows_that_keep_failing_dont_starve_the_rest(ai, model, monkeypatch):
    """(r6) cap 1, hourly checks, A always fails: B gets its turn."""
    ai.ai_auto, ai.ai_max_per_check = True, 1
    store = Store(ai.data_dir)
    a = image_row(path="image:a", name="a", changelog=changelog(to="1.1.0"))
    b = image_row(path="image:b", name="b", changelog=changelog(to="1.2.0"))
    asked = []

    def ask(settings, text, cancel=None, deadline=summary.DEADLINE):
        asked.append("b" if "-> 1.2.0" in text else "a")
        if asked[-1] == "a":
            raise summary.SummaryError("HTTP 400: too long")
        return ANSWER

    monkeypatch.setattr(summary, "ask_model", ask)
    clock = [1_000_000.0]
    monkeypatch.setattr(summary.time, "time", lambda: clock[0])
    for _ in range(3):
        summary.auto_summarize(ai, store, snap_of(a, b), print)
        clock[0] += summary.RETRY_AFTER + 1
    assert asked[:2] == ["a", "b"]


def test_r6_a_refused_registry_check_doesnt_repeat_the_summary(ai, model):
    """(r6) UPDATE (with summary) -> NOT_PUBLIC (announced digest kept) ->
    the same UPDATE: no second summary notice."""
    ai.ai_auto = True
    ai.discord_webhook_url = "https://discord.example/hook"
    store = Store(ai.data_dir)
    sent = []
    d = image_row()
    summary.auto_summarize(ai, store, snap_of(d), print)
    send = lambda snap: notify.notify(ai, store, snap, print, sender=lambda u, t: sent.append(t))  # noqa: E731
    send({**snap_of(d), "started_at": 1})
    send({**snap_of(image_row(images.NOT_PUBLIC)), "started_at": 2})
    send({**snap_of(d), "started_at": 3})
    assert len(sent) == 1


# -- review round 7 ------------------------------------------------------------------------------------------
def test_r7_anthropic_requests_carry_no_temperature(ai, model):
    """(r7) Claude 4.7+ answer 400 to any non-default temperature."""
    ai.ai_provider, ai.ai_model = "anthropic", "claude-opus-4-7"
    summary.ask_model(ai, "x")
    assert "temperature" not in model.requests[0]["body"]


def test_r7_a_failed_check_doesnt_repeat_the_summary(ai, model):
    """(r7) UPDATE (with summary) -> ERROR (announced digest kept, error
    notice) -> the same UPDATE: no second summary notice."""
    ai.ai_auto = True
    ai.discord_webhook_url = "https://discord.example/hook"
    store = Store(ai.data_dir)
    sent = []
    d = image_row()
    summary.auto_summarize(ai, store, snap_of(d), print)
    send = lambda snap: notify.notify(ai, store, snap, print, sender=lambda u, t: sent.append(t))  # noqa: E731
    send({**snap_of(d), "started_at": 1})
    send({**snap_of(image_row(engine.ERROR, error="registry: HTTP 503")), "started_at": 2})
    assert len(sent) == 2 and "HTTP 503" in sent[1]
    send({**snap_of(d), "started_at": 3})
    assert len(sent) == 2


# -- review round 8 ------------------------------------------------------------------------------------------
def test_r8_resolved_by_an_action_then_back_gets_its_summary_again(ai, model):
    """(r8) Announced with its summary, resolved by a pull (forget_resolved,
    no check in between), back after a rollback while auto is off, auto on:
    the summary follows."""
    ai.discord_webhook_url = "https://discord.example/hook"
    store = Store(ai.data_dir)
    sent = []
    d = image_row()
    ai.ai_auto = True
    summary.auto_summarize(ai, store, snap_of(d), print)
    send = lambda snap: notify.notify(ai, store, snap, print, sender=lambda u, t: sent.append(t))  # noqa: E731
    send({**snap_of(d), "started_at": 1})
    notify.forget_resolved(store, snap_of(image_row(images.OK)), [d["path"]])  # the pull's refresh
    ai.ai_auto = False
    later = time.time() + 10  # after the action's stamp
    send({**snap_of(d), "started_at": later})
    assert len(sent) == 2 and "AI summary" not in sent[1]
    ai.ai_auto = True
    send({**snap_of(d), "started_at": later + 1})
    assert len(sent) == 3 and sent[2].startswith(notify.LATE_HEADER)


# -- settings page, review round 2 --------------------------------------------------------------------------
def test_s2_source_repos_turned_off_while_waiting_for_the_request_lock(ai, model, monkeypatch):
    """(settings r2) The text was compiled and checked; source repos are
    turned off while the request waits for the lock: nothing is sent."""
    ai.ai_summarize_repos = True
    row = repo_row(incoming=[{"sha": "c" * 40, "subject": "private subject"}])
    text = summary.source_text(ai, row, summary.INCOMING)
    store = Store(ai.data_dir)
    real_lock = Store.lock

    def lock(self, name, *a, **k):
        if name == "summaries-request":
            ai.ai_summarize_repos = False  # the save, while this one waited
        return real_lock(self, name, *a, **k)

    monkeypatch.setattr(Store, "lock", lock)
    with pytest.raises(summary.SummaryError, match="settings changed"):
        summary.summarize(ai, store, row, summary.INCOMING, text)
    assert model.requests == []


def test_s2_automatic_summaries_turned_off_mid_run_stop_it(ai, model, monkeypatch):
    """(settings r2) Turned off after the first request of an automatic run:
    no further requests."""
    ai.ai_auto = True
    store = Store(ai.data_dir)
    rows = [image_row(path=f"image:{n}", name=n, changelog=changelog(to=f"1.{i}.0")) for i, n in enumerate("abc", 1)]
    real = summary.ask_model
    asked = []

    def ask(settings, text, **kw):
        asked.append(text)
        ai.ai_auto = False  # the save, during the first request
        return real(settings, text, **kw)

    monkeypatch.setattr(summary, "ask_model", ask)
    summary.auto_summarize(ai, store, snap_of(*rows), print)
    assert len(asked) == 1


def _save_file(settings, values):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / config.SETTINGS_FILE).write_text(json.dumps({"values": values}))


def test_s3_a_cli_run_sees_the_consoles_save(ai, model):
    """(settings r3) Another process (the console) turns source repos off while
    this one (a host CLI check) has the text ready: nothing is sent."""
    _save_file(ai, {"ai_summarize_repos": True})
    ai.apply_saved()
    row = repo_row(incoming=[{"sha": "c" * 40, "subject": "private subject"}])
    text = summary.source_text(ai, row, summary.INCOMING)
    assert text
    _save_file(ai, {})  # the console's save, in its own process
    with pytest.raises(summary.SummaryError, match="settings changed"):
        summary.summarize(ai, Store(ai.data_dir), row, summary.INCOMING, text)
    assert model.requests == []


def test_s3_a_lowered_limit_stops_a_running_automatic_check(ai, model, monkeypatch):
    ai.ai_auto = True
    rows = [image_row(path=f"image:{n}", name=n, changelog=changelog(to=f"1.{i}.0")) for i, n in enumerate("abc", 1)]
    real = summary.ask_model
    asked = []

    def ask(settings, text, **kw):
        asked.append(text)
        _save_file(ai, {"ai_max_per_check": 1})  # saved during the first request
        return real(settings, text, **kw)

    monkeypatch.setattr(summary, "ask_model", ask)
    summary.auto_summarize(ai, Store(ai.data_dir), snap_of(*rows), print)
    assert len(asked) == 1


def test_s4_a_cli_checks_notice_uses_the_settings_saved_meanwhile(ai, model):
    """(settings r4) Automatic summaries turned off (in the console) while a CLI
    check runs: its notice carries no AI summary."""
    ai.discord_webhook_url = "https://discord.example/hook"
    _save_file(ai, {"ai_auto": True})
    ai.apply_saved()
    store = Store(ai.data_dir)
    d = image_row()
    summary.auto_summarize(ai, store, snap_of(d), print)
    _save_file(ai, {})  # the console's save
    sent = []
    notify.notify(ai, store, {**snap_of(d), "started_at": 1}, print, sender=lambda u, t: sent.append(t))
    assert len(sent) == 1 and "AI summary" not in sent[0]


def test_s4_a_cap_lowered_while_waiting_for_the_request_lock(ai, model, monkeypatch):
    ai.ai_auto = True
    rows = [image_row(path=f"image:{n}", name=n, changelog=changelog(to=f"1.{i}.0")) for i, n in enumerate("ab", 1)]
    real_lock = Store.lock
    calls = []

    def lock(self, name, *a, **k):
        if name == "summaries-request":
            calls.append(name)
            if len(calls) == 2:
                _save_file(ai, {"ai_max_per_check": 1})  # saved while the second request waited
        return real_lock(self, name, *a, **k)

    monkeypatch.setattr(Store, "lock", lock)
    summary.auto_summarize(ai, Store(ai.data_dir), snap_of(*rows), print)
    assert len(model.requests) == 1


def test_s6_turned_off_during_the_notice_no_late_summaries_follow(ai, model):
    """(settings r6) Automatic summaries turned off while the main notice was
    being sent: the "announced earlier" follow-up isn't sent."""
    ai.discord_webhook_url = "https://discord.example/hook"
    _save_file(ai, {"ai_auto": False})
    ai.apply_saved()
    store = Store(ai.data_dir)
    d1 = image_row()
    notify.notify(ai, store, {**snap_of(d1), "started_at": 1}, print, sender=lambda u, t: None)  # announced bare
    _save_file(ai, {"ai_auto": True})
    ai.apply_saved()
    summary.auto_summarize(ai, store, snap_of(d1), print)  # its summary, made later
    d2 = image_row(path="image:other", name="other", changelog=changelog(to="2.0.0"))
    sent = []

    def sender(url, text):
        sent.append(text)
        _save_file(ai, {"ai_auto": False})  # saved while the first notice went out

    notify.notify(ai, store, {**snap_of(d1, d2), "started_at": 2}, print, sender=sender)
    assert len(sent) == 1 and not sent[0].startswith(notify.LATE_HEADER)


def test_s7_turned_off_during_the_first_message_the_rest_carry_none(ai, model):
    """(settings r7) A notice in several messages: automatic summaries turned
    off while the first is sent; the later messages carry no AI summary."""
    ai.discord_webhook_url = "https://discord.example/hook"
    _save_file(ai, {"ai_auto": True, "ai_max_per_check": 50})
    ai.apply_saved()
    store = Store(ai.data_dir)
    rows = [image_row(path=f"image:{i}", name=f"service-with-a-long-name-{i:02d}",
                      changelog=changelog(to=f"1.{i}.0")) for i in range(1, 13)]
    summary.auto_summarize(ai, store, snap_of(*rows), print)
    sent = []

    def sender(url, text):
        sent.append(text)
        _save_file(ai, {"ai_auto": False})

    notify.notify(ai, store, {**snap_of(*rows), "started_at": 1}, print, sender=sender)
    assert len(sent) > 1 and "AI summary" in sent[0]
    assert all("AI summary" not in t for t in sent[1:])
    # The record says which rows' notices carried one: only the first message's.
    carried = sent[0].count("AI summary (safe to update")
    assert carried > 0 and len(summary.sent(store)) == carried


def test_s8_turned_off_during_the_first_follow_up_the_rest_stay(ai, model):
    """(settings r8) Several follow-up messages: automatic summaries turned off
    while the first is sent; no more follow-ups."""
    ai.discord_webhook_url = "https://discord.example/hook"
    _save_file(ai, {"ai_auto": False, "ai_max_per_check": 50})
    ai.apply_saved()
    store = Store(ai.data_dir)
    rows = [image_row(path=f"image:{i}", name=f"service-with-a-long-name-{i:02d}",
                      changelog=changelog(to=f"1.{i}.0")) for i in range(1, 13)]
    notify.notify(ai, store, {**snap_of(*rows), "started_at": 1}, print, sender=lambda u, t: None)  # bare
    _save_file(ai, {"ai_auto": True, "ai_max_per_check": 50})
    ai.apply_saved()
    summary.auto_summarize(ai, store, snap_of(*rows), print)
    sent = []

    def sender(url, text):
        sent.append(text)
        _save_file(ai, {"ai_auto": False, "ai_max_per_check": 50})

    notify.notify(ai, store, {**snap_of(*rows), "started_at": 2}, print, sender=sender)
    assert len(sent) == 1 and sent[0].startswith(notify.LATE_HEADER)


def test_s9_source_repos_turned_off_during_the_first_follow_up(ai, model):
    """(settings r9) Follow-ups for source repos: source repos turned off while
    the first message is sent; the rest carry no repo summaries."""
    ai.discord_webhook_url = "https://discord.example/hook"
    base = {"ai_auto": False, "ai_max_per_check": 50, "ai_summarize_repos": True}
    _save_file(ai, base)
    ai.apply_saved()
    store = Store(ai.data_dir)
    rows = [repo_row(path=f"/opt/repo-with-a-long-name-{i:02d}", name=f"repo-with-a-long-name-{i:02d}",
                     incoming=[{"sha": f"{i:02d}" * 20, "subject": f"change {i}"}]) for i in range(1, 13)]
    notify.notify(ai, store, {**snap_of(*rows), "started_at": 1}, print, sender=lambda u, t: None)  # bare
    _save_file(ai, {**base, "ai_auto": True})
    ai.apply_saved()
    summary.auto_summarize(ai, store, snap_of(*rows), print)
    sent = []

    def sender(url, text):
        sent.append(text)
        _save_file(ai, {**base, "ai_auto": True, "ai_summarize_repos": False})

    notify.notify(ai, store, {**snap_of(*rows), "started_at": 2}, print, sender=sender)
    assert len(sent) == 1 and sent[0].startswith(notify.LATE_HEADER)



# -- summary length limits (ai_max_items, ai_release_chars, ai_max_input) --------------------------------------
def test_limits_default_and_come_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(tmp_path / "data"))
    s = Settings.from_env()
    assert (s.ai_max_items, s.ai_release_chars, s.ai_max_input) == (10, 15000, 60000)
    monkeypatch.setenv("CONTROLLERD_AI_MAX_ITEMS", "3")
    monkeypatch.setenv("CONTROLLERD_AI_MAX_RELEASE_CHARS", "2000")
    monkeypatch.setenv("CONTROLLERD_AI_MAX_INPUT", "8000")
    s = Settings.from_env()
    assert (s.ai_max_items, s.ai_release_chars, s.ai_max_input) == (3, 2000, 8000)
    for name, bad in (("CONTROLLERD_AI_MAX_ITEMS", "0"), ("CONTROLLERD_AI_MAX_ITEMS", "26"),
                      ("CONTROLLERD_AI_MAX_RELEASE_CHARS", "20001"), ("CONTROLLERD_AI_MAX_INPUT", "100")):
        monkeypatch.setenv(name, bad)
        with pytest.raises(config.ConfigError, match=name):
            Settings.from_env()
        monkeypatch.delenv(name)


def test_the_compiled_notes_hold_what_the_highest_limit_sends():
    assert images.MAX_BODY == config.AI_LIMITS["ai_release_chars"][2]


def test_each_release_is_cut_to_the_setting_and_says_so(ai):
    cl = changelog(releases=[{"tag": "v1.1.0", "name": "x", "body": "y" * 20000},
                             {"tag": "v1.0.9", "name": "z", "body": "short notes"}])
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    assert "y" * 15000 + "\n(release notes cut short here; the rest wasn't sent)" in text and "y" * 15001 not in text
    assert "short notes" in text and "the rest wasn't sent)\n\n## z" in text
    ai.ai_release_chars = 1000
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    assert "y" * 1000 + "\n(release notes cut short" in text and "y" * 1001 not in text
    # Notes the compiler already cut, and within the limit: said as before.
    cl = changelog(releases=[{"tag": "v1.1.0", "name": "x", "body": "y" * 50, "truncated": True}])
    assert "\n(release notes cut short here; the rest wasn't read)" in summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)


def test_the_whole_input_is_cut_to_the_setting(ai):
    cl = changelog(releases=[{"tag": f"v1.{i}.0", "name": "x", "body": "y" * 9000} for i in range(12)])
    assert len(summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)) == 60000
    ai.ai_max_input = 8000
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    assert len(text) == 8000 and text.endswith("(changelog cut short here; the rest wasn't sent)")
    ai.ai_summarize_repos = True
    row = repo_row(incoming=[{"sha": "c" * 40, "subject": "s" * 100, "author": "me", "time": 1}] * 300, behind=300)
    assert len(summary.source_text(ai, row, summary.INCOMING)) == 8000


def test_the_prompt_and_the_parser_use_the_bullet_limit(ai, model):
    many = dict(ANSWER, notable=[f"change {i}" for i in range(30)], breaking=[f"b {i}" for i in range(30)],
                security=[f"s {i}" for i in range(30)])
    model.answer = json.dumps(many)
    got = summary.ask_model(ai, "the changelog")
    assert len(got["notable"]) == len(got["breaking"]) == len(got["security"]) == 10  # was 5
    body = model.requests[-1]["body"]
    assert "up to 10 of the most important" in body["messages"][0]["content"]
    assert body["max_tokens"] == summary.answer_tokens(10) == 1700
    ai.ai_max_items = 3
    got = summary.ask_model(ai, "the changelog")
    assert len(got["notable"]) == len(got["breaking"]) == len(got["security"]) == 3
    body = model.requests[-1]["body"]
    assert "up to 3 of the most important" in body["messages"][0]["content"] and "{max_items}" not in body["messages"][0]["content"]


def test_anthropic_gets_room_for_more_bullets(ai, model):
    ai.ai_provider = "anthropic"
    summary.ask_model(ai, "the changelog")
    assert model.requests[-1]["body"]["max_tokens"] == 4000  # up to 10 bullets: within the oldest models' 4,096
    ai.ai_max_items = 25
    summary.ask_model(ai, "the changelog")
    body = model.requests[-1]["body"]
    assert body["max_tokens"] == 4000 + 150 * 15 and "up to 25 breaking changes" in body["system"]


def test_a_changed_limit_asks_again(ai, model):
    row = image_row()
    text = summary.source_text(ai, row, summary.CHANGELOG)
    key = summary.cache_key(ai, text)
    ai.ai_max_items = 4
    assert summary.cache_key(ai, text) != key  # the same input, asked for fewer bullets
    store = Store(ai.data_dir)
    summary.summarize(ai, store, row, summary.CHANGELOG, text)
    summary.summarize(ai, store, row, summary.CHANGELOG, text)
    assert len(model.requests) == 1
    ai.ai_max_items = 10
    summary.summarize(ai, store, row, summary.CHANGELOG, text)
    assert len(model.requests) == 2


def test_a_limit_changed_on_the_page_after_compiling_isnt_sent(ai, model):
    cl = changelog(releases=[{"tag": "v1.1.0", "name": "x", "body": "y" * 20000}])
    row = image_row(changelog=cl)
    text = summary.source_text(ai, row, summary.CHANGELOG)
    ai.data_dir.mkdir(parents=True, exist_ok=True)
    (ai.data_dir / config.SETTINGS_FILE).write_text(json.dumps({"version": 1, "values": {"ai_release_chars": 2000}}))
    with pytest.raises(summary.SummaryError, match="settings changed"):
        summary.summarize(ai, Store(ai.data_dir), row, summary.CHANGELOG, text)
    assert model.requests == []



# -- limits PR, review round 1 ----------------------------------------------------------------------------------
def test_limits_r1_the_new_settings_are_controllerds_own_names():
    # The self-update's environment parity check leaves out exactly the names
    # controllerd defines, read from Settings.from_env's code.
    for name in ("CONTROLLERD_AI_MAX_ITEMS", "CONTROLLERD_AI_MAX_INPUT", "CONTROLLERD_AI_MAX_RELEASE_CHARS"):
        assert name in config.CONTROLLERD_NAMES
