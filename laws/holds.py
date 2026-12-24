"""Stop a newer version of a law when an older version is unavailable (#215)."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from core.atomic_io import atomic_write_text
from . import cache, current_list
from .api_client import normalize_history_law_name
from .converter import revision_order

HELD_FILE = ".held_msts.json"  # the MSTs that the last complete run held, with the reasons


def clear_held() -> None:
    (cache.CACHE_DIR / HELD_FILE).unlink(missing_ok=True)


def save_held(msts: dict[str, str]) -> None:
    cache.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_text(cache.CACHE_DIR / HELD_FILE, json.dumps(msts, ensure_ascii=False, indent=2))


def load_held(cache_dir: Path) -> dict[str, str]:
    """Return the held MSTs with the reasons. A missing or damaged file gives none, so that the audit fails (#226)."""
    try:
        held = json.loads((cache_dir / HELD_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    usable = isinstance(held, dict) and all(isinstance(reason, str) and reason for reason in held.values())
    return held if usable else {}


def row_order(row: dict) -> tuple | None:
    """Return the order of a version from its list row, or None without a full date."""
    date = re.sub(r"\D", "", row.get("공포일자") or "")
    return revision_order(date, row.get("공포번호", ""), row["법령일련번호"]) if len(date) == 8 else None


@dataclass
class Failure:
    """A version that the run cannot publish, or a version list that it cannot use."""

    row: dict     # the list row of the version. A version list has only the title.
    law_id: str   # empty when no response gave it
    reason: str


def is_newer(row: dict, head: tuple[tuple, str] | None) -> bool:
    """Tell if a version can come after the published one. An unknown order counts as newer."""
    order = row_order(row)
    return head is None or order is None or order > head[0]


def blocking_reason(failures: list[Failure], law_id: str, title: str) -> str:
    """Return why the run must not publish the next version of a law, or an empty string.

    A failure without a 법령ID can belong to each law with its title. A version that is older than the
    published one cannot be appended in any case, so it does not stop the newer versions.
    """
    related = [failure for failure in failures if (
        failure.law_id == law_id if failure.law_id else
        normalize_history_law_name(failure.row["법령명한글"]) == normalize_history_law_name(title))]
    head = current_list.published_heads({law_id}).get(law_id) if related else None
    return next((failure.reason for failure in related if is_newer(failure.row, head)), "")
