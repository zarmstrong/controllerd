"""Image changelogs from the source repo's own changelog file (issue #7)."""

import time

import pytest

from controllerd import images, registry
from controllerd.registry import GitHub, RegistryError, TooLarge

from test_images import NEW, OLD, FakeGitHub, FakeRegistry, ImageDocker, details, rel

KEEP = """# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Added
- something not out yet

## [1.3.0] - 2026-03-01

### Added
- feature three

## [1.2.0] - 2026-02-01

### Fixed
- bug two

## [1.1.0] - 2026-01-15

### Changed
- change one

## [1.0.0] - 2026-01-01

- first release

[Unreleased]: https://github.com/o/r/compare/v1.3.0...HEAD
[1.3.0]: https://github.com/o/r/compare/v1.2.0...v1.3.0
"""

PLEASE = """# Changelog

## [2.1.0](https://github.com/o/r/compare/v2.0.1...v2.1.0) (2026-05-02)


### Features

* **api:** new endpoint ([#12](https://github.com/o/r/issues/12)) ([abc1234](https://github.com/o/r/commit/abc1234))

### [2.0.1](https://github.com/o/r/compare/v2.0.0...v2.0.1) (2026-04-20)


### Bug Fixes

* patch fix

## [2.0.0](https://github.com/o/r/compare/v1.9.0...v2.0.0) (2026-04-01)


### ⚠ BREAKING CHANGES

* dropped the old thing
"""

TAGS = ["v1.0.0", "v1.1.0", "v1.2.0", "v1.3.0"]


def gh_with(files, tags=None, releases=None):
    return FakeGitHub(releases or {"o/r": [rel(t) for t in reversed(tags or TAGS)]},
                      tags={"o/r": list(tags or TAGS)}, files=files)


def compile_(gh, old, new, source="https://github.com/o/r"):
    return images.changelog(images._GitHubCache(gh), source, {"version": old}, {"version": new})


# -- parsing ---------------------------------------------------------------------

def test_keep_a_changelog_sections_skip_unreleased_and_link_definitions():
    secs = images.changelog_sections(KEEP)
    assert [(s["version"], s["date"], s["released"]) for s in secs] == [
        ("1.3.0", "2026-03-01", True), ("1.2.0", "2026-02-01", True),
        ("1.1.0", "2026-01-15", True), ("1.0.0", "2026-01-01", True)]
    assert "feature three" in secs[0]["body"] and "not out yet" not in secs[0]["body"]
    assert "### Added" in secs[0]["body"]
    assert "compare/" not in secs[-1]["body"]  # the footer's link definitions


def test_release_please_patch_sections_keep_their_subheadings():
    secs = images.changelog_sections(PLEASE)
    assert [s["version"] for s in secs] == ["2.1.0", "2.0.1", "2.0.0"]
    assert secs[0]["date"] == "2026-05-02"
    assert "new endpoint" in secs[0]["body"] and "patch fix" not in secs[0]["body"]
    assert "patch fix" in secs[1]["body"]  # `### Bug Fixes` stays in the `### [2.0.1]` section
    assert "dropped the old thing" in secs[2]["body"]


def test_stub_and_unreleased_only_files_have_no_sections():
    assert images.changelog_sections("# Changelog\n\nSee the GitHub releases.\n") == []
    assert images.changelog_sections("# Changelog\n\n## [1.0.0] - TBA\n- soon\n") == []
    assert images.changelog_sections("") == []


def test_headings_in_fenced_code_and_unreleased_versions_are_skipped():
    text = ("## 1.2.0 (unreleased)\n- wip\n\n## v1.1.0 - 2026-01-02\n```md\n## 9.9.9\n```\n- real\n\n"
            "## Release notes\n\n## 1.0.0\n- one\n")
    secs = images.changelog_sections(text)
    assert [(s["version"], s["released"]) for s in secs] == [("1.2.0", False), ("v1.1.0", True), ("1.0.0", True)]
    assert "## 9.9.9" in secs[1]["body"] and "Release notes" not in secs[1]["body"]


def test_parsing_a_huge_file_is_linear():
    parts = []
    for i in range(20000, 0, -1):
        parts.append(f"## [1.{i}.0] - 2026-01-01\n" + "".join(f"### Sub {k}\n- x\n" for k in range(5)))
    text = "\n".join(parts) + "# " + "a" + " " * 200000 + "b\n"
    start = time.monotonic()
    secs = images.changelog_sections(text)
    assert len(secs) == 20000 and time.monotonic() - start < 5


# -- compiling -------------------------------------------------------------------

def test_a_changelog_file_listing_both_versions_is_the_changelog_and_asks_no_api():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): KEEP})
    cl = compile_(gh, "1.0.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0", "1.2.0", "1.1.0"]
    assert "feature three" in cl["releases"][0]["body"]
    assert cl["releases"][0]["name"] == "1.3.0 (2026-03-01)" and cl["releases"][0]["published"]
    assert cl["releases"][0]["url"] == "https://github.com/o/r/blob/v1.3.0/CHANGELOG.md"
    assert cl["complete"] is True and not cl["error"]
    assert "From CHANGELOG.md at v1.3.0" in cl["notes"]
    assert gh.calls == 0  # no API request: release notes weren't looked up
    assert gh.file_calls == [("o/r", "v1.3.0", "CHANGELOG.md")]


def test_without_both_versions_in_the_file_the_tag_list_is_used():
    text = "# Changelog\n\n## [1.3.0] - 2026-03-01\n- three\n\n## [1.2.0] - 2026-02-01\n- two\n"
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): text})
    cl = compile_(gh, "1.0.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.3.0", "v1.2.0", "v1.1.0"]  # GitHub's releases
    assert gh.calls > 0 and not any(n.startswith("From ") for n in cl["notes"])
    assert cl["complete"] is True  # what the tag list's changelog says on its own


def test_a_stub_file_counts_as_absent_and_the_next_file_is_read():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): "# Changelog\n\nSee releases.\n",
                  ("o/r", "v1.3.0", "HISTORY.md"): KEEP})
    cl = compile_(gh, "1.1.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0", "1.2.0"]
    assert "From HISTORY.md at v1.3.0" in cl["notes"]
    assert [p for _, _, p in gh.file_calls] == ["CHANGELOG.md", "CHANGELOG", "CHANGES.md", "HISTORY.md"]


def test_a_file_that_cannot_be_read_falls_back_and_is_compiled_again_later():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): RegistryError("raw.githubusercontent.com: TimeoutError")})
    cl = compile_(gh, "1.0.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.3.0", "v1.2.0", "v1.1.0"]
    assert cl["complete"] is False and not cl["error"]
    assert any("changelog file of o/r couldn't be read" in n for n in cl["notes"])
    assert not any("raw.githubusercontent" in n for n in cl["notes"])  # no request details shown


def test_a_file_too_large_to_read_counts_as_absent():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): TooLarge("raw.githubusercontent.com: answer too large"),
                  ("o/r", "v1.3.0", "CHANGES.md"): KEEP})
    cl = compile_(gh, "1.2.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0"] and cl["complete"] is True
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): TooLarge("raw.githubusercontent.com: answer too large")})
    cl = compile_(gh, "1.2.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.3.0"] and cl["complete"] is True


def test_an_untagged_target_reads_no_file():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): KEEP}, tags=["v1.0.0", "v1.1.0", "v1.2.0"])
    compile_(gh, "1.0.0", "1.3.0")
    assert gh.file_calls == []


def test_the_display_cap_applies_to_file_sections():
    tags = [f"v1.{i}.0" for i in range(16)]
    text = "\n".join(f"## [1.{i}.0] - 2026-01-01\n- change {i}\n" for i in range(15, -1, -1))
    gh = gh_with({("o/r", "v1.15.0", "CHANGELOG.md"): text}, tags=tags)
    cl = compile_(gh, "1.0.0", "1.15.0")
    assert len(cl["releases"]) == images.MAX_RELEASES and cl["releases"][0]["tag"] == "1.15.0"
    assert "3 older version(s) not shown" in cl["notes"]


def test_an_oldest_first_file_is_read_backwards():
    text = "## 1.0.0\n- one\n\n## 1.1.0\n- two\n\n## 1.2.0\n- three\n\n## 1.3.0\n- four\n"
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): text})
    cl = compile_(gh, "1.1.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0", "1.2.0"]


def test_versions_outside_the_interval_are_left_out():
    # A maintenance release of the older line, listed by date between the two.
    text = "## [3.1.0] - 2026-03-01\n- new\n\n## [2.9.1] - 2026-02-15\n- old line\n\n## [3.0.0] - 2026-02-01\n- base\n"
    tags = ["v2.9.1", "v3.0.0", "v3.1.0"]
    gh = gh_with({("o/r", "v3.1.0", "CHANGELOG.md"): text}, tags=tags)
    cl = compile_(gh, "3.0.0", "3.1.0")
    assert [r["tag"] for r in cl["releases"]] == ["3.1.0"]


def test_pre_release_sections_on_the_way_are_kept_and_flagged():
    text = "## [2.0.0] - 2026-04-01\n- final\n\n## [2.0.0-rc.1] - 2026-03-01\n- most changes\n\n## [1.9.0] - 2026-01-01\n- old\n"
    tags = ["v1.9.0", "v2.0.0-rc.1", "v2.0.0"]
    gh = gh_with({("o/r", "v2.0.0", "CHANGELOG.md"): text}, tags=tags)
    cl = compile_(gh, "1.9.0", "2.0.0")
    assert [(r["tag"], r["prerelease"]) for r in cl["releases"]] == [("2.0.0", False), ("2.0.0-rc.1", True)]


def test_an_image_variant_matches_the_plain_versions_in_the_file():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): KEEP})
    cl = compile_(gh, "1.1.0-alpine", "1.3.0-alpine")
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0", "1.2.0"]


def test_release_please_file_with_v_prefixed_tags():
    tags = ["v1.9.0", "v2.0.0", "v2.0.1", "v2.1.0"]
    gh = gh_with({("o/r", "v2.1.0", "CHANGELOG.md"): PLEASE}, tags=tags)
    cl = compile_(gh, "v2.0.0", "v2.1.0")
    assert [r["tag"] for r in cl["releases"]] == ["2.1.0", "2.0.1"]
    assert "new endpoint" in cl["releases"][0]["body"] and "(https://github.com/o/r/issues/12)" in cl["releases"][0]["body"]


def test_one_read_per_repo_and_tag_in_a_check():
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): KEEP})
    cache = images._GitHubCache(gh)
    images.changelog(cache, "https://github.com/o/r", {"version": "1.0.0"}, {"version": "1.3.0"})
    images.changelog(cache, "https://github.com/o/r", {"version": "1.2.0"}, {"version": "1.3.0"})
    assert gh.file_calls == [("o/r", "v1.3.0", "CHANGELOG.md")]


# -- round 1 of the review -------------------------------------------------------

def test_huge_hostile_sections_are_cut_before_they_are_made_plain_text():
    hostile = "x " + "<!--" * 200000 + "\n" + "[a](" * 100000 + "\n" + "**a " * 100000
    text = "".join(f"## [1.{i}.0] - 2026-01-01\n{hostile}\n" for i in range(3, -1, -1))
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): text})
    start = time.monotonic()
    cl = compile_(gh, "1.0.0", "1.3.0")
    assert time.monotonic() - start < 5
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0", "1.2.0", "1.1.0"]
    assert all(r["truncated"] and len(r["body"]) <= images.MAX_BODY for r in cl["releases"])


def test_unfinished_comments_are_dropped_in_linear_time():
    assert images.plain_notes("a<!-- x -->b<!-- y") == "ab<!-- y"
    assert images.plain_notes("<!---->c") == "c"
    start = time.monotonic()
    images.plain_notes("<!--" * 500000)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("between", ["## 9.0.0-alpine\n- other image\n", "## 1.2.0-next.1\n- next channel\n"])
def test_versions_that_do_not_compare_fall_back_to_the_tag_list(between):
    text = f"## 1.3.0\n- three\n\n{between}\n## 1.2.0\n- two\n"
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): text})
    cl = compile_(gh, "1.2.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["v1.3.0"]  # GitHub's release: the interval isn't known
    assert not any(n.startswith("From ") for n in cl["notes"])


def test_endpoints_that_do_not_compare_fall_back_to_the_tag_list():
    text = "## 2.0.0-alpine\n- two\n\n## 9.0.0-alpine\n- nine\n\n## 1.0.0-alpine\n- one\n"
    tags = ["1.0.0-alpine", "2.0.0-alpine", "9.0.0-alpine"]
    gh = gh_with({("o/r", "2.0.0-alpine", "CHANGELOG.md"): text}, tags=tags)
    cl = compile_(gh, "1.0.0-alpine", "2.0.0-alpine")
    assert "9.0.0-alpine" not in [r["tag"] for r in cl["releases"]]
    assert not any(n.startswith("From ") for n in cl["notes"])


def test_reference_like_lines_in_fenced_code_are_kept():
    text = ('## [1.1.0] - 2026-01-02\n```css\n[type]:not([type="checkbox"]) { color: red; }\n```\n\n'
            "## [1.0.0] - 2026-01-01\n- one\n\n[1.1.0]: https://github.com/o/r/compare/v1.0.0...v1.1.0\n")
    secs = images.changelog_sections(text)
    assert '[type]:not([type="checkbox"]) { color: red; }' in secs[0]["body"]
    assert "compare/" not in secs[1]["body"]


# -- round 2 of the review -------------------------------------------------------

def test_headings_in_html_comment_blocks_do_not_count():
    text = ("## [1.3.0] - 2026-03-01\n- three\n\n<!--\n## [1.2.0] - template\n- copy me\n-->\n- more three\n\n"
            "## [1.2.0] - 2026-02-01\n- real two\n\n## [1.1.0] - 2026-01-15\n- one\n")
    secs = images.changelog_sections(text)
    assert [s["version"] for s in secs] == ["1.3.0", "1.2.0", "1.1.0"]
    assert "more three" in secs[0]["body"] and secs[1]["body"] == "- real two"
    gh = gh_with({("o/r", "v1.3.0", "CHANGELOG.md"): text})
    cl = compile_(gh, "1.1.0", "1.3.0")
    assert [r["tag"] for r in cl["releases"]] == ["1.3.0", "1.2.0"]
    assert cl["releases"][1]["body"] == "- real two" and "copy me" not in cl["releases"][0]["body"]


def test_an_inline_comment_does_not_hide_later_headings():
    secs = images.changelog_sections("## 1.1.0\n- see <!-- inline\n\n## 1.0.0\n- one\n")
    assert [s["version"] for s in secs] == ["1.1.0", "1.0.0"]


def test_a_nested_unreleased_heading_ends_a_patch_section():
    text = ("## [1.3.0] - 2026-03-01\n### Features\n- three\n\n### [1.2.1] - 2026-02-15\n### Bug Fixes\n- patch\n\n"
            "### Unreleased\n- not out\n\n## [1.2.0] - 2026-02-01\n- two\n")
    secs = images.changelog_sections(text)
    assert [s["version"] for s in secs] == ["1.3.0", "1.2.1", "1.2.0"]
    assert "### Bug Fixes" in secs[1]["body"] and "patch" in secs[1]["body"] and "not out" not in secs[1]["body"]


# -- checks and the cache --------------------------------------------------------

def setup_check(files):
    run = {"app_c": details("sha256:run", "me/app", OLD, "1.0.0", source="https://github.com/o/r")}
    docker = ImageDocker({"app": "me/app"}, run)
    reg = FakeRegistry({"me/app": NEW}, configs={NEW: {"created": "2026-12-06T23:04:57Z", "labels": {
        "org.opencontainers.image.version": "1.3.0", "org.opencontainers.image.source": "https://github.com/o/r"}}})
    return docker, reg, gh_with(files)


def test_a_check_uses_the_file_and_later_checks_reuse_it():
    docker, reg, gh = setup_check({("o/r", "v1.3.0", "CHANGELOG.md"): KEEP})
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert [r["tag"] for r in first["changelog"]["releases"]] == ["1.3.0", "1.2.0", "1.1.0"]
    assert first["changelog"]["complete"] and gh.calls == 0
    reads = len(gh.file_calls)
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert again["changelog"] == first["changelog"] and len(gh.file_calls) == reads


def test_a_changelog_compiled_the_old_way_is_compiled_again_once():
    docker, reg, gh = setup_check({("o/r", "v1.3.0", "CHANGELOG.md"): KEEP})
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    old_way = dict(first["changelog"], key=first["changelog"]["key"].replace(images.CHANGELOG_FORMAT, "tags1", 1),
                   releases=[], notes=[])
    assert old_way["key"] != first["changelog"]["key"]
    [again] = images.check_images(docker, docker.compose_services(), previous=[dict(first, changelog=old_way)],
                                  registry=reg, github=gh)
    assert [r["tag"] for r in again["changelog"]["releases"]] == ["1.3.0", "1.2.0", "1.1.0"]


def test_a_failed_file_read_is_compiled_again_after_a_while(monkeypatch):
    docker, reg, gh = setup_check({("o/r", "v1.3.0", "CHANGELOG.md"): RegistryError("raw.githubusercontent.com: HTTP 503")})
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    assert first["changelog"]["complete"] is False
    gh.files[("o/r", "v1.3.0", "CHANGELOG.md")] = KEEP
    later = time.time() + images.RECOMPILE_AFTER + 1
    monkeypatch.setattr(images.time, "time", lambda: later)
    [again] = images.check_images(docker, docker.compose_services(), previous=[first], registry=reg, github=gh)
    assert [r["tag"] for r in again["changelog"]["releases"]] == ["1.3.0", "1.2.0", "1.1.0"]
    assert again["changelog"]["complete"] is True


# -- the request -----------------------------------------------------------------

@pytest.mark.parametrize("status,body,want", [(200, "# Changelog\n", "# Changelog\n"), (404, "", None)])
def test_raw_file_reads_raw_githubusercontent_without_the_token(monkeypatch, status, body, want):
    seen = []

    def fake(url, method="GET", headers=None, cancel=None, max_body=0, body_=None):
        seen.append((url, method, dict(headers or {}), max_body))
        return registry._Response(status, {}, body.encode(), url)

    monkeypatch.setattr(registry, "_request", fake)
    assert GitHub("secret-token").raw_file("o/r", "v1.0.0", "CHANGELOG.md") == want
    [(url, method, headers, max_body)] = seen
    assert url == "https://raw.githubusercontent.com/o/r/refs/tags/v1.0.0/CHANGELOG.md" and method == "GET"
    assert not any(k.lower() == "authorization" for k in headers)
    assert max_body == registry.MAX_FILE


def test_raw_file_errors_are_registry_errors(monkeypatch):
    monkeypatch.setattr(registry, "_request", lambda url, *a, **kw: registry._Response(503, {}, b"", url))
    with pytest.raises(RegistryError) as err:
        GitHub().raw_file("o/r", "v1.0.0", "CHANGELOG.md")
    assert "raw.githubusercontent" not in str(err.value) and not isinstance(err.value, TooLarge)
