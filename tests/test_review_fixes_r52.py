"""Regression tests for the fifty-second review round's findings."""

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from conftest import FakeDocker, commit, git

from controllerd.config import _load_env_file
from controllerd.dockerctl import Docker
from controllerd.ops import ActionError, Ops
from controllerd.store import Store

NODE = shutil.which("node") or next(
    (str(p) for p in sorted(Path("/root/.nvm/versions/node").glob("*/bin/node"))), None
) if os.path.isdir("/root/.nvm/versions/node") else shutil.which("node")


# 1. an ordinary update builds only the commit it inspected
def test_update_refuses_switch_during_validation(settings, upstream, checkout):
    upstream.push("app/new.py", "new\n")

    class Switching(FakeDocker):
        armed = False

        def compose_services(self):
            if self.armed and git(checkout, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main":
                git(checkout, "switch", "-q", "-c", "feature")  # clean feature branch
                commit(checkout, "app/feature.py", "f\n")
            return super().compose_services()

    docker = Switching({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    docker.armed = True
    with pytest.raises(ActionError, match="approved"):
        ops.update(repo)
    assert docker.builds == []


# 2. nested includes resolve against the include's project_directory
def test_nested_include_uses_project_directory(tmp_path, monkeypatch):
    for name in ("COMPOSE_FILE", "COMPOSE_ENV_FILES"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "fragments").mkdir()
    (tmp_path / "runtime").mkdir()
    (tmp_path / "docker-compose.yml").write_text(
        "include:\n  - path: fragments/compose.yaml\n    project_directory: runtime\n"
    )
    (tmp_path / "fragments" / "compose.yaml").write_text("include:\n  - nested.yaml\n")
    files = Docker(tmp_path).config_files()
    assert os.path.normpath(str(tmp_path / "runtime" / "nested.yaml")) in files


# 3. a BOM doesn't swallow the first assignment
def test_env_file_bom(tmp_path):
    env = tmp_path / ".env"
    env.write_bytes("\ufeffCONTROLLERD_CHECK_INTERVAL=0\nOTHER=1\n".encode("utf-8"))
    assert _load_env_file(env) == {"CONTROLLERD_CHECK_INTERVAL": "0", "OTHER": "1"}


# 4. a log stream closed for good lets the dashboard poll again
@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_closed_stream_resumes_polling(tmp_path):
    app_js = Path(__file__).resolve().parent.parent / "src" / "controllerd" / "static" / "app.js"
    harness = tmp_path / "run.js"
    harness.write_text(textwrap.dedent("""
        const fs = require("fs");
        const els = {};
        function el(id) {
          return els[id] || (els[id] = {id, dataset: {}, hidden: false, textContent: "", scrollTop: 0, scrollHeight: 0,
            clientHeight: 0, classList: {toggle() {}, add() {}, remove() {}}, addEventListener() {},
            querySelectorAll() { return []; }, querySelector() { return null; }, appendChild() {}, set innerHTML(v) {}});
        }
        el("#console").dataset.current = "job1";
        let fetches = 0, intervals = [];
        global.window = {confirm: () => true};
        global.location = {href: ""};
        global.CSS = {escape: (s) => s};
        global.document = {
          visibilityState: "visible",
          querySelector: (s) => el(s), querySelectorAll: () => [], addEventListener() {},
          getElementById: (s) => el("#" + s), createElement: () => el("tmp" + Math.random()),
          body: el("body"),
        };
        global.setInterval = (fn) => intervals.push(fn);
        global.fetch = async () => { fetches++; return {status: 200, ok: true, json: async () => ({}), text: async () => ""}; };
        let source;
        global.EventSource = class { constructor() { source = this; this.readyState = 1; }
          addEventListener() {} close() { this.readyState = 2; } };
        global.EventSource.CLOSED = 2;
        eval(fs.readFileSync(process.argv[2], "utf8"));
        source.readyState = 2;   // the reconnect got a 401: closed for good
        source.onerror();
        const before = fetches;
        intervals.forEach((fn) => fn());   // the periodic refresh
        setTimeout(() => console.log(JSON.stringify({polled: fetches > before})), 50);
    """))
    out = subprocess.run([NODE, str(harness), str(app_js)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert '"polled":true' in out.stdout
