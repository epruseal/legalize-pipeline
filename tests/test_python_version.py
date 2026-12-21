"""Check that every place that states the minimum Python version agrees."""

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


def stated_versions() -> dict[str, str]:
    workflow = yaml.load(_read('.github/workflows/ci.yml'), Loader=yaml.BaseLoader)
    ci = [step['with']['python-version'] for step in workflow['jobs']['test']['steps']
          if 'python-version' in step.get('with', {})]
    assert len(ci) == 1, f'ci.yml: expected one python-version, found {ci}'
    return {
        'AGENTS.md': _single(r'^- \*\*Python\*\*: (\d+\.\d+)\+', 'AGENTS.md'),
        'README.md': _single(r'Python (\d+\.\d+) 이상', 'README.md'),
        'pyrightconfig.json': json.loads(_read('pyrightconfig.json'))['pythonVersion'],
        '.github/workflows/ci.yml': ci[0],
    }


def test_minimum_python_version_is_the_same_everywhere():
    versions = stated_versions()
    assert len(set(versions.values())) == 1, versions


def test_running_interpreter_meets_the_minimum():
    minimum = tuple(int(part) for part in stated_versions()['AGENTS.md'].split('.'))
    assert sys.version_info[:2] >= minimum
