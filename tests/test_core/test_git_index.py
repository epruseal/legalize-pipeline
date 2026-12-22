"""#110, #137: a truncated or missing index is an error, although ``git ls-files`` reads it with status 0 or 1."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

from core import git_engine
from core.git_index import GitIndexError, verify_index
from core.publication import PublicationReadError
from tests.git_fault import FAILURES, damage_head_ref, git, new_repo, wrap_git

NAMES = ["a/x.md", "a/y.md", "b.md"]
# The Git commands that give each form of a valid index.
ZERO_TIMES = [["read-tree", "--empty"], ["read-tree", "HEAD"]]
FORMS = {
    "plain": [],
    "zero-times": ZERO_TIMES,
    "zero-times-v4": [*ZERO_TIMES, ["update-index", "--index-version", "4"]],
    # The untracked cache is an extension after the entries, and it has long runs of zeros.
    "untracked-cache": [["update-index", "--untracked-cache"], ["update-index", "--force-write-index"]],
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


def test_index_without_a_checksum_is_an_error(tmp_path):
    # A truncated index can end in zeros too, so an index that Git wrote with index.skipHash is refused.
    repo = repo_with_index(tmp_path / "repo")
    git(repo, "config", "index.skipHash", "true")
    git(repo, "update-index", "--force-write-index")
    assert (repo / ".git" / "index").read_bytes()[-20:] == bytes(20)
    with pytest.raises(PublicationReadError, match="^Cannot read the Git index: it has no checksum, ") as error:
        git_engine.file_is_tracked(repo, "b.md")
    # These are the two commands that the message gives.
    assert "`git config index.skipHash false` and `git update-index --force-write-index`" in str(error.value)
    git(repo, "config", "index.skipHash", "false")
    git(repo, "update-index", "--force-write-index")
    assert git_engine.file_is_tracked(repo, "b.md") is True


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


def test_index_path_from_the_environment(tmp_path, monkeypatch):
    # Text mode reads the carriage return as a line feed. The check then finds no index file.
    repo = repo_with_index(tmp_path / "repo")
    index = tmp_path / "other\rindex"
    index.write_bytes((repo / ".git" / "index").read_bytes())
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    assert git_engine.file_is_tracked(repo, "b.md") is True
    index.write_bytes(index.read_bytes()[:60])
    with pytest.raises(PublicationReadError):
        git_engine.file_is_tracked(repo, "b.md")


def test_missing_index_is_empty_before_the_first_commit(tmp_path):
    repo = new_repo(tmp_path / "repo")
    assert not (repo / ".git" / "index").exists()
    verify_index(repo)
    assert git_engine.file_is_tracked(repo, "b.md") is False


def test_missing_index_with_a_commit_makes_no_deletion_commit(tmp_path):
    repo = repo_with_index(tmp_path / "repo")
    (repo / "b.md").unlink()
    head = git(repo, "rev-parse", "HEAD")
    index = repo / ".git" / "index"
    index.unlink()
    with pytest.raises(PublicationReadError, match="^Cannot read the Git index: the file is missing, ") as error:
        git_engine.commit_with_historical_date(repo, [Path("b.md")], "delete", "2026-01-01")
    assert git(repo, "rev-parse", "HEAD") == head
    assert not index.exists()
    # This is the command that the message gives.
    assert "Run `git reset` " in str(error.value)
    git(repo, "reset", "-q")
    assert git_engine.commit_with_historical_date(repo, [Path("b.md")], "delete", "2026-01-01") is True
    assert git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines() == ["a/x.md", "a/y.md"]


@pytest.mark.parametrize("action,status", FAILURES)
@pytest.mark.parametrize("command", ["rev-parse --verify", "symbolic-ref"])
def test_failed_head_lookup_is_not_an_empty_index(tmp_path, monkeypatch, command, action, status):
    repo = new_repo(tmp_path / "repo")
    wrap_git(tmp_path, monkeypatch, f'*" {command} "*', action)
    with pytest.raises(GitIndexError, match=rf"^Cannot read the Git index: the file is missing, and git "
                                            rf"{command.split()[0]} cannot read HEAD {status}: "):
        verify_index(repo)


@pytest.mark.parametrize("damage", [
    damage_head_ref,
    lambda repo: (repo / ".git/refs/heads/main").write_bytes(b""),
    lambda repo: (repo / ".git/refs/heads/main").write_bytes(bytes(41)),
    pytest.param(lambda repo: (repo / ".git/refs/heads/main").chmod(0), marks=pytest.mark.skipif(
        os.geteuid() == 0, reason="root reads a file without permissions")),
], ids=["garbage", "empty", "zeros", "unreadable"])
def test_missing_index_with_a_damaged_head_is_an_error(tmp_path, damage):
    # git rev-parse gives 1 here, as it does before the first commit.
    repo = repo_with_index(tmp_path / "repo")
    (repo / ".git" / "index").unlink()
    damage(repo)
    with pytest.raises(GitIndexError, match=r"the file is missing, and git symbolic-ref cannot read HEAD \(exit code 128\): "):
        verify_index(repo)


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
