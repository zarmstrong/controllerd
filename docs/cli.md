# CLI

`controllerd` has a command for everything the console does. On the host,
`/opt/controllerd/bin/controllerd` runs it on the system `python3` (3.11 or
newer) with only the standard library, reading `/opt/controllerd/.env`.
Inside the container it's `docker exec -it controllerd controllerd ...`.
`serve` (the console) is the only command that needs the Python packages in
`requirements.txt`, which the image has.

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
/opt/controllerd/bin/controllerd set-password --username alice  # create a user or change a password
/opt/controllerd/bin/controllerd sign-out --username alice      # end alice's console sessions (or --all)
/opt/controllerd/bin/controllerd unlock --username alice        # clear sign-in limits (or --client ADDRESS, --all)
/opt/controllerd/bin/controllerd adopt --show       # the Compose target, its binding, a digest
/opt/controllerd/bin/controllerd adopt --confirm <digest>  # adopt exactly what --show printed
/opt/controllerd/bin/controllerd totp enable --username alice  # set up two-factor sign-in (asks for a code)
/opt/controllerd/bin/controllerd totp status                   # who has two-factor sign-in (no secrets)
/opt/controllerd/bin/controllerd audit --limit 20              # the audit log, newest first (--user NAME, --json)
```

`sign-out` deletes the server-side session records ([Sessions](security.md#sessions)) of one
user, or of everyone with `--all`, and prints how many it deleted; those
browsers have to sign in again at their next request. `unlock` clears the
sign-in limits ([Sign-in limits](security.md#sign-in-limits)) of one username (any case), one
client (an IP address; an IPv6 address clears its
`CONTROLLERD_LOGIN_IPV6_PREFIX` network, the way the limits count it), or
all of them with `--all`. It records the request in `login_limits.json`: a
running console applies it within about 5 seconds, a stopped one when it
next starts. Neither command needs the console to be running.

Every check and action (`status`, `check`, `update`, `build`, `switch`,
`pull`) first compares the Compose target with the one adopted for the data
directory, under the run lock: unadopted or different, checks are blocked
(they read no repo and save nothing; `status` and `check` exit 1 with the
reason and `controllerd adopt --show`) and actions refuse
([Target binding](target-binding.md)).

`totp` manages two-factor sign-in ([Two-factor sign-in](two-factor.md#two-factor-sign-in)) and `audit`
shows the audit log ([Audit log](two-factor.md#audit-log)); neither needs the console to be
running either.

`status` lists registry images below the repos; `pull` takes an image
reference as written in the compose file, or a service name.

Repos can be named by path, by path under `/opt`, or by directory name.
Inside the container the same commands are available as
`docker exec -it controllerd controllerd ...`.

## Commands

| Command | What it does |
|---|---|
| `status [--no-fetch] [--json]` | Fetch every repo, check every image, and print the table. `--no-fetch` uses the refs already fetched. |
| `update [--dry-run] [--no-prompt]` | Pull and build every repo on main/master that has updates or stale images, then offer to switch the repos on other branches (`--no-prompt` never asks). `--dry-run` fetches and reports, changing nothing. |
| `build <repo> [--services a,b] [--require-clean]` | Rebuild a repo's running services from its checkout as it is (uncommitted changes included, unless `--require-clean`). |
| `switch <repo> [--yes]` | Check out main/master, fast-forward it and build. Asks first in a terminal, unless `--yes`. |
| `pull <image or service> [--yes] [--changelog]` | Pull a registry image and recreate the services that run it, after showing its changelog and asking (in a terminal, unless `--yes`). `--changelog` only prints the changelog from the last check. The console's own image is never pulled this way. |
| `check [--notify]` | Fetch, check and save a snapshot for the console; `--notify` posts to Discord as the scheduled check does. |
| `adopt --show` / `adopt --confirm DIGEST` | Review the Compose target controllerd would act on, then approve exactly that ([Target binding](target-binding.md)). `--undo` with either puts back the previous binding. `--show` writes nothing. |
| `sign-out --username NAME` / `--all` | End a user's (or everyone's) console sessions. |
| `unlock --username NAME` / `--client ADDRESS` / `--all` | Clear sign-in limits; a running console applies it within about 5 seconds. Exits 1 when 100 different requests are already waiting. |
| `totp enable` / `disable` / `recovery-codes --username NAME`, `totp status` | Two-factor sign-in from the host ([Two-factor sign-in](two-factor.md#two-factor-sign-in)). |
| `audit [--limit N] [--user NAME] [--json]` | The audit log, newest first ([Audit log](two-factor.md#audit-log)). |
| `set-password [--username NAME]` | Create a console user or change its password (asked twice, never on the command line). |
| `serve [--host H] [--port P]` | Run the console (the image runs `serve --host 0.0.0.0 --port 8080`). |
| `--version` | Print the version. |

**Confirmations need a terminal.** `switch` and `pull` ask before acting only
when standard input is a terminal; run from cron, a pipe or `ssh host cmd`
they act at once, as with `--yes`. `update` builds what's on main/master
either way, but only offers to switch the other repos in a terminal.

Every command that touches git or Compose takes `--wait-lock SECONDS`: by
default it fails at once if another run (the console, a scheduled check,
another CLI) holds the lock; with it, it waits that long first.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Done |
| `1` | The action failed or was refused, or a check was blocked because the Compose target isn't adopted or doesn't match (the message says why) |
| `2` | A configuration error (`controllerd: configuration error: ...`), a bad argument, or the data directory failed its checks |
| `75` | Try again later: another run holds the lock (pass `--wait-lock`), or, in a container, Docker didn't answer while the data directory's mount was being verified (nothing was written) |
| `130` | Interrupted (Ctrl-C) |

## Scheduling checks from cron

The console already checks every `CONTROLLERD_CHECK_INTERVAL` seconds. To
check from the host's cron instead (console stopped, or
`CONTROLLERD_CHECK_INTERVAL=0`):

```cron
17 * * * * /opt/controllerd/bin/controllerd check --notify --wait-lock 600
```
