"""Check snapshot isolation and publication order for administrative rules."""
from unittest.mock import patch

import pytest

from admrules import cache, import_admrules as imp, update
from admrules.snapshot import RebuildRequired
from core import publication, recovery
from tests.test_admrules.test_snapshot import detail, init_repo
from tests.test_admrules.test_update import _head, _published_without_detail


def test_direct_import_reads_new_publication(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    init_repo(repo)
    originals = publication.publication_state(repo).originals
    raw = detail('1')
    changed = raw.replace('본문'.encode(), '교정'.encode())
    monkeypatch.setattr(imp, 'iter_cached_entries', lambda *_: iter([('1', raw), ('1', changed)]))
    with patch.object(imp, '_by_serial', side_effect=AssertionError('live index')):
        with pytest.raises(RebuildRequired, match='original publication changed$'):
            imp.import_from_cache(repo, commit=True, original_publications=originals)
    assert set(originals) == {('123', '1')}
    assert '본문 1' in next(repo.rglob('본문.md')).read_text()


def test_snapshot_rejects_two_identities_for_one_serial(tmp_path):
    originals = {('123', '1'): {(b'a', b'1')}, ('456', '1'): {(b'b', b'2')}}
    entry = dict(serial='1', identity='123', repeal=False, rel_path='a', markdown='text')
    with pytest.raises(RebuildRequired, match='ambiguous original publication identity$'):
        imp.verify_original(tmp_path, entry, originals, {}, by_serial=imp._by_serial(originals))


def test_one_snapshot_index_and_earlier_pending_order(tmp_path, monkeypatch):
    repo, head, selection, sources = _published_without_detail(tmp_path, monkeypatch)
    cache.put_detail('3', detail('3', issue='20231231'))
    cache.put_detail('4', detail('4', issue='20231230'))
    cache.put_detail('1', sources['1'].replace('본문'.encode(), '교정'.encode()))
    with patch.object(imp, '_by_serial', wraps=imp._by_serial) as build, \
            patch.object(imp, 'defer_revision', wraps=imp.defer_revision) as defer, \
            patch.object(imp, 'verify_original', wraps=imp.verify_original) as verify:
        with pytest.raises(RebuildRequired, match='body differs: count=1 serials=1$'):
            update._publish_incremental(repo, ['3', '4'], selection)
        build.assert_called_once()
        assert verify.call_count == 4
        assert len({id(call.kwargs['by_serial']) for call in verify.call_args_list}) == 1
        assert all(call.kwargs['by_serial'] is not None for call in verify.call_args_list)
        assert [call.args[2] for call in defer.call_args_list] == ['4', '3']
    assert set(recovery.pending(repo)) == {'admrules:3', 'admrules:4'}
    assert _head(repo) == head
