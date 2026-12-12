"""Credentials out of text (stage 4a; stdlib only, the bare CLI uses it).

One helper, clean(), for every place git's output or an error can end up:
GitError messages (gitrepo.py), the git output controllerd shows (commit
subjects and messages, remote URLs), job logs and summaries (jobs.py), the
console's pages and job APIs (web.py), notices (notify.py), AI requests
(summary.py) and the CLI's output (cli.py). Text already stored by an older
version (snapshot.json, jobs.json, job logs) is cleaned when it is shown,
never rewritten.

It removes:
- the user information of every URL, whatever the scheme and wherever it
  sits in the text: `scheme://user:password@host` and `scheme://token@host`
  become `scheme://***@host` (the user name goes too: a token is often the
  user name), also when the URL itself is percent-encoded
  (`https%3A%2F%2Fuser%3Apass%40host`). An `@` anywhere in what looks like
  the authority counts (malformed URLs included): everything up to the last
  one is removed, so a password with a raw `@` in it is gone too.
- the values of controllerd's own secrets (the Discord webhook URL, the
  GitHub token, the AI API key) as written and percent-encoded, registered
  through remember() when the settings are read (config.Settings), under
  the name of their setting. Registering a name replaces its values: the
  current ones are always redacted, however often a setting changed (no
  limit drops or refuses them); the values a name had before stay redacted
  too (an old key may still be in a log), the MAX_RETIRED most recently
  replaced ones, the oldest forgotten first.
  Values shorter than MIN_SECRET aren't: they would mangle ordinary text.
"""

from __future__ import annotations

import re
import threading
import urllib.parse
from typing import Dict, List, Optional, Sequence, Tuple

MASK = "***"  # what replaces a URL's user information
SECRET_MASK = "<redacted>"  # what replaces a known secret value
MIN_SECRET = 8
# Forms (a value as written and percent-encoded) of replaced values kept
# redacted; the current values of every name don't count against it.
MAX_RETIRED = 64

# A scheme and its separator, plain (`://`) or percent-encoded (`%3A%2F%2F`,
# also with only the colon encoded).
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*(://|%3[Aa]%2[Ff]%2[Ff]|%3[Aa]//)")
# Where an authority ends: in a plain URL a raw / ? # (or whitespace or a
# backslash); in an encoded one also an encoded / ? #. Quotes and <> don't
# end it: a password may hold them, and git's own messages put "<redacted>"
# where the password was ("http://user:<redacted>@host"). Erring this way
# removes too much, never too little.
_PLAIN_END = re.compile(r"[/?#\s\\]")
_ENCODED_END = re.compile(r"[/?#\s\\]|%2[Ff]|%3[Ff]|%23")
_AT = re.compile(r"@|%40")

_lock = threading.Lock()
_current: Dict[str, Tuple[str, ...]] = {}  # name -> the forms of its current values
_retired: List[str] = []  # forms of replaced values, oldest first (at most MAX_RETIRED)


def _forms(values: Sequence[Optional[str]]) -> Tuple[str, ...]:
    out: List[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        value = value.strip()
        if len(value) < MIN_SECRET:
            continue
        for form in (value, urllib.parse.quote(value, safe=""), urllib.parse.quote(value)):
            if form not in out:
                out.append(form)
    return tuple(out)


def remember(name: str, *values: Optional[str]) -> None:
    """name's values (a setting's: config.Settings) are redacted from now
    on, in this process, in place of the ones it had: those are kept
    redacted as retired (an old key may still be in a log), the newest
    MAX_RETIRED forms of them. A current value is never dropped."""
    forms = _forms(values)
    with _lock:
        old = _current.get(name, ())
        _current[name] = forms
        for form in old:
            if form in forms:
                continue
            if form in _retired:
                _retired.remove(form)  # moves to the newest end
            _retired.append(form)
        del _retired[:max(0, len(_retired) - MAX_RETIRED)]


def forget_all() -> None:
    """Drop every remembered value (tests)."""
    with _lock:
        _current.clear()
        _retired.clear()


def _secret_spans(text: str) -> List[Tuple[int, int]]:
    """Every occurrence of every known value, found in the original text,
    merged: values that overlap or share a part can't shield each other."""
    with _lock:
        known = set(_retired).union(*_current.values())
    spans = []
    for value in known:
        at = text.find(value)
        while at >= 0:
            spans.append((at, at + len(value)))
            at = text.find(value, at + 1)
    merged: List[List[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def _strip_userinfo(text: str) -> str:
    out = []
    pos = 0
    for m in _SCHEME.finditer(text):
        if m.start() < pos:
            continue  # inside an authority already handled
        start = m.end()
        end_re = _PLAIN_END if m.group(1) == "://" else _ENCODED_END
        stop = end_re.search(text, start)
        end = stop.start() if stop else len(text)
        ats = list(_AT.finditer(text, start, end))
        if not ats or ats[-1].start() == start:
            continue  # no user information (or an empty one)
        out.append(text[pos:start])
        out.append(MASK)
        pos = ats[-1].start()  # keeps the @ (or %40) and the host
    out.append(text[pos:])
    return "".join(out)


def clean(text) -> str:
    """text without URL user information or known secret values (see the
    module docstring). Anything that isn't a string is returned as is."""
    if not isinstance(text, str) or not text:
        return text
    spans = _secret_spans(text)
    if spans:
        parts, pos = [], 0
        for start, end in spans:
            parts.append(text[pos:start])
            parts.append(SECRET_MASK)
            pos = end
        parts.append(text[pos:])
        text = "".join(parts)
    if "@" in text or "%40" in text.upper():
        text = _strip_userinfo(text)
    return text


def clean_tree(value):
    """A copy of value (dicts, lists, tuples, strings: a snapshot, a job)
    with every string cleaned, for showing stored data (legacy entries an
    older version wrote verbatim). Dict keys are left as they are."""
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {k: clean_tree(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(clean_tree(v) for v in value)
    return value
