"""Tests for update.py caller site — empty-body quarantine via mark_failed_and_quarantine."""

import json
import subprocess

import pytest
from requests.exceptions import HTTPError

from tests.git_fault import new_repo


@pytest.mark.parametrize("mode", ["fail", "dry", "filter", "older"])
def test_attachment_preparation_precedes_publication(tmp_path, monkeypatch, sample_law_detail, mode):
    from core.attachments import AttachmentCacheError, PreparationOptions
    from laws import update as mod
    from laws.import_laws import RebuildRequired

    monkeypatch.setattr(mod, "LAW_API_KEY", "fixture")
    monkeypatch.setattr(mod, "KR_DIR", tmp_path / "kr")
    monkeypatch.setattr(mod, "get_last_update", lambda: None)
    monkeypatch.setattr(mod, "search_laws", lambda **kwargs: {"laws": [{"법령일련번호": "253527"}], "totalCnt": 1})
    monkeypatch.setattr(mod, "get_law_detail", lambda mst, **kwargs: sample_law_detail)
    monkeypatch.setattr(mod, "_commit_exists_for_mst", lambda mst: False)
    monkeypatch.setattr(mod, "_find_existing_path_for_law_id", lambda *args: "kr/old.md" if mode == "older" else None)
    if mode == "older":
        monkeypatch.setattr("laws.import_laws.require_monotonic_revision", lambda *args: (_ for _ in ()).throw(RebuildRequired("older")))
    events = []

    def prepare(*args):
        events.append("prepare")
        raise AttachmentCacheError("incomplete")

    monkeypatch.setattr(mod, "prepare_attachments", prepare)
    monkeypatch.setattr(mod, "commit_law", lambda *args, **kwargs: pytest.fail("publication"))
    monkeypatch.setattr(mod, "mark_processed", lambda *args: pytest.fail("success checkpoint"))
    monkeypatch.setattr(mod, "set_last_update", lambda *args: events.append("cursor"))
    kwargs = dict(augment_history=False, dry_run=mode == "dry", attachment_preparation=PreparationOptions(),
                  law_type_filter="다른종류" if mode == "filter" else None)
    if mode in {"fail", "older"}:
        with pytest.raises(AttachmentCacheError if mode == "fail" else RebuildRequired):
            mod.update(**kwargs)
        assert events == (["prepare"] if mode == "fail" else [])
    else:
        mod.update(**kwargs)
        assert "prepare" not in events


def test_find_existing_path_for_law_id(tmp_path, monkeypatch):
    """Existing on-disk file with matching 법령ID is reused as the write path.

    Regression: update.py runs with a fresh PathRegistry and would otherwise
    pick a different canonical path than the previously written file when
    the 법령구분 changes (e.g. 기획재정부령 → 재정경제부령) or when an
    earlier rebuild qualified the path due to a collision (법률(법률).md).
    Reusing the existing path prevents orphan files that crash
    laws.validate.
    """
    import laws.update as update_mod
    import laws.converter as conv

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)

    # Old-ministry file already on disk
    law_dir = kr_dir / "공기업ㆍ준정부기관계약사무규칙"
    law_dir.mkdir()
    old_file = law_dir / "기획재정부령.md"
    old_file.write_text(
        "---\n법령ID: '010568'\n법령MST: 285569\n---\n# x\n",
        encoding="utf-8",
    )

    # Current API says law_type is 재정경제부령 — would normally write to
    # 재정경제부령.md, but the helper should reuse 기획재정부령.md
    found = update_mod._find_existing_path_for_law_id(
        law_name="공기업ㆍ준정부기관 계약사무규칙",
        law_type="재정경제부령",
        law_id="010568",
    )
    assert found == "kr/공기업ㆍ준정부기관계약사무규칙/기획재정부령.md"


def test_find_existing_path_for_law_id_across_renamed_group(tmp_path, monkeypatch):
    import laws.update as update_mod
    import laws.converter as conv

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)

    old_dir = kr_dir / "헌법재판소참고인비용지급에관한규칙"
    old_dir.mkdir()
    old_file = old_dir / "헌법재판소규칙.md"
    old_file.write_text(
        "---\n법령ID: '006104'\n법령MST: 285845\n---\n# x\n",
        encoding="utf-8",
    )

    found = update_mod._find_existing_path_for_law_id(
        law_name="헌법재판소 참고인 등 비용지급에 관한 규칙",
        law_type="헌법재판소규칙",
        law_id="006104",
    )
    assert found == "kr/헌법재판소참고인비용지급에관한규칙/헌법재판소규칙.md"


def test_resolve_write_path_moves_existing_file_to_current_group(tmp_path, monkeypatch):
    import laws.update as update_mod
    import laws.converter as conv

    repo = tmp_path / "repo"
    kr_dir = repo / "kr"
    kr_dir.mkdir(parents=True)
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)

    old_dir = kr_dir / "송유관사업법"
    old_dir.mkdir()
    old_file = old_dir / "법률.md"
    old_file.write_text(
        "---\n법령ID: '000289'\n법령MST: 283975\n---\n# 송유관 안전관리법\n",
        encoding="utf-8",
    )

    calls = []

    def subprocess_run_stub(args, **kwargs):
        calls.append((args, kwargs))

        class Result:
            returncode = 0

        return Result()

    monkeypatch.setattr(subprocess, "run", subprocess_run_stub)

    path, extra_paths = update_mod._resolve_write_path_for_law(
        "송유관 안전관리법",
        "법률",
        "000289",
    )

    assert path == "kr/송유관안전관리법/법률.md"
    assert extra_paths == ["kr/송유관사업법/법률.md"]
    assert calls[0][0] == [
        "git",
        "mv",
        "-f",
        "kr/송유관사업법/법률.md",
        "kr/송유관안전관리법/법률.md",
    ]
    assert calls[0][1]["cwd"] == repo


def test_resolve_write_path_uses_qualified_current_path_on_collision(tmp_path, monkeypatch):
    import laws.update as update_mod
    import laws.converter as conv

    repo = tmp_path / "repo"
    kr_dir = repo / "kr"
    kr_dir.mkdir(parents=True)
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)

    current_dir = kr_dir / "충돌법"
    current_dir.mkdir()
    (current_dir / "법률.md").write_text(
        "---\n법령ID: 'DIFFERENT'\n법령MST: 1\n---\n# 충돌법\n",
        encoding="utf-8",
    )
    old_dir = kr_dir / "과거충돌법"
    old_dir.mkdir()
    (old_dir / "법률.md").write_text(
        "---\n법령ID: 'SAME'\n법령MST: 2\n---\n# 충돌법\n",
        encoding="utf-8",
    )

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))

    path, extra_paths = update_mod._resolve_write_path_for_law("충돌법", "법률", "SAME")

    assert path == "kr/충돌법/법률(법률).md"
    assert extra_paths == ["kr/과거충돌법/법률.md"]
    assert calls[0][0][-2:] == ["kr/과거충돌법/법률.md", "kr/충돌법/법률(법률).md"]


def test_find_existing_path_no_match_returns_none(tmp_path, monkeypatch):
    import laws.update as update_mod
    import laws.converter as conv

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)

    # Empty / missing dir
    assert update_mod._find_existing_path_for_law_id("foo법", "법률", "999999") is None

    # Existing file with different law_id
    law_dir = kr_dir / "foo법"
    law_dir.mkdir()
    (law_dir / "법률.md").write_text(
        "---\n법령ID: '111111'\n법령MST: 1\n---\n",
        encoding="utf-8",
    )
    assert update_mod._find_existing_path_for_law_id("foo법", "법률", "999999") is None


def test_empty_body_in_update_quarantines_existing_markdown(tmp_path, monkeypatch):
    """Empty-body ValueError from law_to_markdown causes quarantine of existing markdown."""
    import laws.update as update_mod
    import laws.failures as failures
    import laws.converter as conv
    import laws.checkpoint as checkpoint_mod
    import laws.cache as law_cache

    # The search for a repository starts at the law file and must not go above the folder of the test (#207).
    new_repo(tmp_path)

    # Point workspace roots
    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / ".failed_msts.json")
    # Prevent the augment_history path from writing `foo법.json` (empty) into
    # the shared .cache/history/ on disk and also from hitting the real API.
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(update_mod, "get_law_history", lambda name, refresh=False, **kwargs: [{"법령일련번호": "123", "공포일자": "20240101"}])

    # Seed existing stale markdown file
    law_dir = kr_dir / "foo법"
    law_dir.mkdir()
    existing_md = law_dir / "법률.md"
    existing_md.write_text("---\n법령ID: '000123'\n---\nstale", encoding="utf-8")

    # Stub search_laws to return one entry
    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {
        "laws": [{"법령일련번호": "123", "법령명한글": "foo법", "공포일자": "20240101", "제개정구분명": "일부개정", "공포번호": "1"}],
        "totalCnt": 1,
    })

    # Stub get_law_detail
    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst: {
        "metadata": {
            "법령명한글": "foo법",
            "법령MST": "123",
            "법령ID": "000123",
            "법령구분": "법률",
            "법령구분코드": "",
            "소관부처명": "",
            "소관부처코드": "",
            "공포일자": "20240101",
            "공포번호": "1",
            "시행일자": "",
            "제개정구분": "",
            "법령분야": "",
        },
        "articles": [],
        "addenda": [],
        "raw_xml": b"<law/>",
    })

    # Stub law_to_markdown to raise ValueError (empty body)
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: (_ for _ in ()).throw(
        ValueError("empty_body: seeded")
    ))

    # Stub checkpoint helpers
    monkeypatch.setattr(update_mod, "get_last_update", lambda: None)
    monkeypatch.setattr(update_mod, "get_processed_msts", lambda: set())
    monkeypatch.setattr(update_mod, "mark_processed", lambda mst: None)
    monkeypatch.setattr(update_mod, "set_last_update", lambda d: None)
    monkeypatch.setattr(update_mod, "_commit_exists_for_mst", lambda mst: False)

    # Stub commit_law (no git)
    monkeypatch.setattr(update_mod, "commit_law", lambda *a, **kw: False)

    # Stub reset_path_registry
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)

    with pytest.raises(update_mod.IncompleteUpdate, match="errors=1"):
        update_mod.update(days=1, dry_run=False)

    # Stale file should exist
    stale_path = law_dir / ".법률.md.stale"
    assert stale_path.exists(), f"Expected stale file at {stale_path}"

    # Original should be gone
    assert not existing_md.exists(), "Original markdown should have been renamed"

    # .failed_msts.json should record reason=empty_body
    failed_data = json.loads((tmp_path / ".failed_msts.json").read_text(encoding="utf-8"))
    assert failed_data["failed_msts"]["123"]["reason"] == "empty_body"


def test_update_skips_existing_git_commit_before_rewriting_file(tmp_path, monkeypatch):
    import laws.update as update_mod
    import laws.failures as failures
    import laws.converter as conv
    import laws.cache as law_cache

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / ".failed_msts.json")
    failures.mark_failed("123", "io_error")

    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {
        "laws": [{"법령일련번호": "123", "법령명한글": "foo법", "공포일자": "20240101"}],
        "totalCnt": 1,
    })
    monkeypatch.setattr(update_mod, "get_law_history", lambda name, refresh=False, **kwargs: [{"법령일련번호": "123", "공포일자": "20240101"}])
    monkeypatch.setattr(
        update_mod,
        "get_law_detail",
        lambda mst: {"metadata": {"법령ID": "A", "법령명한글": "foo법", "법령구분": "법률"}},
    )
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: "# foo")
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)
    monkeypatch.setattr(update_mod, "get_last_update", lambda: None)
    monkeypatch.setattr(update_mod, "get_processed_msts", lambda: {"123"})
    monkeypatch.setattr(update_mod, "mark_processed", lambda mst: None)
    monkeypatch.setattr(update_mod, "set_last_update", lambda d: None)
    monkeypatch.setattr("laws.import_laws._published_or_exact", lambda mst, metadata, *args: mst == "123")

    calls = []

    def commit_stub(*args, **kwargs):
        calls.append((args, kwargs))
        return True

    monkeypatch.setattr(update_mod, "commit_law", commit_stub)

    assert update_mod.update(days=1, dry_run=False) == 0
    assert calls == []
    assert not (kr_dir / "foo법" / "법률.md").exists()
    assert failures.get_failed_msts() == {}


def test_update_records_http_error_then_clears_it_after_successful_retry(
    tmp_path,
    monkeypatch,
):
    import laws.update as update_mod
    import laws.failures as failures
    import laws.converter as conv
    import laws.cache as law_cache

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / ".failed_msts.json")

    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {
        "laws": [{"법령일련번호": "123", "법령명한글": "foo법", "공포일자": "20240101"}],
        "totalCnt": 1,
    })
    monkeypatch.setattr(update_mod, "get_law_history", lambda name, refresh=False, **kwargs: [{"법령일련번호": "123", "공포일자": "20240101"}])
    detail = {
        "metadata": {
            "법령명한글": "foo법",
            "법령MST": "123",
            "법령ID": "000123",
            "법령구분": "법률",
            "공포일자": "20240101",
            "공포번호": "1",
        },
        "articles": [],
        "addenda": [],
    }
    monkeypatch.setattr(
        update_mod,
        "get_law_detail",
        lambda mst: (_ for _ in ()).throw(HTTPError("500 Server Error")),
    )
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: "# foo\n")
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)
    monkeypatch.setattr(update_mod, "get_last_update", lambda: None)
    monkeypatch.setattr(update_mod, "mark_processed", lambda mst: None)
    monkeypatch.setattr(update_mod, "set_last_update", lambda d: None)
    monkeypatch.setattr(update_mod, "_commit_exists_for_mst", lambda mst: False)
    monkeypatch.setattr(update_mod, "commit_law", lambda *args, **kwargs: True)

    with pytest.raises(update_mod.IncompleteUpdate):
        update_mod.update(days=1, dry_run=False)
    assert failures.get_failed_msts()["123"]["reason"] == "api_error"

    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst: detail)
    assert update_mod.update(days=1, dry_run=False) == 1
    assert failures.get_failed_msts() == {}


def test_update_backfills_older_history_discovered_from_current_law(tmp_path, monkeypatch):
    import laws.update as update_mod
    import laws.converter as conv
    import laws.cache as law_cache

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / ".cache")

    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {
        "laws": [{
            "법령일련번호": "286195",
            "법령명한글": "사우디아라비아산 부틸글리콜에테르에 대한 덤핑방지관세 부과에 관한 규칙",
            "공포일자": "20260515",
            "공포번호": "31",
        }],
        "totalCnt": 1,
    })
    monkeypatch.setattr(update_mod, "get_law_history", lambda name, refresh=False, **kwargs: [
        {
            "법령일련번호": "244531",
            "법령명한글": name,
            "제개정구분명": "제정",
            "공포일자": "20220905",
            "공포번호": "932",
            "시행일자": "20220905",
        },
        {
            "법령일련번호": "286195",
            "법령명한글": name,
            "제개정구분명": "제정",
            "공포일자": "20260515",
            "공포번호": "31",
            "시행일자": "20260515",
        },
    ])
    detail_calls = []

    def detail_stub(mst, **kwargs):
        detail_calls.append(mst)
        return {
            "metadata": {
                "법령명한글": f"법{mst}",
                "법령MST": mst,
                "법령ID": mst,
                "법령구분": "기획재정부령",
                "공포일자": "20220905" if mst == "244531" else "20260515",
                "공포번호": "1",
            },
            "articles": [{"조문번호": "1"}],
        }

    monkeypatch.setattr(update_mod, "get_law_detail", detail_stub)
    monkeypatch.setattr(update_mod, "_commit_exists_for_mst", lambda mst: mst == "286195")
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: "# 법\n\n본문")
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)
    monkeypatch.setattr(update_mod, "get_last_update", lambda: "2026-05-01")
    monkeypatch.setattr(update_mod, "get_processed_msts", lambda: set())
    monkeypatch.setattr(update_mod, "mark_processed", lambda mst: None)
    monkeypatch.setattr(update_mod, "set_last_update", lambda d: None)
    monkeypatch.setattr(update_mod, "commit_law", lambda *args, **kwargs: False)

    update_mod.update(days=14, dry_run=True)

    assert detail_calls == ["244531", "286195"]


def test_update_backfills_valid_cache_missing_msts_outside_search_window(
    tmp_path,
    monkeypatch,
):
    import laws.update as update_mod
    import laws.converter as conv
    import laws.cache as law_cache
    from laws.audit_history_vs_git import MissingHistoryMst

    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / ".cache")

    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {
        "laws": [],
        "totalCnt": 0,
    })
    monkeypatch.setattr(update_mod, "get_law_history", lambda name, refresh=False, **kwargs: [{"법령일련번호": "123", "공포일자": "20240101"}])

    missing = [
        MissingHistoryMst(
            mst="259479",
            law_name="인천광역시 제물포구ㆍ영종구 및 검단구 설치 등에 관한 법률",
            amendment="제정",
            law_type="법률",
            promulgation_date="20240130",
            promulgation_number="20161",
            history_file="인천광역시 제물포구ㆍ영종구 및 검단구 설치 등에 관한 법률.json",
            detail_status="valid_detail",
        ),
        MissingHistoryMst(
            mst="281877",
            law_name="인천광역시 제물포구ㆍ영종구 및 검단구 설치 등에 관한 법률",
            amendment="일부개정",
            law_type="법률",
            promulgation_date="20251230",
            promulgation_number="21247",
            history_file="인천광역시 제물포구ㆍ영종구 및 검단구 설치 등에 관한 법률.json",
            detail_status="valid_detail",
        ),
    ]

    class AuditStub:
        missing_in_git_with_valid_detail = missing
        missing_in_git_without_valid_detail = []

    audit_calls = []

    def audit_stub(**kwargs):
        audit_calls.append(kwargs)
        return AuditStub()

    detail_calls = []

    def detail_stub(mst, **kwargs):
        detail_calls.append(mst)
        return {
            "metadata": {
                "법령명한글": "인천광역시 제물포구ㆍ영종구 및 검단구 설치 등에 관한 법률",
                "법령MST": mst,
                "법령ID": "014604",
                "법령구분": "법률",
                "공포일자": "20240130" if mst == "259479" else "20251230",
                "공포번호": "20161" if mst == "259479" else "21247",
            },
            "articles": [{"조문번호": "1"}],
        }

    monkeypatch.setattr(update_mod, "audit_history_vs_git", audit_stub)
    monkeypatch.setattr(update_mod, "get_law_detail", detail_stub)
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: "# 법\n\n본문")
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)
    monkeypatch.setattr(update_mod, "get_last_update", lambda: "2026-06-01")
    monkeypatch.setattr(update_mod, "get_processed_msts", lambda: set())
    monkeypatch.setattr(update_mod, "mark_processed", lambda mst: None)
    monkeypatch.setattr(update_mod, "set_last_update", lambda d: None)
    monkeypatch.setattr(update_mod, "commit_law", lambda *args, **kwargs: False)

    update_mod.update(
        days=14,
        dry_run=True,
        backfill_missing_from_cache=True,
        cache_backfill_recent_days=730,
    )

    assert audit_calls == [{"recent_days": 730}]
    assert detail_calls == ["259479", "281877"]


def test_historical_backfill_requires_rebuild_before_writing(
    tmp_path,
    monkeypatch,
):
    import laws.cache as law_cache
    import laws.converter as conv
    import laws.git_engine as law_git_engine
    import laws.import_laws as law_import
    import laws.update as update_mod
    from laws.audit_history_vs_git import MissingHistoryMst

    repo = tmp_path / "legalize-kr"
    kr_dir = repo / "kr"
    current_path = kr_dir / "테스트규칙" / "교육부령.md"
    current_path.parent.mkdir(parents=True)
    current_content = "\n".join([
        "---",
        "제목: 테스트 규칙",
        "법령MST: 300",
        "법령ID: '000300'",
        "법령구분: 교육부령",
        "공포일자: 2025-01-01",
        "공포번호: 300",
        "---",
        "",
        "##### 제1조 (최신)",
        "",
        "최신 본문이다.",
    ])
    current_path.write_text(current_content, encoding="utf-8")

    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "add", "kr"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "교육부령: 테스트 규칙\n\n법령MST: 300"],
        cwd=repo,
        check=True,
    )

    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(conv, "KR_DIR", kr_dir, raising=False)
    monkeypatch.setattr(law_import, "KR_DIR", kr_dir)
    monkeypatch.setattr(law_git_engine, "LAW_REPO", repo)
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(update_mod, "search_laws", lambda **kwargs: {"laws": [], "totalCnt": 0})
    monkeypatch.setattr(update_mod, "get_last_update", lambda: "2026-07-01")
    monkeypatch.setattr(update_mod, "mark_processed", lambda mst: None)
    monkeypatch.setattr(update_mod, "set_last_update", lambda date: None)
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)

    missing = MissingHistoryMst(
        mst="100",
        law_name="테스트 규칙",
        amendment="제정",
        law_type="교육과학기술부령",
        promulgation_date="20100101",
        promulgation_number="100",
        history_file="테스트 규칙.json",
        detail_status="valid_detail",
    )

    class AuditStub:
        missing_in_git_with_valid_detail = [missing]
        missing_in_git_without_valid_detail = []

    monkeypatch.setattr(update_mod, "audit_history_vs_git", lambda **kwargs: AuditStub())
    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst: {
        "metadata": {
            "법령명한글": "테스트 규칙",
            "법령MST": mst,
            "법령ID": "000300",
            "법령구분": "교육과학기술부령",
            "공포일자": "20100101",
            "공포번호": "100",
            "제개정구분": "제정",
        },
        "articles": [{"조문번호": "1"}],
    })
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: "\n".join([
        "---",
        "제목: 테스트 규칙",
        "법령MST: 100",
        "법령ID: '000300'",
        "법령구분: 교육과학기술부령",
        "공포일자: 2010-01-01",
        "공포번호: 100",
        "---",
        "",
        "##### 제1조 (과거)",
        "",
        "과거 본문이다.",
    ]))

    from core.recovery import RecoveryPending, pending
    with pytest.raises(RecoveryPending, match="History recovery pending"):
        update_mod.update(days=14, augment_history=False, backfill_missing_from_cache=True)
    assert "laws:100" in pending(repo)

    old_path = kr_dir / "테스트규칙" / "교육과학기술부령.md"
    assert current_path.read_text(encoding="utf-8") == current_content
    assert not old_path.exists()
    assert not subprocess.run(
        ["git", "log", "--format=%B", "--grep=법령MST: 100"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout == ""


def test_progress_line_counts_skipped_candidates(tmp_path, monkeypatch, sample_law_detail, caplog):
    import logging
    from laws import update as mod

    monkeypatch.setattr(mod, "LAW_API_KEY", "fixture")
    monkeypatch.setattr(mod, "KR_DIR", tmp_path / "kr")
    monkeypatch.setattr(mod, "get_last_update", lambda: None)
    laws = [{"법령일련번호": str(1000 + index)} for index in range(100)]
    monkeypatch.setattr(mod, "search_laws", lambda **kwargs: {"laws": laws, "totalCnt": len(laws)})
    monkeypatch.setattr(mod, "get_law_detail", lambda mst, **kwargs: sample_law_detail)
    # Every candidate is already published, so each one leaves the loop through continue.
    monkeypatch.setattr("laws.import_laws.prepare_revision", lambda *args: (True, None))
    monkeypatch.setattr("laws.import_laws.finalize_revision", lambda *args: None)
    monkeypatch.setattr(mod, "set_last_update", lambda *args: None)
    monkeypatch.setattr(mod, "require_resolved", lambda *args, **kwargs: None)
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        assert mod.update(augment_history=False) == 0
    progress = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Progress:")]
    assert progress == ["Progress: 50/100 (committed=0, errors=0)", "Progress: 100/100 (committed=0, errors=0)"]


def test_incremental_collision_matches_batch_and_replays(tmp_path, monkeypatch, sample_law_detail):
    from laws import checkpoint, converter, git_engine, import_laws, update

    kr = tmp_path / "kr"
    for module in (import_laws, update):
        monkeypatch.setattr(module, "KR_DIR", kr)
    monkeypatch.setattr(git_engine, "LAW_REPO", tmp_path)
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "cursor.json")
    monkeypatch.setattr(update, "LAW_API_KEY", "fixture")
    details = {}
    for mst, identity in enumerate(("005319", "005320", "010147", "010147", "010148"), 1):
        metadata = {**sample_law_detail["metadata"], "법령명한글": "모의법 시행령", "법령구분": "대통령령",
                    "법령ID": identity, "법령MST": str(mst), "공포일자": f"2024010{mst}"}
        details[str(mst)] = {**sample_law_detail, "metadata": metadata}
    rows = [{"법령일련번호": mst} for mst in details]
    monkeypatch.setattr(update, "search_laws", lambda **kw: {"laws": rows, "totalCnt": len(rows)})
    monkeypatch.setattr(update, "get_law_detail", details.__getitem__)
    writes = {}
    monkeypatch.setattr(import_laws, "_published_or_exact", lambda mst, *args: mst in writes)

    def record(path, message, date, mst, **kwargs):
        assert mst not in writes
        assert not kwargs["extra_paths"]
        writes[mst] = path
        return True

    monkeypatch.setattr(update, "commit_law", record)
    assert update.update(augment_history=False) == len(details)
    assert writes == converter.plan_current_law_paths(list(details.items()))
    assert writes["3"] == writes["4"] == "kr/모의법/시행령(대통령령)_010147.md"
    assert writes["5"] == "kr/모의법/시행령(대통령령)_010148.md"
    owners = import_laws._occupied_paths()
    assert owners == {writes[mst]: detail["metadata"]["법령ID"] for mst, detail in details.items()}
    assert converter.plan_current_law_paths(list(reversed(details.items())), occupied=owners) == writes
    before = {p: p.read_bytes() for p in kr.rglob("*.md")}
    assert update.update(augment_history=False) == 0
    assert before == {p: p.read_bytes() for p in kr.rglob("*.md")}


@pytest.mark.parametrize("identity, owners", [
    ("", ["A"]), ("C", [""]), ("C", ["A", ""]), ("C", ["A", "B", ""]),
    ("C", ["A", "B", "D"]), ("../C", ["A", "B"]),
])
def test_collision_refuses_unsafe_owners(tmp_path, monkeypatch, identity, owners):
    from laws import converter, import_laws, update

    for module in (import_laws, update):
        monkeypatch.setattr(module, "KR_DIR", tmp_path / "kr")
    folder = tmp_path / "kr" / "모의법"
    folder.mkdir(parents=True)
    for stem, owner in zip(["법률", "법률(법률)", "법률(법률)_C"], owners):
        (folder / f"{stem}.md").write_text(f"---\n법령ID: '{owner}'\n---\n본문", encoding="utf-8")
    before = {p: p.read_bytes() for p in folder.iterdir()}
    with pytest.raises(converter.PathCollision):
        update._resolve_write_path_for_law("모의법", "법률", identity)
    meta = {"법령명한글": "모의법", "법령구분": "법률", "법령ID": identity}
    with pytest.raises(converter.PathCollision):
        converter.plan_current_law_paths([("1", {"metadata": meta})], occupied=import_laws._occupied_paths())
    assert before == {p: p.read_bytes() for p in folder.iterdir()}
