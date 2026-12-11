"""The adopted Compose target (stage 3c; stdlib only, the bare CLI uses it).

controllerd acts on one Compose target per data directory: a Docker daemon,
a project, a compose directory, an environment policy and a file selection.
`controllerd adopt` records which one in the data directory
(target-binding.json, with instance.json written once beside it), and every
check or action compares the target it would use now with that binding
first, under the run lock it already holds (Ops.target_gate):

- matched: as before;
- unbound (no binding yet, or the first adoption was undone), mismatched
  (a field differs), damaged (target-binding.json unreadable) or unverified
  (the target's inputs couldn't be read: Docker down, compose config
  failing, an include section the reader doesn't follow): actions refuse
  before any git or compose change, and checks are blocked (the owner's
  "narrow blocked checks" decision on issue #12): they read no repo (no git
  command, registry or GitHub request), save no check result and send no
  notice; they only report the verdict and ADOPT_HINT (the CLI exits 1; a
  console job ends refused and is recorded in the job history, as every
  job).

What is bound (the "inputs"; README.md, "Target binding"): the daemon ID
(`docker info`), the project (`config --format json`'s name), the
canonical compose directory, the environment mode and pass-through NAMES,
the file selection (CONTROLLERD_COMPOSE_FILES, or Compose's native
discovery: COMPOSE_FILE's entries, else the first default-named file in the
compose directory and its first override file) and its closure: each
file's top-level `include:` entries (read_includes: paths, env files and
project directories, resolved as compose-go's loader does, recursively,
bounded), the env files Compose interpolates with (COMPOSE_ENV_FILES, or
the default .env files, none with COMPOSE_DISABLE_ENV_FILE) and the
services' env_file paths. Paths, existence and type only: never a file's
contents, and from the environment only the four file-selection controls.

An include section the reader doesn't follow for certain (read_includes:
anchors, aliases, tags, merge keys, interpolation, block scalars, several
documents, tabs, unknown keys...) makes the inputs uncomputable
(BindingError naming the file and the construct): adopt refuses, and
checks and actions get "can't be verified". So does an include of a remote
reference (git or OCI: an unchanged ref or tag can select a file whose own
includes changed; controllerd doesn't fetch it).

Editing a compose file's contents changes nothing here (config hashes still
decide rebuilds); a change to the selection (another daemon, project,
directory, mode, pass-through names, files, include list or env-file set)
needs `controllerd adopt` again.

The evidence (the project's Compose-managed containers, running or not,
with both provenance labels) is shown by `adopt --show` and covered by its
digest, so a confirm can't apply what an older `--show` printed; it is not
compared afterwards.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import stat as _stat
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import store as _store
from .composeenv import (CONFIG_FILES_LABEL, INHERIT, ISOLATED, SERVICE_LABEL, WORKING_DIR_LABEL, ComposeTarget,
                         compose_pwd)

SCHEMA = 1
BINDING = "target-binding.json"
INSTANCE = "instance.json"
MAX_AT = 253402300799  # 9999-12-31T23:59:59Z: a binding's "at" past it is damaged (--show prints it)

# A binding's state, and how it was made.
BOUND, UNBOUND = "bound", "unbound"
CONFIRM, AUTO_LEGACY, UNDO = "confirm", "auto-legacy", "undo"
HOWS = (CONFIRM, AUTO_LEGACY, UNDO)

# What a check or action finds (Verdict.state).
MATCHED = "matched"
NOT_ADOPTED = "unbound"
MISMATCHED = "mismatched"
DAMAGED = "damaged"
UNVERIFIED = "unverified"

ADOPT, UNDO_ACTION = "adopt", "undo"

SHOW_HINT = "run `controllerd adopt --show`"
# A blocked check's hint: both forms of the command (on the host, and in the
# console's container).
ADOPT_HINT = ("run `controllerd adopt --show` (in a container: `docker exec -it controllerd controllerd adopt "
              "--show`) to review the target, then adopt it (`controllerd adopt --confirm <digest>`)")

# The file-selection controls: their values are stored (paths and flags);
# no other value from Compose's environment is ever kept, printed or hashed.
# Every one of them is taken ONLY from the environment controllerd hands
# compose (composeenv.environment for the configured mode): Compose's
# process environment wins over its env files (cmd/compose/compose.go
# setEnvWithDotEnv sets a COMPOSE_* name from them only when the process
# lacks it, and compose-go keeps the process value over a .env one), so a
# control set there is what Compose uses. `config --environment` (what
# Compose reports) only tells whether a control is set anywhere else: it
# prints project.Environment.Values() one K=V per line, unescaped
# (cmd/compose/config.go runEnvironment), so a multi-line value can print a
# line that looks like `COMPOSE_FILE=...`, and its values are never used. A
# control reported there but not set in the handed environment (from an env
# file, or such a line) can't be verified (_reported_only): a decoy line
# can make the target unverifiable, never bind another file.
SELECTION_CONTROLS = ("COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "COMPOSE_ENV_FILES", "COMPOSE_DISABLE_ENV_FILE")
FILE_CONTROLS = ("COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR")
ENV_FILE_CONTROLS = ("COMPOSE_ENV_FILES", "COMPOSE_DISABLE_ENV_FILE")
# compose-go's default file names, in its order of preference (cli/options.go
# DefaultFileNames and DefaultOverrideFileNames): the first one that exists
# in the compose directory is selected, then the first override file
# (WithDefaultConfigPath). No upward parent search: with no default file in
# the compose directory, the inputs can't be computed.
DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
OVERRIDE_FILES = ("compose.override.yml", "compose.override.yaml", "docker-compose.override.yml",
                  "docker-compose.override.yaml")
SUPPORTED_INCLUDE = ("write the include list in block style with literal paths (`include:` followed by `- path` "
                     "lines, or by `- path:` entries with `env_file:` and `project_directory:`)")

# The include closure's bounds: nesting levels below a top-level file, files
# read in all, and include entries in all the files followed (each one is
# recorded, so a file repeating one entry thousands of times made a binding
# too large to read back: review round 7). Past any, the inputs can't be
# computed (refused).
MAX_DEPTH = 8
MAX_FILES = 64
MAX_INCLUDES = 1000
READ_MAX = 4 << 20  # bytes of one compose file read for its include section

FILES_SETTING = "CONTROLLERD_COMPOSE_FILES"
NO_COMPOSE_FILE = ("no compose file to bind: none of {names} is in the compose directory {dir}, and controllerd "
                   "doesn't search its parents as Compose does. Set " + FILES_SETTING + " to the stack's "
                   "top-level compose file(s)")


class BindingError(Exception):
    """The inputs can't be computed, or adopt refuses (the message says why)."""


# -- paths ------------------------------------------------------------------------------

def kind_of(path: str) -> str:
    """file, dir, missing, other or unreadable (following links): what a
    path in the closure is, recorded beside it (never what it holds)."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unreadable"
    if _stat.S_ISREG(st.st_mode):
        return "file"
    if _stat.S_ISDIR(st.st_mode):
        return "dir"
    return "other"


def _remote(path: str) -> bool:
    """A remote reference (git or OCI): a COMPOSE_FILE entry is recorded as
    written, never read; an include of one refuses (include_closure)."""
    return "://" in path or path.startswith(("git@", "oci:"))


def _clean(path: str) -> str:
    """Go's filepath.Clean, as filepath.Join, Abs and Dir apply it: lexical
    (`..` drops the element before it without following links)."""
    if not path:
        return "."
    out = os.path.normpath(path)
    if out.startswith("//"):  # POSIX keeps a leading "//"; Go doesn't
        out = "/" + out.lstrip("/")
    return out


def _join(base: str, path: str) -> str:
    """Go's filepath.Join(base, path) (cleaned). Callers keep an absolute
    path as it is first, as compose-go does (filepath.IsAbs checks)."""
    return _clean(base + "/" + path)


def _dir(path: str) -> str:
    """Go's filepath.Dir."""
    head = os.path.dirname(path)
    return _clean(head) if head else "."


def _abs(path: str, cwd: str) -> str:
    """Go's filepath.Abs in a process whose working directory is cwd."""
    return _clean(path) if os.path.isabs(path) else _join(cwd, path)


def canonical(path: str) -> str:
    """path made canonical (realpath; a remote reference as written)."""
    return path if _remote(path) else os.path.realpath(path)


def _entry(path: str) -> dict:
    return {"path": canonical(path), "kind": "remote" if _remote(path) else kind_of(path)}


def _lexical_entry(path: str) -> dict:
    """An include path or project directory as Compose computes it (lexical:
    filepath.Join/Abs, no link followed; review round 5), with what it is
    and, when a link makes it another one, its canonical path ("real"):
    recorded facts, never used to resolve or deduplicate."""
    out = {"path": path, "kind": kind_of(path)}
    real = os.path.realpath(path)
    if real != path:
        out["real"] = real
    return out


def _parse_bool(value: str) -> Optional[bool]:
    """Go's strconv.ParseBool (how compose-go reads COMPOSE_DISABLE_ENV_FILE,
    cli/options.go WithEnvFiles); None for anything else (Compose fails)."""
    if value in ("1", "t", "T", "TRUE", "true", "True"):
        return True
    if value in ("0", "f", "F", "FALSE", "false", "False"):
        return False
    return None


def _expand_user(path: str, home: str) -> str:
    """compose-go v2.17.0 paths.ExpandUser (paths/home.go), with home the HOME
    of compose's environment (os.UserHomeDir: $HOME, an error when empty):

        if isHomePath(p) {
            home, err := os.UserHomeDir()
            if err != nil { logrus.Warn(...); return p }
            return filepath.Join(home, p[1:])
        }
        return p

    isHomePath: p is "~", or "~" followed by a path separator. "~user/x"
    (another user's home) is not looked up and stays as written.
    """
    if not (path == "~" or path.startswith("~/")):
        return path
    if not home:
        return path
    return _join(home, path[1:])


# -- the include reader -----------------------------------------------------------------
#
# A small reader for the one part of a compose file that selects other files:
# its top-level `include:` section. It reads a strict subset of YAML for
# certain, and refuses (naming the line and the construct) everything else,
# so that what it returns is exactly what compose-go's YAML decoder
# (go.yaml.in/yaml/v4 v4.0.0) would hand loadIncludeConfig (loader/include.go).
#
# The document: an optional leading `---`, then a block mapping whose keys
# sit at the indentation of the first content line (the root may be
# indented); a content line less indented than that, a top-level line that
# isn't a `key:` line (or an indentless `- ` item under one), several
# documents (`---` after content, `...`), a top-level merge key `<<` (it
# could bring an `include` in), a tab in the indentation of a top-level
# line and line breaks YAML reads besides LF/CRLF all refuse. Lines more
# indented than the root belong to the top-level key above them and are
# not looked at, except in the include section.
#
# The include section: `include:` with nothing after it (a block list below,
# or nothing: no includes), or a flow list of plain or quoted paths on the
# same line (`include: [a.yml, "b.yml"]`). A block list's items: a path
# (plain, single- or double-quoted), or a mapping of path (a path, or a
# block or flow list of them), env_file (a path or a list) and
# project_directory (a path). Refused anywhere in it: `$` (interpolation),
# anchors, aliases, tags, merge keys, complex keys, block scalars, flow
# mappings, nested lists, escapes in double quotes, values that continue on
# the next line, tabs, unknown or repeated keys, and plain values YAML
# doesn't read as strings (null, booleans, numbers, timestamps: quote them;
# _resolves_non_string).

class _Refuse(Exception):
    """read_includes: a construct the reader doesn't follow for certain."""


class _Row(NamedTuple):
    no: int  # line number (1-based)
    indent: int
    text: str  # the line from its first non-space character, comment included


INCLUDE_KEYS = ("path", "env_file", "project_directory")
# Line breaks the YAML decoder reads besides LF (and CRLF): a line this reader would
# take as one could be two there.
_ODD_BREAKS = {"\r": "a carriage return", "\x85": "a NEL character (U+0085)",
               " ": "a line separator (U+2028)", " ": "a paragraph separator (U+2029)"}
_INDICATORS = {
    "&": "an anchor (&)", "*": "an alias (*)", "!": "a tag (!)", "|": "a block scalar (|)",
    ">": "a block scalar (>)", "[": "a flow list ([...])", "]": "a stray ]", "{": "a flow mapping ({...})",
    "}": "a stray }", "-": "a nested list, or a value starting with -", "?": "a complex key (?)",
    ":": "a value starting with :", ",": "an empty value", "#": "an empty value", "%": "a directive (%)",
    "@": "a reserved indicator (@)", "`": "a reserved indicator (`)", "<": "a value starting with <",
}
# -- which plain scalars YAML decodes as something other than a string -------------------
#
# compose-go v2.17.0 decodes with go.yaml.in/yaml/v4 v4.0.0; an untagged
# plain scalar gets the tag resolve() (internal/libyaml/resolver.go) gives
# it, and only a !!str one reaches loadIncludeConfig as a string (anything
# else makes Compose fail or read another path: refused, review round 5).
# _resolves_non_string ports resolve("", in) for plain scalars:
#
#     hint := byte('N')
#     if in != "" { hint = resolveTable[in[0]] }
#     if hint != 0 && tag != strTag && tag != binaryTag {
#         if item, ok := resolveMap[in]; ok { return item.tag, item.value }
#         switch hint {
#         case 'M':
#             // We've already checked the map above.
#         case '.':
#             floatv, err := strconv.ParseFloat(in, 64)
#             if err == nil { return floatTag, floatv }
#         case 'D', 'S':
#             if tag == "" || tag == timestampTag {
#                 t, ok := parseTimestamp(in)
#                 if ok { return timestampTag, t }
#             }
#             plain := strings.ReplaceAll(in, "_", "")
#             intv, err := strconv.ParseInt(plain, 0, 64)
#             if err == nil { ... return intTag, ... }
#             uintv, err := strconv.ParseUint(strings.TrimPrefix(plain, "+"), 0, 64)
#             if err == nil { return intTag, uintv }
#             if yamlStyleFloat.MatchString(plain) {
#                 floatv, err := strconv.ParseFloat(plain, 64)
#                 if err == nil { return floatTag, floatv }
#             }
#         }
#     }
#     return strTag, in
#
# resolveTable: '+' '-' -> 'S'; digits -> 'D'; "yYnNtTfFoO~<" -> 'M'; '.' -> '.'.
# resolveMap: true/True/TRUE, false/False/FALSE, ""/~/null/Null/NULL,
# .nan/.NaN/.NAN, [+-].inf/.Inf/.INF, -0, -0.0, << (YAML 1.1's yes/no/on/off
# are strings here).

_RESOLVE_MAP = frozenset({
    "true", "True", "TRUE", "false", "False", "FALSE", "", "~", "null", "Null", "NULL",
    ".nan", ".NaN", ".NAN", ".inf", ".Inf", ".INF", "+.inf", "+.Inf", "+.INF", "-.inf", "-.Inf", "-.INF",
    "-0", "-0.0", "<<",
})
_YAML_STYLE_FLOAT = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?")
# strconv.ParseFloat's decimal syntax for a value starting with '.' (readFloat:
# underscores anywhere in the digits, checked by underscoreOK afterwards; a
# second '.' or anything else ends the number: a syntax error).
_DOT_FLOAT = re.compile(r"\.[0-9_]*(?:[eE][-+]?[0-9][0-9_]*)?")
_TIMESTAMP_LAYOUTS = ("2006-1-2T15:4:5.999999999Z07:00", "2006-1-2t15:4:5.999999999Z07:00",
                      "2006-1-2 15:4:5.999999999", "2006-1-2")


def _go_underscore_ok(s: str) -> bool:
    """strconv.underscoreOK: underscores only between digits (or a base
    prefix and a digit)."""
    saw, i = "^", 0
    if s[:1] in ("+", "-"):
        s = s[1:]
    hexa = False
    if len(s) >= 2 and s[0] == "0" and s[1].lower() in "box":
        i, saw, hexa = 2, "0", s[1].lower() == "x"
    while i < len(s):
        c = s[i]
        if "0" <= c <= "9" or (hexa and "a" <= c.lower() <= "f"):
            saw = "0"
        elif c == "_":
            if saw != "0":
                return False
            saw = "_"
        elif saw == "_":
            return False
        else:
            saw = "!"
        i += 1
    return saw != "_"


def _go_parse_uint(s: str) -> Optional[int]:
    """strconv.ParseUint(s, 0, 64) for s without underscores: the value, or
    None on a syntax or range error."""
    if not s:
        return None
    base = 10
    if s[0] == "0":
        if len(s) >= 3 and s[1].lower() in "box":
            base, s = {"b": 2, "o": 8, "x": 16}[s[1].lower()], s[2:]
        else:
            base, s = 8, s[1:]
    n = 0
    for c in s:
        if "0" <= c <= "9":
            d = ord(c) - ord("0")
        elif "a" <= c.lower() <= "z":
            d = ord(c.lower()) - ord("a") + 10
        else:
            return None
        if d >= base:
            return None
        n = n * base + d
    return n if n < 1 << 64 else None


def _go_parse_int(s: str) -> bool:
    """strconv.ParseInt(s, 0, 64) succeeds (s without underscores)."""
    if not s:
        return False
    neg = s[0] == "-"
    if s[0] in "+-":
        s = s[1:]
    n = _go_parse_uint(s)
    if n is None:
        return False
    return n <= 1 << 63 if neg else n < 1 << 63


def _go_getnum(s: str, fixed: bool) -> Tuple[Optional[int], str]:
    """time.getnum: one or two leading digits (two when fixed)."""
    if not s[:1].isdigit() or not s[:1].isascii():
        return None, s
    if not (s[1:2].isdigit() and s[1:2].isascii()):
        return (None, s) if fixed else (int(s[0]), s[1:])
    return int(s[:2]), s[2:]


def _go_time_parse(layout: str, value: str) -> bool:
    """time.Parse(layout, value) succeeds, for the four layouts
    parseTimestamp tries (their elements only: 2006, 1, 2, 15, 4, 5,
    .999999999, Z07:00 and literal text)."""
    year = month = day = 0
    chunks = re.findall(r"2006|\.999999999|Z07:00|15|[1245]|[^21549.Z]+|.", layout)
    for chunk in chunks:
        if chunk == "2006":
            if len(value) < 4 or not value[:4].isdigit() or not value[:4].isascii():
                return False
            year, value = int(value[:4]), value[4:]
        elif chunk in ("1", "2", "15", "4", "5"):
            n, value = _go_getnum(value, False)
            if n is None:
                return False
            limit = {"1": (1, 12), "2": (0, 99), "15": (0, 23), "4": (0, 59), "5": (0, 59)}[chunk]
            if not limit[0] <= n <= limit[1]:
                return False
            if chunk == "1":
                month = n
            elif chunk == "2":
                day = n
        elif chunk == ".999999999":
            # Optional: a ',' or '.' and any number of digits (the first
            # one required), else omitted.
            if len(value) >= 2 and value[0] in ",." and "0" <= value[1] <= "9":
                i = 1
                while i < len(value) and "0" <= value[i] <= "9":
                    i += 1
                value = value[i:]
        elif chunk == "Z07:00":
            if value[:1] == "Z":
                value = value[1:]
                continue
            if len(value) < 6 or value[3] != ":" or value[0] not in "+-":
                return False
            hh, _ = _go_getnum(value[1:3], True)
            mm, _ = _go_getnum(value[4:6], True)
            if hh is None or mm is None or hh > 24 or mm > 60:
                return False
            value = value[6:]
        else:  # literal text (time.skip: a space matches one or more)
            for ch in chunk:
                if ch == " ":
                    if value and value[0] != " ":
                        return False
                    value = value.lstrip(" ")
                elif not value or value[0] != ch:
                    return False
                else:
                    value = value[1:]
    if value:
        return False
    days = [31, 29 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31,
            30, 31, 30, 31][month - 1]
    return 1 <= day <= days


def _go_parse_timestamp(s: str) -> bool:
    """yaml's parseTimestamp: four digits, a '-', then one of the layouts."""
    i = 0
    while i < len(s) and "0" <= s[i] <= "9":
        i += 1
    if i != 4 or i == len(s) or s[i] != "-":
        return False
    return any(_go_time_parse(layout, s) for layout in _TIMESTAMP_LAYOUTS)


def _finite(text: str) -> bool:
    """strconv.ParseFloat's err == nil for syntactically valid decimal text:
    only an overflow (±Inf, ErrRange) fails."""
    return not math.isinf(float(text))


def _resolves_non_string(value: str) -> bool:
    """yaml/v4's resolve("", value) gives a tag other than !!str for this
    plain scalar (see the port above)."""
    if value in _RESOLVE_MAP:
        return True
    hint = value[:1]
    if hint == ".":
        return (bool(_DOT_FLOAT.fullmatch(value)) and any("0" <= c <= "9" for c in value.split("e")[0].split("E")[0])
                and _go_underscore_ok(value) and _finite(value.replace("_", "")))
    if hint and (hint in "+-" or "0" <= hint <= "9"):
        if _go_parse_timestamp(value):
            return True
        plain = value.replace("_", "")
        if _go_parse_int(plain):
            return True
        if _go_parse_uint(plain[1:] if plain.startswith("+") else plain) is not None:
            return True
        return bool(_YAML_STYLE_FLOAT.fullmatch(plain)) and _finite(plain)
    return False


def _is_item(text: str) -> bool:
    """A block list item: `-` alone or followed by a space."""
    return text == "-" or text.startswith("- ")


def _rest_empty(text: str, i: int) -> bool:
    """Nothing but blanks and a comment after index i (a comment needs a
    blank before it, or the start of the line)."""
    j = i
    while j < len(text) and text[j] in " \t":
        j += 1
    if j == len(text):
        return True
    return text[j] == "#" and (j > i or j == 0)


def _skip(text: str, i: int) -> int:
    while i < len(text) and text[i] in " \t":
        i += 1
    return i


def _quoted(text: str, i: int, no: int) -> Tuple[str, int]:
    """The single- or double-quoted scalar at text[i] and the index after
    it. It must close on its line; double quotes without escapes."""
    q, j, out = text[i], i + 1, []
    while j < len(text):
        c = text[j]
        if q == "'" and c == "'":
            if text[j + 1:j + 2] == "'":
                out.append("'")
                j += 2
                continue
            return "".join(out), j + 1
        if q == '"':
            if c == "\\":
                raise _Refuse(f"line {no}: an escape sequence (\\) in a double-quoted value")
            if c == '"':
                return "".join(out), j + 1
        out.append(c)
        j += 1
    raise _Refuse(f"line {no}: a quoted value that continues on the next line")


def _key(text: str, i: int, no: int) -> Optional[Tuple[str, int]]:
    """(key, index after its colon) when text[i:] is a `key:` (a plain or
    quoted key, then a colon followed by a blank or the end of the line);
    None when it isn't one. A key this reader doesn't take apart for
    certain (anchor, alias, tag, merge or complex key, a flow collection)
    refuses."""
    if i >= len(text):
        return None
    ch = text[i]
    if ch in "'\"":
        value, j = _quoted(text, i, no)
        k = _skip(text, j)
        if k < len(text) and text[k] == ":" and (k + 1 == len(text) or text[k + 1] in " \t"):
            return value, k + 1
        return None
    if text.startswith("<<", i):
        raise _Refuse(f"line {no}: a merge key (<<)")
    if ch in "&*!?|>%@`{[<":
        raise _Refuse(f"line {no}: {_INDICATORS[ch]}")
    if ch in "-:,]}#":
        return None
    j = i
    while j < len(text):
        c = text[j]
        if c == "#" and text[j - 1] in " \t":
            return None  # a comment before any colon
        if c == ":" and (j + 1 == len(text) or text[j + 1] in " \t"):
            return text[i:j].rstrip(" \t"), j + 1
        j += 1
    return None


def _checked(value: str, plain: bool, no: int) -> str:
    if "$" in value:
        raise _Refuse(f"line {no}: interpolation ($) in {value!r}")
    if not value:
        raise _Refuse(f"line {no}: an empty value")
    if plain and _resolves_non_string(value):
        raise _Refuse(f"line {no}: {value!r} isn't read as a string by YAML (quote it)")
    return value


def _scalar(text: str, i: int, flow: bool, no: int) -> Tuple[str, int]:
    """The plain or quoted scalar at text[i] (a path) and the index after it
    (trailing blanks excluded). flow: inside `[...]` (it ends at `,` or `]`)."""
    if i >= len(text):
        raise _Refuse(f"line {no}: an empty value")
    ch = text[i]
    if ch in "'\"":
        value, j = _quoted(text, i, no)
        return _checked(value, False, no), j
    if text.startswith("<<", i):
        raise _Refuse(f"line {no}: a merge key (<<)")
    if ch in _INDICATORS:
        raise _Refuse(f"line {no}: {_INDICATORS[ch]}")
    j = i
    while j < len(text):
        c = text[j]
        if c == "#" and text[j - 1] in " \t":
            break  # a comment
        if c == ":" and (j + 1 == len(text) or text[j + 1] in " \t" or (flow and text[j + 1] in ",]")):
            raise _Refuse(f"line {no}: a mapping where a path was expected")
        if flow and c in ",]":
            break
        if flow and c in "[{}":
            raise _Refuse(f"line {no}: {_INDICATORS[c]} inside a flow list")
        j += 1
    value = text[i:j].rstrip(" \t")
    return _checked(value, True, no), i + len(value)


def _flow_list(text: str, i: int, no: int) -> Tuple[List[str], int]:
    """`[a, 'b', "c"]` at text[i] (one line, no nesting, no empty or
    trailing item) and the index after its `]`."""
    out: List[str] = []
    j = _skip(text, i + 1)
    if j < len(text) and text[j] == "]":
        return out, j + 1
    while True:
        if j >= len(text):
            raise _Refuse(f"line {no}: a flow list that continues on the next line")
        if text[j] in ",]":
            raise _Refuse(f"line {no}: an empty item in a flow list")
        value, j = _scalar(text, j, True, no)
        out.append(value)
        j = _skip(text, j)
        if j >= len(text):
            raise _Refuse(f"line {no}: a flow list that continues on the next line")
        if text[j] == "]":
            return out, j + 1
        if text[j] != ",":
            raise _Refuse(f"line {no}: {text[j]!r} where a flow list expects , or ]")
        j = _skip(text, j + 1)


def _block_list(rows: List[_Row]) -> List[str]:
    """A block list of paths (every `- ` at one column, one path each)."""
    col = rows[0].indent
    out = []
    for r in rows:
        if r.indent != col or not _is_item(r.text):
            raise _Refuse(f"line {r.no}: a list of paths whose items don't line up")
        j = _skip(r.text, 1)
        if _rest_empty(r.text, 1):
            raise _Refuse(f"line {r.no}: an empty list item")
        if _is_item(r.text[j:]):
            raise _Refuse(f"line {r.no}: a nested list")
        if _key(r.text, j, r.no) is not None:
            raise _Refuse(f"line {r.no}: a mapping where a path was expected")
        value, e = _scalar(r.text, j, False, r.no)
        if not _rest_empty(r.text, e):
            raise _Refuse(f"line {r.no}: more after the path")
        out.append(value)
    return out


def _mapping(rows: List[_Row]) -> Dict[str, List[str]]:
    """An include entry written as a mapping (its keys at one column)."""
    col = rows[0].indent
    found: Dict[str, List[str]] = {}
    i = 0
    while i < len(rows):
        r = rows[i]
        if r.indent != col:
            raise _Refuse(f"line {r.no}: odd indentation in an include entry")
        kv = _key(r.text, 0, r.no)
        if kv is None:
            raise _Refuse(f"line {r.no}: not a `key: value` line in an include entry")
        key, j = kv
        if key not in INCLUDE_KEYS:
            raise _Refuse(f"line {r.no}: the key {key!r} in an include entry (only path, env_file and "
                          "project_directory are read)")
        if key in found:
            raise _Refuse(f"line {r.no}: {key} given twice in one include entry")
        i += 1
        start = i
        while i < len(rows) and (rows[i].indent > col or (rows[i].indent == col and _is_item(rows[i].text))):
            i += 1
        below = rows[start:i]
        k = _skip(r.text, j)
        if not _rest_empty(r.text, j):
            if r.text[k] == "[":
                if key == "project_directory":
                    raise _Refuse(f"line {r.no}: project_directory takes one path, not a list")
                values, e = _flow_list(r.text, k, r.no)
            else:
                value, e = _scalar(r.text, k, False, r.no)
                values = [value]
            if not _rest_empty(r.text, e):
                raise _Refuse(f"line {r.no}: more after the value of {key}")
            if below:
                raise _Refuse(f"line {below[0].no}: a value that continues on the next line")
        else:
            if not below:
                raise _Refuse(f"line {r.no}: {key} has no value")
            if key == "project_directory":
                raise _Refuse(f"line {below[0].no}: project_directory takes one path, not a list")
            values = _block_list(below)
        found[key] = values
    if not found.get("path"):
        raise _Refuse(f"line {rows[0].no}: an include entry without a path")
    return found


def _entries(rows: List[_Row]) -> List[Dict[str, List[str]]]:
    """The include section's block list: each item a path, or a mapping."""
    col = rows[0].indent
    out: List[Dict[str, List[str]]] = []
    i = 0
    while i < len(rows):
        r = rows[i]
        if r.indent != col:
            raise _Refuse(f"line {r.no}: odd indentation in the include list")
        if not _is_item(r.text):
            raise _Refuse(f"line {r.no}: " + ("the include section isn't a list" if i == 0 else "not a list item"))
        i += 1
        start = i
        while i < len(rows) and rows[i].indent > col:
            i += 1
        body = rows[start:i]
        j = _skip(r.text, 1)
        if _rest_empty(r.text, 1):
            if not body:
                raise _Refuse(f"line {r.no}: an empty list item")
            out.append(_mapping(body))
            continue
        if _is_item(r.text[j:]):
            raise _Refuse(f"line {r.no}: a nested list")
        if _key(r.text, j, r.no) is not None:
            out.append(_mapping([_Row(r.no, col + j, r.text[j:])] + body))
            continue
        value, e = _scalar(r.text, j, False, r.no)
        if not _rest_empty(r.text, e):
            raise _Refuse(f"line {r.no}: more after the path")
        if body:
            raise _Refuse(f"line {body[0].no}: a value that continues on the next line")
        out.append({"path": [value]})
    return out


def _what(text: str) -> str:
    ch = text[:1]
    if ch in ("'", '"'):
        return "a single value"
    return _INDICATORS.get(ch, "a single value")


def _read(text: str) -> Tuple[str, Any]:
    if text.startswith(chr(0xFEFF)):  # a byte order mark
        text = text[1:]
    text = text.replace("\r\n", "\n")
    for ch, name in _ODD_BREAKS.items():
        if ch in text:
            line = text[:text.index(ch)].count("\n") + 1
            raise _Refuse(f"line {line}: {name}, which YAML reads as a line break")
    lines = text.split("\n")
    root: Optional[int] = None
    marker = False
    include: Optional[Tuple[int, int]] = None  # (line index, index after its colon)
    end: Optional[int] = None  # line index ending the include section
    for idx, line in enumerate(lines):
        no = idx + 1
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        if re.match(r"(?:---|\.\.\.)(?:[ \t]|$)", line):
            if line.startswith("..."):
                raise _Refuse(f"line {no}: a document end marker (...)")
            if root is not None or marker:
                raise _Refuse(f"line {no}: several YAML documents (--- after the first)")
            if not _rest_empty(line, 3):
                raise _Refuse(f"line {no}: content on the --- line")
            marker = True
            continue
        indent = len(line) - len(line.lstrip(" "))
        tab = "\t" in line[:len(line) - len(stripped)]
        if root is None:
            if tab:
                raise _Refuse(f"line {no}: a tab in the indentation of the top level")
            if _is_item(stripped) or _key(stripped, 0, no) is None:
                raise _Refuse(f"line {no}: the file's top level isn't a block mapping of `key:` lines")
            root = indent
        if indent < root:
            raise _Refuse(f"line {no}: less indented than the file's first key (line content at column "
                          f"{indent}, keys at column {root})")
        if tab and indent <= root:
            raise _Refuse(f"line {no}: a tab in the indentation of the top level")
        if indent > root:
            continue  # under the top-level key above (the include section is read below)
        body = line[indent:]
        if _is_item(body):
            continue  # an indentless list item of the top-level key above
        kv = _key(body, 0, no)
        if kv is None:
            raise _Refuse(f"line {no}: not a `key:` line at the top level")
        if include is not None and end is None:
            end = idx
        if kv[0] == "include":
            if include is not None:
                raise _Refuse(f"line {no}: a second top-level include key")
            include = (idx, root + kv[1])
    if include is None:
        return "none", None
    at, after = include
    no = at + 1
    head = lines[at]
    if "\t" in head:
        raise _Refuse(f"line {no}: a tab on the include line")
    rows: List[_Row] = []
    for idx in range(at + 1, len(lines) if end is None else end):
        line = lines[idx]
        stripped = line.lstrip(" \t")
        if not stripped or stripped.startswith("#"):
            continue
        if "\t" in line:
            raise _Refuse(f"line {idx + 1}: a tab in the include section")
        indent = len(line) - len(stripped)
        rows.append(_Row(idx + 1, indent, stripped))
    if not _rest_empty(head, after):
        k = _skip(head, after)
        if head[k] != "[":
            raise _Refuse(f"line {no}: `include:` followed by {_what(head[k:])}; only a list is read (a flow "
                          "list of paths on that line, or a block list below it)")
        values, e = _flow_list(head, k, no)
        if not _rest_empty(head, e):
            raise _Refuse(f"line {no}: more after the include list")
        if rows:
            raise _Refuse(f"line {rows[0].no}: lines below a flow include list")
        return "entries", [{"path": [v]} for v in values]
    if not rows:
        return "entries", []  # `include:` with no value: no includes
    return "entries", _entries(rows)


def read_includes(text: str) -> Tuple[str, Any]:
    """What a compose file's top-level `include:` says, for certain:

    ("none", None): no top-level include key;
    ("entries", [{"path": [...], "env_file": [...], "project_directory": [...]}, ...]):
        the entries as written (relative paths unresolved; env_file and
        project_directory only when given);
    ("refuse", reason): the file uses, in its include section or where it
        decides what the top-level keys are, something this reader doesn't
        follow for certain (see the comment above); the reason names the
        line and the construct."""
    try:
        return _read(text)
    except _Refuse as exc:
        return "refuse", str(exc)


def _read_text(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(READ_MAX + 1)
    except OSError as exc:
        raise BindingError(f"can't read {path} for its include section ({type(exc).__name__})") from None
    if len(raw) > READ_MAX:
        raise BindingError(f"{path} is larger than {READ_MAX} bytes; it can't be read for its include section")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BindingError(f"{path} isn't UTF-8 text; controllerd can't read its include section, so the target "
                           "can't be verified") from None


# -- the closure --------------------------------------------------------------------------

def _include_entry(item: Dict[str, List[str]], project: str) -> Tuple[dict, List[str], Optional[str]]:
    """One include entry resolved as compose-go v2.17.0's loader/include.go
    does, declared by a file of the project whose directory is project:
    (what is recorded, the local files it loads, their project directory).

    (*includer).resolvePath / localResourceLoader.Load: a relative path is
    joined to the declaring project's directory (the local loader's
    WorkingDir: the main project's working directory, or the including
    entry's ProjectDirectory, (*includer).loadOptions).

    (*includer).setProjectDirectory:
        case r.ProjectDirectory == "":            filepath.Dir(path)
        case !filepath.IsAbs(r.ProjectDirectory): filepath.Join(i.projectDirectory(), r.ProjectDirectory)
        default:                                  r.ProjectDirectory
    with i.projectDirectory() the declaring project's directory.

    (*includer).resolveEnvFiles / checkRelativeEnvFile:
        no env_file: filepath.Join(r.ProjectDirectory, ".env") when it
            exists and isn't a directory (recorded whatever it is: its
            appearing or going is a selection change);
        "/dev/null": skipped;
        relative: filepath.Join(i.projectDirectory(), f), which must exist
            and not be a directory (Compose fails otherwise: BindingError),
            as must an absolute one (dotenv.GetEnvFromFile)."""
    paths = [p if (_remote(p) or os.path.isabs(p)) else _join(project, p) for p in item["path"]]
    first = paths[0]
    declared = item.get("project_directory")
    if declared:
        pd: Optional[str] = declared[0] if os.path.isabs(declared[0]) else _join(project, declared[0])
    elif _remote(first):
        pd = None  # the remote copy's directory: not followed
    else:
        pd = _dir(first)
    env: List[dict] = []
    if not item.get("env_file"):
        if pd is not None:
            env.append({**_entry(_join(pd, ".env")), "implicit": True})
    else:
        for f in item["env_file"]:
            if f == "/dev/null":
                continue
            f = _clean(f) if os.path.isabs(f) else _join(project, f)
            kind = kind_of(f)
            if kind in ("missing", "dir", "unreadable"):
                raise BindingError(f"the include of {item['path'][0]} names the env file {f}, which is {kind}: "
                                   "Compose fails on it, so the target can't be verified")
            env.append(_entry(f))
    # The paths and project directory as Compose computes them (lexical),
    # their canonical path beside them when a link makes it another one
    # (_lexical_entry; review round 5). A remote one can't reach here
    # (include_closure refuses it first).
    recorded = {"path": [_lexical_entry(p) for p in paths],
                "project_directory": None if pd is None else _lexical_entry(pd), "env_file": env}
    local = [p for p in paths if not _remote(p)] if pd is not None else []
    return recorded, local, pd


def include_closure(top: Sequence[str], working_dir: Optional[str] = None) -> Dict[str, Any]:
    """file -> {"project_directory": the directory its relative include
    paths resolve against, "include": its entries resolved
    (_include_entry)}, for the top-level files (top, absolute as Compose
    names them) and, recursively, every included file that exists (at most
    MAX_DEPTH levels, MAX_FILES files and MAX_INCLUDES include entries in
    all: past that, BindingError). An include of a remote reference (git, OCI) is a BindingError naming the
    file and the entry.

    Files and project directories are lexical, as compose-go v2.17.0
    computes them (filepath.Join / Abs / Dir, no EvalSymlinks:
    loader/include.go, loader.go localResourceLoader): with /alias/p a
    link to /real/p, /alias/p/child.yml's `../extra.yml` is
    /alias/extra.yml and /real/p/child.yml's is /real/extra.yml, two files
    Compose loads. Canonical paths are only recorded beside them
    (_lexical_entry), never used to resolve or deduplicate (review round
    5: they were, and the second context was skipped).

    working_dir: the main project's working directory (Compose's
    GetWorkingDir: the first file's directory by default); every top-level
    file's includes resolve against it, whichever directory the file is in
    (loader.go loadYamlModel loads every config file with the one
    config.WorkingDir). An included file's includes resolve against its
    entry's project directory. Followed depth first, in the order written,
    as Compose loads them. A file met again with the same project
    directory (the lexical pair) is read once; with another one, it is
    read again (its key then names that directory).

    An include cycle is Compose's error (includer.checkCycle: an entry's
    first path, as loaded, equal to a file on the include stack of the file
    declaring it, its top-level file first; compared as strings, so
    lexically): BindingError, as for an include section read_includes
    refuses (naming the file)."""
    if working_dir is None:
        working_dir = _dir(top[0]) if top else "."
    out: Dict[str, Any] = {}
    seen = set()  # (file, project directory), lexical
    count = [0]  # include entries recorded so far, in all the files followed

    def visit(path: str, project: str, depth: int, stack: Tuple[str, ...]) -> None:
        if _remote(path) or kind_of(path) != "file" or (path, project) in seen:
            return
        seen.add((path, project))
        if len(out) >= MAX_FILES:
            raise BindingError(f"the compose files include more than {MAX_FILES} files; controllerd can't follow them")
        key = path if path not in out else f"{path} (project directory {project})"
        entries: List[dict] = []
        out[key] = {"project_directory": project, "include": entries}
        how, found = read_includes(_read_text(path))
        if how == "refuse":
            raise BindingError(f"controllerd can't tell what {path} includes ({found}), so the target can't be "
                               f"verified; {SUPPORTED_INCLUDE}")
        for item in found or []:
            count[0] += 1
            if count[0] > MAX_INCLUDES:
                raise BindingError(f"the compose files have more than {MAX_INCLUDES} include entries in all (the "
                                   f"limit was passed in {path}); controllerd can't record them, so the target "
                                   "can't be verified")
            remote = [p for p in item["path"] if _remote(p)]
            if remote:
                # A git or OCI reference: the same ref or tag can resolve to a
                # file whose own includes changed, and controllerd doesn't
                # fetch it to follow them (review round 2).
                raise BindingError(f"{path} includes the remote {remote[0]!r}: controllerd doesn't fetch remote "
                                   "includes, so it can't tell what they select and the target can't be verified; "
                                   "include a local copy instead")
            recorded, local, pd = _include_entry(item, project)
            entries.append(recorded)
            if not local:
                continue
            if local[0] in stack:
                chain = " includes ".join(stack[stack.index(local[0]):] + (local[0],))
                raise BindingError(f"the compose files include each other in a cycle ({chain}): Compose fails on "
                                   "it (include cycle detected), so the target can't be verified")
            if depth + 1 > MAX_DEPTH:
                raise BindingError(f"the compose files nest includes deeper than {MAX_DEPTH} levels; "
                                   "controllerd can't follow them")
            for p in local:
                # loadYamlFile: each file of the entry goes on the include
                # stack of the file declaring it.
                visit(p, pd, depth + 1, stack + (p,))

    for path in top:
        visit(path, working_dir, 0, (path,))
    return out


# -- inputs and evidence ------------------------------------------------------------

def _accept_compose_file(entry: str, cwd: str) -> str:
    """One COMPOSE_FILE entry, as cli/options.go acceptComposeFile takes it:
    filepath.Abs (against the compose process's working directory), which
    must be a regular file (Compose fails otherwise: BindingError). A remote
    reference (git or OCI) is refused like a remote include (review round
    2): an unchanged reference can resolve to a file whose includes
    changed, so what it selects can't be bound."""
    if entry == "-":
        raise BindingError("COMPOSE_FILE names standard input (-); controllerd can't bind that")
    if _remote(entry):
        raise BindingError(f"COMPOSE_FILE's entry {entry!r} is a remote reference: what it selects can change "
                           "without the reference changing, so the target can't be verified; use a local file")
    path = _abs(entry, cwd)
    kind = kind_of(path)
    if kind != "file":
        raise BindingError(f"COMPOSE_FILE's entry {entry!r} is {path}, which is {kind}: Compose refuses it, so the "
                           "target can't be verified")
    return path


def _default_files(cwd: str) -> List[str]:
    """cli/options.go WithDefaultConfigPath in the compose directory (cwd):

        candidates := findFiles(DefaultFileNames, pwd)
        if len(candidates) > 0 {
            winner := candidates[0]
            ...ConfigPaths = append(o.ConfigPaths, winner)
            overrides := findFiles(DefaultOverrideFileNames, pwd)
            if len(overrides) > 0 { ...append(o.ConfigPaths, overrides[0]) }
            return nil
        }
        (else the parent directory, up to the root: not ported, BindingError)

    findFiles keeps the names whose os.Stat succeeds."""
    def find(names: Sequence[str]) -> List[str]:
        found = []
        for n in names:
            f = _join(cwd, n)
            try:
                os.stat(f)
            except OSError:
                continue
            found.append(f)
        return found

    candidates = find(DEFAULT_FILES)
    if not candidates:
        raise BindingError(NO_COMPOSE_FILE.format(names=", ".join(DEFAULT_FILES), dir=cwd))
    overrides = find(OVERRIDE_FILES)
    return [candidates[0]] + overrides[:1]


def _project_env_files(handed: Mapping[str, str], cwd: str, working_dir: str, files_set: bool) -> List[dict]:
    """The env files Compose reads for the main project, as docker/compose
    v5.8.0 and compose-go v2.17.0 choose them:

    COMPOSE_ENV_FILES (compose.go defaultStringArrayVar: os.Getenv split on
    ',' dropping empty parts; normalizeProjectOptions: paths.ExpandUser,
    then filepath.Abs against the process's working directory, the compose
    directory): those files, each of which must exist and not be a
    directory (dotenv.GetEnvFromFile; BindingError otherwise).

    Else (cli/options.go WithEnvFiles): none when COMPOSE_DISABLE_ENV_FILE
    (os.LookupEnv, strconv.ParseBool: another value fails) is true; else
    <GetWorkingDir()>/.env when it exists and isn't a directory.
    toProjectOptions applies WithEnvFiles twice: before COMPOSE_FILE and
    the default names are applied (GetWorkingDir: the first -f file's
    directory with CONTROLLERD_COMPOSE_FILES, else os.Getwd(): the compose
    directory), and after (the first selected file's directory); the second
    one only adds a .env (one that doesn't exist leaves the first in
    place), so both directories' .env are recorded, present or not.

    The controls come from handed only: compute_inputs has refused one
    that Compose reports but handed doesn't set (_reported_only)."""
    raw = handed.get("COMPOSE_ENV_FILES", "")
    explicit = [p for p in raw.split(",") if p]
    if explicit:
        out = []
        for p in explicit:
            p = _expand_user(p, handed.get("HOME", ""))
            p = _clean(p) if os.path.isabs(p) else _join(cwd, p)
            kind = kind_of(p)
            if kind in ("missing", "dir", "unreadable"):
                raise BindingError(f"COMPOSE_ENV_FILES names {p}, which is {kind}: Compose fails on it, so the target "
                                   "can't be verified")
            out.append(_entry(p))
        return out
    if "COMPOSE_DISABLE_ENV_FILE" in handed:
        value = handed["COMPOSE_DISABLE_ENV_FILE"]
        disabled = _parse_bool(value)
        if disabled is None:
            raise BindingError(f"COMPOSE_DISABLE_ENV_FILE={value!r} isn't a boolean Compose reads "
                               "(strconv.ParseBool): Compose fails on it, so the target can't be verified")
        if disabled:
            return []
    dirs = [working_dir if files_set else cwd]
    if not files_set and working_dir != cwd:
        dirs.append(working_dir)
    return [{**_entry(_join(d, ".env")), "default": True} for d in dirs]


def _reported_only(reported, handed: Mapping[str, str], names: Sequence[str]) -> None:
    """BindingError when Compose reports one of names (`config --environment`
    printed a line starting with NAME=) that the environment controllerd
    hands it doesn't set: it comes from an env file Compose reads (which
    setEnvWithDotEnv exports before the project loads), or a multi-line
    value printed a line that looks like it. Either way controllerd can't
    tell what Compose selects with it."""
    for name in names:
        if name in reported and name not in handed:
            fix = "set it in controllerd's environment (inherit mode, or a pass-through name) or " + (
                f"use {FILES_SETTING}" if name in FILE_CONTROLS else "remove it")
            raise BindingError(f"{name} comes from an env file (or a multi-line value looks like it), not from the "
                               f"environment controllerd hands Compose, so the target can't be verified; {fix}")


def compute_inputs(settings, facts: dict) -> dict:
    """The target's inputs from settings and Docker.binding_facts() (read
    under the run lock), with the files read now. BindingError when they
    can't be computed (no compose file to bind, a file selection or env
    file Compose would refuse, an include section the reader doesn't
    follow, includes past the bounds)."""
    target = ComposeTarget.from_settings(settings)
    compose_dir = os.path.realpath(str(settings.compose_dir))
    # Every compose command runs in the compose directory with PWD set to
    # it, canonical (dockerctl: cwd=compose_dir; composeenv.compose_pwd):
    # that is what Go's os.Getwd() returns there, the directory compose-go
    # makes relative paths absolute against (filepath.Abs).
    cwd = compose_pwd(str(settings.compose_dir))
    # Compose's report: which controls it sees set, never their values
    # (SELECTION_CONTROLS).
    reported = {k for k in (facts.get("environment") or {}) if k in SELECTION_CONTROLS}
    handed = target.environment(str(settings.compose_dir))
    controls: Dict[str, str] = {}
    _reported_only(reported, handed, ENV_FILE_CONTROLS)
    if target.files:
        source = FILES_SETTING
        given = [_abs(f, cwd) for f in target.files]  # -f: COMPOSE_FILE is unused
    else:
        _reported_only(reported, handed, FILE_CONTROLS)
        controls.update({k: handed[k] for k in FILE_CONTROLS if k in handed})
        if "COMPOSE_FILE" in handed:
            # cli/options.go WithConfigFileEnv: o.Environment[COMPOSE_FILE]
            # (set, even empty), split on COMPOSE_PATH_SEPARATOR (default
            # os.PathListSeparator).
            source = "COMPOSE_FILE"
            sep = handed.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
            given = [_accept_compose_file(e, cwd) for e in handed["COMPOSE_FILE"].split(sep)]
        else:
            source = "default names"
            given = _default_files(cwd)
    controls.update({k: handed[k] for k in ENV_FILE_CONTROLS if k in handed})
    # cli/options.go GetWorkingDir: the first file's directory (filepath.Abs,
    # as named: a symlinked file keeps its link's directory); os.Getwd()
    # when it is remote.
    working_dir = cwd if _remote(given[0]) else _dir(given[0])
    env_files = _project_env_files(handed, cwd, working_dir, bool(target.files))
    service_env_files = facts.get("service_env_files")
    return {
        "daemon": str(facts.get("daemon") or ""),
        "project": str(facts.get("project") or ""),
        "compose_dir": compose_dir,
        "env_mode": target.mode,
        "passthrough": sorted(set(target.passthrough)),
        "file_selection": {"source": source, "files": [_entry(f) for f in given], "controls": controls},
        "closure": {
            "includes": include_closure(given, working_dir),
            "env_files": env_files,
            # None: this compose can't report them (`--no-env-resolution` unknown)
            "service_env_files": None if service_env_files is None else [
                _entry(p) for p in sorted(set(service_env_files))],
        },
    }


def evidence(facts: dict) -> List[dict]:
    """The project's containers (binding_facts: Compose-managed, running or
    not) with both provenance labels: shown by --show, covered by its
    digest, never compared afterwards."""
    out = []
    for item in facts.get("containers") or []:
        labels = (item.get("Config") or {}).get("Labels") or {}
        out.append({
            "id": str(item.get("Id") or ""),
            "name": str(item.get("Name") or "").lstrip("/"),
            "service": str(labels.get(SERVICE_LABEL) or ""),
            "state": str((item.get("State") or {}).get("Status") or ""),
            "working_dir": str(labels.get(WORKING_DIR_LABEL) or ""),
            "config_files": str(labels.get(CONFIG_FILES_LABEL) or ""),
        })
    return sorted(out, key=lambda c: (c["name"], c["id"]))


def _canonical(doc: Any) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(inputs: dict, found: List[dict], generation: int, action: str, instance: Optional[str] = None,
           current: Optional[dict] = None, restore: Optional[dict] = None) -> str:
    """sha256 (64 hex) of the canonical JSON of what --show printed and what
    --confirm would change: the inputs, the evidence, the current binding's
    generation (0: none), the action (adopt or undo), the data directory's
    instance ID (None: no instance.json yet), the sha256 of the whole current
    binding document (its prior included; None: none) and, for undo, what it
    puts back (restore's inputs, or unbound). Two data directories at the
    same generation with other histories or instances give other digests."""
    doc = {"action": action, "evidence": found, "generation": generation, "inputs": inputs,
           "instance": instance,
           "binding": None if current is None else hashlib.sha256(_canonical(current).encode("ascii")).hexdigest()}
    if action == UNDO_ACTION:
        doc["restore"] = ({"state": UNBOUND} if restore is None else
                          {"state": BOUND, "generation": restore.get("generation"), "inputs": restore.get("inputs")})
    return hashlib.sha256(_canonical(doc).encode("ascii")).hexdigest()


DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


# -- the binding file -----------------------------------------------------------------

def _str(v: Any) -> bool:
    return isinstance(v, str)


def _list_of(v: Any, ok: Callable[[Any], bool]) -> bool:
    return isinstance(v, list) and all(ok(x) for x in v)


def _path_entry(e: Any) -> bool:
    """_entry's shape: {"path": str, "kind": str}, maybe "default"/"implicit":
    bool; _lexical_entry's maybe "real": str."""
    return (isinstance(e, dict) and _str(e.get("path")) and _str(e.get("kind"))
            and all(isinstance(e[k], bool) for k in ("default", "implicit") if k in e)
            and ("real" not in e or _str(e["real"])))


def _include_item(item: Any) -> bool:
    """One resolved include entry (_include_entry's recorded dict)."""
    return (isinstance(item, dict) and _list_of(item.get("path"), _path_entry) and bool(item["path"])
            and "project_directory" in item
            and (item["project_directory"] is None or _path_entry(item["project_directory"]))
            and _list_of(item.get("env_file"), _path_entry))


def _valid_inputs(inputs: Any) -> bool:
    """Every field of a binding's inputs has the type compute_inputs gives
    it, recursively: differences() and --show's rendering read them without
    further checks (review round 4: a null file entry, a string for a list,
    a list for a mapping or a missing key made them raise)."""
    if not isinstance(inputs, dict):
        return False
    if not all(_str(inputs.get(k)) for k in ("daemon", "project", "compose_dir", "env_mode")):
        return False
    if not _list_of(inputs.get("passthrough"), _str):
        return False
    sel = inputs.get("file_selection")
    if not (isinstance(sel, dict) and _str(sel.get("source")) and _list_of(sel.get("files"), _path_entry)
            and isinstance(sel.get("controls"), dict)
            and all(_str(k) and _str(v) for k, v in sel["controls"].items())):
        return False
    clo = inputs.get("closure")
    if not isinstance(clo, dict) or not isinstance(clo.get("includes"), dict):
        return False
    for key, found in clo["includes"].items():
        if not (_str(key) and isinstance(found, dict) and _str(found.get("project_directory"))
                and _list_of(found.get("include"), _include_item)):
            return False
    if not _list_of(clo.get("env_files"), _path_entry):
        return False
    if "service_env_files" not in clo:
        return False
    sef = clo["service_env_files"]
    return sef is None or _list_of(sef, _path_entry)


def _valid(doc: Any, nested: bool = False) -> bool:
    """A binding document this controllerd reads: its fields' types
    checked, the inputs of a bound one recursively (_valid_inputs), and its
    prior the same way (without a prior of its own). Anything else is
    damaged (read_binding)."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return False
    gen = doc.get("generation")
    if not isinstance(gen, int) or isinstance(gen, bool) or gen < 1:
        return False
    if doc.get("state") not in (BOUND, UNBOUND) or doc.get("how") not in HOWS:
        return False
    if doc.get("state") == BOUND and not _valid_inputs(doc.get("inputs")):
        return False
    if doc.get("state") == UNBOUND and doc.get("inputs") is not None:
        return False
    at = doc.get("at")  # --show prints it as a local time
    if at is not None and (not isinstance(at, int) or isinstance(at, bool) or not 0 <= at <= MAX_AT):
        return False
    if not isinstance(doc.get("instance"), str) or not doc.get("instance"):
        return False
    prior = doc.get("prior")
    if nested:
        return True
    return prior is None or _valid(prior, nested=True)


def _too_large(name: str, exc) -> str:
    """Why a data file over store.READ_LIMIT is damaged (store.TooLarge)."""
    return (f"{name} in the data directory is damaged: it is {exc.size} bytes, over the {exc.limit} bytes "
            "controllerd reads back")


def read_binding(store) -> Tuple[Optional[dict], str]:
    """(binding, '') or (None, '') when there is none, (None, problem) when
    target-binding.json can't be used (one too large to read back
    included: damaged, as one that isn't JSON; other storage refusals, a
    link, another owner's, raise as they do for every data file)."""
    try:
        raw = store.read_bytes(BINDING)
    except _store.TooLarge as exc:
        return None, _too_large(BINDING, exc)
    if raw is None:
        return None, ""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, f"{BINDING} in the data directory isn't valid JSON"
    if not _valid(doc):
        return None, f"{BINDING} in the data directory isn't a binding this controllerd understands"
    return doc, ""


def read_instance(store) -> Optional[str]:
    """instance.json's ID, None when it is missing; BindingError when damaged
    (too large to read back included)."""
    try:
        raw = store.read_bytes(INSTANCE)
    except _store.TooLarge as exc:
        raise BindingError(f"{_too_large(INSTANCE, exc)}: restore it from a backup") from None
    if raw is None:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("instance"), str) \
            or not re.fullmatch(r"[0-9a-f]{32}", doc["instance"]):
        raise BindingError(f"{INSTANCE} in the data directory is damaged: restore it from a backup")
    return doc["instance"]


def ensure_instance(store) -> str:
    """instance.json's ID, written (exclusively, once) if missing."""
    found = read_instance(store)
    if found is not None:
        return found
    doc = {"schema": SCHEMA, "instance": secrets.token_hex(16), "created": int(time.time())}
    if store.create(INSTANCE, doc):
        return doc["instance"]
    found = read_instance(store)
    if found is None:
        raise BindingError(f"{INSTANCE} appeared and disappeared while it was written: try again")
    return found


def _without_prior(binding: Optional[dict]) -> Optional[dict]:
    if binding is None:
        return None
    return {k: v for k, v in binding.items() if k != "prior"}


# The most bytes a binding's own part (without its prior) may take: half of
# what is read back (store.READ_LIMIT), so the next binding, which carries
# this one as its prior, still fits (review round 7: a 2.2 MB first binding
# made a 4.6 MB second one, which blocked every check, action, adopt and undo).
BINDING_MAX = _store.READ_LIMIT // 2
_NO_ID = "0" * 32  # sizes a document before instance.json exists (an ID has 32 characters)


def _document(state: str, how: str, inputs: Optional[dict], current: Optional[dict], instance: str) -> dict:
    return {
        "schema": SCHEMA,
        "state": state,
        "generation": (current or {}).get("generation", 0) + 1,
        "instance": instance,
        "how": how,
        "at": int(time.time()),
        "inputs": inputs if state == BOUND else None,
        "prior": _without_prior(current),
    }


def size_problem(doc: dict) -> str:
    """Why doc can't be written ('' when it can): its own part, measured as
    it is written once it is the next binding's prior, over BINDING_MAX;
    or the whole document over store.READ_LIMIT (a prior written before
    this bound). Sizes as Store writes them (store.encode)."""
    own = len(_store.encode({"prior": _without_prior(doc)}))
    if own > BINDING_MAX:
        return (f"the binding would be {own} bytes; the limit is {BINDING_MAX} (half of the {_store.READ_LIMIT} "
                "bytes controllerd reads back, so a binding and the one before it always fit)")
    whole = len(_store.encode(doc))
    if whole > _store.READ_LIMIT:
        return (f"the binding with the one before it would be {whole} bytes; the limit is {_store.READ_LIMIT} "
                "(what controllerd reads back)")
    return ""


def write_binding(store, state: str, how: str, inputs: Optional[dict], current: Optional[dict]) -> dict:
    """The next generation of target-binding.json (atomic, 0600, through
    the storage checks), instance.json written first if missing. current:
    the binding it follows (its prior, without its own prior).
    BindingError, having written nothing (instance.json neither), when it
    would be too large to read back (size_problem)."""
    found = read_instance(store)
    # Sized before anything is written, with the ID it carries (or one as long).
    doc = _document(state, how, inputs, current, found or _NO_ID)
    problem = size_problem(doc)
    if problem:
        raise BindingError(f"{problem}; nothing was written")
    doc["instance"] = found or ensure_instance(store)
    store.write(BINDING, doc)
    return doc


# -- comparing --------------------------------------------------------------------------

FIELDS = (
    ("daemon", "Docker daemon ID"),
    ("project", "Compose project"),
    ("compose_dir", "compose directory"),
    ("env_mode", "environment mode (CONTROLLERD_COMPOSE_ENV_MODE)"),
    ("passthrough", "pass-through names (CONTROLLERD_COMPOSE_ENV_PASSTHROUGH)"),
    ("file_selection", "file selection"),
    ("closure", "include and env-file closure"),
)


def _paths(entries) -> Dict[str, str]:
    return {e.get("path", "?"): e.get("kind", "?") for e in entries or []} if isinstance(entries, list) else {}


def _set_diff(what: str, old: Dict[str, str], new: Dict[str, str]) -> List[str]:
    out = []
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    kinds = sorted(p for p in set(old) & set(new) if old[p] != new[p])
    if added:
        out.append(f"{what} added: {', '.join(added)}")
    if removed:
        out.append(f"{what} removed: {', '.join(removed)}")
    for p in kinds:
        out.append(f"{what} {p} was {old[p]}, now {new[p]}")
    return out


def _short(value: Any) -> str:
    text = json.dumps(value, sort_keys=True) if not isinstance(value, str) else value
    return text if len(text) <= 120 else text[:117] + "..."


def differences(now: dict, bound: dict) -> List[str]:
    """Human-readable differences between the inputs now and the bound ones."""
    out: List[str] = []
    for key, label in FIELDS:
        a, b = bound.get(key), now.get(key)
        if a == b:
            continue
        if key == "passthrough" and isinstance(a, list) and isinstance(b, list):
            out += [f"{label}: {d}" for d in _set_diff("name", {n: "" for n in a}, {n: "" for n in b})]
        elif key == "file_selection" and isinstance(a, dict) and isinstance(b, dict):
            if a.get("source") != b.get("source"):
                out.append(f"{label}: bound from {a.get('source')}, now from {b.get('source')}")
            old_files = [e.get("path") for e in a.get("files") or []]
            new_files = [e.get("path") for e in b.get("files") or []]
            if old_files != new_files:
                out.append(f"{label}: bound {', '.join(map(str, old_files)) or '(none)'}; "
                           f"now {', '.join(map(str, new_files)) or '(none)'}")
            else:
                out += [f"{label}: {d}" for d in _set_diff("file", _paths(a.get("files")), _paths(b.get("files")))]
            ca, cb = a.get("controls") or {}, b.get("controls") or {}
            for name in sorted(set(ca) | set(cb)):
                if ca.get(name) != cb.get(name):
                    out.append(f"{label}: {name} was {ca[name] if name in ca else '(unset)'}, "
                               f"now {cb[name] if name in cb else '(unset)'}")
        elif key == "closure" and isinstance(a, dict) and isinstance(b, dict):
            ia, ib = a.get("includes") or {}, b.get("includes") or {}
            for path in sorted(set(ia) | set(ib)):
                if path not in ia:
                    out.append(f"{label}: {path} is now read for includes")
                elif path not in ib:
                    out.append(f"{label}: {path} is no longer read for includes")
                elif ia[path] != ib[path]:
                    out.append(f"{label}: the include section of {path} changed (what it selects: paths, env files "
                               "or project directories)")
            out += [f"{label}: {d}" for d in _set_diff("env file", _paths(a.get("env_files")),
                                                       _paths(b.get("env_files")))]
            sa, sb = a.get("service_env_files"), b.get("service_env_files")
            if sa != sb:
                if sa is None or sb is None:
                    out.append(f"{label}: the services' env_file paths were "
                               f"{'unknown' if sa is None else 'known'}, now {'unknown' if sb is None else 'known'}")
                else:
                    out += [f"{label}: {d}" for d in _set_diff("service env_file", _paths(sa), _paths(sb))]
            if not out or all(not d.startswith(label) for d in out):
                out.append(f"{label} differs")
        else:
            out.append(f"{label}: bound {_short(a)}, now {_short(b)}")
    extra = sorted((set(bound) | set(now)) - {k for k, _ in FIELDS})
    for key in extra:
        if bound.get(key) != now.get(key):
            out.append(f"{key} differs")
    return out


# -- the gate -----------------------------------------------------------------------------

@dataclass
class Verdict:
    """What a locked check or action found. state: MATCHED, NOT_ADOPTED,
    MISMATCHED, DAMAGED or UNVERIFIED; reason: why it isn't matched
    (differences: the fields, for MISMATCHED); adopted: this run bound the
    target automatically (legacy data)."""

    state: str
    reason: str = ""
    differences: List[str] = field(default_factory=list)
    adopted: bool = False

    @property
    def matched(self) -> bool:
        return self.state == MATCHED

    def describe(self) -> str:
        """One sentence: the state and its reason."""
        if self.matched:
            return "the Compose target matches its binding"
        what = {
            NOT_ADOPTED: "isn't adopted",
            MISMATCHED: "doesn't match its binding",
            DAMAGED: "can't be compared with its binding",
            UNVERIFIED: "can't be verified",
        }.get(self.state, self.state)
        return f"the Compose target {what}" + (f" ({self.reason})" if self.reason else "")

    def refusal(self) -> str:
        """An action's refusal reason (ops.refusal_message adds what was done: nothing)."""
        return f"not acting: {self.describe()}; {SHOW_HINT} to review it, then adopt it"

    def blocked_check(self) -> str:
        """A blocked check's message (ops.CheckBlocked): the verdict, that
        nothing was read or saved, and ADOPT_HINT."""
        return (f"check blocked: {self.describe()}. No repo was read and no check result was saved; "
                f"{ADOPT_HINT}")

    def to_dict(self) -> dict:
        return {"state": self.state, "reason": self.reason, "differences": list(self.differences),
                "adopted": self.adopted, "hint": "" if self.matched else SHOW_HINT}


def legacy_data(store) -> bool:
    """Data written before stage 3c: build records, or a saved snapshot."""
    return bool(store.built()) or store.exists("snapshot.json")


def auto_eligible(settings, store) -> str:
    """'' when legacy auto-adoption may be tried (before any docker call),
    else why not."""
    if store.exists(BINDING) or store.exists(INSTANCE):
        return "this data directory has had a binding (instance.json)"
    if not legacy_data(store):
        return "no binding yet"
    if settings.compose_env_mode != INHERIT:
        return "no binding yet (legacy data is adopted automatically only with CONTROLLERD_COMPOSE_ENV_MODE=inherit)"
    if settings.compose_files:
        return f"no binding yet (legacy data is adopted automatically only with {FILES_SETTING} unset)"
    return ""


def evaluate(settings, store, docker, log: Callable[[str], None] = lambda _l: None,
             auto: bool = False, verify: Optional[Callable[[], None]] = None) -> Verdict:
    """Compare the target now with the stored binding (under the run lock
    the caller holds; read-only unless auto). auto: a check or action may
    adopt legacy data (auto_eligible, a local daemon, and verify() passing:
    the target checks an update runs), writing instance.json and the
    binding (how auto-legacy) and logging one line; never startup, serve's
    readiness, owner-audit or adopt --show."""
    from .dockerctl import DockerError
    from .gitrepo import GitError
    from .ops import ActionError

    binding, problem = read_binding(store)
    if problem:
        return Verdict(DAMAGED, f"{problem}; restore it from a backup, or move it aside and adopt again")
    if binding is None or binding.get("state") == UNBOUND:
        why = "no binding yet" if binding is None else "the first adoption was undone"
        if binding is None and auto:
            why = auto_eligible(settings, store) or ""
            if not why:
                try:
                    facts = docker.binding_facts()
                    if facts.get("remote"):
                        raise BindingError(f"Docker isn't reached through this host's unix socket ({facts['remote']})")
                    inputs = compute_inputs(settings, facts)
                    if verify is not None:
                        verify()
                except (BindingError, DockerError, GitError, OSError, ValueError) as exc:
                    return Verdict(NOT_ADOPTED, f"no binding yet; legacy data wasn't adopted automatically: {exc}")
                except ActionError as exc:  # verify(): the target checks refused
                    return Verdict(NOT_ADOPTED, "no binding yet; legacy data wasn't adopted automatically: "
                                   + str(getattr(exc, "reason", "") or exc))
                try:
                    written = write_binding(store, BOUND, AUTO_LEGACY, inputs, None)
                except BindingError as exc:  # too large to read back: nothing written
                    return Verdict(NOT_ADOPTED, f"no binding yet; legacy data wasn't adopted automatically: {exc}")
                log(f"Adopted the Compose target automatically (data from before target bindings): project "
                    f"{inputs['project']} in {inputs['compose_dir']} on daemon {inputs['daemon']} (generation "
                    f"{written['generation']}); `controllerd adopt --show` shows it")
                return Verdict(MATCHED, adopted=True)
        return Verdict(NOT_ADOPTED, why)
    try:
        instance = read_instance(store)
    except BindingError as exc:
        return Verdict(DAMAGED, str(exc))
    if instance is None or instance != binding.get("instance"):
        return Verdict(DAMAGED, f"{INSTANCE} in the data directory is "
                       + ("missing" if instance is None else "another instance's than the binding's")
                       + ": restore it from a backup")
    try:
        inputs = compute_inputs(settings, docker.binding_facts())
    except (BindingError, DockerError, OSError) as exc:
        return Verdict(UNVERIFIED, f"its inputs can't be read now: {exc}")
    try:
        found = differences(inputs, binding["inputs"])
    except Exception as exc:  # noqa: BLE001 - a shape _valid let through: damaged, never a traceback
        return Verdict(DAMAGED, f"{BINDING} in the data directory can't be compared with the target "
                       f"({type(exc).__name__}: {exc}); restore it from a backup, or move it aside and adopt again")
    if found:
        return Verdict(MISMATCHED, "; ".join(found), found)
    return Verdict(MATCHED)


# -- adopt ---------------------------------------------------------------------------------

@dataclass
class Plan:
    """What `adopt --show` printed and `--confirm` applies (recomputed under
    the run lock each time)."""

    action: str
    inputs: dict
    evidence: List[dict]
    current: Optional[dict]  # the binding now (None: none)
    remote: str  # why the daemon isn't local ('' when it is)
    restore: Optional[dict] = None  # undo: the binding put back (None: unbound)
    instance: Optional[str] = None  # instance.json's ID (None: none yet)

    @property
    def generation(self) -> int:
        return (self.current or {}).get("generation", 0)

    @property
    def digest(self) -> str:
        return digest(self.inputs, self.evidence, self.generation, self.action, instance=self.instance,
                      current=self.current, restore=self.restore)


def plan(settings, store, docker, undo: bool = False) -> Plan:
    """The current inputs, evidence and binding (read-only), for --show and
    --confirm. BindingError: the binding is damaged, there is nothing to
    undo, or the inputs can't be computed."""
    current, problem = read_binding(store)
    if problem:
        raise BindingError(f"{problem}: restore it from a backup, or move it aside (it is never deleted) and "
                           "adopt again")
    instance = read_instance(store)  # a damaged marker refuses here too
    if undo:
        if current is None:
            raise BindingError("nothing to undo: there is no binding yet")
        if current.get("state") == UNBOUND:
            raise BindingError("nothing to undo: the target isn't adopted (adopt it with --show, then --confirm)")
    facts = docker.binding_facts()
    inputs = compute_inputs(settings, facts)
    restore = None
    if undo:
        prior = (current or {}).get("prior")
        restore = prior if isinstance(prior, dict) and prior.get("state") == BOUND else None
    return Plan(UNDO_ACTION if undo else ADOPT, inputs, evidence(facts), current, str(facts.get("remote") or ""),
                restore, instance)


def _what_to_write(p: Plan) -> Tuple[str, str, Optional[dict]]:
    """(state, how, inputs) of the binding apply(p) writes."""
    if p.action == ADOPT:
        return BOUND, CONFIRM, p.inputs
    if p.restore is None:
        return UNBOUND, UNDO, None
    return BOUND, UNDO, p.restore.get("inputs")


def apply(store, p: Plan) -> dict:
    """Write what p confirms (the caller recomputed p under the run lock and
    checked its digest, locality and target checks). BindingError, having
    written nothing: it would be too large to read back (size_problem)."""
    state, how, inputs = _what_to_write(p)
    return write_binding(store, state, how, inputs, p.current)


def plan_size_problem(p: Plan) -> str:
    """size_problem() of what apply(p) would write now ('' when it fits)."""
    state, how, inputs = _what_to_write(p)
    return size_problem(_document(state, how, inputs, p.current, p.instance or _NO_ID))


def _describe_entry(e: Any) -> str:
    if not isinstance(e, dict):
        return str(e)
    real = f" (-> {e['real']})" if isinstance(e.get("real"), str) else ""
    return f"{e.get('path')}{real} [{e.get('kind')}]"


def _describe_inputs(inputs: dict) -> List[str]:
    sel = inputs.get("file_selection") or {}
    clo = inputs.get("closure") or {}
    lines = [
        f"  Docker daemon ID:  {inputs.get('daemon')}",
        f"  Compose project:   {inputs.get('project')}",
        f"  compose directory: {inputs.get('compose_dir')}",
        f"  environment mode:  {inputs.get('env_mode')}"
        + ("" if inputs.get("env_mode") == ISOLATED or not inputs.get("passthrough")
           else " (pass-through names unused)"),
        f"  pass-through names: {', '.join(inputs.get('passthrough') or []) or '(none)'}",
        f"  files ({sel.get('source')}):",
    ]
    lines += [f"    {_describe_entry(e)}" for e in sel.get("files") or []]
    for name, value in sorted((sel.get("controls") or {}).items()):
        lines.append(f"  {name}={value}")
    lines.append("  includes:")
    includes = clo.get("includes") or {}
    if not any((v.get("include") for v in includes.values() if isinstance(v, dict))):
        lines.append("    (none)")
    for path, found in sorted(includes.items()):
        for item in (found.get("include") if isinstance(found, dict) else None) or []:
            paths = ", ".join(_describe_entry(e) for e in item.get("path") or [])
            extra = []
            if item.get("project_directory"):
                extra.append(f"project directory {_describe_entry(item['project_directory'])}")
            for e in item.get("env_file") or []:
                extra.append(f"{'default ' if e.get('implicit') else ''}env_file {_describe_entry(e)}")
            lines.append(f"    {path} includes {paths}" + (f" ({'; '.join(extra)})" if extra else ""))
    env_files = clo.get("env_files") or []
    lines.append("  interpolation env files: "
                 + (", ".join(_describe_entry(e) + (" (default .env)" if e.get("default") else "")
                              for e in env_files) or "(none: COMPOSE_DISABLE_ENV_FILE)"))
    sef = clo.get("service_env_files")
    lines.append("  services' env_file paths: " + (
        "(unknown: this compose has no `config --no-env-resolution`)" if sef is None
        else ", ".join(_describe_entry(e) for e in sef) or "(none)"))
    return lines


def render(p: Plan, verified: str) -> List[str]:
    """--show's text. verified: the target checks' outcome ('' passed)."""
    lines: List[str] = []
    if p.action == ADOPT:
        lines.append("The Compose target controllerd would bind (read now, under the run lock):")
    else:
        lines.append("The Compose target now (read under the run lock):")
    lines += _describe_inputs(p.inputs)
    lines.append(f"  containers of project {p.inputs.get('project')} (Compose-managed, running or not): "
                 + ("(none)" if not p.evidence else ""))
    for c in p.evidence:
        lines.append(f"    {c['name']} ({c['service']}, {c['state'] or '?'}) {c['id'][:12]}")
        lines.append(f"      working_dir:  {c['working_dir'] or '(no label)'}")
        lines.append(f"      config_files: {c['config_files'] or '(no label)'}")
    current = p.current
    lines.append("")
    if current is None:
        lines.append("Current binding: no binding yet.")
    else:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(current.get("at") or 0))
        lines.append(f"Current binding: generation {current['generation']}, {current['state']} "
                     f"({current['how']}, {when}).")
        if current.get("state") == BOUND:
            found = differences(p.inputs, current["inputs"])
            lines.append("  It matches the target now." if not found else "  Differences from the target now:")
            lines += [f"    - {d}" for d in found]
    if p.action == UNDO_ACTION:
        lines.append("")
        if p.restore is None:
            lines.append("Undo would leave the data directory unbound (this is its first adoption): actions stay "
                         "refused until the next `controllerd adopt` (no automatic adoption: instance.json stays).")
        else:
            lines.append(f"Undo would put back generation {p.restore.get('generation')}'s inputs:")
            lines += _describe_inputs(p.restore.get("inputs") or {})
            found = differences(p.inputs, p.restore.get("inputs") or {})
            lines.append("  They match the target now." if not found else
                         "  They differ from the target now (checks blocked, actions refused):")
            lines += [f"    - {d}" for d in found]
    lines.append("")
    too_large = plan_size_problem(p)
    if too_large:
        lines.append(f"adopt {'--undo ' if p.action == UNDO_ACTION else ''}--confirm would refuse: {too_large}.")
    if p.action == ADOPT:
        if p.remote:
            lines.append(f"adopt --confirm would refuse: Docker isn't reached through this host's unix socket "
                         f"({p.remote}); controllerd binds local daemons only.")
        elif verified:
            lines.append(f"adopt --confirm would refuse: the target checks fail: {verified}")
        else:
            lines.append("The target checks (as before an update) pass.")
    lines.append(f"Digest: {p.digest}")
    lines.append("To confirm exactly this, run:")
    lines.append(f"  controllerd adopt {'--undo ' if p.action == UNDO_ACTION else ''}--confirm {p.digest}")
    return lines


__all__ = ["BINDING", "BindingError", "INSTANCE", "MATCHED", "Plan", "Verdict", "apply", "compute_inputs",
           "differences", "digest", "evaluate", "evidence", "include_closure", "plan", "read_binding",
           "read_includes", "render"]
