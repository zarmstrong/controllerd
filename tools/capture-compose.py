#!/usr/bin/env python3
"""Regenerate tests/fixtures/compose/ from its fixture projects (stdlib only).

For every scenario it copies tests/fixtures/compose/<scenario>/project/ into a
temporary directory and runs exactly two commands there:

    docker compose --profile * config --format json
    docker compose --profile * config --environment

with a scrubbed environment: DOCKER_HOST points at a socket that doesn't
exist (`config` never needs the daemon), DOCKER_CONFIG is an empty temporary
directory, HOME is temporary, and no credentials, proxies or COMPOSE_*
variables are passed, except what the scenario sets. The temporary paths in
the output are rewritten to placeholders (/fixture/root for the project,
/fixture/tmp for the rest) and the values that differ on every run are
normalized (normalize_output: DOCKER_CLI_PLUGIN_SOCKET's random name, a
trailing newline), so a recapture is byte-identical; then config.json,
environment.txt and manifest.json are written next to the project sources.
The manifest records which docker and compose produced them ("captured").

It refuses to run under pytest, and refuses any input outside
tests/fixtures/compose. Tests replay the files (tests/test_compose_reported.py);
they never run this.

Usage: tools/capture-compose.py [--scenario NAME ...] [--dry-run]
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before any import: never a tools/__pycache__ in the checkout

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
from typing import Callable, Dict, List, Mapping, Optional, Tuple  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(REPO, "tests", "fixtures", "compose")
PLACEHOLDER_ROOT = "/fixture/root"
PLACEHOLDER_TMP = "/fixture/tmp"
ARGV_PREFIX = ("docker", "compose", "--profile", "*")
# output file -> compose arguments after the prefix
COMMANDS = (
    ("config.json", ("config", "--format", "json")),
    ("environment.txt", ("config", "--environment")),
)
# scenario -> variables set for compose (besides the scrubbed base environment)
SCENARIOS: Dict[str, Dict[str, str]] = {
    "base": {},
    "dotenv-changed": {},
    "dotenv-disabled": {"COMPOSE_DISABLE_ENV_FILE": "1"},
    "include-changed": {},
}
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# The docker CLI hands its plugins a socket with a random name on every run.
PLUGIN_SOCKET = re.compile(r"^DOCKER_CLI_PLUGIN_SOCKET=.*$", re.M)
PLUGIN_SOCKET_PLACEHOLDER = "DOCKER_CLI_PLUGIN_SOCKET=@docker_cli_<captured>"

# runner(argv, cwd, env) -> (returncode, stdout, stderr)
Runner = Callable[[List[str], str, Dict[str, str]], Tuple[int, str, str]]


class Refused(Exception):
    """The capture would leave its sandbox."""


def refuse_under_pytest(environ: Mapping[str, str]) -> None:
    if "PYTEST_CURRENT_TEST" in environ:
        raise Refused("tools/capture-compose.py never runs under pytest (it runs real docker compose)")


def _inside(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base.rstrip("/") + "/")


def check_inputs(fixtures_dir: str, scenario: str, allowed_root: str = FIXTURES) -> str:
    """The scenario's project directory, after checking that it and every
    file in it (symlinks resolved) are inside allowed_root."""
    if not _inside(fixtures_dir, allowed_root):
        raise Refused(f"{fixtures_dir} is outside {allowed_root}")
    project = os.path.join(fixtures_dir, scenario, "project")
    if not os.path.isdir(project) or not _inside(project, allowed_root):
        raise Refused(f"{project} is not a fixture project inside {allowed_root}")
    for dirpath, dirnames, filenames in os.walk(project):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            if not _inside(full, allowed_root):
                raise Refused(f"{full} resolves outside {allowed_root}")
    return project


def project_files(project: str) -> Dict[str, str]:
    """relative path -> sha256 of every file of a fixture project."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(project):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            with open(full, "rb") as fh:
                out[os.path.relpath(full, project)] = hashlib.sha256(fh.read()).hexdigest()
    return dict(sorted(out.items()))


def scrubbed_env(tmp: str, extra: Mapping[str, str]) -> Dict[str, str]:
    """The whole environment compose sees: nothing is inherited."""
    env = {
        "PATH": SAFE_PATH,
        "HOME": os.path.join(tmp, "home"),
        "DOCKER_HOST": "unix:///nonexistent/capture.sock",
        "DOCKER_CONFIG": os.path.join(tmp, "docker-config"),
        "LC_ALL": "C",
    }
    env.update(extra)
    return env


def rewrite_paths(text: str, project: str, tmp: str) -> str:
    """Replace the temporary project path with PLACEHOLDER_ROOT and the rest
    of the temporary directory with PLACEHOLDER_TMP (real paths too)."""
    pairs = []
    for path, placeholder in ((project, PLACEHOLDER_ROOT), (tmp, PLACEHOLDER_TMP)):
        for variant in {path.rstrip("/"), os.path.realpath(path)}:
            pairs.append((variant, placeholder))
    # Longest first: the project is inside tmp.
    for path, placeholder in sorted(pairs, key=lambda p: -len(p[0])):
        text = text.replace(path, placeholder)
    return text


def normalize_output(name: str, text: str) -> str:
    """The captured output without what varies per run: the plugin socket's
    random name (environment.txt), and always a trailing newline."""
    if name == "environment.txt":
        text = PLUGIN_SOCKET.sub(PLUGIN_SOCKET_PLACEHOLDER, text)
    if text and not text.endswith("\n"):
        text += "\n"
    return text


def provenance(versions: Mapping[str, str]) -> str:
    """The manifest's "captured" value for outputs made by these versions."""
    return f"captured with docker {versions['docker']}, compose {versions['compose']}"


def scenario_entry(fixtures_dir: str, scenario: str, outputs: Mapping[str, str]) -> dict:
    """The manifest entry of one scenario: inputs, invocation, output hashes."""
    project = os.path.join(fixtures_dir, scenario, "project")
    env = SCENARIOS[scenario]
    return {
        "cwd": os.path.relpath(project, fixtures_dir),
        "env_set": dict(sorted(env.items())),
        "compose_disable_env_file": "COMPOSE_DISABLE_ENV_FILE" in env,
        "files": project_files(project),
        "commands": [
            {"argv": [*ARGV_PREFIX, *args], "stdout": name} for name, args in COMMANDS
        ],
        "outputs": {name: hashlib.sha256(outputs[name].encode()).hexdigest() for name, _ in COMMANDS},
    }


def build_manifest(entries: Mapping[str, dict], versions: Mapping[str, str], captured: str) -> dict:
    return {
        "captured": captured,
        "placeholder_root": PLACEHOLDER_ROOT,
        "placeholder_tmp": PLACEHOLDER_TMP,
        "docker_version": versions.get("docker", "unknown"),
        "compose_version": versions.get("compose", "unknown"),
        "scenarios": {name: entries[name] for name in sorted(entries)},
    }


def capture_scenario(fixtures_dir: str, scenario: str, runner: Runner, tmp_parent: Optional[str] = None,
                     allowed_root: str = FIXTURES) -> Dict[str, str]:
    """Run the two config commands on a temporary copy of the scenario's
    project; returns output file name -> rewritten stdout."""
    source = check_inputs(fixtures_dir, scenario, allowed_root)
    tmp = tempfile.mkdtemp(prefix="capture-compose-", dir=tmp_parent)
    try:
        project = os.path.join(tmp, "project")
        shutil.copytree(source, project, symlinks=False)
        os.makedirs(os.path.join(tmp, "home"))
        os.makedirs(os.path.join(tmp, "docker-config"))
        env = scrubbed_env(tmp, SCENARIOS[scenario])
        outputs = {}
        for name, args in COMMANDS:
            argv = [*ARGV_PREFIX, *args]
            code, out, err = runner(argv, project, env)
            if code != 0:
                raise RuntimeError(f"{scenario}: {' '.join(argv)} exited {code}: {err.strip()}")
            outputs[name] = normalize_output(name, rewrite_paths(out, project, tmp))
        return outputs
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def real_runner(argv: List[str], cwd: str, env: Dict[str, str]) -> Tuple[int, str, str]:
    refuse_under_pytest(os.environ)
    allowed = [[*ARGV_PREFIX, *args] for _, args in COMMANDS]
    allowed += [["docker", "--version"], ["docker", "compose", "version", "--short"]]
    if list(argv) not in allowed:
        raise Refused(f"capture-compose only runs `docker compose config` (and version): {argv}")
    res = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    return res.returncode, res.stdout, res.stderr


def versions(runner: Runner, cwd: str, env: Dict[str, str]) -> Dict[str, str]:
    out = {}
    for key, argv in (("docker", ["docker", "--version"]), ("compose", ["docker", "compose", "version", "--short"])):
        code, text, _ = runner(argv, cwd, env)
        out[key] = text.strip() if code == 0 else "unknown"
    return out


def main(argv: Optional[List[str]] = None, runner: Runner = real_runner, fixtures_dir: str = FIXTURES) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--scenario", action="append", choices=sorted(SCENARIOS), help="only these (default: all)")
    p.add_argument("--dry-run", action="store_true", help="capture and compare, write nothing")
    args = p.parse_args(argv)
    try:
        refuse_under_pytest(os.environ)
        if not _inside(fixtures_dir, FIXTURES):
            raise Refused(f"{fixtures_dir} is outside {FIXTURES}")
        names = args.scenario or sorted(SCENARIOS)
        captured = {name: capture_scenario(fixtures_dir, name, runner) for name in names}
    except Refused as exc:
        print(f"capture-compose: refused: {exc}", file=sys.stderr)
        return 3
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "docker-config"))
        found = versions(runner, tmp, scrubbed_env(tmp, {}))
    manifest_path = os.path.join(fixtures_dir, "manifest.json")
    try:
        with open(manifest_path) as fh:
            entries = json.load(fh).get("scenarios", {})
    except FileNotFoundError:
        entries = {}
    changed = []
    for name, outputs in captured.items():
        for file, text in outputs.items():
            path = os.path.join(fixtures_dir, name, file)
            old = open(path).read() if os.path.exists(path) else None
            if old != text:
                changed.append(f"{name}/{file}")
            if not args.dry_run:
                with open(path, "w") as fh:
                    fh.write(text)
        entries[name] = scenario_entry(fixtures_dir, name, outputs)
    manifest = build_manifest(entries, found, provenance(found))
    if not args.dry_run:
        with open(manifest_path, "w") as fh:
            fh.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print("changed: " + (", ".join(changed) if changed else "nothing"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
