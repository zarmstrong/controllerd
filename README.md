<p align="center">
  <img src="art/controllerd-wordmark-trimmed.png" alt="controllerd" width="440">
</p>

# controllerd

Keeps the source-built containers of a Docker Compose stack in step with their
repos' `main`/`master` branches, and tells you when the registry images the
other containers run have newer versions, with a changelog to decide on. It
has a web console that runs in the stack and a CLI that runs on the host.

![The controllerd dashboard](docs/images/dashboard.png)

## What it does

- **Source-built services.** For every running service whose `build.context`
  is a git checkout, it fetches `origin` and says whether there's an update,
  whether the running image is older than its code, or whether the checkout
  sits on another branch. One click fast-forwards and rebuilds only the
  services whose build inputs changed.
- **Registry images.** For every other service, it asks the registry whether
  the tag points at a newer image, and compiles what changed: the project's
  changelog or GitHub releases between the two versions, and the commits.
- **AI summaries** (optional): a few bullets per changelog with breaking
  changes, security fixes and a "safe to update?" hint, from OpenAI,
  Anthropic or a local model.
- **Discord notices** when something new needs attention. Nothing is pulled,
  built or restarted until you ask.

It's careful with what it touches: only fast-forwards (no reset, stash or
force), never builds uncommitted changes on its own, one run at a time across
the console and the CLI, and every Compose action checks first that the live
containers belong to the stack it's configured for, and the stack's setup
(project, compose files, includes) is the one you approved with
`controllerd adopt`.

## Quick start

```bash
git clone git@github.com:zarmstrong/controllerd.git /opt/controllerd
cd /opt/controllerd
install -d -m 700 data
cp .env.example .env && chmod 600 .env   # set the public URL, Compose project and files, proxy
# add `include: [/opt/controllerd/compose.yaml]` to /opt/docker/docker-compose.yml, then:
./build.sh
docker exec -it controllerd controllerd adopt --show               # review the Compose target, then:
docker exec -it controllerd controllerd adopt --confirm <digest>   # approve exactly what was shown
docker exec -it controllerd controllerd set-password --username alice
```

Then route your reverse proxy to `controllerd:8080`. The full walk-through,
with proxy examples, is in **[Getting started](docs/getting-started.md)**.

## Documentation

- [Getting started](docs/getting-started.md)
- [Configuration](docs/configuration.md)
- [Using the console](docs/console.md)
- [CLI](docs/cli.md)
- [AI summaries](docs/ai-summaries.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Upgrading](docs/upgrading.md)
- [How it works](docs/how-it-works.md), [Registry images](docs/registry-images.md),
  [Console security](docs/security.md),
  [Compose target and environment](docs/compose-target.md),
  [Target binding](docs/target-binding.md),
  [Data directory checks](docs/data-directory.md)
- [Development](docs/development.md)

The same pages are published to the [wiki](https://github.com/zarmstrong/controllerd/wiki).

## Releases

Releases are cut by release-please from Conventional Commit titles; see
[CHANGELOG.md](CHANGELOG.md) and [Development](docs/development.md#releases).
