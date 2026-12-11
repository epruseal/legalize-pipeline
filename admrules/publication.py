"""Publish a verified descendant under the caller's single-writer lock."""
from pathlib import Path
import subprocess


class CheckoutIncomplete(RuntimeError):
    """The ref advanced, but the checkout needs explicit recovery."""


def identity(repo: Path) -> tuple[str, str]:
    command = ["git", "-C", str(repo)]
    ref = subprocess.run([*command, "symbolic-ref", "-q", "HEAD"], capture_output=True)
    head = subprocess.check_output([*command, "rev-parse", "--verify", "HEAD"]).decode().strip()
    if ref.returncode not in (0, 1):
        raise RuntimeError("Cannot read publication branch")
    return (ref.stdout.decode().strip() if ref.returncode == 0 else "HEAD", head)


def publish(repo: Path, expected: tuple[str, str], candidate: str) -> None:
    """CAS the explicit ref, then safely update the single-writer checkout."""
    git = ["git", "-C", str(repo)]
    ref, previous = expected
    if identity(repo) != expected or subprocess.check_output([*git, "status", "--porcelain", "--untracked-files=all"]):
        raise RuntimeError("Administrative rule branch or worktree changed during update")
    subprocess.run([*git, "merge-base", "--is-ancestor", previous, candidate], check=True, capture_output=True)
    if candidate == previous:
        return
    subprocess.run([*git, "update-ref", "--no-deref", ref, candidate, previous], check=True, capture_output=True)
    try:
        if identity(repo) != (ref, candidate):
            raise RuntimeError("Publication branch changed after ref update")
        subprocess.run([*git, "read-tree", "-m", "-u", previous, candidate], check=True, capture_output=True)
        if subprocess.check_output([*git, "status", "--porcelain", "--untracked-files=all"]):
            raise RuntimeError("Publication checkout is not clean")
    except Exception as exc:
        raise CheckoutIncomplete(f"Publication ref advanced to {candidate}; checkout is incomplete; preserve the ref and inspect the worktree") from exc
