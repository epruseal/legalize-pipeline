"""Compare incremental effective-date updates with real full compiler builds."""
import contextlib
import errno
import gc
import hashlib
import inspect
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import warnings
from types import SimpleNamespace

import pytest

from core import config, enforcement_update
from core.enforcement_update import EnforcementUpdateError, Options, update


def compiler(corpus):
    directory = os.environ.get('LEGALIZE_COMPILER_BIN_DIR')
    assert directory, 'Set LEGALIZE_COMPILER_BIN_DIR for the real compiler gate'
    name = enforcement_update.BINARIES[corpus]
    expected = os.environ.get('LEGALIZE_LAWS_COMPILER_SHA256' if corpus == 'laws' else 'LEGALIZE_ADMIN_COMPILER_SHA256')
    assert expected, 'Supply the compiler SHA256 for this gate'
    binary = Path(directory) / name
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == expected
    return binary, expected


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args]).decode()


def law(lid, name, mst, pdate, edate, body, kind='법률', amendment='일부개정'):
    return (f'<법령><기본정보><법령ID>{lid}</법령ID><공포일자>{pdate}</공포일자><공포번호>{mst}</공포번호>'
            f'<법종구분>{kind}</법종구분><법령명_한글>{name}</법령명_한글><시행일자>{edate}</시행일자>'
            f'<제개정구분명>{amendment}</제개정구분명></기본정보>'
            f'<조문><조문단위><조문번호>1</조문번호><조문내용>{body}</조문내용></조문단위></조문></법령>').encode()


def rule(rid, serial, name, idate, edate, body, amendment='일부개정', ministry='행정안전부'):
    return (f'<AdmRulService><행정규칙ID>{rid}</행정규칙ID><행정규칙일련번호>{serial}</행정규칙일련번호>'
            f'<행정규칙명>{name}</행정규칙명><행정규칙종류>고시</행정규칙종류><소관부처명>{ministry}</소관부처명>'
            f'<발령번호>제{serial}호</발령번호><발령일자>{idate}</발령일자><시행일자>{edate}</시행일자>'
            f'<제개정구분명>{amendment}</제개정구분명><현행연혁구분>연혁</현행연혁구분>'
            f'<조문내용>{body}</조문내용></AdmRulService>').encode()


LAWS = {
    '501': law('000001', '가법', '501', '20200101', '20200201', '가 본문1'),
    '502': law('000001', '가법', '502', '20210101', '20270101', '가 본문2'),
    '601': law('000002', '나법', '601', '20200115', '20200301', '나 본문1'),
    '701': law('000003', '다법', '701', '20261205', '20261206', '다 본문1'),
}
RULES = {
    '1001': rule('R1', '1001', '가 지침', '20200101', '20200201', '가 지침 본문1'),
    '1003': rule('R1', '1003', '가 지침', '20210101', '20270101', '가 지침 본문3'),
    '2001': rule('R2', '2001', '나 지침', '20200115', '20200301', '나 지침 본문1'),
}


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, 'create_connection', lambda *a, **kw: pytest.fail('network'))
    return tmp_path


def cache_dir(root, corpus, sources, history=None):
    cache = root / 'cache'
    detail = cache / 'detail' if corpus == 'laws' else cache
    detail.mkdir(parents=True, exist_ok=True)
    for name, raw in sources.items():
        path = detail / (name + '.xml')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    if history is not None:
        (cache / 'history').mkdir(exist_ok=True)
        (cache / 'history' / 'h.json').write_text(json.dumps(history, ensure_ascii=False))
    return cache


def full_build(root, corpus, sources, history=None, ledger=None):
    root.mkdir(parents=True)
    cache = cache_dir(root, corpus, sources, history)
    binary, _ = compiler(corpus)
    output, manifest = root / 'out.git', root / 'manifest.json'
    result = subprocess.run([str(binary), str(cache), '-o', str(output), '--manifest', str(manifest),
                             '--commit-date-basis', 'enforcement', *(['--llm-ledger', str(ledger)] if ledger else [])],
                            capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    return output, manifest, cache


def options(root, corpus, repo, cache, manifest=None):
    binary, digest = compiler(corpus)
    return Options(corpus=corpus, repo=repo, cache=cache, compiler=binary, compiler_sha256=digest,
                   work_dir=root / 'work', compiler_manifest=manifest,
                   originals=root / 'originals' if corpus == 'admrules' else None)


def baseline(root, corpus, sources, history=None):
    output, manifest, cache = full_build(root / 'base', corpus, sources, history)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    return repo, manifest, cache


def history_log(repo):
    return git(repo, 'log', '--format=%H %T %s', 'refs/heads/main')


def assert_same_as_full(root, corpus, repo, sources, name, history=None):
    expected, _, _ = full_build(root / name, corpus, sources, history)
    assert git(repo, 'rev-parse', 'refs/heads/main') == git(expected, 'rev-parse', 'refs/heads/main')
    assert history_log(repo) == history_log(expected)


def repository_state(repo):
    files = sorted(str(path.relative_to(repo)) + f':{path.stat().st_size}'
                   for path in Path(repo).rglob('*') if path.is_file())
    return git(repo, 'for-each-ref', '--format=%(refname) %(objectname)'), files


def add(cache, corpus, sources):
    return cache_dir(cache.parent, corpus, sources)


def run_day(root, corpus, repo, cache, sources, manifest=None):
    add(cache, corpus, sources)
    if manifest is not None and corpus == 'admrules':
        # The administrative rule adoption fills the original store and leaves new sources to the next run.
        head = git(repo, 'rev-parse', 'refs/heads/main')
        stats = update(options(root, corpus, repo, cache, manifest))
        assert stats['new_sources'] == 0 and stats['deferred_sources'] == len(sources)
        assert git(repo, 'rev-parse', 'refs/heads/main') == head
        manifest = None
    return update(options(root, corpus, repo, cache, manifest))


LAW_CASES = {
    'insert_before_future_commit': {'602': law('000002', '나법', '602', '20261201', '20261215', '나 본문2')},
    'append_after_last_event': {'503': law('000001', '가법', '503', '20261210', '20280101', '가 본문3')},
    'same_day_lower_serial_late': {'401': law('000004', '라법', '401', '20210101', '20270101', '라 본문1')},
    'promulgation_rank_moves_earlier_event': {'801': law('000005', '마법', '801', '20261201', '20270301', '마 본문1')},
    'child_in_existing_directory': {'901': law('000006', '가법 시행령', '901', '20261201', '20261220', '가 시행령1', kind='대통령령')},
    'qualified_path_for_later_collision': {'951': law('000007', '가법', '951', '20261201', '20261220', '다른 가법')},
}


# The baseline revision 701 is promulgated on 2026-12-05 and takes effect on 2026-12-06. A new revision
# promulgated earlier moves its promulgation rank, so the replay starts before the new event date.
LAW_STARTS = {
    'insert_before_future_commit': '2026-12-06',
    'append_after_last_event': '2028-01-01',
    'same_day_lower_serial_late': '2026-12-06',
    'promulgation_rank_moves_earlier_event': '2026-12-06',
    'child_in_existing_directory': '2026-12-06',
    'qualified_path_for_later_collision': '2026-12-06',
}


@pytest.mark.parametrize('case', sorted(LAW_CASES))
def test_laws_incremental_equals_full_build(root, case):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    old = git(repo, 'rev-parse', 'refs/heads/main').strip()
    stats = run_day(root, 'laws', repo, cache, LAW_CASES[case], manifest)
    assert stats['new_sources'] == 1
    assert stats['start'] == LAW_STARTS[case]
    rewritten = subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', old, 'refs/heads/main']).returncode
    assert rewritten == (case != 'append_after_last_event')
    assert_same_as_full(root, 'laws', repo, {**LAWS, **LAW_CASES[case]}, 'full')
    if case == 'qualified_path_for_later_collision':
        assert git(repo, 'cat-file', '-t', 'refs/heads/main:kr/가법/법률(법률).md').strip() == 'blob'

    assert git(repo, 'rev-parse', enforcement_update.PREVIOUS_PREFIX + old).strip() == old


def test_laws_two_days_and_noop_equal_full_build(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    first = dict(LAW_CASES['insert_before_future_commit'])
    second = {**LAW_CASES['same_day_lower_serial_late'], **LAW_CASES['promulgation_rank_moves_earlier_event']}
    old = git(repo, 'rev-parse', 'refs/heads/main').strip()
    stats = run_day(root, 'laws', repo, cache, first, manifest)
    assert git(repo, 'rev-parse', enforcement_update.PREVIOUS_PREFIX + old).strip() == old
    assert_same_as_full(root, 'laws', repo, {**LAWS, **first}, 'full1')
    stats = run_day(root, 'laws', repo, cache, second)
    assert stats['new_sources'] == 2
    assert_same_as_full(root, 'laws', repo, {**LAWS, **first, **second}, 'full2')
    head = git(repo, 'rev-parse', 'refs/heads/main')
    state = git(repo, 'rev-parse', enforcement_update.STATE_REF)
    stats = run_day(root, 'laws', repo, cache, {})
    assert stats['new_sources'] == 0
    assert git(repo, 'rev-parse', 'refs/heads/main') == head
    assert git(repo, 'rev-parse', enforcement_update.STATE_REF) == state


def test_dry_run_reports_full_build_head_without_changes(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    before = repository_state(repo)
    dry = options(root, 'laws', repo, cache, manifest)
    dry.dry_run = True
    stats = update(dry)
    assert stats['dry_run'] and repository_state(repo) == before
    expected, _, _ = full_build(root / 'full', 'laws', {**LAWS, **LAW_CASES['insert_before_future_commit']})
    assert stats['new_head'] == git(expected, 'rev-parse', 'refs/heads/main').strip()


def test_publication_date_update_still_refuses_enforcement_repository(root):
    from core.compiler_handoff import CompilerHandoffError, require_compiler_handoff
    output, manifest, _ = full_build(root / 'base', 'laws', LAWS)
    clone = root / 'clone'
    subprocess.run(['git', 'clone', '-q', str(output), str(clone)], check=True)
    with pytest.raises(CompilerHandoffError, match='core.enforcement_update'):
        require_compiler_handoff(clone, 'laws', manifest=manifest, attachments='off')


def test_laws_unparsable_new_source_is_ignored_once(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    head = git(repo, 'rev-parse', 'refs/heads/main')
    stats = run_day(root, 'laws', repo, cache, {'999': b'<html>error</html>'}, manifest)
    assert (stats['new_sources'], stats['ignored_sources'], stats['head']) == (0, 1, head.strip())
    assert git(repo, 'rev-parse', 'refs/heads/main') == head
    stats = run_day(root, 'laws', repo, cache, {})
    assert stats['ignored_sources'] == 0


def refused(root, corpus, repo, cache, message, manifest=None):
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match=message):
        update(options(root, corpus, repo, cache, manifest))
    assert repository_state(repo) == before
    work = root / 'work'
    assert not (work.exists() and list(work.glob('run-*')))
    return before


def adopted(root, corpus, sources):
    repo, manifest, cache = baseline(root, corpus, sources)
    update(options(root, corpus, repo, cache, manifest))
    assert git(repo, 'rev-parse', enforcement_update.STATE_REF)
    return repo, cache


def test_laws_refuses_inputs_that_change_existing_revisions(root):
    repo, cache = adopted(root, 'laws', LAWS)
    add(cache, 'laws', {'503': law('000001', '가법개정명', '503', '20261201', '20261215', '가 새 이름')})
    refused(root, 'laws', repo, cache, 'changes the existing revision')
    (cache / 'detail' / '503.xml').unlink()
    add(cache, 'laws', {'301': law('000008', '나법', '301', '20190101', '20190201', '먼저 공포된 다른 나법')})
    refused(root, 'laws', repo, cache, 'changes the existing revision')
    (cache / 'detail' / '301.xml').unlink()
    (cache / 'detail' / '601.xml').write_bytes(law('000002', '나법', '601', '20200115', '20200301', '변경 본문'))
    refused(root, 'laws', repo, cache, 'A published source changed')
    (cache / 'detail' / '601.xml').unlink()
    refused(root, 'laws', repo, cache, 'missing from the cache')
    add(cache, 'laws', {'601': LAWS['601']})
    (cache / 'history').mkdir()
    (cache / 'history' / 'h.json').write_text(json.dumps([{'법령일련번호': '601', '제개정구분명': '폐지'}], ensure_ascii=False))
    refused(root, 'laws', repo, cache, 'Law history changed')


def test_refuses_mismatched_state_compiler_and_attachments(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    refused(root, 'laws', repo, cache, 'requires --compiler-manifest')
    attached = options(root, 'laws', repo, cache, manifest)
    attached.compiler_attachments = 'on'
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='requires --attachments-dir'):
        update(attached)
    wrong = options(root, 'laws', repo, cache, manifest)
    wrong.compiler_sha256 = '0' * 64
    with pytest.raises(EnforcementUpdateError, match='declared SHA-256'):
        update(wrong)
    other = json.loads(manifest.read_text())
    other['commit_date_basis'] = 'promulgation'
    (root / 'promulgation.json').write_text(json.dumps(other))
    refused(root, 'laws', repo, cache, 'mode, dataset or build HEAD', manifest=root / 'promulgation.json')
    assert repository_state(repo) == before
    update(options(root, 'laws', repo, cache, manifest))
    git(repo, 'update-ref', 'refs/heads/main', git(repo, 'rev-parse', 'refs/heads/main~1').strip())
    refused(root, 'laws', repo, cache, 'state differs')


# A key that cannot be encoded makes redaction fail; the run keeps its error type and cleanup (#63).
@pytest.mark.parametrize('key', ['', 'k\udcff'])
def test_reference_transaction_refuses_concurrent_main_change(root, monkeypatch, key):
    monkeypatch.setattr(config, 'LAW_API_KEY', key)
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    moved = git(repo, 'rev-parse', 'refs/heads/main~1').strip()
    original = enforcement_update.replay

    def race(*args, **kwargs):
        head = original(*args, **kwargs)
        git(repo, 'update-ref', 'refs/heads/main', moved)
        return head

    monkeypatch.setattr(enforcement_update, 'replay', race)
    packs = sorted((repo / 'objects' / 'pack').iterdir())
    # The previous SHA does not match, so the prepare stage fails and the new pack files go (#60).
    with pytest.raises(EnforcementUpdateError, match='(?s)transaction failed.*pack files of this run are removed') as error:
        update(options(root, 'laws', repo, cache, manifest))
    assert ('standard error withheld: UnicodeEncodeError' in str(error.value)) == bool(key)
    assert key or 'cannot lock ref' in str(error.value)
    assert sorted((repo / 'objects' / 'pack').iterdir()) == packs
    assert git(repo, 'rev-parse', 'refs/heads/main').strip() == moved
    assert 'refs/legalize/' not in git(repo, 'for-each-ref')
    assert not list((root / 'work').glob('run-*'))


def test_reference_transaction_refuses_concurrent_state_change(root, monkeypatch):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    update(options(root, 'laws', repo, cache, manifest))
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    other = subprocess.run(['git', 'hash-object', '-w', '--stdin'], input=b'{}', capture_output=True,
                           cwd=repo, check=True).stdout.decode().strip()
    original = enforcement_update.replay

    def race(*args, **kwargs):
        result = original(*args, **kwargs)
        git(repo, 'update-ref', enforcement_update.STATE_REF, other)
        return result

    monkeypatch.setattr(enforcement_update, 'replay', race)
    packs = sorted((repo / 'objects' / 'pack').iterdir())
    with pytest.raises(EnforcementUpdateError, match='(?s)transaction failed.*pack files of this run are removed'):
        update(options(root, 'laws', repo, cache))
    assert sorted((repo / 'objects' / 'pack').iterdir()) == packs
    assert git(repo, 'rev-parse', 'refs/heads/main').strip() == head
    assert git(repo, 'rev-parse', enforcement_update.STATE_REF).strip() == other
    assert enforcement_update.PREVIOUS_PREFIX not in git(repo, 'for-each-ref')
    assert not list((root / 'work').glob('run-*'))


def test_merge_refuses_a_subset_order_that_differs_from_the_baseline():
    events = {'a': ('2020-01-01', None), 'b': ('2020-01-01', None), 'n': ('2020-01-01', None)}
    merged = enforcement_update._merge(['a', 'b'], events, 0, ['a', 'n', 'b'], events, {'n'})
    assert merged == ['a', 'n', 'b']
    with pytest.raises(EnforcementUpdateError, match='Subset order differs'):
        enforcement_update._merge(['a', 'b'], events, 0, ['b', 'n', 'a'], events, {'n'})
    with pytest.raises(EnforcementUpdateError, match='Subset order differs'):
        enforcement_update._merge(['a', 'b'], events, 0, ['a', 'n'], events, {'n'})

RULE_CASES = {
    'insert_before_future_commit': {'2002': rule('R2', '2002', '나 지침', '20261201', '20261215', '나 지침 본문2')},
    'renamed_revision_between_existing': {'1002': rule('R1', '1002', '가 지침 새이름', '20200601', '20200701', '가 지침 본문2')},
    'repeal_revision': {'2003': rule('R2', '2003', '나 지침', '20261201', '20261220', '나 지침 폐지', amendment='폐지')},
    'new_identity_same_day': {'3001': rule('R3', '3001', '다 지침', '20210101', '20270101', '다 지침 본문1')},
}


RULE_STARTS = {
    'insert_before_future_commit': '2026-12-15',
    'renamed_revision_between_existing': '2020-07-01',
    'repeal_revision': '2026-12-20',
    'new_identity_same_day': '2027-01-01',
}


@pytest.mark.parametrize('case', sorted(RULE_CASES))
def test_admrules_incremental_equals_full_build(root, case):
    repo, manifest, cache = baseline(root, 'admrules', RULES)
    old = git(repo, 'rev-parse', 'refs/heads/main').strip()
    stats = run_day(root, 'admrules', repo, cache, RULE_CASES[case], manifest)
    assert stats['new_sources'] == 1
    assert stats['start'] == RULE_STARTS[case]
    assert subprocess.run(['git', '-C', str(repo), 'merge-base', '--is-ancestor', old, 'refs/heads/main']).returncode
    if case == 'renamed_revision_between_existing':
        deleted = git(repo, '-c', 'core.quotepath=false', 'log', '--no-renames', '--diff-filter=D', '--name-only', '--format=', 'refs/heads/main')
        assert '가 지침 새이름/본문.md' in deleted
    assert_same_as_full(root, 'admrules', repo, {**RULES, **RULE_CASES[case]}, 'full')


def test_admrules_refuses_undated_first_event(root):
    undated = {**RULES, '5001': rule('R5', '5001', '미정 지침', '00000000', '99991231', '내용')}
    repo, cache = adopted(root, 'admrules', undated)
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    base = enforcement_update.read_index(enforcement_update.Git(repo), head, 'admrules')
    assert base.undated
    add(cache, 'admrules', {'0901': rule('R9', '0901', '이른 지침', '19990101', '19990102', '이른 본문')})
    refused(root, 'admrules', repo, cache, 'first event date')
    (cache / '0901.xml').unlink()
    stats = run_day(root, 'admrules', repo, cache, RULE_CASES['insert_before_future_commit'])
    assert stats['new_sources'] == 1
    assert_same_as_full(root, 'admrules', repo, {**undated, **RULE_CASES['insert_before_future_commit']}, 'full')


def test_admrules_new_active_copy_with_the_bytes_of_a_retired_source_is_refused(root):
    # The full build turns the published retired copy into a shadowed copy of the new active file,
    # so the published revision moves to another source. The compiler comparison refuses it.
    sources = {**RULES, 'retired/2001': RULES['2001']}
    del sources['2001']
    repo, cache = adopted(root, 'admrules', sources)
    add(cache, 'admrules', {'2001': RULES['2001']})
    refused(root, 'admrules', repo, cache, 'A new source changes an existing revision')


def ledger_dir(root, model='fixture-model'):
    folder = root / 'llm'
    (folder / 'ledger').mkdir(parents=True, exist_ok=True)
    (folder / 'ledger' / 'admrules.json').write_text(json.dumps({
        'dataset': 'admrules', 'entries': [], 'protected_list_sha256': None, 'schema_version': 1,
        'policy': {'model': model, 'effort': 'default', 'prompt_version': 'p', 'runner_version': 'r'}}))
    return folder


def test_admrules_llm_ledger_baseline_equals_full_build_and_refuses_ledger_change(root):
    ledger = ledger_dir(root)
    output, manifest, cache = full_build(root / 'base', 'admrules', RULES, ledger=ledger)
    assert json.loads(manifest.read_text())['date_index']['schema_version'] == 2
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    without = options(root, 'admrules', repo, cache, manifest)
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='LLM ledger'):
        update(without)
    assert repository_state(repo) == before
    add(cache, 'admrules', RULE_CASES['insert_before_future_commit'])
    run = options(root, 'admrules', repo, cache, manifest)
    run.llm_ledger = ledger
    # The administrative rule adoption fills the original store; the next run adds the new source.
    assert update(run)['deferred_sources'] == 1
    run.compiler_manifest = None
    assert update(run)['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', 'admrules', {**RULES, **RULE_CASES['insert_before_future_commit']}, ledger=ledger)
    assert history_log(repo) == history_log(expected)
    ledger_dir(root, model='other-model')
    add(cache, 'admrules', RULE_CASES['new_identity_same_day'])
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='LLM ledger differs'):
        update(run)
    assert repository_state(repo) == before


def test_restored_modification_time_does_not_hide_a_published_change(root):
    repo, cache = adopted(root, 'laws', LAWS)
    path = cache / 'detail' / '601.xml'
    original = path.stat()
    changed = LAWS['601'].replace('본문1'.encode(), '본문9'.encode())
    assert changed != LAWS['601'] and len(changed) == original.st_size
    path.write_bytes(changed)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (original.st_size, original.st_mtime_ns)
    add(cache, 'laws', LAW_CASES['append_after_last_event'])
    refused(root, 'laws', repo, cache, 'A published source changed: detail/601.xml')


def test_unchanged_stat_reuses_digests(root):
    repo, cache = adopted(root, 'laws', LAWS)
    stats = update(options(root, 'laws', repo, cache))
    assert stats['hashed_sources'] == 0
    add(cache, 'laws', LAW_CASES['append_after_last_event'])
    stats = update(options(root, 'laws', repo, cache))
    assert stats['hashed_sources'] == 1 and stats['new_sources'] == 1


def test_work_folder_keeps_other_files_on_dry_run_and_noop(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    work = root / 'work'
    kept = [work / 'subset-manual' / 'keep.txt', work / 'candidate.git' / 'keep.txt', work / 'run-manual' / 'keep.txt']
    for path in kept:
        path.parent.mkdir(parents=True)
        path.write_text('user data')
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    dry = options(root, 'laws', repo, cache, manifest)
    dry.dry_run = True
    update(dry)
    assert all(path.read_text() == 'user data' for path in kept)
    update(options(root, 'laws', repo, cache, manifest))
    update(options(root, 'laws', repo, cache))
    assert all(path.read_text() == 'user data' for path in kept)
    assert sorted(path.name for path in work.iterdir()) == sorted(
        ['candidate.git', 'run-manual', 'source-digests-laws.json', 'subset-manual'])


def test_admrules_unparsable_shadowed_retired_copy_is_ignored(root):
    repo, cache = adopted(root, 'admrules', RULES)
    head = git(repo, 'rev-parse', 'refs/heads/main')
    additions = {'retired/2001': b'<html>error</html>'}
    add(cache, 'admrules', additions)
    expected, _, _ = full_build(root / 'full', 'admrules', {**RULES, **additions})
    assert git(expected, 'rev-parse', 'refs/heads/main') == head
    stats = update(options(root, 'admrules', repo, cache))
    assert (stats['new_sources'], stats['ignored_sources']) == (0, 1)
    assert git(repo, 'rev-parse', 'refs/heads/main') == head
    state = git(repo, 'rev-parse', enforcement_update.STATE_REF)
    before = repository_state(repo)
    stats = update(options(root, 'admrules', repo, cache))
    assert (stats['new_sources'], stats['ignored_sources']) == (0, 0)
    assert repository_state(repo) == before and git(repo, 'rev-parse', enforcement_update.STATE_REF) == state


def test_admrules_unparsable_new_active_source_is_refused(root):
    repo, cache = adopted(root, 'admrules', RULES)
    add(cache, 'admrules', {'7001': b'<html>error</html>'})
    binary, _ = compiler('admrules')
    full = subprocess.run([str(binary), str(cache), '-o', str(root / 'full.git'), '--manifest', str(root / 'full.json'),
                           '--commit-date-basis', 'enforcement'], capture_output=True)
    assert full.returncode != 0
    refused(root, 'admrules', repo, cache, r'^Compiler subset build failed \(exit code \d+\): ')
    refused(root, 'admrules', repo, cache, r'^Compiler subset build failed \(exit code \d+\): ')


UNRESOLVED_BASE = {**LAWS, '611': law('000002', '나법', '611', '20230101', '', '나 미정')}
UNRESOLVED_CASES = {
    'insert_other_identity_before_unresolved': {'1201': law('000011', '자법', '1201', '20220101', '20220601', '자 본문')},
    'same_exposure_date_group': {'1301': law('000012', '차법', '1301', '20221215', '20230101', '차 본문')},
    'insert_before_unresolved_same_identity': {'613': law('000002', '나법', '613', '20221201', '20221215', '나 본문13')},
}


@pytest.mark.parametrize('case', sorted(UNRESOLVED_CASES))
def test_laws_exposure_date_groups_equal_full_build(root, case):
    repo, manifest, cache = baseline(root, 'laws', UNRESOLVED_BASE)
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    base = enforcement_update.read_index(enforcement_update.Git(repo), head, 'laws')
    exposed = [key for key, revision in base.revisions.items() if key[1] == '611']
    occurrence = base.revisions[exposed[0]]['occurrences'][0]
    assert occurrence['enforcement_date'] is None and occurrence['exposure_date'] == '2023-01-01'
    stats = run_day(root, 'laws', repo, cache, UNRESOLVED_CASES[case], manifest)
    assert stats['new_sources'] == 1
    assert_same_as_full(root, 'laws', repo, {**UNRESOLVED_BASE, **UNRESOLVED_CASES[case]}, 'full')


FAR_BASE = {**LAWS, '702': law('000003', '다법', '702', '20261210', '99990101', '다 미정 시행')}
FAR_CASES = {
    'insert_before_9999_group': {'1501': law('000014', '타법', '1501', '20261211', '20261231', '타 본문')},
    'join_9999_group': {'1502': law('000015', '파법', '1502', '20261211', '99990101', '파 미정')},
}


@pytest.mark.parametrize('case', sorted(FAR_CASES))
def test_laws_far_future_group_equals_full_build(root, case):
    repo, manifest, cache = baseline(root, 'laws', FAR_BASE)
    stats = run_day(root, 'laws', repo, cache, FAR_CASES[case], manifest)
    assert stats['new_sources'] == 1
    assert_same_as_full(root, 'laws', repo, {**FAR_BASE, **FAR_CASES[case]}, 'full')


def test_admrules_shadowed_copy_and_unrelated_new_source_equal_full_build(root):
    repo, cache = adopted(root, 'admrules', RULES)
    additions = {'retired/2001': b'<html>error</html>',
                 '6001': rule('R6', '6001', '다른 지침', '20261202', '20261218', '다른 본문', ministry='법무부')}
    stats = run_day(root, 'admrules', repo, cache, additions)
    assert (stats['new_sources'], stats['ignored_sources']) == (1, 1)
    assert_same_as_full(root, 'admrules', repo, {**RULES, **additions}, 'full')
    before = repository_state(repo)
    stats = update(options(root, 'admrules', repo, cache))
    assert (stats['new_sources'], stats['ignored_sources'], stats['hashed_sources']) == (0, 0, 0)
    assert repository_state(repo) == before


def test_admrules_new_revision_without_event_date_is_refused(root):
    repo, cache = adopted(root, 'admrules', RULES)
    add(cache, 'admrules', {'6001': rule('R6', '6001', '미정 지침', '00000000', '99991231', '내용')})
    refused(root, 'admrules', repo, cache, 'has no event date')


def test_pack_publication_keeps_existing_files(root, monkeypatch):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    pack = repo / 'objects' / 'pack'
    original = enforcement_update._copy_packs
    planted = {}

    def plant(pack_dir, destination):
        for path in pack_dir.iterdir():
            planted[destination / ('tmp-' + path.name)] = b'other writer ' + path.name.encode()
            planted[destination / ('tmp_' + path.name)] = b'other writer ' + path.name.encode()
        planted[destination / 'tmp_enforcement_other'] = b'other writer'
        for path, data in planted.items():
            path.write_bytes(data)
        return original(pack_dir, destination)

    monkeypatch.setattr(enforcement_update, '_copy_packs', plant)
    update(options(root, 'laws', repo, cache, manifest))
    assert planted and all(path.read_bytes() == data for path, data in planted.items())
    assert not [path for path in pack.iterdir() if path.name.startswith(('tmp-', 'tmp_')) and path not in planted]
    assert_same_as_full(root, 'laws', repo, {**LAWS, **LAW_CASES['insert_before_future_commit']}, 'full')


def test_copy_packs_does_not_replace_existing_files(tmp_path):
    source, destination = tmp_path / 'source', tmp_path / 'destination'
    source.mkdir()
    destination.mkdir()
    for name in ('pack-a.pack', 'pack-a.idx', 'pack-b.pack', 'pack-b.idx', 'pack-a.keep'):
        (source / name).write_bytes(b'new ' + name.encode())
    (destination / 'pack-a.pack').write_bytes(b'existing')
    inode = (destination / 'pack-a.pack').stat().st_ino
    linked = enforcement_update._copy_packs(source, destination)
    assert sorted(path.name for path in linked) == ['pack-a.idx', 'pack-b.idx', 'pack-b.pack']
    assert (destination / 'pack-a.pack').read_bytes() == b'existing'
    assert (destination / 'pack-a.pack').stat().st_ino == inode
    assert sorted(path.name for path in destination.iterdir()) == ['pack-a.idx', 'pack-a.pack', 'pack-b.idx', 'pack-b.pack']
    assert (destination / 'pack-b.pack').read_bytes() == b'new pack-b.pack'


def test_admrules_copy_found_by_date_neighbor_equals_full_build(root):
    sources = {
        '2001': RULES['2001'],
        'retired/2001': rule('R3', '2001', '보관 지침', '20210301', '20210401', '보관', ministry='법무부'),
    }
    new = {'9001': rule('R9', '9001', '새 지침', '20200220', '20200301', '추가', ministry='국토교통부')}
    repo, cache = adopted(root, 'admrules', sources)
    stats = run_day(root, 'admrules', repo, cache, new)
    assert stats['new_sources'] == 1
    assert_same_as_full(root, 'admrules', repo, {**sources, **new}, 'full')
    before = repository_state(repo)
    assert update(options(root, 'admrules', repo, cache))['new_sources'] == 0
    assert repository_state(repo) == before


HISTORY_CASES = {
    'integer_serial_for_new_revision': [{'법령일련번호': 999, '제개정구분명': '제정'}],
    'integer_serial_for_published_revision': [{'법령일련번호': 601, '제개정구분명': '일부개정'}],
    'null_amendment': [{'법령일련번호': '999', '제개정구분명': None}],
    'object_instead_of_list': {'법령일련번호': '999'},
}


@pytest.mark.parametrize('case', sorted(HISTORY_CASES))
def test_laws_history_that_the_compiler_refuses_is_refused(root, case):
    repo, manifest, cache = baseline(root, 'laws', LAWS, history=[{'법령일련번호': '601', '제개정구분명': '일부개정'}])
    update(options(root, 'laws', repo, cache, manifest))
    (cache / 'history' / 'new.json').write_text(json.dumps(HISTORY_CASES[case], ensure_ascii=False))
    binary, _ = compiler('laws')
    full = subprocess.run([str(binary), str(cache), '-o', str(root / 'full.git'), '--manifest', str(root / 'full.json'),
                           '--commit-date-basis', 'enforcement'], capture_output=True)
    assert full.returncode != 0
    refused(root, 'laws', repo, cache,
            r'^The compiler refuses the law history cache: Compiler subset build failed \(exit code \d+\): ')


def test_laws_history_duplicate_field_is_refused(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS, history=[{'법령일련번호': '601', '제개정구분명': '일부개정'}])
    update(options(root, 'laws', repo, cache, manifest))
    (cache / 'history' / 'new.json').write_text('[{"법령일련번호": "999", "법령일련번호": "998"}]')
    refused(root, 'laws', repo, cache,
            r'^The compiler refuses the law history cache: Compiler subset build failed \(exit code \d+\): ')


def test_laws_valid_history_change_is_accepted_once_checked(root, monkeypatch):
    repo, manifest, cache = baseline(root, 'laws', LAWS, history=[{'법령일련번호': '601', '제개정구분명': '일부개정'}])
    update(options(root, 'laws', repo, cache, manifest))
    head = git(repo, 'rev-parse', 'refs/heads/main')
    (cache / 'history' / 'new.json').write_text(json.dumps([{'법령일련번호': '999', '제개정구분명': '제정'}],
                                                           ensure_ascii=False))
    checks = []
    original = enforcement_update._check_history
    monkeypatch.setattr(enforcement_update, '_check_history', lambda *args: checks.append(1) or original(*args))
    update(options(root, 'laws', repo, cache))
    update(options(root, 'laws', repo, cache))
    assert checks == [1] and git(repo, 'rev-parse', 'refs/heads/main') == head


def test_source_listing_follows_the_compiler_extension_rule(root):
    repo, cache = adopted(root, 'laws', LAWS)
    (cache / 'detail' / '.xml').write_bytes(b'not a source for the compiler')
    stats = update(options(root, 'laws', repo, cache))
    assert (stats['new_sources'], stats['ignored_sources']) == (0, 0)
    (cache / 'detail' / '.xml').unlink()
    (cache / 'detail' / '998.xml').mkdir()
    refused(root, 'laws', repo, cache, 'Unsupported cache input: detail/998.xml is not a regular file')


def test_copy_packs_order_mode_fsync_and_prefix(tmp_path, monkeypatch):
    source, destination = tmp_path / 'source', tmp_path / 'destination'
    source.mkdir()
    destination.mkdir()
    for name in ('pack-a.idx', 'pack-a.pack', 'pack-a.rev'):
        (source / name).write_bytes(name.encode())
    events = []
    link, fsync = os.link, os.fsync

    def record_link(name, final):
        events.append(('link', Path(name).name.startswith('tmp_'), Path(final).name))
        return link(name, final)

    def record_fsync(handle):
        events.append(('fsync', os.path.isdir(f'/proc/self/fd/{handle}')))
        return fsync(handle)

    monkeypatch.setattr(os, 'link', record_link)
    monkeypatch.setattr(os, 'fsync', record_fsync)
    enforcement_update._copy_packs(source, destination)
    links = [event[2] for event in events if event[0] == 'link']
    assert links[-1] == 'pack-a.idx' and sorted(links) == ['pack-a.idx', 'pack-a.pack', 'pack-a.rev']
    assert all(event[1] for event in events if event[0] == 'link')
    assert [event for event in events if event[0] == 'fsync'] == [('fsync', False)] * 3 + [('fsync', True)]
    assert events.index(('fsync', False)) < events.index(next(e for e in events if e[0] == 'link'))
    assert all((destination / name).stat().st_mode & 0o777 == 0o444 for name in links)
    assert sorted(path.name for path in destination.iterdir()) == sorted(links)


def test_copy_packs_refuses_a_folder_without_hard_links(tmp_path, monkeypatch):
    source, destination = tmp_path / 'source', tmp_path / 'destination'
    source.mkdir()
    destination.mkdir()
    (source / 'pack-a.pack').write_bytes(b'pack')

    def refuse(*args):
        raise PermissionError('hard links are not supported')

    monkeypatch.setattr(os, 'link', refuse)
    with pytest.raises(EnforcementUpdateError, match='does not support hard links'):
        enforcement_update._copy_packs(source, destination)
    assert list(destination.iterdir()) == []



def edited_manifest(manifest, change):
    value = json.loads(manifest.read_text())
    change(value['date_index']['revisions'])
    manifest.write_text(json.dumps(value, ensure_ascii=False))
    return manifest


def change_rank(items):
    occurrence = items[0]['occurrences'][0]
    occurrence['enforcement_rank'] = occurrence['enforcement_rank'] + 100


def change_rank_to_boolean(items):
    for item in items:
        for occurrence in item['occurrences']:
            if occurrence.get('enforcement_rank') == 0:
                occurrence['enforcement_rank'] = False
                return
    raise AssertionError('no occurrence with rank 0')


def change_path(items):
    items[0]['canonical_path'] = items[0]['canonical_path'] + '.other'


@pytest.mark.parametrize('change', [lambda items: items.append(dict(items[0])), change_rank, change_rank_to_boolean,
                                    change_path],
                         ids=['duplicate_revision', 'changed_rank', 'boolean_rank', 'changed_path'])
def test_adoption_compares_manifest_revisions_with_the_date_index(root, change):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    edited_manifest(manifest, change)
    refused(root, 'laws', repo, cache, 'Compiler manifest revision', manifest)
    assert subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '-q', enforcement_update.STATE_REF],
                          capture_output=True).returncode != 0


def test_adoption_accepts_a_manifest_whose_commit_points_differ(root):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    commit = '0' * 40

    def change(items):
        items[0]['body']['commit_sha'] = commit
    update(options(root, 'laws', repo, cache, edited_manifest(manifest, change)))
    assert git(repo, 'rev-parse', enforcement_update.STATE_REF)


def test_laws_refuses_a_new_source_that_makes_the_compiler_panic_outside_the_subset(root):
    # The compiler sorts sources by raw promulgation date and law name, then parses the
    # promulgation number. Two sources with the same date and name and a number that is not
    # numeric make the full build panic, so the update must not publish the new source.
    sources = {**LAWS,
               '8601': law('000030', '사법', '8601', '2020011', '20200401', 'x 본문1'),
               '8602': law('000030', '사법개정', '8602', '20210601', '20210701', 'x 본문2')}
    repo, cache = adopted(root, 'laws', sources)
    new = law('000031', '사법', 'abc', '2020011', '20261218', 'y 본문')
    full = cache_dir(root / 'full', 'laws', {**sources, '999': new})
    binary, _ = compiler('laws')
    result = subprocess.run([str(binary), str(full), '-o', str(root / 'full.git'), '--manifest', str(root / 'full.json'),
                             '--commit-date-basis', 'enforcement'], capture_output=True)
    assert result.returncode == 101
    (cache / 'detail' / '999.xml').write_bytes(new)
    refused(root, 'laws', repo, cache, r'^Compiler subset build failed \(exit code 101\): ')


def test_cache_path_is_resolved_before_the_compiler_and_the_update_read_it(root):
    # The kernel resolves "portal/.." through the link, so the cache that the compiler reads is
    # the copy under "other". A lexical path would name the adopted cache, which has no new source.
    repo, cache = adopted(root, 'laws', LAWS)
    (root / 'other' / 'deep').mkdir(parents=True)
    (root / 'portal').symlink_to(root / 'other' / 'deep')
    shutil.copytree(cache, root / 'other' / 'base' / 'cache')
    sources = {**LAWS, '602': law('000002', '나법', '602', '20261201', '20261215', '나 본문2')}
    (root / 'other' / 'base' / 'cache' / 'detail' / '602.xml').write_bytes(sources['602'])
    stats = update(options(root, 'laws', repo, root / 'portal' / '..' / 'base' / 'cache'))
    assert stats['new_sources'] == 1
    assert_same_as_full(root, 'laws', repo, sources, 'expected')


def test_admrules_single_source_baseline_with_an_unparsable_shadowed_copy(root):
    sources = {'2001': RULES['2001']}
    repo, cache = adopted(root, 'admrules', sources)
    (cache / 'retired').mkdir()
    (cache / 'retired' / '2001.xml').write_bytes(b'<html>error</html>')
    stats = update(options(root, 'admrules', repo, cache))
    assert stats['new_sources'] == 0


def test_admrules_every_active_source_with_an_unparsable_retired_copy(root):
    repo, cache = adopted(root, 'admrules', RULES)
    (cache / 'retired').mkdir()
    for name in RULES:
        (cache / 'retired' / f'{name}.xml').write_bytes(b'<html>error</html>')
    add(cache, 'admrules', {'7001': rule('R7', '7001', '경계 지침', '20261202', '20261218', '경계 본문')})
    stats = update(options(root, 'admrules', repo, cache))
    assert stats['new_sources'] == 1
    binary, _ = compiler('admrules')
    subprocess.run([str(binary), str(cache), '-o', str(root / 'expected.git'), '--manifest', str(root / 'expected.json'),
                    '--commit-date-basis', 'enforcement'],
                   check=True, capture_output=True)
    assert history_log(repo) == history_log(root / 'expected.git')


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_new_source_without_promulgation_date_that_reorders_a_group_is_a_policy_refusal(root, corpus):
    # The full build places a source without a promulgation date before the dated sources of the
    # same enforcement date, so existing revisions change their rank order. The update refuses.
    if corpus == 'laws':
        sources = {**LAWS, '401': law('000004', '라법', '401', '20210101', '20270101', '라 본문1')}
        new = {'999': law('000021', '경계법', '999', '', '20270101', '경계 본문')}
    else:
        sources = {**RULES, '3001': rule('R3', '3001', '다 지침', '20201231', '20270101', '다 지침 본문')}
        new = {'7001': rule('R7', '7001', '경계 지침', '00000000', '20270101', '경계 본문')}
    repo, cache = adopted(root, corpus, sources)
    expected, _, _ = full_build(root / 'expected', corpus, {**sources, **new})
    base = enforcement_update.read_index(enforcement_update.Git(repo), 'refs/heads/main', corpus)
    full = enforcement_update.read_index(enforcement_update.Git(expected), 'refs/heads/main', corpus)
    before = enforcement_update._rank_orders(base)[0]
    after = [key for key in enforcement_update._rank_orders(full)[0] if key in base.ranks]
    assert before != after
    add(cache, corpus, new)
    refused(root, corpus, repo, cache, 'Subset order differs from the baseline date group')


@pytest.mark.parametrize('field', ['outer', 'index'])
def test_adoption_refuses_a_boolean_schema_version(root, field):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    value = json.loads(manifest.read_bytes())
    (value if field == 'outer' else value['date_index'])['schema_version'] = True
    manifest.write_text(json.dumps(value))
    refused(root, 'laws', repo, cache, 'differs', manifest)
    assert subprocess.run(['git', '-C', str(repo), 'rev-parse', '--verify', '-q', enforcement_update.STATE_REF],
                          capture_output=True).returncode != 0


def test_date_index_refuses_a_rank_that_is_not_an_integer():
    index = enforcement_update.Index()
    revision = {'revision': '1', 'copy_id': 'a', 'canonical_path': 'kr/a/법률.md', 'occurrences': [
        {'source_path': 'detail/1.xml', 'enforcement_date': '2020-01-01', 'enforcement_rank': True}]}
    with pytest.raises(EnforcementUpdateError, match='not an integer'):
        index.add('000001', revision)


# Round-11 counterexample: the daily fetch changes the history label of a published MST between the
# baseline build and the first adoption. The adoption run compiles every published MST that the
# current history names and compares it with the baseline before it writes the first state.
@pytest.mark.parametrize('label', ['일부개정', '폐지'])
def test_first_adoption_checks_the_current_history(root, label):
    sources = {'101': law('A', '가법', '101', '20200101', '20200201', '기준'),
               '201': law('B', '나법', '201', '20210101', '20210201', '대상')}
    repo, manifest, cache = baseline(root, 'laws', sources)
    added = {'301': law('C', '다법', '301', '20260101', '20260201', '신규')}
    history = [{'법령일련번호': '201', '제개정구분명': label}]
    add(cache, 'laws', added)
    (cache / 'history').mkdir()
    (cache / 'history' / 'h.json').write_text(json.dumps(history, ensure_ascii=False))
    expected, _, _ = full_build(root / 'expected', 'laws', {**sources, **added}, history)
    before = repository_state(repo)
    if label == '폐지':
        with pytest.raises(EnforcementUpdateError, match='Law history changed for a published revision: 201'):
            update(options(root, 'laws', repo, cache, manifest))
        assert repository_state(repo) == before
        assert git(repo, 'for-each-ref', 'refs/legalize') == ''
        return
    update(options(root, 'laws', repo, cache, manifest))
    assert history_log(repo) == history_log(expected)


# ``replay`` compares each existing commit after the start date. No known input changes such a
# commit while its date-index record stays the same, so this test changes the subset commit of
# the existing revision 502 (a date neighbor of the new revision 401, after the start date).
@pytest.mark.parametrize('part', ['message', 'written_blob'])
def test_replay_compares_existing_revision_commits(root, monkeypatch, part):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    update(options(root, 'laws', repo, cache, manifest))
    add(cache, 'laws', LAW_CASES['same_day_lower_serial_late'])
    compile_subset = enforcement_update.compile_subset
    seen = []

    def tampered(*args):
        build = compile_subset(*args)
        for key, commit in build.revision_commits.items():
            if key[1] == '502':
                seen.append(key)
                if part == 'message':
                    commit.message += b'\nchanged'
                else:
                    commit.changes = [(status, path, '0' * 40 if blob else blob) for status, path, blob in commit.changes]
        return build
    monkeypatch.setattr(enforcement_update, 'compile_subset', tampered)
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='Subset commit differs from the existing revision commit'):
        update(options(root, 'laws', repo, cache))
    assert seen and repository_state(repo) == before


# Git standard error in error messages keeps both ends, stays bounded and hides secrets (#63).
KEY = 'k3y/+ value'
# Each secret with the part that must not show. The key also shows in mixed URL encodings.
SECRETS = [(KEY, KEY), ('k3y%2F%2B+value', 'k3y%2F%2B+value'), ('k%33y%2f%2b%20value', 'k%33y%2f%2b%20value'),
           ('OC=other-key', 'other-key'), ('https://user:t0ken@example.com/repo.git', 'user:t0ken'),
           ('https://alice:sample-OC=demo@example.com/r', 'alice:sample-OC=demo')]
BOUND = 2 * enforcement_update.STDERR_EDGE + len(enforcement_update.STDERR_GAP)


def excerpt(data):
    return enforcement_update._stderr_excerpt(data)


def shown(text, secret):
    """Return the pieces of three characters of ``secret`` that ``text`` shows."""
    return [secret[at:at + 3] for at in range(len(secret) - 2) if secret[at:at + 3] in text]


def filler(size):
    """Return lines of about ``size`` bytes; 400 000 bytes take the path that reads two windows."""
    return (b'm' * 79 + b'\n') * (size // 80)


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setattr(config, 'LAW_API_KEY', KEY)


def test_short_standard_error_stays_whole(api_key):
    assert excerpt(b'') == ''
    assert excerpt(b'fatal: one line\n') == 'fatal: one line\n'
    assert excerpt(b'x' * BOUND) == 'x' * BOUND
    assert excerpt(b'\xff\xfe broken') == '\ufffd\ufffd broken'


@pytest.mark.parametrize('size', [2_000, 400_000])
def test_long_standard_error_keeps_both_ends(api_key, size):
    text = excerpt(b'first cause\n' + filler(size) + b'last line')
    assert text.startswith('first cause\n') and text.endswith('\nlast line')
    assert enforcement_update.STDERR_GAP in text and len(text) == BOUND


@pytest.mark.parametrize('size', [2_000, 400_000])
def test_standard_error_hides_secrets_at_every_cut(api_key, size):
    edge = enforcement_update.STDERR_EDGE
    for secret, hidden in SECRETS:
        line = f' peer {secret} denied '.encode()
        for data in (line + filler(size), filler(size) + line):
            text = excerpt(data)
            assert not shown(text, hidden) and '***' in text, secret
        # The secret crosses the place where each kept end is cut, at every offset.
        for offset in range(1, len(line)):
            data = b'm' * (edge - offset) + line + filler(size) + line + b'm' * (edge - len(line) + offset)
            text = excerpt(data)
            assert len(text) <= BOUND and not shown(text, hidden), (secret, offset)


@pytest.mark.parametrize('secret', [b'OC=', b'https://user:', b'https://', KEY.encode()])
def test_secret_at_a_window_edge_is_hidden(api_key, secret):
    # A value that starts or ends outside the window that is read cannot be recognized there.
    # A key with a space must not lose its second word to the edge rule before redaction.
    value = secret + b'v' * 300_000 + b'@example.com/r.git denied\n'
    for data in (b'first reason\n' + value + filler(200_000), filler(200_000) + value + b'last line',
                 secret + b'x' * 200_000, b'x' * 200_000 + secret):
        text = excerpt(data)
        assert not shown(text, secret.decode()[-6:]) and 'vvv' not in text and '***' in text, data[:20]
        assert len(text) <= BOUND
    assert excerpt(b'x' * 400_000) == '***' + enforcement_update.STDERR_GAP + '***'


def test_key_with_a_space_after_a_long_value_is_hidden(api_key):
    # Redaction makes the window much shorter, so the window end comes into the kept part.
    window = 4 * enforcement_update.STDERR_EDGE + enforcement_update.STDERR_MARGIN
    head = b'first reason\nOC=' + b'v' * (window - 20)
    data = head + b' ' + KEY.encode() + b' denied ' + b'm' * 200_000
    assert len(head) + 1 < window < len(head) + 1 + len(KEY)
    text = excerpt(data)
    assert text.startswith('first reason\n***') and not shown(text, KEY)


def test_url_after_a_word_character_is_hidden(monkeypatch):
    monkeypatch.setattr(config, 'LAW_API_KEY', '')
    assert excerpt(b'x_https://user:t0ken@h \xc3\xa9https://user:t0ken@h') == 'x_https://***@h \xe9https://***@h'


def test_long_run_of_scheme_characters_takes_linear_time(api_key):
    # ``\b`` before the scheme made each input take many seconds. The helper catches every error,
    # so an alarm cannot stop it; the test measures the time instead.
    for data in (b'a.' * 66_000, b'a.' * 400_000, b'x-' * 66_000 + b' https://user:t0ken@h'):
        started = time.monotonic()
        text = excerpt(data)
        assert time.monotonic() - started < 5 and 'withheld' not in text and 't0ken' not in text


def test_rules_do_not_break_each_other(monkeypatch):
    monkeypatch.setattr(config, 'LAW_API_KEY', 'OC')
    assert excerpt(b'fatal: ?OC=other-value&a=1') == 'fatal: ?***=***&a=1'
    monkeypatch.setattr(config, 'LAW_API_KEY', '')
    assert excerpt(b'fatal: https://user:t0ken@example.com/r.git and git@example.com:r.git') == \
        'fatal: https://***@example.com/r.git and git@example.com:r.git'
    assert excerpt(b'https://alice:sample-OC=demo@example.com/r') == 'https://***'


def test_empty_oc_value_stays_in_standard_error(monkeypatch):
    # An empty value has no secret, so Git error text keeps ``OC=``. The HTTP path shows ``OC=***`` (#71).
    monkeypatch.setattr(config, 'LAW_API_KEY', 'other-key')
    line = 'fatal: ?OC=&a=1 OC= LAW_OC=other-value\n'
    expected = 'fatal: ?OC=&a=1 OC= LAW_OC=***\n'
    assert excerpt(line.encode()) == expected
    assert excerpt(filler(400_000) + line.encode()).endswith(expected)
    # An empty value that touches another hidden part adds no second mask.
    monkeypatch.setattr(config, 'LAW_API_KEY', 'C=')
    assert excerpt(b'fatal: ?OC=&a=1') == 'fatal: ?O***&a=1'


# The OC rule of ``core.http`` decides where an OC name starts (#67, #70, #74).
@pytest.mark.parametrize('name, hidden', [
    ('?OC=', True), ('LAW_OC=', True), ('law_oc=', True), ('_OC=', True), ('1OC=', True),
    ('\u00b2OC=', True), ('\ud55cOC=', True), ('\u017fOC=', True),
    ('u%26OC=', True), ('u%3FOC=', True), ('u%3fOC=', True), ('u%5FOC=', True),
    ('u%40OC=', True), ('u%5BOC=', True), ('u%60OC=', True), ('u%7bOC=', True),
    ('u%253FOC=', True), ('u%25253fOC=', True), ('u\\u003FOC=', True), ('u\\\\u003fOC=', True),
    ('u\\x3fOC=', True), ('u\\uD55COC=', True), ('u%2544OC=', True), ('u\\u0044OC=', True),
    ('u%254AOC=', True), ('u\\x4aOC=', True),
    ('u%5Cu003FOC=', True), ('u%255cu003fOC=', True), ('u%5Cx3fOC=', True), ('u%5Cu0044OC=', True),
    ('OC%3D', True), ('oc%3d', True), ('?OC%253D', True), ('u%3FOC%3D', True), ('u%253FOC%253D', True),
    ('LAW_OC%3D', True), ('u%5Cu003FOC%3D', True), ('u5Cx3FOC=', True),
    ('u=OC%25253D', True),
    ('DOC%3D', False), ('kordoc%3D', False), ('u%44OC%3D', False),
    ('DOC=', False), ('xOC=', False), ('kordoc=', False),
    ('u%44OC=', False), ('u%4cOC=', False), ('u%64OC=', False),
    ('u%41OC=', False), ('u%5AOC=', False), ('u%61OC=', False), ('u%7aOC=', False)])
def test_oc_name_boundary_in_standard_error(monkeypatch, name, hidden):
    monkeypatch.setattr(config, 'LAW_API_KEY', '')
    line = f'fatal: {name}synthetic-value&a=1\n'
    expected = f'fatal: {name}***&a=1\n' if hidden else line
    assert excerpt(line.encode()) == expected
    # The same line after a long run takes the path that reads two windows.
    text = excerpt(filler(400_000) + line.encode())
    assert text.endswith(expected) and ('synthetic-value' in text) is not hidden


# Quoted OC values use the rule of ``core.http`` (#70, #74). See ``OC_QUOTED`` in ``test_http.py``.
@pytest.mark.parametrize('text, expected', [
    ('fatal: LAW_OC="synthetic value" next', 'fatal: LAW_OC=*** next'),
    ("fatal: ?OC='synthetic value' next", 'fatal: ?OC=*** next'),
    ("fatal: ?OC='synthetic value'tail&a=1", 'fatal: ?OC=***&a=1'),
    ('fatal: OC=\\"synthetic value\\" next', 'fatal: OC=*** next'),
    ("fatal: OC=\\'synthetic value\\' next", 'fatal: OC=*** next'),
    ('fatal: OC=\\"a\\\\\\"synthetic value\\" next', 'fatal: OC=*** next'),
    ('fatal: OC=\\"first\\"&OC="synthetic value"&a=1', 'fatal: OC=***&OC=***&a=1'),
    ("fatal: OC=\\'first\\' OC='synthetic value'&a=1", 'fatal: OC=*** OC=***&a=1'),
    ('fatal: OC="synthetic value&a=1', 'fatal: OC=***'),
    ('fatal: OC="a\\" synthetic value"&a=1', 'fatal: OC=***&a=1'),
    ('fatal: OC=first%2526OC="synthetic value"&a=1', 'fatal: OC=***&a=1'),
    ("fatal: OC=first\\u0026OC='synthetic value'&a=1", 'fatal: OC=***&a=1'),
    ("fatal: OC='a\\' synthetic value'&a=1", 'fatal: OC=***'),
    ("fatal: OC='synthetic value&a=1", 'fatal: OC=***'),
    ('fatal: OC=first%2526oc="synthetic value"&a=1', 'fatal: OC=***&a=1'),
    ('fatal: OC=\\\\\\"synthetic value\\\\\\" next', 'fatal: OC=***'),
    ('fatal: {\\"c\\": \\"OC=\\\\\\"synthetic value\\\\\\"\\"} next', 'fatal: {\\"c\\": \\"OC=***'),
    ("fatal: OC='a'\"'\"'synthetic value' next", 'fatal: OC=*** next'),
    ("fatal: OC='a'\"synthetic value\" next", 'fatal: OC=*** next'),
    ("fatal: LAW_OC='a'\\''synthetic value' next", 'fatal: LAW_OC=***'),
    ("fatal: LAW_OC=$'synthetic\\tvalue x' next", 'fatal: LAW_OC=*** next'),
    ('fatal: LAW_OC=$"synthetic value" next', 'fatal: LAW_OC=*** next'),
    ("fatal: LAW_OC=synthetic\\ value\\'x next", 'fatal: LAW_OC=*** next'),
    ('fatal: u=https%3A%2F%2Fy%2F%3FOC%3Dsynthetic+value&a=1', 'fatal: u=https%3A%2F%2Fy%2F%3FOC%3D***&a=1'),
    ('fatal: j=%5Cu003FOC%3Dsynthetic+value&a=1', 'fatal: j=%5Cu003FOC%3D***&a=1'),
    ('fatal: OC=\\\\\\"first\\\\\\"&OC=\\"second synthetic\\"&a=1', "fatal: OC=***"),
    ("fatal: LAW_OC='a\\'\\'' synthetic' next", "fatal: LAW_OC=***"),
    ("fatal: LAW_OC='a\\'\"'\"''\"'\"' synthetic' next", "fatal: LAW_OC=***"),
    ('fatal: OC%3D"synthetic value"&a=1', "fatal: OC%3D***&a=1"),
    ("fatal: OC='x'\"oc=\"synthetic value\" next", "fatal: OC=***"),
    ('fatal: OC%3D\'x OC="a \' synthetic" d', 'fatal: OC%3D***'),
    ('fatal: OC=\'a\'\'x OC="\' synthetic" end', 'fatal: OC=***'),
    ('fatal: OC=$\'x OC="\' synthetic" end', 'fatal: OC=***'),
    ('fatal: OC=$"x OC=\'" synthetic\' end', 'fatal: OC=***'),
    ('fatal: u%5Cu003FOC=\'x OC="\' synthetic" end', 'fatal: u%5Cu003FOC=***'),
    ('fatal: OC=\'a\'\\"x OC="\\" synthetic" end', 'fatal: OC=***'),
    ("fatal: OC='x''oc='&a synthetic' next", 'fatal: OC=***'),
    ('fatal: OC=\'x\'\\"oc=\\"&a synthetic\\" next', 'fatal: OC=***'),
    ("fatal: OC='x'\\'oc=\\'&a synthetic\\' next", 'fatal: OC=***'),
    ('fatal: OC="x oc="synthetic value" next', "fatal: OC=***"),
    ("fatal: OC='abc OC='&OC=\"a' synthetic\"&a=1", "fatal: OC=***"),
    ("fatal: LAW_OC='OC='\"'\"'\" synthetic' next", "fatal: LAW_OC=***"),
    ('fatal: OC="x OC%3D"synthetic value" next', "fatal: OC=***"),
    ('fatal: OC="x OC%253D"synthetic value" next', "fatal: OC=***"),
    ('fatal: OC%253D"synthetic value"&a=1', "fatal: OC%253D***&a=1"),
    ('fatal: OC=\\"x OC=\\"synthetic value\\" next', "fatal: OC=***"),
    ("fatal: OC=\\'x OC=\\'synthetic value\\' next", "fatal: OC=***"),
    ('fatal: u=\"https://x/?OC=abc253D\": reason', 'fatal: u=\"https://x/?OC=***\": reason'),
    ('fatal: DOC="synthetic value" next', 'fatal: DOC="synthetic value" next'),
    ('fatal: u%44OC="synthetic value" next', 'fatal: u%44OC="synthetic value" next')])
def test_quoted_oc_value_in_standard_error(monkeypatch, text, expected):
    monkeypatch.setattr(config, 'LAW_API_KEY', 'other-key')
    assert excerpt(f'{text}\n'.encode()) == f'{expected}\n'
    # The same line after a long run takes the path that reads two windows.
    result = excerpt(filler(400_000) + f'{text}\n'.encode())
    assert result.endswith(f'{expected}\n') and ('synthetic' in result) is (expected == text)


def test_redaction_failure_withholds_standard_error(monkeypatch):
    # An environment value with bytes that are not UTF-8 makes the key encoding fail.
    monkeypatch.setattr(config, 'LAW_API_KEY', 'k\udcff')
    assert excerpt(b'fatal: k\xff') == '(standard error withheld: UnicodeEncodeError)'


def fake_git(tmp_path, monkeypatch, script, shell='/bin/sh'):
    """Put a ``git`` first on PATH that runs ``script`` for any command, and return a repository folder."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'git'
    fake.write_text(f'#!{shell}\n' + script)
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    (tmp_path / 'repo').mkdir()
    return tmp_path / 'repo'


def fake_fast_import(tmp_path, monkeypatch, script, shell='/bin/sh'):
    """Start a fake fast-import that runs ``script``, for example to write a long standard error."""
    return enforcement_update.FastImport(enforcement_update.Git(fake_git(tmp_path, monkeypatch, script, shell)))


# The fake writes much less than any pipe holds before anyone reads its standard error.
LONG = ('printf "fatal: first cause https://user:t0ken@example.com/r.git\\n" >&2\n'
        'head -c 2000 /dev/zero | tr "\\000" m >&2\nprintf "\\nlast line\\n" >&2\nexit 1\n')


def test_fast_import_that_returns_no_commit_keeps_both_ends(tmp_path, monkeypatch, api_key):
    fast = fake_fast_import(tmp_path, monkeypatch, LONG)
    commit = enforcement_update.Commit('', b'a <a@b> 0 +0000', b'a <a@b> 0 +0000', b'm')
    with pytest.raises(EnforcementUpdateError,
                       match=r'^git fast-import did not return a commit \(exit code 1\): fatal') as error:
        fast.commit('refs/heads/main', commit, '0' * 40, [])
    text = str(error.value)
    assert 'fatal: first cause https://***@example.com' in text and text.endswith('last line\n')
    assert 't0ken' not in text and len(text) < 100 + BOUND
    fast.close()


def test_fast_import_failure_keeps_both_ends(tmp_path, monkeypatch, api_key):
    fast = fake_fast_import(tmp_path, monkeypatch, 'cat >/dev/null\n' + LONG)
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import failed \(exit code 1\): fatal') as error:
        fast.close()
    text = str(error.value)
    assert 'fatal: first cause https://***@example.com' in text and text.endswith('last line\n')
    assert 't0ken' not in text and len(text) < 100 + BOUND


def test_fast_import_that_failed_before_close_keeps_both_ends(tmp_path, monkeypatch, api_key):
    # The process ends with exit code 1 before ``close`` (#66).
    fast = fake_fast_import(tmp_path, monkeypatch, LONG)
    assert fast.process.wait() == 1
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import failed \(exit code 1\): fatal') as error:
        fast.close()
    text = str(error.value)
    assert 'fatal: first cause https://***@example.com' in text and text.endswith('last line\n')
    assert 't0ken' not in text and len(text) < 100 + BOUND
    fast.close()  # a second close only closes the pipes that are still open


def real_fast_import(tmp_path):
    """Return a real fast-import on a new bare repository, and the first commit of that repository."""
    repo = tmp_path / 'repo.git'
    subprocess.run(['git', 'init', '-q', '--bare', str(repo)], check=True)
    tree = subprocess.run(['git', '-C', str(repo), 'hash-object', '-t', 'tree', '-w', '--stdin'],
                          input=b'', check=True, capture_output=True).stdout.decode().strip()
    parent = subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t',
                             'commit-tree', tree, '-m', 'root'], check=True, capture_output=True).stdout.decode().strip()
    return repo, enforcement_update.FastImport(enforcement_update.Git(repo)), parent


def test_fast_import_killed_before_close_raises(tmp_path):
    # A kill (for example by the OOM killer) after the last commit leaves no reference and no
    # readable commit object, so ``close`` must not report success (#66).
    repo, fast, parent = real_fast_import(tmp_path)
    commit = enforcement_update.Commit('', b't <t@t> 0 +0000', b't <t@t> 0 +0000', b'm\n')
    sha = fast.commit('refs/heads/candidate', commit, parent, [('M', 'a.txt', b'a\n')])
    fast.process.kill()
    fast.process.wait()
    # Git writes no standard error when a signal ends it, so the status is the only cause (#68).
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import failed \(signal SIGKILL\): $'):
        fast.close()
    assert subprocess.run(['git', '-C', str(repo), 'cat-file', '-e', sha]).returncode != 0


def test_fast_import_normal_close_writes_the_reference(tmp_path):
    repo, fast, parent = real_fast_import(tmp_path)
    commit = enforcement_update.Commit('', b't <t@t> 0 +0000', b't <t@t> 0 +0000', b'm\n')
    sha = fast.commit('refs/heads/candidate', commit, parent, [('M', 'a.txt', b'a\n')])
    fast.close()
    fast.close()
    assert fast.process.returncode == 0
    assert git(repo, 'rev-parse', 'refs/heads/candidate').strip() == sha


def track_fast_imports(monkeypatch):
    """Record each ``FastImport`` that a run makes."""
    writers = []
    original = enforcement_update.FastImport.__init__

    def init(self, git):
        original(self, git)
        writers.append(self)

    monkeypatch.setattr(enforcement_update.FastImport, '__init__', init)
    return writers


def pipes_closed(fast):
    """Return whether the input, the standard error and the response stream of ``fast`` are closed."""
    return fast.reader.closed and fast.process.stdin.closed and fast.errors.closed


def track_error_files(monkeypatch):
    """Record each temporary file that a start makes for the standard error."""
    files = []
    original = tempfile.TemporaryFile

    def temporary_file(*args, **kwargs):
        files.append(original(*args, **kwargs))
        return files[-1]

    monkeypatch.setattr(enforcement_update.tempfile, 'TemporaryFile', temporary_file)
    return files


def test_dry_run_fails_when_fast_import_is_killed_before_close(root, monkeypatch):
    # Before #66 the dry run reported a new head that no repository holds.
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    writers = track_fast_imports(monkeypatch)
    original = enforcement_update.FastImport.close

    def killed_close(self):
        self.process.kill()
        self.process.wait()
        original(self)

    monkeypatch.setattr(enforcement_update.FastImport, 'close', killed_close)
    dry = options(root, 'laws', repo, cache, manifest)
    dry.dry_run = True
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import failed \(signal SIGKILL\): '):
        update(dry)
    assert repository_state(repo) == before
    assert all(pipes_closed(writer) for writer in writers)


def test_replay_error_stays_when_fast_import_also_fails(root, monkeypatch):
    # The failure that ``close`` finds after another error does not replace that error (#66).
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    writers = track_fast_imports(monkeypatch)

    def failing_rewrite(*args, **kwargs):
        writers[-1].process.kill()
        writers[-1].process.wait()
        raise EnforcementUpdateError('A date-index body has no committed source')

    monkeypatch.setattr(enforcement_update, '_rewrite', failing_rewrite)
    with pytest.raises(EnforcementUpdateError, match='^A date-index body has no committed source$'):
        update(options(root, 'laws', repo, cache, manifest))
    assert writers[-1].process.returncode
    assert pipes_closed(writers[-1])  # the ``close`` after the error still ends every pipe (#90)


def test_exit_status_names_the_code_or_the_signal():
    status = enforcement_update._exit_status
    assert status(0) == '' and status(None) == ''
    assert status(128) == ' (exit code 128)'
    assert status(-signal.SIGKILL) == ' (signal SIGKILL)' and status(-signal.SIGINT) == ' (signal SIGINT)'
    assert status(-200) == ' (signal 200)'  # no signal has this number


# The fake reads the response descriptor from its ``--cat-blob-fd`` argument. That number can be above 9,
# which only some shells take in a redirection, so these fakes run in Bash.
RESPONSE_FD = 'for a in "$@"; do case "$a" in --cat-blob-fd=*) fd=${a#*=};; esac; done\n'
COMMIT = enforcement_update.Commit('', b'a <a@b> 0 +0000', b'a <a@b> 0 +0000', b'm')


def test_fast_import_that_a_signal_ends_before_its_answer_shows_the_signal(tmp_path, monkeypatch):
    fast = fake_fast_import(tmp_path, monkeypatch, 'kill -KILL $$\n')
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import did not return a commit \(signal SIGKILL\): $'):
        fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
    fast.close()


def test_fast_import_that_closes_its_answer_before_its_exit_shows_the_signal(tmp_path, monkeypatch):
    # The end of the response stream comes before Git can report the exit status, so a check of
    # the status at once would take this exit for a kill of this run.
    fast = fake_fast_import(tmp_path, monkeypatch, RESPONSE_FD + 'eval "exec $fd>&-"\nsleep 0.5\nkill -KILL $$\n',
                            '/bin/bash')
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import did not return a commit \(signal SIGKILL\): $'):
        fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
    fast.close()


def test_fast_import_that_this_run_kills_shows_no_status(tmp_path, monkeypatch):
    # A wrong answer makes this run kill the process. That kill is not the cause, so no status shows.
    fast = fake_fast_import(tmp_path, monkeypatch, RESPONSE_FD + 'printf "not a commit\\n" >&"$fd"\nexec sleep 30\n',
                            '/bin/bash')
    with pytest.raises(EnforcementUpdateError, match='^git fast-import did not return a commit: $'):
        fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
    assert fast.process.returncode == -signal.SIGKILL
    fast.close()


def test_interrupt_during_the_exit_wait_kills_and_reaps_the_process(tmp_path, monkeypatch):
    # The fake closes its answer and stays, so ``abort`` waits for its exit; Ctrl-C ends that wait.
    fast = fake_fast_import(tmp_path, monkeypatch, RESPONSE_FD + 'eval "exec $fd>&-"\nexec sleep 30\n', '/bin/bash')
    interrupt_exit_wait(fast, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
    assert fast.process.returncode == -signal.SIGKILL  # killed and reaped, so no zombie stays
    fast.close()


@pytest.mark.parametrize('interrupt', [False, True])
def test_fast_import_that_ended_before_the_write_leaves_no_input_to_flush(tmp_path, monkeypatch, interrupt):
    # A small write stays in the input buffer, and its flush fails because the process already ended.
    # ``abort`` closes the input, so the cleanup of the object does not flush it again and warn (#79).
    # The process ends before the write, so the result does not depend on timing.
    fast = fake_fast_import(tmp_path, monkeypatch, 'exit 1\n')
    assert fast.process.wait() == 1
    if interrupt:
        # Ctrl-C ends the exit wait of ``abort`` (#68).
        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            interrupt_exit_wait(fast, patch)
            fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
        assert fast.process.returncode == 1
    else:
        with pytest.raises(EnforcementUpdateError,
                           match=r'^git fast-import did not return a commit \(exit code 1\): $'):
            fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
    # Python 3.11 and 3.12 drop the cleanup error unless in development mode, so check the input too.
    assert fast.process.stdin.closed
    fast.close()
    gc.collect()  # objects of earlier tests do not count
    unraisable = []
    monkeypatch.setattr(sys, 'unraisablehook', lambda args: unraisable.append(repr(args.exc_value)))
    del fast
    gc.collect()
    assert unraisable == []


def test_fast_import_close_closes_the_input_when_the_last_write_fails(tmp_path, monkeypatch):
    # ``close`` takes the process for running, but it ended. The input buffer is almost full, so the
    # ``done`` write flushes and fails. The input must still close (#79).
    fast = fake_fast_import(tmp_path, monkeypatch, 'exit 1\n')
    assert fast.process.wait() == 1
    stdin = fast.process.stdin
    stdin.write(b'x' * (os.fstat(stdin.fileno()).st_blksize - 1))  # stays in the buffer
    monkeypatch.setattr(fast.process, 'poll', lambda: None)
    with pytest.raises(EnforcementUpdateError, match=r'^git fast-import failed \(exit code 1\): $'):
        fast.close()
    assert stdin.closed


def interrupt_exit_wait(fast, patch, again=False):
    """Make the exit wait of ``abort`` raise ``KeyboardInterrupt``, as Ctrl-C does (#68).

    Only the first wait is interrupted, so the reap after the kill works. With ``again``, the reap wait is
    interrupted too, as a second Ctrl-C does.
    """
    original = fast.process.wait
    calls = []

    def interrupted_wait(timeout=None):
        calls.append(timeout)
        if len(calls) == 1 or again:
            raise KeyboardInterrupt
        return original(timeout)

    patch.setattr(fast.process, 'wait', interrupted_wait)


@pytest.mark.parametrize('case', ['normal', 'failed_close', 'no_commit', 'interrupt', 'second_interrupt'])
def test_fast_import_close_leaves_no_open_pipe(tmp_path, monkeypatch, case):
    # ``close`` ends every pipe of the process on each path, so the cleanup of the object does not
    # warn about an unclosed file in development mode (#90).
    if case == 'normal':
        _, fast, parent = real_fast_import(tmp_path)
        fast.commit('refs/heads/candidate', COMMIT, parent, [('M', 'a.txt', b'a\n')])
        fast.close()
    elif case == 'failed_close':
        fast = fake_fast_import(tmp_path, monkeypatch, 'cat >/dev/null\n' + LONG)
        with pytest.raises(EnforcementUpdateError, match=r'^git fast-import failed \(exit code 1\): fatal'):
            fast.close()
    else:
        fast = fake_fast_import(tmp_path, monkeypatch, LONG if case == 'no_commit' else 'exit 1\n')
        with monkeypatch.context() as patch:
            if case != 'no_commit':
                assert fast.process.wait() == 1
                # A second interrupt ends the reap wait of ``abort``, and ``close`` still closes every pipe.
                interrupt_exit_wait(fast, patch, again=case == 'second_interrupt')
                with pytest.raises(KeyboardInterrupt):
                    fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
            else:
                with pytest.raises(EnforcementUpdateError, match=r'^git fast-import did not return a commit \('):
                    fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
        fast.close()
    process = fast.process
    assert pipes_closed(fast)
    fast.close()  # a later close changes nothing
    gc.collect()  # objects of earlier tests do not count
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always', ResourceWarning)
        del fast, process
        gc.collect()
    assert [str(warning.message) for warning in caught if warning.category is ResourceWarning] == []


@pytest.mark.parametrize('case', ['no_git', 'interrupt', 'no_error_file'])
def test_fast_import_that_cannot_start_closes_both_ends(tmp_path, monkeypatch, case):
    # When the process cannot start, the caller gets no object to close. The start closes both ends of
    # the response stream and the standard error file (#113), and the original exception goes on
    # unchanged (#92).
    files = track_error_files(monkeypatch)
    ends = []
    real_pipe = os.pipe

    def pipe():
        pair = real_pipe()
        if not ends:  # the response stream; later pipes belong to ``Popen``
            ends.extend(pair)
        return pair

    monkeypatch.setattr(enforcement_update.os, 'pipe', pipe)
    (tmp_path / 'repo').mkdir()
    if case == 'no_git':
        (tmp_path / 'empty').mkdir()
        git = enforcement_update.Git(tmp_path / 'repo', env={'PATH': str(tmp_path / 'empty')})
        expected = FileNotFoundError
    elif case == 'no_error_file':
        git = enforcement_update.Git(tmp_path / 'repo')
        full = OSError(errno.ENOSPC, 'no space')

        def no_file():
            raise full

        monkeypatch.setattr(enforcement_update.tempfile, 'TemporaryFile', no_file)
        expected = OSError
    else:
        git = enforcement_update.Git(tmp_path / 'repo')
        interrupt = KeyboardInterrupt()  # Ctrl-C while the process starts (#68)

        def popen(*args, **kwargs):
            raise interrupt

        monkeypatch.setattr(enforcement_update.subprocess, 'Popen', popen)
        expected = KeyboardInterrupt
    with pytest.raises(expected) as error:
        enforcement_update.FastImport(git)
    if case == 'no_git':
        assert error.value.filename == 'git'
    else:
        assert error.value is (full if case == 'no_error_file' else interrupt)
    assert error.value.__context__ is None
    assert [file.closed for file in files] == ([] if case == 'no_error_file' else [True])
    # The traceback still holds the object, so its cleanup has not closed the response stream yet.
    assert len(ends) == 2
    for end in ends:
        with pytest.raises(OSError) as closed:
            os.fstat(end)
        assert closed.value.errno == errno.EBADF
    gc.collect()  # objects of earlier tests do not count
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always', ResourceWarning)
        interrupt = None  # the exception holds its traceback and so the object
        del error
        gc.collect()
    assert [str(warning.message) for warning in caught if warning.category is ResourceWarning] == []


def test_close_error_of_a_failed_start_keeps_the_interrupt(tmp_path, monkeypatch):
    # An error of the cleanup close does not replace Ctrl-C, and the response stream still closes (#113).
    interrupt = KeyboardInterrupt()

    def popen(*args, **kwargs):
        os.close(kwargs['stderr'].fileno())  # the cleanup close then fails with EBADF
        raise interrupt

    monkeypatch.setattr(enforcement_update.subprocess, 'Popen', popen)
    with pytest.raises(KeyboardInterrupt) as error:
        enforcement_update.FastImport(enforcement_update.Git(tmp_path))
    assert error.value is interrupt


@pytest.mark.parametrize('blocked', [False, True])
def test_folder_removal_error_keeps_the_cause(root, monkeypatch, caplog, blocked):
    # A process that this run cannot stop can still write to the run folder. An error of the removal does
    # not replace the cause, and the log names a folder that stays (#113).
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    interrupt = KeyboardInterrupt()
    real_rmtree = shutil.rmtree

    def fail(options, run_dir, *args):
        raise interrupt

    def rmtree(path, ignore_errors=False):
        if blocked and not ignore_errors:
            raise OSError(errno.ENOTEMPTY, 'injected')
        if not blocked:
            real_rmtree(path, ignore_errors)

    monkeypatch.setattr(enforcement_update, '_update_in', fail)
    monkeypatch.setattr(enforcement_update.shutil, 'rmtree', rmtree)
    with pytest.raises(KeyboardInterrupt) as error:
        update(options(root, 'laws', repo, cache, manifest))
    assert error.value is interrupt
    left = [str(path) for path in (root / 'work').glob('run-*')]
    assert len(left) == blocked and all(path in caplog.text for path in left)
    assert ('The run folder stays' in caplog.text) == blocked


# The fake keeps running, so ``close`` stays in its exit wait.
RUNNING = 'exec sleep 30\n'


def interrupt_close_step(fast, patch, step, interrupt):
    """Make one step of ``close`` raise ``interrupt``, as Ctrl-C does there (#90, #96).

    The steps are the ``done`` write, the flush when the input closes and the exit wait. Every other
    call works as before.
    """
    if step == 'wait':
        original = fast.process.wait

        def wait(timeout=None):
            if timeout is None:
                patch.setattr(fast.process, 'wait', original)
                raise interrupt
            return original(timeout)

        patch.setattr(fast.process, 'wait', wait)
        return
    real = fast.process.stdin

    def raise_interrupt(*args):
        stand_in.close = real.close  # the next close works
        raise interrupt

    stand_in = SimpleNamespace(write=real.write, close=real.close, closed=False, fileno=real.fileno)
    setattr(stand_in, {'write': 'write', 'flush': 'close'}[step], raise_interrupt)
    patch.setattr(fast.process, 'stdin', stand_in)


def stop(process):
    """End a process that a failed test left running."""
    if process.poll() is None:
        process.kill()
        process.wait()


def fill_input(fast):
    """Fill the input pipe of a process that does not read it, and leave one more byte in the buffer."""
    stdin = fast.process.stdin
    os.set_blocking(stdin.fileno(), False)
    try:
        while True:
            os.write(stdin.fileno(), b'x' * 4096)
    except BlockingIOError:
        pass
    finally:
        os.set_blocking(stdin.fileno(), True)
    stdin.write(b'x')  # a flush of this byte blocks until the process reads or ends


@pytest.mark.parametrize('step', ['write', 'flush', 'wait', 'write_full_input'])
def test_interrupt_inside_close_closes_the_pipes_and_reaps_the_process(tmp_path, monkeypatch, step):
    # Ctrl-C can come while ``close`` writes the end of the stream, flushes the input or waits for the
    # exit of a running process. The same interrupt goes on as before,
    # the pipes close (#90), and the process is killed and reaped (#96). With a full input pipe, the
    # kill must come before the input closes, because that flush blocks while the process runs.
    fast = fake_fast_import(tmp_path, monkeypatch, RUNNING)
    process, stdin = fast.process, fast.process.stdin
    if step == 'write_full_input':
        fill_input(fast)
        step = 'write'
    interrupt = KeyboardInterrupt()
    try:
        with monkeypatch.context() as patch:
            interrupt_close_step(fast, patch, step, interrupt)
            with pytest.raises(KeyboardInterrupt) as error:
                fast.close()
        assert error.value is interrupt
        assert process.returncode == -signal.SIGKILL  # killed and reaped, so no zombie stays
        assert fast.reader.closed and stdin.closed and fast.errors.closed
    finally:
        stop(process)


def test_interrupt_after_the_start_reaps_the_process(tmp_path, monkeypatch):
    # Ctrl-C can come after ``Popen`` returns, for example when the start closes its end of the response
    # stream. The same interrupt goes on, the process is killed and reaped, and no pipe stays open (#96).
    repo = fake_git(tmp_path, monkeypatch, 'exec sleep 30\n')
    files = track_error_files(monkeypatch)
    started = []

    class Recording(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    ends = []
    interrupt = KeyboardInterrupt()

    class InterruptingOs:
        def __getattr__(self, name):
            return getattr(os, name)

        def pipe(self):
            pair = os.pipe()
            ends.extend(pair)
            return pair

        def close(self, fd):
            os.close(fd)
            if fd == ends[1]:
                raise interrupt

    monkeypatch.setattr(enforcement_update.subprocess, 'Popen', Recording)
    monkeypatch.setattr(enforcement_update, 'os', InterruptingOs())
    try:
        with pytest.raises(KeyboardInterrupt) as error:
            enforcement_update.FastImport(enforcement_update.Git(repo))
        assert error.value is interrupt
        [process] = started
        assert process.returncode == -signal.SIGKILL
        assert process.stdin.closed and [file.closed for file in files] == [True]
        with pytest.raises(OSError) as closed:
            os.fstat(ends[0])  # the response stream
        assert closed.value.errno == errno.EBADF
    finally:
        for process in started:
            stop(process)


def test_ctrl_c_signal_inside_close_reaps_the_process(tmp_path, monkeypatch):
    # The condition of #96: a SIGINT handler raises while ``close`` waits for a process that is still
    # running. SIGALRM stands in for SIGINT, so only this process gets it. A garbage collection at the signal
    # can run the handler inside ``Popen.__del__``, which drops the exception, so no collection runs here (#138).
    fast = fake_fast_import(tmp_path, monkeypatch, 'cat >/dev/null\nexec sleep 30\n')
    collects = gc.isenabled()

    def handler(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGALRM, handler)
    try:
        gc.disable()
        gc.collect()  # objects of earlier tests go before the timer starts
        signal.setitimer(signal.ITIMER_REAL, 0.5)
        with pytest.raises(KeyboardInterrupt):
            fast.close()
        assert fast.process.returncode == -signal.SIGKILL  # before the cleanup below reaps it
        assert pipes_closed(fast)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        if collects:
            gc.enable()
        signal.signal(signal.SIGALRM, previous)
        stop(fast.process)


def test_reap_after_an_interrupt_in_close_has_a_time_limit(tmp_path, monkeypatch):
    # A process that the kill does not end at once, for example one that is stuck in the kernel, must
    # not hold the interrupt for longer than the limit. Its input is full and holds unsent bytes, so a
    # flush that waits would block until the process ends. The same interrupt goes on.
    fast = fake_fast_import(tmp_path, monkeypatch, RUNNING)
    process = fast.process
    fill_input(fast)
    input_fd = process.stdin.fileno()
    real_wait = process.wait
    interrupt = KeyboardInterrupt()

    def limited_wait(timeout=None):
        assert timeout is not None, 'a wait without a limit'
        return real_wait(timeout)

    monkeypatch.setattr(enforcement_update, 'EXIT_GRACE', 0.2)
    try:
        with monkeypatch.context() as patch:
            interrupt_close_step(fast, patch, 'write', interrupt)  # the flush of the full input comes later
            patch.setattr(process, 'kill', lambda: None)  # the process does not end
            patch.setattr(process, 'wait', limited_wait)
            start = time.monotonic()
            with pytest.raises(KeyboardInterrupt) as error:
                fast.close()
            elapsed = time.monotonic() - start
        assert error.value is interrupt
        assert elapsed < 10  # the fake runs for 30 seconds
        assert process.returncode is None and pipes_closed(fast)
        with pytest.raises(OSError) as closed:
            os.fstat(input_fd)  # the descriptor closed although the flush could not finish
        assert closed.value.errno == errno.EBADF
    finally:
        stop(process)


@pytest.mark.parametrize('error', [PermissionError, ChildProcessError])
def test_cleanup_error_after_an_interrupt_in_close_keeps_the_interrupt(tmp_path, monkeypatch, error):
    # A refused kill or a failed reap does not replace the interrupt, and the pipes still close (#96).
    fast = fake_fast_import(tmp_path, monkeypatch, RUNNING)
    process = fast.process
    interrupt = KeyboardInterrupt()

    def fail(*args, **kwargs):
        raise error

    try:
        with monkeypatch.context() as patch:
            interrupt_close_step(fast, patch, 'write', interrupt)
            patch.setattr(process, 'kill' if error is PermissionError else 'wait', fail)
            with pytest.raises(KeyboardInterrupt) as raised:
                fast.close()
        assert raised.value is interrupt and pipes_closed(fast)
    finally:
        stop(process)


def test_second_interrupt_during_the_reap_wait_goes_on(tmp_path, monkeypatch):
    # A second Ctrl-C during the reap wait ends that wait at once. It is not dropped, and the pipes close.
    fast = fake_fast_import(tmp_path, monkeypatch, RUNNING)
    process = fast.process
    first, second = KeyboardInterrupt(), KeyboardInterrupt()

    def interrupted_wait(timeout=None):
        raise second

    try:
        with monkeypatch.context() as patch:
            interrupt_close_step(fast, patch, 'write', first)
            patch.setattr(process, 'wait', interrupted_wait)
            with pytest.raises(KeyboardInterrupt) as raised:
                fast.close()
        assert raised.value is second and raised.value.__context__ is first
        assert pipes_closed(fast)
    finally:
        stop(process)


def test_other_error_inside_close_reaps_the_process(tmp_path, monkeypatch):
    # An error other than Ctrl-C in a step of ``close`` also kills and reaps the process, and goes on.
    fast = fake_fast_import(tmp_path, monkeypatch, RUNNING)
    process = fast.process
    failure = OSError(errno.EIO, 'write failed')
    try:
        with monkeypatch.context() as patch:
            interrupt_close_step(fast, patch, 'write', failure)
            with pytest.raises(OSError) as raised:
                fast.close()
        assert raised.value is failure
        assert process.returncode == -signal.SIGKILL and pipes_closed(fast)
    finally:
        stop(process)


# The fake closes its answer and stays with its standard error open, so ``abort`` waits for its exit.
CLOSED_ANSWER = RESPONSE_FD + 'eval "exec $fd>&-"\nexec sleep 30\n'


def limited_wait(process, interrupt=None):
    """Return a wait that fails on a call without a limit. With ``interrupt``, the first call raises it."""
    real_wait = process.wait
    calls = []

    def wait(timeout=None):
        assert timeout is not None, 'a wait without a limit'
        calls.append(timeout)
        if interrupt is not None and len(calls) == 1:
            raise interrupt
        return real_wait(timeout)

    return wait


def test_reap_after_an_interrupt_in_abort_has_a_time_limit(tmp_path, monkeypatch):
    # Ctrl-C ends the exit wait of ``abort``. A process that the kill does not end at once, for example one
    # that is stuck in the kernel, must not hold the interrupt for longer than the limit (#109). The same
    # interrupt goes on (#68).
    fast = fake_fast_import(tmp_path, monkeypatch, CLOSED_ANSWER, '/bin/bash')
    process = fast.process
    interrupt = KeyboardInterrupt()
    monkeypatch.setattr(enforcement_update, 'EXIT_GRACE', 0.2)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(process, 'kill', lambda: None)  # the process does not end
            patch.setattr(process, 'wait', limited_wait(process, interrupt))
            start = time.monotonic()
            with pytest.raises(KeyboardInterrupt) as error:
                fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
            elapsed = time.monotonic() - start
        assert error.value is interrupt
        assert elapsed < 10  # the fake runs for 30 seconds
        assert process.returncode is None and process.stdin.closed
        fast.close()
        assert pipes_closed(fast)
    finally:
        stop(process)


@pytest.mark.parametrize('answer', ['closed', 'wrong'])
def test_reap_after_a_kill_in_abort_has_a_time_limit(tmp_path, monkeypatch, answer):
    # The process stays after the grace time, or after a wrong answer. A kill that does not end it at once
    # must not block ``abort``, and its standard error, which the process still holds, is not read (#109).
    script = CLOSED_ANSWER if answer == 'closed' else (
        RESPONSE_FD + 'printf "not a commit\\n" >&"$fd"\nexec sleep 30\n')
    fast = fake_fast_import(tmp_path, monkeypatch, 'echo cause >&2\n' + script, '/bin/bash')
    process = fast.process
    monkeypatch.setattr(enforcement_update, 'EXIT_GRACE', 0.2)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(process, 'kill', lambda: None)  # the process does not end
            patch.setattr(process, 'wait', limited_wait(process))
            start = time.monotonic()
            with pytest.raises(EnforcementUpdateError, match='^git fast-import did not return a commit: $'):
                fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
            elapsed = time.monotonic() - start
        assert elapsed < 10  # the fake runs for 30 seconds
        assert process.returncode is None and process.stdin.closed
        fast.close()
        assert pipes_closed(fast)
    finally:
        stop(process)


@pytest.mark.parametrize('call, script, message, returncode', [
    ('commit', 'echo cause >&2\necho "not a commit" >&"$fd"\nexec sleep 30 2>/dev/null\n',
     'git fast-import did not return a commit: cause\n', -signal.SIGKILL),
    ('commit', 'echo cause >&2\nexit 3\n', 'git fast-import did not return a commit (exit code 3): cause\n', 3),
    ('close', 'cat >/dev/null\necho cause >&2\nexit 3\n', 'git fast-import failed (exit code 3): cause\n', 3),
    ('close', 'cat >/dev/null\n', None, 0),
], ids=['abort_kill', 'abort_exit', 'close_failure', 'close_success'])
def test_another_holder_of_the_standard_error_does_not_delay_the_end(
        tmp_path, monkeypatch, call, script, message, returncode):
    # A child of a ``git`` wrapper can hold the standard error after the wrapper ended. ``abort`` and
    # ``close`` do not wait for that child, and the message has the text that the wrapper wrote (#113).
    held = tmp_path / 'holder'
    holder = f'eval "sleep 30 </dev/null >/dev/null $fd>&- &"\necho $! >"{held}"\n'
    fast = fake_fast_import(tmp_path, monkeypatch, RESPONSE_FD + holder + script, '/bin/bash')
    try:
        start = time.monotonic()
        with pytest.raises(EnforcementUpdateError) if message else contextlib.nullcontext() as error:
            if call == 'commit':
                fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
            else:
                fast.close()
        elapsed = time.monotonic() - start
        os.kill(int(held.read_text()), 0)  # the holder still runs
        assert elapsed < 10  # the holder runs for 30 seconds
        assert message is None or str(error.value) == message
        assert fast.process.returncode == returncode
        fast.close()
        assert pipes_closed(fast)
    finally:
        stop(fast.process)
        os.kill(int(held.read_text()), signal.SIGKILL)


class RacingFile:
    """A standard error file that another holder writes to after each ``seek``. They share the offset."""

    def __init__(self, file):
        self.file = file

    def __getattr__(self, name):
        return getattr(self.file, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.file.close()

    def seek(self, *args):
        at = self.file.seek(*args)
        os.write(self.file.fileno(), b'xyz\n')
        return at


@pytest.fixture(params=['fast_import', 'update_ref'])
def git_error(request, tmp_path, monkeypatch):
    """Return a function that runs ``script`` as a Git that fails, and returns the end of the error message."""
    def run(script):
        if request.param == 'fast_import':
            fast = fake_fast_import(tmp_path, monkeypatch, 'cat >/dev/null\n' + script + 'exit 1\n')
            with pytest.raises(EnforcementUpdateError) as error:
                fast.close()
            return str(error.value).removeprefix('git fast-import failed')
        target = enforcement_update.Git(fake_git(tmp_path, monkeypatch, script + 'exit 1\n'))
        committed, sent, error = enforcement_update._transaction(target, ['start'])
        assert (committed, sent) == (False, False)
        return error

    return run


@pytest.mark.parametrize('size', [0, 400_000])
def test_write_of_another_holder_does_not_change_the_excerpt(tmp_path, monkeypatch, git_error, size):
    # Another holder of the standard error file shares its offset. Its write just before a read must not
    # cover the start of a secret, because the rest would then pass the redaction (#113, #131). Each read
    # stays in the size that the file had at the start, and a long file is read only in its two windows.
    data = b'OC=synthetic-value\n' + filler(size) + b'last line\n'
    (tmp_path / 'stderr').write_bytes(data)
    temporary_file, real_pread, reads = tempfile.TemporaryFile, os.pread, []

    def pread(fd, count, at):
        os.write(fd, b'xyz\n')  # this descriptor and the one of the holder share the offset
        reads.append((count, at))
        return real_pread(fd, count, at)

    monkeypatch.setattr(enforcement_update.tempfile, 'TemporaryFile', lambda: RacingFile(temporary_file()))
    monkeypatch.setattr(enforcement_update.os, 'pread', pread)
    error = git_error(f'cat "{tmp_path / "stderr"}" >&2\n')
    assert error == ' (exit code 1): ' + excerpt(data)
    assert error.startswith(' (exit code 1): OC=***\n') and error.endswith('last line\n')
    window = 4 * enforcement_update.STDERR_EDGE + enforcement_update.STDERR_MARGIN
    assert reads == ([(window, 0), (window, len(data) - window)] if size else [(len(data), 0)])


@pytest.mark.parametrize('size', [0, 400_000])
def test_read_that_returns_less_does_not_cut_a_secret(api_key, monkeypatch, size):
    # ``pread`` can return less than the count. A part of the key would pass the redaction (#131).
    data = b'fatal: key ' + KEY.encode() + b' refused\n' + filler(size)
    real_pread = os.pread
    with tempfile.TemporaryFile() as file:
        file.write(data)
        file.flush()
        monkeypatch.setattr(enforcement_update.os, 'pread', lambda fd, count, at: real_pread(fd, min(count, 14), at))
        assert enforcement_update._stderr_excerpt(file) == excerpt(data)
        assert excerpt(data).startswith('fatal: key *** refused\n')


def test_file_that_becomes_shorter_during_the_read_is_withheld(api_key, monkeypatch):
    # A hook can empty the file through ``>/dev/stderr`` after its size was taken (#131).
    real_pread = os.pread
    with tempfile.TemporaryFile() as file:
        file.write(b'fatal: key ' + KEY.encode() + b' refused\n')
        file.flush()

        def pread(fd, count, at):
            os.ftruncate(fd, 14)  # the file ends inside the key
            return real_pread(fd, count, at)

        monkeypatch.setattr(enforcement_update.os, 'pread', pread)
        assert enforcement_update._stderr_excerpt(file) == '(standard error withheld: EOFError)'


def test_credentials_that_another_holder_still_writes_are_hidden(tmp_path, monkeypatch):
    # Another holder can write the rest of a line after the size of the file was taken. The part in the
    # excerpt has no ``@`` yet, and it must not show the credentials (#113).
    fast = fake_fast_import(tmp_path, monkeypatch,
                            'cat >/dev/null\nprintf "fatal: https://user:t0k" >&2\nexit 3\n')
    errors = fast.errors
    real_pread = os.pread

    def pread(*args):
        os.write(errors.fileno(), b'en@example.com/r.git\n')
        return real_pread(*args)

    monkeypatch.setattr(enforcement_update.os, 'pread', pread)
    with pytest.raises(EnforcementUpdateError) as error:
        fast.close()
    assert str(error.value) == 'git fast-import failed (exit code 3): fatal: https://***'


@pytest.mark.parametrize('text, expected', [
    ('fatal: https://t0ken', 'fatal: https://***'), ('fatal: https://user:t0k', 'fatal: https://***'),
    ('fatal: https://a.example/r https://user:t0k', 'fatal: https://a.example/r https://***'),
    ('fatal: https://example.com', 'fatal: https://***'),  # it can also be a user name without its ``@``
    ('fatal: https://example.com\n', None), ('fatal: https://example.com ', None), ('fatal: https://example.com/', None),
    ('fatal: https://example.com/path', None), ('fatal: https://example.com?a', None),
    ('fatal: https://example.com#a', None), ('fatal: https://', None), ('fatal: cannot lock ref', None)])
def test_only_an_open_url_at_the_end_of_the_text_is_hidden(text, expected):
    # Text without a line break at its end keeps its cause. Only a URL that can still get an ``@`` changes (#113).
    assert excerpt(text.encode()) == (expected or text)


def test_write_through_a_second_open_does_not_cover_the_excerpt(git_error):
    # A wrapper or a hook can open ``/dev/stderr`` again. On Linux that open has its own offset, so a later
    # write through the first descriptor would cover the text and the start of a secret (#113, #131).
    error = git_error('echo A >&2\necho "OC=synthetic-value" >>/dev/stderr\nprintf xyz >&2\n')
    assert error == ' (exit code 1): A\nOC=***\nxyz'


@pytest.mark.parametrize('call', ['commit', 'close'])
def test_read_error_of_the_standard_error_file_keeps_the_failure(tmp_path, monkeypatch, call):
    # The file can be on a disk that fails. The message then has the fixed text, as for a redaction error,
    # and the error type stays (#113).
    fast = fake_fast_import(tmp_path, monkeypatch, 'echo cause >&2\nexit 3\n')

    def pread(*args):
        raise OSError(errno.EIO, 'injected')

    monkeypatch.setattr(enforcement_update.os, 'pread', pread)
    with pytest.raises(EnforcementUpdateError, match=r'\(exit code 3\): \(standard error withheld: OSError\)$'):
        if call == 'commit':
            fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
        else:
            assert fast.process.wait() == 3
            fast.close()
    fast.close()
    assert pipes_closed(fast)


def test_read_error_of_the_transaction_error_file_keeps_the_result(tmp_path, monkeypatch):
    # The caller still needs the result of the transaction for its cleanup of the pack files (#131).
    target = enforcement_update.Git(fake_git(tmp_path, monkeypatch, 'echo cause >&2\nexit 3\n'))

    def pread(*args):
        raise OSError(errno.EIO, 'injected')

    monkeypatch.setattr(enforcement_update.os, 'pread', pread)
    assert enforcement_update._transaction(target, ['start']) == \
        (False, False, ' (exit code 3): (standard error withheld: OSError)')


def test_standard_error_above_the_pipe_size_does_not_stop_the_answer(tmp_path, monkeypatch):
    # Nobody reads the standard error before the end, so a full pipe would stop the process before its
    # answer, and ``commit`` would wait without end (#113).
    fast = fake_fast_import(tmp_path, monkeypatch, RESPONSE_FD + 'head -c 2000000 /dev/zero >&2\n'
                            f'echo {"a" * 40} >&"$fd"\ncat >/dev/null\n', '/bin/bash')

    def handler(signum, frame):
        raise TimeoutError('no answer')

    previous = signal.signal(signal.SIGALRM, handler)
    try:
        signal.alarm(20)
        assert fast.commit('refs/heads/main', COMMIT, '0' * 40, []) == 'a' * 40
        fast.close()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        stop(fast.process)


def test_cleanup_error_after_an_interrupt_in_abort_keeps_the_interrupt(tmp_path, monkeypatch):
    # A refused kill after Ctrl-C ends the exit wait of ``abort`` does not replace the interrupt (#96, #109).
    fast = fake_fast_import(tmp_path, monkeypatch, CLOSED_ANSWER, '/bin/bash')
    process = fast.process
    interrupt = KeyboardInterrupt()

    def refuse():
        raise PermissionError

    try:
        with monkeypatch.context() as patch:
            patch.setattr(process, 'kill', refuse)
            patch.setattr(process, 'wait', limited_wait(process, interrupt))
            with pytest.raises(KeyboardInterrupt) as raised:
                fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
        assert raised.value is interrupt and process.stdin.closed
        fast.close()
        assert pipes_closed(fast)
    finally:
        stop(process)


def test_interrupt_in_the_timeout_handler_of_abort_kills_and_reaps(tmp_path, monkeypatch):
    # Ctrl-C can come after the grace wait ends with ``TimeoutExpired``, before the kill. The process must
    # still be killed and reaped, and the same interrupt goes on (#109).
    fast = fake_fast_import(tmp_path, monkeypatch, RESPONSE_FD + 'printf "not a commit\\n" >&"$fd"\nexec sleep 30\n',
                            '/bin/bash')
    process = fast.process
    lines, first = inspect.getsourcelines(enforcement_update.FastImport.abort)
    [handler] = [first + offset + 1 for offset, text in enumerate(lines)
                 if text.strip() == 'except subprocess.TimeoutExpired:']
    code = enforcement_update.FastImport.abort.__code__
    interrupt = KeyboardInterrupt()
    fired = []

    def local(frame, event, arg):
        if event == 'line' and frame.f_lineno == handler and not fired:
            fired.append(handler)
            raise interrupt
        return local

    try:
        sys.settrace(lambda frame, event, arg: local if frame.f_code is code else None)
        try:
            with pytest.raises(KeyboardInterrupt) as raised:
                fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
        finally:
            sys.settrace(None)
        assert fired == [handler] and raised.value is interrupt
        assert process.returncode == -signal.SIGKILL and process.stdin.closed
        fast.close()
        assert pipes_closed(fast)
    finally:
        stop(process)


def test_close_closes_an_input_that_abort_left_open(tmp_path, monkeypatch):
    # The first Ctrl-C ends the exit wait of ``abort``, and a second one ends the input close of its
    # cleanup. The input stays open, so the last step of ``close`` closes it (#90, #109).
    fast = fake_fast_import(tmp_path, monkeypatch, CLOSED_ANSWER, '/bin/bash')
    process = fast.process
    stdin = process.stdin
    first, second = KeyboardInterrupt(), KeyboardInterrupt()

    class Input:
        """The input of the process, with a first ``close`` that Ctrl-C ends before it starts."""
        closes = 0
        closed = property(lambda self: stdin.closed)

        def __getattr__(self, name):
            return getattr(stdin, name)

        def close(self):
            Input.closes += 1
            if Input.closes == 1:
                raise second
            stdin.close()

    try:
        with monkeypatch.context() as patch:
            patch.setattr(process, 'stdin', Input())
            patch.setattr(process, 'wait', limited_wait(process, first))
            with pytest.raises(KeyboardInterrupt) as raised:
                fast.commit('refs/heads/main', COMMIT, '0' * 40, [])
            assert raised.value is second and raised.value.__context__ is first
            assert not stdin.closed
            fast.close()
        assert stdin.closed
    finally:
        stop(process)


def test_interrupt_in_the_last_close_of_replay_reaps_fast_import(root, monkeypatch):
    # The ``close`` at the end of replay waits for the pack. Ctrl-C there ends the run with the same
    # interrupt, and no fast-import process stays (#96).
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    writers = track_fast_imports(monkeypatch)
    interrupt = KeyboardInterrupt()
    original = enforcement_update.FastImport.close

    def interrupted_close(self):
        with monkeypatch.context() as patch:
            interrupt_close_step(self, patch, 'wait', interrupt)
            original(self)

    monkeypatch.setattr(enforcement_update.FastImport, 'close', interrupted_close)
    before = repository_state(repo)
    with pytest.raises(KeyboardInterrupt) as error:
        update(options(root, 'laws', repo, cache, manifest))
    assert error.value is interrupt
    assert writers and all(writer.process.returncode is not None and pipes_closed(writer) for writer in writers)
    assert repository_state(repo) == before


@pytest.mark.parametrize('script, expected', [
    ('kill -KILL $$\n', ' (signal SIGKILL): '),
    ('printf "fatal: cannot lock ref\\n" >&2\nexit 128\n', ' (exit code 128): fatal: cannot lock ref\n'),
])
def test_reference_transaction_failure_shows_the_exit_status(tmp_path, monkeypatch, script, expected):
    target = enforcement_update.Git(fake_git(tmp_path, monkeypatch, script))
    command = f'update refs/heads/main {"1" * 40} {"0" * 40}'
    assert enforcement_update._transaction(target, [command]) == (False, False, expected)


# A run that starts with SIGINT ignored passes that to the fake, so the fake ends itself with other signals.
@pytest.mark.parametrize('name', ['SIGTERM', 'SIGKILL'])
def test_git_command_that_a_signal_ends_shows_the_signal(tmp_path, monkeypatch, name):
    git = enforcement_update.Git(fake_git(tmp_path, monkeypatch, f'kill -{name[3:]} $$\n'))
    with pytest.raises(EnforcementUpdateError, match=rf'^Git command failed: git cat-file \(signal {name}\): $'):
        git.run('cat-file', '-t', 'HEAD')


def test_git_command_failure_shows_the_exit_code_and_hides_secrets(tmp_path, monkeypatch, api_key):
    script = f"printf 'fatal: secret {KEY} OC=other-key\\n' >&2\n" + LONG
    git = enforcement_update.Git(fake_git(tmp_path, monkeypatch, script))
    with pytest.raises(EnforcementUpdateError) as error:
        git.run('repack', '-q', '-a', '-d', '-l')
    text = str(error.value)
    assert text.startswith('Git command failed: git repack (exit code 1): fatal: secret *** OC=***\n'
                           'fatal: first cause https://***@example.com/r.git\n')
    assert text.endswith('last line\n') and len(text) < 100 + BOUND
    assert not any(secret in text for secret in ('k3y', 'other-key', 't0ken'))


def test_failed_git_command_shows_its_standard_error(tmp_path):
    repo = tmp_path / 'repo.git'
    subprocess.run(['git', 'init', '-q', '--bare', str(repo)], check=True)
    with pytest.raises(EnforcementUpdateError,
                       match=r'^Git command failed: git rev-parse \(exit code 128\): fatal: '):
        enforcement_update.Git(repo).run('rev-parse', '--verify', 'refs/heads/absent')



# Reference lookups (#80). Only exit code 2 of ``show-ref --exists`` means a missing reference.

@pytest.mark.parametrize('script, status', [
    # A broken packed-refs file gives 128, and Git before 2.43 does not know --exists and gives 129.
    ('printf "fatal: bad packed-refs\\n" >&2\nexit 128\n', r' \(exit code 128\): fatal: bad packed-refs\n$'),
    ('printf "error: unknown option exists\\n" >&2\nexit 129\n', r' \(exit code 129\): error: unknown option exists\n$'),
])
def test_reference_lookup_with_another_exit_code_is_not_a_missing_reference(tmp_path, monkeypatch, script, status):
    git = enforcement_update.Git(fake_git(tmp_path, monkeypatch, script))
    with pytest.raises(EnforcementUpdateError, match=r'^Git command failed: git show-ref' + status):
        git.ref(enforcement_update.MAIN)


@pytest.mark.parametrize('name', ['SIGTERM', 'SIGKILL'])
def test_reference_lookup_that_a_signal_ends_is_not_a_missing_reference(tmp_path, monkeypatch, name):
    git = enforcement_update.Git(fake_git(tmp_path, monkeypatch, f'kill -{name[3:]} $$\n'))
    with pytest.raises(EnforcementUpdateError, match=rf'^Git command failed: git show-ref \(signal {name}\): $'):
        git.ref(enforcement_update.MAIN)


def test_hash_read_that_a_signal_ends_after_the_lookup_is_not_a_missing_reference(tmp_path, monkeypatch):
    script = 'case "$*" in *--exists*) exit 0;; esac\nkill -KILL $$\n'
    git = enforcement_update.Git(fake_git(tmp_path, monkeypatch, script))
    with pytest.raises(EnforcementUpdateError, match=r'^Git command failed: git show-ref \(signal SIGKILL\): $'):
        git.ref(enforcement_update.MAIN)


def test_reference_lookup_failure_hides_secrets(tmp_path, monkeypatch, api_key):
    script = f"printf 'error: secret {KEY} OC=other-key\\n' >&2\n" + LONG
    git = enforcement_update.Git(fake_git(tmp_path, monkeypatch, script))
    with pytest.raises(EnforcementUpdateError) as error:
        git.ref(enforcement_update.STATE_REF)
    text = str(error.value)
    assert text.startswith('Git command failed: git show-ref (exit code 1): error: secret *** OC=***\n'
                           'fatal: first cause https://***@example.com/r.git\n')
    assert text.endswith('last line\n') and len(text) < 100 + BOUND
    assert not any(secret in text for secret in ('k3y', 'other-key', 't0ken'))


def test_reference_lookup_tells_a_missing_reference_from_a_broken_one(tmp_path):
    repo = tmp_path / 'repo.git'
    subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(repo)], check=True)
    target = enforcement_update.Git(repo)
    assert target.ref(enforcement_update.MAIN) is None
    assert target.ref(enforcement_update.STATE_REF) is None
    tree = target.run('mktree', input=b'').decode().strip()  # the empty tree
    commit = target.text('-c', 'user.name=a', '-c', 'user.email=a@b', 'commit-tree', '-m', 'x', tree)
    target.run('update-ref', enforcement_update.MAIN, commit)
    assert target.ref(enforcement_update.MAIN) == commit
    broken = repo / enforcement_update.STATE_REF
    broken.parent.mkdir(parents=True)
    broken.write_text('not an object name\n')
    with pytest.raises(EnforcementUpdateError,
                       match=r'^Git command failed: git show-ref \(exit code 1\): error: failed to look up reference'):
        target.ref(enforcement_update.STATE_REF)
    if os.geteuid() != 0:  # root reads a file without read permission
        broken.write_text(commit + '\n')
        broken.chmod(0)
        try:
            with pytest.raises(EnforcementUpdateError, match=r'^Git command failed: git show-ref \(exit code 1\): '):
                target.ref(enforcement_update.STATE_REF)
        finally:
            broken.chmod(0o644)
        assert target.ref(enforcement_update.STATE_REF) == commit


def git_that_kills(tmp_path, monkeypatch, reference):
    """Put a ``git`` first on PATH that a signal ends when it looks up ``reference``; other commands run Git."""
    real = shutil.which('git')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'git'
    fake.write_text(f'#!/bin/sh\ncase " $* " in *" show-ref "*" {reference} "*) kill -KILL $$;; esac\n'
                    f'exec "{real}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')


@pytest.mark.parametrize('reference', [enforcement_update.MAIN, enforcement_update.STATE_REF])
def test_update_refuses_with_the_signal_of_a_reference_lookup(root, monkeypatch, reference):
    # Before #80, a killed main lookup refused with "has no main branch", and a killed state lookup
    # read as no state, so this run adopted the baseline.
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    git_that_kills(root, monkeypatch, reference)
    refused(root, 'laws', repo, cache, r'^Git command failed: git show-ref \(signal SIGKILL\): $', manifest)


# The candidate repository (#78). Its ``git init`` failure refuses like any other Git command.

def git_that_fails_init(tmp_path, monkeypatch, script):
    """Put a ``git`` first on PATH that runs ``script`` for the ``git init`` of the candidate; other commands run Git."""
    real = shutil.which('git')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake = bin_dir / 'git'
    fake.write_text(f'#!/bin/sh\ncase "$1 $*" in "init "*/candidate.git)\n{script};;\nesac\nexec "{real}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')


INIT_FAILS = f"printf 'fatal: secret {KEY} OC=other-key\\n' >&2\n" + LONG.replace('exit 1', 'exit 128')


def test_update_refuses_when_the_candidate_init_fails(root, monkeypatch, api_key):
    # Before #78, CalledProcessError left the run with a traceback that showed no standard error.
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    git_that_fails_init(root, monkeypatch, INIT_FAILS)
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError) as error:
        update(options(root, 'laws', repo, cache, manifest))
    text = str(error.value)
    assert text.startswith('Git command failed: git init (exit code 128): fatal: secret *** OC=***\n'
                           'fatal: first cause https://***@example.com/r.git\n')
    assert text.endswith('last line\n') and len(text) < 100 + BOUND
    assert not any(secret in text for secret in ('k3y', 'other-key', 't0ken'))
    assert 'candidate.git' not in text
    assert repository_state(repo) == before
    assert not list((root / 'work').glob('run-*'))


def test_update_refuses_when_a_signal_ends_the_candidate_init(root, monkeypatch):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    git_that_fails_init(root, monkeypatch, 'kill -KILL $$\n')
    refused(root, 'laws', repo, cache, r'^Git command failed: git init \(signal SIGKILL\): $', manifest)


def test_candidate_init_with_a_relative_run_folder(root, monkeypatch):
    # Python 3.11 ``mkdtemp`` returns a relative path for a relative work folder. Git runs in the run
    # folder, so a relative candidate path would name a nested folder (#78 verdict).
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    monkeypatch.chdir(root)
    real = enforcement_update.tempfile.mkdtemp
    monkeypatch.setattr(enforcement_update.tempfile, 'mkdtemp',
                        lambda *args, **kwargs: os.path.relpath(real(*args, **kwargs)))
    adopt = options(root, 'laws', repo, cache, manifest)
    adopt.work_dir = Path('work')
    stats = update(adopt)
    assert stats['head'] == git(repo, 'rev-parse', 'refs/heads/main').strip()
    assert git(repo, 'rev-parse', enforcement_update.STATE_REF)
    assert not list((root / 'work').glob('run-*'))


def test_main_ends_a_failed_candidate_init_with_the_refusal(root, monkeypatch, api_key):
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    git_that_fails_init(root, monkeypatch, INIT_FAILS)
    binary, digest = compiler('laws')
    with pytest.raises(SystemExit) as error:
        enforcement_update.main(['--corpus', 'laws', '--repo', str(repo), '--cache', str(cache),
                                 '--compiler', str(binary), '--compiler-sha256', digest,
                                 '--compiler-attachments', 'off', '--work-dir', str(root / 'work'),
                                 '--compiler-manifest', str(manifest)])
    text = error.value.code
    assert isinstance(text, str)
    assert text.startswith('Effective-date update refused: Git command failed: git init (exit code 128): '
                           'fatal: secret *** OC=***\n')
    assert str(root) not in text and not any(secret in text for secret in ('k3y', 'other-key', 't0ken'))


def test_compiler_subset_build_without_main_refuses(tmp_path):
    options = fake_compiler(tmp_path, 'git init -q --bare "$3"\n')
    (tmp_path / 'run').mkdir()
    with pytest.raises(EnforcementUpdateError, match='^Compiler subset build has no main branch$'):
        enforcement_update.compile_subset(options, {}, tmp_path / 'run')


def fake_compiler(tmp_path, script, corpus='admrules'):
    """Return options for ``compile_subset`` whose compiler is a shell script that runs ``script``."""
    compiler = tmp_path / 'compiler'
    compiler.write_text('#!/bin/sh\n' + script)
    compiler.chmod(0o755)
    (tmp_path / 'cache').mkdir()
    source = tmp_path / 'cache' / '1.xml'
    source.write_bytes(b'<x/>')
    return SimpleNamespace(corpus=corpus, cache=tmp_path / 'cache', compiler=compiler, llm_ledger=None,
                           attachments_dir=None, sources={'1.xml': source})


@pytest.mark.parametrize('name', ['SIGTERM', 'SIGKILL'])
def test_compiler_subset_build_that_a_signal_ends_shows_the_signal(tmp_path, name):
    options = fake_compiler(tmp_path, f'kill -{name[3:]} $$\n')
    (tmp_path / 'run').mkdir()
    with pytest.raises(EnforcementUpdateError, match=rf'^Compiler subset build failed \(signal {name}\): $'):
        enforcement_update.compile_subset(options, {}, tmp_path / 'run')


def test_compiler_subset_build_failure_shows_the_exit_code_and_hides_secrets(tmp_path, api_key):
    script = f"printf 'panic: secret {KEY} OC=other-key\\n' >&2\n" + LONG.replace('exit 1', 'exit 101')
    options = fake_compiler(tmp_path, script)
    (tmp_path / 'run').mkdir()
    with pytest.raises(EnforcementUpdateError) as error:
        enforcement_update.compile_subset(options, {}, tmp_path / 'run')
    text = str(error.value)
    assert text.startswith('Compiler subset build failed (exit code 101): panic: secret *** OC=***\n'
                           'fatal: first cause https://***@example.com/r.git\n')
    assert text.endswith('last line\n') and len(text) < 100 + BOUND
    assert not any(secret in text for secret in ('k3y', 'other-key', 't0ken'))
    # The file keeps the raw standard error until the run folder goes.
    assert KEY.encode() in (tmp_path / 'run' / 'compiler.stderr').read_bytes()


def test_law_history_check_shows_the_cause_of_the_compiler_failure(tmp_path):
    # The excerpt shows after a signal too, and the wrapper keeps it.
    options = fake_compiler(tmp_path, "printf 'cause\\n' >&2\nkill -KILL $$\n", 'laws')
    (tmp_path / 'run').mkdir()
    base = SimpleNamespace(sources={'1.xml': None})
    with pytest.raises(EnforcementUpdateError, match=r'^The compiler refuses the law history cache: '
                                                     r'Compiler subset build failed \(signal SIGKILL\): cause\n$'):
        enforcement_update._check_history(options, base, tmp_path / 'run')


def test_reference_transaction_that_cannot_start_git_keeps_the_separator(tmp_path, monkeypatch):
    (tmp_path / 'empty').mkdir()
    monkeypatch.setenv('PATH', str(tmp_path / 'empty'))
    (tmp_path / 'repo').mkdir()
    committed, sent, error = enforcement_update._transaction(enforcement_update.Git(tmp_path / 'repo'), ['start'])
    assert (committed, sent) == (False, False) and error.startswith(': cannot start git: ')


@pytest.mark.parametrize('raised', [None, KeyboardInterrupt(), ValueError('injected')],
                         ids=['no_git', 'interrupt', 'value_error'])
def test_reference_transaction_that_cannot_start_closes_the_error_file(tmp_path, monkeypatch, raised):
    # The start closes the standard error file for every ``Popen`` exception (#104). A missing git is
    # a result. Any other exception, for example Ctrl-C (#68), goes on unchanged.
    files = []  # keeps the file, so the garbage collector does not close it
    temporary_file = enforcement_update.tempfile.TemporaryFile
    monkeypatch.setattr(enforcement_update.tempfile, 'TemporaryFile',
                        lambda: files.append(temporary_file()) or files[-1])
    (tmp_path / 'empty').mkdir()
    (tmp_path / 'repo').mkdir()
    target = enforcement_update.Git(tmp_path / 'repo', env={'PATH': str(tmp_path / 'empty')})
    if raised is None:
        committed, sent, error = enforcement_update._transaction(target, ['start'])
        assert (committed, sent) == (False, False) and error.startswith(': cannot start git: ')
    else:
        def popen(*args, **kwargs):
            raise raised

        monkeypatch.setattr(enforcement_update.subprocess, 'Popen', popen)
        with pytest.raises(type(raised)) as error:
            enforcement_update._transaction(target, ['start'])
        assert error.value is raised
    assert [file.closed for file in files] == [True]


def test_reference_transaction_start_close_error_keeps_the_interrupt(tmp_path, monkeypatch):
    # An error of the cleanup close does not turn Ctrl-C into the "cannot start git" result (#104).
    interrupt = KeyboardInterrupt()

    def popen(*args, **kwargs):
        os.close(kwargs['stderr'].fileno())  # the cleanup close then fails with EBADF
        raise interrupt

    monkeypatch.setattr(enforcement_update.subprocess, 'Popen', popen)
    with pytest.raises(KeyboardInterrupt) as error:
        enforcement_update._transaction(enforcement_update.Git(tmp_path), ['start'])
    assert error.value is interrupt


def test_reference_transaction_without_an_error_file_is_a_start_failure(tmp_path, monkeypatch):
    # The temporary folder can be full or read-only. The result is the same as for a missing git.
    def temporary_file():
        raise OSError(errno.ENOSPC, 'injected')

    monkeypatch.setattr(enforcement_update.tempfile, 'TemporaryFile', temporary_file)
    result = enforcement_update._transaction(enforcement_update.Git(tmp_path), ['start'])
    assert result == (False, False, f': cannot start git: [Errno {errno.ENOSPC}] injected')


# The child takes the default Python handler, as a terminal run has. A run that starts with SIGINT
# ignored, for example from a shell without job control, would ignore it in Git too.
INTERRUPTED_RUN = r'''
import signal, sys, time
signal.signal(signal.SIGINT, signal.default_int_handler)
from core import enforcement_update as eu
original = eu.FastImport.commit

def commit(self, *args):
    sha = original(self, *args)
    print("committed", flush=True)
    time.sleep(60)  # the parent sends SIGINT here
    return sha

eu.FastImport.commit = commit
eu.main(sys.argv[1:])
'''


def test_ctrl_c_during_replay_ends_the_run_as_an_interrupt(root):
    # Decision of #68: a SIGINT to the process group, as a terminal Ctrl-C sends, stops the run with
    # KeyboardInterrupt. The fast-import failure that the same signal causes does not replace it.
    repo, manifest, cache = baseline(root, 'laws', LAWS)
    add(cache, 'laws', LAW_CASES['insert_before_future_commit'])
    binary, digest = compiler('laws')
    before = repository_state(repo)
    process = subprocess.Popen(
        [sys.executable, '-c', INTERRUPTED_RUN, '--corpus', 'laws', '--repo', str(repo), '--cache', str(cache),
         '--compiler', str(binary), '--compiler-sha256', digest, '--compiler-attachments', 'off',
         '--work-dir', str(root / 'work'), '--compiler-manifest', str(manifest)],
        cwd=Path(__file__).resolve().parents[2], start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        # A run that stops before its first replay commit fails here instead of at the outer timeout.
        assert select.select([process.stdout], [], [], 300)[0], 'the run wrote no replay commit'
        assert process.stdout.readline() == b'committed\n'
        os.killpg(process.pid, signal.SIGINT)
        _, err = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    text = err.decode(errors='replace')
    assert process.returncode == -signal.SIGINT, text
    assert text.rstrip().endswith('KeyboardInterrupt') and 'refused' not in text
    assert repository_state(repo) == before
    # No process of the run, fast-import included, stays.
    deadline = time.monotonic() + 10
    while True:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, 'a process of the interrupted run stays'
        time.sleep(0.05)
