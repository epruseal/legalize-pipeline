"""Tests for admrules/import_admrules.py."""

from admrules import import_admrules
import pytest
from tests.git_fault import new_repo


def test_import_from_cache_writes_markdown(tmp_path, monkeypatch):
    xml = """
    <AdmRulService>
      <행정규칙일련번호>123</행정규칙일련번호>
      <행정규칙명>공공데이터 관리지침</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240504</발령일자>
      <조문내용>제1조 목적</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["123"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: xml)

    counters = import_admrules.import_from_cache(tmp_path)

    assert counters["written"] == 1
    assert (tmp_path / "행정안전부/_본부/고시/공공데이터 관리지침/본문.md").exists()


def test_import_from_cache_commits_in_date_order(tmp_path, monkeypatch):
    new_repo(tmp_path)
    old_xml = """
    <AdmRulService>
      <행정규칙일련번호>200</행정규칙일련번호>
      <행정규칙명>옛 행정규칙</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20200101</발령일자>
      <조문내용>옛 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    new_xml = """
    <AdmRulService>
      <행정규칙일련번호>100</행정규칙일련번호>
      <행정규칙명>새 행정규칙</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20210101</발령일자>
      <조문내용>새 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"100": new_xml, "200": old_xml}
    commits = []
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["100", "200"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])
    monkeypatch.setattr(
        import_admrules,
        "commit_admrule",
        lambda repo, path, msg, date, serial, **kwargs: commits.append(serial) or True,
    )

    counters = import_admrules.import_from_cache(tmp_path, commit=True)

    assert counters["committed"] == 2
    assert commits == ["200", "100"]


def test_import_from_cache_removes_stale_path_when_rule_name_changes(tmp_path, monkeypatch):
    old_xml = """
    <AdmRulService>
      <행정규칙ID>123</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>이전 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240101</발령일자>
      <조문내용>이전 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    new_xml = """
    <AdmRulService>
      <행정규칙ID>123</행정규칙ID>
      <행정규칙일련번호>222</행정규칙일련번호>
      <행정규칙명>새 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240201</발령일자>
      <조문내용>새 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"111": old_xml, "222": new_xml}
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["222", "111"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])

    counters = import_admrules.import_from_cache(tmp_path)

    assert counters["written"] == 2
    assert (tmp_path / "행정안전부/_본부/고시/새 고시/본문.md").exists()
    assert not (tmp_path / "행정안전부/_본부/고시/이전 고시/본문.md").exists()


def test_import_from_cache_tracks_name_changes_by_rule_id(tmp_path, monkeypatch):
    old_xml = """
    <AdmRulService>
      <행정규칙ID>92956</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>이전 소방 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>소방청</소관부처명>
      <발령일자>20240101</발령일자>
      <조문내용>이전 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    new_xml = """
    <AdmRulService>
      <행정규칙ID>92956</행정규칙ID>
      <행정규칙일련번호>222</행정규칙일련번호>
      <행정규칙명>새 소방 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>소방청</소관부처명>
      <발령일자>20240201</발령일자>
      <조문내용>새 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"111": old_xml, "222": new_xml}
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["222", "111"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])

    counters = import_admrules.import_from_cache(tmp_path)

    assert counters["written"] == 2
    assert (tmp_path / "행정안전부/소방청/고시/새 소방 고시/본문.md").exists()
    assert not (tmp_path / "행정안전부/소방청/고시/이전 소방 고시/본문.md").exists()


def test_import_from_cache_deletes_repealed_rule_from_head(tmp_path, monkeypatch):
    active_xml = """
    <AdmRulService>
      <행정규칙ID>92956</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>소방 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>소방청</소관부처명>
      <발령일자>20240101</발령일자>
      <조문내용>본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    repeal_xml = """
    <AdmRulService>
      <행정규칙ID>92956</행정규칙ID>
      <행정규칙일련번호>222</행정규칙일련번호>
      <행정규칙명>소방 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>소방청</소관부처명>
      <발령일자>20240201</발령일자>
      <제개정구분명>폐지</제개정구분명>
      <조문내용>폐지</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"111": active_xml, "222": repeal_xml}
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["222", "111"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])

    counters = import_admrules.import_from_cache(tmp_path)

    assert counters["written"] == 1
    assert counters["deleted"] == 1
    assert not (tmp_path / "행정안전부/소방청/고시/소방 고시/본문.md").exists()


def test_import_from_cache_keeps_rule_when_non_current_revision_is_not_latest(tmp_path, monkeypatch):
    old_xml = """
    <AdmRulService>
      <행정규칙ID>ABC</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>현행 복귀 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240101</발령일자>
      <현행여부>N</현행여부>
      <조문내용>중간 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    latest_xml = """
    <AdmRulService>
      <행정규칙ID>ABC</행정규칙ID>
      <행정규칙일련번호>222</행정규칙일련번호>
      <행정규칙명>현행 복귀 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240201</발령일자>
      <현행여부>Y</현행여부>
      <조문내용>최신 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"111": old_xml, "222": latest_xml}
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["222", "111"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])

    counters = import_admrules.import_from_cache(tmp_path)

    path = tmp_path / "행정안전부/_본부/고시/현행 복귀 고시/본문.md"
    assert counters["written"] == 2
    assert counters["deleted"] == 0
    assert path.exists()
    assert "최신 본문" in path.read_text()


def test_history_replay_keeps_latest_non_current_publication(tmp_path, monkeypatch):
    active_xml = """
    <AdmRulService>
      <행정규칙ID>ABC</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>비현행 전환 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240101</발령일자>
      <현행여부>Y</현행여부>
      <조문내용>현행 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    non_current_xml = """
    <AdmRulService>
      <행정규칙ID>ABC</행정규칙ID>
      <행정규칙일련번호>222</행정규칙일련번호>
      <행정규칙명>비현행 전환 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240201</발령일자>
      <현행여부>N</현행여부>
      <조문내용>비현행 마지막 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"111": active_xml, "222": non_current_xml}
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["222", "111"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])

    counters = import_admrules.import_from_cache(tmp_path)

    assert counters["written"] == 2
    assert counters["deleted"] == 0
    assert "비현행 마지막 본문" in (tmp_path / "행정안전부/_본부/고시/비현행 전환 고시/본문.md").read_text()


def test_import_from_cache_commits_stale_path_deletion(tmp_path, monkeypatch):
    new_repo(tmp_path)
    old_xml = """
    <AdmRulService>
      <행정규칙ID>123</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>이전 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>행정안전부</소관부처명>
      <발령일자>20240101</발령일자>
      <조문내용>이전 본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    new_xml = old_xml.replace("이전 고시".encode(), "새 고시".encode()).replace(
        "20240101".encode(),
        "20240201".encode(),
    )
    new_xml = new_xml.replace(b">111<", b">222<")
    details = {"111": old_xml, "222": new_xml}
    commits, commit = [], import_admrules.commit_admrule
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["111", "222"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])
    monkeypatch.setattr(
        import_admrules,
        "commit_admrule",
        lambda repo, path, *args, **kwargs: commits.append((path, kwargs.get("stale_paths", [])))
        or commit(repo, path, *args, **kwargs),
    )

    counters = import_admrules.import_from_cache(tmp_path, commit=True)

    assert counters["committed"] == 2
    assert commits[-1] == (
        "행정안전부/_본부/고시/새 고시/본문.md",
        ["행정안전부/_본부/고시/이전 고시/본문.md"],
    )


def test_import_from_cache_commits_repeal_deletion(tmp_path, monkeypatch):
    new_repo(tmp_path)
    active_xml = """
    <AdmRulService>
      <행정규칙ID>92956</행정규칙ID>
      <행정규칙일련번호>111</행정규칙일련번호>
      <행정규칙명>소방 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>소방청</소관부처명>
      <발령일자>20240101</발령일자>
      <조문내용>본문</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    repeal_xml = """
    <AdmRulService>
      <행정규칙ID>92956</행정규칙ID>
      <행정규칙일련번호>222</행정규칙일련번호>
      <행정규칙명>소방 고시</행정규칙명>
      <행정규칙종류>고시</행정규칙종류>
      <소관부처명>소방청</소관부처명>
      <발령일자>20240201</발령일자>
      <제개정구분명>폐지</제개정구분명>
      <조문내용>폐지</조문내용>
    </AdmRulService>
    """.encode("utf-8")
    details = {"111": active_xml, "222": repeal_xml}
    deleted = []
    monkeypatch.setattr(import_admrules.cache, "list_cached_serials", lambda: ["222", "111"])
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: details[serial])
    delete = import_admrules.commit_admrule_deletion
    monkeypatch.setattr(
        import_admrules,
        "commit_admrule_deletion",
        lambda repo, path, msg, date, serial, **kwargs: deleted.append((path, serial))
        or delete(repo, path, msg, date, serial, **kwargs),
    )

    counters = import_admrules.import_from_cache(tmp_path, commit=True)

    assert counters["committed"] == 2
    assert deleted == [(["행정안전부/소방청/고시/소방 고시/본문.md"], "222")]


# The measured import runs in a new interpreter. In the pytest process, earlier tests leave entries in
# process-wide tables, such as the front matter parse cache and the interned strings. When this import
# adds entries across a table growth, the new table (about 1.9 MB) falls inside the measured window (#86).
_MEASURED_IMPORT = """
import json, sys, tracemalloc
from pathlib import Path
# The parent's import path, so -I keeps dependencies from PYTHONPATH or the user site.
sys.path[:0] = json.loads(sys.argv[1])
from admrules import cache, import_admrules
# The first detail read imports this module. Load it before the measured window.
from admrules import source_run
cache.CACHE_DIR = Path(sys.argv[2])
serials = json.loads(sys.argv[4])
tracemalloc.start()
try:
    stats = import_admrules.import_from_cache(Path(sys.argv[3]), serials=serials)
    _, peak = tracemalloc.get_traced_memory()
finally:
    tracemalloc.stop()
print(json.dumps({"stats": stats, "peak": peak}))
"""


def test_import_from_cache_holds_one_detail_body_at_a_time(tmp_path, monkeypatch):
    """A daily update reads every published serial. Its memory must not grow with their bodies."""
    import json
    import subprocess
    import sys
    from pathlib import Path

    from admrules import cache
    from tests.test_admrules.test_snapshot import detail

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    body = ("제1조 " + "가" * 100_000).encode()
    serials = [str(serial) for serial in range(1, 41)]
    for serial in serials:
        cache.put_detail(serial, detail(serial, issue=f"202401{int(serial):02d}").replace(
            f"제1조 본문 {serial}".encode(), body))
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _MEASURED_IMPORT, json.dumps([str(root), *sys.path]), str(cache.CACHE_DIR),
         str(tmp_path / "out"), json.dumps(serials)],
        capture_output=True, text=True, timeout=300)
    assert result.returncode == 0, result.stderr
    measured = json.loads(result.stdout.splitlines()[-1])
    stats, peak = measured["stats"], measured["peak"]
    assert stats["written"] == len(serials) and stats["errors"] == 0
    # All bodies together take more than 40 x 300 KB. A few bodies at a time stay far below it.
    assert peak < 10 * len(body), peak
    assert not list(tmp_path.glob(".admrule-import-*"))


class _Imported(Exception):
    pass


def _rebuild_main(repo, monkeypatch):
    import sys

    from admrules import snapshot

    def imported(*args, **kwargs):
        raise _Imported

    monkeypatch.setattr(snapshot, "validate_snapshot_inputs", lambda **kwargs: None)
    monkeypatch.setattr(import_admrules, "import_from_cache", imported)
    monkeypatch.setattr(sys, "argv", ["import_admrules", "--repo", str(repo), "--commit"])
    import_admrules.main()


def test_full_rebuild_refuses_a_head_read_that_a_signal_ends(tmp_path, monkeypatch, capsys):
    # #80: before, a failed HEAD read counted as a fresh repository and the rebuild went on.
    from tests.test_admrules.test_update import _committed_repo, _wrap_git

    repo = _committed_repo(tmp_path)
    _wrap_git(tmp_path, monkeypatch, "kill -KILL $$")
    with pytest.raises(SystemExit) as exit_:
        _rebuild_main(repo, monkeypatch)
    assert exit_.value.code == 2
    assert "cannot read the HEAD of the rebuild repository: Cannot resolve publication HEAD" in capsys.readouterr().err


def test_full_rebuild_keeps_its_fresh_repository_check(tmp_path, monkeypatch, capsys):
    from tests.test_admrules.test_snapshot import init_repo
    from tests.test_admrules.test_update import _committed_repo

    fresh = tmp_path / "fresh"
    init_repo(fresh)
    with pytest.raises(_Imported):
        _rebuild_main(fresh, monkeypatch)
    with pytest.raises(SystemExit):
        _rebuild_main(_committed_repo(tmp_path), monkeypatch)
    assert "full administrative rule rebuild requires a fresh Git repository" in capsys.readouterr().err


def test_full_rebuild_refuses_a_broken_head_reference(tmp_path, monkeypatch, capsys):
    from tests.test_admrules.test_update import _break_head_ref, _committed_repo

    repo = _committed_repo(tmp_path)
    _break_head_ref(repo)
    with pytest.raises(SystemExit) as exit_:
        _rebuild_main(repo, monkeypatch)
    assert exit_.value.code == 2
    assert "cannot read the HEAD of the rebuild repository: " in capsys.readouterr().err
