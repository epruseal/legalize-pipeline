"""Keep a current document when the source gives its revision another 자치법규ID (#285). The source is fake."""

import re

import pytest
import requests

from ordinances import cache, fetch_cache, full_lists, update
from tests.test_ordinances.test_full_lists import late  # noqa: F401
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_not_found import period, repository, site  # noqa: F401
from tests.test_ordinances.test_restore import git, old_commit, owners

A = {"가 조례": ("A", "10")}
MOVED = {**A, "나 규칙": ("B", "20")}


def move(source, serial, identity):
    next(row for row in source.rows if row["자치법규일련번호"] == serial)["자치법규ID"] = identity


def disagree(monkeypatch, lists, identity="B", serial="20"):
    """Give a revision the given ID in one of the lists."""
    search = fetch_cache.search_ordinances

    def answer(**options):
        result = search(**options)
        if options.get("nw", "1") == lists:
            result["ordinances"] = [{**row, "자치법규ID": identity} if row["자치법규일련번호"] == serial else row
                                    for row in result["ordinances"]]
        return result
    monkeypatch.setattr(fetch_cache, "search_ordinances", answer)


@pytest.fixture
def published(late):  # noqa: F811
    """B has revision 20. It is published with its first ID."""
    source, run = late
    source.add("20", "B", "나 규칙", "20260910")
    assert run() == ["20"]
    return source, run


@pytest.fixture
def moved(published):
    """These are the steps of the issue, as in 2fb7f337753: the source gave revision 20 the ID C."""
    source, run = published
    move(source, "20", "C")
    return source, run


# The hold


def test_next_revision_of_the_old_id_waits(moved, caplog):
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    source.add("31", "B", "다 조례", "20261006")
    source.add("40", "D", "라 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == ["40"]
    assert owners() == {**MOVED, "라 조례": ("D", "40")}
    assert ("Hold ordinance ID=B: the source moved its published revision: MST=20 to ID=C. "
            "These revisions wait: MST=30, 31.") in caplog.text
    assert source.requests == ["40"]
    assert run(code=3, moved=1, moved_held=1) == []


def test_only_a_warning_without_a_new_revision(moved, caplog):
    source, run = moved
    assert run(moved=1) == []
    assert "The source gave another ID to 1 published ordinance documents: MST=20 from ID=B to ID=C" in caplog.text
    assert source.searches == ["current", "history"]


@pytest.mark.parametrize("kind", ["폐지", "폐지제정"])
def test_repeal_of_the_old_id_waits(moved, kind):
    source, run = moved
    source.add("30", "B", "나 규칙", "20261005", kind)
    assert run(code=3, moved=1, moved_held=1) == []
    assert owners() == MOVED and source.requests == []


def test_same_name_waits_too(moved):
    source, run = moved
    source.add("30", "B", "나 규칙", "20261005")
    assert run(code=3, moved=1, moved_held=1) == []
    assert owners() == MOVED


@pytest.mark.parametrize("lists", ["1", "2"])
def test_one_list_with_another_id_is_sufficient(moved, monkeypatch, lists):
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    with monkeypatch.context() as patch:
        disagree(patch, lists)
        assert run(code=3, moved=1, moved_held=1) == []
    assert owners() == MOVED


def test_hold_of_a_late_revision_and_of_a_404_record(moved, period):  # noqa: F811
    """The limit of the late revisions and the record of a 404 do not publish the revision."""
    source, run = moved
    move(source, "20", "B")
    source.add("30", "B", "다 조례", "20261005")
    source.status["30"] = 404
    assert run(code=3, held=1) == []
    source.status.clear()
    move(source, "20", "C")
    period("20261101~20261111")
    assert run("--max-late", "0", code=3, moved=1, moved_held=1) == []
    assert owners() == MOVED and [row["자치법규일련번호"] for row in cache.load_held_revisions()] == ["30"]


def test_reviewed_revision_waits(moved, monkeypatch):
    """The run adds the revisions of deferred_revisions.yaml by itself."""
    source, run = moved
    source.add("30", "B", "다 조례", "20200101")
    entry = {"자치법규ID": "B", "자치법규일련번호": "30", "공포일자": "20200101"}
    monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"30": entry})
    assert run(code=3, moved=1, moved_held=1) == []
    assert source.requests == []


def test_older_document_of_the_same_id(published):
    """The next revision removes all documents of its ID (#169), and the source moved only the older one."""
    source, run = published
    source.add("25", "B", "다 조례", "20260915")
    old_commit(source, "25")
    move(source, "20", "C")
    source.add("30", "B", "라 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == []
    assert owners() == {**MOVED, "다 조례": ("B", "25")}


@pytest.mark.parametrize("written", [False, True])
def test_document_that_a_killed_import_removed(moved, written):
    """HEAD still has the document. The work tree lost it, and can have the next revision without a commit."""
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    before = git("rev-parse", "HEAD")
    if written:
        path = old_commit(source, "30")
        git("reset", "-q", "--mixed", before.strip())
        assert (repository() / path).exists()
    next(repository().rglob("나 규칙/본문.md")).unlink()
    assert run(code=3, moved=1, moved_held=1) == []
    assert git("rev-parse", "HEAD") == before and "나 규칙" in git("ls-tree", "-r", "--name-only", "HEAD")


@pytest.mark.parametrize("serial, name", [("20", "나 규칙"), ("25", "다 조례")])
@pytest.mark.parametrize("lost", [[], ["나 규칙"], ["다 조례"], ["나 규칙", "다 조례"]])
@pytest.mark.parametrize("written", [False, True])
def test_two_documents_after_a_killed_import(published, serial, name, lost, written):
    source, run = published
    source.add("25", "B", "다 조례", "20260915")
    old_commit(source, "25")
    source.add("30", "B", "라 조례", "20261005")
    before = git("rev-parse", "HEAD")
    if written:
        old_commit(source, "30")
        git("reset", "-q", "--mixed", before.strip())
    for document in lost:
        next(repository().rglob(f"{document}/본문.md")).unlink()
    move(source, serial, "C")
    assert run(code=3, moved=1, moved_held=1) == []
    assert git("rev-parse", "HEAD") == before


@pytest.mark.parametrize("tries", [1, 2])
def test_move_in_a_current_list_that_failed(moved, monkeypatch, tries):
    """The first page has the move, and then the list fails. The name is the same, so no other check finds the move."""
    source, run = moved
    source.add("30", "B", "나 규칙", "20261005")
    monkeypatch.setattr(full_lists, "PAGE_ROWS", 3)
    search = fetch_cache.search_ordinances
    failures = []

    def answer(**options):
        if options.get("nw") == "1" and not options.get("date_range"):
            if options["page"] == 2 and len(failures) < tries:
                failures.append(True)
                raise requests.ConnectionError("OC=secret-key")
            result = search(**options)
            if len(failures) == 1 and tries == 1 and options["page"] == 1:
                result["ordinances"] = [{**row, "자치법규ID": "B"} if row["자치법규일련번호"] == "20" else row
                                        for row in result["ordinances"]]
            return result
        result = search(**options)
        result["ordinances"] = [{**row, "자치법규ID": "B"} if row["자치법규일련번호"] == "20" else row for row in result["ordinances"]]
        return result
    monkeypatch.setattr(fetch_cache, "search_ordinances", answer)
    assert run(code=3, moved=1, moved_held=1, **({"list_errors": 1} if tries == 2 else {})) == []
    assert len(failures) == tries and owners() == MOVED


@pytest.mark.parametrize("more", [False, True])
def test_move_in_the_list_that_confirms_a_repeal(moved, monkeypatch, caplog, more):
    """Only the second current list has the row of C. Then no revision of B can be published."""
    source, run = moved
    if more:
        source.add("29", "B", "다 조례", "20261004")
    source.add("30", "B", "다 조례", "20261005", "폐지")
    source.add("40", "A", "가 조례", "20261005", "폐지")
    search = fetch_cache.search_ordinances

    def answer(**options):
        result = search(**options)
        rows = result["ordinances"]
        if options["nw"] == "2":
            result["ordinances"] = [{**row, "자치법규ID": "B"} if row["자치법규일련번호"] == "20" else row for row in rows]
        elif source.searches.count("current") == 1:
            result["ordinances"] = [row for row in rows if row["자치법규일련번호"] != "20"]
            result["totalCnt"] = len(result["ordinances"])
        return result
    monkeypatch.setattr(fetch_cache, "search_ordinances", answer)
    assert run(code=3, moved_held=1) == ["40"]
    assert owners() == {"나 규칙": ("B", "20")}
    assert "the lists and the details do not agree" not in caplog.text


# The end of the hold


def test_source_gives_the_old_id_back(moved, period):  # noqa: F811
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    source.add("31", "B", "다 조례", "20261006")
    assert run(code=3, moved=1, moved_held=1) == []
    move(source, "20", "B")
    period("20261101~20261111")
    assert run() == ["30", "31"]
    assert owners() == {**A, "다 조례": ("B", "31")}


def test_newer_revision_of_the_new_id(moved):
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    source.add("35", "C", "마 규칙", "20261006")
    assert run(code=3, moved=1, moved_held=1) == ["35"]
    assert owners() == {**MOVED, "마 규칙": ("C", "35")}
    assert run(moved=1) == ["30"]
    assert owners() == {**A, "다 조례": ("B", "30"), "마 규칙": ("C", "35")}
    assert run() == []


def test_newer_revision_of_the_new_id_that_the_source_moved_too(published):
    """Revision 25 went from C to D, so it does not replace revision 20 of C."""
    source, run = published
    source.add("25", "C", "마 규칙", "20260915")
    assert run() == ["25"]
    move(source, "20", "C")
    move(source, "25", "D")
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=2, moved_held=1) == []
    assert owners() == {**MOVED, "마 규칙": ("C", "25")}


def test_document_with_the_new_id(moved):
    """A person published revision 20 again with its new ID. Only the last commit of B has the old one."""
    source, run = moved
    old = next(path.relative_to(repository()) for path in repository().rglob("나 규칙/본문.md"))
    old_commit(source, "20", at=old)
    assert owners() == {**A, "나 규칙": ("C", "20")}
    source.add("30", "B", "다 조례", "20261005")
    assert run() == ["30"]
    assert owners() == {**A, "나 규칙": ("C", "20"), "다 조례": ("B", "30")}


def test_document_of_the_old_id_that_a_person_restored(published):
    """Revision 20 has no document, so the next revision of B removes only its own document."""
    source, run = published
    source.add("25", "C", "마 규칙", "20260905")
    assert run() == ["25"]
    source.rows.insert(0, {**source.rows[1], "자치법규일련번호": "15", "자치법규명": "바 조례", "공포일자": "20260905",
                           "자치법규ID": "B"})
    old_commit(source, "15", remove=[path.relative_to(repository()) for path in repository().rglob("나 규칙/본문.md")])
    move(source, "20", "C")
    source.add("30", "B", "다 조례", "20261005")
    assert run() == ["30"]
    assert owners() == {**A, "마 규칙": ("C", "25"), "다 조례": ("B", "30")}


@pytest.mark.parametrize("fault", [None, 404])
def test_repeal_of_the_new_id_without_a_publication(moved, period, fault):  # noqa: F811
    """The full lists omit C, because it has no publication and is not current."""
    source, run = moved
    source.rows.insert(0, {**source.rows[-1], "자치법규일련번호": "5", "공포일자": "20200101"})  # It is older than revision 20.
    source.add("35", "C", "나 규칙", "20261006", "폐지")
    source.add("30", "B", "다 조례", "20261005")
    if fault:
        source.status["35"] = fault
        assert run(code=3, moved=1, moved_held=1, held=1) == []
        source.status.clear()
        period("20261101~20261111")
    assert run(code=3, moved=1, moved_held=1) == ["35"]
    assert owners() == MOVED
    assert run(moved=1) == ["30"]
    assert owners() == {**A, "다 조례": ("B", "30")}


@pytest.mark.parametrize("text, expected", [("나 규칙을 폐지한다.", MOVED), (None, {**MOVED, "나 규칙_7825": ("C", "35")})])
def test_repeal_and_enactment_of_the_new_id(moved, text, expected):
    source, run = moved
    source.add("35", "C", "나 규칙", "20261006", "폐지제정")
    source.add("30", "B", "다 조례", "20261005")
    if text:
        raw = source.request("", {"MST": "35"}).content.decode()
        source.status["35"] = re.sub(r"<조문내용>.*?</조문내용>", f"<조문내용>{text}</조문내용>", raw, flags=re.S)
    assert run(code=3, moved=1, moved_held=1) == ["35"]
    assert owners() == expected
    assert run(moved=1) == ["30"]


def test_new_id_with_another_name_before_its_repeal(moved):
    source, run = moved
    source.add("25", "C", "마 규칙", "20260920")
    source.add("35", "C", "마 규칙", "20260925", "폐지")
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == ["25", "35"]
    assert run(moved=1) == ["30"]


def test_new_id_with_a_type_that_the_repository_does_not_store(moved):
    source, run = moved
    source.add("35", "C", "나 규칙", "20261005")
    source.rows[-1]["자치법규종류"] = "기타"
    source.add("36", "C", "나 규칙", "20261006", "폐지")
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == ["36"]
    assert source.requests == ["36"]


def test_new_id_does_not_get_a_revision_after_the_search_period(moved):
    source, run = moved
    source.add("35", "C", "나 규칙", "20261012", "폐지")
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == []


def test_history_of_the_new_id_without_an_answer(moved, monkeypatch):
    """The second read of the history fails. The other ordinances are published."""
    source, run = moved
    source.add("35", "C", "나 규칙", "20261006", "폐지")
    source.add("30", "B", "다 조례", "20261005")
    source.add("40", "D", "라 조례", "20261005")
    search = fetch_cache.search_ordinances

    def answer(**options):
        if source.searches.count("history") == 1 and options["nw"] == "2":
            raise requests.ConnectionError("OC=secret-key")
        return search(**options)
    monkeypatch.setattr(fetch_cache, "search_ordinances", answer)
    assert run(code=3, moved=1, moved_held=1) == ["40"]
    assert owners() == {**MOVED, "라 조례": ("D", "40")}


def test_history_is_read_again_only_for_a_new_id_that_the_lists_omit(moved):
    source, run = moved
    source.add("35", "C", "나 규칙", "20261006", "폐지")
    assert run(moved=1) == []
    assert source.searches == ["current", "history"]  # Nothing waits.
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == ["35"]
    assert source.searches == ["current", "history", "history", "current"]  # The last one confirms the repeal.


def test_history_is_not_read_again_for_a_current_new_id(moved):
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == []
    assert source.searches == ["current", "history"]


@pytest.mark.parametrize("kind", ["일부개정", "폐지", "타법폐지", "폐지제정"])
@pytest.mark.parametrize("moved_too", [True, False])
def test_newest_revision_of_the_new_id(published, kind, moved_too):
    """A repeal has no document, but it ends the hold only if the source did not move it."""
    source, run = published
    source.add("15", "C", "마 규칙", "20260905")
    assert run() == ["15"]
    source.add("25", "C", "마 규칙", "20260920", kind)
    if kind == "폐지제정":
        raw = source.request("", {"MST": "25"}).content.decode()
        source.status["25"] = re.sub(r"<조문내용>.*?</조문내용>", "<조문내용>마 규칙을 폐지한다.</조문내용>", raw, flags=re.S)
    assert run() == ["25"]
    move(source, "20", "C")
    if moved_too:
        move(source, "25", "D")
    source.add("30", "B", "다 조례", "20261005")
    if moved_too:
        assert run(code=3, moved=2 if kind == "일부개정" else 1, moved_held=1) == []
        assert owners()["나 규칙"] == ("B", "20")
    else:
        assert run(moved=1) == ["30"]


def test_lists_that_disagree_about_the_newer_revision_of_the_new_id(published, monkeypatch):
    source, run = published
    source.add("25", "C", "마 규칙", "20260915")
    assert run() == ["25"]
    move(source, "20", "C")
    source.add("30", "B", "다 조례", "20261005")
    disagree(monkeypatch, "2", "D", "25")
    assert run(code=3, moved=2, moved_held=1) == []


def test_newer_revision_of_the_new_id_that_the_source_removed(published):
    source, run = published
    source.add("25", "C", "마 규칙", "20260915")
    assert run() == ["25"]
    move(source, "20", "C")
    source.rows = [row for row in source.rows if row["자치법규일련번호"] != "25"]
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == []


def test_source_corrects_the_date_with_the_id(published):
    """Revision 20 is now the newest one of C, but its document has the old date."""
    source, run = published
    source.add("25", "C", "마 규칙", "20260915")
    assert run() == ["25"]
    row = source.rows.pop(-2)
    source.rows.append({**row, "자치법규ID": "C", "공포일자": "20260920"})
    source.add("30", "B", "다 조례", "20261005")
    assert run(code=3, moved=1, moved_held=1) == []


# The normal changes


def test_normal_revisions_are_not_held(published):
    source, run = published
    source.add("30", "B", "다 조례", "20261005")
    source.add("31", "A", "가 조례", "20261005", "폐지")
    assert run() == ["30", "31"]
    assert owners() == {"다 조례": ("B", "30")}
    source.add("32", "A", "가 조례", "20261006", "제정")
    assert run() == ["32"]
    source.add("50", "B", "다 조례", "20261007", "폐지")
    assert run() == ["50"]
    assert owners() == {"가 조례": ("A", "32")}


def test_overwritten_document_has_nothing_to_keep(published):
    """Another ordinance took the path of B before December 2026."""
    source, run = published
    source.add("21", "X", "나 규칙", "20260911")
    old_commit(source, "21")
    move(source, "20", "C")
    source.add("30", "B", "다 조례", "20261005")
    assert run() == ["30"]


def test_revision_that_the_run_does_not_select_does_not_wait(moved, period):  # noqa: F811
    """The source has no detail of the late revision, so the run skips it each day."""
    source, run = moved
    source.add("30", "B", "다 조례", "20261005")
    cache.add_no_result_serial("30")
    period("20261101~20261111")
    assert run(moved=1) == []


@pytest.mark.parametrize("kind", ["폐지", "폐지제정"])
def test_moved_repeal_does_not_hold_the_next_enactment(published, kind):
    source, run = published
    source.add("30", "B", "나 규칙", "20261005", kind)
    raw = source.request("", {"MST": "30"}).content.decode()
    source.status["30"] = re.sub(r"<조문내용>.*?</조문내용>", "<조문내용>나 규칙을 폐지한다.</조문내용>", raw, flags=re.S)
    assert run() == ["30"]
    move(source, "30", "C")
    source.add("40", "B", "나 규칙", "20261006", "제정")
    assert run() == ["40"]


# The runs without the full lists


@pytest.fixture(params=["fallback", "filter"])
def partial(moved, request):
    """Run without the full lists. The fallback also counts the missing list as an error."""
    source, run = moved
    if request.param == "filter":
        return source, run, ["--type", "조례"], {}
    source.lost.add("1")  # The full lists do not agree with their total.
    return source, run, [], {"list_errors": 1}


def test_new_name_waits_for_the_full_lists(partial, period, monkeypatch, caplog):  # noqa: F811
    source, run, options, errors = partial
    move(source, "20", "B")
    source.add("30", "B", "다 조례", "20261005")
    source.add("40", "A", "가 조례", "20261005")
    assert run(*options, code=3, renamed_held=1, **errors) == ["40"]
    assert owners() == {"가 조례": ("A", "40"), "나 규칙": ("B", "20")}
    assert "Hold 1 ordinances with a new name until a run without filters gets the full lists: ID=B." in caplog.text
    source.lost.clear()
    period("20261101~20261111")
    assert run() == ["30"]
    assert owners() == {"가 조례": ("A", "40"), "다 조례": ("B", "30")}


def test_name_of_the_detail_decides(partial):
    source, run, options, errors = partial
    move(source, "20", "B")
    source.add("30", "B", "나 규칙", "20261005")
    source.status["30"] = source.request("", {"MST": "30"}).content.decode().replace("나 규칙", "다 조례")
    assert run(*options, code=3, renamed_held=1, **errors) == []
    assert owners() == MOVED


def test_same_name_with_other_spaces_does_not_wait(partial):
    source, run, options, errors = partial
    move(source, "20", "B")
    source.add("30", "B", "나  규칙", "20261005")
    assert run(*options, code=3 if errors else 0, **errors) == ["30"]


@pytest.mark.parametrize("written", [False, True])
def test_new_name_after_a_killed_import(partial, written):
    """The work tree lost the old document, and can have the new one without a commit."""
    source, run, options, errors = partial
    move(source, "20", "B")
    source.add("30", "B", "다 조례", "20261005")
    before = git("rev-parse", "HEAD")
    if written:
        old_commit(source, "30")
        git("reset", "-q", "--mixed", before.strip())
    next(repository().rglob("나 규칙/본문.md")).unlink()
    assert run(*options, code=3, renamed_held=1, **errors) == []
    assert git("rev-parse", "HEAD") == before


def test_uncommitted_document_at_the_same_path(partial):
    """The names differ, but the path does not have the period. The killed import wrote the new document."""
    source, run, options, errors = partial
    move(source, "20", "B")
    source.add("30", "B", "나 규칙.", "20261005")
    before = git("rev-parse", "HEAD")
    assert old_commit(source, "30").endswith("/나 규칙/본문.md")
    git("reset", "-q", "--mixed", before.strip())
    assert run(*options, code=3, renamed_held=1, **errors) == []
    assert git("rev-parse", "HEAD") == before


def test_older_revision_with_another_name_is_reported(partial):
    """It cannot be published, so nothing waits for it."""
    source, run, options, errors = partial
    move(source, "20", "B")
    source.add("30", "B", "나 규칙", "20261010")
    assert run(*options, code=3 if errors else 0, **errors) == ["30"]
    source.add("25", "B", "나 규칙", "20261005")
    source.status["25"] = source.request("", {"MST": "25"}).content.decode().replace("나 규칙", "다 조례")
    assert run(*options, code=3, dropped=1, **errors) == []


def test_move_in_the_list_of_the_search_period(partial, caplog):
    """The name is the same, but the date search has the moved revision with its new ID."""
    source, run, options, errors = partial
    move(source, "20", "C")
    source.rows[-1]["공포일자"] = "20261002"
    source.add("30", "B", "나 규칙", "20261005")
    source.add("40", "A", "가 조례", "20261005")
    assert run(*options, code=3, moved=1, moved_held=1, **errors) == ["40"]
    assert owners() == {"가 조례": ("A", "40"), "나 규칙": ("B", "20")}


def test_fallback_uses_the_current_list(moved):
    """Only the history list failed. The name is the same, so only the ID in the current list shows the move."""
    source, run = moved
    source.add("30", "B", "나 규칙", "20261005")
    source.rows.insert(0, {**source.rows[0], "자치법규일련번호": "2", "공포일자": "20200101"})
    source.lost.add("2")
    assert run(code=3, list_errors=1, moved=1, moved_held=1) == []
    assert owners() == MOVED
