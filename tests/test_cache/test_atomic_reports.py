import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from cache.baseline import write_json
from cache.pack import write_atomic


@pytest.mark.parametrize(
    "write, inputs, expected",
    [
        (write_json, ({"법": 1}, {"법": 22}), (b'{\n  "\\ubc95": 1\n}\n', b'{\n  "\\ubc95": 22\n}\n')),
        (write_atomic, ("법", "보고서\n"), ("법".encode(), "보고서\n".encode())),
    ],
)
def test_concurrent_reports(tmp_path, monkeypatch, write, inputs, expected):
    target = tmp_path / "report"
    replace = os.replace
    ready = Barrier(2, timeout=10)

    def synchronized_replace(src, dst):
        ready.wait()
        replace(src, dst)

    monkeypatch.setattr(os, "replace", synchronized_replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, target, value) for value in inputs]
        for future in futures:
            future.result()

    assert target.read_bytes() in expected
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("write, value", [(write_json, {"detail": 1}), (write_atomic, "보고서")])
def test_failed_replace_preserves_report(tmp_path, monkeypatch, write, value):
    target = tmp_path / "report"
    target.write_bytes(b"previous")

    def fail_replace(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        write(target, value)

    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("script", ["baseline.py", "pack.py"])
def test_direct_script_imports(script, tmp_path):
    path = Path(__file__).resolve().parents[2] / "cache" / script
    subprocess.run([sys.executable, "-I", "-B", str(path), "--help"], cwd=tmp_path, check=True)
