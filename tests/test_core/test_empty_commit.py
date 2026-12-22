"""#141: a commit without paths keeps the tree of HEAD in every state of the index."""

from pathlib import Path

import pytest

from core.git_engine import commit_with_historical_date
from tests.git_fault import git, new_repo

MESSAGE = "행정규칙: 폐지\n\n행정규칙일련번호: 2"


def commit_empty(repo: Path, message: str = MESSAGE, **options) -> bool:
    return commit_with_historical_date(repo, [], message, "2026-01-02", allow_empty=True, **options)


def lose_index(repo: Path) -> None:
    (repo / ".git" / "index").unlink()


def lose_index_entries(repo: Path) -> None:
    # Without an index file, this commit is correct, but it leaves an index with only its own file.
    lose_index(repo)
    (repo / "c.md").write_text("c")
    assert commit_with_historical_date(repo, [Path("c.md")], "add", "2026-01-01") is True
    assert git(repo, "ls-files") == "c.md"


def stage_changes(repo: Path) -> None:
    # A failed commit of another document leaves changes like these.
    (repo / "other.md").write_text("other")
    git(repo, "add", "other.md")
    git(repo, "rm", "-q", "b.md")


def prepared_repo(path: Path, prepare) -> Path:
    repo = new_repo(path)
    for name in ("a.md", "b.md"):
        (repo / name).write_text(name)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    if prepare:
        prepare(repo)
    return repo


@pytest.mark.parametrize("prepare", [None, lose_index, lose_index_entries, stage_changes])
def test_empty_commit_keeps_the_tree(tmp_path, prepare):
    repo = prepared_repo(tmp_path / "repo", prepare)
    head = git(repo, "rev-parse", "HEAD")
    assert commit_empty(repo) is True
    assert git(repo, "rev-parse", "HEAD^") == head
    assert git(repo, "rev-parse", "HEAD^{tree}") == git(repo, "rev-parse", "HEAD^^{tree}")
    if prepare is stage_changes:
        assert git(repo, "diff", "--cached", "--name-status").splitlines() == ["D\tb.md", "A\tother.md"]


@pytest.mark.parametrize("prepare", [None, lose_index, lose_index_entries, stage_changes])
def test_no_paths_without_allow_empty_makes_no_commit(tmp_path, prepare):
    repo = prepared_repo(tmp_path / "repo", prepare)
    head = git(repo, "rev-parse", "HEAD")
    status = git(repo, "status", "--porcelain")
    assert commit_with_historical_date(repo, [], MESSAGE, "2026-01-02") is False
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain") == status


def test_empty_commit_can_be_the_first_commit(tmp_path):
    repo = new_repo(tmp_path / "repo")
    assert commit_empty(repo) is True
    assert git(repo, "rev-list", "--count", "HEAD") == "1"
    assert git(repo, "ls-tree", "HEAD") == ""


@pytest.mark.parametrize("preserve", [False, True])
def test_empty_commit_records_the_message_author_and_date(tmp_path, preserve):
    repo = new_repo(tmp_path / "repo", commit="fixture")
    message = f"{MESSAGE}\n\n# 원문  \n끝"
    assert commit_empty(repo, message, author="Fixture <fixture@example.invalid>", preserve_message=preserve) is True
    # The default cleanup removes the spaces at the end of a line.
    assert git(repo, "log", "-1", "--format=%B") == (message if preserve else message.replace("원문  ", "원문"))
    assert git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%aI|%cI") == "|".join(
        ["Fixture <fixture@example.invalid>"] * 2 + ["2026-01-02T12:00:00+09:00"] * 2)
