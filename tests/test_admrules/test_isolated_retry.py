"""Run the daily update twice against one disposable publication and ledger."""
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import pytest
import requests

from admrules import api_client, cache, fetch_cache, snapshot, update
from admrules.converter import xml_to_markdown
from admrules.import_admrules import build_commit_msg, import_from_cache, metadata_from_raw
from admrules.validate import validate_current_snapshot
from core import http, quota_run
from core.publication import publication_state
from tests.test_admrules.test_snapshot import detail, init_repo, source_row
from tests.test_core.test_compiler_integration import git

ROOT = Path(__file__).resolve().parents[2]
OFFLINE = Path(__file__).with_name('offline_retry.py')
EMPTY = (ROOT / 'tests/fixtures/admrule_no_result.xml').read_bytes()
LATEST = detail('1', name='최신 규정')
OTHER = detail('2', name='이전 판본', issue='20230101', status='N')
AMOUNT = 16


def search():
    root = ET.Element('AdmRulSearch')
    ET.SubElement(root, 'page').text = '1'
    ET.SubElement(root, 'totalCnt').text = '2'
    for serial, raw in [('2', OTHER), ('1', LATEST)]:
        row = ET.SubElement(root, 'admrul')
        for key, value in source_row(serial).items():
            ET.SubElement(row, key).text = value
        for key in ('행정규칙명', '행정규칙종류', '발령일자'):
            ET.SubElement(row, key).text = ET.fromstring(raw).findtext(key)
    return ET.tostring(root, encoding='utf-8')


def attempt(folder, phase):
    for module in (update, http, quota_run, api_client):
        assert Path(module.__file__).resolve().is_relative_to(ROOT)
    assert cache.CACHE_DIR == folder / 'cache'
    assert len(publication_state(folder / 'repo').originals['123', '1']) == 2
    calls = []

    def wire(adapter, request, **kwargs):
        run = quota_run.current_run()
        assert isinstance(adapter, http._BudgetAdapter) and adapter.run is run
        assert run.inflight == 1 and run.used == len(calls) + 1 and run.name == phase
        url = urlsplit(request.url)
        query = parse_qs(url.query)
        if url.path.endswith('/lawSearch.do'):
            assert query['page'] == ['1']
            calls.append('list-' + query['nw'][0])
            raw = search()
        else:
            assert url.path.endswith('/lawService.do')
            serial = query['ID'][0]
            calls.append(serial)
            raw = {'1': EMPTY if phase == 'fail' else (folder / 'live.xml').read_bytes(), '2': OTHER}[serial]
        response = requests.Response()
        response.status_code = 200
        response.request = request
        response.url = request.url
        response._content = raw
        print(phase, os.getpid(), calls[-1], ET.fromstring(raw).tag, run.used, flush=True)
        return response

    requests.adapters.HTTPAdapter.send = wire
    api_client.sleep = fetch_cache.sleep = lambda delay: print('pause', delay, flush=True)
    try:
        with quota_run.reserved_run(folder / 'ledger.json', phase, AMOUNT):
            stats = update.run(repo=folder / 'repo', commit=True, workers=1)
    except api_client.NoResultError as exc:
        assert phase == 'fail' and list(exc.serials) == ['1']
        print(type(exc).__name__, str(exc), flush=True)
        code = 17
    else:
        assert phase == 'retry' and stats['errors'] == 0
        print(stats, flush=True)
        code = 0
    (folder / f'{phase}.json').write_text(json.dumps(dict(pid=os.getpid(), calls=calls)))
    sys.exit(code)


def seed(folder):
    repo = folder / 'repo'
    init_repo(repo)
    cache.put_detail('1', detail('1', name='최초 규정'))
    assert import_from_cache(repo, serials=['1'], commit=True)['committed'] == 1
    git(repo, 'commit', '--amend', '-qm', '고시: 최초 규정\n\n행정규칙일련번호: 1')
    first, = repo.rglob('본문.md')
    old = detail('1', name='구 규정')
    path = first.parents[1] / '구 규정' / '본문.md'
    path.parent.mkdir()
    first.unlink()
    path.write_text(xml_to_markdown(old))
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(old)))
    cache.put_detail('1', LATEST)
    cache.put_detail('2', OTHER.replace(b'>N<', b'>Y<'))
    active = dict(schema_version=1, observed_on='2026-01-01', rules={'123': '1'}, required_body_ids=['123'])
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(active))
    assert snapshot.load_current_snapshot() == active
    assert path.read_text() != xml_to_markdown(cache.get_detail('1'))
    now = datetime.now(ZoneInfo('Asia/Seoul'))
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    base = dict(zone='Asia/Seoul', stopped=start, drained=start, verified=start,
                cutoff=(now.replace(hour=23, minute=59, second=59)).isoformat(),
                control_evidence='synthetic', usage_evidence='synthetic', attribution_evidence='synthetic',
                limit=AMOUNT * 2, used_upper=0)
    ledger = folder / 'ledger.json'
    ledger.write_text(json.dumps(dict(baseline=base, runs={})))
    ledger.with_suffix('.json.lock').write_text('0 ' + hashlib.sha256(ledger.read_bytes() + b'\n0').hexdigest())
    return repo, ledger


@pytest.mark.parametrize('live', [LATEST, detail('1', name='재조회 규정')], ids=['same-as-cache', 'newer-than-cache'])
def test_retry(tmp_path, monkeypatch, live):
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    (tmp_path / 'live.xml').write_bytes(live)
    repo, ledger = seed(tmp_path)
    snap = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME

    def state():
        body, = repo.rglob('본문.md')
        relative = str(body.relative_to(repo))
        assert not git(repo, 'status', '--porcelain')
        assert git(repo, 'show', 'HEAD:' + relative) == body.read_bytes()
        return dict(head=git(repo, 'rev-parse', 'HEAD').decode().strip(), path=relative,
                    body=body.read_bytes(), snapshot=snap.read_bytes(), xml=(cache.CACHE_DIR / '1.xml').read_bytes())

    before = state()
    assert before['xml'] == LATEST
    expected = {'fail': dict(reserved=AMOUNT, settled=None)}
    pids = set()
    for phase, code in [('fail', 17), ('retry', 0)]:
        env = dict(os.environ, LEGALIZE_ADMRULE_CACHE_DIR=str(cache.CACHE_DIR), LEGALIZE_CACHE_DIR=str(tmp_path / 'local'))
        result = subprocess.run([sys.executable, '-I', '-B', OFFLINE, tmp_path, phase], env=env, timeout=30)
        assert result.returncode == code
        record = json.loads((tmp_path / f'{phase}.json').read_bytes())
        pids.add(record['pid'])
        calls = record['calls']
        assert calls[:2] == ['list-2', 'list-1']
        after = state()
        if phase == 'fail':
            # One recheck of the empty detail, and one new collection that requests this detail first.
            assert calls == ['list-2', 'list-1', '2', '1', '1', 'list-2', 'list-1', '1', '1'] and after == before
        else:
            assert len(pids) == 2 and '2' in calls and calls.count('1') == 1
            expected[phase] = dict(reserved=AMOUNT, settled=len(calls))
            assert after['head'] != before['head'] and after['body'] == xml_to_markdown(live).encode()
            assert after['xml'] == live and cache.get_detail('2') == OTHER
            selection = snapshot.load_current_snapshot()
            assert selection['rules'] == {'123': '1'} and after['snapshot'] != before['snapshot']
            assert selection['conflicts'] == [dict(id='123', serial='1', reason='duplicate_current_list_identity', candidate_serials=['1', '2'])]
            assert validate_current_snapshot(repo, snap) == []
            receipt, = (cache.CACHE_DIR / 'source-evidence').glob('*/1.json')
            assert receipt.with_suffix('.xml').read_bytes() == live
            assert receipt.with_suffix('.md').read_bytes() == after['body']
            print(selection)
        runs = json.loads(ledger.read_bytes())['runs']
        assert runs == expected
        print(phase, runs, 'before', before['head'], 'after', after['head'], after['path'], flush=True)


@pytest.mark.parametrize('failure', ['library', 'load'])
def test_guard_failure_stops_before_attempt(monkeypatch, failure):
    from unittest.mock import Mock
    from tests.test_admrules import offline_retry

    entry = Mock(side_effect=AssertionError('Entered the request phase'))
    monkeypatch.setattr(sys.modules[__name__], 'attempt', entry)
    monkeypatch.setattr(sys, 'argv', ['offline_retry.py', '.', 'fail'])
    lib = Mock()
    lib.seccomp_init.return_value = 1
    lib.seccomp_syscall_resolve_name.return_value = 1
    lib.seccomp_rule_add.return_value = 0
    lib.seccomp_load.return_value = -1
    load = Mock(return_value=lib, side_effect=OSError('missing library') if failure == 'library' else None)
    monkeypatch.setattr(offline_retry.ctypes, 'CDLL', load)
    with pytest.raises((OSError, RuntimeError), match='missing library|Cannot load the socket guard'):
        offline_retry.main()
    entry.assert_not_called()
