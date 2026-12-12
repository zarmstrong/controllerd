# How it works

controllerd looks at every **running** service of the Compose project. A
service built from a git checkout under `/opt` is a *source repo*; a service
that runs a registry image is checked against its registry
([Registry images](registry-images.md)). Nothing is pulled, built or restarted
until you ask, in the console or with the CLI.

## Source repos

For every **running** Compose service whose `build.context` is a git checkout,
controllerd fetches `origin` and puts the repo in one of these states:

| State | Meaning | Action |
|---|---|---|
| Update available | On main/master, `origin` has new commits | Fast-forward, rebuild the services whose build inputs changed |
| Needs rebuild | On main/master and current, but the running image is older than the code | Rebuild the stale services |
| Not on main, updates waiting | Checked out on another branch while main/master moved | Offer to switch to main/master, pull and rebuild |
| Diverged | Local main/master has commits `origin` doesn't | Nothing automatic; resolve by hand |
| Not on main | On another branch, nothing new on main/master | None (manual switch available) |
| Up to date | Nothing to do | None |

Builds are `docker compose up -d --build <services>` run from `/opt/docker`,
the same command the repos' `build.sh` scripts use.

## Safety rules

- Only fast-forwards (`git merge --ff-only`). Nothing is reset, stashed or force-checked-out.
- A repo with uncommitted changes to **tracked** files is never built or
  switched automatically (untracked files are fine).
- Switching is refused when main/master is checked out in another worktree.
- The CLI and the console share one lock (`data/run.lock`), so only one run
  touches git or Compose at a time.
- The console never rebuilds its own container in place: it starts a
  short-lived helper container from its own image that does it, so the build
  survives the restart.
- Nothing is checked or acted on until the Compose setup (daemon, project,
  files, includes, env files) is the one you adopted with `controllerd adopt`,
  and it's compared again before every Compose step
  ([Target binding](target-binding.md)).
- Compose only pulls, builds or recreates when the live containers carry the
  project, directory and files controllerd is configured for, with a
  defined environment ([Compose target and environment](compose-target.md)).
- A rebuild is `docker compose up -d --build <services>`, which also builds,
  starts or recreates what those services depend on (`depends_on`, build
  `service_contexts`). Before it runs, that dependency tree is checked: the
  console itself, remote build contexts, other checkouts and services built
  from files outside the checkout are refused. Services that run a registry
  image are allowed, so Compose may recreate such a dependency (a database)
  when its configuration changed, or start it and pull a missing image when
  it isn't running.

## How "needs rebuild" is decided

A service's build inputs are its context directory, a Dockerfile or
`additional_contexts` elsewhere in the same repo, and the inputs of services it
builds `FROM` via `service:` contexts. Inputs outside the checkout block
automatic builds.

After every build controllerd records, per service (`data/state.json`): the
commit, the running image ID, a hash of the compose `build:` settings, and a
fingerprint of the uncommitted inputs (tracked changes, plus untracked files
the build would send, by name, mode and content, after `.dockerignore`). A
service is stale when any of these no longer match, or `git diff` shows changes
to its inputs between the recorded commit and `HEAD`.

Without a usable record (never built by controllerd, or its image was replaced
by hand) it compares the last commit touching the inputs with the image's
creation time, and likewise when local changes were last made (by ctime, which
copying tools can't set back): anything newer than the image makes the service
stale; otherwise the current state is recorded as built.

Limitations:

- **Git-ignored files are not tracked.** Build contexts here hold runtime data,
  dependencies, caches and agent worktrees by the thousand, mostly never
  `COPY`ed, so counting them would flag images as stale forever. If a service
  `COPY`s git-ignored build output produced on the host, rebuild it by hand
  after changing that output.
- Before controllerd's first build of a service, a `chmod` of a tracked file
  or a directory isn't detected: checkouts and pulls rewrite files and
  directories change with their contents, so those times can't tell a real
  change from routine git activity. After a build, the record catches it.
- Build secrets: file-backed ones count by file metadata (size, times, inode;
  never content). A change to an environment-backed secret (`environment:`) is
  not detected: compose reads it from its own environment, and keeping any
  hash of the value would leak it. Services using build secrets are always
  built with `--no-cache`, since BuildKit keeps secrets out of its cache keys.
- Before controllerd's first build of a service, its image is assumed to match
  the current compose build settings (args, target, platform): Compose doesn't
  label images with the settings they were built with, and the shared compose
  file's timestamps would flag every service at once. After a build, the
  record catches setting changes. The same goes for the files: an image
  built by hand from uncommitted edits that were later undone looks like one
  built from the clean checkout. Rebuild once through controllerd to be sure.
- A build counts as current only if no input, nor any input directory,
  changed while docker was reading it. Files that a running service creates
  or deletes in a build input directory during a build (logs, say) therefore
  mark that service as needing a rebuild. Keep such files out of build
  contexts. The compose configuration is read the way compose reads it
  (`docker compose config`, and `config --environment` for the variables it
  interpolates with), so includes, `extends`, env files and
  `COMPOSE_DISABLE_ENV_FILE` follow compose's own rules. If compose resolves
  different build settings after a build than the ones checked before it,
  the services of that build are marked as needing a rebuild. A compose
  edit made and undone entirely while a build runs can't be seen this way.
- If a git hook (post-merge, post-checkout) changes tracked files during an
  update or switch, controllerd stops before building and asks you to review.
- Automatic updates build only committed code: tracked edits are refused
  right before docker starts. Compose builds from the live checkout, though,
  so an edit saved while docker is reading the files can still reach the
  image. controllerd notices afterwards, marks the job failed and the service
  as needing a rebuild, but the restarted container is already running it.
- Commands (git, hooks, docker) are stopped with everything they started.
  A process that detaches into its own session is stopped too if it still
  holds the command's output; one that detaches and closes its output can't
  be traced and may outlive the job. Such a process is signalled only
  through a pidfd opened when it was found (Linux 5.3+), so a signal never
  reaches a later process given its pid; without pidfd support it isn't
  signalled at all, only logged, and may outlive the job.
- No signal goes to a process that merely reuses a command's pid. A
  command's process group is signalled (by its ID, the command's pid) only
  while the command itself hasn't been reaped, so that ID can't have been
  reused. The command is reaped only after its group is stopped: when it
  exits and something it started is still in its group, that is stopped
  first (SIGTERM, SIGKILL after the kill grace), and nothing signals the
  group once the command is reaped. The command itself gets each signal
  once, through its group. Detached processes (the ones holding the output
  above) are pinned by pidfds.
- These guarantees are for Linux, which is what controllerd supports (the
  container, or a Linux host). Elsewhere, stopping what a command started
  is best effort: without `os.waitid` (macOS before Python 3.13) a
  command's exit can't be seen without reaping it, so leftovers in its
  group get one SIGKILL right after the reap, in a brief window where its
  pid could in principle be reused; without `/proc` (macOS, FreeBSD) a
  command's group can't be checked for leftovers, so they get one SIGKILL
  before the reap, with no SIGTERM and grace first.
- Untracked files that a context sends but no `COPY` uses (notes, logs) still
  make the service stale. Add them to the context's `.dockerignore`; that also
  keeps them out of the image.

## How checks are queued

The console runs one job at a time. A scheduled check that comes due while
another job runs (a long build, say) waits and runs as soon as that job
ends, instead of being skipped until the next interval. However long it
waited, it counts once, and the next scheduled check is
`CONTROLLERD_CHECK_INTERVAL` after it *started*, so a long build doesn't
cause two checks back to back. While a CLI run holds the run lock, nothing
is started (the console tries again every 15 seconds), so the job history
doesn't fill with "Not started" jobs; if a CLI run takes the lock in the
moment between that test and the job, the job is recorded as not started
and its work stays queued.

The same queue takes *change signals*: a repo whose upstream changed, with
the new commit when it is known. The [ref watch](#the-ref-watch) sends
them; signed webhooks will in a later release. A signalled
repo waits `CONTROLLERD_SIGNAL_DEBOUNCE` seconds (default 10) from its first
signal, so a burst of pushes becomes one fetch; then one **targeted check**
(a `check-repos` job, "Check alpha" or "Check 3 repos" in the job list)
covers every repo signalled by then:

- It runs the same target check as a full check first (not adopted or not
  matching: refused, nothing read or written).
- A repo whose signalled commit is already the last check's remote head
  (and whose row has no error) is skipped without a fetch, and without a
  job when that is known before one starts.
- The others are fetched and inspected exactly as a full check does, and
  only their rows are replaced in the saved check. The rest of the
  dashboard, its "Last check" time and the registry images stay as the
  last full check left them. No registry or GitHub request is made.
- Their new states are announced on Discord as a full check would, once
  per state. An action taken after the targeted check started wins: what it
  resolved isn't announced.
- A full check (scheduled, or **Check for updates**) covers every queued
  repo. A signal that arrives during a check is covered by it when that
  repo's fetch hasn't started yet, and is queued for afterwards otherwise.
- A targeted check that is refused, cancelled or fails drops its repos (the
  job's log names them); the next full check covers them. Before any check
  has been saved, a signal starts a full check instead.

A signal never builds, pulls, merges or switches anything. With
`CONTROLLERD_CHECK_INTERVAL=0` there is no scheduled check, but signals are
still handled. Shutting down drops whatever is queued. The CLI's
`check --notify` sends its notice before it lets go of the run lock, so a
targeted check can't slip in between and make that notice look stale.

## The ref watch

Between checks, the console asks each repo's remote where its tracked branch
(`main` or `master`, as the last check found it) is now:
`git ls-remote origin refs/heads/<branch>` in the checkout, every
`CONTROLLERD_REF_WATCH_INTERVAL` seconds (default 900, every 15 minutes;
`0` turns it off). The first round runs one interval after the console
starts, each later one an interval after the previous round ended. The
remote is `CONTROLLERD_REMOTE`, and git runs with the same environment, SSH
key and `CONTROLLERD_FETCH_TIMEOUT` as a check's fetch. A listing transfers
no objects and writes nothing, in the checkout or in `data/`, so it works on
any git host (GitHub, GitLab, Gitea/Forgejo, Bitbucket, self-hosted) with no
token and no inbound port.

- The repos are the last saved check's rows: no Docker or Compose command
  runs. Before any check has been saved, the watch waits for one.
- A branch whose tip differs from the commit the last check saw (or that
  the remote no longer has) becomes a change signal: a
  [targeted check](#how-checks-are-queued) of that repo, `ref-watch` in the
  job list's user column, which fetches it and announces a new state on
  Discord once, as a check does. Unchanged repos get no job.
- The watch signals a repo when its branch moved since the watch last
  listed it (and once after the console starts, when the branch differs
  from the last check). A tip that hasn't moved isn't signalled again, so
  if the targeted check fails or is refused, it isn't retried every round;
  the next full check covers the repo.
- A repo whose remote can't be listed keeps the row the last check left.
  There is no Discord post for it, only one line in the console's log when
  the listing starts failing (the repo's name, not git's message, which can
  contain the remote's URL). The next check's fetch shows the error.
- It never takes the run lock, so it keeps going while a build or a CLI run
  holds it; the targeted check it asks for waits for them, as any other.
- While the last job found the Compose target not adopted or not matching
  (the dashboard's banner), rounds are skipped; they resume once a check
  finds it matched. Before any job has run since the console started, the
  first targeted check's own target check decides.
- It never builds, pulls, merges or switches anything.

Each round costs one small request per repo. With the default interval that
is 4 requests per repo an hour, twice the hourly check's 2 (its fetch and
its default-branch listing), each much smaller than a fetch. Set a longer
interval, or `0`, once webhooks deliver pushes.

## Cancelling

Cancel (or stopping the console or CLI) stops the running job's commands:
SIGTERM to each command's process group, SIGKILL 10 seconds later. The one
exception is `git merge` / `git switch`, which always run to completion (or
their 60-second timeout), even on Ctrl-C or SIGTERM: killing git mid-checkout
can leave a half-updated tree and a stale `index.lock`. Cancellation takes
effect right after them. The console's shutdown waits for that, which is why
`compose.yaml` gives it a 120-second `stop_grace_period`.

Cancelling a build stops `docker compose`, not the Docker daemon: a container
stop or start the daemon already began still completes after the job ends, so
an action started right after a cancelled build may find a service mid-restart
(Compose then fails or waits; nothing is corrupted).
