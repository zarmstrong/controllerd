# Using the console

The console is controllerd's web page: one dashboard listing every managed
service, a live log of the job that's running, and a Settings page for the AI
summaries. Every action it offers is also a [CLI](cli.md) command.

![The dashboard](images/dashboard.png)

## The top bar

- **The version chip** (`v0.6.0`) is the version of the console image that's
  running, linked to its release notes. After a `git pull` it changes only
  once the console has been rebuilt.
- **Settings** opens the [Settings page](#the-settings-page).
- **Sign out** ends this browser's session, on the server too. A session
  ends after 12 hours without a page load or action, and a week after its
  sign-in at the latest (`CONTROLLERD_SESSION_IDLE_TIMEOUT`,
  `CONTROLLERD_SESSION_MAX_AGE`); changing a user's password ends all of
  theirs ([Sessions](security.md#sessions)).

## The target banner

When the Compose setup isn't adopted yet, or no longer matches the adopted
one, a banner above the list says so, with the reason and
`controllerd adopt --show`. The page then shows the last saved check (or
none). The repo and image buttons (**Pull & build**, **Rebuild**, **Switch**,
**Pull & restart**) answer with the refusal before any job starts; **Check
for updates** and **Update all on main** start a job that ends refused. AI
**Summarize** still works on the saved check's changelogs: it touches nothing
on the stack. There's no adopt button: adopting is a CLI step
([Target binding](target-binding.md)).

## Tabs, counts and filters

The tabs split the list into **All**, **Built from source** (git checkouts)
and **Images** (registry images). Each shows how many cards it holds and how
many of them need something done. A card is one repo or one image reference,
however many services it covers: a checkout that builds two services is one
card, and so is an image three services run.

Below them:

- **Check for updates** fetches every repo and asks the registries about every
  image. It changes nothing, and a check also runs on its own every hour.
  "Last check" says how old the data on the page is.
- **Update all on main** pulls and rebuilds every source repo that's on its
  main/master branch and safe to update, one after another. Repos on other
  branches and ones with uncommitted changes are left alone, and no registry
  image is pulled for its own sake (that's each image's **Pull & restart**).
  A rebuild is a `docker compose up --build` of the repo's services, though,
  so like any `up` it also starts or recreates the services they depend on
  (`depends_on`) when those aren't running or their configuration changed,
  registry-image services such as a database included
  ([How it works](how-it-works.md#safety-rules)).
- The four tiles count cards that are **ready to update**, have
  **updates, not on main** (a checkout on a feature branch while main moved),
  **need a look** (diverged, errors) and are **up to date** (including how
  many run an older tag than the newest one published).
- **Show** filters the list to *Everything*, *Needs action* or *Up to date*.

## Source repos

![A source repo with an update, its AI summary and incoming commits](images/repo-incoming.png)

Each card is one git checkout. Its chips show the branch, the checked-out
commit, how far `origin` is ahead, and the Compose services built from it.
Notes under them flag what blocks an automatic update (uncommitted changes to
tracked files, a branch checked out in another worktree) and untracked files
in a build context.

| State | Meaning | Button |
|---|---|---|
| **Update available** | On main/master, and `origin` has new commits | **Pull & build**: fast-forward, then rebuild the services whose build inputs changed |
| **Needs rebuild** | Up to date with `origin`, but a running image is older than its code or build settings | **Rebuild stale**: rebuild just those services |
| **Not on main, updates waiting** | Checked out on another branch while main/master moved | **Switch to main & build**: check out main/master, pull, rebuild |
| **Diverged** | Local main/master has commits `origin` doesn't | None: resolve it by hand |
| **Not on main** | On another branch, nothing new on main/master | **Switch to main & build** |
| **Error** | The fetch or a git command failed (the message says why) | None |
| **Up to date** | Nothing to do | None |

Every card also has **Rebuild**: it rebuilds the repo's running services from
the checkout as it is, on whatever branch, uncommitted changes included (the
confirmation says so).

**Incoming commits** lists what a pull would bring in, linked to GitHub, a
page at a time. With [AI summaries](ai-summaries.md) set up for source repos,
**Summarize** asks for a short summary of them.

When the repo is controllerd itself, **Pull & build** hands the rebuild to a
helper container, so the build survives the console restarting. Reload the
page once the new console is up.

## Registry images

![A new image with its AI summary](images/image-changelog.png)

Each card is one image reference from the compose files, with the services
running it. The chips show the installed version and the new one, when each
was built, and the services.

| State | Meaning | Button |
|---|---|---|
| **New image available** | The tag now points at a newer image | **Pull & restart**: pull, then recreate the services that run it |
| **Pulled, restart needed** | The newer image is already on the host; containers still run the old one | **Restart on new image** |
| **Newer version tag** | Current for its tag, but newer tags of the same shape exist (`v2.197.0` → `v2.199.0`) | None: change `image:` in the compose file |
| **Local image** | Built or loaded on this host | None |
| **Not in a public registry** | The registry has no such tag, or won't serve it anonymously | None |
| **Error** | The registry couldn't be asked (rate limit, offline) | **Pull & restart anyway** |
| **Up to date** | Nothing to do | None |

**What changed** holds the changelog between the installed and the new
version: the source repo's own changelog file when it has one, otherwise the
GitHub releases in between, plus the commits and a compare link.
[Registry images](registry-images.md) explains where each part comes from.

![A newer version tag with the release notes up to it](images/image-newer-tags.png)

**Newer tags** shows the release notes up to the newest tag. controllerd only
ever pulls the tag the compose file names, so moving to another tag is a
compose edit.

## Confirming, the console and jobs

Every button that changes something asks first, in a dialog that names the
services it will touch. The action then runs as a **job**:

- The **Console** panel streams the job's log live: the git and docker
  commands, their output and the result.
- **Cancel job** stops it. Commands get SIGTERM, then SIGKILL 10 seconds
  later; a `git merge` or `git switch` in progress is always allowed to
  finish, so the checkout is never left half-updated
  ([Cancelling](how-it-works.md#cancelling)).
- **Recent jobs** lists the last jobs with who started them (`scheduler` for
  hourly checks) and how they ended. Click one to read its log again.

Only one job that touches git or Compose runs at a time, across the console
and the CLI. When an action is refused (the Compose target doesn't match, a
checkout has uncommitted changes), the log says why and lists which steps it
already took, or that nothing was changed.

After an action, the affected rows are checked again so the page shows the
result.

## The Settings page

![The Settings page](images/settings.png)

Settings holds the [AI summary](ai-summaries.md) settings: provider, base URL,
API key, model, and when and how much to summarize. A value saved here
overrides `.env` and applies at once, to the console, its scheduled checks and
the host's CLI. Each field says where its current value comes from.

- **Fill in** fills the provider, base URL and a suggested model for a
  popular service. Check them, then type the key.
- **Load models** asks the server the form points at for its model list.
- **API key** is write-only: the page says whether a key is set and where,
  never what it is. Pointing the form at another server needs the key entered
  again, so a key never goes to a server it wasn't entered for.
- **Use .env value** (on a field saved here) goes back to `.env`.

**Two-factor sign-in** on the same page sets up authenticator codes for your
user, turns them off or makes new recovery codes
([Two-factor sign-in](two-factor.md#two-factor-sign-in)); **Recent activity** shows the newest 50
entries of the [audit log](two-factor.md#audit-log). **Sessions** lists your signed-in sessions (when each
signed in and was last active, client address, browser, which one is this
one). Sign out any other one there, or **Sign out everywhere**.

Everything else (URLs, Compose target, proxies, intervals) is set in `.env`
([Configuration](configuration.md)).

## Discord notices

With `CONTROLLERD_DISCORD_WEBHOOK_URL` set, each check posts to that channel
when something enters a new state: a repo with new commits or a stale image,
an error, a new registry image (once per new image). Newer version tags only
show in the console. With automatic AI summaries on, the notice carries each
row's summary as bullets. Each notice links to the console.
