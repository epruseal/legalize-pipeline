"""#85: a failed Git lookup in the duplicate check is an error, not "no commit" or "not tracked"."""

from pathlib import Path

import pytest

from core import git_engine
from core.publication import PublicationReadError
from tests.git_fault import FAILURES, damage_head_ref, git, new_repo, wrap_git

KEY = "법령MST: 1"
LOG = '*" log --oneline HEAD "*'


@pytest.mark.parametrize("action,status", FAILURES)
def test_failed_history_read_is_not_a_missing_commit(tmp_path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo", commit="other")
    wrap_git(tmp_path, monkeypatch, LOG, action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read publication history: git log {status}$"):
        git_engine.commit_exists(repo, KEY)


def test_damaged_head_reference_is_not_a_missing_commit(tmp_path):
    repo = new_repo(tmp_path / "repo", commit=KEY)
    damage_head_ref(repo)
    with pytest.raises(PublicationReadError):
        git_engine.commit_exists(repo, KEY)


def test_missing_commit_reads_as_before(tmp_path):
    repo = new_repo(tmp_path / "repo", commit="other")
    assert git_engine.commit_exists(repo, KEY) is False
    git(repo, "commit", "-q", "--allow-empty", "-m", KEY)
    assert git_engine.commit_exists(repo, KEY) is True


def test_unborn_head_has_no_commit(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo")
    assert git_engine.commit_exists(repo, KEY) is False
    # Git returns 128 here, and source_tip confirms that HEAD is unborn.
    wrap_git(tmp_path, monkeypatch, LOG, "exit 128")
    assert git_engine.commit_exists(repo, KEY) is False


@pytest.mark.parametrize("action,status", FAILURES[:2])
def test_signal_is_an_error_on_an_unborn_head_too(tmp_path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo")
    wrap_git(tmp_path, monkeypatch, LOG, action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read publication history: git log {status}$"):
        git_engine.commit_exists(repo, KEY)


def test_folder_without_a_repository_has_no_commit_and_no_file(tmp_path, monkeypatch, caplog):
    # Stop Git at the test folder so an enclosing repository does not answer.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    folder = tmp_path / "plain"
    folder.mkdir()
    assert git_engine.commit_exists(folder, KEY) is False
    assert git_engine.commit_with_historical_date(folder, [Path("gone.md")], "delete", "2026-01-01") is False
    assert "File not found" in caplog.text


def test_duplicate_check_that_fails_makes_no_commit(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit=KEY)
    (repo / "a.md").write_text("본문")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, LOG, "kill -KILL $$")
    with pytest.raises(PublicationReadError, match=r"\(signal SIGKILL\)$"):
        git_engine.commit_with_historical_date(repo, [Path("a.md")], KEY, "2026-01-01", dedup_grep_key=KEY)
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("action,status", FAILURES)
def test_failed_index_read_is_not_an_untracked_path(tmp_path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo")
    (repo / "a.md").write_text("본문")
    git(repo, "add", "a.md")
    wrap_git(tmp_path, monkeypatch, '*" ls-files --error-unmatch "*', action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read the Git index: git ls-files {status}$"):
        git_engine.file_is_tracked(repo, "a.md")


def test_damaged_index_is_not_an_untracked_path(tmp_path):
    repo = new_repo(tmp_path / "repo")
    (repo / ".git" / "index").write_text("garbage")
    with pytest.raises(PublicationReadError, match=r"^Cannot read the Git index: git ls-files \(exit code 128\)$"):
        git_engine.file_is_tracked(repo, "a.md")


def test_index_lookup_reads_as_before(tmp_path):
    repo = new_repo(tmp_path / "repo")
    (repo / "a.md").write_text("본문")
    assert git_engine.file_is_tracked(repo, "a.md") is False
    git(repo, "add", "a.md")
    assert git_engine.file_is_tracked(repo, "a.md") is True


def test_deletion_with_a_failed_index_read_is_not_a_missing_file(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo")
    (repo / "a.md").write_text("본문")
    git(repo, "add", "a.md")
    git(repo, "commit", "-q", "-m", "add")
    (repo / "a.md").unlink()
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, '*" ls-files --error-unmatch "*', "kill -KILL $$")
    with pytest.raises(PublicationReadError, match=r"\(signal SIGKILL\)$"):
        git_engine.commit_with_historical_date(repo, [Path("a.md")], "delete", "2026-01-01")
    assert git(repo, "rev-parse", "HEAD") == head


def test_failed_status_read_is_not_a_missing_file(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, '*" status --porcelain "*', "kill -KILL $$")
    with pytest.raises(RuntimeError, match=r"^git status --porcelain --untracked-files=normal -- gone\.md failed \(signal SIGKILL\): $"):
        git_engine.commit_with_historical_date(repo, [Path("gone.md")], "delete", "2026-01-01")
    assert git(repo, "rev-parse", "HEAD") == head


def test_missing_untracked_file_is_skipped_as_before(tmp_path, caplog):
    repo = new_repo(tmp_path / "repo", commit="initial")
    assert git_engine.commit_with_historical_date(repo, [Path("gone.md")], "delete", "2026-01-01") is False
    assert "File not found" in caplog.text


def test_staged_deletion_is_committed_as_before(tmp_path):
    repo = new_repo(tmp_path / "repo")
    (repo / "a.md").write_text("본문")
    git(repo, "add", "a.md")
    git(repo, "commit", "-q", "-m", "add")
    git(repo, "rm", "-q", "a.md")
    assert git_engine.commit_with_historical_date(repo, [Path("a.md")], "delete", "2026-01-01") is True
    assert git(repo, "ls-files") == ""


@pytest.mark.parametrize("pattern", ['*" ls-files --error-unmatch "*', '*" status --porcelain "*'])
def test_folder_without_its_own_git_makes_no_index_call(tmp_path, monkeypatch, caplog, pattern):
    # A subfolder of a repository has no .git of its own. It is "no repository" before any Git call,
    # so a Git failure cannot be hidden there, and a staged deletion inside it is not committed.
    repo = new_repo(tmp_path / "repo")
    (repo / "sub").mkdir()
    (repo / "sub" / "gone.md").write_text("본문")
    git(repo, "add", "sub/gone.md")
    git(repo, "commit", "-q", "-m", "add")
    git(repo, "rm", "-q", "sub/gone.md")
    (repo / "sub").mkdir(exist_ok=True)
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, pattern, "kill -KILL $$")
    assert git_engine.commit_with_historical_date(repo / "sub", [Path("gone.md")], "delete", "2026-01-01") is False
    assert "File not found" in caplog.text
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("action,status", FAILURES)
def test_failed_status_read_of_a_staged_deletion_is_an_error(tmp_path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo")
    (repo / "a.md").write_text("본문")
    git(repo, "add", "a.md")
    git(repo, "commit", "-q", "-m", "add")
    git(repo, "rm", "-q", "a.md")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, '*" status --porcelain "*', action)
    with pytest.raises(RuntimeError, match=rf"^git status --porcelain --untracked-files=normal -- a\.md failed {status}: "):
        git_engine.commit_with_historical_date(repo, [Path("a.md")], "delete", "2026-01-01")
    assert git(repo, "rev-parse", "HEAD") == head


def test_file_named_head_does_not_make_the_history_read_fail(tmp_path):
    # Without "--", git log HEAD returns 128 ("ambiguous argument") when the work tree has a file HEAD.
    repo = new_repo(tmp_path / "repo", commit=KEY)
    (repo / "HEAD").write_text("x")
    assert git_engine.commit_exists(repo, KEY) is True
    assert git_engine.commit_exists(repo, "법령MST: 2") is False
