# Repository Guidelines

## What this is

controllerd pulls and rebuilds the source-built services of the `zachs_stack`
Compose project (`/opt/docker`). See README.md for behaviour and settings.

## Live checkout

`/opt/controllerd` is the production checkout: the console container mounts
`/opt` and runs from the image built here, and `data/` holds live state
(users, session key, build records). Do not edit, pull or switch branches in
`/opt/controllerd` for development; work in a separate worktree. Deploying
(`./build.sh`) is the owner's call.

## Layout

- `src/controllerd/engine.py`: discovery and per-repo status (stdlib only)
- `src/controllerd/ops.py`: pull / switch / build actions (stdlib only)
- `src/controllerd/images.py`, `registry.py`: registry-image checks, changelogs
  from GitHub (stdlib only; tests use fake registries and never the network)
- `src/controllerd/cli.py`: CLI; everything except `serve` must keep working on
  the host's system python3 with no third-party packages
- `src/controllerd/web.py`, `jobs.py`, `auth.py`, `templates/`, `static/`: console
- `tests/`: pytest; uses temporary git repos and a fake Docker client

## Checks

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

Tests must never run real `docker compose` commands or touch `/opt` checkouts.

## Rules

- Git operations on managed repos are limited to fetch, `merge --ff-only` and
  `switch`. Never add reset, stash, clean or force options.
- Every action that touches git or Compose runs under `Store.run_lock()`.
- The console's static assets are served under a strict CSP: no inline scripts
  or styles, and no third-party CDNs.
- Commit titles follow Conventional Commits (`feat:`, `fix:`, `chore(deps):`).
  release-please builds the version and CHANGELOG.md from them (README.md,
  "Releases"), so don't edit `__version__`, `.release-please-manifest.json` or
  `CHANGELOG.md` by hand.
