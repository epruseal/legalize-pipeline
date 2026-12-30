"""Restore the current documents that the commits of other ordinances removed (#277). The source is fake."""

import subprocess
import sys

import pytest

from ordinances import cache, import_ordinances, restore
from ordinances.converter import parse_ordinance_xml, reset_path_registry, xml_to_markdown
from tests.test_ordinances.test_full_lists import documents, late  # noqa: F401
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_not_found import ABSENT, period, repository, site  # noqa: F401


def git(*args):
    return subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repository()), *args],
                          check=True, capture_output=True, text=True).stdout


def old_commit(source, serial, *, at=None, remove=()):
    """Commit a revision as the collector did before December 2026: it did not look at the owner of a path."""
    raw = source.request("", {"MST": serial}).content
    reset_path_registry()
    path, text = xml_to_markdown(raw, use_registry=True)
    target = repository() / (at or path)
    for old in remove:
        (repository() / old).unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git("add", "-A")
    git("commit", "-q", "-m", import_ordinances.build_commit_msg(parse_ordinance_xml(raw)["metadata"]))
    return path


def owners():
    """Return the ordinance and the revision of each document, except Z."""
    found = {}
    for path in repository().rglob("본문.md"):
        fields = import_ordinances._frontmatter_from_markdown(path)
        if fields["자치법규ID"] != "Z":
            found[path.parent.name] = fields["자치법규ID"], fields["자치법규일련번호"]
    return found


@pytest.fixture
def overwritten(late):  # noqa: F811
    """B took the path of A, as in the commits 94f7320da4c, cad3828228c and 95c5e271d61."""
    source, run = late
    source.add("20", "B", "가 조례", "20260920")
    old_commit(source, "20")
    assert owners() == {"가 조례": ("B", "20")}
    return source, run


@pytest.fixture
def moved(late):  # noqa: F811
    """The source gave revision 20 of A the ID of B. Then B got its own revision, as in 2fb7f337753 and 623d072f6d9."""
    source, run = late
    source.add("20", "B", "가 조례", "20260910")
    path = old_commit(source, "20")
    source.add("30", "B", "나 조례", "20260920")
    old_commit(source, "30", remove=[path])
    source.rows[-2]["자치법규ID"] = "A"  # The source corrected the ID.
    assert owners() == {"나 조례": ("B", "30")}
    return source, run


def check(before, paths, serials):
    """The restoration only added the documents, and one commit for each. The old commits are still in the history."""
    assert git("merge-base", before, "HEAD").strip() == before
    assert sorted(git("diff", "--name-status", "--no-renames", before, "HEAD").splitlines()) == sorted(f"A\t{path}" for path in paths)
    messages = git("log", "--reverse", "--format=%B", f"{before}..HEAD")
    assert [line.split()[1] for line in messages.splitlines() if line.startswith("자치법규일련번호:")] == serials
    assert messages.count(restore.NOTE) == len(serials)
    assert git("status", "--porcelain") == ""


# The present importer


def test_importer_keeps_the_document_of_another_ordinance(late):  # noqa: F811
    source, run = late
    source.add("20", "B", "가 조례", "20260920")
    assert run() == ["20"]
    assert owners() == {"가 조례": ("A", "10"), "가 조례_7825": ("B", "20")}
    source.add("30", "B", "가 조례", "20260921")
    assert run() == ["30"]
    assert owners() == {"가 조례": ("A", "10"), "가 조례_7825": ("B", "30")}


def test_importer_keeps_the_older_document_when_the_source_moves_a_revision(late):  # noqa: F811
    """The new revision of A goes with the renamed B, but the older document of A stays."""
    source, run = late
    source.add("20", "B", "가 조례", "20260920")
    assert run() == ["20"]
    source.add("30", "B", "나 조례", "20260921")
    assert run() == ["30"]
    source.rows[-2]["자치법규ID"] = "A"
    assert run() == [] and owners() == {"가 조례": ("A", "10"), "나 조례": ("B", "30")}


# The restoration


def test_overwritten_document_returns_next_to_the_other_one(overwritten):
    source, run = overwritten
    assert run() == []  # The daily update does not select a revision of the history.
    before = git("rev-parse", "HEAD").strip()
    paths = restore.restore(repository(), ["A"], commit=True)
    assert owners() == {"가 조례": ("B", "20"), "가 조례_7825": ("A", "10")}
    check(before, paths, ["10"])
    assert git("log", "-1", "--format=%as").strip() == "2026-09-01"
    assert run() == []
    source.add("30", "A", "가 조례", "20260922")
    source.add("31", "B", "가 조례", "20260922")
    assert run() == ["30", "31"]
    assert owners() == {"가 조례": ("B", "31"), "가 조례_7825": ("A", "30")}


def test_other_ordinance_that_had_a_suffix_before(late):  # noqa: F811
    """B moved from its path with a suffix to the path of A."""
    source, run = late
    source.add("20", "B", "가 조례", "20260920")
    assert run() == ["20"]
    source.add("30", "B", "가 조례", "20260921")
    suffixed = next(path.relative_to(repository()) for path in repository().rglob("*_7825/본문.md"))
    old_commit(source, "30", remove=[suffixed])
    assert owners() == {"가 조례": ("B", "30")}
    before = git("rev-parse", "HEAD").strip()
    check(before, restore.restore(repository(), ["A"], commit=True), ["10"])
    assert owners() == {"가 조례": ("B", "30"), "가 조례_7825": ("A", "10")}


def test_revision_that_the_source_moved_returns_with_its_new_id(moved):
    source, run = moved
    cache.put_detail("20", source.request("", {"MST": "20"}).content.replace(b">A<", b">B<"), historical=True)
    assert run() == []
    before = git("rev-parse", "HEAD").strip()
    check(before, restore.restore(repository(), ["A"], commit=True), ["20"])
    assert owners() == {"가 조례": ("A", "20"), "나 조례": ("B", "30")}
    assert run() == []


def test_more_than_one_ordinance_and_a_second_run(overwritten, monkeypatch):
    source, run = overwritten
    source.add("40", "C", "다 조례", "20260921")
    source.add("50", "D", "라 조례", "20260922")
    assert run() == ["40", "50"]
    git("rm", "-q", *(str(path.relative_to(repository())) for path in repository().rglob("본문.md") if "다 조례" in str(path)))
    git("commit", "-q", "-m", "라 조례")
    before = git("rev-parse", "HEAD").strip()
    monkeypatch.setattr(sys, "argv", ["restore", "--repo", str(repository()), "--id", "C", "--id", "A", "--id", "C", "--commit"])
    restore.main()
    assert owners() == {"가 조례": ("B", "20"), "가 조례_7825": ("A", "10"), "다 조례": ("C", "40"), "라 조례": ("D", "50")}
    assert len(git("log", "--format=%h", f"{before}..HEAD").split()) == 2
    after = git("rev-parse", "HEAD")
    with pytest.raises(SystemExit, match="has a document"):
        restore.main()
    assert git("rev-parse", "HEAD") == after


def test_check_changes_nothing(overwritten, caplog):
    old = b"<old/>"
    cache.put_detail("10", old, historical=True)
    before = git("rev-parse", "HEAD")
    source, _ = overwritten
    assert [path.split("/")[-2] for path in restore.restore(repository(), ["A"])] == ["가 조례_7825"]
    assert "Would restore ordinance ID=A MST=10: " in caplog.text
    assert git("rev-parse", "HEAD") == before and git("status", "--porcelain") == ""
    assert cache.get_detail("10", historical=True) == old


def wrong_id(source):
    return ["A", "X"]


def has_a_document(source):
    return ["A", "B"]


def not_in_the_history(source):
    source.add("60", "E", "마 조례", "20260922")
    return ["A", "E"]


def incomplete_list(source):
    source.lost.add("10")
    return ["A"]


def failed_detail(source):
    source.status["10"] = 404
    return ["A"]


def absent_detail(source):
    source.status["10"] = ABSENT
    return ["A"]


def other_day(source):
    source.status["10"] = source.request("", {"MST": "10"}).content.decode().replace("20260901", "20260902")
    return ["A"]


def other_id(source):
    source.status["10"] = source.request("", {"MST": "10"}).content.decode().replace(">A<", ">B<")
    return ["A"]


def repeal_and_enact(source):
    source.rows[[row["자치법규일련번호"] for row in source.rows].index("10")]["제개정구분명"] = "폐지제정"
    source.remaining.add("A")
    return ["A"]


def repeal_only_in_the_list(source):
    repeal_and_enact(source)
    source.status["10"] = source.request("", {"MST": "10"}).content.decode().replace("폐지제정", "일부개정")
    return ["A"]


def repeal_only_in_the_detail(source):
    source.status["10"] = source.request("", {"MST": "10"}).content.decode().replace("일부개정", "폐지제정")
    assert "폐지제정" in source.status["10"]
    return ["A"]


def quoted_revision_of_another_document(source):
    """The same as the case before, but with other quotes."""
    path = next(path for path in repository().rglob("본문.md") if "가 조례" in str(path))
    path.write_text(path.read_text().replace("'20'", '"20"'))
    git("commit", "-qam", "나 조례")
    return revision_of_another_document(source)


def used_path(source):
    """The document at the path has no ID, so it does not reserve the path."""
    path = next(path for path in repository().rglob("본문.md") if "가 조례" in str(path))
    other = path.parent.with_name("가 조례_7825") / path.name
    other.parent.mkdir()
    other.write_text("---\n자치법규일련번호: 1\n자치법규ID: ''\n---\n")
    git("add", "-A")
    git("commit", "-qm", "나 조례")
    return ["A"]


def changed_document(source):
    next(repository().rglob("본문.md")).write_text("---\n자치법규ID: Y\n자치법규일련번호: 1\n---\n")
    return ["A"]


def revision_of_another_document(source):
    """The document of B still has the revision that the source gives to A now."""
    source.rows = [row for row in source.rows if row["자치법규ID"] != "A"]
    source.rows[[row["자치법규일련번호"] for row in source.rows].index("20")]["자치법규ID"] = "A"
    return ["A"]


def has_an_older_document(source):
    """The document of A is older than its current revision, which is in the history."""
    for path in list(repository().rglob("본문.md")):
        if "가 조례" in str(path):
            path.write_text(path.read_text().replace("'B'", "'A'").replace("'20'", "'9'").replace("20260920", "20260831"))
    git("commit", "-qam", "나 조례")
    return ["A"]


def newer_revision_in_the_history(source):
    git("commit", "-q", "--allow-empty", "-m", "가 조례\n\n공포일자: 2026-09-30\n자치법규ID: A\n자치법규일련번호: 99")
    return ["A"]


@pytest.mark.parametrize("fault, reason", [
    (wrong_id, "has 0 rows of ordinance ID=X"), (has_a_document, "ID=B MST=20 has a document"),
    (not_in_the_history, "No commit names MST=60"), (incomplete_list, "Cannot get the full current list"),
    (failed_detail, "MST=10: HTTPError"), (absent_detail, "MST=10: NoResultError"), (other_day, "MST=10: RuntimeError"),
    (other_id, "MST=10: RuntimeError"), (repeal_and_enact, "MST=10 is a repeal"), (repeal_only_in_the_list, "MST=10 is a repeal"), (repeal_only_in_the_detail, "MST=10 is a repeal"), (used_path, "path of a document to restore is in use"), (changed_document, "differ from HEAD"),
    (has_an_older_document, "ID=A MST=10 has a document"),
    (newer_revision_in_the_history, "newer revision of ordinance ID=A"),
])
def test_doubt_changes_nothing(overwritten, fault, reason):
    source, _ = overwritten
    identities = fault(source)
    before = git("rev-parse", "HEAD"), git("status", "--porcelain"), owners()
    with pytest.raises(SystemExit, match=reason):
        restore.restore(repository(), identities, commit=True)
    assert (git("rev-parse", "HEAD"), git("status", "--porcelain"), owners()) == before


def test_two_rows_of_an_ordinance_change_nothing(overwritten, monkeypatch):
    full_list = restore.full_list
    monkeypatch.setattr(restore, "full_list", lambda fetch: full_list(fetch) * 2)
    before = git("rev-parse", "HEAD")
    with pytest.raises(SystemExit, match="has 2 rows of ordinance ID=A"):
        restore.restore(repository(), ["A"], commit=True)
    assert git("rev-parse", "HEAD") == before


def test_import_without_a_commit_is_not_a_success(overwritten, monkeypatch, caplog):
    monkeypatch.setattr(restore, "import_from_cache", lambda *args, **kwargs: {"errors": 0})
    with pytest.raises(SystemExit):
        restore.restore(repository(), ["A"], commit=True)
    assert "only with these ordinances: A" in caplog.text


def test_other_changed_files_stay(overwritten):
    (repository() / "README.md").write_text("old\n")
    git("add", "README.md")
    git("commit", "-qm", "README")
    (repository() / "README.md").write_text("new\n")
    before = git("rev-parse", "HEAD").strip()
    restore.restore(repository(), ["A"], commit=True)
    assert git("diff", "--name-only", before, "HEAD").splitlines() == [f"{path.parent.relative_to(repository())}/본문.md"
                                                                     for path in repository().rglob("가 조례_7825/본문.md")]
    assert git("status", "--porcelain") == " M README.md\n" and (repository() / "README.md").read_text() == "new\n"


@pytest.mark.parametrize("error, stop", [(OSError, SystemExit), (KeyboardInterrupt, KeyboardInterrupt)])
def test_failed_commit_names_the_ordinances_that_are_left(overwritten, monkeypatch, caplog, error, stop):
    source, run = overwritten
    source.add("40", "C", "다 조례", "20260921")
    assert run() == ["40"]
    git("rm", "-q", *(str(path.relative_to(repository())) for path in repository().rglob("본문.md") if "다 조례" in str(path)))
    git("commit", "-q", "-m", "라 조례")
    commit = import_ordinances.commit_ordinance

    def fail_for_c(repo, path, message, date, identity, serial, **kwargs):
        if identity == "C":
            raise error("No space left on device")
        return commit(repo, path, message, date, identity, serial, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(import_ordinances, "commit_ordinance", fail_for_c)
        with pytest.raises(stop):
            restore.restore(repository(), ["A", "C"], commit=True)
    assert "only with these ordinances: C" in caplog.text
    assert owners() == {"가 조례": ("B", "20"), "가 조례_7825": ("A", "10")} and git("status", "--porcelain") == ""
    restore.restore(repository(), ["C"], commit=True)
    assert owners()["다 조례"] == ("C", "40")


@pytest.mark.parametrize("fault", [revision_of_another_document, quoted_revision_of_another_document])
def test_moved_revision_of_an_ordinance_that_is_not_current(overwritten, fault):
    """B is not in the current list, so it needs no document."""
    source, _ = overwritten
    identities = fault(source)
    before = git("rev-parse", "HEAD").strip()
    paths = restore.restore(repository(), identities, commit=True)
    assert owners() == {"가 조례": ("A", "20")}
    assert git("diff", "--name-status", before, "HEAD").splitlines() == [f"M\t{path}" for path in paths]
