"""Actions are confirmed in an in-page <dialog>, never window.confirm().

Browsers let a user suppress a page's native dialogs ("don't let this page
create more dialogs"); window.confirm() then returns false at once and the
button silently does nothing.
"""

import json
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from test_web import app, client, docker, login  # noqa: F401 - fixtures

STATIC = Path(__file__).resolve().parent.parent / "src" / "controllerd" / "static"
APP_JS = STATIC / "app.js"
NODE = shutil.which("node") or next(
    (str(p) for p in sorted(Path("/root/.nvm/versions/node").glob("*/bin/node"))), None
) if os.path.isdir("/root/.nvm/versions/node") else shutil.which("node")


def test_app_js_never_calls_native_dialogs_outside_the_fallback():
    src = APP_JS.read_text()
    # The only window.confirm left is ask()'s fallback for a browser without <dialog>.
    assert len(re.findall(r"window\.confirm\((?!\))", src)) == 1  # calls, not "window.confirm()" in comments
    assert 'typeof dlg.showModal !== "function") return Promise.resolve(window.confirm(' in src
    assert "alert(" not in src and "prompt(" not in src and "window.open(" not in src


def test_dashboard_renders_the_confirm_dialog(client):  # noqa: F811
    login(client)
    page = client.get("/").text
    dialog = re.search(r'<dialog class="modal" id="confirm-dialog".*?</dialog>', page, re.S).group(0)
    for part in ('id="confirm-title"', 'id="confirm-message"', 'id="confirm-yes"', 'id="confirm-no"'):
        assert part in dialog
    assert 'aria-labelledby="confirm-title"' in dialog and "<svg" in dialog
    assert "style=" not in dialog and "<script" not in dialog and "onclick" not in dialog  # CSP
    # A browser without <dialog> support must not show the closed dialog in the page.
    assert ".modal:not([open]) { display: none; }" in (STATIC / "app.css").read_text()


SETUP = r"""
const fs = require("fs");
const svg = {cloneNode() { return {svg: true}; }};
const button = (id) => ({id, className: "btn", kids: [], onclick: null, dataset: {},
  querySelector(s) { return s === "svg" ? svg : null; },
  replaceChildren(...k) { this.kids = k; }, focus() { out.focused = id; }});
const yes = button("confirm-yes"), no = button("confirm-no");
no.dataset.default = "Cancel";
const dlg = {open: false, returnValue: "", shown: 0,
  showModal() { this.open = true; this.shown++; },
  // Like the real one: open clears at once, the close event runs as a later task.
  close(v) { if (!this.open) return; this.open = false; if (v !== undefined) this.returnValue = v;
    setTimeout(() => { if (this.onclose) this.onclose(); }, 0); }};
const byId = {"confirm-dialog": dlg, "confirm-yes": yes, "confirm-no": no,
  "confirm-title": {textContent: ""}, "confirm-message": {textContent: ""}};
const els = {};
function el(id) {
  return els[id] || (els[id] = {id, dataset: {}, hidden: false, textContent: "", scrollTop: 0, scrollHeight: 0,
    clientHeight: 0, classList: {toggle() {}, add() {}, remove() {}}, setAttribute() {},
    addEventListener(type, fn) { this.listener = fn; },
    querySelectorAll() { return []; }, querySelector(s) { return s === "svg" ? svg : null; }, appendChild() {}, set innerHTML(v) {}});
}
// The button that asks: "Update all on main" with its data-confirm question.
const btn = {disabled: false, isConnected: true, focus() { out.focused = "trigger"; },
  dataset: {endpoint: "/api/update-all", confirm: "Pull and rebuild everything?"},
  closest(sel) { return sel.startsWith("button[data-endpoint]") ? this : null; },
  querySelector(s) { return s === ".btn-text > span" ? {textContent: "Update all on main"} : s === "svg" ? svg : null; }};
const out = {posts: [], nativeConfirms: 0};
let click;
global.window = {confirm: () => { out.nativeConfirms++; return true; }};
global.location = {href: "", hash: "", pathname: "/"};
global.history = {replaceState() {}};
global.CSS = {escape: (s) => s};
global.document = {
  visibilityState: "visible",
  querySelector: (s) => s.startsWith("meta") ? {content: "csrf"} : el(s), querySelectorAll: () => [],
  addEventListener: (type, fn) => { if (type === "click") click = fn; },
  getElementById: (id) => byId[id] || el("#" + id), createElement: () => ({textContent: ""}),
  activeElement: btn,                     // the keyboard user is on the action button
};
global.setInterval = () => {};
global.fetch = async (url, opts) => {
  if (opts && opts.method === "POST") out.posts.push(url);
  return {status: 200, ok: true, json: async () => (url === "/api/update-all" ? {job: {id: "j2", title: "Update all"}} : {}),
    text: async () => ""};
};
global.EventSource = class { constructor() { this.readyState = 1; } addEventListener() {} close() {} };
global.EventSource.CLOSED = 2;
el("#console").dataset.current = "j1";   // a job is running: the Cancel job button shows
eval(fs.readFileSync(process.argv[2], "utf8"));
const tick = () => new Promise((r) => setTimeout(r, 10));
const cancel = el("#cancel-job");
(async () => {
  %s
  console.log(JSON.stringify(out));
})();
"""


def run(tmp_path, scenario):
    harness = tmp_path / "run.js"
    harness.write_text(SETUP.replace("%s", textwrap.dedent(scenario)))
    res = subprocess.run([NODE, str(harness), str(APP_JS)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_an_action_runs_only_after_its_dialog_is_confirmed(tmp_path):
    out = run(tmp_path, """
      click({target: btn}); await tick();
      out.asked = {open: dlg.open, title: byId["confirm-title"].textContent, message: byId["confirm-message"].textContent,
                   yes: yes.kids.map((k) => k.textContent || "svg"), yesClass: yes.className, disabled: btn.disabled,
                   focused: out.focused};
      click({target: btn}); await tick();               // a second click while it's up asks nothing more
      out.shown = dlg.shown;
      no.onclick(); await tick();                       // dismissed
      out.afterNo = {open: dlg.open, posts: out.posts.slice(), disabled: btn.disabled, focused: out.focused};
      click({target: btn}); await tick();
      dlg.close(); await tick();                        // Escape / backdrop: closes with no value
      out.afterEsc = out.posts.slice();
      click({target: btn}); await tick();
      yes.onclick(); await tick();                      // confirmed
      out.afterYes = out.posts.slice();
    """)
    assert out["asked"] == {"open": True, "title": "Update all on main?", "message": "Pull and rebuild everything?",
                            "yes": ["svg", "Update all on main"], "yesClass": "btn btn-primary",
                            "disabled": False,  # r2: a disabled button can't take the focus back
                            "focused": "confirm-yes"}
    assert out["shown"] == 1
    assert out["afterNo"] == {"open": False, "posts": [], "disabled": False, "focused": "trigger"}
    assert out["afterEsc"] == []
    assert out["afterYes"] == ["/api/update-all"]
    assert out["nativeConfirms"] == 0


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_a_click_before_the_close_event_doesnt_take_over_the_dialog(tmp_path):
    out = run(tmp_path, """
      click({target: btn}); await tick();
      yes.onclick();                                    // confirmed: the close event is still queued
      cancel.listener();                                // a click lands before it runs
      await tick(); await tick();
      out.state = {shown: dlg.shown, open: dlg.open, posts: out.posts.slice()};
    """)
    assert out["state"] == {"shown": 1, "open": False, "posts": ["/api/update-all"]}


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_cancelling_a_job_asks_in_the_dialog_and_defaults_to_keep_running(tmp_path):
    out = run(tmp_path, """
      cancel.listener(); await tick();
      out.asked = {title: byId["confirm-title"].textContent, yes: yes.kids[1].textContent, no: no.kids[1].textContent,
                   yesClass: yes.className, focused: out.focused};
      no.onclick(); await tick();
      out.kept = out.posts.slice();
      cancel.listener(); await tick();
      yes.onclick(); await tick();
      out.cancelled = out.posts.slice();
      out.posts = [];
      cancel.listener(); await tick();
      cancel.hidden = true;                             // the live log dropped while the dialog was up
      yes.onclick(); await tick();
      out.streamLost = out.posts.slice();               // the job may well still run: ask the server
      click({target: btn}); await tick();               // the next dialog is a normal one again
      out.next = {no: no.kids[1].textContent, yesClass: yes.className};
      no.onclick();
    """)
    assert out["asked"] == {"title": "Cancel this job?", "yes": "Cancel job", "no": "Keep running",
                            "yesClass": "btn btn-danger", "focused": "confirm-no"}
    assert out["kept"] == []
    assert out["cancelled"] == ["/api/jobs/j1/cancel"]
    assert out["streamLost"] == ["/api/jobs/j1/cancel"]
    assert out["next"] == {"no": "Cancel", "yesClass": "btn btn-primary"}
    assert out["nativeConfirms"] == 0
