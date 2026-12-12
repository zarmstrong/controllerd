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
docs/ or in the top-level README.md) is an error (exit 1). So is any Markdown
form beyond the plain ones the docs use: [text](target) links with a bare
target on one line, ``` fences and one-line `code` spans. Titles, <...>
targets, reference-style links, ```` or ~~~ fences and raw HTML links in
docs/ are refused rather than parsed, so what's checked is what GitHub
renders. --check only checks, writing nothing. Standard library only.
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

# The one link form the docs use: [text](target) or ![alt](target), with a
# bare target (no title, no <...>, no spaces) on one line. Anything else that
# looks like a link is refused (unsupported()), never guessed at: the checker
# and the wiki rewrite would otherwise disagree with GitHub's renderer.
LINK = re.compile(r"(!?\[[^\]]*\]\()([^)\s<>]+)(\))")
# The one code fence form: exactly three backticks (plus a language).
# Bare, or with a plain language name: ```bash. Any other line starting
# with ``` (```bash```, ```` ``` x ````) is refused, not guessed at.
FENCE = re.compile(r"^```[\w+.-]*[ \t]*$")
OTHER_FENCE = re.compile(r"^(````|~~~)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
# An inline code span: a run of backticks, then the same run again, within
# one paragraph (it may wrap onto the next line). GitHub renders no link
# inside one, so links there are examples: neither checked nor rewritten.
# The opening and closing runs must be the same length and not part of a
# longer run (no backtracking to a shorter one), as in GFM.
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.S)
REF_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:")
# A setext underline or thematic break (`---`, `===`, `***`): refused, and a
# block boundary either way.
RULE_LINE = re.compile(r"^ {0,3}(?:=+|-+|\*+|_+)[ \t]*$")
BLOCK_START = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#{1,6}\s|>|\|)")
# Any raw HTML tag: refused in docs/ (the wiki rewrite doesn't touch HTML,
# and a tag may span lines). In the top-level README the href/src values are
# checked, however quoted, across the lines of a paragraph.
HTML_TAG = re.compile(r"(?<!\\)<[a-z][\w-]*(?=[\s/>]|$)", re.I | re.M)
HTML_ATTR = re.compile(r"""\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>"']+))""", re.I)
SUPPORTED = ("use a plain [text](page.md) link (no title, no <...>, on one line), "
             "a plain ``` fence and closed `code` spans")

Spans = List[Tuple[int, int]]


def prose_lines(text: str) -> List[Tuple[int, str, Spans]]:
    """(line number, line, code spans) of every line outside fenced code
    blocks. Code spans are found per paragraph (lines up to a blank line or
    a fence), so a span that wraps onto the next line is masked on both."""
    result: List[Tuple[int, str, Spans]] = []
    block: List[Tuple[int, str]] = []

    def flush():
        if not block:
            return
        joined = "\n".join(line for _, line in block)
        starts, pos = [], 0
        for _, line in block:
            starts.append(pos)
            pos += len(line) + 1
        for i, (n, line) in enumerate(block):
            lo, hi = starts[i], starts[i] + len(line)
            spans = [(max(s, lo) - lo, min(e, hi) - lo) for s, e in
                     (m.span() for m in CODE_SPAN.finditer(joined)) if s < hi and e > lo]
            result.append((n, line, spans))
        block.clear()

    fenced = False
    for n, line in enumerate(text.split("\n"), 1):
        # Inside a block only a bare ``` closes it (a ```python line there is
        # content, and fence_problems() refuses it).
        if (line.strip() == "```") if fenced else FENCE.match(line.strip()):
            flush()
            fenced = not fenced
            continue
        if fenced:
            continue
        if not line.strip():
            flush()
            result.append((n, line, []))
        else:
            # A list item, heading, quote or table row starts a new block:
            # a code span never runs across block boundaries.
            if RULE_LINE.match(line):
                flush()
                result.append((n, line, []))
                continue
            if BLOCK_START.match(line):
                flush()
            block.append((n, line))
            if HEADING.match(line):
                flush()  # a heading is a block of its own line
    flush()
    return result


def fence_lines(text: str) -> List[Tuple[int, str]]:
    """(line number, line) of every fence marker and line inside a block."""
    inside = {n for n, _ in outside_fences(text)}
    return [(n, line) for n, line in enumerate(text.split("\n"), 1) if n not in inside]


def fence_problems(text: str) -> List[Tuple[int, str]]:
    """(line number, why) for each line inside a code block that starts with
    backticks but isn't the bare ``` that closes it, and each fence line
    indented four spaces or more (that's an indented code block's text, not
    a fence, outside a list): where such a line opens or closes a block
    differs between Markdown readers."""
    problems, fenced = [], False
    for n, line in enumerate(text.split("\n"), 1):
        stripped = line.strip()
        if stripped.startswith("```") and len(line) - len(line.lstrip(" \t")) >= 4:
            problems.append((n, "a ``` fence indented four spaces or more"))
        if fenced and stripped == "```":
            fenced = False
        elif fenced and stripped.startswith("```"):
            problems.append((n, "a ``` line inside a code block that doesn't close it"))
        elif not fenced and FENCE.match(stripped):
            fenced = True
    if fenced:
        problems.append((len(text.split("\n")), "a code block that never closes"))
    return problems


def _masked(line: str, spans: Spans) -> str:
    chars = list(line)
    for s, e in spans:
        chars[s:e] = " " * (e - s)
    return "".join(chars)


def prose_links(line: str, spans: Spans = ()):
    """The LINK matches of a line that lie outside its code spans."""
    for m in LINK.finditer(line):
        if not any(s <= m.start() < e for s, e in spans):
            yield m


def unsupported(line: str, spans: Spans = (), html: bool = False) -> Optional[str]:
    """Why a line (outside fences) uses a Markdown form the tool refuses, or
    None. html: raw <a>/<img> tags are allowed (the top-level README)."""
    if OTHER_FENCE.match(line.strip()):
        return "a ```` or ~~~ code fence"
    if line.strip().startswith("```") and not FENCE.match(line.strip()):
        return "a ``` line that isn't a plain fence (``` or ```lang)"
    heading = heading_problem(line)
    if heading:
        return heading
    if REF_DEF.match(line):
        return "a reference-style link definition"
    if RULE_LINE.match(line):
        return "a setext heading underline or a horizontal rule (use ## headings)"
    if "\\`" in line:  # an escape GitHub honours outside code; spans can't tell
        return "an escaped backtick"
    prose = _masked(line, spans)
    if "`" in prose:
        return "a `code` span that never closes"
    # Every "](" must belong to a plain link on this line: a title, a <...>
    # target, a target or text wrapped onto another line all fail this.
    plain = {m.start() + len(m.group(1)) - 2 for m in LINK.finditer(prose)}
    for m in re.finditer(r"\]\(", prose):
        if m.start() not in plain:
            return "a link that isn't a plain [text](target) on one line"
    if re.search(r"\]\[", prose):
        return "a reference-style link"
    if not html and HTML_TAG.search(prose):
        return "a raw HTML tag"
    return None


def rewrite_links(line: str, fn, spans: Spans = ()) -> str:
    """line with each link outside its code spans replaced by fn(match)."""
    out, last = [], 0
    for m in prose_links(line, spans):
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


def heading_text(heading: str) -> str:
    """A heading as slug() takes it: code spans' contents kept as they are.
    Other inline markup (emphasis, HTML) is refused by heading_problem()."""
    return heading


def heading_problem(line: str) -> Optional[str]:
    """Why a heading line uses markup the anchor rule doesn't model, or None:
    `*`, `_`, `<`, `!`, `\\` or `&` outside its code spans (GitHub drops emphasis
    and HTML from the anchor, so `## _Setup_` is #setup, not #_setup_)."""
    m = HEADING.match(line)
    if not m:
        return None
    prose = _masked(m.group(2), [s.span() for s in CODE_SPAN.finditer(m.group(2))])
    if re.search(r"[*_<!\\&]", prose):
        return "a heading with emphasis, HTML, escapes or entities outside `code`"
    return None


def outside_fences(text: str) -> List[Tuple[int, str]]:
    """(line number, line) of every line not inside a fenced code block."""
    lines, fenced = [], False
    for n, line in enumerate(text.split("\n"), 1):
        if (line.strip() == "```") if fenced else FENCE.match(line.strip()):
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
        original = result = slug(heading_text(m.group(2)))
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
            html = source.resolve() not in {p.resolve() for p in self.pages.values()}
            for n, why in fence_problems(text):
                problems.append(f"{shown(source)}:{n}: {why}: {SUPPORTED}")
            for n, line, spans in prose_lines(text):
                why = unsupported(line, spans, html=html)
                if why:
                    problems.append(f"{shown(source)}:{n}: {why}: {SUPPORTED}")
                    continue
                for m in prose_links(line, spans):
                    err = self.check_link(source.resolve(), m.group(2))
                    if err:
                        problems.append(f"{shown(source)}:{n}: {err}")
            if html:
                # Masked text with every line in place, so a tag that spans
                # lines is read whole; the line number is the attribute's.
                lines = text.split("\n")
                for n, line, spans in prose_lines(text):
                    lines[n - 1] = _masked(line, spans)
                for n, _ in fence_lines(text):
                    lines[n - 1] = ""
                masked = "\n".join(lines)
                for m in HTML_ATTR.finditer(masked):
                    err = self.check_link(source.resolve(), next(g for g in m.groups() if g is not None))
                    if err:
                        problems.append(f"{shown(source)}:{masked.count(chr(10), 0, m.start()) + 1}: {err}")
        return problems

    # -- the wiki --------------------------------------------------------------

    def rewrite(self, text: str, repo: str, ref: str) -> str:
        """A docs page's text as a wiki page."""
        lines = drop_title(text).split("\n")
        for n, line, spans in prose_lines("\n".join(lines)):
            lines[n - 1] = rewrite_links(
                line, lambda m: m.group(1) + self.wiki_target(m.group(2), repo, ref) + m.group(3), spans)
        return "\n".join(lines)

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
        for _, line, spans in prose_lines(self.texts[INDEX]):
            for m in prose_links(line, spans):
                path = m.group(2).partition("#")[0]
                if path in self.pages and path not in ordered:
                    ordered.append(path)
        return ordered + [p for p in self.pages if p not in ordered]

    def build(self, out: Path, repo: str, ref: str) -> List[str]:
        # Never rewrite text the checker refused: an unsupported form would
        # be published half-rewritten.
        problems = self.errors()
        if problems:
            raise SystemExit("\n".join(problems))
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
        print(f"{len(problems)} problem(s)", file=sys.stderr)
        return 1
    if args.check:
        print(f"{len(docs.pages)} pages, links OK")
        return 0
    written = docs.build(args.out, args.repo, args.ref)
    print(f"wrote {len(written)} files to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
