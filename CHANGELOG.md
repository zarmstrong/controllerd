# Changelog

## [0.9.0](https://github.com/zarmstrong/controllerd/compare/v0.8.0...v0.9.0) (2026-12-12)


### ⚠ BREAKING CHANGES

* keep replicas and joined containers safe when recreating ([#48](https://github.com/zarmstrong/controllerd/issues/48))

### Features

* **console:** queue scheduled checks and add targeted check-repos jobs ([#49](https://github.com/zarmstrong/controllerd/issues/49)) ([4585c40](https://github.com/zarmstrong/controllerd/commit/4585c4039b5a0d44fc82069a948c580b6e9e93f9))
* **console:** ref watch: queue a targeted check when a repo's tracked branch moves upstream ([#52](https://github.com/zarmstrong/controllerd/issues/52)) ([ca0d887](https://github.com/zarmstrong/controllerd/commit/ca0d887f2d9b4cdc36a5939b516060761633f3f6))


### Bug Fixes

* **console:** even spacing between Settings panels and no empty Two-factor footer ([#51](https://github.com/zarmstrong/controllerd/issues/51)) ([5028b3a](https://github.com/zarmstrong/controllerd/commit/5028b3a476189aec7701d5c639e06c8be4667b16))
* keep replicas and joined containers safe when recreating ([#48](https://github.com/zarmstrong/controllerd/issues/48)) ([b6855e9](https://github.com/zarmstrong/controllerd/commit/b6855e9acc15aa083f8e0b4f0a9564d24c1c09c1))

## [0.8.0](https://github.com/zarmstrong/controllerd/compare/v0.7.0...v0.8.0) (2026-12-12)


### ⚠ BREAKING CHANGES

* **console:** sessions from before this change are signed out once; CONTROLLERD_SESSION_MAX_AGE is now an absolute lifetime from sign-in, no longer renewed by use.

### Features

* **console:** server-side sessions, persistent sign-in limits and HSTS ([#43](https://github.com/zarmstrong/controllerd/issues/43)) ([827e097](https://github.com/zarmstrong/controllerd/commit/827e0975bc24db0f49d8e6d5986e694e5c3e451b))
* **console:** two-factor sign-in, sign-in alerts and an audit log ([#47](https://github.com/zarmstrong/controllerd/issues/47)) ([1b65084](https://github.com/zarmstrong/controllerd/commit/1b65084dbc29c2d0727787785ef31c8d219aa5ae))

## [0.7.0](https://github.com/zarmstrong/controllerd/compare/v0.6.0...v0.7.0) (2026-12-12)


### ⚠ BREAKING CHANGES

* a new data directory, one using CONTROLLERD_COMPOSE_FILES or isolated mode, or any change to the daemon, project, compose directory, environment mode, pass-through names, compose files, includes or env-file set now needs `controllerd adopt --show` and `--confirm <digest>` before pull, build, switch or update run; until then checks are read-only.

### Bug Fixes

* adopt the Compose target before acting ([#40](https://github.com/zarmstrong/controllerd/issues/40)) ([adeccd9](https://github.com/zarmstrong/controllerd/commit/adeccd99138d92e2640ee1cd366e2952e4d64695))

## [0.6.0](https://github.com/zarmstrong/controllerd/compare/v0.5.0...v0.6.0) (2026-12-11)


### ⚠ BREAKING CHANGES

* controllerd no longer creates a missing data directory (create it once with `install -d -m 700 data`). In a container, a data directory that isn't on a bind or volume mount, or that can't be checked because Docker doesn't answer, makes CLI commands exit 2 or 75 and keeps the console in a 503 state. A session.key that is empty or shorter than 32 characters is refused instead of used.

### Bug Fixes

* **ai:** send commit message bodies to the summary model ([#32](https://github.com/zarmstrong/controllerd/issues/32)) ([ca7b22e](https://github.com/zarmstrong/controllerd/commit/ca7b22e80d36a04d0e88e57c5cb425f19c9b4d72))
* check console storage before writing ([#31](https://github.com/zarmstrong/controllerd/issues/31)) ([44ad37e](https://github.com/zarmstrong/controllerd/commit/44ad37e37ac1ee57299e4aaaa54f7fc88a912eb0))
* **deps:** bump fastapi from 0.165.2 to 0.167.0 ([#36](https://github.com/zarmstrong/controllerd/issues/36)) ([0ab4277](https://github.com/zarmstrong/controllerd/commit/0ab4277bcc80838b1c4275607e45e651f827f98d))
* **deps:** bump jinja2 from 3.1 to 3.1.6 ([#34](https://github.com/zarmstrong/controllerd/issues/34)) ([5f0f26b](https://github.com/zarmstrong/controllerd/commit/5f0f26bf4975b895ec9a79bb09846d0c2aba9ad2))
* **deps:** bump uvicorn from 0.55.0 to 0.56.0 ([#37](https://github.com/zarmstrong/controllerd/issues/37)) ([1fca2b2](https://github.com/zarmstrong/controllerd/commit/1fca2b2244530127b3e66aa5aa66461e385dd249))

## [0.5.0](https://github.com/zarmstrong/controllerd/compare/v0.4.0...v0.5.0) (2026-12-10)


### ⚠ BREAKING CHANGES

* IPv6 clients in the same /64 now share one sign-in limit (set CONTROLLERD_LOGIN_IPV6_PREFIX to change it), and sign-ins beyond the hash capacity (2 running, 8 waiting, one pending per client) get 429 with Retry-After instead of hashing.
* X-Real-IP is no longer taken from any peer. Behind a proxy, set CONTROLLERD_TRUSTED_PROXIES, or login limits key on the proxy's own address.

### Features

* **ai:** configurable summary length limits, with more room by default ([#28](https://github.com/zarmstrong/controllerd/issues/28)) ([52f4d5a](https://github.com/zarmstrong/controllerd/commit/52f4d5aea8025115532b3835d24f12d175b7edbf))
* **console:** load the AI API's model list on the Settings page ([#26](https://github.com/zarmstrong/controllerd/issues/26)) ([00b34da](https://github.com/zarmstrong/controllerd/commit/00b34da7fbaa3897d4feb9525525d04177f4bfd7))


### Bug Fixes

* bound console sign-in attempts ([#30](https://github.com/zarmstrong/controllerd/issues/30)) ([31aa9fc](https://github.com/zarmstrong/controllerd/commit/31aa9fc86f3b113a324e033376ba0ce139065ac3))
* trust X-Real-IP only from verified proxies ([#23](https://github.com/zarmstrong/controllerd/issues/23)) ([91edf1e](https://github.com/zarmstrong/controllerd/commit/91edf1e4d723700190017e1376c60708a577dca0))

## [0.4.0](https://github.com/zarmstrong/controllerd/compare/v0.3.0...v0.4.0) (2026-12-09)


### ⚠ BREAKING CHANGES

* the default isolated mode refuses pull/build/recreate until CONTROLLERD_COMPOSE_FILES is set; set CONTROLLERD_COMPOSE_ENV_MODE=inherit to keep the previous behaviour.

### Features

* **console:** fill in the Settings page for popular AI services ([#21](https://github.com/zarmstrong/controllerd/issues/21)) ([b725218](https://github.com/zarmstrong/controllerd/commit/b725218962145e111be61533b59471d7e4955c3a))


### Bug Fixes

* bind the Compose target and environment ([#20](https://github.com/zarmstrong/controllerd/issues/20)) ([06efef6](https://github.com/zarmstrong/controllerd/commit/06efef6a208b8e41868f95eb4d602dd68288d620))

## [0.3.0](https://github.com/zarmstrong/controllerd/compare/v0.2.0...v0.3.0) (2026-12-09)


### ⚠ BREAKING CHANGES

* an unrecognised boolean (e.g. CONTROLLERD_COOKIE_SECURE=Y) or a malformed number now stops every command instead of being read as false. In enforce mode (the default), requests whose Host isn't the public URL's host (or listed in CONTROLLERD_ALLOWED_HOSTS) get 400. Set CONTROLLERD_HOST_CHECK_MODE=report first to see which names are in use.

### Features

* console Settings page for the AI summary settings ([#18](https://github.com/zarmstrong/controllerd/issues/18)) ([424196c](https://github.com/zarmstrong/controllerd/commit/424196ca0c8d859ba9a2107737759382ce5dd59a))
* **console:** confirm actions in an in-page dialog instead of browser pop-ups ([#13](https://github.com/zarmstrong/controllerd/issues/13)) ([78a2d94](https://github.com/zarmstrong/controllerd/commit/78a2d947daa6286d7b796a9d013acd866285ae92))
* **console:** show the running version in the top bar, linked to its release notes ([#10](https://github.com/zarmstrong/controllerd/issues/10)) ([986ec63](https://github.com/zarmstrong/controllerd/commit/986ec63e03dd2bb60e8151602ce67a3aa1f65710))
* **images:** use the source repo's CHANGELOG file when it lists both versions ([#14](https://github.com/zarmstrong/controllerd/issues/14)) ([aed6433](https://github.com/zarmstrong/controllerd/commit/aed6433ef43b039154a236b4d894c7843547df97))
* opt-in AI summaries of changelogs ([#16](https://github.com/zarmstrong/controllerd/issues/16)) ([dc7cea5](https://github.com/zarmstrong/controllerd/commit/dc7cea545add1eda99fef38984149a9787ad9d6d))


### Bug Fixes

* check Host, Origin and request bodies at the console's browser boundary ([#19](https://github.com/zarmstrong/controllerd/issues/19)) ([9785981](https://github.com/zarmstrong/controllerd/commit/97859817a99628d9d6f66f4c5109226a5084c318))

## [0.2.0](https://github.com/zarmstrong/controllerd/compare/v0.1.0...v0.2.0) (2026-12-07)


### Features

* **console:** page through every incoming commit ([2d7f502](https://github.com/zarmstrong/controllerd/commit/2d7f502dbe5e5676fbd0969780750f5858c43127))
* **images:** pick changelog versions from the source repo's full git tag list ([#2](https://github.com/zarmstrong/controllerd/issues/2)) ([e52c511](https://github.com/zarmstrong/controllerd/commit/e52c511930ee71523fc3ee43cbc44bc634e013db))
