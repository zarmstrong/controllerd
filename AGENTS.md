# Repository Guidelines

## What this is

controllerd pulls and rebuilds the source-built services of the `zachs_stack`
Compose project (`/opt/docker`). README.md is the overview; the behaviour and
settings are documented in `docs/` (see "Documentation" below).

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
- `src/controllerd/summary.py`: opt-in AI summaries of changelogs (stdlib only;
  sends only the compiled changelog; tests use a loopback fake API)
- `src/controllerd/cli.py`: CLI; everything except `serve` must keep working on
  the host's system python3 with no third-party packages
- `src/controllerd/config.py`, `urlpolicy.py`: strict settings and the
  host/origin/link parsing they share with the console (stdlib only)
- `src/controllerd/composeenv.py`: the Compose target and environment every
  docker/compose command uses (isolated allowlist or inherit, `-p`/`-f`,
  the live-label checks before pull/build/up; Compose's git/OCI remote
  loaders off in both modes, `NO_REMOTE_LOADERS`; stdlib only).
  `dockerctl.Docker.from_settings()` is the only production constructor.
  Without `CONTROLLERD_COMPOSE_FILES` it doesn't predict Compose's file
  selection (no port of compose-go's discovery, env-file parsing or remote
  loaders); the checks are consistency rules instead (docs/compose-target.md, "Compose
  target and environment"): (1) the project's Compose-managed, non-one-off
  containers of the checked services all carry one `working_dir` label;
  (2) another project's such container of a checked service refuses
  (wrong project) when started from that shared directory, the compose
  directory or a parent of it; (3) a project with no containers passes
  unless (2). With FILES set: the first file's directory and exact
  `config_files`
- `src/controllerd/binding.py`: the adopted Compose target (stage 3c;
  stdlib only, the bare CLI's `controllerd adopt` uses it). The target's
  inputs (daemon ID, project, canonical compose dir, env mode and
  pass-through names, the file selection and its include/env-file closure:
  paths and kinds only, never contents or environment values beyond the
  four file-selection controls; file selection, include resolution and env
  files ported from Docker Compose v5.8.0 / compose-go v2.17.0), a strict
  `include:` reader that refuses (can't verify, naming the file and the
  construct) whatever it doesn't read for certain, the evidence and digest
  `adopt --show` prints, `target-binding.json`/`instance.json` (through
  `store.py`), and `evaluate`: the comparison every check and action runs
  first under the run lock (`Ops.target_gate`), with legacy auto-adoption.
  Not matched: actions refuse before any git or compose change, and checks
  are blocked (`Ops.check` raises `ops.CheckBlocked` right after the gate:
  no git command, registry/GitHub request, AI summary, notice or check
  result written; the CLI's `status`/`check` exit 1 with the reason and the
  adopt hint, a console check job ends refused and is recorded in the job
  history with its log; the dashboard shows the last saved snapshot under
  the banner)
- `src/controllerd/checkoutlock.py`: the checkout lock (stage 3d;
  stdlib only): `controllerd.lock` in a repo's common git directory
  (worktrees share it), taken without waiting (or within the CLI's
  `--wait-lock`) on top of the run lock by update, switch, build, the
  self-update hand-off and its helper's build (`Ops.checkout_lock`,
  re-entrant per Ops: a lock path is held when the file there has the
  (st_dev, st_ino) of one held, `checkoutlock.Held`, so a git directory
  moved while held stays held; with the locks of the repo's initialized submodules,
  recursively, and of managed repos inside its tree, sorted by lock path:
  `Ops.checkout_lock_set`, read again once all are held: more needed,
  all released and taken again in order, `CHECKOUT_LOCK_TRIES`); created O_NOFOLLOW, 0600 whatever the umask, never
  removed, truncated or replaced; a link, non-regular file or unopenable
  path refuses; held elsewhere: `CheckoutBusy` (a `store.Busy`: CLI exit
  75). The replicas kept (`--scale`) and the joined-container refusal
  before every `up` live in `dockerctl.py` (`recreation_check`, run early
  by `Ops._check_recreation` and again in `Docker._stream` after the log
  line and env(), right before before_start (the binding's re-check stays
  the last step before Popen), re-reading the
  compose config too and repeating the label check (`_check_target`) from
  the same two reads; nothing logged in procs.stream's on_start: the log
  line has `SCALE_PLACEHOLDER`, Ops logs the values after the process
  ended; what `up` acts on is `up_closure`: runtime
  dependencies, never build-only contexts; joiner refs resolve against
  every container, followed through containers in any state (same join
  kind, `MAX_JOIN_HOPS`); an unresolved, ambiguous (an ID prefix of
  several containers, whichever they are) or stale one (resolves to a
  container created after the joiner took it) refuses as can't verify;
  a replica's `volumes_from` naming a service acted is exempt only by the
  full ID Compose writes, one live ref per entry, and not at all beside a
  fixed `container:` volumes_from entry;
  a name swapped to an OLDER container passes (no rename history: the
  documented limit, pinned by a test); one-shots of
  `service_completed_successfully` that exited 0 during the `up` count as
  kept, told by the daemon's own times against the late read (new
  container, or StartedAt/FinishedAt changed; never controllerd's clock):
  `Docker.one_shot_replicas`)
- `src/controllerd/gitpolicy.py`: the git config every git process gets
  (stage 4a; stdlib only): `git_env()` is procs.base_env() plus a protected
  `GIT_CONFIG_COUNT` overlay (inherited process config kept in front,
  `GIT_CONFIG_PARAMETERS` folded in; a malformed one, or one with a key git
  rejects (`valid_key`: git_config_parse_key's rules), dropped with a
  warning naming the variable): git >= 2.37 (`MIN_GIT`, `check_git`: the
  version read once per process, `git version` from `/` with no GIT_*
  variable or config file, within `VERSION_TIMEOUT`, under the cancel
  token and grace of the git call that needs it (run_git → git_env →
  check_git → git_version; cancelled: Cancelled, nothing cached); one
  probe at a time, others wait for it, bounded (`VERSION_WAIT`), checking
  their own token, and probe themselves if it was cancelled; older or
  unreadable: `GitTooOld`, no git command runs), `transfer.credentialsInUrl=die` always, the
  `url.git@github.com:.insteadOf` rewrite only with
  `CONTROLLERD_GITHUB_SSH_REWRITE` in os.environ (never the .env file;
  before each fetch/ls-remote `Git.check_transport` reads the URL git
  will use, `ls-remote --get-url`, and refuses (`RemoteRefused`) a
  https://github.com/ remote another insteadOf rule wins for), an
  empty `safe.directory` (reset) then `CONTROLLERD_GIT_SAFE_DIRECTORIES`
  (config.py parses it; a `/*` entry needs git >= 2.46, checked once per
  process, else `GitPolicyError`). `gitrepo.run_git` is the only git spawn
  in src/ (tests/test_git_policy.py greps for others); `gitrepo.NotACheckout`
  says why git won't work in a path (missing, inaccessible, not Git,
  ownership), and discovery and actions report it as such
- `src/controllerd/redact.py`: `clean()`, the one sanitizer for git output
  and errors (stage 4a; stdlib only): URL user information (any scheme,
  percent-encoded too, conservatively) and controllerd's own secret values
  (`remember(name, ...)` per setting, from config.Settings: a name's new
  values replace its old ones, which stay redacted as retired, bounded; a
  current value is never dropped; every non-empty value, whatever its
  length; `Settings.apply_saved` registers before it publishes; a text ending in cut user information,
  `scheme://a:b` with no @ and no host:port shape, is masked too: a
  second guard). External text is cleaned where it comes in, before any
  cut (git output in gitrepo.py, GitHub answers in
  `images._GitHubCache`, again after `plain_notes`, the model's answer
  and API errors in summary.py), and each cut piece once more (`clip_body`,
  `summary._clip`/`_cut`, release bodies, commit subjects). Every sink uses it: GitError text,
  shown git output (subjects, bodies, remote URLs), snapshot rows
  (`RepoStatus.to_dict`), job logs and summaries, the console's templates
  (jinja `finalize`) and job APIs (a resumed log stream starts at a line's
  start: clean sees whole lines), notices, AI requests (`summary._request_for`
  cleans every text it sends), the CLI; stored legacy text is cleaned when
  shown, never rewritten. Links derive from the raw remote URL in memory
  (`Git.remote_url(raw=True)` → `engine.web_url`, which skips user
  information), never from the shown form
- `src/controllerd/helperenv.py`: the variables the self-update helper
  doesn't take from the console, its `sh -c` script (and the names it
  assigns), the environment probe that reads the helper's real environment
  back before a self-update, and the private names it gets the compose settings under
  (shared by `ops.py`, `composeenv.py` and `config.py`; stdlib only)
- `src/controllerd/web.py` (`create_app`: the console, built before the
  server listens; `create_cold_app`: the cold outage's app, which builds
  nothing), `boundary.py` (Host/Origin/body-limit ASGI
  middleware), `proxytrust.py` (which client a sign-in comes from:
  `CONTROLLERD_TRUSTED_PROXIES`, compose selectors resolved per decision in
  one bounded Docker batch), `jobs.py`, `auth.py` (users and the sign-in
  limits; stdlib only, imported by the bare CLI for set-password, so no
  threads or asyncio at import; also `login_limits.json`, the saved
  sign-in counts and `unlock` requests), `sessions.py` (server-side session
  records in `sessions.json`: only the id's SHA-256 is stored; stdlib only,
  imported by the bare CLI for sign-out and set-password, so no threads or
  asyncio), `hashgate.py` (bounded password hashing:
  2 dedicated hash threads, 8 FIFO waiters holding no thread, 5 s; serve
  only; two-factor code checks run on it too), `templates/`, `static/`: console
- `src/controllerd/totp.py`: two-factor sign-in (RFC 6238 codes, one-time
  recovery codes, `totp.json`, which fails closed: unreadable (an existing
  document without a "users" object included) is never "no 2FA", and only
  a missing file or user key is: any other non-entry value is damaged
  (times outside 0..sessions.MAX_TIME too); a code is checked and consumed
  in one locked update, together with the Settings change it authorizes
  and the completed code-page marker it records; every write checks
  MAX_FILE first (TooLarge, nothing written); changes write totp.json before
  ending sessions, which web.signed_in's re-read relies on; stdlib only,
  imported by the bare CLI for `controllerd totp`, so no threads or asyncio)
- `src/controllerd/alerts.py`: sign-in alerts to Discord (escaping, one
  daemon sender thread behind a bounded queue, 20 delivery attempts per 10
  minutes counted by the sender when it sends (summaries and their
  backed-off retries included), each send bounded and at most one in
  flight; the CLI's `totp` commands send synchronously; stdlib only, no
  thread at import)
- `src/controllerd/audit.py`: the audit log (`audit.log`, JSON lines through
  the data directory's checks, rotated to `audit.log.1` at 5 MiB; appends
  and reads hold `audit.log.lock` shared, the rotation exclusive, all
  bounded; an append flocks audit.log itself and starts on a new line
  after a partial one; the
  console's daemon writer behind a bounded queue, the CLI's synchronous
  appends, and the reader for `controllerd audit` and Settings; stdlib only,
  no thread at import)
- `src/controllerd/identity.py`: verified self identity (the console's own
  container from `/proc/self/mountinfo`, checked with a read-only `docker
  inspect` through the Compose policy; without a runtime ID, found by
  hostname only through this host's unix socket (`local_endpoint`); roles
  console/helper/oneoff; "none" outside a container; stdlib only)
- `src/controllerd/storage.py`: the data directory's checks before any
  write, shared by every CLI command and `serve` (it must exist, be the
  euid's and private; known entries no links, opened with O_NOFOLLOW and
  checked on the descriptor; legacy 0644/0755 modes kept; new files 0600,
  dirs 0700; locks opened in place; in a container on a bind/volume mount,
  through the verified identity; the session key's rules; stdlib only).
  `store.py` opens every data file through it
- `src/controllerd/readiness.py`: `serve`'s startup (serve only): the
  read-only storage check on its one check thread (`Checker`, the first
  check waited for at most `FIRST_CHECK_WAIT`), the writes a passed check
  allows (`open_storage`, on the main thread before listening), and the
  cold outage (`ColdGate`: 503 + Retry-After for all but
  `/healthz`/`/readyz`, nothing built or written, the check retried). A
  passing cold check restarts the console: `cli.cmd_serve` re-execs itself
  (`cli._restart`), never after a stop
- `src/controllerd/signals.py`: the console's check scheduler (serve only,
  stdlib, threads; no web-stack imports, so it is unit-tested with an
  injected clock): the scheduled check and change signals (stage 1a of
  issue #39: debounce, the SHA skip rule, the pending set that waits for a
  running job or a CLI run's run lock instead of dropping work, coverage
  by a running check). It only ever starts checks (`check`, `check-repos`
  through `web.Console`); the targeted check itself is `Ops.check_repos`
  and its notice `notify.notify_rows`
- `src/controllerd/settings_page.py`: the console's Settings page (AI settings
  saved in `data/settings.json` over `.env`; `config.EDITABLE` lists them)
- `tests/`: pytest; uses temporary git repos and a fake Docker client
  (`tests/compat/`: golden compatibility tests; `tests/bare/`: stdlib-only CLI tests)
- `tools/`: owner tools, stdlib only: `capture-compose.py` (regenerates the
  compose replays) and `owner-audit.py` (read-only comparison of two revisions)
- `qualification/`: the disposable-Docker qualification harness (`qualify.py`,
  stdlib only, `qualkit/`, synthetic owner fixture in `fixtures/owner/`), run
  by `.github/workflows/qualification.yml` on a fresh GitHub-hosted runner;
  see `qualification/README.md`

## Checks

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q -n auto   # pytest-xdist; -n 0 runs serially
# The CLI on a bare interpreter (stdlib unittest; also collected by pytest):
python3 -m venv /tmp/bare && PYTHONPATH=src /tmp/bare/bin/python -m unittest discover -s tests/bare -t .
```

Tests must never run real `docker compose` commands or touch `/opt` checkouts.

- `tests/compat/` freezes on-disk formats (users.json, session.key and the
  session cookie, state.json, snapshot.json, jobs.json, notified.json),
  hashes and fingerprints, and the CLI/self-update-helper contracts of the
  baseline in `tests/compat/BASELINE`: the previous image must read what a new
  one writes, for rollback. (The CLI golden records one level of
  subcommands: the nested `totp enable|disable|recovery-codes|status`
  options aren't in it; tests/bare covers them.) Never regenerate a golden to make a test pass;
  a deliberate change goes through `tests/compat/make_fixtures.py --rewrite`
  and needs an explicit compatibility note in the PR (`tests/compat/README.md`).
- `tests/bare/` is stdlib-only (no pytest import): the CLI's commands on an
  interpreter with no third-party packages. CI runs it on Python 3.11, 3.12
  and 3.14; pytest collects it too.

## Tests and real Docker

pytest and test collection are fake-backed: no real Docker, production paths,
credentials or external network. The conftest guards enforce it: a sanitized
environment (no `CONTROLLERD_*`, `COMPOSE_*`, `DOCKER_*`, `GIT_*`, tokens or
proxies beyond what it sets; `Settings.from_env()` resolves only temp
directories), a `docker` on PATH that refuses and fails the test (unless it
is marked `allow_docker_stub`), and no connections beyond loopback and
sockets under the pytest temp root. Use `FakeDocker`, a fake `_compose`, the
compose replays (`tests/fixtures/compose/`) or `tests/fakes/fake_docker.py`.

Real Docker is only ever used by `tools/capture-compose.py`,
`tools/owner-audit.py` (both below) and `qualification/` (the disposable-VM
qualification, `qualification/README.md`). Scenarios that need a real
daemon belong there, never in pytest.

Exceptions outside pytest only:

> tools/capture-compose.py runs `config --format json` / `config --environment` on sanitized fixtures, with an invalid DOCKER_HOST and no socket, credentials or production inputs. tools/owner-audit.py is owner-invoked and may read production, under the run lock (read-only adapter) and its execution guard: it skips repos, and recursively their initialized submodules (index gitlinks and .gitmodules), with filter.*, core.fsmonitor or core.hooksPath set or that are partial clones (promisor remotes or packs), and skipped repos block the audit (exit 2; a blocked audit never writes `--out`, its report goes to stdout). Inherited GIT_* variables never reach git (GIT_CONFIG_NOSYSTEM excepted): those that only steer tracing, prompts, pagers, editors, ssh/http or the network are dropped; any other one (repository location, index, replace refs, config files, any process git config, unknown ones...) refuses the audit up front (exit 3). Git tracing is off and lazy fetches are disabled (GIT_NO_LAZY_FETCH). Optional locks alone cannot prevent writes; eligible repos see no persistent writes or mutations, and the tool writes no bytecode into its checkout. Its report redacts compose's environment values and controllerd's secrets, and `--out` is created exclusively, never inside the deployment, the source trees, the audited repos or their git directories (exit 3 otherwise, as are failures to write it; errors never print raw tracebacks). qualification/qualify.py builds its synthetic owner stack with real Docker and refuses unless `CONTROLLERD_QUALIFICATION=disposable` on a GitHub-hosted runner or an explicit throwaway VM (`--disposable-vm`). Any other real Compose use needs a separate, fresh, disposable VM/runner/daemon with no production mounts, credentials, network or owner checkouts (public pulls/builds allowed).

## Documentation

- `README.md` is the overview and quick start; the behaviour and settings are
  documented in `docs/` (one page per topic, indexed by `docs/README.md`).
  A change in behaviour, settings or messages updates the page that
  describes it in the same PR, and `.env.example` for a new setting.
- `docs/` is also the GitHub wiki: `.github/workflows/wiki.yml` publishes it
  with `tools/build-wiki.py` on every push to `main`. Never edit the wiki
  directly. Link pages by file name (`configuration.md#strict-values`) with
  plain one-line `[text](target)` links; `tests/test_build_wiki.py` fails on a
  broken link or anchor, and on Markdown forms the tool refuses
  (`docs/development.md`, "Documentation").
- Screenshots in `docs/images/` come from a console run on a copy of a data
  directory, never the live one: `docs/development.md`, "Screenshots".

## Rules

- Git operations on managed repos are limited to fetch, `merge --ff-only` and
  `switch`. Never add reset, stash, clean or force options.
- Every action that touches git or Compose runs under `Store.run_lock()`;
  every action that changes a checkout or builds from it also holds that
  checkout's lock (`Ops.checkout_lock`, checkoutlock.py). Checks and image
  pulls don't take it.
- The console's static assets are served under a strict CSP: no inline scripts
  or styles, and no third-party CDNs.
- Commit titles follow Conventional Commits (`feat:`, `fix:`, `chore(deps):`).
  release-please builds the version and CHANGELOG.md from them (docs/development.md,
  "Releases"), so don't edit `__version__`, `.release-please-manifest.json` or
  `CHANGELOG.md` by hand.
