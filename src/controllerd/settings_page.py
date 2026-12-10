"""The console's Settings page: the AI summary settings, saved in
data/settings.json (config.SETTINGS_FILE) over the environment's values.

A saved value wins over .env and applies at once (the console's own
settings are updated in place; the host CLI reads the file at start). A value
equal to the .env one isn't saved, so the field follows .env again.

The API key is write-only: the page says whether one is set, and where, but
never shows it. A key isn't carried over to another endpoint: a save that
changes where requests go must enter the key again.

Stdlib only.
"""

from __future__ import annotations

import copy
import re
import threading
import time
import urllib.parse
from typing import Dict, List, Optional, Tuple

from . import summary
from .config import EDITABLE, SETTINGS_FILE, Settings, read_saved, read_saved_file, saved_state
from .config import clean_text
from .config import endpoint as config_endpoint

from .config import AI_LIMITS, MAX_KEY, MAX_PER_CHECK, MAX_TEXT  # noqa: E402 - shared with the file's reader

LABELS = {
    "ai_provider": "provider",
    "ai_base_url": "base URL",
    "ai_api_key": "API key",
    "ai_model": "model",
    "ai_auto": "automatic summaries",
    "ai_summarize_repos": "source repos",
    "ai_max_per_check": "summaries per check",
    "ai_max_items": "bullets per list",
    "ai_max_input": "characters of changelog sent",
    "ai_release_chars": "characters of one release's notes sent",
}


# Ready-made settings for popular paid AI services: the page's "Fill in"
# puts the provider, base URL and a suggested model in the form (nothing is
# saved until Save, through the same checks as any other value). Models are
# the services' small, fast ones, picked to answer within the request's token
# cap: over the OpenAI-compatible API (summary.answer_tokens: 1,700 at 10
# bullets per list) no model that thinks at
# length by default (DeepSeek, Groq's gpt-oss, Claude 5.5 through OpenRouter),
# whose thinking would eat the cap and cut the answer short. OpenAI's
# reasoning models are fine: the 400 they answer the first request with
# switches to the reasoning form (summary.ask_model). Anthropic requests
# leave room for Haiku 5.5's adaptive thinking (summary._request_for).
PRESETS = (
    {"id": "openai", "label": "OpenAI", "provider": "openai", "base_url": "",
     "model": "gpt-6-luna", "keys": "https://platform.openai.com/api-keys"},
    {"id": "anthropic", "label": "Anthropic (Claude)", "provider": "anthropic", "base_url": "",
     "model": "claude-haiku-5-5", "keys": "https://platform.claude.com/settings/keys"},
    {"id": "gemini", "label": "Google Gemini", "provider": "openai",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "model": "gemini-3.5-flash-lite", "keys": "https://aistudio.google.com/apikey"},
    {"id": "mistral", "label": "Mistral", "provider": "openai", "base_url": "https://api.mistral.ai/v1",
     "model": "mistral-small-latest", "keys": "https://console.mistral.ai/api-keys"},
    {"id": "xai", "label": "xAI (Grok)", "provider": "openai", "base_url": "https://api.x.ai/v1",
     "model": "grok-4.20-0309-non-reasoning", "keys": "https://console.x.ai"},
    {"id": "openrouter", "label": "OpenRouter (many models, one key)", "provider": "openai",
     "base_url": "https://openrouter.ai/api/v1",
     "model": "google/gemini-3.5-flash-lite", "keys": "https://openrouter.ai/settings/keys"},
)


def presets() -> List[dict]:
    """The presets as the page uses them: each with the server it sends to
    (what a key is bound to), so the page knows when Fill in needs a new key."""
    return [dict(p, endpoint=config_endpoint(p["provider"], p["base_url"])) for p in PRESETS]


def matching_preset(settings: Settings) -> str:
    """The preset the current provider and base URL are, or \"\"."""
    for p in PRESETS:
        if p["provider"] == settings.ai_provider and summary.base_url(settings) == \
                (p["base_url"] or summary.PROVIDERS[p["provider"]]).rstrip("/"):
            return p["id"]
    return ""


class Invalid(ValueError):
    """A value the page can't save; the message says which and why."""


def endpoint(settings: Settings) -> str:
    """Where requests go (scheme://host[:port]): what an API key is bound to."""
    return config_endpoint(settings.ai_provider, settings.ai_base_url)


def view(settings: Settings, store) -> dict:
    """What the page shows. Never the API key itself. Read from the file
    now (what checks and the CLI see), not the console's settings as last
    applied: a file broken since is shown as such."""
    settings = summary.current(settings)
    saved = read_saved(settings.data_dir)
    env = settings.env_values or {name: getattr(settings, name) for name in EDITABLE}
    meta = read_saved_file(settings.data_dir)  # tolerant: a broken file mustn't break the page that repairs it
    fields = {}
    for name, (var, _kind) in EDITABLE.items():
        if name == "ai_api_key":
            continue
        fields[name] = {"value": getattr(settings, name), "env": env.get(name), "saved": name in saved, "var": var}
    key_from = "here" if saved.get("ai_api_key") else ("env" if env.get("ai_api_key") else "")
    if "ai_api_key" in saved and not saved["ai_api_key"]:
        key_from = ""  # saved as "no key", over a .env one
    return {
        "fields": fields,
        "key": {"from": key_from, "saved": "ai_api_key" in saved, "env": bool(env.get("ai_api_key")),
                "var": EDITABLE["ai_api_key"][0]},
        "providers": list(summary.PROVIDERS),
        "provider_urls": summary.PROVIDERS,
        "presets": presets(),
        "limits": AI_LIMITS,
        # A key that works where requests go now: Fill in for the same
        # server keeps it; anywhere else (or with none) asks for one.
        "key_usable": bool(key_from) and not summary.problem(settings),
        "preset": matching_preset(settings),
        "on": summary.configured(settings),
        # A broken file is shown even when .env alone configures nothing (the
        # page's own settings are what's lost).
        "problem": summary.problem(settings) if summary.configured(settings) else settings.ai_settings_problem,
        "endpoint": endpoint(settings),
        "model": settings.ai_model,
        "updated_by": _shown_name(meta.get("updated_by")),
        "updated_at": _timestamp(meta.get("updated_at")),
    }


def _shown_name(value) -> str:
    """Who saved last, as the page can show it (a damaged name is left out)."""
    if not isinstance(value, str):
        return ""
    value = re.sub(r"[\x00-\x1f\x7f]", " ", value)[:64]
    return value if clean_text(value) else ""


def _timestamp(value) -> Optional[float]:
    """A shown time, or None for anything a damaged file may hold (NaN,
    infinity, out of range): the page that repairs it must render."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 < value < 32503680000 else None  # before the year 3000


def _text(form: dict, name: str, limit: int = MAX_TEXT) -> str:
    value = form.get(name, "")
    if not isinstance(value, str):
        raise Invalid(f"The {LABELS[name]} must be text")
    value = value.strip()
    if len(value) > limit:
        raise Invalid(f"The {LABELS[name]} is too long")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise Invalid(f"The {LABELS[name]} has control characters in it")
    if not clean_text(value):  # what the reader accepts, or the saved file would read as broken
        raise Invalid(f"The {LABELS[name]} isn't valid text")
    return value


def _bool(form: dict, name: str) -> bool:
    value = form.get(name, False)
    if not isinstance(value, bool):
        raise Invalid(f"The {LABELS[name]} setting must be on or off")
    return value


def _int(form: dict, name: str) -> int:
    low, high = AI_LIMITS[name][1:] if name in AI_LIMITS else (0, MAX_PER_CHECK)
    value = form.get(name)
    if isinstance(value, str) and re.fullmatch(r"\s*\d{1,9}\s*", value):  # bounded: int() of a huge one raises
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Invalid(f"The {LABELS[name]} must be a whole number from {low} to {high}")
    return value


def parse(settings: Settings, form: dict) -> Tuple[Dict[str, object], str]:
    """The values to save, and the endpoint the saved key is for, from the
    page's form (every field) and the current settings. Raises Invalid.
    form: the editable fields, plus ai_api_key_action: "keep" (ai_api_key is
    ignored), "set" (ai_api_key holds the new key), "none" (no key, even if
    .env has one) or "env" (the .env key again)."""
    if not isinstance(form, dict):
        raise Invalid("Send the settings as a JSON object")
    missing = [LABELS[n] for n in EDITABLE if n != "ai_api_key" and n not in form]
    if missing or "ai_api_key_action" not in form:
        raise Invalid("Send every setting (missing: " + ", ".join(missing + ["API key choice"] * ("ai_api_key_action" not in form)) + ")")
    wanted, store_key, key_for, candidate = _resolve(settings, form)
    # A key goes only where it was entered for. Anywhere else needs it
    # entered again (in steps too: no key and a new URL, then "use the .env
    # key", is refused as well).
    new = endpoint(candidate)
    if wanted["ai_api_key"] and key_for != new:
        raise Invalid(f"Requests would go to {new}, but the API key is for {key_for or 'another server'}: "
                      "enter the API key for it again (a key isn't sent to a server it wasn't entered for), "
                      "or choose no key")

    # Saved: what differs from .env; the key (and the server it's for)
    # whenever it was entered here, even if it's the .env one. The rest
    # follows .env.
    env = settings.env_values or {name: getattr(settings, name) for name in EDITABLE}
    values = {name: value for name, value in wanted.items() if name != "ai_api_key" and value != env.get(name)}
    if store_key:
        values["ai_api_key"] = wanted["ai_api_key"]
    return values, (key_for if values.get("ai_api_key") else "")


def _resolve(settings: Settings, form: dict) -> Tuple[Dict[str, object], bool, str, Settings]:
    """The form's values (checked), whether the key is to be saved, the
    endpoint the key is for and the settings they make. Raises Invalid."""
    env = settings.env_values or {name: getattr(settings, name) for name in EDITABLE}
    env_settings = copy.copy(settings)
    env_settings.__dict__.update(env)
    saved, saved_key_for, _broken = saved_state(settings.data_dir)  # broken: replaced by this save
    wanted = {
        "ai_provider": _text(form, "ai_provider").lower(),
        "ai_base_url": _text(form, "ai_base_url").rstrip("/"),
        "ai_model": _text(form, "ai_model"),
        "ai_auto": _bool(form, "ai_auto"),
        "ai_summarize_repos": _bool(form, "ai_summarize_repos"),
        "ai_max_per_check": _int(form, "ai_max_per_check"),
        **{name: _int(form, name) for name in AI_LIMITS},
    }
    if wanted["ai_provider"] not in summary.PROVIDERS:
        raise Invalid(f"The provider must be one of {', '.join(summary.PROVIDERS)}")
    # The key: the one entered now, the one saved here (with the server it
    # was entered for), "none", or the .env one (bound to the .env server).
    action = form.get("ai_api_key_action")
    env_endpoint = endpoint(env_settings)
    store_key = False
    if action == "set":
        key = _text(form, "ai_api_key", MAX_KEY)
        if not key:
            raise Invalid("Enter the API key, or choose to keep the current one")
        if re.search(r"\s", key):
            raise Invalid("The API key has spaces in it")
        wanted["ai_api_key"], store_key, key_for = key, True, ""
    elif action == "none":
        # Saved as a choice even with no .env key now: a key added to .env
        # later mustn't quietly take its place.
        wanted["ai_api_key"], store_key, key_for = "", True, ""
    elif action == "keep" and "ai_api_key" in saved:
        wanted["ai_api_key"], store_key = saved["ai_api_key"], True
        key_for = saved_key_for
    elif action in ("keep", "env"):
        wanted["ai_api_key"], key_for = env.get("ai_api_key", ""), env_endpoint
    else:
        raise Invalid("Unknown choice for the API key")

    candidate = copy.copy(settings)
    candidate.__dict__.update(wanted)
    candidate.ai_settings_problem = ""
    if wanted["ai_base_url"]:
        bad = summary.problem(candidate)
        if bad:
            raise Invalid(bad.replace("CONTROLLERD_AI_BASE_URL", "The base URL")
                          .replace("CONTROLLERD_AI_API_KEY", "the API key field"))
    if action == "set":
        key_for = endpoint(candidate)  # a key entered now is for where the form points
    return wanted, store_key, key_for, candidate


# What "Load models" takes from the form; the rest of the settings don't
# change which models a server lists.
LISTING_FIELDS = ("ai_provider", "ai_base_url", "ai_api_key_action", "ai_api_key")


def for_listing(settings: Settings, form: dict) -> Tuple[Settings, bool]:
    """The settings to ask for the model list with, from the page's form as
    it stands (nothing is saved), and whether a key was left out. The key
    follows Save's rule: it's sent only to the server it was entered for,
    so a key entered for another server is left out (the list is asked for
    with no key) instead of refused. Raises Invalid."""
    if not isinstance(form, dict):
        raise Invalid("Send the settings as a JSON object")
    if "ai_api_key_action" not in form:
        raise Invalid("Send the API key choice")
    now = summary.current(settings)
    # The fields a list doesn't depend on: as they are now (only checked by
    # Save), so an unfinished Model or per-check field can't block the list.
    full = {"ai_model": "", "ai_auto": False, "ai_summarize_repos": False, "ai_max_per_check": 0,
            # The summary length limits: as they are now (in range, so Save's checks pass).
            **{name: getattr(now, name) for name in AI_LIMITS}}
    full.update({name: form.get(name, "") for name in LISTING_FIELDS if name in form or name != "ai_api_key"})
    _wanted, _store_key, key_for, candidate = _resolve(now, full)
    dropped = False
    if candidate.ai_api_key and key_for != endpoint(candidate):
        candidate.ai_api_key, dropped = "", True
    return candidate, dropped


def save(settings: Settings, store, form: dict, user: str) -> List[str]:
    """Validate and save the page's form, then apply it to settings (the
    console's live ones). Returns the labels of what changed. Raises Invalid."""
    with _SAVING:  # the file and the live settings change together
        return _save(settings, store, form, user)


# One save at a time in this process: a save that wrote first can't apply
# its (older) file after a later save applied the newer one.
_SAVING = threading.Lock()


def _key_state(settings: Settings) -> tuple:
    """What decides whether (and where) the key may be used, besides the
    fields themselves: where it's saved, the server it's for, a block."""
    values, key_for, _broken = saved_state(settings.data_dir)
    return ("ai_api_key" in values, values.get("ai_api_key"), key_for)


KEY_NOTES = {"set": "entered again", "env": "the .env one", "none": "none", "keep": "kept"}


def _save(settings: Settings, store, form: dict, user: str) -> List[str]:
    # All under the file's lock (as Store.update takes it), so another
    # process's save can't land between "before", the write and "after" and
    # have its changes reported (and logged) as this user's. The old file
    # isn't parsed strictly: an unreadable one is replaced, not an error
    # (this page is how it gets repaired).
    with store.lock(SETTINGS_FILE):
        # Before, as the file says now (not the console's settings as last
        # applied: the file may have broken, or been repaired, since).
        settings.apply_saved()
        was = summary.current(settings)
        before = {name: getattr(was, name) for name in EDITABLE}
        saved_before = read_saved(settings.data_dir)
        key_before = _key_state(was)
        # The whole set is replaced: the form sends every field.
        values, key_for = parse(settings, form)
        data = {"version": 1, "values": values, "updated_by": _shown_name(user), "updated_at": time.time()}
        if key_for:
            data["key_for"] = key_for
        store.write(SETTINGS_FILE, data)
        settings.apply_saved()
        saved_after = read_saved(settings.data_dir)
        key_after = _key_state(settings)
    # A value, or where it comes from: a field no longer saved here (now the
    # .env one, even if it reads the same) is a change to report and log.
    changed = [LABELS[name] for name in EDITABLE
               if getattr(settings, name) != before[name]
               or (name != "ai_api_key" and (name in saved_before) != (name in saved_after))]
    if LABELS["ai_api_key"] not in changed and key_after != key_before:
        # The same key, from somewhere else or for another server (say
        # entered again for the server .env now names): nothing reads
        # differently, but requests may now be allowed, or not.
        changed.append(f"{LABELS['ai_api_key']} ({KEY_NOTES.get(form.get('ai_api_key_action'), 'source')})")
    if summary.enabled(was) != summary.enabled(settings) and not changed:
        # Nothing reads differently, but summaries pause or resume (a broken
        # file repaired, a key bound to this server again).
        changed.append("AI summaries " + ("resumed" if summary.enabled(settings) else "paused"))
    return changed
