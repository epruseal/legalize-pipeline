"""Tests for the laws git_engine shim."""

from pathlib import Path
from unittest.mock import patch

import pytest

import laws.git_engine as git_engine
from core.publication import PublicationReadError
from tests.git_fault import FAILURES, git, new_repo, wrap_git


def test_commit_law_delegates_to_core(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(git_engine, "LAW_REPO", tmp_path)
    with patch("laws.git_engine.commit_with_historical_date", return_value=True) as mock_commit:
        result = git_engine.commit_law("kr/민법/법률.md", "msg", "2024-01-01", "253527")

    assert result is True
    mock_commit.assert_called_once_with(
        tmp_path,
        [Path("kr/민법/법률.md")],
        "msg",
        "2024-01-01",
        author="legalize-kr-bot <bot@legalize.kr>",
        dedup_grep_key=None,
    )


def test_commit_law_skip_dedup(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(git_engine, "LAW_REPO", tmp_path)
    with patch("laws.git_engine.commit_with_historical_date", return_value=False) as mock_commit:
        result = git_engine.commit_law("kr/민법/법률.md", "msg", "2024-01-01", "253527", skip_dedup=True)

    assert result is False
    assert mock_commit.call_args.kwargs["dedup_grep_key"] is None


LAW = "kr/민법/법률.md"
LAW_TEXT = "---\n공포일자: '2024-01-15'\n공포번호: '1'\n법령MST: '253527'\n---\n# 민법\n"


def _law_repo(tmp_path: Path, monkeypatch, *, commit: bool = True) -> Path:
    repo = new_repo(tmp_path / "repo")
    if commit:
        (repo / LAW).parent.mkdir(parents=True)
        (repo / LAW).write_text(LAW_TEXT)
        git(repo, "add", LAW)
        git(repo, "commit", "-q", "-m", "법령MST: 253527")
    monkeypatch.setattr(git_engine, "LAW_REPO", repo)
    return repo


def test_head_law_snapshot_reads_as_before(tmp_path: Path, monkeypatch):
    _law_repo(tmp_path, monkeypatch)
    assert git_engine.head_law_snapshot(LAW) == (("20240115", "1", "253527"), LAW_TEXT)
    assert git_engine.head_law_snapshot("kr/없는법/법률.md") is None


def test_head_law_snapshot_of_an_unborn_head_is_none(tmp_path: Path, monkeypatch):
    _law_repo(tmp_path, monkeypatch, commit=False)
    assert git_engine.head_law_snapshot(LAW) is None


@pytest.mark.parametrize("unborn", [False, True])
@pytest.mark.parametrize("action,status", FAILURES[:2])
def test_head_law_snapshot_refuses_a_read_that_a_signal_ends(tmp_path: Path, monkeypatch, action, status, unborn):
    # #85: before, a signal read as a missing law when HEAD was unborn or the path was not in HEAD.
    _law_repo(tmp_path, monkeypatch, commit=not unborn)
    wrap_git(tmp_path, monkeypatch, '*" show HEAD:"*', action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read law HEAD: git show {status}$"):
        git_engine.head_law_snapshot("kr/없는법/법률.md")
