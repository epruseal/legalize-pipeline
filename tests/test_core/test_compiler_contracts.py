"""Independent contract probes for the fixed issue 17 implementation."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys

import pytest

from core import attachments
from core.compiler_handoff import CompilerHandoffError, require_compiler_handoff
from tests.test_core.test_compiler_integration import compile_baseline, git, isolate_laws, law_xml, rule_xml


@pytest.fixture(autouse=True)
def reset_rendering():
    attachments.reset_rendering()
    yield
    attachments.reset_rendering()


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_rejected_cli_has_no_attachment_cache_write(tmp_path, monkeypatch, corpus):
    from laws import update as laws_update
    from admrules import update as admin_update
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    git(repo, 'commit', '--allow-empty', '-qm', 'fixture')
    target = tmp_path / 'must-not-exist'
    monkeypatch.setenv('LEGALIZE_ATTACHMENT_CACHE_DIR', str(target))
    monkeypatch.setattr(laws_update, 'KR_DIR', repo / 'kr')
    monkeypatch.setattr(laws_update, 'search_laws', lambda **kw: pytest.fail('receive'))
    monkeypatch.setattr(admin_update, 'fetch_all_current', lambda **kw: pytest.fail('receive'))
    argv = [corpus + '.update', '--compiler-manifest', str(tmp_path / 'missing.json'), '--compiler-attachments', 'on', '--prepare-attachments']
    if corpus == 'admrules':
        argv += ['--repo', str(repo), '--commit']
    monkeypatch.setattr(sys, 'argv', argv)
    with pytest.raises(CompilerHandoffError):
        (laws_update if corpus == 'laws' else admin_update).main()
    print(json.dumps({'case': corpus, 'rejected': True, 'created_attachment_cache': target.exists()}, ensure_ascii=False))
    assert not target.exists(), 'Rejected compiler handoff created the attachment cache before validation'


def test_rejected_direct_preparation_has_no_write(tmp_path, monkeypatch):
    repo, cache, manifest = compile_baseline(tmp_path, 'laws', {'503': law_xml()})
    update, _, _ = isolate_laws(monkeypatch, tmp_path, repo, cache)
    monkeypatch.setattr(update, 'search_laws', lambda **kw: pytest.fail('receive'))
    before = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(CompilerHandoffError):
        update.update(compiler_manifest=manifest, compiler_attachments='off', attachment_preparation=attachments.PreparationOptions())
    assert git(repo, 'rev-parse', 'HEAD') == before


@pytest.mark.parametrize('selected,expected', [('124', False), ('123', True)])
def test_real_admin_applied_boolean_both_are_supported(tmp_path, selected, expected):
    repo, cache, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml(), '124': rule_xml('124', '20240601')}, selected=selected)
    value = json.loads(manifest.read_text())
    print('APPLIED_BOOLEAN ' + json.dumps({'selected': selected, 'actual': value['current_snapshot_applied']}))
    assert value['current_snapshot_applied'] is expected
    require_compiler_handoff(repo, 'admrules', manifest=manifest, attachments='off')


@pytest.mark.parametrize('kind', ['ordinary_field', 'event', 'snapshot'])
def test_legacy_distinguishes_enforcement_evidence(tmp_path, kind):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    path = repo / 'kr' / 'fixture' / '법률.md'
    path.parent.mkdir(parents=True)
    path.write_text("---\n법령ID: '1'\n법령MST: '10'\n시행일자: 2025-01-01\n---\n본문\n")
    git(repo, 'add', '.')
    message = {'ordinary_field': 'baseline', 'event': 'law event\n\nEffective-Date: 2025-01-01\nrevision: 10\nevent_date: 2025-01-01\nstatus: active', 'snapshot': 'Record date snapshot 2025-01-01\n\nEffective-Date: 2025-01-01'}[kind]
    git(repo, 'commit', '-qm', message)
    if kind == 'ordinary_field':
        require_compiler_handoff(repo, 'laws')
    else:
        with pytest.raises(CompilerHandoffError):
            require_compiler_handoff(repo, 'laws')


def test_law_cli_metadata_failure_retry_and_dry_boundary(tmp_path, monkeypatch):
    repo, cache, manifest = compile_baseline(tmp_path, 'laws', {'503': law_xml()})
    update, _, _ = isolate_laws(monkeypatch, tmp_path, repo, cache)
    from laws import generate_metadata as metadata
    for key, value in {'LAW_REPO': repo, 'KR_DIR': repo / 'kr', 'METADATA_FILE': repo / 'metadata.json', 'STATS_FILE': repo / 'stats.json', 'ANOMALIES_FILE': repo / 'anomalies.json'}.items():
        monkeypatch.setattr(metadata, key, value)
    monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': [{'법령일련번호': '504', '법령명한글': '검증법', '공포일자': '20030101'}], 'totalCnt': 1})
    (cache / 'detail' / '504.xml').write_bytes(law_xml('504', '20030101', '제1조 새 본문'))
    argv = ['laws.update', '--no-augment-history', '--compiler-manifest', str(manifest), '--compiler-attachments', 'off']
    monkeypatch.setattr(sys, 'argv', argv)
    original = metadata.save
    def fail():
        raise OSError('independent metadata failure')
    monkeypatch.setattr(metadata, 'save', fail)
    with pytest.raises(OSError, match='independent metadata failure'):
        update.main()
    assert b'504' in git(repo, 'show', 'HEAD:kr/검증법/법률.md')
    after_publication = git(repo, 'rev-parse', 'HEAD')
    monkeypatch.setattr(metadata, 'save', original)
    update.main()
    assert git(repo, 'rev-parse', 'HEAD') == after_publication
    assert set(json.loads((repo / 'metadata.json').read_text())) == {'504'}
    before = {p.name: p.read_bytes() for p in repo.glob('*.json')}
    monkeypatch.setattr(metadata, 'save', lambda: pytest.fail('dry metadata write'))
    monkeypatch.setattr(sys, 'argv', argv + ['--dry-run'])
    update.main()
    assert {p.name: p.read_bytes() for p in repo.glob('*.json')} == before


def test_same_serial_repeal_cannot_delete_published_body(tmp_path, monkeypatch):
    from admrules import cache, snapshot, update
    from admrules.import_admrules import import_from_cache
    from tests.test_admrules.test_snapshot import detail, init_repo, source_row
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('1', detail('1'))
    cache.put_detail('2', detail('2', name='다른 규정').replace('<행정규칙ID>123</행정규칙ID>'.encode(), '<행정규칙ID>456</행정규칙ID>'.encode()))
    repo = tmp_path / 'repo'
    init_repo(repo)
    assert import_from_cache(repo, commit=True)['committed'] == 2
    paths = list(repo.rglob('본문.md'))
    before = {str(p.relative_to(repo)): p.read_bytes() for p in paths}
    head = git(repo, 'rev-parse', 'HEAD')
    cache.put_detail('1', detail('1', amendment='폐지', code='200404', status='N'))
    selection = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'456': '2'}, 'required_body_ids': ['456'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
    with pytest.raises(snapshot.RebuildRequired):
        update._publish_incremental(repo, ['1', '2'], selection)
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')} == before


def test_unchanged_selection_checks_original_without_import(tmp_path, monkeypatch):
    from admrules import cache, snapshot, update
    from admrules.converter import xml_to_markdown
    raw = rule_xml()
    repo, store, _ = compile_baseline(tmp_path, 'admrules', {'123': raw})
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    changed = raw.replace('제1조 목적'.encode(), '제1조 동일serial 정정'.encode())
    path = next(repo.rglob('본문.md'))
    path.write_text(xml_to_markdown(changed))
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'maintenance without publication markers')
    cache.put_detail('123', changed)
    current = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '123'},
               'required_body_ids': ['ABC'], 'refreshed_details': 0}
    (store / snapshot.SNAPSHOT_NAME).write_text(json.dumps(current))
    assert snapshot._snapshot_changes(repo, current) == ([], {})
    head = git(repo, 'rev-parse', 'HEAD')
    body = path.read_bytes()
    with pytest.raises(snapshot.RebuildRequired, match='original publication'):
        update._publish_incremental(repo, [], current)
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert path.read_bytes() == body
    assert not git(repo, 'status', '--porcelain')


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
@pytest.mark.parametrize('kind', ['partial_omission', 'substituted_duplicate'])
def test_manifest_requires_each_actual_revision(tmp_path, corpus, kind):
    sources = {'503': law_xml(), '504': law_xml('504', '20030101', '제1조 다음')} if corpus == 'laws' else {
        '123': rule_xml(), '124': rule_xml('124', '20240601', '제1조 다음')}
    repo, _, manifest = compile_baseline(tmp_path, corpus, sources)
    require_compiler_handoff(repo, corpus, manifest=manifest, attachments='off')
    value = json.loads(manifest.read_text())
    revisions = value['date_index']['revisions']
    assert len(revisions) == 2
    value['date_index']['revisions'] = revisions[:1] if kind == 'partial_omission' else [revisions[-1], revisions[-1]]
    manifest.write_text(json.dumps(value))
    before = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, corpus, manifest=manifest, attachments='off')
    assert git(repo, 'rev-parse', 'HEAD') == before


def test_intermediate_future_publication_blob_is_checked(tmp_path, monkeypatch):
    from admrules import cache, snapshot, update
    from admrules.import_admrules import import_from_cache
    from tests.test_admrules.test_snapshot import detail, init_repo
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    repo = tmp_path / 'repo'
    init_repo(repo)
    cache.put_detail('2', detail('2', issue='20240102'))
    assert import_from_cache(repo, serials=['2'], commit=True)['committed'] == 1
    cache.put_detail('3', detail('3', issue='20240103', effective='20990101', status='N'))
    current = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'123': '2'},
               'required_body_ids': ['123'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(current))
    git(repo, 'config', 'filter.corrupt.clean', "sed 's/본문 3/변조된 이력/g'")
    git(repo, 'config', 'filter.corrupt.smudge', 'cat')
    (repo / '.git/info/attributes').write_text('*.md filter=corrupt\n')
    before = git(repo, 'rev-parse', 'HEAD')
    body = next(repo.rglob('본문.md')).read_bytes()
    assert not git(repo, 'status', '--porcelain')
    with pytest.raises(snapshot.RebuildRequired, match='committed body differs'):
        update._publish_incremental(repo, ['2', '3'], current)
    assert git(repo, 'rev-parse', 'HEAD') == before
    assert next(repo.rglob('본문.md')).read_bytes() == body
    assert not git(repo, 'log', '--format=%H', '--grep=^행정규칙일련번호: 3$')


@pytest.mark.parametrize('change', ['status', 'body', 'identity', 'amendment'])
def test_nonselected_original_allows_only_status_observation(tmp_path, monkeypatch, change):
    from admrules import cache, snapshot, update
    original = rule_xml('123')
    later = rule_xml('124', '20240601', '제1조 미래 본문').replace(
        b'</AdmRulService>', '<현행여부>Y</현행여부></AdmRulService>'.encode())
    repo, store, _ = compile_baseline(tmp_path, 'admrules', {'123': original, '124': later})
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    changed = later.replace('<현행여부>Y'.encode(), '<현행여부>N'.encode())
    if change == 'body':
        changed = changed.replace('미래 본문'.encode(), '변조 본문'.encode())
    elif change == 'identity':
        changed = changed.replace(b'ABC', b'OTHER')
    elif change == 'amendment':
        changed = changed.replace('제정'.encode(), '일부개정'.encode())
    cache.put_detail('124', changed)
    current = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '123'},
               'required_body_ids': ['ABC'], 'refreshed_details': 0}
    (store / snapshot.SNAPSHOT_NAME).write_text(json.dumps(current))
    head = git(repo, 'rev-parse', 'HEAD')
    if change == 'status':
        stats = update._publish_incremental(repo, ['123', '124'], current)
        assert stats['errors'] == stats['committed'] == stats['snapshot_committed'] == 0
    else:
        with pytest.raises(snapshot.RebuildRequired):
            update._publish_incremental(repo, ['123', '124'], current)
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert not git(repo, 'status', '--porcelain')


@pytest.mark.parametrize('alias', ['wrong_serial', 'conflicting_alias'])
def test_cached_detail_identity_precedes_every_consumer(tmp_path, monkeypatch, alias):
    from admrules import api_client, attachments as admin_attachments, cache, fetch_cache
    from admrules.import_admrules import cached_entries
    from core.counter import Counter
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    raw = rule_xml()
    if alias == 'conflicting_alias':
        raw = raw.replace('<행정규칙일련번호>123</행정규칙일련번호>'.encode(), b'<ID>125</ID><admrulSeq>123</admrulSeq>')
    cache.put_detail('125', raw)
    monkeypatch.setattr(api_client, '_request', lambda *a, **kw: pytest.fail('receive'))
    for consume in (lambda: api_client.get_admrule_detail('125'), lambda: cached_entries(serials=['125']),
                    lambda: fetch_cache._fetch_detail_task('125', Counter(), True),
                    lambda: admin_attachments.attachments_for('125')):
        with pytest.raises(RuntimeError, match='serial mismatch'):
            consume()
    assert (cache.CACHE_DIR / '125.xml').read_bytes() == raw


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_direct_prepare_off_rejects_before_writes(tmp_path, monkeypatch, corpus):
    from admrules import update as admin
    repo, store, manifest = compile_baseline(tmp_path, corpus, {'503': law_xml()} if corpus == 'laws' else {'123': rule_xml()})
    target = tmp_path / 'attachments-must-not-exist'
    monkeypatch.setenv('LEGALIZE_ATTACHMENT_CACHE_DIR', str(target))
    before = git(repo, 'rev-parse', 'HEAD')
    if corpus == 'laws':
        update, _, _ = isolate_laws(monkeypatch, tmp_path, repo, store)
        invoke = lambda: update.update(compiler_manifest=manifest, compiler_attachments='off', attachment_preparation=attachments.PreparationOptions())
        monkeypatch.setattr(update, 'search_laws', lambda **kw: pytest.fail('receive'))
    else:
        invoke = lambda: admin.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments='off', attachment_preparation=attachments.PreparationOptions())
        monkeypatch.setattr(admin, 'fetch_all_current', lambda **kw: pytest.fail('receive'))
    with pytest.raises(CompilerHandoffError):
        invoke()
    assert not target.exists()
    assert git(repo, 'rev-parse', 'HEAD') == before


@pytest.mark.parametrize('dry_run', [False, True])
def test_direct_on_prepare_uses_actual_render_mode(tmp_path, monkeypatch, dry_run):
    from laws.converter import law_to_markdown
    from laws.api_client import get_law_detail
    attachment_root = tmp_path / 'attachments'
    attachment_root.mkdir()
    monkeypatch.setenv('LEGALIZE_ATTACHMENT_CACHE_DIR', str(attachment_root))
    repo, store, manifest = compile_baseline(tmp_path, 'laws', {'503': law_xml()}, attachments=attachment_root)
    update, _, _ = isolate_laws(monkeypatch, tmp_path, repo, store)
    (store / 'detail/504.xml').write_bytes(law_xml('504', '20030101', '제1조 새 본문'))
    monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': [{'법령일련번호': '504', '법령명한글': '검증법', '공포일자': '20030101'}], 'totalCnt': 1})
    prepared = []
    def prepare(*args):
        assert attachments.rendering_root() == attachment_root
        prepared.append(args)
    monkeypatch.setattr(update, 'prepare_attachments', prepare)
    before = {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    head = git(repo, 'rev-parse', 'HEAD')
    result = update.update(augment_history=False, dry_run=dry_run, compiler_manifest=manifest,
                           compiler_attachments='on', attachment_preparation=attachments.PreparationOptions())
    assert attachments.rendering_root() == attachment_root
    if dry_run:
        assert not prepared
        assert git(repo, 'rev-parse', 'HEAD') == head
        assert {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before
    else:
        assert result == 1 and prepared
        assert git(repo, 'show', 'HEAD:kr/검증법/법률.md') == law_to_markdown(get_law_detail('504')).encode()
        assert b'flDownload' in git(repo, 'show', 'HEAD:kr/검증법/법률.md')


def test_hidden_untracked_blocks_even_empty_publication(tmp_path):
    from admrules import update
    from tests.test_admrules.test_snapshot import init_repo
    repo = tmp_path / 'repo'
    init_repo(repo)
    git(repo, 'commit', '--allow-empty', '-qm', 'base')
    git(repo, 'config', 'status.showUntrackedFiles', 'no')
    (repo / 'local-notes').write_text('preserve')
    head = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(RuntimeError, match='clean worktree'):
        update._publish_incremental(repo, [], {'rules': {}})
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert (repo / 'local-notes').read_text() == 'preserve'


@pytest.mark.parametrize('values', [('123', '124'), ('123', '123')])
def test_all_repeated_serial_candidates_precede_cache_replace(tmp_path, monkeypatch, values):
    from admrules import api_client, cache
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    previous = rule_xml()
    suffix = ''.join(f'<admrulSeq>{value}</admrulSeq>' for value in values).encode()
    incoming = previous.replace(b'</AdmRulService>', suffix + b'</AdmRulService>')
    cache.put_detail('123', previous)
    monkeypatch.setattr(api_client, '_request', lambda *a: type('Response', (), {'content': incoming})())
    if len(set(values)) > 1:
        with pytest.raises(RuntimeError, match='serial mismatch'):
            api_client.get_admrule_detail('123', refresh=True)
        assert cache.get_detail('123') == previous
    else:
        assert api_client.get_admrule_detail('123', refresh=True) == incoming
        assert cache.get_detail('123') == incoming


def _review_run(tmp_path, monkeypatch, history):
    from admrules import api_client, cache, update
    repo, store, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml()})
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    # The update requests each listed revision that is not published yet. The source has the cached detail.
    monkeypatch.setattr(api_client, '_request', lambda url, params: SimpleNamespace(content=cache.get_detail(params['ID'])))
    current = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '123', '현행연혁구분': '현행'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: current if kw.get('history') is False else history)
    return repo, store, lambda: update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments='off')


@pytest.mark.parametrize('same_name', [False, True])
def test_repeal_keeps_serial_identity_without_reserving_other_body_path(tmp_path, monkeypatch, same_name):
    from admrules import cache, snapshot
    history = [{'행정규칙ID': 'DEF', '행정규칙일련번호': '124', '현행연혁구분': '연혁'}]
    repo, _, run = _review_run(tmp_path, monkeypatch, history)
    repeal = rule_xml('124', '20240601').replace(b'ABC', b'DEF').replace('제정'.encode(), '폐지'.encode())
    if not same_name:
        repeal = repeal.replace('시험 지침'.encode(), '별도 고시'.encode())
    cache.put_detail('124', repeal)
    body = next(repo.rglob('본문.md')).read_bytes()
    assert run()['committed'] == 1
    head = git(repo, 'rev-parse', 'HEAD')
    assert next(repo.rglob('본문.md')).read_bytes() == body
    assert run()['committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head
    history[:] = [{'행정규칙ID': 'XYZ', '행정규칙일련번호': '124', '현행연혁구분': '연혁'}]
    cache.put_detail('124', repeal.replace(b'DEF', b'XYZ'))
    with pytest.raises(snapshot.RebuildRequired, match='identity changed'):
        run()
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert next(repo.rglob('본문.md')).read_bytes() == body


@pytest.mark.parametrize('listed', [False, True])
def test_unmarked_nonselected_publication_is_not_new(tmp_path, monkeypatch, listed):
    from admrules import cache, snapshot
    from admrules.converter import xml_to_markdown
    from core.publication import publication_state
    history = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '124', '현행연혁구분': '연혁'}] if listed else []
    repo, store, run = _review_run(tmp_path, monkeypatch, history)
    raw = rule_xml('124', '20240601')
    path = next(repo.rglob('본문.md'))
    first = path.read_bytes()
    path.write_text(xml_to_markdown(raw))
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'Maintenance import')
    path.write_bytes(first)
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'Restore selected revision')
    state = publication_state(repo)
    assert ('admrules', 'ABC', '124') in state.records and ('ABC', '124') not in state.originals
    cache.put_detail('124', raw.replace('제1조 목적'.encode(), '제1조 수정'.encode()))
    if not listed:
        from admrules import api_client
        def refresh_detail(serial, *, refresh=False):
            assert refresh is True and serial in {'123', '124'}
            cached = cache.get_validated_detail(serial)
            status = 'Y' if serial == '123' else 'N'
            return cached.replace(b'</AdmRulService>', f'<현행여부>{status}</현행여부></AdmRulService>'.encode())
        monkeypatch.setattr(api_client, 'get_admrule_detail', refresh_detail)
        previous = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '124'},
                    'required_body_ids': ['ABC'], 'refreshed_details': 0}
        (store / snapshot.SNAPSHOT_NAME).write_text(json.dumps(previous))
    head = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(snapshot.RebuildRequired, match='original publication is absent'):
        run()
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert path.read_bytes() == first


@pytest.mark.parametrize('changed', [False, True])
def test_legacy_missing_id_keeps_verified_serial_fallback(tmp_path, monkeypatch, changed):
    from admrules import api_client, cache, snapshot, update
    from admrules.import_admrules import import_from_cache
    from core import publication
    from tests.test_admrules.test_snapshot import init_repo
    raw = rule_xml().replace('<행정규칙ID>ABC</행정규칙ID>'.encode(), b'')
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('123', raw)
    assert import_from_cache(repo, serials=['123'], commit=True)['committed'] == 1
    state = publication.publication_state(repo)
    assert state.originals == publication._publications(str(repo.resolve()), publication.source_tip(repo)).originals
    assert ('123', '123') in state.originals
    current = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'123': '123'},
               'required_body_ids': ['123'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(current))
    entries = [{'행정규칙ID': '123', '행정규칙일련번호': '123', '현행연혁구분': '현행'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: entries)
    class Counter:
        def snapshot(self):
            return 1, 0, 0
    monkeypatch.setattr(update, 'fetch_details', lambda *a, **kw: Counter())
    monkeypatch.setattr(api_client, 'get_admrule_detail', lambda serial, **kw: cache.get_validated_detail(serial))
    head = git(repo, 'rev-parse', 'HEAD')
    body = next(repo.rglob('본문.md')).read_bytes()
    if changed:
        cache.put_detail('123', raw.replace('제1조 목적'.encode(), '제1조 수정'.encode()))
        with pytest.raises(snapshot.RebuildRequired):
            update.run(repo=repo, commit=True)
    else:
        assert snapshot._snapshot_changes(repo, current) == ([], {})
        result = update.run(repo=repo, commit=True)
        assert result['committed'] == result['errors'] == result['snapshot_committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert next(repo.rglob('본문.md')).read_bytes() == body


@pytest.mark.parametrize('form', ['legacy', 'unmarked'])
def test_legacy_message_publication_counts_as_original(tmp_path, monkeypatch, form):
    """A pre-1c6ae30 message has no identity line. The body identity completes it (#50)."""
    from admrules import api_client, cache, snapshot, update
    from admrules.import_admrules import import_from_cache
    from tests.test_admrules.test_snapshot import init_repo
    raw = rule_xml()
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('123', raw)
    assert import_from_cache(repo, serials=['123'], commit=True)['committed'] == 1
    message = ('고시: 시험 지침 (제정)\n\n'
               '행정규칙: https://www.law.go.kr/DRF/lawService.do?target=admrul&ID=123\n'
               '발령일자: 2024-05-04\n발령번호: 제1호\n소관부처명: 행정안전부\n행정규칙일련번호: 123\n')
    git(repo, 'commit', '-q', '--amend', '-m', message if form == 'legacy' else 'Maintenance import')
    current = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '123'},
               'required_body_ids': ['ABC'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(current))
    entries = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '123', '현행연혁구분': '현행'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: entries)
    class Counter:
        def snapshot(self):
            return 1, 0, 0
    monkeypatch.setattr(update, 'fetch_details', lambda *a, **kw: Counter())
    monkeypatch.setattr(api_client, 'get_admrule_detail', lambda serial, **kw: cache.get_validated_detail(serial))
    head = git(repo, 'rev-parse', 'HEAD')
    body = next(repo.rglob('본문.md')).read_bytes()
    if form == 'legacy':
        result = update.run(repo=repo, commit=True)
        assert result['committed'] == result['errors'] == result['snapshot_committed'] == 0
    else:
        with pytest.raises(snapshot.RebuildRequired):
            update.run(repo=repo, commit=True)
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert next(repo.rglob('본문.md')).read_bytes() == body


@pytest.mark.parametrize('tag', ['행정규칙일련번호', 'admrulSeq', 'ID'])
@pytest.mark.parametrize('prefix', ['', ' ', 'same'])
def test_validated_serial_matches_actual_publication(tmp_path, monkeypatch, tag, prefix):
    from admrules import api_client, cache
    from admrules.import_admrules import import_from_cache
    from core.publication import document_fields, publication_state
    from tests.test_admrules.test_snapshot import init_repo
    good = rule_xml()
    normal = f'<{tag}>123</{tag}>'
    replacement = normal if prefix == 'same' else f'<{tag}>{prefix}</{tag}>' + normal
    incoming = good.replace('<행정규칙일련번호>123</행정규칙일련번호>'.encode(), replacement.encode())
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('123', good)
    monkeypatch.setattr(api_client, '_request', lambda *a: type('Response', (), {'content': incoming})())
    assert api_client.get_admrule_detail('123', refresh=True) == incoming
    repo = tmp_path / 'repo'
    init_repo(repo)
    stats = import_from_cache(repo, serials=['123'], commit=True)
    assert stats['committed'] == 1 and stats['errors'] == 0
    path = next(repo.rglob('본문.md')).relative_to(repo)
    assert document_fields(git(repo, 'show', 'HEAD:' + str(path)))['행정규칙일련번호'] == '123'
    assert ('admrules', 'ABC', '123') in publication_state(repo).records


@pytest.mark.parametrize('tamper', ['none', 'flip_body', 'flip_repeal', 'omit', 'duplicate', 'identity'])
def test_actual_compiler_repeal_manifest_uses_event_kind(tmp_path, monkeypatch, tamper):
    from admrules import cache, update
    repeal = rule_xml('124', '20240601').replace(b'ABC', b'DEF').replace('제정'.encode(), '폐지'.encode())
    repo, store, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml(), '124': repeal})
    value = json.loads(manifest.read_text())
    revisions = value['date_index']['revisions']
    if tamper.startswith('flip'):
        target = next(row for row in revisions if row['repeal'] == (tamper == 'flip_repeal'))
        target['repeal'] = not target['repeal']
    elif tamper == 'omit':
        revisions.pop()
    elif tamper == 'duplicate':
        revisions.append(revisions[0])
    elif tamper == 'identity':
        next(row for row in revisions if row['repeal'])['identity'] = 'XYZ'
    manifest.write_text(json.dumps(value))
    head = git(repo, 'rev-parse', 'HEAD')
    if tamper != 'none':
        with pytest.raises(CompilerHandoffError):
            require_compiler_handoff(repo, 'admrules', manifest=manifest, attachments='off')
    else:
        require_compiler_handoff(repo, 'admrules', manifest=manifest, attachments='off')
        monkeypatch.setattr(cache, 'CACHE_DIR', store)
        current = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '123', '현행연혁구분': '현행'}]
        monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: current)
        class Counter:
            def snapshot(self):
                return 1, 0, 0
        monkeypatch.setattr(update, 'fetch_details', lambda *a, **kw: Counter())
        for _ in range(2):
            stats = update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments='off')
            assert stats['committed'] == stats['errors'] == stats['snapshot_committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head


def test_failed_observation_survives_fetch_only_and_same_resource_retry(tmp_path, monkeypatch):
    from admrules import api_client, cache, snapshot
    from admrules.converter import xml_to_markdown
    history = [{'행정규칙ID': 'DEF', '행정규칙일련번호': '125', '현행연혁구분': '연혁'}]
    repo, store, run = _review_run(tmp_path, monkeypatch, history)
    path = next(repo.rglob('본문.md'))
    first = path.read_bytes()
    raw = rule_xml('124', '20240601')
    path.write_text(xml_to_markdown(raw))
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'Maintenance import')
    path.write_bytes(first)
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'Restore selected revision')
    changed = raw.replace('제1조 목적'.encode(), '제1조 수정'.encode())
    cache.put_detail('124', changed)
    cache.put_detail('125', rule_xml('125', '20240602').replace(b'ABC', b'DEF').replace('제정'.encode(), '폐지'.encode()))
    previous = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '124'}, 'required_body_ids': ['ABC']}
    (store / snapshot.SNAPSHOT_NAME).write_text(json.dumps(previous))
    def refresh_detail(serial, *, refresh=False):
        assert refresh is True and serial in {'123', '124'}
        raw = cache.get_validated_detail(serial)
        status = 'Y' if serial == '123' else 'N'
        return raw.replace(b'</AdmRulService>', f'<현행여부>{status}</현행여부></AdmRulService>'.encode())
    monkeypatch.setattr(api_client, 'get_admrule_detail', refresh_detail)
    head = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(snapshot.RebuildRequired, match='original publication is absent'):
        run()
    current = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '123', '현행연혁구분': '현행'}]
    observed = snapshot.write_current_snapshot(current, history_entries=history, repo=repo)
    assert observed['rules'] == {'ABC': '123'}
    for _ in range(2):
        with pytest.raises(snapshot.RebuildRequired, match='original publication is absent'):
            run()
        assert git(repo, 'rev-parse', 'HEAD') == head
        assert path.read_bytes() == first


@pytest.mark.parametrize('reverse', [False, True])
def test_verified_collision_paths_ignore_current_list_order(tmp_path, monkeypatch, reverse):
    from admrules import cache, update
    from tests.test_core.test_compiler_integration import compiler_binary
    store = tmp_path / 'cache'
    store.mkdir()
    (store / '123.xml').write_bytes(rule_xml())
    (store / '124.xml').write_bytes(rule_xml('124', '20240601').replace(b'ABC', b'DEF'))
    (store / 'current_snapshot.json').write_text(json.dumps({'schema_version': 1, 'observed_on': '2025-01-01', 'rules': {'ABC': '123', 'DEF': '124'}}))
    bare, manifest, repo = (tmp_path / name for name in ('bare.git', 'manifest.json', 'clone'))
    subprocess.run([compiler_binary('admrule-kr-compiler'), store, '-o', bare, '--manifest', manifest], check=True, capture_output=True)
    subprocess.run(['git', 'clone', '-q', str(bare), str(repo)], check=True)
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    current = [{'행정규칙ID': identity, '행정규칙일련번호': serial, '현행연혁구분': '현행'} for identity, serial in [('ABC', '123'), ('DEF', '124')]]
    if reverse:
        current.reverse()
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: current)
    head = git(repo, 'rev-parse', 'HEAD')
    body = {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')}
    from core.publication import publication_state
    from admrules.converter import reset_path_registry
    from admrules.import_admrules import metadata_from_raw, publication_path
    originals = publication_state(repo).originals
    fixed = {key: next(iter(entries))[0].decode() for key, entries in originals.items()}
    # Release current ownership to test the revision evidence without an overlapping guard.
    reset_path_registry()
    assert publication_path(metadata_from_raw(cache.get_validated_detail('124')), fixed) == fixed[('DEF', '124')]
    for _ in range(2):
        stats = update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments='off')
        assert stats['committed'] == stats['snapshot_committed'] == 0
        assert git(repo, 'rev-parse', 'HEAD') == head
        assert {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')} == body


@pytest.mark.parametrize('marker', ['empty_id', 'explicit_nonrepeal'])
def test_explicit_handoff_checks_raw_repeal_sources(tmp_path, marker):
    raw = rule_xml('124', '20240601').replace(b'ABC', b'DEF').replace('제정'.encode(), '폐지'.encode())
    repo, _, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml(), '124': raw})
    value = json.loads(manifest.read_text())
    message = git(repo, 'log', '-1', '--format=%B').decode().strip()
    if marker == 'empty_id':
        message = message.replace('행정규칙ID: DEF', '행정규칙ID: ')
        next(row for row in value['date_index']['revisions'] if row['repeal'])['identity'] = '124'
    else:
        message += '\n제개정구분: 제정'
    git(repo, 'commit', '--amend', '--allow-empty', '-qm', message)
    value['head_commit_sha'] = value['date_index']['head_commit_sha'] = git(repo, 'rev-parse', 'HEAD').decode().strip()
    manifest.write_text(json.dumps(value))
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'admrules', manifest=manifest, attachments='off')


def test_explicit_candidate_rejects_new_empty_id_repeal(tmp_path, monkeypatch):
    from admrules import cache
    history = [{'행정규칙ID': '124', '행정규칙일련번호': '124', '현행연혁구분': '연혁'}]
    repo, store, run = _review_run(tmp_path, monkeypatch, history)
    raw = rule_xml('124', '20240601').replace('<행정규칙ID>ABC</행정규칙ID>'.encode(), b'').replace('제정'.encode(), '폐지'.encode())
    cache.put_detail('124', raw)
    head = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(CompilerHandoffError, match='raw publication identity'):
        run()
    assert git(repo, 'rev-parse', 'HEAD') == head


def test_renamed_revision_paths_remain_distinct_and_retry_is_empty(tmp_path, monkeypatch):
    from admrules import cache, update
    repo, store, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml()})
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    newer = rule_xml('125', '20240602').replace('시험 지침'.encode(), '새 지침'.encode())
    cache.put_detail('125', newer)
    from admrules import api_client
    def refresh_detail(serial, *, refresh=False):
        assert serial == '125' and refresh is True
        return cache.get_validated_detail(serial)
    monkeypatch.setattr(api_client, 'get_admrule_detail', refresh_detail)
    monkeypatch.setattr(api_client, '_request', lambda *a, **kw: pytest.fail('unexpected request'))
    current = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '125', '현행연혁구분': '현행'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: current)
    first = update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments='off')
    assert first['committed'] == 1
    head = git(repo, 'rev-parse', 'HEAD')
    paths = {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')}
    assert len(paths) == 1 and '새 지침' in next(iter(paths))
    second = update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments='off')
    assert second['committed'] == second['snapshot_committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')} == paths


@pytest.mark.parametrize('reverse', [False, True])
def test_historical_path_checks_do_not_reserve_released_current_paths(tmp_path, monkeypatch, reverse):
    from admrules import api_client, cache, update
    from core.publication import publication_state
    repo, store, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml()})
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    old_path = next(repo.rglob('본문.md'))
    original = dict(publication_state(repo).originals)
    cache.put_detail('125', rule_xml('125', '20240602').replace('시험 지침'.encode(), '새 지침'.encode()))
    current = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '125', '현행연혁구분': '현행'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: list(reversed(current)) if reverse else list(current))
    def refresh(serial, *, refresh=False):
        assert refresh is True and serial in {row['행정규칙일련번호'] for row in current}
        return cache.get_validated_detail(serial)
    monkeypatch.setattr(api_client, 'get_admrule_detail', refresh)
    monkeypatch.setattr(api_client, '_request', lambda *a, **kw: pytest.fail('unexpected request'))
    def run():
        return update.run(repo=repo, commit=True, workers=1, compiler_manifest=manifest, compiler_attachments='off')
    assert run()['committed'] == 1
    assert not old_path.exists()
    renamed_head = git(repo, 'rev-parse', 'HEAD')
    assert run()['committed'] == 0 and git(repo, 'rev-parse', 'HEAD') == renamed_head
    cache.put_detail('126', rule_xml('126', '20240603').replace(b'ABC', b'DEF'))
    current.append({'행정규칙ID': 'DEF', '행정규칙일련번호': '126', '현행연혁구분': '현행'})
    result = run()
    assert result['errors'] == 0 and result['committed'] == 1
    assert old_path.exists()
    final = git(repo, 'rev-parse', 'HEAD')
    bodies = {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')}
    assert run()['committed'] == 0 and git(repo, 'rev-parse', 'HEAD') == final
    assert {str(p.relative_to(repo)): p.read_bytes() for p in repo.rglob('본문.md')} == bodies
    state = publication_state(repo)
    assert all(state.originals[key] == blobs for key, blobs in original.items())
    assert ('admrules', 'DEF', '126') in state.records


@pytest.mark.parametrize('reverse', [False, True])
def test_reselected_original_path_precedes_new_identity_assignment(tmp_path, monkeypatch, reverse):
    from admrules import cache, update
    from admrules.import_admrules import import_from_cache
    from core.publication import publication_state
    from tests.test_admrules.test_snapshot import init_repo
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('123', rule_xml())
    assert import_from_cache(repo, serials=['123'], commit=True)['committed'] == 1
    cache.put_detail('125', rule_xml('125', '20240602').replace('시험 지침'.encode(), '새 지침'.encode()))
    assert import_from_cache(repo, serials=['125'], commit=True)['committed'] == 1
    before = publication_state(repo).originals.copy()
    cache.put_detail('126', rule_xml('126', '20240603').replace(b'ABC', b'DEF'))
    selected = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '123', 'DEF': '126'}, 'required_body_ids': ['ABC', 'DEF']}
    from admrules import snapshot
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selected))
    serials = ['123', '126']
    if reverse:
        serials.reverse()
    result = update._publish_incremental(repo, serials, selected)
    assert result['errors'] == 0 and result['committed'] == 1
    head = git(repo, 'rev-parse', 'HEAD')
    assert update._publish_incremental(repo, serials, selected)['committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head
    assert all(publication_state(repo).originals[key] == blobs for key, blobs in before.items())


@pytest.mark.parametrize('schedule', ['split', 'joint', 'joint-reversed'])
def test_current_owner_moves_before_original_selection_projection(tmp_path, monkeypatch, schedule):
    from admrules import api_client, cache, update
    from admrules.converter import xml_to_markdown
    from core.publication import publication_state
    repo, store, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml()})
    monkeypatch.setattr(cache, 'CACHE_DIR', store)
    old = next(repo.rglob('본문.md'))
    initial = old.read_bytes()
    current = []
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: list(current))
    def refresh(serial, *, refresh=False):
        assert refresh and serial in {row['행정규칙일련번호'] for row in current}
        return cache.get_validated_detail(serial)
    monkeypatch.setattr(api_client, 'get_admrule_detail', refresh)
    monkeypatch.setattr(api_client, '_request', lambda *a, **kw: pytest.fail('unexpected request'))
    def run(*pairs):
        current[:] = [{'행정규칙ID': identity, '행정규칙일련번호': serial, '현행연혁구분': '현행'} for identity, serial in pairs]
        result = update.run(repo=repo, workers=1, commit=True, compiler_manifest=manifest, compiler_attachments='off')
        assert result['errors'] == 0
        return result
    renamed = rule_xml('125').replace('시험 지침'.encode(), '새 지침'.encode())
    second = rule_xml('126', '20240603').replace(b'ABC', b'DEF')
    moved = rule_xml('127', '20240604').replace(b'ABC', b'DEF').replace('시험 지침'.encode(), '별도 지침'.encode())
    cache.put_detail('125', renamed)
    assert run(('ABC', '125'))['committed'] == 1
    cache.put_detail('126', second)
    assert run(('ABC', '125'), ('DEF', '126'))['committed'] == 1
    origins = dict(publication_state(repo).originals)
    cache.put_detail('127', moved)
    if schedule == 'split':
        assert run(('ABC', '125'), ('DEF', '127'))['committed'] == 1
    pairs = [('ABC', '123'), ('DEF', '127')]
    if schedule == 'joint-reversed':
        pairs.reverse()
    result = run(*pairs)
    assert old.read_bytes() == initial
    expected = {str(old.relative_to(repo)): initial,
                '행정안전부/_본부/고시/별도 지침/본문.md': xml_to_markdown(moved).encode()}
    assert {str(path.relative_to(repo)): path.read_bytes() for path in repo.rglob('본문.md')} == expected
    assert all(publication_state(repo).originals[key] == values for key, values in origins.items())
    assert result['committed'] == int(schedule != 'split')
    head = git(repo, 'rev-parse', 'HEAD')
    retry = run(*pairs)
    assert retry['committed'] == retry['snapshot_committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head


def test_new_revision_uses_current_occupancy_before_later_move(tmp_path, monkeypatch):
    from admrules import cache, update
    from admrules.import_admrules import import_from_cache
    from core.publication import document_fields, publication_state
    from tests.test_admrules.test_snapshot import init_repo
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    occupant = rule_xml('126', '20240601').replace(b'ABC', b'DEF')
    cache.put_detail('126', occupant)
    assert import_from_cache(repo, serials=['126'], commit=True)['committed'] == 1
    cache.put_detail('127', rule_xml('127', '20240602'))
    cache.put_detail('128', rule_xml('128', '20240603').replace(b'ABC', b'DEF').replace('시험 지침'.encode(), '별도 지침'.encode()))
    selection = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '127', 'DEF': '128'}, 'required_body_ids': ['ABC', 'DEF']}
    from admrules import snapshot
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
    result = update._publish_incremental(repo, ['127', '128'], selection)
    assert result['errors'] == 0 and result['committed'] == 2
    state = publication_state(repo)
    abc_path = next(iter(state.originals[('ABC', '127')]))[0].decode()
    assert abc_path != '행정안전부/_본부/고시/시험 지침/본문.md'
    assert document_fields((repo / abc_path).read_bytes())['행정규칙ID'] == 'ABC'
    head = git(repo, 'rev-parse', 'HEAD')
    retry = update._publish_incremental(repo, ['127', '128'], selection)
    assert retry['committed'] == retry['snapshot_committed'] == 0
    assert git(repo, 'rev-parse', 'HEAD') == head


@pytest.mark.parametrize('published_target', [False, True])
def test_path_transition_matrix_has_joint_split_tree_equivalence(tmp_path, monkeypatch, published_target):
    from admrules import cache, snapshot, update
    from admrules.import_admrules import import_from_cache
    from core.publication import publication_state
    trees = []
    for schedule in ['split', 'joint', 'reversed']:
        with monkeypatch.context() as patch:
            root = tmp_path / schedule
            repo, store, _ = compile_baseline(root, 'admrules', {'123': rule_xml()})
            patch.setattr(cache, 'CACHE_DIR', store)
            if published_target:
                cache.put_detail('124', rule_xml('124', '20240505').replace(b'ABC', b'DEF').replace('시험 지침'.encode(), '별도 지침'.encode()))
                assert import_from_cache(repo, serials=['124'], commit=True)['committed'] == 1
            for serial, raw in [('125', rule_xml('125', '20240601').replace('시험 지침'.encode(), '새 지침'.encode())),
                                ('126', rule_xml('126', '20240602').replace(b'ABC', b'DEF'))]:
                cache.put_detail(serial, raw)
                assert import_from_cache(repo, serials=[serial], commit=True)['committed'] == 1
            origins = publication_state(repo).originals.copy()
            cache.put_detail('127', rule_xml('127', '20240603').replace(b'ABC', b'DEF').replace('시험 지침'.encode(), '별도 지침'.encode()))
            cache.put_detail('128', rule_xml('128', '20240604'))
            def select(pairs):
                value = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': dict(pairs), 'required_body_ids': ['ABC', 'DEF']}
                (store / snapshot.SNAPSHOT_NAME).write_text(json.dumps(value))
                result = update._publish_incremental(repo, [serial for _, serial in pairs], value)
                assert result['errors'] == 0
                return result
            target = '124' if published_target else '127'
            if schedule == 'split':
                select([('ABC', '125'), ('DEF', target)])
            final = [('ABC', '123' if published_target else '128'), ('DEF', target)]
            if schedule == 'reversed':
                final.reverse()
            select(final)
            head = git(repo, 'rev-parse', 'HEAD')
            assert select(final)['committed'] == 0
            assert git(repo, 'rev-parse', 'HEAD') == head
            assert all(publication_state(repo).originals[key] == blobs for key, blobs in origins.items())
            trees.append(git(repo, 'rev-parse', 'HEAD^{tree}'))
    assert len(set(trees)) == 1


def test_plain_rebuild_retains_cache_order_path_blob_assignment(tmp_path, monkeypatch):
    from admrules import cache
    from admrules.import_admrules import import_from_cache
    from core.publication import document_fields
    from tests.test_admrules.test_snapshot import init_repo
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('10', rule_xml('10'))
    cache.put_detail('2', rule_xml('2').replace(b'ABC', b'DEF'))
    assert import_from_cache(repo, commit=True)['committed'] == 2
    path = repo / '행정안전부/_본부/고시/시험 지침/본문.md'
    assert document_fields(path.read_bytes())['행정규칙일련번호'] == '10'
    assert git(repo, 'log', '--reverse', '--format=%B').decode().find('행정규칙일련번호: 2') < git(repo, 'log', '--reverse', '--format=%B').decode().find('행정규칙일련번호: 10')


def test_equal_numeric_serial_restores_planned_path_order(tmp_path, monkeypatch):
    from admrules import api_client, cache, update
    from core.publication import publication_state
    trees = []
    for schedule in ('split', 'joint', 'reversed'):
        repo, store, manifest = compile_baseline(tmp_path / schedule, 'admrules', {'123': rule_xml()})
        monkeypatch.setattr(cache, 'CACHE_DIR', store)
        originals = publication_state(repo).originals.copy()
        rows = []
        monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: list(rows))
        monkeypatch.setattr(api_client, '_request', lambda *a, **kw: pytest.fail('unexpected request'))
        def refresh(serial, *, refresh=False):
            assert refresh and serial in {row['행정규칙일련번호'] for row in rows}
            return cache.get_validated_detail(serial)
        monkeypatch.setattr(api_client, 'get_admrule_detail', refresh)
        def publish(pairs):
            rows[:] = [{'행정규칙ID': identity, '행정규칙일련번호': serial, '현행연혁구분': '현행'} for identity, serial in pairs]
            result = update.run(repo=repo, workers=1, commit=True, compiler_manifest=manifest, compiler_attachments='off')
            assert result['errors'] == 0
            return result
        cache.put_detail('0127', rule_xml('0127', '20240603').replace('시험 지침'.encode(), '별도 지침'.encode()))
        pairs = [('ABC', '0127'), ('DEF', '127')]
        if schedule == 'split':
            assert publish(pairs[:1])['committed'] == 1
        cache.put_detail('127', rule_xml('127', '20240603').replace(b'ABC', b'DEF'))
        if schedule == 'reversed':
            pairs.reverse()
        assert publish(pairs)['committed'] == (1 if schedule == 'split' else 2)
        state = publication_state(repo)
        assert all(state.originals[key] == blobs for key, blobs in originals.items())
        assert next(iter(state.originals[('DEF', '127')]))[0].decode() == '행정안전부/_본부/고시/시험 지침/본문.md'
        head = git(repo, 'rev-parse', 'HEAD')
        retry = publish(pairs)
        assert retry['committed'] == retry['snapshot_committed'] == 0
        assert git(repo, 'rev-parse', 'HEAD') == head
        trees.append(git(repo, 'rev-parse', 'HEAD^{tree}'))
    assert len(set(trees)) == 1


def test_planning_registry_is_separate_and_includes_published_repeals(tmp_path, monkeypatch):
    from admrules import cache, converter, import_admrules
    from tests.test_admrules.test_snapshot import init_repo
    metadata = {'행정규칙ID': 'ABC', '행정규칙일련번호': '1', '행정규칙명': '시험 지침', '행정규칙종류': '고시'}
    converter.reset_path_registry()
    actual = converter.get_admrule_path(metadata)
    before = converter._assigned_paths.copy()
    plan = {}
    other = dict(metadata, 행정규칙ID='DEF', 행정규칙일련번호='2')
    assert converter.get_admrule_path(other, registry=plan) == actual
    assert converter._assigned_paths == before
    assert converter.get_admrule_path(other) != actual
    assert plan == {actual: 'DEF'}
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('123', rule_xml())
    assert import_admrules.import_from_cache(repo, serials=['123'], commit=True)['committed'] == 1
    raw = rule_xml('124')
    token = '<제개정구분명>제정</제개정구분명>'.encode()
    assert raw.count(token) == 1
    repeal = raw.replace(token, '<제개정구분명>폐지</제개정구분명>'.encode())
    metadata = import_admrules.metadata_from_raw(repeal)
    assert metadata['행정규칙일련번호'] == '124'
    assert converter.is_repeal_revision(metadata)
    cache.put_detail('124', repeal)
    calls = []
    original = converter.get_admrule_path
    def record(metadata, *, registry=None):
        before = converter._assigned_paths.copy()
        result = original(metadata, registry=registry)
        if registry is not None:
            calls.append((metadata['행정규칙일련번호'], id(registry)))
            assert converter._assigned_paths == before
        return result
    monkeypatch.setattr(import_admrules, 'get_admrule_path', record)
    from core.publication import publication_state
    origins = publication_state(repo).originals.copy()
    original_bytes = {oid: git(repo, 'cat-file', 'blob', oid.decode())
                      for entries in origins.values() for _, oid in entries}
    result = import_admrules.import_from_cache(repo, serials=['123', '124'], commit=True,
                                               original_publications=origins)
    assert result['errors'] == 0 and result['skipped'] == 1 and result['committed'] == 1
    assert result['deleted'] == 1 and not list(repo.rglob('본문.md'))
    assert [serial for serial, _ in calls] == ['123', '124']
    assert len({registry for _, registry in calls}) == 1
    assert all(publication_state(repo).originals[key] == blobs for key, blobs in origins.items())
    assert all(git(repo, 'cat-file', 'blob', oid.decode()) == body for oid, body in original_bytes.items())
    head = git(repo, 'rev-parse', 'HEAD')
    state = publication_state(repo)
    from core.publication import revision_evidence
    retry = import_admrules.import_from_cache(repo, serials=['123', '124'], commit=True,
                                              original_publications=state.originals,
                                              publication_evidence=revision_evidence(state))
    assert retry['errors'] == retry['committed'] == retry['deleted'] == 0
    assert retry['skipped'] == 2 and git(repo, 'rev-parse', 'HEAD') == head
