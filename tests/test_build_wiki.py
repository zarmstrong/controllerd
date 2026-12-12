"""tools/build-wiki.py: the docs' links resolve, and the wiki build rewrites
them to wiki pages. Standard library and temp directories only."""

import importlib.util

import pytest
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


def test_links_inside_inline_code_are_neither_rewritten_nor_checked(tmp_path):
    """Review r1: `[Configuration](configuration.md)` in an inline code span is
    an example to copy; the wiki must show it as written, and GitHub renders
    no link there, so it isn't checked either."""
    docs = _docs(tmp_path, {"README.md": "# Index\n\n[a](a.md)\n", "a.md": "# A\n"})
    text = "# T\n\nLink as `[a](a.md)` or ``[x](gone.md)``, like [a](a.md).\n"
    assert docs.rewrite(text, "o/r", "main") == "Link as `[a](a.md)` or ``[x](gone.md)``, like [a](A).\n"
    (tmp_path / "docs" / "b.md").write_text("# B\n\nWrite `[x](gone.md#nope)` like this.\n")
    assert bw.Docs(tmp_path / "docs").errors() == []


def test_the_published_development_page_keeps_its_link_example(tmp_path):
    bw.Docs().build(tmp_path, "owner/repo", "main")
    dev = (tmp_path / "Development.md").read_text()
    assert "`[Configuration](configuration.md)`" in dev


def test_the_wiki_workflow_publishes_the_default_branch_head():
    """Review r1: a delayed or re-run older run must not restore stale docs, so
    the workflow checks out the default branch's newest commit, not the
    triggering SHA."""
    wf = (REPO / ".github" / "workflows" / "wiki.yml").read_text()
    assert "ref: ${{ github.event.repository.default_branch }}" in wf
    assert "GITHUB_SHA" not in wf
    assert "cancel-in-progress: false" in wf


def test_the_layout_guide_says_self_updates_need_opt():
    """Review r1: the self-update helper mounts /opt only (ops.HELPER_VOLUMES),
    so the alternate-layout guide must say self-updates don't work there."""
    import sys
    sys.path.insert(0, str(REPO / "src"))
    from controllerd import ops

    assert "/opt:/opt" in ops.HELPER_VOLUMES
    text = (REPO / "docs" / "getting-started.md").read_text()
    guide = " ".join(" ".join(line.removeprefix(">") for line in text.split("\n")).split())
    assert "Self-updates need `/opt`." in guide
    assert "Update controllerd by hand in that layout" in guide


def _proxy_example(kind):
    import re
    text = (REPO / "docs" / "getting-started.md").read_text()
    blocks = re.findall(r"```" + kind + r"\n(.*?)```", text, re.S)
    assert len(blocks) == 1, kind
    return blocks[0]


def test_the_proxy_examples_follow_a_recreated_console_and_keep_the_port():
    """Review r2 (checked against real nginx, HAProxy and Caddy): a recreated
    console gets a new address, so each proxy must resolve it through Docker's
    DNS at run time; nginx must forward the Host with its port; Caddy needs a
    certificate source that works for a LAN-only name."""
    nginx = _proxy_example("nginx")
    assert "resolver 127.0.0.11" in nginx and "proxy_pass $controllerd;" in nginx
    assert "proxy_set_header Host $http_host;" in nginx and "Host $host;" not in nginx
    haproxy = _proxy_example("haproxy")
    assert "resolvers docker" in haproxy and "nameserver dns 127.0.0.11:53" in haproxy
    assert "tls internal" in _proxy_example("caddy")


def test_the_screenshot_recipe_keeps_every_command_off_the_live_stack():
    """Review r3 (recipe run for real: the dashboard shows the copy, a check
    fails at `docker compose config`): set-password gets the scratch settings
    too, and the console is pointed away from the live compose dir, repos and
    Docker socket."""
    text = (REPO / "docs" / "development.md").read_text()
    recipe = text[text.index("### Screenshots"):]
    for setting in ("CONTROLLERD_DATA_DIR=<scratch>/data", "CONTROLLERD_COMPOSE_DIR=<scratch>/compose",
                    "CONTROLLERD_REPO_ROOT=<scratch>/repos", "CONTROLLERD_CHECK_INTERVAL=0",
                    "DOCKER_HOST=unix://<scratch>/no-docker.sock"):
        assert setting in recipe, setting
    # Review r4: inherited CONTROLLERD_* variables win over the env file, so
    # the commands run through `env -i` with only the scratch settings.
    wrapper = recipe.index('env -i HOME="$HOME" PATH="$PATH" CONTROLLERD_ENV_FILE=<scratch>/env')
    assert wrapper < recipe.index("scratch bin/controllerd set-password")
    assert wrapper < recipe.index("scratch PYTHONPATH=src .venv/bin/python -m controllerd serve")
    assert "export CONTROLLERD_ENV_FILE" not in recipe
    assert "so no action can reach the live stack" not in text


def test_anchors_must_exist_on_the_wiki_page_too(tmp_path):
    """Review r4: the wiki drops the `# Title` line, so a link to the title's
    anchor (or to a heading whose -1 suffix only the title caused) would work
    on GitHub's file view and break on the wiki: the check refuses both."""
    docs = _docs(tmp_path, {
        "README.md": "# Index\n\n[t](b.md#page-b) [dup](a.md#setup-1) [ok](a.md#more) [both](a.md#setup)\n",
        "a.md": "# Setup\n\n## Setup\n\n## More\n",
        "b.md": "# Page B\n\nText.\n",
    })
    errors = docs.errors()
    assert any("b.md#page-b: no heading" in e for e in errors)
    assert any("a.md#setup-1: no heading" in e for e in errors)
    assert len(errors) == 2


def test_the_console_guide_counts_cards_and_names_the_dependency_effect():
    """Review r5: the tab counts and tiles count rows (a repo, an image
    reference), not services (web.page_context); and a source rebuild is an
    `up --build` without --no-deps, so image-only dependencies may be
    recreated (ops._check_dependencies allows them)."""
    import sys
    sys.path.insert(0, str(REPO / "src"))
    from controllerd import dockerctl
    import inspect

    up_build = inspect.getsource(dockerctl.Docker.up_build)
    assert '"--build"' in up_build and "--no-deps" not in up_build
    text = " ".join((REPO / "docs" / "console.md").read_text().split())
    assert "Each shows how many cards it holds" in text and "how many services it holds" not in text
    assert "The four tiles count cards" in text
    assert "registry images are left alone" not in text
    assert "registry-image services such as a database included" in text
    how = " ".join((REPO / "docs" / "how-it-works.md").read_text().split())
    assert "Compose may recreate such a dependency" in how


def test_a_link_inside_heading_code_is_literal_in_the_anchor():
    """Review r18: ## `[x](gone.md)` shows that text, so its anchor is
    #xgonemd, not #x."""
    assert bw.anchors("## `[x](gone.md)`\n## [Real](a.md) one\n") == {"xgonemd", "real-one"}


def test_heading_anchors_skip_slugs_already_taken():
    """Review r6: github-slugger gives `Setup`, `Setup`, `Setup-1` the
    anchors setup, setup-1 and setup-1-1."""
    assert bw.anchors("## Setup\n## Setup\n## Setup-1\n") == {"setup", "setup-1", "setup-1-1"}
    assert bw.anchors("## Setup-1\n## Setup\n## Setup\n") == {"setup-1", "setup", "setup-2"}


def test_the_cli_guide_says_confirmations_need_a_terminal():
    """Review r6: switch and pull ask only when stdin is a terminal
    (cli.cmd_switch / the pull path); without one they act at once."""
    cli_src = (REPO / "src" / "controllerd" / "cli.py").read_text()
    assert "if not args.yes and sys.stdin.isatty():" in cli_src
    assert "if sys.stdin.isatty() and not ask(" in cli_src
    text = " ".join((REPO / "docs" / "cli.md").read_text().split())
    assert "Asks first unless `--yes`." not in text
    assert "they act at once, as with `--yes`" in text


def test_the_guide_asks_for_a_compose_that_has_config_environment():
    """Review r7: compose_services() runs `docker compose config --environment`,
    which Compose added in v2.28.0 (cmd/compose/config.go), so the host CLI
    needs 2.28, not the 2.24 compose.yaml alone would need."""
    assert '"config", "--environment"' in (REPO / "src" / "controllerd" / "dockerctl.py").read_text()
    text = " ".join((REPO / "docs" / "getting-started.md").read_text().split())
    assert "with the Compose plugin**, v2.28 or newer" in text


# Owner decision after review r8 (option 1): the tool refuses every Markdown
# link or fence form beyond the plain ones the docs use, instead of parsing
# each one. These replace r4's titled-link and r6's reference-link tests
# (which asserted those forms were rewritten): the property they guarded, that
# such a link can't reach the wiki unchecked, now holds by refusal.

REFUSED = {
    "titled link": 'See [a](a.md "Page A").\n',
    "angle-bracket target": "See [a](<a.md>).\n",
    "target on the next line": "See [a](\na.md).\n",
    "text wrapped onto the next line": "See [Page\nA](a.md).\n",
    "reference-style link": "See [a][r].\n\n[r]: a.md\n",
    "reference definition with <target>": "[r]: <a.md>\n",
    "four-backtick fence": "````markdown\n```\n[a](a.md)\n````\n",
    "tilde fence": "~~~\n[a](a.md)\n~~~\n",
    "unclosed code span": "Run `controllerd status and [a](a.md).\n",
    "raw HTML link": '<a href="a.md">a</a>\n',
    # Review r9: any quoting, and any tag with an href/src.
    "raw HTML link, single quotes": "<a href='gone.md'>gone</a>\n",
    "raw HTML link, unquoted": "<a href=gone.md>gone</a>\n",
    "raw HTML image, spaced": '<img src = "gone.png">\n',
    "raw HTML other tag": '<source src="gone.mp4">\n',
    # Review r9: a ```lang line inside a block doesn't close it.
    "fence-looking line inside a block": "```text\n```python\n```\n\n[gone](gone.md)\n",
    "unclosed block": "```\n[gone](gone.md)\n",
    # Review r10: unequal backtick runs are no code span; a tag may span
    # lines; a placeholder like <time> is a tag GitHub hides.
    "unequal backtick runs": "``[gone](gone.md)`\n",
    "HTML tag over two lines": '<a\nhref="gone.md">gone</a>\n',
    "placeholder read as a tag": "Showing the check from <time>.\n",
    "emphasis in a heading": "## _Setup_\n\n[s](#setup)\n",
    # Review r11: a backtick in one list item doesn't pair with one in the
    # next; an entity in a heading changes GitHub's anchor.
    "backticks in separate list items": "- First `\n- [gone](gone.md)\n- Last `\n",
    "entity in a heading": "## A &amp; B\n",
    # Review r12: an escaped backtick isn't a code delimiter; a fence
    # indented four spaces is an indented code block's text.
    "escaped backticks": "\\`[gone](gone.md)\\`\n",
    "indented fence lines": "    ```\n\n[gone](gone.md)\n\n    ```\n",
    # Review r13: a setext underline ends a block, so backticks don't pair
    # across it.
    "setext heading between backticks": "Example `\n---\n[gone](gone.md)\n`\n",
    "horizontal rule": "Text.\n\n***\n",
    # Review r14: ```bash``` is inline code on GitHub, not a fence.
    "backticks in a fence's info string": "```bash```\n[gone](gone.md)\n```\n",
    # Review r15: a heading is a block of its own, so its backtick doesn't
    # pair with one in the paragraph below.
    "backtick in a heading pairing below": "## Example `\n[gone](gone.md)\n`\n",
    # Review r16: spans may not wrap at all (block boundaries such as `_ _ _`
    # or an indented code block can't then pair backticks across them).
    # Review r17: a definition inside a quote or a list item is one too.
    "reference definition in a quote": "> [guide]: a.md\n\n[guide]\n",
    "reference definition in a list item": "- [guide]: gone.md\n\n[guide]\n",
    # Review r18: the space after the colon is optional.
    "reference definition without a space": "> [guide]:gone.md\n\n[guide]\n",
    "backticks paired across a spaced rule": "Example `\n_ _ _\n[gone](gone.md)\n`\n",
    "backticks paired across an indented code block": "Example `\n\n    code\n[gone](gone.md) `\n",
    "code span wrapped onto the next line": "Run `docker compose\nup` now.\n",
}


@pytest.mark.parametrize("form", sorted(REFUSED))
def test_unusual_markdown_forms_are_refused(tmp_path, form):
    docs = _docs(tmp_path, {"README.md": "# Index\n\n[a](a.md)\n", "a.md": "# Page A\n\n" + REFUSED[form]})
    errors = docs.errors()
    assert errors and all("a.md:" in e for e in errors), errors
    assert any("use a plain [text](page.md) link" in e for e in errors), errors
    with pytest.raises(SystemExit):
        docs.build(tmp_path / "out", "o/r", "main")


def test_plain_forms_still_pass_and_wrapped_code_spans_stay_examples(tmp_path):
    docs = _docs(tmp_path, {
        "README.md": "# Index\n\n[a](a.md) ![shot](images/shot.png)\n",
        # Review r16: code spans must close on their line (a wrapped one is
        # refused, see REFUSED), so the example spans here are one-liners.
        "a.md": "# Page A\n\n## More\n\nWrite links as `[x](gone.md#nope)`, or as a\n"
                "``[y](also-gone.md) example`` that doesn't wrap. See [More](#more).\n\n"
                "```bash\necho '[z](gone.md)'\n```\n",
    })
    assert docs.errors() == []
    out = docs.rewrite(docs.texts["a.md"], "o/r", "main")
    assert "`[x](gone.md#nope)`" in out and "``[y](also-gone.md) example``" in out
    assert "[More](#more)" in out and "echo '[z](gone.md)'" in out


def test_the_readme_may_use_html_images_and_they_are_checked(tmp_path):
    docs = _docs(tmp_path, {"README.md": "# Index\n", "a.md": "# A\n"})
    readme = tmp_path / "README.md"
    readme.write_text('<img src="docs/images/shot.png">\n<img src="art/none.png">\n'
                      "<img src='art/single.png'>\n<a href=art/bare.md>x</a>\n")
    errors = docs.errors(extra=(readme,))
    assert len(errors) == 3, errors
    assert all(any(name in e for e in errors) for name in ("art/none.png", "art/single.png", "art/bare.md"))


def test_a_lang_line_inside_a_block_stays_code(tmp_path):
    """Review r9: only a bare ``` closes a block, so the anchors and the
    rewrite treat what follows a ```python line inside it as code."""
    assert bw.anchors("```text\n```python\n# not a heading\n```\n## Real\n") == {"real"}


def test_escaped_placeholders_and_code_in_headings_pass(tmp_path):
    """Review r10: `\\<time>` is text, and a heading's `code` keeps its
    underscores in the anchor, as on GitHub."""
    docs = _docs(tmp_path, {
        "README.md": "# Index\n\n[a](a.md#controllerd_data_dir)\n",
        "a.md": "# A\n\n## `CONTROLLERD_DATA_DIR`\n\nFrom \\<time>.\n",
    })
    assert docs.errors() == []


def test_the_readme_html_check_reads_tags_over_several_lines(tmp_path):
    docs = _docs(tmp_path, {"README.md": "# Index\n", "a.md": "# A\n"})
    readme = tmp_path / "README.md"
    readme.write_text('<p>\n<img src=\n  "art/none.png">\n</p>\n')
    errors = docs.errors(extra=(readme,))
    assert len(errors) == 1 and "README.md:2: art/none.png: no such file" in errors[0]


def test_the_guide_says_build_sh_needs_the_default_project():
    """Review r15: build.sh runs a plain `docker compose` in /opt/docker."""
    assert "docker compose up -d --build controllerd" in (REPO / "build.sh").read_text()
    text = " ".join((REPO / "docs" / "getting-started.md").read_text().split())
    assert "If you start the stack with `-p` or `-f` options, run the same command with them instead" in text


def test_the_console_guide_names_which_buttons_refuse_before_a_job():
    """Review r17: only the repo and image actions refuse before queuing
    (web.api_repo / api_image_pull call target_refusal); a check and update
    all start a job that ends refused; summarize isn't gated."""
    web = (REPO / "src" / "controllerd" / "web.py").read_text()
    assert web.count("refused = console.target_refusal()") == 2
    text = " ".join((REPO / "docs" / "console.md").read_text().split())
    assert "every button answers with the refusal" not in text
    assert "start a job that ends refused" in text and "**Summarize** still works" in text
