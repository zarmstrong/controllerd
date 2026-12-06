"""Runtime settings, read from CONTROLLERD_* environment variables."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

# src/controllerd/config.py -> the repository root
REPO_ROOT = Path(__file__).resolve().parents[2]


_FILE_ENV: dict = {}


def _load_env_file(path: Path) -> dict:
    """KEY=VALUE lines of a compose-style .env file (comments, quotes, export)."""
    values = {}
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return values  # never block on a FIFO
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        quote = value[:1] if value[:1] in ("'", '"') else ""
        if quote:
            end = value.find(quote, 1)
            value = value[1:end] if end > 0 else value[1:]  # anything after the closing quote is ignored
        else:
            # Unquoted: " #" starts a comment, as in compose's .env syntax.
            for i, ch in enumerate(value):
                if ch == "#" and i > 0 and value[i - 1] in " \t":
                    value = value[:i].rstrip()
                    break
        if quote != "'":  # single quotes are literal; otherwise compose interpolates
            value = _interpolate(value, values)
        values[key] = value
    return values


_VAR = re.compile(r"\$(?:\$|\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))")


def _interpolate(value: str, earlier: dict) -> str:
    """${VAR}, ${VAR:-default}, ${VAR-default}, ${VAR:+alt}, ${VAR+alt}, $VAR
    and $$, resolved from the environment, then earlier lines of the file."""

    def lookup(name: str):
        return os.environ.get(name, earlier.get(name))

    def sub(m: "re.Match[str]") -> str:
        if m.group(0) == "$$":
            return "$"
        name = m.group(1) or m.group(4)
        op, arg = m.group(2), m.group(3) or ""
        current = lookup(name)
        if op in (":-", "-"):
            unset = current is None or (op == ":-" and current == "")
            return arg if unset else current
        if op in (":+", "+"):
            set_ = current is not None and (op == "+" or current != "")
            return arg if set_ else ""
        return current or ""  # plain, or ?/:? (compose would refuse; treat as empty)

    return _VAR.sub(sub, value)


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

    @classmethod
    def from_env(cls) -> "Settings":
        # The host CLI reads the same .env compose gives the container, so
        # `controllerd check --notify` works without exporting anything.
        global _FILE_ENV
        _FILE_ENV = _load_env_file(Path(os.environ.get("CONTROLLERD_ENV_FILE", str(REPO_ROOT / ".env"))))
        return cls(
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
        )
