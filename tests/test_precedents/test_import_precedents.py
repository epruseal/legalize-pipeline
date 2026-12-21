"""#94: the precedent import stops on a failed Git lookup and ends with a non-zero exit code on item errors."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import precedents.import_precedents as import_mod
from core.publication import PublicationReadError
from tests.git_fault import FAILURES, git, new_repo, wrap_git

PIPELINE_ROOT = Path(__file__).resolve().parents[2]
LOG = '*" log --oneline HEAD "*'
COMMIT = '*" commit -m "*'


def _xml(serial: str, case_no: str) -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PrecService>
  <판례정보일련번호>{serial}</판례정보일련번호>
  <사건명>테스트</사건명>
  <사건번호>{case_no}</사건번호>
  <선고일자>2024010{serial[-1]}</선고일자>
  <법원명>대법원</법원명>
  <법원종류코드>400201</법원종류코드>
  <사건종류명>민사</사건종류명>
  <판례내용>본문</판례내용>
</PrecService>
""".encode("utf-8")


@pytest.fixture
def cache_root(tmp_path, monkeypatch):
    """A cache with two valid precedents. The module and a child process read it."""
    root = tmp_path / "cache"
    prec = root / "precedent"
    prec.mkdir(parents=True)
    (prec / "1.xml").write_bytes(_xml("1", "2024다1"))
    (prec / "2.xml").write_bytes(_xml("2", "2024다2"))
    monkeypatch.setattr(import_mod, "PREC_CACHE_DIR", prec)
    monkeypatch.setenv("LEGALIZE_CACHE_DIR", str(root))
    return root


def _cli(*args: str) -> subprocess.CompletedProcess:
    # The child reads LEGALIZE_CACHE_DIR and PATH from the test environment.
    return subprocess.run(
        [sys.executable, "-m", "precedents.import_precedents", *args],
        cwd=PIPELINE_ROOT, capture_output=True, text=True, env=os.environ.copy(), timeout=120,
    )


def _md_files(repo: Path) -> list[Path]:
    return sorted(p for p in repo.rglob("*.md") if ".git" not in p.parts)


def _serial_commits(repo: Path) -> list[str]:
    body = git(repo, "log", "--format=%B", "HEAD")
    return [line for line in body.splitlines() if line.startswith("판례일련번호: ")]


@pytest.mark.parametrize("action,status", FAILURES)
def test_failed_duplicate_lookup_stops_the_run(tmp_path, cache_root, monkeypatch, action, status):
    repo = new_repo(tmp_path / "repo", commit="initial")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, LOG, action)
    with pytest.raises(PublicationReadError, match=rf"^Cannot read publication history: git log {status}$"):
        import_mod.run(git=True, output_dir=repo)
    assert git(repo, "rev-parse", "HEAD") == head
    # The run stops at the first entry, so the second entry is not written.
    assert len(_md_files(repo)) == 1


def test_cli_with_a_failed_duplicate_lookup_does_not_succeed(tmp_path, cache_root, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, LOG, "kill -KILL $$")
    result = _cli("--git", "--output-dir", str(repo))
    assert result.returncode == 1
    assert "Cannot read publication history: git log (signal SIGKILL)" in result.stderr
    assert "converted=" not in result.stdout
    assert git(repo, "rev-parse", "HEAD") == head


def test_cli_normal_git_run_succeeds_and_a_rerun_adds_nothing(tmp_path, cache_root):
    repo = new_repo(tmp_path / "repo", commit="initial")
    result = _cli("--git", "--output-dir", str(repo))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "total=2 converted=2 skipped_errors=0 skipped_empty=0"
    assert _serial_commits(repo) == ["판례일련번호: 2", "판례일련번호: 1"]
    head = git(repo, "rev-parse", "HEAD")

    rerun = _cli("--git", "--output-dir", str(repo))
    assert rerun.returncode == 0, rerun.stderr
    assert git(repo, "rev-parse", "HEAD") == head


def test_failed_commit_is_counted_and_the_run_continues(tmp_path, cache_root, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, COMMIT, "exit 1")
    stats = import_mod.run(git=True, output_dir=repo)
    assert stats["converted"] == 0
    assert stats["skipped_errors"] == 2
    # Both entries were tried: both files are written.
    assert len(_md_files(repo)) == 2
    assert git(repo, "rev-parse", "HEAD") == head


def test_cli_with_a_failed_commit_prints_stats_and_fails(tmp_path, cache_root, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    wrap_git(tmp_path, monkeypatch, COMMIT, "exit 1")
    result = _cli("--git", "--output-dir", str(repo))
    assert result.returncode == 1
    assert result.stdout.strip() == "total=2 converted=0 skipped_errors=2 skipped_empty=0"
    assert "Precedent import incomplete: skipped_errors=2" in result.stderr


def test_cli_without_git_counts_a_damaged_file_and_fails(tmp_path, cache_root):
    (cache_root / "precedent" / "3.xml").write_bytes(b"<PrecService><broken")
    out = tmp_path / "out"
    result = _cli("--output-dir", str(out))
    assert result.returncode == 1
    assert result.stdout.strip() == "total=3 converted=2 skipped_errors=1 skipped_empty=0"
    assert len(_md_files(out)) == 2


def test_cli_without_git_succeeds_on_a_clean_cache(tmp_path, cache_root):
    (cache_root / "precedent" / "4.xml").write_bytes(
        '<?xml version="1.0" encoding="UTF-8"?><PrecService><판례정보일련번호></판례정보일련번호></PrecService>'.encode()
    )
    out = tmp_path / "out"
    result = _cli("--output-dir", str(out))
    # A record without a serial is skipped_empty, which is not an error.
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "total=3 converted=2 skipped_errors=0 skipped_empty=1"
    assert len(_md_files(out)) == 2


def test_only_the_failed_commit_is_counted_and_the_next_entry_is_committed(tmp_path, cache_root, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    marker = tmp_path / "failed-once"
    wrap_git(tmp_path, monkeypatch, COMMIT, f'if [ ! -e "{marker}" ]; then : > "{marker}"; exit 1; fi')
    result = _cli("--git", "--output-dir", str(repo))
    assert result.returncode == 1
    assert result.stdout.strip() == "total=2 converted=1 skipped_errors=1 skipped_empty=0"
    # Entries run by 선고일자, so serial 1 fails and serial 2 is committed after it.
    assert _serial_commits(repo) == ["판례일련번호: 2"]


def test_dry_run_with_a_damaged_file_fails(tmp_path, cache_root):
    (cache_root / "precedent" / "3.xml").write_bytes(b"<PrecService><broken")
    out = tmp_path / "out"
    result = _cli("--dry-run", "--output-dir", str(out))
    assert result.returncode == 1
    assert result.stdout.strip() == "total=3 converted=2 skipped_errors=1 skipped_empty=0"
    assert not out.exists()


def test_cli_names_a_cached_no_result_response_and_fails(tmp_path, cache_root):
    (cache_root / "precedent" / "5.xml").write_bytes(
        '<?xml version="1.0" encoding="UTF-8"?><Law>일치하는 판례가 없습니다.</Law>'.encode()
    )
    out = tmp_path / "out"
    result = _cli("--output-dir", str(out))
    assert result.returncode == 1
    assert result.stdout.strip() == "total=3 converted=2 skipped_errors=1 skipped_empty=0"
    assert "ERROR Skipping error XML: 5.xml" in result.stderr
