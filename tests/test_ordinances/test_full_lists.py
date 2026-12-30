"""Publish the late revisions and the repeals of the full source lists (#268, #269, #270). The source is fake."""

import os
import re
import shutil
import signal
import subprocess
import sys

import pytest
import requests

from core.publication import read_head_documents
from ordinances import cache, detail_failure_allowlist, fetch_cache, full_lists, update
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_not_found import ABSENT, held, period, repository, site  # noqa: F401


@pytest.fixture
def late(site, period, caplog, monkeypatch):  # noqa: F811
    """Publish revision 10 of A. Then the search period is one month later. Z keeps the current list from being empty."""
    source, serials = site
    source.add("10", "A", "가 조례", "20260901")
    source.add("1", "Z", "하 조례", "20260901")
    period("20260901~20260911")
    update.main()
    period("20261001~20261011")
    caplog.set_level("INFO")
    argv = list(sys.argv)

    def run(*options, code=0, **expected):
        """Run an update. Compare the exit code and the given statistics. Return the new serials in order."""
        before = serials()
        caplog.clear()
        source.requests.clear()
        source.searches.clear()
        monkeypatch.setattr(sys, "argv", [*argv, *options])
        try:
            update.main()
            status = 0
        except SystemExit as stop:
            status = stop.code if isinstance(stop.code, int) else 1
        assert status == code, caplog.text
        text = re.search(r"ordinance update done: (\{.*\})", caplog.text)[1]
        stats = {name: int(count) for name, count in re.findall(r"'(\w+)': (\d+)", text)}
        names = ("list_errors", "held", "dropped", "missing", "late_limited", "repeals_limited", "repeals_changed",
                 "moved", "moved_held", "renamed_held")
        assert {name: stats[name] for name in names if stats.get(name)} == expected
        after = serials()
        assert after[:len(before)] == before
        return after[len(before):]
    return source, run


def documents():
    """Return the names of the documents, without the document of Z."""
    names = sorted(path.parent.name for path in repository().rglob("본문.md"))
    names.remove("하 조례")
    return names


def older_row(source, position, serial, day, **fields):
    source.rows.insert(position, {**source.rows[0], "자치법규일련번호": serial, "공포일자": day, **fields})


# The late revisions


def test_late_current_revision_is_published_once(late):
    """The date search does not find it. A second run has nothing to do."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    assert run() == ["20"]
    assert set(source.searches) == {"current", "history"}  # No search for each name.
    assert run() == [] and source.requests == []


def test_late_revision_is_published_before_the_newer_one(late):
    """The run took only revision 30 before #270, and only a rebuild could add revision 20."""
    source, run = late
    older_row(source, 0, "5", "20200101")  # It is older than the publication, and the baseline omits it.
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    assert run() == ["20", "30", "40"]
    assert run() == []


def test_new_ordinance_with_old_revisions(late):
    source, run = late
    source.add("20", "B", "나 조례", "20200101")
    source.add("21", "B", "나 조례 (새 이름)", "20200102")
    assert run() == ["20", "21"]
    assert documents() == ["가 조례", "나 조례 (새 이름)"]


@pytest.mark.parametrize("serial, expected", [("9", []), ("100", ["100"])])
def test_same_day_uses_the_numeric_serial(late, serial, expected):
    source, run = late
    source.add(serial, "A", "가 조례", "20260901")
    assert run() == expected


@pytest.mark.parametrize("kind", ["일부개정", "폐지"])
@pytest.mark.parametrize("day", ["20261001", "20261011"])
def test_unpublished_older_revision_of_the_search_period_is_reported(late, day, kind):
    source, run = late
    source.add("30", "A", "가 조례", "20261011")
    assert run() == ["30"]
    older_row(source, 0, "20", day, 제개정구분명=kind)
    assert run(code=3, dropped=1) == []


def test_revision_after_the_search_period_waits(late, period):  # noqa: F811
    source, run = late
    source.add("20", "A", "가 조례", "20261012")
    assert run() == []
    period("20261002~20261012")
    assert run() == ["20"]


@pytest.mark.parametrize("commit_day", ["2026-08-01", "2026-12-01"])
@pytest.mark.parametrize("issued, expected", [("20260815", []), ("20260920", ["20"])])
def test_date_of_the_document_decides(late, commit_day, issued, expected):
    """An old commit has no date line, and its own date differs from the date of the document."""
    source, run = late
    subprocess.run(["git", "-C", str(repository()), "commit", "-q", "--amend", f"--date={commit_day}T12:00:00+09:00",
                    "-m", "가 조례\n\n자치법규ID: A\n자치법규일련번호: 10"], check=True)
    assert update._committed_metadata(repository())[1]["A"] == (commit_day, 10)
    source.add("20", "A", "가 조례", issued)
    assert run() == expected


def test_type_without_storage_is_not_a_candidate(late):
    source, run = late
    source.add("20", "B", "나 고시", "20200101")
    source.rows[-1]["자치법규종류"] = "기타"
    assert run("--max-late", "0") == [] and source.requests == []


def test_recorded_revision_does_not_stop_the_others(late, monkeypatch):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20260921")
    source.status["20"] = 404
    assert run(code=3, held=1) == [] and held() == ["20", "30"]
    monkeypatch.setattr(detail_failure_allowlist, "is_listed", lambda serial, today=None: serial == "20")
    assert run() == ["30"]
    assert run() == [] and held() == []


def test_absent_detail_is_asked_once_and_does_not_use_the_limit(late, caplog):
    """The source lists the revisions, but it does not have their details."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "B", "나 조례", "20200101")
    source.status.update({"20": ABSENT, "30": ABSENT})
    assert run() == [] and sorted(source.requests) == ["20", "30"]
    assert "Recorded ordinance detail ID=B MST=30 as absent" in caplog.text
    for _ in range(2):
        assert run("--max-late", "0") == [] and source.requests == []
        assert "Skipped 2 late ordinance revisions, because the source has no detail: MST=" in caplog.text


@pytest.mark.parametrize("count, end", [(10, "109"), (11, "109, ...")])
def test_daily_log_shows_the_full_number_and_only_the_first_serials(late, caplog, count, end):
    source, run = late
    add_ordinances(source, count)
    for serial in range(100, 100 + count):
        cache.add_no_result_serial(str(serial))
    assert run() == []
    first = ", ".join(str(serial) for serial in range(100, 109))
    assert f"Skipped {count} late ordinance revisions, because the source has no detail: MST={first}, {end}" in caplog.messages


def test_detail_with_an_earlier_date_than_the_list_does_not_fail_the_run(late, caplog):
    """The list puts revision 20 after the publication, but its detail does not. The source can correct the detail."""
    source, run = late
    source.add("20", "A", "가 조례", "20260815")
    source.status["20"] = source.request("", {"MST": "20"}).content.decode()
    source.rows[-1]["공포일자"] = "20260920"
    for _ in range(2):
        assert run() == [] and source.requests == ["20"]
        assert "Skipped 1 late ordinance revisions, because their details have an earlier date than the list" in caplog.text
        assert "'late_older': 1" in caplog.text
    source.status.clear()
    source.add("30", "A", "가 조례", "20260921")
    assert run() == ["20", "30"]


def test_old_detail_in_the_cache_does_not_let_the_newer_revision_pass(late):
    """An earlier run or the full fetch stored the detail, and then the source corrected its date."""
    source, run = late
    source.add("20", "A", "가 조례", "20260815")
    cache.put_detail("20", source.request("", {"MST": "20"}).content, historical=True)
    source.rows[-1]["공포일자"] = "20260920"
    source.add("30", "A", "가 조례", "20261010")
    assert run() == ["20", "30"]


def test_failed_detail_of_a_late_revision_holds_only_its_ordinance(late):
    """The newer revision waits for it, and the next run publishes both in order."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    source.status["20"] = 500
    assert run(code=3, held=1) == ["40"] and held() == ["20", "30"]
    assert run(code=3, held=1) == []
    source.status.clear()
    assert run() == ["20", "30"]


def test_failed_detail_of_the_search_period_stops_the_run(late):
    source, run = late
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20260920")
    source.status["20"] = 500
    assert run(code=1, missing=2) == []


@pytest.mark.parametrize("status, count, code", [(500, 10, 3), (500, 11, 1), (404, 11, 3)])
def test_many_failed_details_stop_the_run(late, caplog, status, count, code):
    """A general fault of the source must not become a hold of each ordinance, also not in the next run."""
    source, run = late
    add_ordinances(source, count)
    source.add("300", "B", "나 조례", "20261010")
    source.status.update({str(serial): status for serial in range(100, 100 + count)})
    if code == 1:
        for _ in range(2):
            assert run(code=1, missing=12) == [] and held() == []
            assert "the details of 11 late ordinance revisions failed, and the limit is 10" in caplog.text
            assert "'fetch_errors': 11" in caplog.text
    else:
        assert run(code=3, held=count) == ["300"] and len(held()) == count
    source.status.clear()
    assert len(run()) == count + (code == 1)


# The current list and the history list disagree


def test_current_revision_that_the_history_omits_holds_only_that_ordinance(late, caplog):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20260921")
    source.add("40", "B", "나 조례", "20260920")
    source.unlisted.add("30")
    assert run(code=3, list_errors=1) == ["40"]
    assert "Hold ordinance ID=A: the history list does not have its current revision" in caplog.text
    source.unlisted.clear()
    assert run() == ["20", "30"]


def test_ordinance_without_a_publication_and_without_a_current_revision_stays_out(late):
    """The baseline omits the ordinances that were repealed before it."""
    source, run = late
    source.add("20", "B", "나 조례", "20200101")
    source.add("21", "B", "나 조례", "20261010", "폐지")
    assert run() == [] and documents() == ["가 조례"]


# The repeals


def test_late_repeal_removes_the_document_once(late):
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("40", "B", "나 조례", "20260920")
    assert run() == ["20", "40"]
    assert documents() == ["나 조례"]
    assert source.searches.count("current") == 2
    assert run() == [] and source.searches.count("current") == 1


@pytest.mark.parametrize("serials", [["21"], ["21", "22"]])
def test_repeal_waits_while_the_current_list_has_the_ordinance(late, caplog, serials):
    """Publish the revision before the repeal. The repeal is not a failure: it can come into force later."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    for serial in serials:
        source.add(serial, "A", "가 조례", "20260921", "폐지")
    source.remaining.add("A")
    assert run() == ["20"]
    assert "1 repealed ordinances wait" in caplog.text
    assert run() == [] and documents() == ["가 조례"]
    source.remaining.clear()
    assert run() == serials and documents() == []


def test_repeal_waits_when_only_the_second_current_list_has_the_ordinance(late, monkeypatch):
    """The first list can lose a row that moved to another page. The row count of the list is still correct."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("40", "B", "나 조례", "20260920")
    search = fetch_cache.search_ordinances

    def second_has_a(**kwargs):
        if source.searches.count("current"):
            source.remaining.add("A")
        return search(**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(fetch_cache, "search_ordinances", second_has_a)
        assert run() == ["40"]
    assert documents() == ["가 조례", "나 조례"]
    source.remaining.clear()
    assert run() == ["20"]


def test_repeal_waits_when_the_second_current_list_fails(late, monkeypatch):
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("40", "B", "나 조례", "20260920")
    search = fetch_cache.search_ordinances

    def fail_later(**kwargs):
        result = search(**kwargs)
        return {**result, "ordinances": []} if source.searches.count("current") > 1 else result
    with monkeypatch.context() as patch:
        patch.setattr(fetch_cache, "search_ordinances", fail_later)
        assert run(code=3, list_errors=1) == ["40"]
    assert documents() == ["가 조례", "나 조례"]
    assert run() == ["20"]


@pytest.mark.parametrize("limit", [0, 300])
def test_enactment_after_a_repeal_keeps_the_document(late, limit):
    """The repeal removes nothing at the end, so it is not a repeal for the limit."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("30", "A", "가 조례", "20260921", "제정")
    assert run("--max-repeals", str(limit)) == ["20", "30"]
    assert documents() == ["가 조례"]


def test_repeal_that_only_the_detail_shows_waits(late, caplog):
    """The source changes the revision after the list request."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.status["20"] = source.request("", {"MST": "20"}).content.decode()
    source.rows[-1]["제개정구분명"] = "일부개정"
    source.add("40", "B", "나 조례", "20260920")
    assert run(code=3, repeals_changed=1) == ["40"]
    assert "the lists and the details do not agree about the repeals: ID=A." in caplog.text
    assert documents() == ["가 조례", "나 조례"]
    source.rows[-2]["제개정구분명"] = "폐지"
    assert run() == ["20"] and documents() == ["나 조례"]


def test_date_of_the_detail_can_make_the_repeal_the_last_revision(late):
    """The list puts revision 30 after the repeal, but its detail has an earlier date."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("30", "A", "가 조례", "20260915")
    source.status["30"] = source.request("", {"MST": "30"}).content.decode()
    source.rows[-1]["공포일자"] = "20260921"
    assert run(code=3, repeals_changed=2) == []
    assert documents() == ["가 조례"]


def test_run_without_repeals_keeps_the_document_when_the_detail_is_a_repeal(late, monkeypatch):
    source, _ = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.status["20"] = source.request("", {"MST": "20"}).content.decode()
    source.rows[-1]["제개정구분명"] = "일부개정"
    source.add("30", "A", "가 조례", "20260921", "폐지")
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--max-repeals", "0"])
    with pytest.raises(SystemExit):
        update.main()
    assert documents() == ["가 조례"]


@pytest.mark.parametrize("limit", [0, 300])
def test_detail_does_not_pass_the_limit_of_the_repeals(late, limit):
    """The lists show a revision and then a repeal, but the detail of the revision is a repeal too."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.status["20"] = source.request("", {"MST": "20"}).content.decode()
    source.rows[-1]["제개정구분명"] = "일부개정"
    source.add("30", "A", "가 조례", "20260921", "폐지")
    if limit:
        assert run(code=3, repeals_changed=2) == []
    else:
        assert run("--max-repeals", "0", code=3, repeals_changed=1, repeals_limited=1) == []
    assert documents() == ["가 조례"]


def test_repeal_of_the_lists_that_the_detail_does_not_show_waits(late):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.status["20"] = source.request("", {"MST": "20"}).content.decode()
    source.rows[-1]["제개정구분명"] = "폐지"
    assert run(code=3, repeals_changed=1) == [] and documents() == ["가 조례"]


def test_repeal_waits_when_only_the_first_current_list_has_the_ordinance(late, monkeypatch):
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("21", "B", "나 조례", "20200101")
    source.remaining.add("A")
    monkeypatch.setattr(full_lists, "absent_ids", lambda fetch, identities: set(identities))
    assert run() == ["21"] and documents() == ["가 조례", "나 조례"]


def test_repeal_with_a_404_waits_for_its_detail(late):
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.status["20"] = 404
    assert run(code=3, held=1) == [] and documents() == ["가 조례"]
    source.unlisted.add("20")  # The record keeps the revision, but it does not prove the repeal.
    source.status.clear()
    stats = update.run(repo=repository(), commit=True, workers=1)
    assert documents() == ["가 조례"] and stats["committed"] == 0
    assert stats["held"] == 1
    source.unlisted.clear()
    assert run() == ["20"] and documents() == []


def test_new_ordinance_that_is_repealed_while_it_waits_stays_out(late, caplog):
    source, run = late
    source.add("20", "B", "나 조례", "20261010")
    source.status["20"] = 404
    assert run(code=3, held=1) == []
    source.add("21", "B", "나 조례", "20261011", "폐지")
    source.status.clear()
    assert run() == [] and documents() == ["가 조례"]
    assert "1 held ordinance revisions wait, because their new ordinances are not in the current list: MST=20" in caplog.text
    source.rows.pop()
    assert run() == ["20"]


# The limits


def add_ordinances(source, count, first=100):
    for serial in range(first, first + count):
        source.add(str(serial), f"N{serial}", f"새 조례 {serial}", "20260920")


def test_limit_of_the_late_revisions(late, caplog):
    """The revisions of the search period do not count. An ordinance waits with all its revisions."""
    source, run = late
    add_ordinances(source, 2)
    source.add("300", "N100", "새 조례 100", "20261010")
    source.add("301", "B", "나 조례", "20261010")
    assert run("--max-late", "1", code=3, late_limited=2) == ["301"]
    assert "Hold 2 ordinances with 2 revisions from before the search period: the limit is 1." in caplog.text
    assert run("--max-late", "2") == ["100", "101", "300"]


def test_limit_of_the_repeals(late, caplog):
    source, run = late
    add_ordinances(source, 3)
    assert run() == ["100", "101", "102"]
    for serial in (100, 101):
        source.add(str(serial + 100), f"N{serial}", f"새 조례 {serial}", "20261010", "폐지")
    source.add("300", "B", "나 조례", "20260920")
    assert run("--max-repeals", "1", code=3, repeals_limited=2) == ["300"]
    assert "Hold 2 repeals: the limit is 1." in caplog.text
    assert run("--max-repeals", "0", code=3, repeals_limited=2) == []
    assert len(documents()) == 5
    assert run("--max-repeals", "2") == ["200", "201"]
    assert documents() == ["가 조례", "나 조례", "새 조례 102"]


def test_two_steps_add_a_backlog(late):
    """The first step adds the late revisions, and the second one removes the documents: see ordinances/README.md."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("21", "A", "가 조례", "20260921", "폐지")
    add_ordinances(source, 2)
    assert run("--max-late", "1", "--max-repeals", "0", code=3, late_limited=3, repeals_limited=1) == []
    assert run("--max-late", "99", "--max-repeals", "0", code=3, repeals_limited=1) == ["20", "100", "101"]
    assert documents() == ["가 조례", "새 조례 100", "새 조례 101"]
    assert run("--max-repeals", "1") == ["21"]
    assert documents() == ["새 조례 100", "새 조례 101"]
    assert run() == []


def test_repeal_with_an_older_revision_uses_only_the_limit_of_the_repeals(late):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("21", "A", "가 조례", "20260921", "폐지")
    assert run("--max-late", "0", "--max-repeals", "1") == ["20", "21"]


def test_held_revision_does_not_use_the_limit_of_the_late_revisions(late):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.status["20"] = 404
    assert run(code=3, held=1) == []
    source.status.clear()
    assert run("--max-late", "0") == ["20"]


def test_limit_and_a_missing_detail_in_one_run(late):
    """The other ordinances are published, and the exit code lets the workflow push them."""
    source, run = late
    add_ordinances(source, 2)
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    source.status["20"] = 404
    assert run("--max-late", "1", code=3, held=1, late_limited=2) == ["40"]


# The full lists are not available


@pytest.mark.parametrize("fault", ["rows", "total", "network", "value"])
def test_run_without_the_full_lists_uses_the_search_period(late, monkeypatch, caplog, fault):
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("30", "B", "나 조례", "20200101")
    source.add("31", "B", "나 조례", "20261010")
    source.add("40", "C", "다 조례", "20260920")
    source.add("50", "D", "라 조례", "20261010")
    search = fetch_cache.search_ordinances

    def break_history(**kwargs):
        result = search(**kwargs)
        if source.searches[-1] != "history":
            return result
        if fault == "network":
            raise requests.ConnectionError("https://example.invalid/?OC=secret-key")
        if fault == "value":
            raise ValueError("invalid literal for int()")
        return {**result, "totalCnt": 0, "ordinances": []} if fault == "total" else {**result, "ordinances": result["ordinances"][1:]}
    with monkeypatch.context() as patch:
        patch.setattr(fetch_cache, "search_ordinances", break_history)
        assert run(code=3, list_errors=1, late_limited=1) == ["50"]
    assert source.searches == ["current", "history", "history", "period", "나 조례", "라 조례"]
    assert "This run uses the search period. It holds late ordinances and final repeals." in caplog.text and "secret-key" not in caplog.text
    assert documents() == ["가 조례", "라 조례"]
    assert run() == ["30", "20", "40", "31"]


def test_run_without_the_full_lists_does_not_publish_a_backlog(late, monkeypatch):
    """The date search shows only a part of the backlog, so its number does not pass the limit."""
    source, run = late
    add_ordinances(source, 3)
    source.add("300", "N100", "새 조례 100", "20261010")
    source.add("301", "B", "나 조례", "20261010")
    assert run("--max-late", "2", code=3, late_limited=3) == ["301"]
    with monkeypatch.context() as patch:
        patch.setattr(full_lists, "compare", lambda *args: None)
        assert run("--max-late", "2", code=3, list_errors=1, late_limited=1) == []
    assert run("--max-late", "3") == ["100", "101", "102", "300"]


def test_run_without_the_full_lists_publishes_no_repeal(late, monkeypatch):
    """The date search finds an ordinance that the repeal of the next day removes from the current list."""
    source, run = late
    source.add("20", "A", "가 조례", "20261010")
    source.add("21", "A", "가 조례", "20261010", "폐지")
    source.remaining.add("A")
    monkeypatch.setattr(full_lists, "compare", lambda *args: None)
    assert run(code=3, list_errors=1) == ["20"]
    assert documents() == ["가 조례"]


def test_one_failed_try_does_not_change_the_result(late, monkeypatch):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    search = fetch_cache.search_ordinances

    def fail_once(**kwargs):
        result = search(**kwargs)
        return {**result, "totalCnt": 9} if source.searches == ["current"] else result
    monkeypatch.setattr(fetch_cache, "search_ordinances", fail_once)
    assert run() == ["20"]
    assert source.searches == ["current", "current", "history"]


def test_source_with_smaller_pages_stops_at_the_first_page(late, monkeypatch):
    """The API guide says 100 rows. Then the full lists need five times the requests, so the run does not use them."""
    source, run = late
    monkeypatch.setattr(full_lists, "PAGE_ROWS", 4)
    source.page_rows = 2
    add_ordinances(source, 9)
    source.add("300", "B", "나 조례", "20261010")
    assert run(code=3, list_errors=1) == ["300"]
    assert source.searches == ["current", "current", "period", "나 조례"]


def test_full_lists_with_many_pages(late, monkeypatch):
    source, run = late
    monkeypatch.setattr(full_lists, "PAGE_ROWS", 2)
    monkeypatch.setattr(full_lists, "LIST_WORKERS", 2)
    add_ordinances(source, 40)
    assert run() == [str(serial) for serial in range(100, 140)]
    assert source.searches.count("history") == source.searches.count("current") == 21


# The other runs


@pytest.mark.parametrize("options", [["--limit", "9"], ["--type", "조례"]])
def test_filtered_run_uses_only_the_search_period_and_publishes_no_repeal(late, options):
    source, run = late
    source.add("20", "A", "가 조례", "20261010")
    source.add("21", "A", "가 조례", "20261011", "폐지")
    source.remaining.add("A")
    source.add("40", "B", "나 조례", "20260920")
    assert run(*options) == ["20"]
    assert "history" not in source.searches and "current" not in source.searches
    assert documents() == ["가 조례"]


def test_run_after_a_lost_push_gives_the_same_result(late):
    """The next run of the workflow has a new checkout and the same cache."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("40", "B", "나 조례", "20260920")
    before = repository().with_name("before")
    shutil.copytree(repository(), before)
    assert run() == ["20", "40"]
    shutil.rmtree(repository())
    before.rename(repository())
    assert run() == ["20", "40"] and documents() == ["나 조례"]


def test_run_without_a_commit_does_not_read_the_full_lists(late, monkeypatch):
    source, _ = late
    source.searches.clear()
    monkeypatch.setattr(sys, "argv", [argument for argument in sys.argv if argument != "--commit"])
    source.add("20", "A", "가 조례", "20261010")
    update.main()
    assert source.searches == ["period", "가 조례"]
    assert cache.load_held_revisions() == []


@pytest.mark.parametrize('prepare', [False, True])
def test_review_1_unusable_enactment_cannot_authorize_removal(late, prepare, monkeypatch):
    source, run = late
    source.add('20', 'A', '가 조례', '20260920', '폐지')
    source.add('30', 'A', '가 조례', '20260921', '제정')
    raw = source.request('', {'MST': '30'}).content.decode()
    source.status['30'] = raw.replace('>조례<', '>기타<')
    if prepare:
        monkeypatch.setattr(update, 'apply_preparation_arguments', lambda args: update.PreparationOptions())
        monkeypatch.setattr(update, 'prepare_attachments', lambda *args: {})
    assert run('--max-repeals', '0', code=3, repeals_changed=2) == []
    assert documents() == ['가 조례']
    source.status.clear()
    assert run('--max-repeals', '0') == ['20', '30']


def test_review_2_older_detail_cannot_shorten_the_approved_set(late):
    source, run = late
    source.add('20', 'A', '가 조례', '20260920', '폐지')
    source.add('30', 'A', '가 조례', '20260801')
    source.status['30'] = source.request('', {'MST': '30'}).content.decode()
    source.rows[-1].update(공포일자='20260921', 제개정구분명='폐지')
    assert run(code=3, repeals_changed=2) == [] and documents() == ['가 조례']
    source.status.clear()
    assert run() == ['20', '30'] and documents() == []


@pytest.mark.parametrize('record', ['held', 'pending'])
def test_review_3_fallback_holds_late_records(late, monkeypatch, record):
    source, run = late
    source.add('20', 'A', '가 조례', '20260920')
    source.add('30', 'A', '가 조례', '20261010')
    if record == 'held':
        source.status['20'] = 500
        assert run(code=3, held=1) == []
        source.status.clear()
    else:
        monkeypatch.setattr(update.deferred_revisions, 'load_entries', lambda: {'20': source.rows[2]})
    source.add('25', 'A', '옛 이름', '20260925')
    source.rows.append(source.rows.pop(-2))
    with monkeypatch.context() as patch:
        patch.setattr(full_lists, 'compare', lambda *args: None)
        assert run(code=3, list_errors=1, late_limited=1) == [] and not source.requests
    assert run() == ['20', '25', '30']


def test_review_4_mixed_errors_do_not_hide_an_outage(late):
    source, run = late
    for n in range(100, 112):
        source.add(str(n), 'A', '가 조례', '20260920')
        source.status[str(n)] = 500 if n < 111 else 404
    source.add('200', 'B', '나 조례', '20261010')
    for _ in range(2):
        assert run(code=1, held=1, missing=12) == []
        assert held() == ['111']
    source.status.clear()
    assert run() == [str(n) for n in range(100, 112)] + ['200']


@pytest.mark.parametrize('fault', [404, 500, None])
def test_review_5_only_explicit_absence_releases_a_withdrawn_repeal(late, fault):
    source, run = late
    source.add('20', 'A', '가 조례', '20260920', '폐지')
    source.status['20'] = 404
    assert run(code=3, held=1) == []
    source.unlisted.add('20')
    source.add('30', 'A', '가 조례', '20260921', '폐지')
    source.status['20'] = fault
    assert run(code=3, held=1) == [] and source.requests == ['20']
    assert documents() == ['가 조례'] and held() == ['20']
    if fault is None:
        # A cached original contradicts an absence. The operator must first move that original.
        source.status['20'] = ABSENT
        assert run(code=3, held=1) == [] and held() == ['20']
        cache.detail_path('20', historical=True).unlink()
    source.status['20'] = ABSENT
    assert run('--max-repeals', '0', code=3, repeals_limited=1) == [] and held() == []
    assert run() == ['30'] and documents() == []


def test_review_5_absence_allows_new_repeal_in_same_run(late):
    source, run = late
    source.add('20', 'A', '가 조례', '20260920', '폐지')
    source.status['20'] = 404
    assert run(code=3, held=1) == []
    source.unlisted.add('20')
    source.add('30', 'A', '가 조례', '20260921', '폐지')
    source.status['20'] = ABSENT
    assert run() == ['30'] and held() == [] and documents() == []


@pytest.mark.parametrize('first', [True, False])
def test_review_quota_counts_attempts_not_scheduled_pages(monkeypatch, first):
    from ordinances import api_client
    from types import SimpleNamespace
    attempts, recorded = [], []

    def request(url, params, **kwargs):
        page = int(params['page'])
        for _ in range(2 if first else 20):
            attempts.append(page)
            if kwargs.get('on_attempt'):
                kwargs['on_attempt']()
        if first or page > 1:
            raise requests.ConnectionError('offline')
        xml = '<LawSearch><totalCnt>50</totalCnt><page>1</page><ordin><자치법규일련번호>1</자치법규일련번호></ordin></LawSearch>'
        return SimpleNamespace(content=xml.encode())

    monkeypatch.setattr(api_client, 'make_request', request)
    monkeypatch.setattr(fetch_cache, 'record_requests', lambda count, **kw: recorded.append(count))
    with pytest.raises(requests.ConnectionError):
        fetch_cache.fetch_all_current(display=1, list_workers=3)
    assert sum(recorded) == len(attempts) > 0


def test_review_fallback_preserves_intermediate_repeal(late, monkeypatch):
    source, run = late
    source.add('20', 'A', '가 조례', '20261003', '폐지')
    source.add('30', 'A', '가 조례', '20261004', '제정')
    monkeypatch.setattr(full_lists, 'compare', lambda *args: None)
    assert run(code=3, list_errors=1) == ['20', '30'] and documents() == ['가 조례']


@pytest.mark.parametrize("status", [404, 500])
def test_review_deferred_detail_still_stops_publication(late, monkeypatch, status):
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"20": source.rows[-1]})
    source.status["20"] = status
    assert run(code=1, missing=1) == [] and not held()


# A killed import


def git(*args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=repository(), check=True, capture_output=True, text=True).stdout


def kill_update(number, command):
    """Run an update in a child process, and kill it before its first Git command of this name. README.md has a change."""
    (repository() / "README.md").write_text("first\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-qm", "readme")
    (repository() / "README.md").write_text("changed by a person\n", encoding="utf-8")
    child = os.fork()
    if not child:
        try:
            real = subprocess.run

            def kill(args, *rest, **kwargs):
                if args[0] == "git" and command in args:
                    os.kill(os.getpid(), number)
                return real(args, *rest, **kwargs)
            subprocess.run = kill
            update.main()
        finally:
            os._exit(0)
    status = os.waitpid(child, 0)[1]
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == number
    assert "본문.md" in git("status", "--porcelain", "--untracked-files=all")


def only_readme_changed():
    return git("status", "--porcelain", "--untracked-files=all").split("\n") == [" M README.md", ""]


@pytest.mark.parametrize("number", [signal.SIGKILL, signal.SIGTERM])
@pytest.mark.parametrize("command", ["add", "commit"])
@pytest.mark.parametrize(("identity", "name", "kind"), [
    ("A", "가 조례", "일부개정"), ("A", "새 조례", "일부개정"), ("B", "나 조례", "제정"), ("A", "가 조례", "폐지"),
], ids=["changed", "renamed", "new", "repealed"])
def test_revision_of_a_killed_import_is_published(late, identity, name, kind, command, number):
    """The document is in the work tree, but no commit has it. The next run did not select a late one."""
    source, run = late
    source.add("20", identity, name, "20260920", kind)
    source.add("30", "C", "다 조례", "20261010")
    kill_update(number, command)
    assert run() == ["20", "30"]
    expected = {"A": [name], "B": ["가 조례", name]}[identity] if kind != "폐지" else []
    assert documents() == sorted([*expected, "다 조례"])
    assert only_readme_changed()
    assert run() == []


@pytest.mark.parametrize("name", ["가 조례", "새 조례"])
def test_revision_before_that_of_a_killed_import_comes_first(late, name):
    """The source lists revision 20 after the kill. The document of revision 30 does not make it an old one."""
    source, run = late
    source.add("30", "A", name, "20260925")
    kill_update(signal.SIGKILL, "commit")
    older_row(source, 0, "20", "20260920")
    assert run() == ["20", "30"]
    assert documents() == [name] and only_readme_changed()


def test_repeal_deletes_the_document_of_a_killed_import(late):
    """The source does not list revision 20 again."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    kill_update(signal.SIGKILL, "commit")
    source.rows.pop()
    source.add("30", "A", "가 조례", "20260925", "폐지")
    assert run() == ["30"]
    assert documents() == [] and only_readme_changed()


def baseline():
    """Replace the history with one commit that has no fields."""
    git("reset", "-q", "--soft", git("commit-tree", "HEAD^{tree}", "-m", "baseline").strip())


def test_killed_import_keeps_the_version_of_a_document_whose_commit_has_no_fields(late, period):  # noqa: F811
    """Revision 5 is in the search period, so the run reports it. Revision 4 is not a candidate."""
    source, run = late
    baseline()
    source.add("20", "A", "가 조례", "20260920")
    kill_update(signal.SIGKILL, "commit")
    older_row(source, 0, "5", "20260815")
    older_row(source, 0, "4", "20200101")
    period("20260810~20261011")
    # No commit has the serials 1 and 10 of the baseline documents, so the run also reports them in this period.
    assert run(code=1, dropped=1, missing=2) == ["20"]
    assert documents() == ["가 조례"] and only_readme_changed()


def test_read_head_documents_reads_more_than_one_batch(late):
    path = next(repository().rglob("본문.md"))
    name = path.relative_to(repository()).as_posix()
    result = list(read_head_documents(repository(), [name, f"{name} 없음"] * 300))
    assert result == [(name, path.read_bytes()), (f"{name} 없음", None)] * 300


def test_document_whose_commit_has_no_serial_is_published(late, caplog):
    source, run = late
    baseline()
    assert run() == [] and "have no commit" not in caplog.text
    source.add("20", "A", "가 조례", "20260920")
    assert run() == ["20"]
