"""File-based cache for raw ordinance API responses.

Historical ordinance detail responses are keyed by ``자치법규일련번호``.
Older cache files may still be keyed by ``자치법규ID``; callers decide which
cache key to use.
"""

import json
import os
import shutil
import threading
from pathlib import Path
from xml.etree import ElementTree

from core.xml import parse_xml

from core.atomic_io import atomic_write_bytes, atomic_write_text

from .config import ORDINANCE_CACHE_DIR

CACHE_DIR = Path(os.environ["LEGALIZE_ORDINANCE_CACHE_DIR"]) if os.environ.get("LEGALIZE_ORDINANCE_CACHE_DIR") else ORDINANCE_CACHE_DIR
HISTORY_DIR = CACHE_DIR / "history"
HISTORY_LIST_PATH = CACHE_DIR / "ordinance_history_entries.json"
_NO_RESULT_SERIALS_FILENAME = "_no_result_serials.txt"
_LINK = "자치법규상세링크"
_no_result_lock = threading.Lock()


def detail_path(cache_key: str, *, historical: bool = False) -> Path:
    if cache_key.startswith("history/"):
        return HISTORY_DIR / f"{cache_key.removeprefix('history/')}.xml"
    parent = HISTORY_DIR if historical else CACHE_DIR
    return parent / f"{cache_key}.xml"


def _serial_from_raw(raw: bytes) -> str:
    try:
        root, _repaired = parse_xml(raw, context="ordinance cache", strip_nul=True)
        return (root.findtext(".//자치법규일련번호") or "").strip()
    except (ElementTree.ParseError, LookupError, ValueError):  # An unknown encoding is a LookupError.
        return ""


def get_detail(cache_key: str, *, historical: bool = False) -> bytes | None:
    key = str(cache_key)
    path = detail_path(key, historical=historical)
    if path.exists():
        return path.read_bytes()
    if historical:
        legacy_path = detail_path(key)
        if legacy_path.exists():
            raw = legacy_path.read_bytes()
            if _serial_from_raw(raw) == key:
                return raw
    return None


def put_detail(cache_key: str, content: bytes, *, historical: bool = False) -> None:
    path = detail_path(str(cache_key), historical=historical)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, content)


def list_cached_ids() -> list[str]:
    if not CACHE_DIR.exists():
        return []
    ids = [p.stem for p in CACHE_DIR.glob("*.xml")]
    ids.extend(f"history/{p.stem}" for p in HISTORY_DIR.glob("*.xml"))
    return sorted(ids)


def seed_history_from_current() -> dict[str, int]:
    """Preserve legacy ID-key files while seeding serial-key history files."""
    stats = {"seeded": 0, "cached": 0, "skipped": 0, "errors": 0}
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    for source in CACHE_DIR.glob("*.xml"):
        try:
            raw = source.read_bytes()
            serial = _serial_from_raw(raw)
            if not serial:
                stats["skipped"] += 1
                continue
            target = detail_path(serial, historical=True)
            if target.exists():
                stats["cached"] += 1
                continue
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)
            stats["seeded"] += 1
        except OSError:
            stats["errors"] += 1
    return stats


def get_history_entries() -> list[dict]:
    if not HISTORY_LIST_PATH.exists():
        return []
    try:
        data = json.loads(HISTORY_LIST_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data if isinstance(data, list) else []


def _drop_key(link: str) -> str:
    """Remove the ``OC`` parameters from a link of the source, as the source writes them (#178).

    ``cache/pack.py`` also finds a key in escaped forms and refuses the file.
    """
    address, hash_mark, fragment = link.partition("#")
    path, _, query = address.partition("?")
    parameters = query.split("&")
    kept = [parameter for parameter in parameters if parameter[:3].upper() != "OC="]
    if len(kept) == len(parameters):
        return link
    return path + ("?" + "&".join(kept) if kept else "") + hash_mark + fragment


def put_history_entries(entries: list[dict]) -> None:
    """Store the list without the API key that the source puts in the detail links (#178)."""
    entries = [{**entry, _LINK: _drop_key(entry[_LINK])} if entry.get(_LINK) else entry for entry in entries]
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        HISTORY_LIST_PATH,
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")),
    )


def load_unresolved() -> dict[str, dict]:
    path = CACHE_DIR / "unresolved_history.json"
    return json.loads(path.read_bytes()) if path.exists() else {}


def save_unresolved(records: dict[str, dict]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(CACHE_DIR / "unresolved_history.json", json.dumps(records, indent=2) + "\n")


def _no_result_serials_path() -> Path:
    return CACHE_DIR / _NO_RESULT_SERIALS_FILENAME


def load_no_result_serials() -> set[str]:
    """Load serials with explicit no-result XML. Before #256, a 404 also added a serial."""
    path = _no_result_serials_path()
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def add_no_result_serial(serial: str) -> None:
    """Append a missing history serial to the negative cache."""
    path = _no_result_serials_path()
    with _no_result_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as file:
            file.write(f"{serial}\n")


def load_held_revisions() -> list[dict]:
    """Load the list rows of the revisions that an update held because of a 404 (#256)."""
    path = CACHE_DIR / "_held_revisions.json"
    return json.loads(path.read_bytes()) if path.exists() else []


def save_held_revisions(rows: list[dict]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(CACHE_DIR / "_held_revisions.json", json.dumps(rows, ensure_ascii=False, indent=2) + "\n")
