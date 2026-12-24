"""One unavailable version or version list holds only its law (#215). Upstream is fake and the Git repository is real."""

import json
import logging
import re
import sys
from datetime import date, timedelta

import pytest

from core.recovery import RecoveryPending, ledger_path
from laws import cache, current_list, detail_failure_allowlist, failures, fetch_cache, generate_metadata, holds, update
from tests.test_laws.test_current_list import DAMAGES, NO_LAW, RECENT, commits, list_in_cache, publish, repo, upstream  # noqa: F401

LATER, LAST = ((date.today() - timedelta(days=days)).strftime("%Y%m%d") for days in (2, 1))
COMPARE = pytest.mark.parametrize("compare", ["on", "off", "damaged"])


@pytest.fixture
def run(upstream, monkeypatch, caplog):  # noqa: F811
    """Run the command. Return the error type, or None."""
    caplog.set_level(logging.INFO)

    def call(compare="on", *options):
        upstream.damage = DAMAGES["short"] if compare == "damaged" else None
        monkeypatch.setattr(sys, "argv", [
            "laws.update", "--backfill-missing-from-cache", *(["--no-compare-current"] if compare == "off" else []), *options])
        caplog.clear()
        upstream.requests.clear()
        try:
            update.main()
        except SystemExit as exc:
            if exc.code != 3:  # daily-laws-update.yml reads this number.
                raise
            return type(exc.__cause__)
        except current_list.CurrentListError as exc:
            return type(exc)
    return call


def held(caplog):
    """Return the laws in the hold messages. Their number must equal the number in the last message."""
    laws = set(re.findall(r"Hold (?:MST=\d+ )?law_id=(\d+) \([^)]+\): \S", caplog.text))
    assert re.search(rf"Update done: committed=\d+, errors=\d+, held={len(laws)}$", caplog.text, re.M)
    return laws


@COMPARE
@pytest.mark.parametrize("fault", ["request", "notice"])
@pytest.mark.parametrize("old", ["100", None])
def test_unavailable_version_holds_only_its_law(repo, upstream, caplog, run, compare, fault, old):  # noqa: F811
    """The list of the search window gives version 200. The law has a published version or none."""
    if old:
        upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    upstream.add("600", "20240101", name="새법", identity="009999")
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    for mst in filter(None, [old, "600"]):
        publish(repo, upstream, mst)
    first = commits(repo)
    if fault == "request":
        upstream.broken.add("200")
    else:
        upstream.answers["200"] = NO_LAW
    damaged = current_list.CurrentListError if compare == "damaged" else None
    for _ in range(2):
        assert run(compare) is (damaged or update.IncompleteUpdate)
        assert commits(repo) == first + ["700"]
        assert set(json.loads((repo / "metadata.json").read_text())) == {*filter(None, [old]), "700"}
        assert held(caplog) == {"001234"} and "MST=300 law_id=001234 (민법)" in caplog.text
        assert "Unpublished versions with a failure: MST 200\n" in caplog.text
        assert re.search(r"Hold MST=300 .*MST 200", caplog.text)
        assert cache.get_detail("300") is None and cache.get_detail("700")
    upstream.broken.clear(), upstream.answers.clear()
    assert run(compare) is damaged
    assert commits(repo) == first + ["700", "200", "300"]
    assert not held(caplog) and not ledger_path(repo).exists()


@COMPARE
def test_failure_before_the_published_version_does_not_hold(repo, upstream, caplog, run, compare):  # noqa: F811
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "200")
    upstream.broken.add("100")
    assert run(compare) is (current_list.CurrentListError if compare == "damaged" else update.IncompleteUpdate)
    assert commits(repo) == ["200", "300"] and not held(caplog)
    assert cache.get_detail("300")


@COMPARE
def test_version_that_is_not_in_force_waits(repo, upstream, caplog, run, compare):  # noqa: F811
    """The comparison ends at the current version, so it does not see the failure of 200."""
    upstream.add("100", RECENT, current=True)
    upstream.add("200", LATER)
    upstream.add("300", LAST)
    publish(repo, upstream, "100")
    upstream.broken.add("200")
    damaged = current_list.CurrentListError if compare == "damaged" else None
    assert run(compare) is (damaged or update.IncompleteUpdate)
    assert commits(repo) == ["100"] and held(caplog) == {"001234"}
    upstream.broken.clear()
    assert run(compare) is damaged
    assert commits(repo) == ["100", "200", "300"]


@COMPARE
@pytest.mark.parametrize("case", ["undated", "other law"])
def test_failure_of_an_unknown_order_or_law_holds(repo, upstream, caplog, run, compare, case):  # noqa: F811
    """The version list has no 법령ID, so a failure can belong to each law with the same title."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601", identity="001234" if case == "undated" else "005678")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    upstream.broken.add("200")
    if case == "undated":
        upstream.undated.add("200")
    assert run(compare)
    assert commits(repo) == ["100"] and held(caplog) == {"001234"}
    upstream.broken.clear()
    assert run(compare) is (current_list.CurrentListError if compare == "damaged" else None)
    assert sorted(commits(repo)) == ["100", "200", "300"] and commits(repo).index("200") < commits(repo).index("300")
    assert not ledger_path(repo).exists()


@COMPARE
@pytest.mark.parametrize("fault", ["request", "empty", "lost"])
def test_unusable_version_list_holds_only_its_law(repo, upstream, monkeypatch, caplog, run, compare, fault):  # noqa: F811
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    upstream.add("600", "20240101", name="새법", identity="009999")
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    publish(repo, upstream, "100")
    publish(repo, upstream, "600")
    original = upstream._history
    if fault == "request":
        monkeypatch.setattr(upstream, "_history", lambda name: original(name) if name != "민법" else 1 / 0)
    elif fault == "empty":
        upstream.empty_lists.add("민법")
    else:
        upstream.lost_rows.update({"200", "300"})
    damaged = current_list.CurrentListError if compare == "damaged" else None
    assert run(compare) is (damaged or update.IncompleteUpdate)
    assert commits(repo) == ["100", "600", "700"] and held(caplog) == {"001234"}
    assert cache.get_detail("300") is None
    monkeypatch.setattr(upstream, "_history", original)
    upstream.empty_lists.clear(), upstream.lost_rows.clear()
    assert run(compare) is damaged
    assert commits(repo) == ["100", "600", "700", "200", "300"] and not held(caplog)
    assert not ledger_path(repo).exists()


def test_cached_version_list_is_usable(repo, upstream, caplog, run):  # noqa: F811
    """The cached list has the version of the search window, so it also has the versions before it."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    list_in_cache(upstream, "200")
    list_in_cache(upstream, "300")
    upstream.empty_lists.add("민법")
    assert run("off") is None
    assert commits(repo) == ["100", "200", "300"] and not held(caplog)


@COMPARE
@pytest.mark.parametrize("saved_page", [False, True])
def test_old_version_of_the_trademark_act(repo, upstream, monkeypatch, caplog, run, compare, saved_page):  # noqa: F811
    """An amendment lists MST 67867 again. Only its saved error page makes the run fail (#64, #205)."""
    class Today(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 15)

    monkeypatch.setattr(detail_failure_allowlist, "date", Today)
    detail_failure_allowlist.load_allowlist.cache_clear()
    upstream.add("67867", "19340326")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "200")
    if saved_page:
        cache.put_detail("67867", b"<html><head/></html>")
    else:
        upstream.broken.add("67867")
        monkeypatch.setitem(detail_failure_allowlist.load_allowlist()["67867"], "expected_error", "upstream detail failure")
    damaged = current_list.CurrentListError if compare == "damaged" else None
    assert run(compare) is (damaged or (update.IncompleteUpdate if saved_page else None))
    assert commits(repo) == ["200", "300"] and not held(caplog)


@COMPARE
@pytest.mark.parametrize("case, published", [
    ("no law", True), ("known", True), ("expired", False), ("other error", False)])
def test_version_that_upstream_never_gives(repo, upstream, monkeypatch, caplog, run, compare, case, published):  # noqa: F811
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    if case == "no law":
        upstream.answers["200"] = "<Law>일치하는 법령이 없습니다.</Law>".encode()
    else:
        upstream.broken.add("200")
        monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: {"200": {
            "expected_error": "HTTP 500" if case == "other error" else "upstream detail failure",
            "expires_on": "2020-01-01" if case == "expired" else "2999-01-01"}})
    damaged = current_list.CurrentListError if compare == "damaged" else None
    assert run(compare) is (damaged if published else damaged or update.IncompleteUpdate)
    assert set(failures.get_failed_msts()) == (set() if published else {"200"})
    assert commits(repo) == (["100", "300"] if published else ["100"])
    assert f"errors={int(not published)}, held={int(not published)}\n" in caplog.text


def test_published_version_needs_no_detail(repo, upstream, run):  # noqa: F811
    """A published version outside the search window is no candidate. One inside clears its failure record."""
    for mst, day in [("100", "20240101"), ("200", RECENT), ("300", LATER)]:
        upstream.add(mst, day, current=True)
    publish(repo, upstream, "100")
    publish(repo, upstream, "200")
    for mst in ("100", "200"):
        cache._detail_path(mst).unlink()
        failures.mark_failed(mst=mst, reason="api_error", step="update", law_name="민법")
    upstream.broken.add("100")
    assert run() is None
    assert commits(repo) == ["100", "200", "300"]
    assert ("detail", "100") not in upstream.requests
    assert set(failures.get_failed_msts()) == {"100"}


@COMPARE
@pytest.mark.parametrize("later", ["recovered", "no law"])
def test_hold_continues_after_the_search_window(repo, upstream, monkeypatch, caplog, run, compare, later):  # noqa: F811
    """The nightly cache refresh gets the detail of 300 but not that of 200. Then the search window ends."""
    upstream.add("100", RECENT, current=True)
    upstream.add("200", LATER)
    upstream.add("300", LAST)
    publish(repo, upstream, "100")
    upstream.broken.add("200")
    damaged = current_list.CurrentListError if compare == "damaged" else None
    assert run(compare) is (damaged or update.IncompleteUpdate)
    assert commits(repo) == ["100"] and held(caplog) == {"001234"}

    upstream.damage = None
    upstream.add("50", "20200101")  # The refresh also finds a version before the published one.
    upstream.broken.add("50")
    monkeypatch.setattr(sys, "argv", ["laws.fetch_cache", "--refresh-history", "--workers", "1"])
    with pytest.raises(SystemExit):
        fetch_cache.main()
    assert cache.get_detail("300") and not cache.get_detail("200")

    for _ in range(2):
        assert run(compare, "--days", "0") is (damaged or update.IncompleteUpdate)
        assert commits(repo) == ["100"] and held(caplog) == {"001234"}
        assert ("detail", "50") not in upstream.requests
    upstream.broken.discard("200")
    if later == "no law":
        upstream.answers["200"] = "<Law>일치하는 법령이 없습니다.</Law>".encode()
    assert run(compare, "--days", "0") is damaged
    assert commits(repo) == ["100", *(["200"] if later == "recovered" else []), "300"] and not held(caplog)
    assert not ledger_path(repo).exists()


@COMPARE
@pytest.mark.parametrize("text, published", [("temporary message", False), ("일치하는 법령이 없습니다.", True)])
def test_cached_answer_without_a_law(repo, upstream, caplog, run, compare, text, published):  # noqa: F811
    """An older release wrote such an answer into the cache (#205)."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    cache.put_detail("200", f"<Law>{text}</Law>".encode())
    assert run(compare) is (current_list.CurrentListError if compare == "damaged" else
                            None if published else update.IncompleteUpdate)
    assert commits(repo) == (["100", "300"] if published else ["100"])
    assert f"errors={int(not published)}, held={int(not published)}\n" in caplog.text


def test_published_version_of_another_law_with_the_same_title(repo, upstream, run):  # noqa: F811
    upstream.add("100", "20240101", identity="005678")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    cache._detail_path("100").unlink()
    upstream.broken.add("100")
    assert run() is None
    assert commits(repo) == ["100", "300"] and ("detail", "100") not in upstream.requests


def test_failure_after_the_detail_fails_the_run(repo, upstream, monkeypatch, caplog, run):  # noqa: F811
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    original = update.law_to_markdown
    monkeypatch.setattr(update, "law_to_markdown", lambda detail: (
        1 / 0 if detail["metadata"]["법령MST"] == "200" else original(detail)))
    assert run("off") is update.IncompleteUpdate
    assert commits(repo) == ["100"] and held(caplog) == {"001234"}


def test_version_list_fails_only_for_the_search_window(repo, upstream, monkeypatch, caplog, run):  # noqa: F811
    """The comparison reads a good list later, but the search window can have a newer version of the law."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    original, calls = upstream._history, []
    monkeypatch.setattr(upstream, "_history", lambda name: calls.append(name) or (original(name) if len(calls) > 1 else 1 / 0))
    assert run() is update.IncompleteUpdate
    assert commits(repo) == ["100"] and held(caplog) == {"001234"}
    assert cache.get_detail("200") is None and cache.get_detail("300") is None
    assert run() is None
    assert commits(repo) == ["100", "200", "300"]


def test_failed_search_publishes_nothing(repo, upstream, monkeypatch, run):  # noqa: F811
    upstream.add("300", RECENT, current=True)
    monkeypatch.setattr(update, "search_laws", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("no search")))
    with pytest.raises(RuntimeError, match="no search"):
        run()
    assert not (repo / "metadata.json").exists() and not (repo / "kr").exists()


def test_dry_run_shows_the_hold(repo, upstream, caplog, run):  # noqa: F811
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    upstream.broken.add("200")
    assert run("off", "--dry-run") is update.IncompleteUpdate
    assert commits(repo) == ["100"] and held(caplog) == {"001234"}
    assert not failures.FAILED_FILE.exists() and cache.get_detail("300") is None
    assert not (repo / "metadata.json").exists() and not (cache.CACHE_DIR / holds.HELD_FILE).exists()


@COMPARE
def test_failed_version_list_alone_fails_the_run(repo, upstream, caplog, run, compare):  # noqa: F811
    """Each version of the search is published, so nothing is held. The failed list can still hide a version."""
    upstream.add("100", RECENT, current=True)
    publish(repo, upstream, "100")
    cache.history_path_for("민법").unlink()
    upstream.empty_lists.add("민법")
    assert run(compare) is (current_list.CurrentListError if compare == "damaged" else update.IncompleteUpdate)
    assert "errors=0, held=0\n" in caplog.text and commits(repo) == ["100"]


@pytest.mark.parametrize("other", ["recovery", "list", "attachment"])
def test_other_error_comes_before_the_incomplete_update(repo, upstream, monkeypatch, caplog, other):  # noqa: F811
    """Such an error leaves main() as an exception. Python then exits with 1, and the workflow does not push."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    publish(repo, upstream, "100")
    upstream.broken.add("200")
    monkeypatch.setattr(sys, "argv", ["laws.update", "--backfill-missing-from-cache"])
    if other == "recovery":
        # 940 is older than the published version of its law, so it goes to the recovery ledger.
        upstream.add("950", RECENT, name="다른법", identity="008888", current=True)
        upstream.add("940", "20230101", name="다른법", identity="008888")
        publish(repo, upstream, "950")
        error = RecoveryPending
    elif other == "list":
        upstream.damage = DAMAGES["short"]
        error = current_list.CurrentListError
    else:
        error = update.AttachmentPending
        monkeypatch.setattr(update, "apply_preparation_arguments", lambda args: update.PreparationOptions())
        monkeypatch.setattr(update, "configure_preparation_rendering", lambda **kwargs: None)
        monkeypatch.setattr(update, "prepare_attachments", lambda *args: (_ for _ in ()).throw(error("pending")))
    with pytest.raises(error):
        update.main()
    assert re.search(r"Hold MST=300 .*MST 200", caplog.text)
    assert ("700" in commits(repo)) == (other != "attachment")


@pytest.mark.parametrize("lost", ["metadata", "record"])
def test_failed_save_is_not_an_incomplete_update(repo, upstream, monkeypatch, run, lost):  # noqa: F811
    """Python exits with 1 for this exception, so the workflow does not push."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    upstream.broken.add("200")

    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(*((generate_metadata, "save_if_published") if lost == "metadata" else (update, "save_held")), fail)
    with pytest.raises(OSError, match="disk full"):
        run()


@pytest.mark.parametrize("options", [[], ["--dry-run"]])
@pytest.mark.parametrize("fault", ["empty body", "published"])
def test_failure_without_a_hold_fails_the_run(repo, upstream, monkeypatch, caplog, run, options, fault):  # noqa: F811
    """A dry run counts the same failures as the real run."""
    upstream.add("100", "20240101")
    upstream.add("300", RECENT, current=True)
    publish(repo, upstream, "100")
    if fault == "published":
        publish(repo, upstream, "300")
        cache._detail_path("300").unlink()
        upstream.broken.add("300")
    else:
        monkeypatch.setattr(update, "law_to_markdown", lambda detail: (_ for _ in ()).throw(ValueError("empty_body")))
    before = commits(repo)
    assert run("on", *options) is update.IncompleteUpdate
    assert "errors=1, held=0\n" in caplog.text and commits(repo) == before
    assert (repo / "metadata.json").exists() == (not options)


def test_incomplete_update_of_an_empty_repository(repo, upstream, run):  # noqa: F811
    """There is no commit, so the run saves no metadata.json and must not exit with 3."""
    upstream.add("300", RECENT, current=True)
    upstream.broken.add("300")
    with pytest.raises(update.IncompleteUpdate):
        run()
    assert not (repo / "metadata.json").exists()
