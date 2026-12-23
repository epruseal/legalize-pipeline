"""Check pending history and the rebuild input union."""

import ast
import copy
from pathlib import Path

import pytest

from core import recovery
from laws import rebuild, import_laws


@pytest.mark.parametrize("state", ["valid", "empty", "missing", "damaged"])
@pytest.mark.parametrize("entry", ["rebuild", "cache"])
def test_offline_details_never_fall_back(tmp_path, monkeypatch, state, entry, detail_response_xml):
    from laws import api_client, cache

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(import_laws, "KR_DIR", tmp_path / "repo/kr")
    monkeypatch.setattr(import_laws, "get_processed_msts", lambda: set())
    monkeypatch.setattr(cache, "list_cached_msts", lambda: ["253527"])
    monkeypatch.setattr(cache, "list_cached_history_names", lambda: [])
    if state != "missing":
        cache.put_detail("253527", {"valid": detail_response_xml, "empty": b"", "damaged": b"<broken"}[state])
    monkeypatch.setattr(api_client, "_request", lambda *args, **kwargs: pytest.fail("offline API call"))
    if entry == "rebuild":
        entries = rebuild.load_and_sort_entries()
        assert len(entries) == (1 if state == "valid" else 0)
    else:
        count = import_laws.import_from_cache(dry_run=True)
        assert count == 0


@pytest.mark.parametrize("mode", ["cache", "history", "csv", "api"])
def test_import_metadata_retry_after_save_failure(tmp_path, monkeypatch, mode):
    import json
    import subprocess
    import sys
    from xml.etree import ElementTree as ET
    from laws import api_client, cache, checkpoint, generate_metadata, git_engine, validate

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(git_engine, "LAW_REPO", repo)
    monkeypatch.setattr(import_laws, "KR_DIR", repo / "kr")
    monkeypatch.setattr(import_laws, "LAW_API_KEY", "fixture")
    raw = (Path(__file__).parents[1] / "fixtures/detail_response.xml").read_bytes()
    rows = []
    csv_rows = []
    for mst, date, name, identity in [("10", "20240101", "민법", "001234"), ("20", "20240102", "민법", "001234"),
                                       ("30", "20240103", "민법", "001234"), ("40", "20240103", "새법", "009999")]:
        tree = ET.fromstring(raw)
        for tag, text in [("공포일자", date), ("공포번호", mst), ("법령명_한글", name), ("법령ID", identity)]:
            tree.find(".//" + tag).text = text
        cache.put_detail(mst, ET.tostring(tree, encoding="utf-8"))
        if mst != "20":
            rows.append({"법령일련번호": mst, "법령명한글": name, "공포일자": date})
            csv_rows.append({"법령MST": mst, "법령명": name, "법령ID": identity, "공포일자": date,
                             "공포번호": mst, "시행일자": date, "소관부처명": "법무부", "법령구분명": "법률"})
    document = repo / "kr/민법/법률.md"
    document.parent.mkdir(parents=True)
    document.write_text(import_laws.law_to_markdown(api_client.get_cached_law_detail("20")))
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "법령MST: 20"], check=True, capture_output=True)
    for module in [generate_metadata, validate]:
        monkeypatch.setattr(module, "LAW_REPO", repo)
        monkeypatch.setattr(module, "KR_DIR", repo / "kr")
        monkeypatch.setattr(module, "METADATA_FILE", repo / "metadata.json")
    monkeypatch.setattr(generate_metadata, "STATS_FILE", repo / "stats.json")
    monkeypatch.setattr(generate_metadata, "ANOMALIES_FILE", repo / "anomalies.json")
    generate_metadata.save()
    monkeypatch.setattr(api_client, "_request", lambda *args, **kwargs: pytest.fail("API call"))
    monkeypatch.setattr(import_laws, "fetch_all_laws", lambda: [rows[0], rows[-1]])
    monkeypatch.setattr(import_laws, "get_law_history", lambda name: [row for row in rows if row["법령명한글"] == name])
    monkeypatch.setattr(import_laws, "parse_csv", lambda _: copy.deepcopy(csv_rows))
    if mode == "cache":
        cache._detail_path("20").unlink()
    argv = {"cache": ["--from-cache"], "history": ["--law-name", "민법"],
            "csv": ["--csv", str(tmp_path / "fixture.csv")], "api": []}[mode]
    monkeypatch.setattr(sys, "argv", ["laws.import_laws"] + argv)
    original = generate_metadata.save
    calls = []
    def fail_once():
        calls.append("save")
        if len(calls) == 1:
            raise OSError("metadata fixture failure")
        return original()
    monkeypatch.setattr(generate_metadata, "save", fail_once)
    with pytest.raises(OSError, match="metadata fixture failure"):
        import_laws.main()
    with pytest.raises(recovery.RecoveryPending):
        import_laws.main()
    assert calls == ["save", "save"]
    assert set(json.loads((repo / "metadata.json").read_text())) == ({"30"} if mode == "history" else {"30", "40"})
    assert validate.validate_metadata_json() == []


@pytest.mark.parametrize("state", ["missing", "unborn", "dry"])
def test_pending_empty_repository_does_not_write_metadata(tmp_path, monkeypatch, state):
    import subprocess
    import sys
    from laws import generate_metadata

    repo = tmp_path / "repo"
    if state == "unborn":
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    monkeypatch.setattr(import_laws, "KR_DIR", repo / "kr")
    monkeypatch.setattr(import_laws.cache, "list_cached_msts", lambda: [])
    recovery.defer_revision(repo, "laws", "10", {})
    monkeypatch.setattr(generate_metadata, "save", lambda: pytest.fail("empty repository metadata write"))
    monkeypatch.setattr(sys, "argv", ["laws.import_laws", "--from-cache"] + (["--dry-run"] if state == "dry" else []))
    if state == "dry":
        import_laws.main()
    elif state == "missing":
        with pytest.raises(ValueError, match="not the top of its own Git repository"):
            import_laws.main()
        assert not repo.exists()
    else:
        with pytest.raises(recovery.RecoveryPending):
            import_laws.main()


def test_rebuild_detail_union_reproduces_baseline_omission(monkeypatch, sample_law_detail):
    monkeypatch.setattr(rebuild.cache, "list_cached_history_names", lambda: ["law"])
    monkeypatch.setattr(rebuild.cache, "get_history", lambda name: [{"법령일련번호": "1"}])
    monkeypatch.setattr(rebuild.cache, "list_cached_msts", lambda: ["1", "2"])
    monkeypatch.setattr(rebuild, "get_law_detail", lambda mst: copy.deepcopy(sample_law_detail))
    baseline = Path(__file__).parents[2] / ".issue16-baseline/laws/rebuild.py"
    if baseline.exists():
        tree = ast.parse(baseline.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "load_and_sort_entries")
        scope = dict(vars(rebuild))
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(baseline), "exec"), scope)
        assert [mst for mst, _ in scope["load_and_sort_entries"]()] == ["1"]
    assert {mst for mst, _ in rebuild.load_and_sort_entries()} == {"1", "2"}


def test_rebuild_never_fetches_missing_history_detail(monkeypatch, sample_law_detail):
    monkeypatch.setattr(rebuild.cache, "list_cached_history_names", lambda: ["law"])
    monkeypatch.setattr(rebuild.cache, "get_history", lambda name: [{"법령일련번호": "missing"}])
    monkeypatch.setattr(rebuild.cache, "list_cached_msts", lambda: ["cached"])
    def detail(mst):
        assert mst == "cached"
        return copy.deepcopy(sample_law_detail)
    monkeypatch.setattr(rebuild, "get_law_detail", detail)
    assert [mst for mst, _ in rebuild.load_and_sort_entries()] == ["cached"]


def test_monotonic_records_pending_not_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(import_laws, "KR_DIR", tmp_path / "repo/kr")
    monkeypatch.setattr(import_laws, "head_law_version", lambda path: ("20240101", "2", "20"))
    with pytest.raises(import_laws.OlderRevision):
        import_laws.require_monotonic_revision("kr/law.md", {"공포일자": "20200101", "공포번호": "1"}, "10")
    recovery.defer_revision(tmp_path / "repo", "laws", "10", {"공포일자": "20200101"})
    assert "laws:10" in recovery.pending(tmp_path / "repo")
    import_laws.require_monotonic_revision("kr/law.md", {"공포일자": "20250101", "공포번호": "3"}, "30")
    with pytest.raises(recovery.RecoveryPending):
        recovery.require_resolved(tmp_path / "repo")


def test_update_continues_newer_and_retains_pending(tmp_path, monkeypatch, sample_law_detail):
    from laws import update, checkpoint
    from laws import failures

    repo = tmp_path / "repo"
    monkeypatch.setattr(import_laws, "KR_DIR", repo / "kr")
    monkeypatch.setattr(update, "KR_DIR", repo / "kr")
    monkeypatch.setattr(update, "LAW_API_KEY", "fixture")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(import_laws, "_published_or_exact", lambda mst, metadata, *args: mst == "30" and "30" in checkpoint.get_processed_msts())
    monkeypatch.setattr(update, "_find_existing_path_for_law_id", lambda *args: "kr/law.md")
    monkeypatch.setattr(import_laws, "head_law_version", lambda path: ("20240102", "2", "20"))
    monkeypatch.setattr(update, "_current_law_path", lambda *args: "kr/law.md")
    monkeypatch.setattr(update, "search_laws", lambda **kwargs: {"laws": [{"법령일련번호": "10"}, {"법령일련번호": "30"}], "totalCnt": 2})
    def detail(mst):
        value = copy.deepcopy(sample_law_detail)
        value["metadata"].update({"공포일자": "20240101" if mst == "10" else "20240103", "공포번호": "1" if mst == "10" else "3"})
        return value
    monkeypatch.setattr(update, "get_law_detail", detail)
    committed = []
    monkeypatch.setattr(update, "commit_law", lambda *args, **kwargs: committed.append(args[3]) or True)
    for _ in range(2):
        with pytest.raises(recovery.RecoveryPending):
            update.update(augment_history=False)
        assert checkpoint.get_processed_msts() == {"30"}
        assert checkpoint.get_last_update()
        assert "laws:10" in recovery.pending(repo)
    assert committed == ["30"]
    assert not failures.FAILED_FILE.exists()


def test_ledger_write_failure_blocks(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("fixture")

    monkeypatch.setattr(recovery, "atomic_write_text", fail)
    with pytest.raises(recovery.RecoveryStateError):
        recovery.defer_revision(tmp_path / "repo", "laws", "1", {})
