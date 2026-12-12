# Disposable-Docker qualification (`qualification/`)

`qualify.py` runs a controllerd revision against **real Docker** on a
**fresh, disposable VM**: it builds a synthetic copy of the owner's stack at
the owner's paths, deploys the revision the way the owner does, exercises
it, tears down only what it created, and writes a redacted results file.
pytest can't prove these things: its Docker is fake (AGENTS.md, "Tests and
real Docker"). This is the pre-merge gate for changes that touch the image,
the stack or the self-update path (issue #12, stage 1a; later stages add
scenarios).

## Why it never runs on the production host

It creates `/opt/docker`, `/opt/controllerd`, `/opt/qapp`, `/opt/qproxy`,
`/opt/qual-remotes` and `/root/.ssh`, builds images, starts a container named
`controllerd` and drives the daemon as root. On the production host that
would collide with the live stack. So before it changes anything it
**refuses** (one line, its own exit code, nothing touched) unless all of
these hold:

| Check | Refusal | Exit |
|---|---|---|
| `CONTROLLERD_QUALIFICATION=disposable` in the environment | `not-disposable` | 10 |
| `GITHUB_ACTIONS=true` and `RUNNER_ENVIRONMENT=github-hosted`, or `--disposable-vm` | `not-github-hosted` | 11 |
| running as root | `not-root` | 12 |
| `DOCKER_HOST`/`DOCKER_CONTEXT` unset or the local socket/default context, and the current context's endpoint is `unix:///var/run/docker.sock` (or `/run/docker.sock`) | `remote-docker` | 13 |
| none of `/opt/docker`, `/opt/controllerd`, `/opt/qapp`, `/opt/qproxy`, `/opt/qual-remotes`, `/srv/qual-work` exists | `owner-paths-exist` | 14 |
| the local daemon answers (read-only queries) | `docker-unavailable` | 15 |
| no container/network/volume with the fixture's project label or any `controllerd.qualification.run` label, no container named `controllerd` or `controllerd-self-update-*` | `existing-resources` | 16 |
| `--results` doesn't exist and can be created exclusively | `results-path` | 17 |
| `--source` is a complete (non-shallow) git checkout with `compose.yaml`, `Dockerfile`, `build.sh` | `source` | 18 |

The first check needs no Docker at all, and the production host fails it
(and the owner-paths check) before anything else. Other exits: 0 pass, 1 a
step failed, 2 usage, 3 the global deadline fired, 4 a signal arrived (the
teardown runs in every case after the guard).

`--disposable-vm` is for an owner-made throwaway VM (no production mounts,
credentials, network or checkouts; AGENTS.md); it replaces only the GitHub
checks, never the opt-in variable.

## How to run it

On GitHub (the normal way), `.github/workflows/qualification.yml`:

- automatically on pull requests **from branches of this repository** that
  touch `src/**`, `Dockerfile`, `docker/**`, `requirements*.txt`,
  `pyproject.toml`, `compose.yaml`, `build.sh`, `.dockerignore`,
  `qualification/**` or the workflow itself;
- by hand: `gh workflow run qualification.yml --ref <branch>`.

Fork pull requests never run it (the job's `if:` requires the PR's head
repository to be this one, and the workflow never uses the privileged
`pull_request_target` trigger). The job has a read-only token
(`contents: read`), uses no secrets, pins its actions to full commit SHAs and
runs on a fresh `ubuntu-latest` VM, which GitHub discards afterwards.

**Environment.** The job runs in the `qualification` environment, which has
a deployment-branch policy only (`main`, `autopilot/*`, and
`refs/pull/*/merge`, the ref `pull_request` runs use): the repository's
plan has no required reviewers for private repositories. If the plan allows
it, add a required reviewer to that environment so every run needs an
approval. The policy does not tell same-repo and fork pull requests apart
(both run on `refs/pull/<n>/merge`); the job's `if:` is what keeps forks
out. A manual run from a branch the policy doesn't allow is rejected by the
environment.

The workflow passes `CONTROLLERD_QUALIFICATION`, `GITHUB_ACTIONS`,
`RUNNER_ENVIRONMENT`, `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT` to `sudo env`
explicitly: the runner's sudo resets the environment and ignores `-E`.

On an owner-made throwaway VM (never the production host):

```bash
sudo env CONTROLLERD_QUALIFICATION=disposable python3 qualification/qualify.py \
    --disposable-vm --source "$PWD" --results /tmp/qualification.json
python3 qualification/qualify.py --list-scenarios   # what it would run (no checks, no changes)
```

Flags: `--deadline-minutes` (default 40: setup and scenarios), and
`--teardown-minutes` (default 6: the teardown's own budget for its Docker
commands, so it still runs after the deadline). Every command has its own
timeout too. Writing the results file is plain local file I/O that no budget
or signal can interrupt (a blocked `fsync` can't be cut short), so keep
`--results` on local disk, as the workflow does (`$RUNNER_TEMP`); on a
stalled network filesystem the run can hang there. Log lines, the summary
and the one-line startup messages never block on a stalled reader: they go
out from a background writer and are dropped if nobody reads them.

## What it builds (the synthetic owner fixture)

Templates in `fixtures/owner/` (synthetic values, `.invalid` names, nothing
of the owner's), rendered with the run id:

- `/opt/docker/docker-compose.yml`: project `qual-<run id>`, short-path
  `include:` of `/opt/controllerd/compose.yaml` and `/opt/docker/tfd.yml`,
  plus `/opt/docker/.env`;
- `/opt/controllerd`: a git checkout of the revision (its origin is a bare
  repo under `/opt/qual-remotes`, so pushing to it simulates upstream
  commits), `data/` empty, root, 0700, and `.env` with synthetic values
  (scheduled checks and registry lookups off; `recreation_safety` turns
  registry lookups on for its own check and pull commands only, with
  `docker exec -e CONTROLLERD_CHECK_IMAGES=1`, so the check saves qtfd's
  image row and the pull can resolve it;
  `CONTROLLERD_COMPOSE_ENV_MODE=inherit`, the owner's mode); the console is the
  revision's own `compose.yaml`, **unmodified**, brought up by running
  `/opt/controllerd/build.sh`; `/root/.ssh` exists, empty, 0700;
- `qproxy`: HAProxy built from the git checkout `/opt/qproxy`, on the default
  network plus three more, dynamic IP, forwarding to `controllerd:8080`
  (resolved through Docker's DNS), replacing `X-Real-IP` with the peer
  (or `CF-Connecting-IP`), health-checking `/healthz` with HAProxy's default
  HTTP/1.0 request without a Host header; published on a free loopback port;
- `qapp`: a tiny Python HTTP app built from the git checkout `/opt/qapp`,
  with two interpolation probes in its environment (`QUAL_PROCESS_ONLY`,
  `QUAL_PASSED`, `unset` unless compose saw their variables);
- `qjob`: top-level, image-only, runs and exits 0 (`restart: "no"`);
- `qtfd`: defined in `tfd.yml` and started directly
  (`docker compose -f /opt/docker/tfd.yml -p <project> up -d`), so its labels
  name `tfd.yml` (mixed labels, like the owner's `tfd_mongo`).

Everything the harness creates carries the label
`controllerd.qualification.run=<run id>` or the fixture's project label.
Base images are public pulls (`python:3.12-slim`, `busybox:1.37`,
`haproxy:3.0-alpine`, `docker:29-cli`).

## Scenarios

Run in order; one whose requirement didn't pass is skipped with the reason.
`python3 qualification/qualify.py --list-scenarios` prints the full
docstrings.

1. `identity`: the console runs `controllerd:local`, built from the revision
   (installed package byte-identical to `src/controllerd`, compose.yaml
   unmodified, `controllerd --version`); records image ID and versions.
2. `health`: `/healthz` 200 `ok` directly and through the proxy, including
   a raw HTTP/1.0 request with no Host header.
3. `bootstrap_login`: `set-password` via `docker compose exec` (stdin), then
   login through the proxy (form, CSRF, cookie) and an authenticated page.
4. `browser_boundaries`: through the proxy, an unlisted Host gets 400; with
   the session cookie, a POST from another site's `Origin` or `Origin: null`
   gets 403 and one declaring a 20000-byte body (none sent) gets 413 at once;
   `POST /logout` with a wrong token gets 403 and the session still works; a
   same-origin POST with the CSRF token passes (409 for a job that isn't
   running); `/healthz` without Host stays 200.
5. `proxy_trust` (issue #12 stage 2b): the console's `.env` gets
   `CONTROLLERD_TRUSTED_PROXIES='["compose:<project>/qproxy@<project>_default"]'`
   (the owner's recipe) and the console is recreated. Sign-ins through
   qproxy (which replaces `X-Real-IP`, from `CF-Connecting-IP` when given,
   as the owner's HAProxy does) count against the address qproxy forwards:
   five failures claiming one address lock out that one and not another.
   Direct sign-ins to the console with a spoofed `X-Real-IP` count against
   the connection's own address. With qproxy stopped, a sign-in gets `503`
   with `Retry-After` and `/healthz` stays 200. A probe container
   (`python:3.12-slim`, run-labelled) joins the network, qproxy is recreated
   and is trusted again at once; the probe's spoofed sign-ins count against
   its own address (the detail says whether it got qproxy's former address,
   i.e. whether former-address reuse was exercised). Afterwards `.env` is
   restored byte for byte, the console recreated without the setting, and
   qproxy left running (on a new container). Every sign-in `429` in these
   checks must carry a valid `Retry-After` (whole seconds, at least 1;
   stage 2c).
6. `status`: the fixture's fresh data directory is adopted first (issue
   #12 stage 3c: `controllerd adopt --show`, then `--confirm` with the
   digest it printed; until then checks are blocked: exit 1 with the
   adopt hint, no repo read, no check result saved);
   then `status --json` and `check` inside the console list `qapp`,
   `qproxy`, `controllerd`, up to date, no errors.
7. `update_service`: a commit pushed to qapp's origin, `controllerd update
   --no-prompt`: fast-forward, qapp recreated on a new image, state.json
   record, and the exited and tfd.yml services (IDs, labels), the proxy and
   the console untouched.
8. `self_update_helper`: a README-only commit to the console's origin,
   `controllerd update --no-prompt`: the detached `controllerd-self-update-*`
   helper rebuilds the console; it comes back healthy on a new image from
   that commit; users.json, session.key (bytes, modes), the run.lock inode and
   the earlier session survive. `data/` is archived first (the rollback
   archive, kept on the VM).
9. `compose_target_env` (issue #12 stage 3a; the console's `.env` says
   `CONTROLLERD_COMPOSE_ENV_MODE=inherit`, as the owner's will, and this
   scenario sets the other `CONTROLLERD_COMPOSE_*` settings per command with
   `docker exec -e`): with a commit pushed to qapp's origin, `controllerd
   update --no-prompt` in isolated mode without `CONTROLLERD_COMPOSE_FILES`
   refuses before the checkout moves; with a project name or an extra
   compose file (`/opt/docker/qual-extra.yml`) the live labels disagree with,
   `controllerd adopt --confirm` refuses naming the label (stage 3c: such a
   selection can't be adopted) and the update is refused before anything,
   checkout unmoved; through both, qapp, qjob, qtfd, qproxy and the console
   keep their IDs, run state and labels. Then in isolated mode with the
   fixture's project and top-level file, adopted first, it deploys the
   commit: qapp recreated on a new image whose environment shows that a
   variable set only in the console's process environment did not reach
   compose's interpolation (`QUAL_PROCESS_ONLY=unset`) while the one named in
   `CONTROLLERD_COMPOSE_ENV_PASSTHROUGH` did; the others untouched. Last,
   the owner's selection (inherit) is adopted again.
10. `target_binding` (issue #12 stage 3c), with data directories of its own
   under `/opt/qual-binding-<run>` (`CONTROLLERD_DATA_DIR` per command) on
   the fixture's real stack: a fresh data directory's `check` is blocked
   (exit 1 naming `controllerd adopt --show`, no snapshot, state or notice
   written) and `build qapp` is refused naming
   `controllerd adopt --show`, qapp untouched; `adopt --show` writes nothing,
   `adopt --confirm <digest>` writes `target-binding.json` and
   `instance.json` (`0600`) and the build then runs; a digest shown before
   qtfd was stopped (then started again) is refused; an include added to
   the top-level compose file makes the target mismatched (build refused)
   until it is adopted again; a legacy data directory (the fixture's build
   records, no binding) is adopted by its first `check` (`auto-legacy`), and
   undoing that first adoption leaves builds refused with `instance.json`
   kept. The compose file is put back byte for byte and the directories
   removed.
11. `git_trust` (issue #12 stage 4a), inside the console (the image's own
   git and controllerd code, `docker exec controllerd python3 -c`): the
   image's system git config sets no `safe.directory` and no
   `url.*.insteadOf` (the fixture's checkouts are root-owned like the
   console, so `status` passed without them and the fixture needs no
   `CONTROLLERD_GIT_SAFE_DIRECTORIES`); a console job fetching a scratch repo
   whose origin URL carries a password (generated in the container, never on
   a command line) fails with git's plaintext-credentials refusal before any
   connection (a loopback listener in the container sees none), and neither
   the password nor the user name is in the job log or `jobs.json`; a scratch
   checkout chowned to uid 4242 is refused as ownership (the message names
   `CONTROLLERD_GIT_SAFE_DIRECTORIES`, never "not a git checkout") until its
   exact path is listed (`docker exec -e`), and accepted under a trailing
   `/*` entry too (the image's git is 2.46 or later). The scratch directory
   (`/tmp/qual-gittrust` in the console) is removed afterwards.
12. `storage_readiness` (issue #12 stage 3b): console containers from the
   run's console image (`docker run`, run-labelled, the fixture network and
   the console's `.env`): with a data directory in the container's own
   filesystem, `/healthz` 200 (with and without Host), `/readyz` 503, pages
   503 with `Retry-After` and no cookie, the log names the mount, nothing is
   written there, and Docker shows it `unhealthy` (the image's `HEALTHCHECK`
   checks `/readyz`); with its data directory on a bind mount but Docker
   unreachable (`DOCKER_HOST` names a socket in a bind-mounted scratch
   directory where nothing listens), the same 503s and nothing written; then
   a unix-socket forwarder to the daemon starts there (Docker coming back) and
   within 120 s `/readyz` is 200 after the console re-exec'd itself (the
   container's `StartedAt`, `RestartCount` and PID unchanged, the restart
   line logged once), `set-password` works and a sign-in reaches the
   dashboard. Last, the fixture console's own `data/` is set to the
   owner's legacy modes (locks and logs `0644`, `logs/` `0755`, no
   `cancelled-helpers/`) and the console recreated: ready, every entry's
   inode and mode and `session.key` unchanged (`jobs.json` aside, which every
   start rewrites, `0600`), the earlier session still signed in.
   "New console launches new helper" is `self_update_helper`: the console
   built from the revision launches its helper from that same image, whose
   `controllerd build` runs the new storage check (identity role helper, by
   runtime ID and the `/opt` bind) before it builds; a refusal there leaves
   no "Built and restarted" in the helper's log and fails that scenario.
13. `teardown_scope` (always, last): after the teardown nothing with the run's
   labels (or a helper, or an image the run recorded) remains as of the
   check, and every resource that predates the run still exists.

**Teardown** (after everything, also after a failure, the deadline or
SIGTERM/SIGINT/SIGHUP): it kills the console and any running self-update
helper (commands exec'd in them die too), removes the run's containers with
their anonymous volumes, runs `docker compose -p <project> down
--remove-orphans` (no `-v`, which would also delete a pre-existing named
volume that compose reused by name), then removes only the networks,
volumes and images carrying the project or run label and the images the
run recorded (every `controllerd:local` it saw), never anything from the
pre-run snapshot. No prune of any kind. It then waits 5 s and sweeps again
if anything of the run appeared: killing a client doesn't cancel a create
request Docker already accepted, and no API says when those have finished,
so one still pending after that could land after the scope check. (When
GitHub cancels a job it kills the step within seconds, so the teardown may
not finish; the VM is discarded anyway.) The guard also refuses a host that
already has a `controllerd:local` image: `build.sh` would move the tag and
the teardown remove the build, leaving the older image untagged.

## Reading the results

The workflow uploads `qualification-<run id>-<attempt>` with
`qualification.json`:

- `verdict` (`pass` only if every step passed), `outcome`
  (`completed`/`deadline`/`interrupted`/`aborted`: a console command timed
  out and the console was not confirmed stopped, so the rest was skipped), `exit_code`;
- `revision.sha`, `run_id`, `project`;
- `host`: Docker engine/CLI, compose, buildx, git, python, kernel, OS;
  `image_versions`: the same inside the console image, and `controllerd
  --version`;
- `images`: the console's and qapp's image IDs before and after updates;
  `rollback`: the archive of `data/` before the self-update;
- `steps`: `fixture`, each scenario, `teardown`, `teardown_scope`, with
  `status`, `seconds`, a short `detail` and the scenario's `doc`.

Redaction: every string is redacted as it is recorded and the whole
document again before it is written: the password, cookies, CSRF tokens,
session.key, users.json hashes and the rendered `.env` values never appear.
The job log shows the same steps (commands are logged redacted). The file
is created exclusively and rewritten after every step, so a cancelled run
still leaves what it got to.

## Adding a scenario (later stages)

In `qualkit/scenarios.py`:

```python
@scenario("my_invariant", requires=("status",))
def my_invariant(ctx: Context) -> str:
    """What this proves, in a sentence or three (shown in the results)."""
    res = ctx.must(console_exec(ctx, "controllerd", "status", "--json"), "status")
    if "something" not in res.out:
        raise ScenarioFailed("short, redacted-safe reason")
    return "short detail for the results"
```

- Registration order is run order; `requires` may only name scenarios
  registered earlier.
- Use `ctx.docker` / `ctx.compose` / `ctx.git` / `ctx.runner.run` (argv
  lists, timeouts, redacted logging), `retry()` for bounded waits, and
  `ctx.redact.add(value)` for any secret you generate or read.
- Anything new it creates must carry the run label, the fixture project, or
  be recorded in `ctx.helpers` / `ctx.images`, so the teardown removes it.
- Fixture changes go in `fixtures/owner/` (synthetic values only;
  `tests/test_qualification.py` scans for owner values).
- Add a fake-backed test in `tests/test_qualification.py` for any new guard,
  teardown or redaction logic. The scenario itself is only proven by the
  workflow run.
