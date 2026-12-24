"""Check compiler baseline guards before callers receive data."""
import json
import subprocess
import weakref

import pytest

from core import compiler_handoff, publication
from core.compiler_handoff import CompilerHandoffError, require_compiler_handoff


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def make_baseline(tmp_path, corpus):
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    law = corpus == 'laws'
    path = repo / 'kr' / 'fixture' / '법률.md' if law else repo / 'fixture' / '본문.md'
    path.parent.mkdir(parents=True)
    identity, serial = ('법령ID', '법령MST') if law else ('행정규칙ID', '행정규칙일련번호')
    path.write_text(f"---\n{identity}: '1'\n{serial}: '10'\n---\n본문\n")
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'fixture')
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    manifest = {'schema_version': 1, 'head_commit_sha': head, 'output_kind': 'bare',
                'commit_date_basis': 'promulgation', 'source_date_field': '공포일자',
                'date_index': {'schema_version': 1, 'head_commit_sha': head, 'dataset': corpus,
                               'basis': 'promulgation', 'revisions': [{'identity': '1', 'revision': '10'}]}}
    if not law:
        manifest.update(source_date_field='발령일자', current_snapshot_policy='required_for_full_build',
                        current_snapshot_applied=False)
        manifest['date_index']['revisions'][0]['repeal'] = False
    target = tmp_path / 'manifest.json'
    target.write_text(json.dumps(manifest))
    return repo, target, manifest, path


@pytest.fixture
def baseline(tmp_path):
    return make_baseline(tmp_path, 'laws')[:3]


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_handoff_keeps_one_history_per_checkout(tmp_path, monkeypatch, corpus):
    repo, path, manifest, document = make_baseline(tmp_path, corpus)
    index = manifest['date_index']
    other = repo.parent / 'other'
    git(repo, 'clone', '-q', '.', str(other))
    unrelated = publication.publication_state(other)
    read = publication._publications
    reads = []
    refs = []

    def observe(key, tip):
        assert all(ref() is None for ref in refs), 'Previous history is still live'
        state = read(key, tip)
        reads.append(tip)
        refs.append(weakref.ref(state))
        return state

    monkeypatch.setattr(publication, '_publications', observe)
    monkeypatch.setattr(compiler_handoff, '_publications', observe)

    def check():
        require_compiler_handoff(repo, corpus, manifest=path, attachments='off')

    build = manifest['head_commit_sha']
    check()
    check()
    assert reads == [build]
    document.write_text(document.read_text().replace("'10'", "'11'"))
    git(repo, 'commit', '-qam', 'successor')
    tip = git(repo, 'rev-parse', 'HEAD').decode().strip()
    for _ in range(2):
        reads.clear()
        check()
        assert reads == [build, tip]
        assert (corpus, '1', '11') in publication.publication_state(repo).records
        assert publication.publication_state(other) is unrelated

    index['revisions'].append(dict(index['revisions'][0], revision='11'))
    path.write_text(json.dumps(manifest))
    with pytest.raises(CompilerHandoffError, match='no verified publication identity'):
        check()


def test_same_manifest_allows_successor(baseline):
    repo, manifest, _ = baseline
    assert require_compiler_handoff(repo, 'laws', manifest=manifest, attachments='off') is True
    git(repo, 'commit', '--allow-empty', '-qm', 'successor')
    assert require_compiler_handoff(repo, 'laws', manifest=manifest, attachments='off') is False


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


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_handoff_rejects_missing_successor_identity(tmp_path, corpus):
    repo, path, _, document = make_baseline(tmp_path, corpus)
    serial = '법령MST' if corpus == 'laws' else '행정규칙일련번호'
    document.write_text(f"---\n{serial}: '11'\n---\n교정본문\n")
    git(repo, 'commit', '-qam', 'invalid successor')
    with pytest.raises(CompilerHandoffError, match='historical body has no publication identity'):
        require_compiler_handoff(repo, corpus, manifest=path, attachments='off')


@pytest.mark.parametrize('kind', ['duplicate', 'omitted'])
def test_manifest_is_complete(baseline, kind):
    repo, path, manifest = baseline
    if kind == 'duplicate':
        manifest['date_index']['revisions'] *= 2
    else:
        manifest['date_index']['revisions'] = []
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


def wrap_git(tmp_path, monkeypatch, command, action):
    """Put a ``git`` first on PATH that runs ``action`` for ``command``; other commands run Git."""
    import os
    import shutil
    real = shutil.which('git')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'git'
    fake.write_text(f'#!/bin/sh\ncase " $* " in *" {command} "*) {action};; esac\nexec "{real}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')


@pytest.mark.parametrize('action, status', [('kill -KILL $$', r'\(signal SIGKILL\)'),
                                            ('kill -TERM $$', r'\(signal SIGTERM\)'),
                                            ('echo "fatal: x" >&2; exit 128', r'\(exit code 128\)')])
def test_baseline_git_failure_names_the_command_and_its_exit_status(tmp_path, monkeypatch, baseline, action, status):
    # #80: the message shows the exit status, but no other argument and no standard error.
    repo, path, _ = baseline
    wrap_git(tmp_path, monkeypatch, 'fsck', action)
    with pytest.raises(CompilerHandoffError,
                       match=rf'^Cannot read compiler baseline Git evidence: git fsck {status}$'):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')


def test_baseline_that_is_not_an_ancestor_shows_exit_code_one(tmp_path, baseline):
    repo, path, manifest = baseline
    git(repo, 'commit', '-q', '--allow-empty', '-m', 'later')
    git(repo, 'checkout', '-q', '--orphan', 'other')
    git(repo, 'commit', '-q', '--allow-empty', '-m', 'unrelated')
    with pytest.raises(CompilerHandoffError,
                       match=r'^Cannot read compiler baseline Git evidence: git merge-base \(exit code 1\)$'):
        require_compiler_handoff(repo, 'laws', manifest=path, attachments='off')
