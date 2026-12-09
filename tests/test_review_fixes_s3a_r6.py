"""Stage 3a of issue #12, review round 6, each test failing on the code
under review (d8060da) by its behaviour:

1. a cancel or interrupt in the last git checks of a build (git.rev,
   git.changes), after the incomplete markers are written and before any
   compose process starts, puts the previous build records back;
2. compose's env files are read the way compose reads them (compose-go's
   dotenv parser and variable substitution, ported in composedotenv):
   escapes in double quotes (\\0163 is "s"), inline comments, export,
   multi-line values, ${VAR:-x} against earlier keys and the lookup
   environment, and errors that make compose fail (the check then can't
   verify the target);
3. a check or status fetch that failed isn't reported as a fetch. (Round 7
   changed this: a fetch that failed may still have moved some refs, so it
   is named as tried, with its failure, and counts as a step: see the tests
   of part 3 and test_review_fixes_s3a_r7.py.)

Fake-backed only (FakeDocker, temporary git repos; composeenv reads env
files from the pytest temp directory)."""

from __future__ import annotations

import dataclasses
import types

import pytest
from conftest import git
from test_review_fixes_s3a_r5 import LateRefusal

from controllerd import cli, composeenv, engine
from controllerd import ops as ops_module
from controllerd.gitrepo import Git
from controllerd.ops import Ops, TargetRefusal
from controllerd.procs import Cancelled
from controllerd.store import Store

INCOMPLETE = "build-incomplete"


# -- 1. a cancel in the last git checks restores the build records ------------------------

@pytest.mark.parametrize("exc_type", [Cancelled, KeyboardInterrupt])
@pytest.mark.parametrize("where", ["rev", "changes"])
def test_a_cancel_after_the_markers_in_the_last_git_checks_restores_the_records(
        where, exc_type, settings, checkout, docker_for, monkeypatch):
    docker = docker_for()
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    repo = ops.find("checkout")
    head = git(checkout, "rev-parse", "HEAD")
    store.record_build("app", repo.path, head, tree="", image="sha256:app_c", config="c", modes="m")
    before = store.built()
    real = getattr(Git, where)
    fired = []

    def interrupted(self, *a, **kw):
        if (store.built().get("app") or {}).get("tree") == INCOMPLETE:
            fired.append(where)  # the markers are written: cancelled here
            raise exc_type()
        return real(self, *a, **kw)

    monkeypatch.setattr(Git, where, interrupted)
    with pytest.raises(exc_type):
        ops.build(repo, ["app"], require_clean=True, expect_head=head)
    assert fired == [where]
    assert docker.builds == [] and docker.no_cache_builds == []  # compose never ran
    assert store.built() == before  # the valid record is back, not "build incomplete"


# -- 2. compose's env files, parsed as compose parses them ------------------------------------

def _read(tmp_path, files, environ=None):
    """composeenv's GetEnvFromFile over files (contents, in order)."""
    paths = []
    for i, text in enumerate(files):
        p = tmp_path / f"e{i}.env"
        p.write_text(text)
        paths.append(str(p))
    return composeenv._read_env_files(paths, dict(environ or {}))


# (env file(s), lookup environment, expected values or EnvUnreadable), from
# compose-go's dotenv/parser.go, godotenv.go, env.go and template/template.go.
CASES = [
    # single quotes: literal, \' is a quote, no expansion, no escapes
    (["A='x $B ${B} \\n'\n"], {"B": "b"}, {"A": "x $B ${B} \\n"}),
    (["A='it\\'s'\n"], {}, {"A": "it's"}),
    # double quotes: \n \t \\ \" \$ and \0-octal; \0 then up to 3 digits,
    # rewritten to \ddd (UnquoteChar): \0163 is "s"; one it refuses stays as
    # rewritten (\01 -> \1, \0 -> \); \163 isn't an escape compose knows
    (['A="x\\ny\\tz"\n'], {}, {"A": "x\ny\tz"}),
    (['A="q\\"q \\\\ \\$B $B"\n'], {"B": "b"}, {"A": 'q"q \\ $B b'}),
    (['A="\\0163\\0101"\n'], {}, {"A": "sA"}),
    (['A="\\01|\\0|\\0400|\\163|\\c"\n'], {}, {"A": "\\1|\\|\\400|\\163|\\c"}),
    (['A="\\a\\b\\f\\r\\v"\n'], {}, {"A": "\a\b\f\r\v"}),
    # unquoted: " #" starts a comment ("#" alone doesn't), trailing space trimmed
    (["A=x # c\nB=y#z\nC=w   \n# D=1\n"], {}, {"A": "x", "B": "y#z", "C": "w"}),
    # after a closing quote, the rest of the line is a comment
    (['A="v" # c\nB=2\n'], {}, {"A": "v", "B": "2"}),
    # export prefix; "KEY: value" (yaml style)
    (["export A=1\nexport\tB=2\nC: 3\n"], {}, {"A": "1", "B": "2", "C": "3"}),
    # multi-line quoted values
    (['A="l1\nl2"\nB=\'m1\nm2\'\n'], {}, {"A": "l1\nl2", "B": "m1\nm2"}),
    # ${VAR:-x} and friends against earlier keys (this file, earlier files)
    # and the lookup environment, which wins over what was read
    (["A=1\nB=${A:-x}\nC=${NOPE:-d}\nD=${E-u}\nF=${A:+alt}\nG=${NOPE+no}\n"], {},
     {"A": "1", "B": "1", "C": "d", "D": "u", "F": "alt", "G": ""}),
    (["A=file\n", "B=${A}/${HOME_X:-h}\n"], {"HOME_X": "env"}, {"A": "file", "B": "file/env"}),
    (["A=file\nB=$A\n"], {"A": "env"}, {"A": "file", "B": "env"}),
    (["E=\nA=${E:-d}\nB=${E-d}\n"], {}, {"E": "", "A": "d", "B": ""}),
    (["A=${X:-${Y:-n}}\nB=$${X}\n"], {"Y": "y"}, {"A": "y", "B": "${X}"}),
    # a name alone takes the lookup's value (or nothing)
    (["A\nB\n"], {"A": "a"}, {"A": "a"}),
    # a later file wins; a UTF-8 BOM is dropped
    (["\ufeffA=1\n", "A=2\n"], {}, {"A": "2"}),
    # errors: compose fails, so the check can't verify
    (["A=${B:?boom}\n"], {}, composeenv.EnvUnreadable),
    (["A=${B?boom}\n"], {}, composeenv.EnvUnreadable),
    (["A='x\n"], {}, composeenv.EnvUnreadable),
    (["A B=1\n"], {}, composeenv.EnvUnreadable),
    (["A$=1\n"], {}, composeenv.EnvUnreadable),
    (["=1\n"], {}, composeenv.EnvUnreadable),
    (["A=${\n"], {}, composeenv.EnvUnreadable),
]


def test_compose_env_files_are_parsed_as_compose_parses_them(tmp_path):
    wrong = []
    for n, (files, environ, expected) in enumerate(CASES):
        case_dir = tmp_path / f"case{n}"
        case_dir.mkdir()
        try:
            got = _read(case_dir, files, environ)
        except composeenv.EnvUnreadable as exc:
            got = composeenv.EnvUnreadable
            assert "boom" not in str(exc)  # never a value or the file's text
        if got != expected:
            wrong.append((files, environ, expected, got))
    assert wrong == []


def test_compose_file_with_an_octal_escape_selects_its_directory(tmp_path):
    compose = tmp_path / "compose"
    compose.mkdir()
    (compose / ".env").write_text('COMPOSE_FILE="/srv/\\0163tack/compose.yaml"\n')
    assert composeenv.compose_file_dir(str(compose), {}) == "/srv/stack"
    # \163 is no escape compose knows: the backslash stays
    (compose / ".env").write_text('COMPOSE_FILE="/srv/\\163tack/compose.yaml"\n')
    assert composeenv.compose_file_dir(str(compose), {}) == "/srv/\\163tack"


def test_an_env_file_compose_cant_parse_refuses_the_check(tmp_path):
    compose = tmp_path / "compose"
    compose.mkdir()
    (compose / ".env").write_text("COMPOSE_FILE=/srv/stack/compose.yaml\nSECRET=${NEEDED:?hunter2}\n")
    with pytest.raises(composeenv.EnvUnreadable) as exc:
        composeenv.compose_file_dir(str(compose), {})
    assert "hunter2" not in str(exc.value)


# -- 3. a failed fetch isn't reported as a successful one ------------------------------------

def _break_origin(checkout, tmp_path):
    git(checkout, "remote", "set-url", "origin", str(tmp_path / "no-such-origin.git"))


def test_cli_pull_after_a_check_whose_fetch_failed_names_it_as_failed(settings, checkout, tmp_path,
                                                                     monkeypatch):
    s = dataclasses.replace(settings, check_images=True)
    _break_origin(checkout, tmp_path)
    docker = LateRefusal(checkout, 2)  # the stack check passes, pull_images' refuses
    row = {"ref": "mariadb:10.11", "services": ["a"], "label": "Update available", "state": "image-update",
           "path": "image:mariadb:10.11", "error": "", "remote": {}, "changelog": {}}
    monkeypatch.setattr(engine, "check_images", lambda *a, **k: ([dict(row)], ""))
    monkeypatch.setattr(ops_module.Docker, "from_settings", lambda *_a, **_k: docker)
    refreshed = []
    real = Ops.refresh_images
    monkeypatch.setattr(Ops, "refresh_images", lambda self: (refreshed.append(True), real(self))[1])
    args = types.SimpleNamespace(wait_lock=0, image="mariadb:10.11", changelog=False, yes=True)
    with pytest.raises(TargetRefusal) as exc:
        cli.cmd_pull(s, Store(s.data_dir), args)
    msg = str(exc.value)
    snap = Store(s.data_dir).snapshot()
    assert snap is not None and snap["repos"][0]["error"].startswith("fetch failed")
    # Round 7: the failed fetch is named as tried (it may have moved some
    # refs), never as "fetched".
    assert "fetched origin" not in msg
    assert (f"Steps taken before this refusal: tried to fetch origin for {checkout} (it failed; some "
            "remote-tracking refs may have moved); recorded assumed builds for app, web; saved the status "
            "snapshot; no checkout moved; nothing was pulled, built or recreated") in msg
    assert exc.value.changed is True and refreshed == [True]  # the snapshot was written


def test_a_failed_status_fetch_alone_is_named_as_tried(settings, checkout, docker_for, tmp_path):
    # Round 7 reversed this test's expectation (it was "changes nothing"):
    # git fetch isn't atomic, so a failed fetch is a step that may have
    # changed something.
    _break_origin(checkout, tmp_path)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker_for())
    st = ops.status(ops.find("checkout"), fetch=True)
    assert st.error.startswith("fetch failed")
    refusal = ops._refusal("refused")
    assert refusal.changed is True and "nothing was changed" not in str(refusal)
    assert str(refusal) == (f"refused. Steps taken before this refusal: tried to fetch origin for {checkout} "
                            "(it failed; some remote-tracking refs may have moved); no checkout moved; "
                            "nothing was pulled, built or recreated")
