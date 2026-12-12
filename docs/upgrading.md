# Upgrading

Upgrade by pulling and rebuilding (**Pull & build** on controllerd's own row in
the console, or `git pull --ff-only && ./build.sh` in `/opt/controllerd`).
Read the release notes for every version you skip: the version chip in the
console's top bar links to them, and `CHANGELOG.md` lists them all.

controllerd is below 1.0, so a minor release (0.5 → 0.6) can carry breaking
changes. They're listed here with what to do before upgrading.

## 0.10.0: git trust and transport

The image's git config no longer trusts every checkout (`safe.directory = *`)
or fetches `https://github.com/` remotes over SSH; controllerd sets what git
may do itself ([Git trust and transport](configuration.md#git-trust-and-transport)).
Before upgrading:

- If any checkout has an `https://github.com/` remote that the console
  fetched over SSH (private repos, root's SSH key), add
  `CONTROLLERD_GITHUB_SSH_REWRITE=1` to `/opt/controllerd/.env` (the
  console's `env_file`). The host CLI reads it only from its shell
  environment, so it keeps the host's own transport.
- If any checkout is owned by another user than the one controllerd runs as
  (root in the console), list its exact path in
  `CONTROLLERD_GIT_SAFE_DIRECTORIES` (or change its owner). Otherwise git
  refuses it and the console reports it as owned by another user.
- A remote URL with a password in it is refused from now on: move the
  credential to a credential helper
  ([Troubleshooting](troubleshooting.md#a-remote-url-has-credentials-in-it)).
  `git -C <checkout> remote -v` shows each URL.

## 0.8.0: server-side sessions

Sessions are now recorded on the server (`sessions.json`), so cookies from
before have no session id: everyone signs in once after the upgrade. A
session also ends after 12 hours without a page load or action
(`CONTROLLERD_SESSION_IDLE_TIMEOUT`). Sign-in counts are saved
(`login_limits.json`), so a restart no longer clears them: use
`controllerd unlock`. With an `https` public URL every response now carries
`Strict-Transport-Security` for a year (`CONTROLLERD_HSTS_MAX_AGE=0` turns it
off). After a rollback, sessions you signed out work again until their
cookies expire; change the password to be sure
([Sessions](security.md#sessions)).

0.8.0 also adds optional two-factor sign-in, Discord sign-in alerts and an
audit log; nothing changes until you turn them on
([Two-factor sign-in and audit log](two-factor.md)).

## 0.7.0: adopt the Compose target

Checks and actions now compare the Compose setup they'd act on (daemon,
project, compose directory, environment mode, files, includes and env files)
with the one adopted for the data directory. An install with build records or
a snapshot, `CONTROLLERD_COMPOSE_ENV_MODE=inherit` and no
`CONTROLLERD_COMPOSE_FILES` is adopted automatically by its first check.
Any other (isolated mode, explicit files, a fresh data directory) needs it
once, after the upgrade:

```bash
docker exec -it controllerd controllerd adopt --show
docker exec -it controllerd controllerd adopt --confirm <digest>
```

Until then checks are blocked and actions refuse.
[Target binding](target-binding.md).

## 0.6.0: data directory checks

controllerd no longer creates a missing data directory. Create it once:

```bash
install -d -m 700 /opt/controllerd/data
```

In a container, a data directory that isn't on a bind or volume mount, or that
can't be checked because Docker doesn't answer, makes CLI commands exit 2 or 75
and keeps the console answering 503 until it can be checked. A `session.key`
that's empty or shorter than 32 characters is refused instead of used (delete
it to make a new one). [Data directory checks](data-directory.md).

## 0.5.0: trusted proxies and sign-in limits

The console used to take `X-Real-IP`
from any connection, so anyone who could reach it directly could pick the
address their sign-in attempts counted against. Now it is read only from
`CONTROLLERD_TRUSTED_PROXIES`, which defaults to `[]`. Until it is set,
every sign-in through the proxy counts against the proxy's own address:
all users share one bucket, and five failed attempts by anyone lock everyone
out for 15 minutes. **Set it before deploying** (for a proxy service `proxy` in project `mystack`:
`CONTROLLERD_TRUSTED_PROXIES='["compose:mystack/proxy@mystack_default"]'`),
and make sure the proxy replaces `X-Real-IP` rather than appending to it
(see [Proxy trust and client addresses](security.md#proxy-trust-and-client-addresses)).

IPv6 clients in the same /64 now share one sign-in limit
(`CONTROLLERD_LOGIN_IPV6_PREFIX` changes it), and sign-ins beyond the password
hashing capacity (2 running, 8 waiting, one pending per client) get `429` with
`Retry-After` instead of waiting. [Sign-in limits](security.md#sign-in-limits).

## 0.4.0: isolated Compose environment

The default `CONTROLLERD_COMPOSE_ENV_MODE=isolated` refuses to pull, build or
recreate until `CONTROLLERD_COMPOSE_FILES` is set. Either set it (and
`CONTROLLERD_COMPOSE_PROJECT`) to your stack's, or keep the old behaviour with
`CONTROLLERD_COMPOSE_ENV_MODE=inherit`. Every `docker compose up` controllerd
runs now passes `--remove-orphans=false`.
[Compose target and environment](compose-target.md#upgrading-from-03-or-older).

## 0.3.0: strict settings and host checks

A setting with a bad value (an unrecognised boolean such as
`CONTROLLERD_COOKIE_SECURE=Y`, a malformed number) now stops every command
instead of being read as false. In `enforce` mode (the default), requests
whose `Host` isn't the public URL's host or listed in
`CONTROLLERD_ALLOWED_HOSTS` get `400`. To find the names in use before
upgrading, set `CONTROLLERD_HOST_CHECK_MODE=report`, use the console from every
name you reach it by, add the names the log reports, then switch back to
`enforce`. [Browser boundaries](security.md#browser-boundaries).

## Rolling back

Check out the previous release's tag and rebuild:

```bash
cd /opt/controllerd && git switch --detach v0.7.0 && ./build.sh
```

The previous release reads what a newer one writes (the test suite pins the
data formats), with one exception noted in [AI summaries](ai-summaries.md): a
setting saved on the Settings page that the older image doesn't know pauses AI
summaries until the page is saved again. Switch back to `main` before the next
update: controllerd only updates a checkout that's on main.
