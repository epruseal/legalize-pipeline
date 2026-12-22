"""A source that reissues the rule ID of one serial (#116)."""

import json
import logging
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import requests

from admrules import api_client, cache, identity_reissue, source_run, update
from admrules.converter import xml_to_markdown
from admrules.import_admrules import build_commit_msg, import_from_cache, metadata_from_raw, verify_original
from admrules.snapshot import RebuildRequired
from core import http, publication, quota_budget
from tests.test_admrules.test_snapshot import detail as plain_detail
from tests.test_admrules.test_snapshot import init_repo, source_row
from tests.test_core.test_compiler_integration import git

OLD, NEW = '123', '456'


def detail(serial, **kwargs) -> bytes:
    """Add the organization code and issue number that rule A compares."""
    return plain_detail(serial, **kwargs).replace(
        '</소관부처명>'.encode(), '</소관부처명><소관부처코드>1320000</소관부처코드><발령번호>2024-1</발령번호>'.encode())


def reissue(raw: bytes, identity: str = NEW) -> bytes:
    return raw.replace(f'<행정규칙ID>{OLD}</행정규칙ID>'.encode(), f'<행정규칙ID>{identity}</행정규칙ID>'.encode())


def commit_body(repo, path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml_to_markdown(raw))
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(raw)))


@pytest.fixture
def reissued(tmp_path, monkeypatch):
    """Publish serial 1 as OLD at two paths, then as NEW at the first path."""
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    monkeypatch.setattr(quota_budget, 'STATE_FILE', tmp_path / 'quota.json')
    monkeypatch.setattr(quota_budget, 'DEFAULT_DAILY_BUDGET', 1000)
    monkeypatch.setattr(identity_reissue, '_DEFAULT_PATH', tmp_path / 'exceptions.yaml')
    identity_reissue.load_exceptions.cache_clear()
    first = detail('1', issue='20240101')
    cache.put_detail('1', first)
    import_from_cache(repo, serials=['1'], commit=True)
    base = next(repo.rglob('본문.md'))
    suffix = base.parents[1] / f'{base.parent.name}_1' / '본문.md'
    commit_body(repo, suffix, first)
    suffix.unlink()
    commit_body(repo, base, reissue(first))
    case = SimpleNamespace(repo=repo, base=base, first=first, response=reissue(first), calls=[],
                           current=source_row('1', 행정규칙ID=NEW), tmp=tmp_path)
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: [case.current])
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
    yield case
    identity_reissue.load_exceptions.cache_clear()


def write_exception(case, identities=(OLD, NEW), expires=None, serial='1'):
    expires = expires or (date.today() + timedelta(days=30)).isoformat()
    listed = ', '.join(f'"{item}"' for item in identities)
    (case.tmp / 'exceptions.yaml').write_text(
        'entries:\n'
        f'  - serial: "{serial}"\n'
        f'    identities: [{listed}]\n'
        '    reason: "test"\n'
        '    approval: "https://github.com/example/repo/issues/1#issuecomment-1"\n'
        f'    expires_on: "{expires}"\n', encoding='utf-8')
    identity_reissue.load_exceptions.cache_clear()


def test_fixture_has_two_ids_and_ambiguous_old_paths(reissued):
    state = publication.publication_state(reissued.repo)
    assert publication.revision_evidence(state)['1'] == {('admrules', OLD), ('admrules', NEW)}
    assert len(state.originals[OLD, '1']) == 2 and len(state.originals[NEW, '1']) == 1
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        source_run.SourceRun(state)


def test_rule_a_accepts_source_id(reissued, caplog):
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with caplog.at_level(logging.INFO, logger='admrules.identity_reissue'):
        assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert reissued.calls == ['1']
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head
    assert reissued.base.read_bytes() == xml_to_markdown(reissued.response).encode()
    receipts = list((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_bytes())
    assert receipt['identity'] == OLD and receipt['path'] == reissued.base.relative_to(reissued.repo).as_posix()
    assert f'serial=1 canonical={NEW} previous={OLD}' in caplog.text
    publication._SESSION_RECORDS.clear()
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert reissued.calls == ['1', '1'] and quota_budget.used_today() == 2
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head


def test_rule_a_reads_unmarked_bodies(reissued):
    """A body without commit markers is not an original, but rule A still compares it."""
    other = reissued.base.parents[1] / '다른 경로' / '본문.md'
    other.parent.mkdir()
    other.write_text(xml_to_markdown(reissue(detail('1', issue='20240303'))))
    git(reissued.repo, 'add', '-A')
    git(reissued.repo, 'commit', '-qm', '현행 스냅샷: 표식 없음')
    other.unlink()
    git(reissued.repo, 'add', '-A')
    git(reissued.repo, 'commit', '-qm', '정리: 표식 없음')
    publication._SESSION_RECORDS.clear()
    state = publication.publication_state(reissued.repo)
    assert len(state.originals[NEW, '1']) == 1
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=reissued.repo, commit=True)


@pytest.mark.parametrize('change', [
    {'name': '다른 규정'}, {'issue': '20240202'},
])
def test_rule_a_rejects_other_edition_from_source(reissued, change):
    reissued.response = reissue(detail('1', **{'issue': '20240101', **change}))
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Invalid source detail'):
        update.run(repo=reissued.repo, commit=True)
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head
    assert cache.get_detail('1') == reissued.first


def test_rule_a_rejects_third_id(reissued):
    reissued.response = reissue(reissued.first, '789')
    reissued.current = source_row('1', 행정규칙ID='789')
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Invalid source detail'):
        update.run(repo=reissued.repo, commit=True)
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head


def test_source_returning_to_old_id_keeps_head(reissued):
    """Out of scope: HEAD still holds the canonical body of the other ID, so the run stops."""
    reissued.response = reissued.first
    reissued.current = source_row('1', 행정규칙ID=OLD)
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired):
        update.run(repo=reissued.repo, commit=True)
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head


def publish_other_edition(case):
    """Make the NEW publication a different edition, like serial 1021011000."""
    other = reissue(detail('1', issue='20240303'))
    case.base.write_text(xml_to_markdown(other))
    git(case.repo, 'add', '-A')
    git(case.repo, 'commit', '-q', '--amend', '-m', build_commit_msg(metadata_from_raw(other)))
    case.response = other
    return other


def test_edition_needs_all_four_fields(reissued):
    assert identity_reissue.edition(xml_to_markdown(plain_detail('1')).encode()) is None
    assert identity_reissue.edition(xml_to_markdown(detail('1')).encode()) == (
        '금융감독원 규정', '1320000', '2024-1', '2024-01-01')


def test_rule_a_rejects_published_editions_that_differ(reissued):
    publish_other_edition(reissued)
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=reissued.repo, commit=True)
    assert reissued.calls == []


def test_rule_b_accepts_listed_serial(reissued):
    other = publish_other_edition(reissued)
    write_exception(reissued)
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert reissued.base.read_bytes() == xml_to_markdown(other).encode()


@pytest.fixture
def overwritten(tmp_path, reissued):
    """Like serial 1021011000: NEW at two paths with two editions, OLD once in between."""
    repo = tmp_path / 'overwritten'
    init_repo(repo)
    from admrules.converter import get_admrule_path
    first = reissue(detail('1', issue='20220101'))
    p1 = repo / '기관가' / '_본부' / '세칙' / '규정' / '본문.md'
    p2 = repo / get_admrule_path(metadata_from_raw(first), registry={})
    commit_body(repo, p1, first)
    p1.unlink()
    commit_body(repo, p2, detail('1', issue='20240101'))
    latest = reissue(detail('1', issue='20240303'))
    commit_body(repo, p2, latest)
    reissued.repo, reissued.base, reissued.response = repo, p2, latest
    reissued.first = None
    state = publication.publication_state(repo)
    assert len(state.originals[NEW, '1']) == 2 and len(state.originals[OLD, '1']) == 1
    return reissued


def test_rule_b_overwritten_serial(overwritten):
    head = git(overwritten.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=overwritten.repo, commit=True)
    write_exception(overwritten)
    publication._SESSION_RECORDS.clear()
    assert update.run(repo=overwritten.repo, commit=True)['errors'] == 0
    assert git(overwritten.repo, 'rev-parse', 'HEAD') == head
    assert overwritten.calls == ['1']
    assert [p.relative_to(overwritten.repo) for p in overwritten.repo.rglob('본문.md')] == [
        overwritten.base.relative_to(overwritten.repo)]


@pytest.mark.parametrize('kind', ['expired', 'identities', 'serial'])
def test_rule_b_rejects_unmatched_entry(reissued, kind):
    publish_other_edition(reissued)
    if kind == 'expired':
        write_exception(reissued, expires=date.today().isoformat())
    elif kind == 'identities':
        write_exception(reissued, identities=(OLD, '789'))
    else:
        write_exception(reissued, serial='2')
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=reissued.repo, commit=True)


def test_rule_b_rejects_source_id_outside_list(reissued):
    publish_other_edition(reissued)
    write_exception(reissued)
    reissued.response = reissue(reissued.response, '789')
    reissued.current = source_row('1', 행정규칙ID='789')
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RuntimeError, match='Invalid source detail|identity mismatch'):
        update.run(repo=reissued.repo, commit=True)
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head


def test_repeal_evidence_is_not_a_reissue(reissued):
    state = publication.publication_state(reissued.repo)
    evidence = {'1': {('admrules', OLD), ('admrules_repeal', NEW)}}
    assert identity_reissue.reissued_identities(reissued.repo, state.originals, state.fields, evidence, '1') is None


def entry_for(case, raw, path=None):
    return {'serial': '1', 'identity': metadata_from_raw(raw)['행정규칙ID'], 'repeal': False,
            'rel_path': path or case.base.relative_to(case.repo).as_posix(),
            'markdown': xml_to_markdown(raw)}


def test_verify_original_uses_canonical_publication(reissued):
    state = publication.publication_state(reissued.repo)
    evidence = publication.revision_evidence(state)
    verify_original(reissued.repo, entry_for(reissued, reissued.response), state.originals, evidence)
    changed = reissue(detail('1', issue='20240101')).replace('본문 1'.encode(), '바뀐 본문'.encode())
    with pytest.raises(RebuildRequired, match='original publication body differs'):
        verify_original(reissued.repo, entry_for(reissued, changed), state.originals, evidence, selected=True)
    with pytest.raises(RebuildRequired, match='published serial identity changed'):
        verify_original(reissued.repo, entry_for(reissued, reissue(reissued.first, '789')),
                        state.originals, evidence)


@pytest.mark.parametrize('body,error', [
    ('entries:\n  - serial: "1"\n', 'exactly the fields'),
    ('entries:\n  - {serial: "x", identities: ["1", "2"], reason: r, approval: "https://github.com/a", '
     'expires_on: "2030-01-01"}\n', 'digits only'),
    ('entries:\n  - {serial: "1", identities: ["1"], reason: r, approval: "https://github.com/a", '
     'expires_on: "2030-01-01"}\n', 'two or more'),
    ('entries:\n  - {serial: "1", identities: ["1", "2"], reason: r, approval: "none", '
     'expires_on: "2030-01-01"}\n', 'approval'),
    ('entries:\n  - {serial: "1", identities: ["1", "2"], reason: r, approval: "https://github.com/a", '
     'expires_on: "2030-13-01"}\n', 'ISO date'),
    ('entries:\n' + '  - {serial: "1", identities: ["1", "2"], reason: r, approval: "https://github.com/a", '
     'expires_on: "2030-01-01"}\n' * 2, 'duplicate'),
])
def test_exception_schema(tmp_path, body, error):
    path = tmp_path / 'bad.yaml'
    path.write_text(body, encoding='utf-8')
    with pytest.raises(identity_reissue.IdentityReissueSchemaError, match=error):
        identity_reissue.load_exceptions.__wrapped__(path)


def test_shipped_exception_list():
    identity_reissue.load_exceptions.cache_clear()
    entries = identity_reissue.load_exceptions()
    assert set(entries) == {'1021011000'}
    entry = entries['1021011000']
    assert entry['identities'] == frozenset({'102101', '2119111'})
    assert entry['approval'].endswith('issues/116#issuecomment-7933830858')
