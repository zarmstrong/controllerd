"""Stage 3c of issue #12, review round 2.

(A and B, read-only git's config guard and inherited GIT_* variables, were
removed with read-only checks: the owner's "narrow blocked checks" decision
on issue #12; a check that doesn't match reads no repo,
tests/test_review_s3c_narrow.py.)
C. an include of a remote reference (git, OCI) can't be verified;
D. the adopt/undo digest covers the instance ID, the whole current binding
   and what undo puts back;
E. while the console's verdict isn't matched, the repo and image action
   endpoints answer with the action's refusal, not "unknown repo".

Real git on temporary repos; FakeDocker; no real docker."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import FakeDocker, adopt_fixture
from test_review_s3c_r1 import write
from test_target_binding import Target, cli_env, listing, run_cli, services_of, show_digest, unadopted  # noqa: F401

from controllerd import binding
from controllerd.ops import CheckBlocked, Ops, TargetRefusal
from controllerd.store import Store

# -- C: remote includes ----------------------------------------------------------------------------

REMOTE = ["oci://registry.example/stack:1", "git@github.com:owner/stack.git", "https://github.com/owner/stack.git"]


@pytest.mark.parametrize("ref", REMOTE)
def test_r2_c_a_remote_include_cant_be_verified(ref, tmp_path):
    """Old: recorded as {"kind": "remote"} and not followed: an unchanged
    ref or tag could select a file whose own includes changed."""
    top = write(tmp_path / "compose.yaml", f"include:\n  - a.yml\n  - path: '{ref}'\nservices: {{}}\n")
    write(tmp_path / "a.yml")
    with pytest.raises(binding.BindingError) as exc:
        binding.include_closure([str(top)])
    assert str(top) in str(exc.value) and ref in str(exc.value) and "can't be verified" in str(exc.value)


@pytest.mark.parametrize("ref", REMOTE)
def test_r2_c_a_remote_compose_file_entry_cant_be_verified(ref, tmp_path):
    """Sibling of the remote include: a remote COMPOSE_FILE entry was kept
    as written and never followed, with the same weakness."""
    with pytest.raises(binding.BindingError) as exc:
        binding._accept_compose_file(ref, str(tmp_path))
    assert ref in str(exc.value) and "can't be verified" in str(exc.value)


def test_r2_c_adopt_show_prints_the_reason_and_no_digest(cli_env, monkeypatch, capsys):
    Target(monkeypatch)
    top = Path(os.environ["CONTROLLERD_COMPOSE_DIR"]) / "docker-compose.yml"
    top.write_text(f"include:\n  - {REMOTE[0]}\nservices: {{}}\n")
    code, out, err = run_cli(capsys, "adopt", "--show")
    assert code == 1 and "Digest:" not in out
    assert str(top) in err and REMOTE[0] in err and "can't be verified" in err
    code, _out, err = run_cli(capsys, "adopt", "--confirm", "0" * 64)
    assert code == 1 and REMOTE[0] in err and not (cli_env / binding.BINDING).exists()


def test_r2_c_a_remote_include_makes_checks_and_actions_unverified(settings, checkout):
    """Old: an adopted target that added a remote include read as
    mismatched (a field changed), and one bound with it as matched."""
    top = Path(settings.compose_dir) / "docker-compose.yml"
    top.write_text(f"include:\n  - {REMOTE[1]}\nservices: {{}}\n")
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=FakeDocker(services_of(checkout)))
    with pytest.raises(TargetRefusal, match="can't be verified") as exc:
        ops.build(ops.find(str(checkout)))
    assert REMOTE[1] in str(exc.value)
    # Rewritten for the owner's "narrow blocked checks" decision (issue #12).
    with pytest.raises(CheckBlocked, match="can't be verified"):
        ops.check(fetch=True)
    assert ops.binding_verdict.state == binding.UNVERIFIED


# -- D: what the digest covers ------------------------------------------------------------------

def _second_data_dir(tmp_path: Path) -> Path:
    other = tmp_path / "data-b"
    other.mkdir(mode=0o700)
    return other


def _use(monkeypatch, data: Path) -> None:
    monkeypatch.setenv("CONTROLLERD_DATA_DIR", str(data))


def _adopt(capsys, *extra) -> None:
    digest, _ = show_digest(capsys, *extra)
    code, _out, err = run_cli(capsys, "adopt", *extra, "--confirm", digest)
    assert code == 0, err


def test_r2_d_undo_digests_differ_with_the_binding_they_restore(cli_env, monkeypatch, capsys, tmp_path):
    """Old: the undo digest covered the target, the evidence, the generation
    and the action only, so two data directories at generation 2 with other
    prior bindings (and the same instance ID) gave the same digest, and one
    confirmed in the other."""
    target = Target(monkeypatch)
    a, b = cli_env, _second_data_dir(tmp_path)
    for data, old in ((a, "daemon-a-before"), (b, "daemon-b-before")):
        _use(monkeypatch, data)
        if data == b:  # the same instance ID: only the histories differ
            (b / binding.INSTANCE).write_bytes((a / binding.INSTANCE).read_bytes())
            os.chmod(b / binding.INSTANCE, 0o600)
        target.docker.facts = {"daemon": old}
        _adopt(capsys)
        target.docker.facts = {}
        _adopt(capsys)
        assert json.loads((data / binding.BINDING).read_text())["generation"] == 2
    _use(monkeypatch, a)
    undo_a, _ = show_digest(capsys, "--undo")
    _use(monkeypatch, b)
    undo_b, _ = show_digest(capsys, "--undo")
    assert undo_a != undo_b
    before = listing(b)
    code, _out, err = run_cli(capsys, "adopt", "--undo", "--confirm", undo_a)
    assert code == 1 and "digest doesn't match" in err
    assert listing(b) == before
    code, _out, err = run_cli(capsys, "adopt", "--undo", "--confirm", undo_b)
    assert code == 0, err
    assert json.loads((b / binding.BINDING).read_text())["inputs"]["daemon"] == "daemon-b-before"


def test_r2_d_an_adopt_digest_is_tied_to_the_instance(cli_env, monkeypatch, capsys, tmp_path):
    """Old: two data directories at the same generation with the same target
    and other instance IDs gave the same adopt digest."""
    Target(monkeypatch)
    a, b = cli_env, _second_data_dir(tmp_path)
    for data, instance in ((a, "a" * 32), (b, "b" * 32)):
        Store(data).create(binding.INSTANCE, {"schema": 1, "instance": instance, "created": 1})
    _use(monkeypatch, a)
    digest_a, _ = show_digest(capsys)
    _use(monkeypatch, b)
    digest_b, _ = show_digest(capsys)
    assert digest_a != digest_b
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest_a)
    assert code == 1 and "digest doesn't match" in err and not (b / binding.BINDING).exists()
    code, _out, err = run_cli(capsys, "adopt", "--confirm", digest_b)
    assert code == 0, err


# -- E: the console's action endpoints while not matched ----------------------------------------

def test_r2_e_action_endpoints_refuse_as_the_action_while_not_matched(unadopted, checkout, monkeypatch):
    """Old: the repo and image endpoints looked rows up in the saved
    snapshot (none) and answered 404 "Unknown repo; run a check first",
    which a check can't fix. Rewritten for the owner's "narrow blocked
    checks" decision (issue #12): the check job ends refused, the dashboard
    shows no rows (nothing saved), and the endpoints still answer with the
    action's refusal."""
    from fastapi.testclient import TestClient
    from test_web import PASSWORD, login, page_csrf, wait_job

    from controllerd import notify
    from controllerd.auth import Users
    from controllerd.web import create_app

    Users(Store(unadopted.data_dir)).set_password("zach", PASSWORD)
    docker = FakeDocker(services_of(checkout))
    monkeypatch.setattr(notify, "notify", lambda *a, **k: None)
    app = create_app(unadopted, start_scheduler=False, ops_factory=lambda ctx: Ops(
        unadopted, Store(unadopted.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    with TestClient(app, base_url="http://testserver") as client:
        login(client)
        token = page_csrf(client)
        headers = {"X-CSRF-Token": token}
        job = wait_job(client, client.post("/api/check", headers=headers).json()["job"]["id"])
        assert job["status"] == "failed" and job["summary"].startswith("check blocked:")
        page = client.get("/").text
        assert 'data-target-state="unbound"' in page and checkout.name not in page  # nothing saved
        r = client.post("/api/repo/build", json={"repo": str(checkout)}, headers=headers)
        assert r.status_code == 409, r.text
        error = r.json()["error"]
        assert "Unknown repo" not in error
        assert "the Compose target isn't adopted" in error and "run `controllerd adopt --show`" in error
        r = client.post("/api/image/pull", json={"ref": "registry.example/x:1"}, headers=headers)
        assert r.status_code == 409 and "run `controllerd adopt --show`" in r.json()["error"]
        assert docker.builds == [] and Store(unadopted.data_dir).snapshot() is None
        # Adopted with the CLI: the next check is matched and saved, and the
        # endpoints behave as before.
        adopt_fixture(unadopted, docker)
        job = wait_job(client, client.post("/api/check", headers=headers).json()["job"]["id"])
        assert job["status"] == "succeeded"
        assert "data-target-state" not in client.get("/").text
        assert Store(unadopted.data_dir).snapshot() is not None
        r = client.post("/api/image/pull", json={"ref": "registry.example/x:1"}, headers=headers)
        assert r.status_code == 404 and "Unknown image" in r.json()["error"]  # as today
        r = client.post("/api/repo/build", json={"repo": str(checkout)}, headers=headers)
        assert r.status_code == 202, r.text
        assert wait_job(client, r.json()["job"]["id"])["status"] == "succeeded"
        assert docker.builds  # it acted
