"""#85: a failed read of the ordinance history is an error, not an empty history."""

import pytest

from core.publication import PublicationReadError
from ordinances import git_engine
from tests.git_fault import FAILURES, damage_head_ref, new_repo, wrap_git

MESSAGE = "조례\n\n자치법규ID: 1\n자치법규일련번호: 10"


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("action,status", FAILURES)
def test_failed_history_read_is_not_an_empty_history(tmp_path, monkeypatch, action, status, indexed):
    repo = new_repo(tmp_path / "repo", commit=MESSAGE)
    index = git_engine.SerialIndex() if indexed else None
    wrap_git(tmp_path, monkeypatch, '*" log -z HEAD "*', action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read ordinance history: git log {status}$"):
        git_engine.committed_metadata(repo, index=index)
    if indexed:
        assert index.tip == "" and not index.keys


def test_damaged_head_reference_is_not_an_empty_history(tmp_path):
    repo = new_repo(tmp_path / "repo", commit=MESSAGE)
    damage_head_ref(repo)
    with pytest.raises(PublicationReadError):
        git_engine.committed_metadata(repo)


def test_history_reads_as_before(tmp_path, monkeypatch):
    assert git_engine.committed_metadata(tmp_path / "missing") == (set(), {})
    repo = new_repo(tmp_path / "repo")
    assert git_engine.committed_metadata(repo) == (set(), {})
    # Git returns 128 here, and source_tip confirms that HEAD is unborn.
    wrap_git(tmp_path, monkeypatch, '*" log -z HEAD "*', "exit 128")
    assert git_engine.committed_metadata(repo, index=git_engine.SerialIndex()) == (set(), {})


@pytest.mark.parametrize("action,status", FAILURES[:2])
def test_signal_is_an_error_on_an_unborn_head_too(tmp_path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo")
    wrap_git(tmp_path, monkeypatch, '*" log -z HEAD "*', action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read ordinance history: git log {status}$"):
        git_engine.committed_metadata(repo)


def test_file_named_head_does_not_make_the_history_read_fail(tmp_path):
    repo = new_repo(tmp_path / "repo", commit=MESSAGE)
    (repo / "HEAD").write_text("x")
    assert git_engine.committed_metadata(repo)[0] == {"10"}
