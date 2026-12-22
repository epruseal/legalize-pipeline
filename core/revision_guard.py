"""Change the files of one document revision completely, or not at all (#141, #161).

A collector changes the work tree before it commits, and the next run reads the documents from the work tree.
A change without its commit thus hides a document that HEAD still has.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import subprocess

from .atomic_io import atomic_write_bytes
from .git_engine import _LITERAL_PATHS
from .process_status import exit_status
from .publication import PublicationReadError, document_fields, source_tip

logger = logging.getLogger(__name__)


def _git(repo_dir: Path, *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], cwd=repo_dir, input=stdin, capture_output=True, env={**os.environ, **_LITERAL_PATHS})
    if result.returncode:
        raise PublicationReadError(f"Cannot check the documents of the import: git {args[0]}{exit_status(result.returncode)}")
    return result.stdout


def _changes(repo_dir: Path, tree: str, option: str) -> dict[str, bytes]:
    """Return each path that differs from ``tree``, with its new mode and object."""
    output = _git(repo_dir, "diff-index", "-z", "--no-renames", option, tree, "--").split(b"\0")
    # Each record is ":<old mode> <new mode> <old object> <new object> <status>", then the path.
    # A path with a merge conflict (U) has no single entry. Without it here, a restore uses the entry of HEAD.
    return {os.fsdecode(path): b" ".join(record.split()[1:4:2]) for record, path in zip(output[::2], output[1::2])
            if not record.endswith(b"U")}


def lost_documents(repo_dir: Path, tree: str, key_of: Callable[[dict], tuple[str, tuple]]) -> dict[str, dict[str, tuple]]:
    """Return ``{identity: {path: version}}`` of the documents that ``tree`` has and the work tree does not.

    ``key_of`` gives the identity and the version from the front matter.
    """
    lost: dict[str, dict[str, tuple]] = {}
    for path in _changes(repo_dir, tree, "--diff-filter=D"):
        # The diff also has a file that only the index lost. That file is still in the work tree.
        if os.path.basename(path) == "본문.md" and not os.path.lexists(repo_dir / path):
            raw = _git(repo_dir, "cat-file", "blob", f"{tree}:{path}")
            try:
                identity, version = key_of(document_fields(raw, cached=False))
            except ValueError:
                continue  # A date such as 2025-02-30 without quotes. No collector writes such a document.
            if identity:
                lost.setdefault(identity, {})[path] = version
    return lost


class RevisionGuard:
    """Guard the revisions of one import. Without ``commit``, only delete the replaced files.

    ``current`` gives the path of each identity in the work tree. The guard keeps it correct after each revision.
    """

    def __init__(self, repo_dir: Path, key_of: Callable[[dict], tuple[str, tuple]], current: dict[str, str], *, commit: bool):
        self.repo_dir = Path(repo_dir)
        self.current = current
        self.commit = commit and (self.repo_dir / ".git").exists()
        self._lost: dict[str, dict[str, tuple]] = {}
        self._staged: dict[str, bytes] = {}
        self._put_back: dict[str, str] = {}
        if self.commit:
            # Git accepts the empty tree without its object. Its name shows the object format (SHA-1 or SHA-256).
            empty = _git(self.repo_dir, "hash-object", "-t", "tree", "--stdin", stdin=b"").strip()
            self._no_entry = b"0 " + b"0" * len(empty)
            tree = source_tip(self.repo_dir) or empty.decode()
            self._lost = lost_documents(self.repo_dir, tree, key_of)
            self._staged = _changes(self.repo_dir, tree, "--cached")

    def newest_lost(self, identity: str) -> tuple:
        """Return the newest version of ``identity`` that HEAD has and the work tree lost, or ``()``."""
        return max(self._lost.get(identity, {}).values(), default=())

    def lost_owners(self) -> dict[str, str]:
        """Return the identity of each lost document, so that another document does not take its path."""
        return {path: identity for identity, documents in self._lost.items() for path in documents}

    @contextmanager
    def revision(self, identity: str, version: tuple, new_path: str | None = None) -> Iterator[list[str]]:
        """Delete the documents that this revision replaces, and give the paths that its commit must delete.

        When the block fails before its commit, put back the files and the index entries. The next revision then
        starts from the same state as this one.
        """
        previous_path = self.current.get(identity)
        # Do not delete a newer document. Another document can also have the path of a lost document now.
        lost = [path for path, lost_version in self._lost.get(identity, {}).items()
                if lost_version <= version and not os.path.lexists(self.repo_dir / path)]
        stale = [path for path in dict.fromkeys([previous_path, *lost]) if path and path != new_path]
        if not self.commit:
            self._set_current(identity, new_path)
            yield self._delete(stale)
            return
        paths = [*stale, *([new_path] if new_path else [])]
        tip = source_tip(self.repo_dir)
        files = {path: (self.repo_dir / path).read_bytes() if (self.repo_dir / path).exists() else None for path in paths}
        try:
            self._set_current(identity, new_path)
            self._delete(stale)
            tree = {record.partition(b"\t")[2] for record in self._tree(tip, stale).split(b"\0")}
            committed = [path for path in stale if os.fsencode(path) in tree]
            # A killed import can also leave a new file without a commit. Git refuses to commit its deletion.
            if len(committed) < len(stale):
                _git(self.repo_dir, "update-index", "--force-remove", "--", *(path for path in stale if path not in committed))
            yield committed
        except BaseException:
            try:
                if source_tip(self.repo_dir) == tip:
                    self._set_current(identity, previous_path)
                    self._put_back[previous_path or ""] = identity
                    self._restore(tip, files)
            except Exception:
                logger.exception("Cannot put back the files of a failed revision: ID=%s", identity)
            raise
        # The commit deleted the lost documents, but not a newer one.
        self._lost[identity] = {path: lost for path, lost in self._lost.get(identity, {}).items() if lost > version}
        for path in paths:
            self._staged.pop(path, None)
        # A path that a failed rename kept can be the planned path of another identity (#166).
        owner = self._put_back.pop(new_path or "", identity)
        if owner != identity and self.current.get(owner) == new_path:
            self._set_current(owner, None)

    def _set_current(self, identity: str, path: str | None) -> None:
        if path:
            self.current[identity] = path
        else:
            self.current.pop(identity, None)

    def _delete(self, paths: list[str]) -> list[str]:
        deleted = [path for path in paths if (self.repo_dir / path).exists()]
        for path in deleted:
            (self.repo_dir / path).unlink()
        return deleted

    def _tree(self, tip: str, paths: list[str]) -> bytes:
        return _git(self.repo_dir, "ls-tree", "-z", tip, "--", *paths) if tip and paths else b""

    def _restore(self, tip: str, files: dict[str, bytes | None]) -> None:
        for path, content in files.items():
            target = self.repo_dir / path
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target, content)
        # Remove each entry, add the entry of HEAD, then apply the changes that were staged before the import.
        absent = {path: self._no_entry for path in files}
        staged = {path: entry for path, entry in self._staged.items() if path in files}
        records = [b"%b\t%b\0" % (entry, os.fsencode(path)) for changes in (absent, staged) for path, entry in changes.items()]
        records.insert(len(absent), self._tree(tip, list(files)))
        _git(self.repo_dir, "update-index", "-z", "--index-info", stdin=b"".join(records))
