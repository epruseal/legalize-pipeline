"""#110: a truncated index is an error, although ``git ls-files`` reads it with status 0 or 1."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from core import git_engine
from core.git_index import GitIndexError, verify_index
from core.publication import PublicationReadError
from tests.git_fault import git, new_repo

NAMES = ["a/x.md", "a/y.md", "b.md"]
# The Git commands that give each form of a valid index.
ZERO_TIMES = [["read-tree", "--empty"], ["read-tree", "HEAD"]]
SKIP_HASH = [["config", "index.skipHash", "true"], ["update-index", "--force-write-index"]]
VERSION_4 = [["update-index", "--index-version", "4"]]
FORMS = {
    "plain": [],
    "zero-times": ZERO_TIMES,
    "skip-hash": SKIP_HASH,
    "skip-hash-zero-times-v4": [*SKIP_HASH, *ZERO_TIMES, *VERSION_4],
}


def repo_with_index(path: Path, form: str = "plain", *init: str) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", *init, str(path)], check=True)
    (path / "a").mkdir()
    for name in NAMES:
        (path / name).write_text(name)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "fixture")
    for command in FORMS[form]:
        git(path, *command)
    return path


@pytest.mark.parametrize("form", FORMS)
def test_every_truncated_length_is_an_error(tmp_path, form):
    repo = repo_with_index(tmp_path / "repo", form)
    index = repo / ".git" / "index"
    data = index.read_bytes()
    assert (data[-20:] == bytes(20)) == ("skip-hash" in form)
    assert git_engine.file_is_tracked(repo, "b.md") is True
    assert git_engine.file_is_tracked(repo, "gone.md") is False
    accepted = []
    for length in range(len(data)):
        index.write_bytes(data[:length])
        try:
            accepted.append((length, git_engine.file_is_tracked(repo, "b.md")))
        except PublicationReadError as exc:
            assert str(exc).startswith("Cannot read the Git index: ")
    assert accepted == []


def test_truncated_index_makes_no_deletion_commit(tmp_path):
    repo = repo_with_index(tmp_path / "repo")
    (repo / "b.md").unlink()
    head = git(repo, "rev-parse", "HEAD")
    index = repo / ".git" / "index"
    truncated = index.read_bytes()[:60]
    index.write_bytes(truncated)
    with pytest.raises(PublicationReadError, match=r"^Cannot read the Git index: the file is truncated or damaged$"):
        git_engine.commit_with_historical_date(repo, [Path("b.md")], "delete", "2026-01-01")
    assert git(repo, "rev-parse", "HEAD") == head
    assert index.read_bytes() == truncated


def test_sha256_repository(tmp_path):
    repo = repo_with_index(tmp_path / "repo", "plain", "--object-format=sha256")
    verify_index(repo)
    index = repo / ".git" / "index"
    index.write_bytes(index.read_bytes()[:-1])
    with pytest.raises(GitIndexError):
        verify_index(repo)


def test_linked_worktree_uses_its_own_index(tmp_path):
    repo = repo_with_index(tmp_path / "repo")
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "linked"))
    index = repo / ".git" / "index"
    index.write_bytes(index.read_bytes()[:60])
    assert git_engine.file_is_tracked(tmp_path / "linked", "b.md") is True
    with pytest.raises(PublicationReadError):
        git_engine.file_is_tracked(repo, "b.md")


def test_missing_index_is_empty(tmp_path):
    verify_index(new_repo(tmp_path / "repo"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file without permissions")
def test_unreadable_index_is_an_error(tmp_path):
    repo = repo_with_index(tmp_path / "repo")
    (repo / ".git" / "index").chmod(0)
    with pytest.raises(GitIndexError, match="^Cannot read the Git index: "):
        verify_index(repo)


def test_command_uses_only_the_standard_library(tmp_path):
    # -S leaves out site-packages: the workflow step runs the command without the virtual environment.
    repo = repo_with_index(tmp_path / "repo")
    command = [sys.executable, "-S", "-m", "core.git_index", str(repo)]
    root = Path(git_engine.__file__).resolve().parents[1]
    assert subprocess.run(command, cwd=root).returncode == 0
    index = repo / ".git" / "index"
    index.write_bytes(index.read_bytes()[:60])
    result = subprocess.run(command, cwd=root, capture_output=True, text=True)
    assert (result.returncode, result.stderr) == (1, "Cannot read the Git index: the file is truncated or damaged\n")
