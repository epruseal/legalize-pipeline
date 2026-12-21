"""Make one Git command fail while the real Git runs every other command."""

import os
import shutil
import subprocess
from pathlib import Path

# Shell actions for a failed Git command, with the exit status the message shows.
FAILURES = [
    ("kill -KILL $$", r"\(signal SIGKILL\)"),
    ("kill -TERM $$", r"\(signal SIGTERM\)"),
    ("exit 128", r"\(exit code 128\)"),
]


def wrap_git(tmp_path: Path, monkeypatch, pattern: str, action: str) -> None:
    """Put a ``git`` first on PATH that runs ``action`` when `` $* `` matches the shell ``pattern``."""
    real = shutil.which("git")
    bin_dir = tmp_path / "fault-bin"
    bin_dir.mkdir()
    fake = bin_dir / "git"
    fake.write_text(f'#!/bin/sh\ncase " $* " in {pattern}) {action};; esac\nexec "{real}" "$@"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def new_repo(path: Path, *, commit: str | None = None) -> Path:
    """Create a repository, with one empty commit when ``commit`` gives its message."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    if commit is not None:
        git(path, "commit", "-q", "--allow-empty", "-m", commit)
    return path


def damage_head_ref(repo: Path) -> None:
    """Write bytes that are not an object name into the reference that HEAD names."""
    (repo / ".git" / "refs" / "heads" / "main").write_text("garbage\n")
