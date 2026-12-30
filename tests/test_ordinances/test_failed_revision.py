"""Hold the newer revisions of an ordinance when an older one fails (#262). The source is fake."""

import re
import subprocess
import sys

import pytest

from core import attachments
from ordinances import cache, import_ordinances, update
from tests.test_ordinances.test_full_lists import documents, late, older_row  # noqa: F401
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_not_found import held, period, repository, site  # noqa: F401


@pytest.fixture
def broken(monkeypatch):
    """Make a step fail for some revisions, until the test clears the set."""
    faults = set()
    render = import_ordinances.xml_to_markdown

    def fail_render(raw, **kwargs):
        if any(f"<자치법규일련번호>{serial}<".encode() in raw for step, serial in faults if step == "render"):
            raise ValueError("render")
        return render(raw, **kwargs)

    def wrap(name, position):
        real = getattr(import_ordinances, name)

        def commit(*args, **kwargs):
            serial = args[position]
            if ("commit", serial) in faults:
                raise OSError("commit")
            if ("no commit", serial) in faults:
                return False
            result = real(*args, **kwargs)
            if ("after", serial) in faults:
                raise OSError("after the commit")
            return result
        monkeypatch.setattr(import_ordinances, name, commit)
    monkeypatch.setattr(import_ordinances, "xml_to_markdown", fail_render)
    wrap("commit_ordinance", 5)
    wrap("commit_ordinance_deletion", 4)
    return faults


def spoil(raw):
    """Make a detail that the parser refuses, but the fetch accepts. The number of the article is not an integer."""
    result = re.sub(r"<조문번호>\d+<", "<조문번호>²<", raw.decode()).encode()
    assert result != raw
    return result


def unreadable(source, serial):
    source.status[serial] = spoil(source.request("", {"MST": serial}).content).decode()


def clean():
    return subprocess.run(["git", "-C", str(repository()), "status", "--porcelain"], check=True, capture_output=True).stdout == b""


@pytest.mark.parametrize("days", [("20260920", "20260921"), ("20261010", "20261011")], ids=["late", "in-period"])
@pytest.mark.parametrize("step", ["render", "commit", "no commit"])
def test_newer_revision_waits_for_a_failed_one(late, broken, caplog, step, days):  # noqa: F811
    source, run = late
    source.add("20", "A", "가 조례", days[0])
    source.add("30", "A", "가 조례", days[1])
    source.add("40", "B", "나 조례", days[1])
    broken.add((step, "20"))
    assert run(code=1, missing=1) == ["40"]
    assert "'waiting': 1" in caplog.text and "Ordinance ID=A MST=30 waits for a failed revision" in caplog.text
    assert run(code=1, missing=1) == [] and clean()
    broken.clear()
    assert run() == ["20", "30"]
    assert documents() == ["가 조례", "나 조례"] and run() == [] and held() == []


def test_full_lists_find_the_waiting_revisions_after_the_search_period(late, broken, period):  # noqa: F811
    """The run needs no record of the failure."""
    source, run = late
    source.add("20", "A", "가 조례", "20261010")
    source.add("30", "A", "가 조례", "20261011")
    broken.add(("render", "20"))
    assert run(code=1, missing=1) == [] and held() == []
    period("20261201~20261211")
    assert run(code=1, missing=1) == [] and held() == []
    broken.clear()
    assert run() == ["20", "30"]


def test_older_revision_does_not_wait(late, broken):  # noqa: F811
    source, run = late
    for serial, day in (("20", "20260920"), ("31", "20260921"), ("4", "20260921"), ("40", "20260922")):
        source.add(serial, "A", "가 조례", day)
    broken.add(("render", "31"))
    assert run(code=1, missing=1) == ["20", "4"]  # Revision 4 is older, because it has the same day and a smaller number.
    broken.clear()
    assert run() == ["31", "40"]


def test_unreadable_detail_holds_only_the_newer_revisions(late):  # noqa: F811
    """The list gives the order of a detail that the parser refuses."""
    source, run = late
    for serial, day in (("20", "20260920"), ("30", "20260921"), ("40", "20260922")):
        source.add(serial, "A", "가 조례", day)
    unreadable(source, "30")
    assert run(code=1, missing=1) == ["20"]
    source.status.clear()
    assert run() == ["30", "40"]


@pytest.mark.parametrize("day, version", [("", ()), ("20260230", ()), ("20260920", ("2026-09-20", 20))])
def test_list_row_without_a_date_does_not_give_the_order(late, day, version):  # noqa: F811
    source, _ = late
    source.add("20", "A", "가 조례", day)
    details, failed = [("20", spoil(source.request("", {"MST": "20"}).content))], {}
    listed = {"20": import_ordinances._document_key(source.rows[-1])}
    import_ordinances._select_candidates(None, details, True, {"errors": 0}, failed, listed)
    assert failed == {"20": ("A", version)}


def test_oldest_of_two_failures_decides(late, broken):  # noqa: F811
    source, run = late
    for serial, day in (("20", "20260920"), ("30", "20260921"), ("40", "20260922")):
        source.add(serial, "A", "가 조례", day)
    broken.update({("render", "20"), ("render", "40")})
    assert run(code=1, missing=2) == []
    broken.clear()
    assert run() == ["20", "30", "40"]


def test_error_after_the_commit_does_not_hold_the_newer_revision(late, broken):  # noqa: F811
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20260921")
    broken.add(("after", "20"))
    assert run(code=1) == ["20", "30"]


def test_failure_before_the_commit_holds_after_an_error_after_a_commit(late, broken, monkeypatch):  # noqa: F811
    """The document of revision 20 cannot be read, so the order of revision 30 is not known."""
    source, run = late
    for serial, day in (("20", "20260920"), ("30", "20260921"), ("40", "20260922")):
        source.add(serial, "A", "가 조례", day)
    broken.add(("after", "20"))
    read, reads = import_ordinances._frontmatter_from_markdown, []

    def fail_once(path):
        fields = read(path)
        if str(fields["자치법규일련번호"]) == "20" and not reads:
            reads.append(path)
            raise OSError("read")
        return fields
    monkeypatch.setattr(import_ordinances, "_frontmatter_from_markdown", fail_once)
    assert run(code=1, missing=1) == ["20"] and reads


def test_untracked_files_setting_does_not_hide_a_revision_without_a_commit(late, broken):  # noqa: F811
    source, run = late
    source.add("20", "B", "나 조례", "20261010")
    source.add("30", "B", "나 조례", "20261011")
    subprocess.run(["git", "-C", str(repository()), "config", "status.showUntrackedFiles", "no"], check=True)
    broken.add(("no commit", "20"))
    assert run(code=1, missing=1) == []
    broken.clear()
    assert run() == ["20", "30"]


def test_serial_in_the_text_of_a_repeal_is_not_a_commit(late, monkeypatch):  # noqa: F811
    """The commit of a repeal can have the text of the source, and the duplicate check then finds the serial in it."""
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20260921")
    subprocess.run(["git", "-C", str(repository()), "commit", "-q", "--allow-empty", "-m",
                    "조례: 다 조례 (폐지)\n\n자치법규ID: C\n자치법규일련번호: 5\n\n자치법규일련번호: 20"], check=True)
    assert run(code=1, missing=1) == []


# The repeals


@pytest.mark.parametrize("step", ["render", "commit", "no commit"])
def test_failed_repeal_holds_the_next_enactment(late, broken, step):  # noqa: F811
    source, run = late
    source.add("20", "A", "가 조례", "20260920", "폐지")
    source.add("30", "A", "가 조례", "20260921", "제정")
    broken.add((step, "20"))
    assert run(code=1, missing=1) == [] and documents() == ["가 조례"] and clean()
    broken.clear()
    assert run() == ["20", "30"] and documents() == ["가 조례"]


@pytest.mark.parametrize("unread", [False, True], ids=["render", "parse"])
def test_repeal_before_a_failed_enactment_does_not_remove_the_document(late, broken, unread):  # noqa: F811
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("21", "A", "가 조례", "20260921", "폐지")
    source.add("30", "A", "가 조례", "20260922", "제정")
    if unread:
        unreadable(source, "30")
    else:
        broken.add(("render", "30"))
    assert run(code=1, missing=1) == ["20"] and documents() == ["가 조례"]
    broken.clear()
    source.status.clear()
    assert run() == ["21", "30"] and documents() == ["가 조례"]


@pytest.mark.parametrize("failed, expected", [("20", []), ("30", ["20"])])
def test_failed_revision_of_an_approved_repeal_is_not_a_changed_repeal(late, broken, caplog, failed, expected):  # noqa: F811
    source, run = late
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20260921", "폐지")
    source.add("40", "B", "나 조례", "20260921")
    broken.add(("render", failed))
    assert run(code=1, missing=1) == [*expected, "40"]
    assert ("'waiting': 1" in caplog.text) == (failed == "20")
    assert documents() == ["가 조례", "나 조례"]
    broken.clear()
    assert run() == (["30"] if expected else ["20", "30"]) and documents() == ["나 조례"]


@pytest.mark.parametrize("step", ["render", "parse"])
@pytest.mark.parametrize("older, failed", [
    ([("20", "20261003", "폐지")], "20"),
    ([("8", "20261002", "폐지"), ("9", "20261003", "일부개정")], "9"),
], ids=["repeal", "body-after-a-repeal"])
def test_failure_older_than_the_publication_does_not_hold_the_last_repeal(late, broken, older, failed, step):  # noqa: F811
    source, run = late
    source.add("30", "A", "가 조례", "20261005", "제정")
    assert run() == ["30"]
    for serial, day, kind in reversed(older):
        older_row(source, 0, serial, day, 제개정구분명=kind)
    source.add("40", "A", "가 조례", "20261010", "폐지")
    if step == "parse":
        unreadable(source, failed)
    else:
        broken.add(("render", failed))
    expected = {"dropped": len(older) - 1} if len(older) > 1 else {}
    assert run(code=1, missing=1, **expected) == ["40"] and documents() == []


# The import of the cache


@pytest.fixture
def imported(late, monkeypatch):  # noqa: F811
    """Import the full cache. Return the new serials and the exit code."""
    source, _ = late
    # The import reads the full cache. Remove the detail that is not in the fake source.
    for key in cache.list_cached_ids():
        historical = key.startswith("history/")
        serial = key.removeprefix("history/")
        if b"12345" in cache.get_detail(serial, historical=historical):
            cache.detail_path(serial, historical=historical).unlink()

    def run(serials):
        before = serials()
        monkeypatch.setattr(sys, "argv", ["import", "--repo", str(repository()), "--commit"])
        try:
            import_ordinances.main()
            code = 0
        except SystemExit:
            code = 1
        return serials()[len(before):], code

    def put(serial, identity, name, day, kind="일부개정", change=lambda raw: raw):
        source.add(serial, identity, name, day, kind)
        cache.put_detail(serial, change(source.request("", {"MST": serial}).content), historical=True)
    return put, run


def test_import_ignores_a_failed_revision_that_is_older_than_the_publication(imported, broken, site):  # noqa: F811
    put, run = imported
    put("5", "A", "가 조례", "20200101")
    put("20", "A", "가 조례", "20260920")
    broken.add(("render", "5"))
    assert run(serials=site[1]) == (["20"], 1)


def test_import_continues_after_an_older_revision(imported, site):  # noqa: F811
    """The publication refuses revision 5. That is not a failure of the revision."""
    put, run = imported
    put("5", "A", "가 조례", "20200101")
    put("20", "A", "가 조례", "20260920")
    assert run(serials=site[1]) == (["20"], 1)


@pytest.mark.parametrize("change", [
    spoil,
    lambda raw: spoil(raw).replace("<자치법규ID>A<".encode(), "<자치법규ID ><!-- ID -->A<".encode()),
    lambda raw: spoil(raw).replace("<자치법규ID>".encode(), "<자치법\0규ID>\0".encode()),
    lambda raw: raw[:raw.index("<조문>".encode())] if "<조문>".encode() in raw else raw[:-20],
], ids=["number", "space-and-comment", "nul", "incomplete"])
def test_import_holds_the_ordinance_of_an_unreadable_detail(imported, site, caplog, change):  # noqa: F811
    """No list gives the order, so all the revisions of the ordinance wait."""
    put, run = imported
    put("20", "A", "가 조례", "20260920")
    put("30", "A", "가 조례", "20260921", change=change)
    put("40", "B", "나 조례", "20260921")
    assert run(serials=site[1]) == (["40"], 1)
    assert "'waiting': ['20']}" in caplog.text  # Revision 10 is in the history.
    put("30", "A", "가 조례", "20260921")
    assert run(serials=site[1]) == (["20", "30"], 0)


@pytest.mark.parametrize("history", [True, False], ids=["old-file", "history-file"])
def test_import_uses_the_other_copy_of_an_unreadable_detail(imported, site, history):  # noqa: F811
    put, run = imported
    put("20", "A", "가 조례", "20260920")
    put("30", "A", "가 조례", "20260921")
    good = cache.get_detail("20", historical=True)
    cache.put_detail("A", spoil(good) if history else good)
    if not history:
        cache.put_detail("20", spoil(good), historical=True)
    assert run(serials=site[1]) == (["20", "30"], 1)


def test_rebuild_holds_the_newer_revisions_and_the_last_repeal(imported, broken, site):  # noqa: F811
    put, run = imported
    put("20", "B", "나 조례", "20260920")
    put("21", "B", "나 조례", "20260921", "폐지")
    put("30", "B", "나 조례", "20260922", "제정")
    put("31", "B", "나 조례", "20260923")
    broken.add(("render", "30"))
    assert run(serials=site[1]) == (["20"], 1) and documents() == ["가 조례", "나 조례"]
    broken.clear()
    assert run(serials=site[1]) == (["21", "30", "31"], 0)


def test_import_does_not_wait_for_a_committed_revision(imported, site):  # noqa: F811
    """A copy of a committed revision is damaged now."""
    put, run = imported
    put("20", "A", "가 조례", "20260920")
    cache.put_detail("10", spoil(cache.get_detail("10", historical=True)), historical=True)
    assert run(serials=site[1]) == (["20"], 1)


def test_import_continues_after_a_document_that_is_the_same(imported, site):  # noqa: F811
    """The commit of revision 10 has no serial, so the import writes the same text again."""
    put, run = imported
    subprocess.run(["git", "-C", str(repository()), "commit", "-q", "--amend", "-m", "가 조례\n\n자치법규ID: A"], check=True)
    put("20", "A", "가 조례", "20260920")
    assert run(serials=site[1]) == (["20"], 0)


@pytest.fixture
def prepared(monkeypatch, attachment_store):
    """Replace the download and kordoc. Return the keys that the run requests."""
    keys = []

    def download(self, url):
        keys.append(attachments.link_key(url))
        return attachments.FetchResult("ok", 1, b"%PDF " + keys[-1].encode(), "pdf")
    monkeypatch.setattr(attachments.Fetcher, "download", download)
    monkeypatch.setattr(attachments, "kordoc_version", lambda executable: "test")
    monkeypatch.setattr(attachments, "_run_kordoc", lambda *args: ("ok", "변환 본문\n"))
    return keys


def with_key(source, serial):
    """Give the detail of one revision its own attachment. The key is the serial."""
    raw = source.request("", {"MST": serial}).content.decode()
    source.status[serial] = raw.replace("</자치법규>", f"""<별표단위><별표번호>1</별표번호><별표첨부파일명>
        http://www.law.go.kr/flDownload.do?gubun=ELIS&amp;flSeq={serial}&amp;flNm=test</별표첨부파일명></별표단위></자치법규>""")
    assert source.status[serial] != raw


def test_unreadable_detail_does_not_stop_the_attachment_preparation(late, prepared, attachment_store):  # noqa: F811
    """#291."""
    source, run = late
    for serial, identity, name, day in (("20", "A", "가 조례", "20260920"), ("30", "A", "가 조례", "20260921"),
                                        ("40", "A", "가 조례", "20260922"), ("50", "B", "나 조례", "20260921")):
        source.add(serial, identity, name, day)
        with_key(source, serial)
    readable = source.status["30"]
    source.status["30"] = spoil(readable.encode()).decode()
    assert run("--prepare-attachments", code=1, missing=1) == ["20", "50"] and clean()
    assert "30" not in prepared and not attachment_store.dir("30").exists()
    source.status["30"] = readable
    assert run("--prepare-attachments") == ["30", "40"] and sorted(set(prepared)) == ["20", "30", "40", "50"]


@pytest.mark.parametrize("change", [
    spoil,
    lambda raw: raw[:-20],
    lambda raw: raw.replace(b'encoding="UTF-8"', b'encoding="x-invalid"'),
    lambda raw: raw.replace(b'encoding="UTF-8"', b'encoding="EUC-KR"'),
    lambda raw: raw.replace("<자치법규일련번호>20<".encode(), "<자치법규일련번호>21<".encode()),
    lambda raw: raw.replace("<자치법규일련번호>20<".encode(), "<자치법규일련번호>21<".encode()).replace(">조례<".encode(), ">기타<".encode()),
], ids=["number", "incomplete", "unknown-encoding", "multi-byte-encoding", "serial", "serial-and-type"])
def test_preparation_without_a_commit_continues_after_an_unusable_cached_detail(late, prepared, monkeypatch, caplog, change):  # noqa: F811
    """This run does not request a cached detail again, so the cache can also have damaged XML or another revision."""
    source, _ = late
    for serial, identity, name in (("20", "A", "가 조례"), ("50", "B", "나 조례")):
        source.add(serial, identity, name, "20261005")
        with_key(source, serial)
    cache.put_detail("20", change(source.status["20"].encode()), historical=True)
    monkeypatch.setattr(sys, "argv", [argument for argument in sys.argv if argument != "--commit"] + ["--prepare-attachments"])
    with pytest.raises(SystemExit) as stop:
        update.main()
    assert str(stop.value).startswith("Ordinance update failed: errors=1, ") and "'errors': 1" in caplog.text
    assert prepared == ["50"] and documents() == ["가 조례", "나 조례"]


@pytest.mark.parametrize("encoding", ["x-invalid", "EUC-KR"])
@pytest.mark.parametrize("prepare", [False, True])
def test_old_cache_file_with_an_unusable_encoding_does_not_stop_the_run(late, prepared, monkeypatch, prepare, encoding):  # noqa: F811
    """The file has the serial as its name, but nothing proves that it has this revision. The run requests the detail."""
    source, _ = late
    for serial, identity, name in (("20", "A", "가 조례"), ("50", "B", "나 조례")):
        source.add(serial, identity, name, "20261005")
        with_key(source, serial)
    cache.put_detail("20", source.status["20"].encode().replace(b"UTF-8", encoding.encode()))
    assert cache.get_detail("20", historical=True) is None
    monkeypatch.setattr(sys, "argv", [argument for argument in sys.argv if argument != "--commit"]
                        + ["--prepare-attachments"] * prepare)
    update.main()
    assert documents() == ["가 조례", "나 조례"] and prepared == ["20", "50"] * prepare


@pytest.mark.parametrize("fault", ["damaged", "pending"])
def test_attachment_cache_stops_the_run_with_an_unreadable_detail(late, prepared, attachment_store, monkeypatch, fault):  # noqa: F811
    source, _ = late
    for serial, identity, name in (("20", "A", "가 조례"), ("50", "B", "나 조례")):
        source.add(serial, identity, name, "20261005")
        with_key(source, serial)
    source.status["20"] = spoil(source.status["20"].encode()).decode()
    if fault == "damaged":
        attachment_store.write("50", "meta.json", "[]")
    else:
        monkeypatch.setattr(attachments.Fetcher, "download",
                            lambda self, url: attachments.FetchResult("failed", 3, reason="http_503"))
    head = subprocess.run(["git", "-C", str(repository()), "rev-parse", "HEAD"], check=True, capture_output=True).stdout
    sys.argv.append("--prepare-attachments")
    with pytest.raises(attachments.AttachmentCacheError if fault == "damaged" else attachments.AttachmentPending):
        update.main()
    assert clean() and head == subprocess.run(["git", "-C", str(repository()), "rev-parse", "HEAD"], check=True,
                                              capture_output=True).stdout
