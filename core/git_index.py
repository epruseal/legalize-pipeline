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


def verify_index(repo_dir: Path) -> None:
    """Raise ``GitIndexError`` when the index does not match the checksum at its end.

    A missing index is an empty index, as in Git.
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
        return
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
