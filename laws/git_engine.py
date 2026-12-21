import re
import subprocess
from pathlib import Path

from core.git_engine import _run_git as _core_run_git
from core.git_engine import commit_with_historical_date
from .config import BOT_AUTHOR, LAW_REPO


def _run_git(*args: str, env: dict | None = None) -> str:
    return _core_run_git(*args, cwd=LAW_REPO, env=env)


# YAML scalars reach us quoted or bare depending on which writer produced the
# file, so strip a matching pair of quotes rather than trusting either form.
_FRONTMATTER_VALUE = r"^{key}:\s*(?:'([^']*)'|\"([^\"]*)\"|(\S+))\s*$"


def _frontmatter_value(blob: str, key: str) -> str | None:
    match = re.search(_FRONTMATTER_VALUE.format(key=re.escape(key)), blob, re.M)
    if not match:
        return None
    return next((g for g in match.groups() if g is not None), "")


def head_law_snapshot(file_path: str) -> tuple[tuple[str, str, str], str] | None:
    """Return HEAD's version tuple and exact Markdown for ``file_path``.

    공포일자 comes back without separators (YYYYMMDD) so it orders directly
    against the raw API value. 공포번호 is the tie-breaker for same-day
    amendments, matching the canonical ingestion order.

    Every field is read through _FRONTMATTER_VALUE: build_csv_markdown emits
    quoted scalars (``공포일자: '2024-01-15'``) while the API path emits bare
    ones, and a stray quote sorts below every digit — which would silently
    park the HEAD baseline at the bottom and defeat the regression guard.
    """
    if not (LAW_REPO / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "show", f"HEAD:{file_path}"],
            cwd=LAW_REPO,
            capture_output=True,
        )
    except OSError as exc:
        from core.publication import PublicationReadError
        raise PublicationReadError("Cannot read law HEAD") from exc
    if result.returncode != 0:
        from core.publication import PublicationReadError, source_tip
        if result.returncode != 128:
            # A missing path and an unborn HEAD both return 128. A signal or any other code is a failed read.
            from core.process_status import exit_status
            raise PublicationReadError(f"Cannot read law HEAD: git show{exit_status(result.returncode)}")
        if not source_tip(LAW_REPO):
            return None
        try:
            tree = subprocess.run(["git", "ls-tree", "-z", "HEAD", "--", file_path],
                                  cwd=LAW_REPO, capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise PublicationReadError("Cannot inspect law HEAD tree") from exc
        if not tree.stdout:
            return None
        raise PublicationReadError("Cannot read law HEAD blob")
    try:
        blob = result.stdout.decode("utf-8")
    except UnicodeError as exc:
        from core.publication import PublicationReadError
        raise PublicationReadError("Cannot decode law HEAD blob") from exc
    prom = _frontmatter_value(blob, "공포일자")
    mst = _frontmatter_value(blob, "법령MST")
    if prom is None or mst is None:
        return None
    return (
        (
            prom.replace("-", ""),
            _frontmatter_value(blob, "공포번호") or "",
            mst,
        ),
        blob,
    )


def head_law_version(file_path: str) -> tuple[str, str, str] | None:
    """(공포일자, 공포번호, 법령MST) of ``file_path`` at HEAD, or None."""
    snapshot = head_law_snapshot(file_path)
    return snapshot[0] if snapshot else None


def commit_law(
    file_path: str,
    message: str,
    date: str,
    mst: str,
    *,
    author: str | None = None,
    skip_dedup: bool = False,
    extra_paths: list[str] | None = None,
) -> bool:
    key = None
    if not skip_dedup:
        from core.publication import document_fields, published
        target = LAW_REPO / file_path
        fields = document_fields(target.read_bytes()) if target.is_file() else {}
        if published(LAW_REPO, "laws", str(fields.get("법령ID") or ""), mst):
            return False
    paths = [Path(file_path), *[Path(path) for path in (extra_paths or [])]]
    return commit_with_historical_date(
        LAW_REPO,
        paths,
        message,
        date,
        author=author or BOT_AUTHOR,
        dedup_grep_key=key,
    )


def commit_law_changes(
    file_paths: list[str],
    message: str,
    date: str,
    *,
    author: str | None = None,
) -> bool:
    """Commit a grouped law-tree maintenance change without an MST marker."""

    return commit_with_historical_date(
        LAW_REPO,
        [Path(path) for path in file_paths],
        message,
        date,
        author=author or BOT_AUTHOR,
    )
