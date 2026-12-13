"""Failure tracking for resumable imports.

Two-section ledger:
  failed_msts      – keyed by 법령MST (parse/convert errors)
  search_misses    – keyed by law name (search API returned no results)
"""

import fcntl
import json
import logging
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from core.atomic_io import atomic_write_text
from core.publication import PublicationReadError
from requests.exceptions import RequestException

from .config import CACHE_ROOT

logger = logging.getLogger(__name__)

FAILED_FILE = CACHE_ROOT / ".failed_msts.json"
LOCK_FILE = CACHE_ROOT / ".failed_msts.lock"

_LOCK = threading.Lock()

_FAILED_KEYS: set[str] | None = None
_FAILED_STAMP: tuple[int, int] | None = None

EXCEPTION_REASON_MAP: dict[type[BaseException], str] = {
    ValueError: "empty_body",
    # requests exceptions also inherit OSError; keep this before OSError.
    RequestException: "api_error",
    RuntimeError: "api_error",
    OSError: "io_error",
    KeyError: "metadata_missing",
}


def _load(*, strict: bool = False) -> dict:
    if not strict and not FAILED_FILE.exists():
        return {"schema_version": 1, "failed_msts": {}, "search_misses": {}}
    try:
        data = json.loads(FAILED_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": 1, "failed_msts": {}, "search_misses": {}}
    except (ValueError, UnicodeError, OSError) as e:
        if strict:
            raise PublicationReadError("Cannot read failure ledger") from e
        logger.warning(f"Failed to load failures file: {e}")
        return {"schema_version": 1, "failed_msts": {}, "search_misses": {}}
    if strict and (not isinstance(data, dict)
                   or any(not isinstance(data.get(key, {}), dict) for key in ("failed_msts", "search_misses"))
                   or any(not isinstance(value, dict) for key in ("failed_msts", "search_misses")
                          for value in data.get(key, {}).values())):
        raise PublicationReadError("Invalid failure ledger structure")
    if strict:
        for section in ("failed_msts", "search_misses"):
            for record in data.get(section, {}).values():
                if any(key in record and not isinstance(record[key], str)
                       for key in ("reason", "detail", "step", "law_name", "law_id")):
                    raise PublicationReadError("Invalid failure record structure")
    data.setdefault("schema_version", 1)
    data.setdefault("failed_msts", {})
    data.setdefault("search_misses", {})
    return data


def _write(data: dict) -> None:
    FAILED_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        FAILED_FILE,
        json.dumps(data, ensure_ascii=False, indent=2),
    )


def _stamp() -> tuple[int, int] | None:
    """(mtime_ns, size) of the ledger, or None when it does not exist yet."""
    try:
        st = FAILED_FILE.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


@contextmanager
def _ledger_lock():
    """Serialise the ledger's read-modify-write across processes.

    Workers run in parallel, so a threading.Lock alone lets two processes
    interleave load/write and drop each other's entries.
    """
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK, open(LOCK_FILE, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def classify(exc: BaseException) -> str:
    """Map an exception to a reason string using isinstance checks."""
    for exc_type, reason in EXCEPTION_REASON_MAP.items():
        if isinstance(exc, exc_type):
            return reason
    return "unknown"


def mark_failed(
    mst: str,
    reason: str,
    detail: str = "",
    step: str = "",
    law_name: str = "",
) -> None:
    """Record a failed MST in the failed_msts section."""
    global _FAILED_KEYS, _FAILED_STAMP
    with _ledger_lock():
        data = _load(strict=True)
        data["failed_msts"][str(mst)] = {
            "reason": reason,
            "detail": detail[:500],
            "step": step,
            "law_name": law_name,
            "failed_at": time.time(),
        }
        _write(data)
        _FAILED_KEYS = set(data["failed_msts"])
        _FAILED_STAMP = _stamp()


def clear_failed(mst: str, *, strict: bool = False, evidence: dict | None = None) -> bool:
    """Drop a recorded failure once the MST imports successfully.

    Without this the ledger keeps a stale entry forever and the CI delta gate
    keeps reporting an already-fixed MST as a new failure.

    Read the current ledger inside the lock before each removal.
    Preserve aliases when the candidate cannot prove their identity.
    """
    global _FAILED_KEYS, _FAILED_STAMP
    with _ledger_lock():
        stamp = _stamp()
        _FAILED_KEYS = set(_load(strict=True)["failed_msts"])
        _FAILED_STAMP = stamp
        if str(mst) not in _FAILED_KEYS:
            return False

        data = _load(strict=True)
        record = data["failed_msts"].get(str(mst), {})
        if evidence is not None:
            recorded_id = str(record.get("law_id") or "")
            expected_id = str(evidence.get("law_id") or "")
            recorded_name = record.get("law_name") or ""
            if (recorded_id and recorded_id != expected_id) or (recorded_name and recorded_name != evidence.get("law_name")):
                return False
            if evidence.get("alias") and (not recorded_id or recorded_id != expected_id):
                return False
        removed = data["failed_msts"].pop(str(mst), None) is not None
        if removed:
            _write(data)
        _FAILED_KEYS = set(data["failed_msts"])
        _FAILED_STAMP = _stamp()
        return removed


def mark_search_miss(
    name: str,
    reason: str = "search_miss",
    detail: str = "",
    step: str = "search_api",
) -> None:
    """Record a search miss in the search_misses section."""
    with _ledger_lock():
        data = _load(strict=True)
        data["search_misses"][name] = {
            "reason": reason,
            "detail": detail[:500],
            "step": step,
            "last_attempt_at": time.time(),
        }
        _write(data)


def mark_failed_and_quarantine(
    mst: str,
    reason: str,
    detail: str,
    path: Path,
    step: str = "",
    law_name: str = "",
) -> None:
    """Record failure and quarantine only an unpublished stale file."""
    from core.publication import document_fields, source_tip

    path = Path(path).absolute()
    repo = next((parent for parent in path.parents if (parent / ".git").exists()), None)
    if repo is not None and source_tip(repo):
        relative = path.relative_to(repo).as_posix()
        def git(*args):
            result = subprocess.run(["git", "--literal-pathspecs", "-C", str(repo), *args], capture_output=True)
            if result.returncode:
                raise PublicationReadError("Cannot inspect failed law publication")
            return result.stdout
        tracked = git("ls-tree", "-z", "HEAD", "--", relative)
        if tracked:
            raw = git("show", "HEAD:" + relative)
            fields = document_fields(raw)
            try:
                unchanged = path.read_bytes() == raw
            except OSError as exc:
                raise PublicationReadError("Cannot read failed law path") from exc
            if (not unchanged or not fields.get("법령ID") or not fields.get("법령MST")
                    or git("diff", "--cached", "--name-only", "HEAD", "--", relative)):
                raise PublicationReadError("Failed law path differs from its publication")
            mark_failed(mst, reason, detail, step=step, law_name=law_name)
            return
    mark_failed(mst, reason, detail, step=step, law_name=law_name)
    if path.exists():
        stale = path.with_name("." + path.name + ".stale")
        path.rename(stale)
        logger.warning(
            "quarantined stale file",
            extra={"mst": mst, "from": str(path), "to": str(stale)},
        )


def get_failed_msts(*, strict: bool = False) -> dict[str, dict]:
    """Return a copy of the failed_msts section."""
    return _load(strict=strict)["failed_msts"]


def get_search_misses() -> dict[str, dict]:
    """Return a copy of the search_misses section."""
    return _load()["search_misses"]


def log_failure(step: str, mst: str, law_name: str, exc: BaseException) -> None:
    """Emit a structured error log record for an import failure.

    Two-channel design: diagnostic fields are attached as ``extra={...}`` (for
    structured handlers and the test suite, which asserts on
    ``record.step``/``record.exc_type``/etc.) AND inlined into the rendered
    message (so the default root-logger format
    ``%(asctime)s %(levelname)s %(message)s`` still surfaces them on the
    console — otherwise every failure collapses to a bare "import_failure"
    line with no way to triage).
    """
    exc_type = type(exc).__name__
    exc_msg = str(exc)[:500]
    logger.error(
        "import_failure step=%s mst=%s law_name=%r exc_type=%s exc_msg=%s",
        step,
        mst,
        law_name,
        exc_type,
        exc_msg,
        extra={
            "step": step,
            "mst": mst,
            "exc_type": exc_type,
            "exc_msg": exc_msg,
        },
    )
