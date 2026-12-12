"""Stage 3a of issue #12: the Compose target and environment.

Settings (CONTROLLERD_COMPOSE_ENV_MODE, _ENV_PASSTHROUGH, _PROJECT, _FILES),
the one environment every docker/compose command gets (composeenv.py), -p/-f
on every compose command, and the refusals before anything changes: isolated
without files, and live containers whose labels don't match the selection.
Fake-backed only: no real docker (the conftest stub fails any call)."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import types
from pathlib import Path

import pytest
import fake_docker
from conftest import FakeDocker, adopt_fixture, adoption_kept, git

from controllerd import cli, composeenv, config, dockerctl, gitpolicy, procs
from controllerd.composeenv import ComposeTarget
from controllerd.config import ConfigError, Settings
from controllerd.dockerctl import Docker, TargetRefused
from controllerd.gitrepo import Git
from controllerd.ops import CheckBlocked, Ops, TargetRefusal
from controllerd.store import Store

MODE = "CONTROLLERD_COMPOSE_ENV_MODE"
PASSTHROUGH = "CONTROLLERD_COMPOSE_ENV_PASSTHROUGH"
PROJECT = "CONTROLLERD_COMPOSE_PROJECT"
FILES = "CONTROLLERD_COMPOSE_FILES"

# The isolated allowlist, as issue #12 stage 3a specifies it, without
# COMPOSE_REMOVE_ORPHANS: controllerd's `up` always passes
# --remove-orphans=false, so it would do nothing (review round 3).
ALLOWLIST = (
    "PATH", "HOME", "SSH_AUTH_SOCK",
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "DOCKER_TLS",
    "DOCKER_API_VERSION", "DOCKER_DEFAULT_PLATFORM", "DOCKER_BUILDKIT", "BUILDKIT_PROGRESS", "BUILDX_BUILDER",
    "BUILDX_CONFIG",
    "COMPOSE_FILE", "COMPOSE_PROJECT_NAME", "COMPOSE_PATH_SEPARATOR", "COMPOSE_ENV_FILES",
    "COMPOSE_DISABLE_ENV_FILE", "COMPOSE_PROFILES", "COMPOSE_PARALLEL_LIMIT", "COMPOSE_IGNORE_ORPHANS",
    "COMPOSE_BAKE", "COMPOSE_ANSI", "COMPOSE_PROGRESS", "COMPOSE_STATUS_STDOUT",
)


@pytest.fixture(autouse=True)
def restore_signals():
    """cli.main installs SIGTERM/SIGHUP/SIGINT handlers: put pytest's back."""
    import signal

    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for s, h in saved.items():
        signal.signal(s, h)


def isolated(settings, **kw):
    return dataclasses.replace(settings, compose_env_mode="isolated", **kw)


def adopt(settings, daemon=None):
    """Stage 3c: bind settings' target in its data directory through the
    real adopt path (conftest.adopt_fixture) against the Docker production
    code builds (Docker.from_settings; daemon: the fake behind procs.run,
    whose calls are then forgotten), so actions act as before."""
    from conftest import adopt_fixture

    written = adopt_fixture(settings, Docker.from_settings(settings))
    if daemon is not None:
        daemon.calls.clear()
    return written


def data_files(path: Path) -> dict:
    """Every file under the data dir with its bytes (refusals write nothing)."""
    if not path.exists():
        return {}
    return {str(p.relative_to(path)): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


# -- a fake daemon behind procs.run / procs.stream ------------------------------------

def container(name, service, project="stack", working_dir="", config_files="", oneoff="False",
              config_hash="0" * 64, **extra):
    """A container as Compose creates it: with its config-hash label (the
    mark of a container Compose manages; config_hash None leaves it out, as
    on a plain `docker run` of an image Compose built)."""
    labels = {"com.docker.compose.project": project, "com.docker.compose.service": service,
              "com.docker.compose.oneoff": oneoff}
    if config_hash is not None:
        labels["com.docker.compose.config-hash"] = config_hash
    if working_dir is not None:
        labels["com.docker.compose.project.working_dir"] = str(working_dir)
    if config_files is not None:
        labels["com.docker.compose.project.config_files"] = str(config_files)
    labels.update(extra)
    return {"Id": f"{name}-id", "Name": f"/{name}", "Image": "sha256:" + "1" * 64, "HostConfig": {},
            "Config": {"Labels": labels}, "Created": "2026-01-01T00:00:00.123456789Z",
            "State": {"Status": "running", "StartedAt": "2026-01-01T00:00:01.123456789Z"}}


# `docker run` options (of those controllerd passes) that take a value.
RUN_VALUE_OPTIONS = {"--name", "-v", "--volume", "-e", "--env", "--entrypoint", "-l", "--label", "-w", "--workdir",
                     "-u", "--user", "--network"}


def _label_filters(cmd):
    """The KEY[=VALUE] pairs of a `docker ps`'s --filter label=... options."""
    out = []
    for i, arg in enumerate(cmd[:-1]):
        if arg == "--filter" and cmd[i + 1].startswith("label="):
            key, eq, value = cmd[i + 1][len("label="):].partition("=")
            out.append((key, value if eq else None))
    return out


class Daemon:
    """Answers the docker commands Docker runs; records argv, cwd and env.

    `docker ps --filter label=K[=V]...` lists the containers carrying every
    one of those labels, as the daemon does. images: image ID -> `docker
    image inspect` item (Id, Config: Env, User, Labels). `docker run -d`
    creates the container (running) with its image's labels merged with
    any --label of its own, as the daemon does: an image Compose built
    carries the project, service and version labels, so a `docker run` of
    it (the self-update helper) does too."""

    def __init__(self, project="stack", containers=(), environment="", services=None, images=None):
        self.project = project
        self.containers = list(containers)
        self.images = dict(images or {})
        self.environment = environment
        self.services = services if services is not None else {"app": {"image": "x/app:1"}}
        self.calls = []  # (kind, argv, cwd, env)
        self.inspect_error = ""  # stderr of a failing container inspect
        self.config_code = 0
        self.run_code = 0  # of `docker run -d`
        self.probe_code = 0  # of the helper's environment probe (124: it timed out)
        self.interrupt_run = False
        self.daemon_id = "fake-daemon-id"  # `docker info`'s ID (stage 3c, binding.py)

    def install(self, monkeypatch):
        monkeypatch.setattr(dockerctl.procs, "run", self.run)
        monkeypatch.setattr(dockerctl.procs, "stream", self.stream)
        return self

    @staticmethod
    def sub(cmd):
        """The compose subcommand and its arguments (global options dropped)."""
        args, out, i = cmd[2:], [], 0
        while i < len(args):
            if not out and args[i] in ("--profile", "-p", "-f"):
                i += 2
                continue
            out.append(args[i])
            i += 1
        return out

    def run(self, cmd, cwd=None, timeout=None, cancel=None, env=None, **kw):
        cmd = list(cmd)
        assert cmd[0] == "docker", cmd
        self.calls.append(("run", cmd, cwd, env))
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        if cmd[:2] == ["docker", "compose"]:
            sub = self.sub(cmd)
            if sub in (["config", "--format", "json"], ["config", "--format", "json", "--no-env-resolution"]):
                if self.config_code:
                    return subprocess.CompletedProcess(cmd, self.config_code, "", "no configuration file provided")
                return ok(json.dumps({"name": self.project, "services": self.services}))
            if sub == ["config", "--environment"]:
                return ok(self.environment)
            if sub[:1] == ["ps"]:
                return ok("")
        if cmd == ["docker", "info", "--format", "{{json .ID}}"]:
            return ok(json.dumps(self.daemon_id) + "\n")
        if cmd[:3] == ["docker", "ps", "-a"]:
            filters = _label_filters(cmd)

            def listed(c):
                labels = c["Config"]["Labels"]
                return all(k in labels and (v is None or labels[k] == v) for k, v in filters)

            return ok("".join(c["Id"] + "\n" for c in self.containers if listed(c)))
        if cmd[:4] == ["docker", "inspect", "--type", "container"]:
            wanted = cmd[cmd.index("--") + 1:]
            found = [c for c in self.containers if c["Id"] in wanted or c["Name"].lstrip("/") in wanted]
            if self.inspect_error:
                return subprocess.CompletedProcess(cmd, 1, json.dumps(found), self.inspect_error)
            return ok(json.dumps(found))
        if cmd[:3] == ["docker", "inspect", "--format"]:
            return ok("sha256:self\n")
        if cmd[:3] == ["docker", "inspect", "-f"]:
            return ok("running\n")
        if cmd[:2] == ["docker", "inspect"]:
            return ok(json.dumps([c for c in self.containers if c["Name"].lstrip("/") in cmd[2:]]))
        if cmd[:3] == ["docker", "image", "inspect"]:
            wanted = [a for a in cmd[3:] if a != "--"]
            return ok(json.dumps([self.images[i] for i in wanted if i in self.images]))
        if cmd[:3] == ["docker", "run", "--rm"] and fake_docker.is_probe(cmd[2:]):
            # The self-update helper's environment probe: run for real
            # through the host's /bin/sh, in the container environment
            # Docker would give it (from env: the docker CLI's).
            if self.probe_code:
                name = cmd[cmd.index("--name") + 1]
                # Created (a timed-out CLI leaves it behind): `docker rm -f` removes it.
                self.containers.append({"Id": f"{name}-id", "Name": f"/{name}", "Image": "", "HostConfig": {},
                                        "Config": {"Labels": {}}, "State": {"Status": "running"}})
                stderr = f"timed out after {timeout}s" if self.probe_code == 124 else "docker: error"
                return subprocess.CompletedProcess(cmd, self.probe_code, '{"PARTIAL": "secret-out', stderr)
            res = fake_docker.probe(cmd[2:], env or {}, list(self.images.values()))
            return subprocess.CompletedProcess(cmd, res.returncode, res.stdout, res.stderr)
        if cmd[:3] == ["docker", "run", "-d"]:
            if self.interrupt_run:
                raise KeyboardInterrupt()
            if self.run_code:
                return subprocess.CompletedProcess(cmd, self.run_code, "", "timed out")
            self.containers.append(self._created(cmd[3:]))
            return ok(self.containers[-1]["Id"] + "\n")
        if cmd[:3] == ["docker", "rm", "-f"]:
            gone = set(cmd[3:])
            self.containers = [c for c in self.containers if c["Name"].lstrip("/") not in gone and c["Id"] not in gone]
            return ok()
        return subprocess.CompletedProcess(cmd, 1, "", f"fake daemon: unexpected {cmd}")

    def _created(self, args):
        """The container a `docker run -d` (its options and image: args)
        creates: the image's labels, then its own --label values."""
        name, own, i = "", {}, 0
        while i < len(args) and args[i].startswith("-"):
            opt = args[i]
            if opt in RUN_VALUE_OPTIONS:
                if opt == "--name":
                    name = args[i + 1]
                elif opt in ("-l", "--label"):
                    key, _, value = args[i + 1].partition("=")
                    own[key] = value
                i += 2
            else:
                i += 1
        image = args[i]
        config = (self.images.get(image) or {}).get("Config") or {}
        labels = {**(config.get("Labels") or {}), **own}
        cid = f"{name or 'run'}-{len(self.containers)}-id"
        return {"Id": cid, "Name": f"/{name or cid}", "Image": image, "HostConfig": {},
                "Config": {"Labels": labels}, "State": {"Status": "running"}}

    def stream(self, cmd, log, cwd=None, cancel=None, env=None, on_start=None):
        self.calls.append(("stream", list(cmd), cwd, env))
        if on_start is not None:
            on_start()  # procs.stream's: the process started
        return 0

    def kinds(self):
        return [c[0] for c in self.calls]


# -- settings -------------------------------------------------------------------------

def test_defaults_are_isolated_with_nothing_selected(monkeypatch):
    for name in (MODE, PASSTHROUGH, PROJECT, FILES):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert (s.compose_env_mode, s.compose_env_passthrough, s.compose_project, s.compose_files) == ("isolated", (), "", ())
    assert ComposeTarget.from_settings(s).actions_refused() == composeenv.FILES_REFUSAL


def test_valid_values(monkeypatch):
    monkeypatch.setenv(MODE, " Inherit ")
    monkeypatch.setenv(PASSTHROUGH, '["TZ", "_X1", "app_build_arg"]')
    monkeypatch.setenv(PROJECT, " zachs_stack ")
    monkeypatch.setenv(FILES, '["/opt/docker/docker-compose.yml", "/opt/docker/./parts//extra.yml"]')
    s = Settings.from_env()
    assert s.compose_env_mode == "inherit"
    assert s.compose_env_passthrough == ("TZ", "_X1", "app_build_arg")
    assert s.compose_project == "zachs_stack"
    assert s.compose_files == ("/opt/docker/docker-compose.yml", "/opt/docker/parts/extra.yml")
    for empty in ("", "  ", "[]"):
        monkeypatch.setenv(PASSTHROUGH, empty)
        monkeypatch.setenv(FILES, empty)
        monkeypatch.setenv(PROJECT, "")
        s = Settings.from_env()
        assert (s.compose_env_passthrough, s.compose_files, s.compose_project) == ((), (), "")


@pytest.mark.parametrize("name,value,message", [
    (MODE, "off", f"{MODE} must be one of: isolated, inherit"),
    (MODE, "INHERITED", f"{MODE} must be one of"),
    (PASSTHROUGH, "TZ", f"{PASSTHROUGH} is not valid JSON"),
    (PASSTHROUGH, '{"TZ": 1}', f"{PASSTHROUGH} must be a JSON array"),
    (PASSTHROUGH, '[""]', f"{PASSTHROUGH}[0] must be a non-empty string"),
    (PASSTHROUGH, '["OK", 7]', f"{PASSTHROUGH}[1] must be a non-empty string"),
    (PASSTHROUGH, '["1ABC"]', f"{PASSTHROUGH}[0] must be an environment variable name"),
    (PASSTHROUGH, '["A-B"]', f"{PASSTHROUGH}[0] must be an environment variable name"),
    (PASSTHROUGH, '["A=B"]', f"{PASSTHROUGH}[0] must be an environment variable name"),
    (PASSTHROUGH, '["TZ", "A", "TZ"]', f"{PASSTHROUGH}[2] duplicates an earlier entry"),
    (PASSTHROUGH, '["LC_ALL"]', f"{PASSTHROUGH}[0] names LC_ALL, which the isolated environment sets itself"),
    (PASSTHROUGH, '["X", "GIT_SSH_COMMAND"]', f"{PASSTHROUGH}[1] names GIT_SSH_COMMAND"),
    (PASSTHROUGH, '["GIT_TERMINAL_PROMPT"]', f"{PASSTHROUGH}[0] names GIT_TERMINAL_PROMPT"),
    (PROJECT, "Zachs_Stack", f"{PROJECT} must be a Compose project name"),
    (PROJECT, "-stack", f"{PROJECT} must be a Compose project name"),
    (PROJECT, "_stack", f"{PROJECT} must be a Compose project name"),
    (PROJECT, "my stack", f"{PROJECT} must be a Compose project name"),
    (PROJECT, "st.ack", f"{PROJECT} must be a Compose project name"),
    (FILES, '"/opt/docker/docker-compose.yml"', f"{FILES} must be a JSON array"),
    (FILES, "[/opt/docker/docker-compose.yml]", f"{FILES} is not valid JSON"),
    (FILES, '["docker-compose.yml"]', f"{FILES}[0] must be an absolute path"),
    (FILES, '["./docker-compose.yml"]', f"{FILES}[0] must be an absolute path"),
    (FILES, '["/opt/docker/x.yml", "~/y.yml"]', f"{FILES}[1] must be an absolute path"),
    (FILES, '["/opt/../etc/compose.yml"]', f"{FILES}[0] must not contain '..'"),
    (FILES, '["/opt/docker/.."]', f"{FILES}[0] must not contain '..'"),
    (FILES, '["/opt/a\\u0000.yml"]', f"{FILES}[0] contains a control character"),
    (FILES, '["/opt/a\\n.yml"]', f"{FILES}[0] contains a control character"),
    (FILES, '["/opt/a\\u007f.yml"]', f"{FILES}[0] contains a control character"),
    (FILES, '["/opt/a.yml", "/opt//a.yml"]', f"{FILES}[1] duplicates an earlier entry"),
    (FILES, '["/opt/a.yml", "/opt/./a.yml"]', f"{FILES}[1] duplicates an earlier entry"),
    (FILES, '["/opt/docker/"]', f"{FILES}[0] must name a file"),
    (FILES, '[""]', f"{FILES}[0] must be a non-empty string"),
])
def test_invalid_values_fail_like_the_other_strict_settings(monkeypatch, name, value, message):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError) as exc:
        Settings.from_env()
    assert message in str(exc.value)


def test_errors_never_carry_the_value(monkeypatch, capsys):
    monkeypatch.setenv(FILES, '["relative-s3cr3t-value.yml"]')
    assert cli.main(["status", "--no-fetch"]) == 2
    err = capsys.readouterr().err
    assert f"configuration error: {FILES}[0] must be an absolute path" in err
    assert "s3cr3t" not in err
    monkeypatch.delenv(FILES)
    monkeypatch.setenv(PROJECT, "S3CR3T")
    assert cli.main(["update", "--no-prompt"]) == 2
    err = capsys.readouterr().err
    assert f"configuration error: {PROJECT} must be a Compose project name" in err and "S3CR3T" not in err


def test_settings_built_directly_are_strict_too(settings):
    for kw in ({"compose_env_mode": "both"}, {"compose_files": ["rel.yml"]}, {"compose_files": ("/a.yml", "/a.yml")},
               {"compose_project": "UP"}, {"compose_env_passthrough": ["LC_ALL"]},
               {"compose_env_passthrough": ["A", "A"]}):
        with pytest.raises(ConfigError):
            dataclasses.replace(settings, **kw)
    s = dataclasses.replace(settings, compose_files=["/x/./a.yml"], compose_env_passthrough=["A"])
    assert s.compose_files == ("/x/a.yml",) and s.compose_env_passthrough == ("A",)


def test_settings_may_come_from_the_env_file_but_values_only_from_the_process(tmp_path, monkeypatch):
    env_file = tmp_path / "controllerd.env"
    env_file.write_text(
        f"{MODE}=isolated\n"
        f"{PASSTHROUGH}='[\"PASSED\", \"FILE_ONLY\"]'\n"
        f"{FILES}='[\"/srv/stack/compose.yaml\"]'\n"
        "PASSED=from-the-file\nFILE_ONLY=from-the-file\nDOCKER_DEFAULT_PLATFORM=from-the-file\n"
    )
    monkeypatch.setenv("CONTROLLERD_ENV_FILE", str(env_file))
    monkeypatch.delenv(MODE)
    monkeypatch.setenv("PASSED", "from-the-process")
    s = Settings.from_env()
    assert (s.compose_env_mode, s.compose_env_passthrough, s.compose_files) == (
        "isolated", ("PASSED", "FILE_ONLY"), ("/srv/stack/compose.yaml",))
    env = Docker.from_settings(s).env()
    assert env["PASSED"] == "from-the-process"
    # Never exported from controllerd's own .env: not the pass-through
    # names, not allowlisted ones, not its settings.
    assert "FILE_ONLY" not in env and "DOCKER_DEFAULT_PLATFORM" not in env
    assert not [k for k in env if k.startswith("CONTROLLERD_")]


# -- the environment ------------------------------------------------------------------

def test_the_allowlist_is_one_documented_constant():
    assert composeenv.ISOLATED_NAMES == ALLOWLIST
    assert composeenv.FORCED == config.COMPOSE_ENV_FORCED == ("LC_ALL", "GIT_TERMINAL_PROMPT", "GIT_SSH_COMMAND")
    assert not set(composeenv.FORCED) & set(ALLOWLIST)
    # The docs moved from README.md to docs/ (docs pass): same assertion there.
    doc = (Path(__file__).resolve().parents[1] / "docs" / "compose-target.md").read_text()
    for name in (*ALLOWLIST, *composeenv.FORCED):
        assert f"`{name}`" in doc, f"docs/compose-target.md doesn't list {name}"


OUTSIDERS = {
    "TZ": "Europe/Paris", "HOSTNAME": "console", "LANG": "de_DE.UTF-8", "LC_CTYPE": "de_DE.UTF-8",
    "LC_ALL": "de_DE.UTF-8", "LANGUAGE": "de", "PYTHONPATH": "/x", "PYTHONHOME": "/y", "PYTHONUNBUFFERED": "1",
    "CONTROLLERD_GITHUB_TOKEN": "ghp_secret", "CONTROLLERD_DISCORD_WEBHOOK_URL": "https://hook.invalid/x",
    "GITHUB_TOKEN": "t0ken", "AWS_SECRET_ACCESS_KEY": "aws", "APP_DB_PASSWORD": "pw", "UNRELATED": "u",
    "PWD": "/somewhere/else",  # the process's own: Compose gets the compose directory's
}


def test_isolated_environment_is_exactly_the_allowlist_forced_values_and_passthrough(tmp_path, monkeypatch):
    for name in ALLOWLIST:
        monkeypatch.setenv(name, f"value of {name}")
    for name, value in OUTSIDERS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PASSED_THROUGH", "yes")
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    env = composeenv.environment("isolated", ("PASSED_THROUGH", "NOT_SET_ANYWHERE"), compose_dir=str(tmp_path))
    expected = {name: f"value of {name}" for name in ALLOWLIST}
    expected.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND="ssh -o BatchMode=yes", PASSED_THROUGH="yes",
                    PWD=os.path.realpath(tmp_path), **composeenv.NO_REMOTE_LOADERS)  # remote loaders off (s3c r3)
    assert env == expected
    for name in OUTSIDERS:
        assert name not in env or name in ("LC_ALL", "PWD")
    # Forced exactly as base_env() sets them (it keeps a process GIT_SSH_COMMAND).
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /root/.ssh/deploy -o BatchMode=yes")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    env = composeenv.environment("isolated", compose_dir=str(tmp_path))
    base = procs.base_env()
    assert {n: env[n] for n in composeenv.FORCED} == {n: base[n] for n in composeenv.FORCED}
    assert "PASSED_THROUGH" not in env  # only when named


def test_isolated_environment_with_little_set(tmp_path, monkeypatch):
    for name in ALLOWLIST:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    env = composeenv.environment("isolated", compose_dir=str(tmp_path))
    assert set(env) == {"PATH", "PWD", *composeenv.FORCED, *composeenv.NO_REMOTE_LOADERS}


@pytest.mark.parametrize("process_pwd", [None, "/", "/app"])
def test_inherit_is_base_env_with_pwd_the_compose_directory(process_pwd, settings, monkeypatch):
    """inherit: base_env() with PWD set to the compose directory, the value
    Compose would use itself when PWD is unset, whatever controllerd's own
    process has (none in the console; the helper's shell exports /app)."""
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.setenv("CONTROLLERD_SOMETHING", "x")
    if process_pwd is None:
        monkeypatch.delenv("PWD", raising=False)
    else:
        monkeypatch.setenv("PWD", process_pwd)
    settings.compose_dir.mkdir(parents=True, exist_ok=True)
    expected = {**procs.base_env(), "PWD": os.path.realpath(settings.compose_dir), **composeenv.NO_REMOTE_LOADERS}
    assert composeenv.environment("inherit", compose_dir=str(settings.compose_dir)) == expected
    assert Docker.from_settings(settings).env() == expected
    assert Docker(settings.compose_dir).env() == procs.base_env()  # tests' bare Docker: as before
    assert Docker.from_settings(isolated(settings)).env() == composeenv.environment(
        "isolated", compose_dir=str(settings.compose_dir))
    # A symlinked compose directory: the physical path, as os.Getwd() gives
    # it to a Compose that has no PWD.
    link = settings.compose_dir.parent / "compose-link"
    link.symlink_to(settings.compose_dir)
    assert composeenv.environment("inherit", compose_dir=str(link))["PWD"] == os.path.realpath(settings.compose_dir)


def test_git_keeps_base_env(settings, checkout, monkeypatch):
    """Only docker/compose get the policy's environment: git keeps base_env(),
    plus (stage 4a of issue #12) controllerd's protected git config overlay
    (gitpolicy.git_env: base_env() with GIT_CONFIG_COUNT/KEY_n/VALUE_n added);
    nothing of the Compose policy reaches git."""
    seen = []
    real = procs.subprocess.Popen

    def popen(*a, **kw):
        seen.append((list(a[0]), kw.get("env")))
        return real(*a, **kw)

    monkeypatch.setattr(procs.subprocess, "Popen", popen)
    monkeypatch.setenv("TZ", "Europe/Paris")
    s = isolated(settings, compose_files=["/srv/stack/compose.yaml"], check_images=False)
    docker = FakeDocker({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    adopt_fixture(s, docker)  # stage 3c: this selection adopted, so the check fetches and saves as before
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    ops.check(fetch=True)  # fetches and inspects the checkout
    Git(str(checkout)).rev("HEAD")
    gits = [env for argv, env in seen if argv[0] == "git"]
    # Stage 4a: was `env == procs.base_env()`; now exactly base_env() plus
    # the overlay entries, compared as strictly.
    overlay = {k: v for k, v in gitpolicy.git_env().items() if k.startswith("GIT_CONFIG_")}
    assert overlay["GIT_CONFIG_KEY_0"] == "transfer.credentialsInUrl"
    assert gits and all(env == {**procs.base_env(), **overlay} for env in gits)
    assert all(env["TZ"] == "Europe/Paris" for env in gits)


def test_every_docker_command_gets_the_policy_environment(tmp_path, monkeypatch):
    compose = tmp_path / "compose"
    compose.mkdir()
    files = (str(compose / "docker-compose.yml"),)
    monkeypatch.setenv("PASSED", "1")
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.setenv("CONTROLLERD_COMPOSE_FILES", json.dumps(files))  # handed to the helper by name
    d = Docker(compose, ComposeTarget("isolated", ("PASSED",), "stack", files))
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files=files[0])]).install(monkeypatch)
    lines = []
    d.compose_env()
    d.compose_services()
    d.running()
    d.active(oneoff=True)
    d.images(["stack-app-1"])
    d.container_info(["stack-app-1"])
    d.image_details(["x/app:1"])
    d.own_image()
    d.verify_target(["app"])
    d.pull(["app"], lines.append)
    d.up_no_deps(["app"], lines.append, scales={"app": 1})
    d.build_no_cache(["app"], lines.append)
    d.up_build(["app"], lines.append)
    daemon.run_code = 125  # a failed launch: reconciled by inspect
    d.run_detached(["--name", "helper-1", "-e", "CONTROLLERD_COMPOSE_FILES", "img"], lines.append)
    daemon.interrupt_run = True  # interrupted: removed with rm -f
    with pytest.raises(KeyboardInterrupt):
        d.run_detached(["--name", "helper-2", "img"], lines.append)
    expected = composeenv.environment("isolated", ("PASSED",), compose_dir=str(compose))
    assert expected["PWD"] == os.path.realpath(compose)
    assert "TZ" not in expected and expected["PASSED"] == "1"
    seen = set()
    for kind, argv, cwd, env in daemon.calls:
        seen.add(" ".join(argv[:3]))
        if argv[:3] == ["docker", "run", "-d"] and "helper-1" in argv:
            # `-e NAME` reads the value from the client: that one is added.
            assert env == {**expected, "CONTROLLERD_COMPOSE_FILES": json.dumps(files)}, argv
        else:
            assert env == expected, argv
        if argv[:2] == ["docker", "compose"]:
            assert cwd == str(compose)
    for what in ("docker compose -p", "docker inspect stack-app-1", "docker inspect --type", "docker image inspect",
                 "docker inspect --format", "docker ps -a", "docker run -d", "docker inspect -f", "docker rm -f"):
        assert any(s.startswith(what) for s in seen), (what, seen)
    assert daemon.kinds().count("stream") == 4
    # No value of the environment is ever logged.
    assert not [line for line in lines if "Europe/Paris" in line or "PASSED=" in line]


def test_launch_env_matches_inherit_mode_for_named_variables(settings, monkeypatch):
    monkeypatch.setenv("CONTROLLERD_X", "x")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    args = ["--name", "h", "-e", "CONTROLLERD_X", "-e", "LC_ALL", "-e", "A=literal", "img"]
    inherit = Docker.from_settings(settings).launch_env(args)
    assert inherit == {**procs.base_env(), "PWD": os.path.realpath(settings.compose_dir),
                       **composeenv.NO_REMOTE_LOADERS}
    env = Docker.from_settings(isolated(settings, compose_files=["/s/c.yml"])).launch_env(args)
    for name in ("CONTROLLERD_X", "LC_ALL"):
        assert env[name] == inherit[name]  # what the helper container gets either way
    assert "A" not in env and "TZ" not in env


# -- -p/-f on every compose command -----------------------------------------------------

def _compose_calls(d, daemon, monkeypatch, verify=True):
    lines = []
    d.compose_env()
    d.compose_services()
    d.running()
    d.active(oneoff=True)
    if verify:
        d.verify_target(["app"])
    d.pull(["app"], lines.append)
    d.up_no_deps(["app"], lines.append)
    d.build_no_cache(["app"], lines.append)
    d.up_build(["app"], lines.append)
    return [(argv, cwd, env) for _k, argv, cwd, env in daemon.calls if argv[:2] == ["docker", "compose"]], lines


def test_project_and_files_on_every_compose_command(tmp_path, monkeypatch):
    compose = tmp_path / "compose"
    compose.mkdir()
    files = (str(tmp_path / "stack" / "docker-compose.yml"), str(tmp_path / "stack" / "extra.yml"))
    d = Docker(compose, ComposeTarget("isolated", (), "proj", files))
    daemon = Daemon(project="proj", containers=[
        container("proj-app-1", "app", project="proj", working_dir=tmp_path / "stack", config_files=",".join(files))
    ]).install(monkeypatch)
    calls, lines = _compose_calls(d, daemon, monkeypatch)
    prefix = ["docker", "compose", "-p", "proj", "-f", files[0], "-f", files[1], "--profile", "*"]
    assert len(calls) >= 10
    for argv, cwd, _env in calls:
        assert argv[:len(prefix)] == prefix and cwd == str(compose)
    subs = [argv[len(prefix):] for argv, _, _ in calls]
    assert ["pull", "--policy", "always", "--", "app"] in subs
    # Every `up` passes --remove-orphans=false (review round 3: controllerd
    # never lets Compose remove orphans), and, from stage 3d, `--scale` for
    # the replicas each service runs now (proj-app-1: one), so none is
    # scaled back to the compose file's count.
    assert ["up", "-d", "--no-deps", "--pull", "never", "--scale", "app=1", "--remove-orphans=false", "--",
            "app"] in subs
    assert ["build", "--no-cache", "--", "app"] in subs
    assert ["up", "-d", "--build", "--scale", "app=1", "--remove-orphans=false", "--", "app"] in subs
    assert ["config", "--format", "json"] in subs and ["config", "--environment"] in subs
    logged = [line for line in lines if line.startswith("$ ")]
    assert len(logged) == 4
    assert all(line.startswith(f"$ cd {compose} && " + " ".join(prefix) + " ") for line in logged)


def test_unset_selection_keeps_todays_argv_cwd_and_environment(settings, monkeypatch):
    """The owner's configuration (inherit, no project or files): byte for
    byte what a bare Docker (the code before this change) runs, except that
    the environment has PWD set to the compose directory: the value Compose
    used itself when PWD was unset (toProjectOptions' PWD=os.Getwd(), in
    the compose directory), as the console, started without a shell, has
    none."""
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.delenv("PWD", raising=False)
    compose = settings.compose_dir
    compose.mkdir(parents=True, exist_ok=True)
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files=compose / "x.yml")])
    daemon.install(monkeypatch)
    ours, our_lines = _compose_calls(Docker.from_settings(settings), daemon, monkeypatch)
    verify = ours[5:6]
    daemon.calls.clear()
    bare, before_lines = _compose_calls(Docker(compose), daemon, monkeypatch, verify=False)
    assert all("PWD" not in env for _argv, _cwd, env in bare)
    with_pwd = {"PWD": os.path.realpath(compose), **composeenv.NO_REMOTE_LOADERS}  # and remote loaders off (s3c r3)
    before = [(argv, cwd, {**env, **with_pwd}) for argv, cwd, env in bare]
    # Reads, then the target check's compose read, then the actions, each
    # right after a fresh check of the labels (the same read). The working
    # directory comes from the env files compose reads before choosing its
    # files, not from `config --environment` (review round 2, finding 4).
    reads = [["config", "--format", "json"]]
    assert [c[0][4:] for c in verify] == reads
    # (+1 read per action: the guard's labels; +1 per `up`: its last check
    # reads the config again right before it starts, stage 3d review round 2.)
    assert len(ours) == len(before) + 1 + 1 * 4 + 2 == 16
    assert ours[:5] == before[:5]

    # Stage 3d, the one deliberate difference: every `up` that verified its
    # target also passes `--scale` for the replicas running now (here
    # stack-app-1: app=1, counted right before it starts, before only the
    # binding's re-check, stage 3d review round 6); a bare
    # Docker checks nothing, so passes none.
    def scaled(argv):
        if argv[4:5] != ["up"]:
            return argv
        at = argv.index("--remove-orphans=false")
        return [*argv[:at], "--scale", "app=1", *argv[at:]]

    at = 6
    for i in range(4):
        argv, cwd, env = before[5 + i]
        late = reads if argv[4:5] == ["up"] else []  # an up's last check: the config again
        assert [c[0][4:] for c in ours[at:at + 1 + len(late)]] == reads + late
        at += 1 + len(late)
        assert ours[at] == (scaled(argv), cwd, env)
        at += 1
    assert at == len(ours)
    # The command's line is logged before the last read (the replicas,
    # counted right before the start: stage 3d review round 1), so with a
    # placeholder where --scale goes, a bare Docker's too; nothing is logged
    # once it started (review round 3: Ops logs the values after it ended).
    assert our_lines == before_lines
    ups = [line for line in our_lines if " up " in line]
    assert len(ups) == 2 and all(f" {dockerctl.SCALE_PLACEHOLDER} --remove-orphans=false -- app" in line
                                 for line in ups), ups
    for argv, cwd, env in ours:
        assert argv[:4] == ["docker", "compose", "--profile", "*"] and cwd == str(compose)
        assert env == {**procs.base_env(), **with_pwd}
    # The actions, exactly. The one deliberate change from the argv before
    # this stage: every `up` passes --remove-orphans=false (review round 3:
    # controllerd never lets Compose remove orphans, whatever
    # COMPOSE_REMOVE_ORPHANS says).
    assert [c[0][4:] for c in before[5:]] == [
        ["pull", "--policy", "always", "--", "app"],
        ["up", "-d", "--no-deps", "--pull", "never", "--remove-orphans=false", "--", "app"],
        ["build", "--no-cache", "--", "app"],
        ["up", "-d", "--build", "--remove-orphans=false", "--", "app"],
    ]


# -- isolated without files: refused before anything ------------------------------------

def _refusal_setup(settings, checkout, upstream, docker_for, off_default=False):
    s = isolated(settings)
    store = Store(s.data_dir)
    store.save_snapshot({"repos": [], "skipped": []})
    upstream.push("app/x.txt", "new\n")
    if off_default:
        git(checkout, "switch", "-q", "-c", "feature")
    docker = docker_for()
    lines = []
    ops = Ops(s, store, lines.append, docker=docker)
    repo = ops.find(str(checkout))  # discovery: a read, allowed
    before = (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "refs/remotes/origin/main"),
              git(checkout, "branch", "--show-current"), data_files(s.data_dir))
    return s, ops, repo, docker, before


@pytest.mark.parametrize("action", ["update", "switch", "build", "update_all", "pull_images", "self_update"])
def test_isolated_without_files_refuses_before_any_git_or_compose_change(
        action, settings, checkout, upstream, docker_for):
    s, ops, repo, docker, before = _refusal_setup(settings, checkout, upstream, docker_for,
                                                  off_default=action == "switch")
    call = {
        "update": lambda: ops.update(repo), "switch": lambda: ops.switch(repo), "build": lambda: ops.build(repo),
        "update_all": ops.update_all, "pull_images": lambda: ops.pull_images("postgres:16"),
        "self_update": lambda: ops._self_update(repo),
    }[action]
    with pytest.raises(TargetRefusal) as exc:
        call()
    msg = str(exc.value)
    assert "CONTROLLERD_COMPOSE_FILES" in msg and "CONTROLLERD_COMPOSE_ENV_MODE=inherit" in msg
    assert exc.value.changed is False
    after = (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "refs/remotes/origin/main"),
             git(checkout, "branch", "--show-current"), data_files(s.data_dir))
    assert after == before  # no fetch, merge or switch; no record, snapshot or state write
    assert docker.builds == [] and docker.no_cache_builds == [] and docker.detached == []
    assert getattr(docker, "verified", []) == []


def test_isolated_without_files_check_is_blocked(settings, checkout, docker_for):
    """Stage 3c: rewritten to the new contract. Isolated without FILES may
    not act, so `adopt --confirm` refuses it (its target checks refuse) and
    it is never bound: the selection differs from the binding the fixture
    adopted (inherit), and checks are blocked (the owner's "narrow blocked
    checks" decision, issue #12: no repo read, nothing fetched or saved).
    Before 3c this check fetched and saved its snapshot."""
    s = isolated(settings, check_images=False)
    before = data_files(s.data_dir)
    fetched = (checkout / ".git" / "FETCH_HEAD").exists()
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker_for())
    with pytest.raises(CheckBlocked, match="doesn't match its binding"):
        ops.check(fetch=True)
    assert ops.binding_verdict.state == "mismatched"
    assert data_files(s.data_dir) == before and Store(s.data_dir).snapshot() is None
    assert (checkout / ".git" / "FETCH_HEAD").exists() == fetched


def test_docker_refuses_compose_actions_without_files_even_if_called_directly(tmp_path, monkeypatch):
    d = Docker(tmp_path, ComposeTarget("isolated"))
    daemon = Daemon().install(monkeypatch)
    for call in (lambda: d.pull(["app"], print), lambda: d.up_no_deps(["app"], print),
                 lambda: d.up_build(["app"], print), lambda: d.build_no_cache(["app"], print),
                 lambda: d.verify_target(["app"])):
        with pytest.raises(TargetRefused, match="CONTROLLERD_COMPOSE_ENV_MODE=inherit"):
            call()
    assert daemon.calls == []


@pytest.mark.parametrize("args", [["update", "--no-prompt"], ["build", "stack"], ["switch", "stack", "--yes"],
                                  ["pull", "postgres:16", "--yes"]])
def test_cli_refuses_before_any_git_or_docker_command(args, monkeypatch, capsys):
    """The conftest docker stub fails the test on any docker call."""
    monkeypatch.setenv(MODE, "isolated")
    data = Path(os.environ["CONTROLLERD_DATA_DIR"])
    assert cli.main(args) == 1
    err = capsys.readouterr()
    text = err.out + err.err
    assert "CONTROLLERD_COMPOSE_FILES" in text and "CONTROLLERD_COMPOSE_ENV_MODE=inherit" in text
    assert data_files(data) == {} or set(data_files(data)) <= {"run.lock"}


def test_console_jobs_report_the_refusal_without_a_refresh(settings, checkout, upstream, docker_for, monkeypatch):
    from controllerd import web

    s, _ops, _repo, docker, _before = _refusal_setup(settings, checkout, upstream, docker_for)
    console = web.Console(s, ops_factory=lambda ctx: Ops(s, Store(s.data_dir), ctx.log, docker=docker, cancel=ctx.cancel))
    before = data_files(s.data_dir)
    refreshed = []
    monkeypatch.setattr(console, "_refresh_after", lambda *a: refreshed.append(a))
    monkeypatch.setattr(console, "_refresh_images_after", lambda *a: refreshed.append(a))
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    for fn in (console.job_repo("update", str(checkout)), console.job_repo("build", str(checkout)),
               console.job_update_all, console.job_image("postgres:16")):
        with pytest.raises(TargetRefusal):
            fn(ctx)
    assert refreshed == []
    assert data_files(s.data_dir) == before


# -- the live containers must match the selection ---------------------------------------

def _target_dirs(tmp_path):
    compose = tmp_path / "docker"
    compose.mkdir()
    top = compose / "docker-compose.yml"
    top.write_text("services: {}\n")
    return compose, top


def _verify(tmp_path, monkeypatch, target, containers, services=("app",), project="stack", environment=""):
    d = Docker(tmp_path / "docker", target)  # (made by _target_dirs)
    daemon = Daemon(project=project, containers=containers, environment=environment).install(monkeypatch)
    d.verify_target(list(services))
    return d, daemon


def test_matching_labels_with_files_pass(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    target = ComposeTarget("isolated", (), "stack", (str(top),))
    d, daemon = _verify(tmp_path, monkeypatch, target, [
        container("stack-app-1", "app", working_dir=compose, config_files=top),
        container("stack-app-2", "app", working_dir=compose, config_files=top),  # a replica, any state
        container("stack-db-1", "db", working_dir="/elsewhere", config_files="/elsewhere/x.yml"),  # not acted on
    ])
    assert d._verified == frozenset({"app"})
    compose_reads = [argv for _k, argv, _c, _e in daemon.calls if argv[:2] == ["docker", "compose"]]
    assert compose_reads == [["docker", "compose", "-p", "stack", "-f", str(top), "--profile", "*", "config",
                              "--format", "json"]]  # with FILES set, COMPOSE_FILE doesn't count


def test_wrong_working_dir_refuses(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    target = ComposeTarget("isolated", (), "", (str(top),))
    with pytest.raises(TargetRefused) as exc:
        _verify(tmp_path, monkeypatch, target, [container("stack-app-1", "app", working_dir="/srv/old",
                                                          config_files=top)])
    msg = str(exc.value)
    assert "container stack-app-1 (service app)" in msg and "com.docker.compose.project.working_dir" in msg
    assert "is /srv/old, expected " + os.path.realpath(compose) in msg and "CONTROLLERD_COMPOSE_FILES" in msg
    # What the action had changed is the caller's to say (ops.TargetRefusal).
    assert "nothing was changed" not in msg and "nothing was changed" in str(TargetRefusal(msg))


def test_missing_working_dir_label_refuses(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    with pytest.raises(TargetRefused, match="has no com.docker.compose.project.working_dir label"):
        _verify(tmp_path, monkeypatch, ComposeTarget("inherit"),
                [container("stack-app-1", "app", working_dir=None, config_files=top)])


def test_wrong_config_files_with_files_set_refuses(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    extra = compose / "extra.yml"
    target = ComposeTarget("isolated", (), "", (str(top), str(extra)))
    for found in (str(top), f"{extra},{top}", ""):
        with pytest.raises(TargetRefused) as exc:
            _verify(tmp_path, monkeypatch, target, [container("stack-app-1", "app", working_dir=compose,
                                                              config_files=found)])
        msg = str(exc.value)
        assert "com.docker.compose.project.config_files" in msg and f"expected {top},{extra}" in msg
    _verify(tmp_path, monkeypatch, target, [container("stack-app-1", "app", working_dir=compose,
                                                      config_files=f"{top},{extra}")])


def test_files_compare_canonically(tmp_path, monkeypatch):
    """A selection through a symlinked directory matches labels compose wrote
    with the real paths (and the other way round)."""
    compose, top = _target_dirs(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(compose)
    target = ComposeTarget("isolated", (), "", (str(link / "docker-compose.yml"),))
    _verify(tmp_path, monkeypatch, target, [container("stack-app-1", "app", working_dir=compose, config_files=top)])
    target = ComposeTarget("isolated", (), "", (str(top),))
    _verify(tmp_path, monkeypatch, target, [container("stack-app-1", "app", working_dir=link, config_files=top)])
    # The other way round for config_files too: started through the link,
    # FILES names the real path (the label is canonicalised as well).
    _verify(tmp_path, monkeypatch, target, [
        container("stack-app-1", "app", working_dir=link, config_files=link / "docker-compose.yml")])
    extra = compose / "extra.yml"
    extra.write_text("services: {}\n")
    target = ComposeTarget("isolated", (), "", (str(top), str(extra)))
    _verify(tmp_path, monkeypatch, target, [container(
        "stack-app-1", "app", working_dir=compose, config_files=f"{link / 'docker-compose.yml'},{extra}")])
    with pytest.raises(TargetRefused, match="config_files"):  # another order is another selection
        _verify(tmp_path, monkeypatch, target, [container(
            "stack-app-1", "app", working_dir=compose, config_files=f"{extra},{link / 'docker-compose.yml'}")])


def test_direct_include_labels_pass_without_files(tmp_path, monkeypatch):
    """The owner's tfd_mongo: started directly from an included file, so its
    config_files label names that file; with FILES unset that is diagnostic only."""
    compose, top = _target_dirs(tmp_path)
    containers = [container("tfd_mongo", "tfd_mongo", project="zachs_stack", working_dir=compose,
                            config_files=compose / "tfd.yml"),
                  container("app", "app", project="zachs_stack", working_dir=compose, config_files=top)]
    d, _ = _verify(tmp_path, monkeypatch, ComposeTarget("inherit"), containers, services=("tfd_mongo", "app"),
                   project="zachs_stack")
    assert d._verified == frozenset({"tfd_mongo", "app"})


def test_foreign_project_with_the_same_service_and_directory_refuses(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    target = ComposeTarget("inherit", (), "stack2", ())
    with pytest.raises(TargetRefused) as exc:
        _verify(tmp_path, monkeypatch, target, [
            container("zachs_stack-app-1", "app", project="zachs_stack", working_dir=compose, config_files=top),
        ], project="stack2")
    msg = str(exc.value)
    assert "belongs to Compose project 'zachs_stack'" in msg and "resolves to project 'stack2'" in msg
    assert "CONTROLLERD_COMPOSE_PROJECT=zachs_stack" in msg


def test_other_projects_elsewhere_and_one_offs_are_left_out(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    _verify(tmp_path, monkeypatch, ComposeTarget("inherit"), [
        container("other-app-1", "app", project="other", working_dir="/srv/other", config_files="/srv/other/c.yml"),
        container("stack-app-run-1", "app", working_dir="/somewhere", config_files="/somewhere/c.yml", oneoff="True"),
        container("stack-app-1", "app", working_dir=compose, config_files=top),
    ])


def test_a_service_without_a_container_is_fine(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    d, _ = _verify(tmp_path, monkeypatch, ComposeTarget("isolated", (), "", (str(top),)),
                   [container("stack-db-1", "db", working_dir=compose, config_files=top)], services=("app", "new"))
    assert d._verified == frozenset({"app", "new"})


def test_what_cannot_be_read_refuses(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    target = ComposeTarget("isolated", (), "", (str(top),))
    good = [container("stack-app-1", "app", working_dir=compose, config_files=top)]
    d = Docker(compose, target)
    daemon = Daemon(containers=good).install(monkeypatch)
    daemon.config_code = 1
    with pytest.raises(TargetRefused, match="docker compose config failed"):
        d.verify_target(["app"])
    daemon.config_code = 0
    daemon.project = ""
    with pytest.raises(TargetRefused, match="reported no project name"):
        d.verify_target(["app"])
    daemon.project = "stack"
    daemon.inspect_error = "Error response from daemon: connection reset"
    with pytest.raises(TargetRefused, match="docker inspect failed"):
        d.verify_target(["app"])
    assert d._verified is None
    # A container removed between ps and inspect: just gone. (Round 14: the
    # docker CLI names the ID it was asked for; the error must name a listed one.)
    daemon.inspect_error = "Error: No such container: stack-app-1-id"
    d.verify_target(["app"])
    assert d._verified == frozenset({"app"})


def test_docker_runs_no_compose_action_its_services_were_not_verified_for(tmp_path, monkeypatch):
    compose, top = _target_dirs(tmp_path)
    d = Docker(compose, ComposeTarget("isolated", (), "", (str(top),)))
    daemon = Daemon(containers=[container("stack-app-1", "app", working_dir=compose, config_files=top)])
    daemon.install(monkeypatch)
    with pytest.raises(TargetRefused, match="were not checked against the Compose selection"):
        d.up_build(["app"], print)
    d.verify_target(["app", "db"])
    assert d.up_build(["app"], print) == 0 and d.pull(["db", "app"], print) == 0
    with pytest.raises(TargetRefused, match="web were not checked"):
        d.up_build(["app", "web"], print)
    with pytest.raises(TargetRefused):  # a failed check leaves nothing verified
        daemon.containers = [container("stack-app-1", "app", working_dir="/x", config_files=top)]
        d.verify_target(["app"])
    with pytest.raises(TargetRefused, match="were not checked"):
        d.up_build(["app"], print)
    assert daemon.kinds().count("stream") == 2


# -- every action checks before it changes anything -----------------------------------

class Mismatched(FakeDocker):
    """verify_target refuses from its nth call on (a label mismatch)."""

    refuse_from = 1

    def verify_target(self, services, also=()):
        super().verify_target(services, also)
        if len(self.verified) >= self.refuse_from:
            raise TargetRefused("the Compose selection doesn't match the running stack: "
                                "container stack-app-1 (service app): label com.docker.compose.project.working_dir "
                                "is /srv/old, expected /opt/docker")


def test_update_checks_the_labels_before_fetching(settings, checkout, upstream, docker_for):
    upstream.push("app/x.txt", "new\n")
    docker = Mismatched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    repo = ops.find(str(checkout))
    head, remote = git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "refs/remotes/origin/main")
    with pytest.raises(TargetRefusal, match="working_dir is /srv/old") as exc:
        ops.update(repo)
    assert exc.value.changed is False
    assert (git(checkout, "rev-parse", "HEAD"), git(checkout, "rev-parse", "refs/remotes/origin/main")) == (head, remote)
    # Nothing written (the binding the fixture adopted, stage 3c, unchanged).
    assert docker.builds == [] and adoption_kept(settings.data_dir, data_files(settings.data_dir)) == {}


def test_build_checks_selected_services_and_dependencies_before_any_record(settings, checkout, upstream, docker_for):
    docker = docker_for(deps={"web": ["app"]})
    store = Store(settings.data_dir)
    ops = Ops(settings, store, lambda _l: None, docker=docker)
    repo = ops.find(str(checkout))
    assert ops.build(repo, ["web"]) is True
    assert docker.verified[-1] == ["app", "web"]  # what `up --build web` starts along too
    # A refusal at that point: no incomplete marker, no record, no build.
    state = data_files(settings.data_dir)
    bad = Mismatched(docker.services, deps={"web": ["app"]})
    ops = Ops(settings, store, lambda _l: None, docker=bad)
    with pytest.raises(TargetRefusal) as exc:
        ops.build(ops.find(str(checkout)), ["web"])
    assert exc.value.changed is False and bad.builds == []
    assert data_files(settings.data_dir) == state


def test_a_refusal_after_the_merge_says_something_changed(settings, checkout, upstream, docker_for):
    sha = upstream.push("app/x.txt", "new\n")
    docker = Mismatched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    docker.refuse_from = 2  # passes before the fetch, refuses right before the build
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal) as exc:
        ops.update(ops.find(str(checkout)))
    assert exc.value.changed is True and git(checkout, "rev-parse", "HEAD") == sha
    assert docker.builds == []
    assert not (settings.data_dir / "state.json").exists()  # no incomplete marker, no record


def test_console_job_refused_after_the_merge_refreshes(settings, checkout, upstream, monkeypatch):
    from controllerd import web

    upstream.push("app/x.txt", "new\n")
    docker = Mismatched({"app": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    docker.refuse_from = 2
    console = web.Console(settings, ops_factory=lambda ctx: Ops(settings, Store(settings.data_dir), ctx.log,
                                                                docker=docker, cancel=ctx.cancel))
    refreshed = []
    monkeypatch.setattr(console, "_refresh_after", lambda *a: refreshed.append(a))
    ctx = types.SimpleNamespace(log=lambda _l: None, cancel=procs.CancelToken(), job=None)
    with pytest.raises(TargetRefusal):
        console.job_repo("update", str(checkout))(ctx)
    assert len(refreshed) == 1  # the checkout moved: the dashboard must show it


def test_pull_checks_before_the_pull_and_again_before_up(settings):
    from test_images import OLD, ImageDocker, details

    run = {"a_c": details("sha256:m", "mariadb", OLD)}
    docker = ImageDocker({"a": "mariadb:10.11"}, run)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    assert ops.pull_images("mariadb:10.11") is True
    assert docker.verified == [["a"], ["a"]] and docker.pulls == [["a"]] and docker.ups == [["a"]]

    class Refusing(ImageDocker):
        def verify_target(self, services):
            raise TargetRefused("label mismatch")

    docker = Refusing({"a": "mariadb:10.11"}, run)
    ops = Ops(settings, Store(settings.data_dir), lambda _l: None, docker=docker)
    with pytest.raises(TargetRefusal, match="label mismatch"):
        ops.pull_images("mariadb:10.11")
    assert docker.pulls == [] and docker.ups == []


def test_self_update_checks_the_console_before_launching_the_helper(settings, checkout, docker_for):
    s = dataclasses.replace(settings, in_container=True)
    docker = Mismatched({"controllerd": {"context": str(checkout / "app"), "dockerfile": "Dockerfile"}})
    ops = Ops(s, Store(s.data_dir), lambda _l: None, docker=docker)
    repo = ops.find(str(checkout))
    logs = s.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    for i in range(12):  # more than the rotation keeps: none removed by a refusal
        (logs / f"self-update-2026010{i:02d}.log").write_text("x")
    before = data_files(s.data_dir)
    with pytest.raises(TargetRefusal):
        ops.build(repo, ["controllerd"])
    assert docker.verified == [["controllerd"]] and docker.detached == []
    assert data_files(s.data_dir) == before


# -- the self-update helper ------------------------------------------------------------

def test_helper_gets_the_compose_settings_by_name_with_its_argv_unchanged(tmp_path, monkeypatch):
    from compat import layout
    from compat._golden import load
    from compat.test_compat_data import data_settings

    golden = load("helper.json")
    root = tmp_path / "deploy"
    paths = layout.make_deployment(root)
    files = [str(root / "compose" / "docker-compose.yml")]
    settings = data_settings(root, in_container=True, repo_root=paths["opt"], compose_env_mode="isolated",
                             compose_files=files, compose_project="stack", compose_env_passthrough=["APP_ARG"])
    values = {MODE: "isolated", FILES: json.dumps(files), PROJECT: "stack", PASSTHROUGH: '["APP_ARG"]',
              "APP_ARG": "build-arg-value"}
    for k, v in {**paths["env"], **values}.items():
        monkeypatch.setenv(k, v)
    for clean, key in ((False, "plain"), (True, "require_clean")):
        argv, passed = layout.helper_argv(settings, str(paths["stack"]), require_clean=clean)
        assert layout.normalize(argv, root) == golden[key]  # the golden is unchanged
        assert set(values) <= set(passed)  # by name only: no value on the command line
        assert not [a for a in argv if any(v in a for v in ("isolated", "build-arg-value", '["APP_ARG"]'))]
    # docker run -e NAME takes each value from the client's environment: the
    # launch's environment carries them, even in isolated mode.
    docker = Docker.from_settings(settings)
    env = docker.launch_env(["--name", "h", *[a for n in passed for a in ("-e", n)], "img"])
    assert {k: env[k] for k in values} == values
    assert "TZ" not in docker.env() and "APP_ARG" in docker.env()


def test_the_helpers_own_build_applies_the_same_policy(monkeypatch, capsys):
    """What the helper's process sees (the variables the console passed by
    name) gives it the same Docker policy; without FILES it refuses."""
    files = ["/srv/stack/docker-compose.yml"]
    monkeypatch.setenv(MODE, "isolated")
    monkeypatch.setenv(FILES, json.dumps(files))
    monkeypatch.setenv(PROJECT, "stack")
    monkeypatch.setenv(PASSTHROUGH, '["APP_ARG"]')
    monkeypatch.setenv("APP_ARG", "v")
    monkeypatch.setenv("TZ", "Europe/Paris")
    s = Settings.from_env()
    ops = Ops(s, Store(s.data_dir), lambda _l: None)
    assert isinstance(ops.docker, Docker)
    assert ops.docker.target == ComposeTarget("isolated", ("APP_ARG",), "stack", tuple(files))
    assert ops.docker.env() == composeenv.environment("isolated", ("APP_ARG",), compose_dir=str(s.compose_dir))
    assert ops.docker.env()["APP_ARG"] == "v" and "TZ" not in ops.docker.env()
    assert ops.docker.compose_argv() == ["docker", "compose", "-p", "stack", "-f", files[0], "--profile", "*"]
    # A helper without FILES (isolated by default) refuses before any docker command.
    monkeypatch.delenv(FILES)
    code = cli.main(["build", "--services=controllerd", "--helper=controllerd-self-update-x", "--", "stack"])
    out = capsys.readouterr()
    assert code == 1 and "CONTROLLERD_COMPOSE_FILES" in out.out + out.err


def test_production_code_builds_docker_from_settings():
    """Docker(...) itself appears only in dockerctl (from_settings) and the
    owner audit's fallback for older revisions."""
    import re

    root = Path(__file__).resolve().parents[1]
    hits = []
    sources = [*sorted((root / "src" / "controllerd").glob("*.py")), *sorted((root / "tools").glob("*.py")),
               *sorted((root / "qualification").rglob("*.py"))]
    for path in sources:
        if path.name == "dockerctl.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"(?<![\w.])Docker\(", line) and not line.lstrip().startswith("#"):
                hits.append(f"{path.relative_to(root)}:{n}")
    assert [h.split(":")[0] for h in hits] == ["tools/owner_audit_child.py"], hits
