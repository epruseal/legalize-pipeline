"""Exercise the incremental source policy with local Git and synthetic XML."""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import requests

from admrules import api_client, cache, fetch_cache, source_run, update
from admrules.converter import xml_to_markdown
from admrules.import_admrules import build_commit_msg, import_from_cache, metadata_from_raw
from admrules.snapshot import RebuildRequired
from core import http, publication, quota_budget
from tests.test_admrules.test_snapshot import detail, init_repo, source_row
from tests.test_core.test_compiler_integration import git


@pytest.fixture
def conflict(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    monkeypatch.setattr(quota_budget, 'STATE_FILE', tmp_path / 'quota.json')
    monkeypatch.setattr(quota_budget, 'DEFAULT_DAILY_BUDGET', 1000)
    first = detail('1', name='첫 규정')
    cache.put_detail('1', first)
    import_from_cache(repo, serials=['1'], commit=True)
    git(repo, 'commit', '--amend', '-qm', '고시: 첫 규정\n\n행정규칙일련번호: 1')
    old = next(repo.rglob('본문.md'))
    second = detail('1', name='둘째 규정')
    new = old.parents[1] / '둘째 규정' / '본문.md'
    new.parent.mkdir()
    old.unlink()
    new.write_text(xml_to_markdown(second))
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(second)))
    case = SimpleNamespace(repo=repo, old=old, new=new, first=first, second=second,
                           response=detail('1', name='새 규정'), calls=[], current='1')
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: [source_row(case.current)])
    monkeypatch.setattr(api_client, 'LAW_API_KEY', 'mock')
    monkeypatch.setattr(api_client._throttle, 'wait', lambda: None)
    monkeypatch.setattr(http.time, 'sleep', lambda _: None)

    def request(url, *, params, timeout):
        case.calls.append(params['ID'])
        response = requests.Response()
        response.status_code = 200
        response._content = case.response
        return response

    monkeypatch.setattr(http.requests, 'get', request)
    return case


def correction(case, response):
    """Return a run that corrects the current document of the fixture with ``response``."""
    run = source_run.SourceRun(publication.publication_state(case.repo))
    run.capture('1', response)
    run.targets['1'] = '123'
    return run


def evidence():
    return cache.CACHE_DIR / 'source-evidence'


def files(root):
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob('*') if path.is_file()}


@pytest.mark.parametrize('choice', ['first', 'second', 'response'])
def test_correction_stays_after_restart(conflict, choice):
    """The source corrects the current document once. The next run does not request or change it again."""
    case = conflict
    case.response = getattr(case, choice)
    initial = git(case.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == ['1']
    assert list(case.repo.rglob('본문.md'))[0].read_bytes() == xml_to_markdown(case.response).encode()
    assert len(list(case.repo.rglob('본문.md'))) == 1
    assert case.new.exists() == (choice == 'second')
    head = git(case.repo, 'rev-parse', 'HEAD')
    assert (head == initial) == (choice == 'second')
    publication._SESSION_RECORDS.clear()
    assert len(publication.publication_state(case.repo).originals['123', '1']) == 2
    assert update.run(repo=case.repo, commit=True)['snapshot_committed'] == 0
    assert case.calls == ['1'] and quota_budget.used_today() == 1
    assert git(case.repo, 'rev-parse', 'HEAD') == head
    assert source_run.active.get() is None
    assert len(list((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))) == (choice != 'second')


@pytest.mark.parametrize('bad', [detail('2'), detail('1').replace(b'123', b'456'), b'<Law/>',
                                 detail('1', amendment='폐지', code='200404')])
def test_wrong_source_preserves_history_and_cache(conflict, bad):
    conflict.response = bad
    head = git(conflict.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RuntimeError):
        update.run(repo=conflict.repo, commit=True)
    assert cache.get_detail('1') == conflict.first
    assert git(conflict.repo, 'rev-parse', 'HEAD') == head
    assert set(conflict.calls) == {'1'}


@pytest.mark.parametrize('received', [False, True])
def test_past_revision_does_not_stop_the_update(conflict, caplog, received):
    """History keeps a published past revision. Only the log names a response that differs from it (#180)."""
    conflict.current = '2'
    cache.put_detail('2', detail('2', issue='20240201', name='둘째 규정'))
    import_from_cache(conflict.repo, serials=['2'], commit=True)
    conflict.response = detail('1', name='옛 규정', status='N')
    if received:
        (cache.CACHE_DIR / '1.xml').unlink()  # The update requests an absent published detail (#29).
    head = git(conflict.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert git(conflict.repo, 'rev-parse', 'HEAD') == head
    assert conflict.calls == ['1'] * received
    assert cache.get_detail('1') == (conflict.response if received else conflict.first)
    assert ('changed published past revisions; the history stays: count=1 serials=1' in caplog.text) == received
    assert not list((cache.CACHE_DIR / 'source-evidence').glob('*/1.*'))


def test_receipt_rejects_changed_evidence(conflict):
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    receipt = next((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))
    expected = source_run.digest(receipt.read_bytes())
    assert source_run.replay(receipt.parent, '1', expected)[0] == conflict.response
    receipt.with_suffix('.xml').write_bytes(conflict.first)
    with pytest.raises(RebuildRequired):
        source_run.replay(receipt.parent, '1', expected)


def test_exemption_cannot_replace_source(conflict, monkeypatch):
    monkeypatch.setattr(update.absent_published_details, 'SOURCE_ABSENT_PUBLISHED_SERIALS', {'1'})
    (cache.CACHE_DIR / '1.xml').unlink()
    monkeypatch.setattr(update, 'fetch_details', lambda *a, **kw: SimpleNamespace(snapshot=lambda: (0, 0, 0)))
    conflict.response = b'<Law/>'
    with pytest.raises(RuntimeError):
        update.run(repo=conflict.repo, commit=True)
    assert not (cache.CACHE_DIR / '1.xml').exists()


def test_last_attempt_is_shared(conflict, monkeypatch):
    monkeypatch.setattr(quota_budget, 'DEFAULT_DAILY_BUDGET', 2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(source_run.charge_attempt) for _ in range(2)]
    assert sum(f.exception() is None for f in calls) == 1
    with pytest.raises(RuntimeError, match='quota guardrail'):
        update.run(repo=conflict.repo, commit=True)
    assert not conflict.calls and quota_budget.used_today() == 1


def test_retry_cannot_spend_past_limit(conflict, monkeypatch):
    monkeypatch.setattr(quota_budget, 'DEFAULT_DAILY_BUDGET', 3)
    quota_budget.record_requests(1, corpus='admrules')
    conflict.response = b'<html>maintenance</html>'
    with pytest.raises(RuntimeError, match='quota guardrail'):
        update.run(repo=conflict.repo, commit=True)
    assert conflict.calls == ['1'] and quota_budget.used_today() == 2
    assert cache.get_detail('1') == conflict.first


def test_detail_worker_charges_once_and_reuses_live_response(conflict):
    (cache.CACHE_DIR / '1.xml').unlink()
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert quota_budget.used_today() == 1
    assert conflict.calls == ['1']
    assert cache.get_detail('1') == conflict.response


def test_refuse_mixed_runs_or_changed_bytes(conflict):
    first = correction(conflict, conflict.first)
    with pytest.raises(RebuildRequired, match='Conflicting'):
        first.capture('1', conflict.second)
    first.decide(conflict.repo, {'123': '1'})
    other = correction(conflict, conflict.second)
    other.decide(conflict.repo, {'123': '1'})
    expected = first.decisions['123', '1'][1]
    with pytest.raises(RebuildRequired):
        source_run.replay(other.directory, '1', expected)
    first.directory.joinpath('1.md').write_bytes(b'changed')
    with pytest.raises(RebuildRequired):
        first.finalize()
    assert cache.get_detail('1') == conflict.first


def test_missing_attachment_evidence(conflict, monkeypatch):
    run = correction(conflict, conflict.first)
    monkeypatch.setattr(source_run, 'effective_rendering', lambda: True)
    monkeypatch.setattr(source_run, 'document_fields', lambda *a, **k: {'첨부파일': [{'원문상태': '미수집'}]})
    with pytest.raises(RebuildRequired, match='attachment'):
        run.decide(conflict.repo, {'123': '1'})


def test_same_path_two_blobs(conflict):
    conflict.old.parent.mkdir(exist_ok=True)
    conflict.new.rename(conflict.old)
    git(conflict.repo, 'add', '-A')
    git(conflict.repo, 'commit', '--amend', '-q', '--no-edit')
    entries = publication.publication_state(conflict.repo).originals['123', '1']
    assert len(entries) == 2 and len({path for path, _ in entries}) == 1
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert not conflict.old.exists()


@pytest.mark.parametrize('damage', ['changed', 'missing', 'unlinked', 'ok'])
def test_source_attachment_bytes(conflict, attachment_store, damage):
    from core import attachments
    from tests.test_admrules.test_attachments import XML

    attachment_store.converted('77', '첨부 본문')
    file = attachments.key_dir(attachment_store.root, '77') / 'file.bin'
    conflict.response = XML.encode()
    if damage == 'changed':
        file.write_bytes(b'X' * file.stat().st_size)
    elif damage == 'missing':
        file.unlink()
    elif damage == 'unlinked':
        conflict.response = XML.replace('</AdmRulService>', '<별표><별표제목>누락</별표제목></별표></AdmRulService>').encode()
    head = git(conflict.repo, 'rev-parse', 'HEAD')
    with attachments.configured(attachment_store.root):
        if damage == 'ok':
            assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
            return
        with pytest.raises(RebuildRequired, match='attachment'):
            update.run(repo=conflict.repo, commit=True)
    assert git(conflict.repo, 'rev-parse', 'HEAD') == head
    assert cache.get_detail('1') == conflict.first


def test_publish_rejection_keeps_detail(conflict, monkeypatch):
    from admrules import publication as publisher
    real = publisher.publish

    def reject(repo, expected, candidate):
        (repo / 'concurrent').write_text('other writer')
        real(repo, expected, candidate)

    monkeypatch.setattr(publisher, 'publish', reject)
    head = git(conflict.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RuntimeError, match='worktree changed'):
        update.run(repo=conflict.repo, commit=True)
    assert git(conflict.repo, 'rev-parse', 'HEAD') == head
    assert cache.get_detail('1') == conflict.first


def test_source_path_uses_suffix_for_other_owner(conflict, monkeypatch):
    owner = conflict.response.replace(b'123', b'456').replace('번호>1<'.encode(), '번호>2<'.encode())
    cache.put_detail('2', owner)
    assert import_from_cache(conflict.repo, serials=['2'], commit=True)['committed'] == 1
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: [source_row('1'), source_row('2', 행정규칙ID='456')])
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert {p.parent.name for p in conflict.repo.rglob('본문.md')} == {'새 규정', '새 규정_1'}


def test_partial_detail_write_rolls_back(conflict, monkeypatch):
    run = source_run.SourceRun(publication.publication_state(conflict.repo))
    run.capture('1', conflict.response)
    run.capture('2', detail('2'))
    real = cache.put_detail

    def write(serial, raw):
        if serial == '2':
            raise OSError('disk full')
        real(serial, raw)

    monkeypatch.setattr(cache, 'put_detail', write)
    with pytest.raises(OSError, match='disk full'):
        with run.staged_details(conflict.repo):
            pytest.fail('published incomplete cache')
    assert cache.get_detail('1') == conflict.first
    assert cache.get_detail('2') is None


@pytest.mark.parametrize('blank', ['kind', 'name'])
def test_blank_kind_or_name_does_not_publish(conflict, blank):
    conflict.response = detail('1', **{blank: ' '})
    head = git(conflict.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Invalid source detail'):
        update.run(repo=conflict.repo, commit=True)
    assert cache.get_detail('1') == conflict.first
    assert git(conflict.repo, 'rev-parse', 'HEAD') == head


@pytest.mark.parametrize('error', ['AttachmentCacheError', 'AttachmentPending'])
def test_attachment_failure_preserves_snapshot(conflict, monkeypatch, error):
    """A damaged cache and a transient failure (#188) change neither the repository nor the active cache."""
    from admrules import snapshot
    from core import attachments
    from core.attachments import PreparationOptions

    (cache.CACHE_DIR / '1.xml').unlink()
    monkeypatch.setattr(update, 'configure_preparation_rendering', lambda: None)

    def fail(*args):
        raise getattr(attachments, error)('failed preparation')

    monkeypatch.setattr(update, 'prepare_attachments', fail)
    head = git(conflict.repo, 'rev-parse', 'HEAD')
    with pytest.raises(getattr(attachments, error)):
        update.run(repo=conflict.repo, commit=True, attachment_preparation=PreparationOptions())
    assert git(conflict.repo, 'rev-parse', 'HEAD') == head and not git(conflict.repo, 'status', '--porcelain')
    assert not (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).exists()
    assert cache.get_detail('1') is None


def test_retry_requests_the_targets_again_and_drops_the_first_reading(conflict, monkeypatch):
    """A retry must not mix the responses of two source versions (#156)."""
    case = conflict
    waits = []
    monkeypatch.setattr(fetch_cache, 'sleep', waits.append)
    late = detail('1', name='다시 받은 규정')
    listings = []

    def listing(**kwargs):
        if 'date_range' in kwargs:
            listings.append(source_run.active.get().directory)
            if len(listings) == 2:
                case.response = late
        return [source_row('1', 행정규칙ID='123' if len(listings) == 2 else '999')]

    monkeypatch.setattr(update, 'fetch_all_current', listing)
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    first, second = listings
    assert first != second and waits == []
    assert case.calls == ['1', '1'] and quota_budget.used_today() == 2
    # Only the second reading has a decision, and only it reaches the cache and the current tree.
    assert [path.parent.name for path in evidence().glob('*/1.json')] == [second.name]
    assert not first.exists()
    assert cache.get_detail('1') == late
    assert [path.read_bytes() for path in case.repo.rglob('본문.md')] == [xml_to_markdown(late).encode()]


def test_failed_retry_keeps_the_branch_the_cache_and_the_snapshot(conflict, monkeypatch):
    case = conflict
    head = git(case.repo, 'rev-parse', 'HEAD')
    before = cache.get_detail('1')
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: [source_row('1', 행정규칙ID='999')])
    with pytest.raises(RebuildRequired, match='Cannot hold admrule 123/1'):  # The cache does not have the detail of the document.
        update.run(repo=case.repo, commit=True)
    assert case.calls == ['1', '1']
    assert git(case.repo, 'rev-parse', 'HEAD') == head
    assert cache.get_detail('1') == before
    assert not (cache.CACHE_DIR / 'current_snapshot.json').exists()
    assert source_run.active.get() is None


def test_new_collection_cannot_spend_past_the_daily_limit(conflict, monkeypatch):
    """A new collection checks the shared daily limit before it requests the targets again."""
    case = conflict
    monkeypatch.setattr(quota_budget, 'DEFAULT_DAILY_BUDGET', 2)
    before = cache.get_detail('1')
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: [source_row('1', 행정규칙ID='999')])
    with pytest.raises(quota_budget.DailyLimitExceeded):
        update.run(repo=case.repo, commit=True)
    assert case.calls == ['1'] and quota_budget.used_today() == 1
    assert cache.get_detail('1') == before


def test_missing_target_is_requested_again_after_a_pause(conflict, monkeypatch):
    case = conflict
    waits = []
    monkeypatch.setattr(api_client, 'sleep', lambda _: None)
    good, case.response = case.response, '<Law>일치하는 행정규칙이 없습니다.</Law>'.encode()
    monkeypatch.setattr(fetch_cache, 'sleep', lambda delay: (waits.append(delay), setattr(case, 'response', good)))
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert waits == [30] and case.calls == ['1', '1', '1']
    assert quota_budget.used_today() == 3
    assert cache.get_detail('1') == good


def test_only_receipts_and_the_newest_unpublished_folders_stay(conflict, monkeypatch):
    """Runs that stop each day keep three folders. The next publication removes them, but not the receipts (#200)."""
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    receipts = files(evidence())
    assert {name.partition('/')[2] for name in receipts} == {'1.xml', '1.md', '1.json'}
    folders = []

    def stop(*args, **kwargs):
        folders.append(source_run.active.get().directory)
        raise RuntimeError('stopped')

    with monkeypatch.context() as patch:
        patch.setattr(update, 'import_from_cache', stop)
        for _ in range(5):
            with pytest.raises(RuntimeError, match='stopped'):
                update.run(repo=conflict.repo, commit=True)
    assert set((evidence() / 'unpublished').iterdir()) == set(folders[-3:])
    assert receipts.items() <= files(evidence()).items()
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert files(evidence()) == receipts
    assert not (evidence() / 'unpublished').exists()


def test_folders_of_a_retry_and_of_a_failed_removal_are_removed_later(conflict, monkeypatch):
    """The retries of one run count as folders. The next publication removes what one could not remove (#200)."""
    monkeypatch.setattr(fetch_cache, 'sleep', lambda _: None)
    unpublished = evidence() / 'unpublished'
    with monkeypatch.context() as patch:
        patch.setattr(update, 'fetch_all_current', lambda **kwargs: [source_row('1', 행정규칙ID='999')])
        for _ in range(2):
            with pytest.raises(RebuildRequired, match='Cannot hold admrule 123/1'):
                update.run(repo=conflict.repo, commit=True)
    assert len(conflict.calls) == 4 and len(list(unpublished.iterdir())) == 3
    oldest = min(unpublished.iterdir(), key=lambda path: path.stat().st_mtime_ns)
    oldest.chmod(0o555)  # Neither the limit nor the publication can empty this folder.
    try:
        assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
        assert list(unpublished.iterdir()) == [oldest]
    finally:
        oldest.chmod(0o755)
    receipts = {name: data for name, data in files(evidence()).items() if not name.startswith('unpublished/')}
    assert len(receipts) == 3
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert files(evidence()) == receipts and not unpublished.exists()


@pytest.mark.parametrize('case', ['published', 'rejected', 'disk full', 'checkout incomplete', 'branch switched'])
def test_receipts_stay_only_with_their_commits(conflict, monkeypatch, case):
    """The folder has its place before the publication. It goes back only if the branch did not move (#200)."""
    from admrules import publication as branch
    from admrules.snapshot import SNAPSHOT_NAME

    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    earlier = files(evidence())
    cache.put_detail('1', conflict.first)
    (cache.CACHE_DIR / SNAPSHOT_NAME).write_bytes((cache.CACHE_DIR / SNAPSHOT_NAME).read_bytes() + b'\n')
    conflict.response = detail('1', name='다른 규정')
    before = files(cache.CACHE_DIR)
    git(conflict.repo, 'branch', 'other')
    head, publish, write, run, during = git(conflict.repo, 'rev-parse', 'HEAD'), branch.publish, source_run.atomic_write_bytes, subprocess.run, []

    def observed_publish(*args):
        during.extend(name for name in files(evidence()).keys() - earlier.keys() if name.endswith('1.json'))
        if case == 'rejected':
            raise RuntimeError('rejected')
        publish(*args)

    def full_disk(path, content):
        if case == 'disk full' and path == cache.CACHE_DIR / SNAPSHOT_NAME:
            raise OSError('disk full')
        write(path, content)

    def broken_checkout(command, *args, **kwargs):
        if case == 'checkout incomplete' and 'read-tree' in command:
            raise subprocess.CalledProcessError(1, command)
        result = run(command, *args, **kwargs)
        if case == 'branch switched' and 'update-ref' in command:
            git(conflict.repo, 'symbolic-ref', 'HEAD', 'refs/heads/other')
        return result

    with monkeypatch.context() as patch:
        patch.setattr(branch, 'publish', observed_publish)
        patch.setattr(source_run, 'atomic_write_bytes', full_disk)
        patch.setattr(branch.subprocess, 'run', broken_checkout)
        if case == 'published':
            assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
        else:
            with pytest.raises((RuntimeError, OSError), match='rejected|disk full|checkout is incomplete'):
                update.run(repo=conflict.repo, commit=True)
    advanced = case in ('published', 'checkout incomplete', 'branch switched')
    assert (git(conflict.repo, 'rev-parse', 'main') != head) == advanced
    receipt, = (path for path in evidence().rglob('1.json') if path.relative_to(evidence()).as_posix() not in earlier)
    assert receipt.parent.parent == (evidence() if advanced else evidence() / 'unpublished')
    assert during == ([] if case == 'disk full' else [f'{receipt.parent.name}/1.json'])
    expected = source_run.digest(receipt.read_bytes())
    assert source_run.replay(receipt.parent, '1', expected)[0] == conflict.response
    if case != 'published':
        assert {name: data for name, data in files(cache.CACHE_DIR).items() if 'source-evidence' not in name} == {
            name: data for name, data in before.items() if 'source-evidence' not in name}
    if case in ('checkout incomplete', 'branch switched'):
        git(conflict.repo, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        git(conflict.repo, 'reset', '-q', '--hard')
    assert update.run(repo=conflict.repo, commit=True)['errors'] == 0
    assert earlier.items() <= files(evidence()).items() and not (evidence() / 'unpublished').exists()
    assert receipt.exists() == advanced
    if advanced:
        assert source_run.replay(receipt.parent, '1', expected)[0] == conflict.response
