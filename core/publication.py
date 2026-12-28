"""Read document publications and repeal evidence from the current ancestry."""
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import subprocess

import yaml

from .frontmatter import load_front_matter

class PublicationReadError(RuntimeError):
    """Publication evidence cannot be read safely."""


_ZERO = b"0" * 40
_KEYS = {"laws": ("법령ID", "법령MST"), "admrules": ("행정규칙ID", "행정규칙일련번호")}
# History evidence reads only these fields. Keep no other front matter per blob.
_EVIDENCE_FIELDS = frozenset(key for keys in _KEYS.values() for key in keys)
# Limit in seconds of the reap wait after ``_stop`` kills a reader process (#114).
EXIT_GRACE = 5


def document_fields(raw: bytes, *, cached: bool = True) -> dict:
    """Read the front matter fields of a document.

    Work-tree scans repeat the same documents, so they use the shared parse
    cache. A history read parses each blob once and does not use it.
    """
    raw = raw.replace(b"\r\n", b"\n")
    if not raw.startswith(b"---\n"):
        return {}
    front, separator, _ = raw[4:].partition(b"\n---\n")
    if not separator:
        return {}
    try:
        text = front.decode("utf-8")
        value = load_front_matter(text) if cached else yaml.safe_load(text)
    except (UnicodeError, yaml.YAMLError):
        return {}
    return value if isinstance(value, dict) else {}


def source_tip(repo: Path) -> str:
    if not (Path(repo) / ".git").exists():
        return ""
    try:
        result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", "HEAD"], capture_output=True)
    except OSError as exc:
        raise PublicationReadError("Cannot read publication HEAD") from exc
    if result.returncode == 0:
        try:
            tip = result.stdout.decode("ascii").strip()
            kind = subprocess.run(["git", "-C", str(repo), "cat-file", "-t", tip],
                                  capture_output=True, check=True)
            if kind.stdout.strip() != b"commit":
                raise PublicationReadError("Publication HEAD is not a commit")
            return tip
        except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
            raise PublicationReadError("Cannot read publication commit") from exc
    if result.returncode == 1:
        try:
            symbolic = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "-q", "HEAD"], capture_output=True, check=True)
            reference = symbolic.stdout.decode("utf-8").strip()
            refs = subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", reference], capture_output=True, check=True)
            location = subprocess.run(["git", "-C", str(repo), "rev-parse", "--git-path", reference], capture_output=True, check=True)
            ref_path = Path(location.stdout.decode("utf-8").strip())
            if not ref_path.is_absolute():
                ref_path = Path(repo) / ref_path
            if not refs.stdout and not ref_path.exists() and not ref_path.is_symlink() and not refs.stderr:
                return ""
        except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
            raise PublicationReadError("Cannot inspect publication reference") from exc
    raise PublicationReadError("Cannot resolve publication HEAD")


def _corpus(path: bytes) -> str | None:
    if path.startswith(b"kr/") and path.endswith(b".md"):
        return "laws"
    return "admrules" if path.endswith("/본문.md".encode()) else None


@dataclass
class _Commit:
    oid: str
    parents: list[str]
    tree: str
    message: bytes
    changes: list = field(default_factory=list)
    changed: bool = False
    date: str = ""


def _stop(process: subprocess.Popen) -> None:
    """Close the pipes of a reader process, then kill and reap the process (#114).

    A cleanup calls this function, so it does not replace the error or the Ctrl-C that ended the read. It
    drops an input that the process did not read, because a flush can wait for the process. The commands
    only read, so a kill loses nothing. The reap wait stops after ``EXIT_GRACE`` seconds. A process that
    does not end in that time stays unreaped, for example one that is stuck in the kernel. After a
    complete read the process is already reaped, and this function only closes the pipes.
    """
    with suppress(OSError):
        process.stdout.close()
    with suppress(OSError):
        if process.stdin and not process.stdin.closed:
            os.set_blocking(process.stdin.fileno(), False)
            process.stdin.close()  # a flush that fails drops the input, and the descriptor still closes
    with suppress(OSError, subprocess.TimeoutExpired):
        process.kill()
        process.wait(timeout=EXIT_GRACE)


def _read_commits(repo: str, tip: str, *, single: bool = False) -> dict[str, _Commit]:
    # First-parent deltas describe each node, but traversal includes all reachable parents.
    command = ["git", "-C", repo, "log", "--root", "--raw", "-z", "--no-renames",
               "--no-abbrev", "--diff-merges=first-parent", "--date=short", "--format=%x00%H%x00%P%x00%T%x00%B%x00%ad%x00"]
    if single:
        command.append("-1")
    process = subprocess.Popen([*command, tip], stdout=subprocess.PIPE)
    def tokens():
        pending = b""
        while chunk := process.stdout.read(65536):
            parts = (pending + chunk).split(b"\0")
            pending = parts.pop()
            yield from parts
        if pending:
            raise RuntimeError("Truncated publication token")
    reader = iter(tokens())
    commits = {}
    current = None
    try:
        for token in reader:
            token = token.lstrip(b"\n")
            if not token:
                continue
            if re.fullmatch(rb"[0-9a-f]{40}", token):
                oid = token.decode()
                current = _Commit(oid, next(reader).decode().split(), next(reader).decode(), next(reader),
                                  date=next(reader).decode())
                if oid in commits:
                    raise RuntimeError("Repeated publication commit")
                commits[oid] = current
                continue
            match = re.fullmatch(rb":\d+ \d+ ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])[0-9]*", token)
            if current is None or not match:
                raise RuntimeError("Invalid publication change record")
            old, new, _ = match.groups()
            path = next(reader)
            current.changed = True
            if _corpus(path):
                current.changes.append((path, old, new))
        if process.wait():
            raise RuntimeError("Publication history read failed")
    finally:
        _stop(process)
    return commits


def read_blob(repo: Path, oid: bytes) -> bytes:
    """Read publication content from its blob OID, or reject the read."""
    try:
        name = oid.decode("ascii")
        if not re.fullmatch(r"[0-9a-f]{40}", name):
            raise ValueError("Invalid publication blob OID")
        return subprocess.check_output(["git", "-C", str(repo), "cat-file", "blob", name],
                                       stderr=subprocess.PIPE, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    except (OSError, UnicodeError, ValueError, subprocess.CalledProcessError) as exc:
        raise PublicationReadError("Cannot read original publication blob") from exc


def read_head_documents(repo: Path, paths: list[str]) -> Iterator[tuple[str, bytes | None]]:
    """Give each path with its content in HEAD, or with None if HEAD does not have it."""
    for start in range(0, len(paths), 500):  # The output of one process stays in memory.
        batch = paths[start:start + 500]
        try:
            result = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], capture_output=True, check=True,
                                    input=b"".join(b"HEAD:%b\n" % os.fsencode(path) for path in batch))
        except (OSError, subprocess.CalledProcessError) as exc:
            raise PublicationReadError("Cannot read the documents of HEAD") from exc
        output, position = result.stdout, 0
        for path in batch:
            end = output.index(b"\n", position)
            header, position = output[position:end], end + 1
            if header == b"HEAD:%b missing" % os.fsencode(path):
                yield path, None
                continue
            size = int(header.rsplit(b" ", 1)[1])
            yield path, output[position:position + size]
            position += size + 1


def _read_fields(repo: str, commits: dict, fields: dict) -> None:
    objects = {oid for commit in commits.values() for _, old, new in commit.changes
               for oid in (old, new) if oid != _ZERO and oid not in fields}
    if not objects:
        return
    process = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for oid in sorted(objects):
            process.stdin.write(oid + b"\n")
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise RuntimeError("Publication object is not a blob")
            size = int(header[2])
            raw = process.stdout.read(size)
            if len(raw) != size or process.stdout.read(1) != b"\n":
                raise RuntimeError("Truncated publication object")
            values = document_fields(raw, cached=False)
            fields[oid] = {key: values[key] for key in _EVIDENCE_FIELDS if key in values}
        process.stdin.close()
        if process.wait():
            raise RuntimeError("Publication object read failed")
    finally:
        _stop(process)


def _identity(corpus: str, values: dict) -> str:
    identity_key, revision_key = _KEYS[corpus]
    return str(values.get(identity_key) or (values.get(revision_key) if corpus == "admrules" else "") or "").strip()


def revision_evidence(state) -> dict[str, set[tuple[str, str]]]:
    """Index body and repeal evidence by administrative revision serial."""
    result = {}
    for corpus, identity, serial in state.records:
        if corpus in {"admrules", "admrules_repeal"}:
            result.setdefault(serial, set()).add((corpus, identity))
    return result


def _markers(message: bytes, key: str) -> list[bytes]:
    """Read exact metadata from a titled body or a metadata-only message."""
    message = message.replace(b"\r\n", b"\n")
    allowed = ("행정규칙ID", "행정규칙일련번호", "제개정구분", "제개정구분코드")
    metadata_line = re.compile(("^(?:" + "|".join(map(re.escape, allowed)) + r"):[^\n]*$").encode())
    lines = message.splitlines()
    if all(not line.strip() or metadata_line.fullmatch(line) for line in lines):
        body = message
    else:
        title, separator, body = message.partition(b"\n\n")
        if not separator or len(title.splitlines()) != 1 or metadata_line.fullmatch(title):
            return []
    return [value.strip(b" \t") for value in re.findall(
        ("^" + re.escape(key) + r":([^\n]*)$").encode(), body, re.M)]


_EXCLUSION_TITLE = "비현행 제외:".encode()
_EXCLUSION_KEY = "비현행 제외 행정규칙일련번호"


def _non_current_exclusion(message: bytes) -> bool:
    """Tell whether a message has the form of an old non-current exclusion.

    Upstream 9755036 to b23bf6c deleted a revision with 현행여부 N from HEAD
    with this message. Such a commit is not a repeal (user decision, #112).
    Only the message is read. An empty marker value counts as present.
    """
    if not message.startswith(_EXCLUSION_TITLE):
        return False
    serial = _markers(message, "행정규칙일련번호")
    return (len(serial) == 1 and _markers(message, _EXCLUSION_KEY) == serial
            and not _markers(message, "제개정구분") and not _markers(message, "제개정구분코드"))


def _repeal(commit: _Commit) -> tuple[str, str, bool] | None:
    if _non_current_exclusion(commit.message):
        return None
    values = {}
    for key in ("행정규칙ID", "행정규칙일련번호", "제개정구분", "제개정구분코드"):
        found = _markers(commit.message, key)
        if len(found) > 1:
            return None
        if len(found) == 1:
            values[key] = found[0].decode("utf-8")
    if not values.get("행정규칙일련번호"):
        return None
    values["행정규칙ID"] = _identity("admrules", values)
    code = values.get("제개정구분코드")
    explicit = code in {"200404", "200410"} if code else values.get("제개정구분") in {"폐지", "타법폐지"}
    return values["행정규칙ID"], values["행정규칙일련번호"], explicit


def _apply(commit: _Commit, paths: dict, counts: Counter, fields: dict, *, reverse=False, tracked=None):
    changes = reversed(commit.changes) if reverse else commit.changes
    for path, old, new in changes:
        if reverse:
            old, new = new, old
        if paths.get(path, _ZERO) != old:
            raise RuntimeError("Publication parent path differs from its delta")
        corpus = _corpus(path)
        identity_key = _KEYS[corpus][0]
        if old != _ZERO:
            identity = _identity(corpus, fields[old])
            counts[(corpus, identity)] -= 1
            if tracked is not None and corpus == "admrules" and identity in tracked:
                tracked[identity].remove(path)
        if new == _ZERO:
            paths.pop(path, None)
        else:
            paths[path] = new
            identity = _identity(corpus, fields[new])
            counts[(corpus, identity)] += 1
            if tracked is not None and corpus == "admrules" and identity in tracked:
                tracked[identity].add(path)


def _record(commit, fields, records, result_counts, parent_counts, parent_trees, deleted_identity=None, originals=None, repeal_sources=None, repeals=None):
    for path, _, new in commit.changes:
        if new == _ZERO:
            continue
        corpus = _corpus(path)
        identity_key, revision_key = _KEYS[corpus]
        values = fields[new]
        identity = _identity(corpus, values)
        if identity and values.get(revision_key):
            records.add((corpus, identity, str(values[revision_key])))
            if originals is not None and corpus == "admrules":
                revision = str(values[revision_key])
                markers = [_markers(commit.message, key) for key in (identity_key, revision_key)]
                expected_identity = str(values.get(identity_key) or "").encode()
                # Legacy messages (before upstream 1c6ae30) have no identity line.
                # The body front matter then supplies the identity.
                legacy = bool(expected_identity) and markers == [[], [revision.encode()]]
                if legacy or markers == [[expected_identity], [revision.encode()]]:
                    originals.setdefault((identity, revision), set()).add((path, new))
    repeal = _repeal(commit)
    if repeal is None:
        return
    identity, serial, explicit = repeal
    if result_counts.get(("admrules", identity), 0):
        return
    prior = [counts.get(("admrules", identity), 0) for counts in parent_counts] or [0]
    empty = not commit.changed and all(tree == commit.tree for tree in parent_trees) and not any(prior)
    deleted = any(prior) and any(old != _ZERO and new == _ZERO
                                and _identity("admrules", fields[old]) == identity
                                for path, old, new in commit.changes if _corpus(path) == "admrules")
    if deleted_identity is not None:
        deleted = deleted_identity
    if empty or deleted:
        records.add(("admrules_repeal", identity, serial))
        if repeals is not None:
            dates = repeals.setdefault(identity, {})
            dates[serial] = max(commit.date, dates.get(serial, ""))
        if repeal_sources is not None:
            raw = tuple(tuple(_markers(commit.message, key)) for key in
                        ("행정규칙ID", "제개정구분", "제개정구분코드"))
            repeal_sources.setdefault((identity, serial), set()).add(raw)
        if explicit:
            records.add(("admrules", identity, serial))


@dataclass
class _State:
    tip: str
    records: set
    fields: dict
    paths: dict
    counts: Counter
    tree: str
    originals: dict = field(default_factory=dict)
    repeal_sources: dict = field(default_factory=dict)
    # The author date of each repeal commit, by identity and serial. It is the issue date, but not before 1970.
    repeals: dict = field(default_factory=dict)


def _publications(repo: str, tip: str) -> _State:
    if not tip:
        return _State("", set(), {}, {}, Counter(), "4b825dc642cb6eb9a060e54bf8d69288fbee4904")
    commits = _read_commits(repo, tip)
    fields = {}
    _read_fields(repo, commits, fields)
    children = defaultdict(list)
    needed = defaultdict(set)
    for commit in commits.values():
        children[commit.parents[0] if commit.parents else ""].append(commit.oid)
        repeal = _repeal(commit)
        if repeal:
            for oid in [commit.oid, *commit.parents]:
                needed[oid].add(("admrules", repeal[0]))
    # Track only identities requested by the first traversal. Leave unmarked histories alone.
    tracked = {identity: set() for keys in needed.values() for _, identity in keys} if needed else None
    saved_counts = {}
    parent_paths = {}
    paths, counts, records = {}, Counter(), set()
    head_paths, head_counts = {}, Counter()
    stack = [(oid, False) for oid in children[""]]
    while stack:
        oid, leave = stack.pop()
        commit = commits[oid]
        if leave:
            _apply(commit, paths, counts, fields, reverse=True, tracked=tracked)
            continue
        _apply(commit, paths, counts, fields, tracked=tracked)
        saved_counts[oid] = {key: counts[key] for key in needed.get(oid, ())}
        if tracked is not None and oid in needed:
            # Each parent keeps its own paths after the traversal reverses its changes.
            parent_paths[oid] = {identity: tracked[identity].copy() for _, identity in needed[oid]}
        if oid == tip:
            head_paths, head_counts = dict(paths), counts.copy()
        stack.append((oid, True))
        stack.extend((child, False) for child in children[oid])
    del tracked
    deleted = {}
    stack = [(oid, False) for oid in children[""]]
    while stack:
        oid, leave = stack.pop()
        commit = commits[oid]
        _apply(commit, paths, counts, fields, reverse=leave)
        if leave:
            continue
        repeal = _repeal(commit)
        if repeal:
            identity = repeal[0]
            deleted[oid] = any(path not in paths for parent in commit.parents
                               for path in parent_paths[parent].get(identity, ()))
        stack.append((oid, True))
        stack.extend((child, False) for child in children[oid])
    empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    originals = {}
    repeal_sources = {}
    repeals = {}
    for commit in commits.values():
        _record(commit, fields, records, saved_counts[commit.oid],
                [saved_counts[parent] for parent in commit.parents],
                [commits[parent].tree for parent in commit.parents] or [empty_tree], deleted.get(commit.oid), originals, repeal_sources, repeals)
    return _State(tip, records, fields, head_paths, head_counts, commits[tip].tree, originals, repeal_sources, repeals)


_SESSION_RECORDS = {}


def remember_commit(repo: Path, previous: str, paths: list[Path], message: str = "") -> None:
    key = str(Path(repo).resolve())
    state = _SESSION_RECORDS.get(key)
    if state is None or state.tip != previous:
        return
    tip = source_tip(repo)
    commits = _read_commits(key, tip, single=True)
    commit = commits[tip]
    if commit.parents != ([previous] if previous else []):
        _SESSION_RECORDS.pop(key, None)
        return
    _read_fields(key, commits, state.fields)
    repeal = _repeal(commit)
    prior = {("admrules", repeal[0]): state.counts[("admrules", repeal[0])]} if repeal else {}
    _apply(commit, state.paths, state.counts, state.fields)
    _record(commit, state.fields, state.records, state.counts, [prior] if previous else [], [state.tree], originals=state.originals, repeal_sources=state.repeal_sources, repeals=state.repeals)
    state.tip, state.tree = tip, commit.tree


def discard_state(repo: Path) -> None:
    """Release only this checkout's cached publication evidence."""
    _SESSION_RECORDS.pop(str(Path(repo).resolve()), None)


def publication_state(repo: Path) -> _State:
    """Return the shared publication evidence for the current HEAD."""
    key = str(Path(repo).resolve())
    tip = source_tip(repo)
    state = _SESSION_RECORDS.get(key)
    if state is None or state.tip != tip:
        # Drop the stale copy first, so a rebuild does not hold two states.
        _SESSION_RECORDS.pop(key, None)
        state = None
        try:
            state = _publications(key, tip)
        except Exception as exc:
            raise PublicationReadError("Cannot read publication evidence") from exc
        _SESSION_RECORDS[key] = state
    return state


def hand_over_state(source: Path, target: Path) -> None:
    """Move the cached evidence to a checkout at the same tip.

    The source loses its cache, so the process keeps one copy. A target at
    another tip gets nothing and reads its own evidence later.
    """
    state = _SESSION_RECORDS.pop(str(Path(source).resolve()), None)
    if state is not None and state.tip == source_tip(target):
        _SESSION_RECORDS[str(Path(target).resolve())] = state


def published(repo: Path, corpus: str, identity: str, revision: str) -> bool:
    return (corpus, str(identity), str(revision)) in publication_state(repo).records
