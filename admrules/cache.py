"""File-based cache for raw administrative rule XML responses."""

import os
from pathlib import Path

from core.atomic_io import atomic_write_bytes
from core.http import _redact_key

from .config import ADMRULE_CACHE_DIR, LAW_API_KEY

CACHE_DIR = Path(os.environ["LEGALIZE_ADMRULE_CACHE_DIR"]) if os.environ.get("LEGALIZE_ADMRULE_CACHE_DIR") else ADMRULE_CACHE_DIR


def _detail_path(serial_no: str) -> Path:
    return CACHE_DIR / f"{serial_no}.xml"


def validate_detail(content: bytes | str, serial_no: str | None = None) -> str:
    """Require one consistent revision serial before a caller uses detail XML."""
    from .detail_xml import parse_detail

    root, _ = parse_detail(content, context="admrule detail identity")
    return detail_serial(root, serial_no)


def detail_serial(root, serial_no: str | None = None) -> str:
    """Use one serial selection rule for validation and rendering."""
    values = {value for tag in ("행정규칙일련번호", "admrulSeq", "ID")
              for node in root.iter(tag) if (value := (node.text or "").strip())}
    if len(values) != 1 or (serial_no is not None and values != {str(serial_no)}):
        raise RuntimeError(_redact_key(
            f"admrule detail serial mismatch: requested={serial_no} returned={sorted(values)}", LAW_API_KEY))
    return next(iter(values))


def get_detail(serial_no: str) -> bytes | None:
    from .source_run import active
    run = active.get()
    if run and str(serial_no) in run.observed:
        return run.read(str(serial_no))
    path = _detail_path(str(serial_no))
    archived = CACHE_DIR / "retired" / path.name
    source = path if path.exists() else archived
    if not source.exists():
        return None
    return source.read_bytes()


def get_validated_detail(serial_no: str) -> bytes | None:
    """Validate cached detail before a caller consumes its XML."""
    raw = get_detail(serial_no)
    if raw is not None:
        validate_detail(raw, str(serial_no))
    return raw


def put_detail(serial_no: str, content: bytes) -> None:
    path = _detail_path(str(serial_no))
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, content)


def keep_accepted(serial_no: str, content: bytes) -> None:
    """Keep the detail that ``content`` replaces. A daily update can need it to hold the rule (#190).

    The first one since the last daily update is the one of the published document. That update removes the folder.
    """
    path = _detail_path(str(serial_no))
    accepted = CACHE_DIR / "accepted" / path.name
    if not accepted.exists() and path.exists() and (previous := path.read_bytes()) != content:
        accepted.parent.mkdir(exist_ok=True)
        atomic_write_bytes(accepted, previous)


def list_cached_serials() -> list[str]:
    from .source_run import active
    run = active.get()
    return sorted(set(run.observed if run else ()) | {p.stem for directory in (CACHE_DIR, CACHE_DIR / "retired") for p in directory.glob("*.xml")})


def prune_details(allowed_serials: set[str]) -> list[str]:
    """Archive withdrawn XML so a rebuild retains earlier publication history."""
    allowed = {str(serial) for serial in allowed_serials if serial}
    removed: list[str] = []
    for serial in list_cached_serials():
        path = _detail_path(serial)
        if serial in allowed or not path.exists():
            continue
        archive = CACHE_DIR / "retired"
        archive.mkdir(exist_ok=True)
        path.replace(archive / path.name)
        removed.append(serial)
    return removed
