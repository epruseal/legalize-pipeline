"""Collection and rendering invariants for defective source responses."""

import json
from collections import Counter
from xml.etree import ElementTree

import pytest
import requests

from admrules import analyze_cache, api_client, cache, checkpoint, fetch_cache, snapshot
from admrules.converter import has_current_content, xml_to_markdown
from admrules.import_admrules import metadata_from_raw
from core import quota_budget

PAGE = """<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head>
<title>Error</title><script type="text/javascript">
alert("XML 파싱중 오류 발생");
history.back();
</script></head><body></body></html>""".encode()


def row(serial, status="연혁"):
    return {"행정규칙일련번호": serial, "행정규칙ID": "7" + serial, "현행연혁구분": status,
            "행정규칙명": "규칙 " + serial, "행정규칙종류": "훈령", "발령일자": "19950501",
            "발령번호": "31", "시행일자": "19950501", "소관부처명": "국무총리", "제개정구분코드": "200401"}


def detail(serial, title="서식", live="N"):
    fields = "".join(f"<{k}>{v}</{k}>" for k, v in row(serial).items())
    return (f"<AdmRulService><행정규칙기본정보>{fields}<현행여부>{live}</현행여부></행정규칙기본정보>"
            "<조문내용>제1조 본문</조문내용><별표><별표단위>"
            f"<별표제목><![CDATA[{title}]]></별표제목><별표내용>표 원문</별표내용>"
            "<별표서식파일링크>/LSW/flDownload.do?flSeq=19</별표서식파일링크>"
            "</별표단위></별표></AdmRulService>").encode()


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "admrule")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(api_client, "LAW_API_KEY", "test")
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(api_client, "MAX_RETRIES", 1)
    monkeypatch.setattr(api_client._throttle, "wait", lambda: None)
    replies = {"1": [PAGE, PAGE], "2": [detail("2", live="Y")]}
    calls = Counter()
    monkeypatch.setattr(quota_budget, "STATE_FILE", tmp_path / "quota.json")

    def get(url, params, timeout):
        serial = params["ID"]
        values = replies[serial]
        answer = values[min(calls[serial], len(values) - 1)]
        calls[serial] += 1
        if isinstance(answer, Exception):
            raise answer
        resp = requests.Response()
        resp.status_code, resp._content = answer if isinstance(answer, tuple) else (200, answer)
        return resp

    monkeypatch.setattr(api_client.requests, "get", get)
    history = [row("1"), row("2", "현행")]
    current = [row("2", "현행")]
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda **kw: history if kw.get("history", True) else current)
    published = {"2"}
    monkeypatch.setattr(fetch_cache, "committed_serials", lambda repo: published)
    yield replies, calls, history, current, published
    assert sum(calls.values()) == quota_budget.used_today()


def test_original_null_titles_survive_cache_and_archive(server):
    replies, calls, *_ = server
    raw = detail("1", "\0" * 29)
    replies["1"] = [raw]
    assert fetch_cache.fetch_details([row("1")]).snapshot() == (0, 1, 0)
    assert cache.get_detail("1") == raw
    assert metadata_from_raw(raw)["행정규칙ID"] == "71"
    assert has_current_content(raw)
    assert xml_to_markdown(raw) == xml_to_markdown(detail("1", ""))
    assert xml_to_markdown(raw.decode()) == xml_to_markdown(raw)
    assert cache.prune_details(set()) == ["1"]
    assert api_client.get_admrule_detail("1") == raw
    assert analyze_cache.analyze(cache.CACHE_DIR)["total"] == 1
    assert calls == {"1": 1}


@pytest.mark.parametrize("encoding", ["x-none", "euc-kr"])
def test_error_page_with_an_unreadable_encoding_is_retried(server, encoding):
    replies, calls, *_ = server
    replies["1"] = [f'<?xml version="1.0" encoding="{encoding}"?>'.encode() + PAGE, detail("1")]
    assert api_client.get_admrule_detail("1") == detail("1")
    assert calls == {"1": 2}


@pytest.mark.parametrize("bad", [
    detail("1", "문자\0"), detail("1", "\0").replace(b"<![CDATA[", b"other<![CDATA["),
    detail("1", "\0").replace("별표단위".encode(), b"other"),
    detail("1", "\0").replace("본문".encode(), b"\0"),
    detail("1", "\0").replace(b"71", b"7\0"),
    detail("1", "\0")[:-15], detail("1", "\0").replace(b"\0", b"\x01"),
    b"<AdmRulService><!--" + "<별표제목><![CDATA[\0]]></별표제목>".encode() + b"--></AdmRulService>",
])
def test_only_complete_null_title_cdata_is_recoverable(bad):
    with pytest.raises(ElementTree.ParseError):
        xml_to_markdown(bad)


@pytest.mark.parametrize("bad", [
    detail("1", "\0").replace(b"71", b"99"),
    detail("1", "\0").replace(b"19950501", b"19950502"),
    detail("1", "\0").replace("제1조 본문".encode(), b""),
    detail("9", "\0"), detail("1", "본문\0"),
])
def test_invalid_repair_cannot_overwrite_cached_bytes(server, bad):
    replies, *_ = server
    cache.put_detail("1", detail("1"))
    replies["1"] = [bad]
    assert fetch_cache.fetch_details([row("1")], unpublished={"1"}).snapshot() == (0, 0, 1)
    assert cache.get_detail("1") == detail("1")


def test_only_full_history_can_defer_and_recovered_response_is_retried(server, tmp_path):
    replies, calls, *_ = server
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert calls["1"] == 2 and calls["2"] >= 1
    assert cache.get_detail("1") is None
    assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}
    assert snapshot.load_current_snapshot()["unresolved_history"] == [
        {"id": "71", "serial": "1", "reason": "upstream_xml_parse_error"}]
    pending = snapshot.load_current_snapshot()["unresolved_history"]
    daily = snapshot.write_current_snapshot([row("2", "현행")], history_entries=[])
    assert daily["unresolved_history"] == pending
    assert calls["1"] == 2
    replies["1"] = [detail("1")]
    fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert calls["1"] == 3
    assert cache.get_detail("1") == detail("1")
    assert not snapshot.load_current_snapshot().get("unresolved_history")


@pytest.mark.parametrize("case", ["current", "published", "previous", "control", "cached", "no_repo"])
def test_protected_or_uncorroborated_history_stops_refresh(server, tmp_path, case):
    replies, calls, history, current, published = server
    prior = {"71": "1"} if case == "previous" else {"72": "2"}
    cache.CACHE_DIR.mkdir()
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    before = json.dumps({"schema_version": 1, "rules": prior, "observed_on": "2026-01-01"}).encode()
    path.write_bytes(before)
    if case == "current":
        current.append(row("1", "현행"))
    if case == "published":
        published.add("1")
    if case == "control":
        cache.put_detail("2", detail("2", live="Y"))
        replies["2"] = [PAGE]
    if case == "cached":
        cache.put_detail("1", detail("1"))
    with pytest.raises((SystemExit, RuntimeError)):
        fetch_cache.refresh(published_repo=None if case == "no_repo" else tmp_path, workers=1, skip_quota_check=True)
    assert path.read_bytes() == before
    assert cache.get_detail("1") == (detail("1") if case == "cached" else None)


@pytest.mark.parametrize("second", [
    b"<html>maintenance</html>", (500, PAGE), (404, PAGE), requests.Timeout(),
    PAGE.replace(b"back()", b"forward()"), b"<other/>", b"<AdmRulService>",
    PAGE.replace(b"<body>", b"<body>outage"),
])
def test_changed_errors_fail_instead_of_deferring(server, second, tmp_path):
    replies, calls, *_ = server
    replies["1"] = [PAGE, second]
    with pytest.raises(SystemExit):
        fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
    assert calls["1"] == 2
    assert cache.get_detail("1") is None
    assert not snapshot.load_current_snapshot()


def test_limited_probe_is_strict_and_transient_error_can_recover(server):
    replies, calls, *_ = server
    assert fetch_cache.fetch_details([row("1")], limit=1).snapshot() == (0, 0, 1)
    assert calls["1"] == 2
    replies["1"] = [PAGE] * 3 + [detail("1")]
    assert fetch_cache.fetch_details([row("1")], limit=1).snapshot() == (0, 1, 0)
    assert calls["1"] == 4
    assert cache.get_detail("1") == detail("1")


@pytest.mark.parametrize("today,page,known", [
    ((2027, 1, 30), PAGE, 1), ((2027, 1, 31), PAGE, 0), ((2027, 1, 30), PAGE + b"\n", 0),
])
def test_published_error_page_needs_its_unexpired_exception(server, tmp_path, monkeypatch, today, page, known):
    """A published revision cannot be unresolved history, so issue 45 keeps an exception for three serials."""
    from datetime import date
    from hashlib import sha256

    from admrules import detail_failure_allowlist

    class Today(date):
        @classmethod
        def today(cls):
            return cls(*today)

    replies, calls, history, current, published = server
    published.add("1")
    replies["1"] = [page, page]
    entry = {"reason": "upstream_html_error_page", "expected_error": ["sha256=" + sha256(PAGE).hexdigest()],
             "expires_on": "2027-01-31"}
    monkeypatch.setattr(detail_failure_allowlist, "date", Today)
    monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: {"1": entry})
    if known:
        fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
        assert snapshot.load_current_snapshot()["rules"] == {"72": "2"}
        assert not snapshot.load_current_snapshot().get("unresolved_history")
    else:
        with pytest.raises(RuntimeError, match="Cannot defer upstream XML failure for admrule 1"):
            fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
        assert snapshot.load_current_snapshot() is None
    assert cache.get_detail("1") is None


@pytest.mark.parametrize("page", [b"<other/>", PAGE.replace(b"<body>", b"<body>outage"), PAGE])
def test_shipped_exceptions_match_only_the_recorded_page(server, page):
    """The recorded digest is the only evidence. A general message must not match (#45)."""
    from admrules import detail_failure_allowlist

    detail_failure_allowlist.load_allowlist.cache_clear()
    replies, calls, *_ = server
    serials = sorted(detail_failure_allowlist.load_allowlist())
    replies.update({serial: [page] for serial in serials})
    counter = fetch_cache.fetch_details([row(serial) for serial in serials], workers=1)
    assert counter.snapshot() == (0, 0, len(serials))
    assert not counter.snapshot_all().get("known_failures")


@pytest.mark.parametrize("skip", [False, True])
def test_full_fetch_checks_the_daily_limit_before_each_attempt(server, tmp_path, monkeypatch, skip):
    replies, calls, *_ = server
    replies["1"] = [detail("1")]
    monkeypatch.setattr(quota_budget, "DEFAULT_DAILY_BUDGET", 2)
    monkeypatch.setattr(fetch_cache, "ensure_headroom", lambda **kwargs: None)
    if skip:
        fetch_cache.refresh(published_repo=tmp_path, workers=1, skip_quota_check=True)
        assert sum(calls.values()) >= 2
        return
    with pytest.raises(SystemExit):
        fetch_cache.refresh(published_repo=tmp_path, workers=1)
    assert sum(calls.values()) == 1
    assert snapshot.load_current_snapshot() is None


def test_null_title_detail_keeps_attachments_and_the_original_publication(server, tmp_path):
    """The same bytes must pass collection, attachment planning and the comparison with the original publication."""
    from admrules import attachments
    from admrules.import_admrules import import_from_cache
    from tests.test_admrules.test_snapshot import init_repo

    replies, calls, history, current, _ = server
    replies["2"] = [detail("2", "\0" * 29, live="Y")]
    assert fetch_cache.fetch_details(current).snapshot() == (0, 1, 0)
    assert attachments.attachments_for("2")
    assert attachments.attachments_for("2")[0]["제목"] == ""
    repo = tmp_path / "repo"
    init_repo(repo)
    assert import_from_cache(repo, commit=True)["committed"] == 1
    selection = snapshot.write_current_snapshot(current, history_entries=[], repo=repo)
    snapshot.reconcile_published_selection(repo, selection)
    from core.publication import publication_state
    originals = publication_state(repo).originals["72", "2"]
    assert len(originals) == 1
