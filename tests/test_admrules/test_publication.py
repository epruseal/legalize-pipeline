"""Check explicit-ref publication and its separate checkout completion."""
import subprocess

import pytest

from admrules.publication import CheckoutIncomplete, identity, publish


def test_explicit_ref_cas_and_checkout_recovery(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args])
    git('init', '-b', 'main')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.invalid')
    (repo / 'body').write_text('old')
    git('add', '.')
    git('commit', '-qm', 'old')
    initial = identity(repo)
    (repo / 'body').write_text('new')
    git('commit', '-am', 'new')
    candidate = identity(repo)[1]
    git('reset', '--hard', initial[1])
    original = subprocess.run
    def fail_checkout(args, **kwargs):
        if 'read-tree' in args:
            raise subprocess.CalledProcessError(1, args)
        return original(args, **kwargs)
    monkeypatch.setattr(subprocess, 'run', fail_checkout)
    with pytest.raises(CheckoutIncomplete, match='ref advanced'):
        publish(repo, initial, candidate)
    assert identity(repo) == ('refs/heads/main', candidate)
    assert (repo / 'body').read_text() == 'old'
    monkeypatch.setattr(subprocess, 'run', original)
    git('read-tree', '-m', '-u', initial[1], candidate)
    publish(repo, identity(repo), candidate)
    assert not git('status', '--porcelain')
    assert (repo / 'body').read_text() == 'new'
    with pytest.raises(RuntimeError, match='changed'):
        publish(repo, initial, candidate)


def test_same_sha_other_branch_is_rejected(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args])
    git('init', '-b', 'main')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.invalid')
    git('commit', '--allow-empty', '-qm', 'base')
    initial = identity(repo)
    git('checkout', '-b', 'alternate')
    with pytest.raises(RuntimeError, match='changed'):
        publish(repo, initial, initial[1])
    assert identity(repo) == ('refs/heads/alternate', initial[1])
