"""tools/build-wiki.py: the docs' links resolve, and the wiki build rewrites
them to wiki pages. Standard library and temp directories only."""

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("build_wiki", REPO / "tools" / "build-wiki.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bw = _load()


def test_every_link_in_the_docs_and_the_readme_resolves():
    docs = bw.Docs()
    assert docs.errors(extra=(REPO / "README.md",)) == []


def _docs(tmp_path, pages):
    d = tmp_path / "docs"
    (d / "images").mkdir(parents=True)
    (d / "images" / "shot.png").write_bytes(b"png")
    for name, text in pages.items():
        (d / name).write_text(text)
    return bw.Docs(d)


def test_broken_pages_anchors_and_images_are_reported(tmp_path):
    docs = _docs(tmp_path, {
        "README.md": "# Index\n\n[a](a.md) [gone](gone.md) [bad anchor](a.md#nope) [ok](a.md#how-it-works)\n",
        "a.md": "# Page A\n\n## How \"it\" works\n\n![img](images/shot.png) ![missing](images/none.png) [self](#nowhere)\n"
                "```\n[inside a fence](ignored.md)\n```\n",
    })
    errors = docs.errors()
    assert any("gone.md: no such file" in e for e in errors)
    assert any("a.md#nope: no heading #nope" in e for e in errors)
    assert any("images/none.png: no such file" in e for e in errors)
    assert any("#nowhere: no heading #nowhere" in e for e in errors)
    assert not any("ignored.md" in e or "how-it-works" in e or "shot.png" in e for e in errors)
    assert len(errors) == 4


def test_slugs_follow_githubs_heading_anchors():
    assert bw.slug('How "needs rebuild" is decided') == "how-needs-rebuild-is-decided"
    assert bw.slug("2. Create the data directory and `.env`") == "2-create-the-data-directory-and-env"
    assert bw.slug("Pull & build") == "pull--build"
    assert bw.anchors("# A\n## Same\n## Same\n```\n## Not a heading\n```\n") == {"a", "same", "same-1"}


def test_the_wiki_build_rewrites_links_to_wiki_pages(tmp_path):
    docs = bw.Docs()
    written = docs.build(tmp_path, "owner/repo", "main")
    assert "Home.md" in written and "Getting-started.md" in written and "_Sidebar.md" in written
    home = (tmp_path / "Home.md").read_text()
    assert not home.startswith("# ")  # the wiki shows the page name as the title
    assert "](Getting-started)" in home and ".md)" not in home
    guide = (tmp_path / "Getting-started.md").read_text()
    assert "](Troubleshooting#the-console-answers-503-and-docker-shows-it-unhealthy)" in guide
    assert "](images/login.png)" in guide and (tmp_path / "images" / "login.png").is_file()
    dev = (tmp_path / "Development.md").read_text()
    assert "](https://github.com/owner/repo/blob/main/AGENTS.md)" in dev
    sidebar = (tmp_path / "_Sidebar.md").read_text()
    assert sidebar.index("(Getting-started)") < sidebar.index("(Development)")


def test_links_inside_code_fences_are_left_alone(tmp_path):
    docs = _docs(tmp_path, {"README.md": "# Index\n\n[a](a.md)\n", "a.md": "# A\n"})
    text = "# T\n\n[a](a.md)\n```\n[a](a.md)\n```\n"
    assert docs.rewrite(text, "o/r", "main") == "[a](A)\n```\n[a](a.md)\n```\n"
