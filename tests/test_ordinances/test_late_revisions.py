"""Warn once when a newer revision passes a revision from before the search period (#263)."""

import os
import re
import subprocess
import sys

import pytest

from ordinances import cache, detail_failure_allowlist, update
from tests.test_ordinances.test_incomplete_lists import world  # noqa: F401
from tests.test_ordinances.test_not_found import ABSENT, period, repository, site  # noqa: F401

PASSED = "A newer revision is now published. Only a rebuild can add this revision."
HELD = "The ordinance is held. Before the hold ends, a run with more --days can still add this revision."


@pytest.fixture
def late(site, period, caplog, capsys):  # noqa: F811
    """Publish revision 10 of A. Then the source also lists a revision of A from before the next search period."""
    source, serials = site
    source.add("10", "A", "가 조례", "20260901")
    period("20260901~20260911")
    update.main()
    source.add("20", "A", "가 조례", "20260920")
    source.add("30", "A", "가 조례", "20261010")
    period("20261001~20261011")
    caplog.set_level("INFO")

    def warnings(code=0):
        """Run an update. Return the serials and the advice of the warnings."""
        caplog.clear()
        source.requests.clear()
        capsys.readouterr()
        try:
            update.main()
            status = 0
        except SystemExit as stop:
            status = stop.code if isinstance(stop.code, int) else 1
        assert status == code, caplog.text
        found = re.findall(r"Late ordinance revision ID=A MST=(\d+) \(가 조례, \d{8}\) is before the search period "
                           r"and is not published\. (.*)", caplog.text)
        assert caplog.text.count("Late ordinance revision") == len(found)
        output = capsys.readouterr().out
        if found:
            assert f"::warning title=Late ordinance revisions::{len(found)} revisions " in output
            assert f"'late': {len(found)}" in caplog.text
        else:
            assert "Late ordinance revisions" not in output and "'late'" not in caplog.text
        return found
    return source, serials, warnings


def repeal(source, serial):
    """Return the detail of the revision as a repeal."""
    text, count = re.subn(r"<제개정정보>[^<]*", "<제개정정보>폐지", source.request("", {"MST": serial}).content.decode())
    assert count == 1
    return text


def remove_date_line(commit_day):
    """Make the last commit an old one: no date line, and a commit date that differs from the document."""
    git = ["git", "-C", str(repository())]
    message = subprocess.run([*git, "log", "-1", "--format=%B"], check=True, capture_output=True, text=True).stdout
    message = "\n".join(line for line in message.splitlines() if not line.startswith("공포일자:"))
    subprocess.run([*git, "commit", "--amend", "--date", f"{commit_day}T12:00:00+09:00", "-m", message], check=True,
                   capture_output=True, env={**os.environ, "GIT_COMMITTER_DATE": f"{commit_day}T12:00:00+09:00"})
    assert update._committed_metadata(repository())[1]["A"] == (commit_day, 10)


def test_passed_revisions_give_one_warning(late):
    source, serials, warnings = late
    source.rows.insert(0, {**source.rows[0], "자치법규일련번호": "5", "공포일자": "20200101"})  # The baseline omits it.
    source.rows.insert(3, {**source.rows[0], "자치법규일련번호": "21", "공포일자": "20260920"})
    source.add("40", "B", "나 조례", "20261010")
    assert warnings() == [("20", PASSED), ("21", PASSED)]
    assert serials() == ["10", "30", "40"]
    assert sorted(source.requests) == ["30", "40"]
    assert warnings() == []
    assert serials() == ["10", "30", "40"]


def test_same_day_uses_the_numeric_serial(late):
    source, _, warnings = late
    source.rows[1].update({"자치법규일련번호": "9", "공포일자": "20260901"})
    assert warnings() == []
    source.rows[1]["자치법규일련번호"] = "100"
    source.add("31", "A", "가 조례", "20261011")
    assert warnings() == []  # Revision 30 is already published.


def test_same_day_revision_with_a_larger_serial_is_newer(late):
    source, _, warnings = late
    source.rows[1].update({"자치법규일련번호": "100", "공포일자": "20260901"})
    assert warnings() == [("100", PASSED)]


def test_first_day_of_the_search_period_is_selected(late, period):  # noqa: F811
    source, serials, warnings = late
    period("20260920~20261011")
    assert warnings() == []
    assert serials() == ["10", "20", "30"]


def test_revision_after_the_search_period_gives_no_warning(late, period):  # noqa: F811
    source, serials, warnings = late
    source.rows[1]["공포일자"] = "20261012"
    source.rows.append(source.rows.pop(1))
    source.add("31", "A", "가 조례", "20261011")  # The list gives the last row as current.
    source.status["31"] = 404
    assert warnings(3) == []
    source.status.clear()
    assert warnings() == []
    assert serials() == ["10", "30", "31"]


@pytest.mark.parametrize("reason", ["absent", "known"])
def test_unpublished_newer_revision_gives_no_warning(late, monkeypatch, reason):
    """Nothing passes revision 20, and nothing holds the ordinance. The warning must not come each day."""
    source, serials, warnings = late
    if reason == "absent":
        source.status["30"] = ABSENT
    else:
        monkeypatch.setattr(detail_failure_allowlist, "is_listed", lambda serial, today=None: serial == "30")
    assert warnings() == warnings() == []
    assert serials() == ["10"]


def test_held_ordinance_can_still_get_the_revision(late, period):  # noqa: F811
    source, serials, warnings = late
    source.status["30"] = 404
    assert warnings(3) == [("20", HELD)]
    assert warnings(3) == [("20", HELD)]
    period("20260901~20261011")
    assert warnings(3) == []  # The run selects revision 20, and it waits for revision 30.
    source.status.clear()
    period("20261001~20261011")
    assert warnings() == []
    assert serials() == ["10", "20", "30"]


def test_fetch_error_gives_the_warning_only_after_the_publication(late):
    source, serials, warnings = late
    source.status["30"] = 500
    assert warnings(1) == []
    assert serials() == ["10"]
    source.status.clear()
    assert warnings() == [("20", PASSED)]


@pytest.mark.parametrize("record", ["known", "deferred", "unresolved", "absent"])
def test_recorded_revision_gives_no_warning(late, monkeypatch, record):
    source, serials, warnings = late
    if record == "known":
        monkeypatch.setattr(detail_failure_allowlist, "is_listed", lambda serial, today=None: serial == "20")
    elif record == "deferred":  # A filtered run does not select the deferred revisions.
        monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"20": source.rows[1]})
        monkeypatch.setattr(sys, "argv", [*sys.argv, "--org", "6110000"])
    elif record == "unresolved":
        cache.save_unresolved({"20": {"id": "A"}})
    else:
        cache.add_no_result_serial("20")
    assert warnings() == []
    assert serials() == ["10", "30"]


def test_absence_record_with_a_cached_detail_gives_a_warning(late):
    source, _, warnings = late
    cache.add_no_result_serial("20")
    cache.put_detail("20", source.request("", {"MST": "20"}).content, historical=True)
    assert warnings() == [("20", PASSED)]


@pytest.mark.parametrize("commit_day, issued, expected", [
    ("2026-12-01", "20260920", [("20", PASSED)]),  # The commit is later than the document.
    ("2026-08-01", "20260815", []),                # The commit is earlier than the document.
])
def test_old_commit_without_a_date_line(late, commit_day, issued, expected):
    source, _, warnings = late
    source.rows[1]["공포일자"] = issued
    remove_date_line(commit_day)
    assert warnings() == expected


def test_publication_after_a_repeal_starts_at_the_repeal(late):
    """The repeal removes the document, and the old commit has an earlier date. Revision 5 is older than revision 10."""
    source, serials, warnings = late
    source.rows.insert(0, {**source.rows[0], "자치법규일련번호": "5", "공포일자": "20260815"})
    source.status["30"] = repeal(source, "30")
    source.add("40", "A", "가 조례", "20261011")
    remove_date_line("2026-08-01")
    assert warnings() == [("20", PASSED)]
    assert len(list(repository().rglob("본문.md"))) == 1
    assert serials() == ["10", "30", "40"]


def test_failure_of_the_check_does_not_change_the_run(late, caplog):
    source, serials, warnings = late
    source.rows.insert(0, {**source.rows[0], "자치법규일련번호": "5", "공포일자": "20200101"})
    cache.add_no_result_serial("5")
    cache.detail_path("5", historical=True).mkdir(parents=True)
    assert warnings() == []
    assert serials() == ["10", "30"]
    record = next(record for record in caplog.records if "Could not check for late ordinance revisions" in record.message)
    assert record.levelname == "ERROR" and record.exc_info[0] is IsADirectoryError
    assert "ordinance update done" in caplog.text


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_check_does_not_hide_a_stop(late, monkeypatch, stop):
    def check(*args):
        raise stop
    monkeypatch.setattr(update, "_unselected_before_range", check)
    with pytest.raises(stop):
        update.main()


def test_list_without_the_newest_publication_gives_no_second_warning(late):
    """The publication decides the order. The list can omit a published revision."""
    source, serials, warnings = late
    assert warnings() == [("20", PASSED)]
    source.unlisted.add("30")
    source.add("40", "A", "가 조례", "20261011")
    source.status["40"] = 404
    assert warnings(3) == []
    source.status.clear()
    assert warnings() == []
    assert serials() == ["10", "30", "40"]


def test_date_of_the_detail_decides_if_a_revision_passed(late):
    """The list dates revision 30 after revision 20, but its detail does not."""
    source, serials, warnings = late
    source.rows[2]["공포일자"] = "20260915"
    source.status["30"] = source.request("", {"MST": "30"}).content.decode()
    source.rows[2]["공포일자"] = "20261010"
    assert warnings() == []
    source.add("40", "A", "가 조례", "20261011")
    assert warnings() == [("20", PASSED)]
    assert serials() == ["10", "30", "40"]


def test_each_revision_gives_one_warning_when_one_run_publishes_two(late):
    source, serials, warnings = late
    source.rows.insert(2, {**source.rows[0], "자치법규일련번호": "25", "공포일자": "20261005"})
    assert warnings() == [("20", PASSED)]
    assert serials() == ["10", "25", "30"]


def test_repeal_passes_a_revision(late):
    source, serials, warnings = late
    source.status["30"] = repeal(source, "30")
    assert warnings() == [("20", PASSED)]
    assert serials() == ["10", "30"]
    assert not list(repository().rglob("본문.md"))


def test_incomplete_history_gives_the_warning_only_after_the_publication(late):
    source, serials, warnings = late
    source.rows.insert(2, {**source.rows[0], "자치법규일련번호": "25", "공포일자": "20261005"})
    source.lost.add("25")
    assert warnings(1) == []
    source.lost.clear()
    assert warnings() == [("20", PASSED)]
    assert serials() == ["10", "25", "30"]


def test_run_without_a_commit_gives_no_warning(late, monkeypatch):
    _, _, warnings = late
    monkeypatch.setattr(sys, "argv", [argument for argument in sys.argv if argument != "--commit"])
    assert warnings() == []
