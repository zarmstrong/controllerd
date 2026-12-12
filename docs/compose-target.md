# Compose target and environment

Every `docker` and `docker compose` command controllerd runs is bound to one
Compose project, one set of compose files and one environment. Before it
pulls, builds or recreates anything, it checks that the live containers
belong to that selection, so a wrong setting refuses instead of acting on the
wrong stack.

The short version: set `CONTROLLERD_COMPOSE_PROJECT` and
`CONTROLLERD_COMPOSE_FILES` ([Getting started](getting-started.md#2-create-the-data-directory-and-env)).
The rest of this page is the exact rules.

## Upgrading from 0.3 or older

**Breaking change in 0.4.0.** The default is now
`CONTROLLERD_COMPOSE_ENV_MODE=isolated`, which needs
`CONTROLLERD_COMPOSE_FILES` before it pulls, builds or recreates anything.
An existing install that relies on Compose reading controllerd's own process
environment (build args, `${VAR}` interpolation from the console's
variables) or on Compose's native file discovery (`docker-compose.yml` and
its overrides in `/opt/docker`, `COMPOSE_FILE` in `/opt/docker/.env`) sets
`CONTROLLERD_COMPOSE_ENV_MODE=inherit` and leaves the project and files
unset: every docker/compose command then keeps the arguments, directory and
environment it had (so config hashes and build records stay valid), except
that every `docker compose up` now passes `--remove-orphans=false` (below),
and that `PWD` is set to the compose directory (the value Compose used
itself when `PWD` was unset, as it is in the console).
An install that set `COMPOSE_REMOVE_ORPHANS` (in its environment or in
`/opt/docker/.env`) to have controllerd's updates clean up orphan containers
loses that: run `docker compose up -d --remove-orphans` (or `docker compose
down`) yourself when you want them gone.

## Environment

**Environment.** Every `docker` and `docker compose` command controllerd
runs (reads, actions, `docker inspect`, the self-update helper's `docker
run`, its clean-up) gets one environment; git keeps its own (the whole
process environment). Values are never logged or stored.

- `inherit`: controllerd's whole process environment, with `LC_ALL=C` and
  the non-interactive git/ssh defaults (what git gets), with `PWD` set to
  the compose directory, the value Compose would use itself when `PWD` is
  unset.
- `isolated`: only these, when set in controllerd's process environment:
  `PATH`, `HOME`, `SSH_AUTH_SOCK`; Docker's connection, configuration and
  platform: `DOCKER_HOST`, `DOCKER_CONTEXT`, `DOCKER_CONFIG`,
  `DOCKER_CERT_PATH`, `DOCKER_TLS_VERIFY`, `DOCKER_TLS`,
  `DOCKER_API_VERSION`, `DOCKER_DEFAULT_PLATFORM`, `DOCKER_BUILDKIT`,
  `BUILDKIT_PROGRESS`, `BUILDX_BUILDER`, `BUILDX_CONFIG`; Compose's file,
  project, env-file, profile and output controls: `COMPOSE_FILE`,
  `COMPOSE_PROJECT_NAME`, `COMPOSE_PATH_SEPARATOR`, `COMPOSE_ENV_FILES`,
  `COMPOSE_DISABLE_ENV_FILE`, `COMPOSE_PROFILES`, `COMPOSE_PARALLEL_LIMIT`,
  `COMPOSE_IGNORE_ORPHANS`, `COMPOSE_BAKE`, `COMPOSE_ANSI`,
  `COMPOSE_PROGRESS`, `COMPOSE_STATUS_STDOUT`. Then the
  policy's own `LC_ALL` (`C`), `GIT_TERMINAL_PROMPT` and `GIT_SSH_COMMAND`
  (as git gets them) and `PWD` (the compose directory), then the names in
  `CONTROLLERD_COMPOSE_ENV_PASSTHROUGH` that are set. Nothing else: not
  `TZ`, `HOSTNAME`, `LANG`/`LC_*`, `PYTHON*`, `CONTROLLERD_*`, tokens or
  any unrelated variable, unless passed through by name. Compose still
  reads its own `.env` (and `COMPOSE_ENV_FILES`); controllerd's `.env` is
  never exported to it (it only configures controllerd), and pass-through
  values come from the process environment only.
- Both modes: `COMPOSE_EXPERIMENTAL_GIT_REMOTE=false` and
  `COMPOSE_EXPERIMENTAL_OCI_REMOTE=false`, over any value in the process
  environment or a pass-through name. Compose's git and OCI remote loaders
  are then off: a remote `include:` or `COMPOSE_FILE` entry (`git@...`,
  `https://...git`, `oci://...`) fails to load before anything is fetched
  (Compose checks both variables before it fetches; a `.env` file doesn't
  set them). controllerd can't bind a remote reference ([Target binding](target-binding.md)),
  so it reports the failure as "can't verify: the compose files use a
  remote reference, which controllerd can't bind" (`adopt --show`, checks
  and actions). Include a local copy instead.

The self-update helper gets the console's variables by name (`docker run -e
NAME`, no value on the command line), these settings included, and applies
the same policy to its own build. The values the console uses for
`CONTROLLERD_COMPOSE_ENV_MODE`, `_FILES`, `_PROJECT` and `_PASSTHROUGH` always
go with it, even when the console read them from its `.env` file
(`CONTROLLERD_ENV_FILE`), which the helper may not be able to read: under
private names (`CONTROLLERD_HELPER_COMPOSE_ENV_MODE`, `_FILES`, `_PROJECT`,
`_ENV_PASSTHROUGH`) that the helper reads first and that Compose never gets
in either mode, so the helper's Compose interpolates what the console's did
(the settings' own names reach it only when they are in the console's
process environment, like any other variable). It doesn't get the console's `HOME` and
`PATH`: Docker gives it the image's (`ENV`), else its defaults. And `docker
run -e NAME` can't unset a variable: a name the console doesn't have keeps
the image's value (say `PYTHON_VERSION`). Its `sh -c` (dash) exports `PWD`
(the image's working directory), owns the shell variables listed above, and
drops every variable whose name isn't a shell variable name
(`[A-Za-z_][A-Za-z0-9_]*`: `APP.TAG`, `A-B` never reach the helper's
controllerd). So before launching the helper the console reads the helper's
environment back: it runs a throwaway container started exactly as the
helper is (the same image, `-e` names and launch environment, `--entrypoint
sh` and script; `--rm`, no network, no mounts, named after the helper with
`-envprobe`), whose script runs `python3` to print its environment instead
of `controllerd build` (bounded by a timeout; the values stay in memory,
never logged or written). It applies the same policy to that environment
and compares it with what its own Compose gets: if any name differs or is
set on one side only (`HOSTNAME` and the names controllerd defines left
out: the settings it reads, the `CONTROLLERD_HELPER_COMPOSE_*` names and the
ones it sets for the helper; any other `CONTROLLERD_*` name is compared like
every variable), or the probe fails or times out (its container is then
removed), the self-update is refused before anything is launched or
written, naming the variables (never their values). Make both match: don't override a variable
in the console's environment (its compose `environment:` or `docker run
-e`) that the image sets otherwise, set it in the image (`ENV`), or leave
it out of what Compose gets (a name the helper's shell drops can only be
renamed or left out). `PWD` never differs: a console started
without a shell has none and the helper's shell exports its own (the
image's working directory), but in both modes Compose gets the compose
directory as `PWD` (every docker/compose command runs there; plain
`docker` commands get it too and ignore it), on both sides.

## Project and files

**Project and files.** With `CONTROLLERD_COMPOSE_PROJECT` set, every compose
command gets `-p <project>`; with `CONTROLLERD_COMPOSE_FILES`, one `-f <file>`
per file in order (which also turns off Compose's automatic override files
and `COMPOSE_FILE`). Commands still run in `CONTROLLERD_COMPOSE_DIR`. Unset:
no `-p`/`-f`, as before.

## Orphans

**Orphans.** controllerd never removes orphan containers (those of services
no longer in the compose files, finished `docker compose run` containers):
every `docker compose up` it runs, the self-update helper's included, passes
`--remove-orphans=false`, which Compose prefers over `COMPOSE_REMOVE_ORPHANS`.
So `COMPOSE_REMOVE_ORPHANS`, from the environment or a `.env`, is ignored for
controllerd's commands, in both modes; `COMPOSE_IGNORE_ORPHANS` still
silences Compose's orphan warning. To clean up orphans, run `docker compose
up -d --remove-orphans` (or `docker compose down`) yourself.

## Refusals

**Refusals.** The rules below refuse actions only; reads (status, check,
the dashboard's refresh, `update --dry-run`) aren't refused by them, but
they run only while the target is adopted and matches its binding
([Target binding](target-binding.md): otherwise they are blocked). Isolated mode without
`CONTROLLERD_COMPOSE_FILES` can't be adopted, so there checks are blocked
too until the files are set (or the mode is `inherit`) and the target
adopted. An action (update, update all, build, switch, pull,
the self-update) refuses, with nothing changed (no fetch, merge or switch,
no container, record, snapshot or state write), and says so ("nothing was
changed"):

- in isolated mode without `CONTROLLERD_COMPOSE_FILES`, at its start:
  "CONTROLLERD_COMPOSE_ENV_MODE is isolated (the default) but
  CONTROLLERD_COMPOSE_FILES is not set ...: set CONTROLLERD_COMPOSE_FILES to
  the stack's top-level compose file(s), in order ..., or set
  CONTROLLERD_COMPOSE_ENV_MODE=inherit to keep Compose's native file
  discovery ... This configuration can't be adopted: until
  CONTROLLERD_COMPOSE_FILES is set (or the mode is inherit) and the target
  adopted ..., actions refuse and checks are blocked". Docker refuses again
  right before any compose pull/build/up.
- when the live containers don't match the selection. Checked:
  - for the whole stack before `controllerd update` (not `--dry-run`) and
    the console's "update all" fetch anything, and before `controllerd
    pull`'s first check when there is no snapshot yet: every service
    `docker compose config` reports. A selection that names a project with
    no containers, next to the stack's own started from the compose
    directory or one of its parents (with files set: from the first file's
    directory), refuses here rather than finding nothing to update (a new
    stack with no containers at all is fine). `config_files` (below) is compared there for
    the services an update could act on: the discovered repos' services and
    what compose starts or builds along;
  - for a repo's services and what compose starts or builds along, before
    an update or switch of it fetches (`controllerd switch` included, before
    it shows the branch), and before a build writes anything; a `build`,
    `switch` or console action whose repo isn't found checks the whole stack
    first, so a wrong project is named as such;
  - again, read fresh, right before every compose pull, build and up, for
    what that command acts on according to the compose config read at that
    moment, and the services the action checked before (another client may
    have recreated a container meanwhile, or the compose file may have
    gained a `depends_on`, say during a long `build --no-cache`; about 1.5s
    per command on a 70-service stack). `up` acts on its services and,
    transitively, their `depends_on` (also `network_mode`/`volumes_from`
    `service:` and `links`) and `service:` build contexts; `up --no-deps`
    (image pulls) only on its services and their build contexts; `build` on
    its services and their `service:` build contexts; `pull` on its
    services. And in the console before it launches the self-update helper,
    which checks again.

  From `docker inspect` label maps of every container Compose manages,
  daemon-wide: those with a compose service label and
  `com.docker.compose.config-hash`, the label Compose itself lists its
  containers by (`docker compose run` one-offs of any project left out of
  every rule). Compose also stamps the project and service labels on the
  images it builds, so a plain `docker run` of such an image (the
  self-update helper is one) carries them, but not the config hash: Compose
  never acts on it, and no rule looks at it. The rules apply against the
  project `docker compose config` reports with the same arguments and
  environment:
  - with files set, each of the project's containers must have
    `com.docker.compose.project.working_dir` equal to the first file's
    directory, and `com.docker.compose.project.config_files` must name
    exactly those files, in order, as Compose joins them (`a.yml,b.yml`),
    for the services acted on: compared as written, then canonically on
    both sides (a stack started through a symlinked directory matches files
    named by their real path, and the other way round). Compose joins the
    paths with `,`, so a path containing a comma only matches when spelled
    the same on both sides. A container of another project with one of the
    checked services and that working directory means the selection points
    at the wrong project;
  - without files, controllerd doesn't predict which files (and so which
    working directory) Compose's own selection would pick (`COMPOSE_FILE`,
    `.env` files, parent directories, remote files); it checks that the live
    containers are consistent instead:
    1. same project, same directory: every container of the project (of the
       checked services) carries a `working_dir` label, and all of them carry
       the same one (different ones refuse). `config_files` isn't compared
       (a container started straight from an included file, like one
       started with `docker compose -f /opt/docker/tfd.yml up`, is fine);
    2. wrong project: a container of another project with one of the
       checked services refuses, naming that project and
       `CONTROLLERD_COMPOSE_PROJECT`, when its `working_dir` is the directory
       the project's containers share, or the compose directory or one of
       its parents (Compose's default file discovery searches upwards from
       the compose directory, so that is where a stack controllerd's
       Compose would pick up can live);
    3. a project with no containers of the checked services passes (Compose
       creates them), unless rule 2 applies.
  - a service with no container at all is fine (Compose creates it);
  - containers of other services, those of services no longer in the
    compose files included, aren't checked: `up` leaves them alone (see
    [Orphans](#orphans) above). Paths compare canonically (symlinks resolved).

  The refusal names the container, the label, what it expected and found,
  and the setting to fix (`CONTROLLERD_COMPOSE_FILES`,
  `CONTROLLERD_COMPOSE_PROJECT=<the project found>`). Anything that can't be
  read (`docker compose config` or `docker ps` fails or times out, `docker
  inspect` fails for a reason other than a container that just went away,
  unparsable output) refuses too ("can't verify the Compose target"),
  right before a compose command as well: the command doesn't start, and
  the build records a build had marked incomplete are put back as they were
  (likewise when the job is cancelled before `up` started: `build
  --no-cache` alone recreates no container).

  A refusal after the action already attempted a step that may have changed
  something lists each step with its known outcome: "Steps taken before
  this refusal: ...". Every attempt counts, whatever its outcome: a `git
  fetch` that started ("fetched origin for \<repo>", or "tried to fetch
  origin for \<repo> (it failed; some remote-tracking refs may have
  moved)": git fetch isn't atomic), a write to the status snapshot or the
  build records ("saved the status snapshot", "recorded assumed builds for
  ...", "marked the build records of \<services> as incomplete, then put
  them back"), a fast-forward or switch of a checkout ("fast-forwarded the
  checkout of \<repo> to \<commit>"), and a compose command once its process
  started ("ran `docker compose build --no-cache` for \<services> (it
  failed with exit 1)", "ran `docker compose pull` for \<services>
  (succeeded)", "started `docker compose up --build` for \<services>
  (stopped part-way)"). It ends with what no step did ("no checkout moved;
  nothing was pulled, built or recreated", "no container was recreated",
  ...). The CLI and the console show the same text, and the dashboard is
  refreshed. Only a refusal before any such step says "nothing was changed"
  and skips the refresh. The same record decides the refresh whatever ends
  an action (a refusal, a Docker error during discovery, Ctrl-C, a
  cancelled job): with no step attempted, the CLI and the console neither
  refresh the dashboard nor write the notification state.

## Known limitations

**Known limitations.** Without `CONTROLLERD_COMPOSE_FILES`:

- controllerd can't tell whether Compose would now pick a different file
  than the one the running stack was started from (a changed `COMPOSE_FILE`
  or `.env`, a compose file added in the compose directory or a parent):
  the containers only have to agree with each other;
- a wrong project name with no containers, whose real stack lives outside
  the compose directory and its parents (remote compose files, say), isn't
  caught.

Setting `CONTROLLERD_COMPOSE_FILES` closes both: the files and their
directory are then compared exactly.
