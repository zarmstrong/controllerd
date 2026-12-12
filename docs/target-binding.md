# Target binding

controllerd only acts on a Compose setup you approved. The first time (and
after you change which daemon, project, compose files, includes or env files
it uses), review the setup with `controllerd adopt --show` and approve it
with `controllerd adopt --confirm <digest>`. Until then checks are blocked
and actions refuse. Editing what's *in* the compose files needs nothing.

## Upgrading from 0.6 or older

**Breaking change in 0.7.0.** Checks and actions now compare the
Compose target they would use with the one adopted for this data directory
(`data/target-binding.json`) first. Until a target is adopted, or while it
doesn't match, nothing acts: `update`, `build`, `switch`, `pull`, the
console's buttons and the self-update helper refuse (`run controllerd adopt --show`), and checks are blocked (exit 1; they read no repo and save
no check result). An existing install with build records
or a snapshot, `CONTROLLERD_COMPOSE_ENV_MODE=inherit` and
`CONTROLLERD_COMPOSE_FILES` unset is adopted automatically by its first
check or action (below): it needs no `.env` change and no adopt step. Any
other install (a fresh data directory, isolated mode, explicit files) runs
`controllerd adopt` once.

## What is bound

**What is bound.** One target per data directory:

- the Docker daemon's ID (`docker info`; a daemon reached through anything
  but this host's unix socket, a `tcp://` or `ssh://` `DOCKER_HOST` or
  another context, can't be adopted);
- the Compose project (as `docker compose config` names it) and the
  canonical compose directory;
- the environment mode and the pass-through variable *names* (never
  values);
- the file selection, as Compose makes it (ported from Docker Compose
  v5.8.0 and compose-go v2.17.0): `CONTROLLERD_COMPOSE_FILES` in order, or,
  without it, `COMPOSE_FILE`'s entries (split on `COMPOSE_PATH_SEPARATOR`,
  `:` by default; relative entries against the compose directory, where
  every compose command runs; each must be an existing file), or else the
  first of `compose.yaml`, `compose.yml`, `docker-compose.yml`,
  `docker-compose.yaml` in the compose directory, followed by the first of
  `compose.override.yml`, `compose.override.yaml`,
  `docker-compose.override.yml`, `docker-compose.override.yaml` there (an
  override file alone selects nothing). The four selection controls
  (`COMPOSE_FILE`, `COMPOSE_PATH_SEPARATOR`, `COMPOSE_ENV_FILES`,
  `COMPOSE_DISABLE_ENV_FILE`) are taken only from the environment
  controllerd hands Compose (the configured mode's: Compose's process
  environment wins over its `.env` files) and stored; nothing else from the
  environment is. `docker compose config --environment` is only used to see
  whether one is set elsewhere: it prints each variable as an unescaped
  `NAME=value` line, so a value with a line break can print a line that
  looks like `COMPOSE_FILE=...`. A control it reports that controllerd's
  environment doesn't set (one in a `.env` file, or such a line) can't be
  verified: "\<NAME> comes from an env file (or a multi-line value looks
  like it)...; set it in controllerd's environment (inherit mode, or a
  pass-through name) or use `CONTROLLERD_COMPOSE_FILES`" (for
  `COMPOSE_ENV_FILES` and `COMPOSE_DISABLE_ENV_FILE`: "... or remove it";
  with `CONTROLLERD_COMPOSE_FILES` set, `COMPOSE_FILE` and
  `COMPOSE_PATH_SEPARATOR` are unused and not checked). controllerd
  doesn't search parent directories as Compose does: with no default-named
  file in the compose directory, adopt refuses and asks for
  `CONTROLLERD_COMPOSE_FILES`;
- the closure of those files: each file's top-level `include:` list,
  followed recursively up to 8 levels, 64 files and 1000 include entries
  in all (past any of them the target can't be verified) and resolved as
  compose-go resolves it: in every top-level file (a second `-f` file or an
  override in another directory too), relative `path`, `project_directory`
  and `env_file` entries are relative to the project's working directory
  (the first file's directory); in an included file, to its include
  entry's project directory (`project_directory`, else the directory of
  the entry's first path). Paths and project directories are lexical, as
  Compose computes them (`..` drops the element before it; no symlink is
  resolved): a file reached through a link and through its real path is
  two files to Compose, each with its own relative includes, and both are
  followed (an include path that a link makes another one has its target
  recorded beside it). Includes that come back to a file on their own
  include chain are Compose's "include cycle detected" error, so they
  can't be verified. Each entry's effective project directory is
  recorded, and so is the `.env` there that an entry without `env_file`
  reads (whether it exists or not: creating it is a selection change);
  `env_file: /dev/null` is skipped, and a named env file that is missing
  or a directory (Compose fails on it) can't be verified. Then the env
  files Compose interpolates with: `COMPOSE_ENV_FILES`' entries (empty
  parts dropped, `~` expanded, relative ones against the compose
  directory; each must exist), else the `.env` of the compose directory and
  of the first file's directory (only the first file's with
  `CONTROLLERD_COMPOSE_FILES`), none when `COMPOSE_DISABLE_ENV_FILE` is
  true (`1`, `t`, `true`...; a value Go's `strconv.ParseBool` rejects, or
  one set in a `.env` file rather than controllerd's environment, can't be
  verified, as above). And the services' `env_file` paths (`docker compose config --no-env-resolution`; left out with a Compose that lacks the flag).
  Paths, and whether each exists and is a file or a directory: never
  contents.

## The include reader

The `include:` list is read by a small, strict reader, which follows:
`include:` then a block list whose items are paths (plain, `'single'` or
`"double"`-quoted) or mappings with `path` (a path, or a block or flow
list of paths), `env_file` (a path or a list) and `project_directory` (a
path); or a one-line flow list of paths (`include: [a.yml, "b.yml"]`). The
file's top level may be indented as a whole (its keys at the first key's
column). Anything else makes adopt refuse (and checks and actions read the
target as not verifiable), naming the file, the line and the construct:
`$` interpolation in an include value, anchors, aliases, tags or merge
keys in the include section, a top-level `<<` merge key, block scalars,
several documents (`---` after content, `...`), tabs, unknown or repeated
keys, nested lists, values that continue on the next line, plain values
YAML doesn't read as strings (as compose-go's go.yaml.in/yaml/v4 v4.0.0
resolves them: `null`, `~`, `true`/`false`, numbers such as `1`, `1.5`,
`1e3`, `0x1F`, `0o17`, `.inf`, `.nan`, and dates such as `2026-01-02`:
quote them; `1.yml`, `2026/compose.yml` or `yes` are strings and need no
quotes), a line less indented than the first key. Write the include list in block style with literal paths.
An include of a remote reference (a `path` containing `://`, or starting
with `git@` or `oci:`) can't be verified either, naming the file and the
entry: controllerd doesn't fetch it, and an unchanged git ref or OCI tag can
resolve to a file whose own includes changed. Include a local copy instead.
Compose doesn't fetch it either: its remote loaders are off in every
compose command controllerd runs ([Compose target and environment](compose-target.md)), so
`docker compose config` fails on a remote include or `COMPOSE_FILE` entry
before it fetches, and the target reads as "can't verify: the compose files
use a remote reference, which controllerd can't bind".

## What needs adopting again

**What needs adopting again, and what doesn't.** Editing a compose file's
contents (services, images, build settings, environment values) needs
nothing: config hashes still decide what is stale, as before. A change to
the *selection* does: another daemon, project or compose directory, the
environment mode or pass-through names, files added, removed or reordered
(a new override file in the compose directory, `COMPOSE_FILE`), the
include list, or the env-file set (say, a `.env` created in the project
directory). `controllerd adopt --show` lists the differences.

## Checked again before Compose acts

**Checked again before Compose acts.** The comparison runs first in every
check and action, before any git change; again, read fresh, right after
each git step that moves a checkout (an update's fast-forward, a switch,
the fast-forward after a switch, whether or not anything is rebuilt
afterwards: an included file or override outside every service's build
inputs changes the selection too); and again right before each of an
action's Compose steps, as its last step, after everything else that step
does first (the incomplete-build markers, which a refusal there puts back,
the last git checks, Docker's own label checks and, for an `up`, its last
read of the replicas and joined containers): before the no-cache
`build` (for services with build secrets) and again before the `docker compose up --build` that follows it, or before that `up --build` alone, of
a build, update or switch; before the `docker compose pull` of a pull and
again before the `docker compose up --no-deps` that follows it; and before
the self-update hand-off, both before its environment probe container and
right before the helper is started, after its log is created (a refusal
removes the log again; also when the hand-off is deferred to the end of an
update all). Compose reads the files itself a moment later; a change in
that moment isn't caught. An update's or
switch's merge, or anything during a long pull or build, can change the
selection (an `include:` entry or override file added, `COMPOSE_FILE`
changed in a tracked file); then that step refuses, naming the
differences and what it means for that repo: its git change was already
applied and stays (so do images already pulled or built without the
cache, and services its `up --build` already rebuilt and started, each
named), but nothing (further) was built or started for it, or no
container was recreated, or, at the self-update hand-off, controllerd's
own rebuild was not started; no build record changes, and the job (or the CLI) reports a
failure as for any failed build. From then on the run is blocked, as if
its first check had found the mismatch: an update all (or the CLI's
`update`) stops there, its remaining repos not fetched, merged or built (a
deferred self-update isn't handed off either), and its summary says where
it stopped and which repos were rebuilt before (a console rebuild that was
only queued is named as such: it isn't started); no after-action refresh
saves the snapshot, and the console's banner shows the mismatch once the
job ends. Every after-action refresh (the CLI's and the console's, also
after a failed or cancelled action) compares the target with its binding
again, fresh, before it reads anything: an action can fail after the
target changed and before its next check (a pull that fails once an
override appeared). Not matched, the refresh reads and saves nothing, and
the banner shows that verdict. Review it with `controllerd adopt --show`,
adopt it, then build. Each recheck costs one more read of the target
(about 5 s: `docker info`, the compose config reads, the files).

## Adopting

**Adopting.**

```bash
docker exec -it controllerd controllerd adopt --show        # or /opt/controllerd/bin/controllerd on the host
docker exec -it controllerd controllerd adopt --confirm <digest>
```

`--show` takes the run lock (`--wait-lock SECONDS`, as every command),
reads the target and prints it: daemon ID, project, compose directory,
environment mode and pass-through names, files, includes and env files,
the project's containers (running and exited, with both provenance labels,
`working_dir` and `config_files`), the differences from the current
binding (or "no binding yet"), whether `--confirm` would refuse, and a
digest with the exact `controllerd adopt --confirm <digest>` line. It
writes nothing. The digest (sha256 of what was shown and what would
change: the inputs, the containers, the current binding's generation, the
whole current binding (its prior included), the data directory's instance
ID, the action and, for undo, the binding it puts back) makes
`--confirm` apply exactly what you reviewed: it reads everything again
under the run lock and refuses if anything changed since (run `--show`
again), if the target checks an update runs fail (the live containers'
labels, [Compose target and environment](compose-target.md)), or if the daemon isn't local.
Then it writes `instance.json` (once) and the next generation of
`target-binding.json`. Nothing else changes: no build, deploy, record,
key or session.

## Undo

**Undo.** `controllerd adopt --undo --show`, then `adopt --undo --confirm <digest>` puts back the binding before the current one, as a new
generation (nothing is ever deleted). Undoing the first adoption leaves the
data directory unbound: actions stay refused until the next `adopt`, and
legacy adoption never comes back (`instance.json` stays). Undo doesn't move
checkouts or containers; to go back to an older selection, restore the
settings and files too.

## Unadopted or mismatched: checks are blocked

**Unadopted or mismatched: checks are blocked.** While the target isn't
adopted, doesn't match its binding, can't be compared with it (a damaged
`target-binding.json`) or can't be verified, a check (CLI `status`,
`status --no-fetch`, `status --json`, `check`, `check --notify`, `update --dry-run`; the console's manual and scheduled checks; the image rows'
refresh) reads only what the comparison needs: `docker info`, the compose
config reads (with Compose's remote loaders off: no remote compose file is
fetched) and whether the selected files exist. It runs no git command,
asks no registry or GitHub, writes no snapshot, build record, image or
changelog cache, AI summary, Discord notice or `notified.json`, and then
reports the verdict:

- **CLI**: `status` and `check` print the reason and the hint on stderr
  (``controllerd: check blocked: the Compose target isn't adopted (no binding yet). No repo was read and no check result was saved; run `controllerd adopt --show` (in a container: `docker exec -it controllerd controllerd adopt --show`) to review the target, then adopt it``)
  and exit 1. `status --json` prints `{"target": {"state", "reason", "differences", ...}, "error": ...}` (no `repos`) and exits 1 too. Actions refuse as
  before (exit 1).
- **Console**: the dashboard shows the last saved check (from before the
  target stopped matching, if any) under a banner naming the state, the
  reason and `controllerd adopt --show`, with "Showing the last saved check
  from \<time>" (or "No check has been saved yet"). A manual or scheduled
  check ends refused with the reason; like every console job it is
  recorded in the job history (`jobs.json`) with its log under `logs/`. The
  rows' buttons answer with the refusal the action would give, before a
  job is queued. The console has no adopt button: adoption is a CLI step,
  and the console acts again after its next check finds the target
  matched.

## A target that can't be read

A target that can't be read now (Docker down, `docker compose config`
failing, an include section the reader refuses) counts as not verified:
checks are blocked and actions refuse. A damaged `target-binding.json`
blocks and refuses too (restore it from a backup, or move it aside and
adopt again). Legacy data (below) is adopted by the first check that holds
the run lock, which then runs as usual.

## Legacy data is adopted automatically

**Legacy data is adopted automatically.** When the data directory has no
`target-binding.json` and no `instance.json`, holds build records or a
snapshot from before this stage, runs `CONTROLLERD_COMPOSE_ENV_MODE=inherit`
without `CONTROLLERD_COMPOSE_FILES`, and the target checks an update runs
pass against a local daemon (the live labels of the project's
Compose-managed containers, for every service `docker compose config`
reports; no repo is discovered or read for them, so a check whose
adoption fails is blocked having run no git command), the first check or
action that holds the run lock adopts the target as it is (`how: auto-legacy`), logs one line and goes on as matched. Never at startup, never by `serve`'s readiness check,
`tools/owner-audit.py` or `adopt --show`. Anything else stays unbound until
`controllerd adopt`.

## The files

**The files.** `data/target-binding.json` (`0600`, written atomically
through the data directory checks): `schema`, `state` (`bound`/`unbound`),
`generation`, `instance`, `how` (`confirm`, `auto-legacy`, `undo`), `at`,
the `inputs` above, and `prior` (the binding it replaced, without its own
prior). controllerd reads back at most 4 MiB of it, so a binding whose
own part would be over half of that (2 MiB) is refused before anything
is written (`adopt --confirm`, `--undo`, legacy auto-adoption; `--show`
says so): a binding and the one before it always fit.
`data/instance.json` (`0600`, created once, never rewritten):
`schema`, a random `instance` ID, `created`. No other file changes format.
Older images ignore both files; after a rollback and a re-upgrade the
binding is simply checked again.
