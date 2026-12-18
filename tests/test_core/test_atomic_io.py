"""Tests for core/atomic_io.py."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from core.atomic_io import atomic_write_bytes, atomic_write_text


def test_close_failure_does_not_close_reused_fd(tmp_path, monkeypatch):
    target = tmp_path / 'output'
    close = os.close
    reused = []

    def fail_once(fd):
        close(fd)
        if not reused:
            reused.append(os.open(os.devnull, os.O_RDONLY))
            assert reused[0] == fd
            raise OSError('delayed close error')

    monkeypatch.setattr(os, 'close', fail_once)
    with pytest.raises(OSError, match='delayed close error'):
        atomic_write_bytes(target, b'new')
    os.fstat(reused[0])
    close(reused[0])
    assert not target.exists() and not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize("mode", ["short", "zero", "exception"])
def test_partial_write_preserves_atomic_contract(tmp_path, monkeypatch, mode):
    target = tmp_path / "output"
    target.write_bytes(b"previous")
    original = os.write
    def write(fd, data):
        if mode == "zero":
            return 0
        if mode == "exception":
            raise OSError("fixture")
        return original(fd, data[:2])
    monkeypatch.setattr(os, "write", write)
    if mode == "short":
        atomic_write_bytes(target, b"complete content")
        assert target.read_bytes() == b"complete content"
    else:
        with pytest.raises(OSError):
            atomic_write_bytes(target, b"complete content")
        assert target.read_bytes() == b"previous"
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_bytes_creates_file(tmp_path: Path):
    target = tmp_path / "output.xml"
    atomic_write_bytes(target, b"hello bytes")
    assert target.exists()
    assert target.read_bytes() == b"hello bytes"


def test_atomic_write_bytes_overwrites(tmp_path: Path):
    target = tmp_path / "output.xml"
    target.write_bytes(b"old content")
    atomic_write_bytes(target, b"new content")
    assert target.read_bytes() == b"new content"


def test_atomic_write_text_utf8(tmp_path: Path):
    target = tmp_path / "output.txt"
    text = "안녕하세요 한글 테스트"
    atomic_write_text(target, text)
    assert target.read_text(encoding="utf-8") == text


def test_atomic_write_bytes_error_cleanup(tmp_path: Path):
    """On write failure the temp file should be cleaned up."""
    target = tmp_path / "output.xml"

    with patch("os.write", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            atomic_write_bytes(target, b"data")

    # Target file must NOT exist and no .tmp files should linger
    assert not target.exists()
    tmp_files = list(tmp_path.glob("*.tmp"))
    assert tmp_files == [], f"Temp files not cleaned up: {tmp_files}"
