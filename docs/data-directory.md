# Data directory checks

`data/` (git-ignored) holds users, the session key, build records, the last
snapshot, AI summaries, Settings-page values, job logs and the adopted
target (`target-binding.json`, `instance.json`). It must be the same path on the host and in the
container (`/opt/controllerd/data`).

## The checks

Every entry point checks the data directory before it writes anything:
every CLI command (the self-update helper's `controllerd build` included)
and `serve`. `--help` and `--version` need nothing.

- **It must exist.** controllerd never creates it or its parents (a missing
  mount must not start over with empty users, records and key): create it
  once with `install -d -m 700 /opt/controllerd/data`.
- **It must be the running user's and private.** Owned by the effective
  user controllerd runs as, not group- or world-writable (refused: `chmod 700` it). A looser but safe mode (`0755`) is tightened to `0700` once every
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
  (a [cold outage](#cold-outage), below; its first retry waits 30 s, since the read-only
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

## What a refusal means


| Where | Refusal | Meaning |
|---|---|---|
| CLI | exit `75`, `could not verify the data directory's mount: <reason>; try again when Docker answers` | In a container, Docker didn't answer or the container's identity couldn't be verified. Nothing was written. Try again. |
| CLI | exit `2`, a named reason | The directory is missing, unsafe, on the wrong kind of mount, or an entry in it is (the message says which and how to fix it). Nothing was written. |
| `serve` | `/healthz` 200, `/readyz` 503, every other request `503` with `Retry-After` | Any of the above at startup (a cold outage). |

## Normal start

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

## Cold outage

**Cold outage.** When the first check fails (Docker not answering, the
identity unverified, the wrong mount, a failing filesystem check or a
damaged `session.key`), takes too long, or the writes after it fail,
`serve` starts without its console: it answers `GET /healthz` with `200 ok`
(so a reverse proxy keeps routing to it), `GET /readyz` with `503 not ready`, and every other request with `503` and `Retry-After: 5`, before any
session cookie is read. It writes nothing to the data directory, creates no
session key, reads no users, starts no scheduler, takes no run lock and
runs no git or Compose. It logs why to stderr (the first time, when the
reason changes, and every 5 minutes otherwise) and re-runs the read-only
check in the background, one at a time, every 2 s at first and backing off
to every 30 s.

## Recovery restarts the console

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

## Readiness vs health

**Readiness vs health.** `/healthz` is a constant `200` (liveness: the
reverse proxy's health check uses it and must keep routing). `/readyz` says whether the
console can serve: the image's `HEALTHCHECK` uses it, so `docker ps` shows a
console stuck in a cold outage as `unhealthy`.
