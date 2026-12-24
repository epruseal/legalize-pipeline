"""Check the publication order for administrative rules."""
from unittest.mock import patch

from admrules import cache, import_admrules as imp, update
from core import publication, recovery
from tests.test_admrules.test_snapshot import detail, init_repo
from tests.test_admrules.test_update import _head, _published_without_detail


def test_direct_import_publishes_one_serial_once(tmp_path, monkeypatch):
    """The second body of one serial does not replace the publication of the first."""
    repo = tmp_path / 'repo'
    init_repo(repo)
    originals = publication.publication_state(repo).originals
    raw = detail('1')
    changed = raw.replace('본문'.encode(), '교정'.encode())
    monkeypatch.setattr(imp, 'iter_cached_entries', lambda *_: iter([('1', raw), ('1', changed)]))
    stats = imp.import_from_cache(repo, commit=True, original_publications=originals)
    assert (stats['committed'], stats['skipped']) == (1, 1)
    assert set(originals) == {('123', '1')}
    assert '본문 1' in next(repo.rglob('본문.md')).read_text()


def test_earlier_revisions_wait_in_publication_order(tmp_path, monkeypatch):
    repo, head, selection, _ = _published_without_detail(tmp_path, monkeypatch)
    cache.put_detail('3', detail('3', issue='20231231'))
    cache.put_detail('4', detail('4', issue='20231230'))
    with patch.object(imp, 'defer_revision', wraps=imp.defer_revision) as defer:
        assert update._publish_incremental(repo, ['3', '4'], selection)['recovery_pending'] == 2
        assert [call.args[2] for call in defer.call_args_list] == ['4', '3']
    assert set(recovery.pending(repo)) == {'admrules:3', 'admrules:4'}
    assert _head(repo) == head
