"""Insert approved revisions into a native Git export stream.

The caller supplies a separate repository with the original objects and refs.
This module does not change source refs or resolve unsupported path intervals.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import BinaryIO

import yaml

_OID = re.compile(r"[0-9a-f]{40}")
_MARK = re.compile(rb"mark :([0-9]+)\n")
_MAX_RECORD = 16 * 1024 * 1024
_INSERT_MARK = 10**15


class RecoveryInputError(ValueError):
    """An export or insertion breaks the supported recovery contract."""


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def _path_token(path: str) -> bytes:
    raw = path.encode("utf-8")
    if not raw or raw.startswith(b"/") or any(part in {b"", b".", b".."} for part in raw.split(b"/")):
        raise RecoveryInputError("Invalid repository path")
    if any(byte < 32 or byte == 127 for byte in raw):
        raise RecoveryInputError("Control characters in repository path")
    # Git quotes non-ASCII path bytes with octal escapes under core.quotePath=true.
    if any(byte >= 127 or byte in b' "\\' for byte in raw):
        quoted = bytearray(b'"')
        for byte in raw:
            if byte >= 127:
                quoted.extend(f"\\{byte:03o}".encode())
            elif byte in b'"\\':
                quoted.extend(b"\\" + bytes([byte]))
            else:
                quoted.append(byte)
        return bytes(quoted) + b'"'
    return raw


def _read_record(stream: BinaryIO) -> list[bytes] | None:
    lines = []
    size = 0
    while True:
        line = stream.readline(_MAX_RECORD + 1)
        if not line:
            if lines:
                raise RecoveryInputError("Truncated export record")
            return None
        size += len(line)
        if size > _MAX_RECORD or not line.endswith(b"\n"):
            raise RecoveryInputError("Oversized or incomplete export record")
        lines.append(line)
        if line.startswith(b"data "):
            value = line[5:-1]
            if not value.isdigit():
                raise RecoveryInputError("Unsupported data length")
            length = int(value)
            if length > _MAX_RECORD - size:
                raise RecoveryInputError("Oversized export data")
            raw = stream.read(length)
            if len(raw) != length:
                raise RecoveryInputError("Truncated export data")
            lines.append(raw)
            size += length
        elif line == b"\n":
            return lines


def _commands(record: list[bytes]):
    payload = False
    for index, line in enumerate(record):
        if payload:
            payload = False
            continue
        yield index, line
        payload = line.startswith(b"data ")


def _raw_path(token: bytes) -> bytes:
    if not token.startswith(b'"'):
        return token
    if not token.endswith(b'"'):
        raise RecoveryInputError("Incomplete quoted path")
    raw = bytearray()
    cursor = 1
    escapes = {ord('a'): 7, ord('b'): 8, ord('t'): 9, ord('n'): 10,
               ord('v'): 11, ord('f'): 12, ord('r'): 13, ord('"'): 34, ord('\\'): 92}
    while cursor < len(token) - 1:
        byte = token[cursor]
        cursor += 1
        if byte == 92:
            if cursor >= len(token) - 1:
                raise RecoveryInputError("Incomplete path escape")
            byte = token[cursor]
            if 48 <= byte <= 55:
                digits = token[cursor:cursor + 3]
                if len(digits) != 3 or any(x < 48 or x > 55 for x in digits) or int(digits, 8) > 255:
                    raise RecoveryInputError("Invalid octal path escape")
                raw.append(int(digits, 8))
                cursor += 3
                continue
            if byte not in escapes:
                raise RecoveryInputError("Unsupported path escape")
            byte = escapes[byte]
            cursor += 1
        raw.append(byte)
    return bytes(raw)


def _file_command(line: bytes) -> tuple[bytes, bytes | None]:
    if line.startswith(b"D "):
        token, blob = line[2:-1], None
    else:
        parts = line[:-1].split(b" ", 3)
        if len(parts) != 4 or parts[1] not in {b"100644", b"100755", b"120000", b"160000"}:
            raise RecoveryInputError("Unsupported file mode")
        if not re.fullmatch(rb"[0-9a-f]{40}", parts[2]):
            raise RecoveryInputError("Invalid file object")
        token, blob = parts[3], parts[2]
    path = _raw_path(token)
    if not path or path.startswith(b"/") or any(p in {b"", b".", b".."} for p in path.split(b"/")):
        raise RecoveryInputError("Invalid export path")
    return path, blob


def _conflicts(left: bytes, right: bytes) -> bool:
    return left == right or left.startswith(right + b"/") or right.startswith(left + b"/")


def _fields(record: list[bytes]) -> tuple[str, int, bytes | None]:
    oid = None
    mark = None
    parent = None
    seen = set()
    for _, line in _commands(record):
        field = line.split(b" ", 1)[0]
        if field in {b"original-oid", b"mark", b"from", b"committer", b"author", b"data"}:
            if field in seen:
                raise RecoveryInputError("Repeated commit field")
            seen.add(field)
        if line.startswith(b"data "):
            pass
        elif line.startswith(b"original-oid "):
            oid = line[13:].strip().decode("ascii")
        elif _MARK.fullmatch(line):
            mark = int(_MARK.fullmatch(line)[1])
        elif line.startswith(b"from "):
            parent = line
        elif line.startswith(b"merge "):
            raise RecoveryInputError("Merge commits require a separate recovery plan")
        elif line.startswith((b"M ", b"D ")):
            _file_command(line)
        elif line.startswith((b"commit ", b"author ", b"committer ", b"encoding ")) or line == b"\n":
            pass
        else:
            raise RecoveryInputError("Unsupported export command")
    if oid is None or not _OID.fullmatch(oid) or mark is None or not 0 < mark < _INSERT_MARK or not {b"committer", b"data"} <= seen:
        raise RecoveryInputError("Missing or invalid original commit identity")
    return oid, mark, parent


def _restoration(item: dict, path: bytes) -> bytes:
    if item["restore_blob"] is None:
        return b"D " + path + b"\n"
    return b"M 100644 " + item["restore_blob"].encode() + b" " + path + b"\n"


def _insertion(ref: bytes, mark: int, parent: bytes, item: dict) -> list[bytes]:
    for field in ("author", "committer"):
        if not isinstance(item[field], str) or any(ord(char) < 32 or ord(char) == 127 for char in item[field]) or not re.fullmatch(r"[^\n\r<>]+ <[^\n\r<>]+> -?[0-9]+ [+-][0-9]{4}", item[field]):
            raise RecoveryInputError("Invalid insertion identity")
    message = item["message"].encode("utf-8")
    if not message.endswith(b"\n"):
        message += b"\n"
    return [b"commit " + ref + b"\n", f"mark :{mark}\n".encode(),
            b"author " + item["author"].encode() + b"\n",
            b"committer " + item["committer"].encode() + b"\n",
            f"data {len(message)}\n".encode(), message, parent,
            b"M 100644 " + item["blob"].encode() + b" " + _path_token(item["path"]) + b"\n", b"\n"]


def rewrite(stream: BinaryIO, output: BinaryIO, insertions: list[dict], ref: str,
            expected_commits: list[tuple[str, list[str]]] | None = None) -> dict[str, int]:
    """Copy native deltas and insert revisions at approved linear parent edges."""
    pending = {item["before"]: item for item in insertions}
    active: dict[bytes, dict] = {}
    if len(pending) != len(insertions):
        raise RecoveryInputError("Multiple insertions at one edge require a combined plan")
    encoded_ref = ref.encode("ascii")
    if not ref.startswith("refs/heads/") or subprocess.run(
            ["git", "check-ref-format", ref], capture_output=True).returncode:
        raise RecoveryInputError("Invalid output branch")
    marks: dict[str, int] = {}
    seen_marks = set()
    originals = []
    previous = None
    counter = 0
    while True:
        # fast-export emits reset without a record delimiter before its first commit.
        line = stream.readline(_MAX_RECORD + 1)
        if not line:
            break
        if line == b"reset " + encoded_ref + b"\n" and previous is None:
            output.write(line)
            continue
        if line != b"commit " + encoded_ref + b"\n":
            raise RecoveryInputError("Unexpected export ref or command")
        record = _read_record(stream)
        if record is None:
            raise RecoveryInputError("Missing commit record")
        record.insert(0, line)
        oid, mark, parent = _fields(record)
        if previous is not None and parent != f"from :{previous}\n".encode():
            raise RecoveryInputError("Export is not one linear ancestry")
        if previous is None and parent is not None:
            raise RecoveryInputError("Export omits its root ancestry")
        if mark in seen_marks or oid in marks:
            raise RecoveryInputError("Repeated original mark or commit")
        seen_marks.add(mark)
        originals.append((oid, [] if previous is None else [next(reversed(marks))]))
        insertion = pending.pop(oid, None)
        if insertion is not None:
            path = insertion["path"].encode("utf-8")
            if any(_conflicts(path, other) for other in active):
                raise RecoveryInputError("Overlapping insertion intervals")
            active[path] = insertion
            expected = marks.get(insertion["parent"])
            if expected is None or parent != f"from :{expected}\n".encode():
                raise RecoveryInputError("Insertion parent differs from approved edge")
        for _, command in _commands(record):
            if command.startswith((b"M ", b"D ")):
                path, blob = _file_command(command)
                for protected, item in list(active.items()):
                    if not _conflicts(path, protected):
                        continue
                    correct = path == protected and oid == item["restore"]
                    correct = correct and blob == (None if item["restore_blob"] is None else item["restore_blob"].encode())
                    correct = correct and (blob is None or command.startswith(b"M 100644 "))
                    if not correct:
                        raise RecoveryInputError("Insertion interval has an unapproved path change")
                    del active[protected]
        if any(item["restore"] == oid for item in active.values()):
            raise RecoveryInputError("Approved restoration lacks its path change")
        if insertion is not None:
            counter += 1
            for part in _insertion(encoded_ref, _INSERT_MARK + counter, parent, insertion):
                output.write(part)
            index = next(index for index, command in _commands(record) if command.startswith(b"from "))
            record[index] = f"from :{_INSERT_MARK + counter}\n".encode()
        for part in record:
            output.write(part)
        if oid in marks:
            raise RecoveryInputError("Repeated original commit")
        marks[oid] = mark
        previous = mark
    if pending or active:
        raise RecoveryInputError("Approved insertion or restoration edge is absent")
    if expected_commits is not None and originals != expected_commits:
        raise RecoveryInputError("Export differs from complete fixed ancestry")
    return marks


def _identity(raw: bytes, corpus: str) -> tuple[str, str]:
    text = raw.decode("utf-8")
    if not text.startswith("---\n"):
        raise RecoveryInputError("Recovery body lacks frontmatter")
    frontmatter, separator, _ = text[4:].partition("\n---\n")
    if not separator:
        raise RecoveryInputError("Recovery frontmatter lacks its closing delimiter")
    fields = yaml.safe_load(frontmatter)
    if not isinstance(fields, dict):
        raise RecoveryInputError("Recovery frontmatter is not an object")
    keys = {"laws": ("법령ID", "법령MST"), "admrules": ("행정규칙ID", "행정규칙일련번호")}
    identity, revision = keys[corpus]
    values = fields.get(identity), fields.get(revision)
    if any(value is None or not str(value).strip() for value in values):
        raise RecoveryInputError("Recovery frontmatter lacks required identity fields")
    return tuple(str(value) for value in values)


def validate_plan(repo: Path, items: list[dict]) -> None:
    """Check exact source edges and same-path restoration before stream writes."""
    for item in items:
        for key in ("before", "parent", "restore", "blob", "restore_blob"):
            if key == "restore_blob" and item[key] is None:
                continue
            if not _OID.fullmatch(item[key]):
                raise RecoveryInputError("Invalid insertion object")
        path = item["path"]
        _path_token(path)
        parents = _git(repo, "show", "-s", "--format=%P", item["before"]).decode().split()
        if parents != [item["parent"]]:
            raise RecoveryInputError("Insertion edge does not match source")
        blob = _git(repo, "cat-file", "-t", item["blob"]).strip()
        if blob != b"blob":
            raise RecoveryInputError("Insertion content is not a blob")
        if item.get("corpus") not in {"laws", "admrules"}:
            raise RecoveryInputError("Unsupported corpus")
        identity = str(item["identity"])
        if _identity(_git(repo, "cat-file", "blob", item["blob"]), item["corpus"]) != (identity, str(item["revision"])):
            raise RecoveryInputError("Insertion body differs from approved identity")
        parent_tree = _git(repo, "rev-parse", item["parent"] + "^{tree}").strip().decode()
        if parent_tree != item["parent_tree"] or not _OID.fullmatch(item["parent_tree"]):
            raise RecoveryInputError("Source parent tree differs from approved inventory")
        if (item["parent_identity_paths"] not in ([], [path])
                or item["restore_identity_paths"] != ([] if item["restore_blob"] is None else [path])):
            raise RecoveryInputError("Identity path interval is not one approved path")
        for prefix in ["/".join(path.split("/")[:end]) for end in range(1, len(path.split("/")) + 1)]:
            kind = subprocess.run(["git", "-C", str(repo), "cat-file", "-t", item["parent"] + ":" + prefix], capture_output=True)
            if kind.returncode == 0 and ((prefix != path and kind.stdout.strip() != b"tree")
                                         or (prefix == path and kind.stdout.strip() != b"blob")):
                raise RecoveryInputError("Insertion path conflicts with a parent file or directory")
        previous = subprocess.run(["git", "-C", str(repo), "show", item["parent"] + ":" + path], capture_output=True)
        if previous.returncode == 0:
            if item["parent_identity_paths"] != [path] or _identity(previous.stdout, item["corpus"])[0] != identity:
                raise RecoveryInputError("Insertion path belongs to another identity")
        elif item["parent_identity_paths"]:
            raise RecoveryInputError("Approved parent identity path is absent")
        if item["restore_blob"] is not None:
            restored = _git(repo, "cat-file", "blob", item["restore_blob"])
            if _identity(restored, item["corpus"])[0] != identity:
                raise RecoveryInputError("Restoration belongs to another identity")
            actual = _git(repo, "rev-parse", item["restore"] + ":" + path).strip().decode()
            if actual != item["restore_blob"]:
                raise RecoveryInputError("Restoration path differs from approved blob")
        elif subprocess.run(["git", "-C", str(repo), "cat-file", "-e", item["restore"] + ":" + path], capture_output=True).returncode == 0:
            raise RecoveryInputError("Approved deletion still has a body")
        # The export pass checks intervening path changes without a second history traversal.
        if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", item["before"], item["restore"]],
                          capture_output=True).returncode:
            raise RecoveryInputError("Restoration is not downstream of insertion")


def verify_witnesses(repo: Path, witnesses: BinaryIO, commit_marks: dict[str, int],
                     imported_marks: dict[str, str], source_head: str) -> int:
    """Compare indexed bodies at their mapped publication commit and exact path."""
    checked = 0
    for line in witnesses:
        item = json.loads(line)
        source = source_head if item["witness"] == "HEAD" else item["witness"]
        if source not in commit_marks:
            raise RecoveryInputError("Witness has no mapped recovery commit")
        target = imported_marks[":" + str(commit_marks[source])]
        try:
            actual = _git(repo, "rev-parse", target + ":" + item["path"]).strip().decode()
        except subprocess.CalledProcessError as exc:
            raise RecoveryInputError("Mapped witness path is absent") from exc
        if actual != item["blob_oid"]:
            raise RecoveryInputError("Mapped witness path differs from original blob")
        content = _git(repo, "cat-file", "blob", actual)
        if "sha256" in item and hashlib.sha256(content).hexdigest() != item["sha256"]:
            raise RecoveryInputError("Mapped witness SHA256 differs from indexed body")
        identity, revision = _identity(content, item["corpus"])
        if (identity, revision) != (str(item["identity"]), str(item["revision"])):
            raise RecoveryInputError("Mapped witness identity differs from indexed body")
        checked += 1
    return checked


def main() -> None:
    parser = argparse.ArgumentParser(description="Rewrite a fixed native Git export into a separate recovery stream")
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--mapping", type=Path, required=True)
    parser.add_argument("--ref", default="refs/heads/recovered")
    parser.add_argument("--source-tip", required=True)
    args = parser.parse_args()
    inputs = {args.input.resolve(), args.plan.resolve()}
    outputs = [args.output.resolve(), args.mapping.resolve()]
    if len(set(outputs)) != 2 or any(path in inputs or path.exists() for path in outputs):
        raise RecoveryInputError("Output exists or overlaps another input or output")
    if not _OID.fullmatch(args.source_tip) or _git(args.repo, "rev-parse", "HEAD").strip().decode() != args.source_tip:
        raise RecoveryInputError("Source HEAD differs from fixed tip")
    ancestry = [line.split() for line in _git(args.repo, "rev-list", "--parents", "--reverse", args.source_tip).decode().splitlines()]
    expected = [(parts[0], parts[1:]) for parts in ancestry]
    items = json.loads(args.plan.read_text())
    validate_plan(args.repo, items)
    temporary = []
    published = []
    try:
        for path in outputs:
            fd, name = tempfile.mkstemp(prefix=".recovery-", dir=path.parent)
            os.close(fd)
            temporary.append(Path(name))
        with args.input.open("rb") as source, temporary[0].open("wb") as target:
            mapping = rewrite(source, target, items, args.ref, expected)
            target.flush()
            os.fsync(target.fileno())
        with temporary[1].open("w") as target:
            json.dump(mapping, target, sort_keys=True)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
        if _git(args.repo, "rev-parse", "HEAD").strip().decode() != args.source_tip:
            raise RecoveryInputError("Source HEAD changed")
        for temp, path in zip(temporary, outputs):
            os.link(temp, path)
            published.append((path, temp.stat().st_ino))
    except BaseException:
        for path, inode in published:
            if path.exists() and path.stat().st_ino == inode:
                path.unlink()
        raise
    finally:
        for temp in temporary:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
