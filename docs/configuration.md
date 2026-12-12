# Configuration

controllerd reads its settings from the environment and from
`/opt/controllerd/.env` (git-ignored, `chmod 600`; start from
`.env.example`). The environment wins. In the container Compose loads `.env`
through `env_file`; on the host the CLI reads the same file, so
`bin/controllerd` needs nothing exported. Point `CONTROLLERD_ENV_FILE` at
another file to use that instead.

After changing `.env`, recreate the console (`./build.sh`). The
[AI summary settings](ai-summaries.md) can also be changed on the console's
Settings page, which overrides `.env` and needs no restart.

## Settings

| Variable | Default | |
|---|---|---|
| `CONTROLLERD_DISCORD_WEBHOOK_URL` | empty | Discord channel webhook; empty disables notices |
| `CONTROLLERD_SIGNIN_ALERTS` | on when `CONTROLLERD_DISCORD_WEBHOOK_URL` is set | post sign-ins, lockouts, recovery codes used and two-factor changes to that webhook (boolean). See [Sign-in alerts](two-factor.md#sign-in-alerts) |
| `CONTROLLERD_REQUIRE_TOTP` | `0` | refuse a sign-in by any user without two-factor sign-in, even with the right password. See [Two-factor sign-in](two-factor.md#two-factor-sign-in) |
| `CONTROLLERD_CHECK_INTERVAL` | `3600` | seconds between checks; `0` turns them off |
| `CONTROLLERD_SIGNAL_DEBOUNCE` | `10` | seconds a repo's first change signal waits before its targeted check, so a burst of pushes becomes one fetch; `0` = none. See [How checks are queued](how-it-works.md#how-checks-are-queued) |
| `CONTROLLERD_REF_WATCH_INTERVAL` | `900` | seconds between the ref watch's rounds: `git ls-remote` of each repo's tracked branch, and a targeted check of those that moved; `0` turns it off. See [The ref watch](how-it-works.md#the-ref-watch) |
| `CONTROLLERD_PUBLIC_URL` | empty (`compose.yaml` falls back to the original deployment's URL) | the console's external root URL: the link in notices, and the default allowed host and origin. Set it |
| `CONTROLLERD_FETCH_TIMEOUT` | `120` | per-repo `git fetch` timeout |
| `CONTROLLERD_SESSION_MAX_AGE` | `604800` | a session's absolute lifetime in seconds, counted from its sign-in (60 to 400 days); use doesn't extend it. See [Sessions](security.md#sessions) |
| `CONTROLLERD_SESSION_IDLE_TIMEOUT` | `43200` | seconds without a page load or action after which a session is signed out (300 to 400 days); longer than `CONTROLLERD_SESSION_MAX_AGE` is effectively that. See [Sessions](security.md#sessions) |
| `CONTROLLERD_CHECK_IMAGES` | `1` | also check services that run registry images |
| `CONTROLLERD_GITHUB_TOKEN` | empty | GitHub token for image changelogs (raises the 60/hour API limit) |
| `CONTROLLERD_AI_PROVIDER` | `openai` | `openai` (any OpenAI-compatible API) or `anthropic`; see [AI summaries](ai-summaries.md) |
| `CONTROLLERD_AI_BASE_URL` | empty | API base URL; empty = the provider's own (`https://api.openai.com/v1`, `https://api.anthropic.com/v1`) |
| `CONTROLLERD_AI_API_KEY` | empty | API key (optional for a local endpoint) |
| `CONTROLLERD_AI_MODEL` | empty | model name, e.g. `gpt-4o-mini`; empty turns AI summaries off |
| `CONTROLLERD_AI_AUTO_SUMMARIZE` | `0` | summarize at every check and show the summaries in Discord notices |
| `CONTROLLERD_AI_SUMMARIZE_REPOS` | `0` | also send source repos' commit messages to the model |
| `CONTROLLERD_AI_MAX_PER_CHECK` | `10` | new summaries per check |
| `CONTROLLERD_AI_MAX_ITEMS` | `10` | bullets per list in a summary (notable, breaking, security) |
| `CONTROLLERD_AI_MAX_RELEASE_CHARS` | `15000` | characters of one release's notes sent to the model |
| `CONTROLLERD_AI_MAX_INPUT` | `60000` | characters of changelog sent for one summary |
| `CONTROLLERD_ALLOWED_HOSTS` | the public URL's host | JSON array of `host[:port]` names the console answers, e.g. `'["controllerd.example", "controllerd.localhost:8080"]'` (single-quoted in `.env`): DNS names, IPv4 or `[IPv6]` literals, no scheme, path or wildcard; case and a trailing dot don't matter; `[]` refuses everything (`serve` won't start). See [Browser boundaries](security.md#browser-boundaries) |
| `CONTROLLERD_ALLOWED_ORIGINS` | the public URL's origin | JSON array of `http(s)://host[:port]` origins (no path) state-changing requests may come from; must include the public URL's origin when both are set |
| `CONTROLLERD_HOST_CHECK_MODE` | `enforce` | `enforce` refuses unlisted hosts and origins; `report` lets them through and logs them (for a rollout) |
| `CONTROLLERD_TRUSTED_PROXIES` | `[]` | JSON array of the proxies whose `X-Real-IP` names the client for the sign-in limits: IP addresses, CIDRs and `compose:<project>/<service>@<network>` selectors, e.g. `'["compose:mystack/proxy@mystack_default"]'`; `[]` trusts nobody. See [Proxy trust and client addresses](security.md#proxy-trust-and-client-addresses) |
| `CONTROLLERD_HSTS_MAX_AGE` | `31536000` for an `https` public URL, else `0` | when above `0`, every response (refusals, `/healthz` and the cold outage's answers too) carries `Strict-Transport-Security: max-age=N`, without `includeSubDomains` or `preload`; `0` sends none (0 to 63072000) |
| `CONTROLLERD_LOGIN_IPV6_PREFIX` | `64` | the network (`/32` to `/128`) an IPv6 client's sign-in attempts count against; `128` = each address on its own. See [Sign-in limits](security.md#sign-in-limits) |
| `CONTROLLERD_COOKIE_SECURE` | `1` | mark the session cookie `Secure`. A plain `http://` public URL needs `0` (browsers drop a `Secure` cookie over HTTP, so sign-in would fail); `serve` refuses `http://` with it on |
| `CONTROLLERD_IN_CONTAINER` | `0` | set by the image: never rebuild the console in place from inside its own container |
| `CONTROLLERD_COMPOSE_ENV_MODE` | `isolated` | the environment every `docker`/`docker compose` command gets: `isolated` (an allowlist) or `inherit` (controllerd's whole process environment, as before). See [Compose target and environment](compose-target.md) |
| `CONTROLLERD_COMPOSE_ENV_PASSTHROUGH` | `[]` | JSON array of environment variable names (`[A-Za-z_][A-Za-z0-9_]*`, no duplicates) also handed to compose in isolated mode, e.g. `'["APP_VERSION"]'`; values come from the process environment only. `LC_ALL`, `GIT_SSH_COMMAND` and `GIT_TERMINAL_PROMPT` are refused (the policy sets them), and so are names whose value differs between the console and its self-update helper: the container's own `HOSTNAME`, `TERM`, `PWD`, `OLDPWD`, `SHLVL`, `_`, `GPG_KEY`, the variables the helper's `sh -c` (dash) sets or resets before it runs controllerd (`IFS`, `OPTIND`, `PPID`, `PS1`, `PS2`, `PS4`, `LINENO`) or its script assigns (`log`), and `CONTROLLERD_DATA_DIR`, `CONTROLLERD_COMPOSE_DIR`, `CONTROLLERD_SELF_SERVICE`, `CONTROLLERD_REPO_ROOT`, `CONTROLLERD_IN_CONTAINER` (set for the helper), and `PATH` and `HOME` (allowlisted anyway, so naming them adds nothing; the self-update checks them, see [Compose target and environment](compose-target.md)). controllerd's own `CONTROLLERD_COMPOSE_ENV_MODE`, `_ENV_PASSTHROUGH`, `_PROJECT`, `_FILES` and the `CONTROLLERD_HELPER_COMPOSE_*` names the helper gets them under are refused too: they describe controllerd's selection, not the stack. So is every other `CONTROLLERD_*` name: that prefix belongs to controllerd's own settings |
| `CONTROLLERD_COMPOSE_PROJECT` | empty | `-p <project>` on every compose command (lowercase letters, digits, `-`, `_`, starting with a letter or digit); empty = compose's own choice |
| `CONTROLLERD_COMPOSE_FILES` | `[]` | JSON array of absolute compose file paths, in order: `-f <file>` each on every compose command, e.g. `'["/opt/docker/docker-compose.yml"]'`. No relative paths, `..`, control characters or duplicates; `[]`/empty = compose finds its files itself. **Required for actions in isolated mode**; optional in inherit mode, but recommended there too: it is the strongest check that the live stack is the one controllerd's Compose selects (see [Known limitations](compose-target.md#known-limitations)) |

`CONTROLLERD_PUBLIC_URL` must be a root URL (`https://controllerd.example`,
optionally with a port and a trailing `/`; no path, query or credentials).

## Git trust and transport

controllerd passes its own git settings to every git command it runs (the
console, `docker exec controllerd controllerd ...`, the host CLI and the
self-update helper alike), as process config added after any the
environment already carries, so an inherited `GIT_CONFIG_PARAMETERS` or
`git -c` can't undo them. An inherited `GIT_CONFIG_COUNT` or
`GIT_CONFIG_PARAMETERS` that git couldn't use (malformed, or a key git
refuses: no section, no variable name, a character git doesn't allow there)
would stop every git command, so it is dropped as a whole with a warning
naming the variable, never its values. The image's git config trusts and
rewrites nothing.

controllerd needs **git 2.37 or later** (the image has it; check the host's,
which the host CLI uses, with `git version`): `transfer.credentialsInUrl`,
below, is that version's, and an older git ignores it and connects with the
credentials. The version is read once per process, before the first git
command (`git version`, at most 10 seconds; cancelling the job or check
that started it stops it, and the next git command reads it again); with an
older git, or one whose version can't be read, every git command refuses with
`controllerd needs git 2.37 or later and this git is ...`.

| Variable | Default | |
|---|---|---|
| `CONTROLLERD_GIT_SAFE_DIRECTORIES` | `[]` | JSON array of checkouts git may use although another user than the one controllerd runs as owns them, e.g. `'["/opt/app", "/opt/tools/*"]'`. Each entry is a checkout's exact absolute path (its real path, symbolic links resolved; no `//`, `.`, `..` or trailing `/`), or such a path followed by `/*` for every checkout under it. `*`, `/`, `/*`, relative paths, empty entries, other wildcards, control characters and duplicates are refused. `[]` trusts nothing: git's own rule applies (the checkout must be owned by the user controllerd runs as). Trust from the system or global git config (`safe.directory`) doesn't count: controllerd resets it and lists only these. A `/*` entry needs git 2.46 or later (the image has it; the host's git may not): with an older git every git command refuses, naming the entry, instead of misreading it |
| `CONTROLLERD_GITHUB_SSH_REWRITE` | `0` | fetch `https://github.com/` remotes over SSH (`git@github.com:`), with the image's SSH key (boolean). **Read only from the process environment**, never from the `.env` file the CLI reads: the console gets it from its compose `env_file`, the CLI on the host only when you export it in the shell (otherwise the host's own transport and credentials apply). It is never inferred from `CONTROLLERD_IN_CONTAINER`. Another `url.<base>.insteadOf` rule for those URLs (in the repo's, global or system git config, or inherited process config) can take precedence (git uses the longest matching prefix, and of equal ones the first read): before each fetch or remote listing, controllerd asks git which URL it will use (`git ls-remote --get-url`, which contacts nothing) and refuses a remote whose URL doesn't become `git@github.com:...` ([Troubleshooting](troubleshooting.md#another-insteadof-rule-takes-precedence)) |

Always on: a remote URL with a password in it (`https://user:password@host/...`)
is refused by git before it connects (`transfer.credentialsInUrl=die`); use a
credential helper instead ([Troubleshooting](troubleshooting.md#a-remote-url-has-credentials-in-it)).
Whatever git prints, controllerd strips the user information of every URL
(`https://***@host/...`) and the values of its own secrets (the Discord
webhook URL, the GitHub token, the AI API key) before anything is saved,
logged, shown or sent (an AI summary request included, whatever it
summarizes); text an older version saved is cleaned when it is shown. A
secret's current value is always removed, however often it changed; its
recent earlier values are too. Every value is removed whatever its length,
and a new one is known before anything can use it (a Settings page save
registers it first). The cost of a very short value (a 3-character API key):
the same characters are masked in ordinary text too (`abc` in `abcdef` shows
as `<redacted>def`). The repository link on the dashboard comes
from the remote itself, so a masked user name doesn't hide it, and it never
carries user information. A checkout another user owns is reported as such
([Troubleshooting](troubleshooting.md#git-refuses-a-checkout-owned-by-another-user)).

## Strict values

Every setting is checked when any
command starts, and a bad one stops it with one line naming the setting
(never its value) and exit code 2: `controllerd: configuration error: ...`.
Booleans accept `1`/`true`/`yes`/`on` and `0`/`false`/`no`/`off` (any case;
empty means the default). Anything else is an error (before 0.3.0 it silently meant "off", so a typo in
`CONTROLLERD_COOKIE_SECURE` dropped `Secure`).
Numbers are plain decimal within a range: `CONTROLLERD_CHECK_INTERVAL`
0-31536000, `CONTROLLERD_FETCH_TIMEOUT` 1-86400,
`CONTROLLERD_SESSION_MAX_AGE` 60-34560000 (400 days),
`CONTROLLERD_AI_MAX_PER_CHECK` 0-1000, `CONTROLLERD_AI_MAX_ITEMS` 1-25,
`CONTROLLERD_AI_MAX_RELEASE_CHARS` 1000-20000, `CONTROLLERD_AI_MAX_INPUT`
4000-200000, `CONTROLLERD_LOGIN_IPV6_PREFIX` 32-128, `CONTROLLERD_SIGNAL_DEBOUNCE`
0-3600, `CONTROLLERD_REF_WATCH_INTERVAL` 0-31536000. The host and origin checks are only
needed by `serve`: the CLI's other commands run without them.

## Paths

These have working defaults for the standard layout
([A different layout](getting-started.md#a-different-layout)). Every path must
be the same on the host and in the container.

| Variable | Default | |
|---|---|---|
| `CONTROLLERD_COMPOSE_DIR` | `/opt/docker` | the directory every compose command runs in |
| `CONTROLLERD_REPO_ROOT` | `/opt` | only git checkouts below it are managed |
| `CONTROLLERD_DATA_DIR` | `data/` next to the code; the image sets `/opt/controllerd/data` | users, session key, records, snapshot, job logs ([Data directory checks](data-directory.md)) |
| `CONTROLLERD_SELF_SERVICE` | `controllerd` | the console's own Compose service, which it never rebuilds in place |
| `CONTROLLERD_REMOTE` | `origin` | the git remote fetched and compared with |
| `CONTROLLERD_ENV_FILE` | `.env` next to the code | the `.env` file read for settings |
| `TZ` | `America/Denver` (in `compose.yaml`) | the console's time zone (job log timestamps) |

## Files in `data/`

| File | Holds |
|---|---|
| `users.json` | console users and their scrypt password hashes |
| `session.key` | the key session cookies are signed with |
| `sessions.json` | server-side session records (only a hash of each session id); `controllerd sign-out` deletes them ([Sessions](security.md#sessions)) |
| `totp.json` | two-factor keys, hashed recovery codes and last used codes ([Two-factor sign-in](two-factor.md#two-factor-sign-in)): whoever can read it can make codes |
| `audit.log`, `audit.log.1` | the audit log ([Audit log](two-factor.md#audit-log)) |
| `login_limits.json` | saved sign-in counts and waiting `controllerd unlock` requests ([Sign-in limits](security.md#sign-in-limits)) |
| `state.json` | build records: per service, the commit, image and inputs it was built from |
| `snapshot.json` | the last check's results, which the dashboard shows |
| `jobs.json`, `logs/` | recent jobs and their logs (`logs/self-update-*.log` for the console's own rebuilds) |
| `notified.json` | what Discord has already been told |
| `settings.json` | values saved on the Settings page (mode 600) |
| `target-binding.json`, `instance.json` | the adopted Compose target and this data directory's ID ([Target binding](target-binding.md)) |
| `summaries*.json` | cached AI summaries |
| `*.lock` | locks; `run.lock` lets one run at a time touch git or Compose |

Back it up with the rest of the host. A lost `state.json` only means each
service's next state is worked out from image creation times again
([How it works](how-it-works.md#how-needs-rebuild-is-decided)).
