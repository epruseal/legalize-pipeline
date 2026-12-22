"""Regression coverage for refusing historical backfills on a published law tree."""

import subprocess

import pytest

from laws import git_engine
from laws import import_laws, rebuild
from laws.import_laws import RebuildRequired, require_monotonic_revision


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _frontmatter(mst: str, prom: str, num: str, *, quoted: bool, law_id: str = "") -> str:
    q = "'" if quoted else ""
    return (
        "---\n"
        + (f"법령ID: '{law_id}'\n" if law_id else "") +
        f"법령MST: {mst}\n"
        f"공포일자: {q}{prom}{q}\n"
        f"공포번호: {q}{num}{q}\n"
        "---\n\n본문\n"
    )


@pytest.fixture
def law_repo(tmp_path, monkeypatch):
    """A git repo standing in for legalize-kr, wired into laws.git_engine and laws.import_laws."""
    repo = tmp_path / "legalize-kr"
    (repo / "kr" / "민법").mkdir(parents=True)
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    monkeypatch.setattr(git_engine, "LAW_REPO", repo)
    monkeypatch.setattr(import_laws, "KR_DIR", repo / "kr")
    return repo


def _commit_version(repo, rel, mst, prom, num, *, quoted=False, law_id=""):
    (repo / rel).write_text(_frontmatter(mst, prom, num, quoted=quoted, law_id=law_id), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"법령MST: {mst}")


@pytest.mark.parametrize("quoted", [False, True])
def test_head_law_version_reads_quoted_and_bare_frontmatter(law_repo, quoted):
    _commit_version(law_repo, "kr/민법/법률.md", "300", "2024-01-15", "00031", quoted=quoted)

    assert git_engine.head_law_version("kr/민법/법률.md") == ("20240115", "00031", "300")


def test_head_law_version_returns_none_for_unknown_path(law_repo):
    _commit_version(law_repo, "kr/민법/법률.md", "300", "2024-01-15", "00031")

    assert git_engine.head_law_version("kr/없는법/법률.md") is None


@pytest.mark.parametrize("head_num, candidate_date, num, mst, blocked", [
    ("00031", "19900101", "1", "100", True),
    ("00031", "20240115", "30", "301", True),
    ("00031", "20240115", "31", "299", True),
    ("00031", "20240115", "32", "301", False),
    ("8", "20240115", "31", "301", False),
    ("00031", "20240115", "31", "300", False),
    ("00031", "", "", "1", True),
])
def test_backfill_guard_uses_date_number_and_serial(law_repo, head_num, candidate_date, num, mst, blocked):
    path = "kr/민법/법률.md"
    _commit_version(law_repo, path, "300", "2024-01-15", head_num, quoted=True, law_id="001234")
    candidate = {"법령ID": "001234", "공포일자": candidate_date, "공포번호": num}
    if blocked:
        with pytest.raises(RebuildRequired, match=f"MST {mst} predates published MST 300"):
            require_monotonic_revision(path, candidate, mst)
    else:
        require_monotonic_revision(path, candidate, mst)


def test_new_law_does_not_require_rebuild(law_repo):
    _commit_version(law_repo, "kr/민법/법률.md", "300", "2024-01-15", "00031")
    require_monotonic_revision("kr/신법/법률.md", {"공포일자": "20240101", "공포번호": "1"}, "400")


def test_dry_run_does_not_stage_infrastructure(law_repo, monkeypatch):
    (law_repo / "README.md").write_text("Local documentation")
    monkeypatch.setattr(rebuild, "LAW_REPO", law_repo)
    assert rebuild.commit_infra(dry_run=True) is None
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=law_repo, text=True)
    assert status == "?? README.md\n"


def test_csv_backfill_requires_rebuild_without_detail_fetch(law_repo, monkeypatch, tmp_path):
    """CSV backfills leave the published file and history intact."""
    text = _frontmatter("300", "2024-01-15", "00031", quoted=False)
    (law_repo / "kr/민법/법률.md").write_text(text.replace("---\n", "---\n법령ID: '000001'\n", 1), encoding="utf-8")
    _git(law_repo, "add", "kr")
    _git(law_repo, "commit", "-qm", "법령MST: 300")
    monkeypatch.setattr(import_laws, "KR_DIR", law_repo / "kr")
    monkeypatch.setattr(import_laws, "get_processed_msts", lambda: set())
    monkeypatch.setattr(import_laws, "mark_processed", lambda _mst: None)
    monkeypatch.setattr(import_laws, "parse_csv", lambda _path: [{
        "법령MST": "100",
        "소관부처명": "법무부",
        "법령ID": "000001",
        "법령명": "민법",
        "공포일자": "19900101",
        "공포번호": "1",
        "시행일자": "19900101",
        "법령구분코드": "A",
        "법령구분명": "법률",
        "법령분야명": "민사",
    }])
    monkeypatch.setattr(
        import_laws,
        "get_law_detail",
        lambda _mst: pytest.fail("CSV 복원은 상세 조회를 호출하면 안 된다"),
    )

    from core.recovery import RecoveryPending, pending
    with pytest.raises(RecoveryPending, match="History recovery pending"):
        import_laws.import_from_csv(tmp_path / "fallback.csv")
    assert "laws:100" in pending(law_repo)

    assert "법령MST: 300" in subprocess.check_output(
        ["git", "show", "HEAD:kr/민법/법률.md"], cwd=law_repo, text=True
    )


def test_same_identity_at_other_path_blocks_older_revision(law_repo, monkeypatch):
    monkeypatch.setattr(import_laws, "KR_DIR", law_repo / "kr")
    rel = "kr/민법/법률.md"
    (law_repo / rel).write_text(_frontmatter("300", "2024-01-15", "00031", quoted=False).replace("---\n", "---\n법령ID: '7'\n", 1),
                                encoding="utf-8")
    _git(law_repo, "add", "-A")
    _git(law_repo, "commit", "-qm", "법령MST: 300")
    candidate = {"법령ID": "7", "공포일자": "20200101", "공포번호": "1"}
    for _ in range(2):
        with pytest.raises(import_laws.OlderRevision, match="at kr/민법/법률.md"):
            require_monotonic_revision("kr/새민법/법률.md", candidate, "100")
    require_monotonic_revision("kr/새민법/법률.md", {**candidate, "공포일자": "20250101"}, "400")


def test_candidate_checks_reject_a_dirty_document(law_repo, monkeypatch):
    from laws.import_laws import PathCollision, prepare_revision
    monkeypatch.setattr(import_laws, "KR_DIR", law_repo / "kr")
    _commit_version(law_repo, "kr/민법/법률.md", "300", "2024-01-15", "00031")
    candidate = {"공포일자": "20250101", "공포번호": "1"}
    prepare_revision("400", candidate, "kr/신법/법률.md", True, lambda: None)
    require_monotonic_revision("kr/신법/법률.md", candidate, "400")
    target = law_repo / "kr" / "민법" / "법률.md"
    target.write_bytes(target.read_bytes().replace(b"300", b"301"))
    with pytest.raises(PathCollision):
        prepare_revision("400", candidate, "kr/신법/법률.md", True, lambda: None)
    with pytest.raises(PathCollision):
        require_monotonic_revision("kr/신법/법률.md", candidate, "400")


def test_anonymous_retry_requires_exact_head(law_repo, monkeypatch):
    from laws import update
    from laws.converter import PathCollision, plan_current_law_paths

    for module in (update, import_laws):
        monkeypatch.setattr(module, "KR_DIR", law_repo / "kr")
    path = "kr/민법/법률.md"
    _commit_version(law_repo, path, "300", "2024-01-15", "00031")
    content = (law_repo / path).read_text(encoding="utf-8")
    metadata = {"법령명한글": "민법", "법령구분": "법률", "법령ID": ""}
    entries = [("300", {"metadata": metadata})]
    assert plan_current_law_paths(entries, occupied=import_laws._occupied_paths()) == {"300": path}
    assert update._current_law_path("민법", "법률", "") == path
    assert import_laws.prepare_revision("300", metadata, path, True, lambda: content) == (True, content)
    with pytest.raises(PathCollision):
        import_laws.prepare_revision("300", metadata, path, True, lambda: content + "변경")
    assert (law_repo / path).read_text(encoding="utf-8") == content


@pytest.mark.parametrize('mode', ['cache', 'csv', 'update'])
@pytest.mark.parametrize('older', [False, True])
def test_rename_into_occupied_group(law_repo, monkeypatch, sample_law_detail, mode, older):
    from core.recovery import RecoveryPending, pending
    from laws import update, checkpoint

    kr = law_repo / 'kr'
    for module in (update, import_laws):
        monkeypatch.setattr(module, 'KR_DIR', kr)
    monkeypatch.setattr(checkpoint, 'CHECKPOINT_FILE', law_repo.parent / 'cursor.json')
    old = 'kr/옛법/법률.md'
    new = 'kr/새법/법률(법률)_003.md'
    protected = {'kr/새법/법률.md': '001', 'kr/새법/법률(법률).md': '002'}
    for index, (path, owner) in enumerate({**protected, old: '003'}.items(), 1):
        target = law_repo / path
        target.parent.mkdir(exist_ok=True)
        text = _frontmatter(str(index), '2024-01-15', '1', quoted=True)
        target.write_text(text.replace('---\n', f"---\n법령ID: '{owner}'\n", 1), encoding='utf-8')
    _git(law_repo, 'add', 'kr')
    _git(law_repo, 'commit', '-qm', 'seed')

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=law_repo)

    before = git('rev-parse', 'HEAD')
    originals = {p: (law_repo / p).read_bytes() for p in [*protected, old]}
    meta = {**sample_law_detail['metadata'], '법령ID': '003', '법령MST': '4', '법령명한글': '새법',
            '법령구분': '법률', '공포일자': '20230101' if older else '20250101'}
    detail = {**sample_law_detail, 'metadata': meta}
    if mode == 'cache':
        monkeypatch.setattr(import_laws.cache, 'list_cached_msts', lambda: ['4'])
        monkeypatch.setattr(import_laws, 'get_cached_law_detail', lambda mst: detail)
        run = import_laws.import_from_cache
    elif mode == 'csv':
        monkeypatch.setattr(import_laws, 'parse_csv', lambda path: [{**meta, '법령명': '새법', '법령구분명': '법률'}])
        def run(**kwargs):
            return import_laws.import_from_csv(law_repo / 'fixture.csv', **kwargs)
    else:
        monkeypatch.setattr(update, 'LAW_API_KEY', 'fixture')
        monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': [{'법령일련번호': '4'}], 'totalCnt': 1})
        monkeypatch.setattr(update, 'get_law_detail', lambda mst, **kw: detail)
        def run(**kwargs):
            return update.update(augment_history=False, **kwargs)

    run(dry_run=True)
    assert git('rev-parse', 'HEAD') == before
    assert not git('status', '--porcelain', '--', 'kr')
    assert not pending(law_repo)
    for iteration in range(2):
        if older:
            with pytest.raises(RecoveryPending):
                run()
            assert 'laws:4' in pending(law_repo)
            assert git('rev-parse', 'HEAD') == before
            assert (law_repo / old).read_bytes() == originals[old]
            assert not (law_repo / new).exists()
        else:
            assert run() == (1 if iteration == 0 else 0)
            assert import_laws._occupied_paths() == {**protected, new: '003'}
            assert not (law_repo / old).exists()
            assert git('rev-parse', 'HEAD^') == before
            assert set(git('diff', '--no-renames', '--name-only', '-z', 'HEAD^', 'HEAD').decode().split('\0')[:-1]) == {old, new}
        assert not git('status', '--porcelain', '--', 'kr')
        assert all((law_repo / path).read_bytes() == originals[path] for path in protected)


@pytest.mark.parametrize('mode', ['cache', 'csv', 'update'])
@pytest.mark.parametrize('case', ['competition', 'same_day', 'duplicate', 'both', 'release', 'pending'])
def test_rename_order_and_ambiguity(law_repo, monkeypatch, sample_law_detail, mode, case):
    from laws import checkpoint, update
    from laws.converter import PathCollision

    for module in (update, import_laws):
        monkeypatch.setattr(module, 'KR_DIR', law_repo / 'kr')
    monkeypatch.setattr(checkpoint, 'CHECKPOINT_FILE', law_repo.parent / 'cursor.json')

    def git(*args):
        return subprocess.check_output(['git', *args], cwd=law_repo)

    def seed(name, owner, mst):
        path = law_repo / 'kr' / name / '법률.md'
        path.parent.mkdir(exist_ok=True)
        text = _frontmatter(mst, '2024-01-01', '1', quoted=True)
        path.write_text(text.replace('---\n', f"---\n법령ID: '{owner}'\n", 1), encoding='utf-8')

    if case == 'competition':
        seed('새법', '001', '9')
        rows = [('1', '옛법', '003', '20240101', '1'), ('2', '새법', '002', '20240102', '1'),
                ('3', '새법', '003', '20240103', '1')]
        expected = {'kr/새법/법률.md': '001', 'kr/새법/법률(법률).md': '002', 'kr/새법/법률(법률)_003.md': '003'}
    elif case == 'same_day':
        seed('하법', '003', '8')
        rows = [('8', '하법', '003', '20240101', '1'), ('2', '가법', '003', '20240101', '2')]
        expected = {'kr/가법/법률.md': '003'}
    elif case in ('both', 'release', 'pending'):
        seed('새법', '001', '1')
        seed('옛법', '003', '3')
        def extra(stem, owner, mst):
            text = _frontmatter(mst, '2024-01-01', '1', quoted=True)
            (law_repo / 'kr' / '새법' / stem).write_text(text.replace('---\n', f"---\n법령ID: '{owner}'\n", 1))
        extra('법률(법률).md', '002', '2')
        protected = law_repo / 'kr/새법/법률(법률).md'
        original = protected.read_bytes()
        rows = [('5', '새법', '003', '20250102', '2')]
        if case == 'both':
            extra('법률(법률)_003.md', '003', '4')
        else:
            rows.insert(0, ('4', '다른법', '001', '20250101', '1'))
            if case == 'pending':
                rows.insert(0, ('6', '새법', '003', '20230101', '1'))
            expected = {'kr/다른법/법률.md': '001', 'kr/새법/법률(법률).md': '002', 'kr/새법/법률.md': '003'}
    else:
        seed('옛법', '003', '1')
        seed('더옛법', '003', '2')
        rows = [('3', '새법', '003', '20240103', '2')]
    _git(law_repo, 'add', 'kr')
    _git(law_repo, 'commit', '-qm', 'seed')
    before = git('rev-parse', 'HEAD')
    details = {}
    for mst, title, owner, day, number in rows:
        meta = {**sample_law_detail['metadata'], '법령명한글': title, '법령구분': '법률', '법령MST': mst,
                '법령ID': owner, '공포일자': day, '공포번호': number}
        details[mst] = {**sample_law_detail, 'metadata': meta}
    if mode == 'cache':
        monkeypatch.setattr(import_laws.cache, 'list_cached_msts', lambda: list(details))
        monkeypatch.setattr(import_laws, 'get_cached_law_detail', details.__getitem__)
        run = import_laws.import_from_cache
    elif mode == 'csv':
        monkeypatch.setattr(import_laws, 'parse_csv', lambda path: [
            {**d['metadata'], '법령명': d['metadata']['법령명한글'], '법령구분명': '법률'} for d in details.values()])

        def run():
            return import_laws.import_from_csv(law_repo / 'fixture.csv')
    else:
        search = [{**d['metadata'], '법령일련번호': mst} for mst, d in details.items()]
        monkeypatch.setattr(update, 'LAW_API_KEY', 'fixture')
        monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': search, 'totalCnt': len(search)})
        monkeypatch.setattr(update, 'get_law_detail', details.__getitem__)

        def run():
            return update.update(augment_history=False)

    if case in ('duplicate', 'both'):
        with pytest.raises(PathCollision):
            run()
        assert git('rev-parse', 'HEAD') == before
    elif case in ('release', 'pending'):
        from core.recovery import RecoveryPending, pending
        for iteration in range(2):
            if case == 'pending':
                with pytest.raises(RecoveryPending):
                    run()
                assert pending(law_repo)['laws:6']['metadata']['path'] == 'kr/새법/법률(법률)_003.md'
            else:
                assert run() == (2 if iteration == 0 else 0)
            assert git('rev-parse', 'HEAD~2') == before
            assert protected.read_bytes() == original
            assert import_laws._occupied_paths() == expected
    else:
        assert run() == (3 if case == 'competition' else 1)
        assert import_laws._occupied_paths() == expected
        latest = next(path for path, owner in expected.items() if owner == '003')
        assert git_engine.head_law_version(latest)[2] == rows[-1][0]
        head = git('rev-parse', 'HEAD')
        assert run() == 0
        assert git('rev-parse', 'HEAD') == head
        assert import_laws._occupied_paths() == expected
    assert not git('status', '--porcelain', '--', 'kr')


@pytest.mark.parametrize('raw_id', [b'', b' '])
def test_rebuild_unknown_ids_stop_before_write(law_repo, monkeypatch, detail_response_xml, raw_id):
    from laws import api_client
    from laws.converter import PathCollision

    monkeypatch.setattr(rebuild, 'LAW_REPO', law_repo)
    xml = detail_response_xml.replace(b'001234', raw_id)
    monkeypatch.setattr(api_client.cache, 'get_detail', lambda mst: xml.replace('통칙'.encode(), mst.encode()))
    entries = [(mst, api_client.get_cached_law_detail(mst)) for mst in ('10', '11')]
    with pytest.raises(PathCollision):
        rebuild.rebuild_law_commits(entries)
    assert not list(law_repo.rglob('*.md'))


def test_preview_three_new_ids(law_repo, monkeypatch, sample_law_detail, caplog):
    from laws import update, checkpoint

    for module in (update, import_laws):
        monkeypatch.setattr(module, 'KR_DIR', law_repo / 'kr')
    monkeypatch.setattr(checkpoint, 'CHECKPOINT_FILE', law_repo.parent / 'cursor.json')
    monkeypatch.setattr(update, 'LAW_API_KEY', 'fixture')
    rows = [{'법령일련번호': mst} for mst in ('1', '2', '3')]
    monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': rows, 'totalCnt': 3})
    def detail(mst, **kwargs):
        return {**sample_law_detail, 'metadata': {**sample_law_detail['metadata'], '법령명한글': '모의법',
                '법령ID': mst, '법령MST': mst, '법령구분': '법률'}}
    monkeypatch.setattr(update, 'get_law_detail', detail)
    with caplog.at_level('INFO', logger='laws.update'):
        update.update(augment_history=False, dry_run=True)
    preview = [line.split(' -> ')[-1] for line in caplog.messages if '[DRY-RUN] MST=' in line]
    assert not list(law_repo.rglob('*.md'))
    assert update.update(augment_history=False) == 3
    owners = import_laws._occupied_paths()
    assert preview == sorted(owners, key=owners.get)
