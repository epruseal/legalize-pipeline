"""One edition that history publishes in two render formats is not a source conflict (#117)."""

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from admrules import absent_published_details, api_client, cache, identity_reissue, snapshot, source_run, update
from admrules.converter import get_admrule_path, xml_to_markdown
from admrules.import_admrules import build_commit_msg, metadata_from_raw
from admrules.same_edition import read_edition
from admrules.snapshot import RebuildRequired
from core import http, publication, quota_budget
from tests.test_admrules.test_snapshot import init_repo, source_row
from tests.test_core.test_compiler_integration import git

ATTACHMENT = '긴 첨부 제목 ' * 12 + '끝'
ARTICLES = """제1장 총칙

제1조(목적) 이 훈령은 업무를 정한다.
제2조(정의) ① 용어의 뜻은 다음과 같다.
1. 첫째는 [별표 4](제42조)와 같다.
가. 세부 항목
제3조 삭제"""
# Both bodies are literals. A renderer change that breaks the comparison of the two formats fails here.
CURRENT_BODY = r"""
# 시험 규정

## 제1장 총칙

##### 제1조 (목적)

이 훈령은 업무를 정한다.

##### 제2조 (정의)

**①** 용어의 뜻은 다음과 같다.

  1\. 첫째는 \[별표 4](제42조)와 같다.
    가\. 세부 항목

##### 제3조

삭제
"""
AMENDMENT = '\n## 개정문\n\n⊙ 개정한다.\n'
REASON = '\n## 제개정이유\n\n1. 개정이유\n가. 정비\n'


def detail(serial='1', *, status='Y', articles=ARTICLES, issue='20240101', identity='123'):
    return f"""<AdmRulService><행정규칙ID>{identity}</행정규칙ID><행정규칙일련번호>{serial}</행정규칙일련번호>
<행정규칙명>시험 규정</행정규칙명><행정규칙종류>훈령</행정규칙종류><상위부처명>행정안전부</상위부처명><소관부처명>행정자치부</소관부처명>
<소관부처코드>1320000</소관부처코드><발령번호>2024-{serial}</발령번호>
<발령일자>{issue}</발령일자><시행일자>{issue}</시행일자><현행여부>{status}</현행여부>
<제개정구분명>일부개정</제개정구분명><제개정구분코드>200402</제개정구분코드><조문내용><![CDATA[{articles}]]></조문내용>
<별표단위><별표번호>1</별표번호><별표제목>{ATTACHMENT}</별표제목><별표서식파일링크>/file/1</별표서식파일링크></별표단위>
</AdmRulService>""".encode()


def current(**kwargs) -> str:
    return xml_to_markdown(detail(**kwargs))


def edit(text: str, pattern: str, replacement: str) -> str:
    text, count = re.subn(pattern, replacement, text, flags=re.M)
    assert count == 1, pattern
    return text


def old(sections: str = '', articles: str = ARTICLES, text: str | None = None) -> str:
    """Write the format of the earlier renderer: plain articles, no title line and no status line."""
    head, _, _ = (text or current()).partition('\n---\n')
    return edit(head + '\n', r'^현행여부: .*\n', '') + f'---\n\n{articles}\n' + sections


def fold(text: str) -> str:
    """Break the long attachment title as the YAML default width does."""
    return edit(text, r"^(  제목: '.*?제목) (.*끝')$", r'\1\n    \2')


def reorder(text: str) -> str:
    """Move the original ministry name after the issue number."""
    line = re.search(r'(?m)^소관부처명_원문: .*\n', text)[0]
    return edit(text.replace(line, ''), r'^(발령번호: .*\n)', lambda match: match[1] + line)


# Each entry is an earlier publication of the edition that current() publishes.
SAME = {
    'status value': lambda: current(status='N'),
    'no status line': lambda: edit(current(), r'^현행여부: .*\n', ''),
    'yaml folding': lambda: fold(current()),
    'field order': lambda: reorder(current()),
    'old': old,
    'old with reason': lambda: old(REASON),
    'old with amendment': lambda: old(AMENDMENT),
    'old with all differences': lambda: fold(reorder(old(AMENDMENT + REASON))),
}
OTHER = {
    'article': lambda: old(articles=ARTICLES.replace('업무를', '업무을')),
    'article space': lambda: old(articles=ARTICLES.replace('이 훈령은', '이  훈령은')),
    'article in the current format': lambda: current(articles=ARTICLES.replace('업무를', '업무을')),
    'section that the decision does not name': lambda: old('\n## 부칙\n\n시행한다.\n'),
    'unnamed section after a named section': lambda: old(REASON + '\n## 부칙\n\n시행한다.\n'),
    'unnamed section at the end without a newline': lambda: old(REASON + '\n## 부칙 제1조 시행일'),
    'repeated section at the end without a newline': lambda: old(REASON + '\n## 제개정이유'),
    'unnamed section after a carriage return': lambda: old(REASON + '\n본문\r## 부칙\r시행한다.\n').encode(),
    'section without a name': lambda: old(REASON + '\n## \n시행한다.\n'),
    'unknown status': lambda: current(status='X'),
    **{f'value of {key}': (lambda key=key, value=value: edit(old(), rf'^{key}: .*$', f'{key}: {value}')) for key, value in {
        '기관코드': "'9999999'", '시행일자': '2024-02-02', '소관부처명_원문': "'다른부'", '제개정구분': "'제정'",
        '발령번호': "'2024-9'", '발령일자': '2024-01-02', '본문출처': "'attachment-only'"}.items()},
    'attachment link': lambda: old().replace('/file/1', '/file/2'),
    'repeated field': lambda: old().replace('기관코드:', "기관코드: '9999999'\n기관코드:", 1),
    'article before a second separator': lambda: current().replace('\n---\n', '\n---\r\n제1조 추가 조문\n---\n', 1),
    'field type': lambda: edit(current(), r'^발령일자보정: false$', '발령일자보정: 0'),
    'repeated field in a merge key': lambda: edit(
        current(), r"^기관코드: '1320000'$", "<<: {기관코드: '9999999', 기관코드: '1320000'}"),
    'alias': lambda: edit(edit(current(), r"^상위기관명: '행정안전부'$", "상위기관명: &a '행정안전부'"),
                          r"^소관부처명: '행정안전부'$", '소관부처명: *a'),
    'extra field': lambda: old().replace('출처:', '비고: 값\n출처:', 1),
}


def publish(repo, text: str | bytes, raw: bytes | None = None, path=None):
    path = path or repo / get_admrule_path(metadata_from_raw(detail()), registry={})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(raw or detail())))
    return path


@pytest.fixture
def case(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    init_repo(repo)
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    monkeypatch.setattr(quota_budget, 'STATE_FILE', tmp_path / 'quota.json')
    monkeypatch.setattr(quota_budget, 'DEFAULT_DAILY_BUDGET', 1000)
    monkeypatch.setattr(identity_reissue, '_DEFAULT_PATH', tmp_path / 'exceptions.yaml')
    identity_reissue.load_exceptions.cache_clear()
    cache.put_detail('1', detail())
    case = SimpleNamespace(repo=repo, calls=[], responses={'1': detail()}, rows=[source_row('1')])
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: case.rows)
    monkeypatch.setattr(api_client, 'LAW_API_KEY', 'mock')
    monkeypatch.setattr(api_client._throttle, 'wait', lambda: None)
    monkeypatch.setattr(http.time, 'sleep', lambda _: None)

    def request(url, *, params, timeout):
        case.calls.append(params['ID'])
        response = requests.Response()
        response.status_code = 200
        response._content = case.responses[params['ID']]
        return response

    monkeypatch.setattr(http.requests, 'get', request)
    yield case
    identity_reissue.load_exceptions.cache_clear()


def select_second(case, *, status='N'):
    """Publish serial 2 as the current revision. The cached detail of serial 1 then has ``status``."""
    second = detail('2', issue='20240601')
    publish(case.repo, xml_to_markdown(second), second)
    cache.put_detail('2', second)
    cache.put_detail('1', detail(status=status))
    case.responses['2'] = second
    case.rows = [source_row('2')]


def head(case) -> str:
    return git(case.repo, 'rev-parse', 'HEAD')


def originals(case, identity='123'):
    return publication.publication_state(case.repo).originals[identity, '1']


def test_the_two_formats_are_fixed():
    assert current().partition('\n---\n')[2] == CURRENT_BODY
    assert old(REASON).partition('\n---\n')[2] == f'\n{ARTICLES}\n{REASON}'
    assert '현행여부' not in old() and '소관부처명_원문' in old()


@pytest.mark.parametrize('selected', [True, False])
@pytest.mark.parametrize('name', SAME)
def test_format_difference_needs_no_source_request(case, name, selected):
    publish(case.repo, SAME[name]())
    publish(case.repo, current())
    if not selected:
        select_second(case)
    assert len(originals(case)) == 2
    before = head(case)
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == []
    assert head(case) == before


@pytest.mark.parametrize('name', OTHER)
def test_other_difference_needs_the_source(case, name):
    publish(case.repo, OTHER[name]())
    publish(case.repo, current())
    assert len(originals(case)) == 2
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == ['1']


def test_different_path_needs_the_source(case):
    path = publish(case.repo, old())
    path.unlink()
    publish(case.repo, current(), path=path.parents[1] / '시험 규정_2024-1' / '본문.md')
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == ['1']


@pytest.mark.parametrize('cached', [True, False])
def test_old_format_after_the_current_format_projects_the_current_format(case, cached):
    """The current tree has the old format. The usual refresh of a changed selection then requests the detail."""
    publish(case.repo, current())
    path = publish(case.repo, old(REASON))
    if not cached:
        (cache.CACHE_DIR / '1.xml').unlink()
    assert source_run.SourceRun(publication.publication_state(case.repo), case.repo).targets == {}
    assert update.run(repo=case.repo, commit=True)['snapshot_committed'] == 1
    assert set(case.calls) == {'1'}
    assert path.read_text(encoding='utf-8') == current()
    before, case.calls[:] = head(case), []
    publication._SESSION_RECORDS.clear()
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert head(case) == before and case.calls == []


@pytest.mark.parametrize('selected', [True, False])
def test_changed_detail_of_one_edition_stops_the_publication(case, selected):
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    if not selected:
        select_second(case)
    changed = detail(status='Y' if selected else 'N', articles=ARTICLES.replace('업무를', '사무를'))
    cache.put_detail('1', changed)
    case.responses['1'] = changed
    before = head(case)
    with pytest.raises(RebuildRequired, match='original publication body differs: count=1 serials=1$'):
        update.run(repo=case.repo, commit=True)
    assert head(case) == before


def test_selected_detail_must_have_a_published_status(case):
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    cache.put_detail('1', detail(status='N'))
    case.responses['1'] = detail(status='N')
    with pytest.raises(RebuildRequired, match='original publication body differs: count=1 serials=1$'):
        update.run(repo=case.repo, commit=True)


def test_absent_detail_of_one_edition_is_requested_once(case):
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    select_second(case)
    (cache.CACHE_DIR / '1.xml').unlink()
    case.responses['1'] = detail(status='N')
    before = head(case)
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == ['1'] and head(case) == before


def test_absent_detail_exemption_covers_one_edition(case, monkeypatch):
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    select_second(case)
    (cache.CACHE_DIR / '1.xml').unlink()
    monkeypatch.setattr(absent_published_details, 'SOURCE_ABSENT_PUBLISHED_SERIALS', frozenset({'1'}))
    before = head(case)
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == [] and head(case) == before


def test_final_check_rejects_a_body_that_no_publication_has(case):
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    selection = snapshot.write_current_snapshot([source_row('1')])
    cache.put_detail('1', detail(articles=ARTICLES.replace('업무를', '사무를')))
    before = head(case)
    with pytest.raises(RebuildRequired, match='selected body differs from its original publication$'):
        snapshot.reconcile_published_selection(case.repo, selection)
    assert head(case) == before


def test_repeal_evidence_of_one_edition_stops_the_run(case):
    publish(case.repo, old(REASON))
    publish(case.repo, current()).unlink()
    git(case.repo, 'add', '-A')
    message = build_commit_msg(metadata_from_raw(detail())).replace('200402', '200404').replace('일부개정', '폐지')
    git(case.repo, 'commit', '-qm', message)
    assert publication.revision_evidence(publication.publication_state(case.repo))['1'] == {
        ('admrules', '123'), ('admrules_repeal', '123')}
    with pytest.raises(RebuildRequired, match='Ambiguous source identity or kind: 123/1$'):
        update.run(repo=case.repo, commit=True)
    assert case.calls == []


def test_reissued_serial_still_needs_the_source(case):
    """The previous ID has the two formats, and the source returns it as a revision that is not current (#116)."""
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    publish(case.repo, current(identity='456'), detail(identity='456'))
    second = detail('2', issue='20240601', identity='456')
    publish(case.repo, xml_to_markdown(second), second)
    cache.put_detail('2', second)
    case.responses = {'1': detail(status='N'), '2': second}
    case.rows = [source_row('2', 행정규칙ID='456')]
    assert len(originals(case)) == 2 and len(originals(case, '456')) == 1
    before = head(case)
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls == ['1'] and head(case) == before


@pytest.mark.parametrize('texts,same', [
    ((old(REASON), old(AMENDMENT + REASON), current()), True),
    ((old(REASON), old(REASON.replace('정비', '다른 정비')), current()), False),
    ((old(REASON), current(), current(articles=ARTICLES + '\n추가')), False),
    ((old(), old(REASON)), False),
    ((old(REASON + REASON), current()), False),
])
def test_three_publications_and_old_publications_only(case, texts, same):
    for text in texts:
        publish(case.repo, text)
    entries = originals(case)
    assert len(entries) == len(texts)
    bodies = read_edition(case.repo, entries)
    assert (sorted(bodies) == sorted(text.encode() for text in texts)) if same else bodies is None


@pytest.mark.parametrize('texts', [
    # Bytes that are not UTF-8 look equal to the replacement character if a reader replaces them.
    (current(articles='제1조 본문 \ufffd').encode(),
     current(articles='제1조 본문 \ufffd').encode().replace('\ufffd'.encode(), b'\xff')),
    # A comparison of two circular values does not end.
    tuple(edit(current(status=status), r'^첨부파일:\n(?:[- ] .*\n)+', '첨부파일: &a [*a]\n') for status in 'YN'),
], ids=['not UTF-8', 'circular value'])
def test_unreadable_publication_stays_a_conflict(case, texts):
    for text in texts:
        publish(case.repo, text)
    assert len(originals(case)) == 2
    assert source_run.SourceRun(publication.publication_state(case.repo), case.repo).targets == {'1': '123'}


def test_error_in_one_comparison_keeps_only_that_conflict(case, monkeypatch):
    from admrules import same_edition

    publish(case.repo, old(REASON))
    publish(case.repo, current())
    entries, render = originals(case), same_edition._render_structured_body
    monkeypatch.setattr(same_edition, '_render_structured_body', lambda *_: 1 // 0)
    assert source_run.SourceRun(publication.publication_state(case.repo), case.repo).targets == {'1': '123'}
    monkeypatch.setattr(same_edition, '_render_structured_body', render)
    monkeypatch.setattr(publication, 'read_blob', Mock(side_effect=publication.PublicationReadError('Git')))
    with pytest.raises(publication.PublicationReadError):
        read_edition(case.repo, entries)


def test_source_run_keeps_only_the_conflicts(case):
    publish(case.repo, old(REASON))
    publish(case.repo, current())
    state = publication.publication_state(case.repo)
    run = source_run.SourceRun(state, case.repo)
    assert run.targets == {} and run.originals == {}


def test_conflict_does_not_take_the_vacant_path_of_a_selected_edition(case):
    """Rule 123 returns to serial 1. Rule 456 has the same name and a conflict, so it must get another path."""
    path = publish(case.repo, old(REASON))
    publish(case.repo, current())
    second = detail('2', issue='20240601').replace('시험 규정'.encode(), '새 이름'.encode())
    path.unlink()
    publish(case.repo, xml_to_markdown(second), second, path.parents[1] / '새 이름' / '본문.md')
    other, name = detail('9', identity='456'), path.parents[1] / '시험 규정_2024-9' / '본문.md'
    publish(case.repo, xml_to_markdown(other).replace('업무를', '사무를'), other, name)
    publish(case.repo, xml_to_markdown(other), other, name)
    cache.put_detail('2', second)
    cache.put_detail('9', other)
    case.responses |= {'2': second.replace(b'>Y<', b'>N<'), '9': other}
    case.rows = [source_row('1'), source_row('9', 행정규칙ID='456')]
    assert update.run(repo=case.repo, commit=True)['errors'] == 0
    assert case.calls.count('9') == 1
    assert {item.parent.name for item in case.repo.rglob('본문.md')} == {'시험 규정', '시험 규정_2024-9'}
    assert path.read_text(encoding='utf-8') == current()
