"""#284: a collection commit returns after the automatic maintenance of Git ends."""

from pathlib import Path

import pytest

from admrules.snapshot import commit_current_tree
from core.git_engine import commit_with_historical_date
from precedents.git_engine import commit_precedent
from tests.git_fault import assert_maintenance_ended, git, make_maintenance_due, new_repo


def _document(repo: Path) -> bool:
    (repo / "a.md").write_text("new")
    return commit_with_historical_date(repo, [Path("a.md")], "document", "2024-01-01")


def _empty(repo: Path) -> bool:
    return commit_with_historical_date(repo, [], "empty", "2024-01-01", allow_empty=True)


def _precedent(repo: Path) -> bool:
    (repo / "a.md").write_text("new")
    return bool(commit_precedent("a.md", {"판례정보일련번호": "1", "선고일자": "20240101"}, cwd=repo))


def _current_tree(repo: Path) -> bool:
    return commit_current_tree(repo, [], {"a.md": "new"}, "2024-01-01")


@pytest.mark.parametrize("commit", [_document, _empty, _precedent, _current_tree])
def test_commit_returns_after_the_maintenance(tmp_path, commit):
    repo = new_repo(tmp_path / "repo", commit="initial")
    make_maintenance_due(repo)
    config = (repo / ".git" / "config").read_bytes()
    before = git(repo, "rev-parse", "HEAD")
    assert commit(repo)
    assert_maintenance_ended(repo)
    assert git(repo, "rev-parse", "HEAD^") == before
    assert (repo / ".git" / "config").read_bytes() == config


@pytest.mark.parametrize("commit", [_document, _precedent, _current_tree])
def test_inherited_git_configuration_stays(tmp_path, monkeypatch, commit):
    repo = new_repo(tmp_path / "repo", commit="initial")
    make_maintenance_due(repo)
    for name, value in {"COUNT": "2", "KEY_0": "test.inherited", "VALUE_0": "kept",
                        "KEY_1": "maintenance.autoDetach", "VALUE_1": "true"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    assert commit(repo)
    assert_maintenance_ended(repo, inherited="kept")
