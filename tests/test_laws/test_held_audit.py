"""The scheduled audit does not count a version that laws.update held (#226). Upstream is fake and the Git repository is real."""

import json
import sys

import pytest

from core.recovery import RecoveryPending
from laws import api_client, audit_history_vs_git, cache, failures, holds, update
from tests.test_laws.test_current_list import commits, list_in_cache, publish, repo, upstream  # noqa: F401
from tests.test_laws.test_holds import COMPARE, LAST, LATER, held, run  # noqa: F401


@pytest.fixture
def audit(monkeypatch, capsys):
    """Run the audit as daily-laws-update.yml does. Return its failure, or None, and its output."""
    def call():
        monkeypatch.setattr(sys, "argv", [
            "audit", "--fail-on-any-valid-missing", "--fail-on-git-msts-missing-from-history", "--recent-days", "365"])
        capsys.readouterr()
        failure = None
        try:
            audit_history_vs_git.main()
        except SystemExit as exc:
            failure = exc.code
        return failure, capsys.readouterr().out
    return call


@pytest.fixture
def laws(repo, upstream):  # noqa: F811
    """Upstream refuses version 200. The cache has the details of 300, as after the nightly refresh."""
    upstream.add("100", "20240101")
    upstream.add("200", LATER)
    upstream.add("300", LAST, current=True)
    upstream.add("600", "20240101", name="새법", identity="009999")
    upstream.add("700", LAST, name="새법", identity="009999", current=True)
    publish(repo, upstream, "100")
    publish(repo, upstream, "600")
    api_client.get_law_detail("300")
    for mst in ("200", "300"):
        list_in_cache(upstream, mst)
    upstream.broken.add("200")
    return upstream


@COMPARE
def test_held_version_does_not_fail_the_audit(repo, laws, audit, caplog, run, compare):  # noqa: F811
    first = commits(repo)
    for _ in range(2):  # The second run replaces the file of the first one.
        run(compare)
        assert commits(repo) == [*first, "700"] and held(caplog) == {"001234"}
        failure, output = audit()
        assert failure is None
        assert "missing_in_git_with_valid_detail=1\n" in output and "\nheld=1\n" in output
        assert "Held MST=300: " in output and "MST 200" in output.split("Held MST=300: ")[1]
        assert cache.get_detail("300")
        assert "300" not in failures.get_failed_msts()
    laws.broken.clear()
    run(compare)
    assert commits(repo) == [*first, "700", "200", "300"]
    failure, output = audit()
    assert failure is None and "\nheld=0\n" in output and "Held MST" not in output


def test_hold_for_the_version_list_does_not_fail_the_audit(repo, laws, audit, monkeypatch, caplog, run):  # noqa: F811
    """The cache alone cannot show this hold: it has all details."""
    laws.broken.clear()
    api_client.get_law_detail("200")
    monkeypatch.setattr(laws, "_history", lambda name: 1 / 0)
    assert run() is None
    assert commits(repo) == ["100", "600"] and held(caplog) == {"001234", "009999"}
    failure, output = audit()
    assert failure is None and "\nheld=2\n" in output
    assert "Held MST=200: " in output and "Held MST=300: " in output


@pytest.mark.parametrize("content", [None, "{", "[]", "{}", '{"999": "x"}', '{"100": "published"}', b"\xff"])
def test_audit_fails_without_a_record_of_the_hold(laws, audit, run, content):  # noqa: F811
    run()
    path = cache.CACHE_DIR / holds.HELD_FILE
    assert list(json.loads(path.read_text(encoding="utf-8"))) == ["300"]
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    failure, output = audit()
    assert failure == "audit failed: missing_in_git_with_valid_detail=1" and "\nheld=0\n" in output


def test_audit_counts_a_version_that_the_run_did_not_hold(laws, audit, monkeypatch, run):  # noqa: F811
    """The run has the detail of 200 and cannot write its document. Only 300 is held."""
    laws.broken.clear()
    api_client.get_law_detail("200")
    original = update.law_to_markdown
    monkeypatch.setattr(update, "law_to_markdown", lambda detail: (
        1 / 0 if detail["metadata"]["법령MST"] == "200" else original(detail)))
    run()
    failure, output = audit()
    assert failure == "audit failed: missing_in_git_with_valid_detail=1" and "\nheld=1\n" in output


@pytest.mark.parametrize("stop", ["start", "end"])
def test_run_that_stops_leaves_no_record(laws, audit, monkeypatch, run, stop):  # noqa: F811
    run()
    assert audit()[0] is None

    def fail(*args, **kwargs):
        raise RuntimeError("stopped")
    monkeypatch.setattr(update, "search_laws" if stop == "start" else "set_last_update", fail)
    laws.add("800", LAST, name="새법", identity="009999", number="801", current=True)  # a candidate for the end of the run
    with pytest.raises(RuntimeError, match="stopped"):
        run()
    assert not (cache.CACHE_DIR / holds.HELD_FILE).exists()
    assert "missing_in_git_with_valid_detail=" in audit()[0]


def test_pending_recovery_keeps_the_record(laws, audit, monkeypatch, run):  # noqa: F811
    """The run is complete, so the record is true. The exit code still stops the workflow."""
    def pending(*args, **kwargs):
        raise RecoveryPending("pending")
    monkeypatch.setattr(update, "require_resolved", pending)
    with pytest.raises(RecoveryPending):
        run()
    assert audit()[0] is None


def test_dry_run_keeps_the_record(laws, run):  # noqa: F811
    path = cache.CACHE_DIR / holds.HELD_FILE
    run("on", "--dry-run")
    assert not path.exists()
    run()
    before = path.read_bytes()
    laws.broken.clear()
    run("on", "--dry-run")
    assert path.read_bytes() == before
