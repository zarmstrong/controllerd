#!/usr/bin/env python3
"""Qualify a controllerd revision on a DISPOSABLE host (stdlib only, Python >= 3.11).

    sudo env CONTROLLERD_QUALIFICATION=disposable GITHUB_ACTIONS="$GITHUB_ACTIONS" \\
        RUNNER_ENVIRONMENT="$RUNNER_ENVIRONMENT" GITHUB_RUN_ID="$GITHUB_RUN_ID" GITHUB_RUN_ATTEMPT="$GITHUB_RUN_ATTEMPT" \\
        python3 qualification/qualify.py --source "$GITHUB_WORKSPACE" --results "$RUNNER_TEMP/qualification.json"

It builds a synthetic owner stack with real Docker at the owner's paths
(/opt/docker, /opt/controllerd, ...), runs the scenarios, always tears down
only what it created, and writes a redacted results file. It refuses (named
error, own exit code, no changes) unless CONTROLLERD_QUALIFICATION=disposable
on a GitHub-hosted runner (or with --disposable-vm), as root, against the
local daemon, with none of the owner's paths present. Never run it on the
production host. See qualification/README.md.
"""

import sys

sys.dont_write_bytecode = True  # no __pycache__ in the checkout under test

from pathlib import Path  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))

from qualkit.main import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
