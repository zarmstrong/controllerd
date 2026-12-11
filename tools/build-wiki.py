#!/usr/bin/env python3
"""Build the GitHub wiki from docs/, and check the docs' links.

    tools/build-wiki.py OUT_DIR [--repo OWNER/NAME] [--ref main]
    tools/build-wiki.py --check

docs/ is the source of truth; the wiki is generated from it by
.github/workflows/wiki.yml on every push to main that touches docs/.

- Each docs/<name>.md becomes the wiki page named after its first-line
  `# Title` (spaces become dashes); docs/README.md becomes Home. The title
  line itself is dropped, since the wiki shows the page name as its title.
- Links to other pages (`configuration.md`, `configuration.md#strict-values`)
  become wiki page links; links outside docs/ (`../AGENTS.md`) become links to
  the file on GitHub; images under docs/images/ are copied as they are.
- _Sidebar.md lists the pages in the order docs/README.md links them;
  _Footer.md says where to edit.

Every relative link is checked: a missing page, image or heading anchor (in
docs/ or in the top-level README.md) is an error (exit 1). --check only
checks, writing nothing. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = REPO_ROOT / "docs"
INDEX = "README.md"
HOME = "Home"

# A markdown link or image target: ](target) with no spaces in the target,
# optionally followed by a title ("t", 't' or (t)), kept as it is.
LINK = re.compile(r"""(!?\[[^\]]*\]\()([^)\s]+)((?:\s+(?:"[^"]*"|'[^']*'|\([^)]*\)))?\s*\))""")
FENCE = re.compile(r"^(```|~~~)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
# An inline code span: a run of backticks, then the same run again. GitHub
# renders no link inside one, so links there are neither checked nor rewritten.
CODE_SPAN = re.compile(r"(`+)(?:.+?)\1")
# A reference-style link definition (`[c]: console.md "Title"`): the target
# of every `[text][c]` link, checked and rewritten like an inline one.
REF_DEF = re.compile(r"^( {0,3}\[[^\]]+\]:[ \t]*)([^\s<>]+)(.*)$")


def prose_links(line: str):
    """The link targets of a line: its LINK matches outside inline code
    spans, or the target of a reference definition. Each match has the same
    groups: what comes before the target, the target, what follows."""
    ref = REF_DEF.match(line)
    if ref:
        yield ref
        return
    spans = [m.span() for m in CODE_SPAN.finditer(line)]
    for m in LINK.finditer(line):
        if not any(start <= m.start() < end for start, end in spans):
            yield m


def rewrite_links(line: str, fn) -> str:
    """line with each link outside inline code spans replaced by fn(match)."""
    out, last = [], 0
    for m in prose_links(line):
        out.append(line[last:m.start()])
        out.append(fn(m))
        last = m.end()
    out.append(line[last:])
    return "".join(out)


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercased, markup and punctuation
    dropped (letters, digits, spaces, '-' and '_' kept), spaces to dashes."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # a link's text
    text = text.lower().replace("`", "")
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def outside_fences(text: str) -> List[Tuple[int, str]]:
    """(line number, line) of every line not inside a fenced code block."""
    lines, fenced = [], False
    for n, line in enumerate(text.split("\n"), 1):
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            lines.append((n, line))
    return lines


def anchors(text: str) -> set:
    """Every heading anchor GitHub gives a page. Repeats get -1, -2, ...,
    skipping any slug already taken, as github-slugger's BananaSlug.slug
    does (`Setup`, `Setup`, `Setup-1` -> setup, setup-1, setup-1-1)."""
    occurrences: Dict[str, int] = {}
    for _, line in outside_fences(text):
        m = HEADING.match(line)
        if not m:
            continue
        original = result = slug(m.group(2))
        while result in occurrences:
            occurrences[original] += 1
            result = f"{original}-{occurrences[original]}"
        occurrences[result] = 0
    return set(occurrences)


def shown(path: Path) -> str:
    """A path as error messages show it: relative to the repo when inside it."""
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


def drop_title(text: str) -> str:
    """A page's text as the wiki shows it: without the `# Title` line and
    the blank lines after it."""
    lines = text.split("\n")
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines = lines[1:]
    return "\n".join(lines)


def title_of(path: Path) -> str:
    first = path.read_text(encoding="utf-8").split("\n", 1)[0]
    if not first.startswith("# "):
        raise SystemExit(f"{shown(path)}: the first line must be '# Title'")
    return first[2:].strip()


def page_name(path: Path) -> str:
    """The wiki page a docs file becomes."""
    if path.name == INDEX:
        return HOME
    name = re.sub(r"[^\w\- ]", "", title_of(path)).strip()
    return re.sub(r"\s+", "-", name)


class Docs:
    def __init__(self, docs: Path = DOCS):
        self.docs = docs
        self.pages = {p.name: p for p in sorted(docs.glob("*.md"))}
        if INDEX not in self.pages:
            raise SystemExit(f"docs/{INDEX} is missing (it becomes the wiki's Home page)")
        self.names = {name: page_name(p) for name, p in self.pages.items()}
        taken: Dict[str, str] = {}
        for file, name in self.names.items():
            if name.lower() in taken:
                raise SystemExit(f"docs/{file} and docs/{taken[name.lower()]} would both be the wiki page {name}")
            taken[name.lower()] = file
        self.texts = {name: p.read_text(encoding="utf-8") for name, p in self.pages.items()}
        # Only anchors that exist both on GitHub's file view and on the wiki
        # page, which drops the `# Title` line (a link to the title's own
        # anchor, or to a heading whose -1 suffix the title caused, would
        # work in one place only).
        self.anchors = {name: anchors(text) & anchors(drop_title(text)) for name, text in self.texts.items()}

    # -- link checking ---------------------------------------------------------

    def check_link(self, source: Path, target: str) -> Optional[str]:
        """An error message for a broken relative link in source, or None."""
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("//"):
            return None  # absolute (https:, mailto:)
        path, _, anchor = target.partition("#")
        if not path:
            dest = source
        else:
            dest = (source.parent / path).resolve()
            if not dest.exists():
                return f"{target}: no such file"
        if anchor:
            if dest.suffix != ".md":
                return f"{target}: an anchor on a file that isn't markdown"
            if dest.parent == self.docs.resolve() and dest.name in self.anchors:
                known = self.anchors[dest.name]
            else:
                known = anchors(dest.read_text(encoding="utf-8"))
            if anchor not in known:
                return f"{target}: no heading #{anchor} in {dest.name}"
        return None

    def errors(self, extra: Tuple[Path, ...] = ()) -> List[str]:
        problems = []
        sources = [self.pages[n] for n in self.pages] + list(extra)
        for source in sources:
            text = source.read_text(encoding="utf-8")
            for n, line in outside_fences(text):
                for m in prose_links(line):
                    err = self.check_link(source.resolve(), m.group(2))
                    if err:
                        problems.append(f"{shown(source)}:{n}: {err}")
        return problems

    # -- the wiki --------------------------------------------------------------

    def rewrite(self, text: str, repo: str, ref: str) -> str:
        """A docs page's text as a wiki page."""
        out, fenced = [], False
        for line in drop_title(text).split("\n"):
            if FENCE.match(line.strip()):
                fenced = not fenced
            if not fenced:
                line = rewrite_links(line, lambda m: m.group(1) + self.wiki_target(m.group(2), repo, ref) + m.group(3))
            out.append(line)
        return "\n".join(out)

    def wiki_target(self, target: str, repo: str, ref: str) -> str:
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith(("//", "#")):
            return target
        path, hashmark, anchor = target.partition("#")
        if "/" not in path and path in self.names:
            return self.names[path] + hashmark + anchor
        if path.startswith("images/"):
            return target
        # Outside docs/: the file on GitHub.
        rel = (self.docs / path).resolve().relative_to(REPO_ROOT.resolve()).as_posix()
        kind = "tree" if (REPO_ROOT / rel).is_dir() else "blob"
        return f"https://github.com/{repo}/{kind}/{ref}/{rel}" + hashmark + anchor

    def order(self) -> List[str]:
        """Docs files in the order the index links them, then the rest."""
        ordered = [INDEX]
        for _, line in outside_fences(self.texts[INDEX]):
            for m in prose_links(line):
                path = m.group(2).partition("#")[0]
                if path in self.pages and path not in ordered:
                    ordered.append(path)
        return ordered + [p for p in self.pages if p not in ordered]

    def build(self, out: Path, repo: str, ref: str) -> List[str]:
        out.mkdir(parents=True, exist_ok=True)
        written = []
        for file, text in self.texts.items():
            target = out / f"{self.names[file]}.md"
            target.write_text(self.rewrite(text, repo, ref).rstrip("\n") + "\n", encoding="utf-8")
            written.append(target.name)
        images = self.docs / "images"
        if images.is_dir():
            shutil.copytree(images, out / "images", dirs_exist_ok=True)
            written += [f"images/{p.name}" for p in sorted(images.iterdir()) if p.is_file()]
        sidebar = ["**[controllerd](Home)**", ""]
        for file in self.order():
            if file != INDEX:
                sidebar.append(f"- [{title_of(self.pages[file])}]({self.names[file]})")
        (out / "_Sidebar.md").write_text("\n".join(sidebar) + "\n", encoding="utf-8")
        (out / "_Footer.md").write_text(
            f"Generated from [`docs/`](https://github.com/{repo}/tree/{ref}/docs) in the repository: "
            "edit the docs there, not here (every publish overwrites the wiki).\n", encoding="utf-8")
        return written + ["_Sidebar.md", "_Footer.md"]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build the GitHub wiki from docs/, and check the docs' links.")
    parser.add_argument("out", nargs="?", type=Path, help="directory to write the wiki pages to")
    parser.add_argument("--repo", default="zarmstrong/controllerd", help="OWNER/NAME, for links to files on GitHub")
    parser.add_argument("--ref", default="main", help="branch the links to files on GitHub point at")
    parser.add_argument("--check", action="store_true", help="only check the links, write nothing")
    args = parser.parse_args(argv)
    if not args.check and args.out is None:
        parser.error("OUT_DIR is required unless --check")
    docs = Docs()
    problems = docs.errors(extra=(REPO_ROOT / "README.md",))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        print(f"{len(problems)} broken link(s)", file=sys.stderr)
        return 1
    if args.check:
        print(f"{len(docs.pages)} pages, links OK")
        return 0
    written = docs.build(args.out, args.repo, args.ref)
    print(f"wrote {len(written)} files to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
