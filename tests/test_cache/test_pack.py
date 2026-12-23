"""Tests for cache/pack.py."""

import json
import os
import re
import shutil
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


@pytest.mark.parametrize("law_repo", ["default", "elsewhere"])
def test_manifest_records_the_law_checkout_and_no_leftover_precedent_checkout(tmp_path: Path, monkeypatch, law_repo):
    # This is the layout of a self-hosted runner. The weekly release workflow used it until #156.
    # #107: daily-precedent-update.yml leaves WORKSPACE_ROOT/precedent-kr there.
    # Before #107, pack.py read precedent-kr beside WORKSPACE_ROOT.
    # #93: pack.py read legalize-kr from WORKSPACE_ROOT, which is not a repository.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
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
    # A local .env must not set a path. python-dotenv reads PYTHON_DOTENV_DISABLED from version 1.2.0.
    env = dict(os.environ, WORKSPACE_ROOT=str(workspace_root), PYTHON_DOTENV_DISABLED="1",
               PRECEDENT_KR_REPO=str(workspace_root / "precedent-kr"))
    env.pop("LEGALIZE_KR_REPO", None)
    if law_repo == "elsewhere":
        law = new_repo(tmp_path / "other-law", commit="other law")
        env["LEGALIZE_KR_REPO"] = str(law)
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
    markdown = (staging / "manifest.md").read_text(encoding="utf-8")
    assert f"| legalize-kr | `{commits['legalize-kr']}` |" in markdown
    assert "| precedent-kr | N/A |" in markdown


PIPELINE = Path(__file__).resolve().parents[2]


def unpack_commands(markdown: str) -> str:
    """Return the one shell block that decompresses the archive."""
    blocks = re.findall(r"^```(?:sh|bash)\n(.*?)^```$", markdown, re.DOTALL | re.MULTILINE)
    (block,) = [block for block in blocks if "zstd -d" in block]
    return block


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd is not installed")
@pytest.mark.parametrize("guide", ["README", "release notes"])
def test_unpack_commands_put_the_released_archive_below_the_cache_folder(tmp_path: Path, guide):
    # #146: the commands put detail/, history/ and the others beside .cache. The release notes
    # also named a file of the next day, because the archive build passed UTC midnight.
    # The weekly release workflow is gone (#156), but its releases stay available for download.
    root, staging, user = tmp_path / "root", tmp_path / "staging", tmp_path / "user"
    names = ("detail", "history", "precedent", "images", "admrule", "ordinance")
    for name in names:
        (root / ".cache" / name).mkdir(parents=True)
        (root / ".cache" / name / "1.xml").write_text(name)
    staging.mkdir()
    # An interrupted run left these files. cache-20261031 was built in this state.
    for name in ("cache-20191226.tar.zst.part000", "manifest.json", "manifest.md"):
        (staging / name).write_text("leftover")
    # The workflow built the published archives with this command. The date is not the current date here.
    subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c",
         'tar --use-compress-program="zstd -19 --long=27 -T0" -cf - -C .cache "$@" '
         '| split -b 1900M -d -a 3 - "$STAGING/cache-20200102.tar.zst.part"', "bash", *names],
        cwd=root, env=dict(os.environ, STAGING=str(staging)), check=True)

    if guide == "README":
        commands = unpack_commands((PIPELINE / "README.md").read_text(encoding="utf-8"))
        commands = commands.replace("YYYYMMDD", "20200102")
    else:
        markdown = tmp_path / "manifest.md"
        subprocess.run(
            [sys.executable, "-m", "cache.pack", "--staging", str(staging), "--cache-root", str(root / ".cache"),
             "--manifest", str(tmp_path / "manifest.json"), "--markdown", str(markdown)],
            cwd=PIPELINE, env=dict(os.environ, WORKSPACE_ROOT=str(root), LEGALIZE_KR_REPO=str(tmp_path / "no-law-repo")),
            check=True,
        )
        notes = markdown.read_text(encoding="utf-8")
        assert "`cache-20200102.tar.zst.part*`" in notes  # the download guide
        commands = unpack_commands(notes)

    # The user has only the parts of the release.
    user.mkdir()
    for part in staging.glob("cache-20200102.tar.zst.part*"):
        shutil.copy(part, user)
    subprocess.run(["bash", "-e", "-o", "pipefail", "-c", commands], cwd=user, check=True)
    unpacked = {p.relative_to(user).as_posix(): p.read_text() for p in user.rglob("*")
                if p.is_file() and ".part" not in p.name}
    assert unpacked == {f".cache/{name}/1.xml": name for name in names}
