"""Correct the document of a revision to which the source later gave another 자치법규ID (#299). The source is fake."""

import sys

import pytest

from ordinances import fetch_cache, git_engine, import_ordinances, rebuild, restore, update
from tests.test_ordinances.test_full_lists import late  # noqa: F401
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_moved_ids import move
from tests.test_ordinances.test_not_found import period, repository, site  # noqa: F401
from tests.test_ordinances.test_restore import git, old_commit, owners

A = {"가 조례": ("A", "10")}
WRONG = {**A, "나 조례": ("C", "15"), "라 조례": ("B", "20")}
CORRECT = {**A, "다 조례": ("B", "16"), "라 조례": ("C", "20")}
FOLDER = "서울특별시/_본청/조례"


def state():
    return git("rev-parse", "HEAD"), git("status", "--porcelain"), owners()


def blobs(revision="HEAD"):
    lines = git("ls-tree", "-r", revision).splitlines()
    return {line.partition("\t")[2].split("/")[-2]: line.split()[2] for line in lines if line.endswith("/본문.md")}


def changes(before):
    return sorted(git("diff", "--name-status", "--no-renames", before, "HEAD").splitlines())


@pytest.fixture
def misplaced(late):  # noqa: F811
    """The state of 제주: revision 20 is in the document of B, but the source gives it to C now. Revision 16 lost its document."""
    source, run = late
    source.add("15", "C", "나 조례", "20260903")
    source.add("16", "B", "다 조례", "20260904")
    assert run() == ["15", "16"]
    source.add("20", "B", "라 조례", "20260910")
    assert run() == ["20"]
    move(source, "20", "C")
    assert owners() == WRONG and run(moved=1) == []
    return source, run


@pytest.fixture
def waiting(late):  # noqa: F811
    """The state that #285 holds: revisions 30 and 31 of B wait, because they would remove revision 20 of C."""
    source, run = late
    source.add("20", "B", "라 조례", "20260910")
    assert run() == ["20"]
    move(source, "20", "C")
    source.add("30", "B", "다 조례", "20260920")
    source.add("31", "B", "다 조례", "20260921")
    assert run(code=3, moved=1, moved_held=1) == []
    return source, run


def fail(monkeypatch, serial, error=OSError):
    """Let the commit of a revision fail."""
    commit = import_ordinances.commit_ordinance

    def commit_ordinance(repo, path, message, date, identity, number, **options):
        if number == serial:
            raise error("No space left on device")
        return commit(repo, path, message, date, identity, number, **options)
    monkeypatch.setattr(import_ordinances, "commit_ordinance", commit_ordinance)


# The correction


@pytest.mark.parametrize("identities", [["C", "B"], ["B", "C"]])
def test_correction(misplaced, monkeypatch, caplog, identities):
    source, run = misplaced
    before, old = git("rev-parse", "HEAD").strip(), blobs()
    expected = [f"A\t{FOLDER}/다 조례/본문.md", f"D\t{FOLDER}/나 조례/본문.md", f"M\t{FOLDER}/라 조례/본문.md"]
    first = state()
    monkeypatch.setattr(sys, "argv", ["restore", "--repo", str(repository()), *(f"--id={identity}" for identity in identities)])
    restore.main()  # The command only shows the changes without --commit.
    assert state() == first and f"HEAD is {before}. Nothing is changed." in caplog.text
    assert all(line.replace("\t", " ") in caplog.text for line in expected)
    restore.restore(repository(), identities, commit=True)
    assert owners() == CORRECT and changes(before) == expected
    assert "not complete" not in caplog.text
    assert f"HEAD was {before} and is now {git('rev-parse', 'HEAD').strip()}." in caplog.text
    assert git("merge-base", before, "HEAD").strip() == before and git("status", "--porcelain") == ""
    assert git("log", "--reverse", "--format=%as", f"{before}..HEAD").split() == ["2026-09-04", "2026-09-10"]
    # The first commit only adds the lost document.
    assert {name: blob for name, blob in blobs("HEAD~1").items() if name != "다 조례"} == old
    assert blobs()["가 조례"] == old["가 조례"] and blobs()["하 조례"] == old["하 조례"]
    messages = git("log", "--reverse", "--format=%B%x00", f"{before}..HEAD").split("\0")
    assert restore.NOTE in messages[0]
    assert "정정: 원천이 자치법규ID를 바꾼 판의 문서를 다시 게시합니다(B -> C, legalize-pipeline #299)." in messages[1]


def test_updates_after_the_correction(misplaced):
    source, run = misplaced
    restore.restore(repository(), ["C", "B"], commit=True)
    assert run() == []  # There is no warning about a moved revision.
    source.add("30", "B", "다 조례", "20260920")
    source.add("31", "C", "마 조례", "20260921")
    assert run() == ["30", "31"]
    assert owners() == {**A, "다 조례": ("B", "30"), "마 조례": ("C", "31")}
    source.add("40", "B", "다 조례", "20260922", "폐지")
    source.add("41", "C", "마 조례", "20260923", "폐지")
    assert run() == ["40", "41"]
    assert owners() == A


def test_correction_ends_the_hold(waiting):
    source, run = waiting
    before = git("rev-parse", "HEAD").strip()
    restore.restore(repository(), ["C"], commit=True)
    assert owners() == {**A, "라 조례": ("C", "20")}
    assert changes(before) == [f"M\t{FOLDER}/라 조례/본문.md"]
    assert run() == ["30", "31"]
    assert owners() == {**A, "라 조례": ("C", "20"), "다 조례": ("B", "31")}


def test_same_names(late):  # noqa: F811
    """The restored document of B gets a suffix, because its path belongs to C now."""
    source, run = late
    source.add("16", "B", "라 조례", "20260904")
    source.add("20", "B", "라 조례", "20260910")
    assert run() == ["16", "20"]
    move(source, "20", "C")
    restore.restore(repository(), ["C", "B"], commit=True)
    found = owners()
    assert found.pop("라 조례") == ("C", "20") and sorted(found.values()) == [("A", "10"), ("B", "16")]
    assert run() == []


def test_document_moves_to_the_name_of_the_source(misplaced):
    """The source also changed the name, and it is the name of the older document of C."""
    source, run = misplaced
    source.rows[-1]["자치법규명"] = "나 조례"
    before = git("rev-parse", "HEAD").strip()
    restore.restore(repository(), ["C", "B"], commit=True)
    assert owners() == {**A, "다 조례": ("B", "16"), "나 조례": ("C", "20")}
    assert [line[0] for line in changes(before)] == ["A", "D", "M"]


def test_new_name_is_the_name_of_the_restored_document(misplaced):
    source, run = misplaced
    source.rows[-1]["자치법규명"] = "다 조례"
    restore.restore(repository(), ["C", "B"], commit=True)
    found = owners()
    assert found.pop("다 조례") == ("B", "16") and sorted(found.values()) == [("A", "10"), ("C", "20")]


def test_only_this_command_ignores_the_moved_revision(misplaced, monkeypatch):
    """The other commands count revision 20 for B, as before."""
    source, run = misplaced
    serials, newest = git_engine.committed_metadata(repository())
    assert newest["B"][1] == 20
    assert git_engine.committed_metadata(repository(), moved=("B", "20")) == (serials, {**newest, "B": ("2026-09-04", 16)})
    calls = []

    def committed_metadata(repo, **options):
        calls.append(options.get("moved"))
        return git_engine.committed_metadata(repo, **options)
    monkeypatch.setattr(import_ordinances, "committed_metadata", committed_metadata)
    monkeypatch.setattr(update, "_committed_metadata", committed_metadata)
    source.add("40", "D", "바 조례", "20261005")
    assert run(moved=1) == ["40"]
    monkeypatch.setattr(sys, "argv", ["import_ordinances", "--repo", str(repository()), "--commit"])
    import_ordinances.main()
    assert len(calls) >= 3 and set(calls) == {None}
    assert rebuild.main is import_ordinances.main
    calls.clear()
    restore.restore(repository(), ["C", "B"], commit=True)
    assert calls == [("B", "20")] * 2


# An incomplete correction


def test_other_change_is_reported(misplaced, monkeypatch, caplog):
    publish = restore.import_from_cache

    def import_from_cache(*args, **options):
        git("rm", "-q", "--ignore-unmatch", f"{FOLDER}/가 조례/본문.md")
        git("commit", "-q", "--allow-empty", "-m", "가 조례")
        return publish(*args, **options)
    monkeypatch.setattr(restore, "import_from_cache", import_from_cache)
    with pytest.raises(SystemExit):
        restore.restore(repository(), ["C", "B"], commit=True)
    assert "The restoration is not complete" in caplog.text and "only with these ordinances: none" in caplog.text


@pytest.mark.parametrize("error, stop", [(OSError, SystemExit), (KeyboardInterrupt, KeyboardInterrupt)])
def test_failure_of_the_first_commit_changes_nothing(misplaced, monkeypatch, caplog, error, stop):
    """The moved document must stay. It is the only sign that the source moved the revision."""
    before = state()
    with monkeypatch.context() as patch:
        fail(patch, "16", error)
        with pytest.raises(stop):
            restore.restore(repository(), ["C", "B"], commit=True)
    assert state() == before
    assert "only with these ordinances: B, C" in caplog.text
    restore.restore(repository(), ["B", "C"], commit=True)
    assert owners() == CORRECT


@pytest.mark.parametrize("error, stop", [(OSError, SystemExit), (KeyboardInterrupt, KeyboardInterrupt)])
def test_failure_of_the_second_commit(misplaced, monkeypatch, caplog, error, stop):
    source, run = misplaced
    with monkeypatch.context() as patch:
        fail(patch, "20", error)
        with pytest.raises(stop):
            restore.restore(repository(), ["C", "B"], commit=True)
    assert owners() == {**WRONG, "다 조례": ("B", "16")} and git("status", "--porcelain") == ""
    assert "only with these ordinances: C" in caplog.text
    restore.restore(repository(), ["C"], commit=True)
    assert owners() == CORRECT and run() == []


@pytest.mark.parametrize("raw", [None, b""])
def test_first_revision_without_a_commit_or_an_error(misplaced, monkeypatch, caplog, raw):
    """The import skips a detail that it cannot find in the cache, and it counts no error."""
    before = state()
    read = import_ordinances.iter_cached_entries
    with monkeypatch.context() as patch:
        patch.setattr(import_ordinances, "iter_cached_entries", lambda limit, serials: (
            (key, raw if key.endswith("16") else detail) for key, detail in read(limit, serials)))
        with pytest.raises(SystemExit):
            restore.restore(repository(), ["C", "B"], commit=True)
    assert state() == before
    assert "only with these ordinances: B, C" in caplog.text


# The refusals


def without_the_old_id(source):
    return ["C"]


def two_ids(source):
    source.rows.append({**source.rows[-1], "자치법규ID": "D"})
    return ["C", "B"]


def two_ids_of_the_lost_revision(source):
    source.rows.append({**source.rows[-2], "자치법규ID": "D"})
    assert source.rows[-1]["자치법규일련번호"] == "16"
    return ["C", "B"]


def lost_document_without_a_commit(source):
    """A killed run left revision 16 in the work tree, and Git does not show new files."""
    head = git("rev-parse", "HEAD").strip()
    old_commit(source, "16")
    git("reset", "-q", "--mixed", head)
    git("config", "status.showUntrackedFiles", "no")
    assert git("status", "--porcelain") == "" and owners()["다 조례"] == ("B", "16")
    return ["C"]


def newer_document_of_the_new_id_with_an_old_commit(source):
    """The commit of the document has no date line, as many old commits, and its own date is earlier."""
    path = repository() / f"{FOLDER}/나 조례/본문.md"
    path.write_text(path.read_text().replace("20260903", "20260930").replace("2026-09-03", "2026-09-30"))
    git("commit", "-qam", "나 조례")
    return ["C", "B"]


def copy_of_the_document(source, identity):
    path = repository() / f"{FOLDER}/라 조례/본문.md"
    other = path.parent.with_name("라 조례_2") / path.name
    other.parent.mkdir()
    other.write_text(path.read_text().replace("자치법규ID: 'B'", f"자치법규ID: '{identity}'"))
    git("add", "-A")
    git("commit", "-qm", "라 조례")
    return ["C", "B"]


def two_documents_of_the_revision(source):
    return copy_of_the_document(source, "D")


def document_without_an_id(source):
    copy_of_the_document(source, "")
    git("rm", "-q", f"{FOLDER}/라 조례/본문.md")
    git("commit", "-qm", "라 조례")
    return ["C", "B"]


def newer_revision_of_the_new_id(source):
    source.add("35", "C", "마 조례", "20260911")
    return ["C", "B"]


def older_document_of_the_new_id_moved_too(source):
    """Revision 15 is current for D, so the correction must not remove it with the document of C."""
    move(source, "15", "D")
    return ["C", "B"]


def waiting_revision_that_the_update_refuses(source):
    """Revision 19 is current for B, but it is older than the commit of revision 20."""
    source.add("19", "B", "다 조례", "20260909")
    return ["C"]


def newer_revision_of_the_old_id(source):
    git("commit", "-q", "--allow-empty", "-m", "다 조례\n\n공포일자: 2026-09-30\n자치법규ID: B\n자치법규일련번호: 99")
    return ["C", "B"]


def earlier_date(source):
    source.rows[-1]["공포일자"] = "20260909"
    return ["C", "B"]


def two_moves(source):
    move(source, "10", "D")
    return ["C", "B", "D"]


@pytest.mark.parametrize("fault, reason", [
    (without_the_old_id, "Also give --id B"), (two_ids, "gives MST=20 to ordinance ID=D"),
    (two_ids_of_the_lost_revision, "gives MST=16 to ordinance ID=D"),
    (lost_document_without_a_commit, "are not the documents of HEAD"),
    (newer_document_of_the_new_id_with_an_old_commit, "is newer than the row"),
    (two_documents_of_the_revision, "ID=C MST=20 has a document"), (document_without_an_id, "ID=C MST=20 has a document"),
    (newer_revision_of_the_new_id, "No commit names MST=35"),
    (older_document_of_the_new_id_moved_too, "gives MST=15 to ordinance ID=D"),
    (waiting_revision_that_the_update_refuses, "the update cannot publish"),
    (newer_revision_of_the_old_id, "newer revision of ordinance ID=B"),
    (earlier_date, "is newer than the row"), (two_moves, "moved 2 of these revisions"),
])
def test_doubt_changes_nothing(misplaced, fault, reason):
    source, _ = misplaced
    identities = fault(source)
    before = state()
    with pytest.raises(SystemExit, match=reason):
        restore.restore(repository(), identities, commit=True)
    assert state() == before


def test_newer_document_of_the_new_id(misplaced):
    """This is a limit: only the old document of revision 20 is wrong, and the command does not remove it."""
    source, run = misplaced
    source.add("35", "C", "마 조례", "20261002")
    assert run(moved=1) == ["35"]
    before = state()
    with pytest.raises(SystemExit, match="has a document"):
        restore.restore(repository(), ["C"], commit=True)
    assert state() == before


def test_current_list_that_omits_the_old_id(misplaced, monkeypatch):
    """A row moved between two pages: another row is there two times, and the total is correct."""
    source, run = misplaced
    search = fetch_cache.search_ordinances

    def answer(**options):
        result = search(**options)
        if source.searches.count("current") == 1:
            rows = result["ordinances"]
            result["ordinances"] = [rows[0] if row["자치법규ID"] == "B" else row for row in rows]
        return result
    monkeypatch.setattr(fetch_cache, "search_ordinances", answer)
    source.searches.clear()
    before = state()
    with pytest.raises(SystemExit, match="ID=B is not in the first current list"):
        restore.restore(repository(), ["C"], commit=True)
    assert state() == before
