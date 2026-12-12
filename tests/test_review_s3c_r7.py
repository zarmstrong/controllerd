"""Stage 3c of issue #12, review round 7.

A. adoption never writes a binding controllerd can't read back: the include
   closure records at most 1000 include entries in all (past that the
   target can't be verified, naming the limit and the file), and a binding
   whose own part is over half of what is read back (store.READ_LIMIT) is
   refused before anything is written, so a binding and the one before it
   (its prior) always fit.
B. a refusal describes what this repo's Compose steps really did, `up` and
   the self-update hand-off included: after `up --build` started the
   repo's ordinary services and the console's hand-off then refuses, it
   says they were rebuilt and started and that the console's own rebuild
   was not started (never "nothing was built or started", nor "no container
   was recreated" after a no-cache build); the same for update all's
   summary and a deferred hand-off.

Real git on temporary repos; FakeDocker; no real docker."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import types
from pathlib import Path

import pytest
from conftest import FakeDocker, Upstream, adopt_fixture
from test_review_s3c_r3 import _compose_in_repo
from test_target_binding import cli_env  # noqa: F401 - the fixture
from test_target_binding import Target, listing, run_cli, show_digest

from controllerd import binding
from controllerd.ops import Ops, TargetRefusal
from controllerd.store import Store

READ_LIMIT = 4 << 20  # store.py's read_bytes default: what controllerd reads back of target-binding.json
HALF = READ_LIMIT // 2


# -- A: bounded inputs, and no binding too large to read back ------------------------------------

def test_r7_a_more_include_entries_than_the_limit_refuse_at_show(cli_env, monkeypatch, capsys):
    """Two distinct files repeated (the closure's file count stays 3). Old:
    --show bound all 1001 entries."""
    Target(monkeypatch)
    compose = Path(os.environ["CONTROLLERD_COMPOSE_DIR"])
    (compose / "a.yml").write_text("services: {}\n")
    (compose / "b.yml").write_text("services: {}\n")
    top = compose / "docker-compose.yml"
    top.write_text("include:\n" + "".join(f"  - {'a' if i % 2 else 'b'}.yml\n" for i in range(1001))
                   + "services: {}\n")
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "Digest:" not in out
    assert "more than 1000 include entries" in err and str(top) in err
    # 1000 are still read.
    top.write_text("include:\n" + "".join(f"  - {'a' if i % 2 else 'b'}.yml\n" for i in range(1000))
                   + "services: {}\n")
    show_digest(capsys)


def _deep_dir(root: Path, length: int) -> Path:
    """A directory under root whose absolute path is length characters."""
    d = root
    while len(str(d)) < length:
        d = d / ("d" * min(200, max(1, length - len(str(d)) - 1)))
    d.mkdir(parents=True, exist_ok=True)
    assert len(str(d)) == length
    return d


def _includes(compose: Path, inc: Path, n: int) -> None:
    (compose / "docker-compose.yml").write_text("include:\n" + f"  - {inc}\n" * n + "services: {}\n")


def _own_size(settings, docker) -> int:
    """About what the binding's own part takes (its inputs, written as a prior)."""
    inputs = binding.compute_inputs(settings, docker.binding_facts())
    return len(json.dumps({"prior": {"inputs": inputs}}, indent=2, sort_keys=True)) + 400


def _large(settings, docker, target: int) -> None:
    """The compose file includes one long-pathed file repeated, so the
    binding's own part is about target bytes (fewer than 1000 entries)."""
    compose = Path(settings.compose_dir)
    inc = _deep_dir(compose / "deep", 1500) / "inc.yml"
    inc.write_text("services: {}\n")
    _includes(compose, inc, 1)
    one = _own_size(settings, docker)
    _includes(compose, inc, 2)
    per = _own_size(settings, docker) - one
    n = math.ceil((target - one) / per) + 1
    assert n < 1000
    _includes(compose, inc, n)


def _cli_settings():
    from controllerd.config import Settings

    return Settings.from_env()


def test_r7_a_a_binding_over_half_the_read_limit_refuses_at_confirm(cli_env, monkeypatch, capsys):
    """Old: a 2.2 MB first binding was written; the second (with it as its
    prior) was 4.6 MB, which blocked every check, action, adopt and undo."""
    target = Target(monkeypatch)
    _large(_cli_settings(), target.docker, HALF + 60_000)
    run_cli(capsys, "status", "--no-fetch")  # the preflight's own writes (logs/, run.lock) done first
    before = listing(cli_env)
    digest, _out = show_digest(capsys)
    code, out, err = run_cli(capsys, "adopt", "--confirm", digest)
    assert code == 1 and "not adopted" in err
    size = int(err.split("the binding would be ", 1)[1].split(" bytes", 1)[0])
    assert HALF < size < READ_LIMIT and f"the limit is {HALF}" in err
    assert listing(cli_env) == before  # nothing written, instance.json neither
    assert not (cli_env / binding.BINDING).exists() and not (cli_env / binding.INSTANCE).exists()
    # --show says so too.
    _digest, out = show_digest(capsys)
    assert f"adopt --confirm would refuse: the binding would be {size} bytes; the limit is {HALF}" in out


def test_r7_a_adopt_then_readopt_a_large_target_stays_readable(cli_env, monkeypatch, capsys):
    """Just under half: the first binding and the second, carrying the first
    as its prior (about twice the size), are written and read back."""
    target = Target(monkeypatch)
    _large(_cli_settings(), target.docker, HALF - 60_000)
    for generation in (1, 2):
        digest, out = show_digest(capsys)
        assert "would refuse" not in out
        code, out, err = run_cli(capsys, "adopt", "--confirm", digest)
        assert code == 0 and f"Adopted: generation {generation}" in out, err
        code, out, err = run_cli(capsys, "status", "--no-fetch")
        assert code == 0, err
    assert (cli_env / binding.BINDING).stat().st_size > HALF * 3 // 2  # the prior is in it
    code, out, err = run_cli(capsys, "adopt", "--undo", "--show")
    assert code == 0 and "Digest:" in out, err


def test_r7_a_legacy_auto_adoption_of_a_binding_too_large_writes_nothing(pristine_settings):
    """Old: legacy data was adopted automatically into an oversized binding."""
    s = pristine_settings
    compose = Path(s.compose_dir)
    compose.mkdir()
    store = Store(s.data_dir)
    store.record_build("app", "/opt/x", "0" * 40, tree="", image="sha256:x", config="", modes="")
    docker = FakeDocker({})
    _large(s, docker, HALF + 60_000)
    before = listing(Path(s.data_dir))
    verdict = binding.evaluate(s, store, docker, auto=True)
    assert verdict.state == binding.NOT_ADOPTED and not verdict.adopted
    assert "legacy data wasn't adopted automatically: the binding would be" in verdict.reason
    assert listing(Path(s.data_dir)) == before


# -- B: what a refusal says was done describes every step -----------------------------------------

def _console_repo(pristine_settings, upstream, tmp_path, secret: Path = None):
    """A repo with an ordinary service (app) and the console's own
    (controllerd), adopted; `up --build` of app changes the target (the
    project), so the console's hand-off right after refuses."""
    co = tmp_path / "checkout"
    app = {"context": str(co / "app"), "dockerfile": "Dockerfile"}
    if secret is not None:
        app["secret_files"] = [str(secret)]
    services = {"app": app, "controllerd": {"context": str(co / "web"), "dockerfile": "Dockerfile"}}
    s, checkout, docker = _compose_in_repo(pristine_settings, upstream, tmp_path, services=services,
                                           in_container=True)
    real_up = docker.up_build

    def up_build(names, log, cancel=None):
        code = real_up(names, log, cancel)
        docker.facts = {"project": "other"}  # the target changes during `up --build`
        return code

    docker.up_build = up_build
    return s, checkout, docker


def _handoff_refusal(s, checkout, docker) -> str:
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal, match="not handing off the console's rebuild") as exc:
        ops.build(ops.find(str(checkout)))
    assert docker.builds == [["app"]] and docker.detached == []
    return str(exc.value)


def test_r7_b_the_handoff_refusal_names_the_services_up_started(pristine_settings, upstream, tmp_path):
    """Old: "... but nothing was built or started"."""
    s, checkout, docker = _console_repo(pristine_settings, upstream, tmp_path)
    msg = _handoff_refusal(s, checkout, docker)
    head = msg.split(" Run `controllerd adopt --show`", 1)[0]
    assert "service app was rebuilt and started, but controllerd's own rebuild was not started" in head, msg
    assert "nothing was built" not in msg and "no container was recreated" not in head


def test_r7_b_the_no_cache_variant(pristine_settings, upstream, tmp_path):
    """The secret path (`build --no-cache`, then `up --build`). Old: "the
    images built without the cache stay, but no container was recreated"."""
    secret = tmp_path / "token.txt"
    secret.write_text("v1\n")
    s, checkout, docker = _console_repo(pristine_settings, upstream, tmp_path, secret=secret)
    msg = _handoff_refusal(s, checkout, docker)
    assert docker.no_cache_builds == [["app"]]
    head = msg.split(" Run `controllerd adopt --show`", 1)[0]
    assert ("the images built without the cache stay; service app was rebuilt and started, but controllerd's own "
            "rebuild was not started") in head, msg
    assert "no container was recreated" not in head and "nothing was built" not in msg


@pytest.fixture
def console_and_web(pristine_settings, tmp_path):
    """a-console (aweb and the console's own service, an update waiting for
    both), b-compose (the compose directory, nothing waiting), c-web (an
    update waiting). Adopted before the upstreams change."""
    ups = {n: Upstream(tmp_path / f"up-{n}") for n in ("a", "b", "c")}
    ups["b"].push("docker-compose.yml", "services: {}\n")
    a = ups["a"].clone(tmp_path / "a-console")
    b = ups["b"].clone(tmp_path / "b-compose")
    c = ups["c"].clone(tmp_path / "c-web")
    s = dataclasses.replace(pristine_settings, compose_dir=b, in_container=True)
    docker = FakeDocker({"controllerd": {"context": str(a / "app"), "dockerfile": "Dockerfile"},
                         "aweb": {"context": str(a / "web"), "dockerfile": "Dockerfile"},
                         "bweb": {"context": str(b / "web"), "dockerfile": "Dockerfile"},
                         "cweb": {"context": str(c / "web"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)
    ups["a"].push("app/x.txt", "new\n")
    ups["a"].push("web/x.txt", "new\n")
    ups["c"].push("web/y.txt", "new\n")
    return types.SimpleNamespace(s=s, docker=docker, A=str(a), C=str(c))


def _moving_on(docker, service: str) -> None:
    """The target changes during the `up --build` of service."""
    real_up = docker.up_build

    def up_build(names, log, cancel=None):
        code = real_up(names, log, cancel)
        if service in names:
            docker.facts = {"project": "other"}
        return code

    docker.up_build = up_build


def test_r7_b_update_all_s_summary_names_what_the_queued_repo_started(console_and_web):
    """The target changes during a-console's `up --build` (its console
    rebuild queued); c-web's merge then refuses. Old: "Nothing was rebuilt
    before that", though aweb was rebuilt and started."""
    t = console_and_web
    _moving_on(t.docker, "aweb")
    ops = Ops(t.s, Store(t.s.data_dir), lambda _l: None, docker=t.docker)
    results = dict(ops.update_all())
    assert results[t.A] == "failed: console rebuild not started" and t.docker.detached == []
    assert t.docker.builds == [["aweb"]]
    assert "Nothing was rebuilt before that" not in ops.stopped
    assert (f"Rebuilt before that: {t.A} (its git change was already applied and stays; service aweb was rebuilt "
            "and started, but controllerd's own rebuild was not started because the run stopped)") in ops.stopped
    assert f"queued: the console's rebuild ({t.A}); its rebuild was not started because the run stopped" in ops.stopped


def test_r7_b_a_deferred_handoff_describes_its_own_repo(console_and_web):
    """The target changes during c-web's `up --build`, after a-console's
    rebuild was queued: the deferred hand-off refuses. Old: it described
    c-web's steps as "this action's", and "nothing was built or started"."""
    t = console_and_web
    _moving_on(t.docker, "cweb")
    ops = Ops(t.s, Store(t.s.data_dir), lambda _l: None, docker=t.docker)
    with pytest.raises(TargetRefusal, match="not handing off the console's rebuild") as exc:
        ops.update_all()
    msg = str(exc.value)
    head = msg.split(" Run `controllerd adopt --show`", 1)[0]
    assert t.docker.builds == [["aweb"], ["cweb"]] and t.docker.detached == []
    assert (f"{t.A}: its git change was already applied and stays; service aweb was rebuilt and started, but "
            "controllerd's own rebuild was not started") in head, msg
    assert "cweb" not in head and "nothing was built" not in head
