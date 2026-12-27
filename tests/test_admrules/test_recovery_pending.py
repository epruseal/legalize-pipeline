"""Check history deferral without bypasses of publication validation."""

import subprocess

import pytest

from admrules import cache, snapshot, update
from admrules.import_admrules import _defer, import_from_cache
from core import recovery
from tests.test_admrules.test_snapshot import detail, init_repo


@pytest.mark.parametrize("key", ["recovery_pending", "held"])
def test_pending_update_cli_is_nonzero(tmp_path, monkeypatch, key):
    import sys

    monkeypatch.setattr(update, "run", lambda **kwargs: {"errors": 0, key: 1})
    monkeypatch.setattr(sys, "argv", ["admrules.update", "--repo", str(tmp_path)])
    with pytest.raises(SystemExit, match=key):
        update.main()


@pytest.mark.parametrize("failure", ["none", "snapshot", "write", "ff"])
def test_candidate_keeps_pending_at_final_repo(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    repo = tmp_path / "repo"
    init_repo(repo)
    cache.put_detail("2", detail("2", issue="20240102"))
    assert import_from_cache(repo, serials=["2"], commit=True)["committed"] == 1
    old_head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    cache.put_detail("1", detail("1", issue="20240101"))
    cache.put_detail("3", detail("3", issue="20240103"))
    selection = {"rules": {"123": "3"}, "required_body_ids": [], "observed_on": "2026-12-23"}
    if failure == "snapshot":
        selection["rules"]["123"] = "2"
    if failure == "write":
        monkeypatch.setattr(recovery, "atomic_write_text", lambda *args: (_ for _ in ()).throw(OSError("fixture")))
    original = subprocess.run
    if failure == "ff":
        def fail_merge(args, **kwargs):
            if "update-ref" in args:
                position = args.index("update-ref")
                assert args[position + 1:position + 3] == ["--no-deref", "refs/heads/main"]
                assert args[position + 4] == old_head.decode().strip()
                assert args[position + 3] != old_head.decode().strip()
                raise subprocess.CalledProcessError(1, args)
            return original(args, **kwargs)
        monkeypatch.setattr(subprocess, "run", fail_merge)
    if failure == "none":
        result = update._publish_incremental(repo, ["1", "3"], selection)
        assert result["committed"] == 1 and result["recovery_pending"] == 1 and result["errors"] == 0
        assert "본문 3" in next(repo.rglob("본문.md")).read_text()
        again = update._publish_incremental(repo, [], selection)
        assert again["recovery_pending"] == 1
    else:
        with pytest.raises({"snapshot": snapshot.RebuildRequired, "write": recovery.RecoveryStateError,
                            "ff": subprocess.CalledProcessError}[failure]):
            update._publish_incremental(repo, ["1", "3"], selection)
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == old_head
        assert "본문 2" in next(repo.rglob("본문.md")).read_text()
    assert recovery.ledger_path(repo).exists() == (failure != "write")
    if failure != "write":
        assert set(recovery.pending(repo)) == {"admrules:1"}
    listing = subprocess.check_output(["git", "-C", str(repo), "worktree", "list", "--porcelain"], text=True)
    assert listing.count("worktree ") == 1


def test_only_a_daily_update_accepts_another_id_of_a_waiting_revision(tmp_path):
    """The ledger compares the serials as numbers."""
    repo = tmp_path / "repo"
    _defer(repo, "0105", {"행정규칙ID": "1"}, daily=True)
    before = recovery.ledger_path(repo).read_bytes()
    _defer(repo, "105", {"행정규칙ID": "2"}, daily=True)
    with pytest.raises(recovery.RecoveryStateError, match="Conflicting pending revision"):
        _defer(repo, "105", {"행정규칙ID": "2"}, daily=False)
    assert recovery.ledger_path(repo).read_bytes() == before
    recovery.ledger_path(repo).write_text("{")
    with pytest.raises(recovery.RecoveryStateError, match="Cannot read"):
        _defer(repo, "105", {"행정규칙ID": "2"}, daily=True)
