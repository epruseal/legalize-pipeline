"""Check cache and failure files during dry-run imports."""
from pathlib import Path
from types import SimpleNamespace

from laws import api_client, cache, failures, import_laws


def test_detail_cache_miss_can_disable_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    raw = (Path(__file__).parents[1] / "fixtures/detail_response.xml").read_bytes()
    monkeypatch.setattr(api_client, "_request", lambda *args, **kwargs: SimpleNamespace(content=raw))
    detail = api_client.get_law_detail("253527", write_cache=False)
    assert detail["metadata"]
    assert not cache.CACHE_DIR.exists()


def test_corrupt_offline_dry_run_does_not_record_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / "failures.json")
    monkeypatch.setattr(failures, "LOCK_FILE", tmp_path / "failures.lock")
    cache.put_detail("10", b"<broken")
    original = cache.get_detail("10")
    assert import_laws.import_from_cache(dry_run=True) == 0
    assert cache.get_detail("10") == original
    assert not failures.FAILED_FILE.exists()
    assert not failures.LOCK_FILE.exists()


def test_search_recovery_dry_run_does_not_fetch_or_record(tmp_path, monkeypatch):
    source = tmp_path / "names"
    source.write_text("민법\n")
    monkeypatch.setattr(import_laws, "search_laws", lambda **kwargs: (_ for _ in ()).throw(AssertionError("dry-run search")))
    monkeypatch.setattr(failures, "FAILED_FILE", tmp_path / "failures.json")
    import_laws._run_search_api_recovery(source, dry_run=True)
    assert not failures.FAILED_FILE.exists()
