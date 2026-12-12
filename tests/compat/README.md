# Compatibility freeze (`tests/compat/`)

These golden tests pin the contracts of baseline `78a2d94` (controllerd
0.2.0, see `BASELINE`) that live data and running processes depend on.

## Why

`data/` is shared by the CLI, the console and the self-update helper, and it
outlives any one image. After an upgrade, **the previous image must still
read everything the new one wrote**: otherwise a rollback (redeploying the
old image) finds users it can't verify, sessions it can't read, build
records it misreads (and rebuilds or skips the wrong services) or snapshots
it can't render. The same goes for the CLI, which the owner runs by hand and
from scripts, and for the self-update helper, which a running console starts
from its *own* (older) image against a newer checkout.

In this stage the committed fixtures stand in for "the old reader": they are
the old format, so current code reading them (and writing them byte for
byte) is the compatibility check. No test fetches git history.

## What is frozen

| Contract | Fixture | Test |
|---|---|---|
| `users.json`: `{"users": {name: "scrypt$32768$8$1$salt$digest"}}`, mode 0600, key-sorted; a frozen hash verifies with its password and rejects another; a password change changes the session fingerprint (signs sessions out) | `users.json`, `session.json` | `test_compat_data.py` |
| `session.key` (one line) and the session cookie: a real console login (clock, random CSRF token and session id frozen) issues the frozen cookie byte for byte, and an independent stdlib implementation of itsdangerous' `TimestampSigner` as starlette uses it (the old reader) verifies it to the frozen payload and timestamp; the payload keeps the keys the previous image reads (`u`, `fp`, `csrf`, `t`) as they were and adds `sid` (server-side sessions, which the previous image ignores); the frozen cookie is accepted while its `sessions.json` record exists (and lapses after max-age); a cookie without `sid` (from before server-side sessions) is signed out; the same payload serializes to the same bytes; cookie name `controllerd_session`, `path=/`, `Max-Age` = `CONTROLLERD_SESSION_MAX_AGE` (default 604800), `httponly`, `samesite=strict`, `secure` (default on) | `session.json`, `session.key` | `test_compat_data.py` |
| `state.json` build records: exact bytes for frozen records (all eight fields), keys are plain service names, sentinels `build-incomplete` / `changed-during-build`; `stale_services()` on the frozen layout repo uses frozen records (a matching one vouches for an old image; either sentinel, or a mismatched image, config, tree or modes, makes the service stale); `config_hash` and `config_snapshot` of a frozen compose JSON; `tree_fingerprint` / `mode_fingerprint` of a frozen repo layout; the build-secret signature formula | `state.json`, `sentinels.json`, `compose_*.{json,txt}`, `fingerprints.json` | `test_compat_data.py` |
| `snapshot.json`: a check of a frozen deployment (fakes, no fetch) reproduces it exactly; it and an old-style snapshot without `images`/`images_error` are read by `status_from_dict`, the CLI printer and the console | `snapshot.json`, `snapshot_old.json` | `test_compat_data.py` |
| `notified.json` keys (`<path>`, `<path>#error`, `__snapshot_started_at__`) and dedup against a frozen record | `notified.json` | `test_compat_data.py` |
| `jobs.json` records load with `Job(**raw)`, and an unknown field is still **rejected** (strictness is part of the contract: an old image fails loudly instead of silently dropping data); unfinished jobs come back as interrupted | `jobs.json` | `test_compat_data.py` |
| CLI: subcommands, options, defaults, hidden options and handlers (`build_parser()`) | `cli.json` | `test_compat_cli.py` |
| Run lock: `<data_dir>/run.lock`; `status`, `update`, `build`, `switch`, `pull` and `check` (every git/Compose command) and console jobs refuse while it is held | (code) | `test_compat_cli.py` |
| Self-update helper: its `docker run` argv shape, the `CONTROLLERD_*` it sets, the variables it never passes through, its 600 s lock wait | `helper.json` | `test_compat_cli.py` |
| Module boundary: `controllerd --help` and every subcommand's `--help` except `serve` import no fastapi, uvicorn, jinja2, itsdangerous, multipart or starlette | (code) | `test_compat_cli.py` |

Values that vary per run (temporary paths, helper names, timestamps) are
replaced by placeholders (`/fixture`, `<name>`, a fixed clock).

## Changing a golden

A failing golden test names the contract that changed. Don't "fix" it by
regenerating. If the change is deliberate:

1. Make sure the previous image can still read what the new code writes (or
   that a migration and rollback path exist).
2. Regenerate: `.venv/bin/python tests/compat/make_fixtures.py` (the web
   stack must be importable: the cookie comes from a real login) shows
   what would change; `--rewrite` writes it. (`users.json` and
   `session.json` change on every run: a fresh random salt.) `--only NAME`
   (repeatable) limits both to the named fixtures; unless `users.json` is
   one of them, the committed `users.json` is kept and `session.json` is
   made against it, so only the contract that changed moves.
3. Add an explicit **compatibility note** to the PR: which contract changed,
   why, and what happens on rollback. Reviewers must not accept a changed
   fixture without one.

Regenerating is only allowed for a deliberate, reviewed format change.
