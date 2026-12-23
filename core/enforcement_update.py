"""Update a compiler effective-date repository with new cache sources.

The compiler stays the only interpreter of effective dates. This module runs the
same compiler binary on a small subset cache. It then rewrites the history from
the earliest affected date group so that the result equals a full compiler build
of the same cache. Inputs that change an existing revision are refused before
the target repository changes.

Usage (from legalize-pipeline root):
    python -m core.enforcement_update --corpus laws --repo legalize-kr-enforcement.git \
        --cache "$LEGALIZE_CACHE_DIR" --compiler BIN --compiler-sha256 HEX \
        --compiler-attachments off --work-dir DIR [--compiler-manifest MANIFEST]

For ``--corpus admrules``, also give ``--originals STORE`` (the first published XML store). Add
``--restore-originals`` to fill the store, and ``--assemble-input NEW_DIR`` without the compiler
options to write a full rebuild input.

For a baseline built with ``--attachments-dir``, replace ``--compiler-attachments off`` with
``--compiler-attachments on --attachments-dir ATTACHMENTS``.
"""

import argparse
from collections import Counter, defaultdict
import contextlib
from dataclasses import dataclass, field
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

from .admrule_originals import OriginalStore, OriginalStoreError, original_candidate
from .atomic_io import atomic_write_bytes
from .attachments import key_dir as attachment_key_dir
from .compiler_handoff import CompilerHandoffError
from . import config
from .http import OC_VALUE, _hide_spans, _key_pattern
from .process_status import exit_status as _exit_status

MAIN = "refs/heads/main"
STATE_REF = "refs/legalize/enforcement-state"
PREVIOUS_PREFIX = "refs/legalize/enforcement-previous/"
STATE_SCHEMA = 1
# Administrative rule states also hold the observed status changes and need the original store.
STATE_SCHEMAS = {"laws": STATE_SCHEMA, "admrules": 2}
ZERO = "0" * 40
BINARIES = {"laws": "legalize-kr-compiler", "admrules": "admrule-kr-compiler"}
SNAPSHOT = re.compile(r"Record date snapshot (\d{4}-\d{2}-\d{2})\n\nEffective-Date: \1\Z")
EVENT = re.compile(r"^event_date: (.+)$", re.M)
REVISION = re.compile(r"^revision: (.+)$", re.M)
TRAILER = re.compile(r"\nEffective-Date: \d{4}-\d{2}-\d{2}\Z")
# Characters of Git standard error that an error message keeps from each end.
STDERR_EDGE = 300
# Bytes read past each kept end, so redaction sees a whole value that crosses the cut.
STDERR_MARGIN = 1 << 16
STDERR_GAP = " [...] "
# Seconds that ``FastImport`` waits for the exit status of a process that closed its response stream,
# and the limit of the reap wait after each kill of the process (#96, #109).
EXIT_GRACE = 5
# URL credentials, as in ``scheme://user:password@host``. Group 2 is the credentials. A scheme starts
# after any character that cannot be in a scheme; ``\b`` would also skip ``x_https://`` and would try
# a match at each ``.`` in a long run such as ``a.a.a.``, which takes time in the square of its length.
# A writer can still be in the middle of a URL at the end of the text. The part after ``://`` is then also hidden,
# but only when no character there ends the host part (#113).
USERINFO = re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)([^/\s@]+(?=@)|[^/\s@?#]+\Z)")


class EnforcementUpdateError(CompilerHandoffError):
    """The input is outside the supported incremental contract."""


class EnforcementMemoError(Exception):
    """The update is published, but a memo in the work folder was not saved."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _dump(value) -> bytes:
    """Serialize like serde_json::to_vec_pretty for compiler index files."""
    return json.dumps(value, ensure_ascii=False, indent=2).encode()


def _strict_json(raw: bytes):
    value = json.loads(raw)
    if _dump(value) != raw:
        raise EnforcementUpdateError("Compiler date-index bytes do not round-trip")
    return value


def _redact(text: str) -> str:
    """Hide the API key and ``OC=`` values with the rules of ``core.http``, and URL credentials.

    All matches are found in the original text and overlapping matches are joined, so one rule
    cannot break the text that another rule needs.
    """
    spans = [match.span(2) for rule in (USERINFO, OC_VALUE) for match in rule.finditer(text)]
    key = _key_pattern(config.LAW_API_KEY)
    if key is not None:
        spans += [match.span() for match in key.finditer(text)]
    # An empty ``OC=`` value has no secret, so the text keeps ``OC=`` as it is (#71).
    return _hide_spans(text, [span for span in spans if span[1] > span[0]])


def _edge_line(text: str, start: bool) -> str:
    """Hide the part of a line at a cut edge of a window.

    That part can hold the rest of a secret whose start or end is outside the window, so redaction
    cannot recognize it. A secret has no line break, so its other parts stay outside the window.
    """
    if start:
        at = text.find("\n")
        return text if at == 0 else "***" + (text[at:] if at > 0 else "")
    at = text.rfind("\n") + 1
    return text if at == len(text) else text[:at] + "***"


def _stderr_excerpt(source) -> str:
    """Return the start and the end of a standard error in ``source``, bytes or a file, with secrets hidden.

    The standard error comes from Git or from the compiler. Another process can still hold the file, and
    it shares the file offset. ``pread`` does not use that offset, so a write of that process at the same
    time does not change the bytes read (#113, #131). A write through another open of the file that is
    not in append mode can still change them.

    The text is redacted before it is cut. A long file is read only in a window at each end, and each
    window has a margin past the kept part, so the length of the result and the memory that this
    function adds stay bounded. When redaction or reading fails, the result is a fixed text without
    the standard error, so the caller keeps its error type and its cleanup.
    """
    try:
        if isinstance(source, bytes):
            size = len(source)

            def read(count: int, at: int) -> bytes:
                return source[at:at + count]
        else:
            fd = source.fileno()
            size = os.fstat(fd).st_size  # the file can still grow, so no read goes past this size

            def read(count: int, at: int) -> bytes:
                data = b""
                while len(data) < count:
                    part = os.pread(fd, count - len(data), at + len(data))
                    if not part:  # the file became shorter, and a secret that is cut cannot be recognized
                        raise EOFError
                    data += part
                return data
        window = 4 * STDERR_EDGE + STDERR_MARGIN  # one character has at most 4 bytes in UTF-8
        if size <= 2 * window:
            text = _redact(read(size, 0).decode(errors="replace"))
            if len(text) <= 2 * STDERR_EDGE + len(STDERR_GAP):
                return text
            head, tail = text[:STDERR_EDGE], text[-STDERR_EDGE:]
        else:
            head = _edge_line(_redact(read(window, 0).decode(errors="replace")), False)[:STDERR_EDGE]
            tail = _edge_line(_redact(read(window, size - window).decode(errors="replace")), True)[-STDERR_EDGE:]
        return head + STDERR_GAP + tail
    except Exception as exc:  # noqa: BLE001 - the message must not fail or show the raw text
        return f"(standard error withheld: {type(exc).__name__})"


class Git:
    """Run Git in one repository directory."""

    def __init__(self, git_dir: Path, env: dict | None = None):
        self.git_dir = Path(git_dir)
        self.env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", **(env or {})}
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR"):
            self.env.pop(name, None)

    def run(self, *args: str, input: bytes | None = None) -> bytes:
        """Run ``git args`` and return its standard output.

        A failure raises an error that names the command, its exit status and an excerpt of its
        standard error with secrets hidden. Other arguments are not in the message.
        """
        result = self._call(args, input)
        if result.returncode:
            raise self._failure(args[0], result)
        return result.stdout

    def _call(self, args: tuple[str, ...], input: bytes | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], input=input, capture_output=True, env=self.env, cwd=self.git_dir)

    @staticmethod
    def _failure(command: str, result: subprocess.CompletedProcess) -> "EnforcementUpdateError":
        return EnforcementUpdateError(f"Git command failed: git {command}{_exit_status(result.returncode)}: "
                                      + _stderr_excerpt(result.stderr))

    def text(self, *args: str) -> str:
        return self.run(*args).decode().strip()

    def ref(self, name: str) -> str | None:
        """Read the exact reference ``name``; a tag such as ``refs/tags/refs/heads/main`` never matches.

        Only exit code 2 of ``git show-ref --exists`` means that the reference is missing. Any other
        failure, such as a signal or a reference file that Git cannot read, raises the ``run`` error.
        ``show-ref --verify`` cannot tell the two cases apart. It exits with 128 for both, or with 1 for
        both when ``--quiet`` is given.
        """
        found = self._call(("show-ref", "--exists", name))
        if found.returncode == 2:
            return None
        if found.returncode:
            raise self._failure("show-ref", found)
        return self.text("show-ref", "--verify", "--hash", name)

    def objects(self, names: list[str]) -> list[tuple[str, bytes]]:
        """Read objects in one batch, in request order."""
        if not names:
            return []
        out = self.run("cat-file", "--batch", input=("\n".join(names) + "\n").encode())
        found, at = [], 0
        for _ in names:
            end = out.index(b"\n", at)
            header = out[at:end].split()
            if len(header) != 3:
                raise EnforcementUpdateError("Git object is missing")
            size = int(header[2])
            found.append((header[1].decode(), out[end + 1:end + 1 + size]))
            at = end + 2 + size
        return found

    def blob(self, name: str) -> bytes:
        kind, data = self.objects([name])[0]
        if kind != "blob":
            raise EnforcementUpdateError("Git object is not a blob")
        return data


@dataclass
class Commit:
    sha: str
    author: bytes
    committer: bytes
    message: bytes
    changes: list = field(default_factory=list)  # (status, path, blob or None)


def _parse_commit(sha: str, raw: bytes) -> Commit:
    header, _, message = raw.partition(b"\n\n")
    author = committer = None
    for line in header.split(b"\n"):
        key, _, value = line.partition(b" ")
        if key == b"author":
            author = value
        elif key == b"committer":
            committer = value
        elif key not in {b"tree", b"parent"}:
            raise EnforcementUpdateError("Compiler commit has an unsupported header")
    if author is None or committer is None:
        raise EnforcementUpdateError("Compiler commit has no author")
    return Commit(sha, author, committer, message)


def _commits(git: Git, shas: list[str]) -> list[Commit]:
    """Read commits with their raw tree changes against the first parent."""
    commits = [_parse_commit(sha, raw) for sha, (kind, raw) in zip(shas, git.objects(shas))]
    if not commits:
        return commits
    out = git.run("diff-tree", "--stdin", "-r", "-z", "--raw", "--no-renames", "--root",
                  input=("\n".join(shas) + "\n").encode())
    by_sha = {commit.sha: commit for commit in commits}
    fields = out.split(b"\0")
    current = None
    index = 0
    while index < len(fields):
        item = fields[index]
        if not item:
            index += 1
            continue
        if not item.startswith(b":"):
            current = by_sha[item.decode()]
            index += 1
            continue
        meta = item[1:].split()
        path = fields[index + 1].decode()
        index += 2
        status = meta[4].decode()
        if status not in {"A", "M", "D"} or (status != "D" and meta[1] != b"100644"):
            raise EnforcementUpdateError("Compiler commit has an unsupported tree change")
        current.changes.append((status, path, None if status == "D" else meta[3].decode()))
    return commits


def _event(occurrence: dict) -> str | None:
    return occurrence.get("enforcement_date") or occurrence.get("exposure_date")


@dataclass
class Index:
    """The compiler date index of one commit, keyed by occurrence."""

    files: dict = field(default_factory=dict)  # identity -> index path
    revisions: dict = field(default_factory=dict)  # (identity, revision, copy_id) -> revision summary
    sources: dict = field(default_factory=dict)  # source_path -> (identity, revision, copy_id)
    events: dict = field(default_factory=dict)  # occurrence key -> (event, promulgation)
    ranks: dict = field(default_factory=dict)  # occurrence key -> (enforcement rank, promulgation rank)
    undated: set = field(default_factory=set)  # occurrence keys
    paths: dict = field(default_factory=lambda: defaultdict(set))  # identity -> canonical paths
    bodies: dict = field(default_factory=dict)  # (path, blob) -> commit
    ties: dict = field(default_factory=dict)  # occurrence key -> (raw promulgation date, name)

    def add(self, identity: str, revision: dict) -> None:
        key = (identity, revision["revision"], revision["copy_id"])
        if key in self.revisions:
            raise EnforcementUpdateError("Compiler date index repeats one revision copy")
        self.revisions[key] = revision
        self.paths[identity].add(revision["canonical_path"])
        body = revision.get("body") or {}
        if body.get("kind") == "git":
            self.bodies[(body["path"], body["blob_sha"])] = body["commit_sha"]
        paths = [occurrence["source_path"] for occurrence in revision["occurrences"]]
        if len(set(paths)) != len(paths):
            raise EnforcementUpdateError("Compiler date index repeats one source in a revision copy")
        for occurrence in revision["occurrences"]:
            source = occurrence["source_path"]
            if source in self.sources and self.sources[source] != key:
                raise EnforcementUpdateError("Compiler date index repeats one source")
            self.sources[source] = key
            okey = (identity, revision["revision"], source)
            self.events[okey] = (_event(occurrence), occurrence.get("promulgation_date"))
            ranks = (occurrence.get("enforcement_rank"), occurrence.get("promulgation_rank"))
            if any(rank is not None and type(rank) is not int for rank in ranks):
                raise EnforcementUpdateError("Compiler date rank is not an integer")
            self.ranks[okey] = ranks
            self.ties[okey] = (occurrence.get("raw_promulgation_date"), revision.get("name"))
            if occurrence.get("status") == "undated" or _event(occurrence) is None:
                self.undated.add(okey)


def _unique_fields(pairs: list) -> dict:
    """Refuse a JSON object that repeats a field; ``json.loads`` keeps the last value silently."""
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Compiler date index repeats a field")
    return value


def _index_prefix(corpus: str) -> str:
    return f".legalize/date-index/{corpus}/"


def read_index(git: Git, commit: str, corpus: str) -> Index:
    index = Index()
    listing = git.run("ls-tree", "-r", "-z", commit, "--", _index_prefix(corpus)).split(b"\0")
    entries = []
    for item in listing:
        if item:
            meta, path = item.split(b"\t", 1)
            entries.append((path.decode(), meta.split()[2].decode()))
    for start in range(0, len(entries), 512):
        chunk = entries[start:start + 512]
        for (path, _), (_, raw) in zip(chunk, git.objects([blob for _, blob in chunk])):
            try:
                value = json.loads(raw, object_pairs_hook=_unique_fields)
            except ValueError as exc:
                raise EnforcementUpdateError("Compiler date index is not valid JSON with unique fields") from exc
            if value.get("basis") != "enforcement" or value.get("dataset") != corpus:
                raise EnforcementUpdateError("Compiler date index has another basis or dataset")
            index.files[value["identity"]] = path
            for revision in value["revisions"]:
                index.add(value["identity"], revision)
    return index


def _rank_orders(index: Index) -> tuple[list, list]:
    orders = []
    for position in (0, 1):
        ranked = sorted((rank[position], key) for key, rank in index.ranks.items() if rank[position] is not None)
        if [rank for rank, _ in ranked] != list(range(len(ranked))):
            raise EnforcementUpdateError("Compiler date ranks are not one dense order")
        orders.append([key for _, key in ranked])
    return orders[0], orders[1]


# ----------------------------------------------------------------------------
# Cache sources


# Cache input boundary. The pipeline never decides whether the compiler accepts a cache entry.
# It lists the entries that the compiler lists, keeps a fingerprint of each entry for change
# detection, and passes every new or changed entry unchanged to a compiler run. Only the compiler
# exit code decides. The README section "캐시 입력 경계" has the table of decision points.


def check_input_domain(corpus: str, cache: Path) -> None:
    """Refuse a cache outside the supported input domain, before any change.

    The domain: the caller passes the real path of the cache (``update`` resolves it). Each
    folder that the compiler reads is a real folder: ``detail`` and an optional ``history`` for
    laws, the cache root and an optional ``retired`` for admrules. Each entry in these folders is
    a regular file or a folder with a UTF-8 name. Each entry with a source extension (``.xml``,
    or ``.json`` in ``history``) is a regular file. Links and special files are outside the
    domain. The check reads one ``lstat`` listing of these folders.
    """
    if corpus == "laws":
        folders = ((cache / "detail", True, ".xml"), (cache / "history", False, ".json"))
    else:
        folders = ((cache, True, ".xml"), (cache / "retired", False, ".xml"))
    for folder, required, extension in folders:
        relative = os.path.relpath(folder, cache)
        prefix = "" if relative == "." else relative + "/"
        try:
            mode = os.lstat(folder).st_mode
        except FileNotFoundError:
            if required:
                raise EnforcementUpdateError(f"Unsupported cache input: {relative} is missing") from None
            continue
        except OSError as exc:
            raise EnforcementUpdateError(f"Unsupported cache input: cannot read {relative}") from exc
        if not stat.S_ISDIR(mode):
            raise EnforcementUpdateError(f"Unsupported cache input: {relative} is not a real folder")
        try:
            names = os.listdir(os.fsencode(folder))
        except OSError as exc:
            raise EnforcementUpdateError(f"Unsupported cache input: cannot list {relative}") from exc
        for raw in names:
            try:
                name = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise EnforcementUpdateError(f"Unsupported cache input: a name in {relative} is not UTF-8") from None
            try:
                mode = os.lstat(os.path.join(os.fsencode(folder), raw)).st_mode
            except OSError as exc:
                raise EnforcementUpdateError(f"Unsupported cache input: cannot read {prefix}{name}") from exc
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise EnforcementUpdateError(f"Unsupported cache input: {prefix}{name} is a link or special file")
            if Path(name).suffix == extension and not stat.S_ISREG(mode):
                raise EnforcementUpdateError(f"Unsupported cache input: {prefix}{name} is not a regular file")


def _fingerprint(path: Path) -> str:
    """Return the SHA-256 of a source file, or a ``kind:unreadable`` marker.

    ``check_input_domain`` admits only regular source files. A file that cannot be read gets the
    marker. The marker only detects a change; the compiler run decides.
    """
    try:
        return _file_sha256(path)
    except OSError:
        return "kind:unreadable"


def _compiler_names(directory: Path, extension: str) -> list[str]:
    """List every entry whose Rust ``Path::extension`` equals ``extension``, of any file type.

    ``check_input_domain`` admits only UTF-8 names, and code point order of UTF-8 text is its
    byte order, so this order equals the compiler ``PathBuf`` order.
    """
    return sorted(name for name in os.listdir(directory) if Path(name).suffix == "." + extension)


def _history_files(cache: Path) -> dict:
    """Map each law history entry that the compiler lists to its fingerprint.

    The compiler reads history only when ``history`` is a folder (``Path::is_dir``).
    """
    directory = cache / "history"
    if not directory.is_dir():
        return {}
    return {name: _fingerprint(directory / name) for name in _compiler_names(directory, "json")}


def _laws_history(cache: Path) -> dict:
    """Read the amendments of a history cache that the compiler accepted (``_check_history``).

    serde reads a ``HistoryEntry`` from an object or from an array in field order, and the
    amendment has a default. Both forms give the same values here.
    """
    directory = cache / "history"
    amendments = {}
    if not directory.is_dir():
        return amendments
    for name in _compiler_names(directory, "json"):
        try:
            # serde does not check the text or the number size of fields that it ignores.
            raw = (directory / name).read_bytes().decode("utf-8", "surrogateescape")
            entries = json.loads(raw, parse_int=str)
            for entry in entries:
                if isinstance(entry, dict):
                    mst, amendment = entry["법령일련번호"], entry.get("제개정구분명", "")
                else:
                    mst, amendment = entry[0], entry[1] if len(entry) > 1 else ""
                amendments[mst] = amendment
        except RecursionError as exc:
            # Policy refusal: the Python JSON reader has a nesting limit and serde has none for
            # ignored values. The fetchers do not write such files.
            raise EnforcementUpdateError("Law history nesting exceeds the reader limit") from exc
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            raise EnforcementUpdateError("Cannot read law history cache") from exc
    return amendments


def _anchor(options, base: "Index") -> dict:
    """Return one published source that keeps a compiler run from having no valid entry.

    ``_update_in`` checks every published source against its ``copy_id`` before any compiler
    run. The compiler parsed this file in the baseline build, so the run succeeds unless another
    input fails. Thus the exit code alone decides. The diagnostic text only goes into the message.
    A published source parses alone too, so a same-name copy of the anchor is not needed.
    """
    for name in sorted(base.sources):
        return {name: options.sources[name]}
    raise EnforcementUpdateError("No published source can anchor a compiler run")


def _check_history(options, base: "Index", root: Path) -> None:
    """Let the compiler parse the law history cache, and refuse what the compiler refuses.

    The run uses one anchor source and the real history folder. The compiler reads all history
    files before any detail file, so the exit code is the decision.
    """
    try:
        compile_subset(options, _anchor(options, base), root)
    except EnforcementUpdateError as exc:
        raise EnforcementUpdateError(f"The compiler refuses the law history cache: {exc}") from exc


def _check_published(options, base: "Index", history: set, attached: set, changed: set, root: Path) -> None:
    """Refuse a cache change only when the compiler output of a published revision changes.

    ``history`` holds the law identities with a changed history label (MSTs in ``changed``), and
    ``attached`` the identities whose attachment files changed (``AttachmentIndex``). One compiler
    run rebuilds all of them from their published sources, with the same-name copies. Each revision
    summary of these identities, without path and ranks, must equal the baseline. The body SHA-256
    stays in the comparison, so an attachment state that changes a published body is refused. A
    label that the XML also holds, or a new ``fetched_at`` of a failed fetch, does not change it.
    """
    identities = history | attached
    sources = {name: options.sources[name] for name, key in base.sources.items() if key[0] in identities}
    # Only published sources go in: a new same-name copy would add a revision that the baseline
    # does not have. Published copies of other identities keep the shadowing of the baseline.
    copies = _with_copies(options, base, sources, set())
    build = compile_subset(options, {name: path for name, path in copies.items() if name in base.sources}, root)
    expected = {key: value for key, value in base.revisions.items() if key[0] in identities}
    found = {key: value for key, value in build.index.revisions.items() if key[0] in identities}
    for key in sorted(set(found) | set(expected)):
        if key in found and key in expected and _normalized(found[key], False) == _normalized(expected[key], False):
            continue
        if key[0] in history:
            raise EnforcementUpdateError(f"Law history changed for a published revision: {sorted(changed)[0]}")
        raise EnforcementUpdateError(f"An attachment change alters the published revision {key[1]} of {key[0]}")


# ----------------------------------------------------------------------------
# Attachments


ATTACHMENT_FILES = ("meta.json", "convert.json", "converted.md")
_FRONTMATTER_END = b"\n---\n"
_ITEM = "- 별표번호: "
_KEY = re.compile(r"""  원문키: (['"]?)(\d{1,20})\1""")
_STATUS = re.compile(r"""  (원문상태|변환상태): (['"]?)(\S+?)\2""")
TRANSIENT = {"미수집", "미변환"}


def attachment_items(text: bytes) -> list[tuple[str, str | None, str | None]]:
    """Return (source status, key, conversion status) of each attachment item in a compiler body.

    The compiler writes one ``첨부파일`` item per attachment. An item starts with ``- 별표번호:`` and
    each field is one line with two leading spaces (laws ``serde_yaml``, admrules
    ``render_attachments_yaml``). An attachment-rendering build gives every item one ``원문상태``,
    and every item with another status than ``링크오류`` a ``원문키``. A body that breaks this rule
    cannot show its keys, so the update refuses it. A body of an attachment-free build breaks it too.
    """
    end = text.find(_FRONTMATTER_END, 3)
    if not text.startswith(b"---\n") or end < 0:
        raise EnforcementUpdateError("A published body has no frontmatter")
    items = []
    for line in text[4:end].decode("utf-8", "surrogateescape").split("\n"):
        if line.startswith(_ITEM):
            items.append({})
        elif items and (match := _KEY.fullmatch(line) or _STATUS.fullmatch(line)):
            name, value = ("key", match.group(2)) if match.re is _KEY else (match.group(1), match.group(3))
            if name in items[-1]:
                raise EnforcementUpdateError("A published body repeats an attachment field")
            items[-1][name] = value
    for item in items:
        status = item.get("원문상태")
        if status is None or (status != "링크오류") != ("key" in item):
            raise EnforcementUpdateError("A published body has no attachment state for each item; "
                                         "the baseline was not built with attachments")
    return [(item["원문상태"], item.get("key"), item.get("변환상태")) for item in items]


def _bodies(git: Git, revisions: dict):
    """Yield (revision key, body bytes) for date-index revision summaries, in small Git batches."""
    pending = []
    for key, revision in revisions.items():
        body = revision.get("body") or {}
        if body.get("kind") == "inline" and isinstance(body.get("text"), str):
            yield key, body["text"].encode()
        elif body.get("kind") == "git" and isinstance(body.get("blob_sha"), str):
            pending.append((key, body["blob_sha"]))
        else:
            raise EnforcementUpdateError("A date-index revision has no readable body")
    for start in range(0, len(pending), 128):
        chunk = pending[start:start + 128]
        for (key, _), (kind, data) in zip(chunk, git.objects([blob for _, blob in chunk])):
            if kind != "blob":
                raise EnforcementUpdateError("A date-index body is not a blob")
            yield key, data


def _attachment_keys(git: Git, revisions: dict) -> dict:
    """Map each identity with at least one attachment key to its sorted keys."""
    found = defaultdict(set)
    for key, text in _bodies(git, revisions):
        found[key[0]].update(item[1] for item in attachment_items(text) if item[1] is not None)
    return {identity: sorted(keys) for identity, keys in found.items() if keys}


class AttachmentIndex:
    """Work-folder memo: the attachment keys of each published identity and its verified signature.

    The keys come from the published bodies (compiler output) of ``head``. The memo is not an
    authority: when it is missing, unreadable or for another ``main``, the update reads every body
    again and checks every identity with the compiler. A signature is the stat data (size,
    modification time, change time, inode) of the three files that the compiler reads for each key.
    Any write sets a new change time, so a byte change gives a new signature.
    """

    def __init__(self, path: Path, corpus: str):
        self.path = path
        self.corpus = corpus
        self.head = None
        self.keys = {}
        self.verified = {}
        try:
            value = json.loads(path.read_bytes())
            if value.get("schema") == 1 and value.get("corpus") == corpus:
                self.head, self.keys, self.verified = value["head"], value["keys"], value["verified"]
        except (OSError, ValueError, KeyError, AttributeError):
            pass

    def load(self, git: Git, head: str, base: "Index") -> None:
        if self.head != head or not isinstance(self.keys, dict) or not isinstance(self.verified, dict):
            self.head, self.keys, self.verified = head, _attachment_keys(git, base.revisions), {}

    @staticmethod
    def signature(root: Path, keys: list) -> str:
        digest = hashlib.sha256()
        for key in keys:
            directory = attachment_key_dir(root, key)
            for name in ATTACHMENT_FILES:
                try:
                    info = os.stat(directory / name)
                    fields = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]
                except FileNotFoundError:
                    fields = ["missing"]
                except OSError as exc:
                    fields = ["error", exc.errno]
                digest.update(json.dumps([key, name, fields]).encode() + b"\n")
        return digest.hexdigest()

    def changed(self, root: Path) -> dict:
        """Return the current signature of each identity that differs from its verified one."""
        current = {identity: self.signature(root, keys) for identity, keys in self.keys.items()}
        return {identity: value for identity, value in current.items() if self.verified.get(identity) != value}

    def save(self) -> None:
        data = {"schema": 1, "corpus": self.corpus, "head": self.head, "keys": self.keys, "verified": self.verified}
        atomic_write_bytes(self.path, json.dumps(data, ensure_ascii=False, sort_keys=True).encode())


def _check_new_attachments(plan: "Plan") -> None:
    """Refuse a new revision with an attachment that is not collected or not converted yet.

    Policy refusal: the state is temporary. Once the cache holds the attachment, the published body
    differs from a full build, and each later update refuses (``_check_published``).
    """
    index = plan.build.index
    revisions = {key: index.revisions[key] for key in {index.sources[okey[2]] for okey in plan.new}}
    for key, text in _bodies(plan.build.git, revisions):
        for status, attachment, conversion in attachment_items(text):
            if status in TRANSIENT or conversion in TRANSIENT:
                raise EnforcementUpdateError(
                    f"A new revision {key[1]} has an attachment that is not collected or converted: {attachment}")


def list_sources(corpus: str, cache: Path) -> dict:
    """Map compiler source paths to cache entries, as the compiler lists them.

    ``check_input_domain`` already refused links, special files and folders with a source name,
    and an admrules ``retired`` entry that is not a real folder.
    """
    found = {}
    if corpus == "laws":
        detail = cache / "detail"
        if not detail.is_dir():
            raise EnforcementUpdateError("Law detail cache is missing")
        for name in _compiler_names(detail, "xml"):
            found["detail/" + name] = detail / name
    else:
        for name in _compiler_names(cache, "xml"):
            found[name] = cache / name
        retired = cache / "retired"
        if retired.is_dir():
            for name in _compiler_names(retired, "xml"):
                found["retired/" + name] = retired / name
    return found


class SourceDigests:
    """Non-authoritative digest memo keyed by size, modification time, change time and inode.

    A file whose four stat fields all equal the memo keeps its recorded SHA-256. Any other file
    is hashed again. Tools can restore the modification time, but writing a file always sets a
    new change time, so a restored modification time does not hide a byte change.
    """

    def __init__(self, path: Path):
        self.path = path
        try:
            self.memo = json.loads(path.read_bytes())
        except (OSError, ValueError):
            self.memo = {}
        self.fresh = {}
        self.hashed = 0

    def digest(self, source: str, path: Path) -> str:
        try:
            info = os.stat(path)
        except OSError:
            info = None
        if info is None:
            value = _fingerprint(path)
            self.fresh[source] = [None, None, None, None, value]
            return value
        known = self.memo.get(source)
        fields = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]
        if known and known[:4] == fields:
            value = known[4]
        else:
            value = _fingerprint(path)
            self.hashed += 1
        self.fresh[source] = [*fields, value]
        return value

    def save(self, *, partial: bool = False) -> None:
        """Save the visited sources. A partial save keeps the memo of the sources that are not visited yet."""
        memo = {**self.memo, **self.fresh} if partial else self.fresh
        atomic_write_bytes(self.path, json.dumps(memo, ensure_ascii=False, sort_keys=True).encode())


# ----------------------------------------------------------------------------
# Subset builds


@dataclass
class Build:
    git: Git
    head: str
    index: Index
    snapshots: dict  # date -> Commit
    revision_commits: dict  # occurrence key -> Commit


def _replay_commits(git: Git, head: str, stop) -> tuple[str | None, list[Commit]]:
    """Return the newest commit for which ``stop`` is true and the commits after it."""
    out = git.run("log", "--first-parent", "--format=%H%x1f%B%x1e", head)
    shas = []
    parent = None
    for record in out.split(b"\x1e"):
        record = record.lstrip(b"\n")
        if not record:
            continue
        sha, _, message = record.partition(b"\x1f")
        message = message[:-1] if message.endswith(b"\n") else message
        if stop(message.decode()):
            parent = sha.decode()
            break
        shas.append(sha.decode())
    shas.reverse()
    return parent, _commits(git, shas)


def _classify(commits: list, order: list, events: dict) -> tuple[dict, dict]:
    """Assign revision commits to occurrence keys in rank order."""
    position = 0
    snapshots, revisions = {}, {}
    for commit in commits:
        text = commit.message.decode()
        snapshot = SNAPSHOT.fullmatch(text)
        if snapshot:
            snapshots[snapshot.group(1)] = commit
            continue
        if not TRAILER.search(text) or position >= len(order):
            raise EnforcementUpdateError("Compiler history has an unexpected commit")
        key = order[position]
        position += 1
        event = EVENT.search(text)
        revision = REVISION.search(text)
        if not event or not revision or event.group(1) != events[key][0] or revision.group(1) != key[1]:
            raise EnforcementUpdateError("Compiler history order differs from the date index")
        revisions[key] = commit
    if position != len(order):
        raise EnforcementUpdateError("Compiler history misses date-index events")
    return snapshots, revisions


def _subset_cache(corpus: str, cache: Path, sources: dict, root: Path) -> Path:
    subset = root / "cache"
    (subset / ("detail" if corpus == "laws" else "")).mkdir(parents=True, exist_ok=True)
    if corpus == "laws" and (cache / "history").is_dir():
        os.symlink(os.path.abspath(cache / "history"), subset / "history")
    for source, path in sources.items():
        target = subset / source
        target.parent.mkdir(parents=True, exist_ok=True)
        # A link to the cache entry itself keeps its file type, so the compiler sees the same entry.
        os.symlink(os.path.abspath(path), target)
    return subset


def compile_subset(options, sources: dict, root: Path) -> Build:
    """Run the compiler on a subset cache. Any nonzero exit code refuses the update.

    The refusal names the exit status and an excerpt of the compiler standard error with secrets
    hidden. A refusal removes the run folder with ``compiler.stderr``, so the message keeps the cause.
    """
    subset = _subset_cache(options.corpus, options.cache, sources, root)
    output, manifest = root / "out.git", root / "manifest.json"
    command = [str(options.compiler), str(subset), "-o", str(output), "--manifest", str(manifest),
               "--commit-date-basis", "enforcement"]
    if options.llm_ledger is not None:
        command += ["--llm-ledger", str(options.llm_ledger)]
    if options.attachments_dir is not None:
        command += ["--attachments-dir", str(options.attachments_dir)]
    result = subprocess.run(command, capture_output=True)
    (root / "compiler.stderr").write_bytes(result.stderr)
    if result.returncode:
        raise EnforcementUpdateError(f"Compiler subset build failed{_exit_status(result.returncode)}: "
                                     + _stderr_excerpt(result.stderr))
    git = Git(output)
    head = git.ref(MAIN)
    if head is None:
        raise EnforcementUpdateError("Compiler subset build has no main branch")
    index = read_index(git, head, options.corpus)
    order, _ = _rank_orders(index)
    _, commits = _replay_commits(git, head, lambda message: not TRAILER.search(message))
    snapshots, revisions = _classify(commits, order, index.events)
    return Build(git, head, index, snapshots, revisions)


# ----------------------------------------------------------------------------
# Planning


def _directory(corpus: str, path: str) -> str:
    return path.rsplit("/", 1 if corpus == "laws" else 2)[0]


def _is_int(value, expected: int) -> bool:
    """Return True for the JSON integer ``expected``. JSON ``true`` is a Python ``bool`` and equals 1."""
    return type(value) is int and value == expected


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _without_commits(revision: dict) -> dict:
    """Return the revision summary without the body commit SHA; ranks and paths stay."""
    value = json.loads(json.dumps(revision))
    (value.get("body") or {}).pop("commit_sha", None)
    return value


def _normalized(revision: dict, strict: bool) -> dict:
    """Return the revision summary without ranks and commit SHAs.

    The body kind and inline text stay in the result. Thus the comparison of existing revisions
    also refuses a new source that turns an existing inline body into a Git body.
    """
    value = json.loads(json.dumps(revision))
    body = value.get("body") or {}
    body.pop("commit_sha", None)
    if not strict:
        value.pop("canonical_path", None)
        body.pop("path", None)
    for occurrence in value["occurrences"]:
        occurrence.pop("enforcement_rank", None)
        occurrence.pop("promulgation_rank", None)
    return value


def _merge(order: list, events: dict, position: int, subset_order: list, subset_events: dict, new: set) -> list:
    """Insert new occurrences into the baseline order with the subset in-group order.

    This is a policy refusal: when the subset build orders the existing occurrences of one date
    group differently from the baseline, the full build also moves an existing revision, so the
    update refuses. A new source without a promulgation date can do this.
    """
    groups = defaultdict(list)
    for key in order:
        groups[events[key][position]].append(key)
    dates = {subset_events[key][position] for key in new if subset_events[key][position] is not None}
    for date in dates:
        members = [key for key in subset_order if subset_events[key][position] == date]
        old = [key for key in members if key not in new]
        if old != groups[date] or set(members) - set(old) != {key for key in new if subset_events[key][position] == date}:
            raise EnforcementUpdateError("Subset order differs from the baseline date group")
        groups[date] = members
    return [key for date in sorted(groups) for key in groups[date]]


@dataclass
class Plan:
    new: set
    identities: set
    build: Build
    enforcement: list
    promulgation: list
    start: str
    paths: set  # paths that only commits from the subset build may change
    members: set  # identities of the subset build
    strict: set  # existing revision keys compared with their paths


def _with_copies(options, base: Index, sources: dict, copied: set) -> dict:
    """Add the same-name active and retired copies, so the compiler sees the same shadowing.

    The identity of each added published copy goes into ``copied``. Every subset round calls this
    function, and the next round adds ``copied`` to its identities. Thus a copy that a later round
    pulls in through a date or directory neighbor also joins the subset with its own neighbors.
    """
    if options.corpus != "admrules":
        return sources
    result = dict(sources)
    for name in sources:
        other = name.removeprefix("retired/") if name.startswith("retired/") else "retired/" + name
        if other in options.sources and other not in sources:
            result[other] = options.sources[other]
            if other in base.sources:
                copied.add(base.sources[other][0])
    return result


def plan_update(options, base: Index, new_sources: dict, work: Path) -> Plan | None:
    """Select the subset, compile it, and check which keys are new.

    ``_check_existing`` then checks that the existing data of the members stays the same.
    """
    corpus = options.corpus
    by_directory, by_date = defaultdict(set), defaultdict(set)
    for identity, paths in base.paths.items():
        for path in paths:
            by_directory[_directory(corpus, path)].add(identity)
    for key, (event, promulgation) in base.events.items():
        for kind, date in (("e", event), ("p", promulgation)):
            if date is not None:
                by_date[(kind, date)].add(key[0])
    # The laws compiler sorts by the raw promulgation date and the name, then parses the
    # promulgation number, and panics when that number is not numeric. Identities with the same
    # raw date and name join the subset, so the subset build meets the same comparison.
    by_tie = defaultdict(set)
    for key, tie in base.ties.items():
        by_tie[tie].add(key[0])
    # Git cannot hold a file and a folder at one path. A new path that has a published file as an
    # ancestor, or that is an ancestor of a published file, makes the compiler fail. Identities
    # on both sides of such a pair join the subset, so the subset build meets the same conflict.
    by_path, by_ancestor = defaultdict(set), defaultdict(set)
    for identity, paths in base.paths.items():
        for path in paths:
            by_path[path].add(identity)
            parts = path.split("/")
            for end in range(1, len(parts)):
                by_ancestor["/".join(parts[:end])].add(identity)
    by_identity = defaultdict(dict)
    for source, key in base.sources.items():
        by_identity[key[0]][source] = options.sources[source]

    def touched(identity: str) -> set:
        return build.index.paths[identity] | base.paths.get(identity, set())

    # Every identity with an undated copy is a member, so the subset build lists all undated
    # copies and _check_existing sees all their preservation commits.
    undated = {key[0] for key in base.undated}
    copied = set()
    first = _with_copies(options, base, new_sources, copied)
    build = compile_subset(options, {**_anchor(options, base), **first}, work / "subset-0")
    members = set()
    # The members are computed here only. A round that does not converge either adds a member
    # identity, or compiles the same input again and converges in the next round. Thus the
    # identity count bounds the rounds.
    for round_number in range(1, len(base.paths) + len(new_sources) + 3):
        new = {key for key in build.index.events if key[2] in new_sources}
        if not new:
            return None
        identities = {key[0] for key in new} | copied
        paths = {path for identity in identities for path in touched(identity)}
        dates = {(kind, build.index.events[key][position]) for key in new
                 for position, kind in ((0, "e"), (1, "p")) if build.index.events[key][position] is not None}
        # Identities that write or delete a path of a rebuilt identity replay from the subset too,
        # so every commit on that path comes from one compiler run. They are core members.
        rebuilt = set(identities)
        while True:
            grown = rebuilt | {identity for member in rebuilt for path in touched(member)
                               for identity in by_path[path]}
            if grown == rebuilt:
                break
            rebuilt = grown
        # The subset writes the commits of rebuilt identities in its own order: what a commit
        # deletes or adds depends on the commits before it on the same paths. The compiler sorts
        # a date group with another key when one member has no promulgation date, so a group that
        # the subset holds in part can have another order. Each enforcement date group with two or
        # more existing keys of rebuilt identities joins whole. A group with one such key holds no
        # other commit on its paths (all of them are rebuilt), and new keys bring their groups.
        shared = Counter(event for key, (event, _) in base.events.items() if key[0] in rebuilt and event is not None)
        dates |= {("e", event) for event, count in shared.items() if count > 1}
        core = set(rebuilt)
        core |= {identity for path in paths for identity in by_ancestor[path]}
        core |= {identity for path in paths for end in range(1, path.count("/") + 1)
                 for identity in by_path[path.rsplit("/", end)[0]]}
        core |= {identity for date in dates for identity in by_date[date]}
        core |= {identity for key in new for identity in by_tie[build.index.ties[key]]}
        # Every core member brings each directory of its paths, so the compiler assigns the same
        # qualified paths there and the same in-group order (the order uses the path when the
        # serials are equal). A directory neighbor does not bring its other directories.
        wanted = core | undated | {identity for member in core for path in touched(member)
                                   for identity in by_directory[_directory(corpus, path)]}
        if wanted <= members:
            break
        members |= wanted
        sources = dict(new_sources)
        for identity in members:
            sources.update(by_identity[identity])
        sources = _with_copies(options, base, sources, copied)
        build = compile_subset(options, sources, work / f"subset-{round_number}")
    else:
        raise EnforcementUpdateError("Subset build range does not converge")

    rebuilt_paths = {path for identity in rebuilt for path in touched(identity)}
    # The subset holds these directories whole. A revision in another directory belongs to a
    # member that is not core: a directory neighbor, a member from an earlier round, or an
    # identity with an undated copy. Its path can differ in the subset because a claimant of that
    # path is missing. Such a revision is compared without its path, and it is safe: it is not in a
    # date group of a new revision (date and tie neighbors are core members), and its identity
    # is not rebuilt, so ``replay`` moves its baseline commit and baseline date-index file.
    whole = {_directory(corpus, path) for member in core for path in touched(member)}

    subset = build.index
    strict = set()
    for key in subset.events:
        if key[2] not in new_sources and key[2] not in base.sources:
            raise EnforcementUpdateError("Subset build has an unknown source")
    for key, revision in subset.revisions.items():
        if key[0] not in members:
            raise EnforcementUpdateError("Subset build has an unexpected identity")
        sources = {occurrence["source_path"] for occurrence in revision["occurrences"]}
        if sources & set(new_sources):
            if sources - set(new_sources) or key in base.revisions:
                raise EnforcementUpdateError("A new source changes an existing revision")
            continue
        if key not in base.revisions:
            raise EnforcementUpdateError("An existing source changes its revision copy")
        if _directory(corpus, base.revisions[key]["canonical_path"]) in whole:
            strict.add(key)
        elif key[0] in rebuilt:
            # Not reached: a rebuilt identity is a core member, so all its directories are whole.
            # The check keeps a subset path out of the published history.
            raise EnforcementUpdateError("A rebuilt identity has a revision outside the subset directories")
    for key in base.revisions:
        if key[0] in members and key not in subset.revisions:
            raise EnforcementUpdateError("A new source removes an existing revision")
    if any(key in subset.undated for key in new):
        raise EnforcementUpdateError("A new source has no event date")

    base_e, base_p = _rank_orders(base)
    sub_e, sub_p = _rank_orders(subset)
    events = {**base.events, **{key: subset.events[key] for key in new}}
    enforcement = _merge(base_e, base.events, 0, sub_e, subset.events, new)
    promulgation = _merge(base_p, base.events, 1, sub_p, subset.events, new)
    # ``replay`` writes the subset commits of rebuilt identities in the published order. Their
    # content follows the subset order, so the two orders must agree (the date groups above make
    # this hold; the check keeps a difference out of the published history).
    keys = {key for key in sub_e if key[0] in rebuilt}
    if [key for key in sub_e if key in keys] != [key for key in enforcement if key in keys]:
        raise EnforcementUpdateError("Subset order of rebuilt identities differs from the published order")
    # Undated copies have no rank, so they never enter ``changed``. The first event check below
    # protects their preservation commit.
    changed = set(new)
    for order, position in ((enforcement, 0), (promulgation, 1)):
        for rank, key in enumerate(order):
            if key not in new and base.ranks[key][position] != rank:
                changed.add(key)
    start = min(events[key][0] for key in changed)
    first = min((event for event, _ in base.events.values() if event), default=None)
    if base.undated and (first is None or start < first):
        raise EnforcementUpdateError("A new source moves the first event date of undated copies")
    return Plan(new, rebuilt, build, enforcement, promulgation, start, rebuilt_paths, members, strict)


PRESERVE_COPY = "Preserve undated source copy"
SINGLE_COPY_POLICY = ("An undated revision has more than one source copy; the preservation order check "
                      "supports only undated revisions with a single source copy")


def _preservation(git: Git, index: Index, head: str) -> list:
    """Return the undated preservation commits, in history order.

    The compiler writes one preservation commit per undated source, empty commits included,
    before the first dated revision. The walk goes from the body commit of the earliest dated
    revision to the root, so it does not read the whole history. Without a dated body, the walk
    starts at ``head``. Each item holds the tree changes (status, path, blob); the mode is always
    100644 (_commits). The commit dates come from the earliest dated source of the build, which the
    subset may not hold; the first event check in ``plan_update`` protects them.
    """
    dated = [(index.ranks[okey][0], index.revisions[index.sources[okey[2]]]["body"]["commit_sha"])
             for okey in index.events if okey not in index.undated and index.ranks[okey][0] is not None
             and (index.revisions[index.sources[okey[2]]].get("body") or {}).get("kind") == "git"]
    tip = min(dated)[1] if dated else head
    # Commit dates are not monotonic here (the initial commit has the build date), so the walk
    # needs the topological order.
    listing = git.run("log", "--first-parent", "--topo-order", "--reverse", "--format=%H%x1f%s", tip)
    shas = [sha for sha, _, subject in (line.partition("\x1f") for line in listing.decode().splitlines())
            if subject == PRESERVE_COPY]
    return [tuple(commit.changes) for commit in _commits(git, shas)]


def _record(raw: bytes, drop: set, strict: set, snapshot: bool) -> str:
    """Return the comparable text of one identity date-index file.

    All fields and the order of every array stay, except:

    - the revisions in ``drop`` (new keys);
    - ranks and body commit SHAs: they are global or point to subset commits, and ``replay``
      writes them again (the subset holds only part of the corpus). ``_merge`` compares the order
      in the date groups of new keys, and ``_check_existing`` compares the commits;
    - the paths of revisions outside ``strict``: a claimant outside the subset decides them, and
      their directory has no new source, so the full build keeps the baseline path;
    - ``snapshot_date`` when ``snapshot`` is false: a new revision of the identity moves it.
    """
    value = _strict_json(raw)
    identity = value["identity"]
    revisions = []
    for revision in value["revisions"]:
        key = (identity, revision["revision"], revision["copy_id"])
        if key not in drop:
            revisions.append(_normalized(revision, key in strict))
    value["revisions"] = revisions
    if not snapshot:
        value.pop("snapshot_date", None)
    return _canonical(value)


def _commit_view(plan: Plan, okey: tuple, commit: "Commit") -> tuple:
    """Return the parts of an existing revision commit that path claims do not decide.

    ``replay`` compares each existing commit after the start date. For a reused identity it moves
    the baseline commit, so the message, author, committer and the written blobs count; the status,
    the order and the deletions depend on path claims and on the commits before it, which can
    differ in the subset (an inline repeal of a shared qualified path, a claimant outside the
    subset). For a rebuilt identity the subset commit is published, and the written paths count
    too: its directories are whole. Its deletions follow the subset order, which ``plan_update``
    checks against the published order.
    """
    if okey[0] in plan.identities:
        written = sorted((path, blob) for status, path, blob in commit.changes if status != "D")
    else:
        written = sorted(blob for status, _, blob in commit.changes if status != "D")
    return commit.message, commit.author, commit.committer, written


def _check_single_copy(plan: Plan) -> None:
    """Refuse an undated revision copy with more than one source (policy refusal).

    The date index points the body of such a copy to its first preservation commit only. This is a
    lead decision that limits the scope, also when the full build keeps the history. The
    preservation check in ``_check_existing`` alone also refuses such a copy when the full build
    moves one of its preservation commits.
    """
    copies = Counter(plan.build.index.sources[okey[2]] for okey in plan.build.index.undated)
    if any(count > 1 for count in copies.values()):
        raise EnforcementUpdateError(SINGLE_COPY_POLICY)


def _check_existing(target: Git, head: str, base: Index, plan: Plan) -> None:
    """Refuse an input that changes existing data of a member identity (policy refusal).

    The subset build without the new keys must give the baseline data of every member:

    1. Each date-index file (``_record``): all fields and array orders, for example the order
       of the revisions of one identity, which a shadowing refetch can change.
    2. The undated preservation commits (``_preservation``), empty commits included. Every
       identity with an undated copy is a member.

    Two more checks complete it. ``replay`` compares each existing commit after the start date
    (``_commit_view``). Commits before the start date stay in the published history; the full
    build writes them from the same records in the same order. The order of existing commits
    follows the ranks: ``_merge`` compares the date groups of new keys, and ``plan_update`` checks
    that the subset orders the keys of rebuilt identities as the published history. Other date
    groups keep their members and their order in the full build; the subset holds them in part,
    and only baseline commits of reused identities come from them.

    Each difference means that the full build changes existing commit SHAs.
    """
    build = plan.build
    new = {build.index.sources[okey[2]] for okey in plan.new}
    names = sorted(identity for identity in plan.members if identity in base.files)
    grown = {key[0] for key in new}
    olds = target.objects([f"{head}:{base.files[identity]}" for identity in names])
    nows = build.git.objects([f"{build.head}:{build.index.files[identity]}" for identity in names])
    for identity, (_, old), (_, now) in zip(names, olds, nows):
        if _record(now, new, plan.strict, identity not in grown) == _record(old, set(), plan.strict, identity not in grown):
            continue
        for key, value in base.revisions.items():
            if key[0] == identity and _normalized(build.index.revisions[key], key in plan.strict) != \
                    _normalized(value, key in plan.strict):
                raise EnforcementUpdateError(f"A new source changes the existing revision {key[1]} of {key[0]}")
        raise EnforcementUpdateError(f"A new source changes the existing date-index record of {identity}")
    if base.undated and _preservation(build.git, build.index, build.head) != _preservation(target, base, head):
        raise EnforcementUpdateError("A new source changes the order of undated copies")


# ----------------------------------------------------------------------------
# Replay


class FastImport:
    """Write commits with git fast-import and read their object names."""

    def __init__(self, git: Git):
        """Start the process.

        If ``Popen`` raises, both ends of the response stream close. The original exception then
        continues. Examples are a ``git`` that cannot run and Ctrl-C while ``Popen`` runs. The caller
        has no object to close (#92). If Ctrl-C comes after the process is stored, the process is
        killed and reaped, and its pipes close (#96).

        Two windows leave no object to stop (#96). After a Ctrl-C inside ``Popen`` after the fork, the
        ``Popen`` cleanup closes the input. Git then ends by itself, and the standard library reaps it
        at a later ``Popen``. Git can write a crash report to its folder before it ends, so the
        removal of the run folder can fail (#113). After a Ctrl-C between the return of ``Popen`` and the
        store, the standard library keeps the lost ``Popen`` object and its open input. Git then waits for
        input until this interpreter ends.

        The standard error goes to a file. A read of a pipe waits until every process that holds the pipe
        ends, also a child of a ``git`` wrapper. A full pipe also stops Git before its answer (#113).
        """
        self.mark = 0
        self.error = ""  # set by ``abort``: the exit status when the process ended by itself, and the excerpt
        self.ended = False  # ``abort`` or ``close`` already ended the process
        read, write = os.pipe()
        self.reader = os.fdopen(read, "rb")
        try:
            try:
                self.errors = tempfile.TemporaryFile()
                # A wrapper can open ``/dev/stderr`` again, which has its own offset. Each write through this
                # descriptor goes to the end, so it does not cover the start of a secret (#113). An open that
                # is not in append mode, for example in ``tee /dev/stderr``, can still cover one (#131).
                fcntl.fcntl(self.errors, fcntl.F_SETFL, os.O_APPEND)
                self.process = subprocess.Popen(
                    ["git", "fast-import", "--quiet", "--done", f"--cat-blob-fd={write}"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.errors,
                    env=git.env, cwd=git.git_dir, pass_fds=(write,))
            finally:
                os.close(write)  # only the process uses this end
        except BaseException:
            if hasattr(self, "process"):
                try:
                    self._stop()
                finally:
                    self._close_pipes()
            else:
                self.reader.close()
                if hasattr(self, "errors"):
                    self._close_errors()
            raise

    def commit(self, ref: str, commit: Commit, parent: str | None, changes: list) -> str:
        self.mark += 1
        out = [f"commit {ref}\nmark :{self.mark}\n".encode(),
               b"author " + commit.author + b"\n", b"committer " + commit.committer + b"\n",
               f"data {len(commit.message)}\n".encode(), commit.message, b"\n"]
        if self.mark == 1:
            out.append(f"from {parent}\n".encode())
        for status, path, data in sorted(changes, key=lambda item: item[0] != "D"):
            if "\n" in path or path.startswith('"'):
                raise EnforcementUpdateError("Compiler path cannot be written")
            if status == "D":
                out.append(f"D {path}\n".encode())
            elif isinstance(data, bytes):
                out.append(f"M 100644 inline {path}\ndata {len(data)}\n".encode() + data + b"\n")
            else:
                out.append(f"M 100644 {data} {path}\n".encode())
        out.append(f"\nget-mark :{self.mark}\n".encode())
        try:
            self.process.stdin.write(b"".join(out))
            self.process.stdin.flush()
        except BrokenPipeError:
            pass
        raw = self.reader.readline()
        line = raw.strip().decode()
        if not re.fullmatch(r"[0-9a-f]{40}", line):
            # The end of the response stream comes from an exit that Git can report a moment later.
            self.abort(grace=0 if raw else EXIT_GRACE)
            raise EnforcementUpdateError("git fast-import did not return a commit" + self.error)
        return line

    def abort(self, grace: float = 0) -> None:
        """Stop the process. Its exit status goes into ``error`` only when it ended by itself.

        A process that is still running after ``grace`` seconds is killed and reaped, also when an
        interrupt or another error ends the wait. That kill is not a cause, so the message does not show
        it. The input is closed on each path, so bytes that a failed write left do not go out at object
        cleanup.

        The kill and the reap use ``_stop``, as ``close`` does (#96, #109). The reap wait stops after
        ``EXIT_GRACE`` seconds, and a cleanup ``OSError`` does not replace an interrupt, which then goes
        on unchanged (#68). A killed process that does not end in that time, or a process that refuses
        the kill, stays unreaped. It can still hold its standard error, so the message then has no excerpt.
        """
        self.ended = True
        returncode = None
        try:
            returncode = self.process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
        finally:
            if returncode is None:  # also when an interrupt comes in the handler above
                self._stop()
        if returncode is None:
            if self.process.returncode is None:
                self.error = ": "
                return
            status = ""
        else:
            self._close_input()
            status = _exit_status(returncode)
        self.error = status + ": " + _stderr_excerpt(self.errors)

    def close(self) -> None:
        """End the stream and raise when fast-import fails.

        A process that ended before this call, for example after a kill, still has its exit code
        checked. After ``abort`` or an earlier ``close``, only the pipes that are still open are closed,
        so the error of ``commit`` is not replaced. Every pipe is closed when this returns or raises (#90).

        When Ctrl-C or another error ends a step before the exit wait returns, the unread input is
        dropped, the process is killed and reaped, and the pipes close. The same exception then
        continues (#96).
        """
        if self.ended:
            self._close_pipes()
            return
        self.ended = True
        try:
            try:
                if self.process.poll() is None:
                    self.process.stdin.write(b"done\n")
            except BrokenPipeError:
                pass
            self._close_input()
            returncode = self.process.wait()
            error = _stderr_excerpt(self.errors) if returncode else ""
        except BaseException:
            self._stop()
            raise
        finally:
            self._close_pipes()  # also when Ctrl-C ends a step (#90)
        if returncode:
            raise EnforcementUpdateError(f"git fast-import failed{_exit_status(returncode)}: {error}")

    def _stop(self) -> None:
        """Drop the unread input, then kill and reap the process (#96, #109).

        The input closes without a flush that waits, because the process or another holder of the
        pipe may not read it. The wait stops after ``EXIT_GRACE`` seconds, so the interrupt still ends
        the run soon. A process that does not end in that time stays unreaped, for example one that is
        stuck in the kernel. An ``OSError`` here, for example a refused kill, does not replace the
        exception that the caller raises again.
        """
        stdin = self.process.stdin
        try:
            if not stdin.closed:
                os.set_blocking(stdin.fileno(), False)
            stdin.close()  # a flush that fails drops the input, and the descriptor still closes
        except OSError:
            pass
        try:
            self.process.kill()
            self.process.wait(timeout=EXIT_GRACE)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _close_input(self) -> None:
        """Close the input. A flush to an ended process fails, but the descriptor still closes (#79)."""
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass

    def _close_pipes(self) -> None:
        """Close the standard error, the response stream and the input. A closed file stays closed.

        The input closes last because its flush can block on a full pipe while the process runs.

        ``abort`` leaves the standard error and the response stream open. A second interrupt during its
        cleanup can also leave the input open. This step closes them.
        """
        self._close_errors()
        self.reader.close()
        self._close_input()

    def _close_errors(self) -> None:
        """Close the standard error file. An error of this close does not replace the exception in progress."""
        with contextlib.suppress(OSError):
            self.errors.close()


def _rewrite(raw: bytes, ranks: dict, bodies: dict) -> bytes:
    value = _strict_json(raw)
    identity = value["identity"]
    for revision in value["revisions"]:
        body = revision.get("body") or {}
        if body.get("kind") == "git":
            try:
                body["commit_sha"] = bodies[(body["path"], body["blob_sha"])]
            except KeyError as exc:
                raise EnforcementUpdateError("A date-index body has no committed source") from exc
        for occurrence in revision["occurrences"]:
            key = (identity, revision["revision"], occurrence["source_path"])
            for position, name in enumerate(("enforcement_rank", "promulgation_rank")):
                if occurrence.get(name) is not None:
                    occurrence[name] = ranks[key][position]
    return _dump(value)


def replay(options, target: Git, head: str, base: Index, plan: Plan, candidate: Git) -> str:
    """Rewrite the history from the plan start date into the candidate repository."""
    base_e, _ = _rank_orders(base)
    parent, commits = _replay_commits(
        target, head, lambda message: not TRAILER.search(message)
        or bool((match := SNAPSHOT.fullmatch(message)) and match.group(1) < plan.start))
    if parent is None:
        raise EnforcementUpdateError("Compiler history has no initial commit")
    suffix_keys = [key for key in base_e if base.events[key][0] >= plan.start]
    snapshots, revisions = _classify(commits, suffix_keys, base.events)
    suffix = {commit.sha for commit in commits}
    build = plan.build
    for key, commit in build.revision_commits.items():
        if key not in plan.new and key in revisions:
            if _commit_view(plan, key, commit) != _commit_view(plan, key, revisions[key]):
                raise EnforcementUpdateError("Subset commit differs from the existing revision commit")
    ranks = {key: [None, None] for key in plan.enforcement + plan.promulgation}
    for position, order in ((0, plan.enforcement), (1, plan.promulgation)):
        for rank, key in enumerate(order):
            ranks[key][position] = rank
    bodies = {key: commit for key, commit in base.bodies.items() if commit not in suffix}
    events = {**base.events, **{key: build.index.events[key] for key in plan.new}}
    groups = defaultdict(list)
    for key in plan.enforcement:
        if events[key][0] >= plan.start:
            groups[events[key][0]].append(key)
    writer = FastImport(candidate)
    ref = "refs/heads/candidate"
    try:
        for date in sorted(groups):
            for key in groups[date]:
                source = build if key[0] in plan.identities else None
                commit = (build.revision_commits if source else revisions)[key]
                if not source and any(path in plan.paths for _, path, _ in commit.changes):
                    # Not reached: an identity that writes or deletes a path of a rebuilt identity
                    # is rebuilt itself (``plan_update``). The check keeps the two sources of
                    # commits apart on one path.
                    raise EnforcementUpdateError("A baseline commit changes a path of a rebuilt identity")
                changes = []
                for status, path, blob in commit.changes:
                    data = build.git.blob(blob) if source and blob else blob
                    changes.append((status, path, data))
                parent = writer.commit(ref, commit, parent, changes)
                # The compiler refers to the first commit that writes a body. The frontmatter holds the
                # revision number, so two revisions do not write one blob in practice.
                for status, path, blob in commit.changes:
                    if status != "D":
                        bodies.setdefault((path, blob), parent)
            identities = sorted({key[0] for key in groups[date]})
            changes = []
            for identity in identities:
                if identity in plan.identities:
                    path = build.index.files[identity]
                    raw = build.git.blob(f"{build.snapshots[date].sha}:{path}")
                else:
                    path = base.files[identity]
                    raw = target.blob(f"{snapshots[date].sha}:{path}")
                changes.append(("M", path, _rewrite(raw, ranks, bodies)))
            template = snapshots.get(date) or build.snapshots[date]
            parent = writer.commit(ref, template, parent, changes)
    except BaseException:
        # The first error is the cause. A fast-import failure that ``close`` finds now does not replace it.
        try:
            writer.close()
        except EnforcementUpdateError:
            pass
        raise
    writer.close()
    return parent


# ----------------------------------------------------------------------------
# State and publication


def _require_bare(git: Git) -> None:
    if git.text("rev-parse", "--is-bare-repository") != "true":
        raise EnforcementUpdateError("Effective-date updates require a bare repository")
    if git.text("rev-parse", "--is-shallow-repository") != "false":
        raise EnforcementUpdateError("Effective-date updates require complete Git history")
    config = git.run("config", "--list").decode().lower().splitlines()
    if any(line.startswith("extensions.partialclone=")
           or re.match(r"remote\..*\.(promisor|partialclonefilter)=", line) for line in config):
        raise EnforcementUpdateError("Effective-date updates refuse partial or promisor repositories")
    if (git.git_dir / "info" / "grafts").exists() or (git.git_dir / "shallow").exists():
        raise EnforcementUpdateError("Effective-date updates refuse alternate ancestry")
    if git.run("for-each-ref", "--format=%(refname)", "refs/replace").strip():
        raise EnforcementUpdateError("Effective-date updates refuse replace references")


def _ledger_digest(options, ledger_name: str | None) -> str | None:
    if options.llm_ledger is None:
        return None
    path = Path(options.llm_ledger) / (ledger_name or f"ledger/{options.corpus}.json")
    try:
        return _file_sha256(path)
    except OSError as exc:
        raise EnforcementUpdateError("Cannot read the LLM ledger") from exc


def adopt(options, git: Git, head: str) -> dict:
    """Check the explicit compiler manifest and return the first state."""
    try:
        raw = Path(options.compiler_manifest).read_bytes()
        value = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise EnforcementUpdateError("Cannot read compiler manifest") from exc
    index = value.get("date_index") if isinstance(value, dict) else None
    if (not isinstance(index, dict) or not _is_int(value.get("schema_version"), 1) or value.get("output_kind") != "bare"
            or value.get("commit_date_basis") != "enforcement" or value.get("source_date_field") != "시행일자"
            or index.get("basis") != "enforcement" or index.get("dataset") != options.corpus
            or value.get("head_commit_sha") != head or index.get("head_commit_sha") != head):
        raise EnforcementUpdateError("Compiler manifest mode, dataset or build HEAD differs")
    ledger = index.get("llm_ledger")
    expected_schema = 2 if ledger is not None else 1
    if not _is_int(index.get("schema_version"), expected_schema) or (ledger is None) != (options.llm_ledger is None):
        raise EnforcementUpdateError("Compiler date-index schema or LLM ledger differs")
    digest = _ledger_digest(options, ledger.get("ledger") if ledger else None)
    if ledger is not None and digest != ledger.get("sha256"):
        raise EnforcementUpdateError("LLM ledger differs from the compiler build")
    current = read_index(git, head, options.corpus)
    items = index.get("revisions", [])
    try:
        declared = {(item["identity"], item["revision"], item["copy_id"]): item for item in items}
    except (KeyError, TypeError) as exc:
        raise EnforcementUpdateError("Compiler manifest revisions differ from the repository date index") from exc
    if len(declared) != len(items) or set(declared) != set(current.revisions):
        raise EnforcementUpdateError("Compiler manifest revisions differ from the repository date index")
    for key, item in declared.items():
        # JSON text comparison keeps the types apart: Python treats ``0 == False`` as true.
        if _canonical(_without_commits(item)) != _canonical(_without_commits(current.revisions[key])):
            raise EnforcementUpdateError("Compiler manifest revision differs from the repository date index")
    return {
        "schema_version": STATE_SCHEMAS[options.corpus], "corpus": options.corpus, "basis": "enforcement",
        "origin": {"manifest_sha256": _sha256(raw), "head": head},
        "compiler_sha256": options.compiler_sha256, "attachments": options.compiler_attachments,
        "llm_ledger": None if ledger is None else {"path": ledger.get("ledger"), "sha256": digest},
        # The baseline build history is not known here: the manifest has no history digest. An
        # empty history makes the adoption run check every published MST that the current history
        # names (``_check_published``) before it writes the first state.
        "history": {},
        "ignored": {}, "head": head,
    }


def _read_state(git: Git) -> tuple[str | None, dict | None]:
    sha = git.ref(STATE_REF)
    if sha is None:
        return None, None
    try:
        state = json.loads(git.blob(sha))
    except ValueError as exc:
        raise EnforcementUpdateError("Effective-date state is unreadable") from exc
    return sha, state


def _copy_packs(pack_dir: Path, destination: Path) -> list[Path]:
    """Copy pack files without replacing any file that is already in ``destination``.

    Each copy goes to a new temporary file, gets an fsync, then gets a hard link to its final name.
    A hard link never replaces an existing file. Git names a pack by its content, so an existing
    pack with the same name holds the same objects and stays. The index files go last, so Git never
    sees an index before its pack. The folder gets an fsync before the reference transaction. The
    temporary prefix is ``tmp_``, which ``git prune`` removes when a killed run leaves a file.

    Return the final names that this call linked. A file that was already there is not in the list.
    When the copy fails, remove the names that this call linked, then raise.
    """
    linked: list[Path] = []
    try:
        for path in sorted(pack_dir.iterdir(), key=lambda path: path.suffix == ".idx"):
            if path.suffix not in {".pack", ".idx", ".rev"}:
                continue
            handle, name = tempfile.mkstemp(prefix="tmp_enforcement_", dir=destination)
            try:
                with os.fdopen(handle, "wb") as output, path.open("rb") as source:
                    shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(name, 0o444)
                try:
                    os.link(name, destination / path.name)
                    linked.append(destination / path.name)
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise EnforcementUpdateError("The target pack folder does not support hard links") from exc
            finally:
                Path(name).unlink(missing_ok=True)
        if linked:
            folder = os.open(destination, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
    except (EnforcementUpdateError, OSError) as exc:
        message = str(exc) if isinstance(exc, EnforcementUpdateError) else f"Cannot copy the pack files: {exc}"
        raise EnforcementUpdateError(message + _remove_packs(linked)) from exc
    return linked


def _remove_packs(paths: list[Path]) -> str:
    """Remove pack files that this run linked, and return a note for the error message.

    Call this only when no reference can point to their objects: the copy failed, or this run never
    sent the commit of the reference transaction. The index of a pack goes first, so Git never sees
    an index without its pack. When the index stays, its pack and reverse index stay too, and
    ``git gc`` removes them later. A pack or reverse index that stays after its index is gone is
    garbage that ``git gc`` keeps; the error message names it.
    """
    if not paths:
        return ""
    order = {".idx": 0, ".rev": 1, ".pack": 2}
    kept, stuck = [], set()
    for path in sorted(paths, key=lambda path: (path.stem, order[path.suffix])):
        if path.stem in stuck:
            kept.append(path.name)
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            kept.append(path.name)
            if path.suffix == ".idx":
                stuck.add(path.stem)
    if kept:
        return f"; these new pack files stay for git gc: {', '.join(kept)}"
    return "; the new pack files of this run are removed"


def _write_all(pipe, data: bytes) -> None:
    """Write every byte to an unbuffered pipe, which can accept part of the data."""
    view = memoryview(data)
    while view:
        view = view[pipe.write(view):]


def _transaction(target: Git, commands: list[str]) -> tuple[bool, bool, str]:
    """Run one reference transaction, and return ``(committed, commit_sent, error)``.

    ``error`` is empty after a commit. Otherwise it is the end of the failure message: the exit
    status of Git when it failed, a colon and the standard error excerpt. When Git cannot start,
    it is a colon and the start error.

    The commit goes to Git only after Git reports "prepare: ok". When this run never sends the
    commit, Git aborts the transaction at the end of its input, so no reference changes, even when
    a report is lost. After the commit is sent, a failure is ambiguous: the commit can have changed
    some or all references. Git 2.33.1 or later flushes each report; an older Git can wait here.
    """
    # Standard error goes to a file, so a long hook message cannot fill a pipe and stop Git.
    # Unbuffered pipes: ``readline`` takes no byte past its line, so ``communicate`` reads the rest.
    try:
        errors = tempfile.TemporaryFile()
        try:
            # A hook can open ``/dev/stderr`` again, which has its own offset (see ``FastImport``).
            fcntl.fcntl(errors, fcntl.F_SETFL, os.O_APPEND)
            process = subprocess.Popen(["git", "update-ref", "--stdin"], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=errors, env=target.env, cwd=target.git_dir,
                                       bufsize=0)
        except BaseException:  # for example Ctrl-C while ``Popen`` runs (#104)
            with contextlib.suppress(OSError):  # a close error does not replace the exception
                errors.close()
            raise
    except OSError as exc:
        return False, False, f": cannot start git: {exc}"
    with errors:
        assert process.stdin is not None and process.stdout is not None
        commit_sent = False
        try:
            _write_all(process.stdin, ("start\n" + "\n".join(commands) + "\nprepare\n").encode())
            for line in iter(process.stdout.readline, b""):
                if line == b"prepare: ok\n":
                    commit_sent = True
                    _write_all(process.stdin, b"commit\n")
                    break
        except BrokenPipeError:
            pass
        # The end of the input aborts a transaction that did not get the commit.
        out, _ = process.communicate()
        committed = commit_sent and process.returncode == 0 and b"commit: ok" in out.splitlines()
        # A published update needs no message, so its standard error is not read.
        error = "" if committed else _exit_status(process.returncode) + ": " + _stderr_excerpt(errors)
    return committed, commit_sent, error


def _publish(target: Git, candidate: Git, old_head: str, new_head: str, old_state: str | None, state: dict) -> None:
    data = json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1).encode()
    state_sha = candidate.run("hash-object", "-w", "--stdin", input=data).decode().strip()
    candidate.run("update-ref", STATE_REF, state_sha)
    candidate.run("repack", "-q", "-a", "-d", "-l")
    linked = _copy_packs(candidate.git_dir / "objects" / "pack", target.git_dir / "objects" / "pack")
    commands = [f"update {MAIN} {new_head} {old_head}"]
    if new_head != old_head:
        commands.append(f"update {PREVIOUS_PREFIX}{old_head} {old_head}")
    commands.append(f"update {STATE_REF} {state_sha} {old_state or ZERO}")
    committed, commit_sent, error = _transaction(target, commands)
    if committed:
        return
    message = "Effective-date reference transaction failed" + error
    if commit_sent:
        raise EnforcementUpdateError(message + "; the commit was sent and can have changed the references,"
                                     " so check them; the new pack files stay")
    raise EnforcementUpdateError(message + _remove_packs(linked))


@dataclass
class Options:
    corpus: str
    repo: Path
    cache: Path
    compiler: Path
    compiler_sha256: str
    work_dir: Path
    compiler_manifest: Path | None = None
    compiler_attachments: str = "off"
    attachments_dir: Path | None = None
    llm_ledger: Path | None = None
    dry_run: bool = False
    originals: Path | None = None  # admrules: store of the first published XML (``OriginalStore``)
    restore_originals: bool = False
    sources: dict = field(default_factory=dict)  # compiler input: source path -> file


def update(options: Options) -> dict:
    """Run one incremental effective-date update and return its statistics."""
    if options.corpus not in BINARIES:
        raise EnforcementUpdateError("Unsupported effective-date corpus")
    if options.compiler_attachments not in {"on", "off"} or \
            (options.compiler_attachments == "on") != (options.attachments_dir is not None):
        raise EnforcementUpdateError("--compiler-attachments on requires --attachments-dir, and off forbids it")
    if options.attachments_dir is not None:
        options.attachments_dir = Path(os.path.realpath(options.attachments_dir))
        if not options.attachments_dir.is_dir():
            raise EnforcementUpdateError("The attachment cache root is not a folder")
    if _file_sha256(options.compiler) != options.compiler_sha256:
        raise EnforcementUpdateError("Compiler binary differs from the declared SHA-256")
    options.cache = Path(os.path.realpath(options.cache))
    check_input_domain(options.corpus, options.cache)
    _check_originals_option(options)
    target = Git(options.repo)
    _require_bare(target)
    head = target.ref(MAIN)
    if head is None:
        raise EnforcementUpdateError("Effective-date repository has no main branch")
    state_sha, state = _read_state(target)
    if state is None:
        if options.compiler_manifest is None:
            raise EnforcementUpdateError("The first effective-date update requires --compiler-manifest")
        state = adopt(options, target, head)
        restoring = options.corpus == "admrules"
    else:
        schema = state.get("schema_version")
        # An administrative rule state from before the original store moves to schema 2 only through
        # the restore step.
        legacy = options.corpus == "admrules" and _is_int(schema, STATE_SCHEMA)
        if ((not _is_int(schema, STATE_SCHEMAS[options.corpus]) and not legacy)
                or state.get("corpus") != options.corpus or state.get("head") != head):
            raise EnforcementUpdateError("Effective-date state differs from the repository main branch")
        if legacy and not options.restore_originals:
            raise EnforcementUpdateError("The effective-date state has no original store; run with --restore-originals")
        restoring = options.restore_originals
        if state.get("compiler_sha256") != options.compiler_sha256:
            raise EnforcementUpdateError("Compiler binary differs from the adopted baseline")
        if state.get("attachments") != options.compiler_attachments:
            raise EnforcementUpdateError("Attachment mode differs from the adopted baseline")
        if options.compiler_manifest is not None and \
                _file_sha256(options.compiler_manifest) != state["origin"]["manifest_sha256"]:
            raise EnforcementUpdateError("Compiler manifest differs from the adopted baseline")
        ledger = state.get("llm_ledger")
        if (ledger is None) != (options.llm_ledger is None) or \
                (ledger and _ledger_digest(options, ledger["path"]) != ledger["sha256"]):
            raise EnforcementUpdateError("LLM ledger differs from the adopted baseline")

    base = read_index(target, head, options.corpus)
    options.work_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=options.work_dir))
    try:
        result = _update_in(options, run_dir, target, head, state_sha, state, base, restoring)
    except BaseException:
        # A Git process that this run cannot stop can still write to the folder. An error of the removal
        # does not replace the cause (#113).
        shutil.rmtree(run_dir, ignore_errors=True)
        if run_dir.exists():
            logging.warning("The run folder stays: %s", run_dir)
        raise
    shutil.rmtree(run_dir)
    return result


def _check_originals_option(options) -> None:
    """Require a real original store folder for admrules, outside the cache, and none for laws."""
    if options.corpus != "admrules":
        if options.originals is not None or options.restore_originals:
            raise EnforcementUpdateError("--originals and --restore-originals apply to admrules only")
        return
    if options.originals is None:
        raise EnforcementUpdateError("Administrative rule updates require --originals")
    options.originals = Path(os.path.realpath(options.originals))
    cache = options.cache
    if options.originals == cache or cache in options.originals.parents or options.originals in cache.parents:
        raise EnforcementUpdateError("The original store must be outside the cache")
    if options.originals.exists() and not options.originals.is_dir():
        raise EnforcementUpdateError("The original store is not a folder")


def _published_inputs(options, run_dir: Path, base: Index, cache_sources: dict, digests,
                      store: OriginalStore | None, restoring: bool) -> tuple[dict, dict, dict]:
    """Map each published source to the bytes of the baseline build.

    Return the compiler inputs of the published sources, the observed status changes
    (``source -> received SHA-256``) and the files to add to the store (``copy_id -> file``). A
    published source whose cache bytes differ from its ``copy_id`` is accepted only when
    ``original_candidate`` gives the original bytes. A restored original goes to a file in
    ``run_dir``; an unchanged cache file is used as it is, and the store install hashes it again.
    Only one file is in memory at a time. Laws have no store and accept no change.
    """
    inputs, observed, prepared = {}, {}, {}
    for source in sorted(base.sources):
        path = cache_sources[source]
        copy_id = base.sources[source][2]
        digest = digests.digest(source, path)
        original = None
        if digest != copy_id:
            if store is None:
                raise EnforcementUpdateError(f"A published source changed: {source}")
            # Classify on every run: the state reference does not vouch for the bytes. Only the
            # observed sources are read, and a write during the run refuses the update.
            try:
                data = path.read_bytes()
            except OSError:
                data = b""
            original = original_candidate(data, copy_id) if _sha256(data) == digest else None
            if original is None:
                raise EnforcementUpdateError(f"A published source changed: {source}")
            observed[source] = digest
        if store is None:
            continue
        if restoring and copy_id not in prepared and not store.has(copy_id):
            if original is None:
                prepared[copy_id] = path
            else:
                staged = run_dir / "originals" / f"{copy_id}.xml"
                staged.parent.mkdir(exist_ok=True)
                staged.write_bytes(original)
                prepared[copy_id] = staged
        inputs[source] = prepared.get(copy_id) or store.path(copy_id)
    return inputs, observed, prepared


def _update_in(options, run_dir: Path, target: Git, head: str, state_sha: str | None, state: dict,
               base: Index, restoring: bool = False) -> dict:
    """Run the update with every temporary file inside the owned ``run_dir``.

    ``options.sources`` is the compiler input: the cache entries, with the original store file in
    place of each published administrative rule source. ``restoring`` fills the store from the
    cache and the status-only candidates, keeps ``main`` and leaves new sources to the next run.
    """
    digests = SourceDigests(options.work_dir / f"source-digests-{options.corpus}.json")
    store = None
    if options.corpus == "admrules":
        store = OriginalStore(options.originals, options.work_dir / f"original-digests-{options.corpus}.json")
    cache_sources = list_sources(options.corpus, options.cache)
    missing = set(base.sources) - set(cache_sources)
    if missing:
        raise EnforcementUpdateError(f"A published source is missing from the cache: {sorted(missing)[0]}")
    try:
        if store is not None and not restoring:
            if state.get("originals") != str(options.originals):
                raise OriginalStoreError("The original store path differs from the adopted state; "
                                         "run with --restore-originals")
            store.require({key[2] for key in base.sources.values()})
        published, observed, prepared = _published_inputs(options, run_dir, base, cache_sources, digests,
                                                          store, restoring)
    except OriginalStoreError as exc:
        raise EnforcementUpdateError(str(exc)) from exc
    options.sources = {**cache_sources, **published}
    new_sources = {}
    ignored = dict(state.get("ignored", {}))
    for source, path in sorted(cache_sources.items()):
        if source not in base.sources and ignored.get(source) != digests.digest(source, path):
            new_sources[source] = path
    deferred = 0
    if restoring:
        # The restore step changes the state reference only. The next run adds the new sources.
        deferred, new_sources = len(new_sources), {}
    history, history_files = state.get("history", {}), state.get("history_files", {})
    changed = set()
    if options.corpus == "laws":
        history_files = _history_files(options.cache)
        if history_files != state.get("history_files"):
            # The state has no history digests until the first run after adoption, so that run
            # also lets the compiler parse the history.
            _check_history(options, base, run_dir / "history-check")
        history = _laws_history(options.cache)
        changed = {key[1] for key in base.revisions if state["history"].get(key[1]) != history.get(key[1])}
    attached, signatures = None, {}
    if options.attachments_dir is not None:
        attached = AttachmentIndex(options.work_dir / f"attachment-index-{options.corpus}.json", options.corpus)
        attached.load(target, head, base)
        # Measure before the compiler run, so a write during the run gives a new signature.
        signatures = attached.changed(options.attachments_dir)
    relabeled = {key[0] for key in base.revisions if key[1] in changed}
    if relabeled or signatures:
        _check_published(options, base, relabeled, set(signatures), changed, run_dir / "published-revisions")
    plan = plan_update(options, base, new_sources, run_dir) if new_sources else None
    rebuilt_keys = {}
    if plan:
        _check_single_copy(plan)
        _check_existing(target, head, base, plan)
        if attached is not None:
            _check_new_attachments(plan)
            rebuilt_keys = _attachment_keys(plan.build.git, {key: value for key, value in plan.build.index.revisions.items()
                                                             if key[0] in plan.identities})
    used = {key[2] for key in plan.new} if plan else set()
    for source in new_sources:
        if source not in used:
            ignored[source] = digests.fresh[source][-1]
    new_state = {**state, "history": history, "history_files": history_files, "ignored": ignored}
    stats = {"new_sources": len(used), "ignored_sources": len(new_sources) - len(used),
             "hashed_sources": digests.hashed, "head": head}
    if store is not None:
        new_state.update(schema_version=STATE_SCHEMAS[options.corpus], observed=observed,
                         originals=str(options.originals))
        stats.update(observed_sources=len(observed), hashed_originals=store.hashed)
        if restoring:
            published = {key[2] for key in base.sources.values()}
            stats.update(restored_originals=len({base.sources[source][2] for source in observed} & set(prepared)),
                         prepared_originals=len(prepared), reused_originals=len(published - set(prepared)),
                         deferred_sources=deferred)
    if attached is not None:
        stats["checked_attachment_identities"] = len(signatures)
        attached.verified.update(signatures)
    candidate_dir = run_dir / "candidate.git"
    # A failure refuses with the exit status and the standard error excerpt of ``Git.run`` (#78).
    # Git runs in ``run_dir``, so the path is absolute: Python 3.11 ``mkdtemp`` keeps a relative work folder relative.
    Git(run_dir).run("init", "-q", "--bare", str(candidate_dir.absolute()))
    (candidate_dir / "objects" / "info" / "alternates").write_text(
        str((target.git_dir / "objects").resolve()) + "\n")
    candidate = Git(candidate_dir)
    new_head = head
    if plan is not None:
        new_head = replay(options, target, head, base, plan, candidate)
        stats.update(start=plan.start, new_head=new_head)
    new_state["head"] = new_head
    if options.dry_run:
        stats["dry_run"] = True
        return stats
    if store is not None:
        # Every original is in the store, with an fsync, before the reference transaction.
        items = dict(prepared)
        for source in sorted(used):
            items[plan.build.index.sources[source][2]] = cache_sources[source]
        try:
            options.originals.mkdir(parents=True, exist_ok=True)
            stats["stored_originals"] = store.install(items)
        except (OriginalStoreError, OSError) as exc:
            raise EnforcementUpdateError(f"Cannot store the original sources: {exc}") from exc
    if new_head != head or new_state != state or state_sha is None:
        _publish(target, candidate, head, new_head, state_sha, new_state)
    try:
        _save_memos(digests, store, attached, plan, rebuilt_keys, new_head)
    except OSError as exc:
        raise EnforcementMemoError(f"The update is published at {new_head}, but a memo was not saved: {exc}") from exc
    stats["head"] = new_head
    return stats


def _save_memos(digests, store, attached, plan, rebuilt_keys: dict, new_head: str) -> None:
    """Save the non-authoritative memos of the work folder after the publication."""
    digests.save()
    if store is not None:
        store.save()
    if attached is not None:
        if plan is not None:
            # The next run checks the rebuilt identities again: the cache could change between the
            # subset build and any signature taken here.
            for identity in plan.identities:
                attached.verified.pop(identity, None)
                attached.keys.pop(identity, None)
                if identity in rebuilt_keys:
                    attached.keys[identity] = rebuilt_keys[identity]
        attached.head = new_head
        attached.save()


def _overlaps(first: Path, second: Path) -> bool:
    return first == second or first in second.parents or second in first.parents


def assemble_input(options, output: Path) -> dict:
    """Write the compiler input of a full administrative rule rebuild that keeps the originals.

    Each published source gets the bytes of the original store. Every other cache source keeps its
    cache bytes. A published source that is missing or changed beyond its status value is refused:
    the README procedure then adopts a new build of the current cache. The output holds copies, not
    links, so it is a supported compiler input and the store cannot change through it. The copies go
    to a temporary folder next to ``output``, which gets its name only after the last copy, so a
    refusal leaves no output.
    """
    if options.corpus != "admrules":
        raise EnforcementUpdateError("--assemble-input applies to admrules only")
    if options.dry_run:
        raise EnforcementUpdateError("--assemble-input writes a new folder and refuses --dry-run")
    options.cache = Path(os.path.realpath(options.cache))
    check_input_domain(options.corpus, options.cache)
    _check_originals_option(options)
    output = Path(os.path.realpath(output))
    if os.path.lexists(output):
        raise EnforcementUpdateError("The assembled input folder must not exist")
    if any(_overlaps(output, other) for other in
           (options.cache, options.originals, Path(os.path.realpath(options.repo)))):
        raise EnforcementUpdateError("The assembled input folder overlaps the cache, the store or the repository")
    target = Git(options.repo)
    _require_bare(target)
    head = target.ref(MAIN)
    if head is None:
        raise EnforcementUpdateError("Effective-date repository has no main branch")
    _, state = _read_state(target)
    if (state is None or state.get("head") != head or not _is_int(state.get("schema_version"), STATE_SCHEMAS["admrules"])
            or state.get("originals") != str(options.originals)):
        raise EnforcementUpdateError("The effective-date state has no original store at this path; "
                                     "run with --restore-originals")
    base = read_index(target, head, options.corpus)
    cache_sources = list_sources(options.corpus, options.cache)
    missing = set(base.sources) - set(cache_sources)
    if missing:
        raise EnforcementUpdateError(f"A published source is missing from the cache: {sorted(missing)[0]}")
    store = OriginalStore(options.originals, Path(os.devnull))
    try:
        staging = Path(tempfile.mkdtemp(prefix="tmp_assemble_", dir=output.parent))
    except OSError as exc:
        raise EnforcementUpdateError(f"Cannot create the assembled input folder: {exc}") from exc
    observed = 0
    try:
        for source, path in sorted(cache_sources.items()):
            data = path.read_bytes()
            if source in base.sources:
                copy_id = base.sources[source][2]
                if _sha256(data) != copy_id:
                    if original_candidate(data, copy_id) is None:
                        raise EnforcementUpdateError(f"A published source changed: {source}")
                    observed += 1
                try:
                    if not store.has(copy_id):
                        raise OriginalStoreError(f"The original store has no file {copy_id}; "
                                                 "run with --restore-originals")
                except OriginalStoreError as exc:
                    raise EnforcementUpdateError(str(exc)) from exc
                data = store.path(copy_id).read_bytes()
                if _sha256(data) != copy_id:
                    raise EnforcementUpdateError(f"The original store file {copy_id} is damaged")
            destination = staging / source
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(data)
        os.rename(staging, output)
    except OSError as exc:
        shutil.rmtree(staging, ignore_errors=True)
        raise EnforcementUpdateError(f"Cannot write the assembled input folder: {exc}") from exc
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"sources": len(cache_sources), "published_sources": len(base.sources), "observed_sources": observed,
            "head": head}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Incrementally update a compiler effective-date repository")
    parser.add_argument("--corpus", choices=sorted(BINARIES), required=True)
    parser.add_argument("--repo", type=Path, required=True, help="Bare effective-date repository")
    parser.add_argument("--cache", type=Path, required=True,
                        help="Compiler cache input: the shared .cache for laws, .cache/admrule for admrules")
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--compiler-sha256")
    parser.add_argument("--compiler-manifest", type=Path, help="Compiler manifest for the first adoption")
    parser.add_argument("--compiler-attachments", choices=("on", "off"))
    parser.add_argument("--attachments-dir", type=Path,
                        help="Attachment cache root of the baseline build; required with --compiler-attachments on")
    parser.add_argument("--llm-ledger", type=Path, help="LLM judgment folder used by the compiler build")
    parser.add_argument("--work-dir", type=Path)
    parser.add_argument("--originals", type=Path,
                        help="admrules: store of the first published XML, outside the cache")
    parser.add_argument("--restore-originals", action="store_true",
                        help="admrules: fill the original store and write the state only")
    parser.add_argument("--assemble-input", type=Path, metavar="DIR",
                        help="admrules: write the full rebuild input with the original store to a new folder")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.assemble_input is None:
        absent = [name for name in ("compiler", "compiler_sha256", "compiler_attachments", "work_dir")
                  if getattr(args, name) is None]
        if absent:
            parser.error("the update requires --" + ", --".join(name.replace("_", "-") for name in absent))
    options = Options(corpus=args.corpus, repo=args.repo, cache=args.cache, compiler=args.compiler,
                      compiler_sha256=args.compiler_sha256, work_dir=args.work_dir,
                      compiler_manifest=args.compiler_manifest, compiler_attachments=args.compiler_attachments,
                      attachments_dir=args.attachments_dir, llm_ledger=args.llm_ledger, dry_run=args.dry_run,
                      originals=args.originals, restore_originals=args.restore_originals)
    try:
        stats = assemble_input(options, args.assemble_input) if args.assemble_input else update(options)
    except EnforcementUpdateError as exc:
        raise SystemExit(f"Effective-date update refused: {exc}") from exc
    except EnforcementMemoError as exc:
        print(f"Effective-date update published with a warning: {exc}", file=sys.stderr)
        raise SystemExit(3) from exc
    print(json.dumps(stats, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
