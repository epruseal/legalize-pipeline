"""Controls that tie two mutations to the acceptance contract."""
import json

import pytest

from admrules import cache, snapshot
from admrules.converter import xml_to_markdown
from admrules.import_admrules import build_commit_msg, import_from_cache, metadata_from_raw
from core.publication import publication_state
from tests.test_admrules.test_snapshot import detail, init_repo
from tests.test_core.test_compiler_integration import git


def test_ambiguous_original_cannot_choose_one_matching_blob(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    first = detail('1')
    second = first.replace('본문 1'.encode(), '다른 원 게시 본문'.encode())
    cache.put_detail('1', first)
    repo = tmp_path / 'repo'
    init_repo(repo)
    assert import_from_cache(repo, serials=['1'], commit=True)['committed'] == 1
    path = next(repo.rglob('본문.md'))
    path.write_text(xml_to_markdown(second))
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', build_commit_msg(metadata_from_raw(second)))
    cache.put_detail('2', detail('2', issue='20240201'))
    assert import_from_cache(repo, serials=['2'], commit=True)['committed'] == 1
    originals = publication_state(repo).originals[('123', '1')]
    blobs = {blob for _, blob in originals}
    assert len(blobs) == 2
    chosen = git(repo, 'cat-file', 'blob', next(iter(blobs)).decode())
    matching = first if xml_to_markdown(first).encode() == chosen else second
    assert xml_to_markdown(matching).encode() == chosen
    cache.put_detail('1', matching)
    selection = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'123': '1'}, 'required_body_ids': ['123'], 'refreshed_details': 0}
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
    before = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(snapshot.RebuildRequired, match='ambiguous'):
        snapshot.reconcile_published_selection(repo, selection)
    assert git(repo, 'rev-parse', 'HEAD') == before
