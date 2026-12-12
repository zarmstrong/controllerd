# controllerd documentation

controllerd keeps the source-built containers of a Docker Compose stack in
step with their repos' `main`/`master` branches, and tells you when the
registry images the other containers run have newer versions, with a
changelog to decide on. It has a web console that runs in the stack and a CLI
that runs on the host.

![The dashboard](images/dashboard.png)

## Set up

- [Getting started](getting-started.md): requirements, install, the reverse
  proxy, the first user and the first check.
- [Configuration](configuration.md): every setting in `.env`, and what's in
  the data directory.
- [Upgrading](upgrading.md): breaking changes by version, and rolling back.

## Use

- [Using the console](console.md): the dashboard, the states and buttons, jobs
  and the Settings page.
- [CLI](cli.md): the same actions from a shell.
- [AI summaries](ai-summaries.md): short summaries of long changelogs, from
  OpenAI, Anthropic or a local model.
- [Troubleshooting](troubleshooting.md): error pages, refusals and what to do.

## How it works

- [How it works](how-it-works.md): repo states, safety rules, replicas,
  joined containers and the checkout lock, when a service needs a rebuild,
  cancelling.
- [Registry images](registry-images.md): new-image checks and how the
  changelogs are compiled.
- [Console security](security.md): sessions, sign-in limits, Host and
  Origin checks, trusted proxies, running on a public address.
- [Two-factor sign-in and audit log](two-factor.md): authenticator codes,
  Discord sign-in alerts and the audit log.
- [Compose target and environment](compose-target.md): which project, files
  and environment every Compose command gets, and the checks before acting.
- [Target binding](target-binding.md): approving the Compose setup with
  `controllerd adopt`, and the checks against it before every action.
- [Data directory checks](data-directory.md): what's verified before
  anything is written, and the console's readiness.

## Contribute

- [Development](development.md): tests, releases, and how these docs and
  the wiki are built.
