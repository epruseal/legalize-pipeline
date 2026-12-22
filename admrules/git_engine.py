import subprocess
from pathlib import Path

from core.config import BOT_AUTHOR
from core.git_engine import commit_with_historical_date


def commit_admrule(
    repo_dir: Path,
    file_path: str,
    message: str,
    date: str,
    serial_no: str,
    *,
    skip_dedup: bool = False,
    stale_paths: list[str] | None = None,
) -> bool:
    key = None
    if not skip_dedup:
        from core.publication import document_fields, published
        target = repo_dir / file_path
        fields = document_fields(target.read_bytes()) if target.is_file() else {}
        if published(repo_dir, "admrules", str(fields.get("행정규칙ID") or ""), serial_no):
            return False
    paths = [Path(file_path), *[Path(path) for path in stale_paths or []]]
    return commit_with_historical_date(repo_dir, paths, message, date, author=BOT_AUTHOR, dedup_grep_key=key)


def commit_admrule_deletion(
    repo_dir: Path,
    file_path: str | None,
    message: str,
    date: str,
    serial_no: str,
    *,
    skip_dedup: bool = False,
    lost_paths: list[str] | None = None,
) -> bool:
    """Commit a repeal, with the deletion of its document and of ``lost_paths`` (see ``lost_documents``)."""
    paths = [Path(path) for path in (file_path, *(lost_paths or [])) if path]
    key = None
    if not skip_dedup:
        from core.publication import published
        import re
        identity = re.search(r"^행정규칙ID: (.+)$", message, re.M)
        if identity and published(repo_dir, "admrules_repeal", identity[1], serial_no):
            return False
    return commit_with_historical_date(
        repo_dir,
        paths,
        message,
        date,
        author=BOT_AUTHOR,
        dedup_grep_key=key,
        allow_empty=not paths,
    )


def committed_serials(repo: Path) -> set[str]:
    if not (repo / ".git").exists():
        raise ValueError(f"Expected a published administrative rule checkout at {repo}")
    result = subprocess.run(
        ["git", "log", "HEAD", "--format=%B"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    prefix = "행정규칙일련번호: "
    return {
        line[len(prefix):].strip()
        for line in result.stdout.splitlines()
        if line.startswith(prefix) and line[len(prefix):].strip()
    }
