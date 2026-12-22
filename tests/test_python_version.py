"""Check that every place that states the minimum Python version agrees.

AGENTS.md, README.md and the venv step of each self-hosted workflow state the full
minimum version (major.minor.patch).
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


def self_hosted_workflows() -> list[str]:
    return [f'.github/workflows/{path.name}'
            for path in sorted((ROOT / '.github' / 'workflows').glob('*.y*ml'))
            if any('self-hosted' in str(job.get('runs-on')) for job in
                   yaml.load(path.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)['jobs'].values())]


def minimum_versions() -> dict[str, str]:
    return {
        'AGENTS.md': _single(r'^- \*\*Python\*\*: (\d+\.\d+\.\d+)\+', 'AGENTS.md'),
        'README.md': _single(r'Python (\d+\.\d+\.\d+) 이상', 'README.md'),
        **{name: _single(r'^ *min=(\d+\.\d+\.\d+) ', name) for name in self_hosted_workflows()},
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
    assert self_hosted_workflows()
    full = minimum_versions()
    assert len(set(full.values())) == 1, full
    minor = '.'.join(full['AGENTS.md'].split('.')[:2])
    assert set(minor_versions().values()) == {minor}, (full, minor_versions())


def test_running_interpreter_meets_the_minimum():
    minimum = tuple(int(part) for part in minimum_versions()['AGENTS.md'].split('.'))
    assert sys.version_info[:3] >= minimum
