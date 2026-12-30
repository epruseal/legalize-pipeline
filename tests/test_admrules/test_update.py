"""Tests for admrules/update.py."""

from admrules import update
import pytest
from tests.git_fault import new_repo


def test_prepare_snapshot_union_before_publication(tmp_path, monkeypatch):
    from admrules import cache
    from core.attachments import AttachmentCacheError, PreparationOptions
    from tests.test_admrules.test_snapshot import init_repo
    from tests.test_core.test_compiler_integration import git

    init_repo(tmp_path)
    git(tmp_path, 'commit', '--allow-empty', '-qm', 'Initial snapshot')

    class Counter:
        def snapshot(self):
            return 0, 1, 0

    events = []
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [{"행정규칙일련번호": "1"}])
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: Counter())
    monkeypatch.setattr(update, "write_current_snapshot", lambda *args, **kwargs: events.append("snapshot") or {"rules": {"id": "2"}, "observed_on": "2026-01-01", "refreshed_details": 0})

    def prepare(corpus, ids, options):
        events.append(ids)
        raise AttachmentCacheError("failed")

    monkeypatch.setattr(cache, "list_cached_serials", lambda: ["1", "2"])
    monkeypatch.setattr(update, "prepare_attachments", prepare)
    monkeypatch.setattr(update, "_publish_incremental", lambda *args: pytest.fail("published before preparation"))
    with pytest.raises(AttachmentCacheError):
        update.run(repo=tmp_path, commit=True, attachment_preparation=PreparationOptions())
    assert events == ["snapshot", ["1", "2"]]


def test_run_fetches_then_imports(tmp_path, monkeypatch):
    new_repo(tmp_path)
    class Counter:
        def snapshot(self):
            return (1, 2, 3)

    calls = []
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: calls.append(("fetch", kwargs)) or [{"행정규칙일련번호": "1"}])
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit, **kwargs: calls.append(("details", entries, workers, limit)) or Counter())
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup: calls.append(("import", repo, limit, commit, serials, skip_dedup))
        or {"written": 4, "committed": 5, "skipped": 6, "errors": 7},
    )

    monkeypatch.setattr(update, "_date_range", lambda days: f"range-{days}")
    stats = update.run(repo=tmp_path, limit=10, workers=2, commit=True, knd=["1"], org="1741000")

    assert stats == {
        "cached": 1,
        "fetched": 2,
        "fetch_errors": 3,
        "written": 4,
        "committed": 5,
        "skipped": 6,
        "errors": 7,
    }
    assert calls[0] == ("fetch", {"knd_values": ["1"], "org": "1741000", "max_entries": 10, "date_range": "range-14"})
    assert calls[2] == ("import", tmp_path, None, True, ["1"], True)


def test_run_imports_only_uncommitted_current_serials(tmp_path, monkeypatch):
    new_repo(tmp_path)
    class Counter:
        def snapshot(self):
            return (2, 0, 0)

    imported = []
    monkeypatch.setattr(
        update,
        "fetch_all_current",
        lambda **kwargs: [
            {"행정규칙일련번호": "1"},
            {"행정규칙일련번호": "2"},
            {"행정규칙일련번호": "2"},
        ],
    )
    monkeypatch.setattr(update, "fetch_details", lambda entries, workers, limit, **kwargs: Counter())
    monkeypatch.setattr(
        update,
        "import_from_cache",
        lambda repo, limit, commit, serials, skip_dedup: imported.extend(serials)
        or {"written": 1, "committed": 1, "skipped": 0, "errors": 0},
    )
    monkeypatch.setattr(update, "_date_range", lambda days: f"range-{days}")

    update.run(repo=tmp_path, commit=True, knd=["1"])

    assert imported == ["1", "2"]


def _published_without_detail(tmp_path, monkeypatch, *removed, repeal=False):
    """Publish serials 1 and 2 (2 may be a repeal), then remove the named cache files."""
    import subprocess

    from admrules import cache, fetch_cache
    from admrules.import_admrules import import_from_cache
    from tests.test_admrules.test_snapshot import detail, init_repo

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    repo = tmp_path / "repo"
    init_repo(repo)
    sources = {"1": detail("1", issue="20240101"),
               "2": detail("2", issue="20240102", **({"amendment": "폐지", "code": "200404", "status": "N"} if repeal else {}))}
    for serial, raw in sources.items():
        cache.put_detail(serial, raw)
    assert import_from_cache(repo, commit=True)["committed"] == 2
    for serial in removed:
        (cache.CACHE_DIR / f"{serial}.xml").unlink()
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    selection = {"rules": {} if repeal else {"123": "2"}, "required_body_ids": [], "observed_on": "2026-12-23"}
    return repo, head, selection, sources


def _source(monkeypatch, sources, calls):
    from admrules import cache, fetch_cache

    def fetch(serial, *, refresh):
        calls.append((serial, refresh))
        if serial not in sources:
            raise fetch_cache.NoResultError()
        cache.put_detail(serial, sources[serial])
        return sources[serial]

    monkeypatch.setattr(fetch_cache, "get_admrule_detail", fetch)


def _head(repo):
    import subprocess

    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])


def test_publish_refetches_only_absent_published_detail(tmp_path, monkeypatch):
    from admrules import cache

    repo, _, selection, sources = _published_without_detail(tmp_path, monkeypatch, "1")
    calls = []
    _source(monkeypatch, sources, calls)
    result = update._publish_incremental(repo, [], selection)
    assert calls == [("1", True)]
    assert result["errors"] == 0 and result["committed"] == 0
    assert cache.get_validated_detail("1") == sources["1"]


def test_publish_refetches_absent_repeal_evidence(tmp_path, monkeypatch):
    from core.publication import publication_state, revision_evidence

    repo, _, selection, sources = _published_without_detail(tmp_path, monkeypatch, "2", repeal=True)
    assert ("admrules_repeal", "123") in revision_evidence(publication_state(repo))["2"]
    calls = []
    _source(monkeypatch, sources, calls)
    assert update._publish_incremental(repo, [], selection)["errors"] == 0
    assert calls == [("2", True)]


def test_publish_names_only_serials_the_source_lacks(tmp_path, monkeypatch):
    from admrules.snapshot import RebuildRequired

    repo, head, selection, sources = _published_without_detail(tmp_path, monkeypatch, "1", "2")
    calls = []
    _source(monkeypatch, {"2": sources["2"]}, calls)
    with pytest.raises(RebuildRequired, match=r"published detail input is absent: count=1 serials=1$"):
        update._publish_incremental(repo, [], selection)
    assert calls == [("1", True), ("2", True)]
    assert _head(repo) == head


def test_refetched_past_detail_that_differs_from_publication_does_not_stop(tmp_path, monkeypatch):
    """History keeps its bytes. A daily update does not compare a past revision (#180)."""
    from tests.test_admrules.test_snapshot import detail

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch, "1")
    calls = []
    _source(monkeypatch, {"1": detail("1", issue="20240101", name="다른 이름")}, calls)
    for _ in range(2):
        assert update._publish_incremental(repo, [], selection)["errors"] == 0
        assert _head(repo) == head
    assert calls == [("1", True)]


def test_retired_or_cached_detail_does_not_call_source(tmp_path, monkeypatch):
    from admrules import cache, fetch_cache

    repo, _, selection, _ = _published_without_detail(tmp_path, monkeypatch)
    (cache.CACHE_DIR / "retired").mkdir()
    (cache.CACHE_DIR / "1.xml").replace(cache.CACHE_DIR / "retired" / "1.xml")
    monkeypatch.setattr(fetch_cache, "get_admrule_detail", lambda *args, **kwargs: pytest.fail("source call"))
    assert update._publish_incremental(repo, [], selection)["errors"] == 0


def test_run_recovers_published_details_before_snapshot(tmp_path, monkeypatch):
    from admrules.snapshot import RebuildRequired

    class Counter:
        def snapshot(self):
            return 0, 0, 0

    repo, head, _, sources = _published_without_detail(tmp_path, monkeypatch, "1")
    calls = []
    _source(monkeypatch, {}, calls)
    import core.compiler_handoff as handoff
    monkeypatch.setattr(handoff, "require_compiler_handoff", lambda *args, **kwargs: None)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [])
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: Counter())
    monkeypatch.setattr(update, "write_current_snapshot", lambda *args, **kwargs: pytest.fail("snapshot before recovery"))
    with pytest.raises(RebuildRequired, match=r"count=1 serials=1$"):
        update.run(repo=repo, commit=True)
    assert calls == [("1", True)]
    assert _head(repo) == head


def test_publish_names_every_serial_the_source_lacks(tmp_path, monkeypatch):
    from admrules.snapshot import RebuildRequired

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch, "1", "2")
    calls = []
    _source(monkeypatch, {}, calls)
    with pytest.raises(RebuildRequired, match=r"published detail input is absent: count=2 serials=1,2$"):
        update._publish_incremental(repo, [], selection)
    assert calls == [("1", True), ("2", True)]
    assert _head(repo) == head


def test_source_error_other_than_no_result_is_not_hidden(tmp_path, monkeypatch):
    from admrules import fetch_cache

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch, "1")

    def fail(serial, *, refresh):
        raise RuntimeError("source unavailable")

    monkeypatch.setattr(fetch_cache, "get_admrule_detail", fail)
    with pytest.raises(RuntimeError, match="source unavailable"):
        update._publish_incremental(repo, [], selection)
    assert _head(repo) == head


def test_publish_reads_publication_evidence_once(tmp_path, monkeypatch):
    """The candidate takes over the base evidence. The process keeps one copy, not two."""
    from core import publication

    repo, _, selection, sources = _published_without_detail(tmp_path, monkeypatch, "1")
    _source(monkeypatch, sources, [])
    calls = []
    original = publication._publications
    monkeypatch.setattr(publication, "_publications", lambda key, tip: calls.append(key) or original(key, tip))
    publication._SESSION_RECORDS.clear()
    assert update._publish_incremental(repo, [], selection)["errors"] == 0
    assert calls == [str(repo.resolve())]
    assert list(publication._SESSION_RECORDS) == [str(repo.resolve())]
    assert not list(tmp_path.glob(".admrule-update-*"))


def test_candidate_tree_lives_beside_the_repository(tmp_path, monkeypatch):
    """/tmp can be RAM-backed. The candidate tree and the import spool go beside the data repository."""
    from admrules import import_admrules

    repo, _, selection, sources = _published_without_detail(tmp_path, monkeypatch, "1")
    _source(monkeypatch, sources, [])
    seen = []
    original = import_admrules.import_from_cache
    monkeypatch.setattr(update, "import_from_cache",
                        lambda candidate, **kwargs: seen.append(candidate) or original(candidate, **kwargs))
    assert update._publish_incremental(repo, [], selection)["errors"] == 0
    assert len(seen) == 1 and seen[0].parent.parent == repo.parent
    assert seen[0].parent.name.startswith(".admrule-update-")


def _exempt(monkeypatch, *serials):
    """Replace the fixed source-absent list and refuse every real source request."""
    from admrules import absent_published_details, api_client

    monkeypatch.setattr(absent_published_details, "SOURCE_ABSENT_PUBLISHED_SERIALS", frozenset(serials))
    monkeypatch.setattr(api_client, "_request", lambda *args, **kwargs: pytest.fail("source request"))


def test_source_absent_list_is_the_issue_29_table():
    from admrules.absent_published_details import SOURCE_ABSENT_PUBLISHED_SERIALS

    assert SOURCE_ABSENT_PUBLISHED_SERIALS == {
        "2000000002205", "2100000001014", "2100000001016", "2100000225900", "2100000236740",
        "2100000244186", "2100000256022", "2100000265358", "2100000277812", "2100000277934",
        "2100000277960", "2100000279712", "2100000279728", "2100000279756", "2100000280320",
        "2200000106139", "2200000107953", "3507",
    }


def test_listed_absent_detail_is_exempt_without_source_call(tmp_path, monkeypatch):
    import subprocess

    from admrules import cache

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch, "1")
    _exempt(monkeypatch, "1")
    calls = []
    _source(monkeypatch, {}, calls)
    result = update._publish_incremental(repo, [], selection)
    assert calls == []
    assert result["errors"] == 0 and result["committed"] == 0
    assert _head(repo) == head
    assert "행정규칙일련번호: 1" in subprocess.check_output(["git", "-C", str(repo), "log", "--format=%B"]).decode()
    assert cache.get_detail("1") is None


def test_unlisted_absent_detail_is_still_refetched_and_named(tmp_path, monkeypatch):
    from admrules.snapshot import RebuildRequired

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch, "1", "2")
    _exempt(monkeypatch, "1")
    calls = []
    _source(monkeypatch, {}, calls)
    with pytest.raises(RebuildRequired, match=r"published detail input is absent: count=1 serials=2$"):
        update._publish_incremental(repo, [], selection)
    assert calls == [("2", True)]
    assert _head(repo) == head


def test_unlisted_absent_detail_is_recovered_beside_a_listed_one(tmp_path, monkeypatch):
    repo, _, selection, sources = _published_without_detail(tmp_path, monkeypatch, "1", "2")
    _exempt(monkeypatch, "1")
    calls = []
    _source(monkeypatch, {"2": sources["2"]}, calls)
    assert update._publish_incremental(repo, [], selection)["errors"] == 0
    assert calls == [("2", True)]


@pytest.mark.parametrize("first_handoff", [True, False])
def test_only_the_first_handoff_compares_the_published_history(tmp_path, monkeypatch, first_handoff):
    """A cached detail of a listed source-absent serial is also compared."""
    from admrules import cache
    from admrules.snapshot import RebuildRequired
    from tests.test_admrules.test_snapshot import detail

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch, "1")
    _exempt(monkeypatch, "1")
    cache.put_detail("1", detail("1", issue="20240101", name="다른 이름"))
    calls = []
    _source(monkeypatch, {}, calls)
    if first_handoff:
        with pytest.raises(RebuildRequired, match=r"original publication body differs: count=1 serials=1$"):
            update._publish_incremental(repo, [], selection, first_handoff=True)
    else:
        assert update._publish_incremental(repo, [], selection)["errors"] == 0
    assert calls == []
    assert _head(repo) == head


def test_run_pre_recovery_skips_listed_absent_detail(tmp_path, monkeypatch):
    class Counter:
        def snapshot(self):
            return 0, 0, 0

    class Reached(Exception):
        pass

    repo, head, _, _ = _published_without_detail(tmp_path, monkeypatch, "1")
    _exempt(monkeypatch, "1")
    calls = []
    _source(monkeypatch, {}, calls)
    import core.compiler_handoff as handoff
    monkeypatch.setattr(handoff, "require_compiler_handoff", lambda *args, **kwargs: None)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [])
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: Counter())

    def snapshot(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(update, "write_current_snapshot", snapshot)
    with pytest.raises(Reached):
        update.run(repo=repo, commit=True)
    assert calls == []
    assert _head(repo) == head


def test_recover_published_details_skips_listed_serials(tmp_path, monkeypatch):
    from admrules import fetch_cache

    monkeypatch.setattr(fetch_cache.cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(fetch_cache, "committed_serials", lambda repo: {"1", "2", "3"})
    _exempt(monkeypatch, "1")
    recovered = []
    monkeypatch.setattr(fetch_cache, "recover_details", lambda serials: recovered.append(serials) or [])
    fetch_cache.recover_published_details(tmp_path, [{"행정규칙일련번호": "3"}])
    assert recovered == [["2"]]


@pytest.mark.parametrize("first_handoff", [True, False])
def test_only_the_first_handoff_reads_the_past_details(tmp_path, monkeypatch, first_handoff):
    """A daily update does not read the XML of a past revision. A file with another serial then does not stop it (#180)."""
    from admrules import cache
    from tests.test_admrules.test_snapshot import detail

    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch)
    cache.put_detail("1", detail("9", issue="20240101"))
    read, get_detail = [], cache.get_detail
    monkeypatch.setattr(cache, "get_detail", lambda serial: read.append(serial) or get_detail(serial))
    if first_handoff:
        with pytest.raises(RuntimeError, match="serial mismatch: requested=1"):
            update._publish_incremental(repo, [], selection, first_handoff=True)
    else:
        assert update._publish_incremental(repo, [], selection)["errors"] == 0
        assert set(read) == {"2"}
    assert _head(repo) == head


@pytest.mark.parametrize('count', [50, 51, 52])
def test_history_mismatch_limit_only_bounds_display(tmp_path, monkeypatch, count):
    from admrules import cache
    from admrules.import_admrules import verify_history
    from admrules.snapshot import RebuildRequired
    from tests.test_admrules.test_snapshot import detail

    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    serials = [str(i) for i in range(1, count + 1)]
    for serial in serials:
        cache.put_detail(serial, detail(serial))
    originals = {('123', serial): {(b'body.md', serial)} for serial in serials}
    evidence = {serial: {('admrules', '123')} for serial in serials}
    monkeypatch.setattr('admrules.import_admrules.read_blob', lambda repo, oid: b'old')
    shown = ','.join(sorted(serials)[:50]) + (',...' if count > 50 else '')
    with pytest.raises(RebuildRequired) as error:
        verify_history(tmp_path, originals, evidence, selected=set(), exempt=set())
    assert str(error.value).endswith(f'original publication body differs: count={count} serials={shown}')


@pytest.mark.parametrize('change, message', [
    (None, None), ('status', None), ('repeal', 'identity or kind changed: 1$'), ('identity', 'identity or kind changed: 1$'),
])
def test_first_handoff_checks_the_kind_and_allows_another_status(tmp_path, monkeypatch, change, message):
    from admrules import cache
    from admrules.snapshot import RebuildRequired
    from tests.test_admrules.test_snapshot import detail

    repo, head, selection, sources = _published_without_detail(tmp_path, monkeypatch)
    cache.put_detail('1', {None: sources['1'], 'status': detail('1', issue='20240101', status='N'),
                           'repeal': detail('1', issue='20240101', amendment='폐지', code='200404', status='N'),
                           'identity': sources['1'].replace(b'>123<', b'>456<')}[change])
    if message:
        with pytest.raises(RebuildRequired, match=message):
            update._publish_incremental(repo, [], selection, first_handoff=True)
    else:
        assert update._publish_incremental(repo, [], selection, first_handoff=True)['errors'] == 0
    assert _head(repo) == head


def test_earlier_recovery_stays_after_the_window_moves(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from admrules import cache
    from core.recovery import pending
    from tests.test_admrules.test_snapshot import detail

    repo, head, selection, sources = _published_without_detail(tmp_path, monkeypatch)
    body = next(repo.rglob('본문.md'))
    original = body.read_bytes()
    cache.put_detail('3', detail('3', issue='20231231'))
    cache.put_detail('1', sources['1'].replace('본문'.encode(), '교정'.encode()))

    def rows(history=True, **kwargs):
        serials = (['3', '1', '2'] if kwargs.get('date_range') == '20231231~20240102' else ['1', '2'])
        return [{'행정규칙일련번호': serial} for serial in (serials if history else ['2'])]

    windows = iter(['20231231~20240102', '20240101~20240103'])
    monkeypatch.setattr(update, '_date_range', lambda days: next(windows))
    monkeypatch.setattr(update, 'fetch_all_current', rows)
    monkeypatch.setattr(update, 'fetch_details', lambda entries, **kw: SimpleNamespace(snapshot=lambda: (len(entries), 0, 0)))
    monkeypatch.setattr(update, 'write_current_snapshot', lambda *a, **kw: dict(selection, refreshed_details=0))
    monkeypatch.setattr(sys, 'argv', ['admrules.update', '--repo', str(repo), '--commit'])
    for _ in range(2):
        with pytest.raises(SystemExit, match="'recovery_pending': 1"):
            update.main()
        assert _head(repo) == head
        assert body.read_bytes() == original
        assert set(pending(repo)) == {'admrules:3'}


def _wrap_git(tmp_path, monkeypatch, action):
    """Put a ``git`` first on PATH that runs ``action`` when it reads HEAD with ``rev-parse --verify``."""
    import os
    import shutil

    real = shutil.which("git")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "git"
    fake.write_text(f'#!/bin/sh\ncase " $* " in *" rev-parse --verify"*" HEAD "*) {action};; esac\nexec "{real}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _committed_repo(tmp_path):
    import subprocess

    from tests.test_admrules.test_snapshot import init_repo

    repo = tmp_path / "repo"
    init_repo(repo)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    return repo


def test_publish_refuses_a_head_read_that_a_signal_ends(tmp_path, monkeypatch):
    # #80: before, any failure read as "no HEAD" and asked for a rebuild.
    from admrules.snapshot import RebuildRequired
    from core.publication import PublicationReadError

    repo = _committed_repo(tmp_path)
    _wrap_git(tmp_path, monkeypatch, "kill -KILL $$")
    with pytest.raises(PublicationReadError, match="^Cannot resolve publication HEAD$") as error:
        update._publish_incremental(repo, [], {"rules": {}, "required_body_ids": []})
    assert not isinstance(error.value, RebuildRequired)


def test_publish_still_asks_for_a_rebuild_without_head(tmp_path):
    from admrules.snapshot import RebuildRequired
    from tests.test_admrules.test_snapshot import init_repo

    repo = tmp_path / "repo"
    init_repo(repo)
    with pytest.raises(RebuildRequired, match="daily updates require an existing HEAD$"):
        update._publish_incremental(repo, [], {"rules": {}, "required_body_ids": []})


def _break_head_ref(repo):
    """Make the branch that HEAD names unreadable for Git: ``rev-parse --verify --quiet HEAD`` exits with 1."""
    (repo / ".git" / "refs" / "heads" / "main").write_text("not an object name\n")


def test_publish_refuses_a_broken_head_reference(tmp_path):
    # Exit code 1 of ``rev-parse --quiet`` alone does not mean an unborn HEAD.
    from admrules.snapshot import RebuildRequired
    from core.publication import PublicationReadError

    repo = _committed_repo(tmp_path)
    _break_head_ref(repo)
    with pytest.raises(PublicationReadError) as error:
        update._publish_incremental(repo, [], {"rules": {}, "required_body_ids": []})
    assert not isinstance(error.value, RebuildRequired)


def test_daily_window_ends_on_the_korean_date(monkeypatch):
    from datetime import datetime, timezone

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 22, 16, 0, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(update, 'datetime', Clock)
    assert update._date_range(14) == '20261209~20261223'
