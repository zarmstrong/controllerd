"""Runtime settings, read from CONTROLLERD_* environment variables."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import stat
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple, Union

from . import redact
from .fsutil import read_text
from .helperenv import CONTAINER_ENV, HELPER_SET, HELPER_SETTING_NAMES, SCRIPT_SET, SETTING_NAMES, SHELL_SET
from .urlpolicy import Authority, Origin, parse_authority, parse_origin

# src/controllerd/config.py -> the repository root
REPO_ROOT = Path(__file__).resolve().parents[2]


_FILE_ENV: dict = {}

# Values saved on the console's Settings page, in data_dir. They win over the
# environment and .env, and apply without a rebuild.
SETTINGS_FILE = "settings.json"
# What the Settings page may change: field -> (environment variable, type).
EDITABLE = {
    "ai_provider": ("CONTROLLERD_AI_PROVIDER", str),
    "ai_base_url": ("CONTROLLERD_AI_BASE_URL", str),
    "ai_api_key": ("CONTROLLERD_AI_API_KEY", str),
    "ai_model": ("CONTROLLERD_AI_MODEL", str),
    "ai_auto": ("CONTROLLERD_AI_AUTO_SUMMARIZE", bool),
    "ai_summarize_repos": ("CONTROLLERD_AI_SUMMARIZE_REPOS", bool),
    "ai_max_per_check": ("CONTROLLERD_AI_MAX_PER_CHECK", int),
    "ai_max_items": ("CONTROLLERD_AI_MAX_ITEMS", int),
    "ai_max_input": ("CONTROLLERD_AI_MAX_INPUT", int),
    "ai_release_chars": ("CONTROLLERD_AI_MAX_RELEASE_CHARS", int),
}

# How much a summary may say, and how much of a changelog is sent for it:
# field -> (default, lowest, highest). The highest release_chars is what a
# compiled changelog holds of one release (images.MAX_BODY).
AI_LIMITS = {
    "ai_max_items": (10, 1, 25),  # bullets per list (notable, breaking, security)
    "ai_max_input": (60000, 4000, 200000),  # characters of changelog sent
    "ai_release_chars": (15000, 1000, 20000),  # characters of one release's notes sent
}

# CONTROLLERD_LOGIN_IPV6_PREFIX: (default, lowest, highest). An IPv6 sign-in
# client is counted per network of this length (a /64 is one subscriber).
LOGIN_IPV6_PREFIX = (64, 32, 128)

# CONTROLLERD_SESSION_IDLE_TIMEOUT: (default, lowest, highest) in seconds:
# 12 hours, 5 minutes, 400 days (the longest cookie lifetime browsers keep).
SESSION_IDLE_TIMEOUT = (12 * 3600, 300, 400 * 24 * 3600)
# CONTROLLERD_HSTS_MAX_AGE: (default for an https public URL, lowest,
# highest) in seconds: one year, 0 (no header), two years.
HSTS_MAX_AGE = (365 * 24 * 3600, 0, 2 * 365 * 24 * 3600)


# The providers' own APIs (an empty base URL means these).
PROVIDERS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com/v1"}


def endpoint(provider: str, base_url: str) -> str:
    """Where requests go: scheme://host[:port] of the base URL (or the
    provider's own API); what an API key is bound to."""
    url = (base_url or PROVIDERS.get(provider, "")).rstrip("/")
    # Not a URL with a host: named by a hash, never the text (its path or
    # query may hold a token, and this ends up in messages and logs).
    invalid = f"an invalid URL (#{hashlib.sha256(url.encode('utf-8', 'surrogatepass')).hexdigest()[:8]})"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return invalid
    if not parts.hostname:
        return invalid
    default = {"http": 80, "https": 443}.get(parts.scheme)
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default else "")


def read_saved_file(data_dir) -> dict:
    """The whole Settings-page file ({} if missing, unreadable or not JSON)."""
    return _saved_file(data_dir)[0]


BROKEN = ("data/settings.json can't be read, so the Settings page's choices aren't known: "
          "AI summaries are paused until it's saved again (or removed)")


def _saved_file(data_dir) -> tuple:
    """(the file's data, broken): broken when it's there but can't be read
    or isn't what this writes. Then the saved choices are unknown, and
    falling back to .env could turn back on what the page turned off
    (source repos, automatic summaries): summaries pause instead."""
    path = Path(data_dir) / SETTINGS_FILE
    try:
        text = _read_settings_text(path)
    except FileNotFoundError:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return {}, False  # nothing saved
        except OSError:
            return {}, True
        return {}, True  # a link to a file that's gone: there, but not readable
    except (OSError, UnicodeDecodeError, ValueError):
        return {}, True  # there, but not readable as this writes it
    if len(text) > MAX_FILE:
        return {}, True  # far more than the page writes
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: nesting no save writes
        return {}, True
    if not isinstance(data, dict) or not isinstance(data.get("values"), dict):
        return {}, True  # this always writes "values": anything else isn't its file
    # The key's server decides where the key may go: damaged, it's broken.
    # (updated_by is only shown; the page cleans it for that.)
    if "key_for" in data and not (isinstance(data["key_for"], str) and clean_text(data["key_for"])):
        return {}, True
    values = data["values"]
    for name, value in values.items():
        kind = EDITABLE.get(name, (None, None))[1]
        # An unknown name (a damaged one, say) could be a choice that is now
        # lost: broken too, not ignored.
        if kind is None or type(value) is not kind:  # noqa: E721 - bool isn't an int here
            return {}, True
        if kind is str and not clean_text(value):
            return {}, True  # nothing the page saves (a lone surrogate, a control character)
        if not _in_range(name, value):
            return {}, True  # a value the page refuses: not its doing
    return data, False


# What the Settings page accepts (and so what its file may hold).
MAX_FILE = 64 * 1024
MAX_PER_CHECK = 1000
MAX_TEXT = 500  # a model name or base URL
MAX_KEY = 4096


def _in_range(name: str, value) -> bool:
    if name == "ai_provider":
        return value in PROVIDERS
    if name == "ai_max_per_check":
        return 0 <= value <= MAX_PER_CHECK
    if name in AI_LIMITS:
        return AI_LIMITS[name][1] <= value <= AI_LIMITS[name][2]
    if name == "ai_api_key":
        return len(value) <= MAX_KEY
    if isinstance(value, str):
        return len(value) <= MAX_TEXT
    return True


def clean_text(value: str) -> bool:
    """Text the Settings page may save (and read back): valid Unicode with
    no control characters. The page's validation and the reader share it."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return not re.search(r"[\x00-\x1f\x7f]", value)


def _read_settings_text(path: Path) -> str:
    """The file's text, strictly: FileNotFoundError if there is none; any
    other OSError, a special file (never blocked on) or bytes that aren't
    UTF-8 raise too, so a damaged file is never half-read."""
    # Never through a link, and only this user's file that nobody else can
    # write (storage.check_stat, as every data file; stage 3b): otherwise
    # it is "broken" (an OSError here).
    from .storage import FILE, check_stat

    fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not a regular file")
        check_stat(st, f"{SETTINGS_FILE} in the data directory", FILE)
        os.set_blocking(fd, True)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(MAX_FILE + 1)  # bounded: a huge (or sparse) file is never read whole
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_FILE:
        raise ValueError("far larger than the Settings page writes")
    return raw.decode("utf-8").removeprefix("\ufeff")


def read_saved(data_dir) -> dict:
    """The Settings page's saved values (field -> value); {} if the file is
    missing or broken (see saved_state)."""
    return _values(_saved_file(data_dir)[0])


def saved_state(data_dir) -> tuple:
    """(values, the endpoint the saved key is for, broken), from one read."""
    data, broken = _saved_file(data_dir)
    key_for = data.get("key_for")
    return _values(data), key_for if isinstance(key_for, str) else "", broken


def _values(data: dict) -> dict:
    values = data.get("values")
    out = {}
    for name, value in (values.items() if isinstance(values, dict) else ()):
        kind = EDITABLE.get(name, (None, None))[1]
        if kind is not None and type(value) is kind:  # noqa: E721 - bool isn't an int here
            out[name] = value
    return out


def _load_env_file(path: Path, earlier: Optional[dict] = None, environ: Optional[Mapping[str, str]] = None) -> dict:
    """KEY=VALUE lines of a compose-style .env file (comments, quotes, export).
    earlier: values of env files read before this one; they are kept in the
    result and visible to this file's interpolation. environ: the
    environment interpolation looks in first (default: os.environ; compose
    looks in its own process environment)."""
    values = dict(earlier or {})
    text = read_text(str(path))  # None for a FIFO: never block on one
    if text is None:
        return values
    lines = text.removeprefix("\ufeff").splitlines()  # a BOM, as editors may write (compose strips it)
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or line.startswith("#"):
            continue
        # KEY=VALUE, or KEY: VALUE, optionally after "export".
        m = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*[=:]\s*(.*)$", line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        quote = value[:1] if value[:1] in ("'", '"') else ""
        if quote:
            # A quoted value may span lines, up to its closing quote.
            while _closing_quote(value, quote) < 0 and i < len(lines):
                value += "\n" + lines[i]
                i += 1
            value = _double_quoted(value) if quote == '"' else _single_quoted(value)
        else:
            # Unquoted: " #" starts a comment, as in compose's .env syntax.
            for j, ch in enumerate(value):
                if ch == "#" and j > 0 and value[j - 1] in " \t":
                    value = value[:j].rstrip()
                    break
        if quote != "'":  # single quotes are literal; otherwise compose interpolates
            value = _interpolate(value, values, environ)
        values[key] = value
    return values


def _closing_quote(value: str, quote: str) -> int:
    """Index of the unescaped quote closing value[0], or -1."""
    i = 1
    while i < len(value):
        if value[i] == "\\" and i + 1 < len(value) and (quote == '"' or value[i + 1] == "'"):
            i += 2
            continue
        if value[i] == quote:
            return i
        i += 1
    return -1


def _single_quoted(value: str) -> str:
    """The body of a '...' value: literal, except that \\' is a quote."""
    end = _closing_quote(value, "'")
    body = value[1:end] if end > 0 else value[1:]  # anything after the closing quote is ignored
    return body.replace("\\'", "'")

_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "$": "$$"}


def _double_quoted(value: str) -> str:
    """The body of a "..." value: backslash escapes as compose reads them
    (\\" does not end it); \\$ stays a literal $ through interpolation."""
    out, i = [], 1
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append(_ESCAPES.get(nxt, "\\" + nxt))
            i += 2
            continue
        if ch == '"':
            break  # anything after the closing quote is ignored
        out.append(ch)
        i += 1
    return "".join(out)


def _interpolate(value: str, earlier: dict, environ: Optional[Mapping[str, str]] = None) -> str:
    """Compose interpolation: ${VAR}, ${VAR:-default}, ${VAR-default},
    ${VAR:+alt}, ${VAR+alt}, ${VAR:?err}, $VAR and $$, with defaults that
    may nest further expressions. Resolved from the environment, then earlier
    lines of the file."""

    source = os.environ if environ is None else environ

    def lookup(name: str):
        return source.get(name, earlier.get(name))

    def parse(s: str, i: int, stop: str):
        """Expand s from i until an unmatched stop char; returns (text, end)."""
        out = []
        while i < len(s):
            ch = s[i]
            if stop and ch == stop:
                return "".join(out), i
            if ch != "$":
                out.append(ch)
                i += 1
                continue
            nxt = s[i + 1] if i + 1 < len(s) else ""
            if nxt == "$":
                out.append("$")
                i += 2
            elif nxt == "{":
                m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", s[i + 2:])
                if not m:
                    out.append(ch)
                    i += 1
                    continue
                name = m.group(0)
                j = i + 2 + len(name)
                op = ""
                for candidate in (":-", ":+", ":?", "-", "+", "?"):
                    if s.startswith(candidate, j):
                        op = candidate
                        j += len(candidate)
                        break
                arg, j = parse(s, j, "}") if op else ("", j)
                if j >= len(s) or s[j] != "}":
                    out.append(s[i:])  # unterminated: keep as written
                    return "".join(out), len(s)
                current = lookup(name)
                if op in (":-", "-"):
                    unset = current is None or (op == ":-" and current == "")
                    out.append(arg if unset else current)
                elif op in (":+", "+"):
                    out.append(arg if current is not None and (op == "+" or current != "") else "")
                else:
                    out.append(current or "")  # plain, or ?/:? (compose would refuse; treat as empty)
                i = j + 1
            else:
                m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", s[i + 1:])
                if m:
                    out.append(lookup(m.group(0)) or "")
                    i += 1 + len(m.group(0))
                else:
                    out.append(ch)
                    i += 1
        return "".join(out), i

    return parse(value, 0, "")[0]


def _get(name: str, default: str = "") -> str:
    """The environment wins; otherwise the .env file (as compose would load it)."""
    # A self-update helper gets the console's compose settings under private
    # names (helperenv.HELPER_SETTING_NAMES), wherever the console read them:
    # its .env file may be one the helper can't read, and under their own
    # names they would be in the helper's Compose environment (inherit mode)
    # when the console's Compose never saw them. Read first, only when
    # present (only in a helper: composeenv keeps them from Compose).
    private = HELPER_SETTING_NAMES.get(name)
    if private is not None and private in os.environ:
        return os.environ[private]
    value = os.environ.get(name)
    return value if value is not None else _FILE_ENV.get(name, default)


class ConfigError(ValueError):
    """A setting that can't be used. The message names the variable and the
    problem, never the value (values can be secrets)."""


_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def parse_bool(raw: Optional[str], name: str, default: bool) -> bool:
    """A boolean setting's value (unset or blank: default); ConfigError,
    naming the variable and never the value, on anything else."""
    if raw is None or raw.strip() == "":
        return default
    word = raw.strip().lower()
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    raise ConfigError(f"{name} must be a boolean: 1, true, yes, on or 0, false, no, off")


def _env_bool(name: str, default: bool) -> bool:
    return parse_bool(_get(name, None), name, default)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    raw = _get(name, None)
    if raw is None or raw.strip() == "":
        return default
    text = raw.strip()
    if not re.fullmatch(r"[0-9]{1,12}", text) or not low <= int(text) <= high:
        raise ConfigError(f"{name} must be a whole number from {low} to {high}")
    return int(text)


def _env_choice(name: str, default: str, choices: Tuple[str, ...]) -> str:
    raw = _get(name, None)
    if raw is None or raw.strip() == "":
        return default
    word = raw.strip().lower()
    if word not in choices:
        raise ConfigError(f"{name} must be one of: {', '.join(choices)}")
    return word


def _env_json_list(name: str) -> Optional[List[str]]:
    """A JSON array of non-empty strings; None when unset or empty."""
    raw = _get(name, None)
    if raw is None or raw.strip() == "":
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: nested too deeply for the decoder
        raise ConfigError(f"{name} is not valid JSON (expected an array of strings)") from None
    if not isinstance(value, list):
        raise ConfigError(f"{name} must be a JSON array of strings")
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item:
            raise ConfigError(f"{name}[{i}] must be a non-empty string")
    return value


def parse_allowed_hosts(entries, name: str = "CONTROLLERD_ALLOWED_HOSTS") -> Tuple[Authority, ...]:
    """Normalized host[:port] entries; ConfigError on a bad or duplicate one."""
    out: List[Authority] = []
    for i, entry in enumerate(entries):
        if isinstance(entry, Authority):
            auth = entry
        else:
            if not isinstance(entry, str) or not entry:
                raise ConfigError(f"{name}[{i}] must be a non-empty string")
            try:
                auth = parse_authority(entry)
            except ValueError as exc:
                raise ConfigError(f"{name}[{i}] is not a host[:port]: {exc} (no scheme, path or wildcard)") from None
        if auth in out:
            raise ConfigError(f"{name}[{i}] duplicates an earlier entry")
        out.append(auth)
    return tuple(out)


def parse_allowed_origins(entries, name: str = "CONTROLLERD_ALLOWED_ORIGINS") -> Tuple[Origin, ...]:
    """Normalized http(s) origins; ConfigError on a bad or duplicate one."""
    out: List[Origin] = []
    for i, entry in enumerate(entries):
        if isinstance(entry, Origin):
            origin = entry
        else:
            if not isinstance(entry, str) or not entry:
                raise ConfigError(f"{name}[{i}] must be a non-empty string")
            try:
                origin = parse_origin(entry, trailing_slash=True)
            except ValueError as exc:
                raise ConfigError(f"{name}[{i}] is not an http(s)://host[:port] origin: {exc}") from None
        if origin in out:
            raise ConfigError(f"{name}[{i}] duplicates an earlier entry")
        out.append(origin)
    return tuple(out)


def parse_public_url(raw: str, name: str = "CONTROLLERD_PUBLIC_URL") -> str:
    """'' or the normalized root URL, without a trailing slash."""
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        return str(parse_origin(text, trailing_slash=True))
    except ValueError as exc:
        raise ConfigError(f"{name} must be an http(s)://host[:port] root URL with no path: {exc}") from None


GIT_SAFE_DIRECTORIES = "CONTROLLERD_GIT_SAFE_DIRECTORIES"
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def parse_git_safe_directories(entries, name: str = GIT_SAFE_DIRECTORIES) -> Tuple[str, ...]:
    """The checkouts git may use although another user owns them (stage 4a;
    gitpolicy.py turns each into a safe.directory entry): canonical
    absolute paths (no //, ., .. or trailing slash), each one exactly, or
    such a path followed by /* for everything under it. Refused, naming
    the entry's index and never its text: a non-string, an empty or
    relative entry, *, / and /* (they'd trust every directory), any other
    wildcard, control characters, and an entry that repeats an earlier one."""
    out: List[str] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, str):
            raise ConfigError(f"{name}[{i}] must be a string")
        if not entry:
            raise ConfigError(f"{name}[{i}] is empty")
        if _CONTROL_CHARS.search(entry):
            raise ConfigError(f"{name}[{i}] contains a control character")
        under = entry.endswith("/*")
        path = entry[:-2] if under else entry
        if entry == "*" or path in ("", "/"):
            raise ConfigError(f"{name}[{i}] would trust every directory (*, / and /* are refused): "
                              "list the checkouts' own paths")
        if "*" in path:
            raise ConfigError(f"{name}[{i}] has a wildcard: only a trailing /* (everything under a directory) "
                              "is allowed")
        if not path.startswith("/"):
            raise ConfigError(f"{name}[{i}] must be an absolute path")
        if any(part in ("", ".", "..") for part in path.split("/")[1:]):
            raise ConfigError(f"{name}[{i}] must be a canonical path (no //, ., .. or trailing /)")
        if entry in out:
            raise ConfigError(f"{name}[{i}] duplicates an earlier entry")
        out.append(entry)
    return tuple(out)


HOST_CHECK_MODES = ("enforce", "report")

# Compose target and environment (composeenv.py).
COMPOSE_ENV_MODES = ("isolated", "inherit")
# Names the isolated policy sets itself (composeenv.FORCED): never passed through.
COMPOSE_ENV_FORCED = ("LC_ALL", "GIT_TERMINAL_PROMPT", "GIT_SSH_COMMAND")
# Names whose value differs between the console and its self-update helper
# (helperenv.py): never passed through. PATH and HOME included: the isolated
# environment has them anyway (naming them adds nothing), and the console
# checks before a self-update that the helper's equal its own
# (ops.Ops._verify_helper_env). SHELL_SET: the helper's `sh -c` sets or
# resets them before controllerd runs; SCRIPT_SET: its script assigns them.
COMPOSE_ENV_HELPER_DIFFERS = tuple(sorted(CONTAINER_ENV | HELPER_SET | SHELL_SET | SCRIPT_SET))
# controllerd's compose settings and the private names a self-update helper
# gets them under (helperenv.py): they describe controllerd's selection, not
# the stack. Never passed through.
COMPOSE_ENV_SETTINGS = tuple(SETTING_NAMES) + tuple(HELPER_SETTING_NAMES[n] for n in SETTING_NAMES)
# controllerd's own settings' prefix (and any it adds later): never passed
# through, whatever the name (the checks above give the specific reasons
# for the ones it already has).
COMPOSE_ENV_OWN_PREFIX = "CONTROLLERD_"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


def parse_compose_env_mode(raw: str, name: str = "CONTROLLERD_COMPOSE_ENV_MODE") -> str:
    if raw not in COMPOSE_ENV_MODES:
        raise ConfigError(f"{name} must be one of: {', '.join(COMPOSE_ENV_MODES)}")
    return raw


def parse_compose_passthrough(entries, name: str = "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH") -> Tuple[str, ...]:
    """Environment variable names, no duplicates, none the policy forces."""
    out: List[str] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, str) or not _ENV_NAME.fullmatch(entry):
            raise ConfigError(f"{name}[{i}] must be an environment variable name ([A-Za-z_][A-Za-z0-9_]*)")
        if entry in COMPOSE_ENV_FORCED:
            raise ConfigError(f"{name}[{i}] names {entry}, which the isolated environment sets itself "
                              f"({', '.join(COMPOSE_ENV_FORCED)} can't be passed through)")
        if entry in COMPOSE_ENV_SETTINGS:
            raise ConfigError(
                f"{name}[{i}] names {entry}, one of controllerd's own Compose target settings (or the name its "
                "self-update helper gets one under): they describe controllerd's selection, not the stack; "
                f"these can't be passed through: {', '.join(COMPOSE_ENV_SETTINGS)}")
        if entry in COMPOSE_ENV_HELPER_DIFFERS:
            raise ConfigError(
                f"{name}[{i}] names {entry}, which differs between the console and its self-update helper (the "
                "helper container has its own, controllerd sets it for the helper, or the helper's `sh -c` sets "
                "or resets it before it runs controllerd), so a console build and a "
                f"self-update build would see different values; these can't be passed through: "
                f"{', '.join(COMPOSE_ENV_HELPER_DIFFERS)}")
        if entry.startswith(COMPOSE_ENV_OWN_PREFIX):
            raise ConfigError(
                f"{name}[{i}] names {entry}: the {COMPOSE_ENV_OWN_PREFIX} prefix belongs to controllerd's own "
                f"settings, so no {COMPOSE_ENV_OWN_PREFIX}* name can be passed through; give the variable "
                "Compose interpolates another name")
        if entry in out:
            raise ConfigError(f"{name}[{i}] duplicates an earlier entry")
        out.append(entry)
    return tuple(out)


def parse_compose_project(raw: str, name: str = "CONTROLLERD_COMPOSE_PROJECT") -> str:
    """'' (unset) or a Compose project name."""
    text = (raw or "").strip()
    if text and not _PROJECT_NAME.fullmatch(text):
        raise ConfigError(f"{name} must be a Compose project name: lowercase letters, digits, '-' and '_', "
                          "starting with a letter or digit")
    return text


def parse_compose_files(entries, name: str = "CONTROLLERD_COMPOSE_FILES") -> Tuple[str, ...]:
    """Absolute compose file paths, in order (normalized: no '.' or doubled
    slashes); no relative paths, '..' segments, control characters or
    duplicates."""
    out: List[str] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, str) or not entry:
            raise ConfigError(f"{name}[{i}] must be a non-empty string")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in entry):
            raise ConfigError(f"{name}[{i}] contains a control character")
        if not entry.startswith("/"):
            raise ConfigError(f"{name}[{i}] must be an absolute path")
        if ".." in entry.split("/"):
            raise ConfigError(f"{name}[{i}] must not contain '..'")
        if entry.endswith("/"):
            raise ConfigError(f"{name}[{i}] must name a file, not a directory")
        path = "/" + os.path.normpath(entry).lstrip("/")
        if path in out:
            raise ConfigError(f"{name}[{i}] duplicates an earlier entry")
        out.append(path)
    return tuple(out)


# -- trusted proxies (proxytrust.py) ---------------------------------------------
# The selector's three names, each as the tool that makes it accepts it:
# - project (_PROJECT_NAME above): compose-go's loader/loader.go
#   NormalizeProjectName keeps only [a-z0-9_-] (lowercased) and trims leading
#   '_' and '-', and projectName() refuses an explicit name that normalization
#   would change, or an empty one: ^[a-z0-9][a-z0-9_-]*$.
# - service: the compose-spec schema (schema/compose-spec.json, `services`
#   patternProperties) allows ^[a-zA-Z0-9._-]+$, a leading '.', '-' or '_'
#   included.
# - network: Docker's restricted name characters (moby daemon/names/names.go
#   RestrictedNameChars, [a-zA-Z0-9][a-zA-Z0-9_.-]); a network Compose creates
#   is named <project>_<key>, which starts with the project's first character.
# None of them contains '/' or '@', so `compose:<project>/<service>@<network>`
# splits one way only; no wildcards or spaces: a selector names one thing.
_SERVICE_NAME = re.compile(r"[a-zA-Z0-9._-]+")
_NETWORK_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_SELECTOR = re.compile(r"compose:([^/@]*)/([^/@]*)@(.*)", re.S)
_PREFIX_LENGTH = re.compile(r"[0-9]{1,3}")


@dataclass(frozen=True)
class ComposeSelector:
    """`compose:<project>/<service>@<network>`: the one running, Compose-
    managed container of that project and service, by its address on that
    network (proxytrust.py)."""

    project: str
    service: str
    network: str

    def __str__(self) -> str:
        return f"compose:{self.project}/{self.service}@{self.network}"


def canonical_ip(text) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    """The address text names, IPv4-mapped IPv6 as IPv4; None unless it is
    exactly one IP address (no port, brackets, zone, whitespace or list)."""
    if not isinstance(text, str) or not text or "%" in text or not text.isascii():
        return None
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _canonical_network(text: str):
    """A strict CIDR (decimal prefix length, no host bits), IPv4-mapped IPv6
    ranges as IPv4; ValueError otherwise."""
    addr, sep, prefix = text.partition("/")
    if not sep or not _PREFIX_LENGTH.fullmatch(prefix) or "%" in addr or not text.isascii():
        raise ValueError("not a CIDR")
    net = ipaddress.ip_network(text, strict=True)
    if isinstance(net, ipaddress.IPv6Network) and net.prefixlen >= 96 and net.network_address.ipv4_mapped is not None:
        net = ipaddress.IPv4Network((net.network_address.ipv4_mapped, net.prefixlen - 96))
    return net


def parse_trusted_proxies(entries, name: str = "CONTROLLERD_TRUSTED_PROXIES") -> tuple:
    """IP addresses, CIDRs (ipaddress objects) and ComposeSelectors, in
    order; ConfigError (naming the entry by index, never its value) on
    anything else, an empty string, a wildcard or a duplicate (an address
    and its own /32 or /128 are the same entry)."""
    out: list = []
    seen: set = set()
    for i, entry in enumerate(entries):
        if isinstance(entry, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            entry = str(entry)
        elif isinstance(entry, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            entry = entry.with_prefixlen
        elif isinstance(entry, ComposeSelector):
            entry = str(entry)
        if not isinstance(entry, str) or not entry:
            raise ConfigError(f"{name}[{i}] must be a non-empty string")
        if entry.startswith("compose:"):
            m = _SELECTOR.fullmatch(entry)
            if not m:
                raise ConfigError(f"{name}[{i}] is not a compose:<project>/<service>@<network> selector")
            project, service, network = m.groups()
            if not _PROJECT_NAME.fullmatch(project):
                raise ConfigError(f"{name}[{i}]: the project must be a Compose project name (lowercase letters, "
                                  "digits, '-' and '_', starting with a letter or digit; no wildcards)")
            if not _SERVICE_NAME.fullmatch(service):
                raise ConfigError(f"{name}[{i}]: the service must be a Compose service name (letters, digits, "
                                  "'.', '-' and '_'; no wildcards)")
            if not _NETWORK_NAME.fullmatch(network):
                raise ConfigError(f"{name}[{i}]: the network must be a Docker network name as `docker network ls` "
                                  "shows it (letters, digits, '.', '-' and '_', starting with a letter or digit; "
                                  "no wildcards)")
            value, key = ComposeSelector(project, service, network), ("compose", project, service, network)
        elif "/" in entry:
            try:
                value = _canonical_network(entry)
            except ValueError:
                raise ConfigError(f"{name}[{i}] is not an IP address, a CIDR (network/prefix length, no host bits "
                                  "set) or a compose:<project>/<service>@<network> selector") from None
            key = ("ip", value)
        else:
            value = canonical_ip(entry)
            if value is None:
                raise ConfigError(f"{name}[{i}] is not an IP address, a CIDR or a "
                                  "compose:<project>/<service>@<network> selector")
            key = ("ip", ipaddress.ip_network(value))
        if key in seen:
            raise ConfigError(f"{name}[{i}] duplicates an earlier entry")
        seen.add(key)
        out.append(value)
    return tuple(out)


@dataclass
class Settings:
    # Directory holding the Compose project (docker-compose.yml and .env).
    compose_dir: Path
    # State, logs, credentials and the session key. Shared by the CLI and the
    # web console, so both must see the same path.
    data_dir: Path
    # Compose service name of the console itself. It is never rebuilt in place
    # from inside its own container (that would kill the build half-way).
    self_service: str
    # True when running inside the controllerd container.
    in_container: bool
    # External URL of the console, used in notifications.
    public_url: str
    # Discord channel webhook for "updates available" notices; empty = off.
    discord_webhook_url: str
    # Seconds between scheduled checks; 0 disables the scheduler.
    check_interval: int
    # Per-repo git fetch timeout in seconds.
    fetch_timeout: int
    # Mark the session cookie Secure (the console is served over HTTPS).
    cookie_secure: bool
    # A session's absolute lifetime in seconds, from its sign-in (also the
    # cookie's Max-Age); use doesn't extend it.
    session_max_age: int
    # Git remote whose main/master is tracked.
    remote: str = "origin"
    # Only checkouts under this directory are managed (build contexts elsewhere
    # are skipped), so actions can never target a repo outside it.
    repo_root: Path = Path("/opt")
    # Also check services that run a registry image (no build section).
    check_images: bool = True
    # Seconds a repo's first change signal waits before its targeted check
    # (signals.py), so a burst of pushes becomes one fetch; 0 = none.
    signal_debounce: int = 10
    # Seconds between the ref watch's rounds (refwatch.py: git ls-remote of
    # each repo's tracked branch, a targeted check for those that moved);
    # 0 = off.
    ref_watch_interval: int = 900
    # Optional GitHub token for image changelogs (raises the API's 60/hour limit).
    github_token: str = ""
    # AI summaries of changelogs (summary.py): off unless a model is set,
    # plus an API key or a base URL (a local endpoint may need no key).
    ai_provider: str = "openai"  # openai (any OpenAI-compatible API) or anthropic
    ai_base_url: str = ""  # empty: the provider's own API
    ai_api_key: str = field(default="", repr=False)
    ai_model: str = ""
    # Summarize at check time (and put the summaries in Discord notices);
    # otherwise only when asked from the console.
    ai_auto: bool = False
    # Also send source repos' incoming commit messages (private repos included).
    ai_summarize_repos: bool = False
    # New summaries one check may ask for (the rest wait for the next check).
    ai_max_per_check: int = 10
    # How much a summary may say and how much is sent for it (AI_LIMITS).
    ai_max_items: int = AI_LIMITS["ai_max_items"][0]
    ai_max_input: int = AI_LIMITS["ai_max_input"][0]
    ai_release_chars: int = AI_LIMITS["ai_release_chars"][0]
    # The EDITABLE fields as the environment and .env set them, before the
    # Settings page's values were laid over them (apply_saved).
    env_values: dict = field(default_factory=dict, repr=False, compare=False)
    # Why the API key mustn't be used ("" = it may): it was entered for
    # another server than the one requests now go to (summary.problem).
    ai_settings_problem: str = field(default="", repr=False, compare=False)
    # What apply_saved last read from the file (saved_state's result).
    saved_seen: Optional[tuple] = field(default=None, repr=False, compare=False)

    def apply_saved(self) -> None:
        """Lay the Settings page's saved values over the environment's (again
        after a save: a value no longer saved goes back to the .env one)."""
        if not self.env_values:
            self.env_values = {name: getattr(self, name) for name in EDITABLE}
        # One read of the file: its values and the key's server belong together.
        seen = saved_state(self.data_dir)
        saved, saved_key_for, broken = seen
        values = {**self.env_values, **saved}
        # A key goes only to the server it was entered for: a key saved on the
        # page to the one saved with it, the .env key to the .env one. Either
        # side may have changed since (.env edited, then a restart).
        env = self.env_values
        if "ai_api_key" in saved:
            key_for = saved_key_for
        else:
            key_for = endpoint(env["ai_provider"], env["ai_base_url"])
        now = endpoint(values["ai_provider"], values["ai_base_url"])
        values["ai_settings_problem"] = (
            f"the API key was entered for {key_for or 'another server'}, but requests now go to {now}: "
            "enter it again on the Settings page" if values["ai_api_key"] and key_for != now else "")
        if broken:
            values["ai_settings_problem"] = BROKEN
        values["saved_seen"] = seen
        # Stage 4a: these values are redacted from everything shown or
        # stored (git output, errors, job logs, notices, AI requests:
        # redact.clean), each under its setting's name: a new value replaces
        # the old one there (which stays redacted as retired), so the current
        # values always are. Registered BEFORE the new values are published
        # (review round 3): a thread that reads the new key can't use it
        # while the sanitizer knows only the old one. A save that fails after
        # this leaves the new values redacted, which is harmless.
        redact.remember("CONTROLLERD_DISCORD_WEBHOOK_URL", values.get("discord_webhook_url", self.discord_webhook_url))
        redact.remember("CONTROLLERD_GITHUB_TOKEN", values.get("github_token", self.github_token))
        # The key in use (the Settings page's or the .env's) and the .env's own.
        redact.remember("CONTROLLERD_AI_API_KEY", values.get("ai_api_key", self.ai_api_key), env.get("ai_api_key"))
        # One dict update, the only place new values become visible: a thread
        # reading the settings meanwhile sees the old values or the new ones
        # (summary.py copies them per request).
        self.__dict__.update(values)

    # Host headers the console answers (host[:port] entries, normalized).
    # None: derived from public_url; () (explicitly empty): serve refuses.
    allowed_hosts: Optional[Tuple[Authority, ...]] = None
    # Origins a browser may send state-changing requests from. None: the
    # public_url's origin, or without one the request's own Host.
    allowed_origins: Optional[Tuple[Origin, ...]] = None
    # enforce: refuse unlisted Hosts/Origins; report: allow and log aliases.
    host_check_mode: str = "enforce"
    # The environment docker/compose commands get (composeenv.py): isolated
    # (an allowlist) or inherit (controllerd's whole process environment).
    compose_env_mode: str = "isolated"
    # Names of process variables also handed to compose in isolated mode.
    compose_env_passthrough: Tuple[str, ...] = ()
    # `-p <project>` on every compose command; '' = compose's own choice.
    compose_project: str = ""
    # `-f <file>` per file, in order; () = compose's own discovery.
    compose_files: Tuple[str, ...] = ()
    # Peers whose X-Real-IP names the client (proxytrust.py): IP addresses,
    # CIDRs and compose selectors. () trusts nobody.
    trusted_proxies: tuple = ()
    # IPv6 sign-in clients are counted per network of this prefix length
    # (auth.client_identity); IPv4 ones per address.
    login_ipv6_prefix: int = LOGIN_IPV6_PREFIX[0]
    # A session unused (no page load or action) this many seconds is signed
    # out. Longer than session_max_age: effectively session_max_age.
    session_idle_timeout: int = SESSION_IDLE_TIMEOUT[0]
    # Strict-Transport-Security max-age; None: derived from public_url
    # (HSTS_DEFAULT for https, 0 = no header otherwise). See hsts().
    hsts_max_age: Optional[int] = None
    # Refuse a sign-in by a user without two-factor sign-in (totp.py), even
    # with the right password.
    require_totp: bool = False
    # Discord alerts about sign-ins (alerts.py); None: on when
    # discord_webhook_url is set. See signin_alerts_on().
    signin_alerts: Optional[bool] = None
    # Checkouts owned by another user that git may still use (stage 4a:
    # safe.directory entries in gitpolicy's overlay). () trusts nothing:
    # git's own rule applies (the checkout must be this user's).
    git_safe_directories: Tuple[str, ...] = ()

    def signin_alerts_on(self) -> bool:
        """Whether sign-in alerts go out: CONTROLLERD_SIGNIN_ALERTS, by
        default on when there is a Discord webhook (never without one)."""
        wanted = bool(self.discord_webhook_url) if self.signin_alerts is None else self.signin_alerts
        return bool(wanted and self.discord_webhook_url)

    def __post_init__(self) -> None:
        for name, value, (_, lo, hi) in (("CONTROLLERD_SESSION_IDLE_TIMEOUT", self.session_idle_timeout,
                                          SESSION_IDLE_TIMEOUT),
                                         ("CONTROLLERD_HSTS_MAX_AGE", self.hsts_max_age, HSTS_MAX_AGE)):
            if value is None and name == "CONTROLLERD_HSTS_MAX_AGE":
                continue
            if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
                raise ConfigError(f"{name} must be a whole number from {lo} to {hi}")
        low, high = LOGIN_IPV6_PREFIX[1:]
        if (isinstance(self.login_ipv6_prefix, bool) or not isinstance(self.login_ipv6_prefix, int)
                or not low <= self.login_ipv6_prefix <= high):
            raise ConfigError(f"CONTROLLERD_LOGIN_IPV6_PREFIX must be a whole number from {low} to {high}")
        # Strict whichever way they arrive (tests construct Settings directly).
        self.trusted_proxies = parse_trusted_proxies(self.trusted_proxies)
        self.compose_env_mode = parse_compose_env_mode(self.compose_env_mode)
        self.compose_env_passthrough = parse_compose_passthrough(self.compose_env_passthrough)
        self.compose_project = parse_compose_project(self.compose_project)
        self.compose_files = parse_compose_files(self.compose_files)
        self.git_safe_directories = parse_git_safe_directories(self.git_safe_directories)
        # Entries may be given as strings (tests, from_env): normalize them.
        if self.allowed_hosts is not None:
            self.allowed_hosts = parse_allowed_hosts(self.allowed_hosts)
        if self.allowed_origins is not None:
            self.allowed_origins = parse_allowed_origins(self.allowed_origins)
        if self.host_check_mode not in HOST_CHECK_MODES:
            raise ConfigError(f"CONTROLLERD_HOST_CHECK_MODE must be one of: {', '.join(HOST_CHECK_MODES)}")

    # -- browser boundaries ------------------------------------------------------
    def public_origin(self) -> Optional[Origin]:
        """The origin of public_url (None when unset or not a root URL)."""
        if not self.public_url:
            return None
        try:
            return parse_origin(self.public_url, trailing_slash=True)
        except ValueError:
            return None

    def hsts(self) -> int:
        """The Strict-Transport-Security max-age every response gets (0: no
        header). Unset: a year for an https public URL, otherwise 0."""
        if self.hsts_max_age is not None:
            return self.hsts_max_age
        origin = self.public_origin()
        return HSTS_MAX_AGE[0] if origin is not None and origin.scheme == "https" else 0

    def session_idle(self) -> int:
        """The idle timeout in effect: never longer than the absolute lifetime."""
        return min(self.session_idle_timeout, self.session_max_age)

    def hosts(self) -> Tuple[Authority, ...]:
        """The Host headers the console answers in enforce mode."""
        if self.allowed_hosts is not None:
            return self.allowed_hosts
        origin = self.public_origin()
        return (origin.authority,) if origin else ()

    def origins(self) -> Optional[Tuple[Origin, ...]]:
        """The origins mutations may come from; None: the request's own
        scheme and Host (the direct-origin rule, with no public URL)."""
        if self.allowed_origins is not None:
            return self.allowed_origins
        origin = self.public_origin()
        return (origin,) if origin else None

    def _origin_problem(self) -> str:
        origin = self.public_origin()
        if origin and self.allowed_origins is not None and origin not in self.allowed_origins:
            return ("CONTROLLERD_ALLOWED_ORIGINS must include the origin of CONTROLLERD_PUBLIC_URL "
                    "(or leave it unset to use just that origin)")
        return ""

    def serve_problems(self) -> List[str]:
        """Why `serve` must refuse these settings (empty: none). The CLI's
        other commands don't need them."""
        problems = []
        if self.public_url and self.public_origin() is None:
            problems.append("CONTROLLERD_PUBLIC_URL must be an http(s)://host[:port] root URL with no path")
        if self.allowed_hosts == ():
            problems.append("CONTROLLERD_ALLOWED_HOSTS is empty: the console would refuse every request")
        elif not self.hosts():
            problems.append("set CONTROLLERD_PUBLIC_URL or CONTROLLERD_ALLOWED_HOSTS: the console needs the "
                            "host name(s) browsers use to reach it")
        if self.allowed_origins == ():
            problems.append("CONTROLLERD_ALLOWED_ORIGINS is empty: no browser could sign in")
        if self._origin_problem():
            problems.append(self._origin_problem())
        origin = self.public_origin()
        if origin and origin.scheme == "http" and self.cookie_secure:
            problems.append("CONTROLLERD_PUBLIC_URL is plain http://, but the session cookie is Secure and browsers "
                            "would not send it back (sign-in fails): set CONTROLLERD_COOKIE_SECURE=0 for plain HTTP")
        return problems

    @classmethod
    def from_env(cls) -> "Settings":
        # The host CLI reads the same .env compose gives the container, so
        # `controllerd check --notify` works without exporting anything.
        global _FILE_ENV
        _FILE_ENV = _load_env_file(Path(os.environ.get("CONTROLLERD_ENV_FILE", str(REPO_ROOT / ".env"))))
        hosts = _env_json_list("CONTROLLERD_ALLOWED_HOSTS")
        origins = _env_json_list("CONTROLLERD_ALLOWED_ORIGINS")
        # Unset, empty or [] all mean none.
        passthrough = _env_json_list("CONTROLLERD_COMPOSE_ENV_PASSTHROUGH") or []
        files = _env_json_list("CONTROLLERD_COMPOSE_FILES") or []
        proxies = _env_json_list("CONTROLLERD_TRUSTED_PROXIES") or []
        safe_dirs = _env_json_list("CONTROLLERD_GIT_SAFE_DIRECTORIES") or []
        settings = cls(
            repo_root=Path(_get("CONTROLLERD_REPO_ROOT", "/opt")),
            compose_dir=Path(_get("CONTROLLERD_COMPOSE_DIR", "/opt/docker")),
            data_dir=Path(_get("CONTROLLERD_DATA_DIR", str(REPO_ROOT / "data"))),
            self_service=_get("CONTROLLERD_SELF_SERVICE", "controllerd"),
            in_container=_env_bool("CONTROLLERD_IN_CONTAINER", False),
            public_url=parse_public_url(_get("CONTROLLERD_PUBLIC_URL", "")),
            discord_webhook_url=_get("CONTROLLERD_DISCORD_WEBHOOK_URL", "").strip(),
            check_interval=_env_int("CONTROLLERD_CHECK_INTERVAL", 3600, 0, 365 * 24 * 3600),
            fetch_timeout=_env_int("CONTROLLERD_FETCH_TIMEOUT", 120, 1, 24 * 3600),
            cookie_secure=_env_bool("CONTROLLERD_COOKIE_SECURE", True),
            # At most 400 days, the longest cookie lifetime browsers keep.
            session_max_age=_env_int("CONTROLLERD_SESSION_MAX_AGE", 7 * 24 * 3600, 60, 400 * 24 * 3600),
            remote=_get("CONTROLLERD_REMOTE", "origin"),
            check_images=_env_bool("CONTROLLERD_CHECK_IMAGES", True),
            signal_debounce=_env_int("CONTROLLERD_SIGNAL_DEBOUNCE", 10, 0, 3600),
            ref_watch_interval=_env_int("CONTROLLERD_REF_WATCH_INTERVAL", 900, 0, 365 * 24 * 3600),
            github_token=_get("CONTROLLERD_GITHUB_TOKEN", "").strip(),
            ai_provider=_get("CONTROLLERD_AI_PROVIDER", "").strip().lower() or "openai",
            ai_base_url=_get("CONTROLLERD_AI_BASE_URL", "").strip().rstrip("/"),
            ai_api_key=_get("CONTROLLERD_AI_API_KEY", "").strip(),
            ai_model=_get("CONTROLLERD_AI_MODEL", "").strip(),
            ai_auto=_env_bool("CONTROLLERD_AI_AUTO_SUMMARIZE", False),
            ai_summarize_repos=_env_bool("CONTROLLERD_AI_SUMMARIZE_REPOS", False),
            ai_max_per_check=_env_int("CONTROLLERD_AI_MAX_PER_CHECK", 10, 0, 1000),
            # Named here as literals: CONTROLLERD_NAMES is read from this code.
            ai_max_items=_env_int("CONTROLLERD_AI_MAX_ITEMS", *AI_LIMITS["ai_max_items"]),
            ai_max_input=_env_int("CONTROLLERD_AI_MAX_INPUT", *AI_LIMITS["ai_max_input"]),
            ai_release_chars=_env_int("CONTROLLERD_AI_MAX_RELEASE_CHARS", *AI_LIMITS["ai_release_chars"]),
            allowed_hosts=parse_allowed_hosts(hosts) if hosts is not None else None,
            allowed_origins=parse_allowed_origins(origins) if origins is not None else None,
            host_check_mode=_env_choice("CONTROLLERD_HOST_CHECK_MODE", "enforce", HOST_CHECK_MODES),
            compose_env_mode=_env_choice("CONTROLLERD_COMPOSE_ENV_MODE", "isolated", COMPOSE_ENV_MODES),
            compose_env_passthrough=parse_compose_passthrough(passthrough),
            compose_project=parse_compose_project(_get("CONTROLLERD_COMPOSE_PROJECT", "")),
            compose_files=parse_compose_files(files),
            trusted_proxies=parse_trusted_proxies(proxies),
            login_ipv6_prefix=_env_int("CONTROLLERD_LOGIN_IPV6_PREFIX", *LOGIN_IPV6_PREFIX),
            session_idle_timeout=_env_int("CONTROLLERD_SESSION_IDLE_TIMEOUT", *SESSION_IDLE_TIMEOUT),
            # Unset or empty: derived from the public URL (Settings.hsts).
            hsts_max_age=(None if not _get("CONTROLLERD_HSTS_MAX_AGE", "").strip()
                          else _env_int("CONTROLLERD_HSTS_MAX_AGE", *HSTS_MAX_AGE)),
            require_totp=_env_bool("CONTROLLERD_REQUIRE_TOTP", False),
            # Unset or empty: on when CONTROLLERD_DISCORD_WEBHOOK_URL is set.
            signin_alerts=(None if not _get("CONTROLLERD_SIGNIN_ALERTS", "").strip()
                           else _env_bool("CONTROLLERD_SIGNIN_ALERTS", True)),
            git_safe_directories=parse_git_safe_directories(safe_dirs),
        )
        problem = settings._origin_problem()
        if problem:
            raise ConfigError(problem)
        # Stage 4a: every git process this process starts gets the overlay
        # these settings decide (gitpolicy.py), whichever entry point loaded
        # them; CONTROLLERD_GITHUB_SSH_REWRITE is checked here too (read from
        # the process environment only, never from the .env file).
        from . import gitpolicy  # (gitpolicy imports this module)
        gitpolicy.configure(settings)
        settings.apply_saved()
        return settings


def _names_read(code) -> frozenset:
    """The CONTROLLERD_* names a function's code reads: the string constants
    it holds (and the functions it defines, comprehensions included) that
    are such a name. Read from the bytecode, so no list to keep in step."""
    names = set()
    for const in code.co_consts:
        if isinstance(const, str) and _SETTING_NAME.fullmatch(const):
            names.add(const)
        elif hasattr(const, "co_consts"):
            names |= _names_read(const)
    return frozenset(names)


_SETTING_NAME = re.compile(r"CONTROLLERD_[A-Z0-9_]+")
# Every name controllerd defines for itself: what Settings.from_env reads
# (CONTROLLERD_ENV_FILE included), the Compose target settings and the
# private names its self-update helper gets them under, and what the console
# sets for the helper (helperenv.HELPER_SET). The helper/console Compose
# environment parity check leaves exactly these out (helperenv.
# parity_differences); any other CONTROLLERD_* name is compared.
# CONTROLLERD_GITHUB_SSH_REWRITE (stage 4a) is controllerd's too, but
# gitpolicy.py reads it from the process environment, not from_env.
CONTROLLERD_NAMES = (_names_read(Settings.from_env.__func__.__code__)
                     | frozenset(SETTING_NAMES) | frozenset(HELPER_SETTING_NAMES.values()) | frozenset(HELPER_SET)
                     | frozenset({"CONTROLLERD_GITHUB_SSH_REWRITE"}))
