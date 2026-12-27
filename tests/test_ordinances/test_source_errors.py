"""Exercise the real HTTP, detail cache and history batch paths with synthetic serials."""

import subprocess
import sys

import pytest
import requests

from core.quota_run import QuotaError
from ordinances import api_client, cache, fetch_cache, source_errors


def entry(serial, identity="10", date="20041201", kind="일부개정"):
    return {"자치법규일련번호": serial, "자치법규ID": identity, "지자체기관명": "테스트군",
            "자치법규종류": "규칙", "공포일자": date, "제개정구분명": kind}


OLD = entry("123456")
CURRENT = entry("123457", date="20060322")
CONTROL = entry("234567", "20")


def page(serial="123456", code="0x0"):
    return f"""<!DOCTYPE html><html xmlns="http://www.w3.org/1999/xhtml">
<head><title>Error</title><script>
alert("언마샬링 중 에러 발생 : javax.xml.bind.UnmarshalException
 - with linked exception:
[org.xml.sax.SAXParseException; systemId: file:/SERVER/ORDIN/OrdinInfo/123000/{serial}_KO.xml; lineNumber: 397; columnNumber: 35; An invalid XML character (Unicode: {code}) was found in the CDATA section.]");
history.back();
</script></head><body></body></html>""".encode()


def detail(row, text="제1조 원문"):
    return ("<LawService>" + "".join(f"<{k}>{v}</{k}>" for k, v in row.items())
            + f"<조><조문번호>1</조문번호><조내용>{text}</조내용></조></LawService>").encode()


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = body
    return result


@pytest.fixture
def batch(tmp_path, monkeypatch):
    for name, value in {"CACHE_DIR": tmp_path, "HISTORY_DIR": tmp_path / "history",
                        "HISTORY_LIST_PATH": tmp_path / "history.json"}.items():
        monkeypatch.setattr(cache, name, value)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda row: None)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_client, "MAX_RETRIES", 1)
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(api_client._throttle, "wait", lambda: None)
    monkeypatch.setattr(source_errors, "published_serials", lambda repo: {"123457"})
    history = [OLD, CURRENT, CONTROL]
    current = [CURRENT, CONTROL]
    replies = {"123456": page(), "123457": detail(CURRENT), "234567": detail(CONTROL)}
    calls = []

    def get(url, params, **kwargs):
        if url.endswith("lawSearch.do"):
            rows = history if params["nw"] == "2" else current
            payload = "".join(detail(row).decode().replace("LawService", "ordin") for row in rows)
            return response(f"<LawSearch><totalCnt>{len(rows)}</totalCnt><page>1</page>{payload}</LawSearch>".encode())
        key = params.get("MST") or "ID:" + params["ID"]
        calls.append(key)
        body = replies[key]
        if isinstance(body, list):
            body = body.pop(0)
        return body if isinstance(body, requests.Response) else response(body)

    monkeypatch.setattr("core.http.requests.get", get)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--history", "--workers", "1",
                                         "--skip-quota-check", "--max-new-details", "1", *args])
        fetch_cache.main()

    return run, history, current, replies, calls


@pytest.mark.parametrize("code", ["0x0", "0x5", "0x8", "0xb", "0x19"])
def test_unpublished_history_is_retried_and_raw_recovery_is_preserved(batch, code):
    run, _, _, replies, calls = batch
    replies["123456"] = page(code=code)
    cache.put_detail("10", detail(CURRENT))
    run()
    assert calls.count("123456") == 2
    assert "234567" in calls and "123457" in calls
    assert cache.get_detail("10") == detail(CURRENT)
    assert cache.get_detail("123456", historical=True) is None
    assert cache.get_detail("234567", historical=True) is None
    assert not cache.load_no_result_serials()
    saved = cache.load_unresolved()
    assert set(saved) == {"123456"}
    assert saved["123456"]["sha256"] and saved["123456"]["checked_at"]
    raw = detail(OLD, "제1조  공백 보존&#10;")
    replies["123456"] = raw
    run()
    assert calls.count("123456") == 3
    assert cache.get_detail("123456", historical=True) == raw
    assert cache.load_unresolved() == {}


@pytest.mark.parametrize("wrong", [b"<html>Maintenance</html>", page("111111"), page(code="0x20"),
                                   page(code="0xa"), page()[:-24], page().replace(b"<body>", b"<body>other"),
                                   page().replace(b"CDATA", b"text"), b"<broken"])
def test_other_errors_do_not_qualify(batch, wrong):
    run, _, _, replies, _ = batch
    replies["123456"] = wrong
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved()


@pytest.mark.parametrize("second", [page(code="0x1"), response(page(), 500), response(page(), 429)])
def test_changed_responses_fail(batch, second):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), second] * 2
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved()


def test_transient_page_followed_by_success(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), detail(OLD)]
    run()
    assert cache.get_detail("123456", historical=True) == detail(OLD)
    assert not cache.load_unresolved()


def test_empty_body_after_cdata_error_is_not_a_recovery(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), detail(OLD, "")] * 2
    with pytest.raises(SystemExit):
        run()
    assert cache.get_detail("123456", historical=True) is None
    assert not cache.load_unresolved()


@pytest.mark.parametrize("case", ["current", "published", "repeal", "no_control", "bad_control", "empty_current",
                                  "deferred", "missing_successor", "wrong_id", "empty_control"])
def test_unverified_history_remains_blocking(batch, monkeypatch, case):
    run, history, current, replies, _ = batch
    if case == "current":
        current.append(OLD)
    if case == "published":
        monkeypatch.setattr(source_errors, "published_serials", lambda repo: {"123456"})
    if case == "repeal":
        history[0] = dict(OLD, 제개정구분명="폐지")
    if case == "no_control":
        history.remove(CONTROL)
    if case == "bad_control":
        replies["234567"] = detail(CURRENT)
    if case == "empty_current":
        current.clear()
    if case == "deferred":
        monkeypatch.setattr(fetch_cache.deferred_revisions, "load_entries", lambda: {"123456": OLD})
    if case == "missing_successor":
        replies["123457"] = page("123457")
    if case == "wrong_id":
        replies["123457"] = detail(dict(CURRENT, 자치법규ID="0"))
    if case == "empty_control":
        replies["234567"] = detail(CONTROL, "")
    with pytest.raises((SystemExit, RuntimeError)):
        run()
    assert not cache.load_unresolved() and not cache.load_no_result_serials()


@pytest.mark.parametrize("args", [("--limit", "1"), ("--org", "6110000"), ("--type", "규칙"), ("--skip-list",)])
def test_filtered_or_stale_history_cannot_defer(batch, args):
    run, history, _, _, _ = batch
    cache.put_history_entries(history)
    with pytest.raises(SystemExit):
        run(*args)
    assert not cache.load_unresolved()


@pytest.mark.parametrize("bad", [detail(CURRENT), detail(dict(OLD, 공포일자="20260101")), detail(OLD, ""),
                                 response(b"", 404), "<Law>일치하는 자치법규가 없습니다.</Law>".encode()])
def test_bad_retry_is_not_promoted_or_negative_cached(batch, bad):
    run, _, _, replies, _ = batch
    run()
    prior = cache.load_unresolved()
    replies["123456"] = bad
    with pytest.raises(SystemExit):
        run()
    assert cache.load_unresolved() == prior and not cache.load_no_result_serials()
    assert cache.get_detail("123456", historical=True) is None


def test_publication_refresh_preserves_cached_bytes_and_fails(batch):
    cache.put_detail("123456", b"original", historical=True)
    result = fetch_cache.fetch_details([OLD], workers=1, refresh_cached=True)
    assert result.snapshot() == (0, 0, 1)
    assert cache.get_detail("123456", historical=True) == b"original"
    assert not cache.load_no_result_serials() and not cache.load_unresolved()


@pytest.mark.parametrize("same_day_repeal", [True, False])
def test_inactive_revision_requires_live_absence_and_independent_control(batch, same_day_repeal):
    run, history, current, replies, calls = batch
    history.remove(CURRENT)
    current.remove(CURRENT)
    history.remove(CONTROL)
    history.extend([dict(CONTROL, 공포일자="00000000", 자치법규일련번호="987654"),
                    dict(CONTROL, 공포일자="20050101")])
    replies["234567"] = detail(history[-1])
    replies["ID:10"] = "<Law>일치하는 자치법규가 없습니다.</Law>".encode()
    if same_day_repeal:
        repeal = entry("222222", kind="폐지")
        history.append(repeal)
        replies["222222"] = detail(repeal, "")
    run()
    assert set(cache.load_unresolved()) == {"123456"}
    assert "ID:10" in calls and "234567" in calls
    assert ("222222" in calls) == same_day_repeal
    assert not cache.load_no_result_serials()


def test_disappeared_current_listing_is_not_proof_of_inactivity(batch):
    run, history, current, replies, _ = batch
    history.remove(CURRENT)
    current.remove(CURRENT)
    replies["ID:10"] = detail(CURRENT)
    with pytest.raises(RuntimeError, match="Unexpected current"):
        run()
    assert not cache.load_unresolved()


def test_later_repeal_needs_matching_live_status(batch):
    run, history, current, replies, _ = batch
    current.remove(CURRENT)
    history[1] = dict(CURRENT, 제개정구분명="폐지")
    with pytest.raises(RuntimeError, match="repeal"):
        run()
    replies["123457"] = detail(history[1], "")
    run()
    assert set(cache.load_unresolved()) == {"123456"}


def test_changed_inventory_cannot_drop_unresolved_or_use_another_id(batch):
    run, history, _, _, _ = batch
    run()
    before = cache.load_unresolved()
    history[0] = dict(OLD, 자치법규ID="123")
    with pytest.raises(RuntimeError, match="missing or changed"):
        run()
    history.remove(history[0])
    with pytest.raises(RuntimeError, match="missing or changed"):
        run()
    assert cache.load_unresolved() == before


def test_prior_recovery_in_a_different_fetch_is_revalidated(batch):
    run, _, _, _, calls = batch
    run()
    cache.put_detail("123456", detail(CURRENT), historical=True)
    with pytest.raises(RuntimeError, match="history listing"):
        run()
    cache.put_detail("123456", detail(OLD), historical=True)
    run()
    assert not cache.load_unresolved() and calls.count("123456") == 2


def test_missing_or_shallow_publication_history_cannot_approve(monkeypatch, tmp_path):
    monkeypatch.setattr(source_errors.subprocess, "check_output", lambda *a, **kw: "true\n")
    with pytest.raises(RuntimeError, match="Full published"):
        source_errors.published_serials(tmp_path)
    monkeypatch.setattr(source_errors.subprocess, "check_output", lambda *a, **kw: "false\n")
    with pytest.raises(RuntimeError, match="Could not read"):
        source_errors.published_serials(tmp_path)


def test_published_serials_come_from_the_full_git_history(tmp_path):
    repo = tmp_path / "repo"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", repo], check=True)
    for serial in ("123456", "123457"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", f"x\n\n자치법규ID: 10\n자치법규일련번호: {serial}"],
                       cwd=repo, check=True)
    assert source_errors.published_serials(repo) == {"123456", "123457"}
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", tmp_path / "shallow"], check=True)
    with pytest.raises(RuntimeError, match="Full published"):
        source_errors.published_serials(tmp_path / "shallow")


@pytest.mark.parametrize("rows", [[OLD], [OLD, {**CONTROL, "자치법규일련번호": ""}]])
def test_incomplete_inventory_does_not_replace_existing_list(batch, monkeypatch, rows):
    run, _, _, _, _ = batch
    cache.put_history_entries([CONTROL])
    monkeypatch.setattr(fetch_cache, "search_ordinances", lambda **kw: {
        "totalCnt": 2, "page": 1, "ordinances": rows,
    })
    with pytest.raises(RuntimeError, match="Incomplete"):
        run()
    assert cache.get_history_entries() == [CONTROL]


def test_unrelated_failure_cannot_be_hidden_by_a_verified_response(batch):
    run, _, _, replies, calls = batch
    replies["123457"] = b"<html>maintenance</html>"
    with pytest.raises(SystemExit, match="errors=1"):
        run("--max-new-details", "2")
    assert calls.count("123456") == 2 and calls.count("123457") == 4
    assert not cache.load_unresolved()


def test_small_batches_rotate_retries_and_include_new_work():
    pending = {"123456": {"checked_at": "2026-12-02"}, "123457": {"checked_at": "2026-12-01"}}
    rows = [OLD, CURRENT, CONTROL]
    assert source_errors.select_batch(rows, pending, 2) == [CURRENT, CONTROL]
    assert source_errors.select_batch(rows, pending, 0) == []


def test_single_slot_retry_cannot_starve_new_work(batch):
    run, _, _, _, calls = batch
    run()
    run()
    assert calls.count("123456") == 4
    run()
    assert calls.count("123456") == 4
    assert cache.get_detail("123457", historical=True) == detail(CURRENT)
    run()
    assert calls.count("123456") == 6


@pytest.mark.parametrize("second", [response(b"", 404), "<Law>일치하는 자치법규가 없습니다.</Law>".encode()])
def test_changed_absence_after_error_does_not_create_permanent_skip(batch, second):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), second] * 2
    with pytest.raises(SystemExit):
        run()
    assert not cache.load_unresolved() and not cache.load_no_result_serials()


def test_nul_in_verification_and_recovery_originals_is_kept(batch):
    """#3: strip NUL only for the parser. The cache keeps the response bytes."""
    run, _, _, replies, _ = batch
    def with_nul(row):
        return detail(row, "<![CDATA[제1조\0 원문\0]]>")
    replies["123457"] = with_nul(CURRENT)
    replies["234567"] = with_nul(CONTROL)
    run()
    assert set(cache.load_unresolved()) == {"123456"}
    replies["123456"] = with_nul(OLD)
    run()
    assert cache.get_detail("123456", historical=True) == with_nul(OLD)
    assert cache.load_unresolved() == {}


@pytest.mark.parametrize("known", ["unresolved", "no_result", "listed", "deferred"])
def test_known_missing_revision_is_not_a_control(batch, monkeypatch, known):
    run, history, _, _, calls = batch
    broken = entry("345678", "30")  # Same agency and day as OLD, so it is the first choice.
    history.insert(0, broken)
    if known == "unresolved":
        cache.save_unresolved({"345678": {"id": "30", "checked_at": "2026-12-23"}})
        monkeypatch.setattr(source_errors, "select_batch", lambda rows, pending, limit: [OLD])
    elif known == "no_result":
        cache.add_no_result_serial("345678")
    elif known == "deferred":
        monkeypatch.setattr(fetch_cache.deferred_revisions, "load_entries", lambda: {"345678": broken})
        monkeypatch.setattr(source_errors, "select_batch", lambda rows, pending, limit: [OLD])
    else:
        monkeypatch.setattr(fetch_cache.detail_failure_allowlist, "is_listed", lambda serial: serial == "345678")
    run()
    assert "345678" not in calls and "234567" in calls
    assert "123456" in cache.load_unresolved()


@pytest.mark.parametrize("recovery", ["before", "this_run"])
def test_recovered_revision_is_a_control_again(batch, monkeypatch, recovery):
    """The recovered revision is the only control, and its old record is still in the file."""
    run, history, _, replies, calls = batch
    history.remove(CONTROL)
    history.append(recovered := entry("345678", "30"))
    replies["345678"] = detail(recovered)
    cache.save_unresolved({"345678": {"id": "30", "checked_at": "2026-12-22"}})
    if recovery == "before":
        cache.put_detail("345678", detail(recovered), historical=True)
    else:
        monkeypatch.setattr(source_errors, "select_batch", lambda rows, pending, limit: [recovered, OLD])
    run()
    assert "345678" in calls
    assert set(cache.load_unresolved()) == {"123456"}


def test_no_result_record_does_not_block_a_cached_control(batch):
    run, _, _, _, _ = batch
    cache.add_no_result_serial("234567")
    cache.put_detail("234567", detail(CONTROL), historical=True)
    run()
    assert set(cache.load_unresolved()) == {"123456"}


def test_two_cdata_errors_on_one_day_in_separate_batches(batch):
    """868775 and 1039553 have the same agency and day, and different IDs (#156)."""
    run, history, _, replies, calls = batch
    first = dict(OLD, 자치법규일련번호="868775", 자치법규ID="2129864")
    second = dict(OLD, 자치법규일련번호="1039553", 자치법규ID="2129400")
    later = [dict(row, 자치법규일련번호=serial, 공포일자="20110121")
             for row, serial in ((first, "864602"), (second, "1041795"))]
    history[:] = [first, second, *later, CONTROL]
    replies.update({"868775": page("868775"), "1039553": page("1039553")})
    replies.update({row["자치법규일련번호"]: detail(row) for row in later})
    run()
    assert set(cache.load_unresolved()) == {"868775"}
    assert calls.count("1039553") == 2 and "234567" in calls
    run("--max-new-details", "5")
    assert set(cache.load_unresolved()) == {"868775", "1039553"}


def test_control_without_a_body_is_not_used(batch):
    run, history, _, replies, calls = batch
    history.insert(0, empty := entry("345678", "30"))
    replies["345678"] = detail(empty, "")
    cache.put_detail("345678", detail(empty, ""), historical=True)
    run()
    assert "345678" in calls and "234567" in calls
    assert set(cache.load_unresolved()) == {"123456"}


NO_RESULT_XML = "<Law>일치하는 자치법규가 없습니다.</Law>".encode()


@pytest.mark.parametrize("replies_in_run", [
    [page(), response(b"", 404), response(b"", 404)],
    [page(), NO_RESULT_XML, NO_RESULT_XML],
    [page(), response(page(), 500), response(b"", 404)],
    [response(b"", 500), page(), response(b"", 404)],
    [response(b"", 500), page(), NO_RESULT_XML],
    [response(page(), 500), response(b"", 404), response(b"", 404)],
    [response(page(), 500), NO_RESULT_XML, NO_RESULT_XML],
    [response(page(), 404), response(b"", 404)],
    [response(page(), 429), response(b"", 404), response(b"", 404)],
    [response(page(), 429), NO_RESULT_XML, NO_RESULT_XML],
])
def test_absence_after_an_error_page_is_never_recorded(batch, monkeypatch, replies_in_run):
    run, _, _, replies, calls = batch
    replies["123456"] = list(replies_in_run)
    with pytest.raises(SystemExit, match="errors=1"):
        run()
    assert calls.count("123456") == len(replies_in_run)
    assert not cache.load_no_result_serials() and not cache.load_unresolved()
    assert cache.get_detail("123456", historical=True) is None
    # The next run accepts a valid original.
    replies["123456"] = detail(OLD)
    run()
    assert cache.get_detail("123456", historical=True) == detail(OLD)


@pytest.mark.parametrize("first", [page(), response(page(), 500), response(page(), 429)],
                         ids=["page_200", "page_500", "page_429"])
@pytest.mark.parametrize("wrong", [dict(OLD, 공포일자="20260101"), dict(OLD, 제개정구분명="폐지")], ids=["day", "repeal"])
def test_original_right_after_an_error_page_must_match_the_listing(batch, first, wrong):
    """The first fetch has no record of the revision, so only this request saw the error page."""
    run, _, _, replies, _ = batch
    replies["123456"] = [first, detail(wrong), detail(wrong)]
    with pytest.raises(SystemExit, match="errors=1"):
        run()
    assert cache.get_detail("123456", historical=True) is None
    replies["123456"] = [first, detail(OLD)]
    run()
    assert cache.get_detail("123456", historical=True) == detail(OLD)


def test_absence_without_an_error_page_is_recorded_after_one_request(batch):
    run, _, _, replies, calls = batch
    replies["123456"] = NO_RESULT_XML
    run()
    assert calls.count("123456") == 1 and cache.load_no_result_serials() == {"123456"}


def test_404_without_an_error_page_is_not_an_absence(batch):
    """The source also sends a 404 for a revision that it has (#256)."""
    run, _, _, replies, calls = batch
    replies["123456"] = response(b"", 404)
    with pytest.raises(SystemExit, match="HTTP 404: not_found=1"):
        run()
    assert calls.count("123456") == 2 and not cache.load_no_result_serials()


def test_absence_in_a_later_run_of_the_same_process_is_recorded(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [page(), response(b"", 404), response(b"", 404)]
    with pytest.raises(SystemExit):
        run()
    replies["123456"] = NO_RESULT_XML
    run()
    assert cache.load_no_result_serials() == {"123456"}


def test_transient_error_before_the_error_pages_does_not_block_the_record(batch):
    run, _, _, replies, _ = batch
    replies["123456"] = [response(b"", 500), page(), page(), page()]
    run()
    assert set(cache.load_unresolved()) == {"123456"}


def test_successor_with_a_conflicting_id_is_not_a_control(batch):
    """The history lists the serial of the successor under another ID, as the only control."""
    run, history, _, _, _ = batch
    history[:] = [OLD, dict(CONTROL, 자치법규일련번호=CURRENT["자치법규일련번호"])]
    with pytest.raises(RuntimeError, match="No independent control"):
        run()
    assert not cache.load_unresolved()


def test_successor_that_failed_in_this_run_is_not_a_successor(batch, monkeypatch):
    _, _, _, replies, _ = batch
    # The later repeal recovers before the verification, so only the error record of this run blocks it.
    later = entry("123457", date="20060322", kind="폐지")
    replies.update({"ID:10": NO_RESULT_XML, "123457": detail(later)})
    monkeypatch.setattr(source_errors, "published_serials", lambda repo: {"234567"})
    history, current = [OLD, later, CONTROL], [CONTROL]
    assert set(source_errors.verify({"123456": "a"}, history, current, None, lambda: None)) == {"123456"}
    with pytest.raises(RuntimeError, match="No verified successor to ordinance 123456"):
        source_errors.verify({"123456": "a", "123457": "b"}, history, current, None, lambda: None)


def test_listed_failure_after_an_error_page_stays_an_error(batch, monkeypatch):
    _, _, _, replies, _ = batch
    replies["123456"] = response(b"", 500)
    monkeypatch.setattr(fetch_cache.detail_failure_allowlist, "accepted_entry", lambda serial, exc: {"reason": "test"})
    stats = fetch_cache.fetch_details([OLD], workers=1, unsettled=set()).snapshot_all()
    assert (stats.get("known_failures", 0), stats["errors"]) == (1, 0)
    stats = fetch_cache.fetch_details([OLD], workers=1, unsettled={"123456"}).snapshot_all()
    assert (stats.get("known_failures", 0), stats["errors"]) == (0, 1)


def test_unresolved_record_wins_over_an_old_absence_record(batch):
    cache.add_no_result_serial("123456")
    assert fetch_cache.missing_detail_entries([OLD]) == []
    cache.save_unresolved({"123456": {"id": "10", "checked_at": "2026-12-23"}})
    assert fetch_cache.missing_detail_entries([OLD]) == [OLD]


@pytest.mark.parametrize("gone", [response(b"", 404), NO_RESULT_XML, response(b"", 500), b"<broken",
                                  b'<?xml version="1.0" encoding="x-invalid"?><LawService/>',
                                  b'<?xml version="1.0" encoding="x-invalid"?><html/>',
                                  [page("345678"), detail(entry("345678", "30"), "")]],
                         ids=["404", "no_result", "500", "malformed", "unknown_encoding", "unknown_encoding_html",
                              "page_then_empty"])
def test_bad_first_control_does_not_block_the_next_one(batch, gone):
    run, history, _, replies, calls = batch
    history.insert(0, entry("345678", "30"))
    replies["345678"] = gone
    cache.put_detail("345678", detail(entry("345678", "30")), historical=True)
    run()
    assert "345678" in calls and "234567" in calls
    assert set(cache.load_unresolved()) == {"123456"} and not cache.load_no_result_serials()


@pytest.mark.parametrize("body", [
    "<LawService><result>실패 synthetic-secret</result><msg>/lawService.do?OC=synthetic-secret</msg></LawService>",
    detail(entry("345678", "/lawService.do?OC=synthetic-secret")).decode(),
    detail(entry("/lawService.do?OC=synthetic-secret", "30")).decode(),
], ids=["failure", "id", "serial"])
def test_source_text_with_the_key_is_not_logged(batch, monkeypatch, caplog, body):
    run, history, _, replies, _ = batch
    monkeypatch.setattr(api_client, "LAW_API_KEY", "synthetic-secret")
    history.insert(0, entry("345678", "30"))
    cache.put_detail("345678", detail(history[0]), historical=True)
    replies["345678"] = body.encode()
    run()
    assert "Cannot use ordinance MST=345678 as a control" in caplog.text
    assert "OC=***" in caplog.text and "synthetic-secret" not in caplog.text


def test_quota_stop_during_a_control_is_not_a_bad_control(batch, monkeypatch):
    run, _, _, _, _ = batch
    real = source_errors.live_detail

    def live(identity, *, mst="", **kwargs):
        if mst == "234567":
            raise QuotaError("quota")
        return real(identity, mst=mst, **kwargs)

    monkeypatch.setattr(source_errors, "live_detail", live)
    with pytest.raises(QuotaError):
        run()
    assert not cache.load_unresolved()


@pytest.mark.parametrize("case", ["row_missing_on_day", "versions_without_repeal", "current_on_same_day",
                                  "current_without_id"])
def test_incomplete_evidence_blocks_the_record(batch, monkeypatch, case):
    run, history, current, replies, _ = batch
    if case == "current_on_same_day":
        history[1] = current[0] = dict(CURRENT, 공포일자=OLD["공포일자"])
        replies["123457"] = detail(current[0])
    elif case == "current_without_id":
        current[1] = dict(CONTROL, 자치법규ID="")
    else:
        history.remove(CURRENT)
        current.remove(CURRENT)
        replies["ID:10"] = NO_RESULT_XML
        if case == "versions_without_repeal":
            history.append(dict(OLD, 자치법규일련번호="123400", 공포일자="20010101"))
        else:
            monkeypatch.setattr(source_errors, "search_ordinances", lambda **kw: {
                "totalCnt": 1, "page": 1, "ordinances": [dict(OLD, 지자체기관명="다른군")]})
    with pytest.raises(RuntimeError):
        run()
    assert not cache.load_unresolved()


def test_verification_reads_the_given_repository(batch, monkeypatch, tmp_path):
    run, _, _, _, _ = batch
    seen = []
    monkeypatch.setattr(source_errors, "published_serials", lambda repo: seen.append(repo) or {"123457"})
    run("--published-repo", str(tmp_path / "published"))
    assert seen == [tmp_path / "published"]


def test_partial_fetch_records_the_source_error_as_a_failure(batch, monkeypatch):
    ledger = []
    monkeypatch.setattr(fetch_cache, "append_failure", ledger.append)
    result = fetch_cache.fetch_details([OLD], workers=1)
    assert result.snapshot() == (0, 0, 1)
    assert ledger == [{"자치법규ID": "10", "자치법규일련번호": "123456", "reason": "detail_fetch_failed"}]
    assert not cache.load_unresolved()
