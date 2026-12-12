# Getting started

This guide installs controllerd next to an existing Docker Compose stack,
signs in to the console and runs the first check. It takes about 15 minutes.

The paths below are controllerd's defaults: the stack's compose files in
`/opt/docker`, the source checkouts in `/opt/<repo>` and controllerd itself in
`/opt/controllerd`. [Another layout](#a-different-layout) works too, but the
defaults need no extra settings.

## What you need

- **A Linux host running Docker Engine with the Compose plugin**, v2.28 or
  newer. The console brings its own Compose in its image, but the host's runs
  `docker compose up` for it (`compose.yaml` uses `env_file`'s `required:`
  key, v2.24+), and the host CLI uses the host's Compose for everything
  (`docker compose config --environment`, v2.28+). Run
  `docker compose version` to check.
- **A Compose stack whose source-built services are git checkouts.** A
  service is managed when it's running, its `build.context` sits inside a git
  checkout under `/opt`, and that checkout's `origin` has a `main` or
  `master` branch. Services that run a registry image (`image:` with no
  `build:`) are checked for new images instead.
- **An SSH key for root that can fetch every managed repo**, at
  `/root/.ssh` on the host (the container mounts it read-only). The console
  won't accept an unknown host key, so `github.com` (and any other git host)
  must already be in `/root/.ssh/known_hosts`. `https://github.com/...`
  remotes are fetched over HTTPS (public repos only, no credentials in the
  container) unless you set `CONTROLLERD_GITHUB_SSH_REWRITE=1` in `.env`, which
  fetches them over SSH with that key. See [step 5](#5-check-git-access).
- **Checkouts owned by root** (the user the console runs as), or listed in
  `CONTROLLERD_GIT_SAFE_DIRECTORIES`: git refuses a checkout another user owns
  ([Git trust and transport](configuration.md#git-trust-and-transport)).
- **A reverse proxy container on the same Docker network** for TLS and access
  control: HAProxy, nginx, Caddy, Traefik. The console publishes no port.
- **On the host, optionally, `python3` 3.11 or newer and `git` 2.37 or
  newer**, for the host CLI (`bin/controllerd`). It needs no packages, and
  refuses to run git commands with an older git
  ([Git trust and transport](configuration.md#git-trust-and-transport)).
- Optional: a Discord channel webhook for notices, a GitHub token for image
  changelogs, an AI provider for [summaries](ai-summaries.md).

> [!WARNING]
> The console can drive the host's Docker daemon (it mounts
> `/var/run/docker.sock`), which amounts to root on the host. Keep it on
> your LAN or VPN, behind the proxy's access rules, and never publish its
> port to the internet. Sign-in alone isn't meant to carry that risk.

## 1. Clone controllerd

```bash
git clone git@github.com:zarmstrong/controllerd.git /opt/controllerd
cd /opt/controllerd
```

The console then lists controllerd as a managed repo of its own, so it can
update itself (see [Updating controllerd](#updating-controllerd)).

## 2. Create the data directory and `.env`

```bash
install -d -m 700 /opt/controllerd/data
cp .env.example .env && chmod 600 .env
```

controllerd never creates its data directory itself: a missing mount must not
start over with no users, records or session key. It must be owned by root
(the user the container runs as) and not writable by anyone else
([Data directory checks](data-directory.md)).

Edit `.env`. These are the settings a new install needs; every other one has a
working default ([Configuration](configuration.md) lists them all):

```bash
# The URL you will open the console at (a root URL, no path).
CONTROLLERD_PUBLIC_URL=https://controllerd.example.lan

# Which Compose project and files controllerd acts on. Isolated mode (the
# default) refuses to pull, build or recreate anything until FILES is set.
CONTROLLERD_COMPOSE_PROJECT=mystack
CONTROLLERD_COMPOSE_FILES='["/opt/docker/docker-compose.yml"]'

# The proxy whose X-Real-IP header names the client (step 7).
CONTROLLERD_TRUSTED_PROXIES='["compose:mystack/proxy@mystack_default"]'

# Optional: Discord notices, and a GitHub token (no scopes) for changelogs.
CONTROLLERD_DISCORD_WEBHOOK_URL=
CONTROLLERD_GITHUB_TOKEN=

# The console's time zone (compose.yaml defaults to America/Denver).
TZ=Etc/UTC
```

- **`CONTROLLERD_PUBLIC_URL`** is also the host name the console answers and
  the origin it accepts actions from. If you reach it by more than one name,
  list them in `CONTROLLERD_ALLOWED_HOSTS` and `CONTROLLERD_ALLOWED_ORIGINS`.
  `.env.example` (and `compose.yaml`'s fallback) holds the original
  deployment's URL, so set your own.
- **`CONTROLLERD_COMPOSE_PROJECT`** is the project name `docker compose ls`
  shows for your stack. **`CONTROLLERD_COMPOSE_FILES`** lists its top-level
  compose files, absolute and in order (the ones you'd pass with `-f`;
  included files come along on their own).
- Upgrading an install that relies on Compose finding its own files or
  reading controllerd's environment? Set `CONTROLLERD_COMPOSE_ENV_MODE=inherit`
  instead ([Compose target and environment](compose-target.md)).
- Serving the console over plain `http://` (a lab, no TLS)? Add
  `CONTROLLERD_COOKIE_SECURE=0`, or browsers drop the session cookie and
  sign-in fails.

Every setting is checked when a command starts. A bad value stops it with
`controllerd: configuration error: ...` naming the setting.

## 3. Add controllerd to the stack

controllerd runs as a service of your stack. Include its compose file from
the stack's main compose file (`/opt/docker/docker-compose.yml`):

```yaml
include:
  - /opt/controllerd/compose.yaml

services:
  # ... your services
```

The service is called `controllerd`. It joins the project's `default`
network, mounts the Docker socket, `/opt` at the same path (build contexts
and checkouts are absolute paths, and git pulls happen in place) and
`/root/.ssh` read-only. Compose reads `/opt/controllerd/.env` both into the
container and for the `${...}` values in `compose.yaml`.

Build and start it:

```bash
/opt/controllerd/build.sh     # cd /opt/docker && docker compose up -d --build controllerd
```

`build.sh` runs a plain `docker compose` in `/opt/docker`, so it finds your
stack only when that's how you start it (Compose's default project name and
files there). If you start the stack with `-p` or `-f` options, run the same
command with them instead, for example
`cd /opt/docker && docker compose -p mystack -f docker-compose.yml -f extra.yml up -d --build controllerd`,
and do the same wherever this guide says `build.sh`. Started in another
project, the console joins the wrong network and your proxy can't reach it.

Wait for the health check, then confirm the console is ready:

```bash
docker ps --filter name=controllerd --format '{{.Names}}: {{.Status}}'   # ... (healthy)
docker logs controllerd 2>&1 | tail -5
```

`unhealthy` means the console started in a *cold outage*: it couldn't verify
its data directory and answers 503 until it can. The log says why
([Troubleshooting](troubleshooting.md#the-console-answers-503-and-docker-shows-it-unhealthy)).

## 4. Adopt the Compose target

controllerd only acts on a Compose setup you've approved: which Docker daemon,
project, compose files, includes and env files. Until you do, checks are
blocked and every action refuses. Review what it found, then approve exactly
that:

```bash
docker exec -it controllerd controllerd adopt --show
docker exec -it controllerd controllerd adopt --confirm <digest>   # the line --show printed
```

Check the project, compose directory and files in the `--show` output. If
they're wrong, fix `CONTROLLERD_COMPOSE_PROJECT` / `CONTROLLERD_COMPOSE_FILES`
in `.env`, rebuild, and show again. Adopt again whenever you change *which*
files the stack uses (a new override or include, another project); editing
what's inside them needs nothing. [Target binding](target-binding.md) has the
details.

An install upgraded from 0.6 or older with `CONTROLLERD_COMPOSE_ENV_MODE=inherit`
and no `CONTROLLERD_COMPOSE_FILES` is adopted by its first check, on its own.

## 5. Check git access

The container fetches as root with root's SSH key, in batch mode with strict
host key checking. Add each git host's key once, on the host, and check it
against the host's published fingerprints
([GitHub's](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)):

```bash
ssh-keyscan github.com >> /root/.ssh/known_hosts
ssh-keygen -lf /root/.ssh/known_hosts          # compare the fingerprints
docker exec controllerd ssh -T git@github.com  # "Hi <user>! You've successfully authenticated ..."
```

A repo whose fetch fails shows as **Error** in the console with git's message
(`Host key verification failed`, `Permission denied (publickey)`).

If some checkouts use `https://github.com/...` remotes for private repos, add
`CONTROLLERD_GITHUB_SSH_REWRITE=1` to `.env` so the console fetches them over
SSH. A remote URL with a password in it is refused
([Troubleshooting](troubleshooting.md#a-remote-url-has-credentials-in-it)).

## 6. Create a console user

```bash
docker exec -it controllerd controllerd set-password --username alice
```

It asks for the password twice. Run it again to change a password, which
also signs that user out everywhere. There are no roles: every user can run
every action.

To add authenticator codes to that user's sign-in, run
`docker exec -it controllerd controllerd totp enable --username alice` (it
prints a key for your app and asks for a code), or use Settings → Two-factor
sign-in later ([Two-factor sign-in](two-factor.md#two-factor-sign-in)).

## 7. Route the proxy to the console

Point a host name at `controllerd:8080` on the stack's network. Whatever the
proxy, it must:

- **set `X-Real-IP` to the client's address, replacing any value the client
  sent**: the sign-in limits count attempts per client;
- **pass the `Host` header on unchanged**: the console only answers its own
  names;
- **not buffer responses**: job logs stream live (server-sent events, with a
  heartbeat every 15 seconds);
- **restrict access to your LAN/VPN**;
- optionally health-check `GET /healthz` (always `200` while the process
  runs).

Then list the proxy in `CONTROLLERD_TRUSTED_PROXIES` in `.env`, so its
`X-Real-IP` is believed. The `compose:<project>/<service>@<network>` form
follows the proxy container when it's recreated with a new address; the
network is the name `docker network ls` shows (usually `<project>_default`).
Until it's set, every sign-in counts against the proxy's own address, and five
failed attempts by anyone lock everyone out for 15 minutes.

**HAProxy** (the original deployment):

```haproxy
# Docker's embedded DNS, so a recreated console's new address is picked up.
resolvers docker
    nameserver dns 127.0.0.11:53
    hold valid 10s

frontend https
    # ...
    http-request set-header X-Real-IP %[src]
    acl host_controllerd hdr(host),host_only -i controllerd.example.lan
    http-request deny deny_status 403 if host_controllerd !{ src 192.168.0.0/16 10.0.0.0/8 }
    use_backend controllerd if host_controllerd

backend controllerd
    option httpchk GET /healthz
    http-check expect status 200
    server controllerd controllerd:8080 check inter 10s resolvers docker init-addr last,libc,none
```

**nginx** (in a container on the same network):

```nginx
server {
    listen 443 ssl;
    server_name controllerd.example.lan;
    ssl_certificate     /etc/nginx/certs/controllerd.crt;
    ssl_certificate_key /etc/nginx/certs/controllerd.key;
    allow 192.168.0.0/16;
    deny all;

    # Docker's embedded DNS, asked on every request (a variable in
    # proxy_pass): a recreated console gets a new address, which a
    # hostname resolved once at startup would miss.
    resolver 127.0.0.11 valid=10s;
    set $controllerd http://controllerd:8080;

    location / {
        proxy_pass $controllerd;
        proxy_set_header Host $http_host;     # with the port, if the URL has one
        proxy_set_header X-Real-IP $remote_addr;
        proxy_buffering off;          # live job logs
        proxy_read_timeout 1h;
    }
}
```

**Caddy** (`tls internal` issues a certificate from Caddy's own CA, which
your browsers must trust; for a public domain name, drop it and Caddy gets one
from Let's Encrypt):

```caddy
controllerd.example.lan {
    tls internal
    @outside not remote_ip 192.168.0.0/16
    respond @outside 403
    reverse_proxy controllerd:8080 {
        header_up X-Real-IP {remote_host}
        flush_interval -1
    }
}
```

A proxy on the host itself, reaching a published port, isn't supported: the
console then sees Docker's gateway address instead of the proxy's, and
trusting that would let anything on the host claim any client address. Run the
proxy as a container on the stack's network. [Console security](security.md)
has the details.

After editing `.env`, recreate the console so it reads the new values:
`/opt/controllerd/build.sh`.

## 8. Sign in and run the first check

Open the public URL and sign in.

![The sign-in page](images/login.png)

The dashboard is empty until the first check. Click **Check for updates**: it
fetches every managed repo and asks the registries about every image, and
changes nothing. The first one takes a minute or so on a large stack.

![The dashboard after a check](images/dashboard.png)

Anything listed under **Not managed** at the bottom of the source list was
skipped, with the reason (a build context outside `/opt`, not a git
checkout). [Using the console](console.md) walks through the rest of the
page.

From then on a check runs every hour (`CONTROLLERD_CHECK_INTERVAL`). It never
builds anything by itself: it posts to Discord when something new needs
attention, and you decide in the console.

## 9. Optional: the host CLI

Every console action is also a command. On the host it runs on the system
`python3` with no packages, reading the same `/opt/controllerd/.env`:

```bash
/opt/controllerd/bin/controllerd status
/opt/controllerd/bin/controllerd update --dry-run
```

Inside the container the same commands are
`docker exec -it controllerd controllerd ...`. The CLI and the console share
one lock, so only one of them touches git or Compose at a time. See
[CLI](cli.md).

## Updating controllerd

controllerd shows up as one of its own managed repos. **Pull & build** on its
row fast-forwards `/opt/controllerd` and hands the rebuild to a short-lived
helper container started from the console's image, so the build survives the
console's own restart. The helper's log is in
`/opt/controllerd/data/logs/self-update-*.log`. This needs the standard
`/opt` layout ([A different layout](#a-different-layout)).

By hand:

```bash
cd /opt/controllerd && git pull --ff-only && ./build.sh
```

Read the release notes first (the version chip in the console's top bar
links to them): breaking changes are listed at the top, and
[Upgrading](upgrading.md) collects them in one place.

## A different layout

The defaults assume `/opt`. If your stack lives elsewhere, keep one rule:
**every path must be the same inside the container as on the host**, since
Compose runs inside the console but resolves build contexts, env files and
bind mounts on the host.

- `CONTROLLERD_COMPOSE_DIR` (default `/opt/docker`): the directory compose
  commands run in. `build.sh` also `cd`s to `/opt/docker`: edit it to match.
- `CONTROLLERD_REPO_ROOT` (default `/opt`): only checkouts below it are
  managed.
- `CONTROLLERD_DATA_DIR` (the image sets `/opt/controllerd/data`): the data
  directory, which must be on a bind or volume mount.
- In `compose.yaml`, change the `/opt:/opt` volume to mount the directory
  holding all of these at the same path.

Set the first three in `.env` and rebuild.

> [!IMPORTANT]
> **Self-updates need `/opt`.** The helper container that rebuilds the
> console mounts `/opt`, the Docker socket and `/root/.ssh`, whatever the
> settings say. If controllerd's checkout, its data directory or the compose
> directory lives outside `/opt`, **Pull & build** on controllerd's own row
> starts the helper but it can't reach those paths, and the console isn't
> rebuilt (the helper's log can't even be written). Update controllerd by hand
> in that layout: `git pull --ff-only` in its checkout, then
> `docker compose up -d --build controllerd` in the compose directory. The
> other repos update from the console as usual.

## Next steps

- [Using the console](console.md): what each state and button means.
- [How it works](how-it-works.md): when a service counts as needing a
  rebuild, and the safety rules behind every action.
- [AI summaries](ai-summaries.md): short summaries of long changelogs.
- [Troubleshooting](troubleshooting.md).
