import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from admrules import cache, source_run, update
from core import quota_budget as daily, quota_run as q
from tests.test_admrules.test_snapshot import detail
from tests.test_core.test_quota_run import ledger, runs, wire


@pytest.mark.parametrize('left,amount,retry,ids,charged,error', [
    (1, 2, False, [], 0, 'Published detail budget check failed: count=2'),
    (2, 1, False, [], 0, 'Insufficient request reservation: count=2'),
    (2, 2, False, ['1','2'], 2, None),
    (2, 2, True, ['1','1'], 2, 'Invalid or unavailable request budget'),
    (2, 3, True, ['1','1'], 2, 'quota guardrail'),
    (3, 2, True, ['1','1'], 2, 'Invalid or unavailable request budget'),
    (3, 3, True, ['1','1','2'], 3, None),
])
def test_limits(tmp_path, monkeypatch, ledger, wire, left, amount, retry, ids, charged, error):
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'xml')
    monkeypatch.setattr(daily, 'DEFAULT_DAILY_BUDGET', 10)
    daily.record_requests(7-left, corpus='other')
    initial = daily.used_today()
    cache.put_detail('3', detail('3'))
    calls, replies = wire
    replies.extend(([429] if retry else []) + [detail('1'),detail('2')])
    collected = source_run.SourceRun(SimpleNamespace(originals={}, records={}, repeals={}))
    token = source_run.active.set(collected)
    failure = None
    try:
        with q.reserved_run(ledger, 'batch', amount):
            run = q.current_run()
            assert update._require_published_details(cache, ['1','2','2','3']) == set()
    except RuntimeError as exc:
        failure = str(exc)
        assert error is not None and error in failure
    finally:
        source_run.active.reset(token)
    sent = [parse_qs(urlsplit(r.url).query)['ID'][0] for r in calls]
    seal = ledger.with_suffix('.json.lock').read_bytes()
    assert seal == q._seal(ledger.read_bytes(), seal.split()[0])
    with q._locked(ledger) as (_, available):
        assert available == 4 - (amount if error else len(sent))
    row = runs(ledger)['batch']
    record = dict(seal_valid=True, daily_remaining=left, reserved=amount, first_429=retry, sent=sent,
                  daily_before=initial, daily_after=daily.used_today(), reserved_used=run.used,
                  settled=row['settled'], error=failure, cached=sorted(cache.list_cached_serials()))
    print('LIMITS', json.dumps(record), flush=True)
    (tmp_path/'result.json').write_text(json.dumps(record))
    assert (failure is None) == (error is None)
    assert sent == ids and run.used == len(sent)
    assert daily.used_today() - initial == charged
    assert row == {'reserved': amount, 'settled': None if error else len(sent)}
    assert record['cached'] == ['3']  # The active cache gets the new details when the run publishes.
    assert sorted(collected.observed) == ids[1 if retry else 0:]


@pytest.mark.parametrize('left,amount', [(1,2),(2,1)])
def test_last_slot_race(monkeypatch, ledger, wire, left, amount):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from core import http
    from core.throttle import Throttle
    monkeypatch.setattr(daily, 'DEFAULT_DAILY_BUDGET', 10)
    daily.record_requests(7-left, corpus='other')
    fence = Barrier(2)
    callbacks = []
    def send():
        def notify():
            callbacks.append(1)
            fence.wait(timeout=5)
        return http.make_request('https://example.invalid/', {}, api_key='mock', throttle=Throttle(0),
                                 on_attempt=notify, charge_daily=source_run.charge_attempt)
    expected = daily.DailyLimitExceeded if left == 1 else q.QuotaError
    with pytest.raises(expected), q.reserved_run(ledger, 'race', amount):
        run = q.current_run()
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(send) for _ in range(2)]
        assert sum(job.exception() is None for job in jobs) == 1
        assert not run.failed and run.inflight == 0
        for job in jobs:
            job.result()
    assert len(callbacks) == 2 and run.used == len(wire[0]) == 1
    assert daily.used_today() == 8-left and run.inflight == 0 and run.failed
    with q._locked(ledger) as (data, available):
        assert available == 4-amount and data['runs']['race']['settled'] is None
    print('RACE', left, amount, expected.__name__, run.used, len(callbacks), 'seal valid')


@pytest.mark.parametrize('after', [False,True])
def test_daily_io_error(monkeypatch, ledger, wire, after):
    from core import http
    from core.throttle import Throttle
    write = daily.atomic_write_text
    def fault(*args, **kwargs):
        if after:
            write(*args, **kwargs)
        raise OSError('simulated storage failure')
    monkeypatch.setattr(daily,'atomic_write_text',fault)
    with pytest.raises(OSError, match='simulated storage failure'), q.reserved_run(ledger, 'fault', 2):
        run = q.current_run()
        http.make_request('https://example.invalid/', {}, api_key='mock', throttle=Throttle(0),
                          charge_daily=source_run.charge_attempt)
    assert run.failed and not wire[0] and daily.used_today() == int(after)
    assert runs(ledger)['fault'] == {'reserved':2,'settled':None}
    assert ledger.with_suffix('.json.lock').read_bytes() == b''
    with pytest.raises(q.QuotaError):
        q._Reservation(ledger, 'peer', 1)
    print('STORAGE', after, daily.used_today(), 'no send, unsettled, peer denied')


def _send_daily():
    from core import http
    from core.throttle import Throttle

    return http.make_request('https://example.invalid/', {}, api_key='mock', throttle=Throttle(0),
                             charge_daily=source_run.charge_attempt)


@pytest.mark.parametrize('fault', ['io', 'json'])
@pytest.mark.parametrize('stage', ['limit', 'write'])
def test_daily_charge_never_reloads(monkeypatch, ledger, wire, stage, fault):
    from pathlib import Path

    monkeypatch.setattr(daily, 'DEFAULT_DAILY_BUDGET', 10)
    daily.record_requests(7 if stage == 'limit' else 3, corpus='other')
    path = daily.STATE_FILE
    before = path.read_bytes()
    original = Path.read_text
    reads = []

    def faulty_reload(self, *args, **kwargs):
        if self == path:
            reads.append(self)
            if len(reads) == (1 if stage == 'limit' else 2):
                if fault == 'io':
                    raise OSError('daily reload failed')
                return '{'
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', faulty_reload)
    if stage == 'limit':
        with pytest.raises(daily.DailyLimitExceeded), q.reserved_run(ledger, 'limit', 1):
            _send_daily()
        assert not wire[0] and path.read_bytes() == before
        with q._locked(ledger) as (data, _):
            assert data['runs']['limit']['settled'] is None
    else:
        with q.reserved_run(ledger, 'write', 1):
            _send_daily()
        assert len(wire[0]) == 1
        assert json.loads(path.read_bytes())[daily.today_key()] == {'other': 3, 'admrules': 1}
    assert not reads


@pytest.mark.parametrize('fault', ['io', 'json'])
def test_daily_read_failure_blocks_send(monkeypatch, ledger, wire, fault):
    from pathlib import Path

    path = daily.STATE_FILE
    before = b'{' if fault == 'json' else b'{"previous":{"other":3}}'
    path.write_bytes(before)
    original = Path.read_bytes
    reads = []

    def read(self):
        if self == path:
            reads.append(self)
            if fault == 'io':
                raise OSError('daily read failed')
        return original(self)

    monkeypatch.setattr(Path, 'read_bytes', read)
    expected = OSError if fault == 'io' else json.JSONDecodeError
    with pytest.raises(expected), q.reserved_run(ledger, 'read', 1):
        run = q.current_run()
        _send_daily()
    assert reads == [path] and original(path) == before
    assert not wire[0] and run.used == 0 and runs(ledger)['read']['settled'] is None
    assert ledger.with_suffix('.json.lock').read_bytes() == b''


def test_daily_initial_charge_and_limit(monkeypatch, ledger, wire):
    monkeypatch.setattr(daily, 'DEFAULT_DAILY_BUDGET', 2)
    assert not daily.STATE_FILE.exists()
    with q.reserved_run(ledger, 'new', 2):
        _send_daily()
        before = daily.STATE_FILE.read_bytes()
        with pytest.raises(daily.DailyLimitExceeded):
            _send_daily()
        assert daily.STATE_FILE.read_bytes() == before
    assert len(wire[0]) == 1 and runs(ledger)['new']['settled'] == 1
    assert json.loads(before) == {daily.today_key(): {'admrules': 1}}
