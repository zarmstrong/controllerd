"""Services that run a registry image instead of being built from a checkout.

For every running Compose service without a `build:` section, controllerd
asks the image's registry which digest its tag points at now (a HEAD request)
and compares it with the image the containers run. When a newer image is out
it reads the new image's labels (version, source repo, revision) and compiles
a changelog from GitHub: the releases between the installed and the new
version, and the commits between the two source revisions. Version-pinned
tags (`v2.197.0`, `17-alpine`) also get a list of newer tags of the same
shape, with the release notes up to the newest one. When the source repo
keeps a changelog file (CHANGELOG.md) that lists both versions, its
sections between them are the changelog instead of the release notes.

Everything here is read-only; pulling and restarting is Ops.pull_images.
Standard library only (the host CLI uses it).
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import redact
from .dockerctl import Docker, parse_docker_time
from .gitrepo import clip_body
from .procs import Cancelled, CancelToken
from .registry import (
    GitHub, ImageRef, NotPublic, Registry, RegistryError, TooLarge, github_repo, newer_tags, parse_ref, tag_shape,
)

UPDATE = "image-update"  # the tag points at a newer image than the one running
RESTART = "image-restart"  # the newer image is pulled already; containers still run the old one
NEWER_TAG = "newer-tag"  # current for its tag, but newer version tags exist
ERROR = "error"
LOCAL = "local-image"  # not from a registry (built or loaded here): nothing to compare
NOT_PUBLIC = "not-public"  # the registry doesn't serve it anonymously: local-only, or private
OK = "ok"

STATE_ORDER = [UPDATE, RESTART, ERROR, NEWER_TAG, NOT_PUBLIC, LOCAL, OK]
STATE_LABELS = {
    UPDATE: "New image available",
    RESTART: "Pulled, restart needed",
    NEWER_TAG: "Newer version tag",
    ERROR: "Error",
    LOCAL: "Local image",
    NOT_PUBLIC: "Not in a public registry",
    OK: "Up to date",
}
# States announced on Discord (once per new digest, pulled or not). Newer version tags are
# only shown: they need a compose edit, and appear for every upstream release.
NOTIFY_STATES = {UPDATE, RESTART, ERROR}

VERSION_LABELS = ("org.opencontainers.image.version", "org.label-schema.version")
REVISION_LABELS = ("org.opencontainers.image.revision", "org.label-schema.vcs-ref")
SOURCE_LABELS = ("org.opencontainers.image.source", "org.label-schema.vcs-url", "org.opencontainers.image.url")

MAX_RELEASES = 12
# Characters of one release's notes kept (shown in the console). An AI
# summary sends up to the Settings page's ai_release_chars of them, at most
# this (config.AI_LIMITS).
MAX_BODY = 20000
MAX_SECTION = MAX_BODY * 3 // 2  # characters of a changelog file's section made plain text (then cut to MAX_BODY)

# Where well-known images keep their releases when their labels don't say.
# A service's `controllerd.source` label and the image's own source label win.
KNOWN_SOURCES = {
    "supabase/gotrue": "supabase/auth",
    "supabase/realtime": "supabase/realtime",
    "supabase/storage-api": "supabase/storage",
    "supabase/postgres-meta": "supabase/postgres-meta",
    "supabase/edge-runtime": "supabase/edge-runtime",
    "supabase/logflare": "Logflare/logflare",
    "supabase/supavisor": "supabase/supavisor",
    "supabase/postgres": "supabase/postgres",
    "postgrest/postgrest": "PostgREST/postgrest",
    "redis": "redis/redis",
    "memcached": "memcached/memcached",
}
MAX_COMMITS = 30
MAX_NEWER = 10
CHANGELOG_FORMAT = "body1"  # part of the cache key: a new way of compiling recompiles every changelog once (body1: commits keep their message body)
# A source repo's own changelog, looked for in this order at the new version's tag.
CHANGELOG_FILES = ("CHANGELOG.md", "CHANGELOG", "CHANGES.md", "HISTORY.md", "RELEASE_NOTES.md")
MAX_RELEASE_PAGES = 3
NOTES_GRACE = 7 * 24 * 3600  # a release without notes this recent may get them still
RELEASES_PER_PAGE = 100
RECOMPILE_AFTER = 6 * 3600  # seconds before an incomplete changelog is compiled again
WORKERS = 6


def row_path(ref: str) -> str:
    """The key an image row is tracked by (notices, actions)."""
    return "image:" + ref


def _label(labels: dict, names) -> str:
    for n in names:
        v = str(labels.get(n) or "").strip()
        if v:
            return v
    return ""


def _meta(details: Optional[dict]) -> dict:
    """What the changelog needs from an image: version, revision, source, created."""
    if not details:
        return {}
    labels = details.get("labels") or {}
    return {
        "id": details.get("id", ""),
        "created": details.get("created"),
        "version": _label(labels, VERSION_LABELS),
        "revision": _label(labels, REVISION_LABELS),
        "source": _label(labels, SOURCE_LABELS),
    }


def _digests(details: Optional[dict], ref: ImageRef) -> List[str]:
    """Registry digests of an image for ref's repository (RepoDigests)."""
    out = []
    for rd in (details or {}).get("repo_digests") or []:
        name, _, digest = str(rd).partition("@")
        try:
            same = parse_ref(name).familiar == ref.familiar
        except RegistryError:
            same = False
        if same and digest:
            out.append(digest)
    return out


def image_meta(details: Optional[dict]) -> dict:
    return _meta(details)


def digests_for(details: Optional[dict], ref: str) -> List[str]:
    """Registry digests of an image for ref's repository."""
    try:
        return _digests(details, parse_ref(ref))
    except RegistryError:
        return []


def pinned_digest(ref: str) -> str:
    """The digest ref pins (image@sha256:...), or ""."""
    try:
        return parse_ref(ref).digest or ""
    except RegistryError:
        return ""


def local_tag(docker: Docker, ref: str) -> Optional[dict]:
    """Details of the image ref's tag points at locally, or None."""
    try:
        want = parse_ref(ref)
    except RegistryError:
        return None
    if not want.tag:
        return None
    for d in docker.image_details([ref]):
        for t in d.get("repo_tags") or []:
            try:
                p = parse_ref(t)
            except RegistryError:
                continue
            if (p.familiar, p.tag) == (want.familiar, want.tag):
                return d
    return None


def joined_by(services: Dict[str, dict], running: Dict[str, List[str]], names: List[str],
              ids: Sequence[str] = ()) -> List[str]:
    """Running services, other than names, that join the namespaces or
    volumes of one of names (network_mode: service:x, container:<name> or
    container:<ID or ID prefix>, volumes_from). ids: container IDs of names."""
    containers = {c for n in names for c in running.get(n) or []}

    def joins(share: str) -> bool:
        if share in names:
            return True
        if not share.startswith("container:"):
            return False
        target = share[len("container:"):]
        return target in containers or (bool(target) and any(i.startswith(target) for i in ids if i))

    def explicit(share: str) -> bool:
        # container:<name or ID>: compose re-resolves service:x when it
        # recreates x's joiners along with x, but not a fixed container.
        return share.startswith("container:") and joins(share)

    return sorted(
        s for s, entry in services.items()
        if s in running and any((explicit(x) if s in names else joins(x)) for x in entry.get("shares") or [])
    )


def discover(docker: Docker, services: Dict[str, dict], running: Dict[str, List[str]]) -> Dict[str, dict]:
    """Running services with an image and no build section, grouped by image
    reference: ref -> {services: [...], containers: {service: [...]}, source}."""
    groups: Dict[str, dict] = {}
    for name in sorted(services):
        entry = services[name]
        if name not in running or entry.get("build") or entry.get("remote_build"):
            continue
        ref = (entry.get("image") or "").strip()
        if not ref:
            continue
        g = groups.setdefault(ref, {"services": [], "containers": {}, "source": "", "pull_policy": set()})
        g["services"].append(name)
        g["containers"][name] = list(running[name])
        g["source"] = g["source"] or entry.get("source") or ""  # the service's controllerd.source label
        g["pull_policy"].add(entry.get("pull_policy") or "")
    return groups


_PRERELEASE = re.compile(r"[-.+]?(rc|beta|alpha|pre|preview|dev|snapshot|nightly|canary|insiders|b|a)\d*\b", re.I)


def _same_platform(a: dict, b: dict) -> bool:
    """os/architecture, and the variant (arm v6/v7) when both say."""
    if (a.get("os") or "linux", a.get("architecture") or "") != (b.get("os") or "linux", b.get("architecture") or ""):
        return False
    return not (a.get("variant") and b.get("variant")) or a.get("variant") == b.get("variant")


def _platform_of(d: Optional[dict]) -> Dict[str, str]:
    return {k: (d or {}).get(k, "") or "" for k in ("os", "architecture", "variant")}


def _numeric(v: str, pre: bool = False) -> Tuple[int, ...]:
    """The version number of a version or tag (17-alpine -> (17,)), or ()
    for a pre-release (1.0.0-rc1; with pre=True its number, (1, 0, 0)) or
    no version at all."""
    m = re.match(r"(\d+(?:\.\d+)*)(.*)$", v or "")
    if not m or (m.group(2) and _PRERELEASE.match(m.group(2)) and not pre):
        return ()
    return tuple(int(x) for x in m.group(1).split("."))


def _norm(t: str) -> str:
    """A release tag or version label without a leading v (v1.2 -> 1.2)."""
    t = (t or "").strip()
    return t[1:] if t[:1] in "vV" and t[1:2].isdigit() else t


def _published_at(r: dict) -> Optional[float]:
    return parse_docker_time(r.get("published_at") or r.get("created_at") or "")


def _continuous(picked: List[dict], old: dict) -> bool:
    """Whether the oldest release picked can follow the installed version
    directly: the same minor line, the next minor's .0, or the next major's
    .0.0. Otherwise releases in between are likely on pages not read
    (or were never published: skipped versions)."""
    o = _numeric(_norm(old.get("version", "")), pre=True)
    nums = [n for n in (_numeric(_norm(r.get("tag_name", "")), pre=True) for r in picked) if len(n) >= 2]
    if len(o) < 2 or not nums:
        return True
    low = min(nums)
    pad = lambda v: tuple(v[:3]) + (0,) * (3 - len(v[:3]))  # noqa: E731
    (om, on, _), (lm, ln, lp) = pad(o), pad(low)
    if lm == om:
        return ln <= on + 1 and (ln == on or lp == 0)
    return lm == om + 1 and ln == 0 and lp == 0


def _settled(releases: List[dict], old: dict) -> bool:
    """Whether a newest-first release list goes back past the installed
    version: a lower version is listed after the installed one's release.
    Until then a newer version can still be on a later page (the installed
    one may be a recent maintenance release of an older line)."""
    old_v = _norm(old.get("version", ""))
    shape = tag_shape(old_v)
    if not shape or not shape[1]:
        return True  # matched by date, or nothing to match
    mine = _numeric(old_v, pre=True)

    seen = False
    for r in releases:
        tag = _norm(r.get("tag_name", ""))
        if not seen:
            seen = tag == old_v
            continue
        s = tag_shape(tag)
        if s and s[0] == shape[0]:
            lower = bool(s[1]) and s[1] < shape[1]  # 6.4.4-ls324 < 6.4.4-ls325
        else:
            k = _numeric(tag)
            lower = bool(k) and bool(mine) and k < mine
        if lower:
            return True
    return False


def _reaches(releases: List[dict], old: dict) -> bool:
    """Whether a newest-first release list goes back as far as the installed
    image (its version, or its creation time): earlier pages aren't needed."""
    old_v = _norm(old.get("version", ""))
    m = re.match(r"(\d+(?:\.\d+)*)(.*)$", old_v)
    # The bare number only for a variant suffix (-alpine): 1.0.0-rc1 isn't 1.0.0.
    core = m.group(1) if m and m.group(2) and not _PRERELEASE.match(m.group(2)) else ""
    wanted = {v for v in (old_v, core) if v and tag_shape(v)}
    for r in releases:
        if wanted:
            # The installed version's own release: other old versions can be
            # listed earlier (maintenance releases of an older line), and an
            # old version can be rebuilt (and dated) recently.
            if _norm(r.get("tag_name", "")) in wanted:
                return True
            continue
        published = parse_docker_time(r.get("published_at") or r.get("created_at") or "")
        if old.get("created") and published and published <= old["created"]:
            return True
    return not wanted and not old.get("created")  # nothing to look for


def pick_releases(releases: List[dict], old: dict, new: dict) -> Tuple[List[dict], str]:
    """Releases after old's version up to new's, newest first (GitHub lists
    them that way). Matched by tag name when both versions are release tags,
    otherwise by publication time between the two images' creation.
    Only releases of the same tag shape count, so a stable image's notes
    leave out nightly or develop releases."""

    norm = _norm
    old_v, new_v = norm(old.get("version", "")), norm(new.get("version", ""))
    tags = [norm(r.get("tag_name", "")) for r in releases]
    if new_v and new_v not in tags:
        # Image tags often add a variant the release tags don't have
        # (`0.53.0-alpine` for release v0.53.0): match on the version itself,
        # when both carry the same variant and it isn't a pre-release marker
        # (`-rc1` is part of the version).
        cores = [re.match(r"(\d+(?:\.\d+)*)(.*)$", v) for v in (old_v, new_v)]
        if cores[1]:
            n_core, n_rest = cores[1].groups()
            prerelease = _PRERELEASE.match(n_rest)
            if n_rest and not prerelease and n_core in tags:
                if cores[0] and cores[0].group(2) == n_rest:
                    old_v, new_v = cores[0].group(1), n_core
                elif not old_v:
                    new_v = n_core  # installed labels unknown (another platform): match by date below
    shape = tag_shape(new_v) or tag_shape(old_v)

    def published(r: dict) -> float:
        return parse_docker_time(r.get("published_at") or r.get("created_at") or "") or 0.0

    def same_line(r: dict) -> bool:
        s = tag_shape(norm(r.get("tag_name", "")))
        return shape is None or (s is not None and s[0] == shape[0])

    i_new = tags.index(new_v) if new_v and new_v in tags else None
    i_old = tags.index(old_v) if old_v and old_v in tags else None
    how = ""
    if old_v and new_v and old_v == new_v:
        # A moving label (main, latest) names no code: two builds of it can
        # differ even with the same packaging revision (the build downloads
        # the newest application), so they go by date.
        rebuilt = bool(old.get("created") and new.get("created") and old["created"] != new["created"])
        if not (tag_shape(old_v) is None and rebuilt):
            return [], "same version"
        # A moving label (main, latest, beta) on two different builds: by date.
        i_new = i_old = None
    o_num, n_num = _numeric(old_v), _numeric(new_v)
    o_pre, n_pre = not o_num and bool(_numeric(old_v, pre=True)), not n_num and bool(_numeric(new_v, pre=True))
    o_num, n_num = o_num or _numeric(old_v, pre=True), n_num or _numeric(new_v, pre=True)
    if i_new is None and o_num and n_num:
        # The new version isn't a listed release (yet), or the tags abbreviate
        # a version (`7` -> `8`, `17-alpine`): the releases above old's
        # line, up to the end of new's line, by number (never by date: a
        # rebuild of an old line postdates newer releases).
        # Versions of one shape compare in full (6.4.4-ls325 < 6.4.4-ls326);
        # other release tags by their version number (7.0.3-ls329, v7.0.3).
        shape_o, shape_n = tag_shape(_norm(old_v)), tag_shape(_norm(new_v))
        shape = ""
        if not (o_pre or n_pre) and shape_o and shape_n and shape_o[0] == shape_n[0] and shape_o[1] and shape_n[1]:
            shape, o_num, n_num, o_pre, n_pre = shape_o[0], shape_o[1], shape_n[1], False, False

        def full(r: dict) -> Tuple[int, ...]:
            v = _norm(r.get("tag_name", ""))
            s = tag_shape(v) if shape else None
            if s and s[0] == shape:
                return s[1]
            # Otherwise only a bare version: a suffix is another channel or
            # build (-develop, -alpine, -ls329-debug), not this image's.
            return _numeric(v) if re.fullmatch(r"\d+(?:\.\d+)*", v) else ()

        def within(v: Tuple[int, ...]) -> bool:
            lo, hi = v[:len(o_num)], v[:len(n_num)]
            # 1.0.0-rc1 comes before 1.0.0, 2.0.0-rc1 before 2.0.0.
            return (lo >= o_num if o_pre else lo > o_num) and (hi < n_num if n_pre else hi <= n_num)

        # A stable image's changes are stable releases' (GitHub's flag too).
        picked = sorted((r for r in releases if full(r) and within(full(r)) and (n_pre or not r.get("prerelease"))),
                        key=full, reverse=True)
        return picked, "prefix"
    s_old, s_new = tag_shape(old_v), tag_shape(new_v)
    if i_new is not None and s_old and s_new and s_old[0] == s_new[0]:
        # Both are versions of one shape: the releases in that interval by
        # version, not by list position (maintenance branches interleave:
        # v3.0.0 can be published between v2.2.0 and v2.2.1).
        def version(r: dict) -> Tuple[int, ...]:
            s = tag_shape(norm(r.get("tag_name", "")))
            return s[1] if s and s[0] == s_new[0] else ()

        # A stable image's changes are stable releases' (GitHub's flag too).
        picked = sorted((r for r in releases if version(r) and s_old[1] < version(r) <= s_new[1]
                         and (n_pre or not r.get("prerelease"))),
                        key=version, reverse=True)
        listed = [version(r) for r in releases if version(r)]
        how = "tags" if i_old is not None or (listed and min(listed) <= s_old[1]) else "partial"
        return picked, how
    if i_new is not None and i_old is not None and i_new < i_old:
        picked, how = releases[i_new:i_old], "tags"
    elif i_new is not None and old.get("created"):
        picked, how = [r for r in releases[i_new:] if published(r) > old["created"]], "tags+time"
    elif i_new is not None:
        # The installed version is older than every release listed.
        picked, how = releases[i_new:], "partial"
    elif old.get("created") and new.get("created"):
        # Images are usually built right after the release they ship.
        picked, how = [r for r in releases if old["created"] < published(r) <= new["created"] + 6 * 3600], "time"
    else:
        picked = []

    def past_target(r: dict) -> bool:
        # Never a version above the target's, whatever its date (a newer
        # line's release can be listed after a maintenance release).
        s = tag_shape(norm(r.get("tag_name", "")))
        return bool(s_new and s and s[0] == s_new[0] and s_new[1] and s[1] > s_new[1])

    def before_installed(r: dict) -> bool:
        # Nor one below the installed version, whatever its date (a
        # maintenance release of an older line published later); an rc
        # comes before its release.
        v = _numeric(norm(r.get("tag_name", "")))
        return bool(o_num and v and (v < o_num if o_pre else v <= o_num))

    picked = [r for r in picked if same_line(r) and not past_target(r) and not before_installed(r)
              and (n_pre or not r.get("prerelease"))]
    return picked, how


_PRE_TAG = r"[-.]?(rc|beta|alpha|preview|pre|dev|snapshot|nightly|canary|insiders|b|a)[-.]?(\d*)"
_PRE_RANK = {"dev": 0, "snapshot": 0, "nightly": 0, "canary": 0, "insiders": 0,
             "a": 1, "alpha": 1, "b": 2, "beta": 2, "pre": 3, "preview": 3, "rc": 4}


def _prerelease_key(v: str) -> Optional[Tuple[Tuple[int, ...], tuple, str, str]]:
    """A version plus one pre-release marker, and any variant after it:
    1.0.0-rc2 -> ((1, 0, 0), (4, 2), ""), 1.0.0-beta1-alpine -> ((1, 0, 0),
    (2, 1), "-alpine"); ordered alpha < beta < rc (all before the release
    itself). None for anything else (a stable version)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)*)[-.]?(rc|beta|alpha|preview|pre|dev|snapshot|nightly|canary|insiders|b|a)(\d*)"
                     r"((?:\.[0-9A-Za-z]+|-\d+)*)((?:-[A-Za-z][\w.-]*)?)", v, re.I)
    if not m:
        return None
    # The identifiers after the marker, compared as SemVer does: numbers
    # before words, fewer before more (rc < rc.1 < rc.2 < rc.2a, rc1 = rc.1).
    ids = ([m.group(3)] if m.group(3) else []) + [x for x in re.split(r"[-.]", m.group(4)) if x]
    key = tuple((0, int(x), "") if x.isdigit() else (1, 0, x.lower()) for x in ids)
    marker = m.group(2).lower()
    return tuple(int(x) for x in m.group(1).split(".")), (_PRE_RANK[marker],) + key, m.group(5).lower(), marker


def taggable(old: dict, new: dict) -> bool:
    """Whether both versions are version numbers (not a moving label or a
    hash), so the releases between them can be picked from the tag list."""
    old_v, new_v = _norm(old.get("version", "")), _norm(new.get("version", ""))
    return bool(old_v and new_v and old_v != new_v and tag_shape(old_v) and tag_shape(new_v))


def _vnorm(t: str) -> str:
    """_norm, without semver build metadata (2.0.0-rc1+build.1: no part of
    the version's order)."""
    return re.sub(r"\+[0-9A-Za-z.-]+$", "", _norm(t))


def pick_tags(tags: "Dict[str, str] | List[str]", old: dict, new: dict) -> Tuple[List[List[str]], Optional[List[str]]]:
    """The repo's tags after old's version up to new's, newest version first
    (each as the tag names that normalize to it: v1.0 and 1.0), and new's
    own entry among them (None: it isn't tagged). The tag list is complete (git's own),
    so this goes by version alone, never by date or list position:
    - Versions of the same shape compare in full (6.4.4-ls325 < 6.4.4-ls326).
    - Otherwise bare version numbers count (a suffix is another channel or
      build: -develop, -alpine, -ls329-debug), compared on the length each
      side gives (`7` -> `8` takes every 8.x).
    - Pre-releases count only for a pre-release image, and only of its own
      version: 1.0.0-rc1 -> 1.0.0-rc3 takes rc2 and rc3; 1.0.0 -> 2.0.0-rc1
      takes 1.5.0 and 2.0.0's betas up to rc1."""
    # A short number is a moving major tag (`7`, `v8`, pointing at the newest
    # 7.x) when longer versions of it are tagged too; otherwise it's a release
    # number of its own (`123`, `124`).
    # (Never one the image's own labels name: `1 -> 2` with tags v1, v1.1, v2.)
    # The same for a moving minor tag (`7.4` for the newest 7.4.x): a version
    # of one or two numbers with longer versions under it.
    # With the commits the tags point to (git's list), that's known: a moving
    # tag points at the same commit as the newest version under it, a release
    # `v2` at its own (v1, v2, v2.1, v3 are all releases).
    oids = tags if isinstance(tags, dict) else None
    plain = {_norm(t) for t in tags if re.fullmatch(r"[vV]?\d+(?:\.\d+)*", t)}
    detailed = {".".join(p.split(".")[:k]) for p in plain for k in range(1, p.count(".") + 1)}
    newest: Dict[str, Tuple[Tuple[int, ...], str]] = {}  # prefix -> (version, commit) of its newest version
    under: Dict[str, set] = {}  # prefix -> the commits of the versions under it
    if oids is not None:
        for t, oid in oids.items():
            n = _norm(t)
            if re.fullmatch(r"\d+(?:\.\d+)+", n):
                num = tuple(int(x) for x in n.split("."))
                for k in range(1, n.count(".") + 1):
                    prefix = ".".join(n.split(".")[:k])
                    if prefix not in newest or num > newest[prefix][0]:
                        newest[prefix] = (num, oid)
                    under.setdefault(prefix, set()).add(oid)
    labelled = {_vnorm(d.get("version", "")) for d in (old, new) if not d.get("image_tag")}
    # An image tag (`8`) names its line: a git tag of that name is the line's
    # moving alias when longer versions are tagged under it, wherever it points.
    lines = {line for line in (_line_of(old), _line_of(new)) if line}
    names: Dict[str, List[str]] = {}  # each version as written (build metadata too) -> its tags
    aliases: List[str] = []  # moving tags left out: spellings of the version on their commit
    for t in sorted(tags):
        m = re.fullmatch(r"[vV]?(\d{1,3}(?:\.\d{1,3})?)", t)
        if m and m.group(1) not in labelled and (
                # A line's tag: moving when it points at a version under it
                # (the newest, or one it lags behind); a fixed `v2` on a
                # commit of its own is a release.
                (m.group(1) in lines and (oids[t] in under.get(m.group(1), ()) if oids is not None
                                          else m.group(1) in detailed))
                or (_moves(m.group(1), oids[t], newest) if oids is not None else m.group(1) in detailed)):
            aliases.append(t)
            continue
        names.setdefault(_norm(t), []).append(t)
    if oids is not None:
        # Its release notes can be under the alias (v2 and v2.0 on one commit,
        # notes under v2): the alias is another spelling of that version.
        for t in aliases:
            same = [k for k, ts in names.items() if any(oids.get(x) == oids[t] for x in ts)]
            if same:
                names[max(same, key=lambda k: (len(k), k))].append(t)
    old_v, new_v = _norm(old.get("version", "")), _norm(new.get("version", ""))
    variant_tagged = False
    if new_v not in names:
        # Image tags often add a variant the tags don't have (`0.53.0-alpine`
        # for v0.53.0, `8-alpine` for the 8.x versions): the version itself,
        # when both carry the same variant and it isn't a pre-release marker.
        cores = [re.match(r"(\d+(?:\.\d+)*)(.*)$", _vnorm(v)) for v in (old_v, new_v)]  # (+build.2 off)
        if cores[0] and cores[1]:
            (o_core, o_rest), (n_core, n_rest) = cores[0].groups(), cores[1].groups()
            # Only when the repo doesn't tag that variant itself (then its
            # own tags, v1.1.0-alpine, are the versions in between).
            variant_tagged = bool(n_rest) and any(re.fullmatch(r"\d+(?:\.\d+)*" + re.escape(n_rest), k) for k in names)
            if n_rest and o_rest == n_rest and not _PRERELEASE.match(n_rest) and not variant_tagged:
                old_v, new_v = o_core, n_core
            elif n_rest and o_rest.endswith(n_rest) and _PRERELEASE.match(o_rest[:-len(n_rest)] or "-") \
                    and not _PRERELEASE.match(n_rest) and not variant_tagged:
                # 1.0.0-rc1-alpine -> 1.0.0-alpine: the plain rc to the plain release.
                old_v, new_v = o_core + o_rest[:-len(n_rest)], n_core
    # A label with build metadata the tags don't carry (2.0.0+build.1 for v2.0.0).
    if new_v not in names and _vnorm(new_v) in names:
        new_v = _vnorm(new_v)
    if old_v not in names and _vnorm(old_v) in names:
        old_v = _vnorm(old_v)
    # A pre-release image variant (1.0.0-rc3-alpine) of a repo that tags its
    # pre-releases plain (v1.0.0-rc3): compared without the variant.
    plain_pre = False
    n_pk0 = _prerelease_key(_vnorm(new_v))
    if n_pk0 and n_pk0[2] and not any((_prerelease_key(_vnorm(k)) or ((), (), None))[2] == n_pk0[2] for k in names):
        plain_pre = True
        new_v = _vnorm(new_v)  # (+build.2 after the variant: off first)
        if new_v.lower().endswith(n_pk0[2]):
            new_v = new_v[:len(new_v) - len(n_pk0[2])]
        o_pk0 = _prerelease_key(_vnorm(old_v))
        if o_pk0 and o_pk0[2] == n_pk0[2] and _vnorm(old_v).lower().endswith(o_pk0[2]):
            old_v = _vnorm(old_v)[:len(_vnorm(old_v)) - len(o_pk0[2])]
    tagged = new_v in names
    old_exact = old_v in names
    new_key, old_key = new_v, old_v
    # Build metadata (+build.1) is no part of the order: compared without it.
    old_v, new_v = _vnorm(old_v), _vnorm(new_v)
    s_old, s_new = tag_shape(old_v), tag_shape(new_v)
    o_pk, n_pk = _prerelease_key(old_v), _prerelease_key(new_v)
    o_num, n_num = _numeric(old_v, pre=True), _numeric(new_v, pre=True)
    o_pre, n_pre = not _numeric(old_v), not _numeric(new_v)
    # GitHub calls new (and old) a pre-release though the names don't say so
    # (2.0.0-1 -> 3.0.0-1): stable versions in between count, the release of
    # new's own version doesn't.
    flagged = bool(new.get("flagged_pre"))
    if flagged:
        n_pre = True
        o_pre = o_pre or bool(old.get("flagged_pre"))  # (GitHub's flag on the installed one, read too)
    # Versions of one shape compare in full; not for pre-releases, whose
    # stable versions in between have another shape.
    shape = s_new[0] if (s_old and s_new and s_old[0] == s_new[0] and s_new[1] and not (o_pk or n_pk)) else ""
    if not shape and not (o_num and n_num):
        return [], tagged
    found: List[Tuple[tuple, str]] = []
    for key in names:
        v = _vnorm(key)
        if key == old_key or (v == new_v and key != new_key):
            continue  # the installed version, or another build of the target's: not the image's
        if key == new_key:
            continue  # the target itself: always, first (below)
        s = tag_shape(v)
        if shape and s and s[0] == shape:
            if s_old[1] < s[1] <= s_new[1]:  # type: ignore[index]
                found.append(((s[1], 1, (0, 0), ()), key))
        elif shape and (tagged or variant_tagged) and not flagged:
            continue  # the target's shape is tagged here: only that shape counts
        elif o_num and n_num and (re.fullmatch(r"\d+(?:\.\d+)*", v) or (
                tagged and s and s_new and s[0] == s_new[0] and _numeric(v))):
            # A bare version, or one shaped like the target (1.0.0-rc1-alpine
            # -> 1.0.0-alpine: the target's own variant, not another channel).
            num = _numeric(v)
            shaped = not re.fullmatch(r"\d+(?:\.\d+)*", v)  # like the target: its packaging counter counts
            if len(num) == 1 < len(n_num):
                continue  # a moving major tag (`7`), not a version
            # An endpoint that is a tag of its own compares in full (1.0 ->
            # 1.0.1 takes 1.0.1; 1.9.9 -> 2.0 leaves 2.0.1 out); an
            # abbreviated one (`8` for the 8.x versions: no tag) by its length.
            lo, o_cmp = _against(num, o_num, old_exact)
            hi, n_cmp = _against(num, n_num, tagged)
            # 1.0.0-rc1 comes before 1.0.0, 2.0.0-rc1 before 2.0.0.
            if shaped and s and s_new and s[1] > s_new[1]:
                continue  # a later build of the target's version (7.0.3-ls331 after -ls330)
            if flagged and shaped and s and s_new and num == n_num:
                # An earlier pre-release build of the target's version (2.0.0-1, -2 for 2.0.0-3).
                lo, o_cmp = _against(num, o_num, old_exact)
                if s[1] < s_new[1] and (lo >= o_cmp if o_pre else lo > o_cmp):
                    found.append(((num, 1, (0, 0), s[1]), key))
                continue
            if (lo >= o_cmp if o_pre else lo > o_cmp) and (hi < n_cmp if n_pre else hi <= n_cmp):
                found.append(((num, 1, (0, 0), s[1] if shaped and s else ()), key))
        elif n_pk:
            pk = _prerelease_key(v)
            # Of the target's version and variant (1.0.0-beta2-alpine for 1.0.0-rc1-alpine).
            # Builds of a parallel channel (dev, nightly, canary: one rank)
            # only of the target's own channel.
            if pk and pk[0] == n_pk[0] and pk[2] == n_pk[2] and pk[1] <= n_pk[1] \
                    and (pk[1][0] != 0 or pk[3] == n_pk[3]) \
                    and not (o_pk and pk[0] == o_pk[0] and pk[1] <= o_pk[1]):
                found.append(((pk[0], 0, pk[1], ()), key))
    found.sort(key=lambda kv: kv[0], reverse=True)
    if tagged:
        found.insert(0, ((), new_key))
    return [names[k] for _, k in found], (names[new_key] if tagged else None)


def _line_of(d: dict) -> str:
    """The version line an endpoint names, or "": an image tag (8, 8-alpine)
    always does; a version label only when it abbreviates with a variant
    (8-alpine, not 8.0.1-alpine or 8-rc1)."""
    v = _vnorm(d.get("version", ""))
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(.*)", v)
    if not m:
        return ""
    if d.get("image_tag"):
        return m.group(1)
    short = re.fullmatch(r"\d{1,3}(?:\.\d{1,3})?", m.group(1))
    return m.group(1) if short and re.fullmatch(r"-[A-Za-z][\w.-]*", m.group(2)) and not _PRERELEASE.match(m.group(2)) else ""


def _moves(short: str, oid: str, newest: Dict[str, Tuple[Tuple[int, ...], str]]) -> bool:
    """Whether tag `short` (7, 7.4) is a moving alias: it points at the
    newest version under it, and that version is a later one than short
    itself (7.4.2 for 7.4). One at short's own release (v2 and v2.0 on one
    commit) is that release, whatever it does later."""
    num, commit = newest.get(short, ((), ""))
    own = tuple(int(x) for x in short.split("."))
    return oid == commit and any(num[len(own):])


def _against(num: Tuple[int, ...], end: Tuple[int, ...], exact: bool) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
    """num and end made comparable: padded with zeros to one length when end
    is a version of its own, else num cut to end's length (end abbreviates)."""
    if not exact:
        return num[:len(end)], end
    n = max(len(num), len(end))
    return num + (0,) * (n - len(num)), end + (0,) * (n - len(end))


def _drop_comments(text: str) -> str:
    """text without its HTML comments (an unfinished one stays), in one
    pass: a regex would scan to the end once per unfinished `<!--`."""
    out, i = [], 0
    while True:
        j = text.find("<!--", i)
        k = text.find("-->", j + 4) if j >= 0 else -1
        if k < 0:
            out.append(text[i:])
            return "".join(out)
        out.append(text[i:j])
        i = k + 3


def plain_notes(text: str) -> str:
    """Release notes (GitHub markdown) as readable plain text: the console
    and CLI show them as text, never as HTML. Drops emphasis markers and
    heading hashes, and writes links as `text (url)`."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _drop_comments(text)
    text = re.sub(r"<br\s*/?>|</(?:summary|p|div|li|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"</?(?:details|summary|b|i|em|strong|p|div|span|sub|sup|kbd|code|h[1-6]|ul|ol|li)\b[^>]*>", "", text, flags=re.I)
    text = re.sub(r"!?\[([^\]\n]*)\]\((\S+?)\)", lambda m: m.group(1) if m.group(1) == m.group(2) or not m.group(1) else f"{m.group(1)} ({m.group(2)})", text)
    text = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"\2", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _release(r: dict) -> dict:
    # r came in cleaned (_GitHubCache), and is cleaned again once made plain
    # text: dropping markup (`<b>`, a comment) can join a URL's parts. Both
    # before the notes are cut to MAX_BODY (stage 4a: a cut through a URL's
    # user information would leave a part no later clean can tell), and
    # the cut piece once more (redact's guard against cut user information).
    body = redact.clean(plain_notes(r.get("body") or ""))
    return {
        "tag": r.get("tag_name", ""),
        "name": r.get("name") or r.get("tag_name", ""),
        "url": r.get("html_url", ""),
        "published": parse_docker_time(r.get("published_at") or "") or None,
        "prerelease": bool(r.get("prerelease")),
        "tag_only": bool(r.get("tag_only")),  # a git tag without a GitHub release
        "unresolved": bool(r.get("unresolved")),  # its release wasn't looked up
        "body": redact.clean(body[:MAX_BODY]) if len(body) > MAX_BODY else body,
        "truncated": len(body) > MAX_BODY,
    }


def _is_sha(value: str) -> bool:
    return 7 <= len(value) <= 64 and all(c in "0123456789abcdef" for c in value.lower())


# -- a source repo's changelog file ------------------------------------------------

_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*))?$")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_LINK_DEF = re.compile(r" {0,3}\[[^\]]+\]:[ \t]*\S+.*")  # [1.2.0]: https://... (Keep a Changelog's footer)
# A version heading's text: `[1.2.0] - 2026-01-01` (Keep a Changelog),
# `[1.2.0](compare URL) (2026-01-01)` (release-please), `v1.2.0 (2026-01-01)`.
_VERSION_TITLE = re.compile(
    r"(\[)?[ \t]*(v?\d+(?:\.\d+)+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?(?:\+[0-9A-Za-z.-]+)?)[ \t]*(?(1)\])"
    r"(?:\(https?://[^()\s]*\))?(?P<rest>(?:[ \t:(\u2013\u2014-].*)?)")
_NOT_RELEASED = re.compile(r"\b(?:unreleased|not released|tba|tbd|upcoming)\b", re.I)
_UNRELEASED_TITLE = re.compile(r"\[?[ \t]*(?:unreleased|not released|tba|tbd|upcoming)\b", re.I)  # `[Unreleased]`
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_COMMENT_START = re.compile(r" {0,3}<!--")  # an HTML comment block: up to the line with -->, as markdown reads it


def changelog_sections(text: str) -> List[dict]:
    """The version sections of a changelog file (markdown), in the file's
    order: {version, date, released, body}. A section runs from its version
    heading to the next version heading, or to another heading above its
    level (or at it, for the file's top version level: `## [Unreleased]`
    ends a `## [1.2.0]` section, `### Bug Fixes` doesn't end release-please's
    `### [1.2.1]` patch section; an `Unreleased` heading ends one at any
    level). Headings in fenced code or HTML comment blocks don't count. A
    version whose heading says it isn't out (`Unreleased`, `TBA`) has
    released False. [] for a file without version headings (a stub)."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # (line, level, version match, a heading that ends any section: `### Unreleased`)
    heads: List[Tuple[int, int, Optional[re.Match], bool]] = []
    fenced = [False] * len(lines)  # in fenced code (the fence lines too)
    fence = ""
    comment = False  # in an HTML comment: commented-out headings don't count
    for i, line in enumerate(lines):
        if fence:
            fenced[i] = True
            f = _FENCE.match(line)
            if f and f.group(1)[0] == fence[0] and len(f.group(1)) >= len(fence) and not line.strip().strip(fence[0]):
                fence = ""
            continue
        if comment:
            comment = "-->" not in line
            continue
        c = _COMMENT_START.match(line)
        if c:
            comment = "-->" not in line[c.end():]
            continue
        f = _FENCE.match(line)
        if f:
            fenced[i] = True
            fence = f.group(1)
            continue
        h = _HEADING.match(line) if len(line) <= 1000 else None  # (a heading that long is no version's)
        if h:
            level = len(h.group(1))
            title = (h.group(2) or "").rstrip(" \t")
            if title.endswith("#") and title.rstrip("#")[-1:] in ("", " ", "\t"):
                title = title.rstrip("#").rstrip(" \t")  # an optional closing sequence (## 1.2.0 ##)
            heads.append((i, level, _VERSION_TITLE.fullmatch(title) if level <= 4 else None,
                          bool(_UNRELEASED_TITLE.match(title))))
    levels = [level for _, level, v, _ in heads if v]
    if not levels:
        return []
    base = min(levels)
    out: List[dict] = []
    for k, (i, level, v, _) in enumerate(heads):
        if not v:
            continue
        end = len(lines)
        for x in range(k + 1, len(heads)):  # (stops at the next version heading: linear overall)
            j, lv, other, ends = heads[x]
            if other or ends or lv < level or lv == level == base:
                end = j
                break
        rest = v.group("rest")
        date = _DATE.search(rest)
        out.append({
            "version": v.group(2),
            "date": date.group(1) if date else "",
            "released": not _NOT_RELEASED.search(rest),
            "body": "\n".join(lines[x] for x in range(i + 1, end)
                              if fenced[x] or not _LINK_DEF.fullmatch(lines[x])).strip(),
        })
    return out if any(s["released"] for s in out) else []


def _order(v: str) -> Optional[tuple]:
    """Where a version sorts: 1.0.0-rc1 < 1.0.0 < 1.0.1 (1.2 = 1.2.0). None
    for one that doesn't compare (a variant: 1.0.0-alpine)."""
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(.*)", v)
    if not m:
        return None

    def pad(n: Tuple[int, ...]) -> Tuple[int, ...]:
        return n + (0,) * (8 - len(n))

    if not m.group(2):
        return pad(tuple(int(x) for x in m.group(1).split("."))), 1, ()
    pk = _prerelease_key(v)
    if pk and not pk[2]:
        return pad(pk[0]), 0, pk[1]
    return None


class _GitHubCache:
    """One check's GitHub answers, shared by images from the same repo. Once
    the API's rate limit is hit, the rest of the check asks no more (each
    request would fail the same way and count against the limit).

    Where GitHub's text comes in (stage 4a): release lists and releases,
    compare answers (commit messages, authors) and changelog files are
    cleaned here (redact.clean_tree), before anything cuts them (a commit
    subject's 200 characters, clip_body, MAX_SECTION, MAX_BODY, the AI
    summary's limits). Tag names aren't: a ref name can't hold a colon, so
    no URL with user information (git check-ref-format)."""

    def __init__(self, gh: GitHub) -> None:
        self.gh = gh
        self._releases: Dict[str, dict] = {}  # repo -> {list, pages, last, error}
        self._tags: Dict[str, object] = {}  # repo -> tag names, or the RegistryError
        self._by_tag: Dict[Tuple[str, str], Optional[dict]] = {}
        self._files: Dict[Tuple[str, str], object] = {}  # (repo, tag) -> changelog_file's answer, or the RegistryError
        self._limited: Optional[RegistryError] = None
        # Workers checking images of the same repo wait for one request.
        self._guard = threading.Lock()
        self._locks: Dict[str, threading.Lock] = {}

    def _call(self, fn, *args):
        if self._limited is not None:
            raise self._limited
        try:
            return fn(*args)
        except RegistryError as exc:
            if "rate limit" in str(exc):
                self._limited = exc
            raise

    def releases(self, repo: str, enough: Optional[Callable[[List[dict]], bool]] = None) -> List[dict]:
        """The repo's releases, newest first (no drafts). Further pages are
        read (up to MAX_RELEASE_PAGES) until enough(releases) says the list
        goes back far enough: nightly builds can fill whole pages."""
        return self.release_list(repo, enough)[0]

    def release_list(self, repo: str, enough: Optional[Callable[[List[dict]], bool]] = None) -> Tuple[List[dict], bool]:
        """releases(), and whether that list is every release: both taken
        together (another worker can read further pages meanwhile)."""
        with self._guard:
            lock = self._locks.setdefault(repo, threading.Lock())
        with lock:
            entry = self._releases.get(repo)
            if entry is None:
                entry = self._releases[repo] = {"list": [], "pages": 0, "last": False, "error": None}
            while entry["error"] is None and not entry["last"] and (
                entry["pages"] == 0 or (entry["pages"] < MAX_RELEASE_PAGES and enough is not None and not enough(entry["list"]))
            ):
                try:
                    page = self._call(self.gh.releases, repo, RELEASES_PER_PAGE, entry["pages"] + 1)
                except RegistryError as exc:
                    entry["error"] = exc
                    break
                entry["pages"] += 1
                entry["last"] = len(page) < RELEASES_PER_PAGE
                entry["list"] = entry["list"] + [redact.clean_tree(r) for r in page if not r.get("draft")]
            got, last, error = entry["list"], entry["last"], entry["error"]
        if error is not None and (not got or (enough is not None and not enough(got))):
            raise error  # a page that was needed couldn't be read
        return got, last

    def tags(self, repo: str) -> "Dict[str, str] | List[str]":
        """Every tag of repo and its commit (git's list, not the API: no
        rate limit)."""
        with self._guard:
            lock = self._locks.setdefault("tags:" + repo, threading.Lock())
        with lock:
            if repo not in self._tags:
                try:
                    self._tags[repo] = self.gh.tags(repo)
                except RegistryError as exc:
                    self._tags[repo] = exc
        got = self._tags[repo]
        if isinstance(got, RegistryError):
            raise got
        return got  # type: ignore[return-value]

    def release(self, repo: str, tag: str) -> Optional[dict]:
        """The release of one tag (None: there is none)."""
        key = (repo, tag)
        with self._guard:
            lock = self._locks.setdefault(f"release:{repo}:{tag}", threading.Lock())
        with lock:  # workers asking for the same tag wait for one request
            if key not in self._by_tag:
                self._by_tag[key] = redact.clean_tree(self._call(self.gh.release, repo, tag))
            return self._by_tag[key]

    def exhausted(self, repo: str) -> bool:
        """Whether every release of repo was read (the last page reached)."""
        entry = self._releases.get(repo) or {}
        return bool(entry.get("last"))

    def changelog_file(self, repo: str, tag: str) -> Optional[Tuple[str, List[dict]]]:
        """The repo's changelog file at tag: (its name, changelog_sections),
        the first of CHANGELOG_FILES with version headings (a stub without
        any counts as absent, as does one too large to read), or None.
        raw.githubusercontent.com, not the API: no rate limit. Raises
        RegistryError when a file couldn't be read (an outage: no claim
        either way)."""
        key = (repo, tag)
        with self._guard:
            lock = self._locks.setdefault(f"file:{repo}:{tag}", threading.Lock())
        with lock:  # images of one repo and version wait for one read
            if key not in self._files:
                try:
                    self._files[key] = self._read_changelog_file(repo, tag)
                except RegistryError as exc:
                    self._files[key] = exc
        got = self._files[key]
        if isinstance(got, RegistryError):
            raise got
        return got  # type: ignore[return-value]

    def _read_changelog_file(self, repo: str, tag: str) -> Optional[Tuple[str, List[dict]]]:
        for name in CHANGELOG_FILES:
            try:
                text = self.gh.raw_file(repo, tag, name)
            except TooLarge:
                continue  # stays so: not an outage to retry
            sections = changelog_sections(redact.clean(text)) if text is not None else []
            if sections:
                return name, sections
        return None

    def compare(self, repo: str, base: str, head: str) -> Optional[dict]:
        return redact.clean_tree(self._call(self.gh.compare, repo, base, head))


MAX_LOOKUPS = 20  # releases looked up by tag, per changelog


def _from_file(gh: _GitHubCache, repo: str, listed: "Dict[str, str] | List[str]", old: dict, new: dict,
               out: dict) -> bool:
    """Fills out's releases from the source repo's own changelog file at the
    new version's tag, when that file lists both versions: its sections
    between the two, in the file's order (newest first; an oldest-first
    file is read backwards), leaving out versions outside the interval (a
    maintenance release of an older line listed in between) and ones not
    out yet. False, with out untouched, when there's no such file, it
    doesn't list both versions, or the new version isn't tagged (the file
    is read at its tag). Asks GitHub's API nothing. Raises RegistryError
    when the file couldn't be read."""
    o, n = _vnorm(_norm(old.get("version", ""))), _vnorm(_norm(new.get("version", "")))
    if not o or not n or o == n:
        return False
    _, target_names = pick_tags(listed, old, new)
    if not target_names:
        return False
    tag = target_names[0]  # (a spelling of the version itself; moving aliases come after)
    found = gh.changelog_file(repo, tag)
    if found is None:
        return False
    name, sections = found
    t = _vnorm(_norm(tag))
    want_old = [o]
    if n != t and n.startswith(t) and o.endswith(n[len(t):]) and len(o) > len(n) - len(t):
        # The image's variant, which the tags don't carry (0.52.0-alpine ->
        # 0.53.0-alpine for v0.53.0): the installed version without it.
        want_old.append(o[:len(o) - (len(n) - len(t))])
    index: Dict[str, int] = {}
    for i, s in enumerate(sections):
        if s["released"]:
            index.setdefault(_vnorm(_norm(s["version"])).lower(), i)
    i_new = index.get(t.lower())
    i_old = next((index[v.lower()] for v in want_old if v.lower() in index), None)
    if i_new is None or i_old is None or i_new == i_old:
        return False
    span = sections[i_new:i_old] if i_new < i_old else sections[i_old + 1:i_new + 1][::-1]
    lo, hi = _order(_vnorm(_norm(sections[i_old]["version"]))), _order(t)
    if lo is None or hi is None or not lo < hi:
        return False  # the interval can't be told (or the installed version is the newer)
    picked: List[dict] = []
    seen = set()
    for s in span:
        v = _vnorm(_norm(s["version"]))
        k = _order(v)
        if not s["released"] or v.lower() in seen:
            continue
        if k is None:
            return False  # a version that doesn't compare (2.0.0-alpine, 1.0.0-next.1): in the interval or not
        if not lo < k <= hi:
            continue
        seen.add(v.lower())
        picked.append(s)
    if not picked or _vnorm(_norm(picked[0]["version"])).lower() != t.lower():
        return False  # the target's own section left out
    url = f"https://github.com/{repo}/blob/{urllib.parse.quote(tag, safe='')}/{urllib.parse.quote(name)}"
    shown = []
    for s in picked[:MAX_RELEASES]:
        # Only so much is shown: the notes are cut before they're made plain
        # text (a whole file in one section can't stall the check).
        body = s["body"]
        cut = len(body) > MAX_SECTION
        entry = _release({
            "tag_name": s["version"],
            "name": s["version"] + (f" ({s['date']})" if s["date"] else ""),
            "html_url": url,
            "published_at": f"{s['date']}T00:00:00Z" if s["date"] else "",
            "body": body[:MAX_SECTION],
            "prerelease": not _numeric(_vnorm(_norm(s["version"]))),
        })
        entry["truncated"] = entry["truncated"] or cut
        shown.append(entry)
    out["releases"] = shown
    out["notes"].append(f"From {name} at {tag}")
    if len(picked) > MAX_RELEASES:
        out["notes"].append(f"{len(picked) - MAX_RELEASES} older version(s) not shown")
    out["changelog_file"] = url
    # The file at a tag doesn't change, and it has the target's section.
    out["complete"] = True
    return True


def _from_tags(gh: _GitHubCache, repo: str, listed: "Dict[str, str] | List[str]", old: dict, new: dict,
               out: dict) -> None:
    """Fills out's releases from the repo's full tag list: the versions in
    between are known exactly, and only their notes are looked up (the
    newest page of releases first, then one request per tag)."""
    if _vnorm(_norm(old.get("version", ""))) == _vnorm(_norm(new.get("version", ""))):
        # Only the build metadata differs (1.0.0+build.1 -> +build.2): the
        # same version, rebuilt; no release in between.
        out["notes"].append("Same version (another build of it): no releases in between")
        out["complete"] = True
        return
    picked, target_names = pick_tags(listed, old, new)
    tagged = target_names is not None
    new_pre = not _numeric(_vnorm(_norm(new.get("version", ""))))  # (+dev.1 is build metadata, not a pre-release)
    failed: Optional[RegistryError] = None
    lookups = 0
    try:
        rels, every = gh.release_list(repo)  # the newest page: most targets are on it
        # (every: that page is all there is, so a tag not on it has no release)
    except RegistryError as exc:
        # The versions in between are known all the same: listed, unresolved.
        rels, every, failed = [], False, exc
    by_tag: Dict[str, Optional[dict]] = {r.get("tag_name") or "": r for r in rels}
    flagged_pre = False
    if target_names and not new_pre and not re.fullmatch(r"\d+(?:\.\d+)*", _vnorm(_norm(target_names[0]))):
        # GitHub may call the target a pre-release though its name doesn't
        # say so (2.0.0-1, 2.0.0-3): then pre-releases in between count too.
        # (Not for a plain version, 3.0.0: the flag is more likely a slip.)
        own_rels = [by_tag[t] for t in target_names if by_tag.get(t)]
        for t in target_names:  # every spelling: each can have its own release
            if every or failed or t in by_tag or lookups >= MAX_LOOKUPS:
                continue
            lookups += 1
            try:
                by_tag[t] = gh.release(repo, t)
            except RegistryError as exc:
                failed = exc
            own_rels = [by_tag[x] for x in target_names if by_tag.get(x)]
        flagged_pre = bool(own_rels) and all(x.get("prerelease") for x in own_rels)
        if flagged_pre:
            # Picked again as a pre-release: the stable versions in between
            # count, the later release of its own version doesn't.
            new_pre = True
            # And the installed one's flag: a stable 2.0.0-1 has 2.0.0 behind it.
            old_v = _vnorm(_norm(old.get("version", "")))
            old_names = [t for t in listed if _vnorm(_norm(t)) == old_v]
            old_rels = [by_tag[t] for t in old_names if by_tag.get(t)]
            for t in old_names:  # until a stable spelling turns up
                if any(not x.get("prerelease") for x in old_rels) or every or failed or t in by_tag \
                        or lookups >= MAX_LOOKUPS:
                    continue
                lookups += 1
                try:
                    by_tag[t] = gh.release(repo, t)
                except RegistryError as exc:
                    failed = exc
                old_rels = [by_tag[x] for x in old_names if by_tag.get(x)]
            old_flagged = bool(old_rels) and all(x.get("prerelease") for x in old_rels)
            picked, target_names = pick_tags(listed, dict(old, flagged_pre=old_flagged), dict(new, flagged_pre=True))
    shown: List[dict] = []
    target: Optional[dict] = None  # new's own entry, wherever it lands
    unresolved = left = 0
    for names in picked:
        if len(shown) >= MAX_RELEASES:
            left += 1
            continue
        # Of its spellings' releases, a stable one first for a stable image
        # (1.1.0 flagged pre-release, v1.1.0 not): the others are looked up
        # while only a pre-release was found.
        def usable(x: Optional[dict]) -> bool:
            return bool(x) and (new_pre or not x.get("prerelease"))  # type: ignore[union-attr]

        found_rels = [by_tag[t] for t in names if by_tag.get(t)]
        # (and of those, one with notes: v1.1.0's can be empty, 1.1.0's not)
        r = next((x for x in found_rels if usable(x) and (x.get("body") or "").strip()),
                 next((x for x in found_rels if usable(x)), found_rels[0] if found_rels else None))
        def noted(x: Optional[dict]) -> bool:
            return usable(x) and bool((x.get("body") or "").strip())  # type: ignore[union-attr]

        looked = every
        if not noted(r) and not every:
            # Each spelling of the version (1.1.0 and v1.1.0 can both be tags).
            looked = True
            for t in names:
                if t in by_tag:
                    continue
                if lookups >= MAX_LOOKUPS or failed:
                    looked = False
                    break
                lookups += 1
                try:
                    by_tag[t] = gh.release(repo, t)
                except RegistryError as exc:
                    # Keep what was found; the rest isn't claimed either way,
                    # and the error makes the next check compile it again.
                    failed = failed or exc
                    looked = False
                    break
                if noted(by_tag[t]) or (usable(by_tag[t]) and not usable(r)) or (by_tag[t] and r is None):
                    r = by_tag[t]
                if noted(r):
                    break
        # A stable image's changes are stable releases' (GitHub's flag
        # counts too), except the target itself: the image is that version.
        own = names is target_names
        if r is not None and r.get("prerelease") and not new_pre and not own:
            if looked:
                continue
            # Only a pre-release spelling found, the others not asked (the
            # lookup limit): no claim either way.
            r = None
        if r is not None and not looked and not noted(r):
            unresolved += 1  # another spelling, not asked, may have the notes: asked again later
        if r is None and not looked:
            # Not asked (the lookup limit): no claim either way.
            unresolved += 1
            r = {"tag_name": names[-1], "unresolved": True,
                 "html_url": f"https://github.com/{repo}/releases/tag/{urllib.parse.quote(names[-1], safe='')}"}
        shown.append(r or {"tag_name": names[-1], "tag_only": True,
                           "html_url": f"https://github.com/{repo}/tree/{urllib.parse.quote(names[-1], safe='')}"})
        if own:
            target = shown[-1]
    if target is not None and flagged_pre:
        # GitHub calls the target a pre-release though its name doesn't say
        # so (2.0.0-1): the release of its version comes after it.
        core = _numeric(_vnorm(_norm(target.get("tag_name", ""))), pre=True)
        shown = [r for r in shown if r is target or _numeric(_vnorm(_norm(r.get("tag_name", ""))), pre=True) != core
                 or not re.fullmatch(r"\d+(?:\.\d+)*", _vnorm(_norm(r.get("tag_name", ""))))]
    out["releases"] = [_release(r) for r in shown]
    if left:
        out["notes"].append(f"{left} older version(s) not shown")
    if unresolved:
        out["notes"].append(f"Release notes of {unresolved} older version(s) weren't looked up"
                            + ("" if failed else f" (at most {MAX_LOOKUPS} per check)"))
    if not picked:
        out["notes"].append(f"No tags of {repo} found between these versions")
    elif not tagged and _numeric(_norm(new.get("version", "")), pre=True) and not any(
            len(_numeric(_norm(t), pre=True)) > len(_numeric(_norm(new.get("version", "")), pre=True)) for t in picked[0]):
        # (An abbreviated version, `8-alpine`, is no tag of its own.)
        out["notes"].append(f"{new.get('version')} isn't tagged in {repo} (yet)")
    # Complete once the new version's tag has its release with notes, and
    # every version in between has its release (tags carry no date, so one
    # without a release may still get it: asked again later) and, when it's
    # recent, its notes.
    recent = time.time() - NOTES_GRACE
    pending = [r for r in shown if r is not target and (
        r.get("tag_only")
        or (not (r.get("body") or "").strip() and (_published_at(r) or 0) > recent))]
    out["complete"] = bool(target) and not unresolved and not pending and not target.get("tag_only") \
        and not target.get("unresolved") and bool((target.get("body") or "").strip())
    if failed is not None:
        raise failed


def _from_releases(gh: _GitHubCache, repo: str, old: dict, new: dict, out: dict) -> None:
    """Fills out's releases from GitHub's release list: for images whose
    versions aren't version numbers (matched by date), or when the tag
    list can't be read."""
    # A release list is newest-first by publication, not by version: a
    # newer version can be listed after any older one (maintenance
    # releases of an older line go up later). So with a version to
    # look for, read every page there is, up to MAX_RELEASE_PAGES.
    versioned = bool(tag_shape(_norm(old.get("version", ""))))
    releases = gh.releases(repo, enough=(lambda rels: False) if versioned else (lambda rels: _reaches(rels, old)))
    picked, how = pick_releases(releases, old, new)
    gap = how in ("tags", "prefix") and not gh.exhausted(repo) and (
        not _settled(releases, old) or not _continuous(picked, old))
    # Complete once the new version's release is there with its notes:
    # notes are often added after a release, so the target's without
    # them, or a recent one's in between, is asked again later (an
    # older release in between without notes keeps none).
    recent = time.time() - NOTES_GRACE
    unnoted = [r for i, r in enumerate(picked) if not (r.get("body") or "").strip()
               and (i == 0 or (_published_at(r) or 0) > recent)]
    # Only a list read to its end shows every release in between: GitHub
    # lists by date, so one published earlier can be on a page not read.
    out["complete"] = how == "same version" or (
        how == "tags" and gh.exhausted(repo) and bool(picked) and not unnoted)
    if gap:
        out["notes"].append(f"Only the newest {MAX_RELEASE_PAGES * RELEASES_PER_PAGE} releases were read; "
                            "some between these versions may be missing")
    out["releases"] = [_release(r) for r in picked[:MAX_RELEASES]]
    if len(picked) > MAX_RELEASES:
        out["notes"].append(f"{len(picked) - MAX_RELEASES} older release(s) not shown")
    if how == "time":
        out["notes"].append("Releases matched by date (the version labels aren't release tags)")
    if how == "partial":
        out["notes"].append(f"{old.get('version') or 'The installed version'} is older than the releases GitHub lists; showing the newest")
    if not picked and old.get("version") != new.get("version"):
        out["notes"].append(f"No GitHub releases of {repo} found between these versions")


def changelog(gh: _GitHubCache, source: str, old: dict, new: dict) -> dict:
    """What changed from the installed image (old) to the new one: version,
    the source repo's changelog file sections or GitHub releases in between,
    and source commits. Never raises; a failure lands in "error"."""
    repo = github_repo(source)
    out: dict = {
        "from": old.get("version", ""), "to": new.get("version", ""),
        "from_revision": old.get("revision", ""), "to_revision": new.get("revision", ""),
        "source": f"https://github.com/{repo}" if repo else source,
        "releases": [], "commits": [], "total_commits": 0, "compare_url": "", "notes": [], "error": "",
        # Complete: nothing more can appear (the new version's release was
        # found, or there's nothing to look up). Otherwise compiled again
        # after a while: release notes often go up after the image.
        "complete": not repo,
        "compiled_at": int(time.time()),
    }
    # Only a real version number vouches for "the same code": a moving label
    # (main, latest) doesn't, and a packaging repo's revision can stay put
    # while its build downloads a newer application.
    same_version = bool(old.get("version")) and old.get("version") == new.get("version") \
        and tag_shape(_norm(old["version"])) is not None
    if same_version:
        out["notes"].append("Same version: a rebuild of the tag (base image or packages)")
    elif not (old.get("version") or new.get("version")) and "digest" in new:
        out["notes"].append("The image has no version labels: the tag was rebuilt (often base-image or security updates)")
    if not repo:
        if not source:
            out["notes"].append(
                "The image doesn't say where its source is; add a `controllerd.source: https://github.com/<owner>/<repo>` "
                "label to the service for release notes"
            )
        return out
    errors = []
    listed: "Dict[str, str] | List[str] | None" = None
    tags_failed = file_failed = False
    if taggable(old, new):
        try:
            listed = gh.tags(repo)
        except NotPublic:
            out["notes"].append(f"The tag list of {repo} isn't public; releases matched from GitHub's release list")
        except RegistryError:
            # An outage: the fallback is compiled again later, never kept for good.
            tags_failed = True
            out["notes"].append(f"The tag list of {repo} couldn't be read; releases matched from GitHub's release list")
    try:
        if listed is not None:
            used = False
            try:
                used = _from_file(gh, repo, listed, old, new, out)
            except RegistryError:
                # An outage: the tag list's changelog meanwhile, compiled
                # again later (the file may well list both versions).
                file_failed = True
                out["notes"].append(f"The changelog file of {repo} couldn't be read; releases matched from the tag list")
            if not used:
                _from_tags(gh, repo, listed, old, new, out)
        else:
            _from_releases(gh, repo, old, new, out)
    except RegistryError as exc:
        errors.append(str(exc))
    if tags_failed or file_failed:
        out["complete"] = False
    a, b = old.get("revision", ""), new.get("revision", "")
    if _is_sha(a) and _is_sha(b) and a != b:
        try:
            cmp = gh.compare(repo, a, b)
            if not cmp:
                # Not (yet) comparable on GitHub (a revision not pushed, a
                # private fork): asked again later, never cached for good.
                out["complete"] = False
                out["notes"].append("GitHub can't compare these source revisions (yet)")
            if cmp:
                commits = cmp.get("commits") or []
                out["total_commits"] = int(cmp.get("total_commits") or len(commits))
                out["compare_url"] = cmp.get("html_url") or f"https://github.com/{repo}/compare/{a}...{b}"
                for c in reversed(commits[-MAX_COMMITS:]):
                    info = c.get("commit") or {}
                    # Cleaned when it came in (_GitHubCache.compare), so the
                    # cuts below cut cleaned text; each cut piece is cleaned
                    # once more (redact's guard against cut user information).
                    message = str(info.get("message") or "")
                    subject = message.splitlines()[0] if message.strip() else ""
                    entry = {
                        "sha": c.get("sha", ""),
                        "subject": redact.clean(subject[:200]) if len(subject) > 200 else subject,
                        "author": ((info.get("author") or {}).get("name") or ""),
                        "url": c.get("html_url", ""),
                    }
                    # The rest of the message, for the AI summary: what a
                    # fix! commit breaks is in its body, not its subject.
                    # "" when it has none (a missing key: not read).
                    entry["body"] = clip_body("\n".join(message.splitlines()[1:]))
                    out["commits"].append(entry)
        except RegistryError as exc:
            errors.append(str(exc))
    out["error"] = "; ".join(errors)
    return out


def _reusable(kept: dict, key: str) -> bool:
    """Whether a changelog from an earlier check still stands."""
    if kept.get("key") != key or kept.get("error"):
        return False
    return bool(kept.get("complete")) or time.time() - (kept.get("compiled_at") or 0) < RECOMPILE_AFTER


def _cl_key(ref: str, old: dict, new: dict, source: str) -> str:
    """Identifies what a changelog was compiled from. The new image's labels
    are part of it: a changelog compiled while they couldn't be read is
    compiled again once they can."""
    # The installed labels too: one image ID (a multi-platform index) can
    # carry other labels for another platform.
    return "|".join([
        CHANGELOG_FORMAT, ref, old.get("id", ""), old.get("version", ""), old.get("revision", ""), str(old.get("created") or ""),
        new.get("digest", "") or new.get("id", ""), new.get("version", ""), new.get("revision", ""),
        str(new.get("created") or ""),  # date matching needs it
        json.dumps(new.get("platform") or {}, sort_keys=True), source,
    ])


def check_images(
    docker: Docker,
    services: Dict[str, dict],
    previous: Optional[List[dict]] = None,
    remote: bool = True,
    cancel: Optional[CancelToken] = None,
    registry: Optional[Registry] = None,
    github: Optional[GitHub] = None,
    self_service: str = "",
    log: Callable[[str], None] = lambda _l: None,
) -> List[dict]:
    """A row per image reference that running services use.

    remote=False asks no registry or GitHub: what the registry said last
    (from previous rows) is compared with what runs now, as after a pull.
    """
    cancel = cancel or CancelToken()
    running = docker.running()
    groups = discover(docker, services, running)
    if not groups:
        return []
    prev = {r.get("ref"): r for r in (previous or [])}
    containers = [c for g in groups.values() for cs in g["containers"].values() for c in cs]
    info = docker.container_info(containers)
    by_container = {c: i["image"] for c, i in info.items()}
    ids = sorted({i for i in by_container.values() if i})
    details = {d["id"]: d for d in docker.image_details(ids)}

    def running_image(container: str) -> dict:
        """What a container runs. With the containerd image store, one image
        ID can hold several platforms and inspect describes the daemon's
        default one: for a container of another platform (emulated), its
        labels and platform aren't known."""
        d = details.get(by_container.get(container, ""), {"id": by_container.get(container, "")})
        platform = (info.get(container) or {}).get("platform") or {}
        if platform and d.get("architecture") and not _same_platform(platform, d):
            d = dict(d, labels={}, created=None, os=platform.get("os", ""), architecture=platform.get("architecture", ""),
                     variant=platform.get("variant", ""), other_platform=True)
        return d
    # What each reference is tagged as locally (a pull moves it before a restart).
    tagged: Dict[str, dict] = {}
    parsed: Dict[str, object] = {}
    for ref in groups:
        try:
            parsed[ref] = parse_ref(ref)
        except RegistryError as exc:
            parsed[ref] = exc
    local = docker.image_details([r for r, p in parsed.items() if isinstance(p, ImageRef) and p.tag])
    for d in local:
        for t in d["repo_tags"]:
            try:
                p = parse_ref(t)
            except RegistryError:
                continue
            for ref, want in parsed.items():
                if isinstance(want, ImageRef) and (p.familiar, p.tag) == (want.familiar, want.tag):
                    tagged[ref] = d

    reg = registry or Registry(cancel)
    gh = _GitHubCache(github or GitHub(cancel=cancel))

    def one(ref: str) -> dict:
        try:
            return check_one(ref)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - one image's failure must not lose the others (or the repos)
            row = {
                "kind": "image", "path": row_path(ref), "name": ref, "ref": ref, "services": groups[ref]["services"],
                "stale_services": [], "state": ERROR, "installed": {}, "remote": None, "newer_tags": [],
                "newer_count": 0, "changelog": None, "tag_changelog": None, "notes": [], "blockers": [],
                "error": f"check failed: {type(exc).__name__}: {exc}", "web_url": "", "source_url": "",
            }
            return row

    def check_one(ref: str) -> dict:
        cancel.check()
        g = groups[ref]
        p = parsed[ref]
        old = prev.get(ref) or {}
        row: dict = {
            "kind": "image", "path": row_path(ref), "name": ref, "ref": ref,
            "repository": "", "tag": "", "pinned": False, "web_url": "", "source_url": "",
            "services": g["services"], "stale_services": [], "state": OK,
            "installed": {}, "local_id": "", "remote": None, "remote_checked_at": old.get("remote_checked_at"),
            "newer_tags": [], "newer_count": 0, "changelog": None, "tag_changelog": None,
            "error": "", "notes": [], "blockers": [],
        }
        if self_service and self_service in g["services"]:
            row["blockers"].append(f"{self_service} is this console; update it by hand")
        held = sorted(x for x in g["pull_policy"] if x in ("never", "build"))
        if held:
            row["blockers"].append(f"pull_policy {'/'.join(held)} in the compose file: controllerd won't pull it")
        joined = joined_by(services, running, g["services"],
                           [(info.get(c) or {}).get("id", "") for cs in g["containers"].values() for c in cs])
        if joined:
            row["blockers"].append(f"{', '.join(joined)} share(s) its network, IPC/PID namespace or volumes: update them together by hand")
        if isinstance(p, Exception):
            row["state"], row["error"] = ERROR, str(p)
            return row
        assert isinstance(p, ImageRef)
        row.update(repository=p.familiar, tag=p.tag, pinned=bool(p.digest), web_url=p.web_url)
        # What runs, per service (replicas of one service may differ).
        per_service: Dict[str, List[dict]] = {s: [running_image(c) for c in cs] for s, cs in g["containers"].items()}
        # A pull can leave the image that still runs dangling, and the
        # containerd store drops a dangling image's digests (and a prune
        # can remove the pulled one): the last check saw this very image
        # with its registry digest, so it still came from the registry.
        seen = old.get("installed") or {}
        if seen.get("digest") and seen.get("id"):
            per_service = {s: [{**d, "repo_digests": [f"{p.familiar}@{seen['digest']}"]}
                               if d.get("id") == seen["id"] and not d.get("repo_digests") else d for d in ds]
                           for s, ds in per_service.items()}
        if any(d.get("other_platform") for ds in per_service.values() for d in ds):
            row["notes"].append("Runs another platform than the daemon's default: its installed version isn't known")
        first = next((d for ds in per_service.values() for d in ds if d.get("id")), None)
        installed = _meta(first)
        installed["digest"] = (_digests(first, p) or [""])[0]
        row["installed"] = installed
        if len({d.get("id") for ds in per_service.values() for d in ds}) > 1:
            row["notes"].append("Its containers run different images")
        local_d = tagged.get(ref)
        row["local_id"] = (local_d or {}).get("id", "")
        known = KNOWN_SOURCES.get(p.familiar)
        source = g["source"] or installed.get("source", "") or (f"https://github.com/{known}" if known else "")

        if not p.digest and not any(d.get("repo_digests") for ds in per_service.values() for d in ds) \
                and not _digests(local_d, p):
            # Neither what runs nor what the tag points at came from a
            # registry. (A pull can leave the image that still runs dangling,
            # and the containerd image store drops a dangling image's
            # digests: that one is just old.)
            row["state"] = LOCAL
            row["notes"].append("The running image has no registry digest (built or loaded on this host)")
            return row
        elsewhere = sorted({
            str(rd).partition("@")[0] for ds in per_service.values() for d in ds
            if not _digests(d, p) for rd in d.get("repo_digests") or []
        })
        if elsewhere:
            # The compose file names another repository than the one the
            # containers were created from: they count as running an old image.
            row["notes"].append(f"Runs an image from {', '.join(elsewhere)}, not {p.familiar}; pull and restart to switch")

        # -- the registry's answer -------------------------------------------------
        remote_digest = p.digest
        newer: List[str] = []
        newer_count: Optional[int] = None  # all of them, when only the first few are kept
        if remote and not p.digest:
            try:
                remote_digest = reg.digest(p)
                row["remote_checked_at"] = int(time.time())
            except NotPublic as exc:
                # Built or loaded here (the containerd image store gives
                # local images digests too), or private: nothing to check.
                row["state"] = NOT_PUBLIC
                row["notes"].append(f"Can't be checked: {exc}")
                return row
            except RegistryError as exc:
                row["state"], row["error"] = ERROR, f"registry check failed: {exc}"
            if not row["error"] and tag_shape(p.tag):
                try:
                    newer = newer_tags(p.tag, reg.tags(p))
                except RegistryError as exc:
                    row["notes"].append(f"Couldn't list newer tags: {exc}")
                    newer = list(old.get("newer_tags") or [])
                    newer_count = old.get("newer_count", len(newer))
        elif not remote:
            if old.get("state") == NOT_PUBLIC and not p.digest:
                row["state"] = NOT_PUBLIC
                row["notes"] += [n for n in old.get("notes") or [] if n.startswith("Can't be checked")]
                return row
            remote_digest = p.digest or (old.get("remote") or {}).get("digest", "")
            newer = list(old.get("newer_tags") or [])
            newer_count = old.get("newer_count", len(newer))
            if old.get("error") and not p.digest:
                row["state"], row["error"] = ERROR, old["error"]
        if p.digest:
            row["notes"].append("Pinned to a digest: it changes only when the compose file does")
        row["newer_tags"] = newer[:MAX_NEWER]
        row["newer_count"] = len(newer) if newer_count is None else newer_count
        if row["error"]:
            return row
        if not remote_digest:
            row["state"] = ERROR
            row["error"] = "never checked against the registry; run a check"
            return row

        # -- compare --------------------------------------------------------------
        stale = [s for s, ds in per_service.items() if any(remote_digest not in _digests(d, p) for d in ds)]
        row["stale_services"] = stale
        new_meta: dict = {"digest": remote_digest}
        if stale:
            # What's installed, for the changelog: what a stale container
            # runs (another service may already run the new image).
            behind = next((d for s in stale for d in per_service[s]
                           if d.get("id") and remote_digest not in _digests(d, p)), None)
            if behind is not None and behind is not first:
                installed = _meta(behind)
                installed["digest"] = (_digests(behind, p) or [""])[0]
                row["installed"] = installed
                source = g["source"] or installed.get("source", "") or (f"https://github.com/{known}" if known else "")
            pulled = local_d is not None and remote_digest in _digests(local_d, p)
            row["state"] = RESTART if pulled else UPDATE
            # The platform the changelog is for: the stale container's.
            target = behind if behind is not None else first
            want_platform = _platform_of(target)
            # The local tag's labels describe the daemon's default platform
            # (containerd store); for containers of another one, ask the
            # registry for theirs instead.
            local_fits = pulled and not (target or {}).get("other_platform") and (
                not want_platform["architecture"] or not (local_d or {}).get("architecture")
                or _same_platform(want_platform, _platform_of(local_d)))
            # The new image's labels: from the local pull, else the registry
            # (once per digest; kept in the row and reused by later checks).
            kept = old.get("remote") or {}
            if local_fits:
                new_meta.update({k: v for k, v in _meta(local_d).items() if k != "id"})
                new_meta["platform"] = want_platform  # as when read from the registry: same changelog key
            elif kept.get("digest") == remote_digest and "version" in kept and kept.get("platform") == want_platform:
                new_meta = dict(kept)  # read for this digest and platform before
            elif remote:
                platform = want_platform
                new_meta["platform"] = want_platform
                try:
                    cfg = reg.config(p, remote_digest, platform)
                    labels = cfg.get("labels") or {}
                    new_meta.update(
                        created=parse_docker_time(cfg.get("created", "")),
                        version=_label(labels, VERSION_LABELS),
                        revision=_label(labels, REVISION_LABELS),
                        source=_label(labels, SOURCE_LABELS),
                    )
                except RegistryError as exc:
                    row["notes"].append(f"Couldn't read the new image's labels: {exc}")
            row["remote"] = new_meta
            source = g["source"] or new_meta.get("source") or source
            key = _cl_key(ref, installed, new_meta, source)
            kept_cl = old.get("changelog") or {}
            if _reusable(kept_cl, key):
                row["changelog"] = kept_cl
            elif remote:
                row["changelog"] = dict(changelog(gh, source, installed, new_meta), key=key)
            elif kept_cl.get("key") == key:
                row["changelog"] = kept_cl  # offline: the last one, failed parts and all
        else:
            row["remote"] = new_meta
            row["state"] = NEWER_TAG if newer else OK
        if newer:
            # Image tags, not version labels: `8` here names the 8.x line.
            want = {"version": newer[0], "image_tag": True}
            have = {"version": p.tag, "image_tag": True}
            key = _cl_key(ref, have, want, source)
            kept_cl = old.get("tag_changelog") or {}
            if (kept_cl.get("key") == key and not remote) or _reusable(kept_cl, key):
                row["tag_changelog"] = kept_cl
            elif remote:
                row["tag_changelog"] = dict(changelog(gh, source, have, want), key=key)
        row["source_url"] = (row["changelog"] or row["tag_changelog"] or {}).get("source") or (
            f"https://github.com/{github_repo(source)}" if github_repo(source) else "")
        return row

    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        rows = list(pool.map(one, sorted(groups)))
    except BaseException:
        cancel.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    cancel.check()
    for r in rows:
        r["label"] = STATE_LABELS.get(r["state"], r["state"])
    rows.sort(key=lambda r: (STATE_ORDER.index(r["state"]), r["ref"].lower()))
    return rows
