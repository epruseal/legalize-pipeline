"""The selected body must be one of the original publications."""
import json

import pytest

from admrules import cache, snapshot
from admrules.converter import xml_to_markdown
from admrules.import_admrules import build_commit_msg, import_from_cache, metadata_from_raw
from core.publication import PublicationReadError, publication_state
from tests.git_fault import FAILURES, wrap_git
from tests.test_admrules.test_snapshot import detail, init_repo
from tests.test_core.test_compiler_integration import git


@pytest.mark.parametrize('body', ['first', 'second', 'other'])
def test_selection_can_return_to_each_original(tmp_path, monkeypatch, body):
    """One revision can have more than one original. The selected body must be one of them (#117)."""
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    first = detail('1')
    bodies = {'first': first, 'second': first.replace('본문 1'.encode(), '다른 원 게시 본문'.encode()),
              'other': first.replace('본문 1'.encode(), '게시하지 않은 본문'.encode())}
    cache.put_detail('1', first)
    repo = tmp_path / 'repo'
    init_repo(repo)
    assert import_from_cache(repo, serials=['1'], commit=True)['committed'] == 1
    path = next(repo.rglob('본문.md'))
    path.write_text(xml_to_markdown(bodies['second']))
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(first)))
    cache.put_detail('2', detail('2', issue='20240201'))
    assert import_from_cache(repo, serials=['2'], commit=True)['committed'] == 1
    assert len({blob for _, blob in publication_state(repo).originals[('123', '1')]}) == 2
    cache.put_detail('1', bodies[body])
    selection = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'123': '1'}, 'required_body_ids': ['123'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
    before = git(repo, 'rev-parse', 'HEAD')
    if body == 'other':
        with pytest.raises(snapshot.RebuildRequired, match='selected body differs'):
            snapshot.reconcile_published_selection(repo, selection)
        assert git(repo, 'rev-parse', 'HEAD') == before
        return
    snapshot.reconcile_published_selection(repo, selection)
    assert [p.read_bytes() for p in repo.rglob('본문.md')] == [xml_to_markdown(bodies[body]).encode()]
    assert len(publication_state(repo).originals[('123', '1')]) == 2  # The correction is not a publication.


def _single_original(tmp_path, monkeypatch, *, body=None):
    """Publish rule 123 once and store a selection that names it, with ``body`` as the cached detail."""
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    first = detail('1')
    cache.put_detail('1', first)
    repo = tmp_path / 'repo'
    init_repo(repo)
    assert import_from_cache(repo, serials=['1'], commit=True)['committed'] == 1
    if body is not None:
        cache.put_detail('1', body)
    selection = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'123': '1'}, 'required_body_ids': ['123'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
    return repo, selection


@pytest.mark.parametrize('action,status', FAILURES)
def test_failed_original_read_is_not_a_different_body(tmp_path, monkeypatch, action, status):
    # #85: before, a failed cat-file read as "selected body differs" and asked for a rebuild.
    repo, selection = _single_original(tmp_path, monkeypatch)
    cache.put_detail('2', detail('2', issue='20240201'))
    assert import_from_cache(repo, serials=['2'], commit=True)['committed'] == 1  # The selection returns to revision 1.
    before = git(repo, 'rev-parse', 'HEAD')
    wrap_git(tmp_path, monkeypatch, '*" cat-file blob "*', action)
    with pytest.raises(PublicationReadError, match=rf'^Cannot read original publication: git cat-file {status}$') as error:
        snapshot.reconcile_published_selection(repo, selection)
    assert not isinstance(error.value, snapshot.RebuildRequired)
    assert git(repo, 'rev-parse', 'HEAD') == before


def test_different_original_body_still_asks_for_a_rebuild(tmp_path, monkeypatch):
    changed = detail('1').replace('본문 1'.encode(), '다른 원 게시 본문'.encode())
    repo, selection = _single_original(tmp_path, monkeypatch, body=changed)
    with pytest.raises(snapshot.RebuildRequired, match='selected body differs from its original publication$'):
        snapshot.reconcile_published_selection(repo, selection)


def test_same_original_body_reconciles(tmp_path, monkeypatch):
    repo, selection = _single_original(tmp_path, monkeypatch)
    snapshot.reconcile_published_selection(repo, selection)
