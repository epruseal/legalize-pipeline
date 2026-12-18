"""Check the read-only diagnosis against a real enforcement index."""
import hashlib
from pathlib import Path
import subprocess
import sys

import pytest

from core.diagnose_admrule import classify
from tests.test_core import test_enforcement_update as gate

ROOT = Path(__file__).resolve().parents[2]
KEY = '2100000286966.xml'
Y = '<현행여부>Y</현행여부>'.encode()
N = Y.replace(b'Y', b'N')


def snapshot(root):
    return {p: (p.stat().st_ctime_ns, hashlib.sha256(p.read_bytes()).digest())
            for p in root.rglob('*') if p.is_file()}


def test_read_only_command(tmp_path):
    raw = (ROOT / 'tests/fixtures/admrule_duplicate_current_2088530' / KEY).read_bytes()
    assert raw.count(Y) == 1
    repo, cache = gate.adopted(tmp_path, 'admrules', {KEY[:-4]: raw})
    received = raw.replace(Y, N)
    changed = received.replace('제1조(목적)'.encode(), '제1조(변경)'.encode(), 1)
    assert changed != received
    (cache / 'retired').mkdir()
    for name, data, expected in [(KEY, raw, 'unconfirmed'), ('retired/' + KEY, received, 'unconfirmed'),
                                 ('1.xml', received, 'unconfirmed'), (KEY, changed, 'unconfirmed'),
                                 (KEY, received + b' ', 'unconfirmed'), (KEY, received, 'status_only_Y_to_N')]:
        (cache / name).write_bytes(data)
        before = snapshot(tmp_path)
        result = subprocess.run([sys.executable, '-B', '-m', 'core.diagnose_admrule', '--repo', str(repo),
                                 '--cache', str(cache), '--source', name], cwd=ROOT, capture_output=True)
        assert (result.returncode, result.stdout, result.stderr) == (0, (expected + '\n').encode(), b'')
        assert before == snapshot(tmp_path)
    gate.refused(tmp_path, 'admrules', repo, cache, 'A published source changed')
    assert (cache / KEY).read_bytes() == received


@pytest.mark.parametrize('template', [
    '<행정규칙기본정보>{}</행정규칙기본정보><행정규칙기본정보/>',
    '<행정규칙기본정보>{}<현행여부>Y</현행여부></행정규칙기본정보>',
    '<행정규칙기본정보>{}</행정규칙기본정보><x><현행여부>Y</현행여부></x>',
    '<행정규칙기본정보><x>{}</x></행정규칙기본정보>', '{}', '<행정규칙기본정보/>',
], ids=['duplicate-info', 'duplicate-status', 'other-location', 'nested', 'root', 'missing'])
def test_ambiguous_or_missing_path(template):
    source = '<AdmRulService>' + template + '</AdmRulService>'
    digest = hashlib.sha256(source.format(Y.decode()).encode()).hexdigest()
    assert classify(source.format(N.decode()).encode(), digest) == 'unconfirmed'


@pytest.mark.parametrize('case', ['tag-only', 'copy_id-first', 'copy_id-last', 'source_path-first', 'source_path-last'])
def test_exact_branch_and_unique_fields(tmp_path, case):
    from core.diagnose_admrule import diagnose

    raw = (ROOT / 'tests/fixtures/admrule_duplicate_current_2088530' / KEY).read_bytes()
    repo, _, cache = gate.full_build(tmp_path / 'base', 'admrules', {KEY[:-4]: raw})
    (cache / KEY).write_bytes(raw.replace(Y, N))
    assert diagnose(repo, cache, KEY) == 'status_only_Y_to_N'
    branch = 'refs/heads/main'
    head = gate.git(repo, 'show-ref', '--hash', '--verify', branch).strip()
    if case == 'tag-only':
        gate.git(repo, 'branch', '-m', 'main', 'other')
        gate.git(repo, 'update-ref', 'refs/tags/' + branch, head)
    else:
        field, order = case.split('-')
        path, = gate.git(repo, 'ls-tree', '-r', '--name-only', head, '--', '.legalize/date-index/admrules/').splitlines()
        data = gate.git(repo, 'show', head + ':' + path)
        value = hashlib.sha256(raw).hexdigest() if field == 'copy_id' else KEY
        other = '0' * 64 if field == 'copy_id' else 'retired/' + KEY
        correct = f'"{field}": "{value}"'
        wrong = f'"{field}": "{other}"'
        # The occurrence field follows the nested date evidence.
        prefix, match, suffix = data.rpartition(correct)
        assert match and (field != 'source_path' or '"occurrences"' in prefix)
        pair = [correct, wrong] if order == 'first' else [wrong, correct]
        changed = (prefix + ', '.join(pair) + suffix).encode()
        stream = (f'commit {branch}\ncommitter Test <test@example.invalid> 1800000000 +0000\ndata 4\ntest\n'
                  f'from {head}\nM 100644 inline {path}\ndata {len(changed)}\n').encode() + changed + b'\n\ndone\n'
        subprocess.run(['git', 'fast-import', '--quiet'], cwd=repo, input=stream, check=True, capture_output=True)
        assert gate.git(repo, 'show', branch + ':' + path).encode() == changed
    before = snapshot(tmp_path)
    assert diagnose(repo, cache, KEY) == 'unconfirmed'
    assert before == snapshot(tmp_path)
