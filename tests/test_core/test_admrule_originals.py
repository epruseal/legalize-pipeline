"""Keep the first published administrative rule XML as the effective-date input (#25).

The fetchers download a detail again and replace the cached bytes. A changed value of
``AdmRulService/행정규칙기본정보/현행여부`` alone must not stop the daily update, and the result must
still equal a real compiler build of the originals. Every other change stays refused.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

from core import admrule_originals, enforcement_update
from core.admrule_originals import original_candidate
from core.enforcement_update import EnforcementMemoError, EnforcementUpdateError, assemble_input, update

from .test_enforcement_update import (  # noqa: F401
    add, cache_dir, compiler, full_build, git, history_log, options, repository_state, root, rule)

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'admrule_duplicate_current_2088530'
CORPUS = 'admrules'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def status(value):
    return f'<현행여부>{value}</현행여부>'.encode()


def srule(rid, serial, name, idate, edate, body, value, **kw):
    """Return a rule with the status value at the path of the real detail XML."""
    raw = rule(rid, serial, name, idate, edate, body, **kw)
    return raw.replace(b'<AdmRulService>', b'<AdmRulService>\r\n<' + '행정규칙기본정보>'.encode()
                       + status(value) + '</행정규칙기본정보>'.encode() + b'\r\n')


def flip(raw):
    assert raw.count(status('Y')) + raw.count(status('N')) == 1
    if status('Y') in raw:
        return raw.replace(status('Y'), status('N'))
    return raw.replace(status('N'), status('Y'))


BASE = {
    '1001': srule('R1', '1001', '가 지침', '20200101', '20200201', '가 지침 본문1', 'N'),
    '1003': srule('R1', '1003', '가 지침', '20210101', '20270101', '가 지침 본문3', 'Y'),
    '2001': srule('R2', '2001', '나 지침', '20200115', '20200301', '나 지침 본문1', 'Y'),
}
NEW = {'1004': srule('R1', '1004', '가 지침', '20261201', '20261215', '가 지침 본문4', 'Y')}


def state(repo):
    return json.loads(git(repo, 'cat-file', 'blob', enforcement_update.STATE_REF))


def refs(repo):
    return git(repo, 'for-each-ref', '--format=%(refname) %(objectname)')


def files(folder):
    folder = Path(folder)
    if not folder.exists():
        return None
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob('*')) if p.is_file()}


def baseline(root, sources):
    output, manifest, cache = full_build(root / 'base', CORPUS, sources)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    return repo, manifest, cache


def adopted(root, sources=BASE):
    repo, manifest, cache = baseline(root, sources)
    stats = update(options(root, CORPUS, repo, cache, manifest))
    assert stats['new_sources'] == 0 and state(repo)['schema_version'] == 2
    return repo, manifest, cache


def compile_dir(root, cache):
    binary, _ = compiler(CORPUS)
    output, manifest = root / 'out.git', root / 'manifest.json'
    result = subprocess.run([str(binary), str(cache), '-o', str(output), '--manifest', str(manifest),
                             '--commit-date-basis', 'enforcement'], capture_output=True)
    assert result.returncode == 0, result.stderr.decode()
    return output, manifest


def date_index(repo):
    return git(repo, 'ls-tree', '-r', 'refs/heads/main', '--', '.legalize/date-index')


def assert_same(repo, expected):
    assert git(repo, 'rev-parse', 'refs/heads/main') == git(expected, 'rev-parse', 'refs/heads/main')
    assert history_log(repo) == history_log(expected)
    assert date_index(repo) == date_index(expected)


def assert_original_rebuild(root, repo, cache, name):
    """The assembled input of the original store builds the same repository as the update."""
    folder = root / name
    folder.mkdir()
    stats = assemble_input(options(root, CORPUS, repo, cache), folder / 'input')
    assert not any(p.is_symlink() for p in (folder / 'input').rglob('*'))
    output, _ = compile_dir(folder, folder / 'input')
    assert_same(repo, output)
    return stats


def refused(root, repo, cache, message, **changes):
    before = repository_state(repo), files(root / 'originals'), files(cache)
    run = options(root, CORPUS, repo, cache)
    for name, value in changes.items():
        setattr(run, name, value)
    with pytest.raises(EnforcementUpdateError, match=message):
        update(run)
    assert (repository_state(repo), files(root / 'originals'), files(cache)) == before
    assert not list((root / 'work').glob('run-*'))


# ----------------------------------------------------------------------------
# The classifier


@pytest.mark.parametrize('received', ['Y', 'N'])
def test_candidate_restores_either_direction(received):
    original = BASE['1001'] if received == 'Y' else BASE['1003']
    changed = flip(original)
    assert status(received) in changed
    assert original_candidate(changed, sha(original)) == original
    assert original_candidate(original, sha(original)) is None
    assert original_candidate(changed, sha(changed)) is None
    assert original_candidate(changed, sha(original).upper()) is None


def test_candidate_reads_the_byte_order_mark_and_line_ends():
    original = '\ufeff<?xml version="1.0" encoding="UTF-8"?>\r\n<AdmRulService>\r\n<행정규칙기본정보>\r\n'.encode() \
        + status('N') + '</행정규칙기본정보></AdmRulService>\r\n'.encode()
    assert original_candidate(flip(original), sha(original)) == original


INFO = '<행정규칙기본정보>{}</행정규칙기본정보>'
AMBIGUOUS = {
    'duplicate-info': INFO + '<행정규칙기본정보/>',
    'duplicate-status': '<행정규칙기본정보>{}<현행여부>Y</현행여부></행정규칙기본정보>',
    'other-location': INFO + '<x><현행여부>Y</현행여부></x>',
    'root-location': INFO + '<현행여부>Y</현행여부>',
    'namespace': INFO + '<x:현행여부 xmlns:x="urn:x">Y</x:현행여부>',
    'nested': '<행정규칙기본정보><x>{}</x></행정규칙기본정보>',
    'wrapped-info': '<x>' + INFO + '</x>',
    'root-only': '{}',
    'missing': '<행정규칙기본정보/>{}',
}


@pytest.mark.parametrize('case', sorted(AMBIGUOUS))
def test_candidate_refuses_an_ambiguous_path(case):
    template = '<AdmRulService>' + AMBIGUOUS[case] + '</AdmRulService>'
    value = '' if case == 'missing' else '<현행여부>{}</현행여부>'
    original = template.format(value.format('Y')).encode()
    received = template.format(value.format('N')).encode()
    assert original_candidate(received, sha(original)) is None


@pytest.mark.parametrize('case', ['attribute', 'cdata', 'space', 'doctype', 'other-value', 'comment', 'body-cdata'])
def test_candidate_refuses_other_forms(case):
    plain = '<AdmRulService><행정규칙기본정보>{}</행정규칙기본정보><조문내용>본문</조문내용></AdmRulService>'
    forms = {
        'attribute': plain.format('<현행여부 a="1">{}</현행여부>'),
        'cdata': plain.format('<현행여부><![CDATA[{}]]></현행여부>'),
        'space': plain.format('<현행여부> {} </현행여부>'),
        'doctype': '<!DOCTYPE AdmRulService>' + plain.format('<현행여부>{}</현행여부>'),
        'other-value': plain.format('<현행여부>{}</현행여부>').replace('Y', 'X'),
        # Only the text in a comment or a body CDATA changes: the status element stays N.
        'comment': plain.format('<!--<현행여부>{}</현행여부>--><현행여부>N</현행여부>'),
        'body-cdata': plain.format('<현행여부>N</현행여부>').replace('본문', '<![CDATA[<현행여부>{}</현행여부>]]>'),
    }
    template = forms[case]
    original, received = (template.replace('{}', value).encode() for value in ('Y', 'N'))
    if case == 'other-value':
        original, received = template.replace('{}', 'X').encode(), template.replace('{}', 'Z').encode()
    assert original != received
    assert original_candidate(received, sha(original)) is None


STATUS_PAIRS = {
    # Each pair differs in one status byte or one value, so only a classifier guard refuses it.
    'duplicate-second-changed': ('<현행여부>Y</현행여부><현행여부>Y</현행여부>', '<현행여부>Y</현행여부><현행여부>N</현행여부>'),
    'y-to-x': ('<현행여부>Y</현행여부>', '<현행여부>X</현행여부>'),
    'y-to-space': ('<현행여부>Y</현행여부>', '<현행여부> </현행여부>'),
    'two-char-value': ('<현행여부>YN</현행여부>', '<현행여부>NN</현행여부>'),
}


@pytest.mark.parametrize('case', sorted(STATUS_PAIRS))
def test_candidate_refuses_a_one_byte_change_outside_one_status_value(case):
    template = '<AdmRulService><행정규칙기본정보>{}</행정규칙기본정보><조문내용>본문</조문내용></AdmRulService>'
    original, received = (template.format(value).encode() for value in STATUS_PAIRS[case])
    assert len(original) == len(received)
    assert original_candidate(received, sha(original)) is None


def test_candidate_refuses_a_file_over_the_limit():
    original = BASE['1001'] + b' ' * admrule_originals.LIMIT
    assert original_candidate(flip(original), sha(original)) is None


# ----------------------------------------------------------------------------
# Daily update


@pytest.mark.parametrize('source', ['1001', '1003'], ids=['n-to-y', 'y-to-n'])
def test_status_change_is_observed_and_the_update_uses_the_original(root, source):
    repo, _, cache = adopted(root)
    head = git(repo, 'rev-parse', 'refs/heads/main')
    received = flip(BASE[source])
    (cache / f'{source}.xml').write_bytes(received)
    stats = update(options(root, CORPUS, repo, cache))
    assert (stats['observed_sources'], stats['new_sources']) == (1, 0)
    assert git(repo, 'rev-parse', 'refs/heads/main') == head
    assert state(repo)['observed'] == {f'{source}.xml': sha(received)}
    before = repository_state(repo)
    stats = update(options(root, CORPUS, repo, cache))
    assert (stats['observed_sources'], stats['hashed_sources'], stats['hashed_originals']) == (1, 0, 0)
    assert repository_state(repo) == before
    # The new revision makes R1 a subset member, so the subset build reads the published R1 sources.
    add(cache, CORPUS, NEW)
    stats = update(options(root, CORPUS, repo, cache))
    assert (stats['new_sources'], stats['stored_originals']) == (1, 1)
    assert (cache / f'{source}.xml').read_bytes() == received
    expected, _, _ = full_build(root / 'full', CORPUS, {**BASE, **NEW})
    assert_same(repo, expected)
    assert assert_original_rebuild(root, repo, cache, 'assembled')['observed_sources'] == 1
    assert (root / 'originals' / f"{sha(NEW['1004'])}.xml").read_bytes() == NEW['1004']
    (cache / f'{source}.xml').write_bytes(BASE[source])
    update(options(root, CORPUS, repo, cache))
    assert state(repo)['observed'] == {}


def test_status_change_of_a_same_name_copy_uses_the_original(root):
    copy = srule('R2', '2001', '나 지침', '20190115', '20190301', '나 지침 본문0', 'N')
    repo, _, cache = adopted(root, {**BASE, 'retired/2001': copy})
    (cache / 'retired' / '2001.xml').write_bytes(flip(copy))
    new = {'2002': srule('R2', '2002', '나 지침', '20261202', '20261216', '나 지침 본문2', 'Y')}
    add(cache, CORPUS, new)
    stats = update(options(root, CORPUS, repo, cache))
    assert (stats['new_sources'], stats['observed_sources']) == (1, 1)
    expected, _, _ = full_build(root / 'full', CORPUS, {**BASE, 'retired/2001': copy, **new})
    assert_same(repo, expected)


REFUSED = {
    'body': lambda raw: raw.replace('본문1'.encode(), '본문9'.encode()),
    'space': lambda raw: raw.replace(b'><', b'> <', 1),
    'other-field': lambda raw: raw.replace('행정안전부'.encode(), '법무부'.encode()),
    'status-and-body': lambda raw: flip(raw).replace('본문1'.encode(), '본문9'.encode()),
    'duplicate-status': lambda raw: flip(raw).replace(status('Y'), status('Y') + status('Y')),
    'nested-status': lambda raw: flip(raw).replace(b'</AdmRulService>', b'<x>' + status('N') + b'</x></AdmRulService>'),
    'attribute': lambda raw: raw.replace(status('N'), '<현행여부 a="1">Y</현행여부>'.encode()),
    'other-value': lambda raw: raw.replace(status('N'), status('X')),
    'truncated': lambda raw: flip(raw)[:-5],
}


@pytest.mark.parametrize('case', sorted(REFUSED))
def test_other_changes_are_refused(root, case):
    repo, _, cache = adopted(root)
    changed = REFUSED[case](BASE['1001'])
    assert changed != BASE['1001']
    (cache / '1001.xml').write_bytes(changed)
    refused(root, repo, cache, 'A published source changed: 1001.xml')


def test_real_detail_xml_status_change(root):
    # Synthetic control: the fixture is a real detail, but the N copy is made in memory. It is not
    # a pair that the source actually returned.
    raw = (FIXTURE / '2100000286966.xml').read_bytes()
    assert raw.count(status('Y')) == 1
    repo, _, cache = adopted(root, {'2100000286966': raw})
    (cache / '2100000286966.xml').write_bytes(flip(raw))
    assert update(options(root, CORPUS, repo, cache))['observed_sources'] == 1
    (cache / '2100000286966.xml').write_bytes(flip(raw).replace('제1조(목적)'.encode(), '제1조(변경)'.encode(), 1))
    refused(root, repo, cache, 'A published source changed')


def test_attachment_check_reads_the_original(root):
    from . import test_enforcement_attachments as attached

    store = attached.attachment_store(root)
    sources = {name: raw.replace(b'<AdmRulService>', b'<AdmRulService><' + '행정규칙기본정보>'.encode() + status('Y')
                                 + '</행정규칙기본정보>'.encode())
               for name, raw in attached.SOURCES[CORPUS].items()}
    output, manifest, cache = attached.build(root / 'base', CORPUS, sources, store)
    repo = root / 'target.git'
    shutil.copytree(output, repo)
    # The adoption checks every identity with attachments, and reads the restored original.
    (cache / '1003.xml').write_bytes(flip(sources['1003']))
    stats = update(attached.on(root, CORPUS, repo, cache, store, manifest))
    assert (stats['restored_originals'], stats['checked_attachment_identities']) == (1, 2)
    # A converter change keeps the output; the check of R1 reads the original of 1003 again.
    attached.converted(store, '1003', converter='kordoc 1.0.1')
    stats = update(attached.on(root, CORPUS, repo, cache, store))
    assert (stats['checked_attachment_identities'], stats['observed_sources']) == (1, 1)
    add(cache, CORPUS, attached.NEW[CORPUS])
    assert update(attached.on(root, CORPUS, repo, cache, store))['new_sources'] == 1
    attached.assert_same_as_full(root, CORPUS, repo, {**sources, **attached.NEW[CORPUS]}, store, 'full')


# ----------------------------------------------------------------------------
# The original store


def test_missing_damaged_or_linked_store_file_is_refused(root):
    repo, _, cache = adopted(root)
    path = root / 'originals' / f"{sha(BASE['2001'])}.xml"
    data = path.read_bytes()
    path.unlink()
    refused(root, repo, cache, 'run with --restore-originals')
    path.write_bytes(data.replace('본문1'.encode(), '본문9'.encode()))
    refused(root, repo, cache, 'is damaged')
    path.unlink()
    (root / 'elsewhere.xml').write_bytes(data)
    path.symlink_to(root / 'elsewhere.xml')
    refused(root, repo, cache, 'not a regular file')


def test_damaged_file_at_the_name_of_a_new_original_is_refused(root):
    repo, _, cache = adopted(root)
    add(cache, CORPUS, NEW)
    target = root / 'originals' / f"{sha(NEW['1004'])}.xml"
    target.write_bytes(b'damaged')
    refused(root, repo, cache, 'is damaged')
    target.unlink()
    assert update(options(root, CORPUS, repo, cache))['new_sources'] == 1


@pytest.mark.parametrize('failure', ['link', 'fsync'])
def test_store_failure_before_the_reference_transaction_keeps_the_repository(root, monkeypatch, failure):
    repo, _, cache = adopted(root)
    add(cache, CORPUS, NEW)
    before = repository_state(repo)

    def fail(*args, **kwargs):
        raise OSError('injected')

    if failure == 'link':
        link, store = admrule_originals.os.link, root / 'originals'

        def store_link(source, target, *args, **kwargs):
            # Fail only for the store, so that the pack copy of a later publication still works.
            if Path(target).parent == store:
                fail()
            return link(source, target, *args, **kwargs)

        monkeypatch.setattr(admrule_originals.os, 'link', store_link)
    else:
        monkeypatch.setattr(admrule_originals, '_fsync_folder', fail)
    with pytest.raises(EnforcementUpdateError):
        update(options(root, CORPUS, repo, cache))
    assert repository_state(repo) == before
    monkeypatch.undo()
    stats = update(options(root, CORPUS, repo, cache))
    assert stats['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', CORPUS, {**BASE, **NEW})
    assert_same(repo, expected)


def pack_files(repo):
    return {str(p.relative_to(repo)) for p in Path(repo).rglob('*') if p.is_file()}


def corpus_case(root, corpus):
    from .test_enforcement_update import LAWS, LAW_CASES, adopted as plain_adopted

    if corpus == 'laws':
        repo, cache = plain_adopted(root, 'laws', LAWS)
        new, sources = LAW_CASES['insert_before_future_commit'], LAWS
    else:
        repo, _, cache = adopted(root)
        new, sources = NEW, BASE
    add(cache, corpus, new)
    return repo, cache, {**sources, **new}


def retry_and_compare(root, corpus, repo, cache, sources):
    assert update(options(root, corpus, repo, cache))['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', corpus, sources)
    assert_same(repo, expected)


def state_lock(repo):
    lock = repo / 'refs' / 'legalize' / 'enforcement-state.lock'
    assert lock.parent.is_dir()
    lock.write_bytes(b'')
    return lock


def spy_copies(monkeypatch, before=None):
    copies, copy = [], enforcement_update._copy_packs

    def spy(*args):
        if before is not None:
            before(*args)
        copies.append(copy(*args))
        return copies[-1]

    monkeypatch.setattr(enforcement_update, '_copy_packs', spy)
    return copies


FILTER = """
import os, subprocess, sys
real, mode = sys.argv[1:3]
if mode == 'exit-early':
    sys.exit(128)
process = subprocess.Popen([real, 'update-ref', '--stdin'], stdout=subprocess.PIPE)
for line in iter(process.stdout.readline, b''):
    if mode == 'lose-prepare' and line == b'prepare: ok\\n':
        os.close(1)
        break
    if mode == 'lose-commit' and line == b'commit: ok\\n':
        continue
    os.write(1, line)
process.wait()
sys.exit(1)
"""


def lose_reports(root, monkeypatch, mode):
    """Put a git wrapper first on PATH that loses reports of the real reference transaction (#60).

    ``lose-commit``: Git commits, the "commit: ok" report is lost, and the wrapper fails.
    ``lose-prepare``: the "prepare: ok" report is lost and the output closes, so the run never
    sends the commit. ``exit-early``: the wrapper ends before it reads any input. Every other git
    command runs unchanged.
    """
    folder = root / 'wrapper'
    folder.mkdir()
    (folder / 'filter.py').write_text(FILTER)
    real = shutil.which('git')
    script = folder / 'git'
    script.write_text(f'#!/bin/sh\nif [ "$1" = update-ref ] && [ "$2" = --stdin ]; then\n'
                      f'  exec "{sys.executable}" -I "{folder / "filter.py"}" "{real}" {mode}\nfi\n'
                      f'exec "{real}" "$@"\n')
    script.chmod(0o755)
    monkeypatch.setenv('PATH', f'{folder}:{os.environ["PATH"]}')


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_reference_lock_failure_keeps_every_reference(root, corpus, monkeypatch):
    # The lock fails the prepare stage, so the run never sends the commit, no reference changes, and
    # the run removes the pack files that it linked (#60). The retry links them again and publishes.
    repo, cache, sources = corpus_case(root, corpus)
    lock = state_lock(repo)
    references, files_before = refs(repo), pack_files(repo)
    copies = spy_copies(monkeypatch)
    with pytest.raises(EnforcementUpdateError, match='(?s)reference transaction failed.*pack files of this run are removed'):
        update(options(root, corpus, repo, cache))
    assert refs(repo) == references
    assert pack_files(repo) == files_before
    assert {path.suffix for path in copies[0]} >= {'.pack', '.idx'}
    assert not any(path.exists() for path in copies[0])
    lock.unlink()
    retry_and_compare(root, corpus, repo, cache, sources)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_lost_commit_report_keeps_the_pack_files(root, corpus, monkeypatch):
    # After the commit is sent, a failure is ambiguous. Here the commit changed every reference, so
    # removing the new pack files would break the published history.
    repo, cache, sources = corpus_case(root, corpus)
    references, files_before = refs(repo), pack_files(repo)
    copies = spy_copies(monkeypatch)
    lose_reports(root, monkeypatch, 'lose-commit')
    with pytest.raises(EnforcementUpdateError, match='(?s)commit was sent.*pack files stay'):
        update(options(root, corpus, repo, cache))
    assert refs(repo) != references
    added = {name for name in pack_files(repo) - files_before if name.startswith('objects/pack/')}
    assert copies[0] and added == {str(path.relative_to(repo)) for path in copies[0]}
    git(repo, 'fsck', '--connectivity-only', '--no-dangling')
    expected, _, _ = full_build(root / 'full', corpus, sources)
    assert_same(repo, expected)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_lost_prepare_report_sends_no_commit(root, corpus, monkeypatch):
    # Without the "prepare: ok" report the run never sends the commit. Git aborts at the end of its
    # input, so the removal is safe even though Git did prepare.
    repo, cache, sources = corpus_case(root, corpus)
    references, files_before = refs(repo), pack_files(repo)
    copies = spy_copies(monkeypatch)
    lose_reports(root, monkeypatch, 'lose-prepare')
    with pytest.raises(EnforcementUpdateError, match='(?s)reference transaction failed.*pack files of this run are removed'):
        update(options(root, corpus, repo, cache))
    assert copies[0]
    assert refs(repo) == references
    assert pack_files(repo) == files_before
    monkeypatch.undo()
    retry_and_compare(root, corpus, repo, cache, sources)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_git_start_failure_removes_the_pack_files(root, corpus, monkeypatch):
    repo, cache, sources = corpus_case(root, corpus)
    references, files_before = refs(repo), pack_files(repo)
    popen = subprocess.Popen

    def missing(args, *rest, **kwargs):
        if list(args) == ['git', 'update-ref', '--stdin']:
            raise FileNotFoundError('injected')
        return popen(args, *rest, **kwargs)

    monkeypatch.setattr(enforcement_update.subprocess, 'Popen', missing)
    with pytest.raises(EnforcementUpdateError, match='(?s)cannot start git.*pack files of this run are removed'):
        update(options(root, corpus, repo, cache))
    assert refs(repo) == references
    assert pack_files(repo) == files_before
    monkeypatch.undo()
    retry_and_compare(root, corpus, repo, cache, sources)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_long_hook_message_does_not_stop_the_transaction(root, corpus, monkeypatch):
    # A reference-transaction hook writes 1 MiB to standard error and refuses the prepare stage.
    # Git must not wait on a full pipe: the run ends, keeps every reference and removes its files.
    # The message keeps the first cause and the last line, and hides the URL credentials (#63).
    # No API key from the environment may change the expected text.
    monkeypatch.setattr(enforcement_update.config, 'LAW_API_KEY', '')
    repo, cache, sources = corpus_case(root, corpus)
    hook = repo / 'hooks' / 'reference-transaction'
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\nif [ "$1" = prepared ]; then\n'
                    '  echo "first cause: https://user:t0ken@example.com/r.git refused" >&2\n'
                    '  head -c 1048576 /dev/zero | tr "\\000" x >&2\n  printf "\\nlast line\\n" >&2\n  exit 1\nfi\nexit 0\n')
    hook.chmod(0o755)
    references, files_before = refs(repo), pack_files(repo)

    def stuck(*args):
        raise TimeoutError('the reference transaction waits')

    previous = signal.signal(signal.SIGALRM, stuck)
    signal.alarm(120)
    try:
        with pytest.raises(EnforcementUpdateError, match='(?s)reference transaction failed.*pack files of this run are removed') as error:
            update(options(root, corpus, repo, cache))
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    text = str(error.value)
    assert 'first cause: https://***@example.com/r.git refused' in text and 'last line' in text
    assert 't0ken' not in text and len(text) < 1000
    assert refs(repo) == references
    assert pack_files(repo) == files_before
    hook.unlink()
    retry_and_compare(root, corpus, repo, cache, sources)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_git_that_ends_before_the_input_removes_the_pack_files(root, corpus, monkeypatch):
    # The first write finds a closed pipe. The broken pipe is a definite failure: no commit was sent.
    repo, cache, sources = corpus_case(root, corpus)
    references, files_before = refs(repo), pack_files(repo)
    lose_reports(root, monkeypatch, 'exit-early')
    write, broken = enforcement_update._write_all, []

    def late_write(pipe, data):
        if not broken:
            time.sleep(1)  # the wrapper ends first
        try:
            write(pipe, data)
        except BrokenPipeError:
            broken.append(data)
            raise

    monkeypatch.setattr(enforcement_update, '_write_all', late_write)
    with pytest.raises(EnforcementUpdateError, match='(?s)reference transaction failed.*pack files of this run are removed'):
        update(options(root, corpus, repo, cache))
    assert broken
    assert refs(repo) == references
    assert pack_files(repo) == files_before
    monkeypatch.undo()
    retry_and_compare(root, corpus, repo, cache, sources)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_definite_failure_keeps_pack_files_that_were_already_there(root, corpus, monkeypatch):
    repo, cache, sources = corpus_case(root, corpus)
    references = refs(repo)
    planted = {}

    def plant(pack_dir, destination):
        # Put a file of the same name and content first, as an earlier run or another writer would.
        for path in pack_dir.iterdir():
            if path.suffix in {'.pack', '.idx', '.rev'}:
                shutil.copyfile(path, destination / path.name)
                planted[destination / path.name] = ((destination / path.name).stat().st_ino, path.read_bytes())

    copies = spy_copies(monkeypatch, plant)
    lock = state_lock(repo)
    with pytest.raises(EnforcementUpdateError, match='reference transaction failed') as error:
        update(options(root, corpus, repo, cache))
    assert 'removed' not in str(error.value) and 'stay' not in str(error.value)
    assert copies == [[]] and {path.suffix for path in planted} >= {'.pack', '.idx'}
    assert {path: (path.stat().st_ino, path.read_bytes()) for path in planted} == planted
    assert refs(repo) == references
    lock.unlink()
    monkeypatch.undo()
    retry_and_compare(root, corpus, repo, cache, sources)


def test_index_that_cannot_be_removed_keeps_its_pack(tmp_path, monkeypatch):
    names = [tmp_path / f'pack-{stem}{suffix}' for stem in 'ab' for suffix in ('.pack', '.rev', '.idx')]
    for path in names:
        path.write_bytes(b'x')
    unlink = Path.unlink

    def fail_a_index(path, *args, **kwargs):
        if path.name == 'pack-a.idx':
            raise OSError('injected')
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', fail_a_index)
    note = enforcement_update._remove_packs(names)
    assert sorted(path.name for path in tmp_path.iterdir()) == ['pack-a.idx', 'pack-a.pack', 'pack-a.rev']
    assert 'pack-a.idx' in note and 'pack-a.pack' in note and 'pack-a.rev' in note


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_pack_folder_sync_failure_removes_the_linked_pack_files(root, corpus, monkeypatch):
    # An OSError of the copy other than the hard link also removes every file that the run linked.
    repo, cache, sources = corpus_case(root, corpus)
    before = repository_state(repo)
    fsync, folder, failed = enforcement_update.os.fsync, (repo / 'objects' / 'pack').stat().st_ino, []

    def fail_folder(fd):
        if os.fstat(fd).st_ino == folder:
            failed.append(fd)
            raise OSError('injected')
        return fsync(fd)

    monkeypatch.setattr(enforcement_update.os, 'fsync', fail_folder)
    with pytest.raises(EnforcementUpdateError, match='(?s)Cannot copy the pack files.*pack files of this run are removed'):
        update(options(root, corpus, repo, cache))
    assert failed
    assert repository_state(repo) == before
    monkeypatch.undo()
    retry_and_compare(root, corpus, repo, cache, sources)


@pytest.mark.parametrize('corpus', ['laws', CORPUS])
def test_copy_failure_removes_the_linked_pack_files(root, corpus, monkeypatch):
    repo, cache, sources = corpus_case(root, corpus)
    before = repository_state(repo)
    link, failed = enforcement_update.os.link, []

    def fail_index(source, target, *args, **kwargs):
        # The pack and its reverse index are linked first; the index link fails.
        if Path(target).parent == repo / 'objects' / 'pack' and Path(target).suffix == '.idx':
            failed.append(Path(target))
            raise OSError('injected')
        return link(source, target, *args, **kwargs)

    monkeypatch.setattr(enforcement_update.os, 'link', fail_index)
    with pytest.raises(EnforcementUpdateError, match='(?s)hard links.*pack files of this run are removed'):
        update(options(root, corpus, repo, cache))
    assert failed and not failed[0].with_suffix('.pack').exists()
    assert repository_state(repo) == before
    monkeypatch.undo()
    retry_and_compare(root, corpus, repo, cache, sources)


def test_restore_retry_synchronizes_the_folder_again(root, monkeypatch):
    repo, manifest, cache = baseline(root, BASE)
    calls = []

    def fail(folder):
        calls.append(folder)
        raise OSError('injected')

    monkeypatch.setattr(admrule_originals, '_fsync_folder', fail)
    for _ in range(2):
        # The second run finds every file linked by the first run, and must still synchronize.
        with pytest.raises(EnforcementUpdateError, match='synchronize'):
            update(options(root, CORPUS, repo, cache, manifest))
        assert not git(repo, 'for-each-ref', enforcement_update.STATE_REF)
    assert len(calls) == 2
    assert len(files(root / 'originals')) == 3
    monkeypatch.undo()
    stats = update(options(root, CORPUS, repo, cache, manifest))
    assert (stats['stored_originals'], stats['reused_originals']) == (0, 3)
    assert state(repo)['originals'] == str((root / 'originals').resolve())


def test_damaged_second_name_refuses_before_the_first_file(root):
    repo, _, cache = adopted(root)
    second = {'1005': srule('R1', '1005', '가 지침', '20261202', '20261216', '가 지침 본문5', 'Y')}
    add(cache, CORPUS, {**NEW, **second})
    names = sorted(sha(raw) for raw in (NEW['1004'], second['1005']))
    (root / 'originals' / f'{names[1]}.xml').write_bytes(b'damaged')
    refused(root, repo, cache, 'is damaged')
    assert not (root / 'originals' / f'{names[0]}.xml').exists()


def test_hard_linked_store_file_is_refused(root):
    repo, _, cache = adopted(root)
    path = root / 'originals' / f"{sha(BASE['2001'])}.xml"
    (root / 'second-name.xml').hardlink_to(path)
    refused(root, repo, cache, 'another hard link')


def test_moved_store_needs_the_restore_step(root):
    repo, _, cache = adopted(root)
    shutil.copytree(root / 'originals', root / 'moved')
    run = options(root, CORPUS, repo, cache)
    run.originals = root / 'moved'
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='path differs'):
        update(run)
    assert repository_state(repo) == before
    with pytest.raises(EnforcementUpdateError, match='at this path'):
        assemble_input(run, root / 'input')
    run = options(root, CORPUS, repo, cache)
    run.originals, run.restore_originals = root / 'moved', True
    assert update(run)['reused_originals'] == 3
    run = options(root, CORPUS, repo, cache)
    run.originals = root / 'moved'
    add(cache, CORPUS, NEW)
    assert update(run)['new_sources'] == 1


def test_assembly_writes_nothing_on_refusal_or_dry_run(root):
    repo, _, cache = adopted(root)
    dry = options(root, CORPUS, repo, cache)
    dry.dry_run = True
    with pytest.raises(EnforcementUpdateError, match='dry-run'):
        assemble_input(dry, root / 'input')
    for folder in (cache / 'retired', root / 'originals' / 'input', repo / 'input', root):
        with pytest.raises(EnforcementUpdateError, match='must not exist|overlaps'):
            assemble_input(options(root, CORPUS, repo, cache), folder)
    assert not (cache / 'retired').exists()
    # The sorted first source is copied before the second one is refused.
    (cache / '2001.xml').write_bytes(BASE['2001'].replace('본문1'.encode(), '본문9'.encode()))
    with pytest.raises(EnforcementUpdateError, match='A published source changed: 2001.xml'):
        assemble_input(options(root, CORPUS, repo, cache), root / 'input')
    assert not (root / 'input').exists() and not list(root.glob('tmp_assemble_*'))


def test_memo_failure_after_publication_is_not_a_refusal(root, monkeypatch, capsys):
    repo, _, cache = adopted(root)
    add(cache, CORPUS, NEW)

    def fail(self):
        raise OSError('injected')

    monkeypatch.setattr(enforcement_update.SourceDigests, 'save', fail)
    run = options(root, CORPUS, repo, cache)
    argv = ['--corpus', CORPUS, '--repo', str(repo), '--cache', str(cache), '--compiler', str(run.compiler),
            '--compiler-sha256', run.compiler_sha256, '--compiler-attachments', 'off',
            '--work-dir', str(run.work_dir), '--originals', str(run.originals)]
    with pytest.raises(SystemExit) as stop:
        enforcement_update.main(argv)
    assert stop.value.code == 3
    assert 'published with a warning' in capsys.readouterr().err
    expected, _, _ = full_build(root / 'full', CORPUS, {**BASE, **NEW})
    assert_same(repo, expected)
    with pytest.raises(EnforcementMemoError):
        update(options(root, CORPUS, repo, cache))  # no change, but the memo still fails


# ----------------------------------------------------------------------------
# Adoption and restore


def test_adoption_restores_a_status_change_and_defers_new_sources(root):
    repo, manifest, cache = baseline(root, BASE)
    head = git(repo, 'rev-parse', 'refs/heads/main')
    (cache / '1001.xml').write_bytes(flip(BASE['1001']))
    add(cache, CORPUS, NEW)
    dry = options(root, CORPUS, repo, cache, manifest)
    dry.dry_run = True
    before = repository_state(repo)
    stats = update(dry)
    assert (stats['restored_originals'], stats['deferred_sources']) == (1, 1)
    assert repository_state(repo) == before and files(root / 'originals') is None
    stats = update(options(root, CORPUS, repo, cache, manifest))
    assert (stats['restored_originals'], stats['stored_originals'], stats['deferred_sources']) == (1, 3, 1)
    assert git(repo, 'rev-parse', 'refs/heads/main') == head
    assert files(root / 'originals') == {f'{sha(raw)}.xml': raw for raw in BASE.values()}
    assert update(options(root, CORPUS, repo, cache))['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', CORPUS, {**BASE, **NEW})
    assert_same(repo, expected)


def test_adoption_refuses_when_the_last_source_cannot_be_restored(root):
    repo, manifest, cache = baseline(root, BASE)
    (cache / '1001.xml').write_bytes(flip(BASE['1001']))
    (cache / '2001.xml').write_bytes(BASE['2001'].replace('본문1'.encode(), '본문9'.encode()))
    before = repository_state(repo)
    with pytest.raises(EnforcementUpdateError, match='A published source changed: 2001.xml'):
        update(options(root, CORPUS, repo, cache, manifest))
    assert repository_state(repo) == before
    assert not git(repo, 'for-each-ref', enforcement_update.STATE_REF)
    assert files(root / 'originals') is None


def put_state(repo, value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1).encode()
    blob = subprocess.run(['git', '-C', str(repo), 'hash-object', '-w', '--stdin'], input=data,
                          capture_output=True, check=True).stdout.decode().strip()
    git(repo, 'update-ref', enforcement_update.STATE_REF, blob)


def test_status_x_of_the_same_length_is_refused(root):
    repo, _, cache = adopted(root)
    (cache / '1003.xml').write_bytes(BASE['1003'].replace(status('Y'), status('X')))
    refused(root, repo, cache, 'A published source changed: 1003.xml')


def test_observed_digest_in_the_state_does_not_skip_the_classifier(root):
    repo, _, cache = adopted(root)
    changed = BASE['1001'].replace('본문1'.encode(), '본문9'.encode())
    (cache / '1001.xml').write_bytes(changed)
    value = state(repo)
    value['observed'] = {'1001.xml': sha(changed)}
    put_state(repo, value)
    refused(root, repo, cache, 'A published source changed: 1001.xml')


def big_sources(count, size):
    body = '가' * (size // 3)
    return {f'{3000 + i}': srule(f'B{i}', f'{3000 + i}', f'큰 지침 {i}', '20200101', '20200201', body + str(i),
                                 'Y' if i % 2 else 'N') for i in range(count)}


def restore_peak(root, count, size):
    import tracemalloc

    sources = big_sources(count, size)
    repo, manifest, cache = baseline(root, sources)
    for name in list(sources)[::2]:
        (cache / f'{name}.xml').write_bytes(flip(sources[name]))
    run = options(root, CORPUS, repo, cache, manifest)
    tracemalloc.start()
    try:
        stats = update(run)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert stats['stored_originals'] == count and stats['restored_originals'] == (count + 1) // 2
    return peak


def test_restore_memory_does_not_grow_with_the_source_count(root):
    size = 1024 * 1024
    small, large = restore_peak(root / 'small', 2, size), restore_peak(root / 'large', 6, size)
    # Four more sources of 1 MiB: a step that keeps every original in memory adds 4 MiB or more.
    assert large - small < 2 * size, (small, large)


def test_assembly_refusal_through_the_command_has_no_traceback(root, capsys):
    repo, _, cache = adopted(root)
    (root / 'input').mkdir()
    argv = ['--corpus', CORPUS, '--repo', str(repo), '--cache', str(cache), '--originals',
            str(root / 'originals'), '--assemble-input', str(root / 'input')]
    with pytest.raises(SystemExit) as stop:
        enforcement_update.main(argv)
    assert 'refused: The assembled input folder must not exist' in str(stop.value.code)


def legacy(repo):
    """Turn the state into the schema 1 state of a baseline adopted before the original store."""
    value = state(repo)
    value['schema_version'] = 1
    del value['observed']
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1).encode()
    blob = subprocess.run(['git', '-C', str(repo), 'hash-object', '-w', '--stdin'], input=data,
                          capture_output=True, check=True).stdout.decode().strip()
    git(repo, 'update-ref', enforcement_update.STATE_REF, blob)


def test_legacy_state_and_lost_store_need_the_restore_step(root):
    repo, _, cache = adopted(root)
    legacy(repo)
    shutil.rmtree(root / 'originals')
    (root / 'work' / 'original-digests-admrules.json').unlink()
    (cache / '1003.xml').write_bytes(flip(BASE['1003']))
    refused(root, repo, cache, 'run with --restore-originals')
    head = git(repo, 'rev-parse', 'refs/heads/main')
    run = options(root, CORPUS, repo, cache)
    run.restore_originals = True
    stats = update(run)
    assert (stats['restored_originals'], stats['stored_originals']) == (1, 3)
    assert state(repo)['schema_version'] == 2 and git(repo, 'rev-parse', 'refs/heads/main') == head
    # A lost store of a schema 2 state takes the same step.
    shutil.rmtree(root / 'originals')
    refused(root, repo, cache, 'run with --restore-originals')
    run = options(root, CORPUS, repo, cache)
    run.restore_originals = True
    assert update(run)['stored_originals'] == 3
    add(cache, CORPUS, NEW)
    assert update(options(root, CORPUS, repo, cache))['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', CORPUS, {**BASE, **NEW})
    assert_same(repo, expected)


def test_laws_refuse_the_original_options(root):
    from .test_enforcement_update import LAWS, adopted as laws_adopted

    repo, cache = laws_adopted(root, 'laws', LAWS)
    assert state(repo)['schema_version'] == 1 and 'observed' not in state(repo)
    run = options(root, 'laws', repo, cache)
    run.originals = root / 'originals'
    with pytest.raises(EnforcementUpdateError, match='admrules only'):
        update(run)


def test_store_inside_the_cache_is_refused(root):
    repo, manifest, cache = baseline(root, BASE)
    run = options(root, CORPUS, repo, cache, manifest)
    run.originals = cache / 'originals'
    with pytest.raises(EnforcementUpdateError, match='outside the cache'):
        update(run)


# ----------------------------------------------------------------------------
# Procedures after a refusal


def readopt(root, repo, cache, sources, name):
    """Build the current cache again and adopt it with a new store, as the README procedure says."""
    output, manifest, _ = full_build(root / name, CORPUS, sources)
    shutil.rmtree(repo)
    shutil.copytree(output, repo)
    run = options(root, CORPUS, repo, cache, manifest)
    run.originals = root / f'{name}-originals'
    run.work_dir = root / f'{name}-work'
    update(run)
    run = options(root, CORPUS, repo, cache)
    run.originals, run.work_dir = root / f'{name}-originals', root / f'{name}-work'
    return run


@pytest.mark.parametrize('case', ['body', 'delete', 'retire'])
def test_current_cache_readoption_after_a_refused_published_change(root, case):
    repo, _, cache = adopted(root)
    sources = dict(BASE)
    if case == 'body':
        sources['2001'] = BASE['2001'].replace('본문1'.encode(), '본문9'.encode())
        (cache / '2001.xml').write_bytes(sources['2001'])
        message = 'A published source changed: 2001.xml'
    else:
        if case == 'retire':
            (cache / 'retired').mkdir()
            (cache / '2001.xml').rename(cache / 'retired' / '2001.xml')
            sources['retired/2001'] = sources['2001']
        else:
            (cache / '2001.xml').unlink()
        del sources['2001']
        message = 'A published source is missing from the cache: 2001.xml'
    refused(root, repo, cache, message)
    run = readopt(root, repo, cache, sources, 'current')
    add(cache, CORPUS, NEW)
    assert update(run)['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', CORPUS, {**sources, **NEW})
    assert_same(repo, expected)


def test_original_rebuild_after_a_policy_refusal(root):
    # The full build turns the published retired copy into a shadowed copy of the new active file.
    sources = {**BASE, 'retired/2001': BASE['2001']}
    del sources['2001']
    repo, _, cache = adopted(root, sources)
    (cache / 'retired' / '2001.xml').write_bytes(flip(BASE['2001']))
    add(cache, CORPUS, {'2001': BASE['2001']})
    refused(root, repo, cache, 'A new source changes an existing revision')
    folder = root / 'rebuild'
    folder.mkdir()
    assemble_input(options(root, CORPUS, repo, cache), folder / 'input')
    assert (folder / 'input' / 'retired' / '2001.xml').read_bytes() == BASE['2001']
    output, manifest = compile_dir(folder, folder / 'input')
    shutil.rmtree(repo)
    shutil.copytree(output, repo)
    stats = update(options(root, CORPUS, repo, cache, manifest))
    # The store already holds both copies (same bytes): nothing new.
    assert (stats['stored_originals'], stats['observed_sources']) == (0, 1)
    add(cache, CORPUS, NEW)
    assert update(options(root, CORPUS, repo, cache))['new_sources'] == 1
    expected, _, _ = full_build(root / 'full', CORPUS, {**sources, '2001': BASE['2001'], **NEW})
    assert_same(repo, expected)


def test_assembly_refuses_a_change_beyond_the_status(root):
    repo, _, cache = adopted(root)
    (cache / '1001.xml').write_bytes(BASE['1001'].replace('본문1'.encode(), '본문9'.encode()))
    with pytest.raises(EnforcementUpdateError, match='A published source changed'):
        assemble_input(options(root, CORPUS, repo, cache), root / 'input')


# ----------------------------------------------------------------------------
# Date index reading


def test_main_must_be_the_exact_branch(root):
    repo, _, cache = adopted(root)
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    git(repo, 'update-ref', '-d', 'refs/heads/main')
    git(repo, 'update-ref', 'refs/tags/refs/heads/main', head)
    assert enforcement_update.Git(repo).ref(enforcement_update.MAIN) is None
    with pytest.raises(EnforcementUpdateError, match='no main branch'):
        update(options(root, CORPUS, repo, cache))


def replaced_index(repo, change):
    head = git(repo, 'rev-parse', 'refs/heads/main').strip()
    paths = git(repo, 'ls-tree', '-r', '--name-only', head, '--', '.legalize/date-index/').splitlines()
    path = paths[0]
    data = change(git(repo, 'show', f'{head}:{path}'))
    stream = (f'commit refs/heads/main\ncommitter Test <test@example.invalid> 1800000000 +0000\ndata 4\ntest\n'
              f'from {head}\nM 100644 inline {path}\n').encode() + b'data ' + str(len(data.encode())).encode() \
        + b'\n' + data.encode() + b'\n\ndone\n'
    subprocess.run(['git', 'fast-import', '--quiet'], cwd=repo, input=stream, check=True, capture_output=True)
    return enforcement_update.Git(repo), git(repo, 'rev-parse', 'refs/heads/main').strip()


@pytest.mark.parametrize('corpus,field,order', [(CORPUS, 'copy_id', 'first'), (CORPUS, 'copy_id', 'last'),
                                                (CORPUS, 'source_path', 'first'), (CORPUS, 'source_path', 'last'),
                                                ('laws', 'copy_id', 'last')])
def test_date_index_refuses_a_repeated_field(root, corpus, field, order):
    from .test_enforcement_update import LAWS
    repo, _, _ = full_build(root / 'base', corpus, BASE if corpus == CORPUS else LAWS)

    def change(text):
        value = json.loads(text)
        correct = f'"{field}": {json.dumps(value["revisions"][0][field] if field == "copy_id" else value["revisions"][0]["occurrences"][0][field], ensure_ascii=False)}'
        wrong = f'"{field}": "{"0" * 64}"'
        before, found, after = text.rpartition(correct)
        assert found
        pair = [correct, wrong] if order == 'first' else [wrong, correct]
        return before + ', '.join(pair) + after

    target, head = replaced_index(repo, change)
    with pytest.raises(EnforcementUpdateError, match='unique fields'):
        enforcement_update.read_index(target, head, corpus)


def test_date_index_refuses_a_repeated_source_in_one_copy(root):
    repo, _, _ = full_build(root / 'base', CORPUS, BASE)

    def change(text):
        value = json.loads(text)
        occurrences = value['revisions'][0]['occurrences']
        occurrences.append(dict(occurrences[0]))
        return json.dumps(value, ensure_ascii=False, indent=2)

    target, head = replaced_index(repo, change)
    with pytest.raises(EnforcementUpdateError, match='repeats one source in a revision copy'):
        enforcement_update.read_index(target, head, CORPUS)
