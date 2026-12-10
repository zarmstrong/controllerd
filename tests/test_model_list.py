"""The Settings page's "Load models": the model list of the server the form
points at (summary.list_models, settings_page.for_listing and
POST /api/settings/models). Loopback fake APIs only."""

import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from controllerd import registry, settings_page, summary
from controllerd.auth import Users
from controllerd.config import SETTINGS_FILE
from controllerd.store import Store
from controllerd.web import create_app

SECRET = "sk-list-models-secret-1234"
PASSWORD = "a long enough password"
REAL_REQUEST = registry._request  # bound before conftest's guard replaces it


class FakeAPI:
    """GET <base>/models on loopback, OpenAI- or Anthropic-style; records
    every request."""

    def __init__(self):
        self.requests = []
        self.status = 200
        self.pages = {}  # after_id ("" for the first page) -> answer (dict, list or bytes)
        self.redirect = ""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 - the base class's name
                pass

            def do_GET(self):
                parts = urllib.parse.urlsplit(self.path)
                query = dict(urllib.parse.parse_qsl(parts.query))
                fake.requests.append({"path": parts.path, "query": query, "method": "GET",
                                      "headers": {k.lower(): v for k, v in self.headers.items()}})
                if fake.redirect:
                    self.send_response(302)
                    self.send_header("Location", fake.redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                reply = fake.pages.get(query.get("after_id", ""), {"data": []})
                out = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def do_POST(self):  # never: listing sends nothing but the GET
                fake.requests.append({"path": self.path, "method": "POST"})
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(registry, "_request", REAL_REQUEST)
    fake = FakeAPI()
    yield fake
    fake.close()


@pytest.fixture
def ai(settings, api):
    settings.ai_provider = "openai"
    settings.ai_base_url = api.url
    settings.ai_api_key = SECRET
    settings.ai_model = "gpt-4o-mini"
    return settings


# -- summary.list_models ----------------------------------------------------------------
def test_openai_compatible_list(ai, api):
    api.pages[""] = {"object": "list", "data": [
        {"id": "gpt-5-mini", "object": "model"}, {"id": "Claude-like", "name": "Pretty Name"},
        {"id": "gpt-4o-mini"}, {"id": "gpt-4o-mini"},  # twice: listed once
        {"id": "bad\x07id"}, {"id": "x" * 501}, {"id": ""}, {"id": 7}, "plain-string-id", None,
    ]}
    out = summary.list_models(ai)
    assert out == {"models": [{"id": "Claude-like", "name": "Pretty Name"}, {"id": "gpt-4o-mini", "name": ""},
                              {"id": "gpt-5-mini", "name": ""}, {"id": "plain-string-id", "name": ""}],
                   "more": False}
    (req,) = api.requests
    assert req["path"] == "/v1/models" and req["method"] == "GET"
    assert req["headers"]["authorization"] == f"Bearer {SECRET}"


def test_bare_list_and_models_key_answers(ai, api):
    api.pages[""] = [{"id": "llama3"}]
    assert [m["id"] for m in summary.list_models(ai)["models"]] == ["llama3"]
    api.pages[""] = {"models": [{"id": "qwen"}]}
    assert [m["id"] for m in summary.list_models(ai)["models"]] == ["qwen"]


def test_no_key_sends_no_credentials(ai, api):
    ai.ai_api_key = ""
    summary.list_models(ai)
    assert "authorization" not in api.requests[0]["headers"]


def test_anthropic_list_is_paged(ai, api):
    ai.ai_provider = "anthropic"
    api.pages[""] = {"data": [{"id": "claude-haiku-5-5", "display_name": "Claude Haiku 5.5"}],
                     "has_more": True, "last_id": "claude-haiku-5-5"}
    api.pages["claude-haiku-5-5"] = {"data": [{"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5"}],
                                     "has_more": False, "last_id": "claude-opus-5-5"}
    out = summary.list_models(ai)
    assert out["models"] == [{"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5"},
                             {"id": "claude-opus-5-5", "name": "Claude Opus 5.5"}]
    assert not out["more"]
    first, second = api.requests
    assert first["headers"]["x-api-key"] == SECRET and first["headers"]["anthropic-version"]
    assert "authorization" not in first["headers"]
    assert first["query"] == {"limit": "1000"} and second["query"] == {"limit": "1000", "after_id": "claude-haiku-5-5"}


def test_anthropic_paging_is_bounded(ai, api, monkeypatch):
    ai.ai_provider = "anthropic"
    monkeypatch.setattr(summary, "MAX_MODEL_PAGES", 3)
    for n in range(10):
        api.pages["" if n == 0 else f"m{n - 1}"] = {"data": [{"id": f"m{n}"}], "has_more": True, "last_id": f"m{n}"}
    out = summary.list_models(ai)
    assert len(api.requests) == 3 and [m["id"] for m in out["models"]] == ["m0", "m1", "m2"] and out["more"]


def test_the_list_is_capped(ai, api, monkeypatch):
    monkeypatch.setattr(summary, "MAX_MODELS", 3)
    api.pages[""] = {"data": [{"id": f"m{n}"} for n in range(10)]}
    out = summary.list_models(ai)
    assert len(out["models"]) == 3 and out["more"]


def test_errors_never_show_the_key_or_the_url_path(ai, api):
    api.status = 401
    api.pages[""] = {"error": {"message": f"Incorrect API key provided: {SECRET}"}}
    with pytest.raises(summary.SummaryError) as exc:
        summary.list_models(ai)
    assert "HTTP 401" in str(exc.value) and "Incorrect API key" in str(exc.value)
    assert SECRET not in str(exc.value) and "/v1" not in str(exc.value)
    # A server echoing the request's URL: the base URL's path may hold a token.
    ai.ai_base_url = api.url + "/tok-3f9a1c"
    api.pages[""] = {"error": {"message": f"Unknown route {ai.ai_base_url}/models (GET /v1/tok-3f9a1c/models)"}}
    with pytest.raises(summary.SummaryError) as exc:
        summary.list_models(ai)
    assert "HTTP 401: Unknown route" in str(exc.value) and "tok-3f9a1c" not in str(exc.value)
    # The key inside the path: replacing it first mustn't leave the rest of the path.
    ai.ai_base_url = api.url + f"/{SECRET}/route-secret"
    api.pages[""] = {"error": {"message": f"Unknown route {ai.ai_base_url}/models"}}
    with pytest.raises(summary.SummaryError) as exc:
        summary.list_models(ai)
    assert "route-secret" not in str(exc.value) and SECRET not in str(exc.value)
    ai.ai_base_url = api.url
    api.status, api.pages[""] = 200, b"<html>not json"
    with pytest.raises(summary.SummaryError, match="isn't JSON"):
        summary.list_models(ai)
    api.pages[""] = b'"just a string"'
    with pytest.raises(summary.SummaryError, match="unexpected answer"):
        summary.list_models(ai)
    ai.ai_base_url = "http://127.0.0.1:9/v1"  # nothing listens there
    with pytest.raises(summary.SummaryError) as exc:
        summary.list_models(ai)
    assert SECRET not in str(exc.value) and "/v1" not in str(exc.value)


def test_the_key_isnt_sent_on_to_another_host(ai, api):
    other = FakeAPI()
    try:
        for provider in ("openai", "anthropic"):
            ai.ai_provider = provider
            api.redirect = other.url + "/models"
            summary.list_models(ai)
            seen = other.requests[-1]["headers"]
            assert "authorization" not in seen and "x-api-key" not in seen
    finally:
        other.close()


def test_a_bad_base_url_sends_nothing(ai, api):
    ai.ai_base_url = "http://user:pw@127.0.0.1/v1"
    with pytest.raises(summary.SummaryError, match="must not hold credentials"):
        summary.list_models(ai)
    assert api.requests == []


# -- the console ----------------------------------------------------------------------------
@pytest.fixture
def client(ai):
    Users(Store(ai.data_dir)).set_password("zach", PASSWORD)
    ai.env_values = {"ai_provider": "openai", "ai_base_url": ai.ai_base_url, "ai_api_key": SECRET,
                     "ai_model": "gpt-4o-mini", "ai_auto": False, "ai_summarize_repos": False,
                     "ai_max_per_check": 10}
    app = create_app(ai, start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as c:
        page = c.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": csrf}, follow_redirects=False)
        c.csrf = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/").text).group(1)
        yield c


def load(client, **form):
    body = {"ai_provider": "openai", "ai_base_url": client.app.state.console.settings.ai_base_url,
            "ai_api_key_action": "keep"}
    body.update(form)
    return client.post("/api/settings/models", json=body, headers={"X-CSRF-Token": client.csrf})


def test_console_lists_the_models_and_saves_nothing(client, ai, api):
    api.pages[""] = {"data": [{"id": "gpt-5-mini"}, {"id": "gpt-4o-mini"}]}
    r = load(client)
    assert r.status_code == 200, r.text
    data = r.json()
    assert [m["id"] for m in data["models"]] == ["gpt-4o-mini", "gpt-5-mini"]
    assert data["endpoint"].startswith("http://127.0.0.1:") and not data["keyless"] and not data["key_left_out"]
    assert api.requests[0]["headers"]["authorization"] == f"Bearer {SECRET}"
    assert SECRET not in r.text
    assert not (ai.data_dir / SETTINGS_FILE).exists()
    page = client.get("/settings").text
    assert 'id="models-load"' in page and 'id="ai_model_pick"' in page


def test_console_needs_a_sign_in_and_the_csrf_token(client, ai, api):
    assert client.post("/api/settings/models", json={"ai_api_key_action": "keep"}).status_code == 403
    app = create_app(ai, start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as anon:
        assert anon.post("/api/settings/models", json={"ai_api_key_action": "keep"}).status_code == 401
    assert api.requests == []


def test_a_key_entered_now_goes_to_the_forms_server(client, ai, api):
    other = FakeAPI()
    try:
        other.pages[""] = {"data": [{"id": "llama3"}]}
        r = load(client, ai_base_url=other.url, ai_api_key_action="set", ai_api_key="sk-typed-now")
        assert r.status_code == 200 and [m["id"] for m in r.json()["models"]] == ["llama3"]
        assert other.requests[0]["headers"]["authorization"] == "Bearer sk-typed-now"
        assert api.requests == []
        assert ai.ai_api_key == SECRET and not (ai.data_dir / SETTINGS_FILE).exists()
    finally:
        other.close()


def test_a_key_for_another_server_is_left_out(client, ai, api):
    other = FakeAPI()
    try:
        other.pages[""] = {"data": [{"id": "llama3"}]}
        r = load(client, ai_base_url=other.url)  # "keep": the .env key is for the fake API's server
        assert r.status_code == 200 and r.json()["key_left_out"] and r.json()["keyless"]
        assert "authorization" not in other.requests[0]["headers"]
        other.status, other.pages[""] = 401, {"error": {"message": "missing key"}}
        r = load(client, ai_base_url=other.url)
        assert r.status_code == 502 and "HTTP 401: missing key" in r.json()["error"] and r.json()["key_left_out"]
        # "No key" asks with none, and says so without blaming the key's server.
        other.status, other.pages[""] = 200, {"data": []}
        r = load(client, ai_api_key_action="none")
        assert r.status_code == 200 and r.json()["keyless"] and not r.json()["key_left_out"]
        assert "authorization" not in api.requests[-1]["headers"]
    finally:
        other.close()


@pytest.mark.parametrize("form,message", [
    ({"ai_base_url": "ftp://127.0.0.1/v1"}, "must be an http(s) URL"),
    ({"ai_provider": "gemini"}, "provider must be one of"),
    ({"ai_api_key_action": "set", "ai_api_key": ""}, "Enter the API key"),
    ({"ai_api_key_action": "steal"}, "Unknown choice"),
])
def test_bad_forms_are_refused_before_any_request(client, api, form, message):
    r = load(client, **form)
    assert r.status_code == 400 and message in r.json()["error"]
    assert api.requests == []


def test_for_listing_ignores_the_fields_a_list_doesnt_need(ai):
    ai.env_values = None
    candidate, dropped = settings_page.for_listing(ai, {"ai_provider": "openai", "ai_base_url": ai.ai_base_url,
                                                        "ai_api_key_action": "keep", "ai_max_per_check": "oops",
                                                        "ai_model": "\x00"})
    assert candidate.ai_api_key == SECRET and not dropped
    with pytest.raises(settings_page.Invalid):
        settings_page.for_listing(ai, ["not", "a", "dict"])


def test_models_echoing_the_key_or_the_path_are_left_out(ai, api):
    ai.ai_base_url = api.url + "/tok-77aa"
    api.pages[""] = {"data": [{"id": "ok-model", "name": f"leak {SECRET}"}, {"id": f"m-{SECRET}"},
                              {"id": "path-/v1/tok-77aa"}, {"id": "fine", "name": "Fine"}]}
    out = summary.list_models(ai)
    assert out["models"] == [{"id": "fine", "name": "Fine"}, {"id": "ok-model", "name": ""}]


def test_deeply_nested_answers_are_errors_not_crashes(ai, api):
    deep = b"[" * 100000 + b"]" * 100000
    api.pages[""] = deep
    with pytest.raises(summary.SummaryError, match="isn't JSON"):
        summary.list_models(ai)
    api.status = 500
    with pytest.raises(summary.SummaryError, match="HTTP 500$"):
        summary.list_models(ai)


def test_lone_surrogates_are_left_out_and_a_bad_cursor_is_an_error(ai, api):
    api.pages[""] = b'{"data": [{"id": "bad\\ud800"}, {"id": "good", "name": "x\\udfff"}]}'
    assert summary.list_models(ai)["models"] == [{"id": "good", "name": ""}]
    ai.ai_provider = "anthropic"
    api.pages[""] = b'{"data": [{"id": "a"}], "has_more": true, "last_id": "\\ud800"}'
    with pytest.raises(summary.SummaryError, match="bad page cursor"):
        summary.list_models(ai)
    assert len(api.requests) == 2  # the bad cursor was never sent


def test_console_answers_json_for_odd_lists(client, api):
    api.pages[""] = b'{"data": [{"id": "bad\\ud800"}, {"id": "good"}]}'
    r = load(client)
    assert r.status_code == 200 and [m["id"] for m in r.json()["models"]] == ["good"]
    api.pages[""] = b"[" * 100000 + b"]" * 100000
    r = load(client)
    assert r.status_code == 502 and "isn't JSON" in r.json()["error"]


def test_an_api_error_with_a_lone_surrogate_is_still_json(client, api):
    api.status, api.pages[""] = 401, b'{"error": {"message": "bad \\ud800 key"}}'
    r = load(client)
    assert r.status_code == 502 and "HTTP 401: bad ? key" in r.json()["error"]


@pytest.mark.parametrize("cursor", [None, "", 7, "\ud800"])
def test_more_to_come_without_a_usable_cursor_is_an_error(ai, api, cursor):
    ai.ai_provider = "anthropic"
    page = {"data": [{"id": "a"}], "has_more": True}
    if cursor is not None:
        page["last_id"] = cursor
    api.pages[""] = json.dumps(page).encode()
    with pytest.raises(summary.SummaryError, match="bad page cursor"):
        summary.list_models(ai)
    assert len(api.requests) == 1


def test_a_redirect_to_a_bad_url_is_a_clean_error(client, api):
    api.redirect = f"http://127.0.0.1:{SECRET}/models"
    r = load(client)
    assert r.status_code == 502 and SECRET not in r.text and "bad URL" in r.json()["error"]
    with pytest.raises(registry.RegistryError, match="^bad URL$"):
        registry._request(api.url + "/models")


def test_limits_pr_the_list_ignores_the_summary_limits(ai):
    # (Limits PR, CI after #26 merged: the limits were required, so every list was refused.)
    ai.env_values = None
    form = {"ai_provider": "openai", "ai_base_url": ai.ai_base_url, "ai_api_key_action": "keep",
            "ai_max_items": "oops", "ai_max_input": -1}
    candidate, dropped = settings_page.for_listing(ai, form)
    assert candidate.ai_api_key == SECRET and not dropped
    ai.ai_max_items = 25
    assert settings_page.for_listing(ai, form)[0].ai_max_items == 25  # as they are now
