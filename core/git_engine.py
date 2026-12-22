"""Shared Git operations for historical-date data commits."""

from collections import defaultdict
from collections.abc import Callable
import datetime as dt
import io
import logging
import os
import re
import subprocess
from pathlib import Path

from .config import BOT_AUTHOR
from .git_index import GitIndexError, verify_index
from .process_status import exit_status

logger = logging.getLogger(__name__)

# A document name can have "[" or "*". Git must not read it as a pattern that matches another document (#141).
_LITERAL_PATHS = {"GIT_LITERAL_PATHSPECS": "1"}


def _run_git(*args: str, cwd: Path, env: dict | None = None) -> str:
    """Run a git command in cwd and return stdout."""
    merged_env = {**os.environ, **_LITERAL_PATHS, **(env or {})}
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=merged_env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed{exit_status(result.returncode)}: {result.stderr.strip()}")
    return result.stdout.strip()


def file_has_changes(repo_dir: Path, file_paths: list[Path]) -> bool:
    """Check whether any path has uncommitted changes or is untracked."""
    args = ["status", "--porcelain", "--", *[str(p) for p in file_paths]]
    return bool(_run_git(*args, cwd=repo_dir))


def file_is_tracked(repo_dir: Path, file_path: Path) -> bool:
    """Check whether a path is already tracked by Git.

    ``ls-files --error-unmatch`` returns 1 for a path that is not in the index, and any other
    failure is an error. Git also returns 0 or 1 for a truncated index (#110), so ``verify_index``
    confirms the index before this function gives an answer.
    """
    result = subprocess.run(
        ["git", "ls-files", "--error-unmatch", str(file_path)],
        cwd=repo_dir,
        capture_output=True,
        env={**os.environ, **_LITERAL_PATHS},
    )
    from .publication import PublicationReadError
    if result.returncode not in (0, 1):
        raise PublicationReadError(f"Cannot read the Git index: git ls-files{exit_status(result.returncode)}")
    try:
        verify_index(repo_dir)
    except GitIndexError as exc:
        raise PublicationReadError(str(exc)) from exc
    return result.returncode == 0


def _publication_output(repo_dir: Path, *args: str, stdin: bytes | None = None) -> bytes:
    result = subprocess.run(["git", *args], cwd=repo_dir, input=stdin, capture_output=True)
    if result.returncode:
        from .publication import PublicationReadError
        raise PublicationReadError(f"Cannot read publication HEAD: git {args[0]}{exit_status(result.returncode)}")
    return result.stdout


class LostDocuments:
    """Find the documents that HEAD has and the work tree does not (#141).

    A collector deletes a document before it commits the repeal. When that commit fails, the next run
    does not see the document in the work tree, but the repeal must still delete it from HEAD. A document
    that only the index lost is still in the work tree, so it is not in this list.
    """

    _BATCH = 500  # Number of documents in one read. This limits the memory when the work tree is empty.

    def __init__(self, repo_dir: Path, identity_of: Callable[[dict], str]):
        self._repo = Path(repo_dir)
        self._identity_of = identity_of
        self._documents: dict[str, list[tuple[str, bytes, dict]]] | None = None

    def take(self, identity: str) -> dict[str, dict]:
        """Return the path and the front matter of each lost document of ``identity``, one time.

        The first call reads the repository, and so does the first call after ``rescan``. Later commits can
        change a path, so each call confirms that HEAD still has the same document there and that the work
        tree has no file there.
        """
        if self._documents is None:
            self._documents = self._scan()
        return {path: fields for path, blob, fields in self._documents.pop(identity, [])
                if not os.path.lexists(self._repo / path) and self._head_blob(path) == blob}

    def rescan(self) -> None:
        """Read the repository again at the next ``take``. A failed commit can leave one more lost document."""
        self._documents = None

    def _head_blob(self, path: str) -> bytes:
        # The output is "<mode> blob <blob>", a tab and the path. It is empty when HEAD does not have the path.
        entry = _publication_output(self._repo, "ls-tree", "-z", "HEAD", "--", path)
        return entry.partition(b"\t")[0].rpartition(b" ")[2]

    def _scan(self) -> dict[str, list[tuple[str, bytes, dict]]]:
        from .publication import PublicationReadError, document_fields, source_tip
        documents = defaultdict(list)
        if not source_tip(self._repo):
            return documents
        # Each record is ":<old mode> <new mode> <old blob> <new blob> D", then the path.
        output = _publication_output(self._repo, "diff-index", "-z", "--no-renames", "--diff-filter=D", "HEAD", "--",
                                     ":(glob)**/본문.md").split(b"\0")
        found = [(os.fsdecode(path), record.split()[2]) for record, path in zip(output[::2], output[1::2])]
        # take() confirms this again. Here it prevents a read of every document when the index is lost.
        found = [(path, blob) for path, blob in found if not os.path.lexists(self._repo / path)]
        for start in range(0, len(found), self._BATCH):
            batch = found[start:start + self._BATCH]
            blobs = io.BytesIO(_publication_output(self._repo, "cat-file", "--batch",
                                                   stdin=b"".join(blob + b"\n" for _, blob in batch)))
            for path, blob in batch:
                header = blobs.readline().split()
                if header[:2] != [blob, b"blob"]:
                    raise PublicationReadError("Cannot read publication HEAD: git cat-file gave no document")
                fields = document_fields(blobs.read(int(header[2])), cached=False)
                blobs.read(1)
                identity = self._identity_of(fields)
                if identity:
                    documents[identity].append((path, blob, fields))
        return documents


def commit_exists(repo_dir: Path, grep_key: str) -> bool:
    """Check for an exact grep_key line in the current branch history.

    ``git log HEAD`` returns 128 for an unborn HEAD and for a damaged or unreadable HEAD reference
    alike. After 128, ``source_tip`` tells the two apart: no HEAD means no commit. A signal, any
    other exit code and a HEAD that ``source_tip`` cannot confirm absent are errors.
    """
    pattern = f"^{re.escape(grep_key)}$"
    result = subprocess.run(
        # "--" keeps a file named HEAD in the work tree from making the revision ambiguous (128).
        ["git", "log", "--oneline", "HEAD", "--extended-regexp", f"--grep={pattern}", "--"],
        cwd=repo_dir,
        capture_output=True,
    )
    if result.returncode == 0:
        return bool(result.stdout.strip())
    from .publication import PublicationReadError, source_tip
    if result.returncode == 128 and not source_tip(repo_dir):
        return False
    raise PublicationReadError(f"Cannot read publication history: git log{exit_status(result.returncode)}")


def _coerce_date(value: dt.datetime | dt.date | str) -> str:
    if isinstance(value, dt.datetime):
        date = value.date().isoformat()
    elif isinstance(value, dt.date):
        date = value.isoformat()
    else:
        date = value[:10]
    return max(date, "1970-01-01")


def _parse_author(author: str) -> tuple[str, str]:
    match = re.fullmatch(r"\s*(.+?)\s*<([^<>]+)>\s*", author)
    if not match:
        raise ValueError(f"Invalid git author format: {author!r}")
    return match.group(1), match.group(2)


def historical_commit_env(
    date: dt.datetime | dt.date | str,
    *,
    author: str = BOT_AUTHOR,
) -> dict[str, str]:
    """Return deterministic author/committer env for historical commits."""
    iso_date = f"{_coerce_date(date)}T12:00:00+09:00"
    name, email = _parse_author(author)
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_AUTHOR_DATE": iso_date,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
        "GIT_COMMITTER_DATE": iso_date,
    }


def _relative_paths(repo_dir: Path, file_paths: list[Path]) -> list[Path]:
    rel_paths = []
    for path in file_paths:
        rel_paths.append(path.relative_to(repo_dir) if path.is_absolute() else path)
    return rel_paths


def commit_with_historical_date(
    repo_dir: Path,
    file_paths: list[Path],
    message: str,
    date: dt.datetime | dt.date | str,
    *,
    author: str = BOT_AUTHOR,
    dedup_grep_key: str | None = None,
    known_absent: Callable[[Path, str, str], bool] | None = None,
    allow_empty: bool = False,
    preserve_message: bool = False,
) -> bool:
    """Stage and commit files with GIT_AUTHOR_DATE/GIT_COMMITTER_DATE set."""
    repo_dir = Path(repo_dir)
    from .publication import source_tip, remember_commit
    previous_tip = source_tip(repo_dir)
    rel_paths = _relative_paths(repo_dir, file_paths)
    existing_paths: list[Path] = []
    tracked_deletions: list[Path] = []
    missing: list[str] = []
    # A folder without its own .git has no publication repository, so it tracks and stages nothing.
    # Decide this before any Git call, so that every Git failure below is an error (#85).
    repository = (repo_dir / ".git").exists()
    for path in rel_paths:
        if (repo_dir / path).exists():
            existing_paths.append(path)
        elif repository and file_is_tracked(repo_dir, path):
            tracked_deletions.append(path)
        elif not repository or not file_has_changes(repo_dir, [path]):
            # status --porcelain returns 0 with no output for "no change", so its failure is an error.
            missing.append(str(repo_dir / path))
    if missing:
        logger.error("File not found: %s", ", ".join(missing))
        return False

    if (dedup_grep_key
            and not (known_absent and known_absent(repo_dir, previous_tip, dedup_grep_key))
            and commit_exists(repo_dir, dedup_grep_key)):
        logger.info("Commit already exists for %s, skipping", dedup_grep_key)
        return False

    if not rel_paths and not allow_empty:
        # The path commit below without a path commits the full index.
        logger.info("No paths to commit, skipping")
        return False

    if not rel_paths:
        env = historical_commit_env(date, author=author)
        _run_git(
            "commit",
            *(["--cleanup=verbatim"] if preserve_message else []),
            "--allow-empty",
            # Commit the tree of HEAD. Without --only, Git commits the index: files that the index lost
            # are deleted, and changes that are staged for another document are added (#141).
            # The index stays as it is: this does not restore the lost files.
            "--only",
            "-m",
            message,
            "--author",
            author,
            cwd=repo_dir,
            env=env,
        )
        logger.info("Committed empty revision date=%s", env["GIT_AUTHOR_DATE"])
        try:
            remember_commit(repo_dir, previous_tip, rel_paths, message)
        except Exception as exc:
            from .publication import PublicationReadError
            raise PublicationReadError("Cannot read evidence after publication") from exc
        return True

    if existing_paths:
        _run_git("add", "--", *[str(p) for p in existing_paths], cwd=repo_dir)
    if tracked_deletions:
        _run_git("add", "-u", "--", *[str(p) for p in tracked_deletions], cwd=repo_dir)
    if not file_has_changes(repo_dir, rel_paths):
        logger.info("No changes for %s, skipping", ", ".join(str(p) for p in rel_paths))
        return False

    env = historical_commit_env(date, author=author)
    _run_git(
        "commit",
        *(["--cleanup=verbatim"] if preserve_message else []),
        "-m",
        message,
        "--author",
        author,
        "--",
        *[str(p) for p in rel_paths],
        cwd=repo_dir,
        env=env,
    )
    logger.info("Committed %s date=%s", ", ".join(str(p) for p in rel_paths), env["GIT_AUTHOR_DATE"])
    try:
        remember_commit(repo_dir, previous_tip, rel_paths, message)
    except Exception as exc:
        from .publication import PublicationReadError
        raise PublicationReadError("Cannot read evidence after publication") from exc
    return True
