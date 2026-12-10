"""Read-only container registry and GitHub queries (standard library only).

Registries: the OCI distribution API with anonymous bearer tokens, as Docker
Hub, GHCR, Quay and most others hand out for public images. Asking for a
tag's digest is a HEAD request, which Docker Hub doesn't count against its
pull limit; manifests and configs (for labels) are only read for an image
that changed, and the caller caches them by digest.
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .procs import CancelToken

DOCKER_HUB = "docker.io"
DOCKER_HUB_API = "registry-1.docker.io"
USER_AGENT = "controllerd (+https://github.com/zarmstrong/controllerd)"
TIMEOUT = 15.0  # per socket operation
DEADLINE = 30.0  # for one whole request, the body included
MAX_BODY = 8 * 1024 * 1024
MAX_FILE = 4 * 1024 * 1024  # a source repo's changelog file
# Request headers that carry credentials: never sent on to another host.
SECRET_HEADERS = {"authorization", "x-api-key"}

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
ACCEPT = ", ".join(INDEX_TYPES + MANIFEST_TYPES)


class RegistryError(Exception):
    pass


class NotPublic(RegistryError):
    """The registry doesn't serve this image to anonymous clients: not there
    (built or loaded locally), or private."""


class TooLarge(RegistryError):
    """The answer is longer than the request allows: it stays so, unlike an
    outage."""


@dataclass(frozen=True)
class ImageRef:
    registry: str  # docker.io, ghcr.io, ...
    repository: str  # library/postgres, linuxserver/radarr, ...
    tag: str  # "" when pinned by digest only
    digest: str = ""

    @property
    def api_host(self) -> str:
        return DOCKER_HUB_API if self.registry == DOCKER_HUB else self.registry

    @property
    def familiar(self) -> str:
        """The repository as docker names it in RepoDigests (mariadb, ghcr.io/x/y)."""
        if self.registry == DOCKER_HUB:
            return self.repository[len("library/"):] if self.repository.startswith("library/") else self.repository
        return f"{self.registry}/{self.repository}"

    @property
    def web_url(self) -> str:
        if self.registry == DOCKER_HUB:
            if self.repository.startswith("library/"):
                return f"https://hub.docker.com/_/{self.repository[len('library/'):]}"
            return f"https://hub.docker.com/r/{self.repository}"
        if self.registry == "quay.io":
            return f"https://quay.io/repository/{self.repository}"
        return ""


def parse_ref(ref: str) -> ImageRef:
    """Docker's reference normalization: `postgres:17` is
    docker.io/library/postgres:17; a first component with a dot or colon, or
    `localhost`, is a registry host."""
    ref = ref.strip()
    if not ref or any(c.isspace() for c in ref):
        raise RegistryError(f"not an image reference: {ref!r}")
    digest = ""
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    first, _, rest = ref.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, path = first, rest
    else:
        registry, path = DOCKER_HUB, ref
    tag = ""
    last = path.rsplit("/", 1)[-1]
    if ":" in last:
        path, tag = path.rsplit(":", 1)
    if not tag and not digest:
        tag = "latest"
    if registry in ("index.docker.io", "registry-1.docker.io"):
        registry = DOCKER_HUB
    if registry == DOCKER_HUB and "/" not in path:
        path = "library/" + path
    if not re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*", path):
        raise RegistryError(f"not an image reference: {ref!r}")
    return ImageRef(registry, path, tag, digest)


@dataclass
class _Response:
    status: int
    headers: Dict[str, str]
    body: bytes
    url: str = ""  # where the answer came from, after redirects


class _Conn:
    """The socket a request is using, so the waiting thread can cut it. The
    socket itself is kept, not the connection: for a `Connection: close`
    answer, http.client hands the socket to the response and clears
    `conn.sock`, while the body is still being read from it."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sock: Optional[socket.socket] = None
        self.abandoned = False

    def set(self, sock: Optional[socket.socket]) -> None:
        with self.lock:
            self.sock = sock
            if sock is not None and self.abandoned:
                self._cut(sock)

    def abandon(self) -> None:
        with self.lock:
            self.abandoned = True
            if self.sock is not None:
                self._cut(self.sock)

    @staticmethod
    def _cut(sock: socket.socket) -> None:
        # shutdown() wakes a thread blocked in recv on this socket; close()
        # alone doesn't.
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _request(url: str, method: str = "GET", headers: Optional[dict] = None,
             cancel: Optional[CancelToken] = None, max_body: int = MAX_BODY,
             body: Optional[bytes] = None, deadline: float = DEADLINE, timeout: float = TIMEOUT) -> _Response:
    """One HTTP request, bounded as a whole by deadline and given up on as
    soon as the job is cancelled. A socket timeout bounds each read, not the
    request: a server trickling its status line or headers would otherwise
    hold the check (and the run lock) indefinitely. So the request runs in a
    daemon thread that is waited on in short slices; on giving up, its socket
    is shut down, which ends the thread's blocked read at once.
    timeout bounds each socket operation (a model API may think for a minute
    before its first byte). Redirects (registries send blob reads to a CDN)
    are followed without the credential headers (SECRET_HEADERS)."""
    done = threading.Event()
    result: list = []
    holder = _Conn()

    def run() -> None:
        try:
            result.append(_request_sync(url, method, headers, cancel, max_body, holder, body, timeout))
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            result.append(exc)
        finally:
            done.set()

    threading.Thread(target=run, daemon=True, name="registry-request").start()
    give_up = time.monotonic() + deadline
    try:
        while not done.wait(0.2):
            if cancel is not None:
                cancel.check()
            if time.monotonic() > give_up:
                raise RegistryError(f"{urllib.parse.urlsplit(url).netloc}: no complete answer within {deadline:.0f}s")
    except BaseException:
        holder.abandon()
        raise
    if isinstance(result[0], BaseException):
        raise result[0]
    return result[0]


def _request_sync(url: str, method: str, headers: Optional[dict], cancel: Optional[CancelToken],
                  max_body: int, holder: Optional[_Conn] = None, body: Optional[bytes] = None,
                  timeout: float = TIMEOUT) -> _Response:
    holder = holder or _Conn()
    hdrs = {"User-Agent": USER_AGENT, **(headers or {})}
    for _hop in range(5):
        if cancel is not None:
            cancel.check()
        # A bad URL (a redirect's, say: "host:<not a port>") is never echoed,
        # since a server may have put anything in it.
        try:
            parts = urllib.parse.urlsplit(url)
            hostname, port = parts.hostname, parts.port
        except ValueError:
            raise RegistryError("bad URL") from None
        host = parts.netloc
        if parts.scheme not in ("https", "http") or not hostname:
            raise RegistryError(f"unsupported URL: {parts.scheme}://{host}")
        cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
        kwargs = {"context": _ssl_context()} if parts.scheme == "https" else {}
        try:
            conn = cls(hostname, port, timeout=timeout, **kwargs)
        except (ValueError, http.client.HTTPException):
            raise RegistryError("bad URL") from None
        try:
            # Connected first, so the socket exists when the holder sees it
            # (and is cut right away if the request was given up meanwhile).
            conn.connect()
            holder.set(conn.sock)
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            conn.request(method, target, body=body, headers=hdrs)
            resp = conn.getresponse()
            status = resp.status
            headers_out = {k.lower(): v for k, v in resp.getheaders()}
            if status in (301, 302, 303, 307, 308) and headers_out.get("location"):
                nxt = urllib.parse.urljoin(url, headers_out["location"])
                if body is not None and status not in (307, 308) and urllib.parse.urlsplit(nxt).netloc != parts.netloc:
                    # A POST is repeated (with its body) only on the same host.
                    raise RegistryError(f"{host}: HTTP {status}")
                there = urllib.parse.urlsplit(nxt)
                # The credentials go along only to the same scheme and host
                # (a renamed GitHub repo redirects within api.github.com);
                # a blob store elsewhere must not see them.
                if (there.scheme, there.netloc) != (parts.scheme, parts.netloc):
                    hdrs = {k: v for k, v in hdrs.items() if k.lower() not in SECRET_HEADERS}
                url = nxt
                continue
            chunks, size = [], 0
            if method != "HEAD":
                while True:
                    if cancel is not None:
                        cancel.check()
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_body:
                        raise TooLarge(f"{host}: answer too large")
                    chunks.append(chunk)
                expected = headers_out.get("content-length", "")
                if expected.isdigit() and int(expected) != size:
                    # http.client returns a short body at EOF without complaint.
                    raise RegistryError(f"{host}: answer cut short ({size} of {expected} bytes)")
            return _Response(status, headers_out, b"".join(chunks), url)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            # Includes a truncated answer (IncompleteRead) and a cut socket.
            raise RegistryError(f"{host}: {type(exc).__name__}") from None
        finally:
            holder.set(None)
            conn.close()
    raise RegistryError("too many redirects")


_SSL = None


def _ssl_context():
    global _SSL
    if _SSL is None:
        import ssl

        _SSL = ssl.create_default_context()
    return _SSL


def _challenge(header: str) -> Dict[str, str]:
    """Parameters of a `Bearer realm="...",service="...",scope="..."` challenge."""
    if not header.lower().startswith("bearer "):
        return {}
    return dict(re.findall(r'(\w+)="([^"]*)"', header[len("bearer "):]))


class Registry:
    """Anonymous, read-only access to one image repository's registry.
    Tokens are kept per (host, repository) for the life of the object."""

    def __init__(self, cancel: Optional[CancelToken] = None) -> None:
        self.cancel = cancel
        self._tokens: Dict[Tuple[str, str], str] = {}
        self._bases: Dict[Tuple[str, str], str] = {}  # (host, repository) -> URL prefix after an alias redirect

    def _get(self, ref: ImageRef, path: str, method: str = "GET", accept: str = "") -> _Response:
        key = (ref.api_host, ref.repository)
        url = self._bases.get(key, f"https://{ref.api_host}/v2/{ref.repository}/") + path
        for attempt in range(2):
            headers = {"Accept": accept} if accept else {}
            if key in self._tokens:
                headers["Authorization"] = "Bearer " + self._tokens[key]
            resp = _request(url, method, headers, cancel=self.cancel)
            if resp.status == 401 and attempt == 0:
                if resp.url and resp.url != url and resp.url.endswith("/" + path):
                    # An alias (lscr.io) redirected to the registry asking for
                    # the token: ask that one directly from now on, so the
                    # token goes where it is valid (redirects drop it).
                    self._bases[key] = resp.url[: -len(path)]
                    url = resp.url
                params = _challenge(resp.headers.get("www-authenticate", ""))
                if not params.get("realm"):
                    raise NotPublic(f"{ref.registry}: needs credentials")
                query = {"service": params.get("service", ""), "scope": params.get("scope") or f"repository:{ref.repository}:pull"}
                # Keep a query the realm already has (?tenant=...).
                realm = urllib.parse.urlsplit(params["realm"])
                pairs = urllib.parse.parse_qsl(realm.query, keep_blank_values=True)
                pairs += [(k, v) for k, v in query.items() if v]
                tok = _request(urllib.parse.urlunsplit(realm._replace(query=urllib.parse.urlencode(pairs))),
                               cancel=self.cancel)
                if tok.status in (401, 403):
                    raise NotPublic(f"{ref.registry}: no anonymous access ({tok.status})")
                if tok.status != 200:
                    raise RegistryError(f"{ref.registry}: token service answered HTTP {tok.status}")
                try:
                    data = json.loads(tok.body)
                except ValueError:
                    raise RegistryError(f"{ref.registry}: unreadable token answer") from None
                token = data.get("token") or data.get("access_token")
                if not token:
                    raise NotPublic(f"{ref.registry}: no anonymous access")
                self._tokens[key] = token
                continue
            return resp
        raise NotPublic(f"{ref.registry}: access denied (private, or no such image)")

    def digest(self, ref: ImageRef) -> str:
        """The digest the tag points at now (the multi-platform index, if any)."""
        resp = self._get(ref, f"manifests/{ref.tag}", "HEAD", ACCEPT)
        if resp.status == 404:
            raise NotPublic(f"{ref.familiar}:{ref.tag} is not in the registry")
        if resp.status in (401, 403):
            # Even with an anonymous token: private, or no such repository
            # (Docker Hub answers that way for both).
            raise NotPublic(f"{ref.registry}: access denied (private, or no such image)")
        if resp.status == 429:
            raise RegistryError(f"{ref.registry}: rate limited")
        if resp.status != 200:
            raise RegistryError(f"{ref.registry}: HTTP {resp.status}")
        digest = resp.headers.get("docker-content-digest", "")
        if not digest.startswith("sha256:"):
            # Some registries leave it off HEAD answers: hash the manifest.
            import hashlib

            got = self._get(ref, f"manifests/{ref.tag}", "GET", ACCEPT)
            if got.status != 200:
                raise RegistryError(f"{ref.registry}: HTTP {got.status}")
            digest = "sha256:" + hashlib.sha256(got.body).hexdigest()
        return digest

    def _json(self, ref: ImageRef, path: str, accept: str = "") -> dict:
        resp = self._get(ref, path, "GET", accept)
        if resp.status != 200:
            raise RegistryError(f"{ref.registry}: HTTP {resp.status} for {path.split('/')[0]}")
        try:
            return json.loads(resp.body)
        except ValueError:
            raise RegistryError(f"{ref.registry}: unreadable answer") from None

    def config(self, ref: ImageRef, digest: str, platform: Dict[str, str]) -> dict:
        """The image config (created, labels) of digest for platform
        ({os, architecture, variant}); an index is resolved to that platform."""
        manifest = self._json(ref, f"manifests/{digest}", ACCEPT)
        if manifest.get("manifests"):
            pick = _pick_platform(manifest["manifests"], platform)
            if pick is None:
                raise RegistryError(f"no {platform.get('os', 'linux')}/{platform.get('architecture', '?')} image in {ref.familiar}")
            manifest = self._json(ref, f"manifests/{pick}", ACCEPT)
        cfg = (manifest.get("config") or {}).get("digest", "")
        if not cfg:
            raise RegistryError(f"{ref.familiar}: manifest without a config")
        blob = self._json(ref, f"blobs/{cfg}")
        inner = blob.get("config") or {}
        return {"created": blob.get("created", ""), "labels": inner.get("Labels") or {}}

    def tags(self, ref: ImageRef, max_pages: int = 25) -> List[str]:
        """Every tag of the repository (paginated by the registry's Link header)."""
        tags: List[str] = []
        path = "tags/list?n=1000"
        for _ in range(max_pages):
            resp = self._get(ref, path)
            if resp.status != 200:
                raise RegistryError(f"{ref.registry}: HTTP {resp.status} listing tags")
            try:
                tags += json.loads(resp.body).get("tags") or []
            except ValueError:
                raise RegistryError(f"{ref.registry}: unreadable tag list") from None
            m = re.search(r"<([^>]+)>\s*;\s*rel=\"?next\"?", resp.headers.get("link", ""))
            if not m:
                return tags
            nxt = urllib.parse.urlsplit(m.group(1))
            path = "tags/list?" + nxt.query
        # Tags come in lexical order: a newer version may be on a page not read.
        raise RegistryError(f"{ref.familiar} has more than {max_pages * 1000} tags; not all were read")


def _pick_platform(manifests: List[dict], want: Dict[str, str]) -> Optional[str]:
    os_, arch, variant = want.get("os") or "linux", want.get("architecture") or "amd64", want.get("variant") or ""
    fallback = None
    for m in manifests:
        p = m.get("platform") or {}
        if p.get("os") != os_ or p.get("architecture") != arch:
            continue
        if not variant or p.get("variant", "") == variant:
            return m.get("digest")
        if not p.get("variant"):
            fallback = fallback or m.get("digest")  # no variant given: any of the architecture
    return fallback  # never another named variant: arm/v7 doesn't run on arm/v6


# -- version tags --------------------------------------------------------------

_NUM = re.compile(r"\d+")


def tag_shape(tag: str) -> Optional[Tuple[str, Tuple[int, ...]]]:
    """(shape, numbers) of a version-like tag: `v2.197.0` -> ("vN.N.N", (2, 197, 0)).
    None for tags that aren't versions (latest, main, a hash)."""
    if not re.match(r"^v?\d+(?:\.\d+)*", tag):
        return None
    if any(re.fullmatch(r"g?(?=[0-9a-f]*[a-f])[0-9a-f]{7,}", part) for part in re.split(r"[^0-9A-Za-z]+", tag)):
        return None  # carries a commit hash (sha-478bd88, 1.2-g1a2b3c4): no order
    nums = tuple(int(n) for n in _NUM.findall(tag))
    return _NUM.sub("N", tag), nums


def newer_tags(current: str, tags: List[str]) -> List[str]:
    """Tags of the same shape as current (same prefix, suffix and number of
    parts: `17-alpine` only competes with `N-alpine`) with a higher version,
    newest first."""
    mine = tag_shape(current)
    if mine is None:
        return []
    found = []
    for t in set(tags):
        s = tag_shape(t)
        if s and s[0] == mine[0] and s[1] > mine[1]:
            found.append((s[1], t))
    return [t for _, t in sorted(found, reverse=True)]


# -- GitHub ------------------------------------------------------------------------

def github_repo(url: str) -> str:
    """owner/name of a GitHub URL (source labels), or ""."""
    m = re.match(r"^(?:git\+)?(?:https?://|git@|ssh://git@)(?:www\.)?github\.com[/:]([^/\s]+)/([^/\s#?]+?)(?:\.git)?/?(?:[#?].*)?$",
                 (url or "").strip())
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def _pkt_lines(data: bytes) -> List[str]:
    """The lines of a git pkt-line stream up to its flush packet (0000).
    Raises RegistryError on anything else, an ERR packet included."""
    lines: List[str] = []
    i = 0
    while True:
        head = data[i:i + 4]
        if len(head) < 4 or not re.fullmatch(rb"[0-9a-f]{4}", head):
            raise RegistryError("GitHub: unreadable tag list")
        n = int(head, 16)
        if n == 0:
            return lines
        if n < 4 or i + n > len(data):
            raise RegistryError("GitHub: unreadable tag list")
        line = data[i + 4:i + n].decode("utf-8", "replace").rstrip("\n")
        if line.startswith("ERR "):
            raise RegistryError(f"GitHub: {line[4:200]}")
        lines.append(line)
        i += n


def _pkt(text: str) -> bytes:
    raw = text.encode()
    return b"%04x" % (len(raw) + 4) + raw


class GitHub:
    API = "https://api.github.com"
    GIT = "https://github.com"
    RAW = "https://raw.githubusercontent.com"

    def __init__(self, token: str = "", cancel: Optional[CancelToken] = None) -> None:
        self.token = token.strip()
        self.cancel = cancel

    def _json(self, path: str):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        resp = _request(self.API + path, headers=headers, cancel=self.cancel)
        if resp.status == 404:
            return None
        if resp.status in (403, 429) and resp.headers.get("x-ratelimit-remaining") == "0":
            raise RegistryError("GitHub API rate limit reached (set CONTROLLERD_GITHUB_TOKEN)")
        if resp.status != 200:
            raise RegistryError(f"GitHub: HTTP {resp.status}")
        try:
            return json.loads(resp.body)
        except ValueError:
            raise RegistryError("GitHub: unreadable answer") from None

    def releases(self, repo: str, per_page: int = 100, page: int = 1) -> List[dict]:
        """One page of releases, newest first (drafts included in the count,
        left out of the result: a short page means the last one)."""
        data = self._json(f"/repos/{repo}/releases?per_page={per_page}&page={page}") or []
        return [r for r in data if isinstance(r, dict)]

    def release(self, repo: str, tag: str) -> Optional[dict]:
        """The published release of tag, or None (no release for it)."""
        data = self._json(f"/repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}")
        return data if isinstance(data, dict) else None

    def tags(self, repo: str) -> Dict[str, str]:
        """Every tag of repo and the commit it points to (annotated tags
        peeled), from git itself (`git ls-remote --tags`): git's protocol v2
        ls-refs over HTTPS. Not the API, so no rate limit; public repos only
        (a private one answers 401, like a missing one)."""
        body = _pkt("command=ls-refs\n") + _pkt("agent=controllerd\n") + b"0001" \
            + _pkt("peel\n") + _pkt("ref-prefix refs/tags/\n") + b"0000"
        resp = _request(f"{self.GIT}/{repo}.git/git-upload-pack", method="POST", cancel=self.cancel, body=body, headers={
            "Git-Protocol": "version=2",
            "Content-Type": "application/x-git-upload-pack-request",
            "Accept": "application/x-git-upload-pack-result",
        })
        if resp.status in (401, 404):
            # Private or missing: that stays so (not an outage to retry; a
            # 403 can be a temporary refusal).
            raise NotPublic(f"GitHub: no tag list for {repo} (HTTP {resp.status})")
        if resp.status != 200:
            raise RegistryError(f"GitHub: no tag list for {repo} (HTTP {resp.status})")
        tags: Dict[str, str] = {}
        for line in _pkt_lines(resp.body):
            m = re.fullmatch(r"([0-9a-f]{40,64}) refs/tags/(\S+)(?: (.*))?", line)
            if not m:
                raise RegistryError("GitHub: unreadable tag list")
            peeled = re.search(r"(?:^| )peeled:([0-9a-f]{40,64})(?: |$)", m.group(3) or "")
            tags[m.group(2)] = peeled.group(1) if peeled else m.group(1)
        return dict(sorted(tags.items()))

    def raw_file(self, repo: str, tag: str, path: str) -> Optional[str]:
        """The text of a file of repo at tag, or None (no such file, or a
        private repo). From raw.githubusercontent.com, not the API: no rate
        limit, and no token sent. A file over MAX_FILE raises TooLarge."""
        q = urllib.parse.quote
        resp = _request(f"{self.RAW}/{q(repo, safe='/')}/refs/tags/{q(tag, safe='/')}/{q(path, safe='/')}",
                        cancel=self.cancel, max_body=MAX_FILE)
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise RegistryError(f"GitHub: HTTP {resp.status} reading {path}")
        return resp.body.decode("utf-8", "replace")

    def compare(self, repo: str, base: str, head: str) -> Optional[dict]:
        q = urllib.parse.quote
        return self._json(f"/repos/{repo}/compare/{q(base, safe='')}...{q(head, safe='')}")
