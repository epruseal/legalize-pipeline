import subprocess
from unittest.mock import patch

import pytest

from core import git_engine as git
from ordinances import git_engine as engine


@pytest.mark.parametrize('case', ['extra', 'other', 'child', 'rewind', 'gap', 'failure', 'increment_failure', 'nonnumeric', 'published', 'repeal', 'race'])
def test_index_matches_history(tmp_path, case):
    def run(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, env=env).decode().strip()

    import os
    env = {**os.environ, **git.historical_commit_env('2026-01-01')}
    run('init', '-q')
    serial = 'x' if case == 'nonnumeric' else '20'
    key = f'자치법규일련번호: {serial}'
    marker = '자치법규ID: 1\n자치법규일련번호: 10'
    run('commit', '--allow-empty', '-qm', marker + '\n' + key)
    seed = run('rev-parse', 'HEAD')
    if case not in ('extra', 'failure', 'nonnumeric'):
        run('switch', '--orphan', 'independent')
        run('commit', '--allow-empty', '-qm', marker + '\n' + key + '0')
    index = engine.SerialIndex()
    if case == 'failure':
        # #85: the failed history read stops the import and leaves the index without a tip.
        from core.publication import PublicationReadError
        real_run = subprocess.run

        def fail_log(args, *rest, **kwargs):
            if args[:2] == ['git', 'log']:
                return subprocess.CompletedProcess(args, 1)
            return real_run(args, *rest, **kwargs)

        with patch.object(subprocess, 'run', fail_log), pytest.raises(PublicationReadError):
            engine.committed_metadata(tmp_path, index=index)
    else:
        assert engine.committed_metadata(tmp_path, index=index) == engine.committed_metadata(tmp_path) == ({'10'}, {'1': ('2026-01-01', 10)})
    if case == 'rewind':
        run('switch', '--detach', seed)
    if case == 'gap':
        run('commit', '--allow-empty', '-qm', key)
        run('commit', '--allow-empty', '-qm', 'different')
    if case in ('child', 'increment_failure'):
        run('commit', '--allow-empty', '-qm', key)
    if case == 'published':
        (tmp_path / 'a').write_text('본문')
        assert engine.commit_ordinance(tmp_path, 'a', marker + '1\n' + key, '2026-01-01', '1', '101', index=index)
    if case == 'repeal':
        assert engine.commit_ordinance_deletion(tmp_path, None, marker + '1\n' + key, '2026-01-01', '101', index=index, preserve_message=True)
    expected = not git.commit_exists(tmp_path, key)
    if case == 'race':
        expected = False
    assert expected == (case == 'other')
    before = run('rev-parse', 'HEAD')
    original = subprocess.check_output

    def read(args, **kwargs):
        if case == 'race' and '-1' in args:
            run('commit', '--allow-empty', '-qm', key)
            assert git.commit_exists(tmp_path, key)
        if case == 'increment_failure'  and '-1' in args:
            raise subprocess.CalledProcessError(1, args)
        return original(args, **kwargs)

    with patch.object(subprocess, 'check_output', read), patch.object(git, 'commit_exists', wraps=git.commit_exists) as grep:
        result = engine.commit_ordinance_deletion(tmp_path, None, key, '2026-01-01', serial, index=index)
        assert grep.called == (not expected)
    assert result == expected
    if case == 'race':
        assert run('rev-parse', 'HEAD^') == before
    else:
        assert expected == (run('rev-parse', 'HEAD') != before)


@pytest.mark.parametrize('repeal', [False, True])
@pytest.mark.parametrize('change', [
    'replace', 'packed', 'shallow_removed', 'graft', 'graft_removed', 'custom_replace', 'probe_error',
])
def test_history_visibility(tmp_path, monkeypatch, change, repeal):
    # Use a linked checkout so the history controls live outside its Git directory.
    main = tmp_path / 'main'
    linked = tmp_path / 'linked'
    main.mkdir()
    for name, value in git.historical_commit_env('2026-01-01').items():
        monkeypatch.setenv(name, value)

    def run(*args):
        return subprocess.check_output(['git', *args], cwd=main).decode().strip()

    run('init', '-q')
    key = '자치법규일련번호: 302'
    run('commit', '--allow-empty', '-qm', key)
    hidden = run('rev-parse', 'HEAD')
    run('commit', '--allow-empty', '-qm', 'seed')
    seed = run('rev-parse', 'HEAD')
    run('worktree', 'add', '--detach', str(linked), seed)
    shallow = main / '.git/shallow'
    grafts = main / '.git/info/grafts'
    if change == 'shallow_removed':
        shallow.write_text(seed + '\n')
    elif change == 'graft_removed':
        grafts.write_text(seed + '\n')
    else:
        seed = run('commit-tree', 'HEAD^{tree}', '-m', 'independent')
        run('-C', str(linked), 'update-ref', 'HEAD', seed)
    index = engine.SerialIndex()
    assert engine.committed_metadata(linked, index=index)[0] == set()
    assert not git.commit_exists(linked, key)
    if change == 'shallow_removed':
        shallow.unlink()
    elif change == 'graft_removed':
        grafts.unlink()
    elif change == 'graft':
        grafts.write_text(f'{seed} {hidden}\n')
    elif change == 'probe_error':
        original = subprocess.run

        def fail_probe(cmd, *args, **kwargs):
            if '--git-common-dir' in cmd:
                raise OSError('probe failed')
            return original(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, 'run', fail_probe)
    else:
        if change == 'custom_replace':
            monkeypatch.setenv('GIT_REPLACE_REF_BASE', 'refs/alternate/')
        run('replace', seed, hidden)
        if change == 'packed':
            run('pack-refs', '--all', '--prune')
            assert not (main / '.git/refs/replace' / seed).exists()
    assert run('-C', str(linked), 'rev-parse', 'HEAD') == seed
    expected = not git.commit_exists(linked, key)
    assert expected == (change == 'probe_error')
    with patch.object(git, 'commit_exists', wraps=git.commit_exists) as grep:
        if repeal:
            actual = engine.commit_ordinance_deletion(linked, None, key, '2026-01-01', '302', index=index)
        else:
            (linked / 'body').write_text('본문')
            actual = engine.commit_ordinance(linked, 'body', key, '2026-01-01', '1', '302', index=index)
        grep.assert_called_once_with(linked, key)
    assert actual == expected
