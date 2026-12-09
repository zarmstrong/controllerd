"""Stage 3a of issue #12, review round 15, each test failing on the code
under review (55923d6) by its behaviour:

the console predicted its self-update helper's process environment with a
hand-written model (image Config.Env, Docker's HOME rule, dash's name
filtering, the shell's and the script's names), and the model replaced every
shell-owned variable present (IFS, OPTIND, PS2, ...) with a value equal to
nothing, so a valid inherit-mode environment (an exported PS2="", the
default IFS, OPTIND=1) always refused the self-update, though dash keeps
those values. The sixth gap in that model (rounds 5, 9, 10, 11, 12, 15): it
is gone. The console now reads the helper's environment back before the
handoff: a throwaway container (`docker run --rm`, `--name <helper>-envprobe`,
no network) started exactly as the helper is (ops.helper_container_args:
the same image, `-e` options, launch environment, `--entrypoint sh` and
script), whose script execs python3 printing os.environ as JSON to stdout
instead of `controllerd build`. The compose policy is applied to it as the
helper's Docker would, then compared with the console's (names only). A
probe that fails or times out refuses ("can't verify the helper's
environment") and is removed (`docker rm -f`).

Fake-backed: the fake daemon behind procs.run (test_compose_target_env.Daemon)
answers the probe by running the probe's own `sh -c` script through the
host's /bin/sh (tests/fakes/fake_docker.probe), with the environment Docker
would give the container (the image's Config.Env, each `-e` from the
docker CLI's environment, HOSTNAME, HOME/PATH defaults). Only the exec'd
`python3` is replaced by this interpreter. So the shell's behaviour in these
tests is the host's real /bin/sh, not a model."""

from __future__ import annotations

import os

import pytest
from test_compose_target_env import Daemon, data_files
from test_review_fixes_s3a_helper import OWN_IMAGE, _stack

from controllerd import dockerctl, engine, helperenv
from controllerd import ops as ops_module
from controllerd.ops import HELPER_SCRIPT, Ops, TargetRefusal
from controllerd.store import Store

pytestmark = pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="the fake daemon runs the probe through /bin/sh")

# 55923d6 has neither name: looked up with fallbacks, so it fails on an assertion.
HELPER_PREFIX = getattr(ops_module, "HELPER_PREFIX", "controllerd-self-update-")
PROBE_SUFFIX = getattr(helperenv, "PROBE_SUFFIX", "-envprobe")
PROBE_CODE = "import json, os, sys; sys.stdout.write(json.dumps(dict(os.environ)))"
SECRET = "r15-value-never-shown"


def _console(settings, tmp_path, monkeypatch, mode="inherit", daemon_cls=None, **env):
    s, daemon = _stack(settings, tmp_path, monkeypatch, mode)
    if daemon_cls is not None:  # the same stack, answered by a subclass
        daemon = daemon_cls(project=daemon.project, images=daemon.images, services=daemon.services,
                            containers=daemon.containers).install(monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    lines = []
    ops = Ops(s, Store(s.data_dir), lines.append)
    assert isinstance(ops.docker, dockerctl.Docker)
    return s, daemon, ops, lines


def _calls(daemon, start):
    return [c for c in daemon.calls if c[0] == "run" and c[1][:3] == ["docker", "run", start]]


def _probe(daemon):
    """The one probe `docker run --rm` (kind, argv, cwd, env) the daemon got."""
    probes = _calls(daemon, "--rm")
    assert len(probes) == 1, f"{len(probes)} environment probes ran"
    return probes[0]


def _helpers(daemon):
    return [c for c in daemon.containers if c["Name"].lstrip("/").startswith(HELPER_PREFIX)]


def _self_update(ops, tmp_path):
    return ops._self_update(engine.RepoInfo(str(tmp_path / "controllerd")))


def _refused(s, ops, tmp_path):
    before = data_files(s.data_dir)
    with pytest.raises(TargetRefusal) as exc:
        _self_update(ops, tmp_path)
    assert data_files(s.data_dir) == before  # nothing written, no log rotated
    msg = str(exc.value)
    assert "not launching the self-update" in msg and "nothing was changed" in msg
    return msg


# -- shell-owned names the helper's shell keeps ------------------------------------------------

def test_shell_owned_names_equal_on_both_sides_launch(settings, tmp_path, monkeypatch):
    """PS2="", IFS=" \\t\\n" and OPTIND=1 in the console's environment: dash
    keeps exactly those, so the helper's Compose gets what the console's
    does (55923d6's model refused it)."""
    s, daemon, ops, lines = _console(settings, tmp_path, monkeypatch, PS2="", IFS=" \t\n", OPTIND="1",
                                     R15_SECRET=SECRET)
    assert _self_update(ops, tmp_path) is True
    probe = _probe(daemon)
    assert len(_calls(daemon, "-d")) == 1 and len(_helpers(daemon)) == 1
    # The probe ran before the helper's launch, and is gone (--rm).
    assert daemon.calls.index(probe) < daemon.calls.index(_calls(daemon, "-d")[0])
    assert not [c for c in daemon.containers if c["Name"].endswith(PROBE_SUFFIX)]
    # Its values are only compared: never logged, nor written.
    assert not [line for line in lines if SECRET in line or PROBE_SUFFIX in line]
    assert not [n for n, data in data_files(s.data_dir).items() if SECRET.encode() in data]


def test_a_shell_value_the_helper_doesnt_keep_still_refuses(settings, tmp_path, monkeypatch):
    """What the shell really does decides: dash resets an exported IFS, so
    IFS="x" in the console's environment is refused (names only)."""
    s, daemon, ops, _lines = _console(settings, tmp_path, monkeypatch, IFS="x")
    msg = _refused(s, ops, tmp_path)
    assert "the console's IFS differs from what its self-update helper would get" in msg, msg
    assert _calls(daemon, "--rm") and not _calls(daemon, "-d")


# -- what the probe reads back decides ---------------------------------------------------------

@pytest.mark.parametrize("case", ["image default", "dropped name"])
def test_a_probed_environment_that_differs_refuses_naming_the_variable(case, settings, tmp_path, monkeypatch):
    if case == "image default":
        # The image sets a name the console lacks: `docker run` can't unset it.
        s, daemon, ops, _lines = _console(settings, tmp_path, monkeypatch)
        daemon.images[OWN_IMAGE]["Config"]["Env"].append(f"R15_IMAGE_ONLY={SECRET}")
        name, why = "R15_IMAGE_ONLY", "the console has no R15_IMAGE_ONLY"
    else:
        # Not a shell variable name: the helper never gets it.
        s, daemon, ops, _lines = _console(settings, tmp_path, monkeypatch, **{"APP.TAG": SECRET})
        name, why = "APP.TAG", "its helper has no APP.TAG"
    msg = _refused(s, ops, tmp_path)
    assert f"the console's {name} differs from what its self-update helper would get" in msg, msg
    assert why in msg and SECRET not in msg
    assert len(_calls(daemon, "--rm")) == 1  # read back from the probe, not predicted
    assert not _calls(daemon, "-d") and not _helpers(daemon)


# -- a probe that fails or hangs ---------------------------------------------------------------

class TimedDaemon(Daemon):
    """Daemon recording the timeout of each `docker run --rm`."""

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        if list(cmd)[:3] == ["docker", "run", "--rm"]:
            self.__dict__.setdefault("probe_timeouts", []).append(timeout)
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


@pytest.mark.parametrize("code", [124, 125])  # 124: procs.run's timeout
def test_a_probe_that_times_out_or_fails_refuses_and_is_removed(code, settings, tmp_path, monkeypatch):
    s, daemon, ops, lines = _console(settings, tmp_path, monkeypatch, daemon_cls=TimedDaemon)
    daemon.probe_code = code
    msg = _refused(s, ops, tmp_path)
    assert "can't verify the helper's environment" in msg, msg
    assert ("didn't finish within" in msg) == (code == 124)
    assert "secret-out" not in msg and "PARTIAL" not in msg  # what it printed is never quoted
    probe = _probe(daemon)
    name = probe[1][probe[1].index("--name") + 1]
    assert name.startswith(HELPER_PREFIX) and name.endswith(PROBE_SUFFIX)
    assert ["docker", "rm", "-f", name] in [c[1] for c in daemon.calls]
    assert not [c for c in daemon.containers if c["Name"].lstrip("/") == name]  # removed
    assert daemon.probe_timeouts == [dockerctl.PROBE_TIMEOUT] and 0 < dockerctl.PROBE_TIMEOUT <= 60
    assert not _calls(daemon, "-d") and not _helpers(daemon)


class InterruptedDaemon(Daemon):
    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        if list(cmd)[:3] == ["docker", "run", "--rm"]:
            self.calls.append(("run", list(cmd), cwd, env))
            raise KeyboardInterrupt()
        return super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)


def test_an_interrupted_probe_is_removed(settings, tmp_path, monkeypatch):
    s, daemon, ops, _lines = _console(settings, tmp_path, monkeypatch, daemon_cls=InterruptedDaemon)
    with pytest.raises(KeyboardInterrupt):
        _self_update(ops, tmp_path)
    probe = _probe(daemon)
    name = probe[1][probe[1].index("--name") + 1]
    assert daemon.calls[-1][1] == ["docker", "rm", "-f", name]
    assert not _calls(daemon, "-d")


# -- the probe starts as the helper does -------------------------------------------------------

@pytest.mark.parametrize("mode", ["inherit", "isolated"])
def test_the_probe_starts_as_the_helper_does(mode, settings, tmp_path, monkeypatch):
    s, daemon, ops, _lines = _console(settings, tmp_path, monkeypatch, mode)
    assert _self_update(ops, tmp_path) is True
    _k, probe, probe_cwd, probe_env = _probe(daemon)
    ((_k, helper, helper_cwd, helper_env),) = _calls(daemon, "-d")
    name = helper[helper.index("--name") + 1]
    assert name.startswith(HELPER_PREFIX)
    # The helper's own start: everything from --entrypoint up to its log file.
    start = helper.index("--entrypoint")
    log = start + 6  # --entrypoint sh IMAGE -c SCRIPT sh, then LOG
    assert helper[start:log] == ["--entrypoint", "sh", OWN_IMAGE, "-c", HELPER_SCRIPT, "sh"]
    env_args = helper[helper.index("--init") + 7:start]  # after the three -v mounts
    assert env_args and all(a == "-e" for a in env_args[::2])
    # Round 16: --log-driver none, so the printed environment never reaches
    # the daemon's logging driver (json-file, journald, a remote one).
    assert probe == ["docker", "run", "--rm", "--log-driver", "none", "--network", "none", "--name", name + "-envprobe",
                     "--init", *env_args, *helper[start:log], "/dev/stdout", "python3", "-c", PROBE_CODE]
    assert "-v" not in probe  # no docker socket, deployment or keys for the probe
    # The same launch: environment (so the same `-e NAME` values) and directory.
    assert probe_env == helper_env and probe_cwd == helper_cwd == str(s.compose_dir)
    # One builder for both: the helper's argv is the golden one
    # (tests/compat/fixtures/helper.json, test_compat_cli.py), unchanged.
    assert helper[:4] == ["docker", "run", "-d", "--rm"]
    assert helper[4:log + 1] == ["--name", name, *ops_module.helper_container_args(
        name, OWN_IMAGE, env_args, helper[log], volumes=ops_module.HELPER_VOLUMES)[2:]]


def test_qualification_finds_a_probe_by_the_helper_prefix(settings, tmp_path, monkeypatch):
    """qualification's teardown finds helpers by name prefix (teardown.helper_ids,
    `docker ps --filter name=<prefix>`, a substring match): a probe left
    behind (say, a failed `docker rm -f`) is found and removed too. Its
    scenario collects helper names from `--name <prefix>...` in the
    update's output: the probe is never logged, so it isn't taken for one."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "qualification"))
    from qualkit.layout import HELPER_PREFIX as QUALIFICATION_PREFIX

    s, daemon, ops, lines = _console(settings, tmp_path, monkeypatch)
    assert _self_update(ops, tmp_path) is True
    probe = _probe(daemon)
    name = probe[1][probe[1].index("--name") + 1]
    assert name.startswith(QUALIFICATION_PREFIX) and name.endswith(PROBE_SUFFIX)
    assert not [line for line in lines if name in line]


class CapturingDaemon(Daemon):
    """Daemon keeping what the probe printed (the environment it read back)."""

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        res = super().run(cmd, cwd=cwd, timeout=timeout, cancel=cancel, env=env, **kw)
        if list(cmd)[:3] == ["docker", "run", "--rm"]:
            self.__dict__.setdefault("printed", []).append(res.stdout)
        return res


def test_compose_policy_applies_to_the_probed_environment(settings, tmp_path, monkeypatch):
    """The probed environment goes through the same policy as the helper's
    Docker applies (private names dropped, PWD forced): equal after it,
    though the probe's PWD is the container's and it has the private names."""
    import json

    s, daemon, ops, _lines = _console(settings, tmp_path, monkeypatch, daemon_cls=CapturingDaemon)
    assert _self_update(ops, tmp_path) is True
    (printed,) = getattr(daemon, "printed", [""])
    probed = json.loads(printed or "{}")
    assert set(helperenv.HELPER_SETTING_NAMES.values()) <= set(probed)
    assert probed["PWD"] != os.path.realpath(s.compose_dir)
    assert s.compose_env_mode == "inherit"  # Compose gets every name the helper has, but these
    helper = ops_module.ComposeTarget.from_settings(s).environment(str(s.compose_dir), probed)
    assert helper["PWD"] == os.path.realpath(s.compose_dir)
    assert not set(helperenv.HELPER_SETTING_NAMES.values()) & set(helper)
    console = ops_module.ComposeTarget.from_settings(s).environment(str(s.compose_dir))
    assert helperenv.parity_differences(console, helper, ops_module.CONTROLLERD_NAMES) == []
