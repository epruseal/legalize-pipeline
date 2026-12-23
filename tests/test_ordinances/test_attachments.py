"""Attachment rendering and commands for ordinances (pipeline#13)."""

import pytest

from core import attachments
from ordinances import attachments as ordinance_attachments
from ordinances import cache, converter

BYLAW = """<별표><별표단위 별표키="1"><별표번호>0001</별표번호><별표가지번호>00</별표가지번호>
<별표구분>서식</별표구분><별표제목><![CDATA[[별지 제1호서식] 신청서]]></별표제목>
<별표첨부파일구분>hwp</별표첨부파일구분>
<별표첨부파일명><![CDATA[http://www.law.go.kr/flDownload.do?gubun=ELIS&flSeq=166940347&flNm=test]]></별표첨부파일명>
</별표단위></별표>"""

XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<자치법규><자치법규ID>2000111</자치법규ID><자치법규일련번호>12345</자치법규일련번호>
<자치법규명>서울특별시 테스트 조례</자치법규명><자치법규종류>조례</자치법규종류>
<지자체기관명>서울특별시</지자체기관명><공포일자>20210930</공포일자><공포번호>7825</공포번호>
<시행일자>20210930</시행일자>
<조문단위><조문번호>1</조문번호><조문제목>목적</조문제목><조문내용>제1조(목적) 이 조례는 테스트를 목적으로 한다.</조문내용></조문단위>
{BYLAW}
</자치법규>"""

DUPLICATE = XML.replace(
    "</조문단위>",
    "</조문단위><조문단위><조문번호>1</조문번호><조문내용>제1조(목적) 다시 나온 조문</조문내용></조문단위>",
    1,
)


def test_default_off_output_ignores_cache(attachment_store):
    attachment_store.converted("166940347", "신청서 본문\n")
    _, default = converter.xml_to_markdown(XML)
    with attachments.rendering_disabled():
        assert converter.xml_to_markdown(XML)[1] == default
    assert "원문키" not in default and "## 첨부" not in default


def test_rendering_appends_after_body(attachment_store):
    meta = attachment_store.fetched("166940347")
    attachment_store.converted("166940347", "신청서 본문\n")
    _, default = converter.xml_to_markdown(XML)
    with attachments.configured(attachment_store.root):
        _, markdown = converter.xml_to_markdown(XML)
    yaml_text, body = markdown.split("---\n", 2)[1:]
    assert "    원문키: '166940347'\n    원문상태: '수집됨'\n" in yaml_text
    assert f"    원문크기: {meta['size']}\n" in yaml_text
    assert "    변환상태: '변환됨'\n" in yaml_text
    assert body == default.split("---\n", 2)[2] + "\n## 첨부\n\n### [별지 제1호서식] 신청서\n\n신청서 본문\n"


def test_source_errors_path_appends(attachment_store):
    attachment_store.converted("166940347", "신청서 본문\n")
    detail = converter.parse_ordinance_xml(DUPLICATE)
    assert detail["source_errors"]
    default = converter.ordinance_to_markdown(converter.parse_ordinance_xml(DUPLICATE))
    with attachments.configured(attachment_store.root):
        markdown = converter.ordinance_to_markdown(detail)
    assert "원문오류:" in markdown
    assert markdown == (default.split("---\n", 2)[0] + "---\n" + markdown.split("---\n", 2)[1] + "---\n"
                        + default.split("---\n", 2)[2] + "\n## 첨부\n\n### [별지 제1호서식] 신청서\n\n신청서 본문\n")


def test_failed_fetch_state_without_append(attachment_store):
    attachment_store.fetch_failed("166940347", "html_error", 200)
    _, default = converter.xml_to_markdown(XML)
    with attachments.configured(attachment_store.root):
        _, markdown = converter.xml_to_markdown(XML)
    assert "    원문상태: '수집실패'\n    원문실패사유: 'html_error'\n" in markdown
    assert markdown.split("---\n", 2)[2] == default.split("---\n", 2)[2]


def test_command_lists_current_and_history_ids(tmp_path, monkeypatch, attachment_store, capsys):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache" / "history")
    cache.put_detail("123", XML.encode("utf-8"))
    cache.put_detail("456", XML.replace("flSeq=166940347", "flSeq=5").replace("<자치법규일련번호>12345<", "<자치법규일련번호>456<").encode("utf-8"), historical=True)
    assert cache.list_cached_ids() == ["123", "history/456"]
    assert [attachments.attachment_key(a) for a in ordinance_attachments.attachments_for("history/456")] == ["5"]
    assert ordinance_attachments.main(["status", "--id", "history/456", "--id", "123"]) == 0
    assert capsys.readouterr().out.startswith("documents=2 keys=2 link_errors=0\n")


def test_source_link_filter_preserves_rendering_contract(tmp_path, monkeypatch, attachment_store):
    from core.xml import parse_xml

    raw = XML.replace("http://www.law.go.kr/flDownload.do?gubun=ELIS&flSeq=166940347&flNm=test", "")
    root, _ = parse_xml(raw, context="test")
    assert converter._attachment_nodes(root) == []
    assert len(converter._attachment_nodes(root, include_unlinked=True)) == 1
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache" / "history")
    cache.put_detail("12345", raw.encode(), historical=True)
    failures = attachments.prepare_attachments(ordinance_attachments.CORPUS, ["history/12345"], attachments.PreparationOptions())
    assert failures == {"링크없음": 1}


def test_history_preparation_matches_import_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache" / "history")
    cache.put_detail("12345", XML.encode())
    assert ordinance_attachments.attachments_for("history/12345")
    cache.put_detail("12345", XML.replace("flSeq=166940347", "flSeq=5").encode(), historical=True)
    assert attachments.attachment_key(ordinance_attachments.attachments_for("history/12345")[0]) == "5"
    cache.put_detail("999", XML.encode())
    assert ordinance_attachments.attachments_for("history/999") is None


@pytest.mark.parametrize("damage", ["array", "not_a_directory"])
@pytest.mark.parametrize("entry", ["import", "cli"])
def test_damaged_cache_stops_import_before_any_commit(tmp_path, monkeypatch, attachment_store, entry, damage):
    import subprocess
    import sys
    from unittest.mock import MagicMock

    from ordinances import failures, import_ordinances, rebuild

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache" / "history")
    quarantine, append = MagicMock(), MagicMock()
    monkeypatch.setattr(converter, "quarantine_type", quarantine)
    monkeypatch.setattr(failures, "append_failure", append)
    cache.put_detail("12345", XML.encode("utf-8"), historical=True)
    second = (XML.replace("<자치법규일련번호>12345<", "<자치법규일련번호>12346<")
              .replace("<자치법규ID>2000111<", "<자치법규ID>2000112<").replace("테스트 조례", "둘째 조례")
              .replace("flSeq=166940347", "flSeq=9"))
    cache.put_detail("12346", second.encode("utf-8"), historical=True)
    attachment_store.converted("166940347", "정상\n")
    if damage == "array":
        attachment_store.write("9", "meta.json", b"[]")
    else:
        (attachment_store.root / "009").mkdir(parents=True)
        (attachment_store.root / "009" / "9").write_text("not a directory")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    with pytest.raises(attachments.AttachmentCacheError):
        if entry == "import":
            with attachments.configured(attachment_store.root):
                import_ordinances.import_from_cache(repo, commit=True)
        else:
            monkeypatch.setattr(sys, "argv", ["ordinances.rebuild", "--repo", str(repo), "--commit", "--attachments"])
            rebuild.main()
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"], capture_output=True).returncode != 0
    assert not list(repo.rglob("본문.md"))
    quarantine.assert_not_called()
    append.assert_not_called()
