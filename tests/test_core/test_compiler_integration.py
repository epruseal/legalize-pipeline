"""Exercise real compiler baselines without a network connection."""
import json
import os
from pathlib import Path
import subprocess

import pytest

from core.attachments import configured, rendering_disabled
from core.compiler_handoff import require_compiler_handoff
from core.publication import published


ROOT = Path(__file__).resolve().parents[2]
def compiler_binary(name):
    import hashlib
    directory = os.environ.get('LEGALIZE_COMPILER_BIN_DIR')
    assert directory, 'Set LEGALIZE_COMPILER_BIN_DIR for the real compiler integration gate'
    expected = os.environ.get('LEGALIZE_LAWS_COMPILER_SHA256' if name == 'legalize-kr-compiler' else 'LEGALIZE_ADMIN_COMPILER_SHA256')
    assert expected, 'Supply the compiler SHA256 for this gate'
    binary = Path(directory) / name
    assert binary.is_file(), 'The real compiler binary is required'
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == expected
    return binary


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args])


def law_xml(serial='503', date='20020101', body='제1조 목적'):
    articles = f'<조문><조문단위><조문번호>1</조문번호><조문내용>{body}</조문내용></조문단위></조문>' if body else ''
    return (f'<법령><기본정보><법령ID>090001</법령ID><공포일자>{date}</공포일자><공포번호>{serial}</공포번호>'
            '<법종구분>법률</법종구분><법령명_한글>검증법</법령명_한글><시행일자>20020201</시행일자>'
            '<제개정구분명>일부개정</제개정구분명></기본정보>' + articles +
            '<별표><별표단위><별표번호>0001</별표번호><별표구분>별표</별표구분><별표제목>시험표</별표제목>'
            '<별표서식파일링크>https://www.law.go.kr/LSW/flDownload.do?flSeq=1001</별표서식파일링크></별표단위></별표></법령>').encode()


def rule_xml(serial='123', date='20240504', body='제1조 목적'):
    return (f'<AdmRulService><행정규칙ID>ABC</행정규칙ID><행정규칙일련번호>{serial}</행정규칙일련번호>'
            '<행정규칙명>시험 지침</행정규칙명><행정규칙종류>고시</행정규칙종류><소관부처명>행정안전부</소관부처명>'
            f'<발령번호>제1호</발령번호><발령일자>{date}</발령일자><시행일자>20240505</시행일자>'
            f'<제개정구분명>제정</제개정구분명><현행연혁구분>현행</현행연혁구분><조문내용>{body}</조문내용>'
            '<별표><별표단위><별표번호>0001</별표번호><별표구분>별표</별표구분><별표제목>시험표</별표제목>'
            '<별표서식파일링크>https://www.law.go.kr/LSW/flDownload.do?flSeq=1001</별표서식파일링크></별표단위></별표><부칙><부칙공포일자>20240504</부칙공포일자><부칙공포번호>1</부칙공포번호><부칙내용><![CDATA[부칙 <제1호>\n이 지침은 발령한 날부터 시행한다.]]></부칙내용></부칙></AdmRulService>').encode()


@pytest.fixture
def environment(tmp_path, monkeypatch):
    temporary = tmp_path / 'tmp'
    temporary.mkdir()
    monkeypatch.setenv('TMPDIR', str(temporary))
    import tempfile
    monkeypatch.setattr(tempfile, 'tempdir', str(temporary))
    attachments = tmp_path / 'attachments'
    attachments.mkdir()
    return tmp_path, attachments


def compile_baseline(root, corpus, sources, *, attachments=None, selected='123'):
    name = 'legalize-kr-compiler' if corpus == 'laws' else 'admrule-kr-compiler'
    binary = compiler_binary(name)
    cache = root / 'cache'
    detail = cache / 'detail' if corpus == 'laws' else cache
    detail.mkdir(parents=True)
    for serial, raw in sources.items():
        (detail / (serial + '.xml')).write_bytes(raw)
    if corpus == 'admrules':
        (cache / 'current_snapshot.json').write_text(json.dumps({'schema_version': 1, 'observed_on': '2025-01-01', 'rules': selected if isinstance(selected, dict) else {'ABC': selected}}))
    bare = root / 'baseline.git'
    manifest = root / 'manifest.json'
    command = [str(binary), str(cache), '-o', str(bare), '--manifest', str(manifest)]
    if attachments:
        command += ['--attachments-dir', str(attachments)]
    result = subprocess.run(command, capture_output=True)
    (root / 'compiler.stdout').write_bytes(result.stdout)
    (root / 'compiler.stderr').write_bytes(result.stderr)
    assert result.returncode == 0, result.stderr.decode()
    repo = root / 'clone'
    subprocess.run(['git', 'clone', '-q', str(bare), str(repo)], check=True)
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    return repo, cache, manifest


def isolate_laws(monkeypatch, root, repo, cache):
    from laws import api_client, cache as storage, checkpoint, failures, git_engine, import_laws, update
    for module in [import_laws, update]:
        monkeypatch.setattr(module, 'KR_DIR', repo / 'kr')
    monkeypatch.setattr(git_engine, 'LAW_REPO', repo)
    monkeypatch.setattr(storage, 'CACHE_DIR', cache)
    monkeypatch.setattr(checkpoint, 'CHECKPOINT_FILE', root / 'checkpoint.json')
    monkeypatch.setattr(failures, 'FAILED_FILE', root / 'failed.json')
    monkeypatch.setattr(failures, 'LOCK_FILE', root / 'failed.lock')
    monkeypatch.setattr(update, 'LAW_API_KEY', 'fixture')
    monkeypatch.setattr(api_client, '_request', lambda *a, **kw: pytest.fail('detail network'))
    return update, checkpoint, failures


@pytest.mark.parametrize('mode', ['off', 'on'])
def test_real_laws_render_and_two_updates(environment, monkeypatch, mode):
    root, attachments = environment
    repo, cache, manifest = compile_baseline(root, 'laws', {'503': law_xml()}, attachments=attachments if mode == 'on' else None)
    update, checkpoint, _ = isolate_laws(monkeypatch, root, repo, cache)
    from laws.api_client import get_law_detail
    from laws.converter import law_to_markdown
    context = configured(attachments) if mode == 'on' else rendering_disabled()
    with context:
        assert law_to_markdown(get_law_detail('503')).encode() == git(repo, 'show', 'HEAD:kr/검증법/법률.md')
        entries = [{'법령일련번호': '504', '법령명한글': '검증법', '공포일자': '20030101'}]
        monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': entries, 'totalCnt': len(entries)})
        (cache / 'detail' / '504.xml').write_bytes(law_xml('504', '20030101', '제1조 새 본문'))
        assert update.update(augment_history=False, compiler_manifest=manifest, compiler_attachments=mode) == 1
        assert update.update(augment_history=False, compiler_manifest=manifest, compiler_attachments=mode) == 0
        assert published(repo, 'laws', '090001', '503')
        assert published(repo, 'laws', '090001', '504')
        assert not git(repo, 'status', '--porcelain')
        assert '504' in checkpoint.get_processed_msts()


def test_real_laws_empty_cache_failure_and_repair(environment, monkeypatch):
    root, _ = environment
    repo, cache, manifest = compile_baseline(root, 'laws', {'503': law_xml()})
    update, checkpoint, failures = isolate_laws(monkeypatch, root, repo, cache)
    entries = [{'법령일련번호': '504', '법령명한글': '검증법', '공포일자': '20030101'}]
    monkeypatch.setattr(update, 'search_laws', lambda **kw: {'laws': entries, 'totalCnt': 1})
    (cache / 'detail' / '504.xml').write_bytes(law_xml('504', '20030101', ''))
    original = git(repo, 'rev-parse', 'HEAD')
    body = git(repo, 'show', 'HEAD:kr/검증법/법률.md')
    attempts = []
    original_mark = failures.mark_failed
    def record_attempt(*args, **kwargs):
        attempts.append(args[0] if args else kwargs['mst'])
        return original_mark(*args, **kwargs)
    monkeypatch.setattr(failures, 'mark_failed', record_attempt)
    for attempt in range(2):
        with pytest.raises(update.IncompleteUpdate, match='errors=1, failures=0, held=0'):
            update.update(augment_history=False, compiler_manifest=manifest, compiler_attachments='off')
        assert git(repo, 'rev-parse', 'HEAD') == original
        assert (repo / 'kr' / '검증법' / '법률.md').read_bytes() == body
        assert not git(repo, 'status', '--porcelain')
        assert '504' not in checkpoint.get_processed_msts()
        assert failures.get_failed_msts()['504']['reason'] == 'empty_body'
        assert attempts == ['504'] * (attempt + 1)
    (cache / 'detail' / '504.xml').write_bytes(law_xml('504', '20030101', '제1조 교정 본문'))
    assert update.update(augment_history=False, compiler_manifest=manifest, compiler_attachments='off') == 1
    assert '504' in checkpoint.get_processed_msts()
    assert '504' not in failures.get_failed_msts()
    from laws.api_client import get_law_detail
    from laws.converter import law_to_markdown
    assert git(repo, 'show', 'HEAD:kr/검증법/법률.md') == law_to_markdown(get_law_detail('504')).encode()


@pytest.mark.parametrize('mode', ['off', 'on'])
@pytest.mark.parametrize('stored', ['valid', 'unstored', 'different', 'invalid_date', 'clean_filter'])
def test_real_admin_current_selection_transition(environment, monkeypatch, mode, stored):
    root, attachments = environment
    repo, cache, manifest = compile_baseline(root, 'admrules', {'123': rule_xml(), '124': rule_xml('124', '20240601', '제1조 다음 본문')}, attachments=attachments if mode == 'on' else None)
    from admrules import cache as storage, update
    from admrules.converter import xml_to_markdown
    monkeypatch.setattr(storage, 'CACHE_DIR', cache)
    entries = [{'행정규칙ID': 'ABC', '행정규칙일련번호': '124'}]
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kwargs: entries)
    class Counter:
        def snapshot(self):
            return 2, 0, 0
    monkeypatch.setattr(update, 'fetch_details', lambda *a, **kw: Counter())
    selection = {'schema_version': 1, 'observed_on': '2025-01-02', 'rules': {'ABC': '124'}, 'required_body_ids': ['ABC'], 'refreshed_details': 0}
    def store_selection(*args, **kwargs):
        disk = dict(selection)
        if stored == 'different':
            disk['rules'] = {'ABC': '123'}
        elif stored == 'invalid_date':
            disk['observed_on'] = 'invalid'
        if stored != 'unstored':
            (cache / 'current_snapshot.json').write_text(json.dumps(disk))
        return selection
    monkeypatch.setattr(update, 'write_current_snapshot', store_selection)
    context = configured(attachments) if mode == 'on' else rendering_disabled()
    with context:
        path = '행정안전부/_본부/고시/시험 지침/본문.md'
        assert git(repo, 'show', 'HEAD:' + path) == xml_to_markdown(rule_xml()).encode()
        assert '\n\n## 부칙\n\n부칙 <제1호>\n이 지침은 발령한 날부터 시행한다.\n'.encode() in git(repo, 'show', 'HEAD:' + path)
        before = int(git(repo, 'rev-list', '--count', 'HEAD'))
        filter_head = git(repo, 'rev-parse', 'HEAD')
        filter_body = git(repo, 'show', 'HEAD:' + path)
        if stored == 'clean_filter':
            git(repo, 'config', 'filter.corrupt.clean', "sed 's/다음 본문/변조 본문/g'")
            git(repo, 'config', 'filter.corrupt.smudge', 'cat')
            attributes = Path(git(repo, 'rev-parse', '--git-path', 'info/attributes').decode().strip())
            if not attributes.is_absolute():
                attributes = repo / attributes
            attributes.write_text('*.md filter=corrupt\n')
            assert not git(repo, 'status', '--porcelain')
            assert git(repo, 'rev-parse', 'HEAD') == filter_head
            assert git(repo, 'show', 'HEAD:' + path) == filter_body
        if stored != 'valid':
            from admrules.snapshot import RebuildRequired
            head = git(repo, 'rev-parse', 'HEAD')
            with pytest.raises(RebuildRequired):
                update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments=mode)
            assert git(repo, 'rev-parse', 'HEAD') == head
            assert not git(repo, 'status', '--porcelain')
            return
        stats = update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments=mode)
        assert stats['committed'] == 0
        assert stats['snapshot_committed'] == 1
        assert int(git(repo, 'rev-list', '--count', 'HEAD')) == before + 1
        assert git(repo, 'show', 'HEAD:' + path) == xml_to_markdown(rule_xml('124', '20240601', '제1조 다음 본문')).encode()
        stats = update.run(repo=repo, commit=True, compiler_manifest=manifest, compiler_attachments=mode)
        assert stats['committed'] == stats['snapshot_committed'] == 0
        assert int(git(repo, 'rev-list', '--count', 'HEAD')) == before + 1
        assert not git(repo, 'status', '--porcelain')


def test_real_admin_exchanged_names_keep_the_compiler_paths(tmp_path, monkeypatch):
    """The compiler gives two rules that exchanged their names the plain paths. The daily update keeps them (#260).

    The history has both current bodies at a path with a suffix, because the other rule had the name first.
    """
    from functools import partial

    from admrules import fetch_cache, update
    from admrules.converter import xml_to_markdown
    from tests.test_admrules.test_daily_series import PATH, TREE, World, rev

    title, first, second = '규정', '{} 하나', '{} 둘'
    past = dict(a=rev(name=first, state='past'), b=rev('C', name=second, state='past'))
    days = {
        0: past | dict(c=rev(day=0, name=second), r=rev('C', day=0, name=first)),
        2: past | dict(c=rev(day=0, name=second, file='정정한 서식'), r=rev('C', day=0, name=first, file='정정한 서식')),
        3: past | dict(c=rev(day=0, name=second, state='past'), r=rev('C', day=0, name=first, file='정정한 서식'),
                       d=rev(day=3, name=second)),
    }
    world = World(tmp_path, monkeypatch, {title: days})
    monkeypatch.setattr(fetch_cache, 'CYCLE_DAYS', 1)  # Each update receives the current details again.
    serials = {key: serial for (_, key), serial in world.serials.items()} | {'d': '1009'}
    world.serials[title, 'd'] = serials['d']
    sources = {serial: world.source(serial) for _, _, serial, _ in world.revisions()}
    current = {world.identity(title, item): serial for _, _, serial, item in world.revisions() if item.state == 'current'}
    world.repo, _, manifest = compile_baseline(tmp_path, 'admrules', sources, selected=current)
    monkeypatch.setattr(update, 'run', partial(update.run, compiler_manifest=manifest, compiler_attachments='off'))

    plain = {key: PATH.format(name.format(title)) for key, name in (('c', second), ('r', first), ('d', second))}
    history = git(world.repo, '-c', 'core.quotePath=false', 'log', '--no-renames', '--format=', '--name-only').decode()
    assert all(f'{plain[key]}_제1호/본문.md' in history for key in 'cr')

    def documents(keys):
        return {serials[key]: (plain[key], xml_to_markdown(world.source(serials[key])).encode()) for key in keys}

    # Day: the serials that the update publishes, whether it corrects the tree, and the documents after it.
    expected = [('', False, 'cr'), ('', False, 'cr'), ('', True, 'cr'), ('d', False, 'rd'), ('', False, 'rd')]
    with rendering_disabled():
        assert world.documents() == documents('cr')
        for world.day, (new, corrected, keys) in enumerate(expected):
            head = git(world.repo, 'rev-parse', 'HEAD')
            commits = world.run()
            assert (world.day, [serial for _, serial, _ in commits if serial]) == (world.day, [serials[key] for key in new])
            assert (world.day, [subject for subject, serial, _ in commits if not serial]) == (world.day, [TREE] * corrected)
            assert (git(world.repo, 'rev-parse', 'HEAD') == head) is not bool(commits)
            assert not world.held()
            assert world.documents() == documents(keys)
