"""release-please bumps the version the console shows; keep its inputs in step."""

import json
import re
from pathlib import Path

import controllerd

ROOT = Path(__file__).resolve().parent.parent


def _config():
    return json.loads((ROOT / "release-please-config.json").read_text())


def test_manifest_matches_package_version():
    # release-please computes the next version from the manifest and writes it
    # into __init__.py; if the two disagree, the console shows a version that
    # was never released.
    manifest = json.loads((ROOT / ".release-please-manifest.json").read_text())
    assert manifest == {".": controllerd.__version__}


def test_python_strategy_finds_the_version_line():
    # The python strategy rewrites src/<package-name>/__init__.py with this
    # regex (release-please src/updaters/python/python-file-with-version.ts).
    pkg = _config()["packages"]["."]
    assert pkg["release-type"] == "python"
    init = ROOT / "src" / pkg["package-name"] / "__init__.py"
    text = init.read_text()
    pattern = r"(__version__ ?= ?[\"'])[0-9]+\.[0-9]+\.[0-9]+(?:-\w+)?([\"'])"
    assert len(re.findall(pattern, text)) == 1


def test_pyproject_version_stays_dynamic():
    # pyproject.toml reads the version from __init__.py; a static version
    # there would be a second copy for release-please to keep in step.
    text = (ROOT / "pyproject.toml").read_text()
    assert 'dynamic = ["version"]' in text
    assert 'version = { attr = "controllerd.__version__" }' in text


def test_breaking_changes_stay_below_1_0_0():
    # docs/development.md "Releases": below 1.0.0 a breaking change raises the minor
    # version. release-please defaults bump-minor-pre-major to false and would
    # propose 1.0.0 for the first `fix!:` (review round 1).
    major = int(controllerd.__version__.split(".")[0])
    if major == 0:
        assert _config()["packages"]["."].get("bump-minor-pre-major") is True
