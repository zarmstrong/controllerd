# Troubleshooting

Start with the console's log: `docker logs controllerd`. Every refusal names
what it checked and the setting to fix, and settings errors name the setting
(never its value).

## The console won't start

**`controllerd: configuration error: ...`** (exit code 2). A setting in `.env`
has a bad value: a boolean that isn't `1/0/true/false/yes/no/on/off`, a number
out of range, a malformed JSON list, a `CONTROLLERD_PUBLIC_URL` with a path.
The message names the setting. [Configuration](configuration.md#strict-values)
lists the accepted values.

**`serve` refuses a plain `http://` public URL.** With
`CONTROLLERD_COOKIE_SECURE=1` (the default) browsers wouldn't send the session
cookie back over HTTP, so sign-in would fail. Serve over HTTPS, or set
`CONTROLLERD_COOKIE_SECURE=0`.

**`serve` refuses to start with no allowed host.** Set
`CONTROLLERD_PUBLIC_URL` (or `CONTROLLERD_ALLOWED_HOSTS`).

## The console answers 503 and Docker shows it unhealthy

The console is in a *cold outage*: it couldn't verify its data directory at
startup, so it serves nothing but `/healthz` until it can. The log says why,
for example:

- the directory is missing: `install -d -m 700 /opt/controllerd/data`;
- it's group- or world-writable, or not owned by root: `chown root:root` and
  `chmod 700` it;
- it isn't on a bind or volume mount (a path inside the container's own
  filesystem): check the `/opt:/opt` volume in `compose.yaml`;
- Docker didn't answer the console's check of its own container;
- `session.key` is damaged (empty, short, a link): delete it, which signs
  everyone out, and a new one is made.

It retries on its own (every 2 s, backing off to 30 s) and restarts itself
once the check passes. [Data directory checks](data-directory.md) has every
rule.

## The browser gets an error page

| What you see | Why | Fix |
|---|---|---|
| `400 Unknown host` | The name in the address bar isn't the public URL's host or in `CONTROLLERD_ALLOWED_HOSTS` | Add it to `CONTROLLERD_ALLOWED_HOSTS` (and `CONTROLLERD_ALLOWED_ORIGINS`). `CONTROLLERD_HOST_CHECK_MODE=report` logs the names in use instead of refusing them |
| `403 Cross-origin request refused` on sign-in or an action | The page's origin (`https://name[:port]`) isn't allowed. Behind a TLS proxy, the console can't see that the browser used HTTPS | Make `CONTROLLERD_PUBLIC_URL` the exact URL you open, or list the origin in `CONTROLLERD_ALLOWED_ORIGINS` |
| Sign-in "succeeds" but you land on the sign-in page again | The session cookie was dropped: `Secure` over plain HTTP | Use HTTPS, or `CONTROLLERD_COOKIE_SECURE=0` |
| `503` with `Retry-After: 5` on sign-in only | `CONTROLLERD_TRUSTED_PROXIES` names a `compose:` selector that can't be verified now: the proxy isn't running, runs twice, or doesn't share the named network with the console | Check `docker ps` for the proxy and the network name in `docker network ls` |
| `400` on sign-in through the proxy | The trusted proxy sent no `X-Real-IP`, several, or a list | Make the proxy *replace* the header (HAProxy `set-header`, nginx `proxy_set_header`) |
| `429 Too many attempts` | 5 failed sign-ins from your address, or 10 for that username, in 15 minutes | Wait (the page says how long), or clear them: `controllerd unlock --username NAME` (or `--client ADDRESS`, `--all`). Restarting doesn't: the counts are saved |
| Everyone is locked out after a few typos | The proxy isn't trusted, so every client counts as the proxy's address | Set `CONTROLLERD_TRUSTED_PROXIES` ([Proxy trust](security.md#proxy-trust-and-client-addresses)) |
| Job logs never appear, or only when the job ends | The proxy buffers the live log stream | nginx `proxy_buffering off`, Caddy `flush_interval -1` |

## Checks are blocked and every action refuses

`controllerd: check blocked: the Compose target isn't adopted ...`, a banner
on the dashboard, and buttons that answer "run controllerd adopt --show":
the Compose setup controllerd would act on isn't the one you approved, or
none was approved yet. Run `controllerd adopt --show`: it lists what it
found and how that differs from the approved one.

- **"no binding yet"**: a new install. Review the output and run the
  `adopt --confirm <digest>` line it prints.
- **Differences listed**: something changed which files the stack uses (an
  override file or `include:` added, another project or compose directory, a
  `.env` created next to a compose file). If the change is yours, adopt
  again; if not, find out why first.
- **"can't verify"**: Docker didn't answer, `docker compose config` failed,
  or the compose files use something the include reader refuses (it names the
  file, line and construct) or a remote include. Fix that, then show again.
- **`--confirm` refuses "changed since --show"**: something changed between
  the two commands (a container stopped or started). Run `--show` again.

[Target binding](target-binding.md) has the rules.

## A repo is missing or shows Error

- **It isn't listed at all.** Only *running* services are looked at. Check the
  **Not managed** line under the source repos: it names each skipped service
  and why: its build context is outside `/opt`, doesn't exist, can't be read,
  isn't a git checkout, the checkout is outside `/opt`, or git refuses the
  checkout because another user owns it (below).
- **Error: a fetch failed.** git's message says why. `Host key verification failed`: add the host to `/root/.ssh/known_hosts`
  ([Getting started](getting-started.md#5-check-git-access)). `Permission denied (publickey)`: root's key can't read that repo.
  An `https://github.com/` remote is fetched over HTTPS unless
  `CONTROLLERD_GITHUB_SSH_REWRITE=1` is in the console's environment
  ([Git trust and transport](configuration.md#git-trust-and-transport)): a
  private repo then fails with `could not read Username` (no prompts, no
  credentials). A slow remote may need a longer `CONTROLLERD_FETCH_TIMEOUT`.
- **`origin has no main or master branch`.** controllerd follows `main` or
  `master` only.

## Git refuses a checkout owned by another user

**`git refuses the checkout /opt/app: it is owned by another user ...`**
(an action's or a check's error), or a skipped service whose checkout "is
owned by another user". git won't work in a repository another user owns (its
"dubious ownership" check), and controllerd no longer tells it to trust
everything (earlier images set `safe.directory = *` in their git config).
Either:

- make the checkout (and its `.git`) owned by the user controllerd runs as
  (root in the console container): `chown -R root:root /opt/app`; or
- list its exact path in `CONTROLLERD_GIT_SAFE_DIRECTORIES`, e.g.
  `CONTROLLERD_GIT_SAFE_DIRECTORIES='["/opt/app"]'`, in the console's `.env`
  (and recreate it). `/opt/tools/*` trusts every checkout under
  `/opt/tools`, with git 2.46 or later only.

Trusting a checkout lets its owner's repository config run programs as
controllerd's user: list only checkouts you trust. A `safe.directory` entry in
your own git config doesn't count for controllerd
([Git trust and transport](configuration.md#git-trust-and-transport)).

**`CONTROLLERD_GIT_SAFE_DIRECTORIES[N] ends in /* ...`** (it needs git 2.46
or later): the git controllerd runs (often the host's, for the CLI) is
older. List the exact checkout paths instead.

**`controllerd needs git 2.37 or later and this git is ...`**: every git
command refuses with an older git (it would ignore
`transfer.credentialsInUrl` and connect with a password from a remote URL),
or one whose `git version` controllerd can't read (it gets 10 seconds).
Usually the host's git, for the CLI: upgrade it.

**`git's version is still being read ...`**: another git command started
`git version` and it hasn't answered yet; nothing ran. Try again; if it
repeats, `git version` itself hangs on this machine.

## Another insteadOf rule takes precedence

**`origin: another insteadOf rule takes precedence over CONTROLLERD_GITHUB_SSH_REWRITE ...`**
in a fetch error. `CONTROLLERD_GITHUB_SSH_REWRITE=1` is on, the remote is an
`https://github.com/` URL, and another `url.<base>.insteadOf` rule matches
it first (a longer prefix, or one of the same length git reads earlier: the
repo's own config, the global or system config, inherited process config), so
git wouldn't fetch it over SSH. controllerd doesn't contact that remote. The
command in the message lists every rule and where it comes from:
`git -C <checkout> config --show-origin --get-regexp '^url\..*\.insteadof$'`.
Remove the other rule (or turn the rewrite off).

## A remote URL has credentials in it

**`fatal: URL 'https://***@host/...' uses plaintext credentials`** in a
fetch error. The repo's remote URL carries a password
(`https://user:password@host/...`), and git refuses to use it before it
connects (controllerd sets `transfer.credentialsInUrl=die`). controllerd
never rewrites a remote by itself. Move the credential out of the URL:

- set the URL without it: `git -C /opt/app remote set-url origin https://host/owner/app.git`;
- give git the credential through a credential helper of the user
  controllerd runs as (`git config --global credential.helper store`, then
  one interactive `git fetch` to save it; or your platform's helper), or
  switch the remote to SSH with a deploy key.

controllerd removes the user information of every URL from everything it
saves, logs, shows and sends (`https://***@host/...`), including a token
used as the user name, which git itself doesn't refuse; replace such a
token too. Older errors already saved are cleaned when shown.

## A service always says "Needs rebuild"

Something in its build context changes after every build:

- **Untracked files the build sends** (logs, notes, local data) count as
  build inputs. Add them to the context's `.dockerignore`, which also keeps
  them out of the image.
- **Files a running service writes into its own build context**, especially
  while a build runs. Keep runtime data out of build contexts.
- **Inputs outside the checkout** (a Dockerfile or `additional_contexts`
  elsewhere) block automatic builds altogether.

[How "needs rebuild" is decided](how-it-works.md#how-needs-rebuild-is-decided)
has the full rules and their limits.

## An action is refused

The job log says why and whether anything was done before the refusal
("nothing was changed", or a list of the steps already taken).

- **`CONTROLLERD_COMPOSE_ENV_MODE is isolated (the default) but CONTROLLERD_COMPOSE_FILES is not set`**: set `CONTROLLERD_COMPOSE_FILES` to
  the stack's top-level compose file(s), or set
  `CONTROLLERD_COMPOSE_ENV_MODE=inherit`.
- **A container's labels don't match** (another project, a different working
  directory or compose files): the containers running now weren't started from
  the project and files controllerd is set to. The message names the
  container, the label and the setting to fix, usually
  `CONTROLLERD_COMPOSE_PROJECT` or `CONTROLLERD_COMPOSE_FILES`.
- **`can't verify the Compose target`**: `docker compose config`, `docker ps`
  or `docker inspect` failed. Run `docker compose config` in `/opt/docker` to
  see Compose's own error (a typo in a compose file, a missing env file).
- **Uncommitted changes to tracked files**: commit or discard them; an
  automatic update never builds them. **Rebuild** builds the checkout as it
  is, on purpose.
- **Another run holds the lock** (CLI exit 75): a check or another action is
  running. Wait, or pass `--wait-lock SECONDS`.
- **`the checkout <path> is busy`** (CLI exit 75): another controllerd
  instance (one with a different data directory) or another process holds
  that checkout's lock. Wait, or pass `--wait-lock SECONDS`
  ([The checkout lock](how-it-works.md#replicas-joined-containers-and-the-checkout-lock)).
- **A container joins one the action would recreate** (it shares its
  network, IPC or PID namespace, or its volumes, directly or through
  another container, even a stopped one: the refusal names the chain), or
  **can't verify which containers join ...** (a reference that names no
  container, an ID prefix several containers share, or one created after
  the joiner joined, so the original was renamed or replaced): run the
  update, then recreate each joiner so it joins the new container; starting
  it again isn't enough (one that names the old container by its full ID
  can't start, and a `volumes_from` joiner keeps the old volumes). For a
  Compose service, in the compose directory:
  `docker compose up -d --force-recreate <donor service> <joiner service>`.
  For a container started with `docker run`: remove it and run it again
  with the same options. controllerd refuses the update while a joiner
  runs; a stopped one doesn't count
  ([Containers that joined a recreated one](how-it-works.md#replicas-joined-containers-and-the-checkout-lock)).
  A name swapped between containers (the one joined renamed, an older one
  renamed to its old name) isn't detected: Docker keeps no rename history.
  After such renames, recreate the joiners yourself after an update.
- **controllerd doesn't update a container that shares another
  container's network, IPC or PID namespace**: a service with
  `network_mode: service:<donor>` (or `ipc`/`pid`) shares the namespace of
  a container the action would recreate or restart, even when the action
  updates both. Compose can restart the donor without recreating the
  joiner, which then stays cut off, so controllerd leaves the pair to you.
  In the compose directory, run the command the message gives:
  `docker compose up -d --force-recreate <donor service> <joiner service>`
  ([Containers that share a namespace are updated by hand](how-it-works.md#replicas-joined-containers-and-the-checkout-lock)).
- **The console's self-update is refused because the console's and the
  helper's environments differ**: a variable set in the console's
  `environment:` or `.env` overrides one the image sets. The message names it;
  set it in the image (`ENV`) or leave it out of what Compose gets
  ([Compose target and environment](compose-target.md#environment)).

## Image changelogs are missing or cut short

- **GitHub rate limit**: without a token the GitHub API allows 60 requests an
  hour, and a first check of a large stack needs about 30. Set
  `CONTROLLERD_GITHUB_TOKEN` (a token with no scopes is enough).
- **No source repo**: the image doesn't label where it's built from. Add a
  `controllerd.source` label to the service
  ([Registry images](registry-images.md)).
- **"Not in a public registry"**: the registry has no such tag, or needs a
  login. controllerd only asks registries anonymously.

## No Discord notices

- `CONTROLLERD_DISCORD_WEBHOOK_URL` is empty, or not loaded (recreate the
  console after editing `.env`).
- Notices only go out when something *enters* a new state. Something already
  announced isn't announced again on every check.
- `CONTROLLERD_CHECK_INTERVAL=0` turns scheduled checks off. The console's
  **Check for updates** still notifies; the CLI's `check` does only with
  `--notify`.

## AI summaries don't appear

- Summaries are off until a model is set, plus a key or a base URL.
- **Paused, the Settings page says why**: `data/settings.json` couldn't be
  read or holds something this version doesn't write. Save the Settings page
  again.
- **The key must be entered again**: the provider or base URL now points at a
  different server than the key was entered for.
- A failed summary shows its error; checks retry after an hour, or click
  **Try again**.

See [AI summaries](ai-summaries.md).
