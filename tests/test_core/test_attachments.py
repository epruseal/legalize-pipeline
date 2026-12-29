"""Tests for core/attachments.py (pipeline#13)."""

import collections
import contextlib
import hashlib
import json
import os
import shutil
import stat
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import responses as responses_lib
from requests.structures import CaseInsensitiveDict

from core import attachments as att

# ---------------------------------------------------------------------------
# 1. Link keys. The compiler tests use the same vectors.
# ---------------------------------------------------------------------------

def _key_corpus(*keys):
    return att.Corpus("test", lambda: [], lambda _: [{"파일링크": att.download_url(key)} for key in keys])


@pytest.fixture
def preparation(monkeypatch):
    """Replace the network, the converter and the clock. Record the calls."""
    env = SimpleNamespace(calls=[], results={}, now="2026-12-01T00:00:00Z", conversion=("ok", "본문\n"))

    def download(self, url):
        key = att.link_key(url)
        env.calls.append(f"fetch {key}")
        reason = env.results.get(key)
        if isinstance(reason, list):  # one result for each request
            reason = reason.pop(0)
        if reason:
            return att.FetchResult("failed", 3, reason=reason)
        return att.FetchResult("ok", 1, b"%PDF test", "pdf")

    monkeypatch.setattr(att.Fetcher, "download", download)
    monkeypatch.setattr(att, "kordoc_version", lambda executable: "test")
    monkeypatch.setattr(att, "_run_kordoc", lambda *args: env.calls.append("convert") or env.conversion)
    monkeypatch.setattr(att, "_now", lambda: env.now)
    return env


@pytest.mark.parametrize("state,calls,failures", [
    ("fresh", ["fetch 7", "convert"], {}),
    ("cached", [], {}),
    ("fetch_failed", [], {"수집실패:html_error": 1}),
    ("transient_failed", [], {"수집실패:network_error": 1}),
    ("convert_failed", [], {"변환실패:unsupported_format": 1}),
    ("bad_link", [], {"링크오류": 1}),
    ("no_link", [], {"링크없음": 1}),
])
def test_automatic_preparation(state, calls, failures, attachment_store, preparation):
    store = attachment_store
    corpus = _key_corpus("7")
    if state == "cached":
        store.converted("7", "본문\n")
    elif state == "fetch_failed":
        store.fetch_failed("7")
    elif state == "transient_failed":
        # The fetch command wrote this record. A build can have published it, so it stays as it is.
        store.fetch_failed("7", "network_error", None)
    elif state == "convert_failed":
        store.convert_failed("7")
    elif state == "bad_link":
        corpus.attachments_for = lambda _: [{"파일링크": "https://example.invalid/?flSeq=7"}]
    elif state == "no_link":
        corpus.attachments_for = lambda _: [{}]
    assert att.prepare_attachments(corpus, ["1"], att.PreparationOptions()) == failures
    assert preparation.calls == calls
    assert att.rendering_root() == store.root


@pytest.mark.parametrize("result", [None, "http_404", "http_500"])
def test_damaged_pending_record_stops_before_the_request(result, attachment_store, preparation):
    path = attachment_store.record("7", "fetch_pending.json", {"schema": 1, "first_failed_at": "yesterday", "reason": "http_500"})
    preparation.results["7"] = result
    with pytest.raises(att.AttachmentCacheError, match="first_failed_at"):
        att.prepare_attachments(_key_corpus("7"), ["1"], att.PreparationOptions())
    assert preparation.calls == [] and path.exists()


def test_explicit_retry_keeps_a_transient_failure_final(attachment_store, preparation):
    attachment_store.fetch_failed("7", "http_404", 404)
    preparation.results["7"] = "http_503"
    options = att.PreparationOptions(retry_failed=True)
    assert att.prepare_attachments(_key_corpus("7"), ["1"], options) == {"수집실패:http_503": 1}
    assert not (attachment_store.dir("7") / "fetch_pending.json").exists()


def test_many_attachments_without_a_response_end_the_tries(attachment_store, preparation):
    keys = [str(number) for number in range(100, 100 + att.MAX_NO_RESPONSE + 5)]
    preparation.results.update(dict.fromkeys(keys, "network_error"))
    with pytest.raises(att.AttachmentPending, match=f"{att.MAX_NO_RESPONSE} attachments"):
        att.prepare_attachments(_key_corpus(*keys), ["1"], att.PreparationOptions())
    assert len(preparation.calls) == att.MAX_NO_RESPONSE


def test_final_failures_without_a_response_also_count_for_the_limit(attachment_store, preparation):
    """The limit counts the tries of this run. The records of earlier runs send no request."""
    old = [str(number) for number in range(100, 100 + att.MAX_NO_RESPONSE)]
    preparation.results.update(dict.fromkeys(old, "network_error"))
    options = att.PreparationOptions()
    with pytest.raises(att.AttachmentPending):
        att.prepare_attachments(_key_corpus(*old), ["1"], options)
    preparation.now = "2026-12-04T00:00:00Z"
    preparation.calls.clear()
    with pytest.raises(att.AttachmentPending, match="0 attachments are pending"):
        att.prepare_attachments(_key_corpus(*old, "7"), ["1"], options)
    assert preparation.calls == [f"fetch {key}" for key in old] and att.rendering_root() is None
    preparation.calls.clear()
    assert att.prepare_attachments(_key_corpus(*old, "7"), ["1"], options) == {"수집실패:network_error": len(old)}
    assert preparation.calls == ["fetch 7", "convert"]


def test_final_failures_up_to_the_limit_do_not_stop_a_complete_preparation(attachment_store, preparation):
    keys = [str(number) for number in range(100, 100 + att.MAX_NO_RESPONSE)]
    attachment_store.converted("999", "본문\n")
    for key in keys:
        attachment_store.record(key, "fetch_pending.json",
                                {"schema": 1, "first_failed_at": "2026-11-01T00:00:00Z", "reason": "network_error"})
    preparation.results.update(dict.fromkeys(keys, "network_error"))
    assert att.prepare_attachments(_key_corpus(*keys, "999"), ["1"], att.PreparationOptions()) == {
        "수집실패:network_error": len(keys)}


@pytest.mark.parametrize("reason", ["http_503", "http_429", "truncated"])
def test_one_waiting_period_covers_many_answered_failures(reason, attachment_store, preparation):
    keys = [str(number) for number in range(100, 100 + 2 * att.MAX_NO_RESPONSE + 5)]
    preparation.results.update(dict.fromkeys(keys, reason))
    corpus, options = _key_corpus(*keys), att.PreparationOptions()
    with pytest.raises(att.AttachmentPending, match=f"{len(keys)} attachments"):
        att.prepare_attachments(corpus, ["1"], options)
    preparation.now = "2026-12-04T00:00:00Z"
    assert att.prepare_attachments(corpus, ["1"], options) == {f"수집실패:{reason}": len(keys)}


@pytest.mark.parametrize("state", ["damaged", "missing", "no_kordoc", "kordoc_start", "source_changed"])
def test_automatic_preparation_stops(state, attachment_store, preparation, monkeypatch):
    store = attachment_store
    corpus = _key_corpus("7")
    if state == "damaged":
        store.converted("7", "본문\n")
        store.write("7", "converted.md", "broken")
    elif state == "missing":
        corpus.attachments_for = lambda _: None
    elif state == "no_kordoc":
        monkeypatch.setattr(att, "kordoc_version", lambda executable: None)
    elif state == "kordoc_start":
        def stopped(*args):
            raise att.AttachmentCacheError("cannot start kordoc")
        monkeypatch.setattr(att, "_run_kordoc", stopped)
    elif state == "source_changed":
        monkeypatch.setattr(att, "convert_key", lambda *args, **kwargs: "source_mismatch")
    with pytest.raises(att.AttachmentCacheError):
        att.prepare_attachments(corpus, ["1"], att.PreparationOptions())
    assert not (store.dir("7") / "convert.json").exists() or state == "damaged"
    assert att.rendering_root() is None


def test_recorded_failures_do_not_stop_the_other_attachments(attachment_store, preparation, caplog):
    preparation.results.update({"7": "http_404", "8": "html_error"})
    failures = att.prepare_attachments(_key_corpus("7", "8", "9"), ["1"], att.PreparationOptions())
    assert failures == {"수집실패:http_404": 1, "수집실패:html_error": 1}
    assert (attachment_store.dir("9") / "converted.md").exists()
    caplog.set_level("INFO")
    att.log_attachment_failures(_key_corpus(), failures)
    assert caplog.messages == ["test attachment failures in the selected documents: 2 (수집실패:html_error=1, 수집실패:http_404=1), without a link: 0"]
    caplog.clear()
    att.log_attachment_failures(_key_corpus(), collections.Counter({"링크없음": 3}))
    assert caplog.messages == ["test attachment failures in the selected documents: 0 (none), without a link: 3"]


@pytest.mark.parametrize("reason", ["network_error", "truncated", "http_429", "http_500", "http_503"])
def test_transient_failure_waits_and_then_is_published(reason, attachment_store, preparation, caplog):
    corpus, options = _key_corpus("7", "8"), att.PreparationOptions()
    preparation.results["7"] = reason
    # The first day stops, names the attachment and prepares the other one.
    with pytest.raises(att.AttachmentCacheError, match="1 attachments are pending"):
        att.prepare_attachments(corpus, ["문서1"], options)
    assert f"test attachment 7 of document 문서1 is pending: {reason} since 2026-12-01T00:00:00Z" in caplog.messages
    assert att.read_meta(attachment_store.dir("7"), "7") is None  # The compiler reports 미수집.
    assert (attachment_store.dir("8") / "converted.md").exists()
    assert att.rendering_root() is None
    # One second before the end of the period, the run still stops.
    preparation.now = "2026-12-03T23:59:59Z"
    with pytest.raises(att.AttachmentCacheError):
        att.prepare_attachments(corpus, ["문서1"], options)
    assert att.read_pending(attachment_store.dir("7"))["first_failed_at"] == "2026-12-01T00:00:00Z"
    # A failed try after the period is final.
    preparation.now = "2026-12-04T00:00:00Z"
    assert att.prepare_attachments(corpus, ["문서1"], options) == {f"수집실패:{reason}": 1}
    assert not (attachment_store.dir("7") / "fetch_pending.json").exists()
    # The published failure stays, even when the source can answer again.
    preparation.results.clear()
    preparation.calls.clear()
    assert att.prepare_attachments(corpus, ["문서1"], options) == {f"수집실패:{reason}": 1}
    assert preparation.calls == []


@pytest.mark.parametrize("second,expected", [(None, {}), ("http_404", {"수집실패:http_404": 1})])
def test_transient_failure_is_tried_again_on_the_next_run(second, expected, attachment_store, preparation):
    corpus, options = _key_corpus("7"), att.PreparationOptions()
    preparation.results["7"] = "http_503"
    with pytest.raises(att.AttachmentCacheError):
        att.prepare_attachments(corpus, ["1"], options)
    preparation.results["7"] = second
    preparation.now = "2026-12-10T00:00:00Z"  # A late next run still tries once before it decides.
    assert att.prepare_attachments(corpus, ["1"], options) == expected
    assert not (attachment_store.dir("7") / "fetch_pending.json").exists()


def _records(store, key):
    return sorted(path.name for path in store.dir(key).glob("*.json"))


@pytest.mark.parametrize("second,failures", [
    (None, {}),
    ("http_404", {"수집실패:http_404": 1}),
    ("html_error", {"수집실패:html_error": 1}),
    ("http_503", {"수집실패:http_404": 1}),  # A 404 does not stop the publication.
    ("network_error", {"수집실패:http_404": 1}),
])
@pytest.mark.parametrize("earlier", ["new", "pending"])
def test_404_is_tried_once_more_after_the_other_attachments(earlier, second, failures, attachment_store, preparation):
    if earlier == "pending":
        attachment_store.record("7", "fetch_pending.json",
                                {"schema": 1, "first_failed_at": "2026-11-30T00:00:00Z", "reason": "http_503"})
    preparation.results["7"] = ["http_404", second]
    corpus, options = _key_corpus("7", "8"), att.PreparationOptions()
    assert att.prepare_attachments(corpus, ["1"], options) == failures
    assert [call for call in preparation.calls if call != "convert"] == ["fetch 7", "fetch 8", "fetch 7"]
    assert _records(attachment_store, "7") == (["meta.json"] if failures else ["convert.json", "meta.json"])
    assert "first_failed_at" not in att.read_meta(attachment_store.dir("7"), "7")
    # The recorded result is final for an update. A published document does not change.
    preparation.calls.clear()
    preparation.now = "2026-12-02T00:00:00Z"
    assert att.prepare_attachments(corpus, ["1"], options) == failures
    assert preparation.calls == []


def test_interruption_before_the_second_try_records_no_404(attachment_store, preparation, monkeypatch):
    preparation.results["7"] = ["http_404"]
    original = att.Fetcher.download

    def download(self, url):
        if att.link_key(url) == "8":
            raise KeyboardInterrupt
        return original(self, url)

    monkeypatch.setattr(att.Fetcher, "download", download)
    with pytest.raises(KeyboardInterrupt):
        att.prepare_attachments(_key_corpus("7", "8"), ["1"], att.PreparationOptions())
    assert _records(attachment_store, "7") == []


def test_404_keeps_its_result_when_the_response_limit_ends_the_requests(attachment_store, preparation):
    """All other failures become final in this run, so only the 404 could stop the publication."""
    keys = [str(number) for number in range(100, 100 + att.MAX_NO_RESPONSE)]
    for key in keys:
        attachment_store.record(key, "fetch_pending.json",
                                {"schema": 1, "first_failed_at": "2026-11-01T00:00:00Z", "reason": "network_error"})
    preparation.results.update(dict.fromkeys(keys, "network_error"), **{"7": "http_404"})
    assert att.prepare_attachments(_key_corpus("7", *keys), ["1"], att.PreparationOptions()) == {
        "수집실패:http_404": 1, "수집실패:network_error": len(keys)}
    assert preparation.calls.count("fetch 7") == 1


def test_404_is_not_recorded_when_the_run_stops_before_all_first_tries(attachment_store, preparation):
    keys = [str(number) for number in range(100, 100 + att.MAX_NO_RESPONSE + 1)]
    preparation.results.update(dict.fromkeys(keys, "network_error"), **{"7": "http_404"})
    with pytest.raises(att.AttachmentPending):
        att.prepare_attachments(_key_corpus("7", *keys), ["1"], att.PreparationOptions())
    assert _records(attachment_store, "7") == []  # The next run tries it as a new attachment.


def test_fetch_command_has_no_response_limit(attachment_store, preparation):
    keys = [str(number) for number in range(100, 100 + att.MAX_NO_RESPONSE + 1)]
    preparation.results.update(dict.fromkeys(keys, "network_error"), **{"7": ["http_404", None]})
    assert att.run_cli(_key_corpus("7", *keys), ["fetch", "--id", "1"]) == 0
    assert preparation.calls == ["fetch 7", *(f"fetch {key}" for key in keys), "fetch 7"]
    assert att.read_meta(attachment_store.dir("7"), "7")["status"] == "ok"


def test_fetch_command_tries_a_404_once_more_at_the_end(attachment_store, preparation, capsys):
    preparation.results.update({"6": ["http_404", None], "7": ["http_404", "http_503"]})
    assert att.run_cli(_key_corpus("6", "7", "8"), ["fetch", "--id", "1"]) == 0
    assert preparation.calls == ["fetch 6", "fetch 7", "fetch 8", "fetch 6", "fetch 7"]
    assert capsys.readouterr().out.endswith("fetched=2 failed=1 skipped=0\n")
    meta = att.read_meta(attachment_store.dir("7"), "7")
    assert meta["reason"] == "http_404" and "first_failed_at" not in meta


def test_fetch_command_records_a_transient_failure_and_clears_the_pending_state(attachment_store, preparation, capsys):
    preparation.results["7"] = "http_503"
    with pytest.raises(att.AttachmentCacheError):
        att.prepare_attachments(_key_corpus("7"), ["1"], att.PreparationOptions())
    assert att.run_cli(_key_corpus("7"), ["fetch", "--id", "1"]) == 0
    assert capsys.readouterr().out.endswith("fetched=0 failed=1 skipped=0\n")
    assert att.read_meta(attachment_store.dir("7"), "7")["reason"] == "http_503"
    assert not (attachment_store.dir("7") / "fetch_pending.json").exists()


@pytest.mark.parametrize("failure", ["fetch", "convert"])
def test_automatic_preparation_explicit_retry(failure, monkeypatch, attachment_store):
    if failure == "fetch":
        attachment_store.fetch_failed("7")
    else:
        attachment_store.convert_failed("7")
    corpus = att.Corpus("test", lambda: [], lambda _: [{"파일링크": att.download_url("7")}])
    monkeypatch.setattr(att.Fetcher, "download", lambda self, url: att.FetchResult("ok", 1, b"%PDF test", "pdf"))
    monkeypatch.setattr(att, "kordoc_version", lambda executable: "test")
    monkeypatch.setattr(att, "_run_kordoc", lambda *args: ("ok", "성공\n"))
    att.prepare_attachments(corpus, ["1"], att.PreparationOptions(retry_failed=True))
    assert (attachment_store.dir("7") / "converted.md").read_text() == "성공\n"


@pytest.mark.parametrize("mode", ["off", "render", "prepare", "dry"])
def test_preparation_cli_contract(mode, tmp_path, monkeypatch):
    import argparse

    root = tmp_path / "new-cache"
    monkeypatch.setenv("LEGALIZE_ATTACHMENT_CACHE_DIR", str(root))
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    att.add_preparation_arguments(parser)
    argv = {"off": [], "render": ["--attachments"], "prepare": ["--prepare-attachments"],
            "dry": ["--prepare-attachments", "--dry-run"]}[mode]
    if mode == "render":
        root.mkdir()
    options = att.apply_preparation_arguments(parser.parse_args(argv))
    assert (options is not None) == (mode in {"prepare", "dry"})
    assert root.exists() == (mode in {"render", "prepare"})
    assert (att.rendering_root() is not None) == (mode in {"render", "prepare"})
    with pytest.raises(SystemExit):
        att.apply_preparation_arguments(parser.parse_args(["--retry-failed-attachments"]))


LINK_VECTORS = [
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=157579739", "157579739"),
    ("http://www.law.go.kr/flDownload.do?gubun=ELIS&flSeq=166940347&flNm=%5B%EB%B3%84%ED%91%9C%5D", "166940347"),
    ("https://law.go.kr/LSW/flDownload.do?flNm=x&flSeq=0012", "0012"),
    ("HTTPS://WWW.LAW.GO.KR/LSW/flDownload.do?flSeq=7", "7"),
    ("https://evil.example/LSW/flDownload.do?flSeq=1", None),
    ("https://www.law.go.kr.evil.example/flDownload.do?flSeq=1", None),
    ("https://user@www.law.go.kr/flDownload.do?flSeq=1", None),
    ("https://www.law.go.kr:8443/flDownload.do?flSeq=1", None),
    ("https://a:1.law.go.kr/flDownload.do?flSeq=1", None),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=12a", None),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=1&flSeq=2", None),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=&flSeq=5", None),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=%31", None),
    ("https://www.law.go.kr/LSW/flDownload.do#flSeq=1", None),
    ("https://www.law.go.kr/LSW/fldownload.do?flSeq=1", None),
    ("https://www.law.go.kr/LSW/other.do?flSeq=1", None),
    ("/LSW/flDownload.do?flSeq=1", None),
    ("", None),
]


@pytest.mark.parametrize("url,expected", LINK_VECTORS)
def test_link_key_vectors(url, expected):
    assert att.link_key(url) == expected


@pytest.mark.parametrize("url,expected", [
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=9#frag?flSeq=1", "9"),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=" + "1" * 20, "1" * 20),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=" + "1" * 21, None),
    ("https://www.law.go.kr/LSW/flDownload.do?flSeq=١", None),  # Arabic-Indic digit
    ("https://www.Kaw.go.kr/flDownload.do?flSeq=1", None),  # Kelvin sign lowercases to k outside ASCII
    ("https://www.law.go.kr?flSeq=1", None),
    ("ftp://www.law.go.kr/flDownload.do?flSeq=1", None),
    ("https://www.law.go.kr/flDownload.do?flseq=1", None),
    ("https://www.law.go.kr/flDownload.do?flSeq", None),
    ("https://www.law.go.kr/flDownload.do?a=1&flSeq=3=4", None),
])
def test_link_key_edges(url, expected):
    assert att.link_key(url) == expected


def test_candidate_link_prefers_file_link_then_pdf():
    assert att.attachment_key({"파일링크": att.download_url("1"), "PDF링크": att.download_url("2")}) == "1"
    assert att.attachment_key({"파일링크": "", "PDF링크": att.download_url("2")}) == "2"
    assert att.attachment_key({"PDF링크": att.download_url("2")}) == "2"
    assert att.attachment_key({}) is None
    assert att.download_url("0012") == "https://www.law.go.kr/LSW/flDownload.do?flSeq=0012"


# ---------------------------------------------------------------------------
# 2. Cache layout, locking and records
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key,shard", [("157579739", "739"), ("12", "012"), ("7", "007"), ("0012", "012"), ("100", "100")])
def test_key_dir_shard(tmp_path, key, shard):
    assert att.key_dir(tmp_path, key) == tmp_path / shard / key


def test_default_cache_root_uses_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("LEGALIZE_ATTACHMENT_CACHE_DIR", raising=False)
    assert att.default_cache_root() == att.CACHE_ROOT / "attachments"
    monkeypatch.setenv("LEGALIZE_ATTACHMENT_CACHE_DIR", str(tmp_path / "x"))
    assert att.default_cache_root() == tmp_path / "x"


def test_dump_record_format():
    text = att.dump_record({"b": 1, "a": "별표"}).decode("utf-8")
    assert text == '{\n  "a": "별표",\n  "b": 1\n}\n'


def test_lock_removes_leftover_temporary_files(tmp_path):
    directory = att.key_dir(tmp_path, "123")
    directory.mkdir(parents=True)
    (directory / ".kordoc.tmp-stale").mkdir()
    (directory / ".kordoc.tmp-stale" / "output.md").write_text("partial")
    (directory / ".meta.json.tmp-abc").write_text("x")
    (directory / ".converted.md.tmp-1.md").write_text("x")
    (directory / "meta.json").write_text("{}")
    with att.locked_key(tmp_path, "123") as locked:
        assert locked == directory
        assert sorted(p.name for p in directory.iterdir()) == [".lock", "meta.json"]


def _meta_ok(key="123", **overrides):
    record = {"schema": 1, "key": key, "url": att.download_url(key), "status": "ok", "sha256": "a" * 64,
              "size": 3, "format": "pdf", "fetched_at": "t", "attempts": 1}
    record.update(overrides)
    return record


def _meta_failed(key="123", **overrides):
    record = {"schema": 1, "key": key, "url": att.download_url(key), "status": "failed", "reason": "html_error",
              "http_status": None, "fetched_at": "t", "attempts": 0}
    record.update(overrides)
    return record


def _convert_ok(**overrides):
    record = {"schema": 1, "status": "ok", "source_sha256": "a" * 64, "sha256": "b" * 64, "size": 1,
              "converter": "kordoc 1"}
    record.update(overrides)
    return record


def _convert_failed(**overrides):
    record = {"schema": 1, "status": "failed", "source_sha256": "a" * 64, "converter": "kordoc 1",
              "reason": "timeout"}
    record.update(overrides)
    return record


def _without(record, name):
    return {k: v for k, v in record.items() if k != name}


def test_valid_records_are_read(tmp_path):
    (tmp_path / "meta.json").write_bytes(att.dump_record({**_meta_ok(), "extra": [1, {"x": 1}]}))
    assert att.read_meta(tmp_path, "123")["status"] == "ok"
    (tmp_path / "meta.json").write_bytes(att.dump_record(_meta_failed()))
    assert att.read_meta(tmp_path, "123")["http_status"] is None
    (tmp_path / "meta.json").write_bytes(att.dump_record(_meta_failed(http_status=404, attempts=3)))
    assert att.read_meta(tmp_path, "123")["http_status"] == 404
    (tmp_path / "convert.json").write_bytes(att.dump_record(_convert_ok()))
    assert att.read_convert(tmp_path)["status"] == "ok"
    (tmp_path / "convert.json").write_bytes(att.dump_record(_convert_failed()))
    assert att.read_convert(tmp_path)["reason"] == "timeout"
    assert att.read_meta(tmp_path / "missing", "123") is None
    assert att.read_convert(tmp_path / "missing") is None


@pytest.mark.parametrize("record,filename,field", [
    (_meta_failed(http_status=2 ** 64 - 1), "meta.json", "http_status"),
    (_meta_ok(attempts=2 ** 64 - 1), "meta.json", "attempts"),
    (_meta_ok(size=2 ** 64 - 1), "meta.json", "size"),
    (_convert_ok(size=2 ** 64 - 1), "convert.json", "size"),
])
def test_known_integer_fields_accept_u64_max(tmp_path, record, filename, field):
    (tmp_path / filename).write_bytes(att.dump_record(record))
    parsed = att.read_meta(tmp_path, "123") if filename == "meta.json" else att.read_convert(tmp_path)
    assert type(parsed[field]) is int
    assert parsed[field] == 18446744073709551615


def _with_extra(raw_value: bytes) -> bytes:
    return att.dump_record(_meta_ok())[:-2] + b',\n  "extra": ' + raw_value + b"\n}\n"


META_CORRUPTIONS = [
    ("not json", b"{"),
    ("array", b"[]\n"),
    ("bom", b"\xef\xbb\xbf" + att.dump_record(_meta_ok())),
    ("nan", att.dump_record(_meta_ok()).replace(b'"size": 3', b'"size": NaN')),
    ("duplicate known key", b'{"schema": 1, "schema": 1}'),
    ("duplicate unknown key", att.dump_record(_meta_ok())[:-2] + b',\n  "x": 1,\n  "x": 2\n}\n'),
    ("unknown status", att.dump_record(_meta_ok(status="done"))),
    ("missing status", att.dump_record(_without(_meta_ok(), "status"))),
    ("schema 2", att.dump_record(_meta_ok(schema=2))),
    ("schema bool", att.dump_record(_meta_ok(schema=True))),
    ("schema str", att.dump_record(_meta_ok(schema="1"))),
    ("key mismatch", att.dump_record(_meta_ok(key="124"))),
    ("key int", att.dump_record(_meta_ok(key=123))),
    ("url missing", att.dump_record(_without(_meta_ok(), "url"))),
    ("sha upper", att.dump_record(_meta_ok(sha256="A" * 64))),
    ("sha short", att.dump_record(_meta_ok(sha256="a" * 63))),
    ("size zero", att.dump_record(_meta_ok(size=0))),
    ("size bool", att.dump_record(_meta_ok(size=True))),
    ("size float", att.dump_record(_meta_ok(size=3.0))),
    ("format unknown value", att.dump_record(_meta_ok(format="hwp"))),
    ("fetched_at missing", att.dump_record(_without(_meta_ok(), "fetched_at"))),
    ("ok attempts zero", att.dump_record(_meta_ok(attempts=0))),
    ("failed reason empty", att.dump_record(_meta_failed(reason=""))),
    ("failed reason missing", att.dump_record(_without(_meta_failed(), "reason"))),
    ("failed http_status str", att.dump_record(_meta_failed(http_status="404"))),
    ("failed http_status bool", att.dump_record(_meta_failed(http_status=False))),
    ("failed http_status missing", att.dump_record(_without(_meta_failed(), "http_status"))),
    ("failed attempts negative", att.dump_record(_meta_failed(attempts=-1))),
    ("huge integer in extra field", _with_extra(b"9" * 5000)),
    ("NaN in extra field", _with_extra(b"NaN")),
    ("Infinity in extra field", _with_extra(b"Infinity")),
    ("-Infinity in extra field", _with_extra(b"-Infinity")),
    ("deep nesting in extra field", _with_extra(b"[" * 200000 + b"]" * 200000)),
    ("invalid UTF-8", att.dump_record(_meta_ok())[:-2] + b',\n  "x": "\xff"\n}\n'),
    ("failed reason unknown", att.dump_record(_meta_failed(reason="bogus"))),
    ("failed reason convert code", att.dump_record(_meta_failed(reason="timeout"))),
    ("failed reason http two digits", att.dump_record(_meta_failed(reason="http_40"))),
    ("failed reason http four digits", att.dump_record(_meta_failed(reason="http_4040"))),
    ("failed reason http upper", att.dump_record(_meta_failed(reason="HTTP_404"))),
    ("failed reason http fullwidth digits", att.dump_record(_meta_failed(reason="http_\uff14\uff10\uff14"))),
    ("failed reason http trailing newline", att.dump_record(_meta_failed(reason="http_404\n"))),
    ("size above u64", att.dump_record(_meta_ok(size=2 ** 64))),
    ("attempts below i64", att.dump_record(_meta_ok(attempts=-(2 ** 63) - 1))),
    ("attempts minus zero", att.dump_record(_meta_ok()).replace(b'"attempts": 1', b'"attempts": -0')),
    ("failed attempts minus zero", att.dump_record(_meta_failed()).replace(b'"attempts": 0', b'"attempts": -0')),
    ("failed http_status minus zero",
     att.dump_record(_meta_failed()).replace(b'"http_status": null', b'"http_status": -0')),
    ("failed http_status above u64", att.dump_record(_meta_failed(http_status=2 ** 64))),
    ("128 nested arrays", _with_extra(b"[" * 127 + b"]" * 127)),
    ("128 nested objects", _with_extra(b'{"a": ' * 127 + b"1" + b"}" * 127)),
    ("400-digit integer in extra field", _with_extra(b"9" * 400)),
    ("infinite float in extra field", _with_extra(b"1e400")),
    ("negative infinite float in extra field", _with_extra(b"-1e400")),
    ("lone surrogate in extra value", _with_extra(b'"\\ud800"')),
    ("lone low surrogate in nested value", _with_extra(b'["ok", {"x": "a\\udc00"}]')),
    ("lone surrogate in key", att.dump_record(_meta_ok())[:-2] + b',\n  "\\ud83d": 1\n}\n'),
    ("lone surrogate in url", att.dump_record(_meta_ok()).replace(b'"url": "', b'"url": "\\ud800', 1)),
]


@pytest.mark.parametrize("label,content", META_CORRUPTIONS, ids=[c[0] for c in META_CORRUPTIONS])
def test_meta_corruption_is_a_build_error(tmp_path, label, content):
    (tmp_path / "meta.json").write_bytes(content)
    with pytest.raises(att.AttachmentCacheError):
        att.read_meta(tmp_path, "123")


CONVERT_CORRUPTIONS = [
    ("duplicate key", b'{"status": "ok", "status": "ok"}'),
    ("unknown status", att.dump_record(_convert_ok(status="partial"))),
    ("schema bool", att.dump_record(_convert_ok(schema=True))),
    ("source sha bad", att.dump_record(_convert_ok(source_sha256="x"))),
    ("sha missing", att.dump_record(_without(_convert_ok(), "sha256"))),
    ("size zero", att.dump_record(_convert_ok(size=0))),
    ("converter missing", att.dump_record(_without(_convert_ok(), "converter"))),
    ("converter int", att.dump_record(_convert_ok(converter=1))),
    ("failed reason empty", att.dump_record(_convert_failed(reason=""))),
    ("failed source sha missing", att.dump_record(_without(_convert_failed(), "source_sha256"))),
    ("failed reason unknown", att.dump_record(_convert_failed(reason="bogus"))),
    ("failed reason fetch code", att.dump_record(_convert_failed(reason="network_error"))),
]


@pytest.mark.parametrize("label,content", CONVERT_CORRUPTIONS, ids=[c[0] for c in CONVERT_CORRUPTIONS])
def test_convert_corruption_is_a_build_error(tmp_path, label, content):
    (tmp_path / "convert.json").write_bytes(content)
    with pytest.raises(att.AttachmentCacheError):
        att.read_convert(tmp_path)


@pytest.mark.parametrize("reason", sorted(att.FETCH_REASONS) + ["http_404", "http_200", "http_999"])
def test_fetch_failure_reasons_are_accepted(tmp_path, reason):
    (tmp_path / "meta.json").write_bytes(att.dump_record(_meta_failed(reason=reason)))
    assert att.read_meta(tmp_path, "123")["reason"] == reason


@pytest.mark.parametrize("reason", sorted(att.CONVERT_REASONS))
def test_convert_failure_reasons_are_accepted(tmp_path, reason):
    (tmp_path / "convert.json").write_bytes(att.dump_record(_convert_failed(reason=reason)))
    assert att.read_convert(tmp_path)["reason"] == reason


def test_unreadable_key_path_is_a_build_error(attachment_store):
    shard = attachment_store.root / "123"
    shard.mkdir(parents=True)
    (shard / "123").write_text("not a directory")
    with att.configured(attachment_store.root), pytest.raises(att.AttachmentCacheError, match="cannot read"):
        att.annotate_attachments([_item("123")])


def test_unreadable_record_is_a_build_error(attachment_store):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read files without permission bits")
    path = attachment_store.record("124", "meta.json", _meta_ok("124"))
    path.chmod(0)
    try:
        with att.configured(attachment_store.root), pytest.raises(att.AttachmentCacheError, match="cannot read"):
            att.annotate_attachments([_item("124")])
    finally:
        path.chmod(0o644)


def test_converted_markdown_directory_is_a_build_error(attachment_store):
    attachment_store.converted("125", "x\n")
    path = attachment_store.dir("125") / "converted.md"
    path.unlink()
    path.mkdir()
    with att.configured(attachment_store.root), pytest.raises(att.AttachmentCacheError, match="cannot read"):
        att.annotate_attachments([_item("125")])


@pytest.mark.parametrize("raw_value", [
    str(2 ** 64 - 1).encode(), str(-(2 ** 63)).encode(), b"1e308", b"-0.5", b"1e-400",
    b'"\\ud83d\\ude00"', b'{"nested": [1, 2.5, "\xea\xb0\x80"]}',
    # serde_json reads these integers as f64. Only known integer fields reject them.
    str(2 ** 64).encode(), str(-(2 ** 63) - 1).encode(), b"[" + str(2 ** 70).encode() + b"]",
    b'{"x": ' + str(2 ** 64).encode() + b"}", b"-0", b"[-0]",
    # 127 nested containers with the top-level object. serde_json accepts this depth.
    b"[" * 126 + b"]" * 126, b'{"a": ' * 126 + b"1" + b"}" * 126,
])
def test_boundary_values_in_extra_field_are_accepted(tmp_path, raw_value):
    (tmp_path / "meta.json").write_bytes(_with_extra(raw_value))
    assert att.read_meta(tmp_path, "123")["status"] == "ok"


def test_integer_outside_serde_range_is_read_as_float(tmp_path):
    (tmp_path / "meta.json").write_bytes(_with_extra(b"[" + str(2 ** 64).encode() + b", -0]"))
    extra = att.read_meta(tmp_path, "123")["extra"]
    assert extra == [float(2 ** 64), 0.0] and all(type(value) is float for value in extra)


def test_cache_error_is_not_a_value_error():
    # laws.import_laws handles ValueError as an empty body and quarantines the revision.
    assert not issubclass(att.AttachmentCacheError, ValueError)


# ---------------------------------------------------------------------------
# 3. Fetch
# ---------------------------------------------------------------------------


class FakeRaw:
    def __init__(self, body: bytes, error: Exception | None = None):
        self.body = body
        self.error = error
        self.calls = []

    def read(self, size, decode_content=True):
        self.calls.append(decode_content)
        if self.error is not None:
            raise self.error
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, error=None):
        self.status_code = status
        self.headers = CaseInsensitiveDict(headers or {})
        self.raw = FakeRaw(body, error)
        self.closed = False

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, *items):
        self.items = list(items)
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


PDF = b"%PDF-1.7\n..."


def _fetcher(*items, delay=0.0):
    sleeps = []
    session = FakeSession(*items)
    return att.Fetcher(session, delay=delay, sleep=sleeps.append, clock=lambda: 0.0), session, sleeps


def test_fetch_success_writes_file_then_meta(tmp_path, monkeypatch):
    order = []
    original = att._replace_file
    monkeypatch.setattr(att, "_replace_file", lambda path, content: order.append(path.name) or original(path, content))
    response = FakeResponse(200, PDF, {"Content-Length": str(len(PDF))})
    fetcher, session, _ = _fetcher(response)
    assert att.fetch_key(fetcher, tmp_path, "157579739") == "fetched"
    assert response.raw.calls and all(decode is False for decode in response.raw.calls)
    assert response.closed
    directory = att.key_dir(tmp_path, "157579739")
    assert order == ["file.bin", "meta.json"]
    assert (directory / "file.bin").read_bytes() == PDF
    meta = att.read_meta(directory, "157579739")
    assert meta["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert (meta["size"], meta["format"], meta["attempts"], meta["url"]) == (
        len(PDF), "pdf", 1, "https://www.law.go.kr/LSW/flDownload.do?flSeq=157579739")
    url, kwargs = session.requests[0]
    assert url == meta["url"]
    assert kwargs["stream"] is True and kwargs["allow_redirects"] is False
    assert kwargs["headers"] == {"User-Agent": "legalize-pipeline", "Accept-Encoding": "identity"}
    assert fetcher.session.items == []


@responses_lib.activate
def test_fetch_through_requests_reads_raw_bytes(tmp_path):
    gz = b"\x1f\x8b\x08\x00raw"
    responses_lib.add(responses_lib.GET, att.download_url("5"), status=302,
                      headers={"Location": "/LSW/flDownload.do?flSeq=5&x=1"})
    responses_lib.add(responses_lib.GET, "https://www.law.go.kr/LSW/flDownload.do?flSeq=5&x=1",
                      body=gz, status=200, content_type="application/octet-stream")
    fetcher = att.Fetcher(att.make_session(), delay=0)
    assert att.fetch_key(fetcher, tmp_path, "5") == "fetched"
    assert (att.key_dir(tmp_path, "5") / "file.bin").read_bytes() == gz
    sent = responses_lib.calls[0].request.headers
    assert sent["User-Agent"] == "legalize-pipeline" and sent["Accept-Encoding"] == "identity"
    assert att.read_meta(att.key_dir(tmp_path, "5"), "5")["format"] == "unknown"


@pytest.mark.parametrize("body,expected", [
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest", "ole"),
    (b"HWP Document File V3.00", "hwp3"),
    (b"PK\x03\x04rest", "zip"),
    (b"%PDF-1.4", "pdf"),
    (b"\x89PNG\r\n\x1a\nrest", "png"),
    (b"\xff\xd8\xff\xe0", "jpeg"),
    (b"GIF89a", "gif"),
    (b"\x00\x01binary", "unknown"),
])
def test_detect_format(body, expected):
    assert att.detect_format(body) == expected


def _fetch_failure(tmp_path, *items, key="9"):
    fetcher, session, sleeps = _fetcher(*items)
    assert att.fetch_key(fetcher, tmp_path, key) == "failed"
    meta = att.read_meta(att.key_dir(tmp_path, key), key)
    assert not (att.key_dir(tmp_path, key) / "file.bin").exists()
    return meta, session


def _redirect(location):
    return FakeResponse(302, headers={"Location": location})


def test_fetch_too_many_redirects(tmp_path):
    meta, session = _fetch_failure(tmp_path, *[_redirect("/LSW/flDownload.do?flSeq=9") for _ in range(4)])
    assert (meta["reason"], meta["http_status"], meta["attempts"]) == ("too_many_redirects", None, 1)
    assert len(session.requests) == 4


def test_fetch_three_redirects_are_followed(tmp_path):
    fetcher, session, _ = _fetcher(*[_redirect("/LSW/flDownload.do?flSeq=9") for _ in range(3)], FakeResponse(200, PDF))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"


@pytest.mark.parametrize("location", [
    "https://evil.example/flDownload.do?flSeq=9",
    "//evil.example/x",
    "https://www.law.go.kr:8443/x",
    "https://u@www.law.go.kr/x",
    "ftp://www.law.go.kr/x",
])
def test_fetch_redirect_off_host(tmp_path, location):
    meta, _ = _fetch_failure(tmp_path, _redirect(location))
    assert meta["reason"] == "redirect_off_host"


@pytest.mark.parametrize("location", ["http://[::1", "https://[zz]/x"])
def test_fetch_unparsable_location_is_off_host(tmp_path, location):
    meta, session = _fetch_failure(tmp_path, _redirect(location))
    assert (meta["reason"], meta["attempts"]) == ("redirect_off_host", 1)
    assert len(session.requests) == 1


def test_fetch_redirect_to_subdomain_is_allowed(tmp_path):
    fetcher, session, _ = _fetcher(_redirect("https://elis.law.go.kr/f?x=1"), FakeResponse(200, PDF))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"
    assert session.requests[1][0] == "https://elis.law.go.kr/f?x=1"


def test_fetch_network_error_after_three_attempts(tmp_path):
    meta, session = _fetch_failure(tmp_path, *[requests.ConnectionError("down")] * 3)
    assert (meta["reason"], meta["attempts"], meta["http_status"]) == ("network_error", 3, None)


def _short_read_errors():
    import http.client

    import urllib3

    incomplete = urllib3.exceptions.IncompleteRead(10, 90)
    protocol = urllib3.exceptions.ProtocolError("Connection broken: IncompleteRead", incomplete)
    chunked = requests.exceptions.ChunkedEncodingError(protocol)
    caused = urllib3.exceptions.ProtocolError("Connection broken")
    caused.__cause__ = http.client.IncompleteRead(b"x", 5)
    return {"incomplete": incomplete, "protocol": protocol, "chunked": chunked, "cause": caused}


@pytest.mark.parametrize("name", ["incomplete", "protocol", "chunked", "cause"])
def test_fetch_short_body_after_retries_is_truncated(tmp_path, name):
    error = _short_read_errors()[name]
    meta, session = _fetch_failure(tmp_path, *[FakeResponse(200, error=error) for _ in range(3)])
    assert (meta["reason"], meta["attempts"], meta["http_status"]) == ("truncated", 3, 200)
    assert len(session.requests) == 3


def test_fetch_last_attempt_decides_short_body_reason(tmp_path):
    import urllib3

    short = _short_read_errors()["protocol"]
    reset = urllib3.exceptions.ProtocolError("Connection aborted", ConnectionResetError(104, "reset"))
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, error=short), FakeResponse(200, error=short),
                             FakeResponse(200, error=reset), key="8")
    assert meta["reason"] == "network_error"
    meta, _ = _fetch_failure(tmp_path, requests.ConnectionError("down"), requests.ConnectionError("down"),
                             FakeResponse(200, error=short), key="7")
    assert meta["reason"] == "truncated"


def test_fetch_short_body_from_real_server_is_truncated():
    """A real socket short body goes through requests and urllib3 Content-Length enforcement."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = []

    class ShortBody(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"%PDF-short")
            self.close_connection = True

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), ShortBody)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        session = att.make_session()
        session.trust_env = False
        result = att.Fetcher(session, delay=0).download(f"http://127.0.0.1:{server.server_port}/LSW/flDownload.do?flSeq=1")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert (result.status, result.reason, result.attempts, result.http_status) == ("failed", "truncated", 3, 200)
    assert len(hits) == 3


def test_fetch_body_read_error_is_retried(tmp_path):
    import urllib3

    broken = FakeResponse(200, error=urllib3.exceptions.ProtocolError("reset"))
    fetcher, session, _ = _fetcher(broken, FakeResponse(200, PDF))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"
    assert att.read_meta(att.key_dir(tmp_path, "9"), "9")["attempts"] == 2


def test_fetch_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr(att, "MAX_DOWNLOAD_BYTES", 4)
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, b"%PDF-1"))
    assert meta["reason"] == "too_large"


@pytest.mark.parametrize("encoding,reason", [("gzip", "unexpected_encoding"), ("identity", None), ("IDENTITY", None)])
def test_fetch_content_encoding(tmp_path, encoding, reason):
    fetcher, _, _ = _fetcher(FakeResponse(200, PDF, {"Content-Encoding": encoding}))
    outcome = att.fetch_key(fetcher, tmp_path, "9")
    meta = att.read_meta(att.key_dir(tmp_path, "9"), "9")
    assert outcome == ("failed" if reason else "fetched")
    assert meta.get("reason") == reason


@pytest.mark.parametrize("status,attempts", [(403, 1), (429, 3), (500, 3), (503, 3)])
def test_fetch_http_status(tmp_path, status, attempts):
    meta, session = _fetch_failure(tmp_path, *[FakeResponse(status) for _ in range(attempts)])
    assert (meta["reason"], meta["http_status"], meta["attempts"]) == (f"http_{status}", status, attempts)
    assert len(session.requests) == attempts


def test_fetch_404_is_recorded_after_the_second_call(tmp_path):
    fetcher, session, _ = _fetcher(FakeResponse(404), FakeResponse(404))
    directory = att.key_dir(tmp_path, "9")
    assert att.fetch_key(fetcher, tmp_path, "9") == "not_found" and att.read_meta(directory, "9") is None
    assert len(session.requests) == 1  # No immediate retry.
    assert att.fetch_key(fetcher, tmp_path, "9") == "failed"
    meta = att.read_meta(directory, "9")
    assert (meta["reason"], meta["http_status"], meta["attempts"]) == ("http_404", 404, 1)


def test_fetch_retries_then_succeeds(tmp_path):
    fetcher, _, _ = _fetcher(FakeResponse(503), FakeResponse(429), FakeResponse(200, PDF))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"
    assert att.read_meta(att.key_dir(tmp_path, "9"), "9")["attempts"] == 3


def test_fetch_redirect_without_location_is_final_status(tmp_path):
    meta, _ = _fetch_failure(tmp_path, FakeResponse(302))
    assert meta["reason"] == "http_302"


def test_fetch_empty_body(tmp_path):
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, b"", _named(".txt", TEXT_TYPE)))
    assert (meta["reason"], meta["http_status"]) == ("empty_body", 200)


def test_fetch_truncated(tmp_path):
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, PDF, {"Content-Length": str(len(PDF) + 1)}))
    assert meta["reason"] == "truncated"


@pytest.mark.parametrize("body", [b"<html>error</html>", b"\xef\xbb\xbf \r\n\t<!DOCTYPE html>"])
def test_fetch_html_error(tmp_path, body):
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, body, {"Content-Type": "application/octet-stream"}))
    assert meta["reason"] == "html_error"


@pytest.mark.parametrize("content_type", ["text/plain; charset=utf-8", "TEXT/HTML", "application/json"])
def test_fetch_text_error(tmp_path, content_type):
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, b"error message", {"Content-Type": content_type}))
    assert meta["reason"] == "text_error"


# The source sends this page with HTTP 200 and the name of the original (#187). "hsitory" is its spelling.
SOURCE_ERROR = (b'\r\n\r\n\r\n\r\n\t<script language="javascript">\r\n\t\talert("'
                + "잘못된 경로 접근입니다.".encode() + b'");\r\n\t\thsitory.back(-1);\r\n\t\t//window.close();\r\n\t</script>\r\n')


def _named(name, content_type):
    return {"Content-Disposition": f'attachment; filename="%EB%B3%84%ED%91%9C%201{name}"', "Content-Type": content_type}


TEXT_TYPE, HTML_TYPE = "txt/plain;;charset=UTF-8", "text/html;;charset=UTF-8"


@pytest.mark.parametrize("name,content_type,body", [
    (".htm", HTML_TYPE, b"<html>\r\n<head><title>&lt;\xba\xb0\xc7\xa5</title></head><body>1</body></html>\r\n"),
    (".html", HTML_TYPE, b"\r\n<!--StartFragment--><p>1</p>\r\n"),
    (".HTML", HTML_TYPE, b"<script>var a;</script><p>1</p><script>var b;</script>"),
    (".html", HTML_TYPE, b"<html><script>var a;</script><body><img src=1></body></html>"),
    (".htm", HTML_TYPE, b"<html></html>"),
    (".htm", HTML_TYPE, "별표 1".encode("cp949")),
    (".txt", TEXT_TYPE, "<별지 제1호 서식><삭제 2008.03.17>".encode("cp949")),
    (".txt", "text/plain", "[별지 제1호서식]".encode()),
    (".bak", HTML_TYPE, "<html><body>문화산업과</body></html>".encode("cp949")),
    (".tif", HTML_TYPE, b"II*\x00\x08\x00\x00\x00"),
    (".rtf", HTML_TYPE, b"{\\rtf1\\ansi\\ansicpg949 1}"),
    (".mht", HTML_TYPE, b"From: <1>\r\nMIME-Version: 1.0\r\n"),
    (".wmf", "application/json", b"\xd7\xcd\xc6\x9a\x00\x00"),
    (".27", HTML_TYPE, b"1"),
    ("", HTML_TYPE, "[별표] 웹 보안 정책 위반".encode("cp949")),
])
def test_text_original_is_kept(tmp_path, name, content_type, body):
    fetcher, _, _ = _fetcher(FakeResponse(200, body, _named(name, content_type)))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"
    directory = att.key_dir(tmp_path, "9")
    assert (directory / "file.bin").read_bytes() == body
    assert att.read_meta(directory, "9")["format"] == "unknown"


@pytest.mark.parametrize("body", [
    SOURCE_ERROR,
    b"\xef\xbb\xbf" + SOURCE_ERROR,
    b"\r\n\xef\xbb\xbf" + SOURCE_ERROR,
    b"\n<!-- 1 -->\n" + SOURCE_ERROR + b"\n<!-- 2 -->\n\n",
    b"<SCRIPT>alert('1')</SCRIPT>\n<script>history.go(-1)</script>\n<script></SCRIPT >",
    # The detail address of the source sends this shape.
    b'<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml"><head>\n<title>Error</title><!-- 1 -->'
    b'<meta charset="utf-8"><script type="text/javascript">\nalert("1");\n</script></head><body></body></html>',
])
@pytest.mark.parametrize("name,content_type", [(".txt", TEXT_TYPE), (".html", HTML_TYPE), (".hwp", "application/hwp")])
def test_script_page_is_not_an_original(tmp_path, name, content_type, body):
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, body, _named(name, content_type)))
    assert meta["reason"] == "html_error"


# The source keeps such pages of other servers as the originals, with the names of the originals (#234).
@pytest.mark.parametrize("notice,charset", [
    ("요청하신 페이지를 찾을 수 없습니다. 찾으시려는 페이지", "cp949"),
    ("요청하신 페이지를 찾을 수 없습니다.", "utf-8"),
    ("요청하신 페이지는 웹 보안 정책 위반에 따라 차단 조치 되었습니다.", "utf-8"),
    ("웹 보안 정책 위반", "cp949"),
])
@pytest.mark.parametrize("name", [".hwp", ".htm", ".html", ".txt", ".bak"])
def test_notice_page_is_not_an_original(tmp_path, name, notice, charset):
    body = b"\r\n\r\n<html><head><title>1</title></head><body>" + b"<p>1</p>" * 999 + b"<p>" + notice.encode(charset) + b"</p></body></html>"
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, body, _named(name, HTML_TYPE)))
    assert meta["reason"] == "html_error"


def test_script_page_check_is_linear():
    """A pattern that starts again at each open tag needs minutes for this body."""
    start = time.process_time()
    assert not att._is_script_page(b"<script>" * 500_000)
    assert time.process_time() - start < 5


@pytest.mark.parametrize("disposition,kept", [
    ('attachment; filename="a.html"', True),
    ("ATTACHMENT;filename=a.TXT", True),
    ('attachment; filename="a.HTM"', True),
    ('attachment; filename="' + "별표 갂뀅.html".encode("cp949").decode("latin-1") + '"', True),  # Raw CP949 bytes.
    ('attachment; filename="a;b.htm"; size=8', True),
    ("attachment; filename*=UTF-8''%EB%B3%84%ED%91%9C.html", True),
    (None, False),
    ("attachment", False),
    ('inline; filename="a.html"', False),
    ('attachment; name="a.html"', False),
    ('attachment; filename=""', False),
])
@pytest.mark.parametrize("body,reason", [(b"<html>maintenance</html>", "html_error"), (b"maintenance", "text_error")])
def test_text_is_kept_only_with_the_name_of_an_attachment(tmp_path, disposition, kept, body, reason):
    headers = {"Content-Type": "text/html"} | ({"Content-Disposition": disposition} if disposition else {})
    fetcher, _, _ = _fetcher(FakeResponse(200, body, headers))
    assert att.fetch_key(fetcher, tmp_path, "9") == ("fetched" if kept else "failed")
    assert kept or att.read_meta(att.key_dir(tmp_path, "9"), "9")["reason"] == reason


@pytest.mark.parametrize("name", ["a.hwp", "a.html.hwp", "html", 'a.hwp"; name="a.html', "a.tif", "a.rtf", "a.xls"])
def test_html_is_kept_only_with_the_name_of_a_text_attachment(tmp_path, name):
    headers = {"Content-Disposition": f'attachment; filename="{name}"', "Content-Type": HTML_TYPE}
    meta, _ = _fetch_failure(tmp_path, FakeResponse(200, b"<html>1</html>", headers))
    assert meta["reason"] == "html_error"


def test_fetch_unknown_binary_is_kept(tmp_path):
    fetcher, _, _ = _fetcher(FakeResponse(200, b"\x00\x01", {"Content-Type": "application/octet-stream"}))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"
    assert att.read_meta(att.key_dir(tmp_path, "9"), "9")["format"] == "unknown"


@pytest.mark.parametrize("headers", [_named(".txt", "text/html"), {"Content-Type": "text/html"}])
def test_known_format_html_like_text_type_is_kept(tmp_path, headers):
    fetcher, _, _ = _fetcher(FakeResponse(200, PDF, headers))
    assert att.fetch_key(fetcher, tmp_path, "9") == "fetched"
    assert att.read_meta(att.key_dir(tmp_path, "9"), "9")["format"] == "pdf"


def test_fetch_skip_and_refetch_rules(tmp_path, monkeypatch, attachment_store):
    root = attachment_store.root
    attachment_store.fetched("11", PDF)
    attachment_store.fetch_failed("12")
    fetcher, session, _ = _fetcher()
    assert att.fetch_key(fetcher, root, "11") == "skipped"
    assert att.fetch_key(fetcher, root, "12") == "skipped"
    assert session.requests == []

    attachment_store.write("11", "file.bin", b"%PDF-changed")
    fetcher, session, _ = _fetcher(FakeResponse(200, PDF))
    assert att.fetch_key(fetcher, root, "11") == "fetched"
    assert len(session.requests) == 1

    fetcher, session, _ = _fetcher(FakeResponse(200, PDF))
    assert att.fetch_key(fetcher, root, "12", retry_failed=True) == "fetched"


def test_refetch_failure_removes_files_before_meta(attachment_store, monkeypatch):
    attachment_store.converted("11", "본문\n", PDF)
    attachment_store.write("11", "file.bin", b"%PDF-changed")
    events = []
    original_remove, original_replace = att._remove, att._replace_file
    monkeypatch.setattr(att, "_remove", lambda path: events.append(("rm", path.name)) or original_remove(path))
    monkeypatch.setattr(att, "_replace_file", lambda path, data: events.append(("write", path.name)) or original_replace(path, data))
    fetcher, _, _ = _fetcher(FakeResponse(404), FakeResponse(404))
    assert att.fetch_key(fetcher, attachment_store.root, "11") == "not_found"
    assert events == [] and (attachment_store.dir("11") / "converted.md").exists()
    assert att.fetch_key(fetcher, attachment_store.root, "11") == "failed"
    assert events == [("rm", "file.bin"), ("rm", "convert.json"), ("rm", "converted.md"), ("write", "meta.json"),
                      ("rm", "fetch_pending.json")]
    assert sorted(p.name for p in attachment_store.dir("11").iterdir()) == [".lock", "meta.json"]


def test_fetch_delay_between_requests():
    now = [100.0]
    sleeps = []
    session = FakeSession(FakeResponse(200, PDF), FakeResponse(200, PDF))
    fetcher = att.Fetcher(session, delay=1.0, sleep=lambda s: sleeps.append(s) or now.__setitem__(0, now[0] + s),
                          clock=lambda: now[0])
    fetcher.download(att.download_url("1"))
    now[0] += 0.25
    fetcher.download(att.download_url("2"))
    assert sleeps == [0.75]


# ---------------------------------------------------------------------------
# 4. Convert
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("# 제목\n본문", "#### 제목\n본문\n"),
    ("﻿", "﻿\n"),
    ("A\r\nB\rC", "A\nB\nC\n"),
    ("A  \t\nB\t", "A\nB\n"),
    ("\n\n  \nA\n\n\n", "A\n"),
    ("###### 6\n### 3\n#\n#tag\n####### 7\n #space", "###### 6\n###### 3\n####\n#tag\n####### 7\n #space\n"),
    ("```\n# in\n```\n# out", "```\n# in\n```\n#### out\n"),
    ("~~~\n```\n# in\n~~~\n# out", "~~~\n```\n# in\n~~~\n#### out\n"),
    ("   ```py\n# in\n   ```\n# out", "   ```py\n# in\n   ```\n#### out\n"),
    ("    ```\n# not fenced", "    ```\n#### not fenced\n"),
    ("```\n# unclosed", "```\n# unclosed\n"),
    ("é", "é\n"),
    ("", ""),
    (" \n\t\n", ""),
])
def test_normalize_converted(raw, expected):
    assert att.normalize_converted(raw) == expected


FAKE_KORDOC = textwrap.dedent("""\
    #!{python}
    import json, os, sys, time
    args = sys.argv[1:]
    if args == ["--version"]:
        sys.stdout.write(os.environ.get("FAKE_KORDOC_VERSION", "4.25.56\\n"))
        sys.exit(int(os.environ.get("FAKE_KORDOC_VERSION_EXIT", "0")))
    if args == ["__convert-worker"] and os.environ.get("FAKE_KORDOC_WORKER"):
        # The Node IPC channel: one JSON message per line on NODE_CHANNEL_FD.
        import json
        channel = os.fdopen(int(os.environ["NODE_CHANNEL_FD"]), "r+b", buffering=0)
        log = open(os.environ["FAKE_KORDOC_LOG"], "a")
        log.write("worker-start\\n"); log.flush()
        for line in iter(channel.readline, b""):
            message = json.loads(line)
            opts = message["opts"]
            # The options commander builds for `kordoc --no-ocr --format json --image-refs -o <output>`.
            expected = {{"jobs": "1", "format": "json", "imageRefs": True, "headerFooter": True, "tables": True,
                        "images": True, "ocr": False}}
            assert {{k: v for k, v in opts.items() if k != "output"}} == expected, opts
            try:
                data = open(message["file"], "rb").read()
            except FileNotFoundError:
                channel.write(json.dumps({{"ok": False, "output": ["missing"]}}).encode() + b"\\n")
                continue
            log.write("worker " + message["file"] + "\\n"); log.flush()
            mode, _, rest = data.partition(b"\\n")
            mode = mode.decode().split(":", 1)[1]
            if mode in ("ok", "worker_partial"):
                open(opts["output"], "wb").write(json.dumps(dict(success=True, markdown=rest.decode())).encode())
            elif mode == "worker_no_output":
                channel.write(json.dumps({{"ok": True, "output": []}}).encode() + b"\\n")
                continue
            elif mode in ("sleep", "worker_sleep"):
                time.sleep(30)
            elif mode == "worker_exit":
                sys.exit(3)
            elif mode == "worker_garbage":
                channel.write(b"not json\\n")
                continue
            ok = mode == "ok"
            channel.write(json.dumps({{"ok": ok, "output": []}}).encode() + b"\\n")
        sys.exit(0)
    assert args[:5] == ["--no-ocr", "--format", "json", "--image-refs", "-o"], args
    output, source = args[5], args[6]
    with open(os.environ["FAKE_KORDOC_LOG"], "a") as log:
        log.write(" ".join(args) + "\\n")
    data = open(source, "rb").read()
    mode, _, rest = data.partition(b"\\n")
    mode = mode.decode().split(":", 1)[1]
    if mode in ("ok", "worker_partial", "worker_sleep", "worker_exit", "worker_garbage", "worker_no_output"):
        open(output, "wb").write(json.dumps(dict(success=True, markdown=rest.decode())).encode())
    elif mode == "unsupported_stdout":
        print('{{"code": "UNSUPPORTED_FORMAT"}}'); sys.exit(1)
    elif mode == "unsupported_stderr":
        sys.stderr.write("UNSUPPORTED_FORMAT\\n"); sys.exit(2)
    elif mode == "crash":
        sys.stderr.write("boom\\n"); sys.exit(1)
    elif mode == "no_output":
        sys.exit(0)
    elif mode == "sleep":
        time.sleep(30)
    elif mode == "bad_utf8":
        open(output, "wb").write(b"\\xff\\xfe")
""")


@pytest.fixture
def kordoc(tmp_path, monkeypatch):
    script = tmp_path / "bin" / "kordoc"
    script.parent.mkdir()
    script.write_text(FAKE_KORDOC.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "kordoc.log"
    monkeypatch.setenv("FAKE_KORDOC_LOG", str(log))
    return FakeKordoc(script, log)


class FakeKordoc:
    def __init__(self, path: Path, log: Path):
        self.path, self.log, self.parent = path, log, path.parent

    def __str__(self):
        return str(self.path)


def _convert(store, key, content, kordoc, **kwargs):
    store.fetched(key, b"MODE:" + content)
    return att.convert_key(store.root, key, kordoc=str(kordoc), converter="kordoc 4.25.56", **kwargs)


def test_kordoc_version(kordoc, monkeypatch):
    assert att.kordoc_version(str(kordoc)) == "4.25.56"
    monkeypatch.setenv("FAKE_KORDOC_VERSION", "")
    assert att.kordoc_version(str(kordoc)) is None
    monkeypatch.setenv("FAKE_KORDOC_VERSION", "1.0")
    monkeypatch.setenv("FAKE_KORDOC_VERSION_EXIT", "1")
    assert att.kordoc_version(str(kordoc)) is None
    assert att.kordoc_version(str(kordoc.parent / "missing")) is None


def test_resolve_kordoc(monkeypatch):
    monkeypatch.delenv("KORDOC_BIN", raising=False)
    assert att.resolve_kordoc(None) == "kordoc"
    monkeypatch.setenv("KORDOC_BIN", "/opt/kordoc")
    assert att.resolve_kordoc(None) == "/opt/kordoc"
    assert att.resolve_kordoc("/x/kordoc") == "/x/kordoc"


def test_convert_success_normalizes_and_records(attachment_store, kordoc, monkeypatch):
    order = []
    original = att._replace_file
    monkeypatch.setattr(att, "_replace_file", lambda path, data: order.append(path.name) or original(path, data))
    assert _convert(attachment_store, "21", "ok\n\n# 별표 1  \r\n내용".encode(), kordoc) == "converted"
    directory = attachment_store.dir("21")
    assert order == ["converted.md", "convert.json"]
    assert (directory / "converted.md").read_text(encoding="utf-8") == "#### 별표 1\n내용\n"
    record = att.read_convert(directory)
    meta = att.read_meta(directory, "21")
    assert record["source_sha256"] == meta["sha256"] and record["converter"] == "kordoc 4.25.56"
    assert record["sha256"] == hashlib.sha256((directory / "converted.md").read_bytes()).hexdigest()
    call = kordoc.log.read_text().split()
    assert call[:5] == ["--no-ocr", "--format", "json", "--image-refs", "-o"]
    assert Path(call[5]).parent.parent == directory and not Path(call[5]).parent.exists()
    assert call[6] == str(directory / "file.bin")
    assert sorted(p.name for p in directory.iterdir()) == [".lock", "convert.json", "converted.md", "file.bin", "meta.json"]


@pytest.mark.parametrize("mode,reason", [
    (b"unsupported_stdout", "unsupported_format"),
    (b"unsupported_stderr", "unsupported_format"),
    (b"crash", "converter_error"),
    (b"no_output", "converter_error"),
    (b"bad_utf8", "converter_error"),
    (b"ok\n \n\t\n", "empty_output"),
])
def test_convert_failure_codes(attachment_store, kordoc, mode, reason):
    assert _convert(attachment_store, "22", mode, kordoc) == "failed"
    directory = attachment_store.dir("22")
    record = att.read_convert(directory)
    assert (record["status"], record["reason"]) == ("failed", reason)
    assert not (directory / "converted.md").exists()
    assert not list(directory.glob(".*.tmp-*"))


def test_convert_timeout(attachment_store, kordoc):
    assert _convert(attachment_store, "23", b"sleep", kordoc, timeout=0.5) == "failed"
    assert att.read_convert(attachment_store.dir("23"))["reason"] == "timeout"


def test_convert_output_too_large(attachment_store, kordoc, monkeypatch):
    monkeypatch.setattr(att, "MAX_CONVERTED_BYTES", 5)
    assert _convert(attachment_store, "24", "ok\n가나".encode(), kordoc) == "failed"
    assert att.read_convert(attachment_store.dir("24"))["reason"] == "output_too_large"


def test_convert_failure_removes_previous_markdown(attachment_store, kordoc):
    attachment_store.converted("25", "이전\n", b"MODE:crash\n")
    record = att.read_convert(attachment_store.dir("25"))
    attachment_store.record("25", "convert.json", {**record, "source_sha256": "0" * 64})
    assert att.convert_key(attachment_store.root, "25", kordoc=str(kordoc), converter="kordoc x") == "failed"
    assert not (attachment_store.dir("25") / "converted.md").exists()


def test_convert_target_selection(attachment_store, kordoc):
    root = attachment_store.root
    call = dict(kordoc=str(kordoc), converter="kordoc 4.25.56")
    assert att.convert_key(root, "30", **call) == "not_fetched"
    assert not attachment_store.dir("30").exists()
    attachment_store.fetch_failed("31")
    assert att.convert_key(root, "31", **call) == "not_fetched"

    attachment_store.converted("32", "x\n", b"MODE:ok\ny")
    assert att.convert_key(root, "32", **call) == "skipped"

    attachment_store.convert_failed("33", content=b"MODE:ok\nz")
    assert att.convert_key(root, "33", **call) == "skipped"
    assert att.convert_key(root, "33", retry_failed=True, **call) == "converted"

    attachment_store.converted("34", "old\n", b"MODE:ok\nnew")
    record = att.read_convert(attachment_store.dir("34"))
    attachment_store.record("34", "convert.json", {**record, "source_sha256": "0" * 64})
    assert att.convert_key(root, "34", **call) == "converted"
    assert (attachment_store.dir("34") / "converted.md").read_text() == "new\n"

    attachment_store.fetched("35", b"MODE:ok\nq")
    attachment_store.write("35", "file.bin", b"MODE:ok\nchanged")
    assert att.convert_key(root, "35", **call) == "source_mismatch"
    assert not (attachment_store.dir("35") / "convert.json").exists()
    assert kordoc.log.read_text().count("\n") == 2


def _worker_log(kordoc):
    lines = kordoc.log.read_text().splitlines() if kordoc.log.exists() else []
    return [line.split()[0] if line.startswith("worker") else "per-file" for line in lines]


def _worker_convert(store, key, content, kordoc, worker, **kwargs):
    store.fetched(key, b"MODE:" + content)
    return att.convert_key(store.root, key, kordoc=str(kordoc), converter="kordoc 4.25.56", worker=worker, **kwargs)


def test_worker_converts_like_the_per_file_command(attachment_store, kordoc, monkeypatch):
    content = "ok\n\n# 별표 1  \r\n내용".encode()
    assert _convert(attachment_store, "60", content, kordoc) == "converted"
    kordoc.log.unlink()
    monkeypatch.setenv("FAKE_KORDOC_WORKER", "1")
    with att.KordocWorker(str(kordoc)) as worker:
        for key in ("61", "62"):
            assert _worker_convert(attachment_store, key, content, kordoc, worker) == "converted"
        assert worker.available
    assert _worker_log(kordoc) == ["worker-start", "worker", "worker"]
    for name in ("converted.md", "convert.json"):
        expected = (attachment_store.dir("60") / name).read_bytes()
        assert (attachment_store.dir("61") / name).read_bytes() == expected
    assert sorted(p.name for p in attachment_store.dir("61").iterdir()) == [".lock", "convert.json", "converted.md", "file.bin", "meta.json"]


@pytest.mark.parametrize("mode,reason", [
    (b"unsupported_stdout", "unsupported_format"),
    (b"unsupported_stderr", "unsupported_format"),
    (b"crash", "converter_error"),
    (b"no_output", "converter_error"),
    (b"bad_utf8", "converter_error"),
    (b"ok\n \n\t\n", "empty_output"),
    (b"sleep", "timeout"),
])
def test_worker_failure_is_decided_by_the_per_file_command(attachment_store, kordoc, monkeypatch, mode, reason):
    monkeypatch.setenv("FAKE_KORDOC_WORKER", "1")
    timeout = 1 if mode == b"sleep" else att.DEFAULT_CONVERT_TIMEOUT
    with att.KordocWorker(str(kordoc)) as worker:
        assert _worker_convert(attachment_store, "63", mode, kordoc, worker, timeout=timeout) == "failed"
        assert worker.available
    record = att.read_convert(attachment_store.dir("63"))
    assert (record["status"], record["reason"]) == ("failed", reason)
    assert not (attachment_store.dir("63") / "converted.md").exists()
    assert not list(attachment_store.dir("63").glob(".*.tmp-*"))
    expected = ["worker-start", "worker"] + ([] if mode == b"ok\n \n\t\n" else ["per-file"])
    assert _worker_log(kordoc) == expected


@pytest.mark.parametrize("mode", [b"worker_partial", b"worker_no_output", b"worker_sleep", b"worker_exit",
                                  b"worker_garbage"])
def test_worker_fault_falls_back_and_restarts(attachment_store, kordoc, monkeypatch, mode):
    """The per-file command decides a file the worker did not convert. The next file starts a new worker."""
    monkeypatch.setenv("FAKE_KORDOC_WORKER", "1")
    with att.KordocWorker(str(kordoc)) as worker:
        assert _worker_convert(attachment_store, "64", mode + b"\nfallback", kordoc, worker, timeout=5) == "converted"
        assert _worker_convert(attachment_store, "65", b"ok\nnext", kordoc, worker) == "converted"
        assert worker.available
    assert (attachment_store.dir("64") / "converted.md").read_text() == "fallback\n"
    assert (attachment_store.dir("65") / "converted.md").read_text() == "next\n"
    if mode in (b"worker_partial", b"worker_no_output"):  # A clean reply keeps the worker.
        assert _worker_log(kordoc) == ["worker-start", "worker", "per-file", "worker"]
    else:
        assert _worker_log(kordoc) == ["worker-start", "worker", "per-file", "worker-start", "worker"]


def test_worker_restarts_after_a_number_of_files(attachment_store, kordoc, monkeypatch):
    monkeypatch.setenv("FAKE_KORDOC_WORKER", "1")
    with att.KordocWorker(str(kordoc), restart_after=2) as worker:
        for key in ("70", "71", "72", "73", "74"):
            assert _worker_convert(attachment_store, key, b"ok\n" + key.encode(), kordoc, worker) == "converted"
        process = worker._process
    assert process.poll() is not None
    assert _worker_log(kordoc).count("worker-start") == 3
    assert _worker_log(kordoc).count("per-file") == 0


def test_worker_unavailable_uses_the_per_file_command(attachment_store, kordoc, capsys):
    """A kordoc without the worker command fails the start probe. Every file then runs per file."""
    with att.KordocWorker(str(kordoc)) as worker:
        for key in ("75", "76"):
            assert _worker_convert(attachment_store, key, b"ok\n" + key.encode(), kordoc, worker) == "converted"
        assert not worker.available
    assert _worker_log(kordoc) == ["per-file", "per-file"]
    assert capsys.readouterr().err.count("kordoc worker unavailable") == 1


@pytest.mark.parametrize("raised", [None, KeyboardInterrupt(), ValueError("injected")],
                         ids=["no_kordoc", "interrupt", "value_error"])
def test_worker_that_cannot_start_closes_both_sockets(tmp_path, monkeypatch, raised):
    """The start closes the socket pair for every ``Popen`` exception (#104).

    A missing kordoc reports False. Any other exception, for example Ctrl-C (#68), goes on unchanged.
    """
    pairs = []  # keeps the sockets, so the garbage collector does not close them
    socketpair = att.socket.socketpair
    monkeypatch.setattr(att.socket, "socketpair", lambda *args: pairs.append(socketpair(*args)) or pairs[-1])
    worker = att.KordocWorker(str(tmp_path / "absent"))
    if raised is None:
        assert worker._start() is False
    else:
        def popen(*args, **kwargs):
            raise raised

        monkeypatch.setattr(att.subprocess, "Popen", popen)
        with pytest.raises(type(raised)) as error:
            worker._start()
        assert error.value is raised
    assert [[end.fileno() for end in pair] for pair in pairs] == [[-1, -1]]


def test_worker_start_close_error_keeps_the_interrupt(tmp_path, monkeypatch):
    """An error of the cleanup close does not replace Ctrl-C (#104)."""
    pairs = []
    socketpair = att.socket.socketpair
    monkeypatch.setattr(att.socket, "socketpair", lambda *args: pairs.append(socketpair(*args)) or pairs[-1])
    interrupt = KeyboardInterrupt()

    def popen(*args, **kwargs):
        os.close(pairs[0][0].fileno())  # the cleanup close then fails with EBADF
        raise interrupt

    monkeypatch.setattr(att.subprocess, "Popen", popen)
    with pytest.raises(KeyboardInterrupt) as error:
        att.KordocWorker(str(tmp_path / "absent"))._start()
    assert error.value is interrupt


def test_cli_convert_uses_one_worker(attachment_store, kordoc, monkeypatch, capsys):
    attachment_store.fetched("100", b"MODE:ok\nx")
    attachment_store.fetched("200", b"MODE:crash")
    monkeypatch.setenv("KORDOC_BIN", str(kordoc))
    monkeypatch.setenv("FAKE_KORDOC_WORKER", "1")
    assert att.run_cli(_corpus(DOCS), ["convert", "--all"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "converted=1 failed=1 skipped=0 not_fetched=1 source_mismatch=0"
    assert _worker_log(kordoc) == ["worker-start", "worker", "worker", "per-file"]
    assert att.read_convert(attachment_store.dir("200"))["reason"] == "converter_error"


def test_preparation_uses_one_worker_and_closes_it(attachment_store, kordoc, monkeypatch):
    for key in ("80", "81"):
        attachment_store.fetched(key, b"MODE:ok\n" + key.encode())
    corpus = att.Corpus("test", lambda: [], lambda _: [{"파일링크": att.download_url("80")}, {"파일링크": att.download_url("81")}])
    monkeypatch.setenv("FAKE_KORDOC_WORKER", "1")
    workers = []
    original = att.KordocWorker
    monkeypatch.setattr(att, "KordocWorker", lambda *args, **kwargs: workers.append(original(*args, **kwargs)) or workers[-1])
    att.prepare_attachments(corpus, ["1"], att.PreparationOptions(kordoc=str(kordoc)))
    assert (attachment_store.dir("81") / "converted.md").read_text() == "81\n"
    assert _worker_log(kordoc) == ["worker-start", "worker", "worker"]
    assert len(workers) == 1 and workers[0]._process is None


@pytest.mark.parametrize("fmt", ["docx", "hwpx"])
def test_real_kordoc_image_links_are_repeatable(attachment_store, monkeypatch, fmt):
    from base64 import b64decode
    from io import BytesIO
    from zipfile import ZipFile

    kordoc = os.environ.get("KORDOC_BIN") or str(Path.home() / ".local/lib/kordoc/node_modules/.bin/kordoc")
    if not Path(kordoc).exists():
        pytest.skip("kordoc is not installed")
    body = "별표 본문 images/.converted.md.tmp-abc/image_001.png ![image](image_999.png) ![image](image_001.png)"
    image = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aB7sAAAAASUVORK5CYII=")
    source = BytesIO()
    with ZipFile(source, "w") as doc:
        if fmt == "hwpx":
            body = "다른 링크 ![image](image_999.png) 코드 예시: `![image](image_001.png)`"
            doc.writestr('mimetype', 'application/hwp+zip')
            doc.writestr('Contents/content.hpf', '''<opf:package xmlns:opf="http://www.idpf.org/2007/opf/">
              <opf:metadata><opf:meta name="generator" content="kordoc"/>
              <opf:meta name="kordoc-layout" content="default"/></opf:metadata></opf:package>''')
            doc.writestr('Contents/section0.xml', '''<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"
              xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hc="http://www.hancom.co.kr/hwpml/2011/core">
              <hp:p><hp:run charPrIDRef="0"><hp:t>다른 링크 ![image](image_999.png) 코드 예시: </hp:t></hp:run><hp:run charPrIDRef="4"><hp:t>![image](image_001.png)</hp:t></hp:run></hp:p>
              <hp:p><hp:run><hp:pic><hc:img binaryItemIDRef="pic1"/></hp:pic></hp:run></hp:p></hs:sec>''')
            doc.writestr('BinData/pic1.png', image)
        else:
            doc.writestr("[Content_Types].xml", '''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
                <Override PartName="/word/document.xml"
                ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>''')
            doc.writestr("word/document.xml", f'''<w:document
                xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
                xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
                xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
                <w:body><w:p><w:r><w:t>{body}</w:t></w:r></w:p>
                <w:p><w:r><w:drawing><a:blip r:embed="rId1"/></w:drawing></w:r></w:p></w:body></w:document>''')
            doc.writestr("word/_rels/document.xml.rels", '''<Relationships
                xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
                <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
                Target="media/image1.png"/></Relationships>''')
            doc.writestr("word/media/image1.png", image)
    results = []
    version = att.kordoc_version(kordoc)
    with att.KordocWorker(kordoc) as worker:
        for key, engine in (("71", None), ("72", worker)):
            attachment_store.fetched(key, source.getvalue(), "zip")
            if engine:
                monkeypatch.setattr(att.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected fallback"))
            assert att.convert_key(attachment_store.root, key, kordoc=kordoc, converter=f"kordoc {version}",
                                   worker=engine) == "converted"
            directory = attachment_store.dir(key)
            markdown = (directory / "converted.md").read_bytes()
            bundle, = (directory / "images").iterdir()
            assert markdown.decode().splitlines()[0] == body
            assert markdown.decode().endswith(f"![image](images/{bundle.name}/image_001.png)\n")
            assert (bundle / "image_001.png").read_bytes() == image
            results.append((markdown, (directory / "convert.json").read_bytes()))
    assert results[0] == results[1]


def test_ambiguous_image_reference_keeps_original_text(tmp_path):
    (tmp_path / "image_001.png").write_bytes(b"image")
    text = "`![image](image_001.png)`\n\n![image](image_001.png)"
    assert att._link_images(text, [{"type": "image", "text": "image_001.png"}], tmp_path, "digest") == text


@pytest.mark.parametrize("raw", ["plain Markdown", '{"success":true,"markdown":"images/.kordoc.tmp-test/image_001.png"}'])
def test_reject_non_json_and_temporary_links(tmp_path, raw):
    output = tmp_path / ".kordoc.tmp-test.json"
    output.write_text(raw)
    assert att._read_kordoc_output(output, tmp_path) == ("failed", "converter_error")


def test_image_generations_survive_interruption(attachment_store, monkeypatch):
    store = attachment_store
    store.fetched("72")
    directory = store.dir("72")
    literal = ('본문 images/.converted.md.tmp-abc/image_001.png\n```\n![image](images/.kordoc.tmp-demo/image_001.png)\n'
               '```\n![image](https://example.org/image_001.png)\n[링크](images/other/image_001.png)\n')
    pictures = [b"one", b"two"]

    class Worker:
        def convert(self, source, output, timeout):
            path = Path(output)
            folder = path.parent / "images" / path.stem
            folder.mkdir(parents=True)
            links = []
            for i, data in enumerate(pictures):
                image = folder / f"image_{i}.png"
                image.write_bytes(data)
                links.append(f'<img src="{image.name}" alt="그림">')
            blocks = [{"type": "image", "text": f"image_{i}.png"} for i in range(len(pictures))]
            path.write_text(json.dumps(dict(success=True, markdown=literal + "\n".join(links), blocks=blocks)))
            return True

    def convert():
        return att.convert_key(store.root, "72", kordoc="unused", converter="kordoc x", worker=Worker())

    assert convert() == "converted"
    old, = (directory / "images").iterdir()
    markdown = directory / "converted.md"
    before = markdown.read_text()
    assert before == literal + ''.join(f'<img src="images/{old.name}/image_{i}.png" alt="그림">\n' for i in range(2))
    (directory / "convert.json").unlink()  # Force another conversion of the same source.
    pictures[:] = [b"new"]
    with monkeypatch.context() as m:
        def interrupt(path, content):
            assert path == markdown
            raise InterruptedError
        m.setattr(att, "_replace_file", interrupt)
        with pytest.raises(InterruptedError):
            convert()
    assert markdown.read_text() == before
    assert [p.read_bytes() for p in sorted(old.iterdir())] == [b"one", b"two"]
    assert convert() == "converted"
    new, = set((directory / "images").iterdir()) - {old}
    assert markdown.read_text() == literal + f'<img src="images/{new.name}/image_0.png" alt="그림">\n'
    assert [p.read_bytes() for p in new.iterdir()] == [b"new"]
    assert not list(directory.glob(".*.tmp-*"))


def test_partial_worker_images_do_not_reach_fallback(attachment_store, kordoc):
    class PartialWorker:
        def convert(self, source, output, timeout):
            path = Path(output)
            folder = path.parent / "images" / path.stem
            folder.mkdir(parents=True)
            (folder / "image_001.png").write_bytes(b"partial")
            path.write_text("partial")
            return False

    assert _convert(attachment_store, "74", b"no_output", kordoc, worker=PartialWorker()) == "failed"
    directory = attachment_store.dir("74")
    assert not (directory / "converted.md").exists()
    assert not (directory / "images").exists()
    assert not list(directory.glob(".*.tmp-*"))


def test_same_key_converts_once_under_contention(attachment_store, kordoc):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    attachment_store.fetched("73", b"MODE:ok\ncontent")
    ready = Barrier(2)

    def convert():
        ready.wait(timeout=5)
        return att.convert_key(attachment_store.root, "73", kordoc=str(kordoc), converter="kordoc x")

    with ThreadPoolExecutor(2) as pool:
        results = [pool.submit(convert) for _ in range(2)]
        assert sorted(f.result() for f in results) == ["converted", "skipped"]
    assert _worker_log(kordoc) == ["per-file"]


def test_real_kordoc_worker_when_available(attachment_store):
    """Optional check that the installed kordoc serves the worker protocol. Skips when it is absent."""
    kordoc = os.environ.get("KORDOC_BIN") or str(Path.home() / ".local/lib/kordoc/node_modules/.bin/kordoc")
    if not Path(kordoc).exists():
        pytest.skip("kordoc is not installed")
    attachment_store.fetched("41", b"\x00junk", "unknown")
    with att.KordocWorker(kordoc) as worker:
        assert att.convert_key(attachment_store.root, "41", kordoc=kordoc, converter="kordoc x", worker=worker) == "failed"
        assert worker.available and worker._process is not None
    assert att.read_convert(attachment_store.dir("41"))["reason"] == "unsupported_format"


def test_real_kordoc_output_is_stable_when_available(attachment_store):
    """Optional check against the installed kordoc. Skips when it is absent."""
    kordoc = os.environ.get("KORDOC_BIN") or str(Path.home() / ".local/lib/kordoc/node_modules/.bin/kordoc")
    if not Path(kordoc).exists():
        pytest.skip("kordoc is not installed")
    version = att.kordoc_version(kordoc)
    attachment_store.fetched("40", b"\x00junk", "unknown")
    assert att.convert_key(attachment_store.root, "40", kordoc=kordoc, converter=f"kordoc {version}") == "failed"
    assert att.read_convert(attachment_store.dir("40"))["reason"] == "unsupported_format"


# ---------------------------------------------------------------------------
# 5. Rendering
# ---------------------------------------------------------------------------


def _item(key, title="서식", **extra):
    return {"별표번호": "1", "별표가지번호": "", "별표구분": "별표", "제목": title,
            "파일링크": att.download_url(key) if key else "", **extra}


def test_rendering_is_off_by_default_and_returns_input(attachment_store):
    attachment_store.converted("1", "본문\n")
    items = [_item("1")]
    assert att.rendering_root() is None
    annotated, rendered = att.annotate_attachments(items)
    assert annotated is items and rendered == []
    assert att.annotate_attachments(None) == ([], [])


def test_rendering_context_managers(tmp_path):
    with att.configured(tmp_path):
        assert att.rendering_root() == tmp_path
        with att.rendering_disabled():
            assert att.rendering_root() is None
        assert att.rendering_root() == tmp_path
    assert att.rendering_root() is None
    att.configure_rendering(tmp_path)
    assert att.rendering_root() == tmp_path
    att.reset_rendering()
    assert att.rendering_root() is None


def test_rendering_rejects_missing_cache_root(tmp_path):
    missing = tmp_path / "missing"
    with pytest.raises(att.AttachmentCacheError):
        att.configure_rendering(missing)
    with pytest.raises(att.AttachmentCacheError):
        att.configured(missing)
    assert att.rendering_root() is None


def test_annotate_states(attachment_store):
    store = attachment_store
    meta = store.fetched("2")
    store.fetch_failed("3", "http_404", 404)
    store.converted("4", "변환 본문\n")
    store.convert_failed("5", "timeout")
    store.converted("6", "오래된 변환\n")
    record = att.read_convert(store.dir("6"))
    store.record("6", "convert.json", {**record, "source_sha256": "0" * 64})
    items = [
        _item(None, PDF링크=""),
        _item("1"),
        _item("2"),
        _item("3"),
        _item("4", title=" \t첫 줄\r\n둘째\r셋째\n넷째 \t"),
        _item("5"),
        _item("6"),
    ]
    with att.configured(store.root):
        annotated, rendered = att.annotate_attachments(items)
    added = [{k: v for k, v in item.items() if k not in items[0]} for item in annotated]
    common = {"원문sha256": meta["sha256"], "원문크기": meta["size"], "원문형식": "pdf"}
    assert added == [
        {"원문상태": "링크오류"},
        {"원문키": "1", "원문상태": "미수집"},
        {"원문키": "2", "원문상태": "수집됨", **common, "변환상태": "미변환"},
        {"원문키": "3", "원문상태": "수집실패", "원문실패사유": "http_404"},
        {"원문키": "4", "원문상태": "수집됨", **common, "변환상태": "변환됨"},
        {"원문키": "5", "원문상태": "수집됨", **common, "변환상태": "변환실패", "변환실패사유": "timeout"},
        {"원문키": "6", "원문상태": "수집됨", **common, "변환상태": "미변환"},
    ]
    assert list(annotated[4])[len(items[4]):] == [
        "원문키", "원문상태", "원문sha256", "원문크기", "원문형식", "변환상태"]
    assert rendered == [("첫 줄 둘째 셋째 넷째", "변환 본문\n")]
    assert "원문키" not in items[1]


def test_annotate_does_not_read_original_file(attachment_store):
    attachment_store.converted("4", "변환\n")
    (attachment_store.dir("4") / "file.bin").unlink()
    with att.configured(attachment_store.root):
        _, rendered = att.annotate_attachments([_item("4")])
    assert rendered == [("서식", "변환\n")]


def test_heading_falls_back_to_kind_and_number(attachment_store):
    attachment_store.converted("4", "x\n")
    with att.configured(attachment_store.root):
        _, rendered = att.annotate_attachments([_item("4", title=" \r\n\t", 별표구분="별지", 별표번호="3")])
    assert rendered[0][0] == "별지 3"


@pytest.mark.parametrize("damage", ["missing", "sha", "size"])
def test_converted_markdown_mismatch_is_a_build_error(attachment_store, damage):
    attachment_store.converted("4", "변환\n")
    path = attachment_store.dir("4") / "converted.md"
    if damage == "missing":
        path.unlink()
    elif damage == "sha":
        path.write_text("변화\n", encoding="utf-8")
    else:
        path.write_text("변환!\n", encoding="utf-8")
    with att.configured(attachment_store.root), pytest.raises(att.AttachmentCacheError):
        att.annotate_attachments([_item("4")])


def test_corrupt_record_is_a_build_error_during_rendering(attachment_store):
    attachment_store.write("4", "meta.json", b'{"schema": 1, "schema": 1}')
    with att.configured(attachment_store.root), pytest.raises(att.AttachmentCacheError):
        att.annotate_attachments([_item("4")])


def test_append_section():
    assert att.append_section("본문\n", []) == "본문\n"
    assert att.append_section("본문\n\n\n", [("가", "A\n"), ("나", "B\n")]) == (
        "본문\n\n## 첨부\n\n### 가\n\nA\n\n### 나\n\nB\n")


# ---------------------------------------------------------------------------
# 6. Command line
# ---------------------------------------------------------------------------


def _corpus(documents):
    return att.Corpus("test", lambda: list(documents), lambda doc: documents.get(doc))


DOCS = {
    "b": [_item("200"), _item("100"), _item(None)],
    "a": [_item("100")],
    "c": [_item("300")],
}


@pytest.mark.parametrize("argv", [
    ["status"],
    ["status", "--all", "--limit", "1"],
    ["status", "--id", "a", "--all"],
    ["status", "--ids-file", "x", "--id", "a"],
])
def test_cli_requires_exactly_one_selection(argv, attachment_store):
    with pytest.raises(SystemExit) as exc:
        att.run_cli(_corpus(DOCS), argv)
    assert exc.value.code == 2


def test_cli_selection(attachment_store, capsys, tmp_path):
    corpus = _corpus(DOCS)
    assert att._selected_ids(corpus, att._build_parser(corpus).parse_args(["status", "--limit", "2"])) == ["a", "b"]
    assert att._selected_ids(corpus, att._build_parser(corpus).parse_args(["status", "--all"])) == ["a", "b", "c"]
    assert att._selected_ids(corpus, att._build_parser(corpus).parse_args(
        ["status", "--id", "c", "--id", "a", "--id", "c"])) == ["c", "a"]
    ids = tmp_path / "ids.txt"
    ids.write_text("c\n\n b \n")
    assert att._selected_ids(corpus, att._build_parser(corpus).parse_args(["status", "--ids-file", str(ids)])) == ["c", "b"]


def test_cli_status_counts(attachment_store, capsys):
    attachment_store.converted("100", "x\n")
    attachment_store.fetch_failed("200", "http_404", 404)
    attachment_store.write("300", "meta.json", b"{")
    assert att.run_cli(_corpus(DOCS), ["status", "--all"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "documents=3 keys=3 link_errors=1"
    assert out[1:] == ["링크오류: 1", "미수집: 0", "수집실패: 1", "수집됨: 1", "미변환: 0", "변환실패: 0",
                       "변환됨: 1", "손상: 1", "수집실패:http_404: 1"]


def test_cli_unknown_id_is_an_error(attachment_store, capsys):
    assert att.run_cli(_corpus(DOCS), ["status", "--id", "zzz"]) == 1
    assert "zzz: not in cache" in capsys.readouterr().err


def test_cli_fetch_uses_unique_keys(attachment_store, monkeypatch, capsys):
    session = FakeSession(FakeResponse(200, PDF), FakeResponse(404), FakeResponse(404))
    monkeypatch.setattr(att, "make_session", lambda: session)
    assert att.run_cli(_corpus(DOCS), ["fetch", "--id", "b", "--id", "a", "--delay", "0"]) == 0
    assert [url for url, _ in session.requests] == [att.download_url(key) for key in ("200", "100", "100")]
    assert capsys.readouterr().out.splitlines()[-1] == "fetched=1 failed=1 skipped=0"
    assert att.read_meta(attachment_store.dir("100"), "100")["reason"] == "http_404"


def test_cli_convert_stops_when_version_check_fails(attachment_store, kordoc, monkeypatch, capsys):
    attachment_store.fetched("100", b"MODE:ok\nx")
    monkeypatch.setenv("FAKE_KORDOC_VERSION", "  \n")
    assert att.run_cli(_corpus(DOCS), ["convert", "--all", "--kordoc", str(kordoc)]) == 1
    assert not (attachment_store.dir("100") / "convert.json").exists()
    assert not kordoc.log.exists()


def test_cli_convert(attachment_store, kordoc, monkeypatch, capsys):
    attachment_store.fetched("100", b"MODE:ok\nx")
    attachment_store.fetched("200", b"MODE:ok\ny")
    attachment_store.write("200", "file.bin", b"MODE:ok\nchanged")
    monkeypatch.setenv("KORDOC_BIN", str(kordoc))
    assert att.run_cli(_corpus(DOCS), ["convert", "--all"]) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "converted=1 failed=0 skipped=0 not_fetched=1 source_mismatch=1"
    assert "200: file.bin differs from meta.json" in captured.err
    assert json.loads((attachment_store.dir("100") / "convert.json").read_text())["converter"] == "kordoc 4.25.56"


@pytest.mark.parametrize("module", [
    "laws.import_laws", "laws.rebuild", "laws.update",
    "admrules.import_admrules", "admrules.rebuild", "admrules.update",
    "ordinances.import_ordinances", "ordinances.rebuild", "ordinances.update", "ordinances.restore",
])
def test_build_entry_points_accept_attachments_flag(module):
    import subprocess

    result = subprocess.run([sys.executable, "-m", module, "--help"], capture_output=True, text=True,
                            cwd=Path(__file__).parents[2], check=True)
    assert "--attachments" in result.stdout


def test_apply_rendering_argument(attachment_store):
    import argparse

    parser = argparse.ArgumentParser()
    att.add_rendering_argument(parser)
    att.apply_rendering_argument(parser.parse_args([]))
    assert att.rendering_root() is None
    att.apply_rendering_argument(parser.parse_args(["--attachments"]))
    assert att.rendering_root() == attachment_store.root


@pytest.mark.parametrize("damage", ["missing", "changed", "not_utf8"])
def test_convert_redoes_ok_record_with_damaged_markdown(attachment_store, kordoc, damage):
    record = attachment_store.converted("50", "old\n", b"MODE:ok\nnew")
    path = attachment_store.dir("50") / "converted.md"
    if damage == "missing":
        path.unlink()
    elif damage == "changed":
        path.write_text("odd\n")
    else:
        # The record matches these bytes, so only the UTF-8 check finds the damage.
        content = b"\xff\n"
        path.write_bytes(content)
        attachment_store.record("50", "convert.json",
                                {**record, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)})
    assert att.convert_key(attachment_store.root, "50", kordoc=str(kordoc), converter="kordoc 4.25.56") == "converted"
    assert path.read_text() == "new\n"
    record = att.read_convert(attachment_store.dir("50"))
    assert record["sha256"] == hashlib.sha256(b"new\n").hexdigest()


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_status_counts_damaged_converted_markdown(attachment_store, capsys, damage):
    attachment_store.converted("100", "x\n")
    path = attachment_store.dir("100") / "converted.md"
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("y\n")
    assert att.run_cli(_corpus({"a": [_item("100")]}), ["status", "--all"]) == 1
    out = capsys.readouterr().out
    assert "수집됨: 0\n" in out and "변환됨: 0\n" in out and "손상: 1\n" in out


OLD_FOLDER = ".converted.md.tmp-ab_1cd2e"


def _with_images(store, key: str, old: bool) -> Path:
    """Store a converted key with one image folder, as the current or the old conversion wrote it."""
    manifest = [{"name": f"image_00{i}.png", "mimeType": "image/png", "bytes": 3, "source": "x"} for i in (1, 2)]
    for name, content in (("image_001.png", b"one"), ("image_002.png", b"two"), ("manifest.json", json.dumps(manifest))):
        store.write(key, f"images/{OLD_FOLDER}/{name}", content)
    folder = store.dir(key) / "images" / OLD_FOLDER
    if not old:
        folder = folder.rename(folder.with_name(att._image_digest(folder)))
    store.converted(key, f'본문\n![image](images/{folder.name}/image_001.png)\n<img src="images/{folder.name}/image_002.png" alt="">\n')
    return folder


def _files(root: Path) -> dict:
    return {str(p): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None) for p in sorted(root.rglob("*"))}


def test_status_images_accepts_both_kinds_of_folders(attachment_store, capsys):
    _with_images(attachment_store, "100", old=False)
    _with_images(attachment_store, "200", old=True)
    attachment_store.converted("300", "그림 없음\n")
    before = _files(attachment_store.root)
    assert att.run_cli(_corpus({"a": [_item(k) for k in ("100", "200", "300", "400")]}), ["status", "--all", "--images"]) == 0
    out = capsys.readouterr().out
    assert "변환됨: 3\n" in out and out.endswith("손상: 0\n그림폴더: 2\n그림폴더(대조하지 않음): 1\n그림손상: 0\n")
    assert _files(attachment_store.root) == before


@pytest.mark.parametrize("old", [False, True], ids=["digest", "old"])
@pytest.mark.parametrize("damage", ["changed", "missing file", "added file", "no manifest", "missing folder",
                                    "stray file", "no images", "images is a file"])
def test_status_images_reports_damage_only_with_the_option(attachment_store, capsys, old, damage):
    folder = _with_images(attachment_store, "100", old)
    _with_images(attachment_store, "200", old)
    if damage == "changed":
        (folder / "image_001.png").write_bytes(b"ONE")
    elif damage == "missing file":
        (folder / "image_002.png").unlink()
    elif damage == "added file":
        (folder / "other.png").write_bytes(b"x")
    elif damage == "no manifest":
        (folder / "manifest.json").unlink()
    elif damage == "stray file":
        (folder.parent / ".DS_Store").write_bytes(b"x")
    elif damage == "missing folder":
        shutil.rmtree(folder)
    else:
        shutil.rmtree(folder.parent)
        if damage == "images is a file":
            folder.parent.write_bytes(b"x")
    before = _files(attachment_store.root)
    corpus = _corpus({"a": [_item("100"), _item("200")]})
    assert att.run_cli(corpus, ["status", "--all"]) == 0
    plain = capsys.readouterr()
    # The name of an old folder is not a digest, so the check finds only a missing image that the text links to.
    found = not old or damage in ("missing file", "missing folder", "stray file", "no images", "images is a file")
    assert att.run_cli(corpus, ["status", "--all", "--images"]) == int(found)
    checked = capsys.readouterr()
    assert "그림" not in plain.out + plain.err
    lost = damage in ("missing folder", "no images", "images is a file")
    assert f"그림폴더: {1 if lost else 2}\n" in checked.out  # A stray file is not a folder.
    assert checked.out.startswith(plain.out) and f"그림손상: {int(found)}\n" in checked.out
    assert ("100 (document a): " in checked.err) == found and "200 (document a): " not in checked.err
    assert _files(attachment_store.root) == before


@pytest.mark.parametrize("old, linked", [(False, True), (False, False), (True, True)])
def test_status_images_continues_after_an_unreadable_folder(attachment_store, capsys, old, linked):
    _skip_if_root("no_permission")
    folder = _with_images(attachment_store, "100", old)
    if not linked:
        attachment_store.converted("100", "링크 없음\n")
    (_with_images(attachment_store, "200", old=False) / "image_001.png").write_bytes(b"bad")
    folder.chmod(0)
    try:
        assert att.run_cli(_corpus({"a": [_item("100"), _item("200")]}), ["status", "--all", "--images"]) == 1
    finally:
        folder.chmod(0o755)
    captured = capsys.readouterr()
    assert "변환됨: 2\n" in captured.out and "그림손상: 2\n" in captured.out
    assert "100 (document a): " in captured.err and "200 (document a): " in captured.err


@pytest.mark.parametrize("old", [False, True], ids=["digest", "old"])
@pytest.mark.parametrize("others", [[], ["200"]], ids=["alone", "before a damaged key"])
def test_status_images_reports_an_image_without_read_permission(attachment_store, capsys, old, others):
    _skip_if_root("no_permission")
    image = _with_images(attachment_store, "100", old) / "image_001.png"
    for key in others:
        (_with_images(attachment_store, key, old=False) / "image_001.png").write_bytes(b"bad")
    image.chmod(0)
    try:
        assert att.run_cli(_corpus({"a": [_item(k) for k in ["100", *others]]}), ["status", "--all", "--images"]) == 1
    finally:
        image.chmod(0o644)
    captured = capsys.readouterr()
    assert f"그림손상: {1 + len(others)}\n" in captured.out
    assert "100 (document a): " in captured.err and "cannot read the image" in captured.err
    assert all(f"{key} (document a): " in captured.err for key in others)


def test_status_images_checks_keys_without_a_valid_conversion(attachment_store, capsys):
    folder = _with_images(attachment_store, "100", old=False)
    shutil.rmtree(folder)
    (attachment_store.dir("100") / "convert.json").unlink()
    other = _with_images(attachment_store, "200", old=False)
    (attachment_store.dir("200") / "converted.md").unlink()
    (other / "image_001.png").unlink()
    assert att.run_cli(_corpus({"a": [_item("100"), _item("200")]}), ["status", "--all", "--images"]) == 1
    captured = capsys.readouterr()
    # The next conversion of 100 makes its folder again. The damaged folder of 200 would stop the next conversion.
    assert "미변환: 1\n" in captured.out and "\n손상: 1\n" in captured.out and "그림손상: 1\n" in captured.out
    assert "200 (document a): " in captured.err


def test_documented_repair_of_a_damaged_image_folder(attachment_store, capsys):
    class Worker:
        def convert(self, source, output, timeout):
            path = Path(output)
            folder = path.parent / "images" / path.stem
            folder.mkdir(parents=True)
            (folder / "image_001.png").write_bytes(b"one")
            path.write_text(json.dumps({"success": True, "markdown": "![image](image_001.png)",
                                        "blocks": [{"type": "image", "text": "image_001.png"}]}))
            return True

    def convert():
        return att.convert_key(attachment_store.root, "100", kordoc="unused", converter="kordoc x", worker=Worker())

    attachment_store.fetched("100")
    assert convert() == "converted"
    directory = attachment_store.dir("100")
    folder, = (directory / "images").iterdir()
    before = (directory / "converted.md").read_bytes()
    (folder / "image_001.png").write_bytes(b"bad")
    status = ["status", "--all", "--images"]
    corpus = _corpus({"a": [_item("100")]})
    assert att.run_cli(corpus, status) == 1
    shutil.rmtree(folder)
    assert convert() == "skipped"  # The record still matches converted.md, so convert.json must go too.
    (directory / "convert.json").unlink()
    assert convert() == "converted"
    assert att.run_cli(corpus, status) == 0
    assert (directory / "converted.md").read_bytes() == before


# ---------------------------------------------------------------------------
# Real sockets: raw HTTP responses through requests and urllib3
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def raw_http_server(responses: dict[str, bytes]):
    """Serve fixed raw HTTP responses by request path on 127.0.0.1 and close each connection."""
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    hits: list[str] = []

    def serve():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with connection:
                request = b""
                while b"\r\n\r\n" not in request:
                    chunk = connection.recv(4096)
                    if not chunk:
                        break
                    request += chunk
                path = request.split(b" ", 2)[1].decode() if request.count(b" ") >= 2 else ""
                hits.append(path)
                connection.sendall(responses[path])

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.getsockname()[1]}", hits
    finally:
        server.close()
        thread.join(timeout=5)


def _real_fetcher():
    session = att.make_session()
    session.trust_env = False
    return att.Fetcher(session, delay=0)


@pytest.mark.parametrize("length,expected", [
    ("9" * 5000, "truncated"),
    ("0" * 5000 + "12", "ok"),
    (" 00012 ", "ok"),
    ("13", "truncated"),
    ("not-a-number", "ok"),
], ids=["giant", "leading-zeros", "whitespace", "mismatch", "non-numeric"])
def test_cli_fetch_long_length_continues(attachment_store, monkeypatch, capsys, length, expected):
    content = b"%PDF-1.7test"
    assert len(content) == 12
    first = (b"HTTP/1.1 200 OK\r\nContent-Length: " + length.encode()
             + b"\r\nConnection: close\r\n\r\n" + content)
    healthy = b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\nConnection: close\r\n\r\n" + content
    docs = {"a": [_item("100"), _item("200")]}
    with raw_http_server({"/f?flSeq=100": first, "/f?flSeq=200": healthy}) as (base, hits):
        monkeypatch.setattr(att, "DOWNLOAD_URL", base + "/f?flSeq={key}")
        session = att.make_session()
        session.trust_env = False
        monkeypatch.setattr(att, "make_session", lambda: session)
        try:
            assert att.run_cli(_corpus(docs), ["fetch", "--all", "--delay", "0"]) == 0
        finally:
            session.close()
    first_meta = att.read_meta(attachment_store.dir("100"), "100")
    if expected == "ok":
        assert first_meta["status"] == "ok"
        assert (attachment_store.dir("100") / "file.bin").read_bytes() == content
    else:
        assert (first_meta["status"], first_meta["reason"], first_meta["http_status"]) == ("failed", expected, 200)
        assert not (attachment_store.dir("100") / "file.bin").exists()
    assert att.read_meta(attachment_store.dir("200"), "200")["status"] == "ok"
    assert (attachment_store.dir("200") / "file.bin").read_bytes() == content
    assert hits[-1] == "/f?flSeq=200"
    assert not capsys.readouterr().err


def test_fetch_chunked_cut_from_real_server_is_truncated():
    cut = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n100\r\n" + PDF
    with raw_http_server({"/f": cut}) as (base, hits):
        result = _real_fetcher().download(f"{base}/f")
    assert (result.status, result.reason, result.attempts, result.http_status) == ("failed", "truncated", 3, 200)
    assert hits == ["/f"] * 3


def test_fetch_complete_chunked_body_from_real_server_is_kept():
    body = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" \
        + f"{len(PDF):x}".encode() + b"\r\n" + PDF + b"\r\n0\r\n\r\n"
    with raw_http_server({"/f": body}) as (base, _):
        result = _real_fetcher().download(f"{base}/f")
    assert (result.status, result.content, result.format) == ("ok", PDF, "pdf")


def test_fetch_unparsable_location_from_real_server_is_off_host():
    bad = b"HTTP/1.1 302 Found\r\nLocation: http://[::1\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    with raw_http_server({"/f": bad}) as (base, hits):
        result = _real_fetcher().download(f"{base}/f")
    assert (result.status, result.reason, result.attempts) == ("failed", "redirect_off_host", 1)
    assert hits == ["/f"]


@pytest.mark.parametrize("separator", ["?", "#", "\\"])
@pytest.mark.parametrize("host", ["evil.example", "www.law.go.kr"])
def test_redirect_authority_cut_by_urllib3_is_off_host(separator, host):
    # The link rule and urllib3 end the authority at different delimiters.
    # The loopback proxy records any request after the redirect.
    start = "http://www.law.go.kr/f"
    redirect = (b"HTTP/1.1 302 Found\r\nLocation: http://" + host.encode() + separator.encode()
                + b".law.go.kr/x\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    served = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(PDF) + PDF
    with raw_http_server(collections.defaultdict(lambda: served, {start: redirect})) as (proxy, hits):
        fetcher = _real_fetcher()
        fetcher.session.proxies = {"http": proxy}
        result = fetcher.download(start)
    assert (result.status, result.reason, result.attempts) == ("failed", "redirect_off_host", 1)
    assert hits == [start]


@pytest.mark.parametrize("url,allowed", [
    ("https://www.law.go.kr/x", True),
    ("https://WWW.LAW.GO.KR/x?y#z", True),
    ("https://www.law.go.kr?.law.go.kr/x", False),
    ("https://www.law.go.kr#.law.go.kr/x", False),
    ("https://www.law.go.kr\\.law.go.kr/x", False),
    ("https://evil.example?.law.go.kr/x", False),
    ("https://evil.example#.law.go.kr/x", False),
    ("https://evil.example\\.law.go.kr/x", False),
    ("https://[evil.law.go.kr/x", False),  # urllib3 cannot parse it.
    ("https://evil.example/x", False),
])
def test_redirect_allowed(url, allowed):
    assert att._redirect_allowed(url) is allowed


# ---------------------------------------------------------------------------
# Unreadable keys are skipped and reported. Later keys still run.
# ---------------------------------------------------------------------------


def _break(store, key, name, how):
    path = store.dir(key) / name
    if how == "directory":
        path.unlink(missing_ok=True)
        path.mkdir()
    else:
        path.chmod(0)
    return path


def _restore(path):
    if path.is_dir():
        path.rmdir()
    else:
        path.chmod(0o644)


UNREADABLE = ["directory", "no_permission"]


def _skip_if_root(how):
    if how == "no_permission" and hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read files without permission bits")


@pytest.mark.parametrize("how", UNREADABLE)
def test_cli_fetch_skips_unreadable_file_and_continues(attachment_store, monkeypatch, capsys, how):
    _skip_if_root(how)
    attachment_store.fetched("100", PDF)
    broken = _break(attachment_store, "100", "file.bin", how)
    session = FakeSession(FakeResponse(200, PDF))
    monkeypatch.setattr(att, "make_session", lambda: session)
    docs = {"a": [_item("100")], "b": [_item("200")]}
    try:
        assert att.run_cli(_corpus(docs), ["fetch", "--all", "--delay", "0"]) == 1
    finally:
        _restore(broken)
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "fetched=1 failed=0 skipped=0"
    assert "100: " in captured.err and "cannot read" in captured.err
    assert [url for url, _ in session.requests] == [att.download_url("200")]
    assert att.read_meta(attachment_store.dir("200"), "200")["status"] == "ok"


@pytest.mark.parametrize("name", ["file.bin", "converted.md"])
@pytest.mark.parametrize("how", UNREADABLE)
def test_cli_convert_skips_unreadable_file_and_continues(attachment_store, kordoc, monkeypatch, capsys, name, how):
    _skip_if_root(how)
    if name == "file.bin":
        attachment_store.fetched("100", b"MODE:ok\nx")  # Not converted yet, so convert reads file.bin.
    else:
        attachment_store.converted("100", "x\n", b"MODE:ok\nx")
    broken = _break(attachment_store, "100", name, how)
    attachment_store.fetched("200", b"MODE:ok\ny")
    monkeypatch.setenv("KORDOC_BIN", str(kordoc))
    docs = {"a": [_item("100")], "b": [_item("200")]}
    try:
        assert att.run_cli(_corpus(docs), ["convert", "--all"]) == 1
    finally:
        _restore(broken)
    captured = capsys.readouterr()
    assert captured.out.splitlines()[-1] == "converted=1 failed=0 skipped=0 not_fetched=0 source_mismatch=0"
    assert "100: " in captured.err and "cannot read" in captured.err
    assert (attachment_store.dir("200") / "converted.md").read_text() == "y\n"


@pytest.mark.parametrize("how", UNREADABLE)
def test_cli_convert_lock_failure_continues(attachment_store, kordoc, monkeypatch, capsys, how):
    _skip_if_root(how)
    attachment_store.fetched("100", b"MODE:ok\nx")
    attachment_store.fetched("200", b"MODE:ok\ny")
    lock = attachment_store.dir("100") / ".lock"
    lock.touch()
    broken = _break(attachment_store, "100", ".lock", how)
    monkeypatch.setenv("KORDOC_BIN", str(kordoc))
    try:
        assert att.run_cli(_corpus({"a": [_item("100"), _item("200")]}), ["convert", "--all"]) == 1
    finally:
        _restore(broken)
    captured = capsys.readouterr()
    assert "error: 100: " in captured.err and ".lock" in captured.err
    assert captured.out.splitlines()[-1] == "converted=1 failed=0 skipped=0 not_fetched=0 source_mismatch=0"
    assert not (attachment_store.dir("100") / "convert.json").exists()
    assert att.read_convert(attachment_store.dir("200"))["status"] == "ok"
    assert (attachment_store.dir("200") / "converted.md").read_text() == "y\n"


@pytest.mark.parametrize("name", ["converted.md", "meta.json"])
@pytest.mark.parametrize("how", UNREADABLE)
def test_cli_status_counts_unreadable_key_as_damaged(attachment_store, capsys, name, how):
    _skip_if_root(how)
    attachment_store.converted("100", "x\n")
    broken = _break(attachment_store, "100", name, how)
    attachment_store.converted("200", "y\n")
    docs = {"a": [_item("100")], "b": [_item("200")]}
    try:
        assert att.run_cli(_corpus(docs), ["status", "--all"]) == 1
    finally:
        _restore(broken)
    captured = capsys.readouterr()
    assert "수집됨: 1\n" in captured.out and "변환됨: 1\n" in captured.out and "손상: 1\n" in captured.out
    assert "100: " in captured.err


def test_cli_status_counts_unconverted_and_failed_conversions(attachment_store, capsys):
    attachment_store.fetched("100")
    attachment_store.convert_failed("200", "timeout")
    docs = {"a": [_item("100"), _item("200")]}
    assert att.run_cli(_corpus(docs), ["status", "--all"]) == 0
    out = capsys.readouterr().out
    assert "수집됨: 2\n" in out and "미변환: 1\n" in out and "변환실패: 1\n" in out
    assert "변환실패:timeout: 1\n" in out


def test_cli_fetch_reports_corrupt_record_and_continues(attachment_store, monkeypatch, capsys):
    attachment_store.write("100", "meta.json", b"{")
    session = FakeSession(FakeResponse(200, PDF))
    monkeypatch.setattr(att, "make_session", lambda: session)
    assert att.run_cli(_corpus({"a": [_item("100"), _item("200")]}), ["fetch", "--all", "--delay", "0"]) == 1
    assert "100: " in capsys.readouterr().err
    assert [url for url, _ in session.requests] == [att.download_url("200")]


def test_cli_convert_reports_corrupt_record_and_continues(attachment_store, kordoc, monkeypatch, capsys):
    attachment_store.fetched("100", b"MODE:ok\nx")
    attachment_store.write("100", "convert.json", b"[]")
    attachment_store.fetched("200", b"MODE:ok\ny")
    monkeypatch.setenv("KORDOC_BIN", str(kordoc))
    assert att.run_cli(_corpus({"a": [_item("100"), _item("200")]}), ["convert", "--all"]) == 1
    assert "100: " in capsys.readouterr().err
    assert (attachment_store.dir("200") / "converted.md").exists()


def _break_key(store, key, how):
    """Make the whole key path unusable: a regular file, or a directory with mode 0."""
    directory = store.dir(key)
    if how == "file":
        for child in directory.iterdir():
            child.unlink()
        directory.rmdir()
        directory.write_text("not a directory")
    else:
        directory.chmod(0)
    return directory


def _restore_key(directory):
    if directory.is_file():
        directory.unlink()
    else:
        directory.chmod(0o755)


KEY_BREAKS = ["file", "no_permission"]


@pytest.mark.parametrize("how", KEY_BREAKS)
@pytest.mark.parametrize("command", ["status", "convert", "fetch"])
def test_cli_reports_unusable_key_path_and_continues(attachment_store, kordoc, monkeypatch, capsys, command, how):
    _skip_if_root(how)
    attachment_store.fetched("100", b"MODE:ok\nx")
    attachment_store.fetched("200", b"MODE:ok\ny")
    broken = _break_key(attachment_store, "100", how)
    session = FakeSession(FakeResponse(200, PDF))
    monkeypatch.setattr(att, "make_session", lambda: session)
    monkeypatch.setenv("KORDOC_BIN", str(kordoc))
    argv = {"status": ["status", "--all"], "convert": ["convert", "--all"],
            "fetch": ["fetch", "--all", "--delay", "0", "--retry-failed"]}[command]
    try:
        assert att.run_cli(_corpus({"a": [_item("100")], "b": [_item("200")]}), argv) == 1
    finally:
        _restore_key(broken)
    captured = capsys.readouterr()
    assert "error: 100: " in captured.err
    last = captured.out.splitlines()[-1] if command != "status" else captured.out
    if command == "status":
        assert "손상: 1\n" in last and "수집됨: 1\n" in last
    elif command == "convert":
        assert last == "converted=1 failed=0 skipped=0 not_fetched=0 source_mismatch=0"
        assert (attachment_store.dir("200") / "converted.md").read_text() == "y\n"
    else:
        assert last == "fetched=0 failed=0 skipped=1"
        assert session.requests == []


def test_cli_status_counts_non_utf8_converted_markdown_as_damaged(attachment_store, capsys):
    record = attachment_store.converted("100", "x\n")
    content = b"\xff\n"
    attachment_store.write("100", "converted.md", content)
    attachment_store.record("100", "convert.json",
                            {**record, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)})
    attachment_store.converted("200", "y\n")
    assert att.run_cli(_corpus({"a": [_item("100"), _item("200")]}), ["status", "--all"]) == 1
    captured = capsys.readouterr()
    assert "손상: 1\n" in captured.out and "변환됨: 1\n" in captured.out and "수집됨: 1\n" in captured.out
    assert "invalid UTF-8" in captured.err


def test_cli_reports_document_that_cannot_be_read_and_continues(attachment_store, capsys):
    def attachments_for(document_id):
        if document_id == "a":
            raise OSError("broken cache file")
        return [_item("200")]

    attachment_store.converted("200", "y\n")
    corpus = att.Corpus("test", lambda: ["a", "b"], attachments_for)
    assert att.run_cli(corpus, ["status", "--all"]) == 1
    captured = capsys.readouterr()
    assert "documents=2 keys=1" in captured.out and "변환됨: 1\n" in captured.out
    assert "error: a: broken cache file" in captured.err


def test_replace_file_removes_temporary_file_when_replace_fails(tmp_path, monkeypatch):
    def fail(source, target):
        raise OSError("replace failed")

    monkeypatch.setattr(att.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        att._replace_file(tmp_path / "meta.json", b"{}")
    assert list(tmp_path.iterdir()) == []


def test_short_body_search_stops_on_cyclic_exception_chain():
    error = ValueError("outer")
    inner = RuntimeError("inner")
    error.__context__ = inner
    inner.__context__ = error
    assert att._is_short_body(error) is False


@pytest.mark.parametrize("code", [126, 127])
def test_kordoc_wrapper_without_its_program_is_not_recorded(code, tmp_path, attachment_store):
    attachment_store.fetched("7")
    wrapper = tmp_path / "kordoc"
    wrapper.write_text(f"#!/bin/sh\nexit {code}\n")
    wrapper.chmod(0o755)
    with pytest.raises(att.AttachmentCacheError, match=f"cannot start kordoc: exit code {code}"):
        att.convert_key(attachment_store.root, "7", kordoc=str(wrapper), converter="kordoc test")
    assert not (attachment_store.dir("7") / "convert.json").exists()


def test_damaged_image_generation_stops_the_conversion(tmp_path):
    stem = ".kordoc.tmp-test"
    images = tmp_path / "stage" / "images" / stem
    images.mkdir(parents=True)
    (images / "image_001.png").write_bytes(b"image")
    output = tmp_path / "stage" / f"{stem}.json"
    output.write_text(json.dumps({"success": True, "markdown": "![image](image_001.png)",
                                  "blocks": [{"type": "image", "text": "image_001.png"}]}))
    generation = tmp_path / "images" / att._image_digest(images)
    generation.mkdir(parents=True)
    (generation / "image_001.png").write_bytes(b"damaged")
    with pytest.raises(att.AttachmentCacheError, match="images differ"):
        att._read_kordoc_output(output, tmp_path)


def test_pending_time_in_the_future_restarts_at_the_current_time(attachment_store, preparation):
    attachment_store.record("7", "fetch_pending.json",
                            {"schema": 1, "first_failed_at": "2030-01-01T00:00:00Z", "reason": "http_500"})
    preparation.results["7"] = "http_500"
    with pytest.raises(att.AttachmentPending):
        att.prepare_attachments(_key_corpus("7"), ["1"], att.PreparationOptions())
    assert att.read_pending(attachment_store.dir("7"))["first_failed_at"] == "2026-12-01T00:00:00Z"


def test_missing_kordoc_executable_is_not_recorded(tmp_path, attachment_store):
    attachment_store.fetched("7")
    with pytest.raises(att.AttachmentCacheError, match="cannot start kordoc"):
        att.convert_key(attachment_store.root, "7", kordoc=str(tmp_path / "no-kordoc"), converter="kordoc test")
    assert not (attachment_store.dir("7") / "convert.json").exists()
