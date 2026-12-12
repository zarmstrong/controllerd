# Registry images

Every **running** service without a `build:` section (postgres, linuxserver
images, Supabase, ...) is checked too. controllerd asks the image's registry
which digest the tag points at now (an anonymous `HEAD` request, which Docker
Hub doesn't count against its pull limit) and compares it with what the
containers run:

| State | Meaning | Action |
|---|---|---|
| New image available | The tag points at a newer image than the running one | Pull & restart |
| Pulled, restart needed | The newer image is already pulled; containers still run the old one | Restart on new image |
| Newer version tag | Current for its tag, but newer tags of the same shape exist (`v2.197.0` → `v2.199.0`, `17-alpine` → `18-alpine`) | None: change `image:` in the compose file |
| Local image | Built or loaded on this host (no registry digest) | None |
| Not in a public registry | The registry has no such tag, or won't serve it anonymously (private) | None |
| Error | The registry couldn't be asked (rate limit, offline) | Pull & restart anyway |

**Changelog.** For a new image, controllerd reads its labels
(`org.opencontainers.image.version`, `.revision`, `.source`) from the
registry (once per digest) and compiles:

- the version change, installed → new;
- the source repo's own changelog, when it keeps one that lists both
  versions: `CHANGELOG.md` (or `CHANGELOG`, `CHANGES.md`, `HISTORY.md`,
  `RELEASE_NOTES.md`) read at the new version's tag from
  raw.githubusercontent.com, which doesn't count against the API's rate
  limit. Keep a Changelog (`## [1.2.0] - 2026-01-01`) and release-please
  (`## [1.2.0](compare link) (2026-01-01)`) headings are understood;
  `Unreleased`/`TBA` sections are skipped. The changelog is the file's
  sections after the installed version up to the new one (pre-releases in
  between included: the project wrote them down as steps on the way). The
  first of those files with version headings counts (a stub without any is
  skipped); if it doesn't list both versions, or the new version isn't
  tagged, or the file can't be read (then the changelog is compiled again
  later), the tag list below is used;
- otherwise the versions between the two, from the source repo's full git tag list,
  each with its GitHub release notes (a tag without a release is listed as
  "tag only"). Only versions of the same tag shape count, so nightly/develop
  tags of a stable image are left out, and pre-releases only for a
  pre-release image (`1.0.0-rc1` → `1.0.0-rc3` shows rc2 and rc3). When the
  version labels aren't version numbers (`main`, `latest`), releases are
  matched by date instead, from up to 300 releases back. linuxserver.io
  releases include the upstream app's changes;
- the commits between the two source revisions, with a compare link;
- a note when the version is the same (a base-image or package rebuild), or
  when the image has no version labels at all.

For newer version tags it shows the release notes up to the newest tag.
Images that don't label their source get it from a short built-in list
(Supabase, PostgREST, Redis, memcached), or from a `controllerd.source`
label on the service, which always wins:

```yaml
services:
  auth:
    image: supabase/gotrue:v2.197.0
    labels:
      controllerd.source: https://github.com/supabase/auth
```

Registry and GitHub requests go out directly (HTTP proxy variables are not
used). GitHub answers are cached in the snapshot per installed/new pair, so a check
asks again only when something changes, or every 6 hours while the new
version's tag, release (or its notes) isn't on GitHub yet. The tag list comes
from git itself (what `git ls-remote --tags` reads, over HTTPS from
github.com; public repos only), which is complete and doesn't count against
the API's rate limit. A changelog from the source repo's changelog file asks
the API nothing (only the source commits' compare does). Release notes come from the newest page of releases (one
API request per repo), and for older versions in between one request per tag,
at most 20 per changelog. If the tag list can't be read (a private repo), the
changelog falls back to GitHub's release list, newest 300 releases, and says so.
A first check of this stack makes about 30 API requests: without a token the
GitHub API allows 60 requests an hour, so set `CONTROLLERD_GITHUB_TOKEN` (a
read-only token with no scopes is enough).

**Pull & restart** runs `docker compose pull -- <services>` and
`docker compose up -d --no-deps --scale <service>=<replicas> -- <services>`
for every running service that uses the image (dependencies are left alone;
the replicas that run are kept, and a container found joined to one of
them refuses the pull (a name swapped between containers can hide one):
[Replicas, joined containers and the checkout lock](how-it-works.md#replicas-joined-containers-and-the-checkout-lock)).
Afterwards, from one read of what runs, every container counted as kept
(running, or a one-shot that ran to completion during the `up`) must be
on the pulled image, or the pull fails. Each is checked by the container ID
that read gave, never by name: one removed or replaced since (another
container may have its name) can't be checked, and fails the pull too, as
does a container counted for two services at once (can't verify). The
log names the services
restarted, those that ran to completion on the pulled image and those
already on it, left running.
The console never pulls its own
image. Discord announces each new image once per digest; newer version tags
are only shown in the console.

The console's tabs split the list: **All**, **Built from source** and
**Images** ([Using the console](console.md#registry-images)).
