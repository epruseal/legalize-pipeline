"""#162: a precedent commit contains only the requested file when its name has pattern characters."""

from pathlib import Path

import pytest

from precedents.git_engine import commit_precedent
from tests.git_fault import git, new_repo

PARSED = {"판례정보일련번호": "1", "사건번호": "2024다1", "선고일자": "20240101"}
# Each requested name is a pattern that also matches the other name.
NAMES = pytest.mark.parametrize("name, other", [
    ("판결[1].md", "판결1.md"),
    ("판결?.md", "판결1.md"),
    ("판결*.md", "판결1.md"),
], ids=["brackets", "question mark", "star"])
CHANGES = pytest.mark.parametrize("change", [lambda path: path.write_text("edited"), Path.unlink],
                                  ids=["edited", "deleted"])


def _publish(repo: Path, *names: str) -> None:
    for name in names:
        (repo / name).write_text("published")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "published")


def _names(repo: Path, *command: str) -> list[str]:
    return git(repo, "-c", "core.quotePath=false", *command, "--name-status", "--no-renames").splitlines()


@NAMES
@CHANGES
def test_commit_contains_only_the_requested_file(tmp_path, name, other, change):
    repo = new_repo(tmp_path / "repo")
    _publish(repo, other)
    change(repo / other)
    (repo / name).write_text("new")
    assert commit_precedent(name, PARSED, cwd=repo)
    assert _names(repo, "diff", "HEAD^", "HEAD") == [f"A\t{name}"]
    assert _names(repo, "diff", "--cached") == []


@NAMES
@CHANGES
def test_unchanged_document_makes_no_commit(tmp_path, name, other, change):
    repo = new_repo(tmp_path / "repo")
    _publish(repo, name, other)
    head = git(repo, "rev-parse", "HEAD")
    change(repo / other)
    assert commit_precedent(name, PARSED, cwd=repo, skip_dedup=True) is None
    assert git(repo, "rev-parse", "HEAD") == head
    assert _names(repo, "diff", "--cached") == []


@NAMES
def test_staged_change_of_another_document_stays_staged(tmp_path, name, other):
    repo = new_repo(tmp_path / "repo")
    _publish(repo, name, other)
    (repo / other).write_text("edited")
    git(repo, "add", "-A")
    assert commit_precedent(name, PARSED, cwd=repo, skip_dedup=True) is None
    (repo / name).write_text("new")
    assert commit_precedent(name, PARSED, cwd=repo, skip_dedup=True)
    assert _names(repo, "diff", "HEAD^", "HEAD") == [f"M\t{name}"]
    assert _names(repo, "diff", "--cached") == [f"M\t{other}"]


@pytest.mark.parametrize("variable", ["GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"])
def test_inherited_path_setting_does_not_stop_the_commit(tmp_path, monkeypatch, variable):
    repo = new_repo(tmp_path / "repo", commit="initial")
    (repo / "판결.md").write_text("new")
    monkeypatch.setenv(variable, "1")
    assert commit_precedent("판결.md", PARSED, cwd=repo)
