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
  failing): actions refuse before any git or compose change, and checks
  run read-only (no fetch, GIT_OPTIONAL_LOCKS=0, nothing saved).

What is bound (the "inputs"; README.md, "Target binding"): the daemon ID
(`docker info`), the project (`config --format json`'s name), the
canonical compose directory, the environment mode and pass-through NAMES,
the file selection (CONTROLLERD_COMPOSE_FILES, or Compose's native
discovery: the four file-selection controls `config --environment` reports
and the default-named files in the compose directory, or COMPOSE_FILE's
entries) and its closure: each file's top-level `include:` entries
(read_includes: paths, env files and project directories, recursively,
bounded) and the env files Compose interpolates with (the project's .env or
COMPOSE_ENV_FILES, none with COMPOSE_DISABLE_ENV_FILE) and the services'
env_file paths. Paths, existence and type only: never a file's contents,
and from Compose's environment only those four controls.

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
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .composeenv import CONFIG_FILES_LABEL, INHERIT, ISOLATED, SERVICE_LABEL, WORKING_DIR_LABEL, ComposeTarget

SCHEMA = 1
BINDING = "target-binding.json"
INSTANCE = "instance.json"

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

# The file-selection controls Compose reports in `config --environment`:
# their values are stored (paths and flags); no other value from that
# environment is ever kept, printed or hashed.
SELECTION_CONTROLS = ("COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "COMPOSE_ENV_FILES", "COMPOSE_DISABLE_ENV_FILE")
ENV_FILE_CONTROLS = ("COMPOSE_ENV_FILES", "COMPOSE_DISABLE_ENV_FILE")
# compose-go's default file names (cli/options.go DefaultFileNames and
# DefaultOverrideFileNames): every one that exists in the compose directory
# is recorded (no upward parent search).
DEFAULT_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
OVERRIDE_FILES = ("compose.override.yml", "compose.override.yaml", "docker-compose.override.yml",
                  "docker-compose.override.yaml")

# The include closure's bounds: nesting levels below a top-level file, and
# files read in all. Past either, the inputs can't be computed (refused).
MAX_DEPTH = 8
MAX_FILES = 64
READ_MAX = 4 << 20  # bytes of one compose file read for its include section

FILES_SETTING = "CONTROLLERD_COMPOSE_FILES"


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
    import stat as _stat

    if _stat.S_ISREG(st.st_mode):
        return "file"
    if _stat.S_ISDIR(st.st_mode):
        return "dir"
    return "other"


def _remote(path: str) -> bool:
    """A remote include (git or OCI): recorded as written, never read."""
    return "://" in path or path.startswith(("git@", "oci:"))


def canonical(path: str, base: str) -> str:
    """path made absolute against base, then canonical (realpath)."""
    if _remote(path):
        return path
    return os.path.realpath(os.path.join(base, path))


def _entry(path: str) -> dict:
    return {"path": path, "kind": "remote" if _remote(path) else kind_of(path)}


def _truthy(value: str) -> bool:
    """Go's strconv.ParseBool true values (how Compose reads
    COMPOSE_DISABLE_ENV_FILE); anything else is false."""
    return value.strip() in ("1", "t", "T", "TRUE", "true", "True")


# -- the include reader -----------------------------------------------------------------

_HEADER = re.compile(r"""^(?:include|"include"|'include')[ ]*:[ ]*(?:#.*)?$""")
_KEY_LINE = re.compile(r"""^(?:[A-Za-z0-9_][A-Za-z0-9_.-]*|"[^"\\]*"|'[^']*')[ ]*:(?:[ ]|$)""")
_MAP_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)[ ]*:(?:[ ]+(.*))?$")
# Characters the reader doesn't interpret in an include section (anchors,
# aliases, tags, flow collections, block scalars, interpolation, escapes,
# tabs): the section's text is fingerprinted instead.
_UNSURE = set("&*!{}[]|>$\\\t%@`")
INCLUDE_KEYS = ("path", "env_file", "project_directory")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _strip_comment(line: str) -> str:
    """line without a trailing YAML comment (a # at the start or after
    whitespace, outside quotes: a quote opens only where a scalar can
    start, so `it's` in a plain scalar is just a character); a quote left
    open keeps the rest of the line."""
    quote = ""
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"" and (i == 0 or line[i - 1] in " \t"):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _balanced(text: str) -> bool:
    """Quotes closed and flow brackets balanced on one line (a top-level
    value that continues on the next line can't be followed safely)."""
    depth, quote = 0, ""
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                if quote == "'" and text[i + 1:i + 2] == "'":
                    i += 2
                    continue
                quote = ""
            elif ch == "\\" and quote == '"':
                i += 1
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            break
        i += 1
    return not quote and depth == 0


def _scalar(text: str) -> Optional[str]:
    """A one-line scalar the reader is sure of: single-quoted ('' escapes),
    double-quoted without backslashes, or plain (no ': ', no trailing ':',
    not starting with an indicator, not null/~/empty). None otherwise."""
    text = text.strip()
    if not text:
        return None
    if text[0] == "'":
        out, i = [], 1
        while i < len(text):
            if text[i] == "'":
                if text[i + 1:i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out) if not text[i + 1:].strip() else None
            out.append(text[i])
            i += 1
        return None
    if text[0] == '"':
        end = text.find('"', 1)
        if end < 0 or text[end + 1:].strip():
            return None
        value = text[1:end]
        return value if value else None
    if text[0] in "-?:,#'\"<~" or ": " in text or text.endswith(":") or " #" in text:
        return None
    if text in ("null", "Null", "NULL"):
        return None
    return text


def _rows(lines: Sequence[str]) -> Optional[List[Tuple[int, str]]]:
    """(indentation, content) of each line that isn't blank or a comment;
    None when a line can't be read for certain."""
    rows = []
    for line in lines:
        content = _strip_comment(line)
        if not content.strip():
            continue
        if any(ch in _UNSURE for ch in content):
            return None
        indent = len(content) - len(content.lstrip(" "))
        rows.append((indent, content[indent:]))
    return rows


def _sequence_values(rows: List[Tuple[int, str]]) -> Optional[List[str]]:
    """A block sequence of one-line scalars (every dash at one column)."""
    if not rows:
        return None
    col = rows[0][0]
    out = []
    for indent, content in rows:
        if indent != col or not content.startswith("- "):
            return None
        value = _scalar(content[2:])
        if value is None:
            return None
        out.append(value)
    return out


def _mapping(rows: List[Tuple[int, str]]) -> Optional[dict]:
    """An include entry written as a mapping: path (a string or a list),
    env_file (a string or a list), project_directory (a string); keys at
    one column, list values on the lines below (deeper, or at the key's
    column as an indentless sequence)."""
    if not rows:
        return None
    col = rows[0][0]
    found: Dict[str, List[str]] = {}
    i = 0
    while i < len(rows):
        indent, content = rows[i]
        m = _MAP_KEY.match(content) if indent == col else None
        if m is None or m.group(1) not in INCLUDE_KEYS or m.group(1) in found:
            return None
        key, inline = m.group(1), (m.group(2) or "").strip()
        i += 1
        below = []
        while i < len(rows) and (rows[i][0] > col or (rows[i][0] == col and rows[i][1].startswith("- "))):
            below.append(rows[i])
            i += 1
        if inline:
            value = _scalar(inline)
            if value is None or below:
                return None
            found[key] = [value]
        else:
            values = _sequence_values(below)
            if values is None:
                return None
            found[key] = values
    if "path" not in found or len(found.get("project_directory", [])) > 1:
        return None
    return found


def _entries(rows: List[Tuple[int, str]]) -> Optional[List[dict]]:
    """The include section's block sequence: each item a path, or a mapping
    (_mapping)."""
    if not rows:
        return []
    col = rows[0][0]
    out: List[dict] = []
    i = 0
    while i < len(rows):
        indent, content = rows[i]
        if indent != col or not (content == "-" or content.startswith("- ")):
            return None
        first = content[1:].lstrip(" ")
        i += 1
        body = []
        while i < len(rows) and rows[i][0] > col:
            body.append(rows[i])
            i += 1
        if first and not _MAP_KEY.match(first):
            value = _scalar(first)
            if value is None or body:
                return None
            out.append({"path": [value]})
            continue
        item_rows = ([(col + (len(content) - len(first)), first)] if first else []) + body
        found = _mapping(item_rows)
        if found is None:
            return None
        out.append(found)
    return out


def read_includes(text: str) -> Tuple[str, Any]:
    """What a compose file's top-level `include:` says, for certain:

    ("none", None): no include section;
    ("entries", [{"path": [...], "env_file": [...], "project_directory": [...]}, ...]):
        a block list of strings, or of mappings with those keys (as written,
        relative paths unresolved);
    ("fingerprint", {"of": ..., "sha256": ...}): anything else. "include
        section": the section's exact text (its header line through the line
        before the next top-level key), when it uses what this reader
        doesn't interpret (flow style, anchors/aliases, tags, ${...}
        interpolation, block scalars, escapes, tabs, odd indentation,
        unknown keys); "file": the whole file, when the document itself
        isn't a plain block mapping read for certain (several documents, a
        flow or merged top-level mapping, complex keys, a value that
        continues past its line), so an include can't be told apart.

    So a change to the include list always changes the answer, and an edit
    elsewhere in the file doesn't (except in the "file" case)."""
    if text.startswith(chr(0xFEFF)):  # a byte order mark
        text = text[1:]
    # CRLF line ends read as LF (the section's fingerprint too).
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]

    def whole() -> Tuple[str, Any]:
        return "fingerprint", {"of": "file", "sha256": _sha256(text)}

    sections: List[Tuple[int, int]] = []  # [start, end) line ranges of include sections
    inline: set = set()  # sections whose header line carries a value
    start: Optional[int] = None
    seen_content = False
    for n, line in enumerate(lines):
        if not line or line[0] in " \t":
            continue  # indented (or blank): inside whatever section is open
        if line[0] == "#":
            continue
        if line[0] == "-" and not line.startswith(("---", "-\t")) and (line == "-" or line[1] == " "):
            if not seen_content:
                return whole()  # a top-level sequence: not a mapping
            continue  # an indentless sequence item of the key above
        if re.match(r"^(---|\.\.\.)([ \t]|$)", line):
            if seen_content or line.strip() not in ("---",):
                return whole()  # several documents, or a document with properties
            continue
        seen_content = True
        if start is not None:
            sections.append((start, n))
            start = None
        m = _KEY_LINE.match(line)
        if m is None:
            return whole()  # flow mapping, merge key, complex key, directive, alias...
        key = m.group(0).rstrip(" :")
        if key[:1] in "'\"":
            key = key[1:-1]
        if key == "include":
            start = n
            if not _HEADER.match(line):
                inline.add(n)  # `include: [...]`, `include: &x`, `include: !reset`: not read
            continue
        if not _balanced(line[m.end():]):
            return whole()  # a value that continues on later lines
    if start is not None:
        sections.append((start, len(lines)))
    if not sections:
        return "none", None
    if len(sections) > 1:
        joined = "\n".join("\n".join(lines[a:b]) for a, b in sections)
        return "fingerprint", {"of": "include section", "sha256": _sha256(joined)}
    a, b = sections[0]
    section = "\n".join(lines[a:b])
    rows = _rows(lines[a + 1:b]) if a not in inline else None
    entries = _entries(rows) if rows is not None else None
    if entries is None:
        return "fingerprint", {"of": "include section", "sha256": _sha256(section)}
    return "entries", entries


def _read_text(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            raw = fh.read(READ_MAX + 1)
    except OSError as exc:
        raise BindingError(f"can't read {path} for its include section ({type(exc).__name__})") from None
    if len(raw) > READ_MAX:
        raise BindingError(f"{path} is larger than {READ_MAX} bytes; it can't be read for its include section")
    return raw.decode("utf-8", "surrogateescape")


def include_closure(top: Sequence[str]) -> Dict[str, Any]:
    """canonical file -> what its include section says (read_includes),
    with relative paths resolved against that file's directory and each
    path's kind, for the top-level files and, recursively, every included
    file that exists (at most MAX_DEPTH levels and MAX_FILES files: past
    that, BindingError). A file met again (a cycle, or included twice) is
    read once."""
    out: Dict[str, Any] = {}
    todo = [(path, 0) for path in top]
    while todo:
        path, depth = todo.pop(0)
        if path in out or _remote(path) or kind_of(path) != "file":
            continue
        if len(out) >= MAX_FILES:
            raise BindingError(f"the compose files include more than {MAX_FILES} files; controllerd can't follow them")
        how, found = read_includes(_read_text(path))
        if how != "entries":
            out[path] = {"include": found} if how == "fingerprint" else {"include": []}
            continue
        base = os.path.dirname(path)
        entries = []
        for item in found:
            paths = [canonical(p, base) for p in item["path"]]
            entries.append({
                "path": [_entry(p) for p in paths],
                "env_file": [_entry(canonical(p, base)) for p in item.get("env_file", [])],
                "project_directory": [_entry(canonical(p, base)) for p in item.get("project_directory", [])],
            })
            for p in paths:
                if p not in out:
                    if depth + 1 > MAX_DEPTH:
                        raise BindingError(f"the compose files nest includes deeper than {MAX_DEPTH} levels; "
                                           "controllerd can't follow them")
                    todo.append((p, depth + 1))
        out[path] = {"include": entries}
    return out


# -- inputs and evidence ------------------------------------------------------------

def compute_inputs(settings, facts: dict) -> dict:
    """The target's inputs from settings and Docker.binding_facts() (read
    under the run lock), with the files read now. BindingError when they
    can't be computed (no compose file to bind, includes past the bounds)."""
    target = ComposeTarget.from_settings(settings)
    compose_dir = os.path.realpath(str(settings.compose_dir))
    env = facts.get("environment") or {}
    controls = {k: str(env[k]) for k in SELECTION_CONTROLS if k in env}
    if target.files:
        source = FILES_SETTING
        given = [os.path.abspath(f) for f in target.files]
        controls = {k: v for k, v in controls.items() if k in ENV_FILE_CONTROLS}  # -f: COMPOSE_FILE is unused
    elif controls.get("COMPOSE_FILE", ""):
        source = "COMPOSE_FILE"
        sep = controls.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
        given = [os.path.join(compose_dir, e) for e in controls["COMPOSE_FILE"].split(sep) if e]
    else:
        source = "default names"
        given = [os.path.join(compose_dir, n) for n in DEFAULT_FILES + OVERRIDE_FILES
                 if kind_of(os.path.join(compose_dir, n)) == "file"]
    files = [canonical(f, compose_dir) for f in given]
    if not files:
        raise BindingError(
            f"no compose file to bind: none of {', '.join(DEFAULT_FILES)} (or their override files) is in the "
            f"compose directory {compose_dir}, and controllerd doesn't search its parents as Compose does. "
            f"Set {FILES_SETTING} to the stack's top-level compose file(s)")
    # Compose's project directory: the first file's, as it was named (a
    # symlinked compose file keeps its link's directory), made canonical.
    project_dir = os.path.realpath(os.path.dirname(given[0]))
    if _truthy(controls.get("COMPOSE_DISABLE_ENV_FILE", "")):
        env_files: List[str] = []
    elif controls.get("COMPOSE_ENV_FILES", ""):
        env_files = [canonical(e, project_dir) for e in controls["COMPOSE_ENV_FILES"].split(",") if e]
    else:
        env_files = [os.path.join(project_dir, ".env")]
    service_env_files = facts.get("service_env_files")
    return {
        "daemon": str(facts.get("daemon") or ""),
        "project": str(facts.get("project") or ""),
        "compose_dir": compose_dir,
        "env_mode": target.mode,
        "passthrough": sorted(set(target.passthrough)),
        "file_selection": {"source": source, "files": [_entry(f) for f in files], "controls": controls},
        "closure": {
            "includes": include_closure(files),
            "env_files": [_entry(f) for f in env_files],
            # None: this compose can't report them (`--no-env-resolution` unknown)
            "service_env_files": None if service_env_files is None else [
                _entry(os.path.realpath(p)) for p in sorted(set(service_env_files))],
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


def digest(inputs: dict, found: List[dict], generation: int, action: str) -> str:
    """sha256 (64 hex) of the canonical JSON of what --show printed: the
    inputs, the evidence, the current binding's generation (0: none) and
    the action (adopt or undo)."""
    doc = {"action": action, "evidence": found, "generation": generation, "inputs": inputs}
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


# -- the binding file -----------------------------------------------------------------

def _valid(doc: Any, nested: bool = False) -> bool:
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA:
        return False
    gen = doc.get("generation")
    if not isinstance(gen, int) or isinstance(gen, bool) or gen < 1:
        return False
    if doc.get("state") not in (BOUND, UNBOUND) or doc.get("how") not in HOWS:
        return False
    if doc.get("state") == BOUND and not isinstance(doc.get("inputs"), dict):
        return False
    if not isinstance(doc.get("instance"), str) or not doc.get("instance"):
        return False
    prior = doc.get("prior")
    if nested:
        return True
    return prior is None or _valid(prior, nested=True)


def read_binding(store) -> Tuple[Optional[dict], str]:
    """(binding, '') or (None, '') when there is none, (None, problem) when
    target-binding.json can't be used."""
    raw = store.read_bytes(BINDING)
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
    """instance.json's ID, None when it is missing; BindingError when damaged."""
    raw = store.read_bytes(INSTANCE)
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


def write_binding(store, state: str, how: str, inputs: Optional[dict], current: Optional[dict]) -> dict:
    """The next generation of target-binding.json (atomic, 0600, through
    the storage checks), instance.json written first if missing. current:
    the binding it follows (its prior, without its own prior)."""
    instance = ensure_instance(store)
    doc = {
        "schema": SCHEMA,
        "state": state,
        "generation": (current or {}).get("generation", 0) + 1,
        "instance": instance,
        "how": how,
        "at": int(time.time()),
        "inputs": inputs if state == BOUND else None,
        "prior": _without_prior(current),
    }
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
                    out.append(f"{label}: the include section of {path} changed")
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
                written = write_binding(store, BOUND, AUTO_LEGACY, inputs, None)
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
    found = differences(inputs, binding["inputs"])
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

    @property
    def generation(self) -> int:
        return (self.current or {}).get("generation", 0)

    @property
    def digest(self) -> str:
        return digest(self.inputs, self.evidence, self.generation, self.action)


def plan(settings, store, docker, undo: bool = False) -> Plan:
    """The current inputs, evidence and binding (read-only), for --show and
    --confirm. BindingError: the binding is damaged, there is nothing to
    undo, or the inputs can't be computed."""
    current, problem = read_binding(store)
    if problem:
        raise BindingError(f"{problem}: restore it from a backup, or move it aside (it is never deleted) and "
                           "adopt again")
    read_instance(store)  # a damaged marker refuses here too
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
                restore)


def apply(store, p: Plan) -> dict:
    """Write what p confirms (the caller recomputed p under the run lock and
    checked its digest, locality and target checks)."""
    if p.action == ADOPT:
        return write_binding(store, BOUND, CONFIRM, p.inputs, p.current)
    if p.restore is None:
        return write_binding(store, UNBOUND, UNDO, None, p.current)
    return write_binding(store, BOUND, UNDO, p.restore.get("inputs"), p.current)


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
    lines += [f"    {e.get('path')} [{e.get('kind')}]" for e in sel.get("files") or []]
    for name, value in sorted((sel.get("controls") or {}).items()):
        lines.append(f"  {name}={value}")
    lines.append("  includes:")
    includes = clo.get("includes") or {}
    if not any((v.get("include") for v in includes.values())):
        lines.append("    (none)")
    for path, found in sorted(includes.items()):
        inc = found.get("include")
        if isinstance(inc, dict):
            lines.append(f"    {path}: {inc.get('of')} fingerprinted (sha256 {inc.get('sha256')}): "
                         "not read for certain")
            continue
        for item in inc or []:
            paths = ", ".join(f"{e['path']} [{e['kind']}]" for e in item.get("path") or [])
            extra = [f"env_file {e['path']} [{e['kind']}]" for e in item.get("env_file") or []]
            extra += [f"project_directory {e['path']} [{e['kind']}]" for e in item.get("project_directory") or []]
            lines.append(f"    {path} includes {paths}" + (f" ({'; '.join(extra)})" if extra else ""))
    env_files = clo.get("env_files") or []
    lines.append("  interpolation env files: "
                 + (", ".join(f"{e['path']} [{e['kind']}]" for e in env_files) or "(none: COMPOSE_DISABLE_ENV_FILE)"))
    sef = clo.get("service_env_files")
    lines.append("  services' env_file paths: " + (
        "(unknown: this compose has no `config --no-env-resolution`)" if sef is None
        else ", ".join(f"{e['path']} [{e['kind']}]" for e in sef) or "(none)"))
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
                         "  They differ from the target now (checks stay read-only, actions refused):")
            lines += [f"    - {d}" for d in found]
    lines.append("")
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
