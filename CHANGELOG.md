# Changelog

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
