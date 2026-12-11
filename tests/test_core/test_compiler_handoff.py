"""Check compiler baseline guards before callers receive data."""
import json
import subprocess

import pytest

from core.compiler_handoff import CompilerHandoffError, require_compiler_handoff


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


@pytest.fixture
def baseline(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    path = repo / 'kr' / 'fixture' / '법률.md'
    path.parent.mkdir(parents=True)
    path.write_text("---\n법령ID: '1'\n법령MST: '10'\n---\n본문\n")
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'fixture')
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    manifest = {'schema_version': 1, 'head_commit_sha': head, 'output_kind': 'bare',
                'commit_date_basis': 'promulgation', 'source_date_field': '공포일자',
                'date_index': {'schema_version': 1, 'head_commit_sha': head, 'dataset': 'laws',
                               'basis': 'promulgation', 'revisions': [{'identity': '1', 'revision': '10'}]}}
    target = tmp_path / 'manifest.json'
    target.write_text(json.dumps(manifest))
    return repo, target, manifest


def test_same_manifest_allows_successor(baseline):
    repo, manifest, _ = baseline
    require_compiler_handoff(repo, 'laws', manifest=manifest, attachments='off')
    git(repo, 'commit', '--allow-empty', '-qm', 'successor')
    require_compiler_handoff(repo, 'laws', manifest=manifest, attachments='off')


@pytest.mark.parametrize('field,value', [('schema_version', True), ('schema_version', 9),
                                         ('output_kind', 'tree'), ('commit_date_basis', 'enforcement'),
                                         ('source_date_field', '시행일자'), ('head_commit_sha', '')])
def test_manifest_rejects_invalid_outer_contract(baseline, field, value):
    repo, path, manifest = baseline
    manifest[field] = value
    path.write_text(json.dumps(manifest))
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')


@pytest.mark.parametrize('field,value', [('schema_version', False), ('schema_version', 2),
                                         ('dataset', 'admrules'), ('basis', 'enforcement'),
                                         ('head_commit_sha', '0' * 40)])
def test_manifest_rejects_invalid_inner_contract(baseline, field, value):
    repo, path, manifest = baseline
    manifest['date_index'][field] = value
    path.write_text(json.dumps(manifest))
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')


@pytest.mark.parametrize('kind', ['duplicate', 'omitted', 'successor_identity'])
def test_manifest_and_successor_are_complete(baseline, kind):
    repo, path, manifest = baseline
    if kind == 'duplicate':
        manifest['date_index']['revisions'] *= 2
    elif kind == 'omitted':
        manifest['date_index']['revisions'] = []
    else:
        target = repo / 'kr' / 'fixture' / '법률.md'
        target.write_text("---\n법령MST: '11'\n---\n교정본문\n")
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'invalid successor')
    path.write_text(json.dumps(manifest))
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')


def test_duplicate_key_and_missing_manifest(baseline):
    repo, path, _ = baseline
    path.write_text('{"schema_version":1,"schema_version":1}')
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', attachments='off')


@pytest.mark.parametrize('mode', ['legacy', 'explicit'])
def test_enforcement_successor_fails_before_receive(baseline, monkeypatch, mode):
    from laws import update
    repo, manifest, _ = baseline
    marker = repo / '.legalize' / 'date-index' / 'laws.json'
    marker.parent.mkdir(parents=True)
    marker.write_text('{}')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'unsupported successor')
    monkeypatch.setattr(update, 'KR_DIR', repo / 'kr')
    monkeypatch.setattr(update, 'search_laws', lambda **kwargs: pytest.fail('receive'))
    with pytest.raises(CompilerHandoffError):
        update.update(**({'compiler_manifest': manifest, 'compiler_attachments': 'off'} if mode == 'explicit' else {}))


@pytest.mark.parametrize('kind', ['replace', 'graft', 'partial', 'shallow'])
def test_alternate_history_fails(baseline, kind):
    repo, manifest, _ = baseline
    if kind == 'replace':
        head = git(repo, 'rev-parse', 'HEAD').decode().strip()
        git(repo, 'update-ref', 'refs/replace/' + head, head)
    elif kind == 'graft':
        (repo / '.git' / 'info' / 'grafts').touch()
    elif kind == 'partial':
        git(repo, 'config', 'remote.origin.promisor', 'true')
    else:
        (repo / '.git' / 'shallow').write_bytes(git(repo, 'rev-parse', 'HEAD'))
    from core.publication import PublicationReadError
    expected = PublicationReadError if kind == 'replace' else CompilerHandoffError
    before = {str(path.relative_to(repo)): path.read_bytes() for path in repo.rglob('*') if path.is_file()}
    with pytest.raises(expected):
        require_compiler_handoff(repo, 'laws', manifest=manifest, attachments='off')
    after = {str(path.relative_to(repo)): path.read_bytes() for path in repo.rglob('*') if path.is_file()}
    assert after == before


def test_empty_historical_identity_fails(baseline):
    repo, path, manifest = baseline
    old = repo / 'kr' / 'fixture' / '법률.md'
    old.write_text("---\n법령MST: '11'\n---\n본문\n")
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'empty identity')
    old.unlink()
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'remove historical body')
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    manifest['head_commit_sha'] = manifest['date_index']['head_commit_sha'] = head
    path.write_text(json.dumps(manifest))
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')


@pytest.mark.parametrize('kwargs', [{'commit': False}, {'commit': True, 'limit': 1},
                                    {'commit': True, 'knd': ['1']}, {'commit': True, 'org': '1'}])
def test_admin_unsupported_call_precedes_receive(tmp_path, monkeypatch, kwargs):
    from admrules import update
    from tests.test_core.test_compiler_integration import compile_baseline, rule_xml
    repo, _, manifest = compile_baseline(tmp_path, 'admrules', {'123': rule_xml()})
    require_compiler_handoff(repo, 'admrules', manifest=manifest, attachments='off')
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: pytest.fail('receive'))
    before = {str(path.relative_to(tmp_path)): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    with pytest.raises(CompilerHandoffError):
        update.run(repo=repo, compiler_manifest=manifest, compiler_attachments='off', **kwargs)
    after = {str(path.relative_to(tmp_path)): path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert after == before
