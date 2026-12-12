"""qualification/ (the disposable-Docker harness), tested with fakes only.

No test here runs real Docker: the harness's commands go to FakeDaemon, an
in-memory daemon that records every argv; the only subprocesses are git (on
temporary repos) and python. The workflow is checked with a strict parser
for the YAML subset it uses (no pyyaml in the dev requirements).
"""

from __future__ import annotations

import http.server
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from conftest import commit, git

REPO = Path(__file__).resolve().parents[1]
QUAL = REPO / "qualification"
WORKFLOW = REPO / ".github" / "workflows" / "qualification.yml"

_saved = sys.dont_write_bytecode
sys.dont_write_bytecode = True  # no qualification/__pycache__ in the checkout
sys.path.insert(0, str(QUAL))
try:
    from qualkit import errors, fixture, guard, rawhttp, scenarios, teardown  # noqa: E402
    from qualkit import main as qmain  # noqa: E402
    from qualkit.context import Context  # noqa: E402
    from qualkit.layout import (  # noqa: E402
        PROJECT_LABEL, RUN_LABEL, Layout, make_run_id, placeholders, project_name,
    )
    from qualkit.results import FAIL, PASS, SKIP, Results  # noqa: E402
    from qualkit.runner import REDACTED, Deadline, Redactor, Result, Runner, clean_env  # noqa: E402
finally:
    sys.dont_write_bytecode = _saved

RUN_ID = "4242-1-abcdef"
PROJECT = project_name(RUN_ID)


class _PrintOut:
    """The summary to sys.stdout (capsys) instead of the raw fd 1 writer."""

    stream = "stdout"

    def __call__(self, line):
        print(line, file=getattr(sys, self.stream))

    def flush(self, timeout=0):
        pass


class _PrintErr(_PrintOut):
    """main()'s one-line messages to sys.stderr (capsys) instead of fd 2."""

    stream = "stderr"


@pytest.fixture(autouse=True)
def _no_teardown_settle(monkeypatch):
    """The real teardown waits SETTLE_SECONDS for requests Docker accepted
    before their client was killed; the fake daemon has none."""
    monkeypatch.setattr(teardown, "SETTLE_SECONDS", 0, raising=False)
    monkeypatch.setattr(qmain, "STDOUT_OUT", _PrintOut(), raising=False)
    monkeypatch.setattr(qmain, "STDERR_LOG", _PrintErr(), raising=False)


# -- a fake daemon -----------------------------------------------------------------------------

class FakeDaemon:
    """Answers the docker argv the harness uses from in-memory resources and
    records every call. Anything it doesn't know exits 97."""

    KINDS = ("container", "network", "volume", "image")

    def __init__(self):
        self.res = {k: {} for k in self.KINDS}
        self.calls = []
        self.endpoint = "unix:///var/run/docker.sock"
        self.up = True
        self.compose_down_ok = True
        self.deadline = None
        self.redact = Redactor()
        self.logged = []
        self.handlers = []  # (predicate(argv), fn(argv, input) -> Result)
        self.killed = []
        self.declared_volumes = []  # named volumes the fixture project declares

    def log(self, line):
        self.logged.append(line)

    def add(self, kind, rid, labels=None, name=""):
        self.res[kind][rid] = {"labels": dict(labels or {}), "name": name}
        return rid

    def ids(self, kind):
        return set(self.res[kind])

    def with_deadline(self, deadline):
        self.deadline = deadline
        return self

    def run(self, argv, *, timeout=120.0, input=None, cwd=None, quiet=False, log_input=False):
        if isinstance(argv, (str, bytes)):
            raise TypeError("argv must be a list")
        if self.deadline is not None:
            self.deadline.budget(timeout)
        argv = list(argv)
        self.calls.append(argv)
        for pred, fn in self.handlers:
            if pred(argv):
                return fn(argv, input)
        return self.answer(argv)

    @staticmethod
    def _filters(args):
        return [args[i + 1] for i, a in enumerate(args) if a == "--filter"]

    def _match(self, kind, flts):
        out = []
        for rid, r in self.res[kind].items():
            ok = True
            for f in flts:
                key, _, value = f.partition("=")
                if key == "label":
                    k, eq, v = value.partition("=")
                    ok = ok and (k in r["labels"] and (not eq or r["labels"][k] == v))
                elif key == "name":
                    ok = ok and value in r["name"]
                else:
                    ok = False
            if ok:
                out.append(rid)
        return out

    def _find(self, kind, ref):
        for rid, r in self.res[kind].items():
            if ref in (rid, r["name"]):
                return rid
        return None

    def answer(self, argv):
        def ok(out=""):
            return Result(argv, 0, out, "")

        def fail(err, code=1):
            return Result(argv, code, "", err)

        if argv[:1] != ["docker"]:
            return fail(f"FakeDaemon: not docker: {argv[:1]}", 97)
        a = argv[1:]
        if a[:2] == ["context", "inspect"]:
            return ok(self.endpoint + "\n")
        if not self.up:
            return fail("Cannot connect to the Docker daemon")
        if a[:1] == ["version"]:
            return ok("27.0.0\n")
        lists = {("ps",): "container", ("network", "ls"): "network", ("volume", "ls"): "volume", ("image", "ls"): "image"}
        for head, kind in lists.items():
            if tuple(a[: len(head)]) == head:
                return ok("".join(i + "\n" for i in self._match(kind, self._filters(a))))
        if a[:2] in (["container", "inspect"], ["image", "inspect"]):
            kind = a[0]
            rid = self._find(kind, a[-1])
            if rid is None:
                return fail(f"Error: No such {kind}: {a[-1]}")
            if "--format" in a:
                return ok(rid + "\n")
            r = self.res[kind][rid]
            return ok(json.dumps([{"Id": rid, "Name": "/" + r["name"], "Config": {"Labels": r["labels"]},
                                   "State": {"Running": not r.get("stopped"),
                                             "Status": "exited" if r.get("stopped") else "running"}}]))
        if a[:1] == ["compose"] and "down" in a:
            if not self.compose_down_ok:
                return fail("compose: something went wrong")
            project = a[a.index("-p") + 1]
            for kind in ("container", "network") + (("volume",) if "-v" in a else ()):
                for rid in self._match(kind, [f"label={PROJECT_LABEL}={project}"]):
                    del self.res[kind][rid]
            if "-v" in a:  # like compose: every named volume the project declares, labelled or merely reused
                for name in self.declared_volumes:
                    rid = self._find("volume", name)
                    if rid is not None:
                        del self.res["volume"][rid]
            return ok()
        if a[:1] == ["kill"]:
            for rid in [x for x in a[1:] if not x.startswith("-")]:
                found = self._find("container", rid)
                if found is None:
                    return fail(f"No such container: {rid}")
                self.killed.append(rid)
                self.res["container"][found]["stopped"] = True
            return ok()
        removers = {("rm",): "container", ("network", "rm"): "network", ("volume", "rm"): "volume", ("image", "rm"): "image"}
        for head, kind in removers.items():
            if tuple(a[: len(head)]) == head:
                for rid in [x for x in a[len(head):] if not x.startswith("-")]:
                    if rid not in self.res[kind]:
                        return fail(f"No such {kind}: {rid}")
                    del self.res[kind][rid]
                return ok()
        return fail(f"FakeDaemon: unexpected {argv}", 97)


def make_ctx(tmp_path, daemon, deadline=None, run_id=RUN_ID):
    lay = Layout(opt=tmp_path / "opt", root_ssh=tmp_path / "root-ssh", work=tmp_path / "work")
    d = deadline or Deadline(600)
    daemon.deadline = d
    return Context(layout=lay, runner=daemon, redact=daemon.redact, deadline=d, source=tmp_path / "src",
                   sha="0" * 40, run_id=run_id, proxy_port=1)


def populate_run(daemon):
    """Resources as a run leaves them: compose-labelled, run-labelled, recorded."""
    proj = {PROJECT_LABEL: PROJECT}
    run = {RUN_LABEL: RUN_ID}
    daemon.add("container", "c-console", {**proj, "com.docker.compose.service": "controllerd"}, "controllerd")
    daemon.add("container", "c-qapp", {**proj, **run}, f"{PROJECT}-qapp-1")
    daemon.add("container", "c-orphan", run, "qual-orphan")  # run label only (compose down misses it)
    daemon.add("container", "c-helper", {}, "controllerd-self-update-20260101-000000-abc123")
    daemon.add("network", "n-default", proj, f"{PROJECT}_default")
    daemon.add("network", "n-edge", {**proj, **run}, f"{PROJECT}_qedge")
    daemon.add("volume", "v-run", run, "qual-vol")
    daemon.add("image", "sha256:qapp", run, "")
    daemon.add("image", "sha256:console", {}, "controllerd:local")


def populate_unrelated(daemon):
    """What a daemon may hold that is none of the run's business."""
    daemon.add("container", "c-other", {}, "someone-else")
    daemon.add("container", "c-otherproj", {PROJECT_LABEL: "another_stack"}, "another_stack-web-1")
    daemon.add("network", "n-bridge", {}, "bridge")
    daemon.add("network", "n-otherproj", {PROJECT_LABEL: "another_stack"}, "another_stack_default")
    daemon.add("volume", "v-other", {}, "precious-data")
    daemon.add("image", "sha256:base", {}, "python:3.12-slim")


DESTRUCTIVE = (("rm",), ("network", "rm"), ("volume", "rm"), ("image", "rm"), ("compose",), ("system",),
               ("container", "prune"), ("builder",), ("buildx",), ("kill",), ("stop",))


def destructive_calls(daemon):
    return [c for c in daemon.calls if any(tuple(c[1:1 + len(h)]) == h for h in DESTRUCTIVE)]


# -- a strict parser for the workflow's YAML subset -----------------------------------------------

class YamlSubset:
    """Block mappings and sequences, plain/quoted scalars, flow sequences of
    scalars, `|`/`>` block scalars, comments. Anything else (anchors,
    aliases, tags, flow mappings, merge keys, documents) raises, so a policy
    test can't be passed by YAML it doesn't understand."""

    KEY = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.\-/]*)\s*:(?:\s+(.*))?$")

    def __init__(self, text):
        if "\t" in text:
            raise ValueError("tabs")
        self.lines = text.splitlines()
        self.i = 0

    @classmethod
    def load(cls, text):
        p = cls(text)
        first = p.peek()
        doc = p.block(first[0]) if first else None
        if p.peek() is not None:
            raise ValueError(f"unparsed content at line {p.i + 1}")
        return doc

    @staticmethod
    def strip_comment(s):
        quote = None
        for j, ch in enumerate(s):
            if quote:
                if ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch == "#" and (j == 0 or s[j - 1] in " \t"):
                return s[:j].rstrip()
        return s.rstrip()

    def peek(self):
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            if raw.strip() and not raw.lstrip().startswith("#"):
                if raw.strip() in ("---", "...") or raw.startswith("%"):
                    raise ValueError("documents/directives are not supported")
                return len(raw) - len(raw.lstrip(" ")), self.strip_comment(raw.strip())
            self.i += 1
        return None

    def block(self, indent):
        _, content = self.peek()
        return self.seq(indent) if content == "-" or content.startswith("- ") else self.mapping(indent)

    def mapping(self, indent):
        out = {}
        while True:
            p = self.peek()
            if p is None or p[0] < indent:
                return out
            if p[0] > indent:
                raise ValueError(f"unexpected indent at line {self.i + 1}")
            if p[1] == "-" or p[1].startswith("- "):
                return out
            m = self.KEY.match(p[1])
            if not m:
                raise ValueError(f"not a mapping entry at line {self.i + 1}: {p[1]!r}")
            key = m.group(1)
            if key == "<<" or key in out:
                raise ValueError(f"merge key or duplicate {key!r}")
            self.i += 1
            out[key] = self.value(m.group(2) or "", indent, in_mapping=True)

    def seq(self, indent):
        out = []
        while True:
            p = self.peek()
            if p is None or p[0] != indent or not (p[1] == "-" or p[1].startswith("- ")):
                if p is not None and p[0] > indent:
                    raise ValueError(f"unexpected indent at line {self.i + 1}")
                return out
            item = p[1][1:].strip()
            if item and self.KEY.match(item) and not item[0] in "'\"":
                self.lines[self.i] = " " * (indent + 2) + item  # "- key: v": a mapping at indent + 2
                out.append(self.mapping(indent + 2))
            else:
                self.i += 1
                out.append(self.value(item, indent, in_mapping=False))

    def value(self, rest, indent, in_mapping):
        if rest == "":
            p = self.peek()
            if p and (p[0] > indent or (in_mapping and p[0] == indent and (p[1] == "-" or p[1].startswith("- ")))):
                return self.block(p[0])
            return None
        if rest in ("|", "|-", ">", ">-"):
            return self.block_scalar(rest, indent)
        return self.scalar(rest)

    def block_scalar(self, style, indent):
        body = []
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            if raw.strip() and len(raw) - len(raw.lstrip(" ")) <= indent:
                break
            body.append(raw)
            self.i += 1
        nonblank = [b for b in body if b.strip()]
        cut = min(len(b) - len(b.lstrip(" ")) for b in nonblank) if nonblank else 0
        lines = [b[cut:] for b in body]
        text = " ".join(x for x in lines if x.strip()) if style.startswith(">") else "\n".join(lines)
        return text.rstrip("\n") if style.endswith("-") or style.startswith(">") else text + "\n"

    def scalar(self, s):
        if s[0] in "&*!{|>%@`":
            raise ValueError(f"unsupported YAML construct: {s!r}")
        if s[0] == "[":
            if not s.endswith("]"):
                raise ValueError("multi-line flow sequence")
            inner = s[1:-1].strip()
            return [self.scalar(x.strip()) for x in re.findall(r'"[^"]*"|\'[^\']*\'|[^,]+', inner)] if inner else []
        if s[0] == '"':
            if not s.endswith('"') or len(s) < 2:
                raise ValueError("unterminated quote")
            return s[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if s[0] == "'":
            if not s.endswith("'") or len(s) < 2:
                raise ValueError("unterminated quote")
            return s[1:-1].replace("''", "'")
        return s


def walk(node, key=None):
    """(key, value) pairs of every mapping entry, recursively."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield k, v
            yield from walk(v, k)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v, key)


def test_yaml_subset_rejects_what_it_does_not_understand():
    for bad in ("a: &x 1\nb: *x\n", "a: !!str x\n", "a: {b: 1}\n", "<<: x\n", "a: 1\na: 2\n", "---\na: 1\n"):
        with pytest.raises(ValueError):
            YamlSubset.load(bad)
    doc = YamlSubset.load("on:\n  push:\n    paths:\n      - \"a/**\" # c\nx: [a, 'b c']\nr: >-\n  one\n  two\n")
    assert doc == {"on": {"push": {"paths": ["a/**"]}}, "x": ["a", "b c"], "r": "one two"}


# -- workflow policy ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def workflow():
    text = WORKFLOW.read_text()
    return text, YamlSubset.load(text)


def test_workflow_triggers_are_dispatch_and_same_repo_pull_requests_only(workflow):
    text, doc = workflow
    assert "pull_request_target" not in text
    assert set(doc["on"]) == {"workflow_dispatch", "pull_request"}
    paths = doc["on"]["pull_request"]["paths"]
    for p in ("src/**", "Dockerfile", "docker/**", "requirements*.txt", "pyproject.toml", "compose.yaml",
              "build.sh", ".dockerignore", "qualification/**", ".github/workflows/qualification.yml"):
        assert p in paths
    assert set(doc["jobs"]) == {"qualify"}
    job = doc["jobs"]["qualify"]
    assert job["if"] == ("github.event_name == 'workflow_dispatch' || "
                         "github.event.pull_request.head.repo.full_name == github.repository")


def test_workflow_token_secrets_and_runner(workflow):
    text, doc = workflow
    assert doc["permissions"] == {"contents": "read"}
    for name, job in doc["jobs"].items():
        assert "permissions" not in job, f"job {name} widens permissions"
        assert job["runs-on"] == "ubuntu-latest"
        assert job["environment"] == "qualification"
        assert 0 < int(job["timeout-minutes"]) <= 60
    lowered = text.lower()
    for forbidden in ("secrets.", "github.token", "github_token", "self-hosted", "id-token", "pull_request_target"):
        assert forbidden not in lowered, forbidden
    assert doc["concurrency"]["cancel-in-progress"] == "true"
    assert "github.ref" in doc["concurrency"]["group"]


def test_workflow_actions_are_pinned_to_full_shas(workflow):
    text, doc = workflow
    uses = [v for k, v in walk(doc) if k == "uses"]
    # The parser saw every `uses:` line in the file.
    assert len(uses) == len(re.findall(r"^\s*(?:-\s+)?uses\s*:", text, re.M)) >= 2
    for u in uses:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(/[A-Za-z0-9_./-]+)?@[0-9a-f]{40}", u), u
    assert re.search(r"uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7\.0\.1", text)
    assert re.search(r"uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7\.0\.2", text)


def test_workflow_steps(workflow):
    _, doc = workflow
    steps = doc["jobs"]["qualify"]["steps"]
    checkout = next(s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] == "false"
    assert checkout["with"]["fetch-depth"] == "0"
    run = next(s["run"] for s in steps if "run" in s)
    # The runner's sudo ignores -E: the guarded variables must be passed explicitly.
    assert run.startswith("sudo env CONTROLLERD_QUALIFICATION=disposable "), run
    assert " -E " not in f" {run} "
    for name in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"):
        assert f'{name}="${name}"' in run, name
    assert " python3 qualification/qualify.py " in run
    assert '--source "$GITHUB_WORKSPACE"' in run and '--results "$RUNNER_TEMP/qualification.json"' in run
    upload = next(s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"].endswith("/qualification.json")


# -- the guard ---------------------------------------------------------------------------------

GOOD_ENV = {"CONTROLLERD_QUALIFICATION": "disposable", "GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}


def check_host(env=None, vm=False, euid=0, present=()):
    present = {str(p) for p in present}
    guard.check_host(GOOD_ENV if env is None else env, disposable_vm=vm, euid=euid, layout=Layout(),
                     exists=lambda p: str(p) in present)


def refused(fn, name):
    with pytest.raises(errors.Refusal) as info:
        fn()
    assert info.value.name == name
    assert info.value.code == errors.REFUSALS[name]
    assert "\n" not in info.value.line() and info.value.line().startswith(f"qualify: refused [{name}]: ")
    return info.value


def test_guard_happy_path_needs_every_condition():
    check_host()
    check_host(env={**GOOD_ENV, "DOCKER_HOST": "unix:///var/run/docker.sock", "DOCKER_CONTEXT": "default"})
    # An owner-made throwaway VM: the flag replaces the GitHub checks, not the opt-in.
    check_host(env={"CONTROLLERD_QUALIFICATION": "disposable"}, vm=True)


@pytest.mark.parametrize("env, vm, euid, present, name", [
    ({}, False, 0, (), "not-disposable"),
    ({**GOOD_ENV, "CONTROLLERD_QUALIFICATION": "true"}, False, 0, (), "not-disposable"),
    ({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}, True, 0, (), "not-disposable"),
    ({"CONTROLLERD_QUALIFICATION": "disposable"}, False, 0, (), "not-github-hosted"),
    ({**GOOD_ENV, "RUNNER_ENVIRONMENT": "self-hosted"}, False, 0, (), "not-github-hosted"),
    ({**GOOD_ENV, "GITHUB_ACTIONS": "false"}, False, 0, (), "not-github-hosted"),
    (GOOD_ENV, False, 1001, (), "not-root"),
    ({**GOOD_ENV, "DOCKER_HOST": "tcp://10.0.0.5:2376"}, False, 0, (), "remote-docker"),
    ({**GOOD_ENV, "DOCKER_HOST": "ssh://owner@prod"}, False, 0, (), "remote-docker"),
    ({**GOOD_ENV, "DOCKER_HOST": "unix:///home/x/docker.sock"}, False, 0, (), "remote-docker"),
    ({**GOOD_ENV, "DOCKER_CONTEXT": "prod"}, False, 0, (), "remote-docker"),
    (GOOD_ENV, False, 0, ("/opt/docker",), "owner-paths-exist"),
    (GOOD_ENV, False, 0, ("/opt/controllerd",), "owner-paths-exist"),
    (GOOD_ENV, False, 0, ("/opt/qual-remotes",), "owner-paths-exist"),
])
def test_guard_host_refusals(env, vm, euid, present, name):
    refused(lambda: check_host(env=env, vm=vm, euid=euid, present=present), name)


def test_guard_production_host_is_refused_by_its_first_check():
    # The production host: no opt-in, not a runner, the owner's paths present.
    refused(lambda: check_host(env={}, present=("/opt/docker", "/opt/controllerd")), "not-disposable")


def test_refusal_codes_are_distinct():
    codes = list(errors.REFUSALS.values())
    assert len(set(codes)) == len(codes)
    assert not set(codes) & {errors.EXIT_PASS, errors.EXIT_FAIL, errors.EXIT_USAGE, errors.EXIT_DEADLINE,
                             errors.EXIT_INTERRUPTED}


READ_ONLY = (("context", "inspect"), ("version",), ("ps",), ("network", "ls"), ("volume", "ls"), ("container", "inspect"),
             ("image", "inspect"))


def test_guard_docker_happy_path_is_read_only():
    d = FakeDaemon()
    populate_unrelated(d)
    guard.check_docker(d, PROJECT)
    assert d.calls
    for c in d.calls:
        assert any(tuple(c[1:1 + len(h)]) == h for h in READ_ONLY), c


@pytest.mark.parametrize("setup, name", [
    (lambda d: setattr(d, "endpoint", "tcp://192.0.2.10:2376"), "remote-docker"),
    (lambda d: setattr(d, "endpoint", "ssh://owner@prod"), "remote-docker"),
    (lambda d: setattr(d, "up", False), "docker-unavailable"),
    (lambda d: d.add("container", "x", {PROJECT_LABEL: PROJECT}, "x"), "existing-resources"),
    (lambda d: d.add("network", "x", {PROJECT_LABEL: PROJECT}, "x"), "existing-resources"),
    (lambda d: d.add("volume", "x", {PROJECT_LABEL: PROJECT}, "x"), "existing-resources"),
    (lambda d: d.add("container", "x", {RUN_LABEL: "another-run"}, "x"), "existing-resources"),
    (lambda d: d.add("volume", "x", {RUN_LABEL: "another-run"}, "x"), "existing-resources"),
    (lambda d: d.add("container", "x", {}, "controllerd"), "existing-resources"),
    (lambda d: d.add("container", "x", {}, "controllerd-self-update-1-2"), "existing-resources"),
    # Codex r12: build.sh would move the tag and the teardown remove the build,
    # leaving the older image untagged.
    (lambda d: d.add("image", "sha256:older", {}, "controllerd:local"), "existing-resources"),
    # Codex r20: a failed helper listing or console inspect is not "absent".
    (lambda d: d.handlers.append((lambda a: a[1:2] == ["ps"] and any("name=" in x for x in a),
                                  lambda a, i: Result(a, 1, "", "Error response from daemon: busy"))),
     "docker-unavailable"),
    (lambda d: d.handlers.append((lambda a: a[1:3] == ["container", "inspect"],
                                  lambda a, i: Result(a, 1, "", "Error response from daemon: busy"))),
     "docker-unavailable"),
    (lambda d: d.handlers.append((lambda a: a[1:3] == ["image", "inspect"],
                                  lambda a, i: Result(a, 1, "", "Cannot connect to the Docker daemon"))),
     "docker-unavailable"),
])
def test_guard_docker_refusals(setup, name):
    d = FakeDaemon()
    populate_unrelated(d)
    setup(d)
    refused(lambda: guard.check_docker(d, PROJECT), name)
    assert not destructive_calls(d)


def test_main_refuses_before_anything_without_the_opt_in(tmp_path, capsys):
    # conftest removed CONTROLLERD_* from the environment: the first check
    # refuses, before any docker call (the conftest stub would fail the
    # test) and before the results file is created.
    out = tmp_path / "results.json"
    code = qmain.main(["--source", str(tmp_path), "--results", str(out)])
    assert code == errors.REFUSALS["not-disposable"]
    assert not out.exists()
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and err[0].startswith("qualify: refused [not-disposable]: ")


def _source_repo(path, files=("compose.yaml", "Dockerfile", "build.sh", "src/controllerd/__init__.py")):
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for f in files:
        commit(path, f, f"{f}\n")
    return git(path, "rev-parse", "HEAD")


def test_guard_source(tmp_path):
    runner = Runner(Deadline(120), Redactor(), dict(os.environ), log=lambda _l: None)
    sha = _source_repo(tmp_path / "src")
    assert guard.check_source(runner, tmp_path / "src") == sha
    refused(lambda: guard.check_source(runner, tmp_path / "missing"), "source")
    (tmp_path / "plain").mkdir()
    refused(lambda: guard.check_source(runner, tmp_path / "plain"), "source")
    _source_repo(tmp_path / "partial", files=("compose.yaml",))
    refused(lambda: guard.check_source(runner, tmp_path / "partial"), "source")
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{tmp_path / 'src'}", str(tmp_path / "shallow")],
                   check=True, capture_output=True)
    assert "shallow" in refused(lambda: guard.check_source(runner, tmp_path / "shallow"), "source").message


# -- teardown scope ----------------------------------------------------------------------------

def run_and_teardown(tmp_path, compose_down_ok=True):
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    populate_run(d)
    populate_concurrent(d)
    ctx.helpers.append("controllerd-self-update-20260101-000000-abc123")
    ctx.images.append("sha256:console")
    d.compose_down_ok = compose_down_ok
    d.calls.clear()
    problems = teardown.teardown(ctx)
    return d, ctx, problems


CONCURRENT = {"container": "c-meanwhile", "network": "n-meanwhile", "volume": "v-meanwhile", "image": "sha256:meanwhile"}


def populate_concurrent(daemon):
    """Created by someone else while the run was going: not in the pre-run
    snapshot, but not the run's either (no label, not recorded)."""
    daemon.concurrent_ids = set(CONCURRENT.values())
    daemon.add("container", CONCURRENT["container"], {PROJECT_LABEL: "another_stack"}, "another_stack-job-1")
    daemon.add("network", CONCURRENT["network"], {}, "started-meanwhile")
    daemon.add("volume", CONCURRENT["volume"], {}, "started-meanwhile")
    daemon.add("image", CONCURRENT["image"], {}, "pulled-meanwhile:latest")


def assert_scoped(d, ctx):
    run_ids = {"c-console", "c-qapp", "c-orphan", "c-helper", "n-default", "n-edge", "v-run", "sha256:qapp", "sha256:console"}
    for c in d.calls:
        assert not any("prune" in a and a != "--no-prune" for a in c), c
        assert c[1:2] != ["system"], c
    for c in destructive_calls(d):
        if c[1] == "compose":
            assert c[c.index("-p") + 1] == PROJECT and "down" in c, c
            continue
        targets = [a for a in c[2:] if not a.startswith("-") and a not in ("rm",)]
        assert targets and set(targets) <= run_ids, c
    for kind in FakeDaemon.KINDS:
        assert ctx.preexisting[kind] <= d.ids(kind), f"a pre-existing {kind} was removed"
        assert not (d.ids(kind) - ctx.preexisting[kind] - set(CONCURRENT.values())), f"{kind}s of the run are left"
        if CONCURRENT[kind] in getattr(d, "concurrent_ids", set()):
            assert CONCURRENT[kind] in d.ids(kind), f"a {kind} someone else made during the run was removed"


def test_teardown_removes_only_the_runs_resources(tmp_path):
    d, ctx, problems = run_and_teardown(tmp_path)
    assert problems == []
    assert_scoped(d, ctx)
    down = [c for c in d.calls if c[1:2] == ["compose"]]
    # Codex r4: no -v (it would delete a pre-existing named volume compose reused).
    assert down and down[0][-4:] == ["down", "--remove-orphans", "--timeout", "20"] and "-v" not in down[0]
    # Codex r2: the console and running self-update helpers are killed first
    # (commands exec'd into them die with them). Codex r4: then the run's
    # containers go (rm -f -v: their anonymous volumes), then compose down;
    # no network, volume or image is removed before compose down.
    kills = [i for i, c in enumerate(d.calls) if c[1:2] == ["kill"]]
    first_down = d.calls.index(down[0])
    rms = [i for i, c in enumerate(d.calls) if c[1:2] == ["rm"]]
    assert kills and rms and max(kills) < min(rms) < first_down, "kill, then rm -v, then compose down"
    assert all(d.calls[i][:4] == ["docker", "rm", "-f", "-v"] for i in rms)
    assert sorted(d.killed) == ["c-console", "c-helper"]
    destructive = destructive_calls(d)
    assert all(c[1:2] in (["kill"], ["rm"]) for c in d.calls[:first_down] if c in destructive), \
        "only kills and container removals precede compose down"
    ok, detail = teardown.verify_scope(ctx)
    assert ok, detail
    # Codex r12: the pass message names its limit (no API proves every create
    # request Docker accepted has finished).
    assert "as of this check" in detail and "could still land later" in detail


def test_teardown_still_cleans_by_label_when_compose_down_fails(tmp_path):
    d, ctx, problems = run_and_teardown(tmp_path, compose_down_ok=False)
    assert len(problems) == 1 and problems[0].startswith("compose down")
    assert_scoped(d, ctx)
    assert teardown.verify_scope(ctx)[0]


def test_teardown_never_removes_a_preexisting_resource_even_with_the_label(tmp_path):
    d = FakeDaemon()
    d.add("container", "c-old", {RUN_LABEL: RUN_ID}, "old")  # somehow labelled before the run
    d.add("volume", "v-old", {PROJECT_LABEL: PROJECT}, "old")
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    d.compose_down_ok = False
    teardown.teardown(ctx)
    assert "c-old" in d.ids("container") and "v-old" in d.ids("volume")


def test_teardown_keeps_a_preexisting_named_volume_compose_reused(tmp_path):
    """Codex r4: compose reuses an existing volume whose name the project
    declares, and `compose down -v` would delete it; the teardown must not."""
    d = FakeDaemon()
    d.add("volume", "v-precious", {}, "precious-data")  # existed before the run, no labels
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    populate_run(d)
    d.declared_volumes = ["precious-data", "qual-vol"]
    problems = teardown.teardown(ctx)
    assert problems == []
    assert "v-precious" in d.ids("volume"), "a pre-existing volume was deleted"
    assert "v-run" not in d.ids("volume"), "the run's own volume is still removed"
    assert teardown.verify_scope(ctx)[0]


def test_main_reports_a_deadline_during_the_startup_checks(tmp_path, monkeypatch, capsys):
    """Codex r4: the deadline firing in the guard's docker queries (before
    execute()) exits with the deadline code, not as an internal error."""
    monkeypatch.setattr(qmain.guard, "check_host", lambda *a, **k: None)

    def slow(*_a, **_k):
        raise errors.DeadlineExceeded("deadline of 60s exceeded (docker)")

    monkeypatch.setattr(qmain.guard, "check_docker", slow)
    out = tmp_path / "results.json"
    code = qmain.main(["--source", str(tmp_path), "--results", str(out)])
    assert code == errors.EXIT_DEADLINE
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "deadline" in err[0] and "internal error" not in err[0], err


def test_verify_scope_reports_leftovers_and_removed_preexisting(tmp_path):
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    d.add("network", "n-left", {RUN_LABEL: RUN_ID}, "left")
    ok, detail = teardown.verify_scope(ctx)
    assert not ok and "left behind" in detail
    del d.res["network"]["n-left"]
    del d.res["volume"]["v-other"]
    ok, detail = teardown.verify_scope(ctx)
    assert not ok and "pre-existing volume" in detail
    d.add("volume", "v-other", {}, "precious-data")
    ctx.helpers.append("controllerd-self-update-x")
    d.add("container", "c-h", {}, "controllerd-self-update-x")
    assert not teardown.verify_scope(ctx)[0]


# -- execute(): teardown always runs ---------------------------------------------------------------

def local_registry(*specs):
    reg = []
    for name, fn, requires in specs:
        fn.__doc__ = fn.__doc__ or f"test scenario {name}"
        scenarios.scenario(name, requires=requires, registry=reg)(fn)
    return reg


def execute(tmp_path, d, ctx, registry, **kw):
    results = Results.create(tmp_path / "results.json", ctx.redact)

    def setup(c):
        populate_run(d)
        populate_concurrent(d)
        c.helpers.append("controllerd-self-update-20260101-000000-abc123")
        c.images.append("sha256:console")
        return "fake fixture"

    kw.setdefault("setup", setup)
    try:
        code = qmain.execute(ctx, results, registry, **kw)
    finally:
        results.close()
    return code, json.loads((tmp_path / "results.json").read_text())


def steps(doc):
    return {s["name"]: s for s in doc["steps"]}


def test_execute_tears_down_after_a_scenario_raises(tmp_path, capsys):
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    ran = []

    def boom(c):
        ran.append("boom")
        raise RuntimeError("scenario blew up")

    def later(c):
        ran.append("later")
        return "fine"

    def independent(c):
        ran.append("independent")
        return "fine"

    reg = local_registry(("boom", boom, ()), ("later", later, ("boom",)), ("independent", independent, ()))
    code, doc = execute(tmp_path, d, ctx, reg)
    assert code == errors.EXIT_FAIL and doc["verdict"] == FAIL and doc["outcome"] == "completed"
    st = steps(doc)
    assert st["boom"]["status"] == FAIL and "scenario blew up" in st["boom"]["detail"]
    assert st["later"]["status"] == SKIP and "requires boom fail" in st["later"]["detail"]
    assert st["independent"]["status"] == PASS and ran == ["boom", "independent"]
    assert st["teardown"]["status"] == PASS and st["teardown_scope"]["status"] == PASS
    assert_scoped(d, ctx)
    assert "verdict: fail" in capsys.readouterr().out


def test_execute_tears_down_after_the_deadline(tmp_path):
    clock = [0.0]
    deadline = Deadline(100, clock=lambda: clock[0])
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d, deadline=deadline)

    def slow(c):
        clock[0] = 101.0  # the deadline passes while the scenario works
        c.runner.run(["docker", "version", "--format", "x"])  # the runner refuses past it
        return "unreachable"

    def never(c):
        raise AssertionError("must not run after the deadline")

    reg = local_registry(("slow", slow, ()), ("never", never, ()))
    code, doc = execute(tmp_path, d, ctx, reg)
    assert code == errors.EXIT_DEADLINE and doc["outcome"] == "deadline" and doc["verdict"] == FAIL
    st = steps(doc)
    assert st["slow"]["status"] == FAIL and "deadline" in st["slow"]["detail"]
    assert st["never"]["status"] == SKIP
    # The teardown ran on its own budget although the run's deadline is spent.
    assert st["teardown"]["status"] == PASS and st["teardown_scope"]["status"] == PASS
    assert_scoped(d, ctx)


def test_execute_tears_down_after_sigterm(tmp_path):
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    sig = qmain.Signals()

    def killed(c):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)  # the handler raises before this ends
        return "unreachable"

    reg = local_registry(("killed", killed, ()), ("after", lambda c: "x", ()))
    sig.install(600)
    try:
        code, doc = execute(tmp_path, d, ctx, reg, signals=sig)
    finally:
        sig.restore()
    assert code == errors.EXIT_INTERRUPTED and doc["outcome"] == "interrupted"
    st = steps(doc)
    assert st["killed"]["status"] == FAIL and st["after"]["status"] == SKIP
    assert st["teardown"]["status"] == PASS
    assert_scoped(d, ctx)


def test_execute_tears_down_when_setup_fails(tmp_path):
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)

    def bad_setup(c):
        populate_run(d)  # got half-way
        raise errors.ScenarioFailed("docker compose up failed")

    reg = local_registry(("one", lambda c: "x", ()))
    code, doc = execute(tmp_path, d, ctx, reg, setup=bad_setup)
    assert code == errors.EXIT_FAIL
    st = steps(doc)
    assert st["fixture"]["status"] == FAIL and st["one"]["status"] == SKIP
    assert st["teardown_scope"]["status"] == PASS
    assert not d.ids("container") and not d.ids("network")


def test_runner_stops_a_command_at_the_deadline_and_its_own_timeout():
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    r = Runner(Deadline(1.0), Redactor(), dict(os.environ), log=lambda _l: None)
    t0 = time.monotonic()
    with pytest.raises(errors.DeadlineExceeded):
        r.run(sleeper, timeout=60)
    assert time.monotonic() - t0 < 15
    r = Runner(Deadline(120), Redactor(), dict(os.environ), log=lambda _l: None)
    with pytest.raises(errors.CommandTimeout):
        r.run(sleeper, timeout=0.5)
    with pytest.raises(TypeError):
        r.run("echo shell string")


def _gone_or_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def test_runner_timeout_kills_descendants_that_ignore_sigterm(tmp_path):
    """Codex r1: the group leader dies on SIGTERM, but a descendant that
    ignores it must still be killed (SIGKILL to the group) before the
    timeout is reported, or it keeps changing the fixture during teardown."""
    pidfile = tmp_path / "child.pid"
    child = ("import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
             "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)")
    leader = ("import subprocess, sys, time; "
              "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
              "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); time.sleep(60)")
    r = Runner(Deadline(120), Redactor(), dict(os.environ), log=lambda _l: None)
    r.GRACE = 1.0
    pid = None
    try:
        with pytest.raises(errors.CommandTimeout):
            r.run([sys.executable, "-c", leader, child, str(pidfile)], timeout=2.0)
        assert pidfile.exists(), "the descendant never started"
        pid = int(pidfile.read_text())
        end = time.monotonic() + 3
        while not _gone_or_zombie(pid) and time.monotonic() < end:
            time.sleep(0.05)
        assert _gone_or_zombie(pid), "a descendant that ignores SIGTERM survived the timeout"
    finally:
        if pid is not None and not _gone_or_zombie(pid):
            os.kill(pid, signal.SIGKILL)


def test_runner_kills_the_group_when_a_signal_lands_during_the_grace_wait(tmp_path):
    """Codex r2: SIGTERM to the harness (Interrupted) while _stop waits out the
    grace period must not skip the SIGKILL: the command would keep running
    into the teardown."""
    pidfile = tmp_path / "cmd.pid"
    stubborn = ("import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)")
    r = Runner(Deadline(120), Redactor(), dict(os.environ), log=lambda _l: None)
    r.GRACE = 30.0  # the signal arrives well inside it

    def interrupt(signum, _frame):
        raise errors.Interrupted(signum)

    saved = signal.signal(signal.SIGALRM, interrupt)
    pid = None
    try:
        signal.setitimer(signal.ITIMER_REAL, 2.5)  # the command times out at 1.0s
        t0 = time.monotonic()
        with pytest.raises(errors.Interrupted):
            r.run([sys.executable, "-c", stubborn, str(pidfile)], timeout=1.0)
        assert time.monotonic() - t0 < 15
        pid = int(pidfile.read_text())
        end = time.monotonic() + 3
        while not _gone_or_zombie(pid) and time.monotonic() < end:
            time.sleep(0.05)
        assert _gone_or_zombie(pid), "the command survived a signal during the grace wait"
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, saved)
        if pid is not None and not _gone_or_zombie(pid):
            os.kill(pid, signal.SIGKILL)


def test_a_signal_while_the_child_starts_still_stops_it(monkeypatch):
    """Codex r3: SIGTERM (or the alarm) landing inside Popen, after the child
    exists but before the runner holds it, must not let the child escape."""
    signals = qmain.Signals()
    real = subprocess.Popen
    started = []

    def popen_then_signal(*a, **k):
        p = real(*a, **k)
        started.append(p)
        signals.handler(signal.SIGTERM, None)  # as if delivered right now
        return p

    monkeypatch.setattr(subprocess, "Popen", popen_then_signal)
    r = Runner(Deadline(120), Redactor(), dict(os.environ), log=lambda _l: None)
    r.GRACE = 2.0
    try:
        with pytest.raises(errors.Interrupted):
            r.run([sys.executable, "-c", "import time; time.sleep(60)"], timeout=60)
        assert started, "the child was never started"
        assert _gone_or_zombie(started[0].pid), "the child escaped the runner"
    finally:
        for p in started:
            if p.poll() is None:
                p.kill()
                p.wait()
    # Outside a child start the handler raises at once, as before.
    with pytest.raises(errors.Interrupted):
        qmain.Signals().handler(signal.SIGTERM, None)


def test_self_update_watches_qapp_once_update_service_passed(tmp_path):
    """Codex r3: the self-update must not recreate or restart qapp either,
    once qapp's own update has settled it."""
    ctx = make_ctx(tmp_path, FakeDaemon())
    assert "qapp" not in scenarios.self_update_bystanders(ctx)
    ctx.state["qapp_settled"] = True
    assert set(scenarios.self_update_bystanders(ctx)) >= {"qjob", "qtfd", "qproxy", "qapp"}


def test_console_exec_timeout_kills_the_console(tmp_path):
    """Codex r2: killing the local docker exec client leaves the command
    running inside the container; a timeout must kill the console."""
    d = FakeDaemon()
    populate_run(d)
    ctx = make_ctx(tmp_path, d)

    def hang(argv, _input):
        raise errors.CommandTimeout("docker exec controllerd ... timed out after 5s")

    d.handlers.append((lambda a: a[1:2] == ["exec"], hang))
    with pytest.raises(errors.CommandTimeout):
        scenarios.console_exec(ctx, "controllerd", "update", "--no-prompt")
    assert d.killed == ["controllerd"]
    d.killed.clear()
    d.handlers[:] = [(lambda a: a[1:2] == ["exec"], lambda a, i: Result(a, 0, "ok\n", ""))]
    assert scenarios.console_exec(ctx, "controllerd", "--version").ok
    assert d.killed == [], "a command that finishes never kills the console"


def test_console_exec_sets_variables_for_one_command(tmp_path):
    """compose_target_env sets the CONTROLLERD_COMPOSE_* settings per command:
    `docker exec -e NAME=value` before the container name, nothing otherwise."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    seen = []
    d.handlers.append((lambda a: a[1:2] == ["exec"], lambda a, i: seen.append(a) or Result(a, 0, "", "")))
    scenarios.console_exec(ctx, "controllerd", "--version")
    scenarios.console_exec(ctx, "controllerd", "update", env={"CONTROLLERD_COMPOSE_ENV_MODE": "isolated",
                                                             "CONTROLLERD_COMPOSE_FILES": '["/opt/docker/x.yml"]'})
    assert seen == [
        ["docker", "exec", "controllerd", "controllerd", "--version"],
        ["docker", "exec", "-e", "CONTROLLERD_COMPOSE_ENV_MODE=isolated",
         "-e", 'CONTROLLERD_COMPOSE_FILES=["/opt/docker/x.yml"]', "controllerd", "controllerd", "update"],
    ]


def test_compose_target_env_refusals_must_name_the_fix(tmp_path):
    ctx = make_ctx(tmp_path, FakeDaemon())
    ok = Result([], 0, "", "")
    with pytest.raises(errors.ScenarioFailed, match="the update succeeded"):
        scenarios.expect_refusal(ctx, ok, "isolated without files", ("CONTROLLERD_COMPOSE_FILES",))
    vague = Result([], 1, "", "controllerd: something went wrong")
    with pytest.raises(errors.ScenarioFailed, match="does not name CONTROLLERD_COMPOSE_FILES"):
        scenarios.expect_refusal(ctx, vague, "isolated without files", ("CONTROLLERD_COMPOSE_FILES",))
    crashed = Result([], 2, "", "CONTROLLERD_COMPOSE_FILES")
    with pytest.raises(errors.ScenarioFailed, match="exit 2"):
        scenarios.expect_refusal(ctx, crashed, "x", ("CONTROLLERD_COMPOSE_FILES",))
    good = Result([], 1, "   skipped: ... CONTROLLERD_COMPOSE_FILES ...", "")
    assert scenarios.expect_refusal(ctx, good, "x", ("CONTROLLERD_COMPOSE_FILES",)) == "x"
    info = {"Config": {"Env": ["QUAL_PASSED=passed-1", "PATH=/bin", "EMPTY=", "ODD"]}}
    assert scenarios.container_env(info) == {"QUAL_PASSED": "passed-1", "PATH": "/bin", "EMPTY": ""}


def test_a_console_that_survives_the_kill_aborts_the_run(tmp_path, monkeypatch):
    """Codex r5: if docker kill fails after a console command timed out, the
    command may still run: the run stops (later scenarios skipped, verdict
    fail, teardown still runs) instead of carrying on beside it."""
    monkeypatch.setattr(scenarios, "KILL_WAIT", 0.0, raising=False)
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)

    def hang(argv, _input):
        raise errors.CommandTimeout("docker exec controllerd ... timed out after 5s")

    d.handlers.append((lambda a: a[1:2] == ["exec"], hang))
    d.handlers.append((lambda a: a[1:2] == ["kill"] and "controllerd" in a,
                       lambda a, i: Result(a, 1, "", "Error response from daemon: cannot kill")))
    ran = []

    def stuck(c):
        ran.append("stuck")
        scenarios.console_exec(c, "controllerd", "update", "--no-prompt")

    def after(c):
        ran.append("after")
        return "fine"

    reg = local_registry(("stuck", stuck, ()), ("after", after, ()))
    code, doc = execute(tmp_path, d, ctx, reg)
    st = steps(doc)
    assert ran == ["stuck"], "a scenario ran beside a command that could not be stopped"
    assert st["stuck"]["status"] == FAIL and "not confirmed stopped" in st["stuck"]["detail"]  # wording: r6
    assert st["after"]["status"] == SKIP
    assert code == errors.EXIT_FAIL and doc["verdict"] == FAIL and doc["outcome"] == "aborted"
    assert "teardown" in st


def test_kill_console_needs_docker_to_confirm_the_stop(tmp_path, monkeypatch):
    """Codex r6: a failed inspect is not a confirmation that the console
    stopped, and a docker kill that times out must not escape as a plain
    timeout (which lets the next scenarios run)."""
    monkeypatch.setattr(scenarios, "KILL_WAIT", 0.0, raising=False)

    def ctx_with(kill, inspect):
        d = FakeDaemon()
        populate_run(d)
        d.handlers.append((lambda a: a[1:2] == ["kill"], kill))
        d.handlers.append((lambda a: a[1:3] == ["container", "inspect"], inspect))
        return make_ctx(tmp_path, d)

    def kill_fails(a, _i):
        return Result(a, 1, "", "Error response from daemon: cannot kill")

    def kill_hangs(a, _i):
        raise errors.CommandTimeout("docker kill controllerd ... timed out after 60s")

    def inspect_fails(a, _i):
        return Result(a, 1, "", "Cannot connect to the Docker daemon")

    def inspect_stopped(a, _i):
        return Result(a, 0, json.dumps([{"Id": "c-console", "State": {"Running": False, "Status": "exited"}}]), "")

    def inspect_gone(a, _i):
        return Result(a, 1, "", "Error response from daemon: No such container: controllerd")

    with pytest.raises(errors.RunAborted, match="could not be read"):
        scenarios.kill_console(ctx_with(kill_fails, inspect_fails))
    with pytest.raises(errors.RunAborted, match="docker kill timed out"):
        scenarios.kill_console(ctx_with(kill_hangs, inspect_fails))
    scenarios.kill_console(ctx_with(kill_hangs, inspect_stopped))  # confirmed stopped: fine
    scenarios.kill_console(ctx_with(kill_fails, inspect_gone))  # gone: fine


def test_a_signal_entering_the_teardown_does_not_skip_it(tmp_path):
    """Codex r6: SIGTERM landing as execute() enters its finally (before the
    disarm) must not skip the teardown."""
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)

    class LateSignal(qmain.Signals):
        fired = False

        def disarm(self):
            if not self.fired:
                self.fired = True
                self.handler(signal.SIGTERM, None)  # as if delivered right here
            super().disarm()

    removed = []

    def remove(c):
        removed.append(True)
        return teardown.teardown(c)

    reg = local_registry(("fine", lambda c: "ok", ()))
    code, doc = execute(tmp_path, d, ctx, reg, signals=LateSignal(), remove=remove)
    assert removed, "the teardown was skipped"
    assert doc["outcome"] == "interrupted" and code == errors.EXIT_INTERRUPTED
    assert steps(doc)["teardown_scope"]["status"] == PASS


def test_a_signal_as_the_teardown_block_begins_does_not_skip_it(tmp_path):
    """Codex r7: the signal landing before finish() reaches its disarm guard
    (as finish() is entered) must not skip the teardown either."""
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    signals = qmain.Signals()  # armed, handlers not installed: invoked by hand
    fired = []

    def tracer(frame, event, _arg):
        if event == "call" and frame.f_code.co_name == "finish" and not fired:
            fired.append(True)
            signals.handler(signal.SIGTERM, None)  # raises Interrupted here
        return None

    removed = []

    def remove(c):
        removed.append(True)
        return teardown.teardown(c)

    reg = local_registry(("fine", lambda c: "ok", ()))
    old = sys.gettrace()
    sys.settrace(tracer)
    try:
        code, doc = execute(tmp_path, d, ctx, reg, signals=signals, remove=remove)
    finally:
        sys.settrace(old)
    assert fired, "the signal was never injected (no finish() in execute)"
    assert removed, "the teardown was skipped"
    assert doc["outcome"] == "interrupted" and code == errors.EXIT_INTERRUPTED


def test_teardown_removes_the_console_image_nobody_recorded(tmp_path):
    """Codex r7: build.sh tags controllerd:local without a run label; if the
    run fails before a scenario records it, the teardown must still find it
    (and the scope check must notice it if it can't be removed)."""
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    d.add("image", "sha256:built", {}, "controllerd:local")  # built during the run, never recorded
    assert teardown.teardown(ctx) == []
    assert "sha256:built" not in d.ids("image"), "the console image was left behind"
    assert teardown.verify_scope(ctx)[0]
    # It can't be removed: the scope check says so instead of passing.
    d2 = FakeDaemon()
    ctx2 = make_ctx(tmp_path / "2", d2)
    ctx2.preexisting = teardown.snapshot(ctx2)
    d2.add("image", "sha256:built", {}, "controllerd:local")
    d2.handlers.append((lambda a: a[1:3] == ["image", "rm"], lambda a, i: Result(a, 1, "", "image is in use")))
    teardown.teardown(ctx2)
    ok, detail = teardown.verify_scope(ctx2)
    assert not ok and "image" in detail, detail
    # A controllerd:local that predates the run is never touched.
    d3 = FakeDaemon()
    d3.add("image", "sha256:old", {}, "controllerd:local")
    ctx3 = make_ctx(tmp_path / "3", d3)
    ctx3.preexisting = teardown.snapshot(ctx3)
    teardown.teardown(ctx3)
    assert "sha256:old" in d3.ids("image")


def test_a_failed_snapshot_removes_nothing(tmp_path):
    """Codex r8: without the pre-run snapshot nothing tells an older
    controllerd:local from the run's; the run stopped before creating
    anything, so the teardown removes nothing."""
    d = FakeDaemon()
    populate_unrelated(d)
    d.add("image", "sha256:old", {}, "controllerd:local")

    def broken_snapshot(c):
        raise RuntimeError("listing images failed: daemon hiccup")

    ctx = make_ctx(tmp_path, d)
    code, doc = execute(tmp_path, d, ctx, local_registry(("fine", lambda c: "ok", ())), snapshot=broken_snapshot)
    assert "sha256:old" in d.ids("image"), "a pre-existing image was removed"
    assert destructive_calls(d) == []
    assert code == errors.EXIT_FAIL and steps(doc)["teardown_scope"]["status"] == FAIL


def test_an_image_the_helper_tags_during_teardown_is_removed_or_caught(tmp_path):
    """Codex r8: a running self-update helper may tag a new controllerd:local
    before it is killed; the teardown looks for the tag after the kills, and
    the scope check looks again."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    d.add("image", "sha256:a", {}, "controllerd:local")
    ctx.note_image("sha256:a")  # as the fixture records it after build.sh (Codex r11)
    d.add("container", "c-helper", {}, "controllerd-self-update-20260101-000000-abc123")

    def helper_finishes_then_dies(argv, _input):
        d.res["image"]["sha256:a"]["name"] = ""  # the tag moves to the new build
        d.add("image", "sha256:b", {}, "controllerd:local")
        return d.answer(argv)

    d.handlers.append((lambda a: a[1:2] == ["kill"], helper_finishes_then_dies))
    teardown.teardown(ctx)
    assert "sha256:b" not in d.ids("image"), "the image the helper tagged was left behind"
    assert "sha256:a" not in d.ids("image"), "the superseded console image was left behind"
    assert teardown.verify_scope(ctx)[0]
    # Tagged after the teardown looked (it can't be removed): the scope check says so.
    d.add("image", "sha256:c", {}, "controllerd:local")
    ok, detail = teardown.verify_scope(ctx)
    assert not ok and "image" in detail, detail


def test_teardown_sweeps_again_for_resources_created_after_the_kills(tmp_path):
    """Codex r11: a container the daemon was still creating when its client
    was killed can appear after the first sweep; the teardown looks again."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    populate_run(d)
    late = []

    def lands_after_compose_down(argv, _input):
        res = d.answer(argv)
        if not late:
            late.append(True)
            d.add("container", "c-late", {PROJECT_LABEL: PROJECT}, f"{PROJECT}-qapp-2")
        return res

    d.handlers.append((lambda a: a[1:2] == ["compose"] and "down" in a, lands_after_compose_down))
    assert teardown.teardown(ctx) == []
    assert "c-late" not in d.ids("container"), "a container created during the teardown was left behind"
    assert teardown.verify_scope(ctx)[0]


def test_every_console_image_the_run_sees_is_recorded(tmp_path):
    """Codex r11: a console image superseded by a later rebuild must still be
    recorded, so the teardown removes it."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    d.add("image", "sha256:first", {}, "controllerd:local")
    fixture.note_console_image(ctx)
    assert "sha256:first" in ctx.images


def _shared_tag_daemon(tags):
    """controllerd:local added by the run to an image that predates it
    (a cached build reusing its ID); `tags` are the image's tags."""
    d = FakeDaemon()
    d.add("image", "sha256:shared", {}, "other:tag")
    state = {"tagged": False, "untagged": []}

    def inspect(argv, _input):
        if not state["tagged"]:
            return Result(argv, 1, "", "Error: No such image: controllerd:local")
        if "--format" in argv:
            return Result(argv, 0, "sha256:shared\n", "")
        return Result(argv, 0, json.dumps([{"Id": "sha256:shared", "RepoTags": tags}]), "")

    def untag(argv, _input):
        state["untagged"].append(argv)
        state["tagged"] = False
        return Result(argv, 0, "Untagged: controllerd:local\n", "")

    d.handlers.append((lambda a: a[1:3] == ["image", "inspect"] and a[-1] == "controllerd:local", inspect))
    d.handlers.append((lambda a: a[1:3] == ["image", "rm"] and a[-1] == "controllerd:local", untag))
    return d, state


def test_teardown_drops_the_console_tag_from_a_reused_preexisting_image(tmp_path):
    """Codex r18: a cached build can give controllerd:local the ID of an
    image that predates the run; the image stays, the tag must go (the guard
    proved it absent before the run), and the scope check must look at it."""
    d, state = _shared_tag_daemon(["other:tag", "controllerd:local"])
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    state["tagged"] = True  # the run's build
    assert teardown.teardown(ctx) == []
    assert state["untagged"] and all("-f" not in c for c in state["untagged"]), "only the tag, never forced"
    assert "sha256:shared" in d.ids("image")
    assert teardown.verify_scope(ctx)[0]
    # The image has no other tag: left in place, and reported.
    d2, state2 = _shared_tag_daemon(["controllerd:local"])
    ctx2 = make_ctx(tmp_path / "2", d2)
    ctx2.preexisting = teardown.snapshot(ctx2)
    state2["tagged"] = True
    problems = teardown.teardown(ctx2)
    assert any("predates the run" in p for p in problems), problems
    assert "sha256:shared" in d2.ids("image") and not state2["untagged"]
    ok, detail = teardown.verify_scope(ctx2)
    assert not ok and "controllerd:local" in detail, detail


def test_verify_scope_catches_a_recorded_image_that_could_not_be_removed(tmp_path):
    """Codex r5: image removal errors are tolerated in the teardown, so the
    scope check must notice a recorded (unlabelled) image that is still there."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    d.add("image", "sha256:recorded", {}, "")
    ctx.images.append("sha256:recorded")
    d.handlers.append((lambda a: a[1:3] == ["image", "rm"], lambda a, i: Result(a, 1, "", "image is in use")))
    teardown.teardown(ctx)
    ok, detail = teardown.verify_scope(ctx)
    assert not ok and "image" in detail, detail


def test_a_broken_log_never_stops_a_command_or_the_teardown():
    """Codex r9: stderr closed (output piped through head) made logging raise
    BrokenPipeError before the teardown's commands."""
    def broken(_line):
        raise BrokenPipeError(32, "Broken pipe")

    r = Runner(Deadline(60), Redactor(), dict(os.environ), log=broken)
    r.log("== teardown")  # must not raise
    res = r.run([sys.executable, "-c", "import sys; sys.exit(3)"], timeout=30)  # logs the argv and the failure
    assert res.code == 3
    assert r.with_deadline(Deadline(5)).run([sys.executable, "-c", "pass"], timeout=30).ok


def test_a_stalled_stderr_never_blocks_commands_or_the_teardown(monkeypatch):
    """Codex r13: a stderr pipe nobody drains made the default log block
    before the teardown's first command; it must not."""
    from qualkit import runner as qrunner
    release = threading.Event()

    class Stalled:
        def write(self, _s):
            release.wait(30)  # a full pipe: write() doesn't return

        def flush(self):
            pass

    def stalled_write(_fd, _data):
        release.wait(30)
        return 0

    monkeypatch.setattr(sys, "stderr", Stalled())
    writer = getattr(qrunner, "_BackgroundWriter", None)
    if writer is not None:  # a fresh one, whose thread writes to a stalled fd
        monkeypatch.setattr(qrunner, "STDERR_LOG", writer(2, maxsize=4, write=stalled_write))
    done = threading.Event()

    def go():
        r = Runner(Deadline(60), Redactor(), dict(os.environ))  # the default log
        for _ in range(20):
            r.log("== teardown")
        r.run([sys.executable, "-c", "pass"], timeout=30)
        done.set()

    t = threading.Thread(target=go, daemon=True)
    t.start()
    try:
        assert done.wait(10), "logging blocked the run on a stalled stderr"
    finally:
        release.set()


QUALIFICATION_DIR = str(Path(__file__).resolve().parent.parent / "qualification")


def test_a_stalled_stderr_does_not_abort_the_interpreter_at_exit():
    """Codex r14: a log thread stuck in a buffered sys.stderr write holds its
    lock, and the interpreter aborts (SIGABRT) at exit. The writer uses the
    raw descriptor, so the exit is clean even with nobody reading stderr."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "from qualkit.runner import Runner, Deadline, Redactor\n"
        "import qualkit.runner as qr\n"
        "r = Runner(Deadline(60), Redactor(), {})\n"
        "for i in range(4000): r.log('x' * 200)\n"
        "qr.STDERR_LOG.flush(0.5)\n"
        "print('done', flush=True)\n"
    )
    p = subprocess.Popen([sys.executable, "-c", code, QUALIFICATION_DIR],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # stderr never read: it fills
    try:
        rc = p.wait(timeout=30)
        assert rc == 0, f"exit status {rc} (SIGABRT is -6)"
        assert p.stdout.read().strip() == b"done"
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
        p.stdout.close()
        p.stderr.close()


def test_a_stalled_stdout_never_blocks_the_summary(tmp_path, monkeypatch):
    """Codex r14: the final summary on a stdout nobody drains must not hang
    the run after its teardown."""
    from qualkit import runner as qrunner
    release = threading.Event()

    class Stalled:
        def write(self, _s):
            release.wait(30)

        def flush(self):
            pass

    def stalled_write(_fd, _data):
        release.wait(30)
        return 0

    writer = getattr(qrunner, "_BackgroundWriter", None)
    if writer is not None:
        monkeypatch.setattr(qmain, "STDOUT_OUT", writer(1, maxsize=4, write=stalled_write), raising=False)
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    done = threading.Event()

    def go():
        execute(tmp_path, d, ctx, local_registry(("fine", lambda c: "ok", ())))
        done.set()

    monkeypatch.setattr(sys, "stdout", Stalled())
    t = threading.Thread(target=go, daemon=True)
    t.start()
    try:
        assert done.wait(10), "the summary blocked the run on a stalled stdout"
    finally:
        release.set()


def test_readme_states_that_results_io_is_not_bounded():
    """Codex r19: the teardown budget bounds Docker commands, not a blocked
    fsync of the results file; the README must not claim more."""
    text = (Path(QUALIFICATION_DIR) / "README.md").read_text()
    assert "budget for its Docker" in text and "keep\n`--results` on local disk" in text


def test_startup_messages_never_block_on_a_stalled_stderr(tmp_path, monkeypatch):
    """Codex r19: a refusal (or the interrupted/deadline line) printed with a
    blocking print hung on a stalled stderr; it goes through the writer."""
    from qualkit import runner as qrunner
    release = threading.Event()

    class Stalled:
        def write(self, _s):
            release.wait(30)

        def flush(self):
            pass

    def stalled_write(_fd, _data):
        release.wait(30)
        return 0

    writer = getattr(qrunner, "_BackgroundWriter", None)
    if writer is not None:
        monkeypatch.setattr(qmain, "STDERR_LOG", writer(2, maxsize=4, write=stalled_write), raising=False)
    monkeypatch.setattr(sys, "stderr", Stalled())
    done = threading.Event()
    got = []

    def go():
        got.append(qmain.main(["--source", str(tmp_path), "--results", str(tmp_path / "r.json")]))
        done.set()

    t = threading.Thread(target=go, daemon=True)
    # main() installs signal handlers: only allowed on the main thread, so
    # run the refusal path (it refuses before any docker call) with handlers stubbed.
    monkeypatch.setattr(qmain.Signals, "install", lambda self, s: None)
    monkeypatch.setattr(qmain.Signals, "restore", lambda self: None)
    t.start()
    try:
        assert done.wait(15), "a startup message blocked on a stalled stderr"
        assert got == [errors.REFUSALS["not-disposable"]]
    finally:
        release.set()


def test_a_failed_results_write_keeps_the_previous_document(tmp_path, monkeypatch):
    """Codex r9: a write that fails part-way (disk full) must leave the last
    complete document, not truncated JSON, and must not stop the run."""
    from qualkit import results as qresults
    res = Results.create(tmp_path / "r.json", Redactor())
    try:
        res.record("first", PASS, 1.0, "kept")
        real = os.write
        calls = []

        def prefix_then_enospc(fd, data):
            calls.append(1)
            if len(calls) == 1:
                return real(fd, bytes(data[:10]))
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(qresults.os, "write", prefix_then_enospc)
        res.record("second", PASS, 1.0, "lost")  # must not raise
        assert "No space left" in res.write_error
    finally:
        res.close()
    doc = json.loads((tmp_path / "r.json").read_text())
    assert [s["name"] for s in doc["steps"]] == ["first"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["r.json"], "a temporary file was left behind"


def test_an_earlier_failed_results_write_fails_the_verdict(tmp_path, monkeypatch, capsys):
    """Codex r10: a write that failed mid-run and later ones that recovered
    must not end in a document that says pass while the run exits 1."""
    from qualkit import results as qresults
    real = os.replace
    calls = []

    def replace_fails_once(src, dst):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real(src, dst)

    monkeypatch.setattr(qresults.os, "replace", replace_fails_once)
    d = FakeDaemon()
    populate_unrelated(d)
    ctx = make_ctx(tmp_path, d)
    code, doc = execute(tmp_path, d, ctx, local_registry(("fine", lambda c: "ok", ())))
    assert code == errors.EXIT_FAIL
    assert doc["verdict"] == FAIL and doc["exit_code"] == errors.EXIT_FAIL
    assert "No space left" in doc["results_write_error"]
    assert "verdict: fail" in capsys.readouterr().out


def test_container_running_tells_an_inspect_error_from_gone(tmp_path):
    """Codex r10: an inspect error is "unknown", never "the helper is gone"."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    d.handlers.append((lambda a: a[1:3] == ["container", "inspect"] and a[-1] == "h-err",
                       lambda a, i: Result(a, 1, "", "Cannot connect to the Docker daemon")))
    d.handlers.append((lambda a: a[1:3] == ["container", "inspect"] and a[-1] == "h-gone",
                       lambda a, i: Result(a, 1, "", "Error response from daemon: No such container: h-gone")))
    d.add("container", "h-up", {}, "h-up")
    assert scenarios.container_running(ctx, "h-err") is None
    assert scenarios.container_running(ctx, "h-gone") is False
    assert scenarios.container_running(ctx, "h-up") is True


def test_an_inspect_error_on_the_console_tag_is_not_absence(tmp_path):
    """Codex r10: if controllerd:local can't be inspected, the teardown and
    the scope check must say so rather than pass over a possible leftover."""
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    ctx.preexisting = teardown.snapshot(ctx)
    d.add("image", "sha256:built", {}, "controllerd:local")
    d.handlers.append((lambda a: a[1:3] == ["image", "inspect"],
                       lambda a, i: Result(a, 1, "", "Cannot connect to the Docker daemon")))
    problems = teardown.teardown(ctx)
    assert any("controllerd:local" in p for p in problems), problems
    try:
        ok, _detail = teardown.verify_scope(ctx)
    except RuntimeError:
        ok = False  # execute() turns this into a failed scope check
    assert not ok


def test_results_write_finishes_short_writes(tmp_path, monkeypatch):
    """Codex r5: os.write may write only a prefix (disk full, quota); the
    results file must still be complete JSON."""
    from qualkit import results as qresults
    real = os.write
    monkeypatch.setattr(qresults.os, "write", lambda fd, data: real(fd, bytes(data[:7])))
    res = Results.create(tmp_path / "r.json", Redactor())
    try:
        res.record("step", PASS, 1.0, "x" * 500)
    finally:
        res.close()
    doc = json.loads((tmp_path / "r.json").read_text())
    assert doc["steps"][0]["detail"] == "x" * 500


def test_console_exec_client_killed_by_a_signal_kills_the_console(tmp_path):
    """Codex r17: the docker exec client killed (OOM killer) leaves the
    command running inside the console, as a timeout does."""
    d = FakeDaemon()
    populate_run(d)
    ctx = make_ctx(tmp_path, d)
    d.handlers.append((lambda a: a[1:2] == ["exec"], lambda a, i: Result(a, -9, "", "")))
    res = scenarios.console_exec(ctx, "controllerd", "update", "--no-prompt")
    assert res.code == -9
    assert d.killed == ["controllerd"]
    d.killed.clear()
    # Codex r18: the command inside killed by a signal (docker exec passes 137 on).
    d.handlers[:] = [(lambda a: a[1:2] == ["exec"], lambda a, i: Result(a, 137, "", ""))]
    assert scenarios.console_exec(ctx, "controllerd", "update").code == 137
    assert d.killed == ["controllerd"]
    d.killed.clear()
    d.handlers[:] = [(lambda a: a[1:2] == ["exec"], lambda a, i: Result(a, 1, "", "update failed"))]
    assert scenarios.console_exec(ctx, "controllerd", "update").code == 1
    assert d.killed == [], "an ordinary failure (the command's own exit code) doesn't kill the console"


def test_a_signal_during_the_startup_checks_stops_the_check_and_exits_4(tmp_path, monkeypatch, capsys):
    """Codex r17: handlers are installed before the startup checks, so
    SIGTERM there exits 4 with one line (the runner stops the check's command
    group) instead of killing Python around it."""
    monkeypatch.setattr(qmain.guard, "check_host", lambda *a, **k: None)

    def sigterm_during_check(*_a, **_k):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(1)  # the handler raises here
        raise AssertionError("SIGTERM was not handled")

    monkeypatch.setattr(qmain.guard, "check_docker", sigterm_during_check)
    saved = signal.getsignal(signal.SIGTERM)
    try:
        code = qmain.main(["--source", str(tmp_path), "--results", str(tmp_path / "r.json")])
    finally:
        assert signal.getsignal(signal.SIGTERM) == saved, "handlers were not restored"
    assert code == errors.EXIT_INTERRUPTED
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1 and "interrupted" in err[0], err


def status_ctx(tmp_path, check_writes=None):
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    ctx.layout.data.mkdir(parents=True)
    good = {"repos": [{"name": n, "state": "ok", "error": "", "blockers": []} for n in ("controllerd", "qapp", "qproxy")],
            "skipped": []}
    snap = ctx.layout.data / "snapshot.json"
    snap.write_text(json.dumps(good))  # what status --json saved

    def exec_(argv, _input):
        # Stage 3c: the fixture's target is adopted first (show, then
        # confirm exactly the digest shown).
        command = argv[len(argv) - argv[::-1].index("controllerd"):]  # after the container's name
        ctx.state.setdefault("execs", []).append(command)
        if command[:2] == ["adopt", "--show"]:
            return Result(argv, 0, "The Compose target ...\nDigest: %s\n" % ("ab" * 32), "")
        if command[:2] == ["adopt", "--confirm"]:
            return Result(argv, 0, "Adopted: generation 1", "")
        if "status" in argv:
            return Result(argv, 0, json.dumps(good), "")
        if "check" in argv:
            if check_writes is not None:
                tmp = snap.with_suffix(".tmp")
                tmp.write_text(json.dumps(check_writes(good)))
                os.replace(tmp, snap)
            return Result(argv, 0, "", "")
        return Result(argv, 1, "", "unexpected")

    d.handlers.append((lambda a: a[1:2] == ["exec"], exec_))
    return ctx


def test_status_requires_check_to_write_a_clean_snapshot(tmp_path):
    """Codex r2: status --json already saves snapshot.json, so a check that
    writes nothing (or writes errors) must not pass."""
    ctx = status_ctx(tmp_path / "a", check_writes=lambda g: g)
    assert "up to date" in scenarios.status(ctx)
    # Stage 3c: adopted first, confirming the digest --show printed.
    assert [e[:2] for e in ctx.state["execs"]][:3] == [["adopt", "--show"], ["adopt", "--confirm"], ["status", "--json"]]
    assert ctx.state["execs"][1][2] == "ab" * 32
    with pytest.raises(errors.ScenarioFailed, match="did not write snapshot.json"):
        scenarios.status(status_ctx(tmp_path / "b"))

    def with_error(g):
        g = json.loads(json.dumps(g))
        g["repos"][1].update(state="error", error="fetch failed")
        return g

    with pytest.raises(errors.ScenarioFailed, match="qapp: error fetch failed"):
        scenarios.status(status_ctx(tmp_path / "c", check_writes=with_error))

    def with_skip(g):
        return {**g, "skipped": [{"service": "qapp"}]}

    with pytest.raises(errors.ScenarioFailed, match="skipped services: qapp"):
        scenarios.status(status_ctx(tmp_path / "d", check_writes=with_skip))


def _bystander_ctx(infos):
    class Ctx:
        def service_container(self, svc):
            return infos[svc]
    return Ctx()


def _container(cid, started="2026-01-01T00:00:01Z", status="exited", running=False, finished="2026-01-01T00:00:02Z"):
    return {"Id": cid, "Config": {"Labels": {"com.docker.compose.project.config_files": "/opt/docker/tfd.yml"}},
            "State": {"Status": status, "Running": running, "StartedAt": started, "FinishedAt": finished,
                      "ExitCode": 0},
            "RestartCount": 0}


def test_check_bystanders_catches_a_started_or_restarted_container():
    """Codex r1: an update that only starts the exited qjob (or restarts
    qtfd) keeps the container ID and labels; the run state must give it away."""
    infos = {"qjob": _container("j"), "qtfd": _container("t", status="running", running=True,
                                                         finished="0001-01-01T00:00:00Z"),
             "qproxy": _container("p", status="running", running=True, finished="0001-01-01T00:00:00Z")}
    ctx = _bystander_ctx(infos)
    before = scenarios.bystanders(ctx)
    scenarios.check_bystanders(ctx, before, "the update")  # unchanged: fine
    infos["qjob"] = _container("j", started="2026-01-01T00:05:00Z", status="running", running=True)
    with pytest.raises(errors.ScenarioFailed, match="qjob was started, restarted or stopped"):
        scenarios.check_bystanders(ctx, before, "the update")
    infos["qjob"] = _container("j", started="2026-01-01T00:05:00Z", finished="2026-01-01T00:05:01Z")
    with pytest.raises(errors.ScenarioFailed, match="qjob was started"):
        scenarios.check_bystanders(ctx, before, "the update")  # ran again and exited again
    infos["qjob"] = _container("j")
    infos["qtfd"] = _container("t", started="2026-01-01T00:09:00Z", status="running", running=True,
                               finished="0001-01-01T00:00:00Z")
    with pytest.raises(errors.ScenarioFailed, match="qtfd was started, restarted or stopped"):
        scenarios.check_bystanders(ctx, before, "the update")


def test_update_bystanders_include_the_proxy_and_the_console():
    """Codex r2: a restart of the proxy or the console keeps its container ID;
    qapp's update must catch it from the run state, like qjob/qtfd."""
    running = dict(status="running", running=True, finished="0001-01-01T00:00:00Z")
    infos = {"qjob": _container("j"), "qtfd": _container("t", **running), "qproxy": _container("p", **running)}
    console = {"cur": _container("c", **running)}

    class Ctx:
        def service_container(self, svc):
            return infos[svc]

        def inspect(self, ref, kind="container"):
            assert ref == "controllerd"
            return console["cur"]

    ctx = Ctx()
    assert "qproxy" in scenarios.bystanders(ctx), "the proxy is a bystander of every update by default"
    before = scenarios.bystanders(ctx, console=True)
    scenarios.check_bystanders(ctx, before, "the update")
    infos["qproxy"] = _container("p", **{**running, "started": "2026-01-01T00:07:00Z"})
    with pytest.raises(errors.ScenarioFailed, match="qproxy was started, restarted or stopped"):
        scenarios.check_bystanders(ctx, before, "the update")
    infos["qproxy"] = _container("p", **running)
    console["cur"] = _container("c", **{**running, "started": "2026-01-01T00:07:00Z"})
    with pytest.raises(errors.ScenarioFailed, match="console was started, restarted or stopped"):
        scenarios.check_bystanders(ctx, before, "the update")
    console["cur"] = _container("c2", **running)
    with pytest.raises(errors.ScenarioFailed, match="console was recreated"):
        scenarios.check_bystanders(ctx, before, "the update")


def test_clean_env_passes_no_docker_compose_git_or_token_variables():
    env = clean_env({"PATH": "/bin", "DOCKER_HOST": "tcp://x", "COMPOSE_PROJECT_NAME": "zz", "GIT_DIR": "/x",
                     "GITHUB_TOKEN": "t", "ACTIONS_RUNTIME_TOKEN": "t", "https_proxy": "p", "CONTROLLERD_X": "1"})
    assert env["PATH"] == "/bin" and env["HOME"] == "/root"
    assert set(env) == {"PATH", "HOME", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT"}


# -- redaction ---------------------------------------------------------------------------------

def test_results_never_contain_generated_values(tmp_path):
    red = Redactor()
    pw, cookie, csrf, key = (secrets.token_urlsafe(24), "eyJ1Ijoi" + secrets.token_urlsafe(30), secrets.token_urlsafe(24),
                             secrets.token_urlsafe(48))
    red.add_all([pw, cookie, csrf, key])
    res = Results.create(tmp_path / "r.json", red)
    res.doc["facts"] = {pw: {"nested": [f"x {cookie} y", {"k": f'"{csrf}"'}]}, "escaped": json.dumps(key),
                        "header": "Cookie: controllerd_session=doc-only-unknown-value"}
    res.record("s", FAIL, 1, f"password={pw}&csrf={csrf}\nSet-Cookie: controllerd_session={cookie}; path=/\n{key}")
    res.record("t", PASS, 1, 'name="csrf" value="abc-unknown" Cookie: controllerd_session=other-unknown-value '
                             "scrypt$32768$8$1$c2FsdA$ZGlnZXN0")
    text = (tmp_path / "r.json").read_text()
    summary = res.summary()
    res.close()
    for secret in (pw, cookie, csrf, key, "abc-unknown", "other-unknown-value", "ZGlnZXN0", "doc-only-unknown-value"):
        assert secret not in text and secret not in summary, secret
    assert REDACTED in text


def test_runner_logs_are_redacted(tmp_path):
    red = Redactor()
    pw = secrets.token_urlsafe(24)
    red.add(pw)
    lines = []
    r = Runner(Deadline(60), red, dict(os.environ), log=lines.append)
    res = r.run([sys.executable, "-c", f"import sys; print('{pw}'); sys.exit('{pw} failed')", pw])
    assert not res.ok
    assert pw in res.out  # callers may parse raw output...
    assert lines and all(pw not in line for line in lines)  # ...but nothing logged shows it
    assert pw not in res.tail(red)


class FakeConsole(http.server.ThreadingHTTPServer):
    """The console's login flow behind the proxy, on loopback, echoing every
    secret it sees into its pages."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakeConsoleHandler)
        self.password = None
        self.first = secrets.token_urlsafe(20)
        self.csrf = secrets.token_urlsafe(24)
        self.session = secrets.token_urlsafe(40)


class FakeConsoleHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body="", headers=()):
        data = body.encode()
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _cookie(self):
        m = re.search(r"controllerd_session=([^;\s]+)", self.headers.get("Cookie", ""))
        return m.group(1) if m else ""

    def do_GET(self):
        s = self.server
        if self.path == "/login":
            self._send(200, f'<form><input type="hidden" name="csrf" value="{s.csrf}"></form>',
                       [("Set-Cookie", f"controllerd_session={s.first}; path=/; httponly; samesite=strict")])
        elif self.path == "/" and self._cookie() == s.session:
            self._send(200, f"qualifier signed in; csrf {s.csrf}; cookie {s.session}; pw {s.password}")
        else:
            self._send(303, "", [("Location", "/login")])

    def do_POST(self):
        s = self.server
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if (form.get("csrf") == [s.csrf] and form.get("password") == [s.password] and self._cookie() == s.first
                and form.get("username") == ["qualifier"]):
            self._send(303, "", [("Location", "/"), ("Set-Cookie", f"controllerd_session={s.session}; path=/")])
        else:
            self._send(401, "wrong")


@pytest.fixture
def fake_console():
    srv = FakeConsole()
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def login_ctx(tmp_path, fake_console, echo_failure=False):
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    ctx.proxy_port = fake_console.server_address[1]
    data = ctx.layout.data
    data.mkdir(parents=True, mode=0o700)
    (data / "session.key").write_text(secrets.token_urlsafe(48) + "\n")
    seen = {}

    def set_password(argv, input):
        lines = input.splitlines()
        seen["password"] = lines[0]
        if echo_failure:
            return Result(argv, 2, f"echo: {lines[0]}", f"Not saved: {lines[0]} / {lines[1]} rejected")
        fake_console.password = lines[0]
        users = data / "users.json"
        users.write_text(json.dumps({"users": {"qualifier": f"scrypt$32768$8$1${secrets.token_urlsafe(16)}$x"}}))
        users.chmod(0o600)
        return Result(argv, 0, f"Saved. Existing sessions for qualifier are signed out. ({lines[0]})", "")

    d.handlers.append((lambda a: a[:3] == ["docker", "compose", "exec"] and "set-password" in a, set_password))
    return d, ctx, seen


def test_bootstrap_login_secrets_never_reach_the_results(tmp_path, fake_console):
    d, ctx, seen = login_ctx(tmp_path, fake_console)
    detail = scenarios.bootstrap_login(ctx)
    pw = seen["password"]
    assert fake_console.password == pw and ctx.state["session_cookie"] == fake_console.session
    exec_call = next(c for c in d.calls if "set-password" in c)
    assert exec_call[:7] == ["docker", "compose", "exec", "-T", "controllerd", "controllerd", "set-password"]
    assert pw not in " ".join(exec_call)  # on stdin, never in argv
    # A later scenario dumping everything it saw still writes no secret.
    page = scenarios.proxy_get(ctx, "/", fake_console.session).text
    res = Results.create(tmp_path / "r.json", ctx.redact)
    res.record("bootstrap_login", PASS, 1, detail)
    res.record("dump", FAIL, 1, page + (ctx.layout.data / "users.json").read_text()
               + (ctx.layout.data / "session.key").read_text())
    res.doc["state"] = {k: str(v) for k, v in ctx.state.items()}
    text = (tmp_path / "r.json").read_text()
    summary = res.summary()
    res.close()
    key = (ctx.layout.data / "session.key").read_text().strip()
    users_hash = json.loads((ctx.layout.data / "users.json").read_text())["users"]["qualifier"]
    for secret in (pw, fake_console.first, fake_console.csrf, fake_console.session, key, users_hash):
        assert secret not in text and secret not in summary
        assert all(secret not in line for line in d.logged)


def test_a_failing_command_that_echoes_the_password_is_redacted(tmp_path, fake_console):
    d, ctx, seen = login_ctx(tmp_path, fake_console, echo_failure=True)
    reg = [s for s in scenarios.REGISTRY if s.name == "bootstrap_login"]
    reg = [scenarios.Scenario(s.name, s.fn, (), s.doc) for s in reg]
    results = Results.create(tmp_path / "r.json", ctx.redact)
    qmain.run_scenarios(ctx, results, reg, ready=True)
    text = (tmp_path / "r.json").read_text()
    summary = results.summary()
    results.close()
    step = steps(json.loads(text))["bootstrap_login"]
    assert step["status"] == FAIL and "set-password failed" in step["detail"] and REDACTED in step["detail"]
    assert seen["password"] not in text and seen["password"] not in summary


# -- fixture -----------------------------------------------------------------------------------

FORBIDDEN = ("xenolax", "revolution", "zachs_stack", "/root/.ssh/id_", "discord.com/api/webhooks")


@pytest.fixture(scope="module")
def rendered():
    return fixture.render_all(RUN_ID, 41234)


def test_fixture_renders_with_the_run_id(rendered):
    assert set(rendered) >= {"docker/docker-compose.yml", "docker/tfd.yml", "docker/env", "controllerd/env",
                             "qapp/Dockerfile", "qproxy/Dockerfile", "qproxy/haproxy.cfg"}
    for name, text in rendered.items():
        assert "@@" not in text, name
    top = YamlSubset.load(rendered["docker/docker-compose.yml"])
    assert top["name"] == PROJECT
    labels = [v for k, v in walk(top) if k == RUN_LABEL] + [v for k, v in walk(YamlSubset.load(rendered["docker/tfd.yml"]))
                                                            if k == RUN_LABEL]
    assert labels and set(labels) == {RUN_ID}
    assert top["services"]["qproxy"]["ports"] == ["127.0.0.1:41234:8081"]
    other = fixture.render_all("9-9-000000", 40000)
    assert other["docker/docker-compose.yml"] != rendered["docker/docker-compose.yml"]
    with pytest.raises(ValueError):
        fixture.render_text("x @@NOPE@@", placeholders(RUN_ID, 1))


def test_fixture_has_no_owner_private_values(rendered):
    raw = {p.relative_to(fixture.FIXTURE_ROOT).as_posix(): p.read_text()
           for p in fixture.FIXTURE_ROOT.rglob("*") if p.is_file()}
    for name, text in [*rendered.items(), *raw.items()]:
        for bad in FORBIDDEN:
            assert bad not in text.lower(), f"{name} contains {bad}"
    hosts = re.findall(r"https?://([A-Za-z0-9.-]+)", "\n".join(rendered.values()))
    assert hosts and all(h.endswith(".invalid") for h in hosts), hosts
    env = dict(line.split("=", 1) for line in rendered["controllerd/env"].splitlines() if "=" in line and not line.startswith("#"))
    assert env["CONTROLLERD_DISCORD_WEBHOOK_URL"] == "" and env["CONTROLLERD_GITHUB_TOKEN"] == ""
    assert env["CONTROLLERD_CHECK_INTERVAL"] == "0"
    # The console runs as the owner's does: compose with its whole environment
    # and native file discovery (no project or files), so the existing
    # scenarios keep passing; compose_target_env sets the rest per command.
    assert env["CONTROLLERD_COMPOSE_ENV_MODE"] == "inherit"
    assert not {"CONTROLLERD_COMPOSE_FILES", "CONTROLLERD_COMPOSE_PROJECT", "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH"} & set(env)
    # A setting's word, not a secret: never redacted (it would mangle every
    # line naming the setting); the other values still are.
    values = fixture.env_values(rendered)
    assert "inherit" not in values and "https://controllerd.qualification.invalid" in values


def test_fixture_stack_shape(rendered):
    top = YamlSubset.load(rendered["docker/docker-compose.yml"])
    tfd = YamlSubset.load(rendered["docker/tfd.yml"])
    assert top["include"] == ["/opt/controllerd/compose.yaml", "/opt/docker/tfd.yml"]
    # The console comes only from the revision's compose.yaml: no definition,
    # override or override file of it in the fixture.
    assert set(top["services"]) == {"qproxy", "qapp", "qjob"} and set(tfd["services"]) == {"qtfd"}
    assert not any("override" in name for name in rendered)
    assert "controllerd:" not in rendered["docker/docker-compose.yml"].split("services:", 1)[1]
    dests = {dest(Layout()) for _, dest, _ in fixture.FILES}
    assert Layout().console / "compose.yaml" not in dests
    assert {p for p in dests if Layout().console in p.parents} == {Layout().console / ".env"}
    proxy = top["services"]["qproxy"]
    assert proxy["build"]["context"] == "/opt/qproxy" and top["services"]["qapp"]["build"]["context"] == "/opt/qapp"
    assert proxy["networks"] == ["default", "qedge", "qbackend", "qmedia"]
    assert "ipv4_address" not in "\n".join(rendered.values()) and "ipam" not in rendered["docker/docker-compose.yml"]
    assert top["services"]["qjob"]["restart"] == "no" and "build" not in top["services"]["qjob"]
    assert "build" not in tfd["services"]["qtfd"]
    cfg = rendered["qproxy/haproxy.cfg"]
    assert "http-request set-header X-Real-IP %[src]" in cfg and "CF-Connecting-IP" in cfg
    assert re.search(r"^\s*option httpchk GET /healthz\s*$", cfg, re.M)  # HAProxy's default: HTTP/1.0, no Host
    assert "resolvers docker" in cfg and "server controllerd controllerd:8080" in cfg
    assert {k: v for k, v in placeholders(RUN_ID, 1).items()}["@@PROJECT@@"] == PROJECT


def test_console_compose_matches_what_the_harness_assumes():
    """The harness brings the console up from the revision's compose.yaml as
    is; these are the parts of it the scenarios rely on."""
    console = YamlSubset.load((REPO / "compose.yaml").read_text())["services"]["controllerd"]
    assert console["container_name"] == "controllerd" and console["image"] == "controllerd:local"
    assert console["build"]["context"] == "."
    assert console["volumes"] == ["/var/run/docker.sock:/var/run/docker.sock", "/opt:/opt", "/root/.ssh:/root/.ssh:ro"]
    assert "ports" not in console
    assert (REPO / "build.sh").read_text().strip().endswith("cd /opt/docker\ndocker compose up -d --build controllerd")


def test_fixture_files_are_created_exclusively_with_their_mode(tmp_path):
    target = tmp_path / "x.env"
    fixture._write(target, "A=1\n", 0o600)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        fixture._write(target, "B=2\n", 0o600)


def test_run_ids_are_unique_and_valid():
    env = {"GITHUB_RUN_ID": "123456", "GITHUB_RUN_ATTEMPT": "2"}
    a, b = make_run_id(env), make_run_id(env)
    assert a != b and a.startswith("123456-2-")
    assert make_run_id({"GITHUB_RUN_ID": "../x", "GITHUB_RUN_ATTEMPT": "1"}).startswith("local-")
    assert re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project_name(a))


# -- results file ------------------------------------------------------------------------------

def test_results_file_is_created_exclusively(tmp_path):
    path = tmp_path / "results.json"
    path.write_text("previous run\n")
    refused(lambda: Results.create(path, Redactor()), "results-path")
    assert path.read_text() == "previous run\n"
    link = tmp_path / "link.json"
    link.symlink_to(tmp_path / "elsewhere.json")
    refused(lambda: Results.create(link, Redactor()), "results-path")
    assert not (tmp_path / "elsewhere.json").exists()
    refused(lambda: Results.create(tmp_path / "missing-dir" / "r.json", Redactor()), "results-path")
    fresh = Results.create(tmp_path / "fresh.json", Redactor())
    fresh.doc["note"] = "x" * 500
    fresh.write()
    fresh.doc["note"] = "short"
    fresh.write()  # rewritten in place, no stale tail
    fresh.close()
    assert json.loads((tmp_path / "fresh.json").read_text())["note"] == "short"
    assert stat.S_IMODE((tmp_path / "fresh.json").stat().st_mode) & 0o022 == 0


# -- scenario registry and the raw HTTP client ---------------------------------------------------

def test_registry_is_ordered_documented_and_validated():
    names = [s.name for s in scenarios.REGISTRY]
    # (stage 4a added git_trust before storage_readiness)
    assert names == ["identity", "health", "bootstrap_login", "browser_boundaries", "proxy_trust", "status",
                     "update_service", "self_update_helper", "compose_target_env", "target_binding",
                     "recreation_safety", "git_trust", "storage_readiness"]
    for i, s in enumerate(scenarios.REGISTRY):
        assert s.doc and set(s.requires) <= set(names[:i])
    # Stage 2b: right after browser_boundaries, needing only a healthy
    # console and proxy (it runs on its own and restores both).
    trust = next(s for s in scenarios.REGISTRY if s.name == "proxy_trust")
    assert trust.requires == ("health",)
    assert names.index("proxy_trust") == names.index("browser_boundaries") + 1
    # Stage 3a: after the scenarios it builds on (qapp up to date, the
    # console's status clean) and after the self-update, whose qapp
    # bystander check it would otherwise disturb.
    target_env = next(s for s in scenarios.REGISTRY if s.name == "compose_target_env")
    assert target_env.requires == ("status", "update_service")
    assert names.index("compose_target_env") > names.index("self_update_helper")
    # Stage 3b: last; it recreates the console (legacy modes) and needs a
    # signed-in session to check it survives.
    storage = next(s for s in scenarios.REGISTRY if s.name == "storage_readiness")
    assert storage.requires == ("health", "bootstrap_login") and names[-1] == "storage_readiness"
    # Stage 3c: after compose_target_env (which adopts the owner's selection
    # again last), on the fixture's real stack with data directories of its own.
    binding = next(s for s in scenarios.REGISTRY if s.name == "target_binding")
    assert binding.requires == ("status", "update_service")
    assert names.index("target_binding") == names.index("compose_target_env") + 1
    # Stage 3d: after target_binding (qapp up to date, the owner's selection
    # adopted), before storage_readiness, which must stay last.
    recreation = next(s for s in scenarios.REGISTRY if s.name == "recreation_safety")
    assert recreation.requires == ("status", "update_service")
    assert names.index("recreation_safety") == names.index("target_binding") + 1
    # Stage 4a: inside the console, after status (the fixture's root-owned
    # checkouts pass without blanket trust), before storage_readiness.
    trust_git = next(s for s in scenarios.REGISTRY if s.name == "git_trust")
    assert trust_git.requires == ("health", "status")
    assert names.index("git_trust") == names.index("storage_readiness") - 1
    reg = []

    def a(c):
        """Proves a."""

    def undocumented(c):
        return ""

    scenarios.scenario("a", registry=reg)(a)
    with pytest.raises(ValueError):
        scenarios.scenario("a", registry=reg)(a)
    with pytest.raises(ValueError):
        scenarios.scenario("b", requires=("later",), registry=reg)(a)
    with pytest.raises(ValueError):
        scenarios.scenario("c", registry=reg)(undocumented)


@pytest.mark.parametrize("raw", [
    b"HTTP/1.0 200 OK\r\nContent-Length: 200\r\n\r\nok",  # closed early
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n",  # no last chunk
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n20\r\nok",  # chunk cut short
    b"HTTP/1.0 200 OK\r\nContent-Length: x\r\n\r\nok",
    # Codex r17: cut after the last chunk, or inside a trailer.
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n",
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\nX-Trailer: a\r\n",
])
def test_raw_http_rejects_incomplete_framing(raw):
    """Codex r16: a response cut short (Content-Length or chunks) must not
    parse as a complete 200 "ok"."""
    with pytest.raises(ValueError):
        rawhttp.parse(raw)
    assert rawhttp.parse(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok").text == "ok"
    assert rawhttp.parse(b"HTTP/1.0 200 OK\r\n\r\nok").text == "ok"  # no length: read to close
    assert rawhttp.parse(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                         b"2\r\nok\r\n0\r\nX-Trailer: a\r\n\r\n").text == "ok"


def test_raw_http_timeout_bounds_the_whole_response():
    """Codex r15: a peer trickling bytes (each before the read timeout) must
    not keep a probe open past its timeout."""
    import socket as _socket
    srv = _socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def trickle():
        conn, _ = srv.accept()
        with conn:
            conn.recv(1024)
            conn.sendall(b"HTTP/1.0 200 OK\r\n")
            end = time.monotonic() + 5  # bounded, so a pre-fix client returns too (and fails)
            while not stop.is_set() and time.monotonic() < end:
                try:
                    conn.sendall(b"X")
                except OSError:
                    return
                time.sleep(0.2)

    t = threading.Thread(target=trickle, daemon=True)
    t.start()
    t0 = time.monotonic()
    try:
        with pytest.raises((_socket.timeout, TimeoutError, OSError)):
            rawhttp.send("127.0.0.1", port, rawhttp.build("GET", "/healthz", version="HTTP/1.0"), timeout=1.0)
        assert time.monotonic() - t0 < 3
    finally:
        stop.set()
        srv.close()


def test_raw_http_send_head_returns_while_the_peer_keeps_the_connection_open():
    """The proxy relays the console's early 413 for a declared-but-unsent
    body, then keeps the client side open waiting for that body: reading to
    EOF timed out (qualification run 48130472970). send_head returns at the
    end of the head; the time bound still holds for a peer that never ends it."""
    import socket as _socket
    srv = _socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def hold(conn, head):
        with conn:
            conn.recv(1024)
            conn.sendall(head)
            stop.wait(5)  # stays open, like the proxy

    def serve():
        for head in (b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 22\r\nConnection: close\r\n\r\nRequest body too large",
                     b"HTTP/1.1 413 Content Too Large\r\n"):  # the second never ends its head
            conn, _ = srv.accept()
            threading.Thread(target=hold, args=(conn, head), daemon=True).start()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    raw = b"POST /api/check HTTP/1.1\r\nHost: x.invalid\r\nContent-Length: 20000\r\n\r\n"
    try:
        t0 = time.monotonic()
        resp = rawhttp.send_head("127.0.0.1", port, raw, timeout=3.0)
        assert resp.status == 413 and time.monotonic() - t0 < 1.5
        t0 = time.monotonic()
        with pytest.raises((_socket.timeout, TimeoutError, OSError)):
            rawhttp.send_head("127.0.0.1", port, raw, timeout=1.0)
        assert time.monotonic() - t0 < 3
    finally:
        stop.set()
        t.join(5)
        srv.close()


def test_raw_http_head_only_parse_ignores_body_framing():
    """Codex r3: a chunked 413 head made parse() try to dechunk the unread body."""
    resp = rawhttp._headonly(b"HTTP/1.1 413 Content Too Large\r\nTransfer-Encoding: chunked\r\nConnection: close")
    assert resp.status == 413 and resp.header("connection") == "close" and resp.text == ""
    resp = rawhttp._headonly(b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 22")
    assert resp.status == 413 and resp.text == ""


def test_browser_boundaries_reads_only_the_head_of_the_declared_body_probe():
    src = (REPO / "qualification" / "qualkit" / "scenarios.py").read_text()
    body = src[src.index("def browser_boundaries"):]
    body = body[:body.index("\n@scenario") if "\n@scenario" in body else len(body)]
    assert "rawhttp.send_head(" in body and '_declared_only("/api/check", 20000' in body


def test_proxy_trust_requires_retry_after_on_sign_in_429s(tmp_path, monkeypatch):
    """Stage 2c: every sign-in 429 the scenario sees carries Retry-After."""
    assert scenarios.valid_retry_after("1") and scenarios.valid_retry_after("900")
    for bad in (None, "", "0", "-1", "1.5", " 5", "5 ", "Wed, 21 Oct 2015 07:28:00 GMT", "9" * 9):
        assert not scenarios.valid_retry_after(bad), bad
    page = rawhttp.Response(200, "OK", [("Set-Cookie", f"{scenarios.COOKIE}=c; path=/")],
                            b'<input name="csrf" value="tok">')
    answers = []

    def fake_http(_host, _port, raw):
        return page if raw.startswith(b"GET ") else answers.pop(0)

    monkeypatch.setattr(scenarios, "http", fake_http)
    ctx = make_ctx(tmp_path, FakeDaemon())
    answers.append(rawhttp.Response(429, "Too Many Requests", [("Retry-After", "840")], b""))
    assert scenarios._sign_in_attempt(ctx, "127.0.0.1", 1, [], "u") == 429
    answers.append(rawhttp.Response(429, "Too Many Requests", [], b""))
    with pytest.raises(errors.ScenarioFailed, match="Retry-After"):
        scenarios._sign_in_attempt(ctx, "127.0.0.1", 1, [], "u")
    answers.append(rawhttp.Response(401, "Unauthorized", [], b""))
    assert scenarios._sign_in_attempt(ctx, "127.0.0.1", 1, [], "u") == 401
    compile(scenarios.PROBE_PY, "<probe>", "exec")


def test_teardown_never_prunes_image_parents(tmp_path):
    """Codex r15: `docker image rm` without --no-prune also deletes untagged
    parents, which may predate the run."""
    d, ctx, _problems = run_and_teardown(tmp_path)
    rms = [c for c in d.calls if c[1:3] == ["image", "rm"]]
    assert rms and all("--no-prune" in c for c in rms)


def test_raw_http_requests_and_responses():
    no_host = rawhttp.build("GET", "/healthz", version="HTTP/1.0")
    assert no_host == b"GET /healthz HTTP/1.0\r\n\r\n"
    with pytest.raises(ValueError):
        rawhttp.build("GET", "/", version="HTTP/1.1")
    r = rawhttp.parse(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nSet-Cookie: a=1; path=/\r\n"
                      b"Set-Cookie: controllerd_session=v.x; httponly\r\n\r\n2\r\nok\r\n0\r\n\r\n")
    assert r.status == 200 and r.text == "ok" and r.cookie("controllerd_session") == "v.x"
    assert rawhttp.parse(b"HTTP/1.0 303 See Other\r\nContent-Length: 2\r\nLocation: /\r\n\r\nokEXTRA").text == "ok"


def test_proxy_trust_restores_the_console_env_after_a_failure(tmp_path, monkeypatch):
    """proxy_trust edits the console's .env (the selector) and recreates the
    console: a step that fails must still leave .env byte for byte as it
    was, and report the original failure."""
    # The fake daemon runs no console, so the cleanup's readiness wait would
    # retry for its full 180 s (and pin a parallel run's wall time): fail it
    # at once, as it would end once that time ran out.
    def not_ready(_ctx, what):
        raise errors.ScenarioFailed(f"{what}: console not answering (still after 180s)")

    monkeypatch.setattr(scenarios, "_ready", not_ready)
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    env = ctx.layout.console / ".env"
    env.parent.mkdir(parents=True)
    original = b"CONTROLLERD_CHECK_INTERVAL=0\nCONTROLLERD_COMPOSE_ENV_MODE=inherit\n"
    env.write_bytes(original)
    seen = []

    def compose_up(argv, _input):
        seen.append(env.read_bytes())
        return Result(argv, 1, "", "compose up failed")

    d.handlers.append((lambda a: a[1:3] == ["compose", "up"], compose_up))
    with pytest.raises(errors.ScenarioFailed, match="recreating controllerd"):
        scenarios.proxy_trust(ctx)
    assert env.read_bytes() == original
    # The first recreation saw the selector; the restoring one the original.
    selector = f"compose:{ctx.project}/qproxy@{ctx.project}_default"
    assert f"CONTROLLERD_TRUSTED_PROXIES='[\"{selector}\"]'".encode() in seen[0]
    assert seen[-1] == original
    assert not any(a[1:2] == ["run"] for a in d.calls)  # no probe was started


# -- stage 3b: storage_readiness's helpers ---------------------------------------------------------

def test_tree_state_sees_writes_chmods_replacements_and_new_entries(tmp_path):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "run.lock").write_text("")
    (root / "jobs.json").write_text("[]")
    (root / "logs").mkdir()
    before = scenarios.tree_state(root, skip=("jobs.json",))
    assert set(before) == {".", "run.lock", "logs"}
    (root / "jobs.json").write_text("[1]")  # skipped
    assert scenarios.tree_changes(before, scenarios.tree_state(root, skip=("jobs.json",))) == []
    os.chmod(root / "run.lock", stat.S_IMODE(os.stat(root / "run.lock").st_mode) ^ 0o040)
    (root / "logs" / "new.log").write_text("x")
    assert scenarios.tree_changes(before, scenarios.tree_state(root, skip=("jobs.json",))) == [
        "logs", "logs/new.log", "run.lock"]
    os.symlink("/nonexistent", root / "link")  # links are listed, never followed
    assert "link" in scenarios.tree_state(root)


def test_unix_forwarder_relays_and_stops_cleanly(tmp_path, monkeypatch):
    import socket

    from qualkit.sockfwd import UnixForwarder

    monkeypatch.chdir(tmp_path)  # relative socket names: the temp path is too long for AF_UNIX
    target = "daemon.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(target)
    server.listen(4)

    def echo():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn:
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    conn.sendall(data.upper())

    threading.Thread(target=echo, daemon=True).start()
    path = "fwd.sock"
    fwd = UnixForwarder(path, target).start()
    try:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        for word in (b"ping", b"again"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.settimeout(5)
                c.connect(path)
                c.sendall(word)
                c.shutdown(socket.SHUT_WR)
                assert c.recv(4096) == word.upper()
        held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        held.settimeout(5)
        held.connect(path)  # left open: stop() must cut it
        end = time.monotonic() + 5
        while fwd.accepted < 3:
            assert time.monotonic() < end, "the forwarder did not accept the third connection"
            time.sleep(0.02)
    finally:
        fwd.stop()
        server.close()
    assert fwd.accepted == 3 and fwd.alive() == 0 and not os.path.exists(path)
    assert held.recv(10) == b""
    held.close()


def test_unix_forwarder_without_a_daemon_closes_the_connection(tmp_path, monkeypatch):
    import socket

    from qualkit.sockfwd import UnixForwarder

    monkeypatch.chdir(tmp_path)
    path = "fwd.sock"
    fwd = UnixForwarder(path, "nothing.sock", connect_timeout=1).start()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.settimeout(5)
            c.connect(path)
            assert c.recv(10) == b""
    finally:
        fwd.stop()
    assert fwd.alive() == 0


def test_readiness_probes_against_the_real_console(settings, monkeypatch):
    """expect_not_ready/expect_ready against a real uvicorn serving the
    console in a cold outage, then a console started normally (stage 3b:
    recovery re-execs (owner decision): the cold process itself never turns
    ready, its restarted self starts normally)."""
    import dataclasses

    import uvicorn

    from controllerd import readiness, storage
    from controllerd.web import create_app, create_cold_app

    s = dataclasses.replace(settings, allowed_hosts=[scenarios.HOST_HEADER])

    def check(cancel):
        raise storage.Unverified("could not verify the data directory's mount: test; try again when Docker answers")

    def serving(app):
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, proxy_headers=False, access_log=False,
                                               log_level="warning", timeout_graceful_shutdown=5))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        end = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < end
            time.sleep(0.02)
        return server, thread, server.servers[0].sockets[0].getsockname()[1]

    checker = readiness.Checker(check, log=lambda line: None)
    checker.start()
    assert checker.first(10) == readiness.First(False)
    server, thread, port = serving(create_cold_app(s, checker))
    try:
        assert "/readyz 503" in scenarios.expect_not_ready("127.0.0.1", port, "cold")
        with pytest.raises(errors.ScenarioFailed):
            scenarios.expect_ready("127.0.0.1", port, "cold")
    finally:
        server.should_exit = True
        thread.join(15)
    assert not thread.is_alive()
    server, thread, port = serving(create_app(s, start_scheduler=False))
    try:
        assert scenarios.expect_ready("127.0.0.1", port, "warm") == "warm ready"
        with pytest.raises(errors.ScenarioFailed):
            scenarios.expect_not_ready("127.0.0.1", port, "warm")
    finally:
        server.should_exit = True
        thread.join(15)
    assert not thread.is_alive()


def test_restart_line_matches_the_consoles():
    from controllerd import readiness

    assert scenarios.RESTART_LINE == readiness.RESTART_LINE


def test_run_state_and_its_changes():
    info = {"Id": "c" * 64, "RestartCount": 0,
            "State": {"Status": "running", "Running": True, "StartedAt": "2026-12-10T10:00:00.1Z",
                      "FinishedAt": "0001-01-01T00:00:00Z", "ExitCode": 0, "Pid": 4242, "Health": {"x": 1}}}
    state = scenarios.run_state(info)
    assert state == {"Status": "running", "Running": True, "StartedAt": "2026-12-10T10:00:00.1Z",
                     "FinishedAt": "0001-01-01T00:00:00Z", "ExitCode": 0, "Pid": 4242, "RestartCount": 0}
    assert scenarios.run_state_changes(state, dict(state)) == []  # re-exec'd in place
    restarted = scenarios.run_state({**info, "RestartCount": 1,
                                     "State": {**info["State"], "StartedAt": "2026-12-10T10:01:00Z", "Pid": 5000}})
    assert scenarios.run_state_changes(state, restarted) == [
        "Pid: 4242 -> 5000", "RestartCount: 0 -> 1",
        "StartedAt: '2026-12-10T10:00:00.1Z' -> '2026-12-10T10:01:00Z'"]
    assert scenarios.run_state_changes(state, scenarios.run_state({})) != []  # a failed inspect: not "unchanged"


def test_count_lines():
    line = scenarios.RESTART_LINE
    logs = f"INFO: x\n{line}\nINFO: Started server process [1]\n"
    assert scenarios.count_lines(logs, line) == 1
    assert scenarios.count_lines(logs + line + "\n", line) == 2
    assert scenarios.count_lines("", line) == 0


# -- stage 3c: the target binding's helpers ----------------------------------------------

def test_parse_digest_takes_exactly_one_digest_line():
    digest = "0123456789abcdef" * 4
    assert scenarios.parse_digest(f"Current binding: ...\nDigest: {digest}\n  controllerd adopt --confirm {digest}\n") == digest
    assert scenarios.parse_digest("no digest here") == ""
    assert scenarios.parse_digest(f"Digest: {digest}\nDigest: {digest}\n") == ""  # ambiguous
    assert scenarios.parse_digest(f"Digest: {digest[:-1]}\n") == ""
    assert scenarios.parse_digest(f"Digest: {digest.upper()}\n") == ""


def test_adopt_confirms_exactly_the_digest_shown(tmp_path):
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    seen = []
    digest = "cd" * 32

    def exec_(argv, _input):
        seen.append(argv)
        if "--show" in argv:
            return Result(argv, 0, f"...\nDigest: {digest}\n", "")
        return Result(argv, 0, "Adopted", "")

    d.handlers.append((lambda a: a[1:2] == ["exec"], exec_))
    assert scenarios.adopt(ctx, env={"CONTROLLERD_DATA_DIR": "/opt/x"}, undo=True) == digest
    assert seen == [
        ["docker", "exec", "-e", "CONTROLLERD_DATA_DIR=/opt/x", "controllerd", "controllerd", "adopt", "--undo",
         "--show", "--wait-lock", "120"],
        ["docker", "exec", "-e", "CONTROLLERD_DATA_DIR=/opt/x", "controllerd", "controllerd", "adopt", "--undo",
         "--confirm", digest, "--wait-lock", "120"],
    ]
    d.handlers[:] = [(lambda a: a[1:2] == ["exec"], lambda a, i: Result(a, 0, "nothing", ""))]
    with pytest.raises(errors.ScenarioFailed, match="printed no digest"):
        scenarios.adopt(ctx)
    d.handlers[:] = [(lambda a: a[1:2] == ["exec"], lambda a, i: Result(a, 1, "", "controllerd: nothing to undo"))]
    with pytest.raises(errors.ScenarioFailed, match="adopt --show failed"):
        scenarios.adopt(ctx, undo=True)


def test_expect_refused_wants_exit_1_naming_the_reason(tmp_path):
    ctx = make_ctx(tmp_path, FakeDaemon())
    with pytest.raises(errors.ScenarioFailed, match="it must refuse"):
        scenarios.expect_refused(ctx, Result([], 0, "", ""), "build", ("adopt --show",))
    with pytest.raises(errors.ScenarioFailed, match="naming adopt --show"):
        scenarios.expect_refused(ctx, Result([], 1, "", "controllerd: failed"), "build", ("adopt --show",))
    with pytest.raises(errors.ScenarioFailed, match="exit 2"):
        scenarios.expect_refused(ctx, Result([], 2, "", "adopt --show"), "build", ("adopt --show",))
    assert scenarios.expect_refused(ctx, Result([], 1, "", "run `controllerd adopt --show`"), "build",
                                    ("adopt --show",)) == "build"


def test_with_include_adds_an_entry_to_the_block_list():
    text = (REPO / "qualification" / "fixtures" / "owner" / "docker" / "docker-compose.yml").read_text()
    added = scenarios.with_include(text, "/opt/docker/qual-binding-include.yml")
    assert "include:\n  - /opt/docker/qual-binding-include.yml\n  - /opt/controllerd/compose.yaml\n" in added
    assert added.replace("  - /opt/docker/qual-binding-include.yml\n", "", 1) == text
    sys.path.insert(0, str(REPO / "src"))
    from controllerd import binding

    # controllerd's own reader reads both for certain, and sees the change.
    before, after = binding.read_includes(text), binding.read_includes(added)
    assert before[0] == after[0] == "entries" and len(after[1]) == len(before[1]) + 1
    with pytest.raises(errors.ScenarioFailed, match="no block-style include"):
        scenarios.with_include("services: {}\n", "/x.yml")


def test_target_binding_cleanup_restores_the_compose_file_and_removes_its_dirs(tmp_path):
    ctx = make_ctx(tmp_path, FakeDaemon())
    root = tmp_path / "qual-binding-x"
    (root / "fresh" / "logs").mkdir(parents=True)
    (root / "fresh" / "target-binding.json").write_text("{}")
    top = tmp_path / "docker-compose.yml"
    top.write_text("changed")
    extra = tmp_path / "qual-binding-include.yml"
    extra.write_text("services: {}\n")
    scenarios._binding_cleanup(ctx, root, top, extra, b"original", None)
    assert top.read_bytes() == b"original" and not extra.exists() and not root.exists()
    scenarios._binding_cleanup(ctx, root, top, extra, b"original", None)  # nothing left: fine
    # A file that can't be put back is a failure of its own (a note when the
    # scenario already failed).
    with pytest.raises(errors.ScenarioFailed, match="cleanup failed: restoring"):
        scenarios._binding_cleanup(ctx, root, tmp_path / "missing-dir" / "top.yml", extra, b"o", None)


# -- stage 3d: recreation_safety's helpers ---------------------------------------------------------

def test_running_replicas_lists_running_ids_and_refuses_unreadable_items():
    items = [{"Id": "b" * 64, "State": {"Running": True}}, {"Id": "a" * 64, "State": {"Running": True}},
             {"Id": "c" * 64, "State": {"Running": False, "Status": "exited"}}]
    assert scenarios.running_replicas(items) == ["a" * 64, "b" * 64]
    assert scenarios.running_replicas([]) == []
    # An inspect that failed (None) or an item without an ID is never "not running".
    for bad in (None, {"State": {"Running": True}}, "x"):
        with pytest.raises(errors.ScenarioFailed, match="couldn't be inspected"):
            scenarios.running_replicas([items[0], bad])


def test_the_scenario_reads_the_kept_replicas_line_ops_logs(settings):
    """Review round 4 of 3d: the pull's `up` logs a placeholder where
    --scale goes, and Ops logs what it passed once compose ended; the
    scenario's matcher reads that line as Ops writes it (no copy of the
    format: the real Ops._log_scales output)."""
    import types

    from controllerd import ops as ops_mod
    from controllerd.store import Store

    assert scenarios.KEPT_REPLICAS == ops_mod.KEPT_REPLICAS
    lines = []
    docker = types.SimpleNamespace(last_scales={"qtfd": 2, "qapp": 1}, cancel=None)
    ops = ops_mod.Ops(settings, Store(settings.data_dir), lines.append, docker=docker)
    assert ops._log_scales() == {"qtfd": 2, "qapp": 1}
    from controllerd.dockerctl import SCALE_PLACEHOLDER

    output = "\n".join([f"$ cd /opt/docker && docker compose up -d --no-deps {SCALE_PLACEHOLDER} -- qtfd", *lines,
                        "Done."])
    assert scenarios.kept_replicas(output) == {"qtfd": 2, "qapp": 1}
    docker.last_scales = {}
    lines.clear()
    ops._log_scales()
    assert scenarios.kept_replicas("\n".join(lines)) == {}
    # No such line (or one it can't read): None, never "kept".
    assert scenarios.kept_replicas("$ docker compose up -d --scale qtfd=2 -- qtfd") is None
    assert scenarios.kept_replicas(ops_mod.KEPT_REPLICAS + "qtfd two (passed as --scale)") is None
    # The last `up`'s line counts.
    assert scenarios.kept_replicas(ops_mod.kept_replicas_line({"qtfd": 1}) + "\n"
                                   + ops_mod.kept_replicas_line({"qtfd": 2})) == {"qtfd": 2}


def test_joiner_names_are_per_target_and_run_and_carry_the_prefix():
    assert scenarios.joiner_name("qapp", "123-1-ab") == "qual-joiner-qapp-123-1-ab"
    assert scenarios.joiner_name("qapp", "r1") != scenarios.joiner_name("qtfd", "r1")
    assert scenarios.joiner_name("qtfd", "r1").startswith(scenarios.JOINER)


# Review round 1 of 3d: the pull found no image row because the fixture's
# console has image checks off; the scenario turns them on per command.
OFF = {"images": [], "images_error": "Registry images aren't checked (CONTROLLERD_CHECK_IMAGES=0)"}
ON = {"images": [{"ref": "busybox:1.37", "label": "Up to date", "state": "ok", "services": ["qtfd"], "error": ""},
                 {"ref": "x/y:1", "label": "Check failed", "state": "error", "services": ["a", "b"],
                  "error": "check failed: RegistryError: 429"}], "images_error": ""}


def test_the_fixture_console_has_image_checks_off_and_the_pull_turns_them_on():
    env = (QUAL / "fixtures" / "owner" / "controllerd" / "env").read_text()
    assert "CONTROLLERD_CHECK_IMAGES=0" in env.splitlines()  # the cause of the pull's "not an image of a running service"
    assert scenarios.IMAGES_ON == {"CONTROLLERD_CHECK_IMAGES": "1"}
    assert scenarios.PULL_BUSYBOX[:3] == ("controllerd", "pull", scenarios.BUSYBOX)
    assert "image: busybox:1.37" in (QUAL / "fixtures" / "owner" / "docker" / "tfd.yml").read_text()


def test_image_lines_and_image_row():
    assert scenarios.image_lines(OFF) == [f"images_error: {OFF['images_error']}"]
    assert scenarios.image_lines(ON, "Checking images...\nqapp: up to date\n") == [
        "Checking images...", "busybox:1.37: Up to date (services qtfd)",
        "x/y:1: Check failed (services a, b; check failed: RegistryError: 429)"]
    assert scenarios.image_lines(None) == ["no image rows"]
    assert scenarios.image_lines({"images": "x"}) == ["no image rows"]
    assert scenarios.image_row(ON, "busybox:1.37")["services"] == ["qtfd"]
    for snap in (OFF, None, {"images": None}, {"images": [None, {"ref": "busybox:1.37"}, {"ref": "busybox:1.37"}]}):
        assert scenarios.image_row(snap, "busybox:1.37") is None


@pytest.mark.parametrize("saved", ["on", "off", "missing", "failed"])
def test_check_images_runs_with_image_checks_on_and_explains_a_missing_row(saved, tmp_path):
    d = FakeDaemon()
    ctx = make_ctx(tmp_path, d)
    seen = []

    def check(argv, _input):
        seen.append(argv)
        if saved != "missing":
            ctx.layout.data.mkdir(parents=True, exist_ok=True)
            (ctx.layout.data / "snapshot.json").write_text(json.dumps(ON if saved == "on" else OFF))
        return Result(argv, 1 if saved == "failed" else 0, "", "Busy" if saved == "failed" else "")

    d.handlers.append((lambda a: a[1:2] == ["exec"], check))
    if saved == "on":
        assert scenarios._check_images(ctx, "busybox:1.37")[0] == "busybox:1.37: Up to date (services qtfd)"
    else:
        with pytest.raises(errors.ScenarioFailed) as exc:
            scenarios._check_images(ctx, "busybox:1.37")
        msg = str(exc.value)
        assert "controllerd check (image checks on)" in msg and "its images:" in msg
        if saved == "off":
            assert "saved no row for busybox:1.37" in msg and "CONTROLLERD_CHECK_IMAGES=0" in msg
        elif saved == "missing":
            assert "no image rows" in msg
        else:
            assert "failed (exit 1)" in msg
    assert seen == [["docker", "exec", "-e", "CONTROLLERD_CHECK_IMAGES=1", "controllerd",
                     "controllerd", "check", "--wait-lock", "120"]]


# -- stage 4a: git_trust's probe ---------------------------------------------------------------

def _git_trust_probe(tmp_path, phase, **env):
    """scenarios.GIT_TRUST_PY as the scenario runs it in the console, here
    against this revision's src/ and the local git (no Docker)."""
    run_env = dict(os.environ, PYTHONPATH=str(REPO / "src"), PYTHONDONTWRITEBYTECODE="1", **env)
    res = subprocess.run([sys.executable, "-c", scenarios.GIT_TRUST_PY, phase, str(tmp_path / "gittrust")],
                         env=run_env, capture_output=True, text=True, timeout=120)
    return res


def _probe_json(res):
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


def test_git_trust_probe_credential_phase(tmp_path):
    res = _git_trust_probe(tmp_path, "credential")
    assert _probe_json(res) == {"status": "failed", "refused": True, "masked": True, "connected": False,
                                "leaked": False}
    assert "qualuser" not in res.stdout + res.stderr
    assert _probe_json(_git_trust_probe(tmp_path, "cleanup")) == {"removed": True}
    assert not (tmp_path / "gittrust").exists()


@pytest.mark.skipif(os.geteuid() != 0, reason="the probe chowns its checkout to another uid (root only)")
def test_git_trust_probe_owned_phase(tmp_path):
    unlisted = _probe_json(_git_trust_probe(tmp_path, "owned"))
    owned = unlisted["path"]
    assert unlisted["result"] == "ownership" and "CONTROLLERD_GIT_SAFE_DIRECTORIES" in unlisted["message"]
    assert os.stat(owned).st_uid == 4242
    exact = _probe_json(_git_trust_probe(tmp_path, "owned", CONTROLLERD_GIT_SAFE_DIRECTORIES=json.dumps([owned])))
    assert exact["result"] == "ok" and exact["setting"] == [owned]
    prefix = _git_trust_probe(tmp_path, "owned",
                              CONTROLLERD_GIT_SAFE_DIRECTORIES=json.dumps([str(tmp_path / "gittrust") + "/*"]))
    version = tuple(int(p) for p in exact["git"].split("."))
    if version[:2] >= (2, 46):  # the image's git (2.47): accepted
        assert _probe_json(prefix)["result"] == "ok"
    else:  # an older local git: the entry refuses, naming it and the version needed
        assert prefix.returncode != 0
        assert "CONTROLLERD_GIT_SAFE_DIRECTORIES[0]" in prefix.stderr and "2.46" in prefix.stderr
    assert _probe_json(_git_trust_probe(tmp_path, "cleanup")) == {"removed": True}
