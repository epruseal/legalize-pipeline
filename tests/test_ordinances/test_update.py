"""Tests for ordinances/update.py."""

import pytest

from ordinances import update
from tests.git_fault import new_repo


@pytest.fixture(autouse=True)
def isolate_reviewed_source_defects(monkeypatch):
    monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {})


@pytest.mark.parametrize("fail", [False, True])
def test_preparation_excludes_deferred_and_no_result(tmp_path, monkeypatch, fail):
    new_repo(tmp_path)
    from core.attachments import AttachmentCacheError, PreparationOptions

    class Counter:
        def snapshot(self):
            return 0, 3, 0

    entries = [{"자치법규ID": serial, "자치법규일련번호": serial} for serial in ["1", "2", "3"]]
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: (entries, True))
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: (entries, set()))
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: Counter())
    monkeypatch.setattr(update, "_committed_metadata", lambda repo: (set(), {}))
    monkeypatch.setattr(update, "_deferred_serials", lambda serials: {"2"})
    monkeypatch.setattr(update.cache, "load_no_result_serials", lambda: {"3"})
    monkeypatch.setattr(update.cache, "get_detail", lambda *args, **kwargs: None)
    events = []

    def prepare(corpus, ids, options):
        events.append(("prepare", ids))
        if fail:
            raise AttachmentCacheError("failed")
        return {}

    monkeypatch.setattr(update, "prepare_attachments", prepare)
    monkeypatch.setattr(update, "import_from_cache", lambda *args, **kwargs: events.append(("import", kwargs["serials"])) or {"errors": 0})
    if fail:
        with pytest.raises(AttachmentCacheError):
            update.run(repo=tmp_path, commit=True, limit=3, attachment_preparation=PreparationOptions())
        assert events == [("prepare", ["history/1"])]
    else:
        update.run(repo=tmp_path, commit=True, limit=3, attachment_preparation=PreparationOptions())
        assert events == [("prepare", ["history/1"]), ("import", ["1"])]


def test_run_fetches_then_imports(tmp_path, monkeypatch):
    new_repo(tmp_path)
    class Counter:
        def snapshot(self):
            return (1, 2, 0)

    calls = []
    monkeypatch.setattr(
        update,
        "fetch_all_current",
        lambda types, **kwargs: calls.append(("fetch", types, kwargs))
        or ([{"자치법규ID": "1", "자치법규일련번호": "current", "자치법규명": "현재 조례", "공포일자": "20260101"}], True),
    )
    monkeypatch.setattr(
        update,
        "fetch_history_for_entries",
        lambda entries, types, see: calls.append(("history", entries, types, see))
        or ([
            {"자치법규ID": "1", "자치법규일련번호": "old", "자치법규명": "이전 조례", "공포일자": "20200101"},
            {"자치법규ID": "1", "자치법규일련번호": "current", "자치법규명": "현재 조례", "공포일자": "20260101"},
        ], set()),
    )
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit=None, refresh_cached=False, holds=None, held=(): calls.append(("details", entries, workers, limit, refresh_cached)) or Counter())
    monkeypatch.setattr(update, "_committed_metadata", lambda repo: (set(), {}))
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup, documents, uncommitted, check_rendered, listed: calls.append(("import", repo, limit, commit, serials, skip_dedup))
        or {"written": 4, "committed": 5, "skipped": 6, "errors": 7},
    )

    monkeypatch.setattr(update, "_date_range", lambda days: "20260101~20260115")
    stats = update.run(repo=tmp_path, limit=10, workers=2, commit=True, types=["조례"], org="11", sborg="110")

    assert stats == {
        "cached": 1,
        "fetched": 2,
        "fetch_errors": 0,
        "deferred": 0,
        "unresolved": 0,
        "list_errors": 0,
        "written": 4,
        "committed": 5,
        "skipped": 6,
        "errors": 7,
        "missing": 2,
    }
    see = calls[0][2].pop("see")
    assert see.__name__ == "see" and calls[1][3] == see  # Both searches record the received rows (#285).
    assert calls[0] == ("fetch", ["조례"], {"org": "11", "sborg": "110", "max_entries": 10, "date_range": "20260101~20260115"})
    assert calls[2][0] == "details"
    assert [entry["자치법규일련번호"] for entry in calls[2][1]] == ["old", "current"]
    assert calls[2][4] is True
    assert calls[3] == ("import", tmp_path, None, True, ["old", "current"], False)


def test_run_imports_only_uncommitted_serials_for_existing_identity(tmp_path, monkeypatch):
    new_repo(tmp_path)
    class Counter:
        def snapshot(self):
            return (2, 0, 0)

    imported = []
    monkeypatch.setattr(
        update,
        "fetch_all_current",
        lambda types=None, history=False, **kwargs: ([
            *([{"자치법규ID": "1", "자치법규일련번호": "old-missing", "자치법규명": "이전 조례", "공포일자": "20200101"}] if history else []),
            {"자치법규ID": "1", "자치법규일련번호": "new", "자치법규명": "현재 조례", "공포일자": "20260102"},
        ], True),
    )
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit=None, refresh_cached=False, holds=None, held=(): Counter())
    monkeypatch.setattr(update, "_committed_metadata", lambda repo: ({"already"}, {"1": ("2025-12-31", 1)}))
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup, documents, uncommitted, check_rendered, listed: imported.extend(serials)
        or {"written": 1, "committed": 1, "skipped": 0, "errors": 0},
    )
    monkeypatch.setattr(update, "_date_range", lambda days: "20260101~20260115")

    update.run(repo=tmp_path, commit=True)

    assert imported == ["new"]


def test_committed_metadata_reads_git_history_once(tmp_path, monkeypatch):
    from ordinances import git_engine
    (tmp_path / ".git").mkdir()
    calls = []

    class Result:
        returncode = 0
        stdout = "2026-01-02\n자치법규ID: 1\n자치법규일련번호: 10\n\x002026-01-03\n자치법규ID: 2\n자치법규일련번호: 20\n"

    monkeypatch.setattr(
        git_engine.subprocess,
        "run",
        lambda *args, **kwargs: calls.append((args, kwargs)) or Result(),
    )

    serials, identities = update._committed_metadata(tmp_path)

    assert serials == {"10", "20"}
    assert identities == {"1": ("2026-01-02", 10), "2": ("2026-01-03", 20)}
    assert len(calls) == 1


def _prepare_update(tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from ordinances import api_client, cache, checkpoint, fetch_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "--allow-empty", "-m", "initial"], check=True, capture_output=True)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache/history")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(fetch_cache, "record_requests", lambda *args, **kwargs: None)
    monkeypatch.setattr(fetch_cache, "append_failure", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_client, "_request", lambda url, params, **kwargs: SimpleNamespace(content=cache.get_detail(params["MST"], historical=True)))
    cache.put_detail("12345", SAMPLE_XML.encode(), historical=True)
    entry = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20261011"}
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: ([entry], set()))

    def fetch_all(*args, date_range="", history=False, keep=None, **kwargs):
        """The date search finds only ``entry``. The full lists agree with the history of the test."""
        rows = [entry] if date_range else update.fetch_history_for_entries([entry])[0]
        rows = rows if history or date_range else list({row["자치법규ID"]: row for row in rows}.values())
        return [row for row in rows if keep is None or keep(row)], True
    monkeypatch.setattr(update, "fetch_all_current", fetch_all)
    monkeypatch.setattr(update, "_date_range", lambda days: "20261001~20261011")
    return repo


def test_update_imports_revision_present_only_on_archive_branch(tmp_path, monkeypatch):
    import subprocess
    from ordinances.import_ordinances import import_from_cache

    repo = _prepare_update(tmp_path, monkeypatch)
    subprocess.run(["git", "-C", str(repo), "switch", "-c", "archive"], check=True)
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    subprocess.run(["git", "-C", str(repo), "switch", "main"], check=True)
    stats = update.run(repo=repo, commit=True)
    assert stats["committed"] == 1
    assert len(list(repo.rglob("본문.md"))) == 1
    assert "12345" in update._committed_metadata(repo)[0]
    assert update.run(repo=repo, commit=True)["committed"] == 0


def test_cli_rejects_parse_error_and_recovers_on_next_run(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.put_detail("12345", b"<broken", historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="fetch_errors=1"):
        update.main()
    assert not list(repo.rglob("본문.md"))
    cache.put_detail("12345", SAMPLE_XML.encode(), historical=True)
    update.main()
    assert len(list(repo.rglob("본문.md"))) == 1
    assert update.run(repo=repo, commit=True)["committed"] == 0


def test_cli_rejects_uncommitted_selected_revision(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import import_ordinances

    repo = _prepare_update(tmp_path, monkeypatch)
    monkeypatch.setattr(import_ordinances, "commit_ordinance", lambda *args, **kwargs: False)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="missing=1"):
        update.main()


def test_update_allows_confirmed_source_absence(tmp_path, monkeypatch):
    from ordinances import cache, fetch_cache

    def confirmed_absence(*args, **kwargs):
        raise fetch_cache.NoResultError("no ordinance detail")

    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", confirmed_absence)

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.detail_path("12345", historical=True).unlink()
    cache.add_no_result_serial("12345")
    stats = update.run(repo=repo, commit=True)
    assert stats["fetch_errors"] == stats["errors"] == 0
    assert stats["missing"] == 0


def test_previous_source_absence_does_not_hide_a_missing_restored_commit(tmp_path, monkeypatch):
    import sys
    from ordinances import cache, import_ordinances

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.add_no_result_serial("12345")
    monkeypatch.setattr(import_ordinances, "commit_ordinance", lambda *args, **kwargs: False)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])

    with pytest.raises(SystemExit, match="missing=1"):
        update.main()


def test_partial_import_recovers_without_reimporting_successful_revisions(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    entries = [
        {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20261011"},
        {"자치법규ID": "2000112", "자치법규일련번호": "12346", "공포일자": "20261011"},
    ]
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: (entries, True))
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: (entries, set()))
    fixed_xml = SAMPLE_XML.replace("2000111", "2000112").replace("12345", "12346")
    cache.put_detail("12346", fixed_xml.encode(), historical=True)
    from ordinances import import_ordinances
    write = import_ordinances.atomic_write_text

    def fail_second_write(path, text):
        if "자치법규ID: '2000112'" in text:
            raise OSError("temporary write failure")
        write(path, text)

    monkeypatch.setattr(import_ordinances, "atomic_write_text", fail_second_write)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="errors=1, missing=1"):
        update.main()
    assert update._committed_metadata(repo)[0] == {"12345"}
    monkeypatch.setattr(import_ordinances, "atomic_write_text", write)
    stats = update.run(repo=repo, commit=True)
    assert stats["committed"] == 1
    assert stats["missing"] == stats["errors"] == 0
    assert update._committed_metadata(repo)[0] == {"12345", "12346"}
    assert update.run(repo=repo, commit=True)["committed"] == 0


def test_import_cli_fails_on_malformed_cache(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache, import_ordinances

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.put_detail("12345", b"<broken", historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.import_ordinances", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="errors=1"):
        import_ordinances.main()


def test_coverage_accepts_repeal_commit_without_current_document(tmp_path, monkeypatch):
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    assert update.run(repo=repo, commit=True)["committed"] == 1
    cache.put_detail("12346", SAMPLE_XML.replace("12345", "12346").replace("일부개정", "폐지").encode(), historical=True)
    repeal = {"자치법규ID": "2000111", "자치법규일련번호": "12346", "공포일자": "20261011", "제개정구분명": "폐지"}
    other = {"자치법규ID": "9", "자치법규일련번호": "9", "자치법규종류": "기타"}
    monkeypatch.setattr(update, "fetch_all_current",
                        lambda *args, history=False, **kwargs: ([repeal] if history else [other], True))
    stats = update.run(repo=repo, commit=True)
    assert stats["committed"] == 1
    assert stats["missing"] == stats["errors"] == 0
    assert not list(repo.rglob("본문.md"))
    assert update._committed_metadata(repo)[0] == {"12345", "12346"}


def test_cli_rejects_fetch_failure_before_publish(tmp_path, monkeypatch):
    import sys
    import pytest
    from core.counter import Counter
    from ordinances import cache

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.detail_path("12345", historical=True).unlink()
    counter = Counter()
    counter.inc("errors")
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: counter)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo)])
    with pytest.raises(SystemExit, match="fetch_errors=1"):
        update.main()
    assert not list(repo.rglob("본문.md"))


def test_retry_of_older_revision_does_not_overwrite_newer_revision(tmp_path, monkeypatch):
    import sys
    import pytest
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    newer = SAMPLE_XML.replace("12345", "12346").replace("20210930", "20261011")
    cache.put_detail("12346", newer.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12346"])["committed"] == 1
    current = next(repo.rglob("본문.md"))
    before = current.read_bytes()
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="^3$"):  # The other ordinances are published (#256).
        update.main()
    assert current.read_bytes() == before


def test_daily_backfill_cannot_resurrect_repealed_ordinance(tmp_path, monkeypatch):
    import subprocess
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    repeal = SAMPLE_XML.replace("12345", "12346").replace("일부개정", "폐지")
    cache.put_detail("12346", repeal.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12346"])["committed"] == 1
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    stats = update.run(repo=repo, commit=True)
    assert stats["dropped"] == 1 and stats["errors"] == stats["missing"] == 0
    assert not list(repo.rglob("본문.md"))
    assert head == subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])

    cache.put_detail("12347", SAMPLE_XML.replace("12345", "12347").encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12347"])["committed"] == 1
    assert "12347" in next(repo.rglob("본문.md")).read_text()


def test_reimport_of_committed_old_revision_leaves_latest_tree_unchanged(tmp_path, monkeypatch):
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    newer = SAMPLE_XML.replace("12345", "12346").replace("20210930", "20261011")
    cache.put_detail("12346", newer.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12345", "12346"])["committed"] == 2
    current = next(repo.rglob("본문.md"))
    before = current.read_bytes()
    stats = import_from_cache(repo, commit=True, serials=["12345"])
    assert stats["written"] == stats["committed"] == 0
    assert stats["skipped"] == 1
    assert current.read_bytes() == before


def test_incremental_import_preserves_existing_identity_at_colliding_path(tmp_path, monkeypatch):
    from ordinances import cache
    from ordinances.import_ordinances import import_from_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    assert import_from_cache(repo, commit=True, serials=["12345"])["committed"] == 1
    original = next(repo.rglob("본문.md"))
    before = original.read_bytes()
    other = SAMPLE_XML.replace("2000111", "2000112").replace("12345", "12346")
    cache.put_detail("12346", other.encode(), historical=True)
    assert import_from_cache(repo, commit=True, serials=["12346"])["committed"] == 1
    assert original.read_bytes() == before
    assert len(list(repo.rglob("본문.md"))) == 2


def test_update_recovers_revision_from_negative_cache(tmp_path, monkeypatch):
    from ordinances import cache, fetch_cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    cache.detail_path("12345", historical=True).unlink()
    cache.add_no_result_serial("12345")
    requests = []

    def recovered_detail(ordinance_id, *, mst, on_request_attempt, **kwargs):
        requests.append(mst)
        on_request_attempt()
        raw = SAMPLE_XML.encode()
        cache.put_detail(mst, raw, historical=True)
        return raw

    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", recovered_detail)
    stats = update.run(repo=repo, commit=True)
    assert requests == ["12345"]
    assert stats["fetched"] == stats["committed"] == 1
    assert stats["errors"] == stats["fetch_errors"] == stats["missing"] == 0
    assert "12345" in update._committed_metadata(repo)[0]


def test_cli_preserves_duplicate_article_numbers(tmp_path, monkeypatch):
    import sys
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    duplicate = '<조><조문번호>000100</조문번호><조문여부>Y</조문여부><조내용>제1조제1항의 담당자</조내용></조>'
    cache.put_detail("12345", SAMPLE_XML.replace('</자치법규>', duplicate + '</자치법규>').encode(), historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    update.main()
    assert "duplicate ordinance article 1" in next(repo.rglob("본문.md")).read_text()
    assert "12345" in update._committed_metadata(repo)[0]


def test_cli_preserves_repeated_article_heading(tmp_path, monkeypatch):
    import sys
    from ordinances import cache
    from tests.test_ordinances.test_converter import SAMPLE_XML

    repo = _prepare_update(tmp_path, monkeypatch)
    malformed = SAMPLE_XML.replace("제1조(목적)", "제1조 제1조\n2(목적)")
    cache.put_detail("12345", malformed.encode(), historical=True)
    monkeypatch.setattr(sys, "argv", ["ordinances.update", "--repo", str(repo), "--commit"])
    update.main()
    assert "제1조 제1조\n2(목적)" in next(repo.rglob("본문.md")).read_text()
    assert "12345" in update._committed_metadata(repo)[0]


@pytest.fixture
def listed_update(tmp_path, monkeypatch):
    from ordinances import detail_failure_allowlist, fetch_cache

    repo = _prepare_update(tmp_path, monkeypatch)
    listed = {"자치법규ID": "99", "자치법규일련번호": "555"}
    entries = [listed, listed.copy()]
    failures = {
        "555": {"expires_on": "2999-01-01", "expected_error": "broken", "reason": "test"},
        "666": {"expires_on": "2000-01-01", "expected_error": "broken", "reason": "test"},
    }
    monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: failures)
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: (entries, set()))
    calls = []

    def fail(identity, *, mst, refresh=False, **kwargs):
        calls.append((identity, mst, refresh))
        raise ValueError("broken")

    monkeypatch.setattr(fetch_cache, "get_ordinance_detail", fail)
    return repo, entries, calls


@pytest.mark.parametrize("commit", [False, True])
def test_update_excludes_listed_missing_details_before_preparation(listed_update, monkeypatch, commit):
    from core.attachments import PreparationOptions

    repo, _, calls = listed_update
    prepared = []
    monkeypatch.setattr(update, "prepare_attachments", lambda corpus, ids, options: prepared.extend(ids) or {})
    stats = update.run(repo=repo, commit=commit, attachment_preparation=PreparationOptions())
    assert calls == prepared == []
    assert stats["errors"] == stats["fetch_errors"] == stats["skipped"] == 0
    if commit:
        assert stats["missing"] == 0


def _old_revision(monkeypatch):
    """Add an older revision of the SAMPLE_XML ordinance to its history. Return its XML."""
    from tests.test_ordinances.test_converter import SAMPLE_XML

    old = {"자치법규ID": "2000111", "자치법규일련번호": "777", "공포일자": "20200101"}
    current = {"자치법규ID": "2000111", "자치법규일련번호": "12345", "공포일자": "20261011"}
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: ([old, current], set()))
    return SAMPLE_XML.replace("12345", "777").replace("20210930", "20200101").encode()


def test_update_skips_verified_unresolved_revision_until_its_original_exists(tmp_path, monkeypatch, caplog):
    import shutil

    repo = _prepare_update(tmp_path, monkeypatch)
    original = _old_revision(monkeypatch)
    update.cache.save_unresolved({"777": {"id": "2000111", "checked_at": "2026-12-23"}})
    update.cache.put_detail("777", original, historical=True)
    recovered = tmp_path / "recovered"
    shutil.copytree(repo, recovered)
    update.cache.detail_path("777", historical=True).unlink()

    stats = update.run(repo=repo, commit=True)
    assert stats["unresolved"] == 1
    assert stats["fetch_errors"] == stats["missing"] == stats["errors"] == 0
    assert "Skipped 1 verified unresolved ordinance revisions: 777" in caplog.text
    assert update._committed_metadata(repo)[0] == {"12345"}
    # The ID is published now, so an old original is outside the search period. A rebuild publishes it.
    update.cache.put_detail("777", original, historical=True)
    stats = update.run(repo=repo, commit=True)
    assert stats["unresolved"] == stats["committed"] == 0
    # A new ID publishes its full history, with the recovered original.
    stats = update.run(repo=recovered, commit=True)
    assert stats["unresolved"] == 0
    assert update._committed_metadata(recovered)[0] == {"12345", "777"}


@pytest.mark.parametrize("change", ["current", "id", "deferred"])
def test_update_does_not_trust_an_outdated_unresolved_record(listed_update, monkeypatch, change):
    repo, entries, calls = listed_update
    row = {"자치법규ID": "88", "자치법규일련번호": "777"}
    entries.append(row)
    update.cache.save_unresolved({"777": {"id": "87" if change == "id" else "88", "checked_at": "2026-12-23"}})
    if change == "current":
        monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: ([row], True))
    if change == "deferred":
        monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"777": row})
    stats = update.run(repo=repo, commit=True, limit=10)  # The date search does not have the row.
    assert calls == [("88", "777", change == "deferred")]
    assert stats["unresolved"] == 0
    assert stats["fetch_errors"] == stats["missing"] == 1


@pytest.mark.parametrize("first", [False, True])
def test_update_keeps_id_fallback_that_matches_listed_serial(listed_update, first):
    repo, entries, calls = listed_update
    entries.insert(0 if first else len(entries), {"자치법규ID": "555"})
    stats = update.run(repo=repo, commit=True, limit=10)  # A full list without a serial is not complete.
    assert calls == [("555", "", False)]
    assert stats["fetch_errors"] == stats["missing"] == 1


@pytest.mark.parametrize("serial", ["666", "777"])
def test_update_keeps_expired_and_unlisted_failures(listed_update, serial):
    repo, entries, calls = listed_update
    entries.append({"자치법규ID": "88", "자치법규일련번호": serial})
    stats = update.run(repo=repo, commit=True)
    assert calls == [("88", serial, False)]
    assert stats["fetch_errors"] == stats["missing"] == 1


@pytest.mark.parametrize("deferred,limit", [(False, None), (True, None), (True, 1)])
def test_update_requires_refresh_for_listed_cached_or_deferred_details(listed_update, monkeypatch, deferred, limit):
    repo, entries, calls = listed_update
    if deferred:
        monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {"555": entries[0]})
    else:
        update.cache.put_detail("555", b"<invalid/>", historical=True)
        stats = update.run(repo=repo)
        assert stats["cached"] == stats["errors"] == 1
        assert calls == []
    stats = update.run(repo=repo, commit=True, limit=limit)
    assert calls == [("99", "555", True)]
    assert stats["fetch_errors"] == stats["missing"] == 1


def test_update_publishes_normal_revision_beside_listed_gap(tmp_path, monkeypatch):
    from ordinances import detail_failure_allowlist

    repo = _prepare_update(tmp_path, monkeypatch)
    entries = [
        {"자치법규ID": "99", "자치법규일련번호": "555"},
        {"자치법규ID": "2000111", "자치법규일련번호": "12345"},
    ]
    monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: (entries, set()))
    monkeypatch.setattr(detail_failure_allowlist, "is_listed", lambda serial: serial == "555")
    stats = update.run(repo=repo, commit=True)
    assert stats["missing"] == stats["fetch_errors"] == stats["errors"] == 0
    assert update._committed_metadata(repo)[0] == {"12345"}
