"""Compare attachment-rendering incremental effective-date updates with real full compiler builds (#22)."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from core import attachments as cache_records
from core import enforcement_update
from core.enforcement_update import EnforcementUpdateError, update

from .test_enforcement_update import add, cache_dir, compiler, git, history_log, options, repository_state, root  # noqa: F401


def link(key):
    return f'https://www.law.go.kr/LSW/flDownload.do?flSeq={key}'


def units(keys):
    """Return 별표 units. A key ``None`` gives a link error."""
    return ''.join(
        f'<별표단위><별표번호>{number:04d}</별표번호><별표가지번호>00</별표가지번호><별표구분>별표</별표구분>'
        f'<별표제목>표 {number}</별표제목><별표서식파일링크>{link(key) if key else "없음"}</별표서식파일링크></별표단위>'
        for number, key in enumerate(keys, 1))


def law(lid, name, mst, pdate, edate, body, keys):
    return (f'<법령><기본정보><법령ID>{lid}</법령ID><공포일자>{pdate}</공포일자><공포번호>{mst}</공포번호>'
            f'<법종구분>법률</법종구분><법령명_한글>{name}</법령명_한글><시행일자>{edate}</시행일자>'
            f'<제개정구분명>일부개정</제개정구분명></기본정보>'
            f'<조문><조문단위><조문번호>1</조문번호><조문내용>{body}</조문내용></조문단위></조문>'
            f'<별표>{units(keys)}</별표></법령>').encode()


def rule(rid, serial, name, idate, edate, body, keys):
    return (f'<AdmRulService><행정규칙ID>{rid}</행정규칙ID><행정규칙일련번호>{serial}</행정규칙일련번호>'
            f'<행정규칙명>{name}</행정규칙명><행정규칙종류>고시</행정규칙종류><소관부처명>행정안전부</소관부처명>'
            f'<발령번호>제{serial}호</발령번호><발령일자>{idate}</발령일자><시행일자>{edate}</시행일자>'
            f'<제개정구분명>일부개정</제개정구분명><현행연혁구분>연혁</현행연혁구분>'
            f'<조문내용>{body}</조문내용><별표>{units(keys)}</별표><부칙><부칙공포일자>{idate}</부칙공포일자><부칙공포번호>1</부칙공포번호><부칙내용>부칙 &lt;제{serial}호&gt;</부칙내용></부칙></AdmRulService>').encode()


SOURCES = {
    'laws': {
        '501': law('000001', '가법', '501', '20200101', '20200201', '가 본문1', ['1001', '1002', None]),
        '502': law('000001', '가법', '502', '20210101', '20270101', '가 본문2', ['1003', '1001']),
        '601': law('000002', '나법', '601', '20200115', '20200301', '나 본문1', ['2001']),
        '701': law('000003', '다법', '701', '20261205', '20261206', '다 본문1', []),
    },
    'admrules': {
        '1001': rule('R1', '1001', '가 지침', '20200101', '20200201', '가 지침 본문1', ['1001', '1002', None]),
        '1003': rule('R1', '1003', '가 지침', '20210101', '20270101', '가 지침 본문3', ['1003', '1001']),
        '2001': rule('R2', '2001', '나 지침', '20200115', '20200301', '나 지침 본문1', ['2001']),
    },
}
# A new revision before the future revision of 가: it shares the key 1001 with published revisions.
NEW = {
    'laws': {'503': law('000001', '가법', '503', '20261201', '20261215', '가 본문3', ['3001', '1001'])},
    'admrules': {'1004': rule('R1', '1004', '가 지침', '20261201', '20261215', '가 지침 본문4', ['3001', '1001'])},
}
# The keys of each identity in SOURCES: 가 holds 1001, 1002 and 1003; 나 holds 2001.
PUBLISHED_KEY = {'laws': '1003', 'admrules': '1003'}


def converted(store, key, text='변환 본문', source=None, converter='kordoc 1.0.0'):
    """Write a fetched and converted key as the pipeline does."""
    directory = cache_records.key_dir(store, key)
    directory.mkdir(parents=True, exist_ok=True)
    source = source or f'%PDF {key}'.encode()
    meta = {'schema': 1, 'key': key, 'url': cache_records.download_url(key), 'status': 'ok',
            'fetched_at': '2026-12-01T00:00:00Z', 'attempts': 1, 'sha256': hashlib.sha256(source).hexdigest(),
            'size': len(source), 'format': 'pdf'}
    (directory / 'file.bin').write_bytes(source)
    (directory / 'meta.json').write_bytes(cache_records.dump_record(meta))
    markdown = f'#### {text} {key}\n'.encode()
    (directory / 'converted.md').write_bytes(markdown)
    (directory / 'convert.json').write_bytes(cache_records.dump_record({
        'schema': 1, 'status': 'ok', 'source_sha256': meta['sha256'], 'converter': converter,
        'sha256': hashlib.sha256(markdown).hexdigest(), 'size': len(markdown)}))


def fetch_failed(store, key, fetched_at='2026-12-01T00:00:00Z', attempts=3):
    directory = cache_records.key_dir(store, key)
    directory.mkdir(parents=True, exist_ok=True)
    for name in ('file.bin', 'convert.json', 'converted.md'):
        (directory / name).unlink(missing_ok=True)
    (directory / 'meta.json').write_bytes(cache_records.dump_record({
        'schema': 1, 'key': key, 'url': cache_records.download_url(key), 'status': 'failed',
        'fetched_at': fetched_at, 'attempts': attempts, 'reason': 'http_404', 'http_status': 404}))


def attachment_store(root):
    store = root / 'attachments'
    store.mkdir(exist_ok=True)
    for key in ('1001', '1003', '2001', '3001'):
        converted(store, key)
    fetch_failed(store, '1002')
    return store


def build(root, corpus, sources, store, attached=True):
    root.mkdir(parents=True)
    cache = cache_dir(root, corpus, sources)
    binary, _ = compiler(corpus)
    output, manifest = root / 'out.git', root / 'manifest.json'
    command = [str(binary), str(cache), '-o', str(output), '--manifest', str(manifest), '--commit-date-basis', 'enforcement']
    if attached:
        command += ['--attachments-dir', str(store)]
    result = subprocess.run(command, capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    return output, manifest, cache


def on(root, corpus, repo, cache, store, manifest=None):
    run = options(root, corpus, repo, cache, manifest)
    run.compiler_attachments, run.attachments_dir = 'on', store
    return run


def adopted(root, corpus, store=None, attached=True):
    store = store or attachment_store(root)
    output, manifest, cache = build(root / 'base', corpus, SOURCES[corpus], store, attached)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    return repo, manifest, cache, store


def date_index(repo):
    return git(repo, 'ls-tree', '-r', 'refs/heads/main', '--', '.legalize/date-index')


def assert_same_as_full(root, corpus, repo, sources, store, name):
    expected, _, _ = build(root / name, corpus, sources, store)
    assert git(repo, 'rev-parse', 'refs/heads/main') == git(expected, 'rev-parse', 'refs/heads/main')
    # One line per commit: the date groups and their trees.
    assert history_log(repo) == history_log(expected)
    assert date_index(repo) == date_index(expected)


def refused(root, corpus, repo, cache, store, message):
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match=message):
        update(on(root, corpus, repo, cache, store))
    assert repository_state(repo) == before
    assert not list((root / 'work').glob('run-*'))


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_attachment_baseline_incremental_equals_full_build(root, corpus):
    repo, manifest, cache, store = adopted(root, corpus)
    stats = update(on(root, corpus, repo, cache, store, manifest))
    # Adoption checks every identity with an attachment key with the compiler.
    assert stats['checked_attachment_identities'] == 2
    assert json.loads(git(repo, 'cat-file', 'blob', enforcement_update.STATE_REF))['attachments'] == 'on'
    old = git(repo, 'rev-parse', 'refs/heads/main').strip()
    add(cache, corpus, NEW[corpus])
    stats = update(on(root, corpus, repo, cache, store))
    assert stats['new_sources'] == 1 and stats['checked_attachment_identities'] == 0
    assert git(repo, 'rev-parse', enforcement_update.PREVIOUS_PREFIX + old).strip() == old
    assert_same_as_full(root, corpus, repo, {**SOURCES[corpus], **NEW[corpus]}, store, 'full')
    path = 'kr/가법/법률.md' if corpus == 'laws' else None
    if path:
        text = git(repo, 'log', '-p', 'refs/heads/main', '--', path)
        assert "원문키: '3001'" in text and '#### 변환 본문 3001' in text
    # The next run checks the rebuilt identity again, then the memo keeps it.
    head = git(repo, 'rev-parse', 'refs/heads/main')
    assert update(on(root, corpus, repo, cache, store))['checked_attachment_identities'] == 1
    assert update(on(root, corpus, repo, cache, store))['checked_attachment_identities'] == 0
    assert git(repo, 'rev-parse', 'refs/heads/main') == head


def change_converted_text(store, key):
    converted(store, key, text='다른 변환 본문')


def refetch_new_original(store, key):
    converted(store, key, source=b'%PDF new bytes')


def refetch_without_conversion(store, key):
    converted(store, key, source=b'%PDF new bytes')
    for name in ('convert.json', 'converted.md'):
        (cache_records.key_dir(store, key) / name).unlink()


def failed_key_succeeds(store, key):
    converted(store, '1002')


def damaged_record(store, key):
    (cache_records.key_dir(store, key) / 'meta.json').write_text('{"schema": 1')


def removed_key(store, key):
    shutil.rmtree(cache_records.key_dir(store, key))


@pytest.mark.parametrize('change', [change_converted_text, refetch_new_original, refetch_without_conversion,
                                    failed_key_succeeds, damaged_record, removed_key])
@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_attachment_change_of_a_published_revision_is_refused(root, corpus, change):
    repo, manifest, cache, store = adopted(root, corpus)
    update(on(root, corpus, repo, cache, store, manifest))
    change(store, PUBLISHED_KEY[corpus])
    message = 'Compiler subset build failed' if change is damaged_record else 'An attachment change alters the published revision'
    refused(root, corpus, repo, cache, store, message)
    if change is damaged_record:
        result = check_build(root, corpus, cache, store)
        assert result.returncode and b'meta.json' in result.stderr
    else:
        assert full_differs(root, corpus, cache, store, repo)


def failed_fetch_again(store, key):
    fetch_failed(store, '1002', fetched_at='2026-12-14T00:00:00Z', attempts=1)


def new_converter_name(store, key):
    """Rewrite only convert.json with another converter name, as a later kordoc version records it."""
    path = cache_records.key_dir(store, key) / 'convert.json'
    record = json.loads(path.read_text())
    path.write_bytes(cache_records.dump_record({**record, 'converter': 'kordoc 9.9.9'}))


def unrelated_key(store, key):
    converted(store, '9999')


@pytest.mark.parametrize('change', [failed_fetch_again, new_converter_name, unrelated_key])
@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_attachment_change_that_keeps_the_output_is_accepted(root, corpus, change):
    repo, manifest, cache, store = adopted(root, corpus)
    update(on(root, corpus, repo, cache, store, manifest))
    head, state = git(repo, 'rev-parse', 'refs/heads/main'), git(repo, 'rev-parse', enforcement_update.STATE_REF)
    change(store, PUBLISHED_KEY[corpus])
    stats = update(on(root, corpus, repo, cache, store))
    assert stats['checked_attachment_identities'] == (0 if change is unrelated_key else 1)
    assert (git(repo, 'rev-parse', 'refs/heads/main'), git(repo, 'rev-parse', enforcement_update.STATE_REF)) == (head, state)
    add(cache, corpus, NEW[corpus])
    update(on(root, corpus, repo, cache, store))
    assert_same_as_full(root, corpus, repo, {**SOURCES[corpus], **NEW[corpus]}, store, 'full')


def test_lost_memo_checks_every_identity_again(root):
    repo, manifest, cache, store = adopted(root, 'laws')
    update(on(root, 'laws', repo, cache, store, manifest))
    memo = root / 'work' / 'attachment-index-laws.json'
    assert json.loads(memo.read_text())['keys'] == {'000001': ['1001', '1002', '1003'], '000002': ['2001']}
    memo.unlink()
    assert update(on(root, 'laws', repo, cache, store))['checked_attachment_identities'] == 2
    memo.write_text('not json')
    change_converted_text(store, '2001')
    refused(root, 'laws', repo, cache, store, 'An attachment change alters the published revision 601 of 000002')


@pytest.mark.parametrize('state', ['미수집', '미변환'])
def test_new_revision_with_a_temporary_attachment_state_is_refused(root, state):
    repo, manifest, cache, store = adopted(root, 'laws')
    update(on(root, 'laws', repo, cache, store, manifest))
    if state == '미수집':
        removed_key(store, '3001')
    else:
        refetch_without_conversion(store, '3001')
    add(cache, 'laws', NEW['laws'])
    refused(root, 'laws', repo, cache, store, 'not collected or converted: 3001')


def test_new_revision_with_a_failed_attachment_equals_full_build(root):
    repo, manifest, cache, store = adopted(root, 'laws')
    update(on(root, 'laws', repo, cache, store, manifest))
    fetch_failed(store, '3001')
    add(cache, 'laws', NEW['laws'])
    assert update(on(root, 'laws', repo, cache, store))['new_sources'] == 1
    assert_same_as_full(root, 'laws', repo, {**SOURCES['laws'], **NEW['laws']}, store, 'full')


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_baseline_without_attachments_is_refused_as_on(root, corpus):
    repo, manifest, cache, store = adopted(root, corpus, attached=False)
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='not built with attachments'):
        update(on(root, corpus, repo, cache, store, manifest))
    assert repository_state(repo) == before


def test_attachment_mode_must_match_the_adopted_baseline(root):
    repo, manifest, cache, store = adopted(root, 'laws')
    missing = options(root, 'laws', repo, cache, manifest)
    missing.compiler_attachments = 'on'
    with pytest.raises(EnforcementUpdateError, match='requires --attachments-dir'):
        update(missing)
    update(on(root, 'laws', repo, cache, store, manifest))
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='Attachment mode differs'):
        update(options(root, 'laws', repo, cache))
    off = options(root, 'laws', repo, cache)
    off.attachments_dir = store
    with pytest.raises(EnforcementUpdateError, match='off forbids it'):
        update(off)
    with pytest.raises(EnforcementUpdateError, match='not a folder'):
        update(on(root, 'laws', repo, cache, root / 'missing'))
    assert repository_state(repo) == before


@pytest.mark.parametrize('text, items', [
    (b"---\n\xec\xb2\xa8\xeb\xb6\x80\xed\x8c\x8c\xec\x9d\xbc: []\n---\nbody", []),
    ("---\n첨부파일:\n- 별표번호: '0001'\n  원문키: '12'\n  원문상태: 수집됨\n  변환상태: 변환됨\n"
     "- 별표번호: '0002'\n  원문상태: 링크오류\n---\n\n## 첨부\n  원문키: '99'\n".encode(),
     [('수집됨', '12', '변환됨'), ('링크오류', None, None)]),
])
def test_attachment_items_read_the_frontmatter_only(text, items):
    assert enforcement_update.attachment_items(text) == items


@pytest.mark.parametrize('text', [
    "---\n첨부파일:\n- 별표번호: '0001'\n  원문상태: 수집됨\n---\n".encode(),
    "---\n첨부파일:\n- 별표번호: '0001'\n  원문키: '12'\n---\n".encode(),
    "---\n첨부파일:\n- 별표번호: '0001'\n  원문키: '12'\n  원문키: '13'\n  원문상태: 수집됨\n---\n".encode(),
    "첨부파일:\n- 별표번호: '0001'\n".encode(),
])
def test_attachment_items_refuse_a_body_without_readable_keys(text):
    with pytest.raises(EnforcementUpdateError):
        enforcement_update.attachment_items(text)


def test_admrules_undated_copy_with_attachments_equals_full_build(root):
    store = attachment_store(root)
    sources = {**SOURCES['admrules'], '5001': rule('R5', '5001', '미정 지침', '00000000', '99991231', '내용', ['2001'])}
    output, manifest, cache = build(root / 'base', 'admrules', sources, store)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    base = enforcement_update.read_index(enforcement_update.Git(repo), head, 'admrules')
    assert base.undated
    assert update(on(root, 'admrules', repo, cache, store, manifest))['checked_attachment_identities'] == 3
    add(cache, 'admrules', NEW['admrules'])
    assert update(on(root, 'admrules', repo, cache, store))['new_sources'] == 1
    assert_same_as_full(root, 'admrules', repo, {**sources, **NEW['admrules']}, store, 'full')
    change_converted_text(store, '2001')
    refused(root, 'admrules', repo, cache, store, 'An attachment change alters the published revision')


def test_rebuilt_identity_with_the_same_keys_is_checked_again(root):
    # The new revision only reuses a published key, so the key list and the signature stay. The
    # next run must still check the identity: the cache could change during the subset build.
    repo, manifest, cache, store = adopted(root, 'laws')
    update(on(root, 'laws', repo, cache, store, manifest))
    same = {'503': law('000001', '가법', '503', '20261201', '20261215', '가 본문3', ['1001'])}
    add(cache, 'laws', same)
    assert update(on(root, 'laws', repo, cache, store))['new_sources'] == 1
    assert_same_as_full(root, 'laws', repo, {**SOURCES['laws'], **same}, store, 'full')
    assert update(on(root, 'laws', repo, cache, store))['checked_attachment_identities'] == 1


def check_build(root, corpus, cache, store):
    command = [str(compiler(corpus)[0]), str(cache), '-o', str(root / 'check.git'), '--commit-date-basis', 'enforcement',
               '--manifest', str(root / 'check.json'), '--attachments-dir', str(store)]
    return subprocess.run(command, capture_output=True)


def full_differs(root, corpus, cache, store, repo):
    """Return True when the full build of the same caches passes and differs from ``repo``."""
    result = check_build(root, corpus, cache, store)
    assert result.returncode == 0, result.stderr.decode()
    return history_log(root / 'check.git') != history_log(repo)


def updated_with_new_revision(root):
    repo, manifest, cache, store = adopted(root, 'laws')
    update(on(root, 'laws', repo, cache, store, manifest))
    memo = root / 'work' / 'attachment-index-laws.json'
    adopted_memo = memo.read_bytes()
    add(cache, 'laws', NEW['laws'])
    update(on(root, 'laws', repo, cache, store))
    assert update(on(root, 'laws', repo, cache, store))['checked_attachment_identities'] == 1
    return repo, cache, store, memo, adopted_memo


def test_key_of_a_revision_added_by_an_update_is_watched(root):
    # The key 3001 is only in the revision 503 that the update added (index update after replay).
    repo, cache, store, _, _ = updated_with_new_revision(root)
    change_converted_text(store, '3001')
    assert full_differs(root, 'laws', cache, store, repo)
    refused(root, 'laws', repo, cache, store, 'An attachment change alters the published revision 503 of 000001')


def test_memo_of_another_main_is_rebuilt(root):
    # A run that stops between publication and the memo write leaves the memo of the old main.
    repo, cache, store, memo, adopted_memo = updated_with_new_revision(root)
    memo.write_bytes(adopted_memo)
    change_converted_text(store, '3001')
    refused(root, 'laws', repo, cache, store, 'An attachment change alters the published revision 503 of 000001')


def test_same_size_rewrite_with_restored_modification_time_is_checked(root):
    repo, manifest, cache, store = adopted(root, 'laws')
    update(on(root, 'laws', repo, cache, store, manifest))
    path = cache_records.key_dir(store, '2001') / 'converted.md'
    info = os.stat(path)
    path.write_bytes(path.read_bytes().replace('변환'.encode(), '변화'.encode()))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert os.stat(path).st_size == info.st_size
    # convert.json keeps the old SHA-256, so the compiler stops on the mismatch.
    refused(root, 'laws', repo, cache, store, 'Compiler subset build failed')


def test_inline_body_of_a_repeal_revision_is_watched(root):
    # The laws compiler keeps the body of a repeal revision inline in the date index.
    store = attachment_store(root)
    converted(store, '7777')
    repeal = law('000002', '나법', '602', '20220101', '20220201', '나 폐지', ['7777']).replace(
        '일부개정'.encode(), '폐지'.encode())
    output, manifest, cache = build(root / 'base', 'laws', {**SOURCES['laws'], '602': repeal}, store)
    head = git(output, 'rev-parse', 'refs/heads/main').strip()
    index = enforcement_update.read_index(enforcement_update.Git(output), head, 'laws')
    assert {key[1]: value['body']['kind'] for key, value in index.revisions.items()}['602'] == 'inline'
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    update(on(root, 'laws', repo, cache, store, manifest))
    assert '7777' in json.loads((root / 'work' / 'attachment-index-laws.json').read_text())['keys']['000002']
    change_converted_text(store, '7777')
    assert full_differs(root, 'laws', cache, store, repo)
    refused(root, 'laws', repo, cache, store, 'An attachment change alters the published revision 602 of 000002')


@pytest.mark.parametrize('corpus, message', [('laws', '502 of 000001'), ('admrules', '1003 of R1')])
def test_older_key_of_a_rebuilt_identity_is_watched(root, corpus, message):
    # The key 1003 is only in the published future revision. The update rebuilds that identity
    # and must keep the keys of all its revisions, not only of the new one.
    repo, manifest, cache, store = adopted(root, corpus)
    update(on(root, corpus, repo, cache, store, manifest))
    add(cache, corpus, NEW[corpus])
    assert update(on(root, corpus, repo, cache, store))['new_sources'] == 1
    assert update(on(root, corpus, repo, cache, store))['checked_attachment_identities'] == 1
    change_converted_text(store, '1003')
    assert full_differs(root, corpus, cache, store, repo)
    refused(root, corpus, repo, cache, store, f'An attachment change alters the published revision {message}')


@pytest.mark.parametrize('change', [False, True])
def test_check_build_leaves_out_a_new_same_name_copy(root, change):
    # The published source is retired/2001.xml. A new active 2001.xml with other bytes shadows it.
    # The check of the identity (here after a change that keeps the output) uses published sources
    # only; the new copy goes to the subset build of the plan.
    store = attachment_store(root)
    sources = {'1001': SOURCES['admrules']['1001'], '1003': SOURCES['admrules']['1003'],
               'retired/2001': SOURCES['admrules']['2001']}
    output, manifest, cache = build(root / 'base', 'admrules', sources, store)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    update(on(root, 'admrules', repo, cache, store, manifest))
    new = {'2001': rule('R2', '2001', '나 지침', '20200115', '20200301', '나 지침 본문1 다시 받음', ['2001'])}
    add(cache, 'admrules', new)
    if change:
        new_converter_name(store, '2001')
    stats = update(on(root, 'admrules', repo, cache, store))
    assert stats['new_sources'] == 1 and stats['checked_attachment_identities'] == (1 if change else 0)
    assert_same_as_full(root, 'admrules', repo, {**sources, **new}, store, 'full')


def conversion_failed(store, key, reason, converter='kordoc 1.0.0'):
    """Rewrite only convert.json and converted.md with a failed record, as convert --retry-failed does."""
    directory = cache_records.key_dir(store, key)
    meta = json.loads((directory / 'meta.json').read_text())
    (directory / 'converted.md').unlink(missing_ok=True)
    (directory / 'convert.json').write_bytes(cache_records.dump_record({
        'schema': 1, 'status': 'failed', 'source_sha256': meta['sha256'], 'converter': converter, 'reason': reason}))


@pytest.mark.parametrize('corpus', ['laws', 'admrules'])
def test_change_of_convert_json_alone_is_checked(root, corpus):
    store = attachment_store(root)
    conversion_failed(store, '2001', 'converter_error')
    repo, manifest, cache, store = adopted(root, corpus, store)
    update(on(root, corpus, repo, cache, store, manifest))
    meta = cache_records.key_dir(store, '2001') / 'meta.json'
    before = os.stat(meta).st_ctime_ns
    # A retry that fails again with the same reason under a new converter keeps the output.
    conversion_failed(store, '2001', 'converter_error', converter='kordoc 9.9.9')
    assert update(on(root, corpus, repo, cache, store))['checked_attachment_identities'] == 1
    # A retry that fails with another reason changes the published body.
    conversion_failed(store, '2001', 'timeout')
    assert os.stat(meta).st_ctime_ns == before
    assert full_differs(root, corpus, cache, store, repo)
    refused(root, corpus, repo, cache, store, 'An attachment change alters the published revision 601 of 000002'
            if corpus == 'laws' else 'An attachment change alters the published revision 2001 of R2')


# The published law 000002 has no new source, but the new law 401 has the same name. The laws compiler
# gives a third law with a law ID its own path (compiler#60), so the update does not rebuild 000002. A
# new law without a law ID (its identity is its MST) shares the path of 000002 and rebuilds it too. The
# collector does not store a response without a law ID (#205), so only a test makes the second input.
@pytest.mark.parametrize('new_id, new_path, rebuilt', [('000004', 'kr/공통법/법률(법률)_000004.md', False),
                                                       ('', 'kr/공통법/법률(법률).md', True)],
                         ids=['own_path', 'shared_path'])
def test_identity_without_a_new_source_stays_watched(root, new_id, new_path, rebuilt):
    store = attachment_store(root)
    sources = {'101': law('000001', '공통법', '101', '20210101', '20210101', '101', ['1001']),
               '201': law('000002', '공통법', '201', '20210105', '20210110', '201', ['1003'])}
    output, manifest, cache = build(root / 'base', 'laws', sources, store)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    update(on(root, 'laws', repo, cache, store, manifest))
    new = {'401': law(new_id, '공통법', '401', '20210120', '20210120', '401', ['3001'])}
    add(cache, 'laws', new)
    assert update(on(root, 'laws', repo, cache, store))['new_sources'] == 1
    assert_same_as_full(root, 'laws', repo, {**sources, **new}, store, 'full')
    paths = enforcement_update.read_index(enforcement_update.Git(repo), 'refs/heads/main', 'laws').paths
    assert paths['000002'] == {'kr/공통법/법률(법률).md'} and paths[new_id or '401'] == {new_path}
    memo = json.loads((root / 'work' / 'attachment-index-laws.json').read_text())
    # The next run checks a rebuilt identity again. The other identity keeps its verified signature.
    assert memo['keys']['000002'] == ['1003'] and ('000002' not in memo['verified']) == rebuilt
    change_converted_text(store, '1003')
    assert full_differs(root, 'laws', cache, store, repo)
    refused(root, 'laws', repo, cache, store, 'An attachment change alters the published revision 201 of 000002')
