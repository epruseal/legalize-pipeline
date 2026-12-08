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
