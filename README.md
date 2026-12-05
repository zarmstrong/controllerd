# controllerd

Keeps the source-built containers in the `zachs_stack` Compose project
(`/opt/docker`) in step with their repos' `main`/`master` branches. It has a
CLI that runs on the host and a web console that runs in the stack.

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

### How "needs rebuild" is decided

After every build controllerd records the commit each service was built from
(`data/state.json`). A service is stale when `git diff` shows changes to its
build inputs (its context directory, plus its Dockerfile if that lives
outside the context) between that commit and `HEAD`. For services it has never
built, it compares the last commit touching those paths with the running
image's creation time, and records `HEAD` as the build commit when the image is
newer.

## CLI

Runs on the host's `python3` with only the standard library:

```bash
/opt/controllerd/bin/controllerd status             # fetch everything, show the table
/opt/controllerd/bin/controllerd update --dry-run   # what `update` would do
/opt/controllerd/bin/controllerd update             # build what's on main, then ask about the rest
/opt/controllerd/bin/controllerd build micro-sites  # rebuild a repo's running services as checked out
/opt/controllerd/bin/controllerd switch tfd_recruit # switch to main/master, pull, build
/opt/controllerd/bin/controllerd check --notify     # refresh the console's snapshot, post to Discord
```

Repos can be named by path, by path under `/opt`, or by directory name.
Inside the container the same commands are available as
`docker exec -it controllerd controllerd ...`.

## Web console

`https://controllerd.revolution.dyn.xenolax.com`, routed by haproxy and
allowed from the LAN/VPN ranges only. The container has no published port.

- Sign-in uses a scrypt password hash, a signed `Secure`/`SameSite=Strict`
  session cookie, CSRF tokens on every action, and a lockout after 5 failed
  attempts per IP (10 per username) in 15 minutes. Changing a password signs
  out that user's sessions.
- Create or change a user:
  `docker exec -it controllerd controllerd set-password --username zach`
  (or `bin/controllerd set-password` on the host).
- A check runs every `CONTROLLERD_CHECK_INTERVAL` seconds (default 3600). It
  posts to Discord only when a repo enters a new state (new commits, a new
  stale image, an error). It never builds anything by itself.

## Deploy

```bash
cp .env.example .env && chmod 600 .env   # then fill in the webhook URL
./build.sh                               # docker compose up -d --build controllerd
```

`/opt/docker/docker-compose.yml` includes `/opt/controllerd/compose.yaml`.

### Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `CONTROLLERD_DISCORD_WEBHOOK_URL` | empty | Discord channel webhook; empty disables notices |
| `CONTROLLERD_CHECK_INTERVAL` | `3600` | seconds between checks; `0` turns them off |
| `CONTROLLERD_PUBLIC_URL` | `https://controllerd.revolution.dyn.xenolax.com` | link in notices |
| `CONTROLLERD_FETCH_TIMEOUT` | `120` | per-repo `git fetch` timeout |
| `CONTROLLERD_SESSION_MAX_AGE` | `604800` | session lifetime in seconds |

`data/` (git-ignored) holds users, the session key, build records, the last
snapshot and job logs. It must be the same path on the host and in the
container (`/opt/controllerd/data`).

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

The tests build throwaway git repos and use a fake Docker client; they never
touch `/opt` checkouts or the running stack.
