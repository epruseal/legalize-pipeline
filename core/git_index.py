"""Confirm that the Git index is complete before a caller trusts an index lookup (#110).

Git compares the index checksum only in ``git fsck``. From a truncated index, ``git ls-files``
returns 0 or 1 with wrong names, so a tracked file can read as "not tracked".

Run ``python3 -m core.git_index <repository>`` for the same check in a shell step. This module
uses only the standard library, so the step does not need the virtual environment.
"""

import hashlib
from pathlib import Path
import subprocess
import sys

from .process_status import exit_status


class GitIndexError(RuntimeError):
    """The Git index is damaged or unreadable."""


def _git(repo_dir: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo_dir, capture_output=True, text=True, errors="surrogateescape")
    if result.returncode:
        raise GitIndexError(
            f"Cannot read the Git index: git {args[0]}{exit_status(result.returncode)}: {result.stderr.strip()}")
    return result.stdout


def verify_index(repo_dir: Path) -> None:
    """Raise ``GitIndexError`` when the index does not match the checksum at its end.

    A missing index is an empty index, as in Git.
    """
    output = _git(repo_dir, "rev-parse", "--show-object-format", "--git-path", "index")
    algorithm, index_path = output.removesuffix("\n").split("\n", 1)
    try:
        data = (Path(repo_dir) / index_path).read_bytes()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise GitIndexError(f"Cannot read the Git index: {exc}") from exc
    size = hashlib.new(algorithm).digest_size
    checksum = data[-size:]
    if checksum == bytes(size):
        # Git writes zeros here with index.skipHash. The unset file times of an entry are zeros too,
        # so an index that ends there looks the same. Git then reads mode 0 for that entry.
        damaged = any(entry.startswith("000000 ") for entry in _git(repo_dir, "ls-files", "-s", "-z").split("\0"))
    else:
        damaged = checksum != hashlib.new(algorithm, data[:-size]).digest()
    if damaged:
        raise GitIndexError("Cannot read the Git index: the file is truncated or damaged")


if __name__ == "__main__":
    try:
        verify_index(Path(sys.argv[1]))
    except GitIndexError as error:
        sys.exit(str(error))
