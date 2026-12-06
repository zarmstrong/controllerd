""".dockerignore matching: a port of Docker's moby/patternmatcher.

Follows ignorefile.ReadAll (BOM, comments, cleaning) and PatternMatcher
(MatchesOrParentMatches with the exact / prefix / suffix / regexp match types
of Pattern.compile), so a path counts as excluded exactly when docker would
leave it out of the build context.
"""

from __future__ import annotations

import os
import posixpath
import re
from typing import List, Optional

from .fsutil import read_text

_ESCAPE = set(".+()|{}$")  # moby's shouldEscape: regexp-special, not filepath.Match-special

EXACT, PREFIX, SUFFIX, REGEXP = "exact", "prefix", "suffix", "regexp"


def _clean(p: str) -> str:
    """Go's filepath.Clean for slash paths."""
    if p == "":
        return "."
    cleaned = posixpath.normpath(p)
    if cleaned.startswith("//"):
        cleaned = "/" + cleaned.lstrip("/")
    return cleaned


def read_patterns(lines: List[str]) -> List[str]:
    """ignorefile.ReadAll."""
    out: List[str] = []
    for n, line in enumerate(lines):
        if n == 0 and line.startswith("\ufeff"):
            line = line[1:]
        if line.startswith("#"):  # only at column 0, before trimming
            continue
        pattern = line.strip()
        if not pattern:
            continue
        invert = pattern[0] == "!"
        if invert:
            pattern = pattern[1:].strip()
        if pattern:
            pattern = _clean(pattern)
            if len(pattern) > 1 and pattern[0] == "/":
                pattern = pattern[1:]
        out.append("!" + pattern if invert else pattern)
    return out


# Go's regexp (RE2) understands POSIX classes inside brackets; Python's re
# doesn't, so they are spelled out.
_POSIX = {
    "alnum": "0-9A-Za-z", "alpha": "A-Za-z", "ascii": "\\x00-\\x7f", "blank": "\\t ",
    "cntrl": "\\x00-\\x1f\\x7f", "digit": "0-9", "graph": "!-~", "lower": "a-z", "print": " -~",
    "punct": "!-/:-@\\[-`{-~", "space": "\\t\\n\\v\\f\\r ", "upper": "A-Z", "word": "0-9A-Za-z_",
    "xdigit": "0-9A-Fa-f",
}


def _posix_classes(reg: str) -> str:
    out, i, in_class = [], 0, False
    while i < len(reg):
        ch = reg[i]
        if ch == "\\" and i + 1 < len(reg):
            out.append(reg[i:i + 2])
            i += 2
            continue
        if in_class and reg.startswith("[:", i):
            end = reg.find(":]", i + 2)
            name = reg[i + 2:end] if end > 0 else ""
            if name in _POSIX:
                out.append(_POSIX[name])
                i = end + 2
                continue
        if ch == "[" and not in_class:
            in_class = True
            out.append(ch)
            i += 1
            if i < len(reg) and reg[i] == "^":
                out.append("^")
                i += 1
            if i < len(reg) and reg[i] == "]":
                out.append("\\]")  # a leading "]" is literal
                i += 1
            continue
        if ch == "]" and in_class:
            in_class = False
        out.append(ch)
        i += 1
    return "".join(out)


# Matching runs the translated pattern as an NFA, in time linear in the
# path: Python's backtracking regex takes exponential time on patterns like
# "a*a*a*...b", which would stall the console (holding the GIL).
_DIRS, _ALL, _STAR, _ONE, _LIT, _CLASS = range(6)


def _tokens(reg: str) -> list:
    """The pieces of a translated pattern ("^" + body, as _compile builds it)."""
    out: list = []
    i, n = 1, len(reg)  # past "^"
    while i < n:
        if reg.startswith("(.*/)?", i):
            out.append((_DIRS, None))
            i += 6
        elif reg.startswith(".*", i):
            out.append((_ALL, None))
            i += 2
        elif reg.startswith("[^/]*", i):
            out.append((_STAR, None))
            i += 5
        elif reg.startswith("[^/]", i):
            out.append((_ONE, None))
            i += 4
        elif reg[i] == "\\" and i + 1 < n:
            esc = reg[i:i + 2]
            out.append((_LIT, esc[1]) if not esc[1].isalnum() else (_CLASS, re.compile(esc)))
            i += 2
        elif reg[i] == "[":
            j = i + 1
            if j < n and reg[j] == "^":
                j += 1
            while j < n and reg[j] != "]":
                j += 2 if reg[j] == "\\" else 1
            if j >= n:
                raise re.error("unterminated character class")
            out.append((_CLASS, re.compile(reg[i:j + 1])))
            i = j + 1
        else:
            out.append((_LIT, reg[i]))
            i += 1
    return out


def _run(tokens: list, s: str) -> bool:
    """Whether tokens match all of s (an NFA simulation, no backtracking)."""
    end = len(tokens)

    def close(states: set) -> set:
        todo = list(states)
        while todo:
            st = todo.pop()
            if isinstance(st, int) and st < end and tokens[st][0] in (_DIRS, _ALL, _STAR) and st + 1 not in states:
                states.add(st + 1)  # these may match nothing
                todo.append(st + 1)
        return states

    cur = close({0})
    for ch in s:
        nxt: set = set()
        for st in cur:
            if isinstance(st, tuple):  # inside "(.*/)?": any characters, then a "/"
                if ch != "\n":  # "." (Go's, like Python's) stops at a newline
                    nxt.add(st)
                if ch == "/":
                    nxt.add(st[1] + 1)
                continue
            if st == end:
                continue
            kind, arg = tokens[st]
            if kind == _LIT:
                if ch == arg:
                    nxt.add(st + 1)
            elif kind == _ONE:
                if ch != "/":
                    nxt.add(st + 1)
            elif kind == _CLASS:
                if arg.fullmatch(ch):
                    nxt.add(st + 1)
            elif kind == _STAR:
                if ch != "/":
                    nxt.add(st)
            elif kind == _ALL:
                if ch != "\n":
                    nxt.add(st)
            elif kind == _DIRS:
                if ch != "\n":
                    nxt.add(("d", st))
                if ch == "/":
                    nxt.add(st + 1)
        if not nxt:
            return False
        cur = close(nxt)
    return end in cur


class _Pattern:
    def __init__(self, cleaned: str, exclusion: bool) -> None:
        self.cleaned = cleaned
        self.exclusion = exclusion
        self.kind, self.regexp = self._compile(cleaned)

    @staticmethod
    def _compile(pattern: str):
        """Pattern.compile: the match type follows from the wildcards used."""
        reg = "^"
        kind = EXACT
        i, n, it = 0, len(pattern), 0
        while i < n:
            ch = pattern[i]
            i += 1
            if ch == "*":
                if i < n and pattern[i] == "*":
                    i += 1
                    if i < n and pattern[i] == "/":
                        i += 1  # "**/" is treated as "**"
                    if i >= n:
                        if kind == EXACT:
                            kind = PREFIX
                        else:
                            reg += ".*"
                            kind = REGEXP
                    else:
                        reg += "(.*/)?"
                        kind = REGEXP
                    if it == 0:
                        kind = SUFFIX
                else:
                    reg += "[^/]*"
                    kind = REGEXP
            elif ch == "?":
                reg += "[^/]"
                kind = REGEXP
            elif ch in _ESCAPE:
                reg += "\\" + ch
            elif ch == "\\":
                if i < n:
                    reg += "\\" + pattern[i]
                    i += 1
                    kind = REGEXP
                else:
                    reg += "\\\\"
            elif ch in "[]":
                reg += ch
                kind = REGEXP
            else:
                reg += ch
            it += 1
        if kind == REGEXP:
            body = _posix_classes(reg)
            re.compile(body + "$")  # what docker rejects (re.error) is dropped as before
            return kind, _tokens(body)
        return kind, None

    def match(self, path: str) -> bool:
        if self.kind == EXACT:
            return path == self.cleaned
        if self.kind == PREFIX:
            return path.startswith(self.cleaned[:-2])
        if self.kind == SUFFIX:
            suffix = self.cleaned[2:]
            if path.endswith(suffix):
                return True
            return suffix[:1] == "/" and path == suffix[1:]
        return _run(self.regexp, path)


class DockerIgnore:
    def __init__(self, lines: List[str]) -> None:
        self.patterns: List[_Pattern] = []
        for raw in read_patterns(list(lines)):
            p = _clean(raw.strip())  # PatternMatcher.New
            exclusion = p.startswith("!")
            if exclusion:
                if len(p) == 1:
                    continue  # docker rejects the file; nothing sensible to match
                p = p[1:]
            try:
                self.patterns.append(_Pattern(p, exclusion))
            except re.error:
                continue  # docker rejects the build; nothing sensible to match
        # Without "!" patterns an excluded directory can never be re-included.
        self.can_prune = not any(p.exclusion for p in self.patterns)

    @classmethod
    def load_file(cls, path: str) -> Optional["DockerIgnore"]:
        text = read_text(path)  # None for a FIFO or device: opening could block
        return None if text is None else cls(text.split("\n"))

    @classmethod
    def load(cls, context_dir: str) -> Optional["DockerIgnore"]:
        return cls.load_file(os.path.join(context_dir, ".dockerignore"))

    def excluded(self, rel: str) -> bool:
        """MatchesOrParentMatches; rel is slash-separated, relative to the context."""
        rel = _clean(rel)
        parent = posixpath.dirname(rel) or "."
        dirs = parent.split("/")
        matched = False
        for p in self.patterns:
            if p.exclusion != matched:
                continue  # only an exclusion can unmatch, only an inclusion can match
            hit = p.match(rel)
            if not hit and parent != ".":
                hit = any(p.match("/".join(dirs[: i + 1])) for i in range(len(dirs)))
            if hit:
                matched = not p.exclusion
        return matched


def ignore_file_for(context: str, dockerfile: str) -> str:
    """The ignore file docker uses: <Dockerfile>.dockerignore next to the
    Dockerfile takes precedence over the context's .dockerignore."""
    specific = dockerfile + ".dockerignore"
    return specific if os.path.isfile(specific) else os.path.join(context, ".dockerignore")
