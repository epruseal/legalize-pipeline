"""Run ``python -m laws.update`` without an API key (#143)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from core.recovery import defer_revision
from tests.git_fault import git, new_repo


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("options", [[], ["--dry-run"]])
@pytest.mark.parametrize("pending", [False, True])
def test_update_without_a_key_fails_and_writes_nothing(tmp_path, options, pending):
    # Before, the run rewrote metadata.json and ended with 0. With a pending revision, it ended with 1
    # but also rewrote metadata.json.
    repo = new_repo(tmp_path / "legalize-kr", commit="initial")
    (repo / "metadata.json").write_text("old")
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / ".checkpoint.json").write_text("{}")
    if pending:
        defer_revision(repo, "laws", "10", {"공포일자": "20200101"})
    before = _files(tmp_path)
    env = {key: value for key, value in os.environ.items() if key != "LAW_API_KEY"}
    # An empty value stays, so a local .env cannot set these variables.
    env.update(LAW_OC="", WORKSPACE_ROOT=str(tmp_path), LEGALIZE_CACHE_DIR=str(tmp_path / ".cache"),
               LEGALIZE_KR_REPO=str(repo))
    result = subprocess.run(
        [sys.executable, "-m", "laws.update", "--days", "14", "--backfill-missing-from-cache", *options],
        cwd=Path(__file__).resolve().parents[2], env=env, capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    assert "No API key (LAW_OC) configured. Cannot update." in result.stderr
    assert _files(tmp_path) == before
    assert git(repo, "status", "--porcelain") == "?? metadata.json"
