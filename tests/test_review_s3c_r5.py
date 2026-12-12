"""Stage 3c of issue #12, review round 5.

A. the binding is checked again right after every git step that moves a
   checkout (update's fast-forward, switch, switch's fast-forward), whether
   or not a build follows: a merge that only adds an include (nothing to
   rebuild) went on with the gate's cached "matched", so update all
   fetched and merged the next repos and the after-action refresh saved a
   snapshot of the unadopted selection.
B. include traversal is lexical, as Compose's (filepath.Join/Abs, no
   EvalSymlinks): a file reached through a link and through its real path
   is two contexts, each with its own relative includes; an include cycle
   (lexical paths on the include stack) is Compose's error.
C. legacy auto-adoption's target checks run no repo discovery: a failed
   one runs no git process and its blocked message ("No repo was read")
   is true.
D. a recheck refusal in update all is scoped to the refused repo, and the
   run's summary says where it stopped and what was rebuilt before.
E. the include reader refuses only the plain scalars yaml/v4's resolver
   decodes as non-strings (`1.yml`, `2026/compose.yml` are strings).

Real git on temporary repos; FakeDocker; no real docker."""

from __future__ import annotations

import dataclasses
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, adopt_fixture, git
from test_review_fixes_r21 import _hook
from test_review_s3c_narrow import Spy, cli_stack  # noqa: F401 (cli_stack: a fixture)
from test_review_s3c_r3 import _compose_in_repo
from test_target_binding import legacy, listing, run_cli, services_of

from controllerd import binding, gitrepo, procs, web
from controllerd.dockerctl import TargetRefused
from controllerd.ops import CheckBlocked, Ops, TargetRefusal
from controllerd.store import Store

INCLUDE_ONLY = "include:\n  - extra.yml\nservices: {}\n"


def _include_only(up: Upstream) -> None:
    """Upstream adds an empty file and includes it from the bound top-level
    compose file: a selection change outside every service's build inputs
    (nothing to rebuild)."""
    up.push("extra.yml", "")
    up.push("docker-compose.yml", INCLUDE_ONLY)


class Saves:
    """Store writes (any data file) and git fetches/merges/switches, in order."""

    def __init__(self, monkeypatch):
        self.events: list = []
        ev = self.events
        real_fetch, real_default, real_mutate = gitrepo.Git.fetch, gitrepo.Git.fetch_default, gitrepo.Git.mutate
        monkeypatch.setattr(gitrepo.Git, "fetch", lambda s, *a, **k: (ev.append(("fetch", s.path)),
                                                                       real_fetch(s, *a, **k))[1])
        monkeypatch.setattr(gitrepo.Git, "fetch_default", lambda s, *a, **k: (ev.append(("fetch", s.path)),
                                                                               real_default(s, *a, **k))[1])
        monkeypatch.setattr(gitrepo.Git, "mutate", lambda s, *a, **k: (ev.append(("git " + a[0], s.path)),
                                                                        real_mutate(s, *a, **k))[1])
        real_write, real_create = Store._write, Store.create
        monkeypatch.setattr(Store, "_write", lambda s, name, data: (ev.append(("save", name)),
                                                                    real_write(s, name, data))[1])
        monkeypatch.setattr(Store, "create", lambda s, name, data: (ev.append(("save", name)),
                                                                    real_create(s, name, data))[1])
        real_recheck = Ops.recheck_binding

        def recheck(ops, *a, **k):
            try:
                return real_recheck(ops, *a, **k)
            except TargetRefusal:
                ev.append(("refused",))
                raise

        monkeypatch.setattr(Ops, "recheck_binding", recheck)

    def after_refusal(self) -> list:
        assert ("refused",) in self.events, self.events
        return self.events[self.events.index(("refused",)) + 1:]


# -- A: the binding right after every git step ------------------------------------------------

def test_r5_a_an_update_with_nothing_to_rebuild_rechecks_after_its_merge(pristine_settings, upstream, tmp_path,
                                                                        monkeypatch):
    """Old: "nothing to rebuild", returned True with the gate's cached
    "matched"; the after-action refresh then saved the snapshot."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path)
    _include_only(upstream)
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    saves = Saves(monkeypatch)
    with pytest.raises(TargetRefusal) as exc:
        ops.update(ops.find(str(checkout)))
    msg = str(exc.value)
    assert "checked again right after its git step" in msg and f"{checkout / 'extra.yml'} is now read" in msg
    assert f"{checkout}: its git change was already applied and stays, but nothing was built or started for it" in msg
    assert git(checkout, "rev-parse", "HEAD") == git(checkout, "rev-parse", "refs/remotes/origin/main")  # merged
    assert ops.binding_refused and exc.value.changed
    # The after-action refresh (CLI and console) saves nothing now.
    ops.refresh_snapshot()
    assert [e for e in saves.after_refusal() if e[0] == "save"] == []
    assert docker.builds == [] and docker.no_cache_builds == []


def test_r5_a_a_switch_rechecks_right_after_it(pristine_settings, upstream, tmp_path, monkeypatch):
    """The switch's own git step: checked before anything else reads the
    checkout (a hook's changes, the post-switch status). Old: the hook
    refusal (ActionError) came first, the cached verdict stayed matched,
    and the after-action refresh saved the snapshot."""
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path, branch="feature")
    git(checkout, "branch", "-q", "-D", "main")  # the switch creates main from origin's, with the include
    _include_only(upstream)
    _hook(checkout, "post-checkout", "echo hooked >> app/Dockerfile\n")
    store = Store(s.data_dir)
    ops = Ops(s, store, lambda _l: None, docker=docker)
    saves = Saves(monkeypatch)
    with pytest.raises(TargetRefusal) as exc:
        ops.switch(ops.find(str(checkout)))
    msg = str(exc.value)
    assert git(checkout, "branch", "--show-current") == "main"  # the switch ran
    assert "checked again right after its git step" in msg and "doesn't match its binding" in msg
    assert "nothing was built or started for it" in msg
    assert ops.binding_refused
    ops.refresh_snapshot()
    assert [e for e in saves.after_refusal() if e[0] == "save"] == []
    assert docker.builds == []


@pytest.fixture
def three(pristine_settings, tmp_path):
    """Three repos under the repo root, updated in this order: a-app (its
    app's build inputs change: rebuilt), b-compose (the compose directory;
    its merge only adds an include: the selection changes) and c-web (an
    update waiting). Adopted before the upstream changes."""
    ups = {n: Upstream(tmp_path / f"up-{n}") for n in ("a", "b", "c")}
    ups["b"].push("docker-compose.yml", "services: {}\n")
    a = ups["a"].clone(tmp_path / "a-app")
    b = ups["b"].clone(tmp_path / "b-compose")
    c = ups["c"].clone(tmp_path / "c-web")
    s = dataclasses.replace(pristine_settings, compose_dir=b)
    docker = FakeDocker({"app": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
                         "bweb": {"context": str(b / "web"), "dockerfile": "Dockerfile"},
                         "cweb": {"context": str(c / "web"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    ups["a"].push("app/x.txt", "new\n")
    _include_only(ups["b"])
    ups["c"].push("web/y.txt", "new\n")
    # (a checkout outside /opt is named by its path: engine.repo_name)
    return types.SimpleNamespace(s=s, docker=docker, a=a, b=b, c=c, c_head=git(c, "rev-parse", "HEAD"),
                                 A=str(a), B=str(b), C=str(c))


def test_r5_a_update_all_stops_after_an_include_only_merge(three, monkeypatch):
    """The console's update all. Old: b-compose was "pulled; nothing to
    rebuild" (no recheck), c-web was fetched, merged and built against the
    changed selection, and the after-action refresh saved the snapshot."""
    t = three
    saves = Saves(monkeypatch)
    console = web.Console(t.s, ops_factory=lambda ctx: Ops(t.s, Store(t.s.data_dir), ctx.log, docker=t.docker,
                                                            cancel=ctx.cancel))
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    with Store(t.s.data_dir).run_lock():
        result = console.job_update_all(ctx)
    after = saves.after_refusal()
    assert [e for e in after if e[0] in ("fetch", "git merge", "git switch")] == []  # c-web not fetched or merged
    assert [e for e in after if e[0] == "save"] == []  # no snapshot, state, record or notice afterwards
    assert git(t.c, "rev-parse", "HEAD") == t.c_head
    assert t.docker.builds == [["app"]]  # a-app's, before the refusal; nothing after it
    assert not result.ok
    assert f"stopped at {t.B}, after {t.A}" in result.summary and f"Rebuilt before that: {t.A}" in result.summary
    assert console.target["state"] == binding.MISMATCHED


# -- D: the refusal names its repo; the summary where the run stopped ----------------------------

def test_r5_d_update_all_scopes_the_refusal_and_says_where_it_stopped(three):
    """Old: b-compose went through ("pulled; nothing to rebuild"); and a
    refusal there said "nothing was built or started" of the whole run,
    though a-app had been rebuilt and recreated."""
    t = three
    lines: list = []
    ops = Ops(t.s, Store(t.s.data_dir), lines.append, docker=t.docker)
    results = dict(ops.update_all())
    assert results[t.A] == "built"  # its success is reported as such
    b = results[t.B]
    assert b.startswith(f"skipped: not going on with {t.B}: checked again right after its git step")
    assert f"{t.B}: its git change was already applied and stays, but nothing was built or started for it" in b
    assert "; nothing was built or started." not in b and "no container was recreated" not in b.split(". ")[0]
    assert results[t.C].startswith("not attempted")
    assert ops.stopped.startswith(f"Update all stopped at {t.B}, after {t.A}")
    assert f"Rebuilt before that: {t.A}" in ops.stopped and f"Not attempted: {t.C}" in ops.stopped
    assert ops.stopped in lines


def test_r5_d_the_cli_update_stops_too(three, monkeypatch, capsys):
    """The CLI's multi-repo `update` (its own loop): stops at b-compose with
    the summary; c-web isn't merged. Old: c-web was merged and built."""
    from controllerd import cli

    t = three
    monkeypatch.setattr(cli, "Ops", lambda settings, store, log: Ops(settings, store, log, docker=t.docker))
    args = types.SimpleNamespace(dry_run=False, no_prompt=True, wait_lock=0)
    code = cli.cmd_update(t.s, Store(t.s.data_dir), args)
    out = capsys.readouterr().out
    assert code == 1
    assert f"Update all stopped at {t.B}, after {t.A}" in out and f"Rebuilt before that: {t.A}" in out
    assert git(t.c, "rev-parse", "HEAD") == t.c_head and t.docker.builds == [["app"]]


# -- B: lexical include traversal -----------------------------------------------------------------

@pytest.fixture
def aliased(tmp_path):
    """/real/p holds child.yml (including ../extra.yml); /alias/p links to
    /real/p; /alias/extra.yml and /real/extra.yml both exist. top.yml
    includes the real path first, then the alias."""
    real, alias = tmp_path / "real", tmp_path / "alias"
    (real / "p").mkdir(parents=True)
    alias.mkdir()
    (alias / "p").symlink_to(real / "p")
    (real / "p" / "child.yml").write_text("include:\n  - ../extra.yml\n")
    (real / "extra.yml").write_text("services: {}\n")
    (alias / "extra.yml").write_text("services: {}\n")
    top = tmp_path / "top.yml"
    top.write_text(f"include:\n  - {real / 'p' / 'child.yml'}\n  - {alias / 'p' / 'child.yml'}\n")
    return types.SimpleNamespace(top=top, real=real, alias=alias)


def test_r5_b_a_file_reached_through_a_link_is_its_own_context(aliased):
    """Old: /alias/p/child.yml was deduplicated with /real/p/child.yml by
    their canonical path and project directory: /alias/extra.yml, which
    Compose loads, was never read, so a change to its includes went unseen."""
    t = aliased
    before = binding.include_closure([str(t.top)])
    assert str(t.alias / "extra.yml") in before and str(t.real / "extra.yml") in before
    alias_child = before[str(t.alias / "p" / "child.yml")]
    assert alias_child["project_directory"] == str(t.alias / "p")  # lexical, as Compose computes it
    assert alias_child["include"][0]["path"] == [{"path": str(t.alias / "extra.yml"), "kind": "file"}]
    # The top file's entry for the alias records where it leads.
    entry = before[str(t.top)]["include"][1]
    assert entry["path"] == [{"path": str(t.alias / "p" / "child.yml"), "kind": "file",
                              "real": str(t.real / "p" / "child.yml")}]
    (t.alias / "more.yml").write_text("services: {}\n")
    (t.alias / "extra.yml").write_text("include:\n  - more.yml\nservices: {}\n")
    after = binding.include_closure([str(t.top)])
    assert after != before and str(t.alias / "more.yml") in after


def test_r5_b_the_change_is_a_mismatch_of_the_bound_target(pristine_settings, aliased):
    """Through compute_inputs and differences, as the gate compares them."""
    t = aliased
    compose = Path(pristine_settings.compose_dir)
    compose.mkdir()
    (compose / "docker-compose.yml").write_text(t.top.read_text())
    facts = FakeDocker({}).binding_facts()
    bound = binding.compute_inputs(pristine_settings, facts)
    assert binding._valid_inputs(bound)  # "real" is a valid recorded fact
    (t.alias / "more.yml").write_text("services: {}\n")
    (t.alias / "extra.yml").write_text("include:\n  - more.yml\n")
    now = binding.compute_inputs(pristine_settings, facts)
    found = binding.differences(now, bound)
    assert any(str(t.alias / "extra.yml") in d and "include section" in d for d in found), found


def test_r5_b_an_include_cycle_is_compose_s_error(tmp_path):
    """includer.checkCycle: the entry's first path on the include stack.
    Old: the cycle was skipped silently (deduplicated) and bound."""
    (tmp_path / "a.yml").write_text("include:\n  - b.yml\n")
    (tmp_path / "b.yml").write_text("include:\n  - a.yml\n")
    with pytest.raises(binding.BindingError, match="include cycle detected") as exc:
        binding.include_closure([str(tmp_path / "a.yml")])
    assert f"{tmp_path / 'a.yml'} includes {tmp_path / 'b.yml'} includes {tmp_path / 'a.yml'}" in str(exc.value)


def test_r5_b_a_diamond_is_no_cycle(tmp_path):
    """Two entries reaching one file (not on each other's stack) is no
    cycle, and the file is read once per project directory."""
    (tmp_path / "top.yml").write_text("include:\n  - a.yml\n  - b.yml\n")
    (tmp_path / "a.yml").write_text("include:\n  - c.yml\n")
    (tmp_path / "b.yml").write_text("include:\n  - c.yml\n")
    (tmp_path / "c.yml").write_text("services: {}\n")
    found = binding.include_closure([str(tmp_path / "top.yml")])
    assert sorted(found) == sorted(str(tmp_path / n) for n in ("top.yml", "a.yml", "b.yml", "c.yml"))


# -- C: a failed legacy adoption runs no git --------------------------------------------------------

class Refusing(FakeDocker):
    def verify_target(self, services, also=()):
        super().verify_target(services, also)
        raise TargetRefused("container stack-app-1 (service app) has no working_dir label")


def test_r5_c_a_failed_legacy_adoption_runs_no_git(unadopted, checkout, monkeypatch):
    """Old: verify_stack_target discovered the repos (git rev-parse in each
    build context) before the label checks refused, and the blocked message
    then said "No repo was read"."""
    legacy(unadopted)
    docker = Refusing(services_of(checkout), image_only=["db"])
    ops = Ops(unadopted, Store(unadopted.data_dir), lambda _l: None, docker=docker)
    spy = Spy(monkeypatch)
    with pytest.raises(CheckBlocked) as exc:
        ops.check(fetch=True)
    assert "wasn't adopted automatically" in str(exc.value) and "no working_dir label" in str(exc.value)
    assert "No repo was read and no check result was saved" in str(exc.value)
    assert spy.gits == [] and spy.calls == []
    assert docker.verified == [["app", "db", "web"]]  # every service of the project, each fully


def test_r5_c_the_cli_says_what_is_true(cli_stack, monkeypatch, capsys):
    data, checkout, docker = cli_stack
    legacy(types.SimpleNamespace(data_dir=data))

    def refuse(services, also=()):
        raise TargetRefused("container stack-app-1 (service app) has no working_dir label")

    docker.verify_target = refuse
    run_cli(capsys, "adopt", "--show")  # the preflight's entries and the run lock's file, as earlier commands leave
    before = listing(data)
    spy = Spy(monkeypatch)
    code, out, err = run_cli(capsys, "check")
    assert code == 1 and "No repo was read and no check result was saved" in err
    assert "wasn't adopted automatically" in err
    assert spy.gits == []
    now = listing(data)
    assert {k for k in set(now) | set(before) if now.get(k) != before.get(k)} == set()


def test_r5_c_a_passing_legacy_adoption_still_adopts(unadopted, checkout):
    legacy(unadopted)
    docker = FakeDocker(services_of(checkout))
    ops = Ops(unadopted, Store(unadopted.data_dir), lambda _l: None, docker=docker)
    assert ops.check(fetch=False)["repos"]
    assert ops.binding_verdict.adopted and docker.verified[0] == ["app", "web"]


@pytest.fixture
def unadopted(pristine_settings):
    compose = Path(pristine_settings.compose_dir)
    compose.mkdir()
    (compose / "docker-compose.yml").write_text("services: {}\n")
    Store(pristine_settings.data_dir)
    return pristine_settings


# -- E: the plain scalars YAML decodes as strings ---------------------------------------------------

STRINGS = ["1.yml", "2026/compose.yml", "1e3.yml", "0x1F.yml", "yes", "no", "on", "off", "y", "n", "Yes",
           "1e400",  # overflows float64: ParseFloat's range error, so a string
           "2026-13-01", "2026-02-30", "2026-01-02.yml", ".5.yml", "0x", "12:30", "1_000.yml", "+", "1.2.3",
           "2026-01-02T10:00:00", "2026-1-2 25:00:00"]
NOT_STRINGS = ["1", "1.5", "1e3", "0x1F", "0o17", "0b101", "017", "08", "1_000", "+1", "1.", ".5", ".5e3",
               "99999999999999999999", "18446744073709551615", ".inf", ".Inf", ".INF", "+.inf", ".nan", ".NaN",
               "true", "True", "TRUE", "false", "False", "FALSE", "null", "Null", "NULL", "~",
               "2026-01-02", "2026-1-2", "2024-02-29", "2026-01-02T10:00:00Z", "2026-01-02t10:00:00.5+01:00",
               "2026-01-02 10:00:00", "2026-01-02 10:00:00.123456789"]


@pytest.mark.parametrize("value", STRINGS)
def test_r5_e_plain_scalars_yaml_reads_as_strings_are_accepted(value):
    """Old: every plain scalar starting with a digit (and YAML 1.1's
    yes/no/on/off/y/n) was refused."""
    assert binding.read_includes(f"include:\n  - {value}\n") == ("entries", [{"path": [value]}])
    assert binding.read_includes(f"include: [{value}]\n") == ("entries", [{"path": [value]}])


@pytest.mark.parametrize("value", NOT_STRINGS)
def test_r5_e_plain_scalars_yaml_reads_as_something_else_are_refused(value):
    how, reason = binding.read_includes(f"include:\n  - {value}\n")
    assert how == "refuse" and "isn't read as a string by YAML (quote it)" in reason, (how, reason)
    how, reason = binding.read_includes(f"include:\n  - path: {value}\n")
    assert how == "refuse" and "isn't read as a string" in reason


@pytest.mark.parametrize("value", STRINGS + NOT_STRINGS)
@pytest.mark.parametrize("quote", ["'", '"'])
def test_r5_e_quoted_forms_are_strings(value, quote):
    assert binding.read_includes(f"include:\n  - {quote}{value}{quote}\n") == ("entries", [{"path": [value]}])


def test_r5_e_the_port_quotes_upstream():
    source = Path(binding.__file__).read_text()
    assert "go.yaml.in/yaml/v4 v4.0.0" in source and "plain := strings.ReplaceAll(in, \"_\", \"\")" in source
