"""Independent contract probes for the fixed issue 17 implementation."""
import hashlib
import json
from pathlib import Path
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
        update.update(compiler_manifest=manifest, compiler_attachments='on', attachment_preparation=attachments.PreparationOptions())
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
