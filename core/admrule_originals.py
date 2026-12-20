"""First published administrative rule XML for effective-date builds.

The fetchers download a detail again and replace the cached bytes. A published source can thus
differ from its ``copy_id`` (the SHA-256 of the bytes that the baseline build read) only by the
value of ``AdmRulService/행정규칙기본정보/현행여부``. ``original_candidate`` finds such a change and
returns the original bytes. ``OriginalStore`` keeps the original bytes by ``copy_id``, so that the
incremental update and a full rebuild read the same input as the baseline build.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import xml.parsers.expat as expat

LIMIT = 16 * 1024 * 1024
ROOT = "AdmRulService"
INFO = "행정규칙기본정보"
FIELD = "현행여부"
_OPEN = f"<{FIELD}>".encode()
_CLOSE = f"</{FIELD}>".encode()
_DIGEST = re.compile(r"[0-9a-f]{64}")


class OriginalStoreError(Exception):
    """The original store is missing a file or holds a wrong file."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _status_offset(data: bytes) -> int | None:
    """Return the byte offset of the one status value at the fixed path, or None.

    The value must be the single character Y or N in a plain element without attributes. Any
    other element with the same local name, a second information element, a document type
    declaration, or a parse error gives None.
    """
    parser = expat.ParserCreate(namespace_separator="|")
    stack = []
    info_seen = False
    offset = None

    def reject(*args):
        raise ValueError("ambiguous detail")

    def start(name, attrs):
        nonlocal info_seen, offset
        local = name.rsplit("|", 1)[-1]
        if not stack and name != ROOT:
            reject()
        if local == INFO:
            if info_seen or name != INFO or stack != [ROOT]:
                reject()
            info_seen = True
        if local == FIELD:
            if name != FIELD or stack != [ROOT, INFO] or offset is not None or attrs:
                reject()
            # Expat reports the byte offset of the start tag in the input bytes.
            at = parser.CurrentByteIndex
            if not any(data.startswith(_OPEN + value + _CLOSE, at) for value in (b"Y", b"N")):
                reject()
            offset = at + len(_OPEN)
        stack.append(name)

    parser.StartDoctypeDeclHandler = reject
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda name: stack.pop()
    try:
        parser.Parse(data, True)
    except (expat.ExpatError, ValueError, LookupError):
        return None
    finally:
        # The handlers refer to the parser and to ``data``. Break that cycle, so that each file
        # is freed at once and the memory stays one file also for many observed sources.
        parser.StartDoctypeDeclHandler = parser.StartElementHandler = parser.EndElementHandler = None
    return offset


def original_candidate(received: bytes, copy_id: str) -> bytes | None:
    """Return the original bytes when ``received`` differs from them only by the status value.

    The candidate replaces the one status byte with the other value (Y and N in both directions).
    It counts only when its SHA-256 equals ``copy_id``. Every other difference gives None.
    """
    if len(received) > LIMIT or not _DIGEST.fullmatch(copy_id) or _sha256(received) == copy_id:
        return None
    offset = _status_offset(received)
    if offset is None:
        return None
    other = b"N" if received[offset:offset + 1] == b"Y" else b"Y"
    candidate = received[:offset] + other + received[offset + 1:]
    return candidate if _sha256(candidate) == copy_id else None


def _fsync_folder(folder: Path) -> None:
    handle = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


class OriginalStore:
    """Content-addressed files ``<copy_id>.xml`` in one real folder.

    Only the effective-date update writes here. A file is never replaced. A stat memo in the work
    folder keeps the SHA-256 of each checked file, and a file with other stat fields is hashed again.
    """

    def __init__(self, root: Path, memo: Path):
        self.root = root
        self.memo_path = memo
        try:
            self.memo = json.loads(memo.read_bytes())
            if not isinstance(self.memo, dict):
                self.memo = {}
        except (OSError, ValueError):
            self.memo = {}
        self.fresh = {}
        self.hashed = 0

    def path(self, copy_id: str) -> Path:
        if not _DIGEST.fullmatch(copy_id):
            raise OriginalStoreError("An original store key is not a SHA-256")
        return self.root / f"{copy_id}.xml"

    def _checked(self, copy_id: str) -> bool:
        """Return True for a regular file with the right content, False for no file."""
        path = self.path(copy_id)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise OriginalStoreError(f"Cannot read the original store file {copy_id}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise OriginalStoreError(f"The original store file {copy_id} is not a regular file")
        if info.st_nlink != 1:
            # A second name (for example a cache file) could change the stored bytes in place.
            raise OriginalStoreError(f"The original store file {copy_id} has another hard link")
        fields = [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino]
        known = self.fresh.get(copy_id) or self.memo.get(copy_id)
        if known != fields:
            try:
                digest = _sha256(path.read_bytes())
            except OSError as exc:
                raise OriginalStoreError(f"Cannot read the original store file {copy_id}") from exc
            self.hashed += 1
            if digest != copy_id:
                raise OriginalStoreError(f"The original store file {copy_id} is damaged")
        self.fresh[copy_id] = fields
        return True

    def has(self, copy_id: str) -> bool:
        return self._checked(copy_id)

    def require(self, copy_ids) -> None:
        """Check every named file. A missing file needs ``--restore-originals``."""
        for copy_id in sorted(set(copy_ids)):
            if not self._checked(copy_id):
                raise OriginalStoreError(f"The original store has no file {copy_id}; "
                                         "run with --restore-originals")

    def install(self, items: dict) -> int:
        """Add ``copy_id -> source file`` items. Return the count of new files.

        Every existing name is checked first, so a damaged name refuses the call before any new
        file. Then each source file is read alone (memory stays one file), its SHA-256 is checked,
        and it goes to a temporary file in the store with an fsync and gets a hard link to its final
        name. A hard link never replaces a file. The folder always gets an fsync at the end, also when
        every file exists: an earlier failed run can have linked a file without the folder fsync.
        """
        missing = [copy_id for copy_id in sorted(items) if not self._checked(copy_id)]
        added = 0
        for copy_id in missing:
            try:
                data = Path(items[copy_id]).read_bytes()
            except OSError as exc:
                raise OriginalStoreError(f"Cannot read the original bytes for {copy_id}") from exc
            if _sha256(data) != copy_id:
                raise OriginalStoreError(f"The original bytes for {copy_id} have another SHA-256")
            handle, name = tempfile.mkstemp(prefix="tmp_original_", dir=self.root)
            try:
                with os.fdopen(handle, "wb") as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(name, 0o444)
                try:
                    os.link(name, self.path(copy_id))
                    added += 1
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise OriginalStoreError("The original store does not support hard links") from exc
            finally:
                Path(name).unlink(missing_ok=True)
            # A file that another writer linked first must be right too.
            if not self._checked(copy_id):
                raise OriginalStoreError(f"The original store file {copy_id} disappeared")
        try:
            _fsync_folder(self.root)
        except OSError as exc:
            raise OriginalStoreError("Cannot synchronize the original store folder") from exc
        return added

    def save(self) -> None:
        from .atomic_io import atomic_write_bytes

        atomic_write_bytes(self.memo_path, json.dumps(self.fresh, sort_keys=True).encode())
