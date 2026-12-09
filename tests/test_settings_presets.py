"""The Settings page's "Fill in for a service" presets (settings_page.PRESETS)."""

import json
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path

import pytest

from controllerd import settings_page, summary, web
from controllerd.config import SETTINGS_FILE

from test_settings_page import KEY, PASSWORD, ai_settings, client, form, save  # noqa: F401 - fixtures

IDS = [p["id"] for p in settings_page.PRESETS]


def test_presets_cover_the_popular_paid_services():
    assert {"openai", "anthropic", "gemini"} <= set(IDS)
    assert len(IDS) == len(set(IDS))
    for p in settings_page.PRESETS:
        assert p["provider"] in summary.PROVIDERS and p["model"] and p["label"]
        keys = urllib.parse.urlsplit(p["keys"])
        assert keys.scheme == "https" and keys.hostname and not keys.query


@pytest.mark.parametrize("pid", IDS)
def test_each_preset_saves_and_sends_to_its_own_server(client, ai_settings, pid):  # noqa: F811
    """Filled in and saved with a new key, as the page sends it: the save
    passes every check, summaries are on, and requests go to the preset's
    server with the key in the header that server reads."""
    p = next(x for x in settings_page.PRESETS if x["id"] == pid)
    r = save(client, ai_provider=p["provider"], ai_base_url=p["base_url"], ai_model=p["model"],
             ai_api_key_action="set", ai_api_key="sk-preset-key")
    assert r.status_code == 200, r.text
    current = summary.current(ai_settings)
    assert summary.enabled(current) and not summary.problem(current)
    assert settings_page.matching_preset(current) == pid
    url, headers, body = summary._request_for(current, "a changelog")
    endpoint = next(x for x in settings_page.presets() if x["id"] == pid)["endpoint"]
    assert url.startswith(endpoint + "/")
    if p["provider"] == "anthropic":
        assert url.endswith("/messages") and headers["x-api-key"] == "sk-preset-key"
    else:
        assert url.endswith("/chat/completions") and headers["Authorization"] == "Bearer sk-preset-key"
    assert json.loads(body)["model"] == p["model"]


def test_a_preset_on_another_server_still_needs_its_key(client, ai_settings):  # noqa: F811
    """Filling in only changes the form: saving Gemini with "keep" is refused
    like any other move to another server, and nothing is saved."""
    p = next(x for x in settings_page.PRESETS if x["id"] == "gemini")
    r = save(client, ai_provider=p["provider"], ai_base_url=p["base_url"], ai_model=p["model"])
    assert r.status_code == 400 and "enter the API key" in r.json()["error"]
    assert not (ai_settings.data_dir / SETTINGS_FILE).exists()


def test_the_page_offers_the_presets_and_picks_the_current_one(client, ai_settings):  # noqa: F811
    page = client.get("/settings").text
    select = re.search(r'<select id="ai_preset"[^>]*>(.*?)</select>', page, re.S)
    assert select
    for p in settings_page.PRESETS:
        assert f'value="{p["id"]}"' in select.group(1)
    assert re.search(r'value="openai" selected', select.group(1))  # the fixture's own API
    assert KEY not in page
    presets = json.loads(re.search(r"data-presets='([^']*)'", page).group(1).replace("&#34;", '"')
                         .replace("&amp;", "&").replace("&#39;", "'"))
    assert [x["id"] for x in presets] == IDS
    assert re.search(r'data-endpoint="https://api.openai.com"', page)
    assert re.search(r'data-has-key="1"', page)


def test_matching_ignores_a_trailing_slash(ai_settings):  # noqa: F811
    ai_settings.ai_base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
    assert settings_page.matching_preset(ai_settings) == "gemini"
    ai_settings.ai_base_url = "http://ollama:11434/v1"
    assert settings_page.matching_preset(ai_settings) == ""


def test_a_key_that_cant_be_used_here_isnt_offered_to_keep(client, ai_settings):  # noqa: F811
    """A key bound to another server (summaries paused) doesn't count as a
    key Fill in can keep."""
    assert save(client, ai_api_key_action="set", ai_api_key="sk-x").status_code == 200
    data = json.loads((ai_settings.data_dir / SETTINGS_FILE).read_text())
    data["key_for"] = "https://elsewhere.example"  # as if .env had moved the server since
    (ai_settings.data_dir / SETTINGS_FILE).write_text(json.dumps(data))
    assert "enter it again" in summary.problem(summary.current(ai_settings))
    page = client.get("/settings").text
    assert 'data-has-key=""' in page


# -- the browser side -------------------------------------------------------------------------------------
NODE = shutil.which("node") or next(iter(sorted(Path("/root/.nvm/versions/node").glob("*/bin/node"))), None)

HARNESS = r"""
const fs = require("fs");
class El {
  constructor(id, props) {
    Object.assign(this, { id, value: "", hidden: false, checked: false, disabled: false, type: "text",
                          dataset: {}, listeners: {}, children: [], textContent: "", placeholder: "" }, props);
  }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatchEvent(ev) { (this.listeners[ev.type] || []).forEach((fn) => fn(ev)); }
  focus() { focused = this.id; }
  append(...parts) { this.children.push(...parts); }
  set textContent(v) { this._text = v; this.children = []; }
  get textContent() { return this._text + this.children.map((c) => typeof c === "string" ? c : c.textContent).join(""); }
}
let focused = null;
// Radios in one group, as a browser has them: checking one unchecks the rest.
let group = [];
class Radio extends El {
  get checked() { return this._checked; }
  set checked(v) { if (v) group.forEach((r) => { r._checked = false; }); this._checked = !!v; }
}
const radios = ["keep", "set", "none", "env"].map((v) => new Radio("r-" + v, { value: v, type: "radio" }));
group = radios;
radios[0].checked = true;
const els = {
  "settings-form": null,
  "settings-error": new El("settings-error"),
  ai_api_key: new El("ai_api_key", { hidden: true, type: "password" }),
  ai_provider: new El("ai_provider", { value: "openai", dataset: { urls: JSON.stringify(__URLS__) } }),
  ai_base_url: new El("ai_base_url"),
  ai_model: new El("ai_model", { value: "gpt-4o-mini" }),
  ai_preset: new El("ai_preset", { value: "", dataset: __DATASET__ }),
  "preset-fill": new El("preset-fill", { type: "button" }),
  "preset-note": new El("preset-note"),
  toast: new El("toast"),
};
const submit = new El("submit", { type: "submit" });
const form = new El("settings-form", {
  querySelector(sel) {
    if (sel === 'button[type="submit"]') return submit;
    if (sel === 'input[name="ai_api_key_action"]:checked') return radios.find((r) => r.checked) || null;
    const m = sel.match(/^input\[name="ai_api_key_action"\]\[value="(\w+)"\]$/);
    if (m) return radios.find((r) => r.value === m[1]) || null;
    throw new Error("unexpected selector " + sel);
  },
  querySelectorAll(sel) {
    if (sel === 'input[name="ai_api_key_action"]') return radios;
    throw new Error("unexpected selector " + sel);
  },
});
els["settings-form"] = form;
global.document = {
  querySelector: (sel) => (sel === 'meta[name="csrf-token"]' ? { content: "t" } : null),
  getElementById: (id) => els[id] || null,
  createElement: (tag) => new El(tag),
};
global.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
global.Event = class { constructor(type) { this.type = type; } };
const check = (r) => { r.checked = true; r.dispatchEvent(new Event("change")); };
eval(fs.readFileSync(__JS__, "utf8"));
const out = {};
const snap = (name) => {
  out[name] = { provider: els.ai_provider.value, base: els.ai_base_url.value, model: els.ai_model.value,
                placeholder: els.ai_base_url.placeholder, action: radios.find((r) => r.checked).value,
                keyHidden: els.ai_api_key.hidden, fillDisabled: els["preset-fill"].disabled,
                note: els["preset-note"].textContent, focused,
                links: els["preset-note"].children.filter((c) => typeof c !== "string").map((a) => [a.href, a.target, a.rel]) };
};
__SCENARIO__
console.log(JSON.stringify(out));
"""


def run_js(scenario: str, endpoint="https://api.openai.com", has_key="1") -> dict:
    if not NODE:
        pytest.skip("node isn't installed")
    js = Path(web.__file__).parent / "static" / "settings.js"
    dataset = {"presets": json.dumps(settings_page.presets()), "endpoint": endpoint, "hasKey": has_key}
    src = (HARNESS.replace("__URLS__", json.dumps(summary.PROVIDERS)).replace("__DATASET__", json.dumps(dataset))
           .replace("__JS__", json.dumps(str(js))).replace("__SCENARIO__", scenario))
    res = subprocess.run([str(NODE), "-e", src], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_fill_in_puts_the_preset_in_the_form_and_asks_for_its_key():
    out = run_js("""
      snap("start");
      els.ai_preset.value = "gemini"; els.ai_preset.dispatchEvent(new Event("change"));
      els["preset-fill"].dispatchEvent(new Event("click"));
      snap("gemini");
    """)
    assert out["start"]["fillDisabled"] is True  # nothing chosen yet
    g = out["gemini"]
    p = next(x for x in settings_page.PRESETS if x["id"] == "gemini")
    assert (g["provider"], g["base"], g["model"]) == (p["provider"], p["base_url"], p["model"])
    assert g["action"] == "set" and g["keyHidden"] is False and g["focused"] == "ai_api_key"
    assert g["links"] == [[p["keys"], "_blank", "noopener noreferrer"]]
    assert "Google Gemini" in g["note"] and "Enter its API key" in g["note"]


def test_fill_in_for_the_keys_own_server_keeps_the_key():
    """The fixture's key works at api.openai.com: Fill in for OpenAI keeps it,
    including after Gemini was filled in first (no empty "new key" left)."""
    out = run_js("""
      els.ai_preset.value = "gemini"; els["preset-fill"].dispatchEvent(new Event("click"));
      els.ai_preset.value = "openai"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("openai");
    """)
    o = out["openai"]
    assert (o["provider"], o["base"], o["model"]) == ("openai", "", "gpt-6-luna")
    assert o["action"] == "keep" and o["keyHidden"] is True and o["links"] == []
    assert "current key stays" in o["note"]
    assert o["placeholder"] == summary.PROVIDERS["openai"]


def test_fill_in_without_a_usable_key_asks_for_one():
    out = run_js("""
      els.ai_preset.value = "openai"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("openai");
    """, has_key="")
    assert out["openai"]["action"] == "set" and out["openai"]["keyHidden"] is False


def test_r1_a_key_typed_for_one_service_isnt_carried_to_another():
    """(r1) Fill in Gemini, type its key, then Fill in OpenAI: the Gemini key
    is cleared, not saved as the OpenAI one."""
    out = run_js("""
      els.ai_preset.value = "gemini"; els["preset-fill"].dispatchEvent(new Event("click"));
      els.ai_api_key.value = "gemini-key";
      els.ai_preset.value = "openai"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("openai");
      out.key = els.ai_api_key.value;
      els.ai_preset.value = "mistral"; els["preset-fill"].dispatchEvent(new Event("click"));
      els.ai_api_key.value = "mistral-key";
      els.ai_preset.value = "xai"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("xai");
      out.key2 = els.ai_api_key.value;
    """)
    assert out["key"] == "" and out["openai"]["action"] == "keep"
    assert out["key2"] == "" and out["xai"]["action"] == "set" and out["xai"]["focused"] == "ai_api_key"


def test_r1_the_note_doesnt_promise_a_key_the_form_drops():
    """(r1) "No key" chosen, then Fill in for the key's own server: the note
    mustn't say the current key stays."""
    out = run_js("""
      check(radios[2]);
      els.ai_preset.value = "openai"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("none");
    """)
    assert out["none"]["action"] == "none"
    assert "key stays" not in out["none"]["note"] and "Check the API key choice" in out["none"]["note"]


def test_r3_fill_in_always_clears_a_key_typed_before_it():
    """(r3) Whatever the form said when the key was typed (another preset,
    a base URL edited by hand, the same API spelled another way), Fill in
    clears it: a key goes only to a server it was typed for after Fill in."""
    out = run_js("""
      els.ai_preset.value = "gemini"; els["preset-fill"].dispatchEvent(new Event("click"));
      els.ai_api_key.value = "gemini-key";
      els.ai_base_url.value = "https://api.mistral.ai/v1";
      els.ai_preset.value = "mistral"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("edited");
      out.key = els.ai_api_key.value;
      els.ai_api_key.value = "mistral-key";
      els.ai_preset.value = "mistral"; els["preset-fill"].dispatchEvent(new Event("click"));
      out.key2 = els.ai_api_key.value;
    """)
    assert out["key"] == "" and out["edited"]["action"] == "set" and out["edited"]["focused"] == "ai_api_key"
    assert out["key2"] == ""


def test_r2_openai_reasoning_models_get_the_room_openai_advises(ai_settings):  # noqa: F811
    """(r2) A reasoning model's thinking counts against max_completion_tokens;
    OpenAI advises at least 25,000 so it isn't used up before the answer."""
    _url, _headers, body = summary._request_for(ai_settings, "notes", reasoning=True)
    assert json.loads(body)["max_completion_tokens"] >= 25000


def test_fill_in_for_the_keys_own_server_drops_an_empty_new_key_choice():
    """A replacement typed, then Fill in for the current key's own server:
    the typed text is cleared (r3), and with nothing typed the choice goes
    back to keeping the working key rather than an empty "new key"."""
    out = run_js("""
      check(radios[1]); els.ai_api_key.value = "typed";
      els.ai_preset.value = "openai"; els["preset-fill"].dispatchEvent(new Event("click"));
      snap("typed");
      out.key = els.ai_api_key.value;
    """)
    assert out["key"] == "" and out["typed"]["action"] == "keep" and out["typed"]["keyHidden"] is True
