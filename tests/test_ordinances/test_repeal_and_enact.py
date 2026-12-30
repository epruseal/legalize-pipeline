"""Publish a repeal-and-enact revision (폐지제정) with a new text as an enactment (#275). The source is fake."""

import subprocess
import sys

import pytest
import yaml

from ordinances import cache, fetch_cache, full_lists, import_ordinances, update
from ordinances.converter import SOURCE_WARNING, parse_ordinance_xml
from tests.test_ordinances.test_full_lists import documents, late, older_row  # noqa: F401
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_not_found import ABSENT, held, period, repository, site  # noqa: F401

KIND = "폐지제정"
ARTICLE = "제1조(목적) 새 조례다."
SENTENCE = "시험 조례를 폐지한다."


def one(text):
    return f"<조><조내용>{text}</조내용></조>"


def detail(serial, name, day, kind, articles, identity="A"):
    return (
        f"<LawService><자치법규기본정보><자치법규ID>{identity}</자치법규ID><자치법규일련번호>{serial}</자치법규일련번호>"
        f"<자치법규명>{name}</자치법규명><자치법규종류>C0001</자치법규종류><지자체기관명>서울특별시</지자체기관명>"
        f"<공포일자>{day}</공포일자><공포번호>{serial}</공포번호><제개정정보>{kind}</제개정정보></자치법규기본정보>"
        f"<조문>{articles}</조문><부칙><부칙내용>이 조례는 공포한 날부터 시행한다.</부칙내용></부칙></LawService>"
    )


# The compiler has the same cases (a_repeal_and_enact_revision_is_a_repeal_only_with_one_repeal_sentence).
REPEAL_CASES = [
    (KIND, one(SENTENCE), True),
    (KIND, one("<![CDATA[\n시험 조례는 폐지한다\n]]>"), True),
    (KIND, one("시험 조례를 폐지 한다 ."), True),
    (KIND, one("시험 조례를 <![CDATA[폐지한다.]]>"), True),
    (KIND, one("가&amp;나 조례를 폐지한다."), True),
    (KIND, one("") + one(SENTENCE), True),
    (KIND, one(ARTICLE), False),
    (KIND, one(ARTICLE) + one(SENTENCE), False),
    (KIND, one(SENTENCE) * 2, False),
    (KIND, one(f"{ARTICLE}\n{SENTENCE}"), False),
    (KIND, one("시험 조례를 폐지한다. 새 조례를 둔다."), False),
    (KIND, one("새 조례를 둔다. 시험 조례를 폐지한다."), True),  # The rule reads only the end of the line.
    (KIND, "", False),
    ("폐지", one(ARTICLE), True),
    ("타법폐지", one(ARTICLE), True),
    ("제정", one(SENTENCE), False),
]


@pytest.mark.parametrize("kind, articles, repeal", REPEAL_CASES)
def test_only_one_repeal_sentence_is_a_repeal(kind, articles, repeal):
    parsed = parse_ordinance_xml(detail("2", "시험 조례", "20240201", kind, articles))
    assert import_ordinances._is_repeal_detail(parsed) is repeal


def numbered(text):
    return f"<조><조문번호>000100</조문번호><조문여부>Y</조문여부><조내용>{text}</조내용></조>"


@pytest.mark.parametrize("articles, enacted, error", [
    (numbered(ARTICLE), True, False), (numbered(ARTICLE) * 2, True, True),
    (numbered(SENTENCE), False, False), (numbered("제1조제1조 시험 조례를 폐지한다."), False, True),
])
def test_import_replaces_the_text_or_removes_it(tmp_path, monkeypatch, articles, enacted, error):
    """A source error stays in the document of an enactment, and in the commit of a repeal."""
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache/history")
    cache.put_detail("1", detail("1", "옛 조례", "20240101", "제정", one("제1조(목적) 옛 조례다.")).encode(), historical=True)
    cache.put_detail("2", detail("2", "새 조례", "20240201", KIND, articles).encode(), historical=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    stats = import_ordinances.import_from_cache(repo, commit=True)
    assert stats["errors"] == 0 and stats["committed"] == 2
    texts = {path.parent.name: path.read_text() for path in repo.rglob("본문.md")}
    assert list(texts) == (["새 조례"] if enacted else [])
    message = subprocess.check_output(["git", "-C", str(repo), "log", "-1", "--format=%B"], text=True)
    assert (SOURCE_WARNING in message) is (error and not enacted)
    if enacted:
        assert "새 조례다." in texts["새 조례"] and (SOURCE_WARNING in texts["새 조례"]) is error


# The update


def add(source, serial, day, articles=one(ARTICLE), name="가 조례", identity="A"):
    source.add(serial, identity, name, day, KIND)
    source.status[serial] = detail(serial, name, day, KIND, articles, identity)


@pytest.mark.parametrize("day", ["20260920", "20261010"])
@pytest.mark.parametrize("limit", ["0", "300"])
def test_new_text_is_published_and_is_not_a_repeal_for_the_limit(late, day, limit):  # noqa: F811
    source, run = late
    source.remaining.add("A")
    add(source, "20", day, name="새 조례")
    assert run("--max-repeals", limit) == ["20"]
    assert documents() == ["새 조례"] and source.requests == ["20"]  # Only one request for the detail.
    assert run() == [] and source.requests == []


def test_repeal_sentence_waits_and_then_removes_the_document(late, caplog):  # noqa: F811
    source, run = late
    source.remaining.add("A")
    add(source, "20", "20260920", one(SENTENCE))
    assert run() == [] and "1 repealed ordinances wait" in caplog.text
    source.remaining.clear()
    assert run("--max-repeals", "0", code=3, repeals_limited=1) == [] and documents() == ["가 조례"]
    assert run() == ["20"] and documents() == []


@pytest.mark.parametrize("articles, before", [(one(ARTICLE), ["20"]), (one(SENTENCE), [])])
def test_repeal_after_a_repeal_and_enact_revision(late, articles, before):  # noqa: F811
    source, run = late
    source.remaining.add("A")
    add(source, "20", "20260920", articles)
    source.add("30", "A", "가 조례", "20260921", "폐지")
    assert run() == before and documents() == ["가 조례"]
    source.remaining.clear()
    assert run() == [serial for serial in ["20", "30"] if serial not in before] and documents() == []


def test_enactment_after_a_repeal_sentence_keeps_the_document(late):  # noqa: F811
    source, run = late
    add(source, "20", "20260920", one(SENTENCE))
    source.add("30", "A", "가 조례", "20260921", "제정")
    assert run("--max-repeals", "0") == ["20", "30"] and documents() == ["가 조례"]


@pytest.mark.parametrize("articles, left", [(one(ARTICLE), ["가 조례", "나 조례"]), (one(SENTENCE), ["나 조례"])])
def test_404_holds_the_ordinance_until_the_detail_comes(late, articles, left):  # noqa: F811
    source, run = late
    add(source, "20", "20261010", articles)
    text = source.status["20"]
    source.status["20"] = 404
    source.add("30", "B", "나 조례", "20261010")
    assert run(code=3, held=1) == ["30"] and held() == ["20"]
    assert documents() == ["가 조례", "나 조례"] and source.requests.count("20") == 1
    source.status["20"] = text
    assert run() == ["20"] and documents() == left


def test_error_of_a_late_detail_holds_only_its_ordinance(late):  # noqa: F811
    source, run = late
    add(source, "20", "20260920", one(SENTENCE))
    source.status["20"] = 500
    source.add("30", "B", "나 조례", "20261010")
    assert run(code=3, held=1) == ["30"] and documents() == ["가 조례", "나 조례"]


def test_error_of_a_detail_of_the_search_period_stops_the_run(late):  # noqa: F811
    source, run = late
    add(source, "20", "20261010", one(SENTENCE))
    source.status["20"] = 500
    source.add("30", "B", "나 조례", "20261010")
    assert run(code=1, missing=2) == [] and documents() == ["가 조례"]


@pytest.mark.parametrize("fault, record", [(404, ["20"]), (500, ["20"])])
def test_failure_of_an_early_detail_stays_in_the_record_with_a_limit(late, fault, record):  # noqa: F811
    source, run = late
    add(source, "20", "20260920")
    source.status["20"] = fault
    source.add("30", "A", "가 조례", "20261010")
    source.add("40", "B", "나 조례", "20261010")
    assert run("--max-late", "0", code=3, held=1, late_limited=1) == ["40"] and held() == record
    source.unlisted.add("20")
    assert run(code=3, held=1) == []  # The newer revision waits for it.


def test_limit_still_holds_a_good_early_detail_after_a_failure(late):  # noqa: F811
    source, run = late
    add(source, "20", "20260920")
    add(source, "30", "20261010")
    text, source.status["30"] = source.status["30"], 404
    assert run("--max-late", "0", code=3, held=1, late_limited=1) == [] and held() == ["30"]
    source.status["30"] = text
    assert run("--max-late", "0", code=3, late_limited=1) == []
    assert run() == ["20", "30"]


def test_error_of_the_repository_comes_before_the_first_request(late, monkeypatch):  # noqa: F811
    """The error must not lose a 404, because the next run can have no row for that revision."""
    source, _ = late
    source.remaining.add("A")
    add(source, "20", "20261010")
    source.status["20"] = 404
    next(repository().rglob("본문.md")).write_text("---\n자치법규ID: [\n---\n")
    source.requests.clear()
    monkeypatch.setattr(sys, "argv", sys.argv + ["--type", "조례"])
    with pytest.raises(yaml.YAMLError):
        update.main()
    assert source.requests == []


def test_many_failures_of_early_details_stop_the_run_with_a_limit(late):  # noqa: F811
    source, run = late
    for serial in range(100, 111):
        add(source, str(serial), "20260920")
        source.status[str(serial)] = 500
    source.add("200", "B", "나 조례", "20261010")
    assert run("--max-late", "0", code=1, late_limited=1, missing=1) == [] and held() == []


def test_hold_stays_when_the_early_fetch_stops_with_an_exception(late, monkeypatch):  # noqa: F811
    source, _ = late
    add(source, "15", "20260920")  # It is late and has no failure, so the record must not exempt it from the limit.
    add(source, "20", "20261001")
    add(source, "40", "20261010", name="나 조례", identity="B")
    source.remaining.update("AB")
    source.status.update({"20": 404, "40": 500})

    def full_disk(*args, **kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr(fetch_cache, "append_failure", full_disk)
    with pytest.raises(OSError, match="No space"):
        update.main()
    assert held() == ["20"]


def test_detail_that_cannot_be_read_removes_no_document(late, caplog):  # noqa: F811
    source, run = late
    add(source, "20", "20260920", numbered(SENTENCE).replace("000100", "²"))
    source.add("30", "B", "나 조례", "20261010")
    assert run(code=1, missing=1) == ["30"] and documents() == ["가 조례", "나 조례"]
    assert "Cannot read the text of ordinance MST=20" in caplog.text


def test_old_detail_does_not_replace_a_failed_one(late):  # noqa: F811
    """The cache has a repeal sentence, but the source does not give the detail now. It is a hold, not a limited repeal."""
    source, run = late
    add(source, "20", "20260920", one(SENTENCE))
    cache.put_detail("20", source.status["20"].encode(), historical=True)
    source.status["20"] = 404
    assert run("--max-repeals", "0", code=3, held=1) == [] and documents() == ["가 조례"]


def test_absent_detail_removes_no_document(late):  # noqa: F811
    source, run = late
    add(source, "20", "20260920", one(SENTENCE))
    source.status["20"] = ABSENT
    assert run() == [] and documents() == ["가 조례"] and source.requests == ["20"]
    assert run() == [] and source.requests == []  # The record keeps the absence.


def test_fallback_requests_no_detail_of_an_ordinance_that_waits(late, monkeypatch):  # noqa: F811
    source, run = late
    older_row(source, 0, "20", "20260920", 제개정구분명=KIND)
    source.add("30", "A", "가 조례", "20261010")
    add(source, "40", "20261010", name="나 조례", identity="B")
    source.remaining.update("AB")
    monkeypatch.setattr(full_lists, "compare", lambda *args: None)
    run(code=3, list_errors=1, late_limited=1)
    assert source.requests == ["40"] and "나 조례" in documents()


@pytest.mark.parametrize("articles, serials", [(one(ARTICLE), ["20"]), (one(SENTENCE), [])])
def test_filtered_run_publishes_the_new_text_but_no_final_repeal(late, articles, serials):  # noqa: F811
    source, run = late
    source.remaining.add("A")
    add(source, "20", "20261010", articles)
    assert run("--type", "조례") == serials and documents() == ["가 조례"]


def test_other_kinds_get_no_early_detail(late, monkeypatch):  # noqa: F811
    source, run = late
    calls = []
    fetch = fetch_cache.fetch_details
    monkeypatch.setattr("ordinances.update.fetch_details",
                        lambda rows, **kwargs: calls.append([row["자치법규일련번호"] for row in rows]) or fetch(rows, **kwargs))
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("30", "B", "나 조례", "20261010")
    assert run() == ["20", "30"] and calls == [["20", "30"]]


# A held revision that left the history (#286)


@pytest.fixture(params=["full", "type", "limit", "no-full-list"])
def way(request, monkeypatch):
    """Give the options of a run, and the statistics that this way of the run adds."""
    if request.param == "no-full-list":
        return lambda: monkeypatch.setattr(full_lists, "compare", lambda *args: None), [], {"list_errors": 1}
    return lambda: None, {"full": [], "type": ["--type", "조례"], "limit": ["--limit", "9"]}[request.param], {}


@pytest.mark.parametrize("kind", [KIND, "폐지"])
def test_held_repeal_that_left_the_history_is_not_published(late, way, kind):  # noqa: F811
    source, run = late
    start, options, stats = way
    add(source, "20", "20261010")
    source.rows[-1]["제개정구분명"] = kind
    text = source.status["20"].replace(KIND, kind)
    source.status["20"] = 404
    source.add("30", "A", "가 조례", "20261011", "제정")
    source.add("40", "B", "나 조례", "20261011")
    assert run(code=3, held=1) == ["40"] and held() == ["20", "30"]
    source.unlisted.add("20")
    source.status["20"] = text  # The detail contradicts the list.
    start()
    assert run(*options, code=3, held=1, **stats) == [] and source.requests.count("20") == 1
    assert "20" in held()
    cache.detail_path("20", historical=True).unlink()
    for number, fault in enumerate([404, 500]):  # Only the ordinance waits when the new request fails.
        source.status["20"] = fault
        source.add(str(50 + number), "B", "나 조례", "20261011")
        assert run(*options, code=3, held=1, **stats) == [str(50 + number)] and "20" in held()
    source.status["20"] = ABSENT
    assert run(*options, code=3 if stats else 0, **stats) == ["30"] and "20" not in held()


@pytest.mark.parametrize("kind", [KIND, "폐지"])
def test_held_repeal_that_is_in_the_history_is_published_in_order(late, way, kind):  # noqa: F811
    source, run = late
    start, options, stats = way
    add(source, "20", "20261010")
    source.rows[-1]["제개정구분명"] = kind
    text = source.status["20"].replace(KIND, kind)
    source.status["20"] = 404
    source.add("30", "A", "가 조례", "20261011", "제정")
    assert run(code=3, held=1) == []
    source.status["20"] = text
    start()
    assert run(*options, code=3 if stats else 0, **stats) == ["20", "30"]
    assert source.requests.count("20") == 1


def test_run_without_a_held_revision_makes_no_more_requests(late, way):  # noqa: F811
    source, run = late
    start, options, stats = way
    add(source, "20", "20261010")
    add(source, "21", "20261010", name="나 조례", identity="B")
    source.unlisted.add("21")
    source.add("30", "A", "가 조례", "20261011", "제정")
    source.add("31", "B", "나 조례", "20261011", "제정")
    start()
    assert run(*options, code=3 if stats else 0, **stats) == ["20", "30", "31"]
    assert sorted(source.requests) == ["20", "30", "31"]


def test_held_repeal_with_an_old_name_waits_for_the_full_lists(late, way):  # noqa: F811
    """The search for each name does not find the revision, but the full history list does."""
    source, run = late
    start, options, stats = way
    add(source, "20", "20261010")
    text, source.status["20"] = source.status["20"], 404
    source.add("30", "A", "가 조례 (새 이름)", "20261011", "제정")
    assert run(code=3, held=1) == []
    source.status["20"] = text
    start()
    if options or stats:
        assert run(*options, code=3, held=1, **stats) == [] and held() == ["20", "30"]
    else:
        assert run() == ["20", "30"]


@pytest.mark.parametrize("fault, published, stats", [
    ("listed", [], {"late_limited": 1}), (None, [], {"held": 1}), (404, [], {"held": 1}), (500, [], {"held": 1}),
    (ABSENT, ["30"], {}),
], ids=["listed", "detail", "404", "500", "absent"])
def test_early_held_repeal_without_the_full_lists(late, monkeypatch, fault, published, stats):  # noqa: F811
    """The run requests the detail only when the history does not have the revision."""
    source, run = late
    add(source, "20", "20260920")
    text, source.status["20"] = source.status["20"], 404
    source.add("30", "A", "가 조례", "20261011", "제정")
    assert run(code=3, held=1) == []
    if fault == "listed":
        source.status["20"] = text
    else:
        source.unlisted.add("20")
        source.status["20"] = fault or text
    monkeypatch.setattr(full_lists, "compare", lambda *args: None)
    assert run(code=3, list_errors=1, **stats) == published
    assert source.requests == ([] if fault == "listed" else ["20", *published])


without_full_lists = pytest.mark.parametrize("way", ["type", "limit", "no-full-list"], indirect=True)


@pytest.fixture
def no_history(late, way):  # noqa: F811
    """Hold revisions 20 and 30 of A. Then the history of each name is empty, and the detail of 20 comes."""
    source, run = late
    start, options, stats = way
    add(source, "20", "20261010")
    text, source.status["20"] = source.status["20"], 404
    source.add("30", "A", "가 조례", "20261011", "제정")
    assert run(code=3, held=1) == [] and held() == ["20", "30"]
    source.status["20"] = text

    def again(**expected):
        source.unlisted.update(row["자치법규일련번호"] for row in source.rows)
        start()
        return run(*options, code=3, **{**expected, **stats})
    return source, again, stats


@without_full_lists
@pytest.mark.parametrize("identity", ["", "20", "30"])
def test_current_list_does_not_replace_the_history_of_a_held_revision(no_history, identity):
    """The ID of a row without a serial can be the serial of a held revision."""
    source, again, _ = no_history
    if identity:
        source.add("", identity, "나 조례", "20261011")
    assert again(held=1, **({"list_errors": 1} if identity else {})) == [] and documents() == ["가 조례"]


@without_full_lists
def test_row_without_a_serial_does_not_publish_a_held_revision_of_another_ordinance(no_history):
    """The run does not select A, but the cache has the detail of its revision 20."""
    source, again, stats = no_history
    cache.put_detail("20", source.status["20"].encode(), historical=True)
    source.rows = [row for row in source.rows if row["자치법규ID"] != "A"]
    source.add("", "20", "나 조례", "20261011")
    # Without the full lists, a run without a filter takes each held revision.
    assert again(list_errors=1, **({"held": 1} if stats else {})) == [] and held() == ["20", "30"]


@without_full_lists
@pytest.mark.parametrize("kind", ["", None])
def test_held_repeal_without_a_kind_in_the_current_list_is_checked(no_history, kind):
    source, again, _ = no_history
    source.rows.append(source.rows.pop(-2))  # The current list has revision 20.
    assert source.rows[-1]["자치법규일련번호"] == "20"
    search = fetch_cache.search_ordinances

    def without_kind(**kwargs):
        result = search(**kwargs)
        rows = [{key: value for key, value in {**row, "제개정구분명": kind}.items() if value is not None}
                for row in result["ordinances"]]
        return {**result, "ordinances": rows}
    source.remaining.add("A")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fetch_cache, "search_ordinances", without_kind)
        assert again(held=1) == [] and documents() == ["가 조례"]
        assert source.requests == ["20"]


# A held repeal that is older than the publication (#292)


@pytest.fixture
def published(late, way):  # noqa: F811
    """Publish revision 30 of A, and hold the older revision 20. The publication refuses it, so revision 40 must not wait."""
    source, run = late
    start, options, stats = way
    source.add("30", "A", "가 조례", "20261005")
    assert run() == ["30"]

    def hold(day="20261002", kind="폐지", text_day=None, listed=False):
        older_row(source, 0, "20", day, 제개정구분명=kind)
        cache.save_held_revisions([dict(source.rows[0])])
        if not listed:
            source.unlisted.add("20")
        source.status["20"] = detail("20", "가 조례", text_day or day, kind, one(ARTICLE))
        source.add("40", "A", "가 조례", "20261010")
        start()

    def again(*serials, **expected):
        code = 3 if expected or stats else 0
        assert run(*options, code=code, **expected, **stats) == list(serials)
        return source.requests.count("20")
    return source, hold, again, not options


@pytest.mark.parametrize("fault", [None, 404])
@pytest.mark.parametrize("day", ["20260820", "20261002"])
@pytest.mark.parametrize("kind", [KIND, "폐지"])
def test_older_held_repeal_does_not_hold_the_ordinance(published, caplog, kind, day, fault):
    source, hold, again, full = published
    hold(day, kind)
    source.status["20"] = fault or source.status["20"]
    assert again("40", dropped=1) == 1
    assert "Drop ordinance ID=A MST=20: a newer revision is published" in caplog.text
    assert held() == ([] if full else ["20"])  # A filtered run keeps the record.
    assert again(**({} if full else {"dropped": 1})) == (0 if full else 1)
    assert documents() == ["가 조례"]


def test_older_held_repeal_that_is_in_the_full_list_does_not_hold_the_ordinance(published, request):
    """The comparison omits the row, because it is older than the publication and is from before the search period."""
    source, hold, again, _ = published
    hold("20260820", listed=True)
    if request.node.callspec.params["way"] == "no-full-list":
        again(late_limited=1)  # The fallback holds each ordinance with an early revision.
    else:
        again("40", dropped=1)


@pytest.mark.parametrize("day, text_day, fault", [
    ("20261002", "20261006", None),  # The source corrected the date. The revision is now newer than the publication.
    ("20261002", "20261005", None), ("20261002", "20260230", None), ("20261002", "", None),
    ("20261005", None, 404), ("20261006", None, 404), ("20260230", None, 404), ("", None, 404),
    ("20261002", None, 500),
], ids=["newer", "same-day", "invalid", "none", "same-day-404", "newer-404", "invalid-404", "none-404", "500"])
def test_held_repeal_that_can_be_newer_still_waits(published, day, text_day, fault):
    source, hold, again, _ = published
    hold(day)
    if text_day is not None:
        source.status["20"] = detail("20", "가 조례", text_day, "폐지", one(ARTICLE))
    source.status["20"] = fault or source.status["20"]
    for _ in range(2):
        again(held=1)
        assert held() == ["20"]


@pytest.mark.parametrize("fault", [404, 500, ABSENT])
def test_old_detail_in_the_cache_does_not_drop_a_held_repeal(published, fault):
    """The new request failed, so nothing shows the present date."""
    source, hold, again, _ = published
    hold()
    cache.put_detail("20", source.status["20"].encode(), historical=True)
    source.status["20"] = fault
    again(held=1)
    assert held() == ["20"]


@pytest.mark.parametrize("change", [("<자치법규ID>A<", "<자치법규ID>C<"), ("<공포번호>", "<공포번호")], ids=["other-ordinance", "damaged"])
def test_unusable_detail_does_not_drop_a_held_repeal(published, change):
    source, hold, again, _ = published
    hold()
    text = source.status["20"].replace(*change)
    assert text != source.status["20"]
    source.status["20"] = text
    again(held=1)
    assert held() == ["20"]


def test_detail_that_the_parser_refuses_does_not_drop_a_held_repeal(published):
    source, hold, again, _ = published
    hold()
    source.status["20"] = detail("20", "가 조례", "20261002", "폐지", numbered(ARTICLE).replace("000100", "²"))
    again(held=1)
    assert held() == ["20"] and cache.get_detail("20", historical=True)


def test_new_detail_decides_when_the_record_is_newer(published):
    _, hold, again, _ = published
    hold("20261006", text_day="20261002")
    again("40", dropped=1)


@pytest.mark.parametrize("record, day, way", [
    *(("20261002", day, way) for day in ("20261006", "20261005") for way in ("full", "type", "limit", "no-full-list")),
    ("20261002", "20261012", "full"), ("20261002", "", "full"),  # The search for the period does not give these rows.
    ("20261006", "20261002", "type"),
], indirect=["way"])
def test_newer_date_in_the_record_or_the_current_list_keeps_the_hold(published, monkeypatch, record, day, way):
    """The source corrected the date in the current list. The history does not have the revision, and the detail is a 404."""
    source, hold, again, full = published
    hold(record)
    source.status["20"] = 404
    search = fetch_cache.search_ordinances

    def corrected(**kwargs):
        result = search(**kwargs)
        if kwargs.get("nw") != "2":
            row = {**next(row for row in source.rows if row["자치법규일련번호"] == "20"), "공포일자": day}
            result = {**result, "totalCnt": result["totalCnt"] + 1, "ordinances": [row, *result["ordinances"]]}
        return result
    monkeypatch.setattr(fetch_cache, "search_ordinances", corrected)
    if full and not way[2] and "20261005" <= day <= "20261011":
        again(list_errors=1)  # The comparison of the full lists holds the ordinance.
    else:
        again(held=1)
    assert held() == ["20"]


def test_error_of_a_document_comes_before_the_request_for_a_held_repeal(published, way, monkeypatch):
    source, hold, _, _ = published
    hold()
    next(path for path in repository().rglob("본문.md") if path.parent.name == "하 조례").write_text("---\n자치법규ID: [\n---\n")
    source.requests.clear()
    monkeypatch.setattr(sys, "argv", [*sys.argv, *way[1]])
    with pytest.raises(yaml.YAMLError):
        update.main()
    assert source.requests == []


def test_other_held_repeal_still_holds_the_ordinance(published):
    source, hold, again, full = published
    hold()
    older_row(source, 1, "35", "20261006", 제개정구분명="폐지")
    source.unlisted.add("35")
    source.status["35"] = detail("35", "가 조례", "20261006", "폐지", one(ARTICLE))
    cache.save_held_revisions([*cache.load_held_revisions(), dict(source.rows[1])])
    again(held=1, dropped=1)
    assert held() == (["35"] if full else ["20", "35"])


def test_failure_of_a_reviewed_revision_drops_nothing(published, monkeypatch):
    """The failure stops the publication, and the detail in the cache is old."""
    source, hold, _, _ = published
    hold()
    cache.put_detail("20", source.status["20"].encode(), historical=True)
    source.status["20"] = 500
    monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"20": dict(source.rows[0])})
    with pytest.raises(SystemExit):
        update.main()
    assert held() == ["20"]
