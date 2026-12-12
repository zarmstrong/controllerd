<p align="center">
  <img src="art/controllerd-wordmark-trimmed.png" alt="controllerd" width="440">
</p>

# controllerd

Keeps the source-built containers in the `zachs_stack` Compose project
(`/opt/docker`) in step with their repos' `main`/`master` branches, and tells
you when the registry images the other containers run have newer versions,
with a changelog to decide on. It has a CLI that runs on the host and a web
console that runs in the stack.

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
  container shares the namespaces or volumes of one they may recreate
  ("Replicas, joined containers and the checkout lock" under Deploy).
- The console never rebuilds its own container in place: it starts a
  short-lived helper container from its own image that does it, so the build
  survives the restart.
- Compose only pulls, builds or recreates when the live containers carry the
  project, directory and files controllerd is configured for, with a
  defined environment ("Compose target and environment" under Deploy).

### How "needs rebuild" is decided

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

### Cancelling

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

## Registry images

Every **running** service without a `build:` section (postgres, linuxserver
images, Supabase, ...) is checked too. controllerd asks the image's registry
which digest the tag points at now (an anonymous `HEAD` request, which Docker
Hub doesn't count against its pull limit) and compares it with what the
containers run:

| State | Meaning | Action |
|---|---|---|
| New image available | The tag points at a newer image than the running one | Pull & restart |
| Pulled, restart needed | The newer image is already pulled; containers still run the old one | Restart on new image |
| Newer version tag | Current for its tag, but newer tags of the same shape exist (`v2.197.0` → `v2.199.0`, `17-alpine` → `18-alpine`) | None: change `image:` in the compose file |
| Local image | Built or loaded on this host (no registry digest) | None |
| Not in a public registry | The registry has no such tag, or won't serve it anonymously (private) | None |
| Error | The registry couldn't be asked (rate limit, offline) | Pull & restart anyway |

**Changelog.** For a new image, controllerd reads its labels
(`org.opencontainers.image.version`, `.revision`, `.source`) from the
registry (once per digest) and compiles:

- the version change, installed → new;
- the source repo's own changelog, when it keeps one that lists both
  versions: `CHANGELOG.md` (or `CHANGELOG`, `CHANGES.md`, `HISTORY.md`,
  `RELEASE_NOTES.md`) read at the new version's tag from
  raw.githubusercontent.com, which doesn't count against the API's rate
  limit. Keep a Changelog (`## [1.2.0] - 2026-01-01`) and release-please
  (`## [1.2.0](compare link) (2026-01-01)`) headings are understood;
  `Unreleased`/`TBA` sections are skipped. The changelog is the file's
  sections after the installed version up to the new one (pre-releases in
  between included: the project wrote them down as steps on the way). The
  first of those files with version headings counts (a stub without any is
  skipped); if it doesn't list both versions, or the new version isn't
  tagged, or the file can't be read (then the changelog is compiled again
  later), the tag list below is used;
- otherwise the versions between the two, from the source repo's full git tag list,
  each with its GitHub release notes (a tag without a release is listed as
  "tag only"). Only versions of the same tag shape count, so nightly/develop
  tags of a stable image are left out, and pre-releases only for a
  pre-release image (`1.0.0-rc1` → `1.0.0-rc3` shows rc2 and rc3). When the
  version labels aren't version numbers (`main`, `latest`), releases are
  matched by date instead, from up to 300 releases back. linuxserver.io
  releases include the upstream app's changes;
- the commits between the two source revisions, with a compare link;
- a note when the version is the same (a base-image or package rebuild), or
  when the image has no version labels at all.

For newer version tags it shows the release notes up to the newest tag.
Images that don't label their source get it from a short built-in list
(Supabase, PostgREST, Redis, memcached), or from a `controllerd.source`
label on the service, which always wins:

```yaml
services:
  auth:
    image: supabase/gotrue:v2.197.0
    labels:
      controllerd.source: https://github.com/supabase/auth
```

Registry and GitHub requests go out directly (HTTP proxy variables are not
used). GitHub answers are cached in the snapshot per installed/new pair, so a check
asks again only when something changes, or every 6 hours while the new
version's tag, release (or its notes) isn't on GitHub yet. The tag list comes
from git itself (what `git ls-remote --tags` reads, over HTTPS from
github.com; public repos only), which is complete and doesn't count against
the API's rate limit. A changelog from the source repo's changelog file asks
the API nothing (only the source commits' compare does). Release notes come from the newest page of releases (one
API request per repo), and for older versions in between one request per tag,
at most 20 per changelog. If the tag list can't be read (a private repo), the
changelog falls back to GitHub's release list, newest 300 releases, and says so.
A first check of this stack makes about 30 API requests: without a token the
GitHub API allows 60 requests an hour, so set `CONTROLLERD_GITHUB_TOKEN` (a
read-only token with no scopes is enough).

**Pull & restart** runs `docker compose pull -- <services>` and
`docker compose up -d --no-deps --scale <service>=<replicas> -- <services>`
for every running service that uses the image (dependencies are left alone;
the replicas that run are kept, and a container that joined one of them
refuses the pull: "Replicas, joined containers and the checkout lock" under
Deploy). The console never pulls its own
image. Discord announces each new image once per digest; newer version tags
are only shown in the console.

The console's tabs split the list: **All**, **Built from source** and
**Images**.

## AI summaries

Optionally, a model summarizes a changelog into a few bullets above the raw
notes: notable changes, breaking changes or migrations, security fixes and a
one-line "safe to update?" hint (`yes`, `caution` or `no`). It's labelled
**AI summary**, and the raw notes stay one click below it.

- **Off** unless `CONTROLLERD_AI_MODEL` is set, plus `CONTROLLERD_AI_API_KEY`
  or `CONTROLLERD_AI_BASE_URL` (a local model may need no key). Without them
  the console, the CLI and the notices work as before.
- **Settings page:** the console's **Settings** (top bar) sets all of these
  without editing `.env` or rebuilding. A value saved there overrides its
  `.env` one and applies at once, to the console, its scheduled checks and
  the host's `controllerd` commands; "Use .env value" goes back. They're kept
  in `data/settings.json` (mode 600). The API key is write-only: the page
  says whether one is set and where, never what it is. A save that sends
  requests to another server (a new provider or base URL host) has to enter
  the key again, so a key never goes anywhere it wasn't entered for (if
  `.env` later points elsewhere, summaries stop and say so until the key is
  entered again). Saves
  are logged (who, and which settings, never the values). If
  `data/settings.json` is there but can't be read, or holds anything this
  version doesn't write (a damaged file), AI summaries pause (the
  page says why) rather than falling back to `.env`, which could turn back on
  something the page turned off; saving the page again repairs it. An image
  from before the Settings page ignores `data/settings.json` (after a
  rollback, `.env` applies again). One that has the page but not a setting
  saved there (the summary length limits, rolled back to an image without
  them, when they were changed on the page) reads the file as broken and pauses summaries until the page is saved again.
- **Fill in for a service:** the Settings page can fill in the provider,
  base URL and a suggested small model for OpenAI (`gpt-6-luna`), Anthropic
  (`claude-haiku-5-5`), Google Gemini (`gemini-3.5-flash-lite` through its
  OpenAI-compatible API), Mistral (`mistral-small-latest`), xAI
  (`grok-4.20-0309-non-reasoning`) and OpenRouter
  (`google/gemini-3.5-flash-lite`), and links to the service's API key page.
  It only fills the form: check the model, enter the key, then Save. Going to
  another server asks for its key, as above, and Fill in clears any key
  typed before it (type the key after filling in). Models that think at length by default over the OpenAI-compatible
  API (DeepSeek, Groq's gpt-oss) aren't offered: their thinking counts against
  the answer's token cap there (200 plus 150 per bullet a list may have:
  1,700 at the default 10) and can cut the summary short. Anthropic requests
  allow 4,000 tokens (plus 150 per bullet over 10), since Claude Haiku 5.5 and
  later think adaptively by default (only the tokens generated are billed).
  Above 10 bullets per list that's more than the 4,096 the oldest Claude
  models can write, and they refuse the request. Any other
  OpenAI-compatible service still works with its base URL and model typed in.
- **Load models:** next to the Model field, it asks the server the form
  points at now (provider, base URL and key choice, saved or not) for the
  models it offers (`GET <base URL>/models`, paged for Anthropic) and lists
  them in a picker; picking one puts it in the Model field, which stays free
  text. Nothing is saved, and only that request is sent. The key follows
  Save's rule: a key typed now goes to the form's server, and a saved or
  `.env` key only to the server it was entered for. For any other server the
  list is asked for with no key, and the page says so (the server's 401 shows
  if it needs one). At most 1,000 models are listed.
- **Providers:** `CONTROLLERD_AI_PROVIDER=openai` speaks the OpenAI Chat
  Completions API, which OpenAI, OpenRouter, Groq, Gemini and local
  Ollama/vLLM/LM Studio servers all serve (set `CONTROLLERD_AI_BASE_URL`);
  `anthropic` speaks Anthropic's Messages API. A reasoning model that refuses
  `max_tokens`/`temperature` (OpenAI's o-series, GPT-5 and later) is asked
  again once in the form it takes, with 25,000 tokens for its thinking and
  the answer (OpenAI's advice; only the tokens generated are billed).
- **What's sent:** only the compiled changelog (release notes, commit
  messages, the two versions and the source repo's name), each release's
  notes cut to `CONTROLLERD_AI_MAX_RELEASE_CHARS` (15,000) characters and the
  whole to `CONTROLLERD_AI_MAX_INPUT` (60,000, about 15k tokens); the model is
  told where anything was cut. Lower them for a local model with a small
  context window. A summary lists at most `CONTROLLERD_AI_MAX_ITEMS` (10)
  notable changes, breaking changes and security fixes each. Changing the
  bullets asks for every summary again; changing the two input limits asks
  again only for the changelogs whose sent text they change (one that already
  fits whole keeps its summary). Never the compose file, `.env` or anything else from the host.
  Source repos' incoming commit messages are sent only with
  `CONTROLLERD_AI_SUMMARIZE_REPOS=1`, since some repos are private.
- **When:** by default only on demand, with a **Summarize** button on each
  changelog (new images, newer version tags, and repos when enabled). With
  `CONTROLLERD_AI_AUTO_SUMMARIZE=1`, every check also summarizes the rows a
  notice is about (new images, and repos with new commits when enabled), at
  most `CONTROLLERD_AI_MAX_PER_CHECK` (10) new ones per check, and the Discord
  notice shows each row's summary as bullets. A summary made after its row was
  announced (left for a later check by that cap, or a failed request retried)
  follows once in a separate "AI summaries of updates announced earlier"
  notice; so does one for each update still outstanding when you first turn
  this on. With it off, notices are unchanged.
- **Cache:** summaries are kept in `data/summaries.json` by a hash of exactly
  what was sent and the model, so an unchanged changelog is never sent again.
  A failed summary leaves the raw notes and says why; a check tries it again
  after an hour, or click **Try again**.
- Requests go out directly (no proxy), are bounded to 120 seconds each and
  stop when the job is cancelled. A failure never fails the check.

## CLI

Runs on the host's `python3` with only the standard library:

```bash
/opt/controllerd/bin/controllerd status             # fetch everything, show the table
/opt/controllerd/bin/controllerd update --dry-run   # what `update` would do
/opt/controllerd/bin/controllerd update             # build what's on main, then ask about the rest
/opt/controllerd/bin/controllerd build micro-sites  # rebuild a repo's running services as checked out
/opt/controllerd/bin/controllerd switch tfd_recruit # switch to main/master, pull, build
/opt/controllerd/bin/controllerd check --notify     # refresh the console's snapshot, post to Discord
/opt/controllerd/bin/controllerd pull radarr --changelog  # an image's changelog from the last check
/opt/controllerd/bin/controllerd pull mariadb:10.11  # pull an image, restart the services running it
/opt/controllerd/bin/controllerd set-password --username zach  # create a user or change a password
/opt/controllerd/bin/controllerd sign-out --username zach      # end zach's console sessions (or --all)
/opt/controllerd/bin/controllerd unlock --username zach        # clear sign-in limits (or --client ADDRESS, --all)
/opt/controllerd/bin/controllerd adopt --show       # the Compose target, its binding, a digest
/opt/controllerd/bin/controllerd adopt --confirm <digest>  # adopt exactly what --show printed
/opt/controllerd/bin/controllerd totp enable --username zach   # set up two-factor sign-in (asks for a code)
/opt/controllerd/bin/controllerd totp status                   # who has two-factor sign-in (no secrets)
/opt/controllerd/bin/controllerd audit --limit 20              # the audit log, newest first (--user NAME, --json)
```

`sign-out` deletes the server-side session records (see "Sessions") of one
user, or of everyone with `--all`, and prints how many it deleted; those
browsers have to sign in again at their next request. `unlock` clears the
sign-in limits (see "Sign-in limits") of one username (any case), one
client (an IP address; an IPv6 address clears its
`CONTROLLERD_LOGIN_IPV6_PREFIX` network, the way the limits count it), or
all of them with `--all`. It records the request in `login_limits.json`: a
running console applies it within about 5 seconds, a stopped one when it
next starts. Neither command needs the console to be running.

Every check and action (`status`, `check`, `update`, `build`, `switch`,
`pull`) first compares the Compose target with the one adopted for the data
directory, under the run lock: unadopted or different, checks are blocked
(they read no repo and save nothing; `status` and `check` exit 1 with the
reason and `controllerd adopt --show`) and actions refuse ("Target binding"
under Deploy).

`totp` manages two-factor sign-in (see "Two-factor sign-in") and `audit`
shows the audit log (see "Audit log"); neither needs the console to be
running either.

`status` lists registry images below the repos; `pull` takes an image
reference as written in the compose file, or a service name.

Repos can be named by path, by path under `/opt`, or by directory name.
Inside the container the same commands are available as
`docker exec -it controllerd controllerd ...`.

## Web console

`https://controllerd.revolution.dyn.xenolax.com`, routed by haproxy and
allowed from the LAN/VPN ranges only. The container has no published port.

- Sign-in uses a scrypt password hash, a signed `Secure`/`SameSite=Strict`
  session cookie, CSRF tokens on every action, and a lockout after 5
  attempts per client (an IPv4 address or an IPv6 /64) or 10 per username
  in 15 minutes (see "Sign-in limits"); behind a proxy, the client address
  comes from it only when it is listed in `CONTROLLERD_TRUSTED_PROXIES`
  (see "Proxy trust and client addresses"). Changing a password signs out
  that user's sessions. Sessions are also recorded on the server, so they
  can be ended from anywhere (see "Sessions").
- Two-factor sign-in (authenticator app codes, with one-time recovery
  codes) can be turned on per user, and required for everyone with
  `CONTROLLERD_REQUIRE_TOTP` (see "Two-factor sign-in"). Sign-ins,
  lockouts and two-factor changes can be posted to Discord (see "Sign-in
  alerts"), and who did what is kept in an audit log (see "Audit log").
- Create or change a user:
  `docker exec -it controllerd controllerd set-password --username zach`
  (or `bin/controllerd set-password` on the host).
- A check runs every `CONTROLLERD_CHECK_INTERVAL` seconds (default 3600). It
  posts to Discord only when a repo enters a new state (new commits, a new
  stale image, an error). It never builds anything by itself.

### Sessions

Each sign-in creates a session record in `sessions.json` in the data
directory, and the session cookie carries a random session id that names
it. The file holds only the SHA-256 of that id (never the id itself), the
username, the password's fingerprint, when the session signed in and was
last active, the client address (the one the sign-in limits count) and the
browser's user agent (printable characters only, at most 160). A request is
signed in only while all of these hold:

- the cookie's signature is good and it names a session id;
- that session's record exists, for the cookie's user and password
  fingerprint, and the user's password is still the one signed in with;
- the session signed in less than `CONTROLLERD_SESSION_MAX_AGE` ago
  (default 7 days). This is an absolute lifetime: using the console doesn't
  extend it;
- the session was active less than `CONTROLLERD_SESSION_IDLE_TIMEOUT` ago
  (default 12 hours; an idle timeout longer than the lifetime is
  effectively the lifetime). Only page loads (the dashboard and Settings)
  and actions count as activity. Background refreshes, job logs, the live
  log stream and static files don't, so a tab left open still times out.
  Last activity is written at each page load and action (at most once a
  second per session, and never moved backwards), so the idle timeout counts
  from exactly what's on record.

Otherwise the request is signed out, and a lapsed record is deleted.
Deleting a record ends its session everywhere, including in a browser the
cookie was copied to:

- **Sign out** deletes the session's record, then clears the cookie. If the
  record can't be deleted (a storage error), the cookie is still cleared and
  the sign-in page says the server couldn't end the session; it then ends
  when it expires.
- **Settings → Sessions** lists your sessions (when each signed in, when it
  was last active, client address and browser, and which one is this one).
  You can sign out any other session there, or **Sign out everywhere**,
  which ends all your sessions, this one included.
- `controllerd sign-out --username NAME` (or `--all`) does the same from the
  host. Changing a password (`set-password`) signs that user's sessions out
  too: each record holds the password it signed in with. Their records stay
  in the file, hidden from the Settings list and removed first when a cap is
  reached, until they lapse.
- An open live log stream rechecks its session every 5 seconds and ends when
  the session is signed out, revoked or idle. It never outlives the
  session's absolute lifetime. A browser that stops reading for 10 seconds
  has its stream ended (it reconnects by itself and is checked again), so a
  stalled connection can't keep a stream past its session. A line already
  handed to the connection before a sign-out may still arrive.
- An action checks the session again after its request body arrives, so a
  sign-out everywhere that lands meanwhile stops it.

Each user keeps at most 20 sessions and the file at most 2,000 records; a
new sign-in removes the least recently active ones beyond that, and lapsed
ones. Records of an old password (they no longer sign in) go first. A
sign-in whose password changed while it was being checked writes no record
and asks to sign in again (`409`). If the record can't be written, the sign-in fails (`503`) and the
browser isn't signed in. That includes waiting more than 5 seconds for the
file's lock, which only happens when the disk stalls or another process is
stuck holding it. That bounds the wait for the lock, so it can't hold up
shutdown. A write already stuck on a stalled disk still can, until Docker's
stop timeout ends the process. The attempt still counts as a successful
sign-in for the limits, so it isn't held against the user. A failed write of last
activity keeps the session signed in and logs one line.

**Upgrading and rolling back.** Cookies from before server-side sessions
have no session id, so everyone signs in once after the upgrade. The cookie
keeps the fields the previous version reads, and the previous version
ignores the session id and the new files. After a rollback it accepts any
cookie by its password fingerprint again, as it always did: a session you
signed out or revoked while on this version works again there, until its
cookie expires or the password changes. To be sure after a rollback, change
the password (`set-password`).

### Two-factor sign-in

A user with two-factor sign-in gives, after the right password, a code from
an authenticator app (time-based codes as in RFC 6238: HMAC-SHA1, 6 digits,
a new code every 30 seconds), or one of 10 one-time recovery codes. The
code of the current 30 seconds is accepted, and the one before and after it
too, so a clock off by up to about 30 seconds still works. Each code works
once: the server stores the last step (30-second period) it accepted for the
user and refuses that step's code and every earlier one from then on.
Recovery codes are 10 characters from an alphabet without look-alikes
(no `0`/`o`, `1`/`l`/`i`), shown as `xxxxx-xxxxx`; they are accepted with
or without the dash and in any case, in the same field as a code, and each
works once.

**From the host.** `controllerd totp enable --username NAME` makes a new
key (160 random bits), prints it in groups of 4 and as an
`otpauth://totp/controllerd:NAME?secret=...&issuer=controllerd` setup link,
then asks for the code the app shows (3 tries). The key is saved only when
a code matches; then the 10 recovery codes are printed, once. It refuses a
user that doesn't exist, and one that has two-factor sign-in already unless
`--replace` is given (the old key and its recovery codes stop working).
For scripts, `--secret KEY --code CODE` uses a key you already have
instead of a new one (a code can only be checked against a known key; a
key on the command line is visible to other local users in the process
list). Also:

- `controllerd totp disable --username NAME` turns it off.
- `controllerd totp recovery-codes --username NAME` makes 10 new recovery
  codes, printed once; the old ones stop working.
- `controllerd totp status` lists the users, whether each has two-factor
  sign-in (since when, and how many recovery codes are left) or a damaged
  entry. It never shows keys or codes.

Enabling, replacing or disabling it from the host signs out all of that
user's sessions (they were signed in some other way than sign-in now
requires). It writes `totp.json` first and ends the sessions second (the
console does the same): a sign-in in progress at that moment records its
session and then reads `totp.json` again, and if the user's two-factor
state is no longer the one it signed in with (turned on, its key replaced,
or turned off), it deletes that session again and answers `409` ("Two-factor
sign-in for this user changed while you were signing in, so you aren't
signed in. Sign in again."). Either that re-read sees the change, or the
change's sign-out runs after the session exists and ends it.

**In the console.** Settings → Two-factor sign-in → **Set up** makes a key
and keeps it in the signed session cookie only, for 10 minutes. (Signed,
not encrypted: whoever holds the cookie can read it.) Nothing is written to
`totp.json` until the setup is confirmed. The page shows the key and the
setup link as text; there's no QR code, and most authenticator apps and
password managers accept the key typed or pasted in. **Turn on** takes your
password and the code the app shows; then the key is saved, the 10 recovery
codes are shown once (from the answer, never in the page's HTML), and your
other sessions are signed out. The session you confirmed from stays signed
in: it has just given the password and a code. **Turn off** and **New
recovery codes** each take the password and a current code or a recovery
code (which is then used up); turning it off signs out your other sessions
too. With `CONTROLLERD_REQUIRE_TOTP` on, it can't be turned off in the
console (replace it from the host instead). Each of these checks counts
against the sign-in limits as a sign-in does, and checks the session again
once the request has arrived. The code's check, its use and the change
(turned off, or the new recovery codes saved) are one locked update of
`totp.json`, against the entry as it is then: a key replaced from the host
meanwhile is never turned off, or given new recovery codes, by a code of
the old one. Turning it on saves the key only if the user still has no
entry (a damaged one counts as one) at that moment.

**Signing in.** The password step is unchanged. For a user with two-factor
sign-in no session is created yet: the cookie gets a pending marker (the
user, the password's fingerprint, a random id, the time and a CSRF token of
its own, no session id) and the browser goes to `/login/code`. The marker
lasts 5 minutes, and only while the user's password is still the one given.
It is never a session: no page or action accepts it. An accepted code
creates the session as a password-only sign-in does and removes the
marker, and one marker completes one sign-in only: a copy of the cookie
can't complete a second one, after a restart either, because the marker is
recorded in `totp.json` in the same locked update that accepts its code
(see below), with an authenticator code and with a recovery code alike. A
new password step replaces the marker. The marker also names the two-factor
entry the password step found: if the key is replaced from the host before
the code is entered, the code step refuses it ("Your sign-in changed
meanwhile") without using the code. A wrong code
answers `401` on the code page, where you can try again. After a sign-in
with a recovery code, the dashboard says how many are left.

**Sign-in limits.** Each code is an attempt counted against the client and
the username exactly as a password is (see "Sign-in limits"): the same
`429` and `Retry-After`, a blocked client refused before its request body
is read, an accepted code clearing both keys, a wrong one staying counted.
The right password of a user with two-factor sign-in gives back its own
attempt but doesn't clear the keys the way a completed sign-in does, so
failed passwords and failed codes stay counted until a code is accepted: a
stolen password gets at most 5 code guesses per client and 10 per username
in 15 minutes, however often it is entered.

**`CONTROLLERD_REQUIRE_TOTP`** (default off). When on, a user without
two-factor sign-in who gives the right password is refused (`403`: "Two-factor
sign-in is required. Set it up on the host with `controllerd totp enable
--username NAME`"), and no session is created. The attempt counts as a
successful one for the sign-in limits (the password was right), so an owner
who hasn't set it up yet doesn't lock themselves out finding that out. The
console never offers to set it up after a password alone in that mode: that
would let a stolen password enrol the thief's own device. Sessions that
were signed in before it was turned on aren't ended by it (`controllerd
sign-out --all` does that).

**`totp.json`** in the data directory, written through the data
directory's checks (mode 0600):

```json
{"users": {"zach": {"secret": "<base32 key>", "last_step": 59012345,
                    "recovery": ["<sha256 hex>", "..."], "enabled_at": 1765400000,
                    "completed": [["<sha256 hex>", 1765400100]]}}}
```

The key itself is stored (the server needs it to check codes), so whoever
can read the data directory can make codes. Recovery codes are stored only
as the SHA-256 of the normalized code. Checking a code and recording it
(the new last step, or the recovery code removed) is one locked update of
the file, so two sign-ins with the same code at the same moment can't both
pass. The checks run on the bounded password-hashing workers, never on the
event loop. `completed` (optional) lists the console's code-page markers
that completed a sign-in, as the SHA-256 of the marker's id and the time
the marker was issued; each is kept for the marker's 5 minutes, at most 128
per user. If 128 of a user's sign-ins completed within 5 minutes, the next
code is refused (`429`) without being used.

It fails closed. Only a missing file means no user has two-factor sign-in. A
file that is there but can't be read, isn't JSON, or isn't an object with a
`users` object (`{}` included: the server always writes `users`) refuses
every sign-in whose password was right (`503`; never read as "no two-factor
sign-in"), and the `totp` commands refuse to change it: fix it, or remove
it (which turns two-factor sign-in off for everyone). Only a username with
no key under `users` has no two-factor sign-in. Anything else under a
user's key that isn't a well-formed entry (`null`, a list, a string, a
number, an object with missing or wrong fields, an `enabled_at` or a
`completed` time outside 0 to 2^33) is a damaged entry, for the sign-in, the
code step, Settings and the `totp` commands alike: it refuses that user's
sign-in (`503`) until it is fixed from the host (`controllerd totp enable
--replace --username NAME`, or `disable`); other users are unaffected, and
writes keep a damaged entry as it is.

The server reads at most 1 MiB of `totp.json`. A change that would make it
larger (too many users with two-factor sign-in) is refused and nothing is
written: `controllerd totp`
prints "too many users with two-factor sign-in" and exits 1, Settings
answers `503` with the same reason, and a code step whose record wouldn't
fit is refused (`503`) without using the code.

**What it doesn't cover.** There's no QR code (the console runs no
third-party code and uses no CDN under its CSP), no passkeys or WebAuthn,
and no codes by SMS or email. It doesn't protect against someone who can
read the data directory (the keys are there) or who already holds a
signed-in session's cookie.

**Upgrading and rolling back.** The previous image ignores `totp.json` and
the cookie's pending marker: after a rollback, sign-in is password-only
again until you redeploy this version. The file is left as it is and
applies again after the redeploy.

### Sign-in alerts

With `CONTROLLERD_SIGNIN_ALERTS` on (the default when
`CONTROLLERD_DISCORD_WEBHOOK_URL` is set; nothing is sent without a
webhook), the console posts to the same Discord webhook as the update
notices, with mentions turned off:

- a sign-in: the username, the client address, a short description of the
  browser ("Firefox on Linux", or the first 60 characters of a user agent it
  doesn't recognise) and whether a code was used (authenticator or recovery);
- a lockout: a client address or username reaching its sign-in limit, once
  per key per 15 minutes (not once per refused attempt);
- a recovery code used, saying what for: to sign in (with how many are
  left), to turn two-factor sign-in off, or to make new recovery codes;
- two-factor sign-in turned on or off in the console, and turned on,
  replaced or off with `controllerd totp` (sent by the command itself,
  bounded the same way; a failure prints a warning and doesn't fail the
  command);
- Sign out everywhere.

Usernames and user agents in them are cut to a fixed length, with control
characters dropped and Discord's markdown, mention and link characters
escaped. They never hold passwords, codes, keys, cookies or the webhook URL.

Sending never holds up a request or the shutdown. One background thread
sends them from a queue of at most 50 (when it is full an alert is dropped
and counted, and the count goes out with the next message), and each send
is given up on after 15 seconds (one given up on may still arrive later).
At most one send is in flight: while a send that was given up on is still
running (a webhook that answers very slowly), no other starts; the next
alert waits for it up to 15 seconds and is otherwise counted and
summarised later. At most 20 requests go to Discord per 10 minutes,
whatever they carry (alerts, summaries, retries, the shutdown's last
summary), counted when they are sent, in the 10 minutes they are sent in
(an alert queued before a new period starts counts in the new one); alerts
over that are never sent: they are counted and summarised in one message
once those 10 minutes have passed. A summary that fails is tried again
after 30 seconds, then 60, doubling up to 10 minutes, and only while the 10
minutes still have requests left. One that got no answer within 15 seconds
may still arrive, so it isn't resent as it was: its count goes into the
next summary, which says some of it may repeat an earlier one. At
shutdown, queued alerts get at most 3 seconds, and a send still running
from before isn't waited for. A failed send logs one line with the
error's type and HTTP status only, never its message (it can carry the
webhook URL).

### Audit log

`audit.log` in the data directory holds one JSON object per line:

```json
{"t": 1765400000, "event": "signin", "user": "zach", "client": "192.0.2.10", "detail": "password and authenticator code"}
```

`user` is the signed-in user (for `signin_failed`, the username tried, cut
to 64 characters); `client` is the address the sign-in limits count (for an
action, the address its session signed in from; `"cli"` for commands run
on the host); all values are printable text cut to a fixed length, never
passwords, codes, keys, cookies or setting values. The events:

| Event | When |
|---|---|
| `signin` | a sign-in; detail: `password only`, `password and authenticator code` or `password and recovery code` |
| `signin_failed` | a wrong password, `CONTROLLERD_REQUIRE_TOTP` refusing a user without it, a `totp.json` (or entry) that can't be read, a `totp.json` too full to record the code (`two-factor data full`), a code-page marker that completed a sign-in already (`sign-in completed already (copied cookie)`), a session that couldn't be recorded, or a sign-in withdrawn because the user's two-factor sign-in changed meanwhile (`two-factor sign-in changed meanwhile`) |
| `signin_locked` | a client or username reaching its sign-in limit, once per key per 15 minutes |
| `code_failed` | a wrong code at sign-in, or a wrong password or code in Settings → Two-factor sign-in |
| `recovery_used` | a recovery code used; detail: what for (`to sign in; N left`, `to turn off two-factor sign-in`, `to make new recovery codes`) |
| `signout` | Sign out |
| `session_revoked` | a session signed out from Settings → Sessions |
| `signout_everywhere` | Sign out everywhere; `controllerd sign-out` |
| `totp_enabled`, `totp_disabled`, `recovery_codes_new` | two-factor changes, in the console or with `controllerd totp` |
| `settings_saved` | the Settings page saved; detail: the names of the settings that changed, never their values |
| `check`, `update_all`, `repo_build`, `repo_update`, `repo_switch`, `image_pull`, `summarize` | a console action that started a job; detail: the repo path, the image and its services, or the summary's target |
| `job_cancel` | a job cancelled; detail: its id |
| `password_set`, `unlock` | `controllerd set-password`, `controllerd unlock` |
| `dropped` | entries that couldn't be written; detail: how many |

The console writes from one background thread, from a queue of at most
1,000 entries, so a request never waits for the disk and a failed write
never fails a request: a full queue or a failed write drops the entry and
counts it, and a `dropped` line with the count is written once a write
succeeds again (also at shutdown, which waits at most 3 seconds). The CLI
writes its own entries as it runs; a failure prints a warning and doesn't
fail the command. Each line is one append to a file opened through the data
directory's checks (no links, this user's, mode 0600). At 5 MiB `audit.log`
becomes `audit.log.1`, replacing the previous one, so the two hold at most
about 10 MiB. Writers (the console and the CLI) hold `audit.log.lock`
shared while they open and write the file, and the rotation holds it
exclusive, so an entry is never written to a file that was rotated away
meanwhile. Both wait at most 2 seconds: a rotation that can't get the lock
is skipped until the next write, and a write that can't get it counts its
entries as dropped (the console) or prints a warning (the CLI). A write
cut short (a full disk) can leave part of a line at the end of the file;
the next write then starts on a new line, so the partial line is skipped
when reading and never takes the next entry with it. A `dropped` count is
kept until its own line has been written whole.

`controllerd audit` prints the newest entries first from both files (`--limit
N`, default 50; `--user NAME`; `--json` for one object per line), reading at
most the last 6 MiB of each and skipping lines that aren't well formed
(including a `t` outside 0 to 2^33). Settings → Recent activity shows the
newest 50, everyone's. Both read the two files while holding
`audit.log.lock` shared, so a rotation can't happen between the two reads.
If the lock stays held for 2 seconds (a rotation stuck in another process),
they read anyway and say the list may be incomplete: `controllerd audit`
prints a warning on stderr, and Settings shows a note.

It records what the console and the CLI do, not every request: page loads,
polls and attempts refused while a client is locked out aren't in it. It
is not tamper-proof: whoever can write the data directory can change or
delete it.

### Browser boundaries

Before a request reaches the session or any page, the console checks:

- **Host.** Every request needs exactly one well-formed `Host` header (a
  missing, repeated or malformed one gets `400` in both modes), and in
  `enforce` mode it must be one of `CONTROLLERD_ALLOWED_HOSTS` (`400 Unknown
  host` otherwise). An entry without a port matches only a `Host` without
  one; an entry with a port matches only that port. Unset, the list is the
  host of `CONTROLLERD_PUBLIC_URL` (with its port if the URL names a
  non-default one). `serve` refuses to start with neither set.
- **Origin** of state-changing requests (sign-in, sign-out and every action):
  `Origin: null` or a repeated, malformed or non-http(s) `Origin` gets `403`
  in both modes. Otherwise it must be one of `CONTROLLERD_ALLOWED_ORIGINS`
  (unset: the origin of `CONTROLLERD_PUBLIC_URL`; with neither, the
  connection's own scheme and the request's `Host`, which never comes from
  forwarded headers: behind a TLS proxy, set one of them), whichever allowed
  host the request names: the listed origins are all trusted to act on the
  console. In `report` mode an unlisted origin naming the request's own host
  is also let through (and logged); any other gets `403` in both modes. A
  request without `Origin` still needs its CSRF token, as every action and
  sign-out does.
- **`CONTROLLERD_HOST_CHECK_MODE=report`** lets an unlisted `Host`, and an
  `Origin` naming the request's own host, through and logs each one to
  stderr instead (`controllerd: report mode: would refuse host '...'`; only
  the host name is logged, never paths, queries or cookies; at most one line
  per name every 10 minutes and 30 lines per 10 minutes, the rest counted).
  To roll out on an existing install: set `report`, use the console from
  every name you reach it by, add the names the log reports to
  `CONTROLLERD_ALLOWED_HOSTS` and `CONTROLLERD_ALLOWED_ORIGINS`, then switch
  to `enforce` (the default).
- **`GET /healthz`** is exempt: it answers `ok` whatever the `Host` (or
  none, as HAProxy's HTTP/1.0 health check sends), without touching the
  session, data files or Docker. `HEAD /healthz` and every other path are
  checked.
- **`GET /readyz`** is exempt the same way: `200 ready` from a console that
  verified its data directory and started, `503 not ready` (with
  `Retry-After`) from one in a cold outage (see "Data directory checks"); fixed bodies, no details, no sign-in, and no
  Docker call or file access per request (see "Data directory checks").
  `HEAD /readyz` and other paths are checked.
- **Request bodies** of state-changing requests: at most 16 KiB (`413`; a
  larger `Content-Length` is refused before any of the body is read, a
  non-numeric one or conflicting repeats get `400`; identical repeats are
  merged into one by the HTTP server, as RFC 9110 allows), received in full
  within 5 seconds (`408`), and at most 8 requests reading a body at once
  (`429`). Actions check the session and CSRF token before reading the
  body, and sign-in refuses a client that is already locked out before
  reading it. Actions that take no body (check, update all, cancel) don't
  read it; any answer given before the whole body was read closes the
  connection.
- **Links** built from data (release notes, commits, source repositories)
  are only links when they are absolute `http(s)` URLs without credentials;
  anything else is shown as plain text.
- **Sign-out** needs the page's token: a wrong or missing one gets `403` and
  the session stays signed in.

### Sign-in limits

Each sign-in counts against two keys, in a sliding 15-minute window:

- **the client**: 5 attempts. An IPv4 client is keyed by its address (an
  IPv4-mapped IPv6 address such as `::ffff:198.51.100.7` counts as that
  IPv4 address); an IPv6 client by its /64 network, since one subscriber
  usually holds a whole /64 (`CONTROLLERD_LOGIN_IPV6_PREFIX`, 32-128,
  default 64; 128 keys each address on its own). The address is the
  connection's, or a trusted proxy's `X-Real-IP` (next section).
- **the username**, lowercased: 10 attempts (signing in itself stays
  case-sensitive). A username longer than 64 characters is never counted
  and never signs in.

Order of a `POST /login`: the proxy decision (`503`/`400`, before anything
below), then a client that is already locked out gets `429` before its
form is read, then the form (bounded, see "Browser boundaries"), the
sign-in token (`400`), and then **one reservation of both keys at once**:
if either is over its limit, nothing is counted (a username refusal uses up
no client attempt, and the other way round) and the answer is `429`;
otherwise both attempts are recorded before the password is checked, so
concurrent sign-ins can't slip past the limits. A successful sign-in clears
both keys; a failed one keeps both attempts. An unknown username is checked
against a dummy hash, so it takes as long as a known one.

**Bounded hashing.** Each password check (scrypt, 64 MiB) runs on one of 2
dedicated hash threads, never on the event loop. Up to 8 more sign-ins wait
in line, first come first served, holding no thread while they wait. A
sign-in answers `429` at once (*The server is busy*) when the line is full
or the same client (the same key as above) already has a sign-in waiting or
being checked, and after 5 seconds without a hash thread. These refusals
check no password and give the reserved attempts back.

**Every sign-in `429` carries `Retry-After`** in whole seconds: the time
until the client's or username's oldest counted attempt expires, or `5`
for a busy server. On shutdown, sign-ins waiting for a hash thread are
answered (`429`) at once; a check already running finishes on its own
thread, and the console doesn't wait for it.

**Full tables.** Each key kind keeps at most 10,000 live keys, and only
expired ones are ever dropped: filling the table can't wipe anybody's
count. While a table is full, a client or username that has no entry yet is
counted in a fallback bucket with the same limits: an IPv4 client's /24, an
IPv6 client's /48 (or its configured network, if that is wider), a
username's keyed hash. The buckets are 4,096 slots per kind, chosen by a
keyed hash with a random per-process key, so the fallback never fills up
and nobody outside can aim at a slot. The price: **while a table is full,
unrelated clients in one /24 (or /48), or ones that hash to the same slot,
share one count**, and five failures there lock all of them out until those
attempts expire. A success in a shared bucket takes back only its own
attempt. A key that already has an entry keeps it. Once expired entries
make room, new keys get their own entries again, except that a key whose
fallback bucket still holds live attempts keeps counting there until they
expire (otherwise moving to a fresh entry would forget them).

**Counts survive a restart.** The console saves each client's and
username's counted attempts (their times inside the window) to
`login_limits.json` in the data directory: from one background thread,
every 5 seconds when they changed, and once more at shutdown (waiting at
most 3 seconds, so a stalled disk can't hold the shutdown). A starting
console reads them back before it listens. Times outside the window are
dropped; a time in the future (the clock was set back) counts as now. At
most 10,000 keys per kind are read, the most recent first. A missing,
malformed or unreadable file starts with no counts and logs one line; it
never stops the console from starting. A read that takes longer than 5
seconds (a stalled disk) doesn't hold the start either. The console then
starts with no counts, never uses that read, and saves nothing until its
next start, so the saved counts are neither overwritten nor mixed with new
ones. Until then, counts hold in memory only; `unlock` requests are still
applied within about 5 seconds. Fallback buckets aren't saved: their
slots come from a random per-process key, so they mean nothing to the next
process. Refused sign-ins never read or write the file; only the saver does.

**Clearing the limits.** `controllerd unlock --username NAME`,
`--client ADDRESS` or `--all` records an unlock request in
`login_limits.json`. A running console applies it at its next save (within
about 5 seconds), a stopped one when it starts. An unlock of a username or
client clears that key's counted attempts. If those attempts were counted in
a fallback bucket (a full table), only `--all` clears them. At most 100
requests wait in the file. A repeat of a waiting one replaces it, and
`--all` replaces them all. When 100 different ones are waiting (the console
isn't running or can't save), `unlock` records nothing, says so, and exits 1.

**Limits of the limits:**

- The counters hold per console process; run one console (one uvicorn
  worker) per data directory, never several workers. Attempts counted in the
  last few seconds before a crash (since the last save) are lost.
- Anyone can lock a username for 15 minutes by failing 10 times with it,
  from anywhere. That is the accepted cost of a per-username limit (it is
  what stops a distributed guess at one account).
- An attacker with many addresses gets 5 tries per address (per /64 for
  IPv6) and 10 per username; overall request volume belongs to the ingress
  proxy (rate limits, connection limits), which sees every request.

The owner's deployment (IPv4 clients behind HAProxy) needs no new setting.

### Proxy trust and client addresses

The sign-in limits (5 attempts per client, 10 per username, in 15 minutes;
see "Sign-in limits") key on the client's address. The console reads it from the
TCP connection (Uvicorn runs with `proxy_headers=False`), and from an
`X-Real-IP` header only when the connection comes from a proxy listed in
`CONTROLLERD_TRUSTED_PROXIES`. That is a JSON array (single-quoted in
`.env`; default `[]`, which trusts nobody) of:

- **an IP address**, e.g. `"172.18.0.5"`: only for a proxy with a fixed
  address (IPv4-mapped IPv6 such as `::ffff:172.18.0.5` counts as IPv4);
- **a CIDR**, e.g. `"172.18.0.0/16"` (network form: no host bits set): every
  address in the range is trusted, so anything else in it can claim to be
  any client;
- **a Compose selector**, `"compose:<project>/<service>@<network>"`: the one
  running container Compose manages for that project and service (exact
  label match: not a one-off `docker compose run`, not a plain `docker run`
  of the same image), trusted only at its address on `<network>`, the
  Docker network name as `docker network ls` shows it. The console must be
  attached to that same network. No wildcards.

Duplicates (after canonicalisation: an address and its own `/32` are the
same entry), empty strings, wildcards and anything else stop every command
with a configuration error naming the entry's index. Private ranges, Docker
networks and the bridge gateway are never trusted on their own.

The owner's setup (HAProxy as `haproxy_server` in `zachs_stack`, sharing
`zachs_stack_default` with the console, its address dynamic):

```bash
CONTROLLERD_TRUSTED_PROXIES='["compose:zachs_stack/haproxy_server@zachs_stack_default"]'
```

**A Compose selector is resolved again for every sign-in**, with read-only
Docker queries (`docker ps`, then one `docker inspect` of the candidates and
the console's own container, in the Compose policy's environment and
directory; see "Compose target and environment"): the console verifies its
own container first (by the container ID in `/proc/self/mountinfo`:
running, same hostname, same mounts; when mountinfo names no container, a
container found by the console's hostname, with all of its addresses and
mounts the console's own, is accepted only when that Docker endpoint is
this host's unix socket: `DOCKER_HOST` unset or `unix://...`, and, with no
`DOCKER_HOST`, `DOCKER_CONTEXT` unset or `default` and, with neither, no
`currentContext` other than `default` in `$DOCKER_CONFIG/config.json`
(`~/.docker/config.json`); in the default context without a `DOCKER_HOST`,
a nonempty `DOCKER_TLS` or `DOCKER_TLS_VERIFY` (any value, `0` included)
makes the docker CLI use `tcp://localhost:2376` instead, which isn't the
socket either; with any other endpoint, which could be another
daemon running a copy of this deployment, the console's identity is
unverified) and then that exactly one eligible
proxy container runs and that both share the named network. Nothing
successful is cached: a recreated proxy is trusted at its new address on the
next sign-in, and its old address isn't trusted any more, whoever has it
now. Concurrent sign-ins share one lookup (at most 8 waiting; the 9th is
refused), which is stopped after 5 seconds.

**While a selector can't be verified, every sign-in gets `503` with
`Retry-After: 5`**, from any address, before any limit is counted, the form
is read or a password is hashed: at startup until Docker answers, during a
Docker outage, while the proxy is stopped, being recreated, or runs twice
(zero or several eligible containers), when it or the console left the
network, and when the console isn't in a container (the host CLI's `serve`:
selectors need the console's own container). A failed lookup is remembered
for one second (that only ever refuses). `GET /healthz` never looks
anything up and stays `200 ok`. Other pages don't depend on the client
address and don't wait for the lookup.

**What a trusted proxy must do:**

- **Replace** `X-Real-IP`, never append to it: exactly one header holding one
  IP address (no list, port or brackets). A missing, repeated, malformed or
  comma-separated value refuses the sign-in with `400` (before anything is
  counted), never falling back to the proxy's own address. HAProxy:
  `http-request set-header X-Real-IP %[src]` (`set-header` replaces), and
  for Cloudflare traffic `http-request set-header X-Real-IP
  %[req.hdr(CF-Connecting-IP)] if { req.hdr(CF-Connecting-IP) -m found }`
  (only on a frontend that really is behind Cloudflare). nginx:
  `proxy_set_header X-Real-IP $remote_addr;`.
- **Pass the external `Host` on unchanged** (the console checks it; see
  "Browser boundaries").
- **Share a Docker network with the console**, and be the only way to it (no
  published port on the console).

No other forwarded header is read (`X-Forwarded-For`, `Forwarded`,
`X-Forwarded-Proto`, `CF-Connecting-IP`, ...). A connection from any other
address is its own client: its `X-Real-IP` is ignored (and logged, rate-
limited: `controllerd: proxy trust: ignored X-Real-IP from <peer>`; header
values are never logged).

**Unsupported: a host nginx/Caddy reaching a published port.** Docker's NAT
or userland proxy can make the peer the bridge gateway (`172.x.0.1`) instead
of the proxy, even for a port published on loopback. Trusting loopback then
puts every client in one bucket; trusting the gateway lets anything on the
host (any container that can reach the port too) claim any client address.
Never trust the gateway. Run the proxy as a container on the console's
network instead. Without a trusted proxy, every client the proxy forwards
shares the proxy's bucket.

### Running the console on a public address

The console can run real actions on the host (pull, build, recreate
services), so a password alone is thin protection on an address anyone can
reach. Prefer to keep it on a LAN or VPN. If it must be public, also put it
behind a VPN or a single sign-on proxy that checks who the user is before
any request reaches the console (for example oauth2-proxy, Authelia or
Cloudflare Access), and turn on two-factor sign-in for every user.

The settings that matter on a public address:

- `CONTROLLERD_REQUIRE_TOTP=1`, after `controllerd totp enable` for each
  user (see "Two-factor sign-in"), so that a password alone never signs
  anyone in. Turning it on doesn't end sessions that already exist: run
  `controllerd sign-out --all` afterwards to make everyone sign in with a
  code.
- A Discord webhook (`CONTROLLERD_DISCORD_WEBHOOK_URL`), so sign-ins and
  lockouts are posted as they happen (see "Sign-in alerts"), and
  `controllerd audit` (or Settings → Recent activity) to see who did what.
- `CONTROLLERD_PUBLIC_URL` with `https://`, and `CONTROLLERD_COOKIE_SECURE=1`
  (the default), so the session cookie is only sent over HTTPS.
- `CONTROLLERD_HOST_CHECK_MODE=enforce` (the default), with
  `CONTROLLERD_ALLOWED_HOSTS` and `CONTROLLERD_ALLOWED_ORIGINS` listing only
  the names you use (see "Browser boundaries").
- `CONTROLLERD_TRUSTED_PROXIES` naming your proxy, so the sign-in limits
  count real clients rather than the proxy (see "Proxy trust and client
  addresses").
- `CONTROLLERD_SESSION_IDLE_TIMEOUT` and `CONTROLLERD_SESSION_MAX_AGE`,
  shorter than their defaults if you like (see "Sessions"), and Settings →
  Sessions or `controllerd sign-out` to end sessions you don't recognize.
- `CONTROLLERD_HSTS_MAX_AGE` (a year by default with an `https` public URL),
  so browsers stop trying plain HTTP for that name.

## Deploy

```bash
cp .env.example .env && chmod 600 .env   # then fill in the webhook URL
install -d -m 700 data                   # once: controllerd never creates its data directory
./build.sh                               # docker compose up -d --build controllerd
```

The data directory (`/opt/controllerd/data`, `CONTROLLERD_DATA_DIR`) must
exist before the first start, owned by the user controllerd runs as (root
in the image) and not writable by anyone else; see "Data directory checks".

`/opt/docker/docker-compose.yml` includes `/opt/controllerd/compose.yaml`.

### Settings (`.env`)

The AI settings can also be set on the console's Settings page, which
overrides `.env` (see "AI summaries").

| Variable | Default | |
|---|---|---|
| `CONTROLLERD_DISCORD_WEBHOOK_URL` | empty | Discord channel webhook; empty disables notices |
| `CONTROLLERD_SIGNIN_ALERTS` | on when `CONTROLLERD_DISCORD_WEBHOOK_URL` is set | post sign-ins, lockouts, recovery codes used and two-factor changes to that webhook (boolean). See "Sign-in alerts" |
| `CONTROLLERD_REQUIRE_TOTP` | `0` | refuse a sign-in by any user without two-factor sign-in, even with the right password. See "Two-factor sign-in" |
| `CONTROLLERD_CHECK_INTERVAL` | `3600` | seconds between checks; `0` turns them off |
| `CONTROLLERD_PUBLIC_URL` | `https://controllerd.revolution.dyn.xenolax.com` | link in notices |
| `CONTROLLERD_FETCH_TIMEOUT` | `120` | per-repo `git fetch` timeout |
| `CONTROLLERD_SESSION_MAX_AGE` | `604800` | a session's absolute lifetime in seconds, counted from its sign-in (60 to 400 days); use doesn't extend it. See "Sessions" |
| `CONTROLLERD_SESSION_IDLE_TIMEOUT` | `43200` | seconds without a page load or action after which a session is signed out (300 to 400 days); longer than `CONTROLLERD_SESSION_MAX_AGE` is effectively that. See "Sessions" |
| `CONTROLLERD_CHECK_IMAGES` | `1` | also check services that run registry images |
| `CONTROLLERD_GITHUB_TOKEN` | empty | GitHub token for image changelogs (raises the 60/hour API limit) |
| `CONTROLLERD_AI_PROVIDER` | `openai` | `openai` (any OpenAI-compatible API) or `anthropic`; see "AI summaries" |
| `CONTROLLERD_AI_BASE_URL` | empty | API base URL; empty = the provider's own (`https://api.openai.com/v1`, `https://api.anthropic.com/v1`) |
| `CONTROLLERD_AI_API_KEY` | empty | API key (optional for a local endpoint) |
| `CONTROLLERD_AI_MODEL` | empty | model name, e.g. `gpt-4o-mini`; empty turns AI summaries off |
| `CONTROLLERD_AI_AUTO_SUMMARIZE` | `0` | summarize at every check and show the summaries in Discord notices |
| `CONTROLLERD_AI_SUMMARIZE_REPOS` | `0` | also send source repos' commit messages to the model |
| `CONTROLLERD_AI_MAX_PER_CHECK` | `10` | new summaries per check |
| `CONTROLLERD_AI_MAX_ITEMS` | `10` | bullets per list in a summary (notable, breaking, security) |
| `CONTROLLERD_AI_MAX_RELEASE_CHARS` | `15000` | characters of one release's notes sent to the model |
| `CONTROLLERD_AI_MAX_INPUT` | `60000` | characters of changelog sent for one summary |
| `CONTROLLERD_ALLOWED_HOSTS` | the public URL's host | JSON array of `host[:port]` names the console answers, e.g. `'["controllerd.example", "controllerd.localhost:8080"]'` (single-quoted in `.env`): DNS names, IPv4 or `[IPv6]` literals, no scheme, path or wildcard; case and a trailing dot don't matter; `[]` refuses everything (`serve` won't start). See "Browser boundaries" |
| `CONTROLLERD_ALLOWED_ORIGINS` | the public URL's origin | JSON array of `http(s)://host[:port]` origins (no path) state-changing requests may come from; must include the public URL's origin when both are set |
| `CONTROLLERD_HOST_CHECK_MODE` | `enforce` | `enforce` refuses unlisted hosts and origins; `report` lets them through and logs them (for a rollout) |
| `CONTROLLERD_TRUSTED_PROXIES` | `[]` | JSON array of the proxies whose `X-Real-IP` names the client for the sign-in limits: IP addresses, CIDRs and `compose:<project>/<service>@<network>` selectors, e.g. `'["compose:zachs_stack/haproxy_server@zachs_stack_default"]'`; `[]` trusts nobody. See "Proxy trust and client addresses" |
| `CONTROLLERD_LOGIN_IPV6_PREFIX` | `64` | the network (`/32` to `/128`) an IPv6 client's sign-in attempts count against; `128` = each address on its own. See "Sign-in limits" |
| `CONTROLLERD_HSTS_MAX_AGE` | `31536000` for an `https` public URL, else `0` | when above `0`, every response (refusals, `/healthz` and the cold outage's answers too) carries `Strict-Transport-Security: max-age=N`, without `includeSubDomains` or `preload`; `0` sends none (0 to 63072000) |
| `CONTROLLERD_COOKIE_SECURE` | `1` | mark the session cookie `Secure`. A plain `http://` public URL needs `0` (browsers drop a `Secure` cookie over HTTP, so sign-in would fail); `serve` refuses `http://` with it on |
| `CONTROLLERD_IN_CONTAINER` | `0` | set by the image: never rebuild the console in place from inside its own container |
| `CONTROLLERD_COMPOSE_ENV_MODE` | `isolated` | the environment every `docker`/`docker compose` command gets: `isolated` (an allowlist) or `inherit` (controllerd's whole process environment, as before). See "Compose target and environment" |
| `CONTROLLERD_COMPOSE_ENV_PASSTHROUGH` | `[]` | JSON array of environment variable names (`[A-Za-z_][A-Za-z0-9_]*`, no duplicates) also handed to compose in isolated mode, e.g. `'["APP_VERSION"]'`; values come from the process environment only. `LC_ALL`, `GIT_SSH_COMMAND` and `GIT_TERMINAL_PROMPT` are refused (the policy sets them), and so are names whose value differs between the console and its self-update helper: the container's own `HOSTNAME`, `TERM`, `PWD`, `OLDPWD`, `SHLVL`, `_`, `GPG_KEY`, the variables the helper's `sh -c` (dash) sets or resets before it runs controllerd (`IFS`, `OPTIND`, `PPID`, `PS1`, `PS2`, `PS4`, `LINENO`) or its script assigns (`log`), and `CONTROLLERD_DATA_DIR`, `CONTROLLERD_COMPOSE_DIR`, `CONTROLLERD_SELF_SERVICE`, `CONTROLLERD_REPO_ROOT`, `CONTROLLERD_IN_CONTAINER` (set for the helper), and `PATH` and `HOME` (allowlisted anyway, so naming them adds nothing; the self-update checks them, see "Compose target and environment"). controllerd's own `CONTROLLERD_COMPOSE_ENV_MODE`, `_ENV_PASSTHROUGH`, `_PROJECT`, `_FILES` and the `CONTROLLERD_HELPER_COMPOSE_*` names the helper gets them under are refused too: they describe controllerd's selection, not the stack. So is every other `CONTROLLERD_*` name: that prefix belongs to controllerd's own settings |
| `CONTROLLERD_COMPOSE_PROJECT` | empty | `-p <project>` on every compose command (lowercase letters, digits, `-`, `_`, starting with a letter or digit); empty = compose's own choice |
| `CONTROLLERD_COMPOSE_FILES` | `[]` | JSON array of absolute compose file paths, in order: `-f <file>` each on every compose command, e.g. `'["/opt/docker/docker-compose.yml"]'`. No relative paths, `..`, control characters or duplicates; `[]`/empty = compose finds its files itself. **Required for actions in isolated mode**; optional in inherit mode, but recommended there too: it is the strongest check that the live stack is the one controllerd's Compose selects (see "Known limitations" under "Compose target and environment") |

`CONTROLLERD_PUBLIC_URL` must be a root URL (`https://controllerd.example`,
optionally with a port and a trailing `/`; no path, query or credentials).

**Strict values (breaking change).** Every setting is checked when any
command starts, and a bad one stops it with one line naming the setting
(never its value) and exit code 2: `controllerd: configuration error: ...`.
Booleans accept `1`/`true`/`yes`/`on` and `0`/`false`/`no`/`off` (any case;
empty means the default). Before, anything else silently meant "off" (a
typo in `CONTROLLERD_COOKIE_SECURE` dropped `Secure`); now it is an error.
Numbers are plain decimal within a range: `CONTROLLERD_CHECK_INTERVAL`
0-31536000, `CONTROLLERD_FETCH_TIMEOUT` 1-86400,
`CONTROLLERD_SESSION_MAX_AGE` 60-34560000 (400 days),
`CONTROLLERD_AI_MAX_PER_CHECK` 0-1000, `CONTROLLERD_AI_MAX_ITEMS` 1-25,
`CONTROLLERD_AI_MAX_RELEASE_CHARS` 1000-20000, `CONTROLLERD_AI_MAX_INPUT`
4000-200000, `CONTROLLERD_LOGIN_IPV6_PREFIX` 32-128. The host and origin checks are only
needed by `serve`: the CLI's other commands run without them.

**Trusted proxies (breaking change).** The console used to take `X-Real-IP`
from any connection, so anyone who could reach it directly could pick the
address their sign-in attempts counted against. Now it is read only from
`CONTROLLERD_TRUSTED_PROXIES`, which defaults to `[]`. Until it is set,
every sign-in through the proxy counts against the proxy's own address:
all users share one bucket, and five failed attempts by anyone lock everyone
out for 15 minutes. **Set it before deploying** (for the owner's stack:
`CONTROLLERD_TRUSTED_PROXIES='["compose:zachs_stack/haproxy_server@zachs_stack_default"]'`),
and make sure the proxy replaces `X-Real-IP` rather than appending to it
(see "Proxy trust and client addresses").

### Compose target and environment

**Upgrading (breaking change).** The default is now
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
  set them). controllerd can't bind a remote reference ("Target binding"),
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

**Project and files.** With `CONTROLLERD_COMPOSE_PROJECT` set, every compose
command gets `-p <project>`; with `CONTROLLERD_COMPOSE_FILES`, one `-f <file>`
per file in order (which also turns off Compose's automatic override files
and `COMPOSE_FILE`). Commands still run in `CONTROLLERD_COMPOSE_DIR`. Unset:
no `-p`/`-f`, as before.

**Orphans.** controllerd never removes orphan containers (those of services
no longer in the compose files, finished `docker compose run` containers):
every `docker compose up` it runs, the self-update helper's included, passes
`--remove-orphans=false`, which Compose prefers over `COMPOSE_REMOVE_ORPHANS`.
So `COMPOSE_REMOVE_ORPHANS`, from the environment or a `.env`, is ignored for
controllerd's commands, in both modes; `COMPOSE_IGNORE_ORPHANS` still
silences Compose's orphan warning. To clean up orphans, run `docker compose
up -d --remove-orphans` (or `docker compose down`) yourself.

**Refusals.** The rules below refuse actions only; reads (status, check,
the dashboard's refresh, `update --dry-run`) aren't refused by them, but
they run only while the target is adopted and matches its binding ("Target
binding", below: otherwise they are blocked). Isolated mode without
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
    "Orphans" above). Paths compare canonically (symlinks resolved).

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

### Target binding (`controllerd adopt`)

**Upgrading (breaking change).** Checks and actions now compare the
Compose target they would use with the one adopted for this data directory
(`data/target-binding.json`) first. Until a target is adopted, or while it
doesn't match, nothing acts: `update`, `build`, `switch`, `pull`, the
console's buttons and the self-update helper refuse (`run controllerd adopt
--show`), and checks are blocked (exit 1; they read no repo and save
no check result). An existing install with build records
or a snapshot, `CONTROLLERD_COMPOSE_ENV_MODE=inherit` and
`CONTROLLERD_COMPOSE_FILES` unset is adopted automatically by its first
check or action (below): it needs no `.env` change and no adopt step. Any
other install (a fresh data directory, isolated mode, explicit files) runs
`controllerd adopt` once.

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
  verified: "<NAME> comes from an env file (or a multi-line value looks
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
  verified, as above). And the services' `env_file` paths (`docker compose config
  --no-env-resolution`; left out with a Compose that lacks the flag).
  Paths, and whether each exists and is a file or a directory: never
  contents.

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
compose command controllerd runs ("Compose target and environment"), so
`docker compose config` fails on a remote include or `COMPOSE_FILE` entry
before it fetches, and the target reads as "can't verify: the compose files
use a remote reference, which controllerd can't bind".

**What needs adopting again, and what doesn't.** Editing a compose file's
contents (services, images, build settings, environment values) needs
nothing: config hashes still decide what is stale, as before. A change to
the *selection* does: another daemon, project or compose directory, the
environment mode or pass-through names, files added, removed or reordered
(a new override file in the compose directory, `COMPOSE_FILE`), the
include list, or the env-file set (say, a `.env` created in the project
directory). `controllerd adopt --show` lists the differences.

**Checked again before Compose acts.** The comparison runs first in every
check and action, before any git change; again, read fresh, right after
each git step that moves a checkout (an update's fast-forward, a switch,
the fast-forward after a switch, whether or not anything is rebuilt
afterwards: an included file or override outside every service's build
inputs changes the selection too); and again right before each of an
action's Compose steps, as its last step, after everything else that step
does first (the incomplete-build markers, which a refusal there puts back,
the last git checks, and Docker's own label checks): before the no-cache
`build` (for services with build secrets) and again before the `docker
compose up --build` that follows it, or before that `up --build` alone, of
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
labels, "Compose target and environment"), or if the daemon isn't local.
Then it writes `instance.json` (once) and the next generation of
`target-binding.json`. Nothing else changes: no build, deploy, record,
key or session.

**Undo.** `controllerd adopt --undo --show`, then `adopt --undo --confirm
<digest>` puts back the binding before the current one, as a new
generation (nothing is ever deleted). Undoing the first adoption leaves the
data directory unbound: actions stay refused until the next `adopt`, and
legacy adoption never comes back (`instance.json` stays). Undo doesn't move
checkouts or containers; to go back to an older selection, restore the
settings and files too.

**Unadopted or mismatched: checks are blocked.** While the target isn't
adopted, doesn't match its binding, can't be compared with it (a damaged
`target-binding.json`) or can't be verified, a check (CLI `status`,
`status --no-fetch`, `status --json`, `check`, `check --notify`, `update
--dry-run`; the console's manual and scheduled checks; the image rows'
refresh) reads only what the comparison needs: `docker info`, the compose
config reads (with Compose's remote loaders off: no remote compose file is
fetched) and whether the selected files exist. It runs no git command,
asks no registry or GitHub, writes no snapshot, build record, image or
changelog cache, AI summary, Discord notice or `notified.json`, and then
reports the verdict:

- **CLI**: `status` and `check` print the reason and the hint on stderr
  (`controllerd: check blocked: the Compose target isn't adopted (no
  binding yet). No repo was read and no check result was saved; run
  `controllerd adopt --show` (in a container: `docker exec -it controllerd
  controllerd adopt --show`) to review the target, then adopt it`) and exit
  1. `status --json` prints `{"target": {"state", "reason", "differences",
  ...}, "error": ...}` (no `repos`) and exits 1 too. Actions refuse as
  before (exit 1).
- **Console**: the dashboard shows the last saved check (from before the
  target stopped matching, if any) under a banner naming the state, the
  reason and `controllerd adopt --show`, with "Showing the last saved check
  from <time>" (or "No check has been saved yet"). A manual or scheduled
  check ends refused with the reason; like every console job it is
  recorded in the job history (`jobs.json`) with its log under `logs/`. The
  rows' buttons answer with the refusal the action would give, before a
  job is queued. The console has no adopt button: adoption is a CLI step,
  and the console acts again after its next check finds the target
  matched.

A target that can't be read now (Docker down, `docker compose config`
failing, an include section the reader refuses) counts as not verified:
checks are blocked and actions refuse. A damaged `target-binding.json`
blocks and refuses too (restore it from a backup, or move it aside and
adopt again). Legacy data (below) is adopted by the first check that holds
the run lock, which then runs as usual.

**Legacy data is adopted automatically.** When the data directory has no
`target-binding.json` and no `instance.json`, holds build records or a
snapshot from before this stage, runs `CONTROLLERD_COMPOSE_ENV_MODE=inherit`
without `CONTROLLERD_COMPOSE_FILES`, and the target checks an update runs
pass against a local daemon (the live labels of the project's
Compose-managed containers, for every service `docker compose config`
reports; no repo is discovered or read for them, so a check whose
adoption fails is blocked having run no git command), the first check or
action that holds the run lock adopts the target as it is (`how:
auto-legacy`), logs one line and goes on as matched. Never at startup, never by `serve`'s readiness check,
`tools/owner-audit.py` or `adopt --show`. Anything else stays unbound until
`controllerd adopt`.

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

`data/` (git-ignored) holds users, the session key, build records, the last
snapshot, AI summaries, Settings-page values, job logs and the adopted
target (`target-binding.json`, `instance.json`). It must be the same path on the host and in the
container (`/opt/controllerd/data`).

### Replicas, joined containers and the checkout lock

**Replicas stay as they are.** Without `--scale`, `docker compose up`
scales a service back to its compose-file count (1 by default), so a
rebuild would remove the extra replicas of a service started with `docker
compose up --scale`. Every `up` controllerd runs (a build's `up --build`, a
pull's `up --no-deps`, and the self-update helper's build) passes `--scale
<service>=<count>` for each service it may act on: for a build, the
selected services and what `up` starts along with them (their
`depends_on`, which includes the services they join or link to); for a
pull, the pulled services. A service used only as a `service:` build
context is built by `up --build` but not recreated, so it gets no
`--scale` and isn't checked. The count is
the service's running, restarting and paused replicas (`docker compose run`
containers aren't replicas), read as the very last step before the Compose
process starts (for a pull, at least what it counted earlier). The log
shows the command first without `--scale`, then the full command once it
started. Compose reads the containers again itself a moment after it
starts; a replica added or a container joined in that moment isn't seen.
After `up`, each of those services must run
at least that many replicas again; otherwise the build or pull fails, naming
them and the `docker compose logs` to read. One exception: a one-shot that
a service the same `up` acts on waits for with `depends_on: {<it>:
{condition: service_completed_successfully}}` (a migration) is meant to
exit, so its replicas that exited with code 0 since the `up` started count
as kept. One that exited non-zero or is missing is still short. Which
services those are comes from the compose config the last check read. A
failed read counts everything short. So a changed `deploy.replicas`
(or `scale:`) in the compose file is **not** applied by a rebuild or a pull:
scaling stays a manual step (`docker compose up -d --scale <service>=<n>`).

**Containers that joined a recreated one.** A container that shares
another container's network, IPC or PID namespace (`network_mode:
service:x`, `container:<name or ID>`, `docker run --network container:...`,
likewise `ipc`/`pid`) or took its volumes (`volumes_from`) stays on the old
container when Compose recreates that one, and loses it. Every `up`
controllerd runs refuses when such a container is running, restarting or
paused anywhere on the daemon and joined any container of a service `up`
acts on, whatever that container's state (`up` also starts a stopped one
as a new container, and removes the ones above the scale): in another Compose project, with no project
(a plain `docker run`), or a `docker compose run` container of any project,
this one's included. It looks at what each container joined when it was
created (`docker inspect`: its `NetworkMode`, `IpcMode`, `PidMode` and
`VolumesFrom`, resolved as the daemon resolves them: full ID, current name
or unique ID prefix) and at the
compose file (a running service outside what `up` acts on that joins one of
them through `service:` or `container:`). The replicas of services the same
`up` recreates are exempt: Compose recreates them along and re-resolves their
`service:x`. Docker keeps a `container:<name>` reference as it was given,
and `docker rename` doesn't update it, so a running container can still
share the namespace of a container that has since been renamed. A running,
restarting or paused container whose reference matches no container now
(or matches an ID prefix that several containers share, one of them a
container `up` acts on) refuses as "can't verify". The refusal names it and
the reference: the container it joined may have been renamed, and
controllerd doesn't track renames. The check runs early, before a build or pull writes anything
(an update's or switch's fast-forward comes before its build and stays: the
refusal lists it, as every refusal lists the steps taken), and again as the
very last step before the Compose process starts (after the other checks),
from a fresh read of the compose config and of every container. If that
config's `up` would act on a service the earlier label check didn't verify
(say a `depends_on` added in the meantime), it refuses ("the Compose file
changed since the check"). A refusal there starts no
Compose process and puts back the build records a build had marked.
Compose reads the containers itself a moment later; a container that joins
one in that moment isn't caught. A read
that fails refuses too ("can't verify which containers join ..."). The
refusal names each such container, whose it is, what it joins, and says to
update them together by hand: stop or remove the joined containers, run the
update, then start them again. Named volumes that several services or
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
however the action ends. Checks (they only fetch) and image pulls (no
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

### Data directory checks

Every entry point checks the data directory before it writes anything:
every CLI command (the self-update helper's `controllerd build` included)
and `serve`. `--help` and `--version` need nothing.

- **It must exist.** controllerd never creates it or its parents (a missing
  mount must not start over with empty users, records and key): create it
  once with `install -d -m 700 /opt/controllerd/data`.
- **It must be the running user's and private.** Owned by the effective
  user controllerd runs as, not group- or world-writable (refused: `chmod
  700` it). A looser but safe mode (`0755`) is tightened to `0700` once every
  check passed; if that chmod fails, controllerd refuses. The configured
  path may be a symlink to the directory; it is resolved once.
- **Its known entries must be safe.** `state.json`, `snapshot.json`,
  `users.json`, `session.key`, `settings.json`, `jobs.json`, `notified.json`,
  `sessions.json`, `login_limits.json`, `totp.json`, `audit.log`,
  `audit.log.1`, `target-binding.json`, `instance.json`, `summaries*.json`, every `*.lock`, `logs/`, `cancelled-helpers/` and the
  files in those two: of the right kind (file or directory), not symbolic
  links, owned by the same user and not group- or world-writable. Each is
  checked again whenever it is opened, so one swapped after the startup
  check is refused too. Other files in the directory are ignored.
- **Legacy modes are accepted as they are**, never chmod'ed or replaced:
  `0644` logs, locks and helper markers, `0755` `logs/` and
  `cancelled-helpers/`, and no `cancelled-helpers/` at all. Lock files are
  opened in place and never replaced or removed (an existing one keeps its
  inode and mode). New files are created `0600` and new directories `0700`
  whatever the umask; `logs/` is created (`0700`) if it is missing. No empty
  state or key files are ever written.
- **In a container it must be on a persistent mount.** The innermost mount
  holding it (`/proc/self/mountinfo`) must be a bind or volume mount Docker
  reports for this container: the image's `/opt:/opt` bind qualifies for
  `/opt/controllerd/data`; a tmpfs or the container's own filesystem
  doesn't. A host mount below a bind's source (say a separate disk mounted
  at `/opt/controllerd/data` on the host) comes along with the bind and
  qualifies too, unless it is a tmpfs. (From inside, controllerd can't tell
  such a mount from part of the container's own filesystem bound there by a
  process in the container with mount privileges; don't do that.) Docker's view comes from one bounded, read-only `docker inspect`
  of the container (the verified self identity, through the Compose
  policy's Docker settings). The self-update helper, a plain `docker run`
  container, is verified the same way by its runtime ID and mounts. On the
  host (outside a container) only the filesystem checks apply.
- **The session key.** An existing `session.key` must be a regular file of
  the same user, readable, holding at least 32 characters; it is never
  replaced or regenerated. A damaged one (empty, short, unreadable, a link)
  is refused with the repair: delete it to generate a new one, which signs
  everyone out. Only a missing key is generated (after the checks, created
  exclusively, so two processes starting at once end with one key).
  `serve` waits for `session.key.lock` (another process making the key) at
  most 5 seconds; past that the start fails like any other startup check
  (a cold outage, below; its first retry waits 30 s, since the read-only
  check passes at once).
- **The self-update helper's log.** Before launching the helper, the console
  creates the new log, and once the launch was attempted it prunes old
  `logs/self-update-*.log` files (never before the last binding re-check: a
  refused hand-off removes no old log), both through one descriptor of
  `logs/`, opened without following a link (a `logs/` replaced by a link
  refuses the self-update; only regular files are removed). The console creates the log file `0600` and exclusively, but the
  helper's shell then reopens it by path (`>"$log"` in its `sh -c` script,
  which is part of the rollback contract and follows a link), so someone who
  can already write the data directory could swap it for a link in between.
  That residual window needs write access to the private (`0700`) `logs/`,
  that is the data directory's owner or root.

What a refusal means:

| Where | Refusal | Meaning |
|---|---|---|
| CLI | exit `75`, `could not verify the data directory's mount: <reason>; try again when Docker answers` | In a container, Docker didn't answer or the container's identity couldn't be verified. Nothing was written. Try again. |
| CLI | exit `2`, a named reason | The directory is missing, unsafe, on the wrong kind of mount, or an entry in it is (the message says which and how to fix it). Nothing was written. |
| `serve` | `/healthz` 200, `/readyz` 503, every other request `503` with `Retry-After` | Any of the above at startup (a cold outage). |

**Normal start.** `serve` runs the read-only check first, before it
listens. Normally it passes within a second: `serve` then writes what it
needs (a missing `session.key`, `logs/`), builds the console (users, jobs,
the scheduler) and starts listening, ready from its first request. Nothing
differs from a console without these checks, and nothing re-checks later: a
Docker outage after a normal start changes nothing. `serve` waits for that
first check at most 17 s (the `docker inspect`'s 5 s, its 10 s kill grace
and a little more); a check that takes longer (a stalled filesystem) goes
on in the background while `serve` starts in a cold outage. Only that
check is bounded: reading the settings at startup (`.env`,
`data/settings.json`) and the writes after a passed check run on the main
thread as before, so a filesystem that stalls there still delays `serve`.

**Cold outage.** When the first check fails (Docker not answering, the
identity unverified, the wrong mount, a failing filesystem check or a
damaged `session.key`), takes too long, or the writes after it fail,
`serve` starts without its console: it answers `GET /healthz` with `200 ok`
(so a reverse proxy keeps routing to it), `GET /readyz` with `503 not
ready`, and every other request with `503` and `Retry-After: 5`, before any
session cookie is read. It writes nothing to the data directory, creates no
session key, reads no users, starts no scheduler, takes no run lock and
runs no git or Compose. It logs why to stderr (the first time, when the
reason changes, and every 5 minutes otherwise) and re-runs the read-only
check in the background, one at a time, every 2 s at first and backing off
to every 30 s.

**Recovery restarts the console.** Once a check passes, the console
restarts itself: it stops listening (an ordinary graceful shutdown), logs
`controllerd: storage verified; restarting the console to start normally`
and re-executes the same command (same container, same PID, a fresh
interpreter), which then starts the normal way. Nothing is built inside the
cold process. The restart takes about as long as one storage check (a
second or two normally), during which nothing listens on the port,
`/healthz` included; HAProxy's default health check (`fall 3` every 2 s)
rides that out, and Docker sees no restart. On storage that takes many
seconds to check, the gap is that long too, and a proxy may mark the
console down for it: the restarted process must check before it listens. A
`SIGTERM`/`SIGINT` always wins: a stop at any point of a cold outage, the
restart included, ends `serve` as it would without the restart, and the
console never re-executes after a stop. If the check fails again in the
restarted console, it goes back to a cold outage with its own back-off.

**Readiness vs health.** `/healthz` is a constant `200` (liveness: the
owner's HAProxy checks it and must keep routing). `/readyz` says whether the
console can serve: the image's `HEALTHCHECK` uses it, so `docker ps` shows a
console stuck in a cold outage as `unhealthy`.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q -n auto
```

`-n auto` (pytest-xdist) spreads the tests over one worker per CPU; leave it
off (or pass `-n 0`) to run a single test or debug with `pdb`.

The tests build throwaway git repos and use a fake Docker client; they never
touch `/opt` checkouts or the running stack.

## Releases

[release-please](https://github.com/googleapis/release-please)
(`.github/workflows/release-please.yml`) keeps a release PR open against
`main`, built from the Conventional Commit titles merged since the last
release: `feat:` raises the minor version, `fix:` the patch version (while the
version is below 1.0.0, a breaking change raises the minor version too).
Merging that PR bumps `__version__` in `src/controllerd/__init__.py`, updates `CHANGELOG.md`, tags `vX.Y.Z` and creates a GitHub
release. A release publishes nothing; the live instance picks it up on the
next pull and `./build.sh`.

The console shows the version it runs next to its name in the top bar (and on
the sign-in page), linked to that version's GitHub release;
`controllerd --version` prints it too. It's the version of the image that is
running, so after a pull it changes only once `./build.sh` has rebuilt the
console. Commits merged since the last release report the previous version.

Don't edit `__version__`, `.release-please-manifest.json` or `CHANGELOG.md` by
hand. The workflow needs a `RELEASE_PLEASE_TOKEN` secret (a fine-grained PAT
with Contents and Pull requests read/write on this repo); see the workflow
file for why.
