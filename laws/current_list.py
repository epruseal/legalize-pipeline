"""Compare the upstream list of current laws with the published history (#182).

The daily update searches a window of promulgation dates. A law that comes into force after the
window ends, or a law that upstream shows during a long outage, never enters that search. This
module finds these laws and selects the versions to publish.
"""

import logging
import re
from dataclasses import dataclass, field

from core.publication import document_fields, publication_state, published
from . import cache, detail_failure_allowlist
from .api_client import fetch_law_history, get_law_detail, normalize_history_law_name, record_law_history, search_laws
from .config import KR_DIR
from .converter import revision_order
from .git_engine import head_law_snapshot

logger = logging.getLogger(__name__)

# Do not log other fields of a row. The detail link has the API key.
_IDENTITY = ("법령일련번호", "법령ID", "법령명한글", "공포일자")

PAGE_SIZE = 100
# The list had 57 pages in 2026-12. A larger total shows a damaged response.
MAX_PAGES = 200


class CurrentListError(RuntimeError):
    """The upstream list of current laws is unreadable or incomplete."""


class _Held(Exception):
    """A version up to the current one is unavailable, so the law must wait."""

    def __init__(self, reason: str, other_id: str = ""):
        super().__init__(reason)
        self.other_id = other_id


@dataclass
class Comparison:
    """The unpublished current laws and the versions to publish for them."""

    rows: list[dict] = field(default_factory=list)
    # By 법령일련번호. The values have the fields of a search row.
    candidates: dict[str, dict] = field(default_factory=dict)
    # The name of the cached list and the row to add to it, by 법령일련번호.
    list_rows: dict[str, tuple[str, dict]] = field(default_factory=dict)
    # Current laws that predate the published version, by 법령MST.
    older: set[str] = field(default_factory=set)
    # Laws that must not get a newer version in this run: 법령ID and reason.
    held: dict[str, str] = field(default_factory=dict)

    def record(self, mst: str) -> None:
        """Add a selected version to the cached list of its law. Call this only just before the publication.

        The cache backfill publishes a cached version without this comparison. A held version in the
        cache could pass a version in between on a day with a damaged list. An older version in the
        cache would go to the recovery ledger on each run (#47).
        """
        if mst in self.list_rows:
            name, row = self.list_rows[mst]
            record_law_history(name, [row])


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
            identity = {key: str(row.get(key) or "").strip() for key in _IDENTITY}
            if not all(identity.values()):
                raise CurrentListError(f"Page {page} of the current law list has a row without its identity: {identity}")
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
    """Read the identity of a version. Return None when upstream never gives the version."""
    try:
        # The detail cache is an input of the cache backfill. Only the publication step may add to it.
        detail = get_law_detail(mst, write_cache=False)
    except Exception as exc:
        if detail_failure_allowlist.accepted_entry(mst, exc) is not None:
            logger.warning("Known upstream detail failure for MST %s: %s", mst, exc)
            return None
        raise _Held(f"no detail for MST {mst}: {exc}") from exc
    if detail["metadata"]["법령ID"]:
        return detail["metadata"]
    if "일치하는 법령이 없습니다" in detail["raw_xml"].decode("utf-8", "replace"):
        logger.warning("Upstream has no detail for MST %s", mst)
        return None
    raise _Held(f"the detail of MST {mst} has no 법령ID")


def _version_rows(row: dict, title: str) -> dict[str, tuple[str, dict]]:
    """Return the list name and the row of each known version, by 법령일련번호.

    After a rename, only the list of the published ``title`` has the versions before the rename.
    """
    name, current = row["법령명한글"], row["법령일련번호"]
    names = [name]
    if title and normalize_history_law_name(title) != normalize_history_law_name(name):
        names.append(title)
    versions: dict[str, tuple[str, dict]] = {}
    for query in names:
        try:
            # Read the response apart from the cache. The cache would hide an empty response.
            fetched = fetch_law_history(query)
            cached = cache.get_history(query) or []
        except Exception as exc:
            raise _Held(f"no version list for {query}: {exc}") from exc
        if not fetched or (query == name and current not in {entry["법령일련번호"] for entry in fetched}):
            raise _Held(f"incomplete version list for {query}")
        versions.update({entry["법령일련번호"]: (query, entry) for entry in cached + fetched if entry.get("법령일련번호")})
    return versions


def _select(result: Comparison, row: dict, head: tuple[tuple, str] | None) -> None:
    """Add the unpublished versions after ``head`` up to the current one to ``result``."""
    current, law_id = row["법령일련번호"], row["법령ID"]
    last, title = head or (("",), "")
    if _compact_date(row["공포일자"]) < last[0]:
        result.older.add(current)
        return
    metadata = _read_metadata(current)
    if metadata and metadata["법령ID"] != law_id:
        raise _Held(f"the detail of MST {current} has 법령ID {metadata['법령ID']}", metadata["법령ID"])
    # The list row gives the order of a version without a detail.
    current_order = _detail_order(metadata or {**row, "법령MST": current})
    if current_order < last:
        result.older.add(current)
        return
    versions = _version_rows(row, title)
    selected = {}
    for mst, (_, entry) in versions.items():
        if not last[0] <= entry.get("공포일자", "") <= current_order[0] or published(KR_DIR.parent, "laws", law_id, mst):
            continue
        # A different law can have the same name. Only the detail has the 법령ID.
        detail = metadata if mst == current else _read_metadata(mst)
        if detail and detail["법령ID"] == law_id and last < _detail_order(detail) <= current_order:
            # One title for all versions keeps their order on a day with a rename.
            selected[mst] = {**entry, "법령ID": law_id, "법령명한글": row["법령명한글"],
                             "공포번호": detail["공포번호"] or entry.get("공포번호", "")}
    result.candidates.update(selected)
    result.list_rows.update({mst: versions[mst] for mst in selected})


def compare(rows: list[dict]) -> Comparison:
    """Find the unpublished current laws and select the versions to publish."""
    result = Comparison(rows=_unpublished(rows))
    heads = _published_heads({row["법령ID"] for row in result.rows}) if result.rows else {}
    for row in result.rows:
        try:
            _select(result, row, heads.get(row["법령ID"]))
        except _Held as exc:
            logger.warning("Hold law_id=%s (%s): %s", row["법령ID"], row["법령명한글"], exc)
            result.held.update({law_id: str(exc) for law_id in (row["법령ID"], exc.other_id) if law_id})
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
            reason = result.held.get(row["법령ID"], "skipped or failed, see the messages above")
        logger.warning("Unpublished current law MST=%s law_id=%s %s: %s", mst, row["법령ID"], row["법령명한글"], reason)
    logger.info("Unpublished current laws: %s (older=%s)", len(remaining),
                sum(row["법령일련번호"] in result.older for row in remaining))
    return len(remaining)
