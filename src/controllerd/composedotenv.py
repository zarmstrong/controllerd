"""compose's env-file reader, ported from compose-go (stdlib only).

What docker/compose reads of its env files (the .env beside the project,
COMPOSE_ENV_FILES: COMPOSE_FILE, COMPOSE_DISABLE_ENV_FILE, ...) decides
which files and directory it acts on, so composeenv reads them exactly as
compose does. Ported line by line from compose-spec/compose-go v2:

- dotenv/env.go: GetEnvFromFile (get_env_from_file)
- dotenv/godotenv.go: parseWithLookup (the UTF-8 BOM), expandVariables
- dotenv/parser.go: parser.parse, getStatementStart, locateKeyName,
  extractVarValue, expandEscapes, indexOfNonSpaceChar, hasQuotePrefix,
  isSpace
- template/template.go: Substitute and what it calls (DefaultPattern,
  substitute, DefaultReplacementAppliedFunc,
  getSubstitutionFunctionForTemplate, getFirstBraceClosingIndex, the
  default/required/alternative functions, partition): the ${VAR},
  ${VAR:-default}, ${VAR-default}, ${VAR:?err}, ${VAR?err}, ${VAR:+alt},
  ${VAR+alt} and $$ syntax.

An error here is an error in compose (it fails before it does anything):
DotenvError. Its messages name the file, the line and the variable, never
a value or the file's text (Go's quote the offending line or template).
This is not controllerd's reader of its own .env (config._load_env_file),
which stays as it is.
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .fsutil import open_regular

Lookup = Callable[[str], Tuple[str, bool]]


class DotenvError(ValueError):
    """compose would fail reading its env files."""


class InvalidTemplateError(DotenvError):
    """template.InvalidTemplateError."""


class MissingRequiredError(DotenvError):
    """template.MissingRequiredError (${VAR:?reason}, ${VAR?reason})."""

    def __init__(self, variable: str, reason: str) -> None:
        self.variable = variable
        self.reason = reason
        super().__init__(f"required variable {variable} is missing a value")


# -- Go's character classes -----------------------------------------------------------

# unicode.White_Space above Latin-1 (what unicode.IsSpace uses there).
_WHITE_SPACE_ABOVE_LATIN1 = frozenset(
    "\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


def _unicode_is_space(r: str) -> bool:
    """Go's unicode.IsSpace."""
    if ord(r) <= 0xFF:
        return r in "\t\n\v\f\r \x85\xa0"
    return r in _WHITE_SPACE_ABOVE_LATIN1


def _is_space(r: str) -> bool:
    """parser.go isSpace: a space character, but not a line break."""
    return r in "\t\v\f\r \x85\xa0"


def _is_letter(r: str) -> bool:
    """unicode.IsLetter: category L."""
    return unicodedata.category(r).startswith("L")


def _is_number(r: str) -> bool:
    """unicode.IsNumber: category N."""
    return unicodedata.category(r).startswith("N")


def _trim_left(s: str, f: Callable[[str], bool]) -> str:
    """strings.TrimLeftFunc."""
    i = 0
    while i < len(s) and f(s[i]):
        i += 1
    return s[i:]


def _trim_right(s: str, f: Callable[[str], bool]) -> str:
    """strings.TrimRightFunc."""
    i = len(s)
    while i > 0 and f(s[i - 1]):
        i -= 1
    return s[:i]


# -- template/template.go ---------------------------------------------------------------

# DefaultPattern: "\$(?i:(?P<escaped>\$)|(?P<named>[_a-z][_a-z0-9]*)|
# {(?:(?P<braced>[_a-z][_a-z0-9]*(?::?[-+?](.*))?)}|(?P<invalid>)))".
# RE2's (?i) folds [a-z] to A-Z plus U+017F (ſ, with s) and U+212A (the
# Kelvin sign, with k), and nothing else: spelled out here, since Python's
# IGNORECASE folds more (U+0130, U+0131). Go's "." stops at "\n", like
# Python's; both prefer the leftmost alternative and the longest ".*".
_NAME_START = "_A-Za-z\u017f\u212a"
_NAME_CHAR = "_A-Za-z0-9\u017f\u212a"
DEFAULT_PATTERN = re.compile(
    r"\$(?:(?P<escaped>\$)|(?P<named>[" + _NAME_START + r"][" + _NAME_CHAR + r"]*)|"
    r"\{(?:(?P<braced>[" + _NAME_START + r"][" + _NAME_CHAR + r"]*(?::?[-+?](.*))?)\}|(?P<invalid>)))"
)


def substitute(template: str, mapping: Lookup) -> str:
    """template.Substitute (SubstituteWithOptions with the defaults:
    DefaultPattern, DefaultReplacementFunc). Go collects every failing
    substitution and returns them joined; any error makes the caller fail,
    so the first one is raised."""
    return DEFAULT_PATTERN.sub(lambda m: _default_replacement(m.group(0), mapping), template)


def _default_replacement(substring: str, mapping: Lookup) -> str:
    """DefaultReplacementAppliedFunc (through DefaultReplacementFunc)."""
    subs_func = _substitution_function_for_template(substring)
    closing = _first_brace_closing_index(substring)
    rest = ""
    if closing > -1:
        rest = substring[closing + 1:]
        substring = substring[:closing + 1]
    m = DEFAULT_PATTERN.search(substring)  # FindStringSubmatch
    groups = {name: (m.group(name) or "") if m else "" for name in ("escaped", "named", "braced")}
    if groups["escaped"]:
        return groups["escaped"]
    braced = False
    substitution = groups["named"]
    if not substitution:
        substitution = groups["braced"]
        braced = True
    if not substitution:
        raise InvalidTemplateError("invalid template (a $ compose can't substitute)")
    if braced:
        value, applied = subs_func(substitution, mapping)  # raises its error
        if applied:
            return value + substitute(rest, mapping)
    value, _ok = mapping(substitution)  # unset: "" (compose warns)
    return value


def _partition(s: str, sep: str) -> Tuple[str, str]:
    """partition: split at the first sep (none: s, "")."""
    if sep in s:
        head, tail = s.split(sep, 1)
        return head, tail
    return s, ""


def _with_default_when_presence(substitution: str, mapping: Lookup, not_empty: bool) -> Tuple[str, bool]:
    """withDefaultWhenPresence: ${VAR:+alt} (not_empty), ${VAR+alt}."""
    sep = ":+" if not_empty else "+"
    if sep not in substitution:
        return "", False
    name, default_value = _partition(substitution, sep)
    value, ok = mapping(name)
    if ok and (not not_empty or value != ""):
        return substitute(default_value, mapping), True
    return value, True


def _with_default_when_absence(substitution: str, mapping: Lookup, empty_or_unset: bool) -> Tuple[str, bool]:
    """withDefaultWhenAbsence: ${VAR:-default} (empty_or_unset), ${VAR-default}."""
    sep = ":-" if empty_or_unset else "-"
    if sep not in substitution:
        return "", False
    name, default_value = _partition(substitution, sep)
    value, ok = mapping(name)
    if not ok or (empty_or_unset and value == ""):
        return substitute(default_value, mapping), True
    return value, True


def _with_required(substitution: str, mapping: Lookup, sep: str, valid: Callable[[str], bool]) -> Tuple[str, bool]:
    """withRequired: ${VAR:?reason}, ${VAR?reason}."""
    if sep not in substitution:
        return "", False
    name, error_message = _partition(substitution, sep)
    value, ok = mapping(name)
    if not ok or not valid(value):
        raise MissingRequiredError(name, substitute(error_message, mapping))
    return value, True


# getSubstitutionFunctionForTemplate's interpolationMapping, in its order:
# requiredErrorWhenEmptyOrUnset, requiredErrorWhenUnset,
# defaultWhenEmptyOrUnset, defaultWhenUnset, defaultWhenNotEmpty, defaultWhenSet.
_INTERPOLATION: Tuple[Tuple[str, Callable[[str, Lookup], Tuple[str, bool]]], ...] = (
    (":?", lambda s, m: _with_required(s, m, ":?", lambda v: v != "")),
    ("?", lambda s, m: _with_required(s, m, "?", lambda _v: True)),
    (":-", lambda s, m: _with_default_when_absence(s, m, True)),
    ("-", lambda s, m: _with_default_when_absence(s, m, False)),
    (":+", lambda s, m: _with_default_when_presence(s, m, True)),
    ("+", lambda s, m: _with_default_when_presence(s, m, False)),
)


def _substitution_function_for_template(template: str):
    """getSubstitutionFunctionForTemplate: the function of the separator
    found first in template. Go sorts the table by index (absent last);
    present separators never share an index, so the first is the one with
    the smallest. With none present the order is unspecified, and no
    function applies (each needs its separator in the substitution)."""
    present = [(template.find(sep), i) for i, (sep, _f) in enumerate(_INTERPOLATION) if sep in template]
    if not present:
        return _INTERPOLATION[0][1]
    return _INTERPOLATION[min(present)[1]][1]


def _first_brace_closing_index(s: str) -> int:
    """getFirstBraceClosingIndex (Go skips the byte after each "{"; skipping
    the character is the same, as neither brace is part of a UTF-8 sequence)."""
    open_braces = 0
    i = 0
    while i < len(s):
        if s[i] == "}":
            open_braces -= 1
            if open_braces == 0:
                return i
        if s[i] == "{":
            open_braces += 1
            i += 1
        i += 1
    return -1


# -- dotenv/parser.go ---------------------------------------------------------------------

_CHAR_COMMENT = "#"
_QUOTES = ("'", '"')
# escapeSeqRegex `(\\(?:[abcfnrtv$"\\]|0\d{0,3}))`: RE2's \d is ASCII.
_ESCAPE_SEQ = re.compile(r'(\\(?:[abcfnrtv$"\\]|0[0-9]{0,3}))')
# exportRegex `^export\s+`: RE2's \s is [\t\n\f\r ].
_EXPORT = re.compile(r"^export[\t\n\f\r ]+")

_SIMPLE_ESCAPES = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", '"': '"'}


def _unquote_char(s: str) -> str:
    """strconv.UnquoteChar(s, '"') for what escapeSeqRegex finds (a
    backslash and one character, or a backslash and up to three digits):
    the character, or ValueError for strconv.ErrSyntax. The tail is ignored,
    as expandEscapes ignores it."""
    if len(s) <= 1:
        raise ValueError("syntax")
    c, rest = s[1], s[2:]
    if c in _SIMPLE_ESCAPES:
        return _SIMPLE_ESCAPES[c]
    if "0" <= c <= "7":
        v = ord(c) - ord("0")
        if len(rest) < 2:
            raise ValueError("syntax")
        for j in range(2):
            x = ord(rest[j]) - ord("0")
            if x < 0 or x > 7:
                raise ValueError("syntax")
            v = (v << 3) | x
        if v > 255:
            raise ValueError("syntax")
        return chr(v)
    raise ValueError("syntax")  # \c, \8, \9 ... (and \x, \u, \U, never matched)


def _expand_escapes(value: str) -> str:
    """expandEscapes: the escapes of a double-quoted value. \\$ becomes $$
    (a literal $ through the substitution); \\0 then up to three digits is
    rewritten to \\ and the digits (\\0163 is \\163, "s"); what UnquoteChar
    refuses is left as rewritten (\\01 stays \\1, \\0 is \\)."""
    def replace(m: "re.Match[str]") -> str:
        match = m.group(0)
        if match == "\\$":
            return "$$"
        if match.startswith("\\0"):
            match = "\\" + match[2:]  # strings.Replace(match, `\0`, `\`, 1)
        try:
            return _unquote_char(match)
        except ValueError:
            return match
    return _ESCAPE_SEQ.sub(replace, value)


def _expand_variables(value: str, env_map: Dict[str, str], lookup: Lookup) -> str:
    """godotenv.go expandVariables: template.Substitute, looking up lookup
    first, then what was read so far (env_map)."""
    def mapping(k: str) -> Tuple[str, bool]:
        v, ok = lookup(k)
        if ok:
            return v, True
        if k in env_map:
            return env_map[k], True
        return "", False
    return substitute(value, mapping)


def _no_lookup(_k: str) -> Tuple[str, bool]:
    return "", False


class _Parser:
    """parser.go parser."""

    def __init__(self) -> None:
        self.line = 1

    def parse(self, src: str, out: Dict[str, str], lookup: Optional[Lookup] = None) -> None:
        """parser.parse: into out (also what interpolation sees)."""
        lookup = lookup or _no_lookup
        cutset = src
        while True:
            cutset = self._get_statement_start(cutset)
            if cutset == "":
                break  # reached end of file
            key, left, inherited = self._locate_key_name(cutset)
            if key == "":
                raise DotenvError(f"line {self.line}: key cannot be empty")
            if " " in key:
                raise DotenvError(f"line {self.line}: key cannot contain a space")
            if inherited:
                self.line += 1
                value, ok = lookup(key)
                if ok:
                    out[key] = value
                cutset = left
                continue
            value, left = self._extract_var_value(left, out, lookup)
            out[key] = value
            cutset = left

    def _get_statement_start(self, src: str) -> str:
        """getStatementStart: skips whitespace and comment lines (its
        recursion as a loop)."""
        while True:
            pos = self._index_of_non_space_char(src)
            if pos == -1:
                return ""
            src = src[pos:]
            if src[0] != _CHAR_COMMENT:
                return src
            pos = src.find("\n")  # skip comment section
            if pos == -1:
                return ""
            src = src[pos:]

    def _locate_key_name(self, src: str) -> Tuple[str, str, bool]:
        """locateKeyName: (key, rest, inherited)."""
        inherited = False
        if _EXPORT.match(src):
            src = _trim_left(src[len("export"):], _is_space)
        key = ""
        offset = 0
        terminated = False
        for i, r in enumerate(src):
            if _is_space(r):
                continue
            if r in ("=", ":", "\n"):
                # library also supports yaml-style value declaration
                key = src[:i]
                offset = i + 1
                inherited = r == "\n"
                terminated = True
                break
            if r in ("_", ".", "-", "[", "]"):
                continue
            if _is_letter(r) or _is_number(r):
                continue
            raise DotenvError(f"line {self.line}: unexpected character in a variable name")
        if src == "":
            raise DotenvError("zero length string")
        if not terminated:
            # the file ends right after the key: inherited
            key = src
            offset = len(src)
            inherited = True
        key = _trim_right(key, _unicode_is_space)
        return key, _trim_left(src[offset:], _is_space), inherited

    def _extract_var_value(self, src: str, env_map: Dict[str, str], lookup: Lookup) -> Tuple[str, str]:
        """extractVarValue: (value, rest)."""
        quote = src[0] if src[:1] in _QUOTES else ""  # hasQuotePrefix
        if not quote:
            # unquoted value - read until new line
            value, _sep, rest = src.partition("\n")  # strings.Cut
            self.line += 1
            value = value.partition(" #")[0]  # inline comments on unquoted lines
            value = _trim_right(value, _unicode_is_space)
            return _expand_variables(value, env_map, lookup), rest
        previous_is_escape = False
        chars: List[str] = []
        for i in range(1, len(src)):
            char = src[i]
            if char == "\n":
                self.line += 1
            if char != quote:
                if not previous_is_escape and char == "\\":
                    previous_is_escape = True
                    continue
                if previous_is_escape:
                    previous_is_escape = False
                    chars.append("\\")
                chars.append(char)
                continue
            # skip escaped quote symbol (\" or \', depends on quote)
            if previous_is_escape:
                previous_is_escape = False
                chars.append(char)
                continue
            value = "".join(chars)
            if quote == '"':
                # expand standard shell escape sequences & then interpolate
                value = _expand_variables(_expand_escapes(value), env_map, lookup)
            return value, src[i + 1:]
        raise DotenvError(f"line {self.line}: unterminated quoted value")

    def _index_of_non_space_char(self, src: str) -> int:
        """indexOfNonSpaceChar (counting the line breaks it passes)."""
        for i, r in enumerate(src):
            if r == "\n":
                self.line += 1
            if not _unicode_is_space(r):
                return i
        return -1


def parse_with_lookup(data: bytes, out: Dict[str, str], lookup: Optional[Lookup] = None) -> None:
    """godotenv.go parseWithLookup: a leading UTF-8 BOM dropped. Go parses
    the bytes as they are; invalid UTF-8 is kept (surrogateescape) and,
    like Go's U+FFFD, is neither a letter, a number nor a space."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    _Parser().parse(data.decode("utf-8", "surrogateescape"), out, lookup)


def parse(src: str, lookup: Optional[Lookup] = None) -> Dict[str, str]:
    """godotenv.go UnmarshalWithLookup (for tests and callers with text)."""
    out: Dict[str, str] = {}
    _Parser().parse(src, out, lookup)
    return out


# -- dotenv/env.go ----------------------------------------------------------------------

def get_env_from_file(current_env: Dict[str, str], filenames: Sequence[str], cwd: str = "") -> Dict[str, str]:
    """GetEnvFromFile(currentEnv, filenames): the files in order into one
    map (a later file's value wins); a value is interpolated looking in
    current_env first, then in what was read so far (this file's earlier
    lines and the earlier files); a line with only a name takes that
    lookup's value. Paths are made absolute against cwd (filepath.Abs, in
    compose's working directory). A file that is missing, a directory or
    unreadable, or that doesn't parse, raises DotenvError (compose fails).

    Unlike Go, a file that isn't a regular file (a FIFO, a device) is
    refused rather than read: reading it could block, and controllerd
    can't tell what compose would read from it."""
    env_map: Dict[str, str] = {}

    def lookup(k: str) -> Tuple[str, bool]:
        if k in current_env:
            return current_env[k], True
        if k in env_map:
            return env_map[k], True
        return "", False

    for name in filenames:
        path = os.path.normpath(os.path.join(cwd or os.getcwd(), name))
        try:
            st = os.stat(path)
        except FileNotFoundError:
            raise DotenvError(f"couldn't find env file: {path}") from None
        except OSError as exc:
            raise DotenvError(f"{path}: {exc.strerror or exc}") from None
        if stat.S_ISDIR(st.st_mode):
            raise DotenvError(f"{path} is a directory")
        fd = open_regular(path, follow=True)
        if fd is None:
            raise DotenvError(f"couldn't read env file: {path}")
        try:
            with os.fdopen(fd, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            raise DotenvError(f"couldn't read env file: {path}: {exc.strerror or exc}") from None
        try:
            parse_with_lookup(data, env_map, lookup)
        except DotenvError as exc:
            raise DotenvError(f"failed to read {path}: {exc}") from None
    return env_map
