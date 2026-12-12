"""Registry images: discovery, states, changelogs, pulls, notices and the console tabs."""

import http.server
import re
import threading
import time

import pytest

from controllerd import images, notify
from controllerd.ops import ActionError, Ops
from controllerd.registry import (
    GitHub, ImageRef, NotPublic, RegistryError, _challenge, _request, github_repo, newer_tags, parse_ref, tag_shape,
)
from controllerd.store import Store

from conftest import FakeDocker

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64


# -- references and tags ---------------------------------------------------------

@pytest.mark.parametrize("ref,registry,repo,tag,familiar", [
    ("postgres:17-alpine", "docker.io", "library/postgres", "17-alpine", "postgres"),
    ("linuxserver/radarr", "docker.io", "linuxserver/radarr", "latest", "linuxserver/radarr"),
    ("ghcr.io/linuxserver/sabnzbd", "ghcr.io", "linuxserver/sabnzbd", "latest", "ghcr.io/linuxserver/sabnzbd"),
    ("localhost:5000/app:1", "localhost:5000", "app", "1", "localhost:5000/app"),
    ("docker.io/library/redis:7", "docker.io", "library/redis", "7", "redis"),
    ("index.docker.io/kong/kong:3.9.5", "docker.io", "kong/kong", "3.9.5", "kong/kong"),
])
def test_parse_ref_normalizes_like_docker(ref, registry, repo, tag, familiar):
    p = parse_ref(ref)
    assert (p.registry, p.repository, p.tag, p.familiar) == (registry, repo, tag, familiar)


def test_parse_ref_digest_and_garbage():
    p = parse_ref("postgres@" + OLD)
    assert (p.tag, p.digest) == ("", OLD)
    for bad in ("", "Upper/Case", "a b"):
        with pytest.raises(RegistryError):
            parse_ref(bad)


def test_newer_tags_keep_the_tag_shape():
    tags = ["v2.197.0", "v2.198.0", "v2.199.0", "v2.199.0-rc1", "2.200.0", "latest", "v2.196.9"]
    assert newer_tags("v2.197.0", tags) == ["v2.199.0", "v2.198.0"]
    assert newer_tags("17-alpine", ["18-alpine", "18", "17.1-alpine", "16-alpine"]) == ["18-alpine"]
    assert newer_tags("latest", tags) == []
    assert tag_shape("2026.10.26-sha-478bd88") is None  # a commit hash has no order


def test_github_repo_from_labels():
    assert github_repo("https://github.com/linuxserver/docker-radarr") == "linuxserver/docker-radarr"
    assert github_repo("git@github.com:o/r.git") == "o/r"
    assert github_repo("https://github.com/o/r/tree/main") == ""  # not a repository URL
    assert github_repo("https://gitlab.com/o/r") == ""


def test_bearer_challenge():
    params = _challenge('Bearer realm="https://auth.docker.io/token",service="registry.docker.io",scope="repository:x:pull"')
    assert params == {"realm": "https://auth.docker.io/token", "service": "registry.docker.io", "scope": "repository:x:pull"}


def test_redirects_drop_the_registry_token():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/blob":
                # Round 20: to another host (a blob store), as registries do;
                # within the same host the token goes along, as in Go's client.
                self.send_response(307)
                self.send_header("Location", f"http://localhost:{self.server.server_port}/cdn")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": 1}')

        def log_message(self, format, *args):  # noqa: A002 - quiet
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        resp = _request(f"http://127.0.0.1:{server.server_port}/blob", headers={"Authorization": "Bearer secret"})
    finally:
        server.shutdown()
    assert resp.status == 200 and resp.body == b'{"ok": 1}'
    assert seen == [("/blob", "Bearer secret"), ("/cdn", None)]


# -- picking releases -------------------------------------------------------------

def rel(tag, published="2026-11-01T00:00:00Z", body="notes", pre=False):
    return {"tag_name": tag, "name": tag, "html_url": f"https://github.com/o/r/releases/tag/{tag}",
            "published_at": published, "body": body, "prerelease": pre}


def test_pick_releases_between_version_tags_skips_other_channels():
    releases = [rel("7.0.3-ls330"), rel("nightly-7.1.1-ls40"), rel("7.0.3-ls329"), rel("develop-7.1-ls2"),
                rel("6.4.4-ls326"), rel("6.4.4-ls325"), rel("6.4.4-ls324")]
    picked, how = images.pick_releases(releases, {"version": "6.4.4-ls325"}, {"version": "7.0.3-ls330"})
    assert how == "tags"
    assert [r["tag_name"] for r in picked] == ["7.0.3-ls330", "7.0.3-ls329", "6.4.4-ls326"]


def test_pick_releases_v_prefix_and_dates():
    releases = [rel("v3.0.0", "2026-11-10T00:00:00Z"), rel("v2.9.0", "2026-11-05T00:00:00Z"), rel("v2.8.0", "2026-10-01T00:00:00Z")]
    picked, _ = images.pick_releases(releases, {"version": "2.8.0"}, {"version": "3.0.0"})
    assert [r["tag_name"] for r in picked] == ["v3.0.0", "v2.9.0"]
    # Labels that aren't release tags: by the images' creation times.
    old_t = time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, 0))
    new_t = time.mktime((2026, 11, 9, 0, 0, 0, 0, 0, 0))
    # Round 4: a moving label (main) on two builds goes by date, not "same version".
    picked, how = images.pick_releases(releases, {"version": "main", "created": old_t}, {"version": "main", "created": new_t})
    assert how == "time" and [r["tag_name"] for r in picked] == ["v2.9.0"]
    picked, how = images.pick_releases(releases, {"version": "2.9.0", "created": old_t}, {"version": "2.9.0", "created": new_t})
    assert how == "same version" and picked == []
    picked, how = images.pick_releases(releases, {"created": old_t}, {"created": new_t})
    assert how == "time" and [r["tag_name"] for r in picked] == ["v2.9.0"]
    picked, how = images.pick_releases(releases, {"version": "v1.0.0"}, {"version": "v3.0.0"})
    assert how == "partial" and [r["tag_name"] for r in picked] == ["v3.0.0", "v2.9.0", "v2.8.0"]


# -- checking ------------------------------------------------------------------------

def details(image_id, repo, digest, version="", revision="", source="", created=1000.0):
    labels = {}
    if version:
        labels["org.opencontainers.image.version"] = version
    if revision:
        labels["org.opencontainers.image.revision"] = revision
    if source:
        labels["org.opencontainers.image.source"] = source
    return {"id": image_id, "repo_tags": [], "repo_digests": [f"{repo}@{digest}"] if digest else [],
            "created": created, "labels": labels, "os": "linux", "architecture": "amd64", "variant": ""}


class ImageDocker(FakeDocker):
    """FakeDocker plus image-only services (service -> image ref) and what they run."""

    def __init__(self, image_services, run, local=None, **kw):
        super().__init__({}, running={s: [f"{s}_c"] for s in image_services}, **kw)
        self.image_services = image_services
        self.run_map = run  # container -> image details
        self.local = local or {}  # ref -> details of what the tag points at locally
        self.pulls, self.ups, self.scales = [], [], []
        self.platforms = {}  # container -> platform of the manifest it runs
        self.joins = {}  # container -> containers it joined when created (live HostConfig)
        self.pull_code = 0
        self.pulled = None  # details of the image a pull lands
        self.stuck = False  # up leaves the containers on their old image
        self.exits = False  # the recreated containers exit right away
        self.lose_replicas = False  # all but one replica exit right away

    def compose_services(self):
        result = super().compose_services()
        for n, ref in self.image_services.items():
            result[n] = {"build": None, "depends_on": [], "image": ref, "pull_policy": "", "source": ""}
        return result

    def container_images(self, containers):
        return {c: self.run_map[c]["id"] for c in containers if c in self.run_map}

    def container_info(self, containers):
        # A container's ID changes when up recreates it (on another image).
        return {c: {"id": f"{abs(hash((c, self.run_map[c]['id']))):x}0000", "image": self.run_map[c]["id"], "platform": self.platforms.get(c, {}),
                    "joins": self.joins.get(c, [])}
                for c in containers if c in self.run_map}

    def image_details(self, names):
        out = [d for d in self.run_map.values() if d["id"] in names]
        for ref in names:
            if ref in self.local:
                d = dict(self.local[ref])
                p = parse_ref(ref)
                d["repo_tags"] = [f"{p.familiar}:{p.tag}"]
                out.append(d)
        return out

    def pull(self, services, log, cancel=None):
        self.pulls.append(list(services))
        if self.pull_code == 0 and self.pulled is not None:
            self.local[self.image_services[services[0]]] = self.pulled
        return self.pull_code

    def up_no_deps(self, services, log, cancel=None, scales=None):
        # As Docker.up_no_deps: its guard's recreation check right before
        # the command (stage 3d), counting the replicas again (at least
        # scales, what Ops passed).
        self.last_scales = self.recreation(["up", "-d", "--no-deps"], services, scales)
        self.ups.append(list(services))
        self.scales.append(dict(scales or {}))
        for s in services:  # compose recreates them on what the tag points at
            new = self.local.get(self.image_services[s])
            if new is not None and not self.stuck:
                self.run_map[f"{s}_c"] = new
            if self.exits:
                self.running_map.pop(s, None)  # started, then exited at once
            elif self.lose_replicas:
                self.running_map[s] = self.running_map[s][:1]  # one replica survives
        return 0


class FakeRegistry:
    def __init__(self, digests, tags=None, configs=None, fail=()):
        self.digests, self.tag_map, self.configs, self.fail = digests, tags or {}, configs or {}, set(fail)
        self.calls = []

    def digest(self, ref: ImageRef):
        self.calls.append(("digest", ref.familiar))
        if ref.familiar in self.fail:
            raise RegistryError("registry-1.docker.io: rate limited")
        return self.digests[ref.familiar]

    def tags(self, ref):
        self.calls.append(("tags", ref.familiar))
        return self.tag_map.get(ref.familiar, [])

    def config(self, ref, digest, platform):
        self.calls.append(("config", ref.familiar))
        return self.configs[digest]


UNREADABLE = "unreadable"  # FakeGitHub(tags=UNREADABLE): the release-list fallback


class FakeGitHub:
    def __init__(self, releases=None, compare=None, tags=None, files=None):
        self.rel, self.cmp = releases or {}, compare
        self.tag_lists = tags or {}  # repo -> tag names (or an exception); default: the releases' tags
        self.files = files or {}  # (repo, tag, path) -> text (or an exception); default: none (404)
        self.calls = 0
        self.tag_calls = 0
        self.file_calls = []

    def raw_file(self, repo, tag, path):
        self.file_calls.append((repo, tag, path))
        got = self.files.get((repo, tag, path))
        if isinstance(got, Exception):
            raise got
        return got

    def tags(self, repo):
        self.tag_calls += 1
        if self.tag_lists == UNREADABLE:
            raise NotPublic("GitHub: no tag list (HTTP 401)")  # private: the fallback for good
        got = self.tag_lists.get(repo)
        if isinstance(got, Exception):
            raise got
        if isinstance(got, dict):
            return dict(got)  # with the commits they point to, as git lists them
        return list(got) if got is not None else [r["tag_name"] for r in self.rel.get(repo, [])]

    def release(self, repo, tag):
        self.calls += 1
        return next((r for r in self.rel.get(repo, []) if r["tag_name"] == tag and not r.get("draft")), None)

    def releases(self, repo, per_page=100, page=1):
        self.calls += 1
        rels = self.rel.get(repo, [])
        return rels[(page - 1) * per_page: page * per_page]

    def compare(self, repo, a, b):
        self.calls += 1
        return self.cmp


def radarr_setup():
    run = {"radarr_c": details("sha256:run", "linuxserver/radarr", OLD, "6.4.4-ls325", "1" * 40,
                               "https://github.com/linuxserver/docker-radarr")}
    docker = ImageDocker({"radarr": "linuxserver/radarr"}, run)
    reg = FakeRegistry(
        {"linuxserver/radarr": NEW},
        configs={NEW: {"created": "2026-12-06T23:04:57Z", "labels": {
            "org.opencontainers.image.version": "7.0.3-ls330",
            "org.opencontainers.image.revision": "2" * 40,
            "org.opencontainers.image.source": "https://github.com/linuxserver/docker-radarr"}}},
    )
    gh = FakeGitHub(
        {"linuxserver/docker-radarr": [rel("7.0.3-ls330", body="<script>alert(1)</script> New: things"), rel("6.4.4-ls325")]},
        {"total_commits": 2, "html_url": "https://github.com/x/compare", "commits": [
            {"sha": "c1" * 20, "html_url": "u1", "commit": {"message": "first\n\nbody", "author": {"name": "bot"}}},
            {"sha": "c2" * 20, "html_url": "u2", "commit": {"message": "second", "author": {"name": "bot"}}}]},
    )
    return docker, reg, gh


def test_new_image_with_changelog():
    docker, reg, gh = radarr_setup()
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert row["state"] == images.UPDATE and row["stale_services"] == ["radarr"]
    assert row["path"] == "image:linuxserver/radarr" and row["label"] == "New image available"
    cl = row["changelog"]
    assert (cl["from"], cl["to"]) == ("6.4.4-ls325", "7.0.3-ls330")
    assert [r["tag"] for r in cl["releases"]] == ["7.0.3-ls330"]
    assert [c["subject"] for c in cl["commits"]] == ["second", "first"]  # newest first
    assert cl["source"] == "https://github.com/linuxserver/docker-radarr"


def test_changelog_and_labels_are_reused_by_later_checks():
    docker, reg, gh = radarr_setup()
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    calls = gh.calls
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert gh.calls == calls and ("config", "linuxserver/radarr") not in reg.calls[reg.calls.index(("digest", "linuxserver/radarr"), 1):]
    assert again["changelog"] == first["changelog"]


def test_up_to_date_newer_tags_and_local_images():
    run = {
        "auth_c": details("sha256:auth", "supabase/gotrue", OLD),
        "kong_c": details("sha256:kong", "kong/kong", OLD),
        "mine_c": details("sha256:mine", "me/app", ""),  # built here: no RepoDigests
    }
    docker = ImageDocker({"auth": "supabase/gotrue:v2.197.0", "kong": "kong/kong:3.9.5", "mine": "me/app:dev"}, run)
    reg = FakeRegistry({"supabase/gotrue": OLD, "kong/kong": OLD},
                       tags={"supabase/gotrue": ["v2.197.0", "v2.198.0", "v2.199.0"], "kong/kong": ["3.9.5"]})
    gh = FakeGitHub({"supabase/auth": [rel("v2.199.0"), rel("v2.198.0"), rel("v2.197.0")]})
    rows = {r["ref"]: r for r in images.check_images(docker, docker.compose_services(), registry=reg, github=gh)}
    auth = rows["supabase/gotrue:v2.197.0"]
    assert auth["state"] == images.NEWER_TAG and auth["newer_tags"] == ["v2.199.0", "v2.198.0"]
    # Known source for an image without labels: release notes up to the newest tag.
    assert [r["tag"] for r in auth["tag_changelog"]["releases"]] == ["v2.199.0", "v2.198.0"]
    assert rows["kong/kong:3.9.5"]["state"] == images.OK
    assert rows["me/app:dev"]["state"] == images.LOCAL
    assert ("digest", "me/app") not in reg.calls  # nothing to ask a registry about


def test_already_pulled_is_restart_needed():
    docker, reg, gh = radarr_setup()
    docker.local = {"linuxserver/radarr": details("sha256:pulled", "linuxserver/radarr", NEW, "7.0.3-ls330", "2" * 40)}
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert row["state"] == images.RESTART
    assert ("config", "linuxserver/radarr") not in reg.calls  # labels read from the local pull
    assert row["changelog"]["to"] == "7.0.3-ls330"


def test_registry_failure_is_an_error_row_and_offline_refresh_keeps_answers():
    docker, reg, gh = radarr_setup()
    reg.fail = {"linuxserver/radarr"}
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert row["state"] == images.ERROR and "rate limited" in row["error"]
    reg.fail = set()
    [ok] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    calls = len(reg.calls)
    # After a pull: no registry requests, the last answer against what runs now.
    docker.run_map["radarr_c"] = details("sha256:new", "linuxserver/radarr", NEW, "7.0.3-ls330")
    [after] = images.check_images(docker, docker.compose_services(), previous=[ok], remote=False, registry=reg, github=gh)
    assert len(reg.calls) == calls
    assert after["state"] == images.OK


def test_console_service_is_blocked():
    run = {"controllerd_c": details("sha256:x", "me/controllerd", OLD)}
    docker = ImageDocker({"controllerd": "me/controllerd:1"}, run)
    reg = FakeRegistry({"me/controllerd": NEW}, configs={NEW: {"created": "", "labels": {}}})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub(), self_service="controllerd")
    assert row["blockers"]


# -- pulling -------------------------------------------------------------------------

def test_pull_images_pulls_and_recreates_only_its_services(settings):
    run = {"a_c": details("sha256:m", "mariadb", OLD), "b_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"a": "mariadb:10.11", "b": "mariadb:10.11"}, run)
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    assert ops.pull_images("mariadb:10.11") is True
    assert docker.pulls == [["a", "b"]] and docker.ups == [["a", "b"]]
    with pytest.raises(ActionError):
        ops.pull_images("redis:7")
    docker.pull_code = 1
    assert ops.pull_images("mariadb:10.11") is False
    assert len(docker.ups) == 1  # nothing restarted after a failed pull


def test_pull_images_refuses_the_console(settings):
    run = {"controllerd_c": details("sha256:x", "me/controllerd", OLD)}
    docker = ImageDocker({"controllerd": "me/controllerd:1"}, run)
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("me/controllerd:1")
    assert docker.pulls == []


# -- notices ---------------------------------------------------------------------------

def image_row(state, digest=NEW, **kw):
    row = {"kind": "image", "ref": "mariadb:10.11", "name": "mariadb:10.11", "path": "image:mariadb:10.11",
           "state": state, "remote": {"digest": digest}, "services": ["db"], "stale_services": ["db"],
           "error": "", "blockers": [], "changelog": {"from": "10.11.19", "to": "10.11.20", "releases": []}}
    row.update(kw)
    return row


def test_image_updates_are_announced_once_per_digest(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []
    snap = {"repos": [], "images": [image_row(images.UPDATE)]}
    assert notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t)) == 1
    assert notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t)) == 0
    assert "`mariadb:10.11`: new image 10.11.19 -> 10.11.20 (db)" in sent[0]
    snap = {"repos": [], "images": [image_row(images.UPDATE, digest="sha256:" + "c" * 64)]}
    assert notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t)) == 1


def test_newer_tags_are_not_announced():
    items, _ = notify.pending({"repos": [], "images": [image_row(images.NEWER_TAG)]}, {})
    assert items == []


# -- console ---------------------------------------------------------------------------

def test_console_tabs_and_image_rows(client_factory):
    client, docker, settings = client_factory()
    store = Store(settings.data_dir)
    row = image_row(images.UPDATE, label="New image available", installed={"version": "10.11.19"}, newer_tags=["11.4"],
                    newer_count=1, tag_changelog=None, web_url="", source_url="", notes=[], services=["db"])
    row["changelog"].update(releases=[{"tag": "10.11.20", "name": "10.11.20", "url": "", "published": None,
                                       "prerelease": False, "body": "<script>alert(1)</script>", "truncated": False}],
                            commits=[], total_commits=0, notes=[], error="")
    store.save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images": [row], "images_error": ""})
    page = client.get("/").text
    for tab in ('data-tab="all"', 'data-tab="source"', 'data-tab="image"'):
        assert tab in page
    repos = client.get("/partials/repos").text
    assert 'data-kind="image"' in repos and "10.11.19" in repos and "10.11.20" in repos
    assert "<script>alert(1)</script>" not in repos and "&lt;script&gt;" in repos  # notes are text, never HTML
    assert 'data-image="mariadb:10.11"' in repos
    assert "Images" in client.get("/partials/tabs").text


def test_image_pull_api(client_factory):
    client, docker, settings = client_factory(images_={"db": "mariadb:10.11"})
    from test_web import page_csrf, wait_job

    store = Store(settings.data_dir)
    store.save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [],
                         "images": [image_row(images.UPDATE)], "images_error": ""})
    token = page_csrf(client)
    assert client.post("/api/image/pull", json={"ref": "redis:7"}, headers={"X-CSRF-Token": token}).status_code == 404
    assert client.post("/api/image/pull", json={"ref": "mariadb:10.11"}).status_code == 403  # CSRF
    r = client.post("/api/image/pull", json={"ref": "mariadb:10.11"}, headers={"X-CSRF-Token": token})
    assert r.status_code == 202
    job = wait_job(client, r.json()["job"]["id"])
    assert job["status"] == "succeeded", client.get(f"/api/jobs/{job['id']}/log").text
    assert docker.pulls == [["db"]] and docker.ups == [["db"]]


@pytest.fixture
def client_factory(settings):
    from fastapi.testclient import TestClient

    from controllerd.auth import Users
    from controllerd.web import create_app

    from test_web import PASSWORD, login

    made = []

    def make(images_=None):
        run = {f"{s}_c": details(f"sha256:{s}", parse_ref(ref).familiar, OLD) for s, ref in (images_ or {}).items()}
        docker = ImageDocker(images_ or {}, run)
        # Never a registry: the refresh after a pull asks none (remote=False).
        Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
        app = create_app(settings, ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log, docker=docker,
                                                                cancel=ctx.cancel), start_scheduler=False)
        client = TestClient(app, base_url="http://testserver")
        client.__enter__()
        made.append(client)
        login(client)
        return client, docker, settings

    yield make
    for c in made:
        c.__exit__(None, None, None)


def test_pick_releases_ignores_image_variant_suffix():
    releases = [rel("v0.63.0"), rel("v0.62.0"), rel("v0.53.0")]
    picked, how = images.pick_releases(releases, {"version": "0.53.0-alpine"}, {"version": "0.63.0-alpine"})
    assert how == "tags" and [r["tag_name"] for r in picked] == ["v0.63.0", "v0.62.0"]


def test_github_rate_limit_stops_asking_for_the_rest_of_the_check():
    class Limited(FakeGitHub):
        def releases(self, repo, per_page=100, page=1):
            self.calls += 1
            raise RegistryError("GitHub API rate limit reached (set CONTROLLERD_GITHUB_TOKEN)")

    gh = images._GitHubCache(Limited())
    first = images.changelog(gh, "https://github.com/o/a", {"version": "1"}, {"version": "2"})
    second = images.changelog(gh, "https://github.com/o/b", {"version": "1", "revision": "a" * 40},
                              {"version": "2", "revision": "b" * 40})
    assert "rate limit" in first["error"] and "rate limit" in second["error"]
    assert gh.gh.calls == 1


def test_release_notes_become_plain_text():
    md = "## Changes:\r\n\r\n**CI Report:**\r\n* [af772b](https://github.com/R/R/commit/af772b) New: thing\r\n<!-- hidden -->\r\n\r\n\r\n\r\nend"
    assert images.plain_notes(md) == "Changes:\n\nCI Report:\n* af772b (https://github.com/R/R/commit/af772b) New: thing\n\nend"


def test_release_notes_drop_simple_html():
    assert images.plain_notes("<details><summary><b>See More</b></summary>a<br>b</details>") == "See More\na\nb"


def test_check_and_refresh_through_ops(settings, monkeypatch):
    docker, reg, gh = radarr_setup()
    monkeypatch.setattr(images, "Registry", lambda cancel=None: reg)
    import controllerd.registry

    monkeypatch.setattr(controllerd.registry, "GitHub", lambda token="", cancel=None: gh)
    store = Store(settings.data_dir)
    lines = []
    ops = Ops(settings, store, lines.append, docker=docker)
    snap = ops.check(fetch=True)
    [row] = snap["images"]
    assert row["state"] == images.UPDATE and store.snapshot()["images"][0]["state"] == images.UPDATE
    assert any("linuxserver/radarr: New image available (6.4.4-ls325 -> 7.0.3-ls330)" in l for l in lines)
    # The pull lands; the refresh asks no registry and shows it current.
    docker.run_map["radarr_c"] = details("sha256:new", "linuxserver/radarr", NEW, "7.0.3-ls330")
    calls = len(reg.calls)
    assert ops.pull_images("linuxserver/radarr") is True
    ops.refresh_images()
    assert len(reg.calls) == calls
    assert store.snapshot()["images"][0]["state"] == images.OK
    settings.check_images = False
    assert ops.check(fetch=True)["images"] == []


def test_a_stalled_registry_answer_is_given_up_on_cancel():
    import socket

    from controllerd.procs import Cancelled, CancelToken

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)  # accepts the connection, never answers
    cancel = CancelToken()
    threading.Timer(0.5, cancel.cancel).start()
    started = time.monotonic()
    try:
        with pytest.raises(Cancelled):
            _request(f"http://127.0.0.1:{srv.getsockname()[1]}/v2/", "HEAD", cancel=cancel)
    finally:
        srv.close()
    assert time.monotonic() - started < 3



# -- review round 1 ----------------------------------------------------------------------

def test_pull_forces_the_pull_policy(monkeypatch):
    from pathlib import Path

    from controllerd import dockerctl

    seen = []
    monkeypatch.setattr(dockerctl.procs, "stream", lambda cmd, log, cwd=None, cancel=None, env=None, on_start=None: seen.append(cmd) or 0)
    dockerctl.Docker(Path("/tmp")).pull(["db"], print)
    assert seen[0][-5:] == ["pull", "--policy", "always", "--", "db"]


def test_pull_refuses_pull_policy_never_and_reports_a_restart_that_kept_the_old_image(settings):
    run = {"a_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"a": "mariadb:10.11"}, run)
    original = docker.compose_services

    def never():
        cfg = original()
        cfg["a"]["pull_policy"] = "never"
        return cfg

    docker.compose_services = never
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("mariadb:10.11")
    assert docker.pulls == []
    docker.compose_services = original
    docker.pulled = details("sha256:n", "mariadb", NEW)
    docker.stuck = True
    assert ops.pull_images("mariadb:10.11") is False


def test_truncated_answer_is_a_registry_error_and_one_bad_image_spares_the_rest():
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"10\r\nonly a few")  # then hang up mid-chunk
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(RegistryError):
            _request(f"http://127.0.0.1:{server.server_port}/x")
    finally:
        server.shutdown()

    run = {"a_c": details("sha256:a", "me/a", OLD), "b_c": details("sha256:b", "me/b", OLD)}
    docker = ImageDocker({"a": "me/a:1", "b": "me/b:1"}, run)

    class Odd(FakeRegistry):
        def digest(self, ref):
            if ref.familiar == "me/a":
                raise ValueError("unexpected answer")
            return super().digest(ref)

    rows = {r["ref"]: r for r in images.check_images(docker, docker.compose_services(), registry=Odd({"me/b": OLD}),
                                                     github=FakeGitHub())}
    assert rows["me/a:1"]["state"] == images.ERROR and "unexpected answer" in rows["me/a:1"]["error"]
    assert rows["me/b:1"]["state"] == images.OK


def test_image_from_another_repository_is_an_update_not_local():
    run = {"radarr_c": details("sha256:run", "linuxserver/radarr", OLD)}
    docker = ImageDocker({"radarr": "lscr.io/linuxserver/radarr:latest"}, run)
    reg = FakeRegistry({"lscr.io/linuxserver/radarr": NEW}, configs={NEW: {"created": "", "labels": {}}})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["state"] == images.UPDATE and row["stale_services"] == ["radarr"]
    assert any("linuxserver/radarr" in n for n in row["notes"])


def test_a_pull_that_lands_a_newer_digest_than_the_check_saw_shows_current(settings):
    newest = "sha256:" + "c" * 64
    docker, reg, gh = radarr_setup()
    store = Store(settings.data_dir)
    ops = Ops(settings, store, print, docker=docker)
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    store.save_snapshot({"repos": [], "skipped": [], "images": [row], "images_error": ""})
    docker.pulled = details("sha256:newest", "linuxserver/radarr", newest, "7.0.4-ls331")
    assert ops.pull_images("linuxserver/radarr") is True
    calls = len(reg.calls), gh.calls
    ops.refresh_images()
    [after] = store.snapshot()["images"]
    assert after["state"] == images.OK and after["remote"]["digest"] == newest
    assert (len(reg.calls), gh.calls) == calls


def test_offline_refresh_never_asks_github():
    docker, reg, gh = radarr_setup()
    docker.local = {"linuxserver/radarr": details("sha256:pulled", "linuxserver/radarr", NEW, "7.0.3-ls330", "2" * 40)}
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    row["changelog"]["error"] = "GitHub: HTTP 502"
    calls = gh.calls
    [again] = images.check_images(docker, docker.compose_services(), previous=[row], remote=False, registry=reg, github=gh)
    assert gh.calls == calls and again["state"] == images.RESTART


def test_changelog_is_compiled_again_once_the_new_labels_can_be_read():
    docker, reg, gh = radarr_setup()
    good = reg.configs[NEW]

    class Flaky(FakeRegistry):
        def config(self, ref, digest, platform):
            raise RegistryError("ghcr.io: HTTP 503 for manifests")

    flaky = Flaky(reg.digests)
    [first] = images.check_images(docker, docker.compose_services(), registry=flaky, github=gh)
    assert first["changelog"]["to"] == ""
    reg.configs[NEW] = good
    [second] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert second["changelog"]["to"] == "7.0.3-ls330"


def test_interleaved_release_branches_pick_by_version():
    releases = [rel("v3.1.0"), rel("v2.2.1"), rel("v3.0.0"), rel("v2.2.0")]
    picked, how = images.pick_releases(releases, {"version": "2.2.0"}, {"version": "2.2.1"})
    assert [r["tag_name"] for r in picked] == ["v2.2.1"] and how == "tags"


def test_workers_share_one_releases_request_per_repo():
    started = threading.Event()

    class Slow(FakeGitHub):
        def releases(self, repo, per_page=100, page=1):
            self.calls += 1
            started.set()
            time.sleep(0.3)
            return []

    cache = images._GitHubCache(Slow())
    workers = [threading.Thread(target=cache.releases, args=("o/r",)) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert cache.gh.calls == 1


def test_a_trickling_server_is_cut_off_when_the_request_is_given_up():
    import socket

    from controllerd.procs import Cancelled, CancelToken

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def trickle():
        conn, _ = srv.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\n")
        while not stop.is_set():  # a header byte every half second, never finishing
            try:
                conn.sendall(b"X")
            except OSError:
                break
            time.sleep(0.5)
        conn.close()

    threading.Thread(target=trickle, daemon=True).start()
    cancel = CancelToken()
    threading.Timer(1.0, cancel.cancel).start()
    try:
        with pytest.raises(Cancelled):
            _request(f"http://127.0.0.1:{srv.getsockname()[1]}/v2/", "HEAD", cancel=cancel)
        deadline = time.monotonic() + 3
        while any(t.name == "registry-request" for t in threading.enumerate()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not any(t.name == "registry-request" for t in threading.enumerate())
    finally:
        stop.set()
        srv.close()



# -- review round 2 ----------------------------------------------------------------------

def test_restart_whose_container_exits_is_a_failure(settings):
    run = {"a_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"a": "mariadb:10.11"}, run)
    docker.exits = True
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    assert ops.pull_images("mariadb:10.11") is False
    docker.running_map["a"] = ["a_c"]  # back up, then the same with a pulled image
    docker.pulled = details("sha256:n", "mariadb", NEW)
    assert ops.pull_images("mariadb:10.11") is False


def test_restart_uses_exactly_the_pulled_image(monkeypatch):
    from pathlib import Path

    from controllerd import dockerctl

    seen = []
    monkeypatch.setattr(dockerctl.procs, "stream", lambda cmd, log, cwd=None, cancel=None, env=None, on_start=None: seen.append(cmd) or 0)
    dockerctl.Docker(Path("/tmp")).up_no_deps(["db"], print)
    # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
    assert seen[0][-8:] == ["up", "-d", "--no-deps", "--pull", "never", "--remove-orphans=false", "--", "db"]


def test_changelog_starts_from_what_the_stale_service_runs():
    run = {
        "a_c": details("sha256:new", "me/app", NEW, "2.0.0", "2" * 40),  # already on the new image
        "b_c": details("sha256:old", "me/app", OLD, "1.0.0", "1" * 40),
    }
    docker = ImageDocker({"a": "me/app:latest", "b": "me/app:latest"}, run)
    reg = FakeRegistry({"me/app": NEW}, configs={NEW: {"created": "", "labels": {
        "org.opencontainers.image.version": "2.0.0", "org.opencontainers.image.revision": "2" * 40}}})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["stale_services"] == ["b"]
    assert (row["changelog"]["from"], row["changelog"]["to"]) == ("1.0.0", "2.0.0")


def test_prerelease_suffixes_stay_part_of_the_version():
    releases = [rel("v1.1.0"), rel("v1.0.0"), rel("v1.0.0-rc1")]
    picked, _ = images.pick_releases(releases, {"version": "1.0.0-rc1"}, {"version": "1.1.0-alpine"})
    # Round 11: by number, an rc comes before its release: 1.0.0 is in between
    # (stripping -rc1 would have shown 1.1.0 alone).
    assert [r["tag_name"] for r in picked] == ["v1.1.0", "v1.0.0"]
    picked, _ = images.pick_releases([rel("v2.0.0"), rel("v1.0.0")], {"version": "1.0.0-rc1"}, {"version": "2.0.0-rc1"})
    assert [r["tag_name"] for r in picked] == ["v1.0.0"]  # never the stable 2.0.0 for an rc image


def test_a_trickling_body_after_connection_close_is_cut_off():
    import socket

    from controllerd.procs import Cancelled, CancelToken

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def trickle():
        conn, _ = srv.accept()
        conn.recv(4096)
        conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 1000\r\n\r\n")
        while not stop.is_set():
            try:
                conn.sendall(b"x")
            except OSError:
                break
            time.sleep(0.5)
        conn.close()

    threading.Thread(target=trickle, daemon=True).start()
    cancel = CancelToken()
    threading.Timer(1.0, cancel.cancel).start()
    try:
        with pytest.raises(Cancelled):
            _request(f"http://127.0.0.1:{srv.getsockname()[1]}/blob", cancel=cancel)
        deadline = time.monotonic() + 3
        while any(t.name == "registry-request" for t in threading.enumerate()) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not any(t.name == "registry-request" for t in threading.enumerate())
    finally:
        stop.set()
        srv.close()



# -- review round 3 ----------------------------------------------------------------------

def test_a_dangling_running_image_without_digests_is_not_local():
    # containerd image store: the image a container still runs lost its
    # RepoDigests when a pull moved the tag on.
    run = {"db_c": {**details("sha256:old", "mariadb", OLD), "repo_digests": []}}
    docker = ImageDocker({"db": "mariadb:10.11"}, run, local={"mariadb:10.11": details("sha256:new", "mariadb", NEW)})
    reg = FakeRegistry({"mariadb": NEW})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["state"] == images.RESTART


def test_token_goes_to_the_registry_an_alias_redirects_to(monkeypatch):
    import controllerd.registry as registry

    # The real request code, against loopback servers (plain HTTP).
    monkeypatch.setattr(registry, "_request", lambda url, *a, **kw: _request(url.replace("https://", "http://", 1), *a, **kw))
    seen = []
    dest_port = []

    class Dest(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            seen.append(("dest", self.path, self.headers.get("Authorization")))
            if self.path.startswith("/token"):
                body = b'{"token": "t0k"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.headers.get("Authorization") != "Bearer t0k":
                self.send_response(401)
                self.send_header("WWW-Authenticate", f'Bearer realm="http://127.0.0.1:{dest_port[0]}/token",service="dest"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Docker-Content-Digest", NEW)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD = _answer

        def log_message(self, format, *args):  # noqa: A002
            pass

    class Alias(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            seen.append(("alias", self.path, self.headers.get("Authorization")))
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{dest_port[0]}{self.path}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD = _answer

        def log_message(self, format, *args):  # noqa: A002
            pass

    dest = http.server.HTTPServer(("127.0.0.1", 0), Dest)
    alias = http.server.HTTPServer(("127.0.0.1", 0), Alias)
    dest_port.append(dest.server_port)
    for s in (dest, alias):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        reg = registry.Registry()
        ref = parse_ref(f"127.0.0.1:{alias.server_port}/me/app:1")
        assert reg.digest(ref) == NEW
        assert reg.digest(ref) == NEW  # and again, straight to the registry with the token
    finally:
        dest.shutdown()
        alias.shutdown()
    assert all(auth is None for who, _, auth in seen if who == "alias")
    assert [who for who, *_ in seen].count("alias") == 1


def test_a_restart_that_loses_replicas_fails(settings):
    run = {"web_c": details("sha256:w", "nginx", OLD), "web_c2": details("sha256:w", "nginx", OLD)}
    docker = ImageDocker({"web": "nginx:1"}, run)
    docker.running_map["web"] = ["web_c", "web_c2"]
    docker.lose_replicas = True
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    assert ops.pull_images("nginx:1") is False


def test_confirmation_names_every_service_the_pull_restarts(client_factory):
    client, docker, settings = client_factory()
    row = image_row(images.UPDATE, services=["a", "b"], stale_services=["b"], label="New image available")
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images": [row],
                                            "images_error": ""})
    repos = client.get("/partials/repos").text
    assert "restart a, b (behind: b)?" in repos


def test_release_notes_published_after_the_image_show_up_later():
    docker, reg, gh = radarr_setup()
    later = gh.rel["linuxserver/docker-radarr"]
    gh.rel["linuxserver/docker-radarr"] = []  # the image is out, its release notes aren't yet
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert first["changelog"]["releases"] == []
    gh.rel["linuxserver/docker-radarr"] = later
    [soon] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert soon["changelog"]["releases"] == []  # not asked again right away
    first["changelog"]["compiled_at"] = first["changelog"].get("compiled_at", time.time()) - 7 * 3600
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert [r["tag"] for r in again["changelog"]["releases"]] == ["7.0.3-ls330"]
    assert again["changelog"].get("complete")



# -- review round 4 ----------------------------------------------------------------------

def test_an_image_the_registry_doesnt_have_is_not_an_error_or_an_update():
    import controllerd.registry as registry

    NotPublic = getattr(registry, "NotPublic", RegistryError)  # noqa: N806 - what the registry client raises
    # containerd image store: a locally built tag gets RepoDigests too.
    run = {"app_c": details("sha256:mine", "me/local", OLD)}
    docker = ImageDocker({"app": "me/local:dev"}, run)

    class Missing(FakeRegistry):
        def digest(self, ref):
            raise NotPublic("me/local:dev is not in the registry")

    [row] = images.check_images(docker, docker.compose_services(), registry=Missing({}), github=FakeGitHub())
    assert row["state"] not in (images.ERROR, images.UPDATE) and not row["error"]
    assert row["state"] == images.NOT_PUBLIC
    [again] = images.check_images(docker, docker.compose_services(), previous=[row], remote=False,
                                  registry=Missing({}), github=FakeGitHub())
    assert again["state"] == images.NOT_PUBLIC


def test_pull_policy_never_blocks_the_button(client_factory):
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": "mariadb:10.11"}, run)
    original = docker.compose_services

    def never():
        cfg = original()
        cfg["db"]["pull_policy"] = "never"
        return cfg

    [row] = images.check_images(docker, never(), registry=FakeRegistry({"mariadb": NEW},
                                configs={NEW: {"created": "", "labels": {}}}), github=FakeGitHub())
    assert row["state"] == images.UPDATE and row["blockers"]
    client, _, settings = client_factory()
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [],
                                            "images": [dict(row, label="New image available")], "images_error": ""})
    assert re.search(r'data-image="mariadb:10.11" disabled', client.get("/partials/repos").text)


def test_release_notes_added_later_to_an_empty_release_show_up():
    docker, reg, gh = radarr_setup()
    full = gh.rel["linuxserver/docker-radarr"]
    gh.rel["linuxserver/docker-radarr"] = [dict(full[0], body=""), full[1]]
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    gh.rel["linuxserver/docker-radarr"] = full
    first["changelog"]["compiled_at"] = first["changelog"].get("compiled_at", time.time()) - 7 * 3600
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert "New: things" in again["changelog"]["releases"][0]["body"]


def test_unchanged_packaging_revision_doesnt_claim_no_code_changes():
    gh = images._GitHubCache(FakeGitHub())
    cl = images.changelog(gh, "", {"version": "6.4.4-ls325", "revision": "a" * 40},
                          {"version": "7.0.3-ls330", "revision": "a" * 40, "digest": NEW})
    assert not any("no code changes" in n or "Same" in n for n in cl["notes"])


def test_releases_are_read_past_a_page_of_nightlies():
    stable = [rel("v2.0.0"), rel("v1.0.0")]
    nightlies = [rel(f"nightly-{i}") for i in range(150)]
    gh = FakeGitHub({"o/r": nightlies + stable})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0"}, {"version": "2.0.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0"]
    assert gh.calls == 2



# -- review round 5 ----------------------------------------------------------------------

def test_restart_keeps_the_replica_count(settings, monkeypatch):
    from pathlib import Path

    from controllerd import dockerctl

    run = {"web_c": details("sha256:w", "nginx", OLD), "web_c2": details("sha256:w", "nginx", OLD),
           "web_c3": details("sha256:w", "nginx", OLD)}
    docker = ImageDocker({"web": "nginx:1"}, run)
    docker.running_map["web"] = ["web_c", "web_c2", "web_c3"]
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    assert ops.pull_images("nginx:1") is True
    assert docker.scales == [{"web": 3}]
    seen = []
    monkeypatch.setattr(dockerctl.procs, "stream", lambda cmd, log, cwd=None, cancel=None, env=None, on_start=None: seen.append(cmd) or 0)
    dockerctl.Docker(Path("/tmp")).up_no_deps(["web"], print, scales={"web": 3})
    # --remove-orphans=false: review round 3, controllerd never lets Compose remove orphans.
    assert seen[0][-5:] == ["--scale", "web=3", "--remove-orphans=false", "--", "web"]


def test_a_service_sharing_the_namespace_blocks_the_pull(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD), "app_c": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    original = docker.compose_services

    def shared():
        cfg = original()
        cfg["app"]["shares"] = ["vpn"]
        return cfg

    docker.compose_services = shared
    # app's container shares vpn's namespace, as Compose created it for
    # service:vpn. (Stage 3d review round 8: the pull refuses from that live
    # join; the compose-file-only rule for namespaces is gone, a container
    # created without the join isn't cut off by recreating vpn.)
    docker.host_config = {"app_c": {"NetworkMode": "container:" + docker.container_info(["vpn_c"])["vpn_c"]["id"]}}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError, match=r"app_c \(project stack, service app\) joins the network namespace of vpn_c"):
        ops.pull_images("qmcgaw/gluetun:latest")
    assert docker.pulls == []
    reg = FakeRegistry({"qmcgaw/gluetun": NEW, "me/app": OLD}, configs={NEW: {"created": "", "labels": {}}})
    rows = {r["ref"]: r for r in images.check_images(docker, shared(), registry=reg, github=FakeGitHub())}
    assert rows["qmcgaw/gluetun:latest"]["blockers"]
    from controllerd.dockerctl import _shared_with

    # Round 6: containers joined by name count too.
    assert _shared_with({"network_mode": "service:vpn", "volumes_from": ["data:ro", "container:x"]}) == [
        "container:x", "data", "vpn"]


def test_denied_with_an_anonymous_token_is_not_public_but_a_token_outage_is_an_error(monkeypatch):
    import controllerd.registry as registry

    NotPublic = getattr(registry, "NotPublic", None)  # noqa: N806
    answers = {}

    def fake(url, method="GET", headers=None, cancel=None, max_body=0):
        if "/token" in url:
            status = answers["token"]
            return registry._Response(status, {}, b'{"token": "anon"}' if status == 200 else b"", url)
        return registry._Response(401, {"www-authenticate": 'Bearer realm="https://auth.example/token",service="r"'}, b"", url)

    monkeypatch.setattr(registry, "_request", fake)
    ref = parse_ref("me/private:1")
    answers["token"] = 200  # anonymous token, no rights on the repository
    with pytest.raises(RegistryError) as denied:
        registry.Registry().digest(ref)
    assert NotPublic is not None and isinstance(denied.value, NotPublic)
    answers["token"] = 503  # the token service is down: a real error
    with pytest.raises(RegistryError) as down:
        registry.Registry().digest(ref)
    assert not isinstance(down.value, NotPublic)


def test_a_recently_rebuilt_old_version_still_reads_past_nightlies():
    stable = [rel("v2.0.0", "2026-01-01T00:00:00Z"), rel("v1.0.0", "2025-06-01T00:00:00Z")]
    nightlies = [rel(f"nightly-{i}", "2025-01-01T00:00:00Z") for i in range(150)]  # older than the rebuild
    gh = FakeGitHub({"o/r": nightlies + stable})
    rebuilt = time.mktime((2026, 6, 1, 0, 0, 0, 0, 0, 0))
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0", "created": rebuilt},
                          {"version": "2.0.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0"]


def test_disabled_image_checks_say_so(client_factory):
    client, docker, settings = client_factory()
    settings.check_images = False
    from controllerd import engine

    rows, error = engine.check_images(settings, docker, Store(settings.data_dir))
    assert rows == [] and "CONTROLLERD_CHECK_IMAGES" in error
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images": rows,
                                            "images_error": error})
    page = client.get("/partials/repos").text
    assert "No running services run a registry image" not in page and "CONTROLLERD_CHECK_IMAGES" in page



# -- review round 6 ----------------------------------------------------------------------

def test_joining_a_container_by_name_blocks_the_pull(settings):
    from controllerd.dockerctl import _shared_with

    assert _shared_with({"network_mode": "container:gluetun"}) == ["container:gluetun"]
    run = {"gluetun": details("sha256:v", "qmcgaw/gluetun", OLD), "app_c": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    docker.running_map["vpn"] = ["gluetun"]  # container_name: gluetun
    original = docker.compose_services

    def shared():
        cfg = original()
        cfg["app"]["shares"] = ["container:gluetun"]
        return cfg

    docker.compose_services = shared
    # The join as Docker keeps it (stage 3d review round 5: the pull's
    # refusal resolves container refs live only, dockerctl.recreation_check).
    docker.host_config = {"app_c": {"NetworkMode": "container:gluetun"}}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("qmcgaw/gluetun:latest")


def test_paging_goes_on_until_the_installed_version_itself():
    maintenance = [rel(f"v1.0.{i}") for i in range(100, 0, -1)]  # page one: an older line's maintenance releases
    gh = FakeGitHub({"o/r": maintenance + [rel("v3.0.0"), rel("v2.5.0"), rel("v2.0.0")]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "2.0.0"}, {"version": "3.0.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v3.0.0", "v2.5.0"]


def test_a_failed_later_page_is_an_error_not_a_short_history():
    class Flaky(FakeGitHub):
        def releases(self, repo, per_page=100, page=1):
            self.calls += 1
            if page > 1:
                raise RegistryError("GitHub: HTTP 503")
            return [rel(f"nightly-{i}") for i in range(per_page)]

    # (tag-list rewrite) The release-list fallback, for a repo whose tags can't be read.
    cl = images.changelog(images._GitHubCache(Flaky(tags=UNREADABLE)), "https://github.com/o/r", {"version": "1.0.0"},
                          {"version": "2.0.0"})
    assert "503" in cl["error"]


def test_moving_label_with_the_same_packaging_revision_goes_by_date():
    releases = [rel("v2.0.0", "2026-11-05T00:00:00Z"), rel("v1.0.0", "2026-10-01T00:00:00Z")]
    old_t = time.mktime((2026, 11, 1, 0, 0, 0, 0, 0, 0))
    new_t = time.mktime((2026, 11, 9, 0, 0, 0, 0, 0, 0))
    picked, how = images.pick_releases(releases, {"version": "latest", "revision": "a" * 40, "created": old_t},
                                       {"version": "latest", "revision": "a" * 40, "created": new_t})
    assert how == "time" and [r["tag_name"] for r in picked] == ["v2.0.0"]


def test_a_container_of_another_platform_doesnt_borrow_the_defaults_labels():
    run = {"app_c": details("sha256:idx", "me/app", OLD, "2.0.0", "2" * 40)}  # inspect: the amd64 variant's labels
    docker = ImageDocker({"app": "me/app:1"}, run)
    docker.platforms = {"app_c": {"os": "linux", "architecture": "arm64", "variant": "v8"}}
    reg = FakeRegistry({"me/app": NEW}, configs={NEW: {"created": "", "labels": {"org.opencontainers.image.version": "2.1.0"}}})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["installed"].get("version", "") == ""
    assert any("platform" in n for n in row["notes"])



# -- review round 7 ----------------------------------------------------------------------

def test_joining_a_container_by_id_blocks_the_pull(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD), "app_c": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    vpn_id = docker.container_info(["vpn_c"])["vpn_c"]["id"]
    original = docker.compose_services

    def shared():
        cfg = original()
        cfg["app"]["shares"] = ["container:" + vpn_id[:6]]  # an ID prefix
        return cfg

    docker.compose_services = shared
    # The join as Docker keeps it (stage 3d review round 5: live only).
    docker.host_config = {"app_c": {"NetworkMode": "container:" + vpn_id[:6]}}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("qmcgaw/gluetun:latest")


def test_a_body_shorter_than_its_content_length_is_an_error():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b'{"partial": ')
            self.wfile.flush()
            self.close_connection = True

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(RegistryError):
            _request(f"http://127.0.0.1:{server.server_port}/manifest")
    finally:
        server.shutdown()


def test_paging_for_a_prerelease_doesnt_stop_at_the_stable_release():
    page_one = [rel(f"v2.0.{i}") for i in range(99, 0, -1)] + [rel("v1.0.0")]
    gh = FakeGitHub({"o/r": page_one + [rel("v1.0.0-rc2"), rel("v1.0.0-rc1")]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0-rc1"},
                          {"version": "1.0.0-rc2"})
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0-rc2"]


def test_a_pulled_image_of_the_default_platform_doesnt_label_another_platforms_service():
    run = {"app_c": details("sha256:idx", "me/app", OLD)}
    docker = ImageDocker({"app": "me/app:1"}, run, local={"me/app:1": details("sha256:new", "me/app", NEW, "9.9.9-amd64")})
    docker.platforms = {"app_c": {"os": "linux", "architecture": "arm64", "variant": "v8"}}

    class PerPlatform(FakeRegistry):
        def config(self, ref, digest, platform):
            self.calls.append(("config", platform.get("architecture")))
            return {"created": "", "labels": {"org.opencontainers.image.version": f"2.1.0-{platform.get('architecture')}"}}

    reg = PerPlatform({"me/app": NEW})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["changelog"]["to"] == "2.1.0-arm64"


def test_more_tags_than_were_read_is_an_error_not_up_to_date(monkeypatch):
    import controllerd.registry as registry

    def endless(url, method="GET", headers=None, cancel=None, max_body=0):
        return registry._Response(200, {"link": '</v2/me/app/tags/list?n=1000&last=x>; rel="next"'}, b'{"tags": ["1.0"]}', url)

    monkeypatch.setattr(registry, "_request", endless)
    with pytest.raises(RegistryError):
        registry.Registry().tags(parse_ref("me/app:1.0"), max_pages=3)


@pytest.mark.skipif(not (__import__("shutil").which("node") or list(__import__("pathlib").Path("/root/.nvm/versions/node").glob("*/bin/node"))),
                    reason="node not installed")
def test_a_changelog_opened_while_a_refresh_loads_stays_open(tmp_path):
    import shutil
    import subprocess
    import textwrap
    from pathlib import Path

    node = shutil.which("node") or str(sorted(Path("/root/.nvm/versions/node").glob("*/bin/node"))[-1])
    app_js = Path(__file__).resolve().parent.parent / "src" / "controllerd" / "static" / "app.js"
    harness = tmp_path / "run.js"
    harness.write_text(textwrap.dedent("""
        const fs = require("fs");
        const els = {};
        function el(id) {
          return els[id] || (els[id] = {id, dataset: {}, hidden: false, textContent: "", scrollTop: 0, scrollHeight: 0,
            clientHeight: 0, classList: {toggle() {}, add() {}, remove() {}}, addEventListener() {}, setAttribute() {},
            querySelectorAll() { return []; }, querySelector() { return null; }, appendChild() {}, set innerHTML(v) {}});
        }
        // #repos: one changelog, replaced by a fresh element when the HTML is set.
        const repos = el("#repos");
        let current = {dataset: {key: "cl:x"}, open: false};
        repos.querySelectorAll = (sel) => {
          if (sel.includes("[open]")) return current.open ? [current] : [];
          if (sel.includes("details[data-key]")) return [current];
          return [];
        };
        Object.defineProperty(repos, "innerHTML", {set(v) { current = {dataset: {key: "cl:x"}, open: false}; }});
        let release;
        const body = new Promise((r) => { release = r; });
        let intervals = [];
        global.window = {confirm: () => true};
        global.location = {href: "", hash: "", pathname: "/"};
        global.history = {replaceState() {}};
        global.CSS = {escape: (s) => s};
        global.document = {
          visibilityState: "visible",
          querySelector: (s) => el(s), querySelectorAll: () => [], addEventListener() {},
          getElementById: (s) => el("#" + s), createElement: () => el("tmp" + Math.random()),
          body: el("body"),
        };
        global.setInterval = (fn) => intervals.push(fn);
        global.fetch = async (url) => ({status: 200, ok: true, json: async () => ({}),
          text: async () => (String(url).includes("repos") ? body : "")});
        global.EventSource = class { constructor() { this.readyState = 1; } addEventListener() {} close() {} };
        global.EventSource.CLOSED = 2;
        eval(fs.readFileSync(process.argv[2], "utf8"));
        intervals.forEach((fn) => fn());          // the periodic refresh starts loading
        setTimeout(() => {
          current.open = true;                     // the reader opens the changelog meanwhile
          release("<details>");                    // then the new HTML arrives
          setTimeout(() => console.log(JSON.stringify({open: current.open})), 50);
        }, 20);
    """))
    out = subprocess.run([node, str(harness), str(app_js)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert '"open":true' in out.stdout



# -- review round 8 ----------------------------------------------------------------------

def test_abbreviated_tags_pick_the_releases_of_their_lines():
    releases = [rel("8.0.1"), rel("8.0.0"), rel("7.4.0"), rel("7.0.0"), rel("6.2.0")]
    picked, _ = images.pick_releases(releases, {"version": "7"}, {"version": "8"})
    assert [r["tag_name"] for r in picked] == ["8.0.1", "8.0.0"]
    picked, _ = images.pick_releases(releases, {"version": "7-alpine"}, {"version": "8-alpine"})
    assert [r["tag_name"] for r in picked] == ["8.0.1", "8.0.0"]


def test_the_stale_services_platform_picks_the_new_labels():
    run = {
        "a_c": details("sha256:new", "me/app", NEW, "2.0.0"),  # amd64, current
        "b_c": {**details("sha256:old", "me/app", OLD, "1.0.0"), "architecture": "arm64", "variant": "v8"},
    }
    docker = ImageDocker({"a": "me/app:1", "b": "me/app:1"}, run)

    class PerPlatform(FakeRegistry):
        def config(self, ref, digest, platform):
            return {"created": "", "labels": {"org.opencontainers.image.version": f"2.0.0-{platform.get('architecture')}"}}

    [row] = images.check_images(docker, docker.compose_services(), registry=PerPlatform({"me/app": NEW}), github=FakeGitHub())
    assert row["stale_services"] == ["b"] and row["changelog"]["to"] == "2.0.0-arm64"


def test_cached_new_labels_are_per_platform():
    run = {"app_c": details("sha256:old", "me/app", OLD, "1.0.0")}
    docker = ImageDocker({"app": "me/app:1"}, run)
    asked = []

    class PerPlatform(FakeRegistry):
        def config(self, ref, digest, platform):
            asked.append(platform.get("architecture"))
            return {"created": "", "labels": {"org.opencontainers.image.version": f"2.0.0-{platform.get('architecture')}"}}

    reg = PerPlatform({"me/app": NEW})
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    docker.run_map["app_c"] = {**details("sha256:old2", "me/app", OLD, "1.0.0"), "architecture": "arm64"}
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=FakeGitHub())
    assert asked == ["amd64", "arm64"] and again["changelog"]["to"] == "2.0.0-arm64"


def test_arm_variants_are_different_platforms():
    run = {"app_c": {**details("sha256:idx", "me/app", OLD, "1.0.0"), "architecture": "arm", "variant": "v7"}}
    docker = ImageDocker({"app": "me/app:1"}, run)
    docker.platforms = {"app_c": {"os": "linux", "architecture": "arm", "variant": "v6"}}
    reg = FakeRegistry({"me/app": NEW}, configs={NEW: {"created": "", "labels": {}}})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["installed"].get("version", "") == ""


def test_uncheckable_images_are_not_counted_up_to_date(client_factory):
    client, docker, settings = client_factory()
    row = image_row(images.NOT_PUBLIC, label="Not in a public registry", stale_services=[])
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images": [row],
                                            "images_error": ""})
    summary = client.get("/partials/summary").text
    assert re.search(r'stat-ok">\s*<span class="stat-num">0<', summary)
    assert 'data-group="ok"' not in client.get("/partials/repos").text



# -- review round 9 ----------------------------------------------------------------------

def test_a_new_image_pulled_by_hand_is_announced_once(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []
    snap = {"repos": [], "images": [image_row(images.RESTART)]}
    assert notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t)) == 1
    assert "restart needed" in sent[0]
    # Announced as an update first, then pulled: no second notice for the digest.
    store2 = Store(settings.data_dir / "other")
    assert notify.notify(settings, store2, {"repos": [], "images": [image_row(images.UPDATE)]}, print,
                         sender=lambda u, t: sent.append(t)) == 1
    assert notify.notify(settings, store2, {"repos": [], "images": [image_row(images.RESTART)]}, print,
                         sender=lambda u, t: sent.append(t)) == 0


def test_manifest_of_another_arm_variant_is_never_picked():
    from controllerd.registry import _pick_platform

    index = [{"digest": "sha256:v7", "platform": {"os": "linux", "architecture": "arm", "variant": "v7"}},
             {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}}]
    assert _pick_platform(index, {"os": "linux", "architecture": "arm", "variant": "v6"}) is None
    assert _pick_platform(index, {"os": "linux", "architecture": "arm", "variant": "v7"}) == "sha256:v7"
    assert _pick_platform(index, {"os": "linux", "architecture": "arm", "variant": ""}) == "sha256:v7"


def test_changelog_cache_follows_the_installed_labels():
    docker, reg, gh = radarr_setup()
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert first["changelog"]["from"] == "6.4.4-ls325"
    # Same image ID, now inspected as another platform: its labels are unknown.
    docker.platforms = {"radarr_c": {"os": "linux", "architecture": "arm64", "variant": "v8"}}
    reg.configs[NEW] = dict(reg.configs[NEW])
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert again["installed"].get("version", "") == "" and again["changelog"]["from"] == ""



# -- review round 10 ---------------------------------------------------------------------

def test_a_live_namespace_join_blocks_the_pull_whatever_the_compose_file_says(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD), "app_c": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    vpn_id = docker.container_info(["vpn_c"])["vpn_c"]["id"]
    docker.joins = {"app_c": [vpn_id]}  # created with network_mode: service:vpn; the line is gone since
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("qmcgaw/gluetun:latest")
    assert docker.pulls == []


def test_a_compose_edit_during_the_pull_stops_the_restart(settings):
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": "mariadb:10.11"}, run)
    original_pull = docker.pull

    def pull_then_edit(services, log, cancel=None):
        code = original_pull(services, log, cancel)
        docker.image_services["db"] = "mariadb:11"  # edited while the pull ran
        return code

    docker.pull = pull_then_edit
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("mariadb:10.11")
    assert docker.ups == []


def test_a_missing_target_release_never_shows_later_versions():
    releases = [rel("v3.0.0", "2026-11-01T00:00:00Z"), rel("v2.4.0", "2026-09-01T00:00:00Z"),
                rel("v1.0.0", "2026-01-01T00:00:00Z")]
    built = time.mktime((2026, 11, 20, 0, 0, 0, 0, 0, 0))  # a 2.5.0 maintenance build after 3.0.0's release
    picked, how = images.pick_releases(releases, {"version": "1.0.0", "created": time.mktime((2026, 2, 1, 0, 0, 0, 0, 0, 0))},
                                       {"version": "2.5.0", "created": built})
    assert [r["tag_name"] for r in picked] == ["v2.4.0"] and how != "tags"


def test_a_failed_check_between_doesnt_re_announce_the_same_digest(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []

    def send(snap):
        return notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t))

    assert send({"repos": [], "images": [image_row(images.UPDATE)]}) == 1
    assert send({"repos": [], "images": [image_row(images.ERROR, error="registry check failed: rate limited")]}) == 1
    assert send({"repos": [], "images": [image_row(images.UPDATE)]}) == 0


def test_offline_refresh_keeps_the_newer_tag_count():
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": "mariadb:10.11"}, run)
    tags = ["10.11"] + [f"{m}.{n}" for m in range(11, 14) for n in range(0, 6)]
    reg = FakeRegistry({"mariadb": OLD}, tags={"mariadb": tags})
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert row["newer_count"] == 18 and len(row["newer_tags"]) == images.MAX_NEWER
    [again] = images.check_images(docker, docker.compose_services(), previous=[row], remote=False, registry=reg,
                                  github=FakeGitHub())
    assert again["newer_count"] == 18



# -- review round 11 ---------------------------------------------------------------------

def test_a_service_joining_during_the_pull_stops_the_restart(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD), "app_c": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    vpn_id = docker.container_info(["vpn_c"])["vpn_c"]["id"]
    docker.running_map.pop("app")  # restarting (backoff) when the pull starts
    original_pull = docker.pull

    def pull_while_app_recovers(services, log, cancel=None):
        code = original_pull(services, log, cancel)
        docker.running_map["app"] = ["app_c"]
        docker.joins = {"app_c": [vpn_id]}
        return code

    docker.pull = pull_while_app_recovers
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("qmcgaw/gluetun:latest")
    assert docker.ups == []


def test_a_failed_restart_after_a_pull_keeps_the_changelog(settings):
    docker, reg, gh = radarr_setup()
    store = Store(settings.data_dir)
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert row["changelog"]["releases"]
    # The pull lands the checked image; the restart then fails.
    # (Round 15: the same image, so the same creation time as its registry config.)
    from controllerd.dockerctl import parse_docker_time

    docker.local = {"linuxserver/radarr": details("sha256:pulled", "linuxserver/radarr", NEW, "7.0.3-ls330", "2" * 40,
                                                  "https://github.com/linuxserver/docker-radarr",
                                                  created=parse_docker_time("2026-12-06T23:04:57Z"))}
    [after] = images.check_images(docker, docker.compose_services(), previous=[row], remote=False, registry=reg, github=gh)
    assert after["state"] == images.RESTART and after["changelog"] == row["changelog"]


def test_a_prerelease_install_never_shows_releases_past_the_target():
    releases = [rel("v3.0.0", "2026-11-01T00:00:00Z"), rel("v2.4.0", "2026-09-01T00:00:00Z"),
                rel("v1.0.0", "2026-01-01T00:00:00Z")]
    built = time.mktime((2026, 11, 20, 0, 0, 0, 0, 0, 0))
    picked, _ = images.pick_releases(releases, {"version": "1.0.0-rc1", "created": time.mktime((2025, 12, 1, 0, 0, 0, 0, 0, 0))},
                                     {"version": "2.5.0", "created": built})
    assert [r["tag_name"] for r in picked] == ["v2.4.0", "v1.0.0"]



# -- review round 12 ---------------------------------------------------------------------

def test_a_joiner_in_restart_backoff_blocks_the_pull(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD), "app_c": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    vpn_id = docker.container_info(["vpn_c"])["vpn_c"]["id"]
    docker.running_map.pop("app")
    docker.restarting = {"app": ["app_c"]}  # in backoff through both checks
    docker.joins = {"app_c": [vpn_id]}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("qmcgaw/gluetun:latest")
    assert docker.ups == []


def test_a_replica_in_restart_backoff_keeps_its_place_in_the_scale(settings):
    run = {c: details("sha256:w", "me/web", OLD) for c in ("web_c", "web_c2", "web_c3")}
    docker = ImageDocker({"web": "me/web:1"}, run)
    docker.running_map["web"] = ["web_c", "web_c2"]
    docker.restarting = {"web": ["web_c3"]}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    ops.pull_images("me/web:1")
    assert docker.scales[-1] == {"web": 3}


def test_an_older_page_with_the_newer_lines_first_release_is_read():
    # 2.2.1 is a recent maintenance release: page 1 has it and 3.1.0, 3.0.0 is on page 2.
    page_one = [rel("v3.1.0")] + [rel(f"v2.2.1-nightly.{i}") for i in range(98)] + [rel("v2.2.1")]
    gh = FakeGitHub({"o/r": page_one + [rel("v3.0.0"), rel("v2.2.0")]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "2.2.1"}, {"version": "3.1.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v3.1.0", "v3.0.0"]


def test_a_missing_target_keeps_suffixed_release_tags():
    releases = [rel("7.0.3-ls329"), rel("6.4.4-ls326"), rel("6.4.4-ls325"), rel("6.4.3-ls320")]
    picked, _ = images.pick_releases(releases, {"version": "6.4.4-ls325"}, {"version": "7.0.3-ls330"})
    assert [r["tag_name"] for r in picked] == ["7.0.3-ls329", "6.4.4-ls326"]


def test_recording_a_pull_keeps_another_platforms_labels(settings):
    store = Store(settings.data_dir)
    arm = {"os": "linux", "architecture": "arm64", "variant": "v8"}
    row = image_row(images.UPDATE)
    row["remote"] = {"digest": "sha256:" + "d" * 64, "version": "2.0.0-arm64", "platform": arm}
    store.save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images": [row], "images_error": ""})
    ops = Ops(settings, store, print, docker=ImageDocker({}, {}))
    pulled = {**details("sha256:pulled", "mariadb", "sha256:" + "d" * 64, "2.0.0-amd64"), "architecture": "amd64", "os": "linux"}
    assert images.digests_for(pulled, row["ref"]) == ["sha256:" + "d" * 64]  # the pull is recorded at all
    ops._note_pulled(row["ref"], pulled)
    remote = store.snapshot()["images"][0]["remote"]
    assert remote["version"] == "2.0.0-arm64" and remote["platform"] == arm
    # The same platform's pull does record its labels.
    pulled_arm = {**pulled, "architecture": "arm64", "variant": "v8", "labels": {"org.opencontainers.image.version": "2.0.1-arm64"}}
    ops._note_pulled(row["ref"], pulled_arm)
    assert store.snapshot()["images"][0]["remote"]["version"] == "2.0.1-arm64"


def test_date_tags_with_a_suffix_are_versions_not_hashes():
    from controllerd import registry

    assert registry.tag_shape("20261206-alpine") is not None
    assert registry.newer_tags("20261206-alpine", ["20261207-alpine", "20261205-alpine"]) == ["20261207-alpine"]
    assert registry.tag_shape("sha-478bd88") is None and registry.tag_shape("1.2.0-g1a2b3c4") is None



# -- review round 13 ---------------------------------------------------------------------

def test_a_replica_still_down_after_the_restart_fails_the_update(settings):
    run = {c: details("sha256:w", "me/web", OLD) for c in ("web_c", "web_c2", "web_c3")}
    docker = ImageDocker({"web": "me/web:1"}, run)
    docker.running_map["web"] = ["web_c", "web_c2"]
    docker.restarting = {"web": ["web_c3"]}  # and it stays down after the restart
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    assert ops.pull_images("me/web:1") is False


def test_same_line_releases_on_a_later_page_are_read():
    page_one = [rel("v1.2.0")] + [rel(f"v1.2.0-nightly.{i}", pre=True) for i in range(98)] + [rel("v1.0.1")]
    gh = FakeGitHub({"o/r": page_one + [rel("v1.1.0"), rel("v1.0.0")]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.1"}, {"version": "1.2.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v1.2.0", "v1.1.0"]


def test_reading_stops_short_of_the_releases_before_the_install_is_incomplete(monkeypatch):
    # (tag-list rewrite) The release-list fallback, for a repo whose tags can't be read.
    monkeypatch.setattr(images, "MAX_RELEASE_PAGES", 1)
    page_one = [rel("v1.2.0")] + [rel(f"v1.2.0-nightly.{i}", pre=True) for i in range(98)] + [rel("v1.0.1")]
    gh = FakeGitHub({"o/r": page_one + [rel("v1.1.0"), rel("v1.0.0")]}, tags=UNREADABLE)
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.1"}, {"version": "1.2.0"})
    assert not cl["complete"] and any("may be missing" in n for n in cl["notes"])


def test_a_stable_image_without_its_release_never_shows_nightlies():
    releases = [rel("v2.0.0-nightly.1"), rel("v1.5.0"), rel("v1.5.0-beta", pre=True),
                rel("v1.0.0")]
    picked, _ = images.pick_releases(releases, {"version": "1.0.0"}, {"version": "2.0.0"})
    assert [r["tag_name"] for r in picked] == ["v1.5.0"]



# -- review round 14 ---------------------------------------------------------------------

def test_a_replica_giving_up_during_the_pull_is_brought_back(settings):
    run = {c: details("sha256:w", "me/web", OLD) for c in ("web_c", "web_c2", "web_c3")}
    docker = ImageDocker({"web": "me/web:1"}, run)
    docker.running_map["web"] = ["web_c", "web_c2"]
    docker.restarting = {"web": ["web_c3"]}
    original_pull = docker.pull

    def pull_while_it_gives_up(services, log, cancel=None):
        code = original_pull(services, log, cancel)
        docker.restarting = {}  # retry limit reached: exited
        return code

    docker.pull = pull_while_it_gives_up
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    ops.pull_images("me/web:1")
    assert docker.scales[-1] == {"web": 3}


def test_a_recent_maintenance_release_pair_doesnt_end_the_reading_early():
    page_one = ([rel("v3.1.0"), rel("v2.2.1"), rel("v2.2.0")]
                + [rel(f"v3.1.0-nightly.{i}", pre=True) for i in range(97)])
    gh = FakeGitHub({"o/r": page_one + [rel("v3.0.0"), rel("v2.1.0")]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "2.2.1"}, {"version": "3.1.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v3.1.0", "v3.0.0"]


def test_an_announced_digest_survives_a_spell_of_refused_access(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []

    def send(snap):
        return notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t))

    assert send({"repos": [], "images": [image_row(images.UPDATE)]}) == 1
    send({"repos": [], "images": [image_row(images.NOT_PUBLIC, remote={})]})
    assert send({"repos": [], "images": [image_row(images.UPDATE)]}) == 0



# -- review round 15 ---------------------------------------------------------------------

def test_a_one_off_container_joining_the_service_blocks_the_pull(settings):
    run = {"vpn_c": details("sha256:v", "qmcgaw/gluetun", OLD), "app_run_1": details("sha256:a", "me/app", OLD)}
    docker = ImageDocker({"vpn": "qmcgaw/gluetun:latest", "app": "me/app:1"}, run)
    docker.running_map.pop("app")
    docker.oneoffs = {"app": ["app_run_1"]}  # `docker compose run app`, network_mode: service:vpn
    docker.joins = {"app_run_1": [docker.container_info(["vpn_c"])["vpn_c"]["id"]]}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("qmcgaw/gluetun:latest")
    assert docker.ups == []


def test_compose_ps_one_offs_are_listed_only_when_asked(monkeypatch):
    import json
    import subprocess as sp
    from controllerd import dockerctl

    rows = [
        {"Service": "app", "Name": "app_c", "State": "running", "Labels": "com.docker.compose.oneoff=False,x=y"},
        {"Service": "app", "Name": "app_run_1", "State": "running", "Labels": "com.docker.compose.oneoff=True"},
        {"Service": "web", "Name": "web_c", "State": "restarting", "Labels": "com.docker.compose.oneoff=False"},
    ]
    seen = []

    def compose(self, *args, **kw):
        seen.append(args)
        listed = rows if "--all" in args else [r for r in rows if "oneoff=True" not in r["Labels"]]
        return sp.CompletedProcess(args, 0, "\n".join(json.dumps(r) for r in listed), "")

    monkeypatch.setattr(dockerctl.Docker, "_compose", compose)
    d = dockerctl.Docker.__new__(dockerctl.Docker)
    assert d.active() == {"app": ["app_c"], "web": ["web_c"]}
    assert d.active(oneoff=True) == {"app": ["app_c", "app_run_1"], "web": ["web_c"]}


def test_a_pruned_replacement_doesnt_make_the_running_image_local():
    run = {"radarr_c": details("sha256:run", "linuxserver/radarr", OLD, "6.4.4-ls325")}
    docker = ImageDocker({"radarr": "linuxserver/radarr"}, run)
    reg = FakeRegistry({"linuxserver/radarr": NEW}, configs={NEW: {"created": "", "labels": {}}})
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=FakeGitHub())
    assert first["state"] == images.UPDATE
    # Pulled without a restart, then pruned: the running image is dangling, digests dropped.
    docker.run_map["radarr_c"] = {**run["radarr_c"], "repo_digests": []}
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=FakeGitHub())
    assert again["state"] == images.UPDATE


def test_a_changelog_cached_without_creation_dates_is_compiled_again_with_them():
    old = {"id": "sha256:a", "version": "", "revision": ""}
    new = {"digest": NEW, "version": "", "revision": ""}
    assert images._cl_key("redis:7", old, new, "s") != images._cl_key("redis:7", {**old, "created": 1000.0},
                                                                       {**new, "created": 2000.0}, "s")


def test_the_page_limit_note_also_covers_a_missing_target(monkeypatch):
    # (tag-list rewrite) The release-list fallback, for a repo whose tags can't be read.
    monkeypatch.setattr(images, "MAX_RELEASE_PAGES", 1)
    page_one = [rel(f"v2.{i}.0") for i in range(99, -1, -1)]
    gh = FakeGitHub({"o/r": page_one + [rel("v1.5.0"), rel("v1.0.0")]}, tags=UNREADABLE)
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0"}, {"version": "3.0.0"})
    assert any("may be missing" in n for n in cl["notes"]) and not cl["complete"]



# -- review round 16 ---------------------------------------------------------------------

def test_a_one_off_of_a_recreated_service_joining_it_blocks_the_pull(settings):
    run = {"server_c": details("sha256:s", "me/app", OLD), "worker_c": details("sha256:s", "me/app", OLD),
           "worker_run_1": details("sha256:s", "me/app", OLD)}
    docker = ImageDocker({"server": "me/app:1", "worker": "me/app:1"}, run)
    server_id = docker.container_info(["server_c"])["server_c"]["id"]
    docker.oneoffs = {"worker": ["worker_run_1"]}  # `docker compose run worker`, network_mode: service:server
    docker.joins = {"worker_c": [server_id], "worker_run_1": [server_id]}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError, match="docker compose run"):
        ops.pull_images("me/app:1")
    assert docker.ups == []


def test_an_unversioned_install_never_shows_releases_past_the_target():
    releases = [rel("v2.2.1", "2026-11-20T00:00:00Z"), rel("v3.0.0", "2026-10-01T00:00:00Z"),
                rel("v2.2.0", "2026-09-01T00:00:00Z")]
    picked, _ = images.pick_releases(releases, {"version": "", "created": time.mktime((2026, 8, 1, 0, 0, 0, 0, 0, 0))},
                                     {"version": "2.2.1", "created": time.mktime((2026, 11, 21, 0, 0, 0, 0, 0, 0))})
    assert [r["tag_name"] for r in picked] == ["v2.2.1", "v2.2.0"]


def test_a_pull_of_the_running_image_says_nothing_restarted(settings):
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": "mariadb:10.11"}, run, local={"mariadb:10.11": details("sha256:m", "mariadb", OLD)})
    logs = []
    ops = Ops(settings, Store(settings.data_dir), logs.append, docker=docker)
    assert ops.pull_images("mariadb:10.11") is True
    assert not any(line.startswith("Pulled and restarted") for line in logs)
    assert any("nothing to restart" in line for line in logs)



# -- review round 17 ---------------------------------------------------------------------

def test_a_missing_target_skips_suffixed_releases_of_other_channels():
    releases = [rel("v1.8.0-develop"), rel("v1.7.0-alpine"), rel("v1.6.0"), rel("v1.0.0")]
    picked, _ = images.pick_releases(releases, {"version": "1.0.0"}, {"version": "2.0.0"})
    assert [r["tag_name"] for r in picked] == ["v1.6.0"]
    releases = [rel("7.0.3-ls329-debug"), rel("7.0.3-ls329"), rel("6.4.4-ls325")]
    picked, _ = images.pick_releases(releases, {"version": "6.4.4-ls325"}, {"version": "7.0.3-ls330"})
    assert [r["tag_name"] for r in picked] == ["7.0.3-ls329"]


def test_an_action_refresh_during_refused_access_keeps_the_announced_digest(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []

    def send(snap):
        return notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t))

    assert send({"repos": [], "images": [image_row(images.UPDATE)]}) == 1
    refused = {"repos": [], "images": [image_row(images.NOT_PUBLIC, remote={})]}
    send(refused)
    notify.forget_resolved(store, refused, [image_row(images.UPDATE)["path"]])  # another image's action refreshes all rows
    # A check started after that action (an earlier one is held back anyway).
    assert send({"repos": [], "images": [image_row(images.UPDATE)], "started_at": time.time() + 5}) == 0
    assert send({"repos": [], "images": [image_row("ok", remote={})], "started_at": time.time() + 6}) == 0
    assert send({"repos": [], "images": [image_row(images.UPDATE, digest="sha256:" + "9" * 64)],
                 "started_at": time.time() + 7}) == 1  # a new digest still is news


def test_a_token_realm_with_a_query_keeps_it(monkeypatch):
    import urllib.parse

    import controllerd.registry as registry

    asked = []

    def fake(url, method="GET", headers=None, cancel=None, max_body=0):
        if "/token" in url:
            asked.append(url)
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            ok = q.get("tenant") == ["public"] and q.get("service") == ["r"]
            return registry._Response(200 if ok else 400, {}, b'{"token": "anon"}' if ok else b"", url)
        if (headers or {}).get("Authorization") == "Bearer anon":
            return registry._Response(200, {"docker-content-digest": NEW}, b"", url)
        return registry._Response(401, {"www-authenticate": 'Bearer realm="https://auth.example/token?tenant=public",service="r"'},
                                  b"", url)

    monkeypatch.setattr(registry, "_request", fake)
    assert registry.Registry().digest(parse_ref("me/app:1")) == NEW



def test_a_restart_on_another_image_than_the_pulled_one_says_so(settings):
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": "mariadb:10.11"}, run, local={"mariadb:10.11": details("sha256:new", "mariadb", NEW)})
    docker.stuck = True  # what runs after up isn't the image pulled (here: the old one; or a retagged one)
    logs = []
    ops = Ops(settings, Store(settings.data_dir), logs.append, docker=docker)
    assert ops.pull_images("mariadb:10.11") is False
    assert any("another image than the one pulled" in line and "tag was moved" in line for line in logs)



# -- review round 18 ---------------------------------------------------------------------

def test_an_explicit_container_join_within_the_image_group_blocks_the_pull(settings):
    run = {"server_c": details("sha256:s", "me/app", OLD), "worker_c": details("sha256:s", "me/app", OLD)}
    docker = ImageDocker({"server": "me/app:1", "worker": "me/app:1"}, run)
    original = docker.compose_services

    def shared():
        cfg = original()
        cfg["worker"]["shares"] = ["container:server_c"]  # a fixed container, not service:server
        return cfg

    docker.compose_services = shared
    # The join as Docker keeps it: worker, a replica of a service the pull
    # recreates, is followed like any joiner (stage 3d review round 5).
    docker.host_config = {"worker_c": {"NetworkMode": "container:server_c"}}
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    with pytest.raises(ActionError):
        ops.pull_images("me/app:1")
    assert docker.ups == []
    # service:server within the group: the image row's check (joined_by)
    # doesn't flag it (compose_services' "shares" doesn't tell a namespace
    # from volumes_from)...
    cfg = original()
    cfg["worker"]["shares"] = ["server"]
    assert images.joined_by(cfg, docker.running(), ["server", "worker"]) == []
    # ...but the pull refuses it, with the full ID Compose writes for
    # service:server too (stage 3d review round 8, owner decision: no
    # namespace join is exempt), before anything is pulled.
    docker.compose_services = lambda: cfg
    docker.host_config = {"worker_c": {"NetworkMode": "container:" + docker.container_info(["server_c"])["server_c"]["id"]}}
    with pytest.raises(ActionError, match=r"worker_c \(project stack, service worker\) joins the network namespace of "
                                          r"server_c \(service server\)\. controllerd doesn't update .* `docker compose "
                                          r"up -d --force-recreate server worker`"):
        ops.pull_images("me/app:1")
    assert docker.pulls == [] and docker.ups == []


def test_a_window_with_a_gap_in_the_version_line_is_incomplete(monkeypatch):
    # (tag-list rewrite) The release-list fallback, for a repo whose tags can't be read.
    monkeypatch.setattr(images, "MAX_RELEASE_PAGES", 1)
    page_one = [rel("v3.1.0"), rel("v2.2.1"), rel("v2.2.0")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(97)]
    gh = FakeGitHub({"o/r": page_one + [rel("v3.0.0")]}, tags=UNREADABLE)
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "2.2.1"}, {"version": "3.1.0"})
    assert not cl["complete"] and any("may be missing" in n for n in cl["notes"])


def test_a_continuous_window_stays_complete(monkeypatch):
    # (tag-list rewrite) The release-list fallback, for a repo whose tags can't be read.
    monkeypatch.setattr(images, "MAX_RELEASE_PAGES", 1)
    page_one = [rel("v3.1.0"), rel("v3.0.0"), rel("v2.2.1"), rel("v2.2.0")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(96)]
    gh = FakeGitHub({"o/r": page_one + [rel("v2.1.0")]}, tags=UNREADABLE)
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "2.2.1"}, {"version": "3.1.0"})
    # Round 19: no note for a continuous window, but a list not read to its
    # end is never complete (asked again later), whatever it shows.
    assert not any("may be missing" in n for n in cl["notes"]) and not cl["complete"]


def test_a_recent_release_in_between_without_notes_is_asked_again():
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    gh = FakeGitHub({"o/r": [rel("v3.0.0", now), rel("v2.0.0", now, body=""), rel("v1.0.0", "2026-01-01T00:00:00Z")]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0"}, {"version": "3.0.0"})
    assert [r["tag"] for r in cl["releases"]] == ["v3.0.0", "v2.0.0"] and not cl["complete"]
    old = FakeGitHub({"o/r": [rel("v3.0.0", "2026-03-01T00:00:00Z"), rel("v2.0.0", "2026-02-01T00:00:00Z", body=""),
                              rel("v1.0.0", "2026-01-01T00:00:00Z")]})
    cl = images.changelog(images._GitHubCache(old), "https://github.com/o/r", {"version": "1.0.0"}, {"version": "3.0.0"})
    assert cl["complete"]  # long published without notes: none are coming


def test_a_source_build_refreshes_the_image_rows(settings, monkeypatch):
    calls = []
    ops = Ops(settings, Store(settings.data_dir), print, docker=ImageDocker({}, {}))
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [],
                                            "images": [image_row(images.UPDATE)], "images_error": ""})
    monkeypatch.setattr(ops, "repos", lambda refresh=False: [])
    monkeypatch.setattr(ops, "refresh_images", lambda: calls.append("images"))
    ops.refresh_snapshot()
    assert calls == ["images"]


def test_a_pinned_image_pulled_unchanged_says_nothing_restarted(settings):
    ref = "mariadb@" + OLD
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"db": ref}, run)
    logs = []
    ops = Ops(settings, Store(settings.data_dir), logs.append, docker=docker)
    assert ops.pull_images(ref) is True
    assert not any(line.startswith("Pulled and restarted") for line in logs)



# -- review round 19 ---------------------------------------------------------------------

def test_a_list_not_read_to_its_end_is_never_complete(monkeypatch):
    # (tag-list rewrite) The release-list fallback, for a repo whose tags can't be read.
    monkeypatch.setattr(images, "MAX_RELEASE_PAGES", 1)
    page_one = [rel("v1.0.3"), rel("v1.0.0"), rel("v0.9.0")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(97)]
    gh = FakeGitHub({"o/r": page_one + [rel("v1.0.2"), rel("v1.0.1")]}, tags=UNREADABLE)
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0"}, {"version": "1.0.3"})
    assert not cl["complete"]
    full = FakeGitHub({"o/r": [rel("v1.0.3"), rel("v1.0.0"), rel("v0.9.0")]}, tags=UNREADABLE)
    assert images.changelog(images._GitHubCache(full), "https://github.com/o/r", {"version": "1.0.0"},
                            {"version": "1.0.3"})["complete"]


def test_a_partial_group_update_names_only_what_restarted(settings):
    run = {"a_c": details("sha256:new", "me/app", NEW), "b_c": details("sha256:old", "me/app", OLD)}
    docker = ImageDocker({"a": "me/app:1", "b": "me/app:1"}, run, local={"me/app:1": details("sha256:new", "me/app", NEW)})
    logs = []
    ops = Ops(settings, Store(settings.data_dir), logs.append, docker=docker)
    assert ops.pull_images("me/app:1") is True
    line = next(x for x in logs if x.startswith("Pulled and restarted"))
    assert line.startswith("Pulled and restarted: b;") and "left running: a" in line



# -- review round 20 ---------------------------------------------------------------------

def test_a_pinned_pull_that_leaves_another_digest_running_fails(settings):
    ref = "mariadb@" + NEW
    run = {"db_c": details("sha256:m", "mariadb", OLD)}  # the compose file went back to OLD just before up
    docker = ImageDocker({"db": ref}, run)
    ops = Ops(settings, Store(settings.data_dir), print, docker=docker)
    assert ops.pull_images(ref) is False


def test_a_failed_image_check_never_announces_the_rows_it_kept(settings):
    store = Store(settings.data_dir)
    settings.discord_webhook_url = "https://discord.example/hook"
    sent = []
    snap = {"repos": [], "images": [image_row(images.UPDATE)], "images_error": "images not checked: docker is down",
            "started_at": time.time()}
    assert notify.notify(settings, store, snap, print, sender=lambda u, t: sent.append(t)) == 0 and sent == []


def test_a_redirect_within_the_same_host_keeps_the_token(monkeypatch):
    import controllerd.registry as registry

    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/repos/old/name/releases":
                self.send_response(301)
                self.send_header("Location", "/repos/new/name/releases")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            seen[self.path] = self.headers.get("Authorization")
            body = b"[]"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _request(f"http://127.0.0.1:{server.server_port}/repos/old/name/releases", headers={"Authorization": "Bearer t"})
    finally:
        server.shutdown()
    assert seen == {"/repos/new/name/releases": "Bearer t"}


def test_a_comparison_github_cant_make_yet_is_asked_again():
    gh = FakeGitHub({"o/r": [rel("v2.0.0"), rel("v1.0.0")]}, compare=None)
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1.0.0", "revision": "a" * 40},
                          {"version": "2.0.0", "revision": "b" * 40})
    assert not cl["complete"]


def test_a_tag_rolled_back_since_the_check_isnt_called_newer(settings):
    run = {"db_c": details("sha256:m", "mariadb", OLD)}
    store = Store(settings.data_dir)
    store.save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images_error": "",
                         "images": [image_row(images.UPDATE, digest=NEW)]})
    rolled = "sha256:" + "c" * 64
    docker = ImageDocker({"db": "mariadb:10.11"}, run, local={"mariadb:10.11": details("sha256:back", "mariadb", rolled)})
    logs = []
    Ops(settings, store, logs.append, docker=docker).pull_images("mariadb:10.11")
    note = next(x for x in logs if x.startswith("Note:"))
    assert "newer than the changelog" not in note and "rolled back" in note



# -- review round 21 ---------------------------------------------------------------------

def test_a_stable_upgrade_skips_releases_github_marks_as_prereleases():
    releases = [rel("v3.0.0"), rel("v2.0.0", pre=True), rel("v1.5.0"), rel("v1.0.0")]
    picked, _ = images.pick_releases(releases, {"version": "1.0.0"}, {"version": "3.0.0"})
    assert [r["tag_name"] for r in picked] == ["v3.0.0", "v1.5.0"]


def test_an_rc_install_never_shows_older_maintenance_releases():
    t = lambda *d: time.mktime((*d, 0, 0, 0, 0, 0, 0))  # noqa: E731
    releases = [rel("v2.0.0", "2026-11-01T00:00:00Z"), rel("v0.9.9", "2026-10-01T00:00:00Z"),
                rel("v1.0.0", "2026-08-01T00:00:00Z"), rel("v1.0.0-rc1", "2026-07-01T00:00:00Z")]
    picked, _ = images.pick_releases(releases, {"version": "1.0.0-rc1", "created": t(2026, 7, 2)},
                                     {"version": "2.0.0", "created": t(2026, 11, 2)})
    assert "v0.9.9" not in [r["tag_name"] for r in picked] and "v2.0.0" in [r["tag_name"] for r in picked]


def test_a_variant_tag_with_unknown_installed_labels_still_matches_by_date():
    t = lambda *d: time.mktime((*d, 0, 0, 0, 0, 0, 0))  # noqa: E731
    releases = [rel("v2.0.0", "2026-11-01T00:00:00Z"), rel("v1.0.0", "2026-01-01T00:00:00Z")]
    picked, _ = images.pick_releases(releases, {"version": "", "created": t(2026, 6, 1)},
                                     {"version": "2.0.0-alpine", "created": t(2026, 11, 2)})
    assert [r["tag_name"] for r in picked] == ["v2.0.0"]



# -- changelogs from the tag list ------------------------------------------------------------

def _cl(gh, old, new, repo="o/r"):
    return images.changelog(images._GitHubCache(gh), f"https://github.com/{repo}", {"version": old}, {"version": new})


def test_an_rc_upgrade_whose_target_isnt_tagged_yet_shows_the_rcs_between():
    gh = FakeGitHub({"o/r": [rel("v1.0.0-rc2", pre=True), rel("v1.0.0-rc1", pre=True), rel("v0.9.0")]})
    cl = _cl(gh, "1.0.0-rc1", "1.0.0-rc3")
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0-rc2"]
    assert not cl["complete"] and any("isn't tagged" in n for n in cl["notes"])


def test_a_stable_to_rc_upgrade_keeps_the_stable_releases_between():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-rc1", pre=True), rel("v2.0.0-beta1", pre=True), rel("v1.6.0-rc1", pre=True),
                             rel("v1.5.0"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "2.0.0-rc1")
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0-rc1", "v2.0.0-beta1", "v1.5.0"] and cl["complete"]


def test_a_release_past_the_newest_page_is_found_by_its_tag(monkeypatch):
    monkeypatch.setattr(images, "MAX_RELEASE_PAGES", 1)
    page_one = [rel("v3.1.0"), rel("v2.2.1"), rel("v2.2.0")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(97)]
    gh = FakeGitHub({"o/r": page_one + [rel("v3.0.0", body="Big one")]})
    cl = _cl(gh, "2.2.1", "3.1.0")
    assert [r["tag"] for r in cl["releases"]] == ["v3.1.0", "v3.0.0"] and cl["releases"][1]["body"] == "Big one"
    assert cl["complete"] and not any("may be missing" in n for n in cl["notes"])


def test_tags_without_releases_are_listed_as_tags():
    gh = FakeGitHub({"o/r": []}, tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0", "latest"]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert [(r["tag"], r["tag_only"]) for r in cl["releases"]] == [("v1.2.0", True), ("v1.1.0", True)]
    assert cl["releases"][0]["url"] == "https://github.com/o/r/tree/v1.2.0"
    # (review r1) Not complete: the target's first release may still go up.
    assert not cl["complete"]


def test_a_tag_whose_release_isnt_up_yet_is_asked_again():
    gh = FakeGitHub({"o/r": [rel("v1.1.0"), rel("v1.0.0")]}, tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0"]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert [(r["tag"], r["tag_only"]) for r in cl["releases"]] == [("v1.2.0", True), ("v1.1.0", False)]
    assert not cl["complete"]


def test_a_stable_image_skips_releases_github_flags_but_never_its_own():
    gh = FakeGitHub({"o/r": [rel("v3.0.0", pre=True), rel("v2.0.0", pre=True), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "3.0.0")
    assert [r["tag"] for r in cl["releases"]] == ["v3.0.0"]


def test_release_lookups_by_tag_are_bounded(monkeypatch):
    monkeypatch.setattr(images, "MAX_LOOKUPS", 3)
    newest = [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(100)]
    gh = FakeGitHub({"o/r": newest}, tags={"o/r": [f"v1.{i}.0" for i in range(10)]})
    cl = _cl(gh, "1.0.0", "1.9.0")
    assert len(cl["releases"]) == 9 and gh.calls == 1 + 3 and not cl["complete"]


def test_an_unreadable_tag_list_falls_back_to_the_release_list():
    gh = FakeGitHub({"o/r": [rel("v1.1.0"), rel("v1.0.0")]}, tags=UNREADABLE)
    cl = _cl(gh, "1.0.0", "1.1.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.1.0"] and any("tag list" in n for n in cl["notes"])


def test_moving_labels_never_read_the_tag_list():
    gh = FakeGitHub({"o/r": [rel("v1.1.0")]})
    _cl(gh, "latest", "latest")
    _cl(gh, "main", "develop")
    assert gh.tag_calls == 0


def _git_server(answer, status=200):
    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen["path"] = self.path
            seen["headers"] = dict(self.headers)
            seen["body"] = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


@pytest.fixture
def local_http(monkeypatch):
    """The real _request, for tests against a server on 127.0.0.1 only."""
    from controllerd import registry

    monkeypatch.setattr(registry, "_request", _request)


def _pkts(*lines):
    return b"".join(b"%04x" % (len(x) + 4) + x for x in lines) + b"0000"


def test_the_tag_list_is_read_with_git_protocol_v2(local_http):
    from controllerd import registry

    oid = b"a" * 40
    commit = b"c" * 40
    server, seen = _git_server(_pkts(oid + b" refs/tags/v1.0.0\n", oid + b" refs/tags/v1.1.0 peeled:" + commit + b"\n"))
    try:
        gh = GitHub()
        gh.GIT = f"http://127.0.0.1:{server.server_port}"
        # (tag-list r12) Each tag with its commit: an annotated tag's peeled one.
        assert gh.tags("o/r") == {"v1.0.0": "a" * 40, "v1.1.0": "c" * 40}
    finally:
        server.shutdown()
    assert seen["path"] == "/o/r.git/git-upload-pack" and seen["headers"]["Git-Protocol"] == "version=2"
    assert registry._pkt_lines(seen["body"][seen["body"].index(b"0001") + 4:]) == ["peel", "ref-prefix refs/tags/"]
    assert seen["body"].startswith(b"0014command=ls-refs\n")


@pytest.mark.parametrize("answer,status", [
    (b"Repository not found.", 401),
    (_pkts(b"ERR upload-pack: not our ref"), 200),
    (b"0032" + b"a" * 40 + b" refs/heads/main", 200),  # no flush: cut short
    (_pkts(b"version 2\n"), 200),  # not a ref line: the server didn't speak v2
])
def test_a_tag_list_that_isnt_one_is_an_error(answer, status, local_http):
    server, _ = _git_server(answer, status)
    try:
        gh = GitHub()
        gh.GIT = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(RegistryError):
            gh.tags("o/r")
    finally:
        server.shutdown()


def test_an_abbreviated_variant_tag_takes_its_whole_line():
    tags = ["v7.4.2", "v8.0.0", "8.0.1", "8.2.0", "8.2.0-rc1", "9.0.0", "7.4.3"]
    gh = FakeGitHub({"redis/redis": [rel(t) for t in ("8.2.0", "8.0.1", "8.0.0")]}, tags={"redis/redis": tags})
    cl = _cl(gh, "7-alpine", "8-alpine", repo="redis/redis")
    assert [r["tag"] for r in cl["releases"]] == ["8.2.0", "8.0.1", "v8.0.0"]
    assert not any("isn't tagged" in n for n in cl["notes"])  # 8-alpine is no tag of its own


def test_versions_the_repo_doesnt_tag_get_one_note():
    gh = FakeGitHub({}, tags={"o/r": ["mariadb-11.4.5", "mariadb-11.4.6"]})
    cl = _cl(gh, "11.4.5", "11.4.6")
    assert cl["releases"] == [] and cl["notes"] == ["No tags of o/r found between these versions"] and not cl["complete"]


def test_a_moving_major_tag_is_no_version_between():
    tags = ["7", "6", "6.4.4.10685-ls325", "6.4.4.10685-ls326", "7.0.3.10918-ls330"]
    gh = FakeGitHub({}, tags={"o/r": tags})
    cl = _cl(gh, "6.4.4.10685-ls325", "7.0.3.10918-ls330")
    assert [r["tag"] for r in cl["releases"]] == ["7.0.3.10918-ls330", "6.4.4.10685-ls326"]
    cl = _cl(gh, "6.4.4.10685-ls325", "7.0.4.11000-ls331")  # not tagged yet
    assert "7" not in [r["tag"] for r in cl["releases"]]



# -- tag-list review round 1 ---------------------------------------------------------------

def test_a_release_list_and_its_completeness_are_read_together():
    cache = images._GitHubCache(FakeGitHub({"o/r": [rel("v1.1.0")]}))
    rels, every = cache.release_list("o/r")
    assert [r["tag_name"] for r in rels] == ["v1.1.0"] and every is True


def test_workers_asking_for_one_tag_make_one_request():
    started = threading.Event()

    class Slow(FakeGitHub):
        def release(self, repo, tag):
            started.set()
            time.sleep(0.2)
            return super().release(repo, tag)

    gh = Slow({"o/r": [rel("v1.0.0")]})
    cache = images._GitHubCache(gh)
    threads = [threading.Thread(target=cache.release, args=("o/r", "v1.0.0")) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert gh.calls == 1


def test_every_spelling_of_an_older_version_is_looked_up(monkeypatch):
    newest = [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(100)]
    gh = FakeGitHub({"o/r": newest + [rel("v1.1.0", body="old notes")]}, tags={"o/r": ["1.0.0", "1.1.0", "v1.1.0", "1.2.0"]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    older = next(r for r in cl["releases"] if r["tag"] in ("1.1.0", "v1.1.0"))
    assert older["body"] == "old notes" and not older["tag_only"]


def test_moving_major_tags_never_stand_for_the_target():
    gh = FakeGitHub({"redis/redis": [rel("v8.1.0"), rel("v8.0.0")]}, tags={"redis/redis": ["7", "8", "v8.0.0", "v8.1.0", "v7.4.0"]})
    cl = _cl(gh, "7-alpine", "8-alpine", repo="redis/redis")
    assert [r["tag"] for r in cl["releases"]] == ["v8.1.0", "v8.0.0"]


def test_tags_past_the_lookup_limit_make_no_claim(monkeypatch):
    monkeypatch.setattr(images, "MAX_LOOKUPS", 2)
    newest = [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(100)]
    gh = FakeGitHub({"o/r": newest + [rel("v1.3.0"), rel("v1.2.0"), rel("v1.1.0")]},
                    tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0", "v1.3.0"]})
    cl = _cl(gh, "1.0.0", "1.3.0")
    last = cl["releases"][-1]
    assert last["tag"] == "v1.1.0" and not last["tag_only"] and last["unresolved"]
    assert not cl["complete"] and any("weren't looked up" in n for n in cl["notes"])


def test_a_recent_tag_in_between_without_its_release_is_asked_again():
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    gh = FakeGitHub({"o/r": [rel("v1.2.0", now), rel("v1.0.0", "2026-01-01T00:00:00Z")]},
                    tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0"]})
    assert not _cl(gh, "1.0.0", "1.2.0")["complete"]
    gh = FakeGitHub({"o/r": [rel("v1.2.0", "2026-02-01T00:00:00Z"), rel("v1.0.0", "2026-01-01T00:00:00Z")]},
                    tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0"]})
    # (review r6) Not even long after the target: tags carry no date, and
    # v1.1.0 may be a maintenance tag pushed today, its release still to come.
    assert not _cl(gh, "1.0.0", "1.2.0")["complete"]


def test_a_tag_list_outage_is_never_kept_for_good():
    gh = FakeGitHub({"o/r": [rel("v1.1.0"), rel("v1.0.0")]}, tags={"o/r": RegistryError("github.com: timeout")})
    cl = _cl(gh, "1.0.0", "1.1.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.1.0"] and not cl["complete"]
    private = FakeGitHub({"o/r": [rel("v1.1.0"), rel("v1.0.0")]}, tags={"o/r": NotPublic("GitHub: no tag list (HTTP 401)")})
    assert _cl(private, "1.0.0", "1.1.0")["complete"]



# -- tag-list review round 2 ---------------------------------------------------------------

def test_an_rc_variant_to_its_release_finds_the_variant_tag():
    gh = FakeGitHub({"o/r": [rel("1.0.0-alpine"), rel("1.0.0-rc1-alpine", pre=True)]})
    cl = _cl(gh, "1.0.0-rc1-alpine", "1.0.0-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["1.0.0-alpine"] and cl["complete"]


def test_a_failed_older_lookup_keeps_what_was_found():
    class Flaky(FakeGitHub):
        def release(self, repo, tag):
            raise RegistryError("GitHub: HTTP 503")

    newest = [rel("v1.2.0", body="target notes")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(99)]
    gh = Flaky({"o/r": newest + [rel("v1.1.0")]}, tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0"]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.2.0", "v1.1.0"] and cl["releases"][0]["body"] == "target notes"
    assert cl["releases"][1]["unresolved"] and not cl["releases"][1]["tag_only"]
    assert "503" in cl["error"] and not cl["complete"]


def test_a_403_on_the_tag_list_is_an_outage_not_private(local_http):
    server, _ = _git_server(b"slow down", 403)
    try:
        gh = GitHub()
        gh.GIT = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(RegistryError) as err:
            gh.tags("o/r")
    finally:
        server.shutdown()
    assert not isinstance(err.value, NotPublic)



# -- tag-list review round 3 ---------------------------------------------------------------

def test_prereleases_with_a_variant_step_through_their_rcs():
    tags = ["v1.0.0-beta1-alpine", "v1.0.0-beta2-alpine", "v1.0.0-rc1-alpine", "v1.0.0-beta2", "v0.9.0"]
    cl = _cl(FakeGitHub({}, tags={"o/r": tags}), "1.0.0-beta1-alpine", "1.0.0-rc1-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0-rc1-alpine", "v1.0.0-beta2-alpine"]


def test_endpoints_that_are_tags_compare_in_full():
    gh = FakeGitHub({}, tags={"o/r": ["1.0", "1.0.1", "1.0.2"]})
    assert [r["tag"] for r in _cl(gh, "1.0", "1.0.1")["releases"]] == ["1.0.1"]
    gh = FakeGitHub({}, tags={"o/r": ["1.9.9", "2.0", "2.0.1"]})
    assert [r["tag"] for r in _cl(gh, "1.9.9", "2.0")["releases"]] == ["2.0"]


def test_a_failed_release_page_still_lists_the_versions_between():
    class Down(FakeGitHub):
        def releases(self, repo, per_page=100, page=1):
            raise RegistryError("GitHub: HTTP 503")

    cl = _cl(Down({}, tags={"o/r": ["v1.0.0", "v1.1.0", "v1.2.0"]}), "1.0.0", "1.2.0")
    assert [(r["tag"], r["unresolved"]) for r in cl["releases"]] == [("v1.2.0", True), ("v1.1.0", True)]
    assert "503" in cl["error"] and not cl["complete"]


def test_a_same_host_redirect_repeats_the_post(local_http):
    from controllerd import registry

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.path, body[:20]))
            if self.path.startswith("/old/"):
                self.send_response(301)
                self.send_header("Location", "/new/r.git/git-upload-pack")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            answer = _pkts(b"a" * 40 + b" refs/tags/v1.0.0\n")
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        gh = GitHub()
        gh.GIT = f"http://127.0.0.1:{server.server_port}"
        assert list(gh.tags("old/r")) == ["v1.0.0"]
    finally:
        server.shutdown()
    assert [p for p, _ in seen] == ["/old/r.git/git-upload-pack", "/new/r.git/git-upload-pack"]
    assert seen[1][1].startswith(b"0014command=ls-refs")
    assert registry  # (imported for local_http)



# -- tag-list review round 4 ---------------------------------------------------------------

def test_a_prerelease_target_with_build_metadata_is_found():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-rc1+build.1", pre=True), rel("v1.5.0"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "2.0.0-rc1+build.1")
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0-rc1+build.1", "v1.5.0"] and cl["complete"]


def test_a_shape_change_never_takes_later_builds_of_the_target():
    tags = ["6.4.4.10685-ls325", "7.0.3-ls329", "7.0.3-ls330", "7.0.3-ls331"]
    gh = FakeGitHub({"o/r": [rel(t) for t in reversed(tags)]})
    cl = _cl(gh, "6.4.4.10685-ls325", "7.0.3-ls330")
    assert [r["tag"] for r in cl["releases"]] == ["7.0.3-ls330", "7.0.3-ls329"]


def test_completeness_follows_the_targets_own_release_not_the_first_listed():
    # The target's release has no notes yet; an older one with notes must not stand in for it.
    gh = FakeGitHub({"o/r": [rel("v2.0.0", body=""), rel("v1.5.0", "2026-01-02T00:00:00Z"), rel("v1.0.0")]})
    assert not _cl(gh, "1.0.0", "2.0.0")["complete"]



# -- tag-list review round 5 ---------------------------------------------------------------

def test_another_build_of_the_target_never_stands_in_for_it():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-rc1+build.2", body="", pre=True), rel("v2.0.0-rc1+build.1", body="b1", pre=True),
                             rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "2.0.0-rc1+build.2")
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0-rc1+build.2"] and not cl["complete"]


@pytest.mark.parametrize("target", ["2.0.0-rc.1.123", "2.0.0-rc1-linux-amd64"])
def test_dotted_and_platform_prerelease_targets_are_found(target):
    gh = FakeGitHub({"o/r": [rel("v" + target, pre=True), rel("v2.0.0-rc.1.100", pre=True), rel("v1.5.0"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", target)
    tags = [r["tag"] for r in cl["releases"]]
    assert tags[0] == "v" + target and "v1.5.0" in tags and cl["complete"]


def test_integer_release_numbers_are_versions():
    gh = FakeGitHub({"o/r": [rel("124"), rel("123")]})
    assert [r["tag"] for r in _cl(gh, "123", "124")["releases"]] == ["124"]



# -- tag-list review round 6 ---------------------------------------------------------------

def test_a_label_with_build_metadata_finds_its_plain_tag():
    gh = FakeGitHub({"o/r": [rel("v2.0.0", body="two"), rel("v1.5.0"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "2.0.0+build.1")
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0", "v1.5.0"] and cl["complete"]
    assert not any("isn't tagged" in n for n in cl["notes"])



# -- tag-list review round 7 ---------------------------------------------------------------

def test_a_tagged_variant_stays_when_the_target_isnt_tagged_yet():
    gh = FakeGitHub({}, tags={"o/r": ["v1.0.0-alpine", "v1.1.0-alpine", "v1.1.0"]})
    cl = _cl(gh, "1.0.0-alpine", "1.2.0-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["v1.1.0-alpine"] and any("isn't tagged" in n for n in cl["notes"])


def test_integer_versions_the_labels_name_are_releases_not_moving_tags():
    gh = FakeGitHub({"o/r": [rel("v2.1"), rel("v2", body="two"), rel("v1.1"), rel("v1")]})
    cl = _cl(gh, "1", "2")
    assert [r["tag"] for r in cl["releases"]][0] == "v2" and "v2.1" not in [r["tag"] for r in cl["releases"]]



# -- tag-list review round 8 ---------------------------------------------------------------

def test_a_stable_spelling_of_a_version_wins_over_a_prerelease_one():
    gh = FakeGitHub({"o/r": [rel("v1.2.0"), rel("v1.1.0", body="stable"), rel("1.1.0", pre=True), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert [r["body"] for r in cl["releases"]] == ["notes", "stable"]


def test_a_variant_prerelease_tag_doesnt_hide_the_plain_versions():
    gh = FakeGitHub({"o/r": [rel("v1.2.0"), rel("v1.1.0"), rel("v1.1.0-rc1-alpine", pre=True), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0-alpine", "1.2.0-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["v1.2.0", "v1.1.0"]


def test_a_newer_image_tag_names_its_line_not_the_moving_git_tag():
    gh = FakeGitHub({"o/r": [rel("v8.1.0"), rel("v8.0.0"), rel("v7.4.0")]}, tags={"o/r": ["7", "8", "v7.4.0", "v8.0.0", "v8.1.0"]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "7", "image_tag": True},
                          {"version": "8", "image_tag": True})
    assert [r["tag"] for r in cl["releases"]] == ["v8.1.0", "v8.0.0"]


def test_a_prerelease_with_a_numeric_suffix_is_found():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-rc1-123", pre=True), rel("v1.5.0"), rel("v1.0.0")]})
    assert [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0-rc1-123")["releases"]] == ["v2.0.0-rc1-123", "v1.5.0"]



# -- tag-list review round 9 ---------------------------------------------------------------

def test_a_stable_spelling_on_an_older_page_is_looked_up_past_a_prerelease_one():
    newest = [rel("v1.2.0"), rel("1.1.0", pre=True)] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(98)]
    gh = FakeGitHub({"o/r": newest + [rel("v1.1.0", body="stable"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert [r["body"] for r in cl["releases"]] == ["notes", "stable"]


def test_numbered_rc_builds_step_through():
    tags = ["v2.0.0-rc1-122", "v2.0.0-rc1-123", "v2.0.0-rc1-124", "v2.0.0-rc1-125"]
    gh = FakeGitHub({"o/r": [rel(t, pre=True) for t in reversed(tags)]})
    assert [r["tag"] for r in _cl(gh, "2.0.0-rc1-122", "2.0.0-rc1-124")["releases"]] == ["v2.0.0-rc1-124", "v2.0.0-rc1-123"]


def test_a_target_github_calls_a_prerelease_leaves_its_later_release_out():
    gh = FakeGitHub({"o/r": [rel("v2.0.0"), rel("v2.0.0-1", pre=True), rel("v1.5.0"), rel("v1.0.0")]})
    assert [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0-1")["releases"]] == ["v2.0.0-1", "v1.5.0"]



# -- tag-list review round 10 --------------------------------------------------------------

def test_a_prerelease_image_variant_steps_through_plain_upstream_rcs():
    gh = FakeGitHub({"o/r": [rel("v1.0.0-rc3", pre=True), rel("v1.0.0-rc2", pre=True), rel("v1.0.0-rc1", pre=True)]})
    cl = _cl(gh, "1.0.0-rc1-alpine", "1.0.0-rc3-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0-rc3", "v1.0.0-rc2"] and cl["complete"]
    cl = _cl(FakeGitHub({"o/r": [rel("v1.0.0-rc2", pre=True), rel("v1.0.0-rc1", pre=True)]}), "1.0.0-rc1-alpine", "1.0.0-rc3-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0-rc2"] and not cl["complete"]


def test_unmarked_prereleases_github_flags_keep_the_ones_between():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-3", pre=True), rel("v2.0.0-2", pre=True), rel("v2.0.0-1", pre=True)]})
    assert [r["tag"] for r in _cl(gh, "2.0.0-1", "2.0.0-3")["releases"]] == ["v2.0.0-3", "v2.0.0-2"]


def test_a_prerelease_spelling_past_the_lookup_limit_makes_no_claim(monkeypatch):
    monkeypatch.setattr(images, "MAX_LOOKUPS", 1)
    newest = [rel("v1.3.0"), rel("1.1.0", pre=True)] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(98)]
    gh = FakeGitHub({"o/r": newest + [rel("v1.2.0"), rel("v1.1.0"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "1.3.0")
    tags = [(r["tag"], r["unresolved"]) for r in cl["releases"]]
    assert len(tags) == 3 and tags[2][1] and not cl["complete"]



# -- tag-list review round 11 --------------------------------------------------------------

def test_the_targets_flag_is_read_from_any_of_its_spellings():
    newest = [rel("v2.0.0")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(99)]
    gh = FakeGitHub({"o/r": newest + [rel("v2.0.0-1", pre=True), rel("v1.0.0")]},
                    tags={"o/r": ["v1.0.0", "2.0.0-1", "v2.0.0-1", "v2.0.0"]})
    cl = _cl(gh, "1.0.0", "2.0.0-1")
    assert "v2.0.0" not in [r["tag"] for r in cl["releases"]]


def test_moving_minor_image_tags_take_their_patch_releases():
    gh = FakeGitHub({"o/r": [rel("v7.4.2"), rel("v7.4.1"), rel("v7.4.0"), rel("v7.2.3")]},
                    tags={"o/r": ["7.2", "7.4", "v7.2.3", "v7.4.0", "v7.4.1", "v7.4.2"]})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "7.2", "image_tag": True},
                          {"version": "7.4", "image_tag": True})
    assert [r["tag"] for r in cl["releases"]] == ["v7.4.2", "v7.4.1", "v7.4.0"]


def test_alphanumeric_prerelease_identifiers_are_found():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-rc.1.2a", pre=True), rel("v1.5.0"), rel("v1.0.0")]})
    assert [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0-rc.1.2a")["releases"]] == ["v2.0.0-rc.1.2a", "v1.5.0"]


def test_flagged_numbered_prereleases_keep_the_stable_versions_between():
    gh = FakeGitHub({"o/r": [rel("v3.0.0-1", pre=True), rel("v2.5.0"), rel("v2.0.0"), rel("v2.0.0-1", pre=True)]})
    assert [r["tag"] for r in _cl(gh, "2.0.0-1", "3.0.0-1")["releases"]] == ["v3.0.0-1", "v2.5.0", "v2.0.0"]



# -- tag-list review round 12 --------------------------------------------------------------

def test_a_short_tag_is_moving_only_when_it_shares_its_newest_versions_commit():
    rels = [rel("v3"), rel("v2.1"), rel("v2", body="two"), rel("v1")]
    releases_kept = FakeGitHub({"o/r": rels}, tags={"o/r": {"v1": "a" * 40, "v2": "b" * 40, "v2.1": "c" * 40, "v3": "d" * 40}})
    # (v2.1 has another shape than the tagged endpoints: left out either way.)
    assert [r["tag"] for r in _cl(releases_kept, "1", "3")["releases"]] == ["v3", "v2"]
    moving = FakeGitHub({"o/r": rels}, tags={"o/r": {"v1": "a" * 40, "v2": "c" * 40, "v2.1": "c" * 40, "v3": "d" * 40}})
    assert [r["tag"] for r in _cl(moving, "1", "3")["releases"]] == ["v3"]


def test_a_spelling_with_notes_wins_over_an_empty_one():
    # (1.1.0 sorts first: its empty release must not hide v1.1.0's notes)
    gh = FakeGitHub({"o/r": [rel("v1.2.0"), rel("1.1.0", "2026-01-02T00:00:00Z", body=""),
                             rel("v1.1.0", "2026-01-02T00:00:00Z", body="migration notes"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert cl["releases"][1]["body"] == "migration notes"



# -- tag-list review round 13 --------------------------------------------------------------

def test_a_short_release_sharing_an_older_versions_commit_isnt_moving():
    rels = [rel("v3"), rel("v2.1"), rel("v2", body="two"), rel("v2.0"), rel("v1")]
    gh = FakeGitHub({"o/r": rels}, tags={"o/r": {"v1": "a" * 40, "v2": "b" * 40, "v2.0": "b" * 40, "v2.1": "c" * 40,
                                                 "v3": "d" * 40}})
    assert "v2" in [r["tag"] for r in _cl(gh, "1", "3")["releases"]]


def test_an_empty_release_on_the_first_page_doesnt_stop_the_other_spelling():
    newest = [rel("v1.2.0"), rel("1.1.0", "2026-01-02T00:00:00Z", body="")] + \
        [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(98)]
    gh = FakeGitHub({"o/r": newest + [rel("v1.1.0", "2026-01-02T00:00:00Z", body="migration notes"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0", "1.2.0")
    assert cl["releases"][1]["body"] == "migration notes"


def test_a_stable_spelling_of_the_target_on_an_older_page_unflags_it():
    newest = [rel("2.0.0-1", pre=True), rel("v2.0.0")] + [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(98)]
    gh = FakeGitHub({"o/r": newest + [rel("v2.0.0-1"), rel("v1.0.0")]})
    assert "v2.0.0" in [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0-1")["releases"]]


def test_an_unnumbered_prerelease_comes_before_its_number_zero():
    gh = FakeGitHub({"o/r": [rel("v1.0.0-alpha.1", pre=True), rel("v1.0.0-alpha.0", pre=True), rel("v1.0.0-alpha", pre=True)]})
    assert [r["tag"] for r in _cl(gh, "1.0.0-alpha", "1.0.0-alpha.1")["releases"]] == ["v1.0.0-alpha.1", "v1.0.0-alpha.0"]



# -- tag-list review round 14 --------------------------------------------------------------

def test_a_short_tag_on_its_own_dot_zero_release_is_that_release():
    gh = FakeGitHub({"o/r": [rel("v3"), rel("v2", body="two"), rel("v1")]},
                    tags={"o/r": {"v1": "a" * 40, "v2": "b" * 40, "v2.0": "b" * 40, "v3": "d" * 40}})
    assert [r["tag"] for r in _cl(gh, "1", "3")["releases"]] == ["v3", "v2"]


def test_a_build_metadata_only_change_lists_nothing_new():
    gh = FakeGitHub({"o/r": [rel("v1.0.0"), rel("v0.9.0")]})
    cl = _cl(gh, "1.0.0+build.1", "1.0.0+build.2")
    assert cl["releases"] == [] and cl["complete"]


def test_a_prerelease_variant_with_build_metadata_steps_through_plain_rcs():
    gh = FakeGitHub({"o/r": [rel("v1.0.0-rc3", pre=True), rel("v1.0.0-rc2", pre=True), rel("v1.0.0-rc1", pre=True)]})
    cl = _cl(gh, "1.0.0-rc1-alpine+build.1", "1.0.0-rc3-alpine+build.2")
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0-rc3", "v1.0.0-rc2"]



# -- tag-list review round 15 --------------------------------------------------------------

def test_a_moving_image_tag_line_keeps_its_dot_zero_release():
    gh = FakeGitHub({"o/r": [rel("v8.0.0", body="eight"), rel("v7.4.0")]},
                    tags={"o/r": {"7": "a" * 40, "v7.4.0": "a" * 40, "8": "b" * 40, "v8.0.0": "b" * 40}})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "7", "image_tag": True},
                          {"version": "8", "image_tag": True})
    assert [r["tag"] for r in cl["releases"]] == ["v8.0.0"]


def test_alphanumeric_prerelease_identifiers_sort_after_numbers():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-rc.2a", pre=True), rel("v2.0.0-rc.2", pre=True), rel("v2.0.0-rc.1", pre=True),
                             rel("v1.0.0")]})
    assert [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0-rc.2a")["releases"]] == ["v2.0.0-rc.2a", "v2.0.0-rc.2", "v2.0.0-rc.1"]


def test_a_prerelease_variant_to_its_stable_variant_finds_the_plain_release():
    gh = FakeGitHub({"o/r": [rel("v1.0.0", body="final"), rel("v1.0.0-rc1", pre=True)]})
    cl = _cl(gh, "1.0.0-rc1-alpine", "1.0.0-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["v1.0.0"] and cl["complete"]



# -- tag-list review round 16 --------------------------------------------------------------

def test_a_variant_image_tag_line_keeps_its_dot_zero_release():
    gh = FakeGitHub({"o/r": [rel("v8.0.0", body="eight"), rel("v7.4.0")]},
                    tags={"o/r": {"7": "a" * 40, "v7.4.0": "a" * 40, "8": "b" * 40, "v8.0.0": "b" * 40}})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "7-alpine", "image_tag": True},
                          {"version": "8-alpine", "image_tag": True})
    assert [r["tag"] for r in cl["releases"]] == ["v8.0.0"]


def test_parallel_prerelease_channels_stay_apart():
    tags = ["v1.0.0-dev1", "v1.0.0-dev2", "v1.0.0-dev3", "v1.0.0-nightly2", "v1.0.0-canary2"]
    gh = FakeGitHub({"o/r": [rel(t, pre=True) for t in tags]})
    assert [r["tag"] for r in _cl(gh, "1.0.0-dev1", "1.0.0-dev3")["releases"]] == ["v1.0.0-dev3", "v1.0.0-dev2"]



# -- tag-list review round 17 --------------------------------------------------------------

def test_an_abbreviated_variant_label_names_its_line():
    gh = FakeGitHub({"o/r": [rel("v8.0.0", body="eight"), rel("v7.4.0")]},
                    tags={"o/r": {"7": "a" * 40, "v7.4.0": "a" * 40, "8": "b" * 40, "v8.0.0": "b" * 40}})
    assert [r["tag"] for r in _cl(gh, "7-alpine", "8-alpine")["releases"]] == ["v8.0.0"]


def test_a_stable_variant_with_build_metadata_finds_its_plain_tag():
    gh = FakeGitHub({"o/r": [rel("v2.0.0", body="two"), rel("v1.5.0"), rel("v1.0.0")]})
    cl = _cl(gh, "1.0.0-alpine+build.1", "2.0.0-alpine+build.2")
    assert [r["tag"] for r in cl["releases"]] == ["v2.0.0", "v1.5.0"] and cl["complete"]
    assert not any("isn't tagged" in n for n in cl["notes"])


def test_a_stable_installed_package_release_keeps_its_version_behind_it():
    gh = FakeGitHub({"o/r": [rel("v3.0.0-1", pre=True), rel("v2.5.0"), rel("v2.0.0-1"), rel("v2.0.0")]})
    assert [r["tag"] for r in _cl(gh, "2.0.0-1", "3.0.0-1")["releases"]] == ["v3.0.0-1", "v2.5.0"]



# -- tag-list review round 18 --------------------------------------------------------------

def test_a_fixed_integer_image_tag_keeps_its_own_release():
    gh = FakeGitHub({"o/r": [rel("v2.1"), rel("v2", body="two"), rel("v1.1"), rel("v1")]},
                    tags={"o/r": {"v1": "a" * 40, "v1.1": "b" * 40, "v2": "c" * 40, "v2.1": "d" * 40}})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1", "image_tag": True},
                          {"version": "2", "image_tag": True})
    assert [r["tag"] for r in cl["releases"]] == ["v2"]


def test_the_installed_versions_stable_spelling_on_an_older_page_is_found():
    newest = [rel("v3.0.0-1", pre=True), rel("2.0.0-1", pre=True), rel("v2.5.0"), rel("v2.0.0")] + \
        [rel(f"v9.0.0-nightly.{i}", pre=True) for i in range(96)]
    gh = FakeGitHub({"o/r": newest + [rel("v2.0.0-1")]})
    assert "v2.0.0" not in [r["tag"] for r in _cl(gh, "2.0.0-1", "3.0.0-1")["releases"]]



# -- tag-list review round 19 --------------------------------------------------------------

def test_a_flagged_numbered_prerelease_from_stable_keeps_its_earlier_builds():
    gh = FakeGitHub({"o/r": [rel("v2.0.0-3", pre=True), rel("v2.0.0-2", pre=True), rel("v2.0.0-1", pre=True), rel("v1.0.0")]})
    assert [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0-3")["releases"]] == ["v2.0.0-3", "v2.0.0-2", "v2.0.0-1"]


def test_build_metadata_never_makes_a_stable_image_a_prerelease():
    gh = FakeGitHub({"o/r": [rel("v2.0.0"), rel("v1.5.0", pre=True), rel("v1.2.0"), rel("v1.0.0")]})
    assert [r["tag"] for r in _cl(gh, "1.0.0", "2.0.0+dev.1")["releases"]] == ["v2.0.0", "v1.2.0"]


def test_a_lagging_moving_line_tag_still_names_its_line():
    gh = FakeGitHub({"o/r": [rel("v8.1.0"), rel("v8.0.0"), rel("v7.4.0")]},
                    tags={"o/r": {"7": "a" * 40, "v7.4.0": "a" * 40, "8": "b" * 40, "v8.0.0": "b" * 40, "v8.1.0": "c" * 40}})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "7", "image_tag": True},
                          {"version": "8", "image_tag": True})
    assert [r["tag"] for r in cl["releases"]] == ["v8.1.0", "v8.0.0"]



# -- tag-list review round 20 --------------------------------------------------------------

def test_notes_under_a_moving_alias_reach_the_version_on_its_commit():
    gh = FakeGitHub({"o/r": [rel("v2", body="migration notes"), rel("v1")]},
                    tags={"o/r": {"v1": "a" * 40, "v1.0": "a" * 40, "v2": "b" * 40, "v2.0": "b" * 40}})
    cl = images.changelog(images._GitHubCache(gh), "https://github.com/o/r", {"version": "1", "image_tag": True},
                          {"version": "2", "image_tag": True})
    assert [r["body"] for r in cl["releases"]] == ["migration notes"]


def test_summaries_count_versions_not_releases(settings):
    row = image_row(images.UPDATE)
    row["changelog"] = {"from": "1.0.0", "to": "1.2.0", "releases": [{"tag": "v1.2.0", "tag_only": True},
                                                                      {"tag": "v1.1.0", "tag_only": True}]}
    line = notify._state_line(row)
    assert "2 version(s)" in line and "release(s)" not in line
