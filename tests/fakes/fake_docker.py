#!/usr/bin/env python3
"""A fake `docker` executable for subprocess tests (stdlib only).

Installed on PATH as `docker` by a wrapper script (see install()). It never
talks to a daemon: it replays canned answers from FAKE_DOCKER_DIR and appends
every call to FAKE_DOCKER_LOG (one JSON line: argv and cwd).

Read-only commands it answers:
  docker --version | docker version ...      a fixed fake version
  docker compose [--profile *] version        a fixed fake version
  docker compose [-p P] [-f F]... [--profile *] ...   (the same answers; -p sets config's "name")
  docker compose [--profile *] config --format json   <dir>/config.json
  docker compose [--profile *] config --environment   <dir>/environment.txt
  docker compose [--profile *] config --format json --no-env-resolution
                                              <dir>/config-no-env.json, else config.json
                                              (FAKE_DOCKER_NO_ENV_RESOLUTION=unknown: an unknown flag)
  docker info --format INFO_ID_FORMAT         <dir>/daemon-id, else DAEMON_ID
  docker compose [--profile *] ps [--all|--no-trunc] --format json   <dir>/ps.json
  docker ps -a -q --no-trunc [--filter label=KEY[=VALUE]]...
                                              Ids of the <dir>/inspect.json items carrying all those labels
                                              (every item without a filter)
  docker ps --no-trunc --filter label=... [...] --format PS_FORMAT
                                              the same, running ones only: "ID project service"
  docker inspect [--type container] [--] NAME|ID...   matching items of <dir>/inspect.json
  docker inspect --format/-f TEMPLATE NAME            {{.Image}} / {{.State.Status}} only
  docker image inspect [--] ID|TAG...                 matching items of <dir>/images.json

  docker run --rm [--network none] --name <...>-envprobe ... IMAGE ARGS...
                                              the self-update helper's environment probe,
                                              run for real through the host's /bin/sh (probe())

Changing commands (compose up/build/pull, run, rm) are answered (exit 0,
logged) only with FAKE_DOCKER_MUTATIONS=1. Anything else exits 97.

FAKE_DOCKER_SLEEP="<word>:<seconds>" sleeps before answering a call whose
argv contains <word> (for cancellation tests); FAKE_DOCKER_PIDS, if set, is
a file the fake appends its pid to.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

REFUSED = 97
VERSION = "0.0.0-fake"
DAEMON_ID = "FAKE:DAEMON:0000"
INFO_ID_FORMAT = "{{json .ID}}"  # dockerctl.Docker.daemon_id's template


def _dir() -> str:
    d = os.environ.get("FAKE_DOCKER_DIR", "")
    if not d:
        sys.stderr.write("fake docker: FAKE_DOCKER_DIR is not set\n")
        sys.exit(REFUSED)
    return d


def _read(name: str, default: str = "") -> str:
    path = os.path.join(_dir(), name)
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return default


def _refuse(argv) -> int:
    sys.stderr.write("fake docker refuses: docker " + " ".join(argv) + "\n")
    return REFUSED


def _strip_profiles(args):
    """The compose subcommand and its arguments: the global options before it
    (--profile, and the -p/-f a configured selection adds) are dropped."""
    out, i = [], 0
    while i < len(args):
        if not out and args[i] in ("--profile", "-p", "-f") and i + 1 < len(args):
            i += 2
            continue
        out.append(args[i])
        i += 1
    return out


def _project(args):
    """The -p value given before the compose subcommand ('' if none)."""
    i = 0
    while i + 1 < len(args) and args[i] in ("--profile", "-p", "-f"):
        if args[i] == "-p":
            return args[i + 1]
        i += 2
    return ""


def _compose(args, argv) -> int:
    project = _project(args)
    args = _strip_profiles(args)
    if not args:
        return _refuse(argv)
    sub, rest = args[0], args[1:]
    if sub == "version":
        print(VERSION if "--short" in rest else f"Docker Compose version v{VERSION}")
        return 0
    if sub == "config" and rest == ["--format", "json"]:
        text = _read("config.json", "{}")
        if project:  # -p names the project, as compose reports it
            text = json.dumps({**json.loads(text), "name": project})
        sys.stdout.write(text)
        return 0
    if sub == "config" and rest == ["--format", "json", "--no-env-resolution"]:
        # Stage 3c (binding.py): the services' env_file paths, unresolved.
        if os.environ.get("FAKE_DOCKER_NO_ENV_RESOLUTION") == "unknown":
            sys.stderr.write("unknown flag: --no-env-resolution\n")
            return 1
        text = _read("config-no-env.json", "") or _read("config.json", "{}")
        if project:
            text = json.dumps({**json.loads(text), "name": project})
        sys.stdout.write(text)
        return 0
    if sub == "config" and rest == ["--environment"]:
        sys.stdout.write(_read("environment.txt"))
        return 0
    if sub == "ps" and rest in (["--format", "json"], ["--all", "--format", "json"],
                                ["--no-trunc", "--format", "json"]):
        sys.stdout.write(_read("ps.json", "[]"))
        return 0
    if sub in ("up", "build", "pull") and os.environ.get("FAKE_DOCKER_MUTATIONS") == "1":
        print(f"fake docker compose {sub}: {' '.join(rest)}")
        return int(os.environ.get("FAKE_DOCKER_BUILD_CODE", "0")) if sub in ("up", "build") else 0
    return _refuse(argv)


def _inspect(args) -> int:
    items = json.loads(_read("inspect.json", "[]"))
    fmt = None
    names = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--format", "-f") and i + 1 < len(args):
            fmt = args[i + 1]
            i += 2
            continue
        if a == "--type" and i + 1 < len(args):
            i += 2
            continue
        if a != "--":
            names.append(a)
        i += 1
    wanted = [n for n in names if n != "--"]
    found = [it for it in items if str(it.get("Name", "")).lstrip("/") in wanted or it.get("Id") in wanted]
    if fmt is not None:
        if not found:
            sys.stderr.write("Error: No such object\n")
            return 1
        if fmt == "{{.Image}}":
            print(found[0].get("Image", ""))
        elif fmt == "{{.State.Status}}":
            print((found[0].get("State") or {}).get("Status", ""))
        else:
            return _refuse(["inspect", "--format", fmt])
        return 0
    print(json.dumps(found))
    if len(found) < len(names):
        sys.stderr.write("Error: No such object\n")
        return 1
    return 0


# The one `docker ps --format` template it answers (controllerd.proxytrust.PS_FORMAT).
PS_FORMAT = '{{.ID}} {{.Label "com.docker.compose.project"}} {{.Label "com.docker.compose.service"}}'


def _ps(args, argv) -> int:
    """Only `ps -a -q --no-trunc (--filter label=KEY[=VALUE])...` (the IDs
    of the items carrying every one of those labels: the daemon ANDs label
    filters), and `ps --no-trunc (--filter label=...)... --format PS_FORMAT`
    (the running ones only, as `docker ps` without -a: ID, project and
    service labels)."""
    if args[:3] == ["-a", "-q", "--no-trunc"]:
        rest, fmt, running_only = args[3:], None, False
    elif args[:1] == ["--no-trunc"] and args[-2:-1] == ["--format"] and args[-1] == PS_FORMAT:
        rest, fmt, running_only = args[1:-2], PS_FORMAT, True
    else:
        return _refuse(argv)
    # (No filter at all: every container on the daemon, stage 3d's read
    # before an `up`, Docker.recreation.)
    if len(rest) % 2 or (not rest and fmt is not None):
        return _refuse(argv)
    wanted = []
    for opt, value in zip(rest[::2], rest[1::2]):
        if opt != "--filter" or not value.startswith("label="):
            return _refuse(argv)
        key, eq, val = value[len("label="):].partition("=")
        wanted.append((key, eq, val))
    for it in json.loads(_read("inspect.json", "[]")):
        labels = (it.get("Config") or {}).get("Labels") or {}
        if running_only and not (it.get("State") or {}).get("Running"):
            continue
        if all(key in labels and (not eq or labels[key] == val) for key, eq, val in wanted):
            if fmt is None:
                print(it.get("Id", ""))
            else:
                project = labels.get("com.docker.compose.project", "")
                service = labels.get("com.docker.compose.service", "")
                print(f"{it.get('Id', '')} {project} {service}")
    return 0


def _image_inspect(args) -> int:
    items = json.loads(_read("images.json", "[]"))
    names = [a for a in args if a != "--"]
    found = [it for it in items if it.get("Id", "") in names or set(it.get("RepoTags") or []) & set(names)]
    print(json.dumps(found))
    if len(found) < len(names):
        sys.stderr.write("Error: No such image\n")
        return 1
    return 0


# `docker run` options that take a value (the ones the console's helper
# and its probe use, and a few more).
RUN_VALUE_OPTIONS = {"--name", "-v", "--volume", "-e", "--env", "--entrypoint", "-l", "--label", "-w", "--workdir",
                     "-u", "--user", "--network", "--log-driver"}
PROBE_SUFFIX = "-envprobe"  # controllerd.helperenv.PROBE_SUFFIX
# Docker's PATH for a Linux container whose image sets none (moby oci.DefaultPathEnv).
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def parse_run(args):
    """The options (a list of (option, value or None)), image and command
    of `docker run` arguments (after "run")."""
    options, i = [], 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in RUN_VALUE_OPTIONS:
            options.append((args[i], args[i + 1]))
            i += 2
        else:
            options.append((args[i], None))
            i += 1
    return options, args[i], list(args[i + 1:])


def is_probe(args) -> bool:
    """A `docker run` (args after "run") of the helper's environment probe."""
    options, _image, _command = parse_run(args)
    return ("--rm", None) in options and any(o == "--name" and v.endswith(PROBE_SUFFIX) for o, v in options)


def probe(args, client_env, images, python=sys.executable, hostname="0123456789ab"):
    """Answer the self-update helper's environment probe (`docker run --rm`
    args, after "run") as a daemon would, but on this host: the entrypoint
    (sh: the host's /bin/sh, a real shell) runs the command, in the
    container's environment (the image's Config.Env, then each `-e`:
    NAME=value as written, NAME from client_env, the docker CLI's
    environment, when set there; then Docker's HOSTNAME, and PATH and HOME,
    root's, when still unset), in the image's WorkingDir when this host has
    it, else "/". The command's `python3` is python (this interpreter). An
    image not in images (`docker image inspect` items) fails as docker
    does (125). Returns the CompletedProcess (stdout: what the command
    printed)."""
    options, image, command = parse_run(args)
    found = [it for it in images if it.get("Id") == image or image in (it.get("RepoTags") or [])]
    if not found:
        return subprocess.CompletedProcess(args, 125, "", "Unable to find image locally\n")
    config = found[0].get("Config") or {}
    env = {}
    for entry in config.get("Env") or []:
        name, sep, value = entry.partition("=")
        if sep:
            env[name] = value
    for opt, value in options:
        if opt in ("-e", "--env"):
            name, sep, given = value.partition("=")
            if sep:
                env[name] = given
            elif name in client_env:
                env[name] = client_env[name]
    env["HOSTNAME"] = hostname
    env.setdefault("PATH", DEFAULT_PATH)
    env.setdefault("HOME", "/root")
    if dict(options).get("--entrypoint") != "sh":
        return subprocess.CompletedProcess(args, 127, "", "fake docker: the probe's entrypoint isn't sh\n")
    workdir = config.get("WorkingDir") or "/"
    argv = ["/bin/sh"] + [python if a == "python3" else a for a in command]
    return subprocess.run(argv, env=env, cwd=workdir if os.path.isdir(workdir) else "/",
                          capture_output=True, text=True, timeout=60)


def probe_environment(args, client_env, images) -> dict:
    """probe()'s environment, read back as the console reads it; RuntimeError
    when the probe fails (in-process fakes turn it into a DockerError)."""
    res = probe(args, client_env, images)
    if res.returncode != 0:
        raise RuntimeError(f"failed (docker run exited with {res.returncode})")
    return json.loads(res.stdout)


def main(argv) -> int:
    log = os.environ.get("FAKE_DOCKER_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\n")
    pids = os.environ.get("FAKE_DOCKER_PIDS")
    if pids:
        with open(pids, "a", encoding="utf-8") as fh:
            fh.write(f"{os.getpid()}\n")
    word, _, secs = os.environ.get("FAKE_DOCKER_SLEEP", "").partition(":")
    if word and word in argv:
        time.sleep(float(secs or 60))
    if argv in (["--version"], ["-v"]):
        print(f"Docker version {VERSION}, build fake")
        return 0
    if argv == ["info", "--format", INFO_ID_FORMAT]:
        # Stage 3c (binding.py): the daemon's ID, <dir>/daemon-id or a fixed one.
        print(json.dumps(_read("daemon-id", DAEMON_ID).strip()))
        return 0
    if argv[:1] == ["compose"]:
        return _compose(argv[1:], argv)
    if argv[:1] == ["inspect"]:
        return _inspect(argv[1:])
    if argv[:1] == ["ps"]:
        return _ps(argv[1:], argv)
    if argv[:2] == ["image", "inspect"]:
        return _image_inspect(argv[2:])
    if argv[:1] == ["run"] and is_probe(argv[1:]):
        res = probe(argv[1:], os.environ, json.loads(_read("images.json", "[]")))
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
        return res.returncode
    if argv[:1] in (["run"], ["rm"]) and os.environ.get("FAKE_DOCKER_MUTATIONS") == "1":
        print(f"fake docker {argv[0]}")
        return 0
    return _refuse(argv)


def install(bin_dir: str, python: str = sys.executable) -> str:
    """Write an executable `docker` wrapper into bin_dir that runs this fake
    with `python`. Returns the wrapper's path."""
    os.makedirs(bin_dir, exist_ok=True)
    path = os.path.join(bin_dir, "docker")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f'#!/bin/sh\nexec "{python}" -I "{os.path.abspath(__file__)}" "$@"\n')
    os.chmod(path, 0o755)
    return path


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
