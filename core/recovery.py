"""Keep older revisions pending outside the publication tree."""

import fcntl
import json
from contextlib import nullcontext
from pathlib import Path

from .atomic_io import atomic_write_text


class RecoveryStateError(RuntimeError):
    """The recovery ledger cannot preserve pending revisions."""


class RecoveryConflict(RecoveryStateError):
    """The ledger has the same revision with another identity."""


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
        for key, record in data["revisions"].items():
            if not isinstance(key, str) or not isinstance(record, dict) or not isinstance(record.get("metadata"), dict):
                raise ValueError("invalid pending revision")
            if any(not isinstance(record.get(field), str) for field in ("corpus", "serial", "reason")):
                raise ValueError("invalid pending fields")
            metadata = record["metadata"]
            if any(field in metadata and not isinstance(metadata[field], str)
                   for field in ("path", "법령명한글", "법령명", "법령구분", "법령구분명")):
                raise ValueError("invalid pending text")
            if any(field in metadata and type(metadata[field]) not in (str, int)
                   for field in ("법령ID", "자치법규ID", "행정규칙ID")):
                raise ValueError("invalid pending identity")
        return data["revisions"]
    except (OSError, ValueError) as exc:
        raise RecoveryStateError(f"Cannot read recovery ledger: {path}") from exc


def defer_revision(repo: Path, corpus: str, serial: str, metadata: dict, *, check_only: bool = False) -> None:
    path = ledger_path(repo)
    try:
        if not check_only:
            path.parent.mkdir(parents=True, exist_ok=True)
        with (nullcontext(None) if check_only else path.with_suffix(path.suffix + ".lock").open("a")) as lock:
            if lock is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            revisions = pending(repo)
            def revision(value):
                text = str(value)
                return str(int(text)) if text.isdecimal() else text
            for key, existing in revisions.items():
                if not key.startswith(corpus + ":") or revision(key.split(":", 1)[1]) != revision(serial):
                    continue
                previous = existing.get("metadata", {})
                identity_fields = ("법령ID", "자치법규ID", "행정규칙ID")
                if any(str(previous.get(field) if previous.get(field) is not None else "")
                       != str(metadata.get(field) if metadata.get(field) is not None else "")
                       for field in identity_fields):
                    raise RecoveryConflict(f"Conflicting pending revision: {corpus}/{serial}")
                if previous.get("path") and previous.get("path") != metadata.get("path"):
                    raise RecoveryStateError(f"Conflicting pending revision: {corpus}/{serial}")
                if not previous.get("path"):
                    previous_name = previous.get("법령명한글") or previous.get("법령명") or ""
                    candidate_name = metadata.get("법령명한글") or metadata.get("법령명") or ""
                    previous_type = previous.get("법령구분") or previous.get("법령구분명") or ""
                    candidate_type = metadata.get("법령구분") or metadata.get("법령구분명") or ""
                    if (previous_name, previous_type) != (candidate_name, candidate_type):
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
