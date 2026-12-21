"""Check that every place that states the minimum Python version agrees.

AGENTS.md and README.md state the full minimum version (major.minor.patch).
The CI workflow and pyright accept only major.minor, so they state that part.
"""

import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding='utf-8')


def _single(pattern: str, relative: str) -> str:
    found = re.findall(pattern, _read(relative), flags=re.MULTILINE)
    assert len(found) == 1, f'{relative}: expected one version statement, found {found}'
    return found[0]


def minimum_versions() -> dict[str, str]:
    return {
        'AGENTS.md': _single(r'^- \*\*Python\*\*: (\d+\.\d+\.\d+)\+', 'AGENTS.md'),
        'README.md': _single(r'Python (\d+\.\d+\.\d+) 이상', 'README.md'),
    }


def minor_versions() -> dict[str, str]:
    workflow = yaml.load(_read('.github/workflows/ci.yml'), Loader=yaml.BaseLoader)
    ci = [step['with']['python-version'] for step in workflow['jobs']['test']['steps']
          if 'python-version' in step.get('with', {})]
    assert len(ci) == 1, f'ci.yml: expected one python-version, found {ci}'
    return {
        'pyrightconfig.json': json.loads(_read('pyrightconfig.json'))['pythonVersion'],
        '.github/workflows/ci.yml': ci[0],
    }


def test_minimum_python_version_is_the_same_everywhere():
    full = minimum_versions()
    assert len(set(full.values())) == 1, full
    minor = '.'.join(full['AGENTS.md'].split('.')[:2])
    assert set(minor_versions().values()) == {minor}, (full, minor_versions())


def test_running_interpreter_meets_the_minimum():
    minimum = tuple(int(part) for part in minimum_versions()['AGENTS.md'].split('.'))
    assert sys.version_info[:3] >= minimum
