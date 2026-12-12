import html
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from controllerd.auth import Users
from controllerd.ops import Ops
from controllerd.store import Store
from controllerd.web import create_app

PASSWORD = "a long enough password"


@pytest.fixture
def docker(docker_for):
    return docker_for()


@pytest.fixture
def app(settings, docker):
    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)

    def ops_factory(ctx):
        return Ops(settings, Store(settings.data_dir), ctx.log, docker=docker, cancel=ctx.cancel)

    return create_app(settings, ops_factory=ops_factory, start_scheduler=False)


@pytest.fixture
def client(app):
    with TestClient(app, base_url="http://testserver") as c:
        yield c


def login_csrf(client):
    page = client.get("/login")
    return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)


def login(client, password=PASSWORD, username="zach"):
    return client.post("/login", data={"username": username, "password": password, "csrf": login_csrf(client)}, follow_redirects=False)


def page_csrf(client):
    return re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").text).group(1)


def wait_job(client, job_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()["job"]
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_dashboard_requires_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/partials/repos").status_code == 401
    assert client.post("/api/check").status_code == 401


def test_login_page_and_security_headers(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert "Sign in" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"


def test_login_flow_and_logout(client):
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert "Built from source" in client.get("/").text
    client.post("/logout", data={"csrf": page_csrf(client)})
    assert client.get("/", follow_redirects=False).status_code == 303


def test_login_rejects_wrong_password_and_missing_csrf(client):
    assert login(client, password="wrong password here").status_code == 401
    r = client.post("/login", data={"username": "zach", "password": PASSWORD, "csrf": "forged"})
    assert r.status_code == 400
    assert client.get("/", follow_redirects=False).status_code == 303


def test_login_rate_limit(client):
    for _ in range(5):
        assert login(client, password="wrong password here").status_code == 401
    r = login(client)  # even the right password waits now
    assert r.status_code == 429
    assert "Too many attempts" in r.text


def test_password_change_signs_out_sessions(client, settings):
    login(client)
    assert client.get("/", follow_redirects=False).status_code == 200
    Users(Store(settings.data_dir)).set_password("zach", "a brand new long password")
    assert client.get("/", follow_redirects=False).status_code == 303


def test_api_requires_csrf_header(client):
    login(client)
    assert client.post("/api/check").status_code == 403
    assert client.post("/api/check", headers={"X-CSRF-Token": "nope"}).status_code == 403


def test_cross_origin_post_refused(client):
    login(client)
    token = page_csrf(client)
    r = client.post("/api/check", headers={"X-CSRF-Token": token, "Origin": "https://evil.example"})
    assert r.status_code == 403


def test_check_job_runs_and_streams_log(client, upstream):
    upstream.push("app/x", "x", "feat: shiny")
    login(client)
    token = page_csrf(client)
    r = client.post("/api/check", headers={"X-CSRF-Token": token})
    assert r.status_code == 202
    job = wait_job(client, r.json()["job"]["id"])
    assert job["status"] == "succeeded"
    stream = client.get(f"/api/jobs/{job['id']}/stream").text
    assert "Checked 1 repos" in stream and "event: done" in stream
    repos = client.get("/partials/repos").text
    assert "Pull &amp; build" in repos and "feat: shiny" in repos


def test_repo_update_job_builds(client, upstream, docker, checkout):
    upstream.push("web/x", "x")
    login(client)
    token = page_csrf(client)
    wait_job(client, client.post("/api/check", headers={"X-CSRF-Token": token}).json()["job"]["id"])
    r = client.post("/api/repo/update", json={"repo": str(checkout)}, headers={"X-CSRF-Token": token})
    assert r.status_code == 202
    job = wait_job(client, r.json()["job"]["id"])
    assert job["status"] == "succeeded", client.get(f"/api/jobs/{job['id']}/log").text
    assert docker.builds == [["web"]]
    assert "Up to date" in client.get("/partials/repos").text


def test_repo_action_rejects_unknown_repo(client):
    login(client)
    token = page_csrf(client)
    r = client.post("/api/repo/build", json={"repo": "/etc"}, headers={"X-CSRF-Token": token})
    assert r.status_code == 404


def test_failed_build_marks_job_failed(client, upstream, docker, checkout):
    upstream.push("web/x", "x")
    docker.build_code = 2
    login(client)
    token = page_csrf(client)
    wait_job(client, client.post("/api/check", headers={"X-CSRF-Token": token}).json()["job"]["id"])
    job = wait_job(client, client.post("/api/repo/update", json={"repo": str(checkout)}, headers={"X-CSRF-Token": token}).json()["job"]["id"])
    assert job["status"] == "failed"
    assert "docker compose exited with 2" in client.get(f"/api/jobs/{job['id']}/log").text


def test_second_job_while_busy_is_refused(client, settings):
    login(client)
    token = page_csrf(client)
    with Store(settings.data_dir).run_lock():  # e.g. the CLI is running
        job = wait_job(client, client.post("/api/check", headers={"X-CSRF-Token": token}).json()["job"]["id"])
    assert job["status"] == "failed"
    assert "in progress" in job["summary"]


def test_stream_resumes_from_last_event_id(client, upstream):
    login(client)
    token = page_csrf(client)
    job = wait_job(client, client.post("/api/check", headers={"X-CSRF-Token": token}).json()["job"]["id"])
    full = client.get(f"/api/jobs/{job['id']}/stream").text
    ids = re.findall(r"^id: (\d+)$", full, re.M)
    assert len(ids) >= 3
    resumed = client.get(f"/api/jobs/{job['id']}/stream", headers={"Last-Event-ID": ids[1]}).text
    first_lines = re.findall(r"^data: (.*)$", full, re.M)
    resumed_lines = re.findall(r"^data: (.*)$", resumed, re.M)
    assert resumed_lines == first_lines[2:]
    assert "event: done" in resumed


def test_healthz(client):
    assert client.get("/healthz").text == "ok"


def test_the_console_shows_its_version_linked_to_the_release(client):
    from controllerd import __version__

    release = f"https://github.com/zarmstrong/controllerd/releases/tag/v{__version__}"
    login(client)
    page = client.get("/").text
    chip = re.search(r'<a class="version-chip"[^>]*>.*?</a>', page, re.S).group(0)
    assert f'href="{release}"' in chip and f"<span>v{__version__}</span>" in chip
    assert 'rel="noopener noreferrer"' in chip
    client.post("/logout", data={"csrf": page_csrf(client)})
    assert f'href="{release}"' in client.get("/login").text


def test_phone_top_bar_makes_room_for_the_version_chip():
    # (review r1) At 320px the logo, name, version chip and Sign out don't fit in
    # one row: the chip ran under Sign out. Measured in headless Chromium:
    # without the name the chip ends at 134px and Sign out starts at 207px.
    from controllerd import web

    css = (Path(web.__file__).parent / "static" / "app.css").read_text()
    assert "@media (max-width: 440px) { .whoami { display: none; } }" in css
    assert "@media (max-width: 380px) { .topbar .brand-name { display: none; } }" in css
    # (review r2) Above 440px a long user name ran into the chip instead: the
    # brand and Sign out keep their size and the name is cut short. A sweep of
    # 300-1500px in headless Chromium with a 40-character name found no overlap.
    assert ".topbar .brand, .topbar-right form { flex: none; }" in css
    rule = re.search(r"^\.whoami \{([^}]*)\}", css, re.M).group(1)
    assert all(d in rule for d in ("min-width: 0", "overflow: hidden", "text-overflow: ellipsis", "white-space: nowrap"))
    assert re.search(r"^\.topbar-right \{[^}]*min-width: 0", css, re.M)


def test_settings_panels_are_evenly_spaced_and_hide_an_empty_footer():
    # Only #sessions had a top margin, so the settings form and Two-factor
    # touched, Sessions sat 18px below Two-factor, and Recent activity touched
    # Sessions. Two-factor's footer holds only its hidden error line and drew an
    # empty bar. Measured in headless Chromium at 968px: gaps 18/18/18 and the
    # Two-factor footer at display:none until settings.js unhides the error.
    from controllerd import web

    css = (Path(web.__file__).parent / "static" / "app.css").read_text()
    assert ".settings-panel + .settings-panel { margin-top: 18px; }" in css
    assert "#sessions {" not in css
    assert ".settings-foot:has(> .alert[hidden]:only-child) { display: none; }" in css
    page = (Path(web.__file__).parent / "templates" / "settings.html").read_text()
    panels = re.findall(r'^  <(?:form|section) [^>]*class="panel settings-panel"', page, re.M)
    assert len(panels) == 4  # every top-level panel takes part in the spacing rule


def test_a_cut_short_user_name_is_readable_on_hover(client):
    login(client)
    assert '<span class="whoami" title="Signed in as zach">zach</span>' in client.get("/").text


def test_cli_prints_its_version(capsys):
    from controllerd import __version__
    from controllerd.cli import build_parser

    with pytest.raises(SystemExit) as exit_:
        build_parser().parse_args(["--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out.strip() == f"controllerd {__version__}"


def test_branding_assets_are_served(client):
    for path, kind in [("/favicon.ico", "image/x-icon"), ("/static/favicon-32.png", "image/png"),
                       ("/static/logo.png", "image/png"), ("/static/logo-wordmark.png", "image/png"),
                       ("/static/apple-touch-icon.png", "image/png")]:
        r = client.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith(kind), path
    page = client.get("/login").text
    assert "/static/favicon.ico" in page and "/static/logo-wordmark.png" in page



def test_static_assets_are_versioned_by_their_content(client, monkeypatch):
    import hashlib

    from controllerd import web

    static = Path(web.__file__).parent / "static"
    expected = hashlib.sha256(b"".join((static / n).read_bytes() for n in ("app.css", "app.js", "settings.js"))).hexdigest()[:12]
    page = client.get("/login").text
    # Not the package version: it stays the same across deploys, and a browser
    # holding an older app.css renders new markup unstyled.
    assert f"/static/app.css?v={expected}" in page


def test_the_images_tab_says_not_checked_before_the_first_image_check(client, settings):
    login(client)
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": []})
    tabs = client.get("/partials/tabs").text
    assert "not checked" in tabs
    Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [], "images": []})
    assert "not checked" not in client.get("/partials/tabs").text



def test_update_all_says_it_also_rebuilds_stale_services(client):
    # (review r1) update-all also picks repos whose services are only stale (state rebuild).
    login(client)
    page = client.get("/").text
    button = re.search(r'<button[^>]*data-endpoint="/api/update-all".*?</button>', page, re.S).group(0)
    assert "stale" in button and "restart" in button



def test_a_failed_or_disabled_image_check_isnt_zero_images(client, settings):
    # (review r2) engine.check_all saves an error and no rows when docker can't be read or checks are off.
    login(client)
    for error in ("images not checked: docker is down", "Registry images aren't checked (CONTROLLERD_CHECK_IMAGES=0)"):
        Store(settings.data_dir).save_snapshot({"checked_at": int(time.time()), "repos": [], "skipped": [],
                                                "images": [], "images_error": error})
        tabs = client.get("/partials/tabs").text
        assert "not checked" in tabs and "Images<span" not in tabs.replace("\n", "")
        assert html.unescape(tabs).count(error) == 1  # the reason, on hover
