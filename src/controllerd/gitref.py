"""BuildKit's dfgitutil.ParseGitRef, ported (stdlib only): whether docker/
compose's git remote loader takes a compose file (gitRemoteLoader.Accept in
pkg/remote/git.go is `_, _, err := dfgitutil.ParseGitRef(path); err == nil`).

Ported line by line from moby/buildkit frontend/dockerfile/dfgitutil
(git_ref.go: ParseGitRef, GitRef.loadQuery), with what they call:

- util/gitutil (git_url.go): ParseURL, FromURL, fromSCPStyleURL,
  parseOpts, protoRegexp and the supported protocols;
- util/sshutil (scpurl.go): ParseSCPStyleURL and its gitSSHRegex;
- Go's net/url: Parse (getScheme, parseAuthority, parseHost,
  validUserinfo, validOptionalPort, setPath/setFragment, unescape,
  shouldEscape for the host and zone modes), URL.Query / ParseQuery
  (parseQuery, QueryUnescape);
- Go's strconv.ParseBool.

Only success or failure is needed, so only what decides it is kept (the
GitRef's fields that loadQuery checks: Ref and SubDir from the fragment,
the query). Everything works on the UTF-8 bytes of the string, as Go does:
url.Parse decodes the path (url.PathUnescape semantics), so
"https://example.com/stack%2egit" ends in ".git" for ParseGitRef.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple


class GoError(ValueError):
    """An error the Go code returns (ParseGitRef fails: not a git remote)."""


# -- strconv.ParseBool -----------------------------------------------------------
_TRUE = (b"1", b"t", b"T", b"TRUE", b"true", b"True")
_FALSE = (b"0", b"f", b"F", b"FALSE", b"false", b"False")


def _parse_bool(v: bytes) -> bool:
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise GoError("invalid syntax")


# -- net/url -------------------------------------------------------------------
# The encoding modes unescape and shouldEscape distinguish (only those used).
_PATH, _USER_PASSWORD, _QUERY_COMPONENT, _FRAGMENT, _HOST, _ZONE = (
    "path", "userPassword", "queryComponent", "fragment", "host", "zone")

_HEX = b"0123456789abcdefABCDEF"


def _ishex(c: int) -> bool:
    return c in _HEX


def _unhex(c: int) -> int:
    if 48 <= c <= 57:
        return c - 48
    if 97 <= c <= 102:
        return c - 97 + 10
    if 65 <= c <= 70:
        return c - 65 + 10
    return 0


def _is_alnum(c: int) -> bool:
    return 97 <= c <= 122 or 65 <= c <= 90 or 48 <= c <= 57


def _should_escape(c: int, mode: str) -> bool:
    """net/url shouldEscape, for the modes unescape asks it about (host, zone)."""
    if _is_alnum(c):
        return False
    if mode in (_HOST, _ZONE):
        if c in b"!$&'()*+,;=:[]<>\"":
            return False
    if c in b"-_.~":
        return False
    if c in b"$&+,/:;=?@":
        if mode == _PATH:
            return c == ord("?")
        if mode == _QUERY_COMPONENT:
            return True
        if mode == _FRAGMENT:
            return False
        # (encodePathSegment and encodeUserPassword are never asked here.)
    if mode == _FRAGMENT and c in b"!()*":
        return False
    return True


def _unescape(s: bytes, mode: str) -> bytes:
    """net/url unescape: errors for a "%" not followed by two hex digits
    (EscapeError), in the host a %-escaped ASCII byte other than %25, in the
    zone an escaped byte the host couldn't hold as it is, and in host and
    zone an ASCII byte that must be escaped (InvalidHostError)."""
    n = 0
    has_plus = False
    i = 0
    while i < len(s):
        c = s[i]
        if c == 0x25:  # '%'
            n += 1
            if i + 2 >= len(s) or not _ishex(s[i + 1]) or not _ishex(s[i + 2]):
                raise GoError("invalid URL escape")
            if mode == _HOST and _unhex(s[i + 1]) < 8 and s[i:i + 3] != b"%25":
                raise GoError("invalid URL escape")
            if mode == _ZONE:
                v = _unhex(s[i + 1]) << 4 | _unhex(s[i + 2])
                if s[i:i + 3] != b"%25" and v != 0x20 and _should_escape(v, _HOST):
                    raise GoError("invalid URL escape")
            i += 3
        elif c == 0x2B:  # '+'
            has_plus = mode == _QUERY_COMPONENT
            i += 1
        else:
            if mode in (_HOST, _ZONE) and c < 0x80 and _should_escape(c, mode):
                raise GoError("invalid character in host name")
            i += 1
    if n == 0 and not has_plus:
        return s
    out = bytearray()
    i = 0
    while i < len(s):
        c = s[i]
        if c == 0x25:
            out.append(_unhex(s[i + 1]) << 4 | _unhex(s[i + 2]))
            i += 2
        elif c == 0x2B:
            out.append(0x20 if mode == _QUERY_COMPONENT else 0x2B)
        else:
            out.append(c)
        i += 1
    return bytes(out)


def _get_scheme(raw: bytes) -> Tuple[bytes, bytes]:
    """net/url getScheme: (scheme, rest)."""
    for i, c in enumerate(raw):
        if 97 <= c <= 122 or 65 <= c <= 90:
            continue
        if 48 <= c <= 57 or c in b"+-.":
            if i == 0:
                return b"", raw
            continue
        if c == 0x3A:  # ':'
            if i == 0:
                raise GoError("missing protocol scheme")
            return raw[:i], raw[i + 1:]
        return b"", raw  # an invalid character: no valid scheme
    return b"", raw


def _valid_optional_port(port: bytes) -> bool:
    if port == b"":
        return True
    if port[:1] != b":":
        return False
    return all(48 <= b <= 57 for b in port[1:])


def _parse_host(host: bytes) -> bytes:
    """net/url parseHost. Not ported: newer Go releases' check that a
    bracketed host is an IPv6 address (netip.ParseAddr)."""
    if host.startswith(b"["):
        i = host.rfind(b"]")
        if i < 0:
            raise GoError("missing ']' in host")
        if not _valid_optional_port(host[i + 1:]):
            raise GoError("invalid port after host")
        zone = host[:i].find(b"%25")
        if zone >= 0:
            return (_unescape(host[:zone], _HOST) + _unescape(host[zone:i], _ZONE)
                    + _unescape(host[i:], _HOST))
    else:
        i = host.rfind(b":")
        if i != -1 and not _valid_optional_port(host[i:]):
            raise GoError("invalid port after host")
    return _unescape(host, _HOST)


_USERINFO_OK = b"-._:~!$&'()*+,;=%@"


def _valid_userinfo(s: bytes) -> bool:
    """net/url validUserinfo (a non-ASCII rune is invalid: any byte >= 0x80)."""
    return all(_is_alnum(c) or c in _USERINFO_OK for c in s)


def _parse_authority(authority: bytes) -> bytes:
    """net/url parseAuthority: the host (the userinfo is only validated)."""
    i = authority.rfind(b"@")
    host = _parse_host(authority if i < 0 else authority[i + 1:])
    if i < 0:
        return host
    userinfo = authority[:i]
    if not _valid_userinfo(userinfo):
        raise GoError("net/url: invalid userinfo")
    if b":" not in userinfo:
        _unescape(userinfo, _USER_PASSWORD)
    else:
        username, _, password = userinfo.partition(b":")
        _unescape(username, _USER_PASSWORD)
        _unescape(password, _USER_PASSWORD)
    return host


class URL:
    """The parts of a net/url URL that ParseGitRef reads."""

    def __init__(self) -> None:
        self.scheme = b""
        self.path = b""
        self.raw_query = b""
        self.fragment = b""


def url_parse(raw: bytes) -> URL:
    """net/url Parse (parse with viaRequest false, then setFragment).
    Raises GoError where Go's returns an error."""
    u_raw, _, frag = raw.partition(b"#")
    u = _parse(u_raw)
    if frag:
        u.fragment = _unescape(frag, _FRAGMENT)  # setFragment
    return u


def _parse(raw: bytes) -> URL:
    if any(b < 0x20 or b == 0x7F for b in raw):  # stringContainsCTLByte
        raise GoError("net/url: invalid control character in URL")
    url = URL()
    if raw == b"*":
        url.path = b"*"
        return url
    scheme, rest = _get_scheme(raw)
    url.scheme = scheme.lower()
    if rest.endswith(b"?") and rest.count(b"?") == 1:
        rest = rest[:-1]  # ForceQuery
    else:
        rest, _, url.raw_query = rest.partition(b"?")
    if not rest.startswith(b"/"):
        if url.scheme:
            return url  # a rootless path: opaque (no Path)
        segment = rest.partition(b"/")[0]
        if b":" in segment:
            raise GoError("first path segment in URL cannot contain colon")
    if (url.scheme or not rest.startswith(b"///")) and rest.startswith(b"//"):
        authority, rest = rest[2:], b""
        i = authority.find(b"/")
        if i >= 0:
            authority, rest = authority[:i], authority[i:]
        _parse_authority(authority)
    url.path = _unescape(rest, _PATH)  # setPath (url.PathUnescape semantics)
    return url


def parse_query(query: bytes) -> Tuple[Dict[bytes, List[bytes]], Optional[GoError]]:
    """net/url parseQuery: the values, and the first error (Values.Query()
    ignores it; ParseQuery returns it). Pairs it can't read are skipped."""
    m: Dict[bytes, List[bytes]] = {}
    err: Optional[GoError] = None
    while query:
        key, _, query = query.partition(b"&")
        if b";" in key:
            err = GoError("invalid semicolon separator in query")
            continue
        if not key:
            continue
        key, _, value = key.partition(b"=")
        try:
            key = _unescape(key, _QUERY_COMPONENT)  # QueryUnescape
            value = _unescape(value, _QUERY_COMPONENT)
        except GoError as exc:
            err = err or exc
            continue
        m.setdefault(key, []).append(value)
    return m, err


# -- util/gitutil and util/sshutil -----------------------------------------------------
HTTP, HTTPS, SSH, GIT = b"http", b"https", b"ssh", b"git"
_SUPPORTED_PROTOS = (HTTP, HTTPS, SSH, GIT)
_PROTO_RE = re.compile(rb"^[a-zA-Z0-9]+://")  # gitutil protoRegexp
# sshutil gitSSHRegex: Go's "." doesn't match "\n" and "$" is the end of
# the text (Python: \Z).
_GIT_SSH_RE = re.compile(rb"^([a-zA-Z0-9_-]+)@([a-zA-Z0-9.-]+):(.*?)(?:\?(.*?))?(?:#(.*))?\Z")


class GitURL:
    def __init__(self, scheme: bytes, path: bytes, query: Dict[bytes, List[bytes]], fragment: bytes) -> None:
        self.scheme = scheme
        self.path = path
        self.query = query
        # parseOpts: no fragment, no Opts; else Ref and Subdir cut at ":".
        self.opts: Optional[Tuple[bytes, bytes]] = None
        if fragment:
            ref, _, subdir = fragment.partition(b":")
            self.opts = (ref, subdir)


class UnknownProtocol(GoError):
    """gitutil.ErrUnknownProtocol."""


def from_url(u: URL) -> GitURL:
    """gitutil.FromURL (never fails): Query is url.Query() (errors ignored)."""
    return GitURL(u.scheme, u.path, parse_query(u.raw_query)[0], u.fragment)


def parse_scp_style_url(raw: bytes) -> GitURL:
    """sshutil.ParseSCPStyleURL, then gitutil.fromSCPStyleURL (scheme ssh)."""
    m = _GIT_SSH_RE.match(raw)
    if m is None:
        raise GoError("invalid scp-style url")
    vals: Dict[bytes, List[bytes]] = {}
    if m.group(4):
        vals, err = parse_query(m.group(4))
        if err is not None:
            raise GoError(f"invalid query in scp-style url: {err}")
    return GitURL(SSH, m.group(3), vals, m.group(5) or b"")


def parse_url(remote: bytes) -> GitURL:
    """gitutil.ParseURL."""
    proto = _PROTO_RE.match(remote)
    if proto:
        name = proto.group(0)[:-3].lower()
        if name not in _SUPPORTED_PROTOS:
            raise GoError("invalid protocol")  # ErrInvalidProtocol
        return from_url(url_parse(remote))
    try:
        return parse_scp_style_url(remote)
    except GoError:
        raise UnknownProtocol("unknown protocol") from None


# -- dfgitutil ---------------------------------------------------------------------
_NO_VALUE_OK = (b"submodules", b"keep-git-dir", b"fetch-by-commit")


def _load_query(ref: bytes, subdir: bytes, query: Dict[bytes, List[bytes]]) -> None:
    """GitRef.loadQuery: raises where it returns an error (whatever Go's map
    order: whether one is returned doesn't depend on it)."""
    if not query:
        return
    tag = branch = b""
    for k, v in query.items():
        if len(v) in (0, 1):
            if len(v) == 0 or v[0] == b"":
                if k in _NO_VALUE_OK:
                    v = []
                else:
                    raise GoError("query has no value")
        else:
            raise GoError("query has multiple values")
        if k == b"ref":
            if ref and ref != v[0]:
                raise GoError("ref conflicts")
            ref = v[0]
        elif k == b"tag":
            tag = v[0]
        elif k == b"branch":
            branch = v[0]
        elif k == b"subdir":
            if subdir and subdir != v[0]:
                raise GoError("subdir conflicts")
            subdir = v[0]
        elif k in (b"checksum", b"commit"):
            pass
        elif k in (b"keep-git-dir", b"submodules", b"fetch-by-commit"):
            if v:
                _parse_bool(v[0])
        elif k == b"mtime":
            if v[0] not in (b"checkout", b"commit"):
                raise GoError("invalid mtime value")
        else:
            raise GoError("unexpected query")
    if tag:
        if not tag.startswith(b"refs/tags/"):
            tag = b"refs/tags/" + tag
        if ref and ref != tag:
            raise GoError("ref conflicts")
        ref = tag
    if branch:
        if tag:
            raise GoError("branch conflicts with tag")
        if not branch.startswith(b"refs/heads/"):
            branch = b"refs/heads/" + branch
        if ref and ref != branch:
            raise GoError("ref conflicts")


def parse_git_ref(ref: str) -> None:
    """dfgitutil.ParseGitRef: returns when it succeeds, raises GoError where
    it returns an error."""
    raw = ref.encode("utf-8", "surrogateescape")
    if raw.startswith((b"./", b"../")):
        raise GoError("invalid argument")  # cerrdefs.ErrInvalidArgument
    if raw.startswith(b"github.com/"):
        u = url_parse(raw)
        u.scheme = HTTPS
        remote = from_url(u)
    else:
        remote = parse_url(raw)
        # An HTTP(S) URL is a git ref only with the ".git[...]" suffix.
        if remote.scheme in (HTTP, HTTPS) and not remote.path.endswith(b".git"):
            raise GoError("invalid argument")
    ref_name, subdir = remote.opts if remote.opts is not None else (b"", b"")
    _load_query(ref_name, subdir, remote.query)


def is_git_ref(entry: str) -> bool:
    """Whether ParseGitRef(entry) succeeds (gitRemoteLoader.Accept)."""
    try:
        parse_git_ref(entry)
    except GoError:
        return False
    return True
