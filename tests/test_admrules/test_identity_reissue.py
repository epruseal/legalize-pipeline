"""A source that reissues the rule ID of one serial (#116)."""

import gc
import json
import logging
import re
import weakref
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import requests

from admrules import api_client, cache, identity_reissue, source_run, update
from admrules.converter import get_admrule_path, xml_to_markdown
from admrules.import_admrules import build_commit_msg, import_from_cache, metadata_from_raw
from admrules.api_client import SourceChanged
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


def corrected(raw: bytes) -> bytes:
    """Change the body only. The current document then needs a correction (#180)."""
    assert raw.count('본문 1'.encode()) == 1
    return raw.replace('본문 1'.encode(), '정정 본문'.encode())


def xml(raw: bytes, **fields) -> bytes:
    """Replace the value of single elements."""
    for tag, value in fields.items():
        raw, count = re.subn(f'<{tag}>.*?</{tag}>'.encode(), f'<{tag}>{value}</{tag}>'.encode(), raw)
        assert count == 1, tag
    return raw


def base_path(raw):
    return get_admrule_path(metadata_from_raw(raw), registry={})


def commit_body(repo, path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(xml_to_markdown(raw))
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(raw)))


@pytest.fixture
def reissued(tmp_path, monkeypatch):
    """Publish serial 1 as OLD at two paths, then as NEW at the first path. The source then corrects the body."""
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
    case = SimpleNamespace(repo=repo, base=base, first=first, response=corrected(reissue(first)), calls=[],
                           current=source_row('1', 행정규칙ID=NEW), tmp=tmp_path, responses={}, rows=[])
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: [case.current, *case.rows])
    monkeypatch.setattr(api_client, 'LAW_API_KEY', 'mock')
    monkeypatch.setattr(api_client._throttle, 'wait', lambda: None)
    monkeypatch.setattr(http.time, 'sleep', lambda _: None)

    def request(url, *, params, timeout):
        case.calls.append(params['ID'])
        response = requests.Response()
        response.status_code = 200
        response._content = case.responses.get(params['ID'], case.response)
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


def assert_corrected(case, head):
    """The run made one correction of the current document, and no publication."""
    assert git(case.repo, 'rev-parse', 'HEAD^') == head
    assert git(case.repo, 'log', '-1', '--format=%B').decode().strip() == 'build(admrules): 현행 트리 생성'
    assert list(case.repo.rglob('본문.md')) == [case.base]
    assert case.base.read_bytes() == xml_to_markdown(case.response).encode()


def test_fixture_has_two_ids_and_ambiguous_old_paths(reissued):
    state = publication.publication_state(reissued.repo)
    assert publication.revision_evidence(state)['1'] == {('admrules', OLD), ('admrules', NEW)}
    assert len(state.originals[OLD, '1']) == 2 and len(state.originals[NEW, '1']) == 1
    assert set(source_run.SourceRun(state, reissued.repo).reissued) == {'1'}


def test_equal_document_needs_no_decision(reissued):
    """The document has the selected ID and body. A conflict in history does not stop the run (#180)."""
    reissued.response = reissue(reissued.first)
    write_exception(reissued, identities=(OLD, '789'))  # Neither rule A nor rule B accepts the serial.
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head
    assert not list((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))


def test_rule_a_accepts_source_id(reissued, caplog):
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with caplog.at_level(logging.INFO, logger='admrules.identity_reissue'):
        assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert reissued.calls == ['1']
    assert_corrected(reissued, head)
    receipts = list((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_bytes())
    assert receipt['identity'] == NEW and receipt['path'] == reissued.base.relative_to(reissued.repo).as_posix()
    assert f'serial=1 canonical={NEW} previous={OLD}' in caplog.text
    publication._SESSION_RECORDS.clear()
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert reissued.calls == ['1'] and quota_budget.used_today() == 1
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


FIELDS = {'행정규칙명': '다른 규정', '소관부처코드': '1320001', '발령번호': '2024-2', '발령일자': '20240202'}


@pytest.mark.parametrize('field', FIELDS)
def test_rule_a_rejects_other_edition_from_source(reissued, field):
    reissued.response = xml(reissued.response, **{field: FIELDS[field]})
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


def test_selected_return_to_old_id_corrects_the_document(reissued):
    """HEAD has the document of the other ID. The published IDs include the source ID, so rule A accepts it."""
    reissued.response = reissued.first
    reissued.current = source_row('1', 행정규칙ID=OLD)
    originals = {key: set(value) for key, value in publication.publication_state(reissued.repo).originals.items()}
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert list(reissued.repo.rglob('본문.md')) == [reissued.base]
    assert reissued.base.read_bytes() == xml_to_markdown(reissued.first).encode()
    assert publication.publication_state(reissued.repo).originals == originals


def publish_revision_two(case, **kwargs):
    """Publish serial 2 as the current revision of NEW. Serial 1 is then not selected."""
    second = xml(reissue(detail('2', issue='20240601', **kwargs)), 발령번호='2024-9')
    commit_body(case.repo, case.repo / base_path(second), second)
    cache.put_detail('2', second)
    case.responses['2'] = second
    case.current = source_row('2', 행정규칙ID=NEW)
    return second


def test_nonselected_return_to_old_id_passes(reissued, caplog):
    """A published past revision is not compared (#180). The log names it."""
    publish_revision_two(reissued)
    reissued.response = xml(reissued.first, 현행여부='N')
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    reissued.rows = [source_row('1', 행정규칙ID=OLD, 현행연혁구분='연혁')]
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert 'the history stays: count=1 serials=1' in caplog.text
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head


def test_reselected_revision_returns_to_its_vacant_path(reissued):
    """The previous ID owns no path, so it does not block the path of the canonical ID."""
    second = publish_revision_two(reissued, name='새 이름')
    reissued.base.unlink()
    git(reissued.repo, 'add', '-A')
    git(reissued.repo, 'commit', '-q', '--amend', '--no-edit')
    reissued.responses['2'] = xml(second, 현행여부='N')
    reissued.current = source_row('1', 행정규칙ID=NEW)
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert list(reissued.repo.rglob('본문.md')) == [reissued.base]
    assert reissued.base.read_bytes() == xml_to_markdown(reissued.response).encode()


@pytest.fixture
def single(reissued):
    """Each ID has one original. The cache already has the body with the new ID."""
    repo = reissued.tmp / 'single'
    init_repo(repo)
    base = repo / base_path(reissued.first)
    commit_body(repo, base, reissued.first)
    commit_body(repo, base, reissue(reissued.first))
    cache.put_detail('1', reissue(reissued.first))
    reissued.repo, reissued.base = repo, base
    state = publication.publication_state(repo)
    assert len(state.originals[OLD, '1']) == len(state.originals[NEW, '1']) == 1
    return reissued


@pytest.mark.parametrize('change', [None, {'행정규칙ID': '789'}, {'발령번호': '2024-77'}])
def test_single_originals_need_a_live_response(single, change):
    """The cached detail is not sufficient for a correction. This run must request the source detail."""
    cache.put_detail('1', single.response)
    cached = cache.get_detail('1')
    single.response = xml(single.response, **(change or {}))
    head = git(single.repo, 'rev-parse', 'HEAD')
    if change is None:
        assert update.run(repo=single.repo, commit=True)['errors'] == 0
        assert_corrected(single, head)
        assert len(list((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))) == 1
        assert single.calls == ['1']
    else:
        with pytest.raises((RebuildRequired, SourceChanged)):
            update.run(repo=single.repo, commit=True)
        assert git(single.repo, 'rev-parse', 'HEAD') == head
        assert cache.get_detail('1') == cached


def test_malformed_exception_list_stops_the_run(single):
    (single.tmp / 'exceptions.yaml').write_text('entries: 3\n')
    identity_reissue.load_exceptions.cache_clear()
    with pytest.raises(identity_reissue.IdentityReissueSchemaError):
        update.run(repo=single.repo, commit=True)


def test_both_ids_have_two_originals(reissued):
    """Rule A does not depend on the number of originals of each ID."""
    commit_body(reissued.repo, reissued.base, xml(reissue(reissued.first), 현행여부='N'))
    commit_body(reissued.repo, reissued.base, reissue(reissued.first))
    state = publication.publication_state(reissued.repo)
    assert len(state.originals[OLD, '1']) == len(state.originals[NEW, '1']) == 2
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert_corrected(reissued, head)
    receipts = [json.loads(path.read_bytes()) for path in (cache.CACHE_DIR / 'source-evidence').glob('*/1.json')]
    assert [(item['identity'], item['path']) for item in receipts] == [
        (NEW, reissued.base.relative_to(reissued.repo).as_posix())]


def test_receipt_uses_the_path_of_the_canonical_id(reissued):
    """Another rule owns the base path. The receipt names the published suffix path."""
    owner = xml(detail('9', issue='20230101'), 행정규칙ID='555', 발령번호='2023-7')
    repo = reissued.tmp / 'suffix'
    init_repo(repo)
    base = base_path(reissued.first)
    first = get_admrule_path(metadata_from_raw(reissued.first), registry={base: '555'})
    second = get_admrule_path(metadata_from_raw(reissued.first), registry={base: '555', first: '555'})
    assert len({base, first, second}) == 3
    commit_body(repo, repo / base, owner)
    commit_body(repo, repo / second, reissued.first)
    (repo / second).unlink()
    commit_body(repo, repo / first, reissued.first)
    commit_body(repo, repo / first, reissue(reissued.first))
    cache.put_detail('9', owner)
    reissued.responses['9'] = owner
    reissued.rows = [source_row('9', 행정규칙ID='555')]
    assert update.run(repo=repo, commit=True)['errors'] == 0
    receipt = json.loads(next((cache.CACHE_DIR / 'source-evidence').glob('*/1.json')).read_bytes())
    assert (receipt['identity'], receipt['path']) == (NEW, first)


def test_new_rule_gets_the_vacant_path_of_the_previous_id(reissued):
    """The previous ID has one original, at a path that no document has now."""
    repo = reissued.tmp / 'vacant'
    init_repo(repo)
    base = base_path(reissued.first)
    vacant = get_admrule_path(metadata_from_raw(reissued.first), registry={base: '555'})
    commit_body(repo, repo / vacant, reissued.first)
    (repo / vacant).unlink()
    commit_body(repo, repo / base, reissue(reissued.first))
    reissued.responses['2'] = xml(detail('2', issue='20240601'), 행정규칙ID='789')
    reissued.rows = [source_row('2', 행정규칙ID='789')]
    assert update.run(repo=repo, commit=True)['errors'] == 0
    assert (repo / base).read_bytes() == xml_to_markdown(reissued.response).encode()
    assert (repo / vacant).read_bytes() == xml_to_markdown(reissued.responses['2']).encode()


def test_source_run_does_not_keep_the_publication_state(reissued):
    class Tracked(dict):
        """A plain dict cannot have a weak reference."""

    state = publication._publications(str(reissued.repo), publication.source_tip(reissued.repo))
    state.fields, state.originals = Tracked(state.fields), Tracked(state.originals)
    references = [weakref.ref(state), weakref.ref(state.fields), weakref.ref(state.originals)]
    run = source_run.SourceRun(state, reissued.repo)
    assert run.reissued
    del state
    gc.collect()
    assert [reference() for reference in references] == [None] * 3


def publish_other_edition(case):
    """Make the NEW publication a different edition, like serial 1021011000."""
    other = reissue(detail('1', issue='20240303'))
    case.base.write_text(xml_to_markdown(other))
    git(case.repo, 'add', '-A')
    git(case.repo, 'commit', '-q', '--amend', '-m', build_commit_msg(metadata_from_raw(other)))
    case.response = corrected(other)


def test_edition_needs_all_four_fields(reissued):
    assert identity_reissue.edition(xml_to_markdown(plain_detail('1')).encode()) is None
    assert identity_reissue.edition(xml_to_markdown(detail('1')).encode()) == (
        '금융감독원 규정', '1320000', '2024-1', '2024-01-01')


@pytest.mark.parametrize('dates', [('19650101', '19680101'), ('19650101', '19700101'), ('20240230', '20240231')])
def test_edition_separates_corrected_issue_dates(dates):
    """The renderer writes 1970-01-01 for each of these dates."""
    bodies = [xml_to_markdown(detail('1', issue=value)).encode() for value in dates]
    assert all('발령일자: 1970-01-01'.encode() in body for body in bodies)
    first, second = map(identity_reissue.edition, bodies)
    assert first and second and first != second


@pytest.mark.parametrize('field', FIELDS)
def test_rule_a_rejects_published_editions_that_differ(reissued, field):
    published = xml(reissue(reissued.first), **{field: FIELDS[field]})
    commit_body(reissued.repo, reissued.base, published)
    reissued.response = corrected(published)
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=reissued.repo, commit=True)
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head and cache.get_detail('1') == reissued.first


def test_rule_b_accepts_listed_serial(reissued):
    publish_other_edition(reissued)
    write_exception(reissued)
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert_corrected(reissued, head)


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
    reissued.repo, reissued.base, reissued.response = repo, p2, corrected(latest)
    reissued.first = None
    state = publication.publication_state(repo)
    assert len(state.originals[NEW, '1']) == 2 and len(state.originals[OLD, '1']) == 1
    return reissued


def test_rule_b_overwritten_serial(overwritten, caplog):
    head = git(overwritten.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=overwritten.repo, commit=True)
    write_exception(overwritten)
    publication._SESSION_RECORDS.clear()
    with caplog.at_level(logging.INFO, logger='admrules.identity_reissue'):
        assert update.run(repo=overwritten.repo, commit=True)['errors'] == 0
    assert f'serial=1 canonical={NEW} previous={OLD}' in caplog.text
    receipts = list((cache.CACHE_DIR / 'source-evidence').glob('*/1.json'))
    assert [json.loads(receipt.read_bytes())['identity'] for receipt in receipts] == [NEW]
    assert_corrected(overwritten, head)
    assert overwritten.calls == ['1', '1']  # A stopped run does not change the active cache.


@pytest.mark.parametrize('entry', [
    {'expires': date.today().isoformat()}, {'serial': '2'}, {'identities': (OLD, '789')},
    {'identities': (OLD, NEW, '789')},
])
def test_rule_b_rejects_unmatched_entry(reissued, entry):
    publish_other_edition(reissued)
    write_exception(reissued, **entry)
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=reissued.repo, commit=True)


def test_unmatched_entry_does_not_fall_back_to_rule_a(reissued):
    write_exception(reissued, identities=(OLD, '789'))
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=reissued.repo, commit=True)


def test_rule_b_rejects_source_id_outside_list(reissued):
    publish_other_edition(reissued)
    write_exception(reissued)
    reissued.response = xml(reissued.response, 행정규칙ID='789')
    reissued.current = source_row('1', 행정규칙ID='789')
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Invalid source detail: 789/1'):
        update.run(repo=reissued.repo, commit=True)
    assert git(reissued.repo, 'rev-parse', 'HEAD') == head


def test_repeal_evidence_is_not_a_reissue(reissued):
    """The history also has a marked deletion of the old ID."""
    repo = reissued.tmp / 'repeal'
    init_repo(repo)
    base = repo / base_path(reissued.first)
    suffix = base.parents[1] / f'{base.parent.name}_1' / '본문.md'
    commit_body(repo, suffix, reissued.first)
    suffix.unlink()
    commit_body(repo, base, reissued.first)
    base.unlink()
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(reissued.first)))
    commit_body(repo, base, reissue(reissued.first))
    evidence = publication.revision_evidence(publication.publication_state(repo))['1']
    assert evidence == {('admrules', OLD), ('admrules', NEW), ('admrules_repeal', OLD)}
    head = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(RebuildRequired, match='Ambiguous source identity'):
        update.run(repo=repo, commit=True)
    assert git(repo, 'rev-parse', 'HEAD') == head


def test_id_without_an_original_is_not_a_reissue(reissued):
    """The originals have one ID. The rule for a changed ID (#123) then applies, not rule A."""
    git(reissued.repo, 'commit', '-q', '--amend', '-m', '현행 스냅샷: 표식 없음')
    publication._SESSION_RECORDS.clear()
    assert source_run.SourceRun(publication.publication_state(reissued.repo), reissued.repo).reissued == {}
    head = git(reissued.repo, 'rev-parse', 'HEAD')
    assert update.run(repo=reissued.repo, commit=True)['errors'] == 0
    assert_corrected(reissued, head)


LINK = 'https://github.com/example/repo/issues/1#issuecomment-1'
ENTRY = {'serial': '"1"', 'identities': '["1", "2"]', 'reason': 'r', 'approval': f'"{LINK}"',
         'expires_on': '"2030-01-01"'}


def entry_yaml(**change):
    return '  - {' + ', '.join(f'{key}: {value}' for key, value in {**ENTRY, **change}.items()) + '}\n'


@pytest.mark.parametrize('body,error', [
    ('entries:\n  - serial: "1"\n', 'exactly the fields'),
    ('entries:\n' + entry_yaml(note='x'), 'exactly the fields'),
    ('entries:\n' + entry_yaml(serial='"x"'), 'digits only'),
    ('entries:\n' + entry_yaml(serial='1'), "field 'serial'"),
    ('entries:\n' + entry_yaml(reason='" "'), "field 'reason'"),
    ('entries:\n' + entry_yaml(identities='["1"]'), 'two or more'),
    ('entries:\n' + entry_yaml(identities='["1", "1"]'), 'two or more'),
    ('entries:\n' + entry_yaml(identities='["1", 2]'), 'two or more'),
    ('entries:\n' + entry_yaml(identities='"12"'), 'two or more'),
    ('entries:\n' + entry_yaml(approval='"none"'), 'approval'),
    ('entries:\n' + entry_yaml(approval='"https://github.com/"'), 'approval'),
    ('entries:\n' + entry_yaml(approval='"https://github.com/example/repo/issues/1"'), 'approval'),
    ('entries:\n' + entry_yaml(expires_on='"2030-13-01"'), 'YYYY-MM-DD'),
    ('entries:\n' + entry_yaml(expires_on='"20300101"'), 'YYYY-MM-DD'),
    ('entries:\n' + entry_yaml(expires_on='2030-01-01'), "field 'expires_on'"),
    ('entries:\n' + entry_yaml() * 2, 'duplicate serial'),
    ('entries:\n' + entry_yaml().replace('}', ', expires_on: "2099-01-01"}'), 'repeated mapping key'),
    ('entries: [\n', 'failed to parse'),
    ('entries:\n', 'top-level'),
    ('entry: []\n', 'top-level'),
])
def test_exception_schema(tmp_path, body, error):
    path = tmp_path / 'bad.yaml'
    path.write_text(body, encoding='utf-8')
    with pytest.raises(identity_reissue.IdentityReissueSchemaError, match=error):
        identity_reissue.load_exceptions.__wrapped__(path)


def test_exception_schema_accepts_a_complete_entry(tmp_path):
    path = tmp_path / 'good.yaml'
    path.write_text('entries:\n' + entry_yaml(), encoding='utf-8')
    assert set(identity_reissue.load_exceptions.__wrapped__(path)) == {'1'}


def test_shipped_exception_list():
    identity_reissue.load_exceptions.cache_clear()
    entries = identity_reissue.load_exceptions()
    assert set(entries) == {'1021011000'}
    entry = entries['1021011000']
    assert entry['identities'] == frozenset({'102101', '2119111'})
    assert entry['approval'].endswith('issues/116#issuecomment-7933830858')
    assert identity_reissue.exception_entry('1021011000', date(2027, 3, 21)) == entry
    assert identity_reissue.exception_entry('1021011000', date(2027, 3, 22)) is None
