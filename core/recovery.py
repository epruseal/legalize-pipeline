"""Keep older revisions pending outside the publication tree."""

import fcntl
import json
from pathlib import Path

from .atomic_io import atomic_write_text


class RecoveryStateError(RuntimeError):
    """The recovery ledger cannot preserve pending revisions."""


class RecoveryPending(RuntimeError):
    """Pending revisions require a separate history recovery."""


def ledger_path(repo: Path) -> Path:
    repo = repo.resolve()
    return repo.parent / f".{repo.name}.recovery-pending.json"


def pending(repo: Path) -> dict:
    path = ledger_path(repo)
    try:
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("revisions"), dict):
            raise ValueError("invalid recovery ledger")
        return data["revisions"]
    except (OSError, ValueError) as exc:
        raise RecoveryStateError(f"Cannot read recovery ledger: {path}") from exc


def defer_revision(repo: Path, corpus: str, serial: str, metadata: dict, *, check_only: bool = False) -> None:
    path = ledger_path(repo)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(path.suffix + ".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            revisions = pending(repo)
            existing = revisions.get(f"{corpus}:{serial}")
            if existing:
                previous = existing.get("metadata", {})
                identity_fields = ("법령ID", "자치법규ID", "행정규칙ID", "path", "법령명한글", "법령명", "법령구분", "법령구분명")
                if any(str(previous.get(key) or "") != str(metadata.get(key) or "") for key in identity_fields):
                    raise RecoveryStateError(f"Conflicting pending revision: {corpus}/{serial}")
            if check_only:
                return
            revisions[f"{corpus}:{serial}"] = {
                "corpus": corpus, "serial": str(serial), "reason": "older_revision",
                "metadata": metadata,
            }
            atomic_write_text(path, json.dumps({"schema": 1, "revisions": revisions}, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    except (OSError, ValueError) as exc:
        raise RecoveryStateError(f"Cannot preserve recovery revision: {corpus}/{serial}") from exc


def require_resolved(repo: Path, *, committed: int = 0) -> None:
    revisions = pending(repo)
    if revisions:
        error = RecoveryPending(f"History recovery pending: {len(revisions)} revisions; ledger={ledger_path(repo)}")
        error.committed = committed
        raise error
