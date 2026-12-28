"""The addenda follow the body of an administrative rule, and they are not body text (#247)."""

import json
import unicodedata

import pytest
import requests

from admrules import cache, converter, snapshot, update
from admrules.converter import has_current_content, xml_to_markdown
from admrules.import_admrules import import_from_cache
from core import attachments, http
from tests.test_admrules.test_attachments import ATTACHMENT_ONLY, XML
from tests.test_admrules.test_snapshot import detail, git, source_row
from tests.test_admrules.test_source_run import conflict  # noqa: F401


def with_addenda(raw, *texts):
    """Add the addenda element as the source writes it: a date, a number and a text for each addendum."""
    items = "".join(f"<부칙공포일자>20240101</부칙공포일자><부칙공포번호>1</부칙공포번호><부칙내용><![CDATA[{text}]]></부칙내용>" for text in texts)
    added = f"<부칙>\n{items}</부칙></AdmRulService>"
    return raw.replace("</AdmRulService>", added) if isinstance(raw, str) else raw.replace(b"</AdmRulService>", added.encode())


@pytest.mark.parametrize("texts, section", [
    pytest.param(["부칙 <제1호, 2024. 1. 1.>\n이 고시는 발령한 날부터 시행한다.\n"],
                 "부칙 <제1호, 2024. 1. 1.>\n이 고시는 발령한 날부터 시행한다.", id="one"),
    # The source order stays, also when a later date comes first. An equal text stays too.
    pytest.param(["부칙 (2024. 1. 1.)", "부칙 (2020. 1. 1.)", "부칙 (2020. 1. 1.)"],
                 "부칙 (2024. 1. 1.)\n\n부칙 (2020. 1. 1.)\n\n부칙 (2020. 1. 1.)", id="source-order"),
    pytest.param(["", " \n\u3000", "\n  부칙\n"], "부칙", id="empty-text"),
    pytest.param(["부칙\n제1조(시행일) ① 발령한 날부터 시행한다.\n\n  1. 첫째\n    가. 둘째\n제1장 총칙"],
                 "부칙\n제1조(시행일) ① 발령한 날부터 시행한다.\n\n  1. 첫째\n    가. 둘째\n제1장 총칙", id="no-structure"),
    pytest.param(["부칙\n┌─┐\r\n│ 가 │\r\n└─┘"], "부칙\n┌─┐\n│ 가 │\n└─┘", id="table"),
    # A link does not go from one addendum to the next.
    pytest.param(["[별표 3](일반직등)과 [법령](https://example.test)", "부칙 [별표", "](둘째) [가](", "나)"],
                 "\\[별표 3](일반직등)과 [법령](https://example.test)\n\n부칙 [별표\n\n](둘째) [가](\n\n나)", id="links"),
    pytest.param([unicodedata.normalize("NFD", "부칙")], "부칙", id="nfc"),
    pytest.param(["제1조 본문 1"], "제1조 본문 1", id="same-as-body"),
])
def test_addenda_follow_the_body(texts, section):
    plain = xml_to_markdown(XML)
    assert plain.endswith("\n\n제1조 본문 1\n") and "부칙" not in plain
    assert xml_to_markdown(with_addenda(XML, *texts)) == plain.rstrip("\n") + "\n\n## 부칙\n\n" + section + "\n"


@pytest.mark.parametrize("texts", [[], [""], [" \n"]])
def test_no_addenda_give_no_section(texts):
    assert xml_to_markdown(with_addenda(XML, *texts)) == xml_to_markdown(XML)


def test_addenda_come_before_converted_attachments(attachment_store):
    attachment_store.converted("77", "수수료 표\n")
    with attachments.configured(attachment_store.root):
        markdown = xml_to_markdown(with_addenda(XML, "부칙 <제1호>"))
    assert markdown.endswith("\n\n제1조 본문 1\n\n## 부칙\n\n부칙 <제1호>\n\n## 첨부\n\n### 수수료\n\n수수료 표\n")


def test_addenda_are_not_body_text(tmp_path, monkeypatch):
    """A rule that has only addenda keeps its notice, its source links, and the body check."""
    empty = with_addenda(XML.replace("<조문내용>제1조 본문 1</조문내용>", ""), "부칙 <제1호>")
    text = xml_to_markdown(empty)
    assert "본문출처: 'parsing-failed'" in text
    assert text.endswith("\n\n본문은 국가법령정보센터 원문 또는 첨부파일을 참조하세요.\n\n## 부칙\n\n부칙 <제1호>\n")
    assert not has_current_content(empty.encode())

    linked = with_addenda(ATTACHMENT_ONLY, "부칙 <제1호>")
    text = xml_to_markdown(linked)
    assert "본문출처: 'attachment-only'" in text and "별표구분: '원문첨부'" in text
    assert text.endswith("<https://www.law.go.kr/LSW/flDownload.do?flSeq=88>\n\n## 부칙\n\n부칙 <제1호>\n")
    assert has_current_content(linked.encode())

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", empty.encode())
    selection = {"schema_version": 1, "observed_on": "2025-01-02", "rules": {"123": "1"}, "required_body_ids": ["123"]}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
    with pytest.raises(RuntimeError, match="body regression"):
        snapshot.validate_snapshot_inputs()


@pytest.mark.parametrize("published", ["with addenda", "without addenda"])
def test_update_needs_a_repository_of_the_same_renderer(conflict, monkeypatch, published):  # noqa: F811
    """An older repository gets a request and a correction for each current rule with addenda.

    So a changed renderer goes into operation together with a rebuilt repository.
    """
    repo, section = conflict.repo, converter._addenda_section
    if published == "without addenda":
        monkeypatch.setattr(converter, "_addenda_section", lambda root: "")
    answers = {"1": conflict.second} | {
        serial: with_addenda(detail(serial, name=f"규정 {serial}").replace(b"123", b"50" + serial.encode()), "부칙 <제1호>")
        for serial in ("2", "3")}
    for serial, raw in answers.items():
        cache.put_detail(serial, raw)
    import_from_cache(repo, serials=["2", "3"], commit=True)
    rows = [source_row("1"), *({**source_row(serial), "행정규칙ID": "50" + serial} for serial in ("2", "3"))]
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: rows)

    def request(url, *, params, timeout):
        conflict.calls.append(params["ID"])
        response = requests.Response()
        response.status_code, response._content = 200, answers[params["ID"]]
        return response

    monkeypatch.setattr(http.requests, "get", request)
    assert update.run(repo=repo, commit=True)["errors"] == 0
    conflict.calls.clear()
    head = git(repo, "rev-parse", "HEAD")

    monkeypatch.setattr(converter, "_addenda_section", section)
    stats = update.run(repo=repo, commit=True)
    assert stats["errors"] == 0
    same = published == "with addenda"
    assert (git(repo, "rev-parse", "HEAD") == head) == same
    assert stats["snapshot_committed"] == (0 if same else 1)
    assert set(conflict.calls) == (set() if same else {"2", "3"})
    assert sum("\n## 부칙\n" in path.read_text() for path in repo.rglob("본문.md")) == 2
