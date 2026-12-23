"""#103: the scheduled precedent update prints its stats line and fails when any candidate fails."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from precedents.converter import get_precedent_path, parse_precedent_xml, reset_path_registry
from tests.git_fault import git, new_repo, wrap_git

PIPELINE_ROOT = Path(__file__).resolve().parents[2]
COMMIT = '*" commit -m "*'
ADD = '*" add "*'
INCOMPLETE = "Precedent update incomplete"


def _xml(serial: str, *, case: str = "", day: str = "") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PrecService>
  <판례정보일련번호>{serial}</판례정보일련번호>
  <사건명>테스트</사건명>
  <사건번호>2024다{case or serial}</사건번호>
  <선고일자>2024010{day or serial[-1]}</선고일자>
  <법원명>대법원</법원명>
  <법원종류코드>400201</법원종류코드>
  <사건종류명>민사</사건종류명>
  <판례내용>본문</판례내용>
</PrecService>
""".encode("utf-8")


# The child replaces the two API calls, then runs the module as ``python -m precedents.update``.
# Detail calls for serials in ``fail`` raise, serials in ``no_result`` raise NoResultError.
_DRIVER = """
import json, os, runpy, sys
import precedents.api_client as api
spec = json.loads(os.environ["PREC_TEST_SPEC"])
def search_precedents(*, query, page, display, sort, date_range):
    return {"totalCnt": len(spec["serials"]),
            "precedents": [{"판례일련번호": s, "선고일자": "2024010" + s[-1]} for s in spec["serials"]]}
def get_precedent_detail(prec_id, *, refresh=False, write_cache=True):
    if prec_id in spec["fail"]:
        raise RuntimeError("detail API unavailable for " + prec_id)
    if prec_id in spec["no_result"]:
        raise api.NoResultError(prec_id, "missing")
    return spec["xml"][prec_id].encode("utf-8")
api.search_precedents = search_precedents
api.get_precedent_detail = get_precedent_detail
sys.argv = ["precedents.update", *spec["args"]]
runpy.run_module("precedents.update", run_name="__main__", alter_sys=True)
"""


@pytest.fixture
def cache_root(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    (root / "precedent").mkdir(parents=True)
    monkeypatch.setenv("LEGALIZE_CACHE_DIR", str(root))
    return root


def _cli(repo: Path, *args: str, serials=("1", "2"), fail=(), no_result=(), cases=None, merge_streams=False):
    spec = {
        "serials": list(serials),
        "fail": list(fail),
        "no_result": list(no_result),
        "xml": {s: _xml(s, **({"case": cases.get(s, "1"), "day": "1"} if cases is not None else {})).decode("utf-8")
                for s in serials},
        "args": ["--output-dir", str(repo), *args],
    }
    env = os.environ.copy()
    env["PREC_TEST_SPEC"] = json.dumps(spec)
    # Keep the default pipe buffering, so the order test detects a missing flush.
    env.pop("PYTHONUNBUFFERED", None)
    return subprocess.run(
        [sys.executable, "-c", _DRIVER],
        cwd=PIPELINE_ROOT, env=env, text=True, timeout=120,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_streams else subprocess.PIPE,
    )


def _stats(found=2, committed=0, no_result=0, errors=0) -> str:
    return (
        f"found={found} date_found={found} id_window_found=0 committed={committed} "
        f"no_result={no_result} errors={errors}"
    )


def _serial_commits(repo: Path) -> list[str]:
    body = git(repo, "log", "--format=%B", "HEAD")
    return [line for line in body.splitlines() if line.startswith("판례일련번호: ")]


def _assert_failed(result, stats: str, errors: int) -> None:
    assert result.returncode == 1, result.stderr
    assert result.stdout.strip() == stats
    assert f"{INCOMPLETE}: errors={errors}" in result.stderr
    assert INCOMPLETE not in result.stdout
    assert "Traceback" not in result.stderr


def test_normal_run_prints_the_stats_line_and_succeeds(tmp_path, cache_root):
    repo = new_repo(tmp_path / "repo", commit="initial")
    result = _cli(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == _stats(committed=2)
    assert "Traceback" not in result.stderr
    assert INCOMPLETE not in result.stderr
    assert _serial_commits(repo) == ["판례일련번호: 2", "판례일련번호: 1"]


@pytest.mark.parametrize("no_result", [["2"], ["1", "2"]], ids=["one", "all"])
def test_no_result_is_not_an_error(tmp_path, cache_root, no_result):
    repo = new_repo(tmp_path / "repo", commit="initial")
    result = _cli(repo, no_result=no_result)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == _stats(committed=2 - len(no_result), no_result=len(no_result))
    # The negative cache is written under the test cache, not the shared cache.
    assert (cache_root / "precedent" / "_no_result_ids.txt").read_text(encoding="utf-8").split() == no_result


@pytest.mark.parametrize("pattern", [COMMIT, ADD], ids=["commit", "add"])
def test_failed_git_write_prints_stats_and_fails(tmp_path, cache_root, monkeypatch, pattern):
    repo = new_repo(tmp_path / "repo", commit="initial")
    head = git(repo, "rev-parse", "HEAD")
    wrap_git(tmp_path, monkeypatch, pattern, "exit 1")
    result = _cli(repo)
    _assert_failed(result, _stats(errors=2), 2)
    assert git(repo, "rev-parse", "HEAD") == head


def test_failed_second_commit_keeps_the_first_commit_and_fails(tmp_path, cache_root, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="initial")
    # Only the commit of serial 2 fails. Serial 1 comes first and is committed.
    wrap_git(tmp_path, monkeypatch, '*"판례일련번호: 2"*', "exit 1")
    result = _cli(repo)
    _assert_failed(result, _stats(committed=1, errors=1), 1)
    assert _serial_commits(repo) == ["판례일련번호: 1"]


def test_failed_detail_api_call_fails_and_the_rest_is_committed(tmp_path, cache_root):
    repo = new_repo(tmp_path / "repo", commit="initial")
    result = _cli(repo, fail=["1"])
    _assert_failed(result, _stats(committed=1, errors=1), 1)
    assert _serial_commits(repo) == ["판례일련번호: 2"]


def _documents(repo: Path) -> dict[str, str]:
    """Return the serial of each committed document by its name without the common part."""
    names = git(repo, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    return {Path(name).stem.removeprefix("대법원_2024-01-01_"):
            re.search(r"^판례일련번호: '?(\d+)", git(repo, "show", f"HEAD:{name}"), re.M)[1] for name in names}


# Each run is (serials, options). ``commit_fails`` is a serial. All the documents have the same name,
# but serial 3 is the merged case "1, 2", so its name is the name that serial 2 gets as a suffix.
@pytest.mark.parametrize("runs, expected", [
    # Serial 1 reserves the name and fails, so serial 2 gets the suffix. Then serial 1 is gone.
    ([(["1", "2"], {"commit_fails": "1"}), (["1", "2"], {"no_result": ["1"]})], {"2024다1_2": "2"}),
    # Serial 1 fails before it reserves the name, so serial 2 gets the name.
    ([(["1", "2"], {"fail": ["1"]}), (["1", "2"], {})], {"2024다1": "2", "2024다1_1": "1"}),
    # Serial 2 has the name. Serial 1 comes first, reserves the name and fails.
    ([(["2"], {}), (["1", "2"], {"commit_fails": "1"}), (["2"], {})], {"2024다1": "2"}),
    # Serial 1 fails, and serial 2 gets the suffix twice. Then serial 1 is gone.
    ([(["3"], {}), (["1", "2"], {"commit_fails": "1"}), (["2"], {})], {"2024다1_2": "3", "2024다1_2_2": "2"}),
    # #176: no failure. The order is the string order, so serial 10 comes before serial 9.
    ([(["9"], {}), (["9", "10"], {})], {"2024다1": "9", "2024다1_10": "10"}),
    # #176: the source publishes the smaller serial later.
    ([(["2"], {}), (["1", "2"], {})], {"2024다1": "2", "2024다1_1": "1"}),
    # Serial 1 has the name and serial 3 has the suffixed name. Serial 2 must not replace serial 3.
    ([(["1", "3"], {}), (["2"], {})], {"2024다1": "1", "2024다1_2": "3", "2024다1_2_2": "2"}),
], ids=["commit-fails", "detail-fails", "published-then-fails", "suffix-twice", "more-digits", "smaller-later",
        "suffix-taken"])
def test_a_document_keeps_its_published_path(tmp_path, cache_root, monkeypatch, runs, expected):
    # #118: the workflow pushes the commits of a failed run, so the next run must accept its paths.
    repo = new_repo(tmp_path / "repo", commit="initial")
    for index, (serials, options) in enumerate(runs):
        options = dict(options)
        commit_fails = options.pop("commit_fails", None)
        with monkeypatch.context() as patch:
            if commit_fails:
                (tmp_path / str(index)).mkdir()
                wrap_git(tmp_path / str(index), patch, f'*"판례일련번호: {commit_fails} "*', "exit 1")
            result = _cli(repo, serials=serials, cases={"3": "1, 2"}, **options)
        assert result.returncode == int("commit_fails" in runs[index][1] or "fail" in options), result.stderr
        # The next workflow run starts from a clean checkout.
        git(repo, "reset", "-q", "--hard")
        git(repo, "clean", "-qfd")
    assert _documents(repo) == expected


def test_failed_markdown_write_fails(tmp_path, cache_root):
    repo = new_repo(tmp_path / "repo", commit="initial")
    reset_path_registry()
    target = repo / get_precedent_path(parse_precedent_xml(_xml("1")))
    reset_path_registry()
    # A non-empty directory at the target path makes the atomic rename fail.
    target.mkdir(parents=True)
    (target / "keep").write_text("x", encoding="utf-8")
    result = _cli(repo)
    _assert_failed(result, _stats(committed=1, errors=1), 1)
    assert _serial_commits(repo) == ["판례일련번호: 2"]


def test_dry_run_with_a_failed_detail_api_call_fails(tmp_path, cache_root):
    repo = new_repo(tmp_path / "repo", commit="initial")
    head = git(repo, "rev-parse", "HEAD")
    result = _cli(repo, "--dry-run", fail=["2"])
    _assert_failed(result, _stats(errors=1), 1)
    assert git(repo, "rev-parse", "HEAD") == head
    assert not [p for p in repo.rglob("*.md") if ".git" not in p.parts]


def test_stats_line_comes_before_the_failure_message(tmp_path, cache_root):
    repo = new_repo(tmp_path / "repo", commit="initial")
    result = _cli(repo, fail=["1", "2"], merge_streams=True)
    assert result.returncode == 1
    out = result.stdout
    assert out.index(_stats(errors=2)) < out.index(f"{INCOMPLETE}: errors=2")
