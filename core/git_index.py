"""Confirm that the Git index is complete before a caller trusts an index lookup (#110).

Git compares the index checksum only in ``git fsck``. From a truncated index, ``git ls-files``
returns 0 or 1 with wrong names, so a tracked file can read as "not tracked".

Run ``python3 -m core.git_index <repository>`` for the same check in a shell step. This module
uses only the standard library, so the step does not need the virtual environment.
"""

import hashlib
import os
from pathlib import Path
import subprocess
import sys

from .process_status import exit_status


class GitIndexError(RuntimeError):
    """The Git index is damaged or unreadable, or it has no checksum."""


def _head_has_commit(repo_dir: Path) -> bool:
    """Return False only for a HEAD that Git reads and that has no commit.

    ``git rev-parse`` gives 1 for that HEAD and for a damaged or unreadable reference alike. Then
    ``git symbolic-ref`` gives 0 for the first and 128 for the second. ``core.publication.source_tip``
    needs PyYAML, so this module does not use it.
    """
    head = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=repo_dir, capture_output=True)
    if head.returncode == 0:
        return True
    if head.returncode == 1:
        head = subprocess.run(["git", "symbolic-ref", "--quiet", "HEAD"], cwd=repo_dir, capture_output=True)
        if head.returncode == 0:
            return False
    raise GitIndexError(f"Cannot read the Git index: the file is missing, and git {head.args[1]} cannot read HEAD"
                        f"{exit_status(head.returncode)}: {os.fsdecode(head.stderr).strip()}")


def verify_index(repo_dir: Path) -> None:
    """Raise ``GitIndexError`` when the index does not match the checksum at its end.

    Git reads a missing index as an empty index. That is correct only before the first commit, so a
    missing index in a repository with a commit is an error (#137).
    """
    result = subprocess.run(
        ["git", "rev-parse", "--show-object-format", "--git-path", "index"], cwd=repo_dir, capture_output=True)
    if result.returncode:
        raise GitIndexError(f"Cannot read the Git index: git rev-parse{exit_status(result.returncode)}: "
                            f"{os.fsdecode(result.stderr).strip()}")
    # Keep the path as bytes until the split: text mode changes a carriage return in the path.
    algorithm, index_path = result.stdout.removesuffix(b"\n").split(b"\n", 1)
    try:
        data = (Path(repo_dir) / os.fsdecode(index_path)).read_bytes()
    except FileNotFoundError:
        if not _head_has_commit(repo_dir):
            return
        raise GitIndexError("Cannot read the Git index: the file is missing, but the repository has a commit. "
                            "Run `git reset` to write the index from HEAD") from None
    except OSError as exc:
        raise GitIndexError(f"Cannot read the Git index: {exc}") from exc
    checksum = hashlib.new(algorithm.decode("ascii"))
    content, stored = data[:-checksum.digest_size], data[-checksum.digest_size:]
    if not any(stored):
        # Git writes zeros here with index.skipHash. A truncated index can also end in zeros, for example
        # in unset file times, and Git reads past its end. Nothing here can tell the two apart.
        raise GitIndexError(
            "Cannot read the Git index: it has no checksum, so it cannot be checked. The file is truncated, or Git "
            "wrote it with index.skipHash. For the second cause, run `git config index.skipHash false` and "
            "`git update-index --force-write-index`")
    checksum.update(content)
    if stored != checksum.digest():
        raise GitIndexError("Cannot read the Git index: the file is truncated or damaged")


if __name__ == "__main__":
    try:
        verify_index(Path(sys.argv[1]))
    except GitIndexError as error:
        sys.exit(str(error))
