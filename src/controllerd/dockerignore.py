""".dockerignore matching, following Docker's patternmatcher (moby/patternmatcher).

Patterns are anchored at the context root; `*` and `?` stay within one path
segment, `**` crosses segments, a pattern that matches a directory excludes
everything below it, and `!pattern` re-includes. The last matching pattern
wins.
"""

from __future__ import annotations

import os
import re
from typing import List, Optional, Tuple

# Same set as moby's shouldEscape: "^" stays literal so "[^a]" keeps its meaning.
_ESCAPE = set(".+()|{}$")


def _compile(pattern: str) -> "re.Pattern[str]":
    out = "^"
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                i += 2
                if i < n and pattern[i] == "/":
                    i += 1  # "**/" is treated as "**"
                out += ".*" if i >= n else "(.*/)?"
                continue
            out += "[^/]*"
        elif ch == "?":
            out += "[^/]"
        elif ch == "\\" and i + 1 < n:
            i += 1
            out += re.escape(pattern[i])
        elif ch in _ESCAPE:
            out += "\\" + ch
        else:
            out += ch
        i += 1
    return re.compile(out + "$")


def _clean(pattern: str) -> str:
    p = os.path.normpath(pattern).replace(os.sep, "/")
    if len(p) > 1 and p.startswith("/"):
        p = p.lstrip("/") or "."
    return p


class DockerIgnore:
    def __init__(self, lines: List[str]) -> None:
        self.patterns: List[Tuple[bool, "re.Pattern[str]"]] = []
        lines = list(lines)
        if lines and lines[0].startswith("\ufeff"):
            lines[0] = lines[0][1:]  # docker strips a UTF-8 byte order mark
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negate = line.startswith("!")
            if negate:
                line = line[1:].strip()
                if not line:
                    continue
            try:
                self.patterns.append((negate, _compile(_clean(line))))
            except re.error:
                continue  # docker rejects the build; nothing sensible to match
        # Without "!" patterns an excluded directory can never be re-included.
        self.can_prune = not any(neg for neg, _ in self.patterns)

    @classmethod
    def load_file(cls, path: str) -> Optional["DockerIgnore"]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return cls(fh.read().splitlines())
        except OSError:
            return None

    @classmethod
    def load(cls, context_dir: str) -> Optional["DockerIgnore"]:
        return cls.load_file(os.path.join(context_dir, ".dockerignore"))


    def excluded(self, rel: str) -> bool:
        """rel: slash-separated path relative to the context root."""
        parts = rel.split("/")
        parents = ["/".join(parts[: i + 1]) for i in range(len(parts) - 1)]
        matched = False
        for negate, rx in self.patterns:
            if negate != matched:
                continue  # only an exclusion can unmatch, only an inclusion can match
            hit = bool(rx.match(rel)) or any(rx.match(p) for p in parents)
            if hit:
                matched = not negate
        return matched


def ignore_file_for(context: str, dockerfile: str) -> str:
    """The ignore file docker uses: <Dockerfile>.dockerignore next to the
    Dockerfile takes precedence over the context's .dockerignore."""
    specific = dockerfile + ".dockerignore"
    return specific if os.path.isfile(specific) else os.path.join(context, ".dockerignore")
