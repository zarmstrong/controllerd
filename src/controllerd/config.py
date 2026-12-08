"""Runtime settings, read from CONTROLLERD_* environment variables."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .fsutil import read_text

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
}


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
    fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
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


def _load_env_file(path: Path, earlier: Optional[dict] = None) -> dict:
    """KEY=VALUE lines of a compose-style .env file (comments, quotes, export).
    earlier: values of env files read before this one; they are kept in the
    result and visible to this file's interpolation."""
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
            value = _interpolate(value, values)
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


def _interpolate(value: str, earlier: dict) -> str:
    """Compose interpolation: ${VAR}, ${VAR:-default}, ${VAR-default},
    ${VAR:+alt}, ${VAR+alt}, ${VAR:?err}, $VAR and $$, with defaults that
    may nest further expressions. Resolved from the environment, then earlier
    lines of the file."""

    def lookup(name: str):
        return os.environ.get(name, earlier.get(name))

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
    value = os.environ.get(name)
    return value if value is not None else _FILE_ENV.get(name, default)


def _env_bool(name: str, default: bool) -> bool:
    raw = _get(name, None)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = _get(name, None)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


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
    # Session lifetime in seconds.
    session_max_age: int
    # Git remote whose main/master is tracked.
    remote: str = "origin"
    # Only checkouts under this directory are managed (build contexts elsewhere
    # are skipped), so actions can never target a repo outside it.
    repo_root: Path = Path("/opt")
    # Also check services that run a registry image (no build section).
    check_images: bool = True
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
    # Also send source repos' incoming commit subjects (private repos included).
    ai_summarize_repos: bool = False
    # New summaries one check may ask for (the rest wait for the next check).
    ai_max_per_check: int = 10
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
        # One dict update: a thread reading the settings meanwhile sees the
        # old values or the new ones (summary.py copies them per request).
        self.__dict__.update(values)

    @classmethod
    def from_env(cls) -> "Settings":
        # The host CLI reads the same .env compose gives the container, so
        # `controllerd check --notify` works without exporting anything.
        global _FILE_ENV
        _FILE_ENV = _load_env_file(Path(os.environ.get("CONTROLLERD_ENV_FILE", str(REPO_ROOT / ".env"))))
        settings = cls(
            repo_root=Path(_get("CONTROLLERD_REPO_ROOT", "/opt")),
            compose_dir=Path(_get("CONTROLLERD_COMPOSE_DIR", "/opt/docker")),
            data_dir=Path(_get("CONTROLLERD_DATA_DIR", str(REPO_ROOT / "data"))),
            self_service=_get("CONTROLLERD_SELF_SERVICE", "controllerd"),
            in_container=_env_bool("CONTROLLERD_IN_CONTAINER", False),
            public_url=_get("CONTROLLERD_PUBLIC_URL", "").rstrip("/"),
            discord_webhook_url=_get("CONTROLLERD_DISCORD_WEBHOOK_URL", "").strip(),
            check_interval=_env_int("CONTROLLERD_CHECK_INTERVAL", 3600),
            fetch_timeout=_env_int("CONTROLLERD_FETCH_TIMEOUT", 120),
            cookie_secure=_env_bool("CONTROLLERD_COOKIE_SECURE", True),
            session_max_age=_env_int("CONTROLLERD_SESSION_MAX_AGE", 7 * 24 * 3600),
            remote=_get("CONTROLLERD_REMOTE", "origin"),
            check_images=_env_bool("CONTROLLERD_CHECK_IMAGES", True),
            github_token=_get("CONTROLLERD_GITHUB_TOKEN", "").strip(),
            ai_provider=_get("CONTROLLERD_AI_PROVIDER", "").strip().lower() or "openai",
            ai_base_url=_get("CONTROLLERD_AI_BASE_URL", "").strip().rstrip("/"),
            ai_api_key=_get("CONTROLLERD_AI_API_KEY", "").strip(),
            ai_model=_get("CONTROLLERD_AI_MODEL", "").strip(),
            ai_auto=_env_bool("CONTROLLERD_AI_AUTO_SUMMARIZE", False),
            ai_summarize_repos=_env_bool("CONTROLLERD_AI_SUMMARIZE_REPOS", False),
            ai_max_per_check=_env_int("CONTROLLERD_AI_MAX_PER_CHECK", 10),
        )
        settings.apply_saved()
        return settings
