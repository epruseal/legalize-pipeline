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


def make_maintenance_due(repo: Path) -> None:
    """Make the next commit start the automatic maintenance, which is slow and runs in the background."""
    for name in ("maintenance.autoDetach", "gc.autoDetach"):
        git(repo, "config", name, "true")
    # Git 2.56 has another default strategy that does not read gc.autoPackLimit. The user can change the other two.
    for name, value in {"maintenance.strategy": "gc", "gc.autoPackLimit": "1", "gc.auto": "6700",
                        "core.hooksPath": str(repo / ".git" / "hooks")}.items():
        git(repo, "config", name, value)
    for name in ("first", "second"):
        git(repo, "-c", "gc.auto=0", "commit", "-q", "--allow-empty", "-m", name)
        git(repo, "repack", "-q", "-d")
    hook = repo / ".git" / "hooks" / "pre-auto-gc"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text('#!/bin/sh\nfor name in maintenance.autoDetach gc.autoDetach test.inherited; do\n'
                    'git config --default unset "$name"\ndone > .git/maintenance-values\nsleep 1\n')
    hook.chmod(0o755)
    assert "packs: 2" in git(repo, "count-objects", "-v").splitlines()


def assert_maintenance_ended(repo: Path, *, inherited: str = "unset") -> None:
    """Check that the maintenance packed the repository before the commit returned."""
    counts = git(repo, "count-objects", "-v").splitlines()
    assert "packs: 1" in counts and "count: 0" in counts, counts
    assert (repo / ".git" / "maintenance-values").read_text().split() == ["false", "false", inherited]
