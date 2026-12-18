"""Check administrative path snapshots across sibling branches and merges."""
import subprocess

import pytest

from core import publication


def history(repo, mode, explicit, swap):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args]).decode().strip()

    def write(folder, identity):
        path = repo / folder / '본문.md'
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"---\n행정규칙ID: {identity}\n행정규칙일련번호: '1'\n---\nbody\n")

    git('init', '-q', '-b', 'main')
    git('config', 'user.name', 'Test')
    git('config', 'user.email', 'test@example.invalid')
    write('other', 'B')
    (repo / 'kr').mkdir()
    (repo / 'kr/law.md').write_text("---\n법령ID: A\n법령MST: '1'\n---\nbody\n")
    git('add', '.')
    git('commit', '-qm', 'root')
    git('switch', '-q', '-c', 'side')
    write('first', 'A')
    write('second', 'A')
    git('add', '.')
    git('commit', '-qm', 'side')
    git('switch', '-q', 'main')
    git('commit', '--allow-empty', '-qm', 'main')
    if mode in {'reuse', 'partial', 'retain'}:
        write('first', 'A' if mode == 'retain' else 'B')
    if mode == 'reuse':
        write('second', 'B')
    git('add', '.')
    tree = git('write-tree')
    parents = ['side', 'main'] if swap else ['main', 'side']
    message = '행정규칙ID: A\n행정규칙일련번호: 2'
    if explicit:
        message += '\n제개정구분: 폐지'
    if mode == 'unmarked':
        message = 'merge'
    return git('commit-tree', tree, '-p', parents[0], '-p', parents[1], '-m', message)


@pytest.mark.parametrize('mode', ['delete', 'partial', 'reuse', 'retain', 'unmarked'])
@pytest.mark.parametrize('explicit', [False, True])
@pytest.mark.parametrize('swap', [False, True])
def test_parent_snapshots(tmp_path, monkeypatch, mode, explicit, swap):
    tip = history(tmp_path, mode, explicit, swap)
    original = publication._apply
    visits = []

    def check(commit, paths, counts, fields, **kwargs):
        original(commit, paths, counts, fields, **kwargs)
        tracked = kwargs.get('tracked')
        if tracked is not None:
            assert set(tracked) == {'A'}
            expected = {path for path, blob in paths.items() if publication._corpus(path) == 'admrules'
                        and publication._identity('admrules', fields[blob]) == 'A'}
            assert tracked['A'] == expected
            visits.append((commit.oid, kwargs.get('reverse', False)))

    monkeypatch.setattr(publication, '_apply', check)
    commits = publication._read_commits(str(tmp_path), tip)
    states = []
    for order in (commits, dict(reversed(commits.items()))):
        visits.clear()
        monkeypatch.setattr(publication, '_read_commits', lambda *args: order)
        state = publication._publications(str(tmp_path), tip)
        states.append(state)
        assert len(visits) == (0 if mode == 'unmarked' else 2 * len(commits))
        deleted = mode in {'delete', 'partial'}
        assert (('admrules_repeal', 'A', '2') in state.records) == deleted
        assert (('admrules', 'A', '2') in state.records) == (deleted and explicit)
    assert states[0] == states[1]
