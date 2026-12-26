"""Exercise two boundary cases with local fixture repositories only."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from core.compiler_handoff import CompilerHandoffError, require_compiler_handoff
from tests.test_core.test_compiler_integration import compiler_binary, git, rule_xml


def test_rejected_promisor_repo_does_not_lazy_fetch(tmp_path):
    donor = tmp_path / 'donor'
    donor.mkdir()
    git(donor, 'init', '-q')
    git(donor, 'config', 'user.name', 'Fixture')
    git(donor, 'config', 'user.email', 'fixture@example.invalid')
    path = donor / 'kr/fixture/법률.md'
    path.parent.mkdir(parents=True)
    path.write_text("---\n법령ID: '1'\n법령MST: '10'\n---\n본문\n")
    git(donor, 'add', '.')
    git(donor, 'commit', '-qm', 'fixture')
    git(donor, 'config', 'uploadpack.allowFilter', 'true')
    git(donor, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
    repo = tmp_path / 'recipient'
    subprocess.run(['git', 'clone', '-q', '--no-hardlinks', str(donor), str(repo)], check=True)
    head = git(repo, 'rev-parse', 'HEAD').decode().strip()
    tree = git(repo, 'rev-parse', 'HEAD^{tree}').decode().strip()
    missing = repo / '.git/objects' / tree[:2] / tree[2:]
    assert missing.exists()
    missing.unlink()
    git(repo, 'config', 'extensions.partialClone', 'origin')
    git(repo, 'config', 'remote.origin.promisor', 'true')
    git(repo, 'config', 'remote.origin.partialclonefilter', 'blob:none')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'schema_version': 1, 'head_commit_sha': head, 'output_kind': 'bare', 'commit_date_basis': 'promulgation', 'source_date_field': '공포일자', 'date_index': {'schema_version': 1, 'head_commit_sha': head, 'dataset': 'laws', 'basis': 'promulgation', 'revisions': [{'identity': '1', 'revision': '10'}]}}))
    before = {str(path.relative_to(repo / '.git')): path.read_bytes() for path in (repo / '.git').rglob('*') if path.is_file()}
    with pytest.raises(CompilerHandoffError):
        require_compiler_handoff(repo, 'laws', manifest=manifest, attachments='off')
    after = {str(path.relative_to(repo / '.git')): path.read_bytes() for path in (repo / '.git').rglob('*') if path.is_file()}
    changed = sorted(key for key in set(before) | set(after) if before.get(key) != after.get(key))
    print('REJECTED_PROMISOR_LOCAL_FETCH ' + json.dumps({'changed_git_paths': changed, 'local_remote': str(donor)}))
    assert not changed, 'Rejected promisor repository lazily fetched and wrote objects before validation'


def test_real_admin_cli_rejects_same_serial_repeal(tmp_path, monkeypatch):
    from admrules import api_client, cache as storage, update
    root = tmp_path
    cache = root / 'cache'
    cache.mkdir()
    first = rule_xml('123')
    second = rule_xml('200', '20240701').replace('<행정규칙ID>ABC</행정규칙ID>'.encode(), '<행정규칙ID>DEF</행정규칙ID>'.encode()).replace('<행정규칙명>시험 지침</행정규칙명>'.encode(), '<행정규칙명>다른 지침</행정규칙명>'.encode())
    (cache / '123.xml').write_bytes(first)
    (cache / '200.xml').write_bytes(second)
    (cache / 'current_snapshot.json').write_text(json.dumps({'schema_version': 1, 'observed_on': '2025-01-01', 'rules': {'ABC': '123', 'DEF': '200'}}))
    bare = root / 'baseline.git'
    manifest = root / 'manifest.json'
    command = [str(compiler_binary('admrule-kr-compiler')), str(cache), '-o', str(bare), '--manifest', str(manifest)]
    result = subprocess.run(command, capture_output=True)
    (root / 'compiler.stdout').write_bytes(result.stdout)
    (root / 'compiler.stderr').write_bytes(result.stderr)
    assert result.returncode == 0
    repo = root / 'clone'
    subprocess.run(['git', 'clone', '-q', str(bare), str(repo)], check=True)
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    before = git(repo, 'rev-parse', 'HEAD')
    paths = sorted(str(p.relative_to(repo)) for p in repo.rglob('본문.md'))
    assert len(paths) == 2
    require_compiler_handoff(repo, 'admrules', manifest=manifest, attachments='off')
    repeal = first.replace('<제개정구분명>제정</제개정구분명>'.encode(), '<제개정구분명>폐지</제개정구분명><제개정구분코드>200404</제개정구분코드>'.encode())
    (cache / '123.xml').write_bytes(repeal)
    monkeypatch.setattr(storage, 'CACHE_DIR', cache)
    current = [{'행정규칙ID': 'DEF', '행정규칙일련번호': '200', '현행연혁구분': '현행', '제개정구분명': '제정'}]
    history = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '123', '현행연혁구분': '연혁', '제개정구분명': '폐지', '제개정구분코드': '200404'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: current if kw.get('history') is False else history)
    class Counter:
        def snapshot(self):
            return 2, 0, 0
    monkeypatch.setattr(update, 'fetch_details', lambda *a, **kw: Counter())
    # The live detail is the same repeal. It does not show that the rule is not current.
    monkeypatch.setattr(api_client, 'get_admrule_detail', lambda serial, **kw: storage.get_detail(serial))
    monkeypatch.setattr(api_client, '_request', lambda url, params: SimpleNamespace(content=storage.get_detail(params['ID'])))
    monkeypatch.setattr(sys, 'argv', ['admrules.update', '--repo', str(repo), '--commit', '--compiler-manifest', str(manifest), '--compiler-attachments', 'off'])
    rejected = False
    try:
        update.main()
    except (SystemExit, RuntimeError):
        rejected = True
    after = git(repo, 'rev-parse', 'HEAD')
    new_paths = sorted(str(p.relative_to(repo)) for p in repo.rglob('본문.md'))
    events = git(repo, 'log', '--format=%H', '--grep=^행정규칙일련번호: 123$').decode().splitlines()
    print('SAME_SERIAL_REPEAL ' + json.dumps({'rejected': rejected, 'head_changed': before != after, 'before_paths': paths, 'after_paths': new_paths, 'serial_event_count': len(events)}, ensure_ascii=False))
    assert rejected and before == after and paths == new_paths, 'Explicit compiler CLI accepted same-serial deletion and advanced the publication branch'
