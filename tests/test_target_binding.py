"""Stage 3c of issue #12: the adopted Compose target (binding.py).

`controllerd adopt` binds a data directory to one Compose target (the
daemon, project, compose directory, environment mode and pass-through
names, file selection and its include/env-file closure), and every check or
action compares the target now with that binding first, under the run lock:
matched acts as before; unbound, mismatched, damaged or unverified refuses
actions before any git or compose change and blocks checks (the owner's
"narrow blocked checks" decision: no git command, nothing written).
Legacy data (records or a
snapshot from before this stage, inherit mode, no FILES) is adopted by the
first locked check or action. Fake-backed: FakeDocker, the fake daemon
behind procs.run (test_compose_target_env.Daemon) and the CLI's own code;
no real docker."""

from __future__ import annotations

import dataclasses
import json
import os
import stat
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, adopt_fixture, git
from test_compose_target_env import Daemon, container

from controllerd import binding, cli, engine, notify, procs, storage
from controllerd.dockerctl import Docker, DockerError, TargetRefused
from controllerd.ops import CheckBlocked, Ops, TargetRefusal
from controllerd.store import Store

SECRET = "s3c-sentinel-value-never-shown"


def listing(root: Path) -> dict:
    """Every entry under root (root included): mode, inode, size, mtime and
    a file's bytes. Equal before and after: nothing was written."""
    out = {}
    for p in [root, *sorted(root.rglob("*"))]:
        st = os.lstat(p)
        out[str(p.relative_to(root))] = (st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns,
                                         p.read_bytes() if stat.S_ISREG(st.st_mode) else None)
    return out


def refs(checkout) -> tuple:
    return (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "refs/remotes/origin/main"),
            git(checkout, "branch", "--show-current"), (checkout / ".git" / "FETCH_HEAD").exists())


def services_of(checkout) -> dict:
    return {"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"},
            "web": {"context": str(checkout / "web"), "dockerfile": "Dockerfile"}}


@pytest.fixture
def unadopted(pristine_settings):
    """The fixture's settings and a compose directory with its file, no binding (a fresh data dir)."""
    compose = Path(pristine_settings.compose_dir)
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    Store(pristine_settings.data_dir)  # logs/, as every entry point's preflight leaves it
    return pristine_settings


def legacy(settings) -> None:
    """Data from before stage 3c: a build record."""
    Store(settings.data_dir).record_build("app", "/opt/x", "0" * 40, tree="", image="sha256:x", config="", modes="")


# -- the include reader -------------------------------------------------------------------

@pytest.mark.parametrize("text, entries", [
    ("include:\n  - a.yml\n  - 'b c.yml'\n  - \"d.yml\"\nservices: {}\n",
     [{"path": ["a.yml"]}, {"path": ["b c.yml"]}, {"path": ["d.yml"]}]),
    ("services:\n  x: {}\ninclude:\n- a.yml   # a comment\n- b.yml\n", [{"path": ["a.yml"]}, {"path": ["b.yml"]}]),
    ("include:\n  - path: one.yml\n    env_file: one.env\n    project_directory: ../one\n",
     [{"path": ["one.yml"], "env_file": ["one.env"], "project_directory": ["../one"]}]),
    ("include:\n  - path:\n      - a.yml\n      - b.yml\n    env_file:\n    - x.env\n    - y.env\n",
     [{"path": ["a.yml", "b.yml"], "env_file": ["x.env", "y.env"]}]),
    ("include:\n  -\n    path: a.yml\n", [{"path": ["a.yml"]}]),
    ("include:\n  - it's.yml\n", [{"path": ["it's.yml"]}]),
    ("services:\r\n  a: {}\r\ninclude:\r\n  - a.yml\r\n", [{"path": ["a.yml"]}]),
    ("# top\n---\ninclude:\n  # nothing yet\n", []),
])
def test_reader_reads_block_lists_and_mappings(text, entries):
    assert binding.read_includes(text) == ("entries", entries)


def test_reader_without_an_include_section():
    assert binding.read_includes("services:\n  app:\n    image: x\n# include: not a key\n") == ("none", None)


@pytest.mark.parametrize("section", [
    "include:\n  - &a a.yml\n  - *a\n",  # anchors, aliases
    "include:\n  - ${DIR}/a.yml\n",  # interpolation
    "include:\n  - $DIR/a.yml\n",
    "include:\n\t- a.yml\n",  # a tab
    "include:\n  - path: |\n      a.yml\n",  # block scalar
    "include:\n  - path: a.yml\n    extends: x\n",  # unknown key
    "include:\n  - path: a.yml\n     env_file: e\n",  # odd indentation
    "include:\n  - a.yml\n   - b.yml\n",
    "include: !reset\n",
    "include:\n  - \"a\\\\b.yml\"\n",  # an escape
    "include:\n  - a.yml\n    b.yml\n",  # a multi-line plain scalar
])
def test_reader_refuses_what_it_doesnt_read_for_certain(section):
    how, reason = binding.read_includes("services: {}\n" + section + "volumes: {}\n")
    assert how == "refuse" and reason.startswith("line ")


@pytest.mark.parametrize("text", [
    "a: 1\n---\ninclude:\n  - a.yml\n",  # several documents
    "{include: [a.yml], services: {}}\n",  # a flow mapping
    "x-base: &base\n  include: [a.yml]\n<<: *base\nservices: {}\n",  # a merge key
    "? include\n: [a.yml]\n",  # a complex key
    "- a\n- b\n",  # not a mapping
    "\"inc\\x6cude\": [a.yml]\n",
])
def test_reader_refuses_a_document_it_cant_follow(text):
    assert binding.read_includes(text)[0] == "refuse"


def test_an_edit_outside_the_include_section_leaves_the_inputs_alone(unadopted):
    top = Path(unadopted.compose_dir) / "docker-compose.yml"
    (Path(unadopted.compose_dir) / "a.yml").write_text("services: {}\n")
    top.write_text("services:\n  app:\n    image: x:1\ninclude:\n  - a.yml\n")
    facts = FakeDocker({}).binding_facts()
    before = binding.compute_inputs(unadopted, facts)
    top.write_text("services:\n  app:\n    image: x:2\n    environment: [A=1]\ninclude:\n  - a.yml\nvolumes: {}\n")
    assert binding.compute_inputs(unadopted, facts) == before
    top.write_text("services:\n  app:\n    image: x:2\ninclude:\n  - a.yml\n  - b.yml\n")
    after = binding.compute_inputs(unadopted, facts)
    assert after != before
    assert any("include section" in d for d in binding.differences(after, before))


# -- the closure ------------------------------------------------------------------------

def test_closure_resolves_relative_paths_recursively_and_handles_cycles(tmp_path):
    (tmp_path / "sub").mkdir()
    top = tmp_path / "top.yml"
    # Review round 2 (s3c): a remote include (oci://, git) is no longer
    # recorded as an opaque entry; it refuses (test_review_s3c_r2.py).
    top.write_text("include:\n  - path: sub/a.yml\n    env_file: a.env\n  - missing.yml\n")
    # Review round 5: a cycle back to top.yml is Compose's "include cycle
    # detected" error, so it can't be verified (asserted at the end); the
    # closure is read without it.
    (tmp_path / "sub" / "a.yml").write_text("include:\n  - b.yml\n")
    (tmp_path / "sub" / "b.yml").write_text("services: {}\n")
    (tmp_path / "a.env").write_text(f"KEY={SECRET}\n")
    (tmp_path / "sub" / "a.env").write_text(f"KEY={SECRET}\n")
    found = binding.include_closure([str(top)])
    real = os.path.realpath
    assert sorted(found) == sorted([real(top), real(tmp_path / "sub" / "a.yml"), real(tmp_path / "sub" / "b.yml")])
    entries = found[real(top)]["include"]
    assert entries[0]["path"] == [{"path": real(tmp_path / "sub" / "a.yml"), "kind": "file"}]
    # env_file relative to the declaring project's directory (the main
    # project's: top.yml's), not the included file's.
    assert entries[0]["env_file"] == [{"path": real(tmp_path / "a.env"), "kind": "file"}]
    assert entries[1]["path"] == [{"path": real(tmp_path / "missing.yml"), "kind": "missing"}]
    assert len(entries) == 2
    assert SECRET not in json.dumps(found)  # paths and kinds only
    (tmp_path / "sub" / "a.yml").write_text("include:\n  - ../top.yml\n  - b.yml\n")  # a cycle back
    with pytest.raises(binding.BindingError, match="include cycle detected"):
        binding.include_closure([str(top)])


def test_closure_bounds_depth_and_count(tmp_path, monkeypatch):
    for i in range(12):
        (tmp_path / f"f{i}.yml").write_text(f"include:\n  - f{i + 1}.yml\n")
    with pytest.raises(binding.BindingError, match="deeper than"):
        binding.include_closure([str(tmp_path / "f0.yml")])
    monkeypatch.setattr(binding, "MAX_FILES", 3)
    monkeypatch.setattr(binding, "MAX_DEPTH", 50)
    with pytest.raises(binding.BindingError, match="more than 3 files"):
        binding.include_closure([str(tmp_path / "f0.yml")])


# -- the inputs -----------------------------------------------------------------------

@pytest.mark.parametrize("names, selected", [
    (["compose.yaml"], ["compose.yaml"]), (["compose.yml"], ["compose.yml"]),
    (["docker-compose.yml"], ["docker-compose.yml"]), (["docker-compose.yaml"], ["docker-compose.yaml"]),
    (["compose.yaml", "compose.override.yaml"], ["compose.yaml", "compose.override.yaml"]),
    (["docker-compose.yml", "docker-compose.override.yml", "compose.yml"], ["compose.yml", "docker-compose.override.yml"]),
])
def test_native_discovery_selects_compose_s_winner(names, selected, pristine_settings):
    compose = Path(pristine_settings.compose_dir)
    compose.mkdir()
    for n in names:
        (compose / n).write_text("services: {}\n")
    inputs = binding.compute_inputs(pristine_settings, FakeDocker({}).binding_facts())
    assert inputs["file_selection"]["source"] == "default names"
    assert [e["path"] for e in inputs["file_selection"]["files"]] == [os.path.realpath(compose / n) for n in selected]
    assert inputs["closure"]["env_files"] == [{"path": os.path.realpath(compose / ".env"), "kind": "missing",
                                               "default": True}]


def test_no_compose_file_refuses_naming_the_setting(pristine_settings):
    Path(pristine_settings.compose_dir).mkdir()
    with pytest.raises(binding.BindingError, match="CONTROLLERD_COMPOSE_FILES"):
        binding.compute_inputs(pristine_settings, FakeDocker({}).binding_facts())


def test_files_setting_and_the_controls(pristine_settings, tmp_path, monkeypatch):
    stack = tmp_path / "stack"
    stack.mkdir()
    (stack / "a.yml").write_text("services: {}\n")
    link = tmp_path / "stack-link"
    link.symlink_to(stack)
    compose = Path(pristine_settings.compose_dir)
    compose.mkdir()
    (compose / "one.env").write_text(f"K={SECRET}\n")
    (tmp_path / "two.env").write_text(f"K={SECRET}\n")
    s = dataclasses.replace(pristine_settings, compose_files=[str(link / "a.yml"), str(stack / "b.yml")])
    # COMPOSE_ENV_FILES / COMPOSE_DISABLE_ENV_FILE: compose reads them from
    # the environment controllerd hands it; relative entries resolve
    # against the compose directory (compose's working directory).
    monkeypatch.setenv("COMPOSE_ENV_FILES", f"one.env,{tmp_path / 'two.env'}")
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "false")
    env = {"COMPOSE_FILE": "x.yml", "COMPOSE_PATH_SEPARATOR": ";", "COMPOSE_ENV_FILES": "one.env",
           "COMPOSE_DISABLE_ENV_FILE": "false", "SECRET_TOKEN": SECRET}
    inputs = binding.compute_inputs(s, {**FakeDocker({}).binding_facts(), "environment": env})
    sel = inputs["file_selection"]
    assert sel["source"] == "CONTROLLERD_COMPOSE_FILES"
    assert sel["files"] == [{"path": str(stack / "a.yml"), "kind": "file"}, {"path": str(stack / "b.yml"), "kind": "missing"}]
    assert sel["controls"] == {"COMPOSE_ENV_FILES": f"one.env,{tmp_path / 'two.env'}", "COMPOSE_DISABLE_ENV_FILE": "false"}
    assert [e["path"] for e in inputs["closure"]["env_files"]] == [os.path.realpath(compose / "one.env"),
                                                                   str(tmp_path / "two.env")]
    # Without COMPOSE_ENV_FILES: the first file's directory as named (the link's), canonical.
    monkeypatch.delenv("COMPOSE_ENV_FILES")
    inputs = binding.compute_inputs(s, FakeDocker({}).binding_facts())
    assert [e["path"] for e in inputs["closure"]["env_files"]] == [str(stack / ".env")]
    assert SECRET not in json.dumps(inputs)


def test_compose_file_and_its_separator(unadopted, monkeypatch):
    compose = Path(unadopted.compose_dir)
    (compose / "extra").mkdir()
    (compose / "extra" / "o.yml").write_text("services: {}\n")
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "1")
    # (Review round 4: every control comes from the environment controllerd
    # hands Compose; Compose's report only tells whether one is set.)
    monkeypatch.setenv("COMPOSE_FILE", "docker-compose.yml;extra/o.yml")
    monkeypatch.setenv("COMPOSE_PATH_SEPARATOR", ";")
    env = {"COMPOSE_FILE": "docker-compose.yml;extra/o.yml", "COMPOSE_PATH_SEPARATOR": ";",
           "COMPOSE_DISABLE_ENV_FILE": "1", "OTHER": SECRET}
    inputs = binding.compute_inputs(unadopted, {**FakeDocker({}).binding_facts(), "environment": env})
    sel = inputs["file_selection"]
    assert sel["source"] == "COMPOSE_FILE"
    assert [e["path"] for e in sel["files"]] == [os.path.realpath(compose / "docker-compose.yml"),
                                               os.path.realpath(compose / "extra" / "o.yml")]
    assert sel["controls"] == {k: env[k] for k in ("COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "COMPOSE_DISABLE_ENV_FILE")}
    assert inputs["closure"]["env_files"] == []  # COMPOSE_DISABLE_ENV_FILE
    assert SECRET not in json.dumps(inputs)


def _real_docker(settings, monkeypatch, **daemon_kw):
    daemon = Daemon(**daemon_kw).install(monkeypatch)
    return Docker.from_settings(settings), daemon


def test_binding_facts_through_the_compose_policy(unadopted, monkeypatch):
    compose = Path(unadopted.compose_dir)
    docker, daemon = _real_docker(unadopted, monkeypatch, environment=f"SECRET_TOKEN={SECRET}\nOTHER=x.env\n",
                                  services={"app": {"image": "x/app:1", "env_file": [{"path": "/srv/app.env"}]},
                                            "db": {"image": "y", "env_file": "/srv/db.env"}},
                                  containers=[container("stack-app-1", "app", working_dir=compose,
                                                        config_files=compose / "docker-compose.yml"),
                                              container("other-app-1", "app", project="other"),
                                              container("stack-x-run-1", "x", oneoff="True")])
    daemon.daemon_id = "ID:ONE"
    facts = docker.binding_facts()
    assert facts["daemon"] == "ID:ONE" and facts["project"] == "stack" and facts["remote"] == ""
    assert facts["service_env_files"] == ["/srv/app.env", "/srv/db.env"]
    assert [c["Name"] for c in facts["containers"]] == ["/stack-app-1"]  # the project's, Compose-managed
    for kind, argv, cwd, env in daemon.calls:
        assert cwd == str(compose) and env == docker.env()  # every one in the policy's directory and environment
    inputs = binding.compute_inputs(unadopted, facts)
    assert [e["path"] for e in inputs["closure"]["service_env_files"]] == ["/srv/app.env", "/srv/db.env"]
    assert SECRET not in json.dumps(inputs) and SECRET not in json.dumps(binding.evidence(facts))
    # A selection control only Compose reports (an env file's): can't be verified (review round 4).
    with pytest.raises(binding.BindingError, match="COMPOSE_ENV_FILES comes from an env file"):
        binding.compute_inputs(unadopted, {**facts, "environment": {**facts["environment"], "COMPOSE_ENV_FILES": "x"}})
    daemon.daemon_id = ""
    with pytest.raises(DockerError, match="no daemon ID"):
        docker.binding_facts()


def test_service_env_files_left_out_when_compose_lacks_the_flag(unadopted, monkeypatch):
    docker, daemon = _real_docker(unadopted, monkeypatch)
    real = daemon.run

    def run(cmd, *a, **kw):
        if "--no-env-resolution" in cmd:
            return procs.subprocess.CompletedProcess(cmd, 1, "", "unknown flag: --no-env-resolution")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(procs, "run", run)
    assert docker.binding_facts()["service_env_files"] is None
    assert binding.compute_inputs(unadopted, docker.binding_facts())["closure"]["service_env_files"] is None


def test_a_remote_daemon_is_named_by_the_facts(unadopted, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://192.0.2.1:2376")
    docker, _daemon = _real_docker(unadopted, monkeypatch)
    assert "unix socket" in docker.binding_facts()["remote"]


# -- adopt (the CLI) ------------------------------------------------------------------------

class Target:
    """A FakeDocker standing in for Docker.from_settings in the CLI."""

    def __init__(self, monkeypatch, docker=None):
        self.docker = docker or FakeDocker({})
        import controllerd.ops

        monkeypatch.setattr(controllerd.ops.Docker, "from_settings", lambda *_a, **_k: self.docker)


@pytest.fixture
def cli_env(monkeypatch, tmp_path):
    """The CLI's settings (conftest's temporary ones) with a compose file;
    returns the data directory."""
    data = Path(os.environ["CONTROLLERD_DATA_DIR"])
    compose = Path(os.environ["CONTROLLERD_COMPOSE_DIR"])
    compose.mkdir(exist_ok=True)
    (compose / "docker-compose.yml").write_text("services: {}\n")
    return data


def run_cli(capsys, *args):
    code = cli.main(list(args))
    out = capsys.readouterr()
    return code, out.out, out.err


def show_digest(capsys, *extra):
    """`adopt --show`'s digest and output."""
    code, out, err = run_cli(capsys, "adopt", *extra, "--show")
    assert code == 0, err
    digest = out.split("Digest: ", 1)[1].split()[0]
    assert binding.DIGEST_RE.match(digest)
    return digest, out


def test_show_writes_nothing_and_confirm_binds(cli_env, monkeypatch, capsys):
    target = Target(monkeypatch)
    target.docker.facts = {"environment": {"SECRET_TOKEN": SECRET}, "containers": [
        {"Id": "c" * 64, "Name": "/stack-app-1", "State": {"Status": "exited"},
         "Config": {"Labels": {"com.docker.compose.service": "app",
                               "com.docker.compose.project.working_dir": "/srv/stack",
                               "com.docker.compose.project.config_files": "/srv/stack/docker-compose.yml"}}}]}
    run_cli(capsys, "status", "--no-fetch")  # the preflight's own writes (logs/, run.lock) done first
    before = listing(cli_env)
    digest, out = show_digest(capsys)
    assert listing(cli_env) == before  # nothing written, not even a marker
    assert len(digest) == 64 and f"controllerd adopt --confirm {digest}" in out
    for shown in ("fake-daemon-id", "stack", "inherit", "docker-compose.yml", "stack-app-1 (app, exited)",
                  "working_dir:  /srv/stack", "config_files: /srv/stack/docker-compose.yml", "no binding yet",
                  "The target checks (as before an update) pass"):
        assert shown in out, shown
    assert SECRET not in out
    code, out, err = run_cli(capsys, "adopt", "--confirm", digest)
    assert code == 0, err
    assert "Adopted: generation 1" in out
    for name in (binding.BINDING, binding.INSTANCE):
        assert stat.S_IMODE(os.stat(cli_env / name).st_mode) == 0o600
    doc = json.loads((cli_env / binding.BINDING).read_text())
    instance = json.loads((cli_env / binding.INSTANCE).read_text())["instance"]
    assert (doc["schema"], doc["state"], doc["generation"], doc["how"], doc["prior"]) == (1, "bound", 1, "confirm", None)
    assert doc["instance"] == instance and doc["inputs"]["project"] == "stack"
    assert SECRET not in (cli_env / binding.BINDING).read_text()
    # Shown again: it matches.
    _digest, out = show_digest(capsys)
    assert "It matches the target now." in out


def test_a_stale_digest_refuses_and_writes_nothing(cli_env, monkeypatch, capsys):
    target = Target(monkeypatch)
    digest, _ = show_digest(capsys)
    target.docker.facts = {"containers": [{"Id": "d" * 64, "Name": "/stack-app-1", "State": {"Status": "running"},
                                           "Config": {"Labels": {}}}]}  # the evidence changed since
    before = listing(cli_env)
    code, out, err = run_cli(capsys, "adopt", "--confirm", digest)
    assert code == 1 and "digest doesn't match" in err and "adopt --show` again" in err
    assert listing(cli_env) == before
    # The generation changed since (another adoption in between): stale too.
    digest, _ = show_digest(capsys)
    other, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", other)[0] == 0
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest)
    assert digest == other and code == 1 and "digest doesn't match" in err


def test_a_malformed_digest_is_a_usage_error(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    code, _out, err = run_cli(capsys, "adopt", "--confirm", "abc")
    assert code == 2 and "64-character digest" in err
    assert not (cli_env / binding.BINDING).exists()


def test_failing_target_checks_refuse(cli_env, monkeypatch, capsys):
    class Refusing(FakeDocker):
        def verify_target(self, services, also=()):
            raise TargetRefused("the Compose selection doesn't match the running stack: label mismatch here")

    Target(monkeypatch, Refusing({}))
    digest, out = show_digest(capsys)
    assert "adopt --confirm would refuse: the target checks fail" in out and "label mismatch here" in out
    before = listing(cli_env)
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest)
    assert code == 1 and "label mismatch here" in err
    assert listing(cli_env) == before


def test_a_remote_daemon_refuses(cli_env, monkeypatch, capsys):
    target = Target(monkeypatch)
    target.docker.facts = {"remote": "DOCKER_HOST is not a unix socket"}
    digest, out = show_digest(capsys)
    assert "binds local daemons only" in out
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest)
    assert code == 1 and "DOCKER_HOST is not a unix socket" in err
    assert not (cli_env / binding.BINDING).exists() and not (cli_env / binding.INSTANCE).exists()


def test_adopt_waits_for_the_run_lock(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    store = Store(cli_env)
    with store.run_lock():
        code, _out, err = run_cli(capsys, "adopt", "--show")
    assert code == 75 and "another controllerd run is in progress" in err


def test_undo_restores_the_prior_binding_and_the_first_leaves_unbound(cli_env, monkeypatch, capsys):
    target = Target(monkeypatch)
    code, _out, err = run_cli(capsys, "adopt", "--undo", "--show")
    assert code == 1 and "nothing to undo" in err  # no binding yet
    first, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", first)[0] == 0
    gen1 = json.loads((cli_env / binding.BINDING).read_text())
    target.docker.facts = {"daemon": "another-daemon"}
    second, out = show_digest(capsys)
    assert "Docker daemon ID: bound fake-daemon-id, now another-daemon" in out
    assert run_cli(capsys, "adopt", "--confirm", second)[0] == 0
    gen2 = json.loads((cli_env / binding.BINDING).read_text())
    assert gen2["generation"] == 2 and gen2["prior"] == {k: v for k, v in gen1.items() if k != "prior"}
    undo, out = show_digest(capsys, "--undo")
    assert "Undo would put back generation 1's inputs" in out
    code, out, err = run_cli(capsys, "adopt", "--undo", "--confirm", undo)
    assert code == 0, err
    gen3 = json.loads((cli_env / binding.BINDING).read_text())
    assert (gen3["generation"], gen3["how"], gen3["state"]) == (3, "undo", "bound")
    assert gen3["inputs"] == gen1["inputs"] and gen3["prior"] == {k: v for k, v in gen2.items() if k != "prior"}
    # Undo of a first adoption: unbound, the instance marker kept.
    instance = (cli_env / binding.INSTANCE).read_bytes()
    for name in (binding.BINDING,):
        (cli_env / name).unlink()  # (a data dir whose only adoption is the next one)
    (cli_env / binding.INSTANCE).unlink()
    target.docker.facts = {}
    first, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", first)[0] == 0
    instance = (cli_env / binding.INSTANCE).read_bytes()
    undo, out = show_digest(capsys, "--undo")
    assert "leave the data directory unbound" in out
    code, out, err = run_cli(capsys, "adopt", "--undo", "--confirm", undo)
    assert code == 0 and "unbound" in out
    doc = json.loads((cli_env / binding.BINDING).read_text())
    assert (doc["state"], doc["inputs"], doc["generation"]) == ("unbound", None, 2)
    assert (cli_env / binding.INSTANCE).read_bytes() == instance
    code, _out, err = run_cli(capsys, "adopt", "--undo", "--show")
    assert code == 1 and "nothing to undo" in err
    # Legacy data now: no automatic adoption ever again (instance.json stays).
    Store(cli_env).save_snapshot({"repos": [], "skipped": []})
    before = listing(cli_env)
    code, _out, err = run_cli(capsys, "build", "stack")
    assert code == 1 and "the first adoption was undone" in err and "adopt --show" in err
    assert listing(cli_env) == before


def test_a_damaged_binding_refuses_actions_and_adopt(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    (cli_env / binding.BINDING).write_text("{not json")
    os.chmod(cli_env / binding.BINDING, 0o600)
    code, _out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "isn't valid JSON" in err and "never deleted" in err
    code, _out, err = run_cli(capsys, "build", "stack")
    assert code == 1 and "can't be compared with its binding" in err


def test_the_new_files_are_checked_as_every_data_file(unadopted):
    assert storage.known_kind(binding.BINDING) == storage.FILE == storage.known_kind(binding.INSTANCE)
    (Path(unadopted.data_dir) / binding.BINDING).symlink_to(Path(unadopted.data_dir) / "elsewhere")
    with pytest.raises(storage.StorageError, match="symbolic link"):
        storage.inspect_dir(unadopted.data_dir)


def test_instance_marker_is_created_once(unadopted):
    store = Store(unadopted.data_dir)
    first = binding.ensure_instance(store)
    raw = (Path(unadopted.data_dir) / binding.INSTANCE).read_bytes()
    assert binding.ensure_instance(store) == first and store.create(binding.INSTANCE, {"x": 1}) is False
    assert (Path(unadopted.data_dir) / binding.INSTANCE).read_bytes() == raw


# -- blocked while unbound or mismatched ------------------------------------------------------

def _mismatch(case, s, checkout, docker, monkeypatch):
    """Bind s's target, then change one input; returns the settings to use."""
    if case in ("mode", "passthrough", "files"):
        top = Path(s.compose_dir) / "docker-compose.yml"
        s = dataclasses.replace(s, compose_env_mode="isolated", compose_files=[str(top)],
                                compose_env_passthrough=["KEEP"])
    adopt_fixture(s, docker)
    compose = Path(s.compose_dir)
    if case == "daemon":
        docker.facts = {"daemon": "another-daemon"}
    elif case == "project":
        docker.facts = {"project": "other"}
    elif case == "dir":
        other = compose.parent / "compose2"
        other.mkdir()
        (other / "docker-compose.yml").write_text("services: {}\n")
        s = dataclasses.replace(s, compose_dir=other)
    elif case == "mode":
        s = dataclasses.replace(s, compose_env_mode="inherit")
    elif case == "passthrough":
        s = dataclasses.replace(s, compose_env_passthrough=["KEEP", "ADDED"])
    elif case == "files":
        s = dataclasses.replace(s, compose_files=[*s.compose_files, str(compose / "override.yml")])
    elif case == "include":
        (compose / "docker-compose.yml").write_text("include:\n  - extra.yml\nservices: {}\n")
    elif case == "env-file":
        (compose / ".env").write_text(f"X={SECRET}\n")
    elif case == "env-files-control":
        # compose reads COMPOSE_ENV_FILES from the environment controllerd
        # hands it (relative to the compose directory)
        (compose / "a.env").write_text("A=1\n")
        monkeypatch.setenv("COMPOSE_ENV_FILES", "a.env")
    elif case == "service-env-file":
        docker.facts = {"service_env_files": ["/srv/new.env"]}
    return s


CASES = ["unbound", "daemon", "project", "dir", "mode", "passthrough", "files", "include", "env-file",
         "env-files-control", "service-env-file"]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("action", ["update", "switch", "build", "update_all", "pull_images", "self_update"])
def test_actions_refuse_before_git_or_compose(case, action, pristine_settings, checkout, upstream, monkeypatch):
    s = dataclasses.replace(pristine_settings, in_container=True)
    Path(s.compose_dir).mkdir()
    (Path(s.compose_dir) / "docker-compose.yml").write_text("services: {}\n")
    docker = FakeDocker({**services_of(checkout), "controllerd": {"context": str(checkout / "app"),
                                                                  "dockerfile": "Dockerfile"}}, image_only=["db"])
    if case != "unbound":
        s = _mismatch(case, s, checkout, docker, monkeypatch)
    upstream.push("app/x.txt", "new\n")
    if action == "switch":
        git(checkout, "switch", "-q", "-c", "feature")
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    repo = ops.find(str(checkout))  # discovery: a read
    before, data = refs(checkout), listing(Path(s.data_dir))
    call = {"update": lambda: ops.update(repo), "switch": lambda: ops.switch(repo), "build": lambda: ops.build(repo),
            "update_all": ops.update_all, "pull_images": lambda: ops.pull_images("postgres:16"),
            "self_update": lambda: ops._self_update(repo)}[action]
    with pytest.raises(TargetRefusal) as exc:
        call()
    msg = str(exc.value)
    assert "run `controllerd adopt --show`" in msg and "nothing was changed" in msg
    assert exc.value.changed is False and not ops.attempted()
    if case == "unbound":
        assert "isn't adopted" in msg
    else:
        assert "doesn't match its binding" in msg
    assert refs(checkout) == before  # no fetch, merge or switch
    assert listing(Path(s.data_dir)) == data  # nothing written
    assert docker.builds == [] and docker.no_cache_builds == [] and docker.detached == []
    assert getattr(docker, "verified", []) == []  # stopped before even the label checks
    assert SECRET not in msg


@pytest.mark.parametrize("case", CASES)
def test_checks_are_blocked(case, pristine_settings, checkout, upstream, monkeypatch):
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    # a check that doesn't match reads no repo and writes nothing.
    s = pristine_settings
    Path(s.compose_dir).mkdir()
    (Path(s.compose_dir) / "docker-compose.yml").write_text("services: {}\n")
    docker = FakeDocker(services_of(checkout))
    if case != "unbound":
        s = _mismatch(case, s, checkout, docker, monkeypatch)
    upstream.push("app/x.txt", "new\n")
    seen = []
    real = procs.subprocess.Popen

    def popen(*a, **kw):
        seen.append((list(a[0]), kw.get("env")))
        return real(*a, **kw)

    store = Store(s.data_dir)  # (logs/, as every entry point's preflight leaves it)
    before, data = refs(checkout), listing(Path(s.data_dir))
    lines = []
    ops = Ops(s, store, lines.append, docker=docker)
    with monkeypatch.context() as mp:
        mp.setattr(procs.subprocess, "Popen", popen)  # what controllerd runs (not refs() below)
        with pytest.raises(CheckBlocked) as blocked:
            ops.check(fetch=True)
        # The after-action refreshes are blocked too (nothing read or saved).
        ops.refresh_snapshot()
        ops.refresh_images()
    state = "unbound" if case == "unbound" else "mismatched"
    assert ops.binding_verdict.state == state and blocked.value.verdict.state == state
    assert "controllerd adopt --show" in str(blocked.value) and "docker exec -it controllerd" in str(blocked.value)
    assert not any(line.startswith("Checking repos") for line in lines)
    assert refs(checkout) == before and listing(Path(s.data_dir)) == data
    assert [argv for argv, _env in seen if argv[0] == "git"] == []


def test_a_matched_check_fetches_and_saves(settings, checkout, upstream):
    upstream.push("app/x.txt", "new\n")
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=FakeDocker(services_of(checkout)))
    snap = ops.check(fetch=True)
    assert ops.binding_verdict.matched and snap["repos"][0]["state"] == engine.UPDATE
    assert Store(settings.data_dir).snapshot()["repos"][0]["state"] == engine.UPDATE


def test_unverified_inputs_refuse_actions_and_block_checks(settings, checkout):
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    # a check that doesn't match reads no repo and writes nothing.
    class Down(FakeDocker):
        def binding_facts(self):
            raise DockerError("docker info failed: Cannot connect to the Docker daemon")

    docker = Down(services_of(checkout))
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    before = listing(Path(settings.data_dir))
    with pytest.raises(TargetRefusal, match="can't be verified"):
        ops.build(ops.find(str(checkout)))
    with pytest.raises(CheckBlocked, match="can't be verified"):
        ops.check(fetch=True)
    assert listing(Path(settings.data_dir)) == before


# -- the CLI while unbound -------------------------------------------------------------------

def test_cli_check_and_status_blocked_and_actions_refuse(cli_env, monkeypatch, capsys):
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    # a check that doesn't match reads no repo and writes nothing.
    Target(monkeypatch)
    sent = []
    monkeypatch.setattr(notify, "notify", lambda *a, **k: sent.append(a))
    run_cli(capsys, "status", "--no-fetch")
    before = listing(cli_env)
    code, _out, err = run_cli(capsys, "check", "--notify")
    assert code == 1 and "check blocked: the Compose target isn't adopted (no binding yet)" in err
    assert "controllerd adopt --show" in err and sent == []
    code, out, err = run_cli(capsys, "status", "--json")
    doc = json.loads(out)
    assert code == 1 and doc["target"]["state"] == "unbound" and "repos" not in doc and "check blocked" in err
    for args in (["build", "stack"], ["update", "--no-prompt"], ["switch", "stack", "--yes"], ["pull", "db", "--yes"]):
        code, out, err = run_cli(capsys, *args)
        assert code == 1 and "run `controllerd adopt --show`" in err + out, args
    assert listing(cli_env) == before


# -- legacy auto-adoption ----------------------------------------------------------------------

def test_legacy_data_is_adopted_by_the_first_locked_check(unadopted, checkout, upstream):
    legacy(unadopted)
    upstream.push("app/x.txt", "new\n")
    lines = []
    docker = FakeDocker(services_of(checkout))
    ops = Ops(unadopted, Store(unadopted.data_dir), lines.append, docker=docker)
    snap = ops.check(fetch=True)
    doc = json.loads((Path(unadopted.data_dir) / binding.BINDING).read_text())
    assert (doc["how"], doc["generation"], doc["prior"], doc["state"]) == ("auto-legacy", 1, None, "bound")
    assert ops.binding_verdict.matched and ops.binding_verdict.adopted
    assert sum("Adopted the Compose target automatically" in line for line in lines) == 1
    assert snap["fetched"] is True and snap["repos"][0]["state"] == engine.UPDATE  # as matched, same run
    assert Store(unadopted.data_dir).snapshot() is not None
    assert docker.verified  # the target checks an update runs, before binding
    # The next run is simply matched.
    assert Ops(unadopted, Store(unadopted.data_dir), lambda _l: None, docker=docker).target_gate(False).matched


def test_a_legacy_snapshot_alone_counts_and_an_action_adopts_too(unadopted, checkout):
    Store(unadopted.data_dir).save_snapshot({"repos": [], "skipped": []})
    docker = FakeDocker(services_of(checkout))
    ops = Ops(unadopted, Store(unadopted.data_dir), lambda _l: None, docker=docker)
    assert ops.build(ops.find(str(checkout)), ["app"]) is True
    assert json.loads((Path(unadopted.data_dir) / binding.BINDING).read_text())["how"] == "auto-legacy"


@pytest.mark.parametrize("why", ["fresh", "isolated", "files", "checks-fail", "instance", "remote"])
def test_no_automatic_adoption_otherwise(why, unadopted, checkout):
    s = unadopted
    if why != "fresh":
        legacy(s)
    top = str(Path(s.compose_dir) / "docker-compose.yml")
    if why == "isolated":
        s = dataclasses.replace(s, compose_env_mode="isolated", compose_files=[top])
    elif why == "files":
        s = dataclasses.replace(s, compose_files=[top])
    elif why == "instance":
        Store(s.data_dir).create(binding.INSTANCE, {"schema": 1, "instance": "0" * 32, "created": 1})

    class Refusing(FakeDocker):
        def verify_target(self, services, also=()):
            raise TargetRefused("label mismatch")

    docker = (Refusing if why == "checks-fail" else FakeDocker)(services_of(checkout))
    if why == "remote":
        docker.facts = {"remote": "DOCKER_CONTEXT selects another Docker context"}
    before = listing(Path(s.data_dir))
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(CheckBlocked):  # (the owner's "narrow blocked checks" decision, issue #12)
        ops.check(fetch=True)
    assert ops.binding_verdict.state == "unbound"
    assert listing(Path(s.data_dir)) == before
    if why in ("checks-fail", "remote"):
        assert "wasn't adopted automatically" in ops.binding_verdict.reason


def test_adopt_show_never_adopts_legacy_data(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    run_cli(capsys, "status", "--no-fetch")
    legacy(types.SimpleNamespace(data_dir=cli_env))
    before = listing(cli_env)
    code, out, _err = run_cli(capsys, "adopt", "--show")
    assert code == 0 and "no binding yet" in out and listing(cli_env) == before


def test_startup_never_adopts(unadopted, monkeypatch):
    from controllerd.web import create_app

    legacy(unadopted)
    create_app(unadopted, start_scheduler=False)
    assert not (Path(unadopted.data_dir) / binding.BINDING).exists()
    assert not (Path(unadopted.data_dir) / binding.INSTANCE).exists()


# -- the console ------------------------------------------------------------------------------

def test_console_banner_and_blocked_scheduled_check(unadopted, checkout, upstream, monkeypatch):
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    # a check that doesn't match reads no repo and writes nothing.
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login

    from controllerd.auth import Users
    from controllerd.web import create_app

    Users(Store(unadopted.data_dir)).set_password("zach", PASSWORD)
    docker = FakeDocker(services_of(checkout))
    sent = []
    monkeypatch.setattr(notify, "notify", lambda *a, **k: sent.append(a))
    app = create_app(unadopted, start_scheduler=False, ops_factory=lambda ctx: Ops(
        unadopted, Store(unadopted.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    console = app.state.console
    upstream.push("app/x.txt", "new\n")
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        assert "data-target-state" not in client.get("/").text  # nothing checked yet
        state = {n: (Path(unadopted.data_dir) / n).read_bytes() for n in ("users.json",)}
        ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
        with Store(unadopted.data_dir).run_lock():  # as JobManager runs it (the scheduler's job too)
            with pytest.raises(CheckBlocked, match="check blocked: the Compose target isn't adopted"):
                console.job_check(ctx)
        assert sent == [] and Store(unadopted.data_dir).snapshot() is None
        assert {n: (Path(unadopted.data_dir) / n).read_bytes() for n in state} == state
        assert not (Path(unadopted.data_dir) / "notified.json").exists()
        page = client.get("/").text
        assert 'data-target-state="unbound"' in page and "controllerd adopt --show" in page
        assert str(checkout.name) not in page and "No check has been saved yet" in page
        partial = client.get("/partials/summary").text
        assert 'data-target-state="unbound"' in partial and "Checks are blocked: the Compose target isn't adopted" \
            in partial
        # Adopted: the banner goes, the next check saves as before.
        adopt_fixture(unadopted, docker)
        with Store(unadopted.data_dir).run_lock():
            console.job_check(ctx)
        assert "data-target-state" not in client.get("/").text
        assert Store(unadopted.data_dir).snapshot() is not None


def test_console_escapes_the_reason(settings, monkeypatch):
    """The banner's reason holds paths (a compose directory may be named
    anything): escaped as every template value, through the console's own
    page (its templates and autoescaping)."""
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login

    from controllerd.auth import Users
    from controllerd.web import create_app

    Users(Store(settings.data_dir)).set_password("zach", PASSWORD)
    app = create_app(settings, start_scheduler=False)
    app.state.console.target = {"state": "mismatched", "reason": "<script>alert(1)</script>"}
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        page = client.get("/").text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert 'data-target-state="mismatched"' in page
