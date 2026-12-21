"""#85: the migration does not read a failed status as a clean tree."""

import subprocess

import pytest

from laws import migrate_ministry_paths as migrate
from tests.git_fault import FAILURES, new_repo, wrap_git


def _report(repo):
    source = repo / "kr" / "a" / "old.md"
    source.parent.mkdir(parents=True)
    source.write_text("본문")
    target = repo / "kr" / "a" / "new.md"
    return migrate.MigrationReport(ops=[migrate.MigrationOp(
        law_id="1", winner=source, losers=[], canonical=target, needs_rename=True,
    )]), source, target


@pytest.mark.parametrize("action,status", FAILURES)
def test_failed_status_stops_the_migration(tmp_path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo", commit="initial")
    monkeypatch.setattr(migrate, "LAW_REPO", repo)
    report, source, target = _report(repo)
    wrap_git(tmp_path, monkeypatch, '*" status --porcelain "*', action)
    with pytest.raises(subprocess.CalledProcessError):
        migrate.apply_ops(report)
    assert source.exists() and not target.exists()


def test_dirty_tree_stops_the_migration_as_before(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    monkeypatch.setattr(migrate, "LAW_REPO", repo)
    report, source, target = _report(repo)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    with pytest.raises(SystemExit):
        migrate.apply_ops(report)
    assert source.exists() and not target.exists()
