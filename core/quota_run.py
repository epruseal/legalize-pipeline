"""Reserve requests for one isolated process. Do not use the legacy cache counter."""

import hashlib
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .atomic_io import atomic_write_text


class QuotaError(RuntimeError):
    """Stop the isolated run without retrying the request."""


def _require(condition):
    if not condition:
        raise QuotaError("Invalid or unavailable request budget")


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _count(value):
    _require(type(value) is int and value >= 0)
    return value


def _text(value):
    _require(isinstance(value, str) and value.strip())
    return value


def _now(zone):
    return datetime.now(zone)


def _check_window(baseline):
    zone = ZoneInfo(_text(baseline['zone']))
    now = _now(zone)
    stopped, drained, verified, cutoff = (
        datetime.fromisoformat(_text(baseline[key]))
        for key in ('stopped', 'drained', 'verified', 'cutoff')
    )
    _require(all(t.tzinfo is not None and t.astimezone(zone).date() == now.date()
                 for t in (stopped, drained, verified, cutoff)))
    _require(stopped <= drained <= verified <= now < cutoff)
    return now.timestamp()


def _validate(data):
    _require(isinstance(data, dict) and set(data) == {'baseline', 'runs'})
    base = data['baseline']
    _require(isinstance(base, dict) and set(base) == {
        'zone', 'stopped', 'drained', 'verified', 'cutoff', 'control_evidence',
        'usage_evidence', 'attribution_evidence', 'limit', 'used_upper',
    })
    for field in ('control_evidence', 'usage_evidence', 'attribution_evidence'):
        _text(base[field])
    available = _count(base['limit']) - _count(base['used_upper'])
    _require(isinstance(data['runs'], dict))
    for name, row in data['runs'].items():
        _text(name)
        _require(isinstance(row, dict) and set(row) == {'reserved', 'settled'})
        amount = _count(row['reserved'])
        _require(amount > 0)
        if row['settled'] is not None:
            _require(_count(row['settled']) <= amount)
            amount = row['settled']
        available -= amount
    _require(available >= 0)
    return available


def _seal(raw, stamp):
    digest = hashlib.sha256(raw + b'\n' + stamp).hexdigest().encode('ascii')
    return stamp + b' ' + digest


def _invalidate(fd):
    # An empty control file blocks all peers until manual recovery.
    os.ftruncate(fd, 0)
    os.fsync(fd)


def _publish(fd, raw, stamp):
    record = _seal(raw, stamp)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.write(fd, record) != len(record):
            raise OSError('Incomplete quota seal')
        os.fsync(fd)
    except BaseException:
        _invalidate(fd)
        raise


@contextmanager
def _locked(path):
    import fcntl

    try:
        lock = path.with_name(path.name + '.lock').open('r+b', buffering=0)
    except OSError as exc:
        raise QuotaError('Missing quota control file') from exc
    with lock:
        fd = lock.fileno()
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            raw = path.read_bytes()
            record = lock.read()
            stamp = record.partition(b' ')[0]
            _require(record == _seal(raw, stamp))
            previous = float(stamp)
            data = json.loads(raw, object_pairs_hook=_unique)
            available = _validate(data)
            # A crash or a clock fault must leave the shared gate closed.
            _invalidate(fd)
            observed = _check_window(data['baseline'])
            _require(observed > previous)
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            raise QuotaError('Cannot verify request ledger') from exc
        before = json.dumps(data, sort_keys=True)
        yield data, available
        encoded = json.dumps(data, sort_keys=True)
        _require(path.read_bytes() == raw)
        if encoded != before:
            _save(path, encoded)
            raw = encoded.encode('utf-8')
            _require(path.read_bytes() == raw)
        _finish(fd, raw, data, observed)


def _finish(fd, raw, data, observed):
    now = _check_window(data['baseline'])
    _require(now > observed)
    _publish(fd, raw, repr(now).encode('ascii'))
    try:
        _require(_check_window(data['baseline']) > now)
    except BaseException:
        _invalidate(fd)
        raise


def _save(path, encoded):
    # atomic_write_text syncs the temporary file before replacement.
    atomic_write_text(path, encoded)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class _Reservation:
    def __init__(self, path, name, amount):
        _require(path.is_absolute() and path == path.resolve())
        self.path = path
        self.name = _text(name)
        self.amount = _count(amount)
        self.owner = os.getpid()
        self.used = self.inflight = 0
        self.failed = False
        self.lock = threading.Lock()
        with _locked(path) as (data, available):
            admitted = name not in data['runs'] and 0 < amount <= available
            if admitted:
                self.baseline = data['baseline']
                data['runs'][name] = {'reserved': amount, 'settled': None}
        _require(admitted)

    def _pending(self, data):
        _require(self.baseline == data['baseline'])
        row = data['runs'].get(self.name)
        _require(row == {'reserved': self.amount, 'settled': None})
        return row

    @contextmanager
    def attempt(self, charge=None):
        from .quota_budget import DailyLimitExceeded

        refusal = None
        _require(self.owner == os.getpid())
        with self.lock:
            _require(not self.failed and self.used < self.amount)
            self.failed = True
            with _locked(self.path) as (data, _):
                self._pending(data)
                # Only a pre-write limit refusal can leave the gate usable.
                try:
                    if charge is not None:
                        charge()
                except DailyLimitExceeded as exc:
                    refusal = exc
                else:
                    self.used += 1
                    self.inflight += 1
            self.failed = False
            if refusal is not None:
                raise refusal
        completed = False
        try:
            yield
            completed = True
        finally:
            with self.lock:
                # Without a response, the provider may have accepted the request.
                try:
                    with _locked(self.path) as (data, _):
                        self._pending(data)
                        if not completed:
                            raise QuotaError('Unconfirmed request attribution') from None
                except BaseException:
                    self.failed = True
                    raise
                self.inflight -= 1

    def settle(self):
        _require(self.owner == os.getpid())
        with self.lock:
            _require(not self.failed and self.inflight == 0)
            self.failed = True
            with _locked(self.path) as (data, _):
                self._pending(data)['settled'] = self.used


# A process that opts in must never fall back to unguarded HTTP, even on error.
_CLOSED = object()
_active = None
_start_lock = threading.Lock()


@contextmanager
def reserved_run(path: Path, run_id: str, amount: int):
    """Start once before creating workers. Join all workers before leaving this scope."""
    global _active
    with _start_lock:
        _require(_active is None)
        _active = _CLOSED
        run = _Reservation(path, run_id, amount)
        _active = run
    try:
        yield
        run.settle()
    finally:
        _active = _CLOSED
        if run.owner == os.getpid():
            with run.lock:
                run.failed = True


def current_run() -> _Reservation | None:
    run = _active
    _require(run is not _CLOSED)
    return run
