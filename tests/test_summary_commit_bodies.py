"""AI summaries read commit message bodies, not just subjects.

A `fix!:` commit's subject only says that something breaks; its body (and
its BREAKING CHANGE footer) says what. With subjects alone the model could
only answer "marked breaking, the changelog doesn't say what changed".
"""

import json
import shutil
import subprocess

import pytest

from controllerd import engine, gitrepo, images, summary
from controllerd.gitrepo import Git

from conftest import Upstream, git
from test_ai_summary import ai, changelog, image_row, model, repo_row  # noqa: F401 - fixtures
from test_images import radarr_setup

BREAKING = ("fix!: bound console sign-in attempts (#30)\n\n"
            "Sign-in limits reserve attempts before the password check.\n\n"
            "BREAKING CHANGE: IPv6 clients in the same /64 now share one sign-in limit.")


def test_git_log_keeps_the_newest_bodies(tmp_path):
    up = Upstream(tmp_path)
    clone = up.clone(tmp_path / "clone")
    up.push("app/a", "1", BREAKING)
    up.push("app/b", "2", "chore: no body")
    up.push("app/c", "3", "feat: tabs\n\n## Not a heading of ours\n\nfield\x1fseparator inside")
    git(clone, "fetch", "-q")
    log = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=2)
    assert [c["subject"] for c in log] == ["feat: tabs", "chore: no body", "fix!: bound console sign-in attempts (#30)"]
    assert log[0]["body"] == "## Not a heading of ours\n\nfield\x1fseparator inside"
    assert log[1]["body"] == ""  # read, and empty (r2: no key means not read)
    assert "body" not in log[2]  # older than the newest 2: not read
    assert all(isinstance(c["time"], int) and len(c["sha"]) == 40 for c in log)
    # Without bodies the records are what they always were.
    assert [set(c) for c in Git(str(clone)).log("HEAD..origin/main")] == [{"sha", "subject", "author", "time"}] * 3
    full = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=engine.INCOMING_BODIES)
    assert full[2]["body"].endswith("share one sign-in limit.")


def test_bodies_with_separator_bytes_keep_every_line(tmp_path):
    # r1: a body holding the record separator lost its footer, or with field
    # separators after it made int() raise and abort the whole check.
    up = Upstream(tmp_path)
    clone = up.clone(tmp_path / "clone")
    up.push("app/a", "1", "fix!: routine\n\nRoutine fix.\x1e\nBREAKING CHANGE: remove v1\n\x1ex\x1fy\x1fz\x1fnot-a-number")
    up.push("app/b", "2", "feat: next\n\nplain \x1e body")
    git(clone, "fetch", "-q")
    log = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=5)
    assert [c["subject"] for c in log] == ["feat: next", "fix!: routine"]
    assert "BREAKING CHANGE: remove v1" in log[1]["body"] and log[1]["body"].endswith("not-a-number")
    assert log[0]["body"] == "plain \x1e body"


def push_file_message(up, rel, text):
    """A commit whose message is too long for -m."""
    msg = up.seed.parent / "msg"
    msg.write_text(text, encoding="utf-8")
    (up.seed / rel).parent.mkdir(parents=True, exist_ok=True)
    (up.seed / rel).write_text(rel)
    git(up.seed, "add", rel)
    git(up.seed, "commit", "-q", "--cleanup=verbatim", "-F", str(msg))
    git(up.seed, "push", "-q", "origin", up.branch)


def recorded_sizes(monkeypatch):
    sizes = []
    real_out = Git.out

    def out(self, *args, **kw):
        res = real_out(self, *args, **kw)
        sizes.append(len(res))
        return res

    monkeypatch.setattr(Git, "out", out)
    return sizes


def test_a_huge_body_is_not_read(tmp_path, monkeypatch):
    # r1: bodies were cut only after git's whole output was read. r2: git's
    # column-based cut let newlines and zero-width characters through.
    up = Upstream(tmp_path)
    clone = up.clone(tmp_path / "clone")
    push_file_message(up, "app/a", "feat: huge\n\n" + "word " * 400000)  # 2 MB
    push_file_message(up, "app/b", "feat: lines\n\n" + "\n" * 400000 + "x")  # no columns at all
    push_file_message(up, "app/c", "feat: marks\n\nx" + "\u0301" * 400000)  # combining: zero width
    git(clone, "fetch", "-q")
    sizes = recorded_sizes(monkeypatch)
    log = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=5)
    assert max(sizes) < 64 * 1024  # the behaviour first: nothing huge was read
    assert [c["body"] for c in log] == [gitrepo.BODY_TOO_LONG] * 3


def test_bodies_are_cut_by_characters_and_say_so(tmp_path, monkeypatch):
    # r2: git cut wide (CJK) text by columns, under BODY_CHARS characters,
    # so the footer was lost with no "(cut short)".
    up = Upstream(tmp_path)
    clone = up.clone(tmp_path / "clone")
    push_file_message(up, "app/a", "fix!: wide\n\n" + "変" * 1100 + "\n\nBREAKING CHANGE: remove v1")
    push_file_message(up, "app/b", "fix!: long\n\n" + "変" * 5000 + "\n\nBREAKING CHANGE: gone")
    git(clone, "fetch", "-q")
    sizes = recorded_sizes(monkeypatch)
    long, wide = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=5)
    assert wide["body"].endswith("BREAKING CHANGE: remove v1")
    assert long["body"].endswith("(cut short)") and long["body"].startswith("変" * 100)
    assert len(long["body"]) < gitrepo.BODY_CHARS + 20 and max(sizes) < 3 * gitrepo.BODY_MAX_BYTES


def test_signed_commits_keep_their_bodies_with_show_signature_on(tmp_path):
    # r3: with log.showSignature, git printed each signature check ahead of
    # the sha, and the record was dropped.
    if not shutil.which("ssh-keygen"):
        pytest.skip("needs ssh-keygen to sign a commit")
    key = tmp_path / "key"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    up = Upstream(tmp_path)
    clone = up.clone(tmp_path / "clone")
    (up.seed / "app" / "s").write_text("s")
    git(up.seed, "add", "app/s")
    git(up.seed, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}", "commit", "-q", "-S",
        "-m", "fix!: signed", "-m", "BREAKING CHANGE: signed footer")
    git(up.seed, "push", "-q", "origin", up.branch)
    git(clone, "fetch", "-q")
    git(clone, "config", "log.showSignature", "true")
    [commit] = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=5)
    assert commit["body"] == "BREAKING CHANGE: signed footer"


def test_a_failed_body_read_leaves_them_unread_not_a_failed_check(tmp_path, monkeypatch):
    up = Upstream(tmp_path)
    clone = up.clone(tmp_path / "clone")
    up.push("app/a", "1", BREAKING)
    git(clone, "fetch", "-q")

    def broken(self, shas):
        raise gitrepo.GitError("git cat-file: broken")

    monkeypatch.setattr(Git, "bodies", broken)
    [commit] = Git(str(clone)).log("HEAD..origin/main", limit=10, bodies=5)
    assert commit["subject"].startswith("fix!:") and "body" not in commit


def test_long_bodies_are_cut_and_say_so():
    body = gitrepo.clip_body("x" * (gitrepo.BODY_CHARS + 500))
    assert body.endswith("(cut short)") and len(body) < gitrepo.BODY_CHARS + 20
    assert gitrepo.clip_body("  short  ") == "short"


def test_incoming_bodies_reach_the_model_indented(ai):  # noqa: F811
    ai.ai_summarize_repos = True
    subject, body = BREAKING.split("\n\n", 1)
    row = repo_row(incoming=[{"sha": "c" * 40, "subject": subject, "body": body + "\n\n## Fake section",
                              "author": "me", "time": 1}], behind=1)
    text = summary.source_text(ai, row, summary.INCOMING)
    assert f"- {subject}\n  Sign-in limits reserve" in text
    assert "  BREAKING CHANGE: IPv6 clients" in text
    assert "\n## Fake section" not in text and "\n  ## Fake section" in text
    # r2: a row from before bodies were kept (an old snapshot, summarized
    # before the next check) says its messages weren't read.
    old = summary.source_text(ai, repo_row(incoming=[{"sha": "c" * 40, "subject": subject, "author": "me", "time": 1}],
                                           behind=1), summary.INCOMING)
    assert "weren't read" in old
    assert old.endswith(f"{summary.UNREAD}\n- {subject}")


def test_commits_past_the_kept_bodies_are_said_to_be_subjects_only(ai):  # noqa: F811
    ai.ai_summarize_repos = True
    kept = engine.INCOMING_BODIES
    commits = [{"sha": f"{n:040x}", "subject": f"fix: change {n}", "author": "me", "time": 1,
                **({"body": "why" if n % 2 else ""} if n < kept else {})} for n in range(kept + 2)]
    text = summary.source_text(ai, repo_row(incoming=commits, behind=len(commits)), summary.INCOMING)
    assert text.count("weren't read") == 1
    note = summary.UNREAD
    assert text.count(note) == 1
    assert text.index(f"- fix: change {kept - 1}") < text.index(note) < text.index(f"- fix: change {kept}\n")
    # Fewer commits than that: no note.
    assert note not in summary.source_text(ai, repo_row(incoming=commits[:3], behind=3), summary.INCOMING)


def test_cached_image_changelogs_are_compiled_again_for_their_bodies():
    # A changelog compiled before bodies were kept has none: its key must change.
    assert images.CHANGELOG_FORMAT != "file2"
    docker, reg, gh = radarr_setup()
    [first] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    old = dict(first["changelog"], key=first["changelog"]["key"].replace(images.CHANGELOG_FORMAT, "file2", 1),
               commits=[{k: v for k, v in c.items() if k != "body"} for c in first["changelog"]["commits"]])
    calls = gh.calls
    [again] = images.check_images(docker, docker.compose_services(), previous=[dict(first, changelog=old)],
                                  registry=reg, github=gh)
    assert gh.calls > calls and any(c.get("body") for c in again["changelog"]["commits"])


def test_image_changelog_commits_carry_their_bodies(ai):  # noqa: F811
    docker, reg, gh = radarr_setup()
    [row] = images.check_images(docker, docker.compose_services(), registry=reg, github=gh)
    by_subject = {c["subject"]: c for c in row["changelog"]["commits"]}
    assert by_subject["first"]["body"] == "body" and by_subject["second"]["body"] == ""
    cl = changelog(commits=[{"sha": "a" * 40, "subject": "fix!: drop v1 API", "body": "BREAKING CHANGE: /v1 is gone",
                             "author": "dev", "url": ""}])
    text = summary.source_text(ai, image_row(changelog=cl), summary.CHANGELOG)
    assert "- fix!: drop v1 API\n  BREAKING CHANGE: /v1 is gone" in text


def test_the_prompt_asks_for_one_listing_per_change_and_reads_bodies():
    prompt = summary.system_prompt()
    assert "List each change once" in prompt and "BREAKING CHANGE:" in prompt
    assert "not a commit" in prompt


def test_a_warning_is_not_repeated_as_a_notable_change():
    got = summary.parse_answer(json.dumps({
        "notable": ["Bounds console sign-in attempts (#30)", "Tabs on the dashboard"],
        "breaking": ["IPv6 clients in one /64 share a sign-in limit (PR #30)"],
        "security": ["bounds console sign-in attempts (#30)"], "safe": "caution", "hint": "h"}))
    assert got["notable"] == ["Tabs on the dashboard"]
    assert got["security"] == ["bounds console sign-in attempts (#30)"]
