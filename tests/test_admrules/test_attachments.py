"""Attachment rendering, snapshot mode and commands for administrative rules (pipeline#13)."""

import subprocess
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
import yaml

from admrules import attachments as admrule_attachments
from admrules import cache, fetch_cache, snapshot, update
from admrules.converter import xml_to_markdown
from admrules.import_admrules import import_from_cache
from core import attachments

BYLAW = """<별표><별표번호>0001</별표번호><별표구분>별표</별표구분><별표제목>수수료</별표제목>
<별표서식파일링크>/LSW/flDownload.do?flSeq=77</별표서식파일링크></별표>"""

XML = f"""<AdmRulService><행정규칙ID>123</행정규칙ID><행정규칙일련번호>1</행정규칙일련번호>
<행정규칙명>첨부 고시</행정규칙명><행정규칙종류>고시</행정규칙종류><소관부처명>금융감독원</소관부처명>
<발령일자>20240101</발령일자><현행여부>Y</현행여부><제개정구분명>제정</제개정구분명><제개정구분코드>200401</제개정구분코드>
<조문내용>제1조 본문 1</조문내용>{BYLAW}</AdmRulService>"""

ATTACHMENT_ONLY = """<AdmRulService><행정규칙ID>9</행정규칙ID><행정규칙일련번호>9</행정규칙일련번호>
<행정규칙명>원문 고시</행정규칙명><행정규칙종류>고시</행정규칙종류><소관부처명>금융감독원</소관부처명>
<발령일자>20240101</발령일자><첨부파일><첨부파일명>원문.pdf</첨부파일명>
<첨부파일링크>/LSW/flDownload.do?flSeq=88</첨부파일링크></첨부파일></AdmRulService>"""


@pytest.mark.parametrize("case", ["only", "first", "last", "empty", "nameless", "two", "none"])
def test_source_bundle_publication(case, tmp_path, monkeypatch, attachment_store):
    import re
    from admrules import converter
    from core.counter import Counter
    from core.xml import parse_xml

    linked = "<첨부파일명>첫째.pdf</첨부파일명><첨부파일링크>/LSW/flDownload.do?flSeq=7</첨부파일링크>"
    unlinked = "<첨부파일명>누락.pdf</첨부파일명>"
    second = linked.replace("첫째", "둘째").replace("flSeq=7", "flSeq=8")
    children = {"only": unlinked, "first": unlinked + linked, "last": linked + unlinked,
                "empty": unlinked + "<첨부파일링크/>",
                "nameless": "<첨부파일링크>/LSW/flDownload.do?flSeq=7</첨부파일링크>",
                "two": linked + second, "none": ""}[case]
    raw = re.sub(r"<첨부파일>.*?</첨부파일>", "<첨부파일>" + children + "</첨부파일>" if case != "none" else "", ATTACHMENT_ONLY, flags=re.DOTALL)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "source")
    cache.put_detail("9", raw.encode())
    for key in ("7", "8"):
        attachment_store.converted(key, f"첨부 본문 {key}\n")
    monkeypatch.setattr(attachments.Fetcher, "download", lambda *args: pytest.fail("external fetch"))
    monkeypatch.setattr(attachments, "_run_kordoc", lambda *args: pytest.fail("unexpected conversion"))
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [{"행정규칙일련번호": "9"}])
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: Counter())
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "initial"], check=True, capture_output=True)
    root, _ = parse_xml(raw)
    default = converter._source_attachment_nodes(root)
    assert all(item.get("파일링크") for item in default)
    stats = update.run(repo=repo, limit=1, commit=True, attachment_preparation=attachments.PreparationOptions())
    # A file without a link does not stop the document or the file with a link next to it.
    assert stats["errors"] == 0 and stats["committed"] == 1
    body = next(repo.rglob("본문.md")).read_text()
    assert "미수집" not in body
    for key in {"two": ["7", "8"], "none": [], "only": [], "empty": []}.get(case, ["7"]):
        assert f"첨부 본문 {key}" in body


def test_default_off_output_ignores_cache(attachment_store):
    attachment_store.converted("77", "수수료 표\n")
    default = xml_to_markdown(XML)
    with attachments.rendering_disabled():
        assert xml_to_markdown(XML) == default
    assert "원문키" not in default and "## 첨부" not in default


def test_rendering_appends_after_body(attachment_store):
    meta = attachment_store.fetched("77")
    attachment_store.converted("77", "수수료 표\n")
    default = xml_to_markdown(XML)
    with attachments.configured(attachment_store.root):
        markdown = xml_to_markdown(XML)
    assert "  원문키: '77'\n  원문상태: '수집됨'\n" in markdown
    assert f"  원문크기: {meta['size']}\n" in markdown
    default_fm, default_body = default.split("---\n", 2)[1:]
    fm, body = markdown.split("---\n", 2)[1:]
    added = {"원문키": "77", "원문상태": "수집됨", "원문sha256": meta["sha256"], "원문크기": meta["size"],
             "원문형식": "pdf", "변환상태": "변환됨"}
    expected = yaml.safe_load(default_fm)
    expected["첨부파일"][0].update(added)
    assert yaml.safe_load(fm) == expected
    assert body == default_body.rstrip("\n") + "\n\n## 첨부\n\n### 수수료\n\n수수료 표\n"


def test_attachment_metadata_argument_path_is_annotated(attachment_store):
    attachment_store.converted("5", "별지\n")
    supplied = [{"별표번호": "1", "별표가지번호": "", "별표구분": "별지", "제목": "",
                 "파일링크": attachments.download_url("5")}]
    with attachments.configured(attachment_store.root):
        markdown = xml_to_markdown(XML, attachment_metadata=supplied)
    assert "  원문키: '5'\n" in markdown and "원문키: '77'" not in markdown
    assert markdown.endswith("\n\n## 첨부\n\n### 별지 1\n\n별지\n")
    assert supplied[0].get("원문키") is None


def test_attachment_only_path_is_annotated(attachment_store):
    attachment_store.converted("88", "원문 본문\n")
    with attachments.configured(attachment_store.root):
        markdown = xml_to_markdown(ATTACHMENT_ONLY)
    assert "본문출처: 'attachment-only'" in markdown
    assert "  별표구분: '원문첨부'\n  제목: '원문.pdf'\n" in markdown
    assert "  원문키: '88'\n" in markdown
    assert markdown.endswith("<https://www.law.go.kr/LSW/flDownload.do?flSeq=88>\n\n## 첨부\n\n### 원문.pdf\n\n원문 본문\n")


def _init_repo(path):
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.invalid"], check=True)


@pytest.fixture
def published(tmp_path, monkeypatch, attachment_store):
    """A repository rebuilt with --attachments, and request counting for later updates."""
    from admrules import api_client, rebuild

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", XML.encode("utf-8"))
    attachment_store.converted("77", "수수료 표\n")
    snapshot.write_current_snapshot([{"행정규칙ID": "123", "행정규칙일련번호": "1", "현행연혁구분": "현행",
                                      "제개정구분명": "제정"}])
    repo = tmp_path / "repo"
    _init_repo(repo)
    monkeypatch.setattr(sys, "argv", ["admrules.rebuild", "--repo", str(repo), "--commit", "--attachments"])
    rebuild.main()
    assert attachments.rendering_root() == attachment_store.root
    attachments.reset_rendering()
    calls = []
    monkeypatch.setattr(api_client, "_request", lambda url, params: calls.append(params) or SimpleNamespace(content=XML.encode()))
    monkeypatch.setattr(update, "fetch_all_current", lambda **kw: [
        {"행정규칙ID": "123", "행정규칙일련번호": "1", "현행연혁구분": "현행", "제개정구분명": "제정"}
    ] if kw.get("history") is False else [])
    return SimpleNamespace(repo=repo, calls=calls, store=attachment_store)


def test_snapshot_same_mode_does_not_refetch(published):
    body = next(published.repo.rglob("본문.md")).read_text(encoding="utf-8")
    assert body.endswith("\n\n## 첨부\n\n### 수수료\n\n수수료 표\n")
    head = subprocess.check_output(["git", "-C", str(published.repo), "rev-parse", "HEAD"])
    with attachments.configured(published.store.root):
        result = update.run(repo=published.repo, commit=True, workers=1)
    assert result["snapshot_refetched"] == 0 and result["committed"] == 0
    assert published.calls == []
    assert subprocess.check_output(["git", "-C", str(published.repo), "rev-parse", "HEAD"]) == head


@pytest.mark.parametrize("change", ["mode", "state"])
def test_attachment_change_after_publication_corrects_the_current_document(published, change):
    """Another rendering mode or attachment state changes only the current tree (#180)."""
    if change == "state":
        published.store.convert_failed("77", "timeout")
    root = published.store.root if change == "state" else None
    for corrected in (1, 0):
        with attachments.configured(root) if root else nullcontext():
            result = update.run(repo=published.repo, commit=True, workers=1)
            body = next(published.repo.rglob("본문.md")).read_text(encoding="utf-8")
            assert body == xml_to_markdown(XML.encode())
        assert (result["committed"], result["snapshot_committed"]) == (0, corrected)
        assert "수수료 표" not in body and len(published.calls) == 1


@pytest.mark.parametrize("flag,refetched", [(["--attachments"], 0), ([], 1)])
def test_fetch_cache_published_repo_uses_run_mode(published, monkeypatch, flag, refetched):
    rows = [{"행정규칙ID": "123", "행정규칙일련번호": "1", "현행연혁구분": "현행", "제개정구분명": "제정"}]
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda **kw: rows)
    monkeypatch.setattr(sys, "argv", ["admrules.fetch_cache", "--skip-quota-check", "--workers", "1",
                                      "--published-repo", str(published.repo), *flag])
    fetch_cache.main()
    assert len(published.calls) == refetched
    assert snapshot.load_current_snapshot()["refreshed_details"] == refetched


def test_source_link_without_a_name_is_prepared(tmp_path, monkeypatch, attachment_store):
    # The document shows this link, so the preparation must fetch it.
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("9", ATTACHMENT_ONLY.replace("<첨부파일명>원문.pdf</첨부파일명>", "").encode("utf-8"))
    monkeypatch.setattr(attachments.Fetcher, "download", lambda *args: attachments.FetchResult("failed", 1, reason="http_404"))
    failures = attachments.prepare_attachments(admrule_attachments.CORPUS, ["9"], attachments.PreparationOptions())
    assert failures == {"수집실패:http_404": 1}
    assert "미수집" not in xml_to_markdown(cache.get_detail("9"))


def test_command_includes_retired_serials_and_source_attachments(tmp_path, monkeypatch, attachment_store, capsys):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", XML.encode("utf-8"))
    retired = tmp_path / "cache" / "retired"
    retired.mkdir()
    (retired / "9.xml").write_bytes(ATTACHMENT_ONLY.encode("utf-8"))
    assert cache.list_cached_serials() == ["1", "9"]
    assert [attachments.attachment_key(a) for a in admrule_attachments.attachments_for("9")] == ["88"]
    assert admrule_attachments.main(["status", "--all"]) == 0
    assert capsys.readouterr().out.startswith("documents=2 keys=2 link_errors=0\n")


def _assert_no_history(repo):
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"], capture_output=True).returncode != 0
    assert not list(repo.rglob("본문.md"))


@pytest.mark.parametrize("entry", ["import", "cli"])
def test_damaged_cache_stops_import_before_any_commit(tmp_path, monkeypatch, attachment_store, entry):
    from admrules import rebuild

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", XML.encode("utf-8"))
    cache.put_detail("2", XML.replace("<행정규칙일련번호>1<", "<행정규칙일련번호>2<").replace("flSeq=77", "flSeq=78")
                     .replace("<행정규칙ID>123<", "<행정규칙ID>124<").encode("utf-8"))
    attachment_store.converted("77", "정상\n")
    attachment_store.write("78", "meta.json", b'{"schema": 1, "schema": 1}')
    repo = tmp_path / "repo"
    _init_repo(repo)
    with pytest.raises(attachments.AttachmentCacheError):
        if entry == "import":
            with attachments.configured(attachment_store.root):
                import_from_cache(repo, commit=True)
        else:
            monkeypatch.setattr(sys, "argv", ["admrules.rebuild", "--repo", str(repo), "--commit",
                                              "--limit", "5", "--attachments"])
            rebuild.main()
    _assert_no_history(repo)
