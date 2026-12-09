"""A socket-level HTTP client: requests are sent byte for byte as built here
(an HTTP/1.0 request with no Host header stays exactly that), which urllib
can't do."""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple
from urllib.parse import urlencode

MAX_RESPONSE = 4 * 1024 * 1024


@dataclass
class Response:
    status: int
    reason: str
    headers: List[Tuple[str, str]]
    body: bytes

    def header(self, name: str) -> Optional[str]:
        for k, v in self.headers:
            if k.lower() == name.lower():
                return v
        return None

    def all(self, name: str) -> List[str]:
        return [v for k, v in self.headers if k.lower() == name.lower()]

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def cookie(self, name: str) -> Optional[str]:
        """The value a Set-Cookie of this response gives the named cookie."""
        for value in self.all("set-cookie"):
            pair = value.split(";", 1)[0]
            k, _, v = pair.partition("=")
            if k.strip() == name:
                return v.strip()
        return None


def build(
    method: str,
    path: str,
    *,
    version: str = "HTTP/1.1",
    host: Optional[str] = None,
    headers: Sequence[Tuple[str, str]] = (),
    body: bytes = b"",
) -> bytes:
    """A request. HTTP/1.1 always gets a Host and Connection: close; HTTP/1.0
    gets a Host only if one is given."""
    lines = [f"{method} {path} {version}"]
    if host is not None:
        lines.append(f"Host: {host}")
    elif version == "HTTP/1.1":
        raise ValueError("HTTP/1.1 needs a Host header")
    if version == "HTTP/1.1":
        lines.append("Connection: close")
    lines += [f"{k}: {v}" for k, v in headers]
    if body or method == "POST":
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def form(fields: dict) -> bytes:
    return urlencode(fields).encode()


def send(host: str, port: int, raw: bytes, timeout: float = 10.0) -> Response:
    """One request; `timeout` bounds the whole exchange (connect, send and
    the full response), not just each read: a peer trickling a byte at a
    time can't keep it open past that."""
    end = time.monotonic() + timeout

    def left() -> float:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise socket.timeout(f"no complete response within {timeout:g}s")
        return remaining

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(left())
        sock.sendall(raw)
        chunks, size = [], 0
        while True:
            sock.settimeout(left())
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
            size += len(data)
            if size > MAX_RESPONSE:
                raise ValueError("response too large")
    return parse(b"".join(chunks))


def send_head(host: str, port: int, raw: bytes, timeout: float = 10.0) -> Response:
    """Like send(), but returns once the response head (status line and
    headers) has arrived, without waiting for the connection to close. For a
    request whose declared body is never sent: the console answers at once,
    but a proxy in front keeps the client side open waiting for that body,
    so reading to EOF would time out although the answer came back."""
    end = time.monotonic() + timeout

    def left() -> float:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise socket.timeout(f"no response head within {timeout:g}s")
        return remaining

    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(left())
        sock.sendall(raw)
        data = b""
        while b"\r\n\r\n" not in data:
            sock.settimeout(left())
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > MAX_RESPONSE:
                raise ValueError("response too large")
    head, sep, _ = data.partition(b"\r\n\r\n")
    if not sep:
        raise ValueError("incomplete HTTP response head")
    return _headonly(head)


def _headonly(head: bytes) -> Response:
    """Parse a head whose body was not read: its framing headers
    (Content-Length, Transfer-Encoding) are replaced by an empty body."""
    lines = head.split(b"\r\n")
    kept = [ln for ln in lines if not ln.lower().startswith((b"content-length:", b"transfer-encoding:"))]
    return parse(b"\r\n".join(kept) + b"\r\nContent-Length: 0\r\n\r\n")


def parse(data: bytes) -> Response:
    head, sep, body = data.partition(b"\r\n\r\n")
    if not sep:
        raise ValueError("incomplete HTTP response")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
        raise ValueError(f"not an HTTP status line: {lines[0][:60]!r}")
    headers = []
    for line in lines[1:]:
        k, _, v = line.partition(":")
        headers.append((k.strip(), v.strip()))
    resp = Response(int(parts[1]), parts[2] if len(parts) > 2 else "", headers, body)
    if (resp.header("transfer-encoding") or "").lower() == "chunked":
        resp.body = _dechunk(body)
    elif (length := resp.header("content-length")) is not None:
        if not length.isdigit():
            raise ValueError(f"bad Content-Length {length[:20]!r}")
        if len(body) < int(length):
            raise ValueError(f"incomplete HTTP response: {len(body)} of {length} body bytes")
        resp.body = body[: int(length)]
    return resp


def _dechunk(body: bytes) -> bytes:
    """Chunked body; a missing last chunk or a cut chunk is an error, never
    a shorter body."""
    out, rest = [], body
    while True:
        size_line, sep, rest = rest.partition(b"\r\n")
        if not sep:
            raise ValueError("incomplete chunked body: no last chunk")
        try:
            size = int(size_line.split(b";", 1)[0].strip(), 16)
        except ValueError:
            raise ValueError(f"bad chunk size {size_line[:20]!r}") from None
        if size == 0:
            # Optional trailers, then the blank line that ends the message.
            while True:
                line, sep, rest = rest.partition(b"\r\n")
                if not sep:
                    raise ValueError("incomplete chunked body: no final blank line")
                if not line:
                    return b"".join(out)
        if len(rest) < size + 2 or rest[size:size + 2] != b"\r\n":
            raise ValueError("incomplete chunked body: a chunk was cut short")
        out.append(rest[:size])
        rest = rest[size + 2:]
