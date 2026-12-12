# Console security

The console can rebuild and restart any service on the host, so it sits
behind several layers: your reverse proxy's access rules (LAN/VPN only),
sign-in with per-client and per-user limits, and checks on every request
before it reaches a page.

## Sign-in and sessions

The container publishes no port: a reverse proxy on the stack's network
routes the console's host name to `controllerd:8080` and allows LAN/VPN
clients only ([Getting started](getting-started.md#7-route-the-proxy-to-the-console)
has HAProxy, nginx and Caddy examples).

- Sign-in uses a scrypt password hash, a signed `Secure`/`SameSite=Strict`
  session cookie, CSRF tokens on every action, and a lockout after 5
  attempts per client (an IPv4 address or an IPv6 /64) or 10 per username
  in 15 minutes (see [Sign-in limits](#sign-in-limits)); behind a proxy, the client address
  comes from it only when it is listed in `CONTROLLERD_TRUSTED_PROXIES`
  (see [Proxy trust and client addresses](#proxy-trust-and-client-addresses)). Changing a password signs out
  that user's sessions. Sessions are also recorded on the server, so they
  can be ended from anywhere (see [Sessions](#sessions)).
- Two-factor sign-in (authenticator app codes, with one-time recovery
  codes) can be turned on per user, and required for everyone with
  `CONTROLLERD_REQUIRE_TOTP` ([Two-factor sign-in](two-factor.md#two-factor-sign-in)). Sign-ins,
  lockouts and two-factor changes can be posted to Discord
  ([Sign-in alerts](two-factor.md#sign-in-alerts)), and who did what is kept
  in an audit log ([Audit log](two-factor.md#audit-log)).
- Create or change a user:
  `docker exec -it controllerd controllerd set-password --username alice`
  (or `bin/controllerd set-password` on the host).

## Sessions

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

## Browser boundaries

Before a request reaches the session or any page, the console checks:

- **Host.** Every request needs exactly one well-formed `Host` header (a
  missing, repeated or malformed one gets `400` in both modes), and in
  `enforce` mode it must be one of `CONTROLLERD_ALLOWED_HOSTS` (`400 Unknown host` otherwise). An entry without a port matches only a `Host` without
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
  `Retry-After`) from one in a cold outage (see [Data directory checks](data-directory.md)); fixed bodies, no details, no sign-in, and no
  Docker call or file access per request (see [Data directory checks](data-directory.md)).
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

## Sign-in limits

Each sign-in counts against two keys, in a sliding 15-minute window:

- **the client**: 5 attempts. An IPv4 client is keyed by its address (an
  IPv4-mapped IPv6 address such as `::ffff:198.51.100.7` counts as that
  IPv4 address); an IPv6 client by its /64 network, since one subscriber
  usually holds a whole /64 (`CONTROLLERD_LOGIN_IPV6_PREFIX`, 32-128,
  default 64; 128 keys each address on its own). The address is the
  connection's, or a trusted proxy's `X-Real-IP` ([next section](#proxy-trust-and-client-addresses)).
- **the username**, lowercased: 10 attempts (signing in itself stays
  case-sensitive). A username longer than 64 characters is never counted
  and never signs in.

Order of a `POST /login`: the proxy decision (`503`/`400`, before anything
below), then a client that is already locked out gets `429` before its
form is read, then the form (bounded, see [Browser boundaries](#browser-boundaries)), the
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

A deployment with IPv4 clients behind a trusted proxy needs no new setting.

## Proxy trust and client addresses

The sign-in limits (5 attempts per client, 10 per username, in 15 minutes;
see [Sign-in limits](#sign-in-limits)) key on the client's address. The console reads it from the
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

The original deployment (HAProxy as `haproxy_server` in `zachs_stack`, sharing
`zachs_stack_default` with the console, its address dynamic):

```bash
CONTROLLERD_TRUSTED_PROXIES='["compose:zachs_stack/haproxy_server@zachs_stack_default"]'
```

**A Compose selector is resolved again for every sign-in**, with read-only
Docker queries (`docker ps`, then one `docker inspect` of the candidates and
the console's own container, in the Compose policy's environment and
directory; see [Compose target and environment](compose-target.md)): the console verifies its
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
  for Cloudflare traffic `http-request set-header X-Real-IP %[req.hdr(CF-Connecting-IP)] if { req.hdr(CF-Connecting-IP) -m found }`
  (only on a frontend that really is behind Cloudflare). nginx:
  `proxy_set_header X-Real-IP $remote_addr;`.
- **Pass the external `Host` on unchanged** (the console checks it; see
  [Browser boundaries](#browser-boundaries)).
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

## Running the console on a public address

The console can run real actions on the host (pull, build, recreate
services), so a password alone is thin protection on an address anyone can
reach. Prefer to keep it on a LAN or VPN. If it must be public, also put it
behind a VPN or a single sign-on proxy that checks who the user is before
any request reaches the console (for example oauth2-proxy, Authelia or
Cloudflare Access), and turn on two-factor sign-in for every user.

The settings that matter on a public address:

- `CONTROLLERD_REQUIRE_TOTP=1`, after `controllerd totp enable` for each
  user ([Two-factor sign-in](two-factor.md#two-factor-sign-in)), so that a password alone never signs
  anyone in. Turning it on doesn't end sessions that already exist: run
  `controllerd sign-out --all` afterwards to make everyone sign in with a
  code.
- A Discord webhook (`CONTROLLERD_DISCORD_WEBHOOK_URL`), so sign-ins and
  lockouts are posted as they happen ([Sign-in alerts](two-factor.md#sign-in-alerts)), and
  `controllerd audit` (or Settings → Recent activity) to see who did what.
- `CONTROLLERD_PUBLIC_URL` with `https://`, and `CONTROLLERD_COOKIE_SECURE=1`
  (the default), so the session cookie is only sent over HTTPS.
- `CONTROLLERD_HOST_CHECK_MODE=enforce` (the default), with
  `CONTROLLERD_ALLOWED_HOSTS` and `CONTROLLERD_ALLOWED_ORIGINS` listing only
  the names you use (see [Browser boundaries](#browser-boundaries)).
- `CONTROLLERD_TRUSTED_PROXIES` naming your proxy, so the sign-in limits
  count real clients rather than the proxy (see
  [Proxy trust and client addresses](#proxy-trust-and-client-addresses)).
- `CONTROLLERD_SESSION_IDLE_TIMEOUT` and `CONTROLLERD_SESSION_MAX_AGE`,
  shorter than their defaults if you like (see [Sessions](#sessions)), and Settings →
  Sessions or `controllerd sign-out` to end sessions you don't recognize.
- `CONTROLLERD_HSTS_MAX_AGE` (a year by default with an `https` public URL),
  so browsers stop trying plain HTTP for that name.
