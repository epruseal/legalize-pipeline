"""Tests for cache/pack.py."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cache.pack import collect_files, collect_source_commits, git_head
from core.publication import PublicationReadError
from tests.git_fault import FAILURES, damage_head_ref, git, new_repo, wrap_git


def test_collect_files_reports_all_top_level_cache_subdirs(tmp_path: Path):
    cache_root = tmp_path / ".cache"
    for rel in [
        "detail/1.xml",
        "history/민법.json",
        "precedent/1.xml",
        "images/a.png",
        "admrule/1.xml",
        "ordinance/1.xml",
    ]:
        path = cache_root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")

    files, subdirs = collect_files(cache_root)

    assert {entry["path"] for entry in files} == {
        "detail/1.xml",
        "history/민법.json",
        "precedent/1.xml",
        "images/a.png",
        "admrule/1.xml",
        "ordinance/1.xml",
    }
    assert {name: stats["file_count"] for name, stats in subdirs.items()} == {
        "detail": 1,
        "history": 1,
        "precedent": 1,
        "images": 1,
        "admrule": 1,
        "ordinance": 1,
    }


def test_git_head_reads_a_commit(tmp_path: Path):
    repo = new_repo(tmp_path / "repo", commit="initial")
    assert git_head(repo) == git(repo, "rev-parse", "HEAD")


def test_git_head_is_none_without_a_repository_or_head(tmp_path: Path, monkeypatch):
    # Stop Git at the test folder so an enclosing repository does not answer.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "plain").mkdir()
    assert git_head(tmp_path / "missing") is None
    assert git_head(tmp_path / "plain") is None
    assert git_head(new_repo(tmp_path / "unborn")) is None


@pytest.mark.parametrize("action,status", FAILURES)
def test_git_head_refuses_a_failed_head_read(tmp_path: Path, monkeypatch, action, status):
    # #85: before, any failure became null, the same as "no repository", in the manifest.
    repo = new_repo(tmp_path / "repo", commit="initial")
    wrap_git(tmp_path, monkeypatch, '*" rev-parse HEAD "*', action)
    with pytest.raises(RuntimeError, match=rf"^Cannot read the HEAD commit of repo: git rev-parse {status}$"):
        git_head(repo)


def test_git_head_refuses_a_damaged_head_reference(tmp_path: Path):
    repo = new_repo(tmp_path / "repo", commit="initial")
    damage_head_ref(repo)
    with pytest.raises(PublicationReadError):
        git_head(repo)


@pytest.mark.parametrize("action,status", FAILURES[:2])
def test_git_head_refuses_a_signal_on_an_unborn_head_too(tmp_path: Path, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo")
    wrap_git(tmp_path, monkeypatch, '*" rev-parse HEAD "*', action)
    with pytest.raises(RuntimeError, match=rf"^Cannot read the HEAD commit of repo: git rev-parse {status}$"):
        git_head(repo)


def test_collect_source_commits_reads_legalize_kr_from_the_law_checkout(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    law = new_repo(tmp_path / "law", commit="law")
    assert collect_source_commits(law)["legalize-kr"] == git(law, "rev-parse", "HEAD")
    assert collect_source_commits(tmp_path / "missing")["legalize-kr"] is None


@pytest.mark.parametrize("action,status", FAILURES)
def test_collect_source_commits_refuses_a_failed_law_head_read(tmp_path: Path, monkeypatch, action, status):
    # Only the law checkout fails, so the error cannot come from the pipeline HEAD read.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    law = new_repo(tmp_path / "law", commit="law")
    wrap_git(tmp_path, monkeypatch, f'*" -C {law} rev-parse HEAD "*', action)
    with pytest.raises(RuntimeError, match=rf"^Cannot read the HEAD commit of law: git rev-parse {status}$"):
        collect_source_commits(law)


def test_manifest_does_not_record_a_leftover_precedent_checkout(tmp_path: Path):
    # #107: this is the layout of weekly-cache-release.yml on a self-hosted runner.
    # daily-precedent-update.yml leaves WORKSPACE_ROOT/precedent-kr there.
    # Before #107, pack.py read precedent-kr beside WORKSPACE_ROOT.
    workspace_root = tmp_path / "workspace" / "LEGALIZE-KR-WORKSPACE-ROOT"
    law = new_repo(workspace_root / "legalize-kr", commit="law")
    new_repo(workspace_root / "precedent-kr", commit="leftover")
    new_repo(workspace_root.parent / "precedent-kr", commit="old path")
    persistent = tmp_path / "persistent-cache"
    (persistent / "precedent").mkdir(parents=True)
    (persistent / "precedent" / "1.xml").write_text("x")
    (workspace_root / ".cache").symlink_to(persistent)
    staging = tmp_path / "staging"
    staging.mkdir()
    # Without these variables, core.config uses the paths below WORKSPACE_ROOT.
    env = {k: v for k, v in os.environ.items() if k not in ("LEGALIZE_KR_REPO", "PRECEDENT_KR_REPO")}
    env.update(WORKSPACE_ROOT=str(workspace_root), PYTHON_DOTENV_DISABLED="1")
    subprocess.run(
        [sys.executable, "-m", "cache.pack", "--staging", str(staging),
         "--cache-root", str(workspace_root / ".cache"),
         "--manifest", str(staging / "manifest.json"), "--markdown", str(staging / "manifest.md")],
        cwd=Path(__file__).resolve().parents[2], env=env, check=True,
    )
    commits = json.loads((staging / "manifest.json").read_text(encoding="utf-8"))["source_commits"]
    assert list(commits) == ["legalize-pipeline", "legalize-kr", "precedent-kr"]
    assert commits["legalize-kr"] == git(law, "rev-parse", "HEAD")
    assert commits["precedent-kr"] is None
    assert "| precedent-kr | N/A |" in (staging / "manifest.md").read_text(encoding="utf-8")
