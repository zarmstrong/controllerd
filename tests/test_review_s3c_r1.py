"""Review round 1 of stage 3c (#12): the adopted target's closure.

2+3. The include reader refuses (can't verify) what it doesn't follow for
     certain instead of fingerprinting it, and reads an indented root
     mapping.
4.   Include paths, project_directory and env_file resolve as compose-go's
     loader does: against the main project's working directory in every
     top-level file, against the entry's project directory in included
     files; the effective project directory is recorded.
5.   An included project's implicit .env is recorded, present or not.
6.   COMPOSE_ENV_FILES / COMPOSE_DISABLE_ENV_FILE come from the environment
     controllerd hands compose, relative entries against the compose
     directory; the default .env of both of Compose's passes.
7.   Default discovery: the first default name, then the first override.
8.   Read-only Git reaches submodules.
9.   Read-only Git never lazy-fetches: GIT_NO_LAZY_FETCH=1, and a partial
     clone is an error before any query.

Fake-backed (FakeDocker, the CLI's own code) with real temporary git repos;
no real docker."""

from __future__ import annotations

import dataclasses
import os
import subprocess
from pathlib import Path

import pytest
from conftest import FakeDocker, git
from test_target_binding import SECRET, Target, cli_env, listing, run_cli  # noqa: F401 (fixture)

from controllerd import binding, engine, gitrepo, procs
from controllerd.gitrepo import Git
from controllerd.ops import Ops, TargetRefusal
from controllerd.store import Store

real = os.path.realpath


def facts(**env) -> dict:
    return {**FakeDocker({}).binding_facts(), "environment": dict(env)}


def write(path: Path, text: str = "services: {}\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def compose(pristine_settings):
    """The fixture's (unadopted) settings, with an empty compose directory."""
    Path(pristine_settings.compose_dir).mkdir()
    return pristine_settings


def with_files(s, *files):
    return dataclasses.replace(s, compose_files=[str(f) for f in files])


# -- 2+3: refusals instead of fingerprints; the root mapping -----------------------------------

REFUSED = [
    ("include: *inc\n", "an alias (*)"),
    ("x-inc: &inc\n  - a.yml\ninclude: *inc\n", "an alias (*)"),
    ("include:\n  - &a a.yml\n", "an anchor (&)"),
    ("include:\n  - *a\n", "an alias (*)"),
    ("include:\n  - !!str a.yml\n", "a tag (!)"),
    ("include: !reset []\n", "a tag (!)"),
    ("include:\n  - path: a.yml\n    <<: *x\n", "a merge key (<<)"),
    ("<<: *base\nservices: {}\n", "a merge key (<<)"),
    ("include:\n  - ${INCLUDE_PATH}\n", "interpolation ($)"),
    ("include:\n  - $DIR/a.yml\n", "interpolation ($)"),
    ("include: ['${X}.yml']\n", "interpolation ($)"),
    ("include:\n  - path: a.yml\n    env_file: $E\n", "interpolation ($)"),
    ("include:\n  - path: a.yml\n    project_directory: \"${P}\"\n", "interpolation ($)"),
    ("include:\n  - path: |\n      a.yml\n", "a block scalar (|)"),
    ("include:\n  - >\n    a.yml\n", "a block scalar (>)"),
    ("a: 1\n---\ninclude:\n  - a.yml\n", "several YAML documents"),
    ("---\n---\ninclude:\n  - a.yml\n", "several YAML documents"),
    ("include:\n  - a.yml\n...\n", "a document end marker"),
    ("--- !tag\ninclude:\n  - a.yml\n", "content on the --- line"),
    ("include:\n\t- a.yml\n", "a tab"),
    ("include:\n  -\ta.yml\n", "a tab"),
    ("include:\n  - path: a.yml\n    extends: x\n", "the key 'extends'"),
    ("include:\n  - path: a.yml\n    path: b.yml\n", "given twice"),
    ("include: a.yml\n", "only a list is read"),
    ("include: null\n", "only a list is read"),
    ("include: [a.yml, [b.yml]]\n", "a flow list ([...])"),
    ("include: [a.yml,\n  b.yml]\n", "continues on the next line"),
    ("include: [a.yml, ]\n", "an empty item"),
    ("include:\n  - {path: a.yml}\n", "a flow mapping"),
    ("include:\n  - - a.yml\n", "a nested list"),
    ("include:\n  - \"a\\x2eyml\"\n", "an escape sequence"),
    ("include:\n  - a.yml\n    b.yml\n", "continues on the next line"),
    ("include:\n  - 'a.yml\n    b.yml'\n", "continues on the next line"),
    ("include:\n  - path: a.yml\n    project_directory: [x, y]\n", "project_directory takes one path"),
    ("include:\n  - path:\n  - x\n", "path has no value"),
    ("include:\n  - 1.yml\n", "isn't read as a string"),
    ("include:\n  - null\n", "isn't read as a string"),
    ("include:\n  - ''\n", "an empty value"),
    ("include:\n  - env_file: e.env\n", "without a path"),
    ("include:\n  - a.yml\ninclude:\n  - b.yml\n", "a second top-level include"),
    ("- a\n- b\n", "isn't a block mapping"),
    ("{include: [a.yml]}\n", "a flow mapping"),
    ("? include\n: [a.yml]\n", "a complex key"),
    ("&root\ninclude: [a.yml]\n", "an anchor"),
    ("\"inc\\x6cude\": [a.yml]\n", "an escape sequence"),
    ("  include:\n    - a.yml\nservices: {}\n", "less indented than the file's first key"),
    ("x: a\u2028include:\n- b.yml\n", "a line separator (U+2028)"),
    ("include:\r  - a.yml\r", "a carriage return"),
]


@pytest.mark.parametrize("text, construct", REFUSED)
def test_r1_2_the_reader_refuses_what_it_doesnt_follow(text, construct):
    """Old: these were fingerprinted (or misread); now a refusal naming the
    line and the construct."""
    how, reason = binding.read_includes(text)
    assert how == "refuse", (how, reason)
    assert construct in reason and reason.startswith("line ")


@pytest.mark.parametrize("text, entries", [
    ("include: [a.yml, \"b c.yml\", 'it''s.yml']\n",
     [{"path": ["a.yml"]}, {"path": ["b c.yml"]}, {"path": ["it's.yml"]}]),
    ("include: []\n", []),
    ("include:\n  - path: [a.yml, 'b.yml']   # both\n    env_file: [x.env]\n",
     [{"path": ["a.yml", "b.yml"], "env_file": ["x.env"]}]),
    ("include:\n  - a 'b #c'\n", [{"path": ["a 'b"]}]),  # a plain scalar, then a comment
    ("include:\n  - a#b.yml\n  - c:d.yml\n  - ~/x.yml\n", [{"path": ["a#b.yml"]}, {"path": ["c:d.yml"]},
                                                           {"path": ["~/x.yml"]}]),
    ("x: [a,\n  b]\ninclude:\n  - a.yml\n", [{"path": ["a.yml"]}]),  # nested lines aren't looked at
    ("services:\n  a:\n    command: |\n      include:\n      - no.yml\ninclude:\n  - a.yml\n", [{"path": ["a.yml"]}]),
    ("'include' :\n  - a.yml\n", [{"path": ["a.yml"]}]),
])
def test_r1_2_what_the_reader_reads(text, entries):
    assert binding.read_includes(text) == ("entries", entries)


def test_r1_2_a_flow_include_is_followed_into_the_file_it_selects(tmp_path):
    """Old: `include: [sub/compose.yaml]` was fingerprinted and traversal
    stopped there, so sub/compose.yaml's own includes weren't bound."""
    top = write(tmp_path / "top.yml", "include: [sub/compose.yaml]\nservices: {}\n")
    sub = write(tmp_path / "sub" / "compose.yaml", "include:\n  - inner.yml\n")
    write(tmp_path / "sub" / "inner.yml")
    found = binding.include_closure([str(top)])
    assert sorted(found) == sorted([real(top), real(sub), real(tmp_path / "sub" / "inner.yml")])
    assert found[real(sub)]["include"][0]["path"] == [{"path": real(tmp_path / "sub" / "inner.yml"), "kind": "file"}]
    sub.write_text("include:\n  - other.yml\n")
    assert binding.include_closure([str(top)]) != found


ALIASED = "x-inc: &inc\n  - a.yml\ninclude: *inc\nservices: {}\n"


def test_r1_2_a_refusal_names_the_file_and_adopt_show_prints_no_digest(cli_env, monkeypatch, capsys):
    """Old: an aliased include list was fingerprinted, adopt --show printed a
    digest and --confirm bound it."""
    Target(monkeypatch)
    top = Path(os.environ["CONTROLLERD_COMPOSE_DIR"]) / "docker-compose.yml"
    top.write_text(ALIASED)
    run_cli(capsys, "status", "--no-fetch")  # the preflight's own writes first
    before = listing(cli_env)
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "Digest:" not in out and "--confirm" not in out
    assert str(top) in err and "an alias (*)" in err and "can't be verified" in err and "block style" in err
    code, out, err = run_cli(capsys, "adopt", "--confirm", "0" * 64)
    assert code == 1 and "an alias (*)" in err
    assert listing(cli_env) == before and not (cli_env / binding.BINDING).exists()


def test_r1_2_a_refusal_makes_checks_and_actions_unverified(settings, checkout):
    """Old: the same file was fingerprinted, so a bound target read as
    mismatched (or, unchanged, matched) rather than unverifiable."""
    top = Path(settings.compose_dir) / "docker-compose.yml"
    top.write_text("include:\n  - ${INCLUDE_PATH}\nservices: {}\n")
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal, match="can't be verified") as exc:
        ops.build(ops.find(str(checkout)))
    assert "interpolation ($)" in str(exc.value) and str(top) in str(exc.value)
    snap = ops.check(fetch=True)
    assert ops.binding_verdict.state == binding.UNVERIFIED and snap["fetched"] is False


def test_r1_3_an_indented_root_mapping_is_read_and_its_include_change_detected(compose):
    """Old: every indented line was skipped, so an indented root's include
    section read as none, and a change from a.yml to b.yml went unseen."""
    top = Path(compose.compose_dir) / "docker-compose.yml"
    for name in ("a.yml", "b.yml"):
        write(Path(compose.compose_dir) / name)
    top.write_text("# a comment\n---\n  include:\n    - a.yml\n  services: {}\n")
    before = binding.compute_inputs(compose, facts())
    entries = before["closure"]["includes"][real(top)]["include"]
    assert [e["path"] for e in entries] == [[{"path": real(Path(compose.compose_dir) / "a.yml"), "kind": "file"}]]
    top.write_text("# a comment\n---\n  include:\n    - b.yml\n  services: {}\n")
    after = binding.compute_inputs(compose, facts())
    assert after != before
    assert any("include section" in d for d in binding.differences(after, before))


@pytest.mark.parametrize("text", ["  include:\n    - a.yml\nservices: {}\n", "  - a\n  - b\n", "  x\n"])
def test_r1_3_an_indented_root_must_start_with_a_key_and_stay_indented(text):
    assert binding.read_includes(text)[0] == "refuse"


# -- 4: resolution against the project directories -----------------------------------------

def test_r1_4_every_top_level_file_resolves_against_the_main_working_directory(compose, tmp_path):
    """Old: a second -f file's includes resolved against its own directory."""
    stack, other = tmp_path / "stack", tmp_path / "other"
    a = write(stack / "a.yml")
    b = write(other / "b.yml", "include:\n  - x.yml\n  - path: y.yml\n    project_directory: p\n"
                               "    env_file: e.env\n")
    for d in (stack, other):
        write(d / "x.yml")
        write(d / "y.yml")
        write(d / "e.env", f"K={SECRET}\n")
        (d / "p").mkdir()
    inputs = binding.compute_inputs(with_files(compose, a, b), facts())
    first, second = inputs["closure"]["includes"][real(b)]["include"]
    assert first["path"] == [{"path": real(stack / "x.yml"), "kind": "file"}]
    assert second["path"] == [{"path": real(stack / "y.yml"), "kind": "file"}]
    assert second["project_directory"] == {"path": real(stack / "p"), "kind": "dir"}
    assert second["env_file"] == [{"path": real(stack / "e.env"), "kind": "file"}]
    assert inputs["closure"]["includes"][real(b)]["project_directory"] == real(stack)
    assert SECRET not in str(inputs)


def test_r1_4_nested_includes_resolve_against_the_entry_project_directory(tmp_path):
    """Old: an included file's includes resolved against its own directory,
    whatever the entry's project_directory."""
    top = write(tmp_path / "top.yml", "include:\n  - path: sub/a.yml\n    project_directory: proj\n")
    write(tmp_path / "sub" / "a.yml", "include:\n  - n.yml\n  - path: m.yml\n    env_file: m.env\n"
                                      "    project_directory: deeper\n")
    proj = tmp_path / "proj"
    write(proj / "n.yml", "include:\n  - leaf.yml\n")
    write(proj / "leaf.yml")
    write(proj / "m.yml")
    write(proj / "m.env")
    (proj / "deeper").mkdir()
    for decoy in ("n.yml", "m.yml", "m.env"):
        write(tmp_path / "sub" / decoy)
    found = binding.include_closure([str(top)])
    assert real(tmp_path / "sub" / "n.yml") not in found and real(proj / "n.yml") in found
    a = found[real(tmp_path / "sub" / "a.yml")]
    assert a.get("project_directory") == real(proj)
    n, m = a["include"]
    assert n["path"] == [{"path": real(proj / "n.yml"), "kind": "file"}]
    assert n.get("project_directory") == {"path": real(proj), "kind": "dir"}  # the directory of its first path
    assert m["path"] == [{"path": real(proj / "m.yml"), "kind": "file"}]
    assert m.get("project_directory") == {"path": real(proj / "deeper"), "kind": "dir"}
    assert m.get("env_file") == [{"path": real(proj / "m.env"), "kind": "file"}]
    assert found[real(proj / "n.yml")]["include"][0]["path"] == [{"path": real(proj / "leaf.yml"), "kind": "file"}]


def test_r1_4_the_effective_project_directory_is_recorded_and_a_change_is_a_selection_change(compose):
    """Old: only a declared project_directory was recorded ([] otherwise)."""
    c = Path(compose.compose_dir)
    top = write(c / "docker-compose.yml", "include:\n  - sub/a.yml\n")
    write(c / "sub" / "a.yml")
    (c / "other").mkdir()
    before = binding.compute_inputs(compose, facts())
    entry = before["closure"]["includes"][real(top)]["include"][0]
    assert entry["project_directory"] == {"path": real(c / "sub"), "kind": "dir"}
    top.write_text("include:\n  - path: sub/a.yml\n    project_directory: other\n")
    after = binding.compute_inputs(compose, facts())
    assert after["closure"]["includes"][real(top)]["include"][0]["project_directory"] == {
        "path": real(c / "other"), "kind": "dir"}
    assert any("include section" in d for d in binding.differences(after, before))


# -- 5: an included project's implicit .env ------------------------------------------------------

def test_r1_5_an_included_projects_default_env_file_is_recorded_present_or_not(compose):
    """Old: an entry without env_file recorded no env file, so creating its
    project directory's .env (which Compose then reads) changed nothing."""
    c = Path(compose.compose_dir)
    top = write(c / "docker-compose.yml", "include:\n  - sub/a.yml\n")
    write(c / "sub" / "a.yml")
    before = binding.compute_inputs(compose, facts())
    entry = before["closure"]["includes"][real(top)]["include"][0]
    assert entry["env_file"] == [{"path": real(c / "sub" / ".env"), "kind": "missing", "implicit": True}]
    write(c / "sub" / ".env", f"K={SECRET}\n")
    created = binding.compute_inputs(compose, facts())
    assert created != before and any("include section" in d for d in binding.differences(created, before))
    assert SECRET not in str(created)
    (c / "sub" / ".env").unlink()
    assert binding.compute_inputs(compose, facts()) == before
    (c / "sub" / ".env").mkdir()  # a directory isn't read: recorded as such
    assert binding.compute_inputs(compose, facts())["closure"]["includes"][real(top)]["include"][0]["env_file"] == [
        {"path": real(c / "sub" / ".env"), "kind": "dir", "implicit": True}]


def test_r1_5_dev_null_is_skipped_and_relative_env_files_resolve_against_the_declaring_project(compose):
    """Old: /dev/null was recorded as an env file."""
    c = Path(compose.compose_dir)
    top = write(c / "docker-compose.yml", "include:\n  - path: sub/a.yml\n    env_file:\n      - /dev/null\n"
                                          "      - e.env\n")
    write(c / "sub" / "a.yml")
    write(c / "e.env")
    write(c / "sub" / "e.env")  # not this one: the declaring project's directory is c
    entry = binding.compute_inputs(compose, facts())["closure"]["includes"][real(top)]["include"][0]
    assert entry["env_file"] == [{"path": real(c / "e.env"), "kind": "file"}]


@pytest.mark.parametrize("make", ["missing", "dir"])
def test_r1_5_an_env_file_compose_fails_on_cant_be_verified(compose, make):
    """Old: a missing (or directory) env_file was recorded; Compose fails on it."""
    c = Path(compose.compose_dir)
    write(c / "docker-compose.yml", "include:\n  - path: sub/a.yml\n    env_file: e.env\n")
    write(c / "sub" / "a.yml")
    if make == "dir":
        (c / "e.env").mkdir()
    with pytest.raises(binding.BindingError, match="Compose fails on it"):
        binding.compute_inputs(compose, facts())


# -- 6: the main project's env files -------------------------------------------------------

@pytest.mark.parametrize("given, expected", [
    ("~", "/home/u"), ("~/a.env", "/home/u/a.env"), ("~//a.env", "/home/u/a.env"),
    ("~user/a.env", "~user/a.env"), ("~a.env", "~a.env"), ("a/~/b", "a/~/b"),
])
def test_r1_6_expand_user_only_expands_the_callers_home(given, expected):
    # compose-go v2.17.0 paths/home.go isHomePath: "~" alone or "~/..." only;
    # "~user/x" and "~name" are left as written (the first port expanded them).
    assert binding._expand_user(given, "/home/u") == expected


def test_r1_6_compose_env_files_come_from_the_handed_environment_and_the_compose_dir(compose, tmp_path, monkeypatch):
    """Old: COMPOSE_ENV_FILES came from `config --environment` (which a .env
    completes) and resolved against the first file's directory, with no ~."""
    c = Path(compose.compose_dir)
    a = write(tmp_path / "stack" / "a.yml")
    write(tmp_path / "stack" / "one.env")  # a decoy: not the first file's directory
    write(c / "one.env")
    home = tmp_path / "home"
    write(home / "h.env")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COMPOSE_ENV_FILES", ",one.env,,~/h.env,")
    inputs = binding.compute_inputs(with_files(compose, a), facts(COMPOSE_ENV_FILES="reported.env"))
    assert inputs["closure"]["env_files"] == [{"path": real(c / "one.env"), "kind": "file"},
                                              {"path": real(home / "h.env"), "kind": "file"}]
    assert inputs["file_selection"]["controls"] == {"COMPOSE_ENV_FILES": ",one.env,,~/h.env,"}
    monkeypatch.setenv("COMPOSE_ENV_FILES", "missing.env")
    with pytest.raises(binding.BindingError, match="Compose fails on it"):
        binding.compute_inputs(with_files(compose, a), facts())


def test_r1_6_compose_env_files_reported_by_compose_only_are_not_used(compose):
    """Old: a COMPOSE_ENV_FILES only `config --environment` reported (from a
    .env file: compose reads the flag's default from its process
    environment) replaced the default .env. Since review round 4 such a
    control can't be verified at all (it is never used either way)."""
    c = Path(compose.compose_dir)
    write(c / "docker-compose.yml")
    write(c / "x.env")
    with pytest.raises(binding.BindingError, match="COMPOSE_ENV_FILES comes from an env file"):
        binding.compute_inputs(compose, facts(COMPOSE_ENV_FILES="x.env"))


def test_r1_6_the_default_env_files_of_both_passes(compose, tmp_path, monkeypatch):
    """Old: only the first file's directory's .env; Compose also reads the
    compose directory's (its first WithEnvFiles pass, before COMPOSE_FILE
    is applied)."""
    c = Path(compose.compose_dir)
    write(c / "other" / "x.yml")
    monkeypatch.setenv("COMPOSE_FILE", "other/x.yml")  # handed to Compose (review round 4)
    inputs = binding.compute_inputs(compose, facts(COMPOSE_FILE="other/x.yml"))
    assert inputs["file_selection"]["files"] == [{"path": real(c / "other" / "x.yml"), "kind": "file"}]
    assert [e["path"] for e in inputs["closure"]["env_files"]] == [real(c / ".env"), real(c / "other" / ".env")]
    # With CONTROLLERD_COMPOSE_FILES: the first file's directory only.
    a = write(tmp_path / "stack" / "a.yml")
    inputs = binding.compute_inputs(with_files(compose, a), facts())
    assert inputs["closure"]["env_files"] == [{"path": real(tmp_path / "stack" / ".env"), "kind": "missing",
                                               "default": True}]


@pytest.mark.parametrize("value, outcome", [("TRUE", "none"), ("t", "none"), ("1", "none"), ("0", "default"),
                                            ("False", "default"), ("yes", "error"), (" 1", "error"), ("", "error")])
def test_r1_6_compose_disable_env_file_is_read_as_go_parses_it(compose, monkeypatch, value, outcome):
    """Old: read from `config --environment`, stripped, anything but a true
    value counted as false (Compose fails on it)."""
    write(Path(compose.compose_dir) / "docker-compose.yml")
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", value)  # the process environment only
    if outcome == "error":
        with pytest.raises(binding.BindingError, match="strconv.ParseBool"):
            binding.compute_inputs(compose, facts())
        return
    env_files = binding.compute_inputs(compose, facts())["closure"]["env_files"]
    assert (env_files == []) == (outcome == "none") and (len(env_files) == 1) == (outcome == "default")


def test_r1_6_compose_disable_env_file_from_an_env_file_cant_be_verified(compose):
    """Old: COMPOSE_DISABLE_ENV_FILE=1 reported by `config --environment`
    (from the .env itself) was taken as disabling the .env."""
    write(Path(compose.compose_dir) / "docker-compose.yml")
    with pytest.raises(binding.BindingError, match="COMPOSE_DISABLE_ENV_FILE comes from an env file"):
        binding.compute_inputs(compose, facts(COMPOSE_DISABLE_ENV_FILE="1"))


# -- 7: default discovery ------------------------------------------------------------------

@pytest.mark.parametrize("names, selected", [
    (["compose.yaml", "docker-compose.yml"], ["compose.yaml"]),
    (["docker-compose.yaml", "compose.yml"], ["compose.yml"]),
    (["docker-compose.yml", "docker-compose.override.yaml", "compose.override.yml"],
     ["docker-compose.yml", "compose.override.yml"]),
    (["compose.yml", "docker-compose.override.yml", "docker-compose.override.yaml"],
     ["compose.yml", "docker-compose.override.yml"]),
])
def test_r1_7_default_discovery_selects_the_first_name_and_the_first_override(compose, names, selected):
    """Old: every default-named file present was selected."""
    c = Path(compose.compose_dir)
    for n in names:
        write(c / n)
    inputs = binding.compute_inputs(compose, facts())
    assert [e["path"] for e in inputs["file_selection"]["files"]] == [real(c / n) for n in selected]


def test_r1_7_an_override_file_without_a_primary_isnt_selected(compose):
    """Old: compose.override.yml alone was bound; Compose would search the
    parent directories for a primary file instead."""
    write(Path(compose.compose_dir) / "compose.override.yml")
    with pytest.raises(binding.BindingError, match="CONTROLLERD_COMPOSE_FILES"):
        binding.compute_inputs(compose, facts())


def test_r1_7_compose_file_entries_resolve_against_the_compose_dir_and_must_exist(compose, monkeypatch):
    """Old: a missing COMPOSE_FILE entry was recorded (Compose refuses it)."""
    c = Path(compose.compose_dir)
    write(c / "a.yml")
    write(c / "sub" / "b.yml")
    monkeypatch.setenv("COMPOSE_FILE", "a.yml" + os.pathsep + "sub/b.yml")  # handed to Compose (review round 4)
    inputs = binding.compute_inputs(compose, facts(COMPOSE_FILE="a.yml" + os.pathsep + "sub/b.yml"))
    assert [e["path"] for e in inputs["file_selection"]["files"]] == [real(c / "a.yml"), real(c / "sub" / "b.yml")]
    monkeypatch.setenv("COMPOSE_FILE", "a.yml" + os.pathsep + "missing.yml")
    with pytest.raises(binding.BindingError, match="Compose refuses it"):
        binding.compute_inputs(compose, facts(COMPOSE_FILE="a.yml" + os.pathsep + "missing.yml"))


# -- 8, 9: read-only Git -------------------------------------------------------------------------

def run(*args, cwd=None):
    subprocess.run(list(args), check=True, capture_output=True, cwd=cwd)


def _unadopted_check(s, repo: Path):
    """A check of repo (its app/ the context of service app) while the
    target isn't adopted: read-only."""
    Path(s.compose_dir).mkdir(exist_ok=True)
    write(Path(s.compose_dir) / "docker-compose.yml")
    docker = FakeDocker({"app": {"context": str(repo / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    snap = ops.check(fetch=True)
    assert ops.binding_verdict.state == binding.NOT_ADOPTED and snap["fetched"] is False
    return snap


def test_r1_8_a_read_only_check_leaves_an_initialized_submodule_untouched(pristine_settings, upstream, tmp_path,
                                                                          monkeypatch):
    """Old: tree_fingerprint (and the other helpers) built the submodule's
    Git without read_only, so its `git diff` ran with optional locks and
    rewrote the submodule's index after a touch (and `git diff` rewrites
    an index even with optional locks off: diff.autoRefreshIndex)."""
    repo = _with_submodule(upstream, tmp_path)
    sub_git = repo / ".git" / "modules" / "app" / "mod"
    assert (sub_git / "index").is_file()
    later = (repo / "app" / "mod" / "f.txt").stat().st_mtime + 100
    os.utime(repo / "app" / "mod" / "f.txt", (later, later))  # touched, same content
    os.utime(repo / "app" / "Dockerfile", (later, later))  # (the parent's own index too)
    seen = []
    real_fp = Git.tree_fingerprint

    def spy(self, *a, **kw):
        seen.append((self.path, self.read_only))
        return real_fp(self, *a, **kw)

    monkeypatch.setattr(Git, "tree_fingerprint", spy)
    before = listing(repo / ".git")
    snap = _unadopted_check(pristine_settings, repo)
    assert snap["repos"][0]["path"] == str(repo)
    assert (str(repo / "app" / "mod"), True) in seen  # the submodule was read, read-only
    assert [p for p, ro in seen if not ro] == []
    assert listing(repo / ".git") == before  # the submodule's git dir (index included) untouched


def test_r1_8_read_only_git_diff_doesnt_refresh_the_index(upstream, tmp_path, monkeypatch):
    """`git diff` writes a refreshed index whatever GIT_OPTIONAL_LOCKS says
    (refresh_index_quietly); read-only git turns diff.autoRefreshIndex off.
    Review round 2 (s3c): inherited process config is no longer kept after
    it (GIT_CONFIG_PARAMETERS would override it): read-only git refuses
    while any is set (test_review_s3c_r2.py), so this runs without."""
    repo = upstream.clone(tmp_path / "checkout")
    later = (repo / "app" / "Dockerfile").stat().st_mtime + 100
    os.utime(repo / "app" / "Dockerfile", (later, later))  # touched, same content
    before = listing(repo / ".git")
    assert Git(str(repo), read_only=True).tree_fingerprint(["app"]) == ""
    assert listing(repo / ".git") == before
    env = gitrepo.read_only_env()
    assert (env.get("GIT_CONFIG_KEY_0"), env.get("GIT_CONFIG_VALUE_0")) == ("diff.autoRefreshIndex", "false")
    # Normal mode is unchanged: it may refresh the index, as before.
    Git(str(repo)).tree_fingerprint(["app"])


def _with_submodule(upstream, tmp_path) -> Path:
    """A checkout whose app/ holds an initialized submodule app/mod."""
    src = tmp_path / "subsrc"
    run("git", "init", "-q", "-b", "main", str(src))
    write(src / "f.txt", "same\n")
    git(src, "add", "f.txt")
    git(src, "commit", "-q", "-m", "sub")
    git(upstream.seed, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src), "app/mod")
    git(upstream.seed, "commit", "-q", "-m", "add the submodule")
    git(upstream.seed, "push", "-q", "origin", "main")
    repo = upstream.clone(tmp_path / "checkout")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init")
    return repo


def test_r1_8_every_helper_reads_submodules_read_only_with_the_same_token(upstream, tmp_path, monkeypatch):
    """Old: newest_input_time, local_change_time, mode_fingerprint,
    tree_fingerprint and raw_changed_after built the submodule's Git
    without read_only."""
    repo = _with_submodule(upstream, tmp_path)
    write(repo / "app" / "mod" / "f.txt", "edited\n")  # a changed submodule (local_change_time looks inside)
    made = []
    init = Git.__init__

    def spy(self, path, *a, **kw):
        init(self, path, *a, **kw)
        made.append(self)

    monkeypatch.setattr(Git, "__init__", spy)
    token = procs.CancelToken()
    g = Git(str(repo), timeout=7, cancel=token, read_only=True)
    for call in (lambda: g.newest_input_time(["app"]), lambda: g.local_change_time(["app"]),
                 lambda: g.mode_fingerprint(["app"]), lambda: g.tree_fingerprint(["app"]),
                 lambda: g.raw_changed_after(["app"], 0)):
        made.clear()
        call()
        subs = [s for s in made if s.path == str(repo / "app" / "mod")]
        assert subs, "the submodule wasn't read"
        assert [(s.read_only, s.cancel, s.timeout) for s in subs] == [(True, token, 7)] * len(subs)


def test_r1_9_read_only_git_disables_lazy_fetches():
    """Old: only GIT_OPTIONAL_LOCKS=0."""
    assert gitrepo.read_only_env().get("GIT_NO_LAZY_FETCH") == "1"
    assert Git("/x", read_only=True)._env.get("GIT_NO_LAZY_FETCH") == "1"


def test_r1_9_a_partial_clone_is_an_error_and_its_objects_are_untouched(pristine_settings, tmp_path):
    """Old: the read-only check ran its queries on a partial clone, and
    `git diff HEAD` lazily fetched the missing blobs into .git/objects."""
    bare, seed = tmp_path / "pc" / "origin.git", tmp_path / "pc" / "seed"
    run("git", "init", "-q", "--bare", "-b", "main", str(bare))
    git(bare, "config", "uploadpack.allowFilter", "true")
    run("git", "clone", "-q", str(bare), str(seed))
    git(seed, "checkout", "-q", "-b", "main")
    write(seed / "app" / "Dockerfile", "FROM scratch\n")
    write(seed / "app" / "x.txt", "one\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "init")
    git(seed, "push", "-q", "origin", "main")
    repo = tmp_path / "partial"
    run("git", "clone", "-q", "--filter=blob:none", "--no-checkout", "file://" + str(bare), str(repo))
    git(repo, "read-tree", "HEAD")  # the index from the tree: no blob is fetched
    write(repo / "app" / "Dockerfile", "FROM scratch AS edited\n")  # its HEAD blob is missing locally
    write(repo / "app" / "x.txt", "edited\n")
    assert list((repo / ".git" / "objects" / "pack").glob("*.promisor"))
    before = listing(repo / ".git")
    snap = _unadopted_check(pristine_settings, repo)
    entry = snap["repos"][0]
    assert entry["state"] == engine.ERROR and gitrepo.PARTIAL_CLONE in entry["error"]
    assert listing(repo / ".git") == before  # nothing fetched into .git/objects, nothing else written
