"""Attachment rendering and commands for laws (pipeline#13)."""

import yaml

from core import attachments
from laws import attachments as law_attachments
from laws import cache, converter
from laws.converter import law_to_markdown

CONVERTED = "#### 별표 1 수수료\n\n| 구분 | 금액 |\n| --- | --- |\n"


def _detail(sample_law_detail, *links):
    detail = dict(sample_law_detail)
    detail["attachments"] = [
        {"별표번호": "0001", "별표가지번호": "", "별표구분": "별표", "제목": f"제목 {index}", "파일링크": link}
        for index, link in enumerate(links, start=1)
    ]
    return detail


def test_default_off_output_ignores_cache(sample_law_detail, attachment_store):
    attachment_store.converted("157579739", CONVERTED)
    detail = _detail(sample_law_detail, attachments.download_url("157579739"))
    default = law_to_markdown(detail)
    with attachments.rendering_disabled():
        assert law_to_markdown(detail) == default
    assert "원문키" not in default and "## 첨부" not in default


def test_rendering_adds_keys_and_appends_after_addenda(sample_law_detail, attachment_store):
    meta = attachment_store.fetched("157579739")
    attachment_store.converted("157579739", CONVERTED)
    attachment_store.fetch_failed("12", "http_404", 404)
    detail = _detail(sample_law_detail, attachments.download_url("157579739"), attachments.download_url("12"),
                     "https://evil.example/flDownload.do?flSeq=1")
    default = law_to_markdown(detail)
    with attachments.configured(attachment_store.root):
        markdown = law_to_markdown(detail)

    yaml_text = markdown.split("---\n", 2)[1]
    assert "  원문키: '157579739'\n" in yaml_text
    assert f"  원문크기: {meta['size']}\n" in yaml_text
    assert f"  원문sha256: {meta['sha256']}\n" in yaml_text
    assert "  원문키: '12'\n  원문상태: 수집실패\n  원문실패사유: http_404\n" in yaml_text
    assert "  PDF링크" not in yaml_text
    assert yaml.safe_load(yaml_text)["첨부파일"][2]["원문상태"] == "링크오류"
    body_default = default.split("---\n", 2)[2]
    assert body_default.endswith("시행한다.\n\n")
    assert markdown.split("---\n", 2)[2] == body_default.rstrip("\n") + "\n\n## 첨부\n\n### 제목 1\n\n" + CONVERTED
    assert "## 부칙" in body_default


def test_empty_body_allowlist_path_appends(monkeypatch, attachment_store):
    from laws import empty_body_allowlist

    monkeypatch.setattr(empty_body_allowlist, "is_accepted", lambda mst: True)
    attachment_store.converted("7", "본문 없음 별표\n")
    detail = {
        "metadata": {"법령명한글": "테스트법", "법령MST": "1", "법령ID": "", "법령구분": "법률"},
        "articles": [],
        "addenda": [],
        "attachments": [{"별표번호": "1", "별표가지번호": "", "별표구분": "별표", "제목": "",
                         "PDF링크": attachments.download_url("7")}],
    }
    default = law_to_markdown(detail)
    assert default.endswith("---\n\n# 테스트법\n")
    with attachments.configured(attachment_store.root):
        markdown = law_to_markdown(detail)
    assert markdown.endswith("---\n\n# 테스트법\n\n## 첨부\n\n### 별표 1\n\n본문 없음 별표\n")


def test_quoted_number_rule_covers_original_key():
    fm = converter.build_frontmatter({"법령명한글": "법"}, [{"별표번호": "0001", "원문키": "0012", "원문크기": 5}])
    item = fm["첨부파일"][0]
    assert isinstance(item["원문키"], converter._QuotedStr)
    assert item["원문크기"] == 5 and not isinstance(item["원문크기"], str)


DETAIL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<법령><기본정보><법령명_한글>테스트법</법령명_한글></기본정보>
<별표><별표단위><별표번호>0001</별표번호><별표구분>별표</별표구분><별표제목>수수료</별표제목>
<별표서식파일링크>/LSW/flDownload.do?flSeq=100</별표서식파일링크>
<별표서식PDF파일링크>/LSW/flDownload.do?flSeq=101</별표서식PDF파일링크></별표단위>
<별표단위><별표번호>0002</별표번호><별표PDF파일링크>https://www.law.go.kr/LSW/flDownload.do?flSeq=200</별표PDF파일링크></별표단위>
</별표></법령>"""


def test_command_reads_links_from_cached_detail(tmp_path, monkeypatch, attachment_store, capsys):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("2", DETAIL_XML.encode("utf-8"))
    cache.put_detail("1", DETAIL_XML.replace("flSeq=200", "flSeq=300").encode("utf-8"))
    attachment_store.converted("100", "x\n")
    assert [attachments.attachment_key(item) for item in law_attachments.attachments_for("2")] == ["100", "200"]
    assert law_attachments.attachments_for("3") is None
    assert law_attachments.main(["status", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("documents=1 keys=2 link_errors=0\n")
    assert "변환됨: 1\n" in out and "미수집: 1\n" in out


# ---------------------------------------------------------------------------
# A damaged attachment cache stops every law build. No ledger, no quarantine.
# ---------------------------------------------------------------------------

import pytest  # noqa: E402
from unittest.mock import MagicMock  # noqa: E402

from laws import failures  # noqa: E402


def _damaged_detail(attachment_store, damage="duplicate"):
    if damage == "duplicate":
        attachment_store.write("31", "meta.json", b'{"schema": 1, "schema": 1}')
    else:
        shard = attachment_store.root / "031"
        shard.mkdir(parents=True)
        (shard / "31").write_text("not a directory")
    return {
        "metadata": {"법령명한글": "손상법", "법령MST": "31", "법령ID": "000031", "법령구분": "법률",
                     "법령구분코드": "", "소관부처명": "", "공포일자": "20240101", "공포번호": "1",
                     "시행일자": "", "제개정구분": "", "법령분야": ""},
        "articles": [{"조문번호": "1", "조문제목": "목적", "조문내용": "제1조(목적) 본문", "항": []}],
        "addenda": [],
        "attachments": [{"별표번호": "1", "별표가지번호": "", "별표구분": "별표", "제목": "서식",
                         "파일링크": attachments.download_url("31")}],
        "raw_xml": b"<law/>",
    }


@pytest.fixture
def no_ledger(monkeypatch):
    spies = {name: MagicMock() for name in ("mark_failed", "mark_failed_and_quarantine", "log_failure")}
    for name, spy in spies.items():
        monkeypatch.setattr(failures, name, spy)
    yield spies
    assert all(not spy.called for spy in spies.values()), {k: v.call_args_list for k, v in spies.items()}
    assert not failures.FAILED_FILE.exists()


@pytest.mark.parametrize("damage", ["duplicate", "not_a_directory"])
def test_damaged_cache_stops_import_from_cache(tmp_path, monkeypatch, attachment_store, no_ledger, damage):
    from laws import import_laws

    detail = _damaged_detail(attachment_store, damage)
    commit = MagicMock(return_value="abc")
    fake_cache = MagicMock()
    fake_cache.list_cached_msts.return_value = ["31"]
    monkeypatch.setattr(import_laws, "cache", fake_cache)
    monkeypatch.setattr(import_laws, "get_cached_law_detail", lambda mst: detail)
    monkeypatch.setattr(import_laws, "get_processed_msts", lambda: set())
    monkeypatch.setattr(import_laws, "mark_processed", MagicMock())
    monkeypatch.setattr(import_laws, "require_monotonic_revision", lambda *args: None)
    monkeypatch.setattr(import_laws, "commit_law", commit)
    monkeypatch.setattr(import_laws, "KR_DIR", tmp_path / "repo" / "kr")
    with attachments.configured(attachment_store.root), pytest.raises(attachments.AttachmentCacheError):
        import_laws.import_from_cache()
    commit.assert_not_called()
    assert not (tmp_path / "repo").exists()


def test_damaged_cache_stops_import_from_api(monkeypatch, attachment_store, no_ledger):
    from laws import import_laws

    monkeypatch.setattr(import_laws, "fetch_all_laws", lambda: [{"법령명한글": "손상법"}, {"법령명한글": "다음법"}])
    seen = []

    def failing(name, *args):
        seen.append(name)
        raise attachments.AttachmentCacheError("damaged")

    monkeypatch.setattr(import_laws, "import_law_with_history", failing)
    with pytest.raises(attachments.AttachmentCacheError):
        import_laws.import_from_api()
    assert len(seen) == 1


def test_damaged_cache_stops_rebuild(tmp_path, monkeypatch, attachment_store, no_ledger):
    from laws import rebuild

    run_git = MagicMock()
    monkeypatch.setattr(rebuild, "LAW_REPO", tmp_path / "repo")
    monkeypatch.setattr(rebuild, "_run_git", run_git)
    with attachments.configured(attachment_store.root), pytest.raises(attachments.AttachmentCacheError):
        rebuild.rebuild_law_commits([("31", _damaged_detail(attachment_store))], dry_run=False)
    run_git.assert_not_called()
    assert not list((tmp_path / "repo").rglob("*.md"))


def test_damaged_cache_stops_update(tmp_path, monkeypatch, attachment_store, no_ledger):
    import laws.update as update_mod

    detail = _damaged_detail(attachment_store)
    kr_dir = tmp_path / "kr"
    existing = kr_dir / "손상법" / "법률.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\n법령ID: '000031'\n---\npublished", encoding="utf-8")
    commit = MagicMock(return_value=True)
    monkeypatch.setattr(update_mod, "KR_DIR", kr_dir)
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / ".cache")
    monkeypatch.setattr(update_mod, "get_law_history", lambda name, refresh=False: [{"법령일련번호": "31", "공포일자": "20240101"}])
    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {
        "laws": [{"법령일련번호": "31", "법령명한글": "손상법", "공포일자": "20240101",
                  "제개정구분명": "일부개정", "공포번호": "1"}], "totalCnt": 1})
    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst: detail)
    monkeypatch.setattr(update_mod, "get_last_update", lambda: None)
    monkeypatch.setattr(update_mod, "get_processed_msts", lambda: set())
    monkeypatch.setattr(update_mod, "mark_processed", MagicMock())
    monkeypatch.setattr(update_mod, "set_last_update", MagicMock())
    monkeypatch.setattr(update_mod, "_commit_exists_for_mst", lambda mst: False)
    monkeypatch.setattr(update_mod, "require_monotonic_revision", lambda *args: None)
    monkeypatch.setattr(update_mod, "commit_law", commit)
    monkeypatch.setattr(update_mod, "reset_path_registry", lambda: None)
    with attachments.configured(attachment_store.root), pytest.raises(attachments.AttachmentCacheError):
        update_mod.update(days=1, dry_run=False)
    commit.assert_not_called()
    assert existing.read_text(encoding="utf-8") == "---\n법령ID: '000031'\n---\npublished"
    assert not list(existing.parent.glob(".*.stale"))


def test_damaged_cache_stops_import_law_with_history(tmp_path, monkeypatch, attachment_store, no_ledger):
    from laws import import_laws

    detail = _damaged_detail(attachment_store)
    commit = MagicMock(return_value="abc")
    calls = []
    monkeypatch.setattr(import_laws, "get_law_history", lambda name: [
        {"법령일련번호": "31", "제개정구분명": "제정", "공포번호": "1", "공포일자": "20240101"},
        {"법령일련번호": "32", "제개정구분명": "일부개정", "공포번호": "2", "공포일자": "20250101"},
    ])
    monkeypatch.setattr(import_laws, "get_law_detail", lambda mst: calls.append(mst) or detail)
    monkeypatch.setattr(import_laws, "get_processed_msts", lambda: set())
    monkeypatch.setattr(import_laws, "mark_processed", MagicMock())
    monkeypatch.setattr(import_laws, "require_monotonic_revision", lambda *args: None)
    monkeypatch.setattr(import_laws, "commit_law", commit)
    monkeypatch.setattr(import_laws, "KR_DIR", tmp_path / "repo" / "kr")
    import_laws.reset_path_registry()
    with attachments.configured(attachment_store.root), pytest.raises(attachments.AttachmentCacheError):
        import_laws.import_law_with_history("손상법")
    assert calls == ["31"]
    commit.assert_not_called()
    assert not (tmp_path / "repo").exists()


@pytest.mark.parametrize("no_response,tried", [
    (0, ["31", "32", "33", "34"]),
    (attachments.MAX_NO_RESPONSE - 1, ["31", "32", "33"]),  # The second pending law reaches the limit.
])
def test_update_tries_the_next_laws_after_a_transient_failure(tmp_path, monkeypatch, sample_law_detail, caplog, no_response, tried):
    import laws.update as update_mod

    caplog.set_level("INFO")
    commit, cursor, prepared = MagicMock(return_value=True), MagicMock(), []
    monkeypatch.setattr(update_mod, "KR_DIR", tmp_path / "kr")
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "test-key")
    rows = [{"법령일련번호": mst, "법령명한글": f"법{mst}", "공포일자": "20240101"} for mst in ("31", "32", "33", "34")]
    monkeypatch.setattr(update_mod, "search_laws", lambda **kw: {"laws": rows, "totalCnt": 4})
    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst: {
        **sample_law_detail, "metadata": {**sample_law_detail["metadata"], "법령ID": mst, "법령MST": mst, "법령명한글": f"법{mst}"}})
    monkeypatch.setattr(update_mod, "get_last_update", lambda: None)
    monkeypatch.setattr(update_mod, "set_last_update", cursor)
    monkeypatch.setattr(update_mod, "commit_law", commit)
    monkeypatch.setattr("laws.import_laws.finalize_revision", MagicMock())

    def prepare(corpus, ids, options, fetcher):
        prepared.extend(ids)
        if ids != ["31"]:
            fetcher.no_response += no_response
            raise attachments.AttachmentPending(f"pending {ids[0]}")
        return {"링크오류": 1}

    monkeypatch.setattr(update_mod, "prepare_attachments", prepare)
    with pytest.raises(attachments.AttachmentPending, match=f"{len(tried) - 1} documents have pending"):
        update_mod.update(augment_history=False, attachment_preparation=attachments.PreparationOptions())
    assert prepared == tried
    # The first law is published, so the log keeps its failures.
    assert "laws attachment failures in the selected documents: 1 (링크오류=1), without a link: 0" in caplog.messages
    assert commit.call_count == 1  # The law before the pending one stays published.
    cursor.assert_not_called()
