# Development

Repository conventions, the code layout and the rules for changes are in
[`AGENTS.md`](../AGENTS.md). Never develop in the live checkout
(`/opt/controllerd`): use a separate clone or `git worktree`.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q -n auto
```

`-n auto` (pytest-xdist) spreads the tests over one worker per CPU; leave it
off (or pass `-n 0`) to run a single test or debug with `pdb`.

The tests build throwaway git repos and use a fake Docker client; they never
touch `/opt` checkouts or the running stack.

The CLI must keep working on a bare `python3` with no packages; CI runs the
stdlib-only suite in `tests/bare/` on Python 3.11, 3.12 and 3.14:

```bash
python3 -m venv /tmp/bare && PYTHONPATH=src /tmp/bare/bin/python -m unittest discover -s tests/bare -t .
```

Changes to the image, the stack or the self-update path also run against real
Docker on a throwaway GitHub runner: see
[`qualification/README.md`](../qualification/README.md).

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

## Documentation

The docs live in `docs/` and are the source for the GitHub wiki:
`.github/workflows/wiki.yml` publishes them on every push to `main` that
touches `docs/`, with `tools/build-wiki.py`. Edit the files here, never the
wiki: the next publish overwrites it.

- Link pages by file name (`[Configuration](configuration.md)`,
  `configuration.md#strict-values`); the wiki build rewrites the links to wiki
  page names.
- Keep to plain Markdown: `[text](target)` links with the whole link on one
  line and no title, triple-backtick fences, and `code` spans that close on
  the same line.
  The check refuses titled, `<...>`, reference-style and wrapped links,
  four-backtick and `~~~` fences, a line starting with backticks inside a
  code block (other than the bare closing one), and raw HTML tags with an
  `href` or `src` in `docs/`, with a
  message naming the line: those are what the checker and GitHub could read
  differently.
- Images go in `docs/images/` and are linked as `images/<name>.png`.
- A page's first line is its `# Title`; the wiki page is named after it.
- Preview the wiki locally: `python3 tools/build-wiki.py /tmp/wiki-preview`.

The wiki must have one page before the workflow can publish (GitHub creates
the wiki's git repository with the first page): open the repository's
**Wiki** tab and save any page once.

### Screenshots

The screenshots come from a console run on a copy of a real data directory,
pointed at empty compose and repo directories and at a Docker socket that
doesn't exist. It shows the copied snapshot, and every action (a check
included) fails with `docker compose config failed` instead of reaching the
live stack:

1. Make a scratch directory with `data/`, `compose/` and `repos/` in it
   (`install -d -m 700`). Copy `snapshot.json`, `state.json`, `jobs.json`,
   `summaries.json` and `logs/` from the live `data/` into its `data/`. Leave
   out `users.json`, `session.key` and `settings.json`.
2. Write `<scratch>/env`:

   ```bash
   CONTROLLERD_PUBLIC_URL=http://127.0.0.1:8099
   CONTROLLERD_COOKIE_SECURE=0
   CONTROLLERD_CHECK_INTERVAL=0
   CONTROLLERD_DISCORD_WEBHOOK_URL=
   CONTROLLERD_DATA_DIR=<scratch>/data
   CONTROLLERD_COMPOSE_DIR=<scratch>/compose
   CONTROLLERD_REPO_ROOT=<scratch>/repos
   CONTROLLERD_COMPOSE_ENV_MODE=inherit
   ```

   Add the live AI provider and model (so the cached summaries match) with a
   placeholder key.
3. Run every command, `set-password` included, through a clean environment
   holding only the scratch settings. A `CONTROLLERD_*` variable already set
   in your shell would win over the env file and could point a command at the
   live data (and change the live users):

   ```bash
   scratch() {
     env -i HOME="$HOME" PATH="$PATH" CONTROLLERD_ENV_FILE=<scratch>/env \
       DOCKER_HOST=unix://<scratch>/no-docker.sock "$@"
   }
   scratch bin/controllerd set-password --username demo
   scratch PYTHONPATH=src .venv/bin/python -m controllerd serve --host 127.0.0.1 --port 8099
   ```

   (`serve` needs the packages in `requirements.txt`, here from a venv.)
4. Capture at 1366×860. Delete the scratch directory afterwards.

Check every screenshot for secrets (tokens, webhook URLs, keys) before
committing it.
