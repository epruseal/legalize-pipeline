"""Hold an ordinance with an incomplete history and fail the run (#212). The search is fake and the Git repository is real."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from core.counter import Counter
from ordinances import api_client, cache, fetch_cache, update
from tests.test_ordinances.test_converter import SAMPLE_XML
from tests.test_ordinances.test_update import _prepare_update


class Source:
    """Answer the searches from a table of revisions. The last one of an ID is current, and a repeal is not."""

    def __init__(self):
        self.rows = []
        self.lost = set()      # serials that each list omits
        self.unlisted = set()  # serials that the history list omits, also from its total
        self.blank = set()     # serials without a serial in the history list
        self.remaining = set() # repealed IDs that the current list still has
        self.page_rows = 500   # the largest page that the source gives
        self.searches = []     # the kind of each request: the query, or the full list, or the date search

    def add(self, serial, identity, name, day, kind="일부개정"):
        self.rows.append({"자치법규ID": identity, "자치법규일련번호": serial, "자치법규명": name, "자치법규종류": "조례",
                          "공포일자": day, "제개정구분명": kind})

    def search(self, *, query="", page=1, display=100, date_range="", nw="1", **kwargs):
        self.searches.append(query or ("period" if date_range else {"1": "current", "2": "history"}[nw]))
        display = min(display, self.page_rows)
        if nw == "2":
            rows = [row for row in self.rows if query in ("", row["자치법규명"]) and row["자치법규일련번호"] not in self.unlisted]
        else:
            start, end = date_range.split("~") if date_range else ("", "99999999")
            current = {row["자치법규ID"]: row for row in self.rows}
            rows = [row for row in current.values() if start <= row["공포일자"] <= end
                    and ("폐지" not in row["제개정구분명"] or row["자치법규ID"] in self.remaining)]
        total = len(rows)
        rows = [row for row in rows if row["자치법규일련번호"] not in self.lost]
        if nw == "2":
            rows = [{**row, "자치법규일련번호": ""} if row["자치법규일련번호"] in self.blank else row for row in rows]
        return {"totalCnt": total, "page": page, "ordinances": rows[(page - 1) * display:page * display]}

    def request(self, url, params, **kwargs):
        row = next(row for row in self.rows if row["자치법규일련번호"] == params["MST"])
        text = (SAMPLE_XML.replace("12345", row["자치법규일련번호"]).replace("2000111", row["자치법규ID"])
                .replace("서울특별시 테스트 조례", row["자치법규명"]).replace("20210930", row["공포일자"])
                .replace("일부개정", row["제개정구분명"]))
        return SimpleNamespace(content=text.encode())


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {})
    repo = _prepare_update(tmp_path, monkeypatch)
    source = Source()
    monkeypatch.setattr(fetch_cache, "search_ordinances", source.search)
    monkeypatch.setattr(api_client, "_request", source.request)
    monkeypatch.setattr(update, "fetch_all_current", fetch_cache.fetch_all_current)
    monkeypatch.setattr(update, "fetch_history_for_entries", fetch_cache.fetch_history_for_entries)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit", "--workers", "1"])

    def serials():
        log = subprocess.run(["git", "-C", str(repo), "log", "--reverse", "--format=%B"],
                             check=True, capture_output=True, text=True).stdout
        return [line.split(":", 1)[1].strip() for line in log.splitlines() if line.startswith("자치법규일련번호:")]
    return source, serials


@pytest.fixture
def incomplete(caplog):
    """Run an update that publishes only a part. The workflow pushes it after exit code 3."""
    def run(list_errors):
        with pytest.raises(SystemExit) as stop:
            update.main()
        assert stop.value.code == 3
        assert f"errors=0, missing=0, fetch_errors=0, list_errors={list_errors}, held=0, dropped=0" in caplog.text
    return run


@pytest.mark.parametrize("fault", ["lost", "blank"])
@pytest.mark.parametrize("published", [False, True])
def test_incomplete_history_holds_only_that_ordinance(world, caplog, incomplete, fault, published):
    """The full list is incomplete too, so the run uses the date search and the history of each name."""
    source, serials = world
    if published:
        source.add("10", "A", "가 조례", "20261001")
        update.main()
    source.add("20", "A", "가 조례", "20261002" if published else "20200101")
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    before = serials()
    getattr(source, fault).add("20")
    incomplete(2)
    assert serials() == before + ["40"]
    count = 3 if published else 2
    received = count if fault == "blank" else count - 1
    assert (f"Hold ordinance ID=A (가 조례): the history list is incomplete: totalCnt={count} received={received} "
            f"without_serial={int(fault == 'blank')}") in caplog.text
    assert not any(cache.get_detail(serial, historical=True) for serial in ("20", "30"))

    getattr(source, fault).clear()
    update.main()
    assert serials() == before + ["40", "20", "30"]


def test_hold_and_the_first_day_of_the_search_period(world, monkeypatch, incomplete):
    """The next run also publishes the revision that is no longer in the search period (#270)."""
    source, serials = world
    source.add("10", "A", "가 조례", "20260901")
    monkeypatch.setattr(update, "_date_range", lambda days: "20260901~20260911")
    update.main()
    source.add("20", "A", "가 조례", "20261001")
    source.add("30", "A", "가 조례", "20261011")
    source.lost.add("20")
    monkeypatch.setattr(update, "_date_range", lambda days: "20261001~20261011")
    incomplete(2)
    assert serials() == ["10"]
    source.lost.clear()
    monkeypatch.setattr(update, "_date_range", lambda days: "20261002~20261012")
    update.main()
    assert serials() == ["10", "20", "30"]


def test_held_ordinance_does_not_change_an_ordinance_without_history(world, incomplete):
    """The current list replaces the history only when no history exists at all."""
    source, serials = world
    source.add("20", "A", "가 조례", "20200101")
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    source.unlisted.add("40")
    source.lost.add("20")
    incomplete(2)
    assert serials() == []


@pytest.mark.parametrize("pending", [False, True])
def test_held_ordinance_does_not_return_from_another_list(world, monkeypatch, incomplete, pending):
    """Not from the current list, which replaces an empty history, and not from the deferred revisions."""
    source, serials = world
    source.add("30", "A", "가 조례", "20261011")
    if pending:
        monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"30": source.rows[0]})
    monkeypatch.setattr(fetch_cache, "search_ordinances", lambda **kw: {
        **source.search(**kw), **({"ordinances": []} if kw["nw"] == "2" else {})})
    incomplete(2)
    assert serials() == []


def test_id_of_an_ordinance_without_a_serial_does_not_publish_a_held_revision(world, monkeypatch, incomplete):
    """The ID of B equals the serial of a held revision, and the detail of that revision is in the cache."""
    source, serials = world
    source.add("30", "A", "가 조례", "20261011")
    source.add("", "30", "나 조례", "20261010")
    cache.put_detail("30", source.request("", {"MST": "30"}).content, historical=True)
    monkeypatch.setattr(fetch_cache, "search_ordinances", lambda **kw: {
        **source.search(**kw), **({"totalCnt": int(kw["query"] == "가 조례"), "ordinances": []} if kw.get("query") else {})})
    incomplete(2)
    assert serials() == []


def test_empty_page_does_not_end_the_history(world, monkeypatch, incomplete):
    """The next page has a revision, so the current list does not replace the history."""
    source, serials = world
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    source.unlisted.add("40")

    def search(**kw):
        result = source.search(**kw)
        if kw.get("query") == "가 조례":
            return {**result, "totalCnt": 101, "ordinances": source.rows[:1] if kw["page"] == 2 else []}
        if kw["nw"] == "2" and not kw.get("query"):
            return {**result, "ordinances": []}
        return result
    monkeypatch.setattr(fetch_cache, "search_ordinances", search)
    incomplete(2)
    assert serials() == []


def test_incomplete_date_search_publishes_the_received_ordinances(world, caplog, incomplete):
    source, serials = world
    source.add("30", "A", "가 조례", "20261011")
    source.add("40", "B", "나 조례", "20261010")
    source.lost.add("40")
    incomplete(1)
    assert serials() == ["30"]
    assert "The ordinance list is incomplete: totalCnt=2 received=1 without_serial=0" in caplog.text
    source.lost.clear()
    update.main()
    assert serials() == ["30", "40"]


@pytest.mark.parametrize("options", [["--type", "조례"], ["--limit", "9"]])
def test_filtered_run_publishes_a_repeal_that_an_enactment_follows(world, monkeypatch, options):
    """The run was the same before #269. The document stays, and the history has each revision in order."""
    source, serials = world
    source.add("10", "A", "가 조례", "20261001")
    update.main()
    source.add("20", "A", "가 조례", "20261002", "폐지")
    source.add("30", "A", "가 조례", "20261003", "제정")
    monkeypatch.setattr(sys, "argv", [*sys.argv, *options])
    update.main()
    assert serials() == ["10", "20", "30"]
    repo = sys.argv[sys.argv.index("--repo") + 1]
    tree = subprocess.run(["git", "-C", repo, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", "HEAD"],
                          check=True, capture_output=True, text=True).stdout
    assert tree.count("본문.md") == 1


def pages(monkeypatch, *answers):
    """Answer page N with answers[N - 1]: the serials and the total."""
    def search(page, **kwargs):
        serials, total = answers[page - 1]
        return {"totalCnt": total, "page": page, "ordinances": [
            {"자치법규ID": "1", "자치법규일련번호": serial, "자치법규종류": "조례"} for serial in serials]}
    monkeypatch.setattr(fetch_cache, "search_ordinances", search)
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("answers, limit, complete", [
    ([(["1", "2"], 3), (["3"], 3)], None, True),
    ([(["1", "2"], 3), ([], 3)], None, False),
    ([(["1", "2"], 4), (["3", "4"], 5)], None, False),   # The total grew and the new page was not read.
    ([(["1", "2"], 4), (["3"], 3)], None, False),        # The total fell and a row was skipped.
    ([(["1", ""], 2)], None, False),
    ([([], 0)], None, False),                            # The full list is never empty.
    ([(["1", "2"], 9)], 1, True),                        # The limit ended the list.
    ([(["1", "2"], 9)], 2, True),
    ([(["1", "2"], 4), (["3"], 4)], 4, False),           # The list ended before the limit.
])
def test_current_list_tells_if_it_is_complete(monkeypatch, workers, answers, limit, complete):
    pages(monkeypatch, *answers)
    entries, result = fetch_cache.fetch_all_current(display=2, list_workers=workers, max_entries=limit)
    assert result is complete
    expected = [serial for serials, _ in answers for serial in serials]
    assert [entry["자치법규일련번호"] for entry in entries] == expected[:limit]


@pytest.mark.parametrize("option", [{"date_range": "20260101~20260102"}, {"org": "6110000"}, {"sborg": "3000000"}])
def test_filtered_list_can_be_empty(monkeypatch, option):
    pages(monkeypatch, ([], 0))
    assert fetch_cache.fetch_all_current(**option) == ([], True)


def test_list_logs_show_the_received_rows(monkeypatch, caplog):
    caplog.set_level("INFO")
    pages(monkeypatch, (["1"], 3), (["3"], 3))
    fetch_cache.fetch_all_current(display=2)
    fetch_cache.fetch_history_for_entries([{"자치법규ID": "1", "자치법규명": "가 조례"}], display=2)
    lines = [record.getMessage() for record in caplog.records if record.levelname == "INFO"]
    assert [line.rsplit(" ", 1)[1] for line in lines] == ["1/3", "2/3", "1/3", "2/3"]


@pytest.mark.parametrize("total", [1, 2])
def test_fetch_cache_stores_the_received_ordinances_and_then_fails(monkeypatch, total):
    pages(monkeypatch, (["1"], total))
    fetched = []
    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--skip-quota-check"])
    monkeypatch.setattr(fetch_cache, "missing_detail_entries", lambda entries, **kwargs: list(entries))
    monkeypatch.setattr(fetch_cache, "fetch_details", lambda entries, **kwargs: fetched.extend(entries) or Counter())
    monkeypatch.setattr(fetch_cache.cache, "load_unresolved", lambda: {})
    if total == 2:
        with pytest.raises(SystemExit, match="list is incomplete"):
            fetch_cache.main()
    else:
        fetch_cache.main()
    assert [entry["자치법규일련번호"] for entry in fetched] == ["1"]
