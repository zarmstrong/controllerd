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
  touches git or Compose at a time; every action on a checkout also locks
  that checkout (`.git/controllerd.lock`), so another controllerd instance
  can't act on it at the same time.
- Rebuilds and pulls keep the replicas that run, and refuse while another
  container shares the namespaces or volumes of one they may recreate, as
  far as Docker's records show it: a name swapped between containers can
  hide one
  ([Replicas, joined containers and the checkout lock](#replicas-joined-containers-and-the-checkout-lock)).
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

## Replicas, joined containers and the checkout lock

**Replicas stay as they are.** Without `--scale`, `docker compose up`
scales a service back to its compose-file count (1 by default), so a
rebuild would remove the extra replicas of a service started with
`docker compose up --scale`. Every `up` controllerd runs (a build's `up --build`, a
pull's `up --no-deps`, and the self-update helper's build) passes
`--scale <service>=<count>` for each service it may act on: for a build, the
selected services and what `up` starts along with them (their
`depends_on`, which includes the services they join or link to); for a
pull, the pulled services. A service used only as a `service:` build
context is built by `up --build` but not recreated, so it gets no
`--scale` and isn't checked. The count is
the service's running, restarting and paused replicas (`docker compose run`
containers aren't replicas), read right before the target binding's last
check and the start of the Compose process (for a pull, at least what it
counted earlier). The log
shows the command before that count, with
`[--scale <service>=<replicas counted right before the start>...]` where
the values go, and, once the Compose process has ended (whether it
succeeded, failed or was cancelled), the values it was given: "Kept the
replicas: app 2, db 1 (passed as --scale)". Nothing is logged while the
process starts, so a log write that stalls can't hold up a cancel.
The binding's check reads the compose files once more after that count, and
Compose reads the containers again itself a moment after it starts; a
replica added or a container joined in that time isn't seen.
After `up`, each of those services must run
at least that many replicas again, and each service the build or pull was
asked to restart at least one (also one that had exited before the count,
so it had no replica to keep); otherwise the build or pull fails, naming
them and the `docker compose logs` to read. Dependencies a build starts
along aren't held to that. One exception: a one-shot that
a service the same `up` acts on waits for with
`depends_on: {<it>: {condition: service_completed_successfully}}` (a migration) is meant to
exit, so its replicas that exited with code 0 during the `up` count
as kept. "During the `up`" is told from the daemon's own records, never
from controllerd's clock (the daemon may run on another host whose clock
is off): the container didn't exist at the last check (Compose created
it), or its start or finish time (`State.StartedAt`, `State.FinishedAt`)
changed since that check read it. One that exited non-zero, had already
exited before the `up` (same times as at the last check), or is missing
is still short. Which services those are comes from the compose config
the last check read. A failed read counts everything short. What that read
counted is then checked by container ID, never by name (a pull's image
check, a build's records): a container removed or replaced since can't be
checked, and the build or pull fails. Each container counted is kept with
the service it was counted for, as the read that counted it gave it; when
two services' counted containers share a name or an ID (the one-shot
recount saw another container under a name already counted), controllerd
can't verify what runs and the build or pull fails. A build checks every
counted container of each service it records, and records a service
only when they all run the same image ("the containers of \<service> run
different images" otherwise; not recorded, the build fails). The same
goes for a stopped dependency the build started along: its running
containers and its one-shot containers that completed during the `up`
are all checked. When the read after `up` failed, or can't be verified,
the build records no service at all: every build record it marked
incomplete stays so (the next update rebuilds them), and the build
fails. So a changed `deploy.replicas`
(or `scale:`) in the compose file is **not** applied by a rebuild or a pull:
scaling stays a manual step (`docker compose up -d --scale <service>=<n>`).

**Containers that joined a recreated one.** A container that shares
another container's network, IPC or PID namespace
(`network_mode: service:x`, `container:<name or ID>`, `docker run --network container:...`,
likewise `ipc`/`pid`) or took its volumes (`volumes_from`) stays on the old
container when Compose recreates that one, and loses it. Every `up`
controllerd runs refuses when it finds such a container running, restarting or
paused anywhere on the daemon, joined to any container of a service `up`
acts on, whatever that container's state (`up` also starts a stopped one
as a new container, and removes the ones above the scale): in another Compose project, with no project
(a plain `docker run`), or a `docker compose run` container of any project,
this one's included. It looks at what each container joined when it was
created (`docker inspect`: its `NetworkMode`, `IpcMode`, `PidMode` and
`VolumesFrom`, resolved as the daemon resolves them: full ID, current name
or unique ID prefix, in that order) and, for `volumes_from` only, at the
compose file (a running service outside what `up` acts on whose
`volumes_from` names one of them as a service; a `container:` entry is
only ever checked as the joiner's live reference).

**Containers that share a namespace are updated by hand.** controllerd
doesn't update a container that shares another container's network, IPC
or PID namespace together with that container. This includes a service
whose compose file says `network_mode: service:x` (likewise `ipc`, `pid`)
when the same `up` acts on both: it refuses, whether `x` is running or
not. Compose does recreate such a joiner along with `x` when it recreates
`x`, but it also restarts `x` under the same container ID, which gives it
a new namespace, without recreating the joiner: when `x` was stopped,
when a network `x` uses changed, or when `x` depends on a service with
`restart: true` (in its `depends_on`) and that service is recreated. The
joiner then stays in the old namespace, cut off, and every check after
the `up` still passes (the container IDs and the replica counts are
unchanged). controllerd doesn't try to predict when Compose does this.
The refusal names the joiner and the container it shares, and how to
update them by hand: in the compose directory, run
`docker compose up -d --force-recreate <donor service> <joiner service>`
(for `web` with `network_mode: service:app`:
`docker compose up -d --force-recreate app web`).

`volumes_from` is different: starting or restarting a container doesn't
change its volumes. So a replica of a service the same `up` acts on, whose
`volumes_from` names service `x`, `up` acting on `x` too, passes when the
reference Docker holds is the full ID of a container of `x` (what Compose
writes for it), whatever that container's state: one such reference per
entry naming `x`. When the same `volumes_from` also has a fixed
`container:<name or ID>` entry, nothing of it is exempt (its reference can
be the very ID Compose writes for `x`, and the two can't be told apart):
every reference that reaches a container `up` acts on refuses. Any other `volumes_from`
join (a fixed `container:<name or ID>` in the compose file, a reference
the compose file doesn't explain, a `docker compose run` container, a
container of another project or none) refuses like a namespace join, and
is followed through the chain below.

Docker keeps a `container:<name>` reference as it was given,
and `docker rename` doesn't update it, so a running container can still
share the namespace of a container that has since been renamed. A running,
restarting or paused container whose reference matches no container now,
or matches an ID prefix that several containers share (whichever they
are: Docker refuses such a reference, so the container it named was
renamed or removed since), refuses as "can't verify". The refusal names it and
the reference: the container it joined may have been renamed, and
controllerd doesn't track renames. Instead, a reference only counts as
current if the container it names now already existed when the joiner
took the join: when it started, for a namespace (Docker joins it at each
start), or when it was created, for volumes (Docker copies them then). A
reference that names a container created later (the original was renamed
or removed and another one took its name) refuses as "can't verify", and
so does one whose `Created` or `StartedAt` time can't be read, unless it
names a container `up` acts on (then it refuses as a joiner anyway).

**A known limit: a swapped name.** Docker keeps no record of renames, so
one case looks exactly like a correct join and isn't caught. Say a sidecar
C joined `container:vpn` (container A). Then A is renamed, and an *older*
container B is renamed to `vpn`. C's reference now names B, which existed
before C started, so it counts as current, and C isn't refused; recreating
A then leaves C on the old A's namespace. Nothing `docker inspect` reports
tells the two apart. A reference by full container ID can't be swapped
(Docker never reuses an ID, and looks a full ID up before any name). A
reference by name or by ID prefix can: a container renamed to that name
(or to that prefix: a name wins over a prefix) is what it names from then
on, and when that container is older than the joiner, the check takes it
for the one joined. If you rename containers that others joined, recreate
those joiners yourself after an update (as above: starting them again
isn't enough); joins that must always be caught can name the container by
its full ID.

A join is also followed through the container it names, in any state: if C
joined B's network namespace while B was in A's, C stays in A's even after
B has stopped, and `volumes_from` copies B's volumes, including those B
took from A. So a running C refuses when the chain (C -> B -> A, the same
kind of join at every step) reaches a container `up` acts on; the refusal
names the chain. Each step is resolved and checked for staleness the same
way, with the same limit (a swapped name at any step isn't caught). A step that can't be verified (a reference that names nothing, a
stale one, B started again after C joined it, or a chain longer than 16
steps) refuses as "can't verify". A loop of joins ends the chain. Only
the `volumes_from` joins described above are exempt (a replica of a
service `up` acts on that joined another container is followed too),
`docker compose run` containers never are, and a stopped joiner doesn't
count. None of this refuses anything when `up` acts on no existing
container.

The check runs early, before a build or pull writes anything
(an update's or switch's fast-forward comes before its build and stays: the
refusal lists it, as every refusal lists the steps taken), and again right
before the Compose process starts (after the other checks, but before the
target binding's own last check, which stays the very last step:
[Target binding](target-binding.md#checked-again-before-compose-acts)),
from one fresh read of the compose config and one of every container. That
last check repeats the label check first (project, working directory,
config files and labels: a top-level `name:` changed in the meantime is
caught here). Then, if that config's `up` would act on a service the earlier
label check didn't verify (say a `depends_on` added in the meantime), it
refuses ("the Compose file changed since the check"). Then come the
replicas and the joins. A refusal there starts no
Compose process and puts back the build records a build had marked.
After this read, the binding's check reads the compose files again (an
`include:` or env file changed meanwhile refuses there, with nothing
started), and then Compose reads the compose files and the containers
itself a moment after it starts. A container added or one that joins
another while the binding's check runs, or in that moment after, isn't
caught, and neither is a swapped name (the known limit above). A read
that fails refuses too ("can't verify which containers join ..."). The
refusal names each such container, whose it is, what it joins, and says to
update them together by hand. Starting a joiner again after the update
isn't enough: one that names the old container by its full ID can't start
once that container is gone, and a `volumes_from` joiner keeps the volumes
it copied from the old one. Run the update, then recreate each joiner so
it joins the new container: for a Compose service, in the compose
directory,
`docker compose up -d --force-recreate <donor service> <joiner service>`;
for a container started with `docker run`, remove it and run it
again with the same options. (While a joiner runs, controllerd refuses the
update; a stopped joiner doesn't count, so stop it first if controllerd is
to run the update.) Named volumes that several services or
projects mount aren't joins and never refuse: the volume outlives the
recreation.

**Named volumes are never recreated by controllerd.** Compose deletes and
recreates a named volume whose definition changed only after a yes at its
prompt ("Volume ... exists but doesn't match configuration in compose file.
Recreate (data will be lost)?"). controllerd runs every compose command
with its input from `/dev/null` and never passes `-y`/`--yes`, so nothing
answers yes: such a volume is left as it is.

**The checkout lock.** Two controllerd instances with different data
directories have different run locks, so both could otherwise fetch, merge
and build the same checkout at once. Every action that changes a checkout
or builds from it takes `controllerd.lock` in that checkout's git directory
(`git rev-parse --git-common-dir`: a checkout and its linked worktrees share
one), on top of the run lock: `update` (from before its fetch through its
last compose command), `switch`, `build`, update all (per repo), the
console's self-update hand-off and its helper's build. It is held until the
action's last compose command for that checkout has ended, and released
however the action ends. Because a build reads the whole working tree, the
action also takes the locks of every initialized submodule (recursively, in
the submodule's own git directory) and of every other repo controllerd
manages that sits inside the checkout, all in one fixed order; a submodule
that isn't initialized has no lock, and a busy one makes the action refuse
as Busy, naming that checkout. Which locks those are is read again once
they are all held (another instance may have changed the tree while this
one waited, say a switch that brings a submodule back): when more are
needed now, all are released and taken again, in the same order and
within the same wait. After 5 tries the action refuses: "its submodules
(or the repos inside it) kept changing while controllerd took the checkout
locks". Within one action a lock is taken once: one it holds already is
recognized by the file (its device and inode), not only by its path, so a
git directory that moved while its lock was held (git absorbing an
old-form submodule's `.git` into the superproject's `.git/modules/`
during a recursive checkout) is still held, never locked a second time.
Checks (they only fetch) and image pulls (no
checkout) don't take it. It is taken without waiting: if another process
holds it, the action refuses as **Busy** (the CLI exits 75, "the checkout
\<path> is busy: another controllerd instance (one with a different data
directory) or another process is acting on it"; a console job ends failed
with that message; update all skips that repo and goes on with the
others). The CLI's `--wait-lock SECONDS` bounds the wait for both locks
together. The self-update helper, which waits up to 10 minutes for the run
lock while the console's job ends, takes the checkout lock after it, within
what is left of those 10 minutes; the console lets go of the checkout lock
before its job ends, so the helper never waits on it. The file is created
on first use, mode `0600` whatever the umask, and never removed, truncated
or replaced; git ignores it (it is inside `.git`) and the working tree stays
clean. controllerd refuses (naming the path) a lock path that is a symbolic
link or not a regular file, or one it can't create or open (a read-only
`.git`). A controllerd from before this version doesn't know the lock.

**Known limitation.** Two instances acting on the same Compose project from
*different* checkouts (each built from its own clone) aren't detected: the
lock is per checkout.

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
