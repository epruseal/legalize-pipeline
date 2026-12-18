"""Exercise the isolated request budget without opening sockets."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
import multiprocessing
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from time import monotonic_ns
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from core import http, quota_run as q
from core.throttle import Throttle


def ticking(hour):
    start = monotonic_ns()
    return lambda zone: datetime(2026, 1, 1, hour, tzinfo=zone) + timedelta(
        microseconds=(monotonic_ns() - start) // 1000)


def seal_fixture(path):
    digest = hashlib.sha256(path.read_bytes() + b'\n0').hexdigest()
    path.with_suffix('.json.lock').write_text('0 ' + digest)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / 'shared.json'
    baseline = dict(zone='Asia/Seoul', stopped='2026-01-01T01:00+09:00',
                    drained='2026-01-01T01:01+09:00', verified='2026-01-01T01:02+09:00',
                    cutoff='2026-01-01T23:00+09:00', control_evidence='stop-and-drain',
                    usage_evidence='verified-bound', attribution_evidence='day-policy',
                    limit=10, used_upper=6)
    path.write_text(json.dumps(dict(baseline=baseline, runs={})))
    seal_fixture(path)
    monkeypatch.setattr(q, '_active', None)
    monkeypatch.setattr(q, '_now', ticking(12))
    return path


@pytest.fixture
def wire(monkeypatch):
    calls, replies = [], []

    def send(adapter, request, **kwargs):
        calls.append(request)
        assert adapter.max_retries.total == 0
        reply = replies.pop(0) if replies else 200
        if callable(reply):
            reply = reply(request)
        if isinstance(reply, Exception):
            raise reply
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = reply if isinstance(reply, int) else 200
        response._content = reply if isinstance(reply, bytes) else b'<ok/>'
        if reply == 302:
            response.headers['Location'] = 'https://example.invalid/next'
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', send)
    monkeypatch.setattr(http.time, 'sleep', lambda _: None)
    return calls, replies


def get(retries=0):
    return http.make_request('https://example.invalid/search', {'type': 'XML'},
                             api_key='fixture', throttle=Throttle(0), max_retries=retries)


def runs(path):
    return json.loads(path.read_text())['runs']


@pytest.mark.parametrize('bad', ['missing', 'legacy', 'broken', 'control_evidence', 'usage_evidence',
                                 'attribution_evidence', 'stopped', 'drained', 'verified', 'cutoff',
                                 'used_upper', 'limit', 'excess', 'duplicate'])
def test_failed_entry_never_falls_back(ledger, wire, bad):
    data = json.loads(ledger.read_text())
    if bad == 'missing':
        ledger.unlink()
    elif bad == 'legacy':
        ledger.write_text('{"2026-01-01":{"admrules":0}}')
    elif bad == 'broken':
        ledger.write_text('{')
    elif bad == 'duplicate':
        ledger.write_text(ledger.read_text()[:-1] + ', "runs": {}}')
    elif bad == 'excess':
        data['runs']['other'] = dict(reserved=4, settled=None)
        ledger.write_text(json.dumps(data))
    else:
        data['baseline'][bad] = ''
        ledger.write_text(json.dumps(data))
    if ledger.exists():
        seal_fixture(ledger)
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 1):
        pytest.fail('unexpected admission')
    with pytest.raises(q.QuotaError):
        get()
    assert not wire[0]


@pytest.mark.parametrize('failure', [requests.ConnectionError, requests.ReadTimeout])
def test_accepted_but_response_lost(ledger, wire, failure):
    accepted = []

    def lose_response(request):
        accepted.append(q.current_run().used)
        return failure()

    wire[1].extend([lose_response, 200])
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 3):
        with pytest.raises(q.QuotaError):
            get(2)
        with pytest.raises(q.QuotaError):
            get()
    assert accepted == [1] and len(wire[0]) == 1
    assert runs(ledger)['one']['settled'] is None
    denied_peer(ledger, wire)


def test_default_connection_retry_is_unchanged(wire):
    wire[1].extend([requests.ConnectionError(), 200])
    assert get(1).status_code == 200
    assert len(wire[0]) == 2


def test_stopped_clock(ledger, wire, monkeypatch):
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 2):
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, 18, tzinfo=zone))
        get()
    assert not wire[0]
    denied_peer(ledger, wire)


def test_delay_before_adapter(ledger, wire, monkeypatch):
    send = requests.Session.send

    def delayed(session, *args, **kwargs):
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, 23, tzinfo=zone))
        return send(session, *args, **kwargs)

    monkeypatch.setattr(requests.Session, 'send', delayed)
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 2):
        get()
    assert not wire[0]


def test_delay_during_precharge(ledger, wire, monkeypatch):
    publish = q._publish

    def delayed(*args):
        publish(*args)
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, 23, tzinfo=zone))

    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 2):
        monkeypatch.setattr(q, '_publish', delayed)
        get()
    assert not wire[0]
    denied_peer(ledger, wire)


def test_retry_precharge_and_single_settlement(ledger, wire):
    calls, replies = wire
    replies.extend([429, 503, b'<html>', 200])
    with q.reserved_run(ledger, 'one', 4):
        run = q.current_run()
        get(3)
        assert run.used == len(calls) == 4
        with pytest.raises(q.QuotaError):
            get()
    with pytest.raises(q.QuotaError):
        run.settle()
    with pytest.raises(q.QuotaError):
        get()
    assert len(calls) == 4
    assert runs(ledger) == {'one': dict(reserved=4, settled=4)}


def test_redirect_and_abnormal_exit(ledger, wire):
    wire[1].append(302)
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 4):
        get(3)
    assert len(wire[0]) == 1
    assert runs(ledger)['one'] == dict(reserved=4, settled=None)


def test_snapshot_direct_refresh_and_cache_hit(ledger, wire, fixtures_dir, monkeypatch):
    from admrules import api_client, cache, snapshot

    source = fixtures_dir / 'admrule_duplicate_current_2088530'
    monkeypatch.setattr(cache, 'CACHE_DIR', ledger.parent / 'cache')
    monkeypatch.setattr(api_client, 'LAW_API_KEY', 'fixture')
    monkeypatch.setattr(api_client, '_throttle', Throttle(0))
    serials = ['2100000241092', '2100000286966']
    entries = [{'현행연혁구분': '현행', '행정규칙ID': '2088530', '행정규칙일련번호': s} for s in serials]

    def detail(request):
        serial = parse_qs(urlsplit(request.url).query)['ID'][0]
        assert q.current_run().used == len(wire[0]) == serials.index(serial) + 1
        return (source / f'{serial}.xml').read_bytes()

    wire[1].extend([detail, detail])
    with q.reserved_run(ledger, 'one', 4):
        snapshot.write_current_snapshot(entries, history_entries=entries)
        for serial in serials:
            assert api_client.get_admrule_detail(serial)
            assert q.current_run().used == len(wire[0]) == 2
    assert len(wire[0]) == runs(ledger)['one']['settled'] == 2


@pytest.mark.parametrize('hour,day', [(11, 1), (23, 1), (0, 2)])
def test_late_response_or_backward_clock(ledger, wire, monkeypatch, hour, day):
    def delay(request):
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, day, hour, tzinfo=zone))
        return 429

    wire[1].append(delay)
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 4):
        get(3)
    assert len(wire[0]) == 1
    assert runs(ledger)['one']['settled'] is None


def test_last_attempt_threads(ledger, wire):
    barrier = threading.Barrier(4)

    def worker():
        barrier.wait(5)
        try:
            get()
            return True
        except q.QuotaError:
            return False

    with q.reserved_run(ledger, 'one', 1), ThreadPoolExecutor(4) as pool:
        assert sum(pool.map(lambda _: worker(), range(4))) == 1
    assert len(wire[0]) == runs(ledger)['one']['settled'] == 1


def test_exit_with_inflight_request(ledger, wire):
    started, finish = threading.Event(), threading.Event()

    def delay(request):
        started.set()
        assert finish.wait(5)
        return 200

    wire[1].append(delay)
    with ThreadPoolExecutor(1) as pool:
        try:
            with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 4):
                future = pool.submit(get)
                assert started.wait(5)
        finally:
            finish.set()
        future.result()
    assert len(wire[0]) == 1
    assert runs(ledger)['one']['settled'] is None


def test_baseline_lock_blocks_entry_and_send(ledger, wire, monkeypatch):
    waiting = threading.Event()
    import fcntl
    flock = fcntl.flock

    def observe(fd, operation):
        waiting.set()
        flock(fd, operation)

    def worker():
        with q.reserved_run(ledger, 'one', 1):
            get()

    with ThreadPoolExecutor(1) as pool:
        with q._locked(ledger) as (data, _):
            monkeypatch.setattr(fcntl, 'flock', observe)
            future = pool.submit(worker)
            assert waiting.wait(5)
            with pytest.raises(q.QuotaError):
                get()
            assert not wire[0] and not runs(ledger)
            data['baseline']['used_upper'] = 10
        with pytest.raises(q.QuotaError):
            future.result()
    assert not wire[0] and not runs(ledger)


def test_durability_and_reuse(ledger, wire, monkeypatch):
    events = []
    fsync, replace = os.fsync, os.replace

    def sync(fd):
        fsync(fd)
        info = os.fstat(fd)
        if info.st_ino == ledger.with_suffix('.json.lock').stat().st_ino:
            events.append('seal' if info.st_size else 'block')
        else:
            events.append('directory' if stat.S_ISDIR(info.st_mode) else 'file')

    def swap(src, dst):
        replace(src, dst)
        events.append('replace')

    def sent(request):
        assert q.current_run().used == 1
        events.append('send')
        return 200

    wire[1].append(sent)
    monkeypatch.setattr(os, 'fsync', sync)
    monkeypatch.setattr(os, 'replace', swap)
    with q.reserved_run(ledger, 'one', 4):
        get()
    commit = ['block', 'file', 'replace', 'directory', 'seal']
    assert events == commit + ['block', 'seal', 'send', 'block', 'seal'] + commit
    with pytest.raises(q.QuotaError):
        q._Reservation(ledger, 'one', 1)
    with pytest.raises(q.QuotaError):
        q._Reservation(ledger, 'two', 4)
    q._Reservation(ledger, 'two', 3)
    assert runs(ledger)['two']['reserved'] == 3


def test_fork_cannot_use_parent_balance(ledger, wire):
    def worker():
        with pytest.raises(q.QuotaError):
            get()
        assert not wire[0]

    with q.reserved_run(ledger, 'one', 4):
        child = multiprocessing.get_context('fork').Process(target=worker)
        child.start()
        child.join(10)
        assert child.exitcode == 0
    assert runs(ledger)['one']['settled'] == 0


def denied_peer(ledger, wire, amount=1):
    def worker():
        q._active = None
        wire[0].clear()
        with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'peer', amount):
            get()
        assert not wire[0]

    child = multiprocessing.get_context('fork').Process(target=worker)
    child.start()
    child.join(10)
    assert child.exitcode == 0


@pytest.mark.parametrize('fault', ['bit', 'missing', 'empty', 'partial'])
def test_reject_corrupt_pair(ledger, wire, fault):
    with q.reserved_run(ledger, 'one', 4):
        for _ in range(3):
            get()
    lock = ledger.with_suffix('.json.lock')
    if fault == 'bit':
        raw = ledger.read_bytes()
        changed = raw.replace(b'"settled": 3', b'"settled": 1')
        assert raw != changed
        ledger.write_bytes(changed)
    elif fault == 'missing':
        lock.unlink()
    else:
        lock.write_bytes(b'' if fault == 'empty' else b'0 abc')
    denied_peer(ledger, wire)
    assert len(wire[0]) == 3
    if fault == 'missing':
        assert not lock.exists()


def test_damage_after_reservation_prevents_send(ledger, wire):
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 2):
        raw = ledger.read_bytes()
        ledger.write_bytes(raw.replace(b'"used_upper": 6', b'"used_upper": 4'))
        get()
    assert not wire[0]


def test_response_cutoff_blocks_peer_after_clock_reset(ledger, wire, monkeypatch):
    def delayed(request):
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, 23, tzinfo=zone))
        return 200

    wire[1].append(delayed)
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 2):
        get()
    assert len(wire[0]) == 1
    monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, 20, tzinfo=zone))
    denied_peer(ledger, wire)


def test_preparation_crosses_deadline(ledger, wire, monkeypatch):
    prepare = requests.Session.prepare_request

    def late(session, request):
        prepared = prepare(session, request)
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 2, tzinfo=zone))
        return prepared

    monkeypatch.setattr(requests.Session, 'prepare_request', late)
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 4):
        get()
    assert not wire[0]


@pytest.mark.parametrize('last', [22, 23])
def test_clock_state_survives_process(ledger, wire, monkeypatch, last):
    with q.reserved_run(ledger, 'one', 2):
        monkeypatch.setattr(q, '_now', ticking(22))
        get()
    if last == 23:
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, last, tzinfo=zone))
        denied_peer(ledger, wire)
    monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, 21 if last == 22 else 22, tzinfo=zone))
    denied_peer(ledger, wire)


def test_sample_rollback_before_send(ledger, wire, monkeypatch):
    hours = iter([22, 13])
    with pytest.raises(q.QuotaError), q.reserved_run(ledger, 'one', 2):
        monkeypatch.setattr(q, '_now', lambda zone: datetime(2026, 1, 1, next(hours, 13), tzinfo=zone))
        get()
    assert not wire[0]


@pytest.mark.parametrize('fault', ['directory', 'publish', 'sync'])
def test_uncertain_settlement_blocks_peer(ledger, wire, monkeypatch, fault):
    sync, write = os.fsync, os.write
    inode = ledger.with_suffix('.json.lock').stat().st_ino
    replaced = False

    def fail_sync(fd):
        nonlocal replaced
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            replaced = True
            if fault == 'directory':
                raise OSError('directory failure')
        if replaced and fault == 'sync' and info.st_ino == inode:
            raise OSError('publish sync failure')
        sync(fd)

    def fail_write(fd, payload):
        if replaced and fault == 'publish' and os.fstat(fd).st_ino == inode:
            write(fd, payload[:4])
            raise OSError('partial write')
        return write(fd, payload)

    with monkeypatch.context() as patch:
        with pytest.raises(OSError), q.reserved_run(ledger, 'one', 4):
            get()
            patch.setattr(os, 'fsync', fail_sync)
            patch.setattr(os, 'write', fail_write)
    denied_peer(ledger, wire, 3)
    assert len(wire[0]) == 1


def test_default_import_without_fcntl():
    code = ('import sys; sys.modules["fcntl"] = None; '
            'from core.http import current_run; assert current_run() is None')
    subprocess.run([sys.executable, '-B', '-c', code], cwd=Path(q.__file__).parents[1], check=True)


def test_distinct_process_caches_share_charges(ledger, wire, fixtures_dir):
    from admrules import api_client, cache

    serial = '2100000241092'
    raw = (fixtures_dir / 'admrule_duplicate_current_2088530' / f'{serial}.xml').read_bytes()

    def worker(name):
        cache.CACHE_DIR = ledger.parent / name
        api_client.LAW_API_KEY = 'fixture'
        api_client._throttle = Throttle(0)
        assert cache.get_detail(serial) is None
        wire[1].extend([raw, raw])
        with q.reserved_run(ledger, name, 2):
            for refresh, expected in [(False, 1), (False, 1), (True, 2), (False, 2)]:
                assert api_client.get_admrule_detail(serial, refresh=refresh) == raw
                assert q.current_run().used == len(wire[0]) == expected
            assert cache.get_detail(serial) == raw

    ctx = multiprocessing.get_context('fork')
    for name in ('cache-a', 'cache-b'):
        child = ctx.Process(target=worker, args=(name,))
        child.start()
        child.join(10)
        assert child.exitcode == 0
        assert runs(ledger)[name] == dict(reserved=2, settled=2)
    denied_peer(ledger, wire)


def test_process_contention(ledger, wire):
    ctx = multiprocessing.get_context('fork')
    barrier = ctx.Barrier(2)

    def worker(name):
        os.environ['LEGALIZE_CACHE_DIR'] = str(ledger.parent / name)
        barrier.wait(5)
        try:
            with q.reserved_run(ledger, name, 4):
                for _ in range(4):
                    get()
        except q.QuotaError:
            assert not wire[0]
        else:
            assert len(wire[0]) == 4

    children = [ctx.Process(target=worker, args=(name,)) for name in ('a', 'b')]
    for child in children:
        child.start()
    for child in children:
        child.join(10)
        assert child.exitcode == 0
    assert list(runs(ledger).values()) == [dict(reserved=4, settled=4)]


@pytest.mark.parametrize('step', ['file', 'replace', 'directory'])
@pytest.mark.parametrize('phase', ['reserve', 'settle'])
def test_crash_during_write(ledger, wire, monkeypatch, phase, step):
    marker = ledger.with_suffix('.sent')
    wire[1].append(lambda request: marker.touch() or 200)
    fsync, replace = os.fsync, os.replace

    def worker():
        def crash(point):
            if point == step and marker.exists() == (phase == 'settle'):
                os._exit(70)

        def sync(fd):
            info = os.fstat(fd)
            if info.st_ino != ledger.with_suffix('.json.lock').stat().st_ino:
                crash('directory' if stat.S_ISDIR(info.st_mode) else 'file')
            fsync(fd)

        def swap(src, dst):
            crash('replace')
            replace(src, dst)

        monkeypatch.setattr(os, 'fsync', sync)
        monkeypatch.setattr(os, 'replace', swap)
        with q.reserved_run(ledger, 'one', 4):
            get()

    child = multiprocessing.get_context('fork').Process(target=worker)
    child.start()
    child.join(10)
    assert child.exitcode == 70
    denied_peer(ledger, wire)
    assert marker.exists() == (phase == 'settle')
    if phase == 'reserve' and step != 'directory':
        assert not runs(ledger)
    else:
        settled = 1 if phase == 'settle' and step == 'directory' else None
        assert runs(ledger) == {'one': dict(reserved=4, settled=settled)}
