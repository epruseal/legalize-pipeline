"""Compare the upstream list of current laws with the published history (#182).

The daily update searches a window of promulgation dates. A law that comes into force after the
window ends, or a law that upstream shows during a long outage, never enters that search. This
module finds these laws and selects the versions to publish.
"""

import logging
import re
from dataclasses import dataclass, field

from core.publication import document_fields, publication_state
from . import cache, detail_failure_allowlist
from .api_client import fetch_law_history, get_law_detail, normalize_history_law_name, record_law_history, search_laws
from .config import KR_DIR
from .converter import revision_order
from .git_engine import head_law_snapshot

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
# The list had 57 pages in 2026-12. A larger total shows a damaged response.
MAX_PAGES = 200


class CurrentListError(RuntimeError):
    """The upstream list of current laws is unreadable or incomplete."""


class _Held(Exception):
    """A version up to the current one is unavailable, so the law must wait."""


@dataclass
class Comparison:
    """The unpublished current laws and the versions to publish for them."""

    rows: list[dict] = field(default_factory=list)
    candidates: list[dict] = field(default_factory=list)
    # Current laws that predate the published version, by 법령MST.
    older: set[str] = field(default_factory=set)
    # Laws that must not get a newer version in this run: 법령ID and reason.
    held: dict[str, str] = field(default_factory=dict)


def fetch_current_laws() -> list[dict]:
    """Return every row of the current list, or raise CurrentListError."""
    rows: dict[str, dict] = {}
    total = None
    page = 1
    while total is None or (page - 1) * PAGE_SIZE < total:
        try:
            result = search_laws(query="", page=page, display=PAGE_SIZE)
        except Exception as exc:
            raise CurrentListError(f"Cannot read page {page} of the current law list: {exc}") from exc
        if total is None:
            total = result["totalCnt"]
            if not 0 < total <= PAGE_SIZE * MAX_PAGES:
                raise CurrentListError(f"Unexpected total in the current law list: totalCnt={total}")
        elif result["totalCnt"] != total:
            raise CurrentListError(
                f"The current law list changed on page {page}: totalCnt={total} then {result['totalCnt']}")
        for row in result["laws"]:
            if not all(str(row.get(key) or "").strip() for key in ("법령일련번호", "법령ID", "법령명한글", "공포일자")):
                raise CurrentListError(f"Page {page} of the current law list has a row without its identity: {row}")
            rows[row["법령일련번호"]] = row
        page += 1
    if len(rows) != total:
        raise CurrentListError(f"The current law list is incomplete: totalCnt={total} collected={len(rows)}")
    return list(rows.values())


def _unpublished(rows: list[dict]) -> list[dict]:
    """Return the rows with a 법령ID and MST that Git does not have."""
    records = publication_state(KR_DIR.parent).records
    return [row for row in rows if ("laws", row["법령ID"], row["법령일련번호"]) not in records]


def _published_heads(law_ids: set[str]) -> dict[str, tuple[tuple, str]]:
    """Return the order and the title of the published version for each of ``law_ids``."""
    from .import_laws import _clean_occupied_paths

    heads: dict[str, tuple[tuple, str]] = {}
    for path, law_id in _clean_occupied_paths().items():
        snapshot = head_law_snapshot(path) if law_id in law_ids else None
        if snapshot is None:
            continue
        version, text = snapshot
        head = revision_order(*version), str(document_fields(text.encode("utf-8")).get("제목") or "")
        heads[law_id] = max(head, heads.get(law_id, head))
    return heads


def _compact_date(value: str) -> str:
    return re.sub(r"\D", "", value)


def _detail_order(metadata: dict) -> tuple:
    return revision_order(metadata.get("공포일자", ""), metadata.get("공포번호", ""), metadata.get("법령MST", ""))


def _read_metadata(mst: str) -> dict | None:
    """Read the identity of a version. Return None for a known upstream failure."""
    try:
        # The detail cache is an input of the cache backfill. Only the publication step may add to it.
        return get_law_detail(mst, write_cache=False)["metadata"]
    except Exception as exc:
        if detail_failure_allowlist.accepted_entry(mst, exc) is not None:
            logger.warning("Known upstream detail failure for MST %s: %s", mst, exc)
            return None
        raise _Held(f"no detail for MST {mst}: {exc}") from exc


def _fetch_entries(row: dict, title: str) -> dict[str, dict]:
    """Read the version list of the law, also with the published title after a rename."""
    name, current = row["법령명한글"], row["법령일련번호"]
    names = [name]
    if title and normalize_history_law_name(title) != normalize_history_law_name(name):
        names.append(title)
    entries = {}
    for query in names:
        try:
            # Do not merge the cache. It would hide an empty response.
            fetched = {entry["법령일련번호"]: entry for entry in fetch_law_history(query)}
        except Exception as exc:
            raise _Held(f"no version list for {query}: {exc}") from exc
        if not fetched or (query == name and current not in fetched):
            raise _Held(f"incomplete version list for {query}")
        entries = {**fetched, **entries}
    return entries


def _versions_to_publish(row: dict, head: tuple[tuple, str] | None) -> list[dict] | None:
    """Return the unpublished versions after ``head`` up to the current one.

    Return None when the current version predates ``head``.
    """
    current, law_id = row["법령일련번호"], row["법령ID"]
    last, title = head or (("",), "")
    if _compact_date(row["공포일자"]) < last[0]:
        return None
    current_metadata = _read_metadata(current)
    if current_metadata is None:
        raise _Held(f"no detail for MST {current}: known upstream failure")
    if current_metadata["법령ID"] != law_id:
        raise _Held(f"the detail of MST {current} has 법령ID {current_metadata['법령ID']}")
    current_order = _detail_order(current_metadata)
    if current_order < last:
        return None
    entries = [{**entry, "법령ID": law_id} for entry in _fetch_entries(row, title).values()]
    selected = []
    for entry in _unpublished(entries):
        mst = entry["법령일련번호"]
        if not last[0] <= entry["공포일자"] <= current_order[0]:
            continue
        # A different law can have the same name. Only the detail has the 법령ID.
        metadata = current_metadata if mst == current else _read_metadata(mst)
        if metadata is None or metadata["법령ID"] != law_id:
            continue
        if last < _detail_order(metadata) <= current_order:
            selected.append(entry)
    return selected


def _record(row: dict, title: str, selected: list[dict]) -> None:
    """Add the selected versions to the cached lists.

    The other versions of the response stay out. An older unpublished version in the cache can become
    a candidate of the cache backfill, and that backfill defers it on each run (#47).
    """
    name = row["법령명한글"]
    lists: dict[str, list[dict]] = {}
    for entry in selected:
        same = normalize_history_law_name(entry["법령명한글"]) == normalize_history_law_name(name)
        lists.setdefault(name if same else title, []).append(
            {key: value for key, value in entry.items() if key != "법령ID"})
    for law_name, entries in lists.items():
        record_law_history(law_name, entries)


def compare(rows: list[dict], *, write_cache: bool = True) -> Comparison:
    """Find the unpublished current laws and select the versions to publish."""
    result = Comparison(rows=_unpublished(rows))
    heads = _published_heads({row["법령ID"] for row in result.rows}) if result.rows else {}
    for row in result.rows:
        head = heads.get(row["법령ID"])
        try:
            selected = _versions_to_publish(row, head)
        except _Held as exc:
            logger.warning("Hold law_id=%s (%s): %s", row["법령ID"], row["법령명한글"], exc)
            result.held[row["법령ID"]] = str(exc)
            continue
        if selected is None:
            result.older.add(row["법령일련번호"])
            continue
        result.candidates.extend(selected)
        if write_cache:
            _record(row, head[1] if head else "", selected)
    logger.info("Current law comparison: listed=%s unpublished=%s candidates=%s older=%s held=%s",
                len(rows), len(result.rows), len(result.candidates), len(result.older), len(result.held))
    return result


def report_unpublished(result: Comparison) -> int:
    """Log each current law that is still unpublished, with the reason. Return the count."""
    remaining = _unpublished(result.rows)
    for row in remaining:
        mst = row["법령일련번호"]
        if mst in result.older:
            reason = "older than the published version, needs a rebuild"
        else:
            reason = result.held.get(row["법령ID"], "publication failed")
        logger.warning("Unpublished current law MST=%s law_id=%s %s: %s", mst, row["법령ID"], row["법령명한글"], reason)
    logger.info("Unpublished current laws: %s (older=%s)", len(remaining),
                sum(row["법령일련번호"] in result.older for row in remaining))
    return len(remaining)
