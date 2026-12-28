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
    def run(count=1, dropped=0):
        caplog.clear()
        with pytest.raises(SystemExit) as stop:
            update.main()
        assert stop.value.code == 3
        assert f"errors=0, missing=0, fetch_errors=0, list_errors=0, held={count}, dropped={dropped}." in caplog.text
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
    assert f"Hold ordinance ID=A (가 조례): MST=20 HTTP 404 since {date.today()}. These revisions wait for it: MST=30. To end the hold, see " in caplog.text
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
    source, serials = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    rows = cache.load_held_revisions()
    assert [row.get("first_failure") for row in rows] == [str(date.today()), None]
    cache.save_held_revisions([{**row, **({"first_failure": "2026-01-02"} if "first_failure" in row else {})} for row in rows])
    hold()
    assert "Hold ordinance ID=A (가 조례): MST=20 HTTP 404 since 2026-01-02. These revisions wait for it: MST=30. To end the hold" in caplog.text
    assert [row.get("first_failure") for row in cache.load_held_revisions()] == ["2026-01-02", None]
    source.status = {"20": 500, "30": 404}  # Another failure of a held revision stops only its ordinance.
    source.add("40", "B", "나 조례", "20261010")
    hold(2)
    assert "MST=20 HTTPError since 2026-01-02, MST=30 HTTP 404 since" in caplog.text
    assert [row.get("first_failure") for row in cache.load_held_revisions()] == ["2026-01-02", str(date.today())]
    assert serials() == ["40"]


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


def test_held_revision_stays_when_another_failure_stops_the_publication(site, period, caplog):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    source.status.update({"20": 404, "40": 500})
    with pytest.raises(SystemExit, match="fetch_errors=1, list_errors=0, held=1"):
        update.main()
    assert serials() == [] and held() == ["20", "30"]
    source.status.clear()
    source.lost.add("20")  # The history list is incomplete, so #212 holds the ordinance.
    with pytest.raises(SystemExit) as stop:
        update.main()
    assert stop.value.code == 3
    assert "list_errors=2, held=0" in caplog.text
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


def test_absence_response_for_a_held_revision_with_an_original(site, hold, period):
    """The source withdraws the revision after a run got its detail. A person ends the hold: see ordinances/README.md."""
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    cache.put_detail("20", source.request("", {"MST": "20"}).content, historical=True)
    source.status["20"] = ABSENT
    source.add("40", "B", "나 조례", "20261101")
    period("20261101~20261111")
    hold()
    assert serials() == ["40"] and held() == ["20", "30"]
    cache.detail_path("20", historical=True).unlink()
    update.main()
    assert serials() == ["40", "30"]
    update.main()
    assert held() == []


def test_old_negative_record_does_not_end_the_hold_of_a_revision_with_an_original(site, hold, period):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    cache.put_detail("20", source.request("", {"MST": "20"}).content, historical=True)
    cache.add_no_result_serial("20")
    source.status["20"] = 404
    hold()
    period("20261101~20261111")
    hold()
    source.status.clear()
    update.main()
    assert serials() == ["20"]


def older_revision(source, serial="20"):
    """Add an older revision of A to the history list. The last row of an ordinance stays current."""
    row = next(row for row in source.rows if row["자치법규ID"] == "A")
    source.rows.insert(0, {**row, "자치법규일련번호": serial, "공포일자": "20261002"})


def test_revision_that_is_older_than_the_publication_does_not_hold(site, hold, caplog, period):
    """The publication refuses it in any case, so the newer revision and the other ordinances do not wait for it."""
    source, serials = site
    source.add("30", "A", "가 조례", "20261005")
    update.main()
    older_revision(source)
    source.add("35", "A", "가 조례", "20261010")
    source.status["20"] = 404
    hold(0, dropped=1)
    assert "Drop ordinance ID=A MST=20: a newer revision is published" in caplog.text
    assert serials() == ["30", "35"] and held() == []
    source.status.clear()
    source.add("40", "B", "나 조례", "20261011")
    hold(0, dropped=1)
    assert "Drop ordinance ID=A MST=20: a newer revision is published" in caplog.text
    assert serials() == ["30", "35", "40"] and held() == []
    period("20261101~20261111")
    update.main()


def test_older_revision_that_leaves_the_list_and_returns_does_not_stop_the_others(site, hold):
    source, serials = site
    source.add("30", "A", "가 조례", "20261005")
    update.main()
    older_revision(source)
    source.status["20"] = 404
    hold(0, dropped=1)
    source.unlisted = {"20"}
    update.main()
    source.unlisted = set()
    source.status.clear()
    source.add("40", "B", "나 조례", "20261010")
    hold(0, dropped=1)
    assert serials() == ["30", "40"]


def test_corrected_date_lets_the_revision_in(site, hold):
    source, serials = site
    source.add("30", "A", "가 조례", "20261005")
    update.main()
    older_revision(source)
    source.status["20"] = 404
    hold(0, dropped=1)
    source.rows.append({**source.rows.pop(0), "공포일자": "20261006"})
    source.status.clear()
    update.main()
    assert serials() == ["30", "20"]


@pytest.mark.parametrize("cached", [False, True])
def test_person_ends_the_report_of_a_revision_that_is_too_old(site, hold, caplog, monkeypatch, cached):
    source, serials = site
    source.add("30", "A", "가 조례", "20261005")
    update.main()
    older_revision(source)
    source.status["20"] = 404
    hold(0, dropped=1)
    if cached:
        source.status.clear()
        hold(0, dropped=1)
        assert cache.get_detail("20", historical=True)
    monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: {
        "20": {"serial": "20", "reason": "newer_revision_published", "expected_error": "404 Client Error",
               "expires_on": "2999-01-01"}})
    source.add("40", "B", "나 조례", "20261010")
    caplog.clear()
    with caplog.at_level("INFO"):
        update.main()
    assert ("Drop ordinance ID=A MST=20" if cached else "known_detail_failures.yaml: 20") in caplog.text
    assert serials() == ["30", "40"]


def test_later_date_of_the_cached_detail_keeps_the_hold(site, hold):
    """The publication compares the date of the detail, not the date of the list."""
    source, serials = site
    source.add("10", "A", "가 조례", "20261005")
    update.main()
    source.add("20", "A", "가 조례", "20261006")
    cache.put_detail("20", source.request("", {"MST": "20"}).content, historical=True)
    source.rows[-1]["공포일자"] = "20261004"
    source.status["20"] = 404
    hold()
    assert held() == ["20"]
    source.status.clear()
    source.rows[-1]["공포일자"] = "20261006"
    update.main()
    assert serials() == ["10", "20"]


def move(source, serial, identity, name):
    row = next(row for row in source.rows if row["자치법규일련번호"] == serial)
    row.update({"자치법규ID": identity, "자치법규명": name})


def test_wrong_move_of_a_held_revision_is_visible(site, hold, caplog):
    """The run follows the list. If the source moves the revision back, it is too old: see ordinances/README.md."""
    source, serials = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.add("25", "B", "나 조례", "20261011")
    source.status["20"] = 404
    hold()
    move(source, "20", "B", "나 조례")
    hold(0, dropped=1)
    assert "The source moved ordinance MST=20 from ID=A to ID=B" in caplog.text
    assert sorted(serials()) == ["25", "30"]
    move(source, "20", "A", "가 조례")
    source.status.clear()
    hold(0, dropped=1)
    assert "Drop ordinance ID=A MST=20" in caplog.text


def commit_date(day):
    """Make the last commit an old one: it has no date line."""
    subprocess.run(["git", "-C", str(repository()), "commit", "-q", "--amend", f"--date={day}T00:00:00+0900",
                    "-m", "가 조례\n\n자치법규ID: A\n자치법규일련번호: 30"], check=True)


def test_early_date_of_a_commit_does_not_hold_an_older_revision(site, hold):
    source, serials = site
    source.add("30", "A", "가 조례", "20261005")
    update.main()
    commit_date("2026-10-01")
    older_revision(source)
    source.status["20"] = 404
    hold(0, dropped=1)
    assert held() == []


def test_unknown_owner_does_not_drop_the_revision(site, hold):
    """The list gives the revision to B, which has a newer one, but the detail still gives it to A."""
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    detail = source.request("", {"MST": "20"}).content.decode()
    source.add("25", "B", "나 조례", "20261005")
    source.status["20"] = 404
    hold()
    move(source, "20", "B", "나 조례")
    source.status["20"] = detail
    hold()
    hold()
    assert serials() == ["25"] and held() == ["20"]


def test_date_of_the_document_decides_the_order(site, hold):
    """Old commits have no date line, and the date of such a commit can be later than the date of the revision."""
    source, serials = site
    source.add("10", "A", "가 조례", "20261001")
    update.main()
    subprocess.run(["git", "-C", str(repository()), "commit", "-q", "--amend", "--date=2026-12-01T00:00:00+0900",
                    "-m", "가 조례\n\n자치법규ID: A\n자치법규일련번호: 10"], check=True)
    source.add("20", "A", "가 조례", "20261010")
    source.status["20"] = 404
    hold()
    hold()
    assert held() == ["20"]
    source.status.clear()
    update.main()
    assert serials() == ["10", "20"]


def test_hold_ends_when_a_newer_revision_is_published(site, hold, caplog, period):
    """The full fetch verified a CDATA error of the held revision. Then the update skips it, as before #256."""
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    cache.save_unresolved({"20": {"id": "A"}})
    update.main()
    assert serials() == ["30"] and held() == ["20", "30"]
    update.main()  # The error is verified, so it does not fail the run.
    assert serials() == ["30"] and held() == ["20"]
    cache.save_unresolved({})
    source.status.clear()
    period("20261101~20261111")
    hold(0, dropped=1)
    assert "Drop ordinance ID=A MST=20: a newer revision is published" in caplog.text
    assert serials() == ["30"] and held() == []
    update.main()


@pytest.mark.parametrize("filtered", [False, True])
def test_source_moves_a_held_revision_to_another_ordinance(site, hold, caplog, period, monkeypatch, filtered):
    source, serials = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    move(source, "20", "B", "나 조례")
    before = repository().with_name("before")
    shutil.copytree(repository(), before)
    source.status = {"30": 404}  # Another failure of A does not hold the revision that B now has.
    with monkeypatch.context() as patch:
        if filtered:
            patch.setattr(sys, "argv", sys.argv + ["--type", "조례"])
        hold()
    assert "The source moved ordinance MST=20 from ID=A to ID=B" in caplog.text
    assert serials() == ["20"] and held() == ["20", "30"]
    # The push failed. The next run has a new checkout, and the search period is over.
    shutil.rmtree(repository())
    before.rename(repository())
    source.status.clear()
    period("20261101~20261111")
    update.main()
    assert sorted(serials()) == ["20", "30"]
    update.main()
    assert held() == []


def test_detail_of_another_ordinance_stays_held(site, hold, caplog):
    """The list still gives the revision to A. The run reports it each time: see ordinances/README.md."""
    source, serials = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    source.status["20"] = 404
    hold()
    move(source, "20", "C", "다 조례")
    source.status["20"] = source.request("", {"MST": "20"}).content.decode()
    move(source, "20", "A", "가 조례")
    hold()
    hold()
    assert "Hold ordinance ID=A (가 조례): MST=20" in caplog.text
    assert serials() == ["40"] and held() == ["20"]


def test_verified_cdata_error_skips_only_the_revision_of_its_ordinance(site, hold):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.status["20"] = 404
    hold()
    cache.save_unresolved({"20": {"id": "A"}})
    move(source, "20", "B", "나 조례")
    source.add("30", "B", "나 조례", "20261011")
    source.status.clear()
    update.main()
    assert serials() == ["20", "30"]


def test_absence_response_with_a_corrected_date_ends_the_hold(site, hold):
    source, serials = site
    source.add("10", "A", "가 조례", "20261005")
    update.main()
    source.add("20", "A", "가 조례", "20261006")
    source.status["20"] = 404
    hold()
    source.rows[-1]["공포일자"] = "20261004"
    source.status["20"] = ABSENT
    update.main()
    update.main()
    assert serials() == ["10"] and held() == []


def test_new_detail_with_an_older_date_ends_the_hold(site, hold, period):
    source, serials = site
    source.add("10", "A", "가 조례", "20261005")
    update.main()
    source.add("20", "A", "가 조례", "20261004")
    older = source.request("", {"MST": "20"}).content.decode()
    source.rows[-1]["공포일자"] = "20261006"
    source.status["20"] = 404
    hold()
    source.status["20"] = older  # The list still has the later date.
    source.add("40", "B", "나 조례", "20261010")
    hold(0, dropped=1)
    assert serials() == ["10", "40"] and held() == []
    period("20261101~20261111")
    update.main()


def test_usual_run_is_the_same_as_before_256(site, caplog):
    """No held record, no 404 and no older revision: the statistics, the log and the files have nothing new."""
    source, serials = site
    source.add("10", "A", "가 조례", "20261001")
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    files = set(cache.CACHE_DIR.rglob("*"))
    with caplog.at_level("INFO"):
        update.main()
    assert [record.getMessage() for record in caplog.records if record.name == "ordinances.update"][1:] == [
        "ordinance update done: {'cached': 0, 'fetched': 3, 'fetch_errors': 0, 'deferred': 0, 'unresolved': 0, "
        "'list_errors': 0, 'written': 3, 'deleted': 0, 'committed': 3, 'skipped': 0, 'errors': 0, 'missing': 0}"]
    assert not [record for record in caplog.records if record.levelname != "INFO"]
    assert {path.name for path in set(cache.CACHE_DIR.rglob("*")) - files} <= {"history", "10.xml", "20.xml", "40.xml"}
    assert serials() == ["10", "20", "40"]


def test_filtered_run_holds_a_revision_that_another_ordinance_waits_with(site, hold, monkeypatch):
    source, serials = site
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    source.status["20"] = 404
    hold()
    source.rows = [{**source.rows[1], "자치법규ID": "B", "자치법규명": "나 조례"}]
    source.status["30"] = 404
    monkeypatch.setattr(sys, "argv", sys.argv + ["--limit", "1"])
    hold()
    assert serials() == [] and held() == ["20", "30"]


def test_held_revision_stays_when_the_fetch_stops_with_an_exception(site, period, monkeypatch):
    source, serials = site
    source.add("20", "A", "가 조례", "20261001")
    source.add("40", "B", "나 조례", "20261010")
    source.status.update({"20": 404, "40": 500})
    with monkeypatch.context() as patch:
        def full_disk(*args, **kwargs):
            raise OSError("No space left on device")
        patch.setattr(fetch_cache, "append_failure", full_disk)
        with pytest.raises(OSError, match="No space"):
            update.main()
    assert held() == ["20"]
    source.status.clear()
    period("20261101~20261111")
    update.main()
    assert serials() == ["20", "40"] and held() == ["20"]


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
    update.main()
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


def test_recovery_of_a_404_does_not_hide_an_error_of_the_current_list(fetch, monkeypatch):
    source, run = fetch
    source.add("20", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    cache.add_no_result_serial("40")
    source.status.update({"20": 404, "40": 500})
    request = api_client._request

    def recover_the_first(url, params, **kwargs):
        try:
            return request(url, params, **kwargs)
        finally:
            if params["MST"] == "20":
                source.status.pop("20", None)

    monkeypatch.setattr(api_client, "_request", recover_the_first)
    with pytest.raises(SystemExit, match="ordinance detail fetch failed: errors=1"):
        run()


def test_full_fetch_does_not_try_the_negative_cache_again(fetch):
    source, run = fetch
    source.add("20", "A", "가 조례", "20261010")
    cache.add_no_result_serial("20")
    run("--history")
    assert source.requests == []
