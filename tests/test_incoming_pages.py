"""Incoming commits: every one is kept (up to a cap) and the console pages through them."""

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from conftest import commit, git

from controllerd import engine
from controllerd.engine import discover, inspect_repo
# The console fixtures (app, client, docker) come from test_web.
from test_web import app, client, docker, login, page_csrf, wait_job  # noqa: F401

NODE = shutil.which("node") or next(
    (str(p) for p in sorted(Path("/root/.nvm/versions/node").glob("*/bin/node"))), None
) if os.path.isdir("/root/.nvm/versions/node") else shutil.which("node")
APP_JS = Path(__file__).resolve().parent.parent / "src" / "controllerd" / "static" / "app.js"


def push_many(upstream, n):
    for i in range(n):
        commit(upstream.seed, "app/main.py", f"print({i})\n", f"feat: change {i}")
    git(upstream.seed, "push", "-q", "origin", upstream.branch)


def test_status_keeps_more_than_fifteen_incoming_commits(settings, docker_for, upstream):
    push_many(upstream, 23)
    repos, _ = discover(docker_for(), str(settings.repo_root))
    st, _ = inspect_repo(settings, repos[0], {}, fetch=True)
    assert st.behind == 23
    assert [c["subject"] for c in st.incoming] == [f"feat: change {i}" for i in reversed(range(23))]


def test_status_caps_incoming_commits(settings, docker_for, upstream, monkeypatch):
    monkeypatch.setattr(engine, "INCOMING_LIMIT", 4)
    push_many(upstream, 6)
    repos, _ = discover(docker_for(), str(settings.repo_root))
    st, _ = inspect_repo(settings, repos[0], {}, fetch=True)
    assert st.behind == 6 and len(st.incoming) == 4
    assert st.incoming[0]["subject"] == "feat: change 5"


def test_partial_lists_every_incoming_commit_as_a_paged_list(client, upstream):  # noqa: F811
    push_many(upstream, 23)
    login(client)
    r = client.post("/api/check", headers={"X-CSRF-Token": page_csrf(client)})
    assert wait_job(client, r.json()["job"]["id"])["status"] == "succeeded"
    html = client.get("/partials/repos").text
    assert "23 incoming commits" in html
    lists = re.findall(r'<ol data-paged="in:[^"]+" data-per-page="15">(.*?)</ol>', html, re.S)
    assert len(lists) == 1
    assert len(re.findall(r'<li data-sha="[0-9a-f]{40}">', lists[0])) == 23
    for i in range(23):
        assert f"feat: change {i}<" in lists[0]


SETUP = r"""
    const fs = require("fs");
    let focused = null, clickHandler = null, intervals = [], scrolled = 0;
    class El {
      constructor(tag, props) {
        this.tagName = tag.toUpperCase(); this.children = []; this.parentNode = null;
        this.dataset = {}; this.attrs = {}; this.hidden = false; this.disabled = false;
        this.className = ""; this.open = false; this._text = "";
        Object.assign(this, props || {});
        const self = this;
        this.classList = {contains: (c) => self.className.split(" ").includes(c), toggle() {}, add() {}, remove() {}};
      }
      get textContent() { return this._text; }
      set textContent(v) { this._text = v; this.children = []; }
      appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
      insertBefore(c, ref) {
        c.parentNode = this;
        const i = ref ? this.children.indexOf(ref) : -1;
        if (i < 0) this.children.push(c); else this.children.splice(i, 0, c);
        return c;
      }
      get nextElementSibling() { const s = this.parentNode.children; return s[s.indexOf(this) + 1] || null; }
      get previousElementSibling() { const s = this.parentNode.children; return s[s.indexOf(this) - 1] || null; }
      setAttribute(k, v) { this.attrs[k] = String(v); }
      getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
      focus() { focused = this; }
      getBoundingClientRect() { return {top: 0}; }
      addEventListener() {}
      all() { return this.children.flatMap((c) => [c, ...c.all()]); }
      matches(sel) {
        let m;
        if (sel === "ol[data-paged]") return this.tagName === "OL" && !!this.dataset.paged;
        if (sel === "details[open][data-key]") return this.tagName === "DETAILS" && this.open && !!this.dataset.key;
        if (sel === "details[data-key]") return this.tagName === "DETAILS" && !!this.dataset.key;
        if (sel === 'button[aria-current="page"]') return this.tagName === "BUTTON" && this.attrs["aria-current"] === "page";
        if ((m = /^button\[data-role="(\w+)"\]:not\(:disabled\)$/.exec(sel)))
          return this.tagName === "BUTTON" && this.dataset.role === m[1] && !this.disabled;
        if (sel === ".pager button[data-goto]")
          return this.tagName === "BUTTON" && this.dataset.goto !== undefined && !!this.parentNode && this.parentNode.classList.contains("pager");
        return false;
      }
      querySelectorAll(sel) { return this.all().filter((e) => e.matches(sel)); }
      querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
      closest(sel) { for (let e = this; e; e = e.parentNode) if (e.matches && e.matches(sel)) return e; return null; }
    }
    function build(root, shas) {
      // What _repos.html renders for one repo's incoming commits.
      root.children = [];
      if (!shas) return;                 // nothing incoming: no list at all
      const details = root.appendChild(new El("details", {}));
      details.dataset.key = "in:/r";
      const ol = details.appendChild(new El("ol", {}));
      ol.dataset.paged = "in:/r"; ol.dataset.perPage = "15";
      shas.forEach((s) => { const li = ol.appendChild(new El("li", {})); li.dataset.sha = s; });
    }
    const repos = new El("div", {id: "repos"});
    Object.defineProperty(repos, "innerHTML", {set(v) { build(repos, JSON.parse(v)); }});
    const page = new El("body", {});
    page.appendChild(repos);
    const els = {"#repos": repos};
    const el = (s) => els[s] || (els[s] = new El("div", {id: s, innerHTML: ""}));
    global.window = {confirm: () => true, scrollBy(_x, y) { scrolled += y; }};
    global.location = {href: "", hash: "", pathname: "/"};
    global.history = {replaceState() {}};
    global.CSS = {escape: (s) => s};
    global.document = {
      visibilityState: "visible",
      querySelector: (s) => s.startsWith("meta") ? {content: "csrf"} : el(s),
      querySelectorAll: (s) => page.querySelectorAll(s),
      addEventListener: (type, fn) => { if (type === "click") clickHandler = fn; },
      createElement: (tag) => new El(tag, {}),
    };
    global.setInterval = (fn) => intervals.push(fn);
    let next = [], holdRepos = false, holdJobs = false, jobsHtml = "";
    const held = [];
    global.fetch = async (url) => {
      const body = next, jobs = jobsHtml;   // what this request read
      // holdRepos / holdJobs: this response arrives only when released.
      const repos = url.endsWith("/repos"), isJobs = url.endsWith("/jobs");
      const gate = (holdRepos && repos) || (holdJobs && isJobs) ? new Promise((r) => held.push(r)) : null;
      if (gate && repos) holdRepos = false;
      if (gate && isJobs) holdJobs = false;
      return {status: 200, ok: true, json: async () => ({}),
        text: async () => { if (gate) await gate; return repos ? JSON.stringify(body) : isJobs ? jobs : ""; }};
    };
    global.EventSource = class {};

    const ol = () => repos.querySelector("ol[data-paged]");
    const visible = () => ol().children.filter((li) => !li.hidden).map((li) => li.dataset.sha);
    const pager = () => ol().nextElementSibling;
    const older = () => {
      const b = pager().querySelector('button[data-role="next"]:not(:disabled)');
      if (b) clickHandler({target: b});  // none on the last page
    };
    // The periodic refresh re-renders #repos with these commits (null: none incoming).
    const refresh = (list) => { next = list; intervals.forEach((fn) => fn()); return new Promise((r) => setTimeout(r, 20)); };
    const commits = (prefix, n) => Array.from({length: n}, (_, i) => prefix + i);
    const start = (list) => { build(repos, list); eval(fs.readFileSync(process.argv[2], "utf8")); };
    const out = {};
    (async () => {
      %s
      console.log(JSON.stringify(out));
    })();
"""


def run_harness(tmp_path, scenario):
    harness = tmp_path / "run.js"
    harness.write_text(SETUP.replace("%s", textwrap.dedent(scenario)))
    res = subprocess.run([NODE, str(harness), str(APP_JS)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_dashboard_pages_through_incoming_commits(tmp_path):
    out = run_harness(tmp_path, """
      const shas = commits("c", 23);
      start(shas);                       // the server-rendered page
      out.first = visible();
      out.pagerShown = !!pager() && pager().classList.contains("pager") && !pager().hidden;
      older();
      out.second = visible();
      out.focusedCurrent = !!focused && focused.getAttribute("aria-current") === "page";
      // Three newer commits arrive.
      repos.querySelector("details[data-key]").open = true;
      await refresh(["n0", "n1", "n2", ...shas]);
      out.afterRefresh = visible();
      out.stillOpen = repos.querySelector("details[data-key]").open;
      // The list shrinks to one page: everything shows and the pager goes away.
      await refresh(shas.slice(0, 5));
      out.shrunk = visible();
      out.pagerHidden = !pager() || !pager().classList.contains("pager") || pager().hidden;
    """)
    assert out["first"] == [f"c{i}" for i in range(15)]
    assert out["pagerShown"]
    assert out["second"] == [f"c{i}" for i in range(15, 23)]
    assert out["focusedCurrent"]  # "Older" is disabled on the last page
    # Still reading c15 after the refresh: the page that now holds it.
    assert out["afterRefresh"] == [f"c{i}" for i in range(12, 23)]
    assert out["stillOpen"]
    assert out["shrunk"] == [f"c{i}" for i in range(5)]
    assert out["pagerHidden"]


# Review round 1, finding 1: refreshes moved the anchor, so two refreshes could
# carry the reader off every commit they were reading.
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_refreshes_keep_the_commit_the_reader_picked(tmp_path):
    out = run_harness(tmp_path, """
      const shas = commits("c", 60);
      start(shas);
      older();                           // page 2: c15..c29
      out.picked = visible();
      await refresh([...commits("a", 14), ...shas]);
      out.once = visible();
      await refresh(["b0", ...commits("a", 14), ...shas]);
      out.twice = visible();
    """)
    assert out["picked"] == [f"c{i}" for i in range(15, 30)]
    assert "c15" in out["once"]
    assert "c15" in out["twice"]
    assert out["twice"][0] == "c15"  # 15 newer commits: c15 starts page 3 again


# Review round 1, finding 2: a pulled list kept its page, so the next batch of
# new commits opened part-way through instead of on its newest page.
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_new_batch_after_a_pull_starts_on_the_newest_page(tmp_path):
    out = run_harness(tmp_path, """
      start(commits("c", 23));
      older();                           // page 2
      await refresh(null);               // pulled: nothing incoming
      await refresh(commits("d", 23));   // a fresh batch later
      out.fresh = visible();
      older();
      await refresh(commits("e", 23));   // the list was replaced without going away
      out.replaced = visible();
    """)
    assert out["fresh"] == [f"d{i}" for i in range(15)]
    assert out["replaced"] == [f"e{i}" for i in range(15)]


# Review round 2: a late response to an older poll replaced newer HTML and,
# lacking the picked commit, dropped the reader's page for good. (Since round 6
# the late HTML still shows, as it always has, but the pick survives it.)
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_late_stale_refresh_keeps_the_picked_page(tmp_path):
    out = run_harness(tmp_path, """
      const old = commits("c", 23);
      const fresh = [...commits("n", 30), ...old];
      start(old);
      holdRepos = true;
      await refresh(old);                // a poll whose response is slow
      await refresh(fresh);              // a check finished: newer commits shown
      older();                           // page 2: n15..n29
      out.picked = visible();
      held.forEach((r) => r());          // the slow, older response lands now
      await new Promise((r) => setTimeout(r, 20));
      out.afterLate = visible();
      await refresh(fresh);
      out.afterNext = visible();
    """)
    assert out["picked"] == [f"n{i}" for i in range(15, 30)]
    assert out["afterLate"] == [f"c{i}" for i in range(15)]  # the late, older list
    assert out["afterNext"] == out["picked"]


# Review rounds 3 and 6: a late response can hold an older list, or none at
# all (read before the commits arrived); the next current one goes back to the
# picked page.
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_late_response_without_the_list_keeps_the_pick(tmp_path):
    out = run_harness(tmp_path, """
      const fresh = commits("n", 30);
      start(null);                       // nothing incoming yet
      holdRepos = true;
      await refresh(null);               // a poll that read the old snapshot stalls
      await refresh(fresh);              // a check found commits
      older();                           // page 2: n15..n29
      out.picked = visible();
      held.forEach((r) => r());          // the stale "nothing incoming" lands
      await new Promise((r) => setTimeout(r, 20));
      out.gone = repos.querySelector("ol[data-paged]") === null;
      await refresh(fresh);
      out.afterNext = visible();
    """)
    assert out["picked"] == [f"n{i}" for i in range(15, 30)]
    assert out["gone"]
    assert out["afterNext"] == out["picked"]


# Review round 4: ordering the jobs list (by snapshot revision or by request)
# could hide a finished job behind "running"; the last response is shown.
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_late_jobs_response_is_still_shown(tmp_path):
    out = run_harness(tmp_path, """
      start(commits("c", 3));
      jobsHtml = "finished"; holdJobs = true;
      await refresh(commits("c", 3));    // request A: the job had finished; it stalls
      jobsHtml = "running";
      await refresh(commits("c", 3));    // request B, answered first
      out.beforeA = document.querySelector("#jobs").innerHTML;
      held.forEach((r) => r());
      await new Promise((r) => setTimeout(r, 20));
      out.afterA = document.querySelector("#jobs").innerHTML;
    """)
    assert out["beforeA"] == "running"
    assert out["afterA"] == "finished"


# Review round 5, finding 1: a list that briefly fit on one page (upstream
# rewound) forgot the picked commit, so growing again opened on page 1.
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_picked_commit_survives_a_one_page_list(tmp_path):
    out = run_harness(tmp_path, """
      const shas = commits("c", 23);
      start(shas);
      older();                           // page 2: c15..c22
      await refresh(shas.slice(10));     // rewound: 13 commits, c15 still listed
      out.short = visible();
      await refresh(shas);
      out.grown = visible();
    """)
    assert out["short"] == [f"c{i}" for i in range(10, 23)]
    assert out["grown"] == [f"c{i}" for i in range(15, 23)]
