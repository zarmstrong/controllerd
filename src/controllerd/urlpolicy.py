"""Host authorities, origins and link targets: parsing and normalization
shared by the settings, the console's browser checks and the templates.

Standard library only (the host CLI imports it through config.py). Errors
are ValueError with a short reason that never repeats the value: callers
may be handling secrets or attacker-controlled headers.
"""

from __future__ import annotations

import ipaddress
import re
from typing import NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

DEFAULT_PORTS = {"http": 80, "https": 443}

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PORT = re.compile(r"[0-9]{1,5}")
_MAX_AUTHORITY = 300


class Authority(NamedTuple):
    """A normalized host (lowercase DNS name, dotted IPv4, or a bracketed
    compressed IPv6 literal) and its explicit port, if any."""

    host: str
    port: Optional[int]

    def __str__(self) -> str:
        return self.host if self.port is None else f"{self.host}:{self.port}"


class Origin(NamedTuple):
    """scheme + normalized host + effective port (a default port is implied)."""

    scheme: str
    host: str
    port: int

    def __str__(self) -> str:
        if self.port == DEFAULT_PORTS[self.scheme]:
            return f"{self.scheme}://{self.host}"
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def authority(self) -> Authority:
        """The Host a browser sends for it (no port when it's the default)."""
        return Authority(self.host, None if self.port == DEFAULT_PORTS[self.scheme] else self.port)


def _host(text: str) -> str:
    if not text:
        raise ValueError("empty host")
    if text.startswith("["):
        if not text.endswith("]"):
            raise ValueError("unterminated IPv6 literal")
        inner = text[1:-1]
        if "%" in inner or not inner:
            raise ValueError("not an IPv6 literal")
        try:
            return f"[{ipaddress.IPv6Address(inner).compressed}]"
        except ValueError:
            raise ValueError("not an IPv6 literal") from None
    name = text[:-1] if text.endswith(".") else text  # one trailing dot (the root)
    if not name or len(name) > 253 or not name.isascii():
        raise ValueError("not a host name")
    name = name.lower()
    labels = name.split(".")
    if not all(_LABEL.fullmatch(label) for label in labels):
        raise ValueError("not a host name (letters, digits, hyphens and dots only)")
    last = labels[-1]
    if last.isdigit() or re.fullmatch(r"0x[0-9a-f]*", last):
        # A browser (WHATWG URL) reads any host whose last label is a
        # number (decimal, or 0x hex) as an IPv4 address and rewrites it
        # (0x7f000001, 127.1 and 0177.0.0.1 all become 127.0.0.1; foo.123
        # is invalid), so the Host it sends would never match the spelling
        # configured. Only a canonical dotted IPv4 address is accepted.
        try:
            return str(ipaddress.IPv4Address(name))
        except ValueError:
            raise ValueError("not an IPv4 address") from None
    return name


def parse_authority(text: str) -> Authority:
    """host[:port] as in a Host header or an allowlist entry. No userinfo,
    path, wildcard or scheme; ValueError otherwise."""
    if not isinstance(text, str) or not text or len(text) > _MAX_AUTHORITY:
        raise ValueError("empty or too long")
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            raise ValueError("unterminated IPv6 literal")
        host, rest = text[: end + 1], text[end + 1:]
        if rest and not rest.startswith(":"):
            raise ValueError("unexpected characters after the IPv6 literal")
        port_text = rest[1:] if rest else None
    else:
        host, sep, port_text = text.partition(":")
        if not sep:
            port_text = None
        elif ":" in port_text:
            raise ValueError("an IPv6 address needs brackets")
    port = None
    if port_text is not None:
        if not _PORT.fullmatch(port_text) or not 1 <= int(port_text) <= 65535:
            raise ValueError("port must be 1-65535")
        port = int(port_text)
    return Authority(_host(host), port)


def parse_origin(text: str, *, trailing_slash: bool = False) -> Origin:
    """http(s)://authority: a browser Origin header, or (trailing_slash)
    a configured root URL that may end in one "/". Nothing else: no
    userinfo, path, query or fragment."""
    if not isinstance(text, str) or not text or len(text) > _MAX_AUTHORITY + 10:
        raise ValueError("empty or too long")
    scheme, sep, rest = text.partition("://")
    scheme = scheme.lower()
    if not sep or scheme not in DEFAULT_PORTS:
        raise ValueError("must start with http:// or https://")
    if trailing_slash and rest.endswith("/"):
        rest = rest[:-1]
    if any(c in rest for c in "/?#@\\"):
        raise ValueError("must be a bare origin (no user, path, query or fragment)")
    auth = parse_authority(rest)
    return Origin(scheme, auth.host, auth.port if auth.port is not None else DEFAULT_PORTS[scheme])


def same_authority(origin: Origin, host: Authority) -> bool:
    """Whether a browser at `origin` would send this Host header for it."""
    return origin.host == host.host and (
        origin.port == host.port if host.port is not None else origin.port == DEFAULT_PORTS[origin.scheme])


def safe_href(url) -> Optional[str]:
    """url, if it is safe to put in an <a href>: an absolute http(s) URL with
    a valid host, no userinfo, no whitespace, control characters or
    backslashes. None otherwise (the caller shows it as plain text)."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7F or c == "\\" or c.isspace() or not c.isprintable() for c in url):
        return None
    scheme, sep, rest = url.partition("://")
    if not sep or scheme.lower() not in DEFAULT_PORTS:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    netloc = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not netloc or "@" in netloc or netloc != parts.netloc:
        return None
    try:
        parse_authority(netloc)
    except ValueError:
        return None
    return url


_SHA = re.compile(r"[0-9a-f]{7,64}")


def commit_href(base, sha) -> Optional[str]:
    """<base>/commit/<sha> for a safe base URL and a hex commit id, else None."""
    href = safe_href(base)
    if href is None or not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return None
    if "?" in href or "#" in href:
        return None
    return href.rstrip("/") + "/commit/" + sha


def escape_for_log(text: str, limit: int = 80) -> str:
    """Printable ASCII only (others backslash-escaped), cut to `limit`."""
    out = []
    for ch in text[: limit + 1]:
        if ch in "\\'":
            out.append("\\" + ch)
        elif 0x20 <= ord(ch) < 0x7F:
            out.append(ch)
        else:
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
    s = "".join(out)
    return s[:limit] + "..." if len(text) > limit else s


def split_header_authority(raw: bytes) -> Tuple[Optional[Authority], str]:
    """(Authority, "") for a valid Host header value, else (None, reason)."""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None, "non-ASCII"
    try:
        return parse_authority(text), ""
    except ValueError as exc:
        return None, str(exc)
