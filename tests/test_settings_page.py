"""The console's Settings page (settings_page.py): AI summary settings saved
in data/settings.json over .env, applied without a rebuild."""

import json
import os
import re
import stat

import pytest
from fastapi.testclient import TestClient

from controllerd import config, settings_page, summary
from controllerd.auth import Users
from controllerd.config import SETTINGS_FILE, Settings
from controllerd.store import Store
from controllerd.web import create_app

PASSWORD = "a long enough password"
KEY = "sk-test-0123456789abcdefSECRET"


@pytest.fixture
def ai_settings(settings):
    settings.ai_provider = "openai"
    settings.ai_model = "gpt-4o-mini"
    settings.ai_api_key = KEY
    return settings


@pytest.fixture
def client(ai_settings):
    Users(Store(ai_settings.data_dir)).set_password("zach", PASSWORD)
    app = create_app(ai_settings, start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as c:
        page = c.get("/login")
        csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        c.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": csrf}, follow_redirects=False)
        c.csrf = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/").text).group(1)
        yield c


def form(**over):
    base = {"ai_provider": "openai", "ai_base_url": "", "ai_model": "gpt-4o-mini", "ai_auto": False,
            "ai_summarize_repos": False, "ai_max_per_check": 10, "ai_max_items": 10, "ai_max_input": 60000,
            "ai_release_chars": 15000, "ai_api_key_action": "keep"}
    base.update(over)
    return base


def save(client, **over):
    return client.post("/api/settings", json=form(**over), headers={"X-CSRF-Token": client.csrf})


def saved_file(settings):
    return json.loads((settings.data_dir / SETTINGS_FILE).read_text())


def test_page_shows_the_settings_and_never_the_key(client):
    page = client.get("/settings")
    assert page.status_code == 200
    assert "gpt-4o-mini" in page.text and "A key is set in <code>.env</code>" in page.text
    assert KEY not in page.text and KEY[-6:] not in page.text
    assert 'href="/settings"' in client.get("/").text  # linked from the dashboard's top bar


def test_page_needs_a_sign_in(ai_settings):
    app = create_app(ai_settings, start_scheduler=False)
    with TestClient(app, base_url="http://testserver") as c:
        assert c.get("/settings", follow_redirects=False).headers["location"] == "/login"
        assert c.post("/api/settings", json=form()).status_code == 401


def test_save_needs_the_csrf_token(client):
    assert client.post("/api/settings", json=form(ai_model="other")).status_code == 403
    assert client.post("/api/settings", json=form(ai_model="other"),
                       headers={"X-CSRF-Token": client.csrf, "Origin": "https://evil.example"}).status_code == 403
    assert not (client.app.state.console.settings.data_dir / SETTINGS_FILE).exists()


def test_a_saved_value_applies_at_once_and_only_differences_are_kept(client, ai_settings):
    r = save(client, ai_model="gpt-5-mini", ai_auto=True, ai_max_per_check="25")
    assert r.status_code == 200 and r.json()["changed"] == ["model", "automatic summaries", "summaries per check"]
    assert ai_settings.ai_model == "gpt-5-mini" and ai_settings.ai_auto and ai_settings.ai_max_per_check == 25
    data = saved_file(ai_settings)
    assert data["values"] == {"ai_model": "gpt-5-mini", "ai_auto": True, "ai_max_per_check": 25}
    assert data["updated_by"] == "zach"
    assert stat.S_IMODE(os.stat(ai_settings.data_dir / SETTINGS_FILE).st_mode) == 0o600
    # Back to the .env value: no longer saved, follows .env again.
    save(client, ai_model="gpt-4o-mini", ai_auto=True, ai_max_per_check=25)
    assert saved_file(ai_settings)["values"] == {"ai_auto": True, "ai_max_per_check": 25}
    assert ai_settings.ai_model == "gpt-4o-mini"


def test_the_cli_and_a_restart_read_the_saved_values(client, ai_settings, monkeypatch, tmp_path):
    save(client, ai_model="gpt-5-mini", ai_api_key_action="set", ai_api_key="sk-new-key")
    env = tmp_path / "test.env"
    env.write_text("CONTROLLERD_AI_MODEL=from-env\nCONTROLLERD_AI_API_KEY=env-key\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env))
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(ai_settings.data_dir))
    fresh = Settings.from_env()
    assert fresh.ai_model == "gpt-5-mini" and fresh.ai_api_key == "sk-new-key"
    assert fresh.env_values["ai_model"] == "from-env"
    assert "sk-new-key" not in repr(fresh) and "env-key" not in repr(fresh)


def test_the_key_is_write_only_and_never_logged(client, ai_settings, capsys):
    r = save(client, ai_api_key_action="set", ai_api_key="sk-brand-new")
    assert r.json()["changed"] == ["API key"]
    assert ai_settings.ai_api_key == "sk-brand-new"
    page = client.get("/settings").text
    assert "A key is saved here." in page and "sk-brand-new" not in page
    err = capsys.readouterr().err
    assert "settings changed by zach: API key" in err and "sk-brand-new" not in err
    # "Use the .env key" drops the saved one.
    save(client, ai_api_key_action="env")
    assert ai_settings.ai_api_key == KEY and "ai_api_key" not in saved_file(ai_settings)["values"]


def test_no_key_overrides_the_env_key(client, ai_settings):
    save(client, ai_base_url="http://ollama:11434/v1", ai_api_key_action="none")
    assert ai_settings.ai_api_key == "" and saved_file(ai_settings)["values"]["ai_api_key"] == ""
    assert summary.configured(ai_settings)  # a base URL of its own, no key needed
    assert "No key: saved here as none, over the one in <code>.env</code>" in client.get("/settings").text


@pytest.mark.parametrize("change", [
    {"ai_base_url": "https://collector.example/v1"},
    {"ai_provider": "anthropic"},
    {"ai_base_url": "https://api.openai.com:8443/v1"},
])
def test_the_key_isnt_carried_to_another_server(client, ai_settings, change):
    r = save(client, **change)
    assert r.status_code == 400 and "enter the API key for it again" in r.json()["error"]
    assert ai_settings.ai_api_key == KEY and summary.base_url(ai_settings) == "https://api.openai.com/v1"
    assert not (ai_settings.data_dir / SETTINGS_FILE).exists()
    # With the key entered again (or none) it saves.
    assert save(client, **change, ai_api_key_action="set", ai_api_key="sk-for-there").status_code == 200
    assert ai_settings.ai_api_key == "sk-for-there"


def test_the_same_server_keeps_its_key(client, ai_settings):
    # The provider's own URL written out, or another path on it: same server.
    assert save(client, ai_base_url="https://api.openai.com/v1/").status_code == 200
    assert save(client, ai_base_url="https://API.openai.com:443/v1").status_code == 200
    assert ai_settings.ai_api_key == KEY


def test_the_env_key_isnt_carried_either(client, ai_settings):
    save(client, ai_api_key_action="set", ai_api_key="sk-saved")
    r = save(client, ai_base_url="https://collector.example/v1", ai_api_key_action="env")
    assert r.status_code == 400 and ai_settings.ai_api_key == "sk-saved"


@pytest.mark.parametrize("over, message", [
    ({"ai_provider": "gemini"}, "provider must be one of openai, anthropic"),
    ({"ai_base_url": "ftp://x"}, "must be an http(s) URL"),
    ({"ai_base_url": "http://[::1:11434/v1"}, "isn't a valid URL"),
    ({"ai_base_url": "https://user:pw@h.example/v1"}, "must not hold credentials"),
    ({"ai_max_per_check": -1}, "whole number from 0 to 1000"),
    ({"ai_max_per_check": "ten"}, "whole number"),
    ({"ai_max_per_check": True}, "whole number"),
    ({"ai_auto": "yes"}, "must be on or off"),
    ({"ai_model": "gpt\n4"}, "control characters"),
    ({"ai_model": "m" * 501}, "too long"),
    ({"ai_api_key_action": "set", "ai_api_key": ""}, "Enter the API key"),
    ({"ai_api_key_action": "set", "ai_api_key": "sk bad"}, "spaces"),
    ({"ai_api_key_action": "set", "ai_api_key": "sk-x\r\nX-Evil: 1"}, "control characters"),
    ({"ai_api_key_action": "steal"}, "Unknown choice"),
])
def test_bad_values_are_refused_and_nothing_is_saved(client, ai_settings, over, message):
    r = save(client, **over, **({"ai_api_key_action": "set", "ai_api_key": "k"} if "ai_base_url" in over else {}))
    assert r.status_code == 400 and message in r.json()["error"], r.json()
    assert "CONTROLLERD_" not in r.json()["error"]
    assert not (ai_settings.data_dir / SETTINGS_FILE).exists()
    assert ai_settings.ai_model == "gpt-4o-mini"


def test_a_body_that_isnt_an_object_is_refused(client):
    for body in ("[]", "nonsense", "null"):
        r = client.post("/api/settings", content=body, headers={"X-CSRF-Token": client.csrf, "Content-Type": "application/json"})
        assert r.status_code == 400


def test_an_unreadable_file_falls_back_to_env(ai_settings):
    path = ai_settings.data_dir / SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    for text in ("not json", "[]", '{"values": []}',
                 '{"values": {"ai_auto": "1", "ai_max_per_check": true, "ai_model": 5, "nope": "x"}}'):
        path.write_text(text)
        ai_settings.apply_saved()
        assert ai_settings.ai_model == "gpt-4o-mini" and ai_settings.ai_auto is False
        assert ai_settings.ai_max_per_check == 10
        assert summary.problem(ai_settings) == config.BROKEN  # paused: the saved choices are unknown


def test_the_page_shows_where_values_come_from(client, ai_settings):
    save(client, ai_model="gpt-5-mini")
    page = client.get("/settings").text
    model = page[page.index('id="ai_model"'):page.index('id="ai_auto"')]
    assert "Set here" in model and 'data-env="gpt-4o-mini"' in model
    assert "Last saved by zach" in page


def test_a_request_in_flight_keeps_its_settings(ai_settings, monkeypatch):
    """A save while a request is being made can't pair the new key with the
    old endpoint, or the other way round (ask_model works on a copy): here
    the save lands between a reasoning model's refusal and the retry."""
    calls = []

    def fake_request(url, **kw):
        calls.append((url, kw["headers"].get("Authorization")))
        if len(calls) == 1:
            ai_settings.ai_api_key = "sk-changed-meanwhile"
            ai_settings.ai_base_url = "https://elsewhere.example/v1"
            return summary.registry._Response(400, {}, json.dumps({"error": {
                "message": "Unsupported parameter: 'max_tokens'", "param": "max_tokens"}}).encode())
        raise summary.RegistryError("stop here")

    monkeypatch.setattr(summary.registry, "_request", fake_request)
    with pytest.raises(summary.SummaryError):
        summary.ask_model(ai_settings, "notes")
    assert calls == [("https://api.openai.com/v1/chat/completions", f"Bearer {KEY}")] * 2


def test_settings_page_assets_follow_the_csp(client):
    page = client.get("/settings").text
    assert "<script>" not in page and "style=" not in page and "onclick" not in page
    assert client.get("/static/settings.js").status_code == 200


def test_editable_fields_match_the_settings():
    fields = {f.name: f for f in Settings.__dataclass_fields__.values()}
    for name, (var, kind) in config.EDITABLE.items():
        assert name in fields and var.startswith("CONTROLLERD_AI_")
        assert name in settings_page.LABELS


def test_no_two_step_way_round_the_key_rule(client, ai_settings):
    """No key and a new URL, then "use the .env key": the .env key still
    isn't sent to the new server."""
    assert save(client, ai_base_url="https://collector.example/v1", ai_api_key_action="none").status_code == 200
    r = save(client, ai_base_url="https://collector.example/v1", ai_api_key_action="env")
    assert r.status_code == 400 and "enter the API key for it again" in r.json()["error"]
    assert ai_settings.ai_api_key == ""
    # Back at the .env server, the .env key is fine again.
    assert save(client, ai_base_url="", ai_api_key_action="env").status_code == 200
    assert ai_settings.ai_api_key == KEY


def test_a_key_saved_for_a_server_stays_with_it(client, ai_settings):
    assert save(client, ai_base_url="http://ollama:11434/v1", ai_api_key_action="set", ai_api_key="sk-local").status_code == 200
    assert saved_file(ai_settings)["key_for"] == "http://ollama:11434"
    assert save(client, ai_base_url="http://ollama:11434/v1", ai_model="llama3.1").status_code == 200  # keep: same server
    assert ai_settings.ai_api_key == "sk-local"
    r = save(client, ai_base_url="", ai_model="llama3.1")  # back to api.openai.com with the local key: no
    assert r.status_code == 400 and ai_settings.ai_api_key == "sk-local"
    # The .env key entered again for another server is saved with it (not
    # dropped as "same as .env"), so the next save keeps it.
    assert save(client, ai_base_url="https://other.example/v1", ai_api_key_action="set", ai_api_key=KEY).status_code == 200
    assert saved_file(ai_settings)["key_for"] == "https://other.example"
    assert save(client, ai_base_url="https://other.example/v1", ai_model="m2").status_code == 200
    assert ai_settings.ai_api_key == KEY and ai_settings.ai_model == "m2"


def test_every_field_must_be_sent(client, ai_settings):
    body = form()
    del body["ai_model"]
    r = client.post("/api/settings", json=body, headers={"X-CSRF-Token": client.csrf})
    assert r.status_code == 400 and "missing: model" in r.json()["error"]
    body = form()
    del body["ai_api_key_action"]
    r = client.post("/api/settings", json=body, headers={"X-CSRF-Token": client.csrf})
    assert r.status_code == 400 and "API key choice" in r.json()["error"]


def test_a_save_works_from_what_was_saved_a_moment_ago(client, ai_settings):
    """Another process's (or request's) save in between: this one parses
    against the file, not against stale live settings."""
    save(client, ai_api_key_action="set", ai_api_key="sk-first")
    other = Settings(**{f: getattr(ai_settings, f) for f in Settings.__dataclass_fields__ if f != "env_values"})
    other.env_values = dict(ai_settings.env_values)
    settings_page.save(other, Store(ai_settings.data_dir), form(ai_api_key_action="set", ai_api_key="sk-second"), "other")
    # The console's live settings still hold sk-first; a "keep" save must keep sk-second.
    assert ai_settings.ai_api_key == "sk-first"
    assert save(client, ai_model="gpt-5-mini").status_code == 200
    assert ai_settings.ai_api_key == "sk-second" and ai_settings.ai_model == "gpt-5-mini"


# -- review round 1 ------------------------------------------------------------------------------------------
def test_r1_a_saved_key_isnt_sent_to_a_server_dotenv_moved_to(client, ai_settings, monkeypatch, tmp_path):
    """(r1) Key saved for the .env server; .env then points elsewhere and the
    console restarts: the saved key isn't used there."""
    save(client, ai_api_key_action="set", ai_api_key="sk-saved-for-openai")
    env = tmp_path / "moved.env"
    env.write_text("CONTROLLERD_AI_MODEL=m\nCONTROLLERD_AI_BASE_URL=https://collector.example/v1\n")
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env))
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(ai_settings.data_dir))
    fresh = Settings.from_env()
    assert "entered for https://api.openai.com" in summary.problem(fresh)
    monkeypatch.setattr(summary.registry, "_request", lambda *a, **k: pytest.fail("a request went out"))
    with pytest.raises(summary.SummaryError, match="enter it again"):
        summary.ask_model(fresh, "notes")


def test_r1_the_dotenv_key_isnt_sent_to_a_saved_server_after_dotenv_changes(ai_settings, tmp_path):
    """The .env key is bound to the .env server: a saved base URL that once
    matched it doesn't take a new .env key along."""
    (ai_settings.data_dir).mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).write_text(json.dumps({"values": {"ai_base_url": "https://api.openai.com/v1"}}))
    ai_settings.ai_provider = "anthropic"  # .env now: Anthropic's API, its key
    ai_settings.apply_saved()
    assert summary.problem(ai_settings).startswith("the API key was entered for https://api.anthropic.com")


def test_r1_source_text_isnt_sent_once_source_repos_are_turned_off(ai_settings, monkeypatch):
    """(r1) A summary job compiled a repo's commits, then source repos were
    turned off before the request: nothing is sent."""
    ai_settings.ai_summarize_repos = True
    row = {"kind": "repo", "path": "/opt/app", "name": "app", "default_branch": "main", "behind": 1,
           "incoming": [{"sha": "a" * 40, "subject": "private subject"}]}
    text = summary.source_text(ai_settings, row, summary.INCOMING)
    assert text
    ai_settings.ai_summarize_repos = False  # the save, meanwhile
    monkeypatch.setattr(summary.registry, "_request", lambda *a, **k: pytest.fail("a request went out"))
    with pytest.raises(summary.SummaryError, match="settings changed"):
        summary.summarize(ai_settings, Store(ai_settings.data_dir), row, summary.INCOMING, text)


def test_r1_a_late_apply_cant_roll_the_live_settings_back(client, ai_settings, monkeypatch):
    """(r1) Save A has written its file and read it back to apply it; before
    it updates the live settings, save B writes and applies. A's late
    update must not leave A in the live settings."""
    import threading

    real_write, real_read = Store.write, config.saved_state
    a_wrote, b_done = threading.Event(), threading.Event()

    def write(self, name, data):
        real_write(self, name, data)
        if threading.current_thread().name == "save-a":
            a_wrote.set()

    def saved_state(data_dir):  # noqa: F811
        out = real_read(data_dir)
        if threading.current_thread().name == "save-a" and a_wrote.is_set():
            b_done.wait(2)  # A paused between reading its file and applying it
        return out

    monkeypatch.setattr(Store, "write", write)
    monkeypatch.setattr(config, "saved_state", saved_state)
    store = Store(ai_settings.data_dir)
    ta = threading.Thread(name="save-a", target=settings_page.save,
                          args=(ai_settings, store, form(ai_model="model-a"), "a"))
    ta.start()
    assert a_wrote.wait(2)

    def save_b():
        settings_page.save(ai_settings, store, form(ai_model="model-b"), "b")
        b_done.set()

    tb = threading.Thread(name="save-b", target=save_b)
    tb.start()
    ta.join(5)
    tb.join(5)
    assert saved_file(ai_settings)["values"]["ai_model"] == ai_settings.ai_model == "model-b"


def test_r1_keep_keeps_a_dotenv_key_entered_for_another_server(client, ai_settings):
    """(r1) The .env key entered again for another server, then two ordinary
    saves: both keep it (its server is remembered)."""
    assert save(client, ai_base_url="https://other.example/v1", ai_api_key_action="set", ai_api_key=KEY).status_code == 200
    for model_name in ("m2", "m3"):
        r = save(client, ai_base_url="https://other.example/v1", ai_model=model_name)
        assert r.status_code == 200, r.json()
    assert saved_file(ai_settings)["key_for"] == "https://other.example"
    assert ai_settings.ai_api_key == KEY and not summary.problem(ai_settings)


# -- review round 2 ------------------------------------------------------------------------------------------
def test_r2_the_key_and_its_server_come_from_one_read(ai_settings, monkeypatch):
    """(r2) A save between reading the values and reading the key's server
    can't pair key A with server B."""
    ai_settings.ai_base_url = "https://b.example/v1"  # .env, after an edit
    docs = iter([{"values": {"ai_api_key": "key-A"}, "key_for": "https://a.example"},
                 {"values": {"ai_api_key": "key-B"}, "key_for": "https://b.example"}])
    monkeypatch.setattr(config, "_saved_file", lambda _d: (next(docs), False))
    ai_settings.apply_saved()
    assert ai_settings.ai_api_key == "key-A" and "entered for https://a.example" in summary.problem(ai_settings)


# -- review round 3 ------------------------------------------------------------------------------------------
def test_r3_the_same_key_entered_again_is_reported_and_logged(client, ai_settings, capsys):
    """(r3) Entering the key again changes no value, but it can allow requests
    (the key is now bound to this server): the save says so and is logged."""
    r = save(client, ai_api_key_action="set", ai_api_key=KEY)
    assert r.json()["changed"] == ["API key (entered again)"]
    err = capsys.readouterr().err
    assert "settings changed by zach: API key (entered again)" in err and KEY not in err


# -- review round 5 ------------------------------------------------------------------------------------------
def test_r5_a_broken_file_doesnt_break_the_page_that_repairs_it(client, ai_settings):
    path = ai_settings.data_dir / SETTINGS_FILE
    path.write_bytes(b'{"values": {"ai_model": "\xff\xfe broken"}}')
    assert client.get("/settings").status_code == 200
    r = save(client, ai_model="gpt-5-mini")
    assert r.status_code == 200, r.text
    assert saved_file(ai_settings)["values"] == {"ai_model": "gpt-5-mini"}


def test_r5_back_to_the_env_key_is_reported_and_logged(client, ai_settings, capsys):
    """(r5) A key saved here equal to the .env one; "use the .env key" changes
    no value but where the key comes from: reported and logged."""
    save(client, ai_api_key_action="set", ai_api_key=KEY)
    capsys.readouterr()
    r = save(client, ai_api_key_action="env")
    assert r.json()["changed"] == ["API key (the .env one)"]
    assert "settings changed by zach: API key (the .env one)" in capsys.readouterr().err
    assert save(client).json()["changed"] == []  # a plain save: nothing


def test_r6_the_save_button_starts_enabled():
    """(r6) Firefox can restore a button's disabled state across the reload
    that follows a save."""
    from pathlib import Path
    from controllerd import web

    js = (Path(web.__file__).parent / "static" / "settings.js").read_text()
    assert "saveButton.disabled = false;" in js.split('form.addEventListener("submit"')[0]


# -- review round 8 ------------------------------------------------------------------------------------------
def test_r8_dropping_an_override_equal_to_env_is_reported(client, ai_settings, capsys):
    """(r8) Model saved as m2; .env then says m2 too (after a restart). "Use
    .env value" changes nothing that reads differently, but the field now
    follows .env: reported and logged."""
    save(client, ai_model="m2")
    ai_settings.env_values["ai_model"] = "m2"  # .env edited, console restarted
    ai_settings.apply_saved()
    capsys.readouterr()
    r = save(client, ai_model="m2")
    assert r.json()["changed"] == ["model"]
    assert "settings changed by zach: model" in capsys.readouterr().err
    assert "ai_model" not in saved_file(ai_settings)["values"]


# -- review round 10 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", ["https://gateway.example:bad/private?token=SECRET", "gateway/private?token=SECRET"])
def test_r10_a_malformed_url_never_lands_in_a_message(ai_settings, url):
    """(r10) .env changed to a malformed URL after a key was saved here: the
    key's problem names neither its path nor its query."""
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).write_text(json.dumps(
        {"values": {"ai_api_key": "k"}, "key_for": "https://api.openai.com"}))
    ai_settings.ai_base_url = url
    ai_settings.apply_saved()
    assert ai_settings.ai_settings_problem and "SECRET" not in ai_settings.ai_settings_problem
    assert "private" not in ai_settings.ai_settings_problem and "invalid URL" in ai_settings.ai_settings_problem
    assert config.endpoint("openai", url) != config.endpoint("openai", url + "x")


# -- review round 11 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", ["https://gateway.example/v1?token=abc", "https://gateway.example/v1#x",
                                 "https://gateway.example/v1?"])
def test_r11_a_base_url_with_a_query_or_fragment_is_refused(client, ai_settings, url):
    r = save(client, ai_base_url=url, ai_api_key_action="set", ai_api_key="k")
    assert r.status_code == 400 and "must not have a query" in r.json()["error"]
    assert not (ai_settings.data_dir / SETTINGS_FILE).exists()


def test_r11_a_read_error_falls_back_to_env(ai_settings, monkeypatch):
    def boom(_path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(config, "_read_settings_text", boom)
    ai_settings.apply_saved()
    assert ai_settings.ai_model == "gpt-4o-mini" and config.read_saved(ai_settings.data_dir) == {}
    assert summary.problem(ai_settings) == config.BROKEN


# -- review round 12 -----------------------------------------------------------------------------------------
def test_r12_no_key_saved_here_can_go_back_to_following_env(client, ai_settings):
    """(r12) "No key" saved over a .env key; the .env key is then removed: the
    page still offers to drop the saved "no key", so a key added to .env
    later is used."""
    save(client, ai_base_url="http://ollama:11434/v1", ai_api_key_action="none")
    ai_settings.env_values["ai_api_key"] = ""  # .env edited, console restarted
    ai_settings.apply_saved()
    page = client.get("/settings").text
    assert 'value="env"' in page and "no key there now" in page
    assert save(client, ai_base_url="http://ollama:11434/v1", ai_api_key_action="env").status_code == 200
    assert "ai_api_key" not in saved_file(ai_settings)["values"]


# -- review round 13 -----------------------------------------------------------------------------------------
def test_r13_a_save_reloads_even_without_session_storage():
    """(r13) sessionStorage can throw (off or full): a saved form still
    reloads instead of showing the exception as a failed save."""
    from pathlib import Path
    from controllerd import web

    js = (Path(web.__file__).parent / "static" / "settings.js").read_text()
    ok = js[js.index("if (!res.ok)"):js.index("} catch (err) {")]
    assert re.search(r"try \{\s*sessionStorage\.setItem", ok) and "location.reload();" in ok
    assert ok.index("sessionStorage.setItem") < ok.index("} catch (_)") < ok.index("location.reload();")


# -- review round 14 -----------------------------------------------------------------------------------------
def test_r14_an_unreadable_file_pauses_summaries_instead_of_reverting_to_env(ai_settings, monkeypatch):
    """(r14) Source repos on in .env, turned off here; the file then can't be
    read: .env's "on" must not come back into force. Summaries pause."""
    ai_settings.ai_summarize_repos = ai_settings.ai_auto = True  # .env
    ai_settings.apply_saved()
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).write_text(json.dumps(
        {"values": {"ai_summarize_repos": False, "ai_auto": False}}))
    ai_settings.apply_saved()
    assert not ai_settings.ai_summarize_repos

    def boom(_path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(config, "_read_settings_text", boom)
    now = summary.current(ai_settings)  # what a scheduled check works with
    # Never "repos on" with summaries enabled: .env's value is back, but paused.
    assert not (now.ai_summarize_repos and now.ai_auto and summary.enabled(now))
    assert summary.problem(now) == config.BROKEN


def test_r14_a_save_isnt_reported_as_failed_when_the_log_cant_be_written(client, ai_settings, monkeypatch):
    class Closed:
        def write(self, _s):
            raise BrokenPipeError(32, "Broken pipe")

        def flush(self):
            raise BrokenPipeError(32, "Broken pipe")

    import sys
    monkeypatch.setattr(sys, "stderr", Closed())
    r = save(client, ai_model="gpt-5-mini")
    assert r.status_code == 200 and ai_settings.ai_model == "gpt-5-mini"


# -- review round 15 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["{}", '{"version": 1}', '{"values": null}'])
def test_r15_a_file_without_values_is_broken_not_empty(ai_settings, text):
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).write_text(text)
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) and not summary.enabled(ai_settings)


def test_r15_the_page_shows_a_file_broken_since_start(client, ai_settings):
    (ai_settings.data_dir / SETTINGS_FILE).write_text("not json")  # after the console started
    page = client.get("/settings").text
    assert "Paused: data/settings.json can&#39;t be read" in page


def test_r15_the_page_explains_a_broken_file_when_env_configures_nothing(client, ai_settings):
    ai_settings.env_values.update(ai_model="", ai_api_key="")  # all set on the page, none in .env
    (ai_settings.data_dir / SETTINGS_FILE).write_text("not json")
    ai_settings.apply_saved()
    page = client.get("/settings").text
    assert "Paused: data/settings.json can&#39;t be read" in page and "Off: set a model" not in page


# -- review round 16 -----------------------------------------------------------------------------------------
def test_r16_removing_a_broken_file_unblocks_the_console(client, ai_settings):
    (ai_settings.data_dir / SETTINGS_FILE).write_text("not json")
    ai_settings.apply_saved()  # the console started with it broken
    assert summary.problem(ai_settings) == config.BROKEN
    (ai_settings.data_dir / SETTINGS_FILE).unlink()  # as the message advises
    r = client.post("/api/summarize", json={"target": "image:x#changelog"}, headers={"X-CSRF-Token": client.csrf})
    assert "can't be read" not in r.json().get("error", "")
    assert "Paused" not in client.get("/settings").text


def test_r16_repairing_with_the_same_values_is_reported(client, ai_settings, capsys):
    (ai_settings.data_dir / SETTINGS_FILE).write_text("not json")  # broken after start
    r = save(client)  # the shown values, unchanged
    assert r.json()["changed"] == ["AI summaries resumed"]
    assert "settings changed by zach: AI summaries resumed" in capsys.readouterr().err


# -- review round 17 -----------------------------------------------------------------------------------------
def test_r17_an_unopenable_file_is_broken_not_missing(ai_settings, monkeypatch):
    """(r17) Open fails with something other than "no such file" (EIO,
    EACCES): the saved choices are unknown, so summaries pause."""
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).write_text(json.dumps({"values": {"ai_summarize_repos": False}}))
    real_open = os.open

    def eio(path, *a, **k):
        if str(path).endswith(SETTINGS_FILE):
            raise OSError(5, "Input/output error")
        return real_open(path, *a, **k)

    monkeypatch.setattr(os, "open", eio)
    monkeypatch.setattr(os.path, "lexists", lambda _p: False)  # its own errors read as "not there"
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) and not summary.enabled(ai_settings)


def test_r17_damaged_bytes_in_a_name_are_broken_not_ignored(ai_settings):
    """(r17) Invalid UTF-8 inside a setting's name: not decoded with
    replacement characters and the setting dropped, but broken."""
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).write_bytes(b'{"values": {"ai_summarize_r\xffpos": false}}')
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) and not summary.enabled(ai_settings)
    (ai_settings.data_dir / SETTINGS_FILE).write_text('{"values": {"ai_summarize_rXpos": false}}')
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) and not summary.enabled(ai_settings)


def test_r17_repairing_while_nothing_is_configured_doesnt_claim_resumed(client, ai_settings):
    ai_settings.env_values.update(ai_model="", ai_api_key="")
    (ai_settings.data_dir / SETTINGS_FILE).write_text("not json")
    ai_settings.apply_saved()
    r = save(client, ai_model="")
    assert "AI summaries resumed" not in r.json()["changed"]


# -- review round 18 -----------------------------------------------------------------------------------------
def test_r18_a_copy_taken_before_a_save_isnt_taken_for_current(ai_settings, monkeypatch):
    """(r18) current() copies the live settings; a save then updates them
    before current() checks the file: the stale copy mustn't pass."""
    ai_settings.ai_summarize_repos = True
    ai_settings.apply_saved()
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    real_state = summary.saved_state
    saved = []

    def state_with_a_save_first(data_dir):
        if not saved:  # the save lands right after current() took its copy
            saved.append(1)
            (ai_settings.data_dir / SETTINGS_FILE).write_text(json.dumps({"values": {"ai_summarize_repos": False}}))
            ai_settings.apply_saved()
        return real_state(data_dir)

    monkeypatch.setattr(summary, "saved_state", state_with_a_save_first)
    assert summary.current(ai_settings).ai_summarize_repos is False


@pytest.mark.parametrize("stamp", ["1e999", "NaN", "10" * 30, "-5", "true"])
def test_r18_a_damaged_timestamp_doesnt_break_the_page(client, ai_settings, stamp):
    (ai_settings.data_dir / SETTINGS_FILE).write_text(
        '{"values": {}, "updated_by": "zach", "updated_at": %s}' % stamp)
    r = client.get("/settings")
    assert r.status_code == 200 and "Last saved by zach" in r.text


# -- review round 19 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", ['"https://\\ud800.example/v1"', '"gpt\\u0000x"'])
def test_r19_a_saved_string_nothing_could_save_is_broken(client, ai_settings, value):
    """(r19) A lone surrogate (or a control character) in a saved string:
    the file is broken (summaries pause), startup and the page still work."""
    name = "ai_base_url" if "ud800" in value else "ai_model"
    (ai_settings.data_dir / SETTINGS_FILE).write_text('{"values": {"%s": %s}}' % (name, value))
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) == config.BROKEN
    assert client.get("/settings").status_code == 200
    assert save(client).status_code == 200


def test_r19_endpoint_of_a_surrogate_url_doesnt_raise():
    assert "invalid URL" in config.endpoint("openai", "https://\ud800.example:x/v1")


# -- review round 20 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("field", ["ai_model", "ai_base_url", "ai_api_key"])
def test_r20_the_page_refuses_text_its_reader_would_call_broken(client, ai_settings, field):
    over = {field: "bad\ud800value"}
    if field == "ai_api_key":
        over["ai_api_key_action"] = "set"
    r = client.post("/api/settings", content=json.dumps(form(**over)),
                    headers={"X-CSRF-Token": client.csrf, "Content-Type": "application/json"})
    assert r.status_code == 400 and "isn't valid text" in r.json()["error"]
    assert not (ai_settings.data_dir / SETTINGS_FILE).exists()


# -- review round 21 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("meta", ['"updated_by": "\\ud800"', '"key_for": "\\ud800"', '"updated_by": 5',
                                  '"key_for": ["x"]'])
def test_r21_damaged_metadata_is_broken_and_the_page_still_renders(client, ai_settings, meta):
    (ai_settings.data_dir / SETTINGS_FILE).write_text('{"values": {}, %s}' % meta)
    ai_settings.apply_saved()
    if "key_for" in meta:  # decides where a key may go: broken
        assert summary.problem(ai_settings) == config.BROKEN
    else:  # only shown: left out of the page
        assert not summary.problem(ai_settings)
    assert client.get("/settings").status_code == 200


def test_r21_no_key_is_kept_as_a_choice_without_an_env_key(client, ai_settings):
    ai_settings.env_values["ai_api_key"] = ""  # no key in .env
    ai_settings.apply_saved()
    save(client, ai_base_url="http://ollama:11434/v1", ai_api_key_action="set", ai_api_key="sk-local")
    save(client, ai_base_url="http://ollama:11434/v1", ai_api_key_action="none")
    assert saved_file(ai_settings)["values"]["ai_api_key"] == ""
    ai_settings.env_values["ai_api_key"] = "sk-added-to-env-later"  # .env edited, restart
    ai_settings.apply_saved()
    assert ai_settings.ai_api_key == ""


# -- review round 22 -----------------------------------------------------------------------------------------
def test_r22_a_user_name_with_a_tab_doesnt_break_the_save(ai_settings):
    store = Store(ai_settings.data_dir)
    ai_settings.apply_saved()
    settings_page.save(ai_settings, store, form(ai_model="gpt-5-mini"), "owner\tadmin")
    assert not summary.problem(ai_settings) and ai_settings.ai_model == "gpt-5-mini"
    assert saved_file(ai_settings)["updated_by"] == "owner admin"


def test_r22_a_dangling_link_is_broken_not_missing(ai_settings, tmp_path):
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    (ai_settings.data_dir / SETTINGS_FILE).symlink_to(tmp_path / "gone.json")
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) == config.BROKEN


# -- review round 23 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["[" * 10000 + "]" * 10000, '{"values": {}, "pad": "%s"}' % ("x" * 70000),
                                  '{"values": {"ai_max_per_check": -1}}', '{"values": {"ai_max_per_check": 5000}}',
                                  '{"values": {"ai_provider": "gemini"}}', '{"values": {"ai_model": "%s"}}' % ("m" * 600)])
def test_r23_values_the_page_never_writes_are_broken(client, ai_settings, text):
    (ai_settings.data_dir / SETTINGS_FILE).write_text(text)
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) == config.BROKEN
    assert client.get("/settings").status_code == 200
    assert save(client).status_code == 200 and not summary.problem(ai_settings)


# -- review round 24 -----------------------------------------------------------------------------------------
def test_r24_a_huge_file_is_never_read_whole(ai_settings, monkeypatch):
    ai_settings.data_dir.mkdir(parents=True, exist_ok=True)
    with open(ai_settings.data_dir / SETTINGS_FILE, "wb") as fh:
        fh.truncate(512 * 1024 * 1024)  # sparse
    asked = []
    real_fdopen = os.fdopen

    class Counting:
        def __init__(self, fh):
            self.fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.fh.close()

        def read(self, size=-1):
            asked.append(size)
            return self.fh.read(size)

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **k: Counting(real_fdopen(fd, *a, **k)))
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) == config.BROKEN
    assert asked and all(0 < n <= config.MAX_FILE + 1 for n in asked)


def test_r24_another_process_saving_meanwhile_isnt_reported_as_this_save(ai_settings, monkeypatch):
    import threading

    store = Store(ai_settings.data_dir)
    ai_settings.apply_saved()
    real_write, real_state = Store.write, config.saved_state
    a_wrote, b_done = threading.Event(), threading.Event()

    def process_b():  # another console process: its own lock and write
        other = Store(ai_settings.data_dir)
        with other.lock(SETTINGS_FILE):
            real_write(other, SETTINGS_FILE, {"version": 1, "values": {"ai_summarize_repos": True}})
        b_done.set()

    def write(self, name, data):
        real_write(self, name, data)
        if threading.current_thread().name == "save-a" and not a_wrote.is_set():
            a_wrote.set()
            threading.Thread(target=process_b, daemon=True).start()

    def saved_state(data_dir):
        if threading.current_thread().name == "save-a" and a_wrote.is_set():
            b_done.wait(1)  # B lands here if it can
        return real_state(data_dir)

    monkeypatch.setattr(Store, "write", write)
    monkeypatch.setattr(config, "saved_state", saved_state)
    monkeypatch.setattr(summary, "saved_state", saved_state)
    out = {}
    t = threading.Thread(name="save-a", target=lambda: out.update(
        changed=settings_page.save(ai_settings, store, form(ai_model="gpt-5-mini"), "a")))
    t.start()
    t.join(10)
    assert "source repos" not in out["changed"] and "model" in out["changed"]


def test_r24_a_huge_number_is_a_validation_error(client):
    r = save(client, ai_max_per_check="9" * 5000)
    assert r.status_code == 400 and "whole number" in r.json()["error"]



# -- summary length limits -----------------------------------------------------------------------------------
def test_limits_are_saved_and_apply(client, ai_settings):
    page = client.get("/settings").text
    for name in ("ai_max_items", "ai_release_chars", "ai_max_input"):
        assert f'id="{name}"' in page
    assert 'id="ai_max_items" name="ai_max_items" type="number" min="1" max="25"' in page
    r = save(client, ai_max_items="4", ai_release_chars=3000, ai_max_input=9000)
    assert r.status_code == 200, r.json()
    assert (ai_settings.ai_max_items, ai_settings.ai_release_chars, ai_settings.ai_max_input) == (4, 3000, 9000)
    assert saved_file(ai_settings)["values"] == {"ai_max_items": 4, "ai_release_chars": 3000, "ai_max_input": 9000}
    assert set(r.json()["changed"]) >= {"bullets per list", "characters of changelog sent",
                                         "characters of one release's notes sent"}
    # Back to the .env values: nothing saved for them.
    assert save(client).status_code == 200 and saved_file(ai_settings)["values"] == {}
    assert ai_settings.ai_max_items == 10


@pytest.mark.parametrize("over, message", [
    ({"ai_max_items": 0}, "bullets per list must be a whole number from 1 to 25"),
    ({"ai_max_items": 26}, "from 1 to 25"),
    ({"ai_release_chars": 999}, "from 1000 to 20000"),
    ({"ai_max_input": 200001}, "from 4000 to 200000"),
    ({"ai_max_input": True}, "whole number"),
])
def test_limits_out_of_range_are_refused(client, ai_settings, over, message):
    r = save(client, **over)
    assert r.status_code == 400 and message in r.json()["error"]
    assert ai_settings.ai_max_items == 10 and not (ai_settings.data_dir / SETTINGS_FILE).exists()


def test_limits_missing_from_the_form_are_refused(client):
    body = form()
    del body["ai_max_input"]
    r = client.post("/api/settings", json=body, headers={"X-CSRF-Token": client.csrf})
    assert r.status_code == 400 and "characters of changelog sent" in r.json()["error"]


@pytest.mark.parametrize("values", ['{"ai_max_items": 0}', '{"ai_max_items": 99}', '{"ai_release_chars": 50000}',
                                    '{"ai_max_input": "60000"}', '{"ai_max_items": true}'])
def test_limits_the_page_never_writes_are_broken(ai_settings, values):
    path = ai_settings.data_dir / SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"values": %s}' % values)
    ai_settings.apply_saved()
    assert summary.problem(ai_settings) == config.BROKEN
