"""Check the published batch before its first detail request."""

import builtins
import os
import sys
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest
import requests
import yaml

from admrules import absent_published_details, cache, source_run, update
from core import http, quota_budget as budget


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'xml')
    monkeypatch.setattr(budget, 'DEFAULT_DAILY_BUDGET', 10)
    monkeypatch.setattr(absent_published_details, 'SOURCE_ABSENT_PUBLISHED_SERIALS', {'3', '4'})
    reservation = SimpleNamespace(owner=os.getpid(), lock=Lock(), failed=False, amount=5, used=3)
    monkeypatch.setitem(sys.modules, 'core.quota_run', SimpleNamespace(current_run=lambda: reservation))
    token = source_run.active.set(SimpleNamespace(targets={'4': 'id'}, observed={'5': b'cached'}, missing=set()))
    calls = []

    def recover(serials):
        calls.extend(serials)
        for serial in serials:
            cache.put_detail(serial, b'xml')

    monkeypatch.setattr(update, 'recover_details', recover)
    cache.put_detail('1', b'xml')
    try:
        yield reservation, calls
    finally:
        source_run.active.reset(token)


@pytest.mark.parametrize('daily,reserved', [(1, 2), (2, 1), (2, 2)])
def test_actual_batch_uses_both_limits_without_charge(batch, daily, reserved):
    run, calls = batch
    run.used = run.amount - reserved
    budget.record_requests(7 - daily, corpus='other')
    before = budget.STATE_FILE.read_bytes(), run.used
    evidence = ['5', '4', '3', '2', '2', '1']
    if min(daily, reserved) < 2:
        with pytest.raises(RuntimeError, match='count=2'):
            update._require_published_details(cache, evidence)
        assert calls == []
    else:
        assert update._require_published_details(cache, evidence) == {'3'}
        assert calls == ['2', '4']
    assert (budget.STATE_FILE.read_bytes(), run.used) == before


def test_no_check_for_hits_and_exemptions(batch, monkeypatch):
    monkeypatch.setattr(source_run, 'check_refetch_budget', lambda n: pytest.fail('unexpected check'))
    assert update._require_published_details(cache, ['1', '3', '5']) == {'3'}
    assert not batch[1]


@pytest.mark.parametrize('fault', ['owner', 'failed', 'used', 'closed'])
def test_invalid_reservation_stops_recovery(batch, fault):
    run, calls = batch
    if fault == 'owner':
        run.owner += 1
        run.lock = None  # A child cannot acquire the inherited lock.
    elif fault == 'closed':
        def closed():
            raise RuntimeError('closed')
        sys.modules['core.quota_run'].current_run = closed
    elif fault == 'failed':
        run.failed = True
    else:
        run.used = -1
    with pytest.raises(RuntimeError):
        update._require_published_details(cache, ['2'])
    assert not calls and not budget.STATE_FILE.exists()


@pytest.mark.parametrize('missing', ['core.quota_run', 'internal_dependency'])
def test_only_absent_optional_module_allows_legacy_mode(batch, monkeypatch, missing):
    original = builtins.__import__

    def load(name, *args, **kwargs):
        if name == 'core.quota_run':
            raise ModuleNotFoundError(name=missing)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', load)
    if missing == 'core.quota_run':
        update._require_published_details(cache, ['2'])
        assert batch[1] == ['2']
    else:
        with pytest.raises(ModuleNotFoundError):
            update._require_published_details(cache, ['2'])
        assert not batch[1]


def test_retry_still_checks_daily_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'xml')
    monkeypatch.setattr(budget, 'DEFAULT_DAILY_BUDGET', 2)
    monkeypatch.setattr(http.time, 'sleep', lambda _: None)
    calls = []

    def fail(url, *, params, timeout):
        calls.append(params['ID'])
        raise requests.Timeout('mock timeout')

    monkeypatch.setattr(http.requests, 'get', fail)
    token = source_run.active.set(SimpleNamespace(targets={}, observed={}, missing=set()))
    try:
        with pytest.raises(RuntimeError, match='quota guardrail'):
            update._require_published_details(cache, ['2'])
    finally:
        source_run.active.reset(token)
    assert calls == ['2'] and budget.used_today() == 1


def test_daily_update_has_the_budget_of_the_cache_refresh(tmp_path, monkeypatch):
    # #156: both workflows use one ledger. With the default budget, the requests of the cache
    # refresh stop the update.
    def workflow_env(name):
        path = Path(__file__).resolve().parents[2] / f'.github/workflows/daily-{name}.yml'
        return yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)['env']

    update_env, cache_env = workflow_env('admrule-update'), workflow_env('cache-refresh')
    for name in ('LEGALIZE_CACHE_DIR', 'LAW_API_DAILY_BUDGET'):
        assert update_env[name] == cache_env[name]
    daily = budget._parse_budget(update_env['LAW_API_DAILY_BUDGET'])
    monkeypatch.setattr(budget, 'STATE_FILE', tmp_path / 'quota.json')
    budget.record_requests(100_000, corpus='ordinances')
    monkeypatch.setattr(budget, 'DEFAULT_DAILY_BUDGET', budget._parse_budget(None))
    with pytest.raises(budget.DailyLimitExceeded):
        source_run.check_budget(1)
    monkeypatch.setattr(budget, 'DEFAULT_DAILY_BUDGET', daily)
    left = int(daily * 0.70) - 100_000
    source_run.check_budget(left)
    with pytest.raises(budget.DailyLimitExceeded):
        source_run.check_budget(left + 1)
