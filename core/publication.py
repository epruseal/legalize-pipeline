"""Read actual document publications from one fixed branch history."""
from functools import lru_cache
from pathlib import Path
import re
import subprocess

import yaml


def document_fields(raw: bytes) -> dict:
    if not raw.startswith(b"---\n"):
        return {}
    front, separator, _ = raw[4:].partition(b"\n---\n")
    if not separator:
        return {}
    try:
        value = yaml.safe_load(front.decode("utf-8"))
    except (UnicodeError, yaml.YAMLError):
        return {}
    return value if isinstance(value, dict) else {}


def source_tip(repo: Path) -> str:
    if not (Path(repo) / ".git").exists():
        return ""
    result = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"], capture_output=True)
    return result.stdout.decode().strip() if result.returncode == 0 else ""


@lru_cache(maxsize=4)
def _publications(repo: str, tip: str) -> tuple[frozenset, frozenset]:
    if not tip:
        return frozenset(), frozenset()
    process = subprocess.Popen(["git", "-C", repo, "log", "--root", "--raw", "-z", "--no-renames", "--no-abbrev",
                                "--format=%x00%H%x00%B%x00", tip], stdout=subprocess.PIPE)
    blobs = set()
    deletions = set()
    blob_corpora = {}
    repeal_records = set()
    repeal_deletions = []
    message = b""
    current_changes = []
    current_removed = []

    def finish():
        fields = {}
        for key in ("행정규칙ID", "행정규칙일련번호", "제개정구분", "제개정구분코드"):
            found = re.findall(("^" + key + r": ([^\n]*)$").encode(), message, re.M)
            if len(found) == 1:
                fields[key] = found[0].decode("utf-8")
        if fields.get("행정규칙ID") and fields.get("행정규칙일련번호"):
            if not current_changes or all(status == b"D" for status in current_changes):
                key = ("admrules_repeal", fields["행정규칙ID"], fields["행정규칙일련번호"])
                explicit = fields.get("제개정구분코드") in {"200404", "200410"} or fields.get("제개정구분") in {"폐지", "타법폐지"}
                if current_changes:
                    repeal_deletions.append((key, tuple(current_removed), explicit))
                else:
                    repeal_records.add(key)
                    if explicit:
                        repeal_records.add(("admrules", *key[1:]))
    def tokens():
        pending = b""
        while True:
            chunk = process.stdout.read(65536)
            if not chunk:
                if pending:
                    raise RuntimeError("Truncated publication token")
                return
            parts = (pending + chunk).split(b"\0")
            pending = parts.pop()
            yield from parts

    reader = iter(tokens())
    try:
        for token in reader:
            token = token.lstrip(b"\n")
            if not token:
                continue
            if re.fullmatch(rb"[0-9a-f]{40}", token):
                finish()
                message = next(reader)
                current_changes = []
                current_removed = []
                continue
            match = re.fullmatch(rb":\d+ \d+ ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])[0-9]*", token)
            if not match:
                raise RuntimeError("Invalid publication change record")
            old, new, status = match.groups()
            path = next(reader)
            current_changes.append(status)
            corpus = "laws" if path.startswith(b"kr/") and path.endswith(b".md") else "admrules" if path.endswith("/본문.md".encode()) else None
            if corpus is None:
                continue
            if new != b"0" * 40:
                blobs.add(new)
                blob_corpora.setdefault(new, set()).add(corpus)
            if status == b"D":
                deletions.add(old)
                if corpus == "admrules":
                    current_removed.append(old)
        finish()
        if process.wait():
            raise RuntimeError("Publication history read failed")
    finally:
        process.stdout.close()
        if process.poll() is None:
            process.terminate()
            process.wait()
    records = set(repeal_records)
    removed = set()
    deleted_identities = {}
    batch = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        for oid in sorted(blobs | deletions):
            batch.stdin.write(oid + b"\n")
            batch.stdin.flush()
            header = batch.stdout.readline().split()
            if len(header) != 3 or header[1] != b"blob":
                raise RuntimeError("Publication object is not a blob")
            size = int(header[2])
            raw = batch.stdout.read(size)
            if len(raw) != size or batch.stdout.read(1) != b"\n":
                raise RuntimeError("Truncated publication object")
            fields = document_fields(raw)
            if oid in deletions:
                deleted_identities[oid] = str(fields.get("행정규칙ID") or "")
            for corpus, identity, revision in (("laws", "법령ID", "법령MST"),
                                                ("admrules", "행정규칙ID", "행정규칙일련번호")):
                if corpus in blob_corpora.get(oid, set()) and fields.get(identity) and fields.get(revision):
                    key = (corpus, str(fields[identity]), str(fields[revision]))
                    if oid in blobs:
                        records.add(key)
                    if oid in deletions:
                        removed.add(key)
        batch.stdin.close()
        if batch.wait():
            raise RuntimeError("Publication object read failed")
    finally:
        batch.stdout.close()
        if not batch.stdin.closed:
            batch.stdin.close()
        if batch.poll() is None:
            batch.terminate()
            batch.wait()
    for key, deleted, explicit in repeal_deletions:
        if deleted and all(deleted_identities.get(oid) == key[1] for oid in deleted):
            records.add(key)
            if explicit:
                records.add(("admrules", *key[1:]))
    return frozenset(records), frozenset(removed)


_SESSION_RECORDS = {}


def remember_commit(repo: Path, previous: str, paths: list[Path], message: str = "") -> None:
    key = str(Path(repo).resolve())
    cached = _SESSION_RECORDS.get(key)
    if cached is None or cached[0] != previous:
        return
    records = set(cached[1])
    for path in paths:
        absolute = path if path.is_absolute() else Path(repo) / path
        if not absolute.is_file():
            continue
        relative = absolute.relative_to(Path(repo))
        raw_path = relative.as_posix().encode()
        committed = subprocess.run(["git", "-C", str(repo), "show", "HEAD:" + relative.as_posix()], capture_output=True)
        if committed.returncode:
            raise RuntimeError("Committed publication path is absent")
        fields = document_fields(committed.stdout)
        for corpus, identity, revision in (("laws", "법령ID", "법령MST"),
                                           ("admrules", "행정규칙ID", "행정규칙일련번호")):
            document_path = raw_path.startswith(b"kr/") and raw_path.endswith(b".md") if corpus == "laws" else raw_path.endswith("/본문.md".encode())
            if document_path and fields.get(identity) and fields.get(revision):
                records.add((corpus, str(fields[identity]), str(fields[revision])))
    fields = dict(re.findall(r"^(행정규칙ID|행정규칙일련번호|제개정구분|제개정구분코드): (.*)$", message, re.M))
    if fields.get("제개정구분코드") in {"200404", "200410"} or fields.get("제개정구분") in {"폐지", "타법폐지"}:
        if fields.get("행정규칙ID") and fields.get("행정규칙일련번호"):
            records.add(("admrules", fields["행정규칙ID"], fields["행정규칙일련번호"]))
            records.add(("admrules_repeal", fields["행정규칙ID"], fields["행정규칙일련번호"]))
    _SESSION_RECORDS[key] = (source_tip(repo), frozenset(records))


def published(repo: Path, corpus: str, identity: str, revision: str) -> bool:
    tip = source_tip(repo)
    key = str(Path(repo).resolve())
    cached = _SESSION_RECORDS.get(key)
    if cached is None or cached[0] != tip:
        records, _ = _publications(key, tip)
        cached = (tip, records)
        _SESSION_RECORDS[key] = cached
    return (corpus, str(identity), str(revision)) in cached[1]
