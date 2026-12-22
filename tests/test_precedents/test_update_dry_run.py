"""#121: ``precedents.update --dry-run`` writes no file. A real run still fills both caches."""

import logging
import runpy
import sys
from pathlib import Path

import pytest
import responses

import precedents.api_client as prec_api
import precedents.cache as prec_cache
from core.throttle import Throttle
from tests.git_fault import git, new_repo

BASE = "https://www.law.go.kr/DRF"
NO_RESULT = "<Law>일치하는 판례가 없습니다.</Law>"


def _detail(serial: str, case_no: str) -> bytes:
    return f"""<PrecService>
  <판례정보일련번호>{serial}</판례정보일련번호>
  <사건번호>{case_no}</사건번호>
  <선고일자>20240101</선고일자>
  <법원명>대법원</법원명>
  <법원종류코드>400201</법원종류코드>
  <사건종류명>민사</사건종류명>
  <판례내용>본문</판례내용>
</PrecService>
""".encode("utf-8")


@pytest.fixture
def cache_dir(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "cache" / "precedent"
    monkeypatch.setattr(prec_cache, "PREC_CACHE_DIR", path)
    monkeypatch.setattr(prec_api, "LAW_API_KEY", "testkey")
    monkeypatch.setattr(prec_api, "_throttle", Throttle(delay_seconds=0))
    # From Git 2.55, a commit can leave a background maintenance process that holds a lock file in
    # .git for a moment. The file comparison then reports a change that the CLI did not make.
    for name, value in (("COUNT", "1"), ("KEY_0", "maintenance.auto"), ("VALUE_0", "false")):
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    return path


def _files(root: Path) -> dict[str, bytes | None]:
    """Map each path below ``root``, ``.git`` included, to its content. A directory maps to None."""
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def _run_cli(repo: Path, monkeypatch, *args: str) -> None:
    """Run ``python -m precedents.update`` in this process. Only the HTTP responses are injected.

    The date search lists serials 1 and 2. The detail API has serials 1 and 3 and has no result
    for 2 and 5. A request for another serial fails and counts as an error.
    """
    listed = "".join(f"<prec><판례일련번호>{s}</판례일련번호><선고일자>20240101</선고일자></prec>" for s in "12")
    monkeypatch.setattr(sys, "argv", ["precedents.update", "--output-dir", str(repo), *args])
    # runpy warns when another test already imported the module.
    monkeypatch.delitem(sys.modules, "precedents.update", raising=False)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
        http.get(f"{BASE}/lawSearch.do", body=f"<PrecSearch><totalCnt>2</totalCnt>{listed}</PrecSearch>")
        details = {"1": _detail("1", "2024다1"), "2": NO_RESULT, "3": _detail("3", "2024다3"), "5": NO_RESULT}
        for serial, body in details.items():
            http.get(f"{BASE}/lawService.do", body=body,
                     match=[responses.matchers.query_param_matcher({"ID": serial}, strict_match=False)])
        runpy.run_module("precedents.update", run_name="__main__")


def test_dry_run_with_an_empty_cache_writes_no_file(tmp_path, cache_dir, monkeypatch, capsys):
    repo = new_repo(tmp_path / "repo", commit="initial")
    before = _files(tmp_path)
    _run_cli(repo, monkeypatch, "--dry-run")
    assert _files(tmp_path) == before
    assert "found=2 date_found=2 id_window_found=0 committed=0 no_result=1 errors=0" in capsys.readouterr().out


@pytest.mark.parametrize("index", ["complete", "missing"])
def test_dry_run_keeps_the_existing_caches_and_reports_what_a_real_run_writes(
    tmp_path, cache_dir, monkeypatch, capsys, caplog, index,
):
    repo = new_repo(tmp_path / "repo")
    (repo / "old.md").write_text("---\n판례일련번호: '2'\n---\n", encoding="utf-8")
    git(repo, "add", "old.md")
    git(repo, "commit", "-q", "-m", "initial")
    if index == "missing":
        # The ID window comes from HEAD, so the result is the same (#159).
        (repo / ".git" / "index").unlink()
    # The cached detail of serial 1 has another case number, so the log shows which detail was used.
    prec_cache.put_detail("1", _detail("1", "2023다9"))
    prec_cache.add_no_result_id("4")
    before = _files(tmp_path)
    with caplog.at_level(logging.INFO):
        # The ID window is 2 to 5. Serials 3 and 5 come only from the window, and a real run does
        # not record a no-result serial that comes only from there.
        _run_cli(repo, monkeypatch, "--dry-run", "--refresh-recent", "--id-probe-horizon", "3")
    assert _files(tmp_path) == before
    assert "found=5 date_found=2 id_window_found=4 committed=0 no_result=3 errors=0" in capsys.readouterr().out
    assert [m for m in caplog.messages if m.startswith("[dry-run]")] == [
        "[dry-run] Would write: 민사/대법원/대법원_2024-01-01_2024다1.md",
        "[dry-run] Would record no-result: 2",
        "[dry-run] Would write: 민사/대법원/대법원_2024-01-01_2024다3.md",
    ]


def test_real_run_writes_the_detail_cache_and_the_no_result_list(tmp_path, cache_dir, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    _run_cli(repo, monkeypatch)
    assert _files(cache_dir) == {"1.xml": _detail("1", "2024다1"), "_no_result_ids.txt": b"2\n"}
    assert (repo / "민사/대법원/대법원_2024-01-01_2024다1.md").is_file()


def test_real_run_without_index_and_files_keeps_the_committed_documents(tmp_path, cache_dir, monkeypatch, capsys):
    """#159: the ID window of such a repository finds serial 3, and HEAD has serial 2 at the path of serial 3."""
    origin = new_repo(tmp_path / "origin")
    path = "민사/대법원/대법원_2024-01-01_2024다3.md"
    (origin / path).parent.mkdir(parents=True)
    (origin / path).write_text("---\n판례일련번호: '2'\n---\n", encoding="utf-8")
    git(origin, "add", "-A")
    git(origin, "commit", "-q", "-m", "initial")
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", "--no-checkout", str(origin), str(repo))
    prec_cache.add_no_result_id("4")
    _run_cli(repo, monkeypatch, "--id-probe-horizon", "3")
    assert "id_window_found=4 committed=2 no_result=3 errors=0" in capsys.readouterr().out
    assert git(repo, "grep", "-h", "^판례일련번호", "HEAD", "--", path) == "판례일련번호: '2'"
    assert "판례일련번호: '3'" in git(repo, "show", f"HEAD:{path.replace('.md', '_3.md')}")


def test_real_run_counts_an_unreadable_committed_document_as_an_error(tmp_path, cache_dir, monkeypatch, capsys):
    """#159: the run does not replace the document of HEAD when it cannot read the serial."""
    repo = new_repo(tmp_path / "repo")
    path = "민사/대법원/대법원_2024-01-01_2024다1.md"
    (repo / path).parent.mkdir(parents=True)
    (repo / path).write_text("---\n판례일련번호: '9'\n---\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "initial")
    head, blob = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", f"HEAD:{path}")
    (repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
    (repo / path).unlink()
    with pytest.raises(SystemExit, match="errors=1"):
        _run_cli(repo, monkeypatch)
    assert "committed=0 no_result=1 errors=1" in capsys.readouterr().out
    assert git(repo, "rev-parse", "HEAD") == head
    assert not (repo / path).exists()
