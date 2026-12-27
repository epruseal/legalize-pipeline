"""Hold an ordinance while the source gives HTTP 404 for a revision (#256). The source is fake and the Git repository is real."""

import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import requests

from ordinances import api_client, cache, detail_failure_allowlist, fetch_cache, import_ordinances, update
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401

ABSENT = "<Law>일치하는 자치법규가 없습니다.</Law>"


@pytest.fixture
def site(world, monkeypatch):  # noqa: F811
    """Add faults to the fake source. ``status`` maps a serial to its HTTP status or to a response body."""
    source, serials = world
    source.status = {}
    source.requests = []
    detail = source.request

    def request(url, params, **kwargs):
        source.requests.append(params["MST"])
        fault = source.status.get(params["MST"])
        if isinstance(fault, int):
            response = requests.Response()
            response.status_code = fault
            raise requests.HTTPError(f"{fault} Client Error", response=response)
        answer = detail(url, params, **kwargs)
        if fault:
            answer.content = fault.encode()
        return answer

    search = source.search

    def search_with_links(**kwargs):
        result = search(**kwargs)
        rows = [{**row, "자치법규상세링크": "/DRF/lawService.do?OC=secret-key"} for row in result["ordinances"]]
        return {**result, "ordinances": rows}

    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(fetch_cache, "search_ordinances", search_with_links)
    return source, serials


@pytest.fixture
def period(monkeypatch):
    return lambda dates: monkeypatch.setattr(update, "_date_range", lambda days: dates)


@pytest.fixture
def hold(caplog):
    """Run an update that only holds. The workflow reads its exit code."""
    def run():
        caplog.clear()
        with pytest.raises(SystemExit) as stop:
            update.main()
        assert stop.value.code == 3
        assert "errors=0, missing=0, fetch_errors=0, list_errors=0, not_found=1" in caplog.text
    return run


def held():
    return sorted(row["자치법규일련번호"] for row in cache.load_held_revisions())


def repository():
    return Path(sys.argv[sys.argv.index("--repo") + 1])


@pytest.mark.parametrize("published", [False, True])
def test_404_holds_only_that_ordinance_and_the_next_run_publishes_in_order(site, hold, caplog, published):
    source, serials = site
    if published:
        source.add("10", "A", "가 조례", "20261001")
        update.main()
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    before = serials()
    source.status["20"] = 404
    hold()
    assert f"Hold ordinance ID=A (가 조례): the source gave HTTP 404 for MST=20 since {date.today()}. " in caplog.text
    assert "known_detail_failures.yaml" in caplog.text
    assert serials() == before + ["40"]
    assert cache.load_no_result_serials() == set()
    assert held() == ["20", "30"]

    source.status.clear()
    update.main()
    assert serials() == before + ["40", "20", "30"]
    source.requests.clear()
    update.main()
    assert source.requests == [] and held() == []


def test_held_revision_returns_after_the_search_period(site, hold, period):
    source, serials = site
    source.add("10", "A", "가 조례", "20260901")
    period("20260901~20260911")
    update.main()
    source.add("20", "A", "가 조례", "20261001")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    period("20261001~20261011")
    hold()
    period("20261002~20261012")  # The search finds the ordinance, but the held revision is before the period.
    hold()
    period("20261101~20261111")  # The search finds nothing.
    hold()
    assert serials() == ["10"]
    source.status.clear()
    update.main()
    assert serials() == ["10", "20", "30"]


def test_recovered_revision_returns_when_the_push_failed(site, hold, period):
    """The next run of the workflow has a new checkout without the commits, and the same cache."""
    source, serials = site
    source.add("10", "A", "가 조례", "20260901")
    period("20260901~20260911")
    update.main()
    source.add("20", "A", "가 조례", "20261001")
    source.status["20"] = 404
    period("20261001~20261011")
    hold()
    source.status.clear()
    period("20261101~20261111")
    pushed = repository().with_name("pushed")
    shutil.copytree(repository(), pushed)
    update.main()
    assert serials() == ["10", "20"]
    shutil.rmtree(repository())
    pushed.rename(repository())
    assert serials() == ["10"]
    update.main()
    assert serials() == ["10", "20"]
    assert held() == ["20"]
    update.main()
    assert held() == []


def test_reviewed_404_ends_the_hold(site, hold, monkeypatch):
    """A person adds the serial to known_detail_failures.yaml. Repeated 404s never make an absence."""
    source, serials = site
    source.add("20", "A", "가 조례", "20200101")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    for _ in range(3):
        hold()
    assert serials() == [] and cache.load_no_result_serials() == set()
    monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: {
        "20": {"serial": "20", "expected_error": "404 Client Error", "expires_on": "2999-01-01", "reason": "test"}})
    update.main()
    assert serials() == ["30"]
    update.main()
    assert held() == []


def test_serial_in_the_negative_cache_does_not_hold(site):
    source, serials = site
    source.add("20", "A", "가 조례", "20200101")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    cache.add_no_result_serial("20")
    update.main()
    assert serials() == ["30"]


def test_hold_keeps_the_date_of_the_first_404(site, hold, caplog):
    source, _ = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    rows = cache.load_held_revisions()
    assert [row.get("first_404") for row in rows] == [str(date.today()), None]
    cache.save_held_revisions([{**row, **({"first_404": "2026-01-02"} if "first_404" in row else {})} for row in rows])
    hold()
    assert "MST=20 since 2026-01-02" in caplog.text
    assert [row.get("first_404") for row in cache.load_held_revisions()] == ["2026-01-02", None]
    source.status = {"30": 404}  # Now the source gives the first revision, but not the other one.
    hold()
    assert [row.get("first_404") for row in cache.load_held_revisions()] == [None, str(date.today())]


def test_absence_response_ends_the_hold(site, hold, period, caplog):
    source, serials = site
    source.add("20", "A", "가 조례", "20200101")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    source.status["20"] = ABSENT
    update.main()
    assert cache.load_no_result_serials() == {"20"}
    assert "Recorded ordinance detail ID=A MST=20 as absent" in caplog.text
    assert serials() == ["30"]
    period("20261101~20261111")
    source.requests.clear()
    update.main()
    assert source.requests == [] and held() == []


@pytest.mark.parametrize("known", ["", "negative", "reviewed"])
def test_404_of_a_revision_with_an_original_holds_only_that_ordinance(site, hold, monkeypatch, known):
    """Also when an earlier record says that the source does not give the revision."""
    source, serials = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    cache.put_detail("20", source.request("", {"MST": "20"}).content, historical=True)
    if known == "negative":
        cache.add_no_result_serial("20")
    if known == "reviewed":
        monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: {
            "20": {"serial": "20", "expected_error": "404 Client Error", "expires_on": "2999-01-01", "reason": "test"}})
    source.status["20"] = 404
    hold()
    hold()
    assert serials() == ["40"]
    source.status.clear()
    update.main()
    assert serials() == ["40", "20"]


def test_held_revision_stays_when_another_failure_stops_the_publication(site, period):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    source.status.update({"20": 404, "40": 500})
    with pytest.raises(SystemExit, match="fetch_errors=1, list_errors=0, not_found=1"):
        update.main()
    assert serials() == [] and held() == ["20", "30"]
    source.status.clear()
    source.lost.add("20")  # The history list is incomplete, so #212 holds the ordinance.
    with pytest.raises(SystemExit, match="list_errors=1, not_found=0"):
        update.main()
    assert serials() == ["40"] and held() == ["20", "30"]
    source.lost.clear()
    period("20261101~20261111")
    update.main()
    assert serials() == ["40", "20", "30"]


def test_held_revision_stays_when_its_commit_fails(site, hold, period, monkeypatch):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.status["20"] = 404
    hold()
    source.status.clear()
    period("20261101~20261111")
    with monkeypatch.context() as patch:
        patch.setattr(import_ordinances, "commit_ordinance", lambda *args, **kwargs: False)
        with pytest.raises(SystemExit, match="missing=1"):
            update.main()
    subprocess.run(["git", "-C", str(repository()), "clean", "-qfd"], check=True)
    update.main()
    assert serials() == ["20"]


def test_filtered_run_takes_only_its_own_held_revisions(site, hold, period, monkeypatch):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.status["20"] = 404
    hold()
    source.status.clear()
    source.add("40", "B", "나 조례", "20261010")
    period("20261002~20261012")
    argv = list(sys.argv)
    monkeypatch.setattr(sys, "argv", argv + ["--limit", "1"])
    update.main()
    assert serials() == ["40"] and held() == ["20"]
    source.add("30", "A", "가 조례", "20261011")
    monkeypatch.setattr(sys, "argv", argv + ["--type", "조례"])
    update.main()
    assert serials() == ["40", "20", "30"]
    assert held() == ["20"]  # Only a full run removes the records.


def test_run_without_a_commit_keeps_no_held_revisions(site, hold, monkeypatch):
    source, _ = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    source.status["20"] = 404
    monkeypatch.setattr(sys, "argv", [value for value in sys.argv if value != "--commit"])
    hold()
    assert held() == []
    assert [path.parent.name for path in repository().rglob("본문.md")] == ["나 조례"]


def test_held_record_has_no_api_key(site, hold):
    source, _ = site
    source.add("20", "A", "가 조례", "20261010")
    source.status["20"] = 404
    hold()
    text = (cache.CACHE_DIR / "_held_revisions.json").read_text(encoding="utf-8")
    assert '"20"' in text and "secret-key" not in text


@pytest.fixture
def fetch(site, monkeypatch):
    """Run ordinances.fetch_cache with the rows of the fake source."""
    source, _ = site
    monkeypatch.setattr(cache, "HISTORY_LIST_PATH", cache.CACHE_DIR / "ordinance_history_entries.json")
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda *args, **kwargs: ([dict(row) for row in source.rows], True))
    monkeypatch.setattr(fetch_cache, "ensure_headroom", lambda **kwargs: None)

    def run(*options):
        monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--workers", "1", *options])
        source.requests.clear()
        fetch_cache.main()
    return source, run


@pytest.mark.parametrize("options", [[], ["--history"]])
def test_fetch_cache_tries_a_404_again_and_fails_the_run(fetch, options):
    source, run = fetch
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    source.status["20"] = 404
    with pytest.raises(SystemExit, match="HTTP 404: not_found=1"):
        run(*options)
    assert source.requests == ["20", "40", "20"]  # The recovery pass tries it again.
    assert cache.get_detail("40", historical=True)
    assert cache.load_no_result_serials() == set()
    source.status.clear()
    run(*options)
    assert source.requests == ["20"]
    assert cache.get_detail("20", historical=True)


@pytest.mark.parametrize("second, message", [
    (None, None), (ABSENT, None), (500, "ordinance detail fetch failed: errors=1")])
def test_recovery_pass_decides_the_result_of_a_404(fetch, monkeypatch, second, message):
    source, run = fetch
    source.add("20", "A", "가 조례", "20261010")
    source.status["20"] = 404
    request = api_client._request

    def change_after_the_first(*args, **kwargs):
        try:
            return request(*args, **kwargs)
        finally:
            source.status["20"] = second

    monkeypatch.setattr(api_client, "_request", change_after_the_first)
    if message:
        with pytest.raises(SystemExit, match=message):
            run("--history")
    else:
        run("--history")
    assert cache.load_no_result_serials() == ({"20"} if second == ABSENT else set())
    assert (cache.get_detail("20", historical=True) is not None) == (second is None)


def test_full_fetch_does_not_try_the_negative_cache_again(fetch):
    source, run = fetch
    source.add("20", "A", "가 조례", "20261010")
    cache.add_no_result_serial("20")
    run("--history")
    assert source.requests == []
