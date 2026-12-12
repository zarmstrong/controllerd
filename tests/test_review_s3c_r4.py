"""Stage 3c of issue #12, review round 4.

A. `docker compose config --environment` prints each K=V unescaped, so a
   multi-line value can print a line that reads as COMPOSE_FILE (a decoy).
   The selection controls now come only from the environment controllerd
   hands Compose; Compose's report only tells whether one is set: one it
   reports that isn't handed (an env file's, or a decoy line) can't be
   verified. A decoy can make the target unverifiable, never bind its file.
B. a recheck refusal replaces the Ops' cached verdict: update all's later
   repos are refused before any fetch or merge, nothing is saved afterwards,
   and the console's banner shows the mismatch after the job.
C. the binding is checked again before every Compose step that acts: the
   `up` after a pull, the `up --build` after a no-cache build, and the
   helper launch after its environment probe.
D. blocked checks say what is true: no repo read, no check results saved;
   a console job is still recorded in the job history. (Rewritten for the
   owner's "narrow blocked checks" decision on issue #12: was read-only.)
E. a binding whose nested inputs are malformed is damaged (no traceback):
   the CLI's status and adopt --show, and a console check.

Real git on temporary repos; FakeDocker and the fake daemon behind procs.run;
no real docker."""

from __future__ import annotations

import dataclasses
import json
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, adopt_fixture, git
from test_compose_target_env import Daemon
from test_images import OLD, ImageDocker, details
from test_review_s3c_r3 import _add_an_include, _compose_in_repo
from test_target_binding import Target, cli_env, run_cli, show_digest  # noqa: F401 (cli_env: a fixture)

from controllerd import binding, gitrepo, procs, web
from controllerd.dockerctl import Docker
from controllerd.ops import CheckBlocked, Ops, TargetRefusal
from controllerd.store import Store

FROM_ENV_FILE = "comes from an env file (or a multi-line value looks like it)"


# -- A: the selection controls come from the handed environment only ----------------------------

@pytest.fixture
def stack(pristine_settings):
    """Unadopted settings (inherit mode) whose compose directory holds
    actual.yml and decoy.yml, and no default-named file."""
    compose = Path(pristine_settings.compose_dir)
    compose.mkdir()
    (compose / "actual.yml").write_text("services: {}\n")
    (compose / "decoy.yml").write_text("services: {}\n")
    return pristine_settings


def _facts(settings, monkeypatch, environment: str) -> dict:
    """binding_facts through the real Docker, with `config --environment`
    printing environment (the fake daemon behind procs.run)."""
    Daemon(environment=environment).install(monkeypatch)
    return Docker.from_settings(settings).binding_facts()


# What Compose prints for SCRIPT="first\nCOMPOSE_FILE=decoy.yml" (its own
# COMPOSE_FILE first: Values() has no fixed order, and the decoy's line
# comes last here, so a line parser keeps the decoy).
DECOY = "COMPOSE_FILE=actual.yml\nSCRIPT=first\nCOMPOSE_FILE=decoy.yml\n"


def test_r4_a_the_handed_compose_file_is_bound_never_a_decoy_line(stack, monkeypatch):
    """Old: the parsed report's last COMPOSE_FILE line won: decoy.yml was bound."""
    monkeypatch.setenv("COMPOSE_FILE", "actual.yml")
    inputs = binding.compute_inputs(stack, _facts(stack, monkeypatch, DECOY))
    compose = Path(stack.compose_dir)
    assert [e["path"] for e in inputs["file_selection"]["files"]] == [str((compose / "actual.yml").resolve())]
    assert inputs["file_selection"]["controls"] == {"COMPOSE_FILE": "actual.yml"}
    assert "decoy" not in json.dumps(inputs)


def test_r4_a_a_decoy_line_without_a_handed_compose_file_refuses(stack, monkeypatch):
    """Old: bound decoy.yml (COMPOSE_FILE isn't in controllerd's environment)."""
    (Path(stack.compose_dir) / "docker-compose.yml").write_text("services: {}\n")  # what Compose would select
    facts = _facts(stack, monkeypatch, "SCRIPT=first\nCOMPOSE_FILE=decoy.yml\n")
    with pytest.raises(binding.BindingError) as exc:
        binding.compute_inputs(stack, facts)
    assert str(exc.value).startswith("COMPOSE_FILE " + FROM_ENV_FILE)
    assert "set it in controllerd's environment" in str(exc.value) and "CONTROLLERD_COMPOSE_FILES" in str(exc.value)


def test_r4_a_a_decoy_separator_refuses(stack, monkeypatch):
    """Old: the reported COMPOSE_PATH_SEPARATOR split the handed COMPOSE_FILE."""
    monkeypatch.setenv("COMPOSE_FILE", "actual.yml;decoy.yml")
    facts = _facts(stack, monkeypatch, "COMPOSE_FILE=actual.yml;decoy.yml\nSCRIPT=x\nCOMPOSE_PATH_SEPARATOR=;\n")
    with pytest.raises(binding.BindingError, match="COMPOSE_PATH_SEPARATOR " + FROM_ENV_FILE.replace("(", r"\(")
                       .replace(")", r"\)")):
        binding.compute_inputs(stack, facts)


def test_r4_a_a_compose_file_set_only_in_the_env_file_refuses(stack, monkeypatch, capsys, cli_env):
    """A real .env-only COMPOSE_FILE (Compose reports it; controllerd's
    environment doesn't set it). Old: bound from the report."""
    compose = Path(stack.compose_dir)
    (compose / ".env").write_text("COMPOSE_FILE=actual.yml\n")
    with pytest.raises(binding.BindingError, match="COMPOSE_FILE comes from an env file"):
        binding.compute_inputs(stack, _facts(stack, monkeypatch, "COMPOSE_FILE=actual.yml\n"))
    # The CLI: adopt --show refuses, naming it (no traceback).
    target = Target(monkeypatch)
    target.docker.facts = {"environment": {"COMPOSE_FILE": "actual.yml"}}
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "COMPOSE_FILE " + FROM_ENV_FILE in err and "Traceback" not in out + err
    assert "Digest:" not in out


def test_r4_a_handed_controls_win_over_what_compose_reports(stack, monkeypatch):
    """The value Compose would use when both are set (the process
    environment's) is the handed one: stored as handed."""
    monkeypatch.setenv("COMPOSE_FILE", "actual.yml")
    inputs = binding.compute_inputs(stack, {**FakeDocker({}).binding_facts(),
                                            "environment": {"COMPOSE_FILE": "decoy.yml"}})
    assert inputs["file_selection"]["controls"]["COMPOSE_FILE"] == "actual.yml"
    assert [Path(e["path"]).name for e in inputs["file_selection"]["files"]] == ["actual.yml"]


# -- B: a recheck refusal sticks for the rest of the run ---------------------------------------

def test_r4_b_update_all_stops_acting_after_a_recheck_refusal(pristine_settings, upstream, tmp_path, monkeypatch):
    """Two repos; the first one's merge adds an include. Old: the second repo
    was fetched, merged and built against the changed target (the gate's
    cached "matched"), the refresh saved the snapshot, and the banner stayed
    away."""
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login

    from controllerd.auth import Users

    upstream.push("docker-compose.yml", "services: {}\n")
    first = upstream.clone(tmp_path / "checkout")
    other_up = Upstream(tmp_path / "up2")
    second = other_up.clone(tmp_path / "other")
    s = dataclasses.replace(pristine_settings, compose_dir=first)
    docker = FakeDocker({"app": {"context": str(first / "app"), "dockerfile": "Dockerfile"},
                         "web": {"context": str(second / "web"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    _add_an_include(upstream)  # the first repo's merge changes the selection
    other_up.push("web/y.txt", "new\n")  # the second has an update too
    second_head = git(second, "rev-parse", "HEAD")

    events = []
    real_fetch, real_default, real_mutate = gitrepo.Git.fetch, gitrepo.Git.fetch_default, gitrepo.Git.mutate
    monkeypatch.setattr(gitrepo.Git, "fetch", lambda self, *a, **k: (events.append(("fetch", self.path)),
                                                                      real_fetch(self, *a, **k))[1])
    monkeypatch.setattr(gitrepo.Git, "fetch_default", lambda self, *a, **k: (events.append(("fetch", self.path)),
                                                                              real_default(self, *a, **k))[1])
    monkeypatch.setattr(gitrepo.Git, "mutate", lambda self, *a, **k: (events.append(("git " + a[0], self.path)),
                                                                       real_mutate(self, *a, **k))[1])
    real_write, real_create = Store._write, Store.create
    monkeypatch.setattr(Store, "_write", lambda self, name, data: (events.append(("save", name)),
                                                                   real_write(self, name, data))[1])
    monkeypatch.setattr(Store, "create", lambda self, name, data: (events.append(("save", name)),
                                                                   real_create(self, name, data))[1])
    real_recheck = Ops.recheck_binding

    def recheck(self, *a, **k):
        try:
            return real_recheck(self, *a, **k)
        except TargetRefusal:
            events.append(("refused",))
            raise

    monkeypatch.setattr(Ops, "recheck_binding", recheck)

    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    app = web.create_app(s, start_scheduler=False, ops_factory=lambda ctx: Ops(
        s, Store(s.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    console = app.state.console
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        events.clear()  # (the sign-in's own writes)
        ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
        with Store(s.data_dir).run_lock():
            result = console.job_update_all(ctx)
        assert ("refused",) in events, events
        after = events[events.index(("refused",)) + 1:]
        assert [e for e in after if e[0] in ("fetch", "git merge", "git switch") and str(second) in str(e[1])] == []
        assert [e for e in after if e[0] == "save"] == []  # nothing saved afterwards (records, snapshot, notices)
        assert git(second, "rev-parse", "HEAD") == second_head  # not merged
        assert docker.builds == [] and docker.no_cache_builds == []
        assert not result.ok
        # The banner follows the fresh verdict once the job ended.
        assert console.target["state"] == binding.MISMATCHED
        page = client.get("/").text
        assert 'data-target-state="mismatched"' in page and "is now read for includes" in page


def test_r4_b_later_gates_in_the_same_ops_refuse(pristine_settings, upstream, tmp_path):
    """The CLI's multi-repo update (one Ops) likewise: after the refusal,
    target_gate refuses and checks are blocked. Old: still matched."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    _add_an_include(upstream)
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal):
        ops.update(ops.find(str(checkout)))
    assert ops.binding_refused
    with pytest.raises(CheckBlocked, match="doesn't match its binding"):
        ops.check(fetch=False)
    with pytest.raises(TargetRefusal, match="doesn't match its binding"):
        ops.build(ops.find(str(checkout)), ["app"])
    assert docker.builds == []


# -- C: the binding again before every Compose step that acts -----------------------------------

def test_r4_c_a_target_change_during_the_pull_refuses_before_up(settings):
    """Old: checked before the pull only; `up` recreated the services."""
    run = {"a_c": details("sha256:m", "mariadb", OLD)}

    class Moving(ImageDocker):
        def pull(self, services, log, cancel=None):
            self.facts = {"project": "other"}  # the target changes while it pulls
            return super().pull(services, log, cancel)

    docker = Moving({"a": "mariadb:10.11"}, run)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.pull_images("mariadb:10.11")
    msg = str(exc.value)
    assert docker.pulls == [["a"]] and docker.ups == []
    assert "not recreating the pulled services" in msg and "project: bound stack, now other" in msg
    assert "the images pulled stay, but no container was recreated" in msg
    assert "nothing was built or started" not in msg  # a pull ran
    assert ops.binding_refused


def test_r4_c_a_target_change_during_the_no_cache_build_refuses_before_up(settings, checkout, tmp_path):
    """The secret build path (`build --no-cache`, then `up --build`). Old:
    checked before the no-cache build only; `up --build` ran."""
    secret = tmp_path / "token.txt"
    secret.write_text("v1\n")

    class Moving(FakeDocker):
        def build_no_cache(self, services, log, cancel=None):
            self.facts = {"project": "other"}  # the target changes while it builds
            return super().build_no_cache(services, log, cancel)

    docker = Moving({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile",
                             "secret_files": [str(secret)]}})
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    built = store.built()
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find("checkout"))
    msg = str(exc.value)
    assert docker.no_cache_builds == [["app"]] and docker.builds == []
    assert "not building" in msg and "project: bound stack, now other" in msg
    assert "the images built without the cache stay, but no container was recreated" in msg
    assert store.built() == built  # the incomplete markers were put back


def test_r4_c_a_target_change_during_the_helper_probe_refuses_before_the_launch(pristine_settings, upstream, tmp_path):
    """The self-update hand-off: checked before its environment probe and
    again after it. Old: the helper was launched."""
    services = {"controllerd": {"context": str(tmp_path / "checkout" / "app"), "dockerfile": "Dockerfile"}}
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path, services=services, in_container=True)
    real_probe = docker.probe_env

    def probe(args):
        docker.facts = {"project": "other"}  # the target changes during the probe
        return real_probe(args)

    docker.probe_env = probe
    store = Store(s.data_dir)
    logs = sorted(p.name for p in Path(store.logs).iterdir())
    ops = Ops(s, store, lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal, match="not handing off the console's rebuild"):
        ops.build(ops.find(str(checkout)))
    assert docker.detached == []
    assert sorted(p.name for p in Path(store.logs).iterdir()) == logs  # no helper log created


# -- D: what a blocked check says it saves ------------------------------------------------------

def test_r4_d_the_cli_message(cli_env, monkeypatch, capsys):
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    # a check that doesn't match is blocked (exit 1 / a refused job), not read-only.
    Target(monkeypatch)
    code, _out, err = run_cli(capsys, "check")
    assert code == 1
    assert "No repo was read and no check result was saved" in err and "nothing was saved" not in err
    code, out, err = run_cli(capsys, "status")
    assert code == 1 and "no check result was saved" in err
    assert "Checking repos" not in out + err and "nothing is saved" not in out + err


def test_r4_d_the_banner_says_the_job_is_recorded_and_it_is(unadopted_console):
    """A console check while unadopted writes its job history and log (as
    every job): the banner says so. Old: "save nothing"."""
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12):
    # a check that doesn't match is blocked (exit 1 / a refused job), not read-only.
    client, data, headers = unadopted_console
    from test_web import wait_job

    job = wait_job(client, client.post("/api/check", headers=headers).json()["job"]["id"])
    assert job["status"] == "failed" and job["summary"].startswith("check blocked:")
    assert (data / "jobs.json").exists() and any(p.name.startswith("job-") for p in (data / "logs").iterdir())
    page = client.get("/").text
    assert 'data-target-state="unbound"' in page
    assert "save no check results" in page and "still recorded in the job history" in page
    assert "save nothing" not in page


def test_r4_d_the_docs_make_no_nothing_saved_claim():
    root = Path(__file__).resolve().parents[1]
    # The docs moved from README.md to docs/ (docs pass, PR #42).
    readme = "\n".join(p.read_text() for p in [root / "README.md", *sorted((root / "docs").glob("*.md"))])
    assert "nothing in the data directory changes" not in readme
    assert "recorded in the job history (`jobs.json`)" in readme
    for path in [*sorted((root / "src" / "controllerd").glob("*.py")),
                 *sorted((root / "src" / "controllerd" / "templates").glob("*.html"))]:
        text = path.read_text()
        for claim in ("nothing was saved", "and save nothing", "nothing in the data directory changes"):
            assert claim not in text, (path.name, claim)


@pytest.fixture
def unadopted_console(pristine_settings, checkout, monkeypatch):
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login, page_csrf

    from controllerd import notify
    from controllerd.auth import Users

    s = pristine_settings
    Path(s.compose_dir).mkdir()
    (Path(s.compose_dir) / "docker-compose.yml").write_text("services: {}\n")
    Users(Store(s.data_dir)).set_password("zach", PASSWORD)
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    monkeypatch.setattr(notify, "notify", lambda *a, **k: None)
    app = web.create_app(s, start_scheduler=False, ops_factory=lambda ctx: Ops(
        s, Store(s.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        yield client, Path(s.data_dir), {"X-CSRF-Token": page_csrf(client)}


# -- E: malformed nested inputs are damaged, never a traceback -----------------------------------

def _files(doc):
    doc["inputs"]["file_selection"]["files"] = [None]


def _files_string(doc):
    doc["inputs"]["file_selection"]["files"] = "docker-compose.yml"


def _includes_list(doc):
    doc["inputs"]["closure"]["includes"] = ["x"]


def _env_file_entry(doc):
    doc["inputs"]["closure"]["env_files"] = ["/srv/.env"]


def _path_number(doc):
    doc["inputs"]["file_selection"]["files"][0]["path"] = 5


def _missing_key(doc):
    del doc["inputs"]["closure"]["env_files"]


def _prior_files(doc):
    doc["prior"] = {**{k: v for k, v in doc.items() if k != "prior"}, "generation": 1}
    doc["generation"] = 2
    doc["prior"]["inputs"] = json.loads(json.dumps(doc["inputs"]))
    doc["prior"]["inputs"]["file_selection"]["files"] = [None]


def _at_string(doc):
    doc["at"] = "yesterday"


MALFORMED = [_files, _files_string, _includes_list, _env_file_entry, _path_number, _missing_key, _prior_files,
             _at_string]


def _tamper(data: Path, how) -> None:
    path = data / binding.BINDING
    doc = json.loads(path.read_text())
    how(doc)
    path.write_text(json.dumps(doc))


@pytest.mark.parametrize("how", MALFORMED, ids=lambda f: f.__name__.strip("_"))
def test_r4_e_the_cli_reads_a_malformed_binding_as_damaged(how, cli_env, monkeypatch, capsys):
    """Old: _valid let these through; status and adopt --show raised
    (AttributeError/TypeError) or compared them as a mismatch."""
    Target(monkeypatch)
    digest, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0
    _tamper(cli_env, how)
    code, out, err = run_cli(capsys, "status", "--no-fetch")
    assert code == 1 and "Traceback" not in out + err  # blocked (was read-only, exit 0)
    assert "check blocked: the Compose target can't be compared with its binding" in err
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "Traceback" not in out + err
    assert "isn't a binding this controllerd understands" in err and "move it aside" in err
    # As for any damaged binding: moved aside, it can be adopted again.
    (cli_env / binding.BINDING).rename(cli_env / "target-binding.json.bad")
    digest, _ = show_digest(capsys)
    assert run_cli(capsys, "adopt", "--confirm", digest)[0] == 0
    code, _out, err = run_cli(capsys, "status", "--no-fetch")
    assert code == 0 and "check blocked" not in err


@pytest.mark.parametrize("how", [_files, _env_file_entry, _missing_key], ids=lambda f: f.__name__.strip("_"))
def test_r4_e_a_console_check_shows_it_as_damaged(how, settings, checkout):
    """Old: the check job failed (AttributeError) and the banner stayed as it was."""
    _tamper(Path(settings.data_dir), how)
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    console = web.Console(settings, ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log,
                                                                docker=docker, cancel=ctx.cancel))
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    with Store(settings.data_dir).run_lock():  # blocked (was read-only): the job ends refused
        with pytest.raises(CheckBlocked, match="check blocked: the Compose target can't be compared with its"):
            console.job_check(ctx)
    assert console.target["state"] == binding.DAMAGED


def test_r4_e_evaluate_turns_a_comparison_failure_into_damaged(settings, monkeypatch):
    """The second line of defence: whatever the comparison raises is a
    damaged verdict naming the problem. Old: the exception escaped."""
    def broken(now, bound):
        raise TypeError("'<' not supported between instances of 'int' and 'str'")

    monkeypatch.setattr(binding, "differences", broken)
    verdict = binding.evaluate(settings, Store(settings.data_dir), FakeDocker({}))
    assert verdict.state == binding.DAMAGED
    assert "can't be compared with the target (TypeError: '<' not supported" in verdict.reason


def test_r4_e_what_compute_inputs_writes_is_valid(settings):
    """The strict check accepts every binding adopt writes (includes, env
    files, service env_file paths included)."""
    doc = json.loads((Path(settings.data_dir) / binding.BINDING).read_text())
    assert binding._valid(doc)
    compose = Path(settings.compose_dir)
    (compose / "extra").mkdir()
    (compose / "extra" / "x.yml").write_text("services: {}\n")
    (compose / "extra" / "x.env").write_text("A=1\n")
    (compose / "compose.yaml").write_text("include:\n  - path: extra/x.yml\n    env_file: extra/x.env\n  - extra/x.yml\n")
    facts = {**FakeDocker({}).binding_facts(), "service_env_files": ["/srv/a.env"]}
    inputs = binding.compute_inputs(settings, facts)
    assert inputs["closure"]["includes"] and inputs["closure"]["service_env_files"]
    assert binding._valid({**doc, "inputs": inputs, "prior": {**doc, "prior": None}})
    assert binding._valid({**doc, "inputs": {**inputs, "closure": {**inputs["closure"], "service_env_files": None}}})
