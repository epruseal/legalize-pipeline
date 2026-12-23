"""Compare the upstream list of current laws with the published history (#182).

The daily update searches a window of promulgation dates. A law that comes into force after the
window ends, or a law that upstream shows during a long outage, never enters that search. This
module finds these laws and selects the versions to publish.
"""

import logging
import re
from dataclasses import dataclass, field

from core.http import _redact_key
from core.publication import document_fields, publication_state, published
from . import cache, detail_failure_allowlist
from .api_client import (
    NoResultError, fetch_law_history, get_law_detail, normalize_history_law_name, record_law_history, search_laws,
)
from .config import KR_DIR, LAW_API_KEY
from .converter import revision_order
from .git_engine import head_law_snapshot

logger = logging.getLogger(__name__)

# Do not log other fields of a row. The detail link has the API key.
_IDENTITY = ("법령일련번호", "법령ID", "법령명한글", "공포일자")

PAGE_SIZE = 100
# The list had 57 pages in 2026-12. A larger total shows a damaged response.
MAX_PAGES = 200
OLDER = "older than the published version, needs a rebuild"


class LawListError(RuntimeError):
    """An upstream law list is incomplete. The run publishes the received laws, then fails."""


class CurrentListError(LawListError):
    """The upstream list of current laws is unreadable or incomplete."""


class _Held(Exception):
    """A version up to the current one is unavailable, so the law must wait."""

    def __init__(self, reason: str, law_id: str = ""):
        super().__init__(_redact_key(reason, LAW_API_KEY))
        self.law_id = law_id


@dataclass
class Version:
    """A version to publish."""

    row: dict            # the row of the version list, with the 법령ID
    list_name: str       # the name of that list
    raw_xml: bytes       # the detail that the comparison checked
    sort_fields: dict    # the fields that sort the versions of one law in their order


@dataclass
class Comparison:
    """The unpublished current laws and the versions to publish for them."""

    rows: list[dict] = field(default_factory=list)
    # By 법령일련번호.
    versions: dict[str, Version] = field(default_factory=dict)
    # Laws that must not get a newer version in this run: 법령ID and reason.
    held: dict[str, str] = field(default_factory=dict)
    # Why a current version is not published, by 법령일련번호.
    reasons: dict[str, str] = field(default_factory=dict)

    def record(self, mst: str) -> None:
        """Add a selected version to the cached list of its law. Call this only just before the publication.

        The cache backfill publishes a cached version without this comparison. A held version in the
        cache could pass a version in between on a day with a damaged list. An older version in the
        cache would go to the recovery ledger on each run (#47).
        """
        if mst in self.versions:
            version = self.versions[mst]
            record_law_history(version.list_name, [{key: value for key, value in version.row.items() if key != "법령ID"}])


def store_detail(mst: str, raw_xml: bytes) -> None:
    """Add a detail to the cache. Keep an equal file as it is."""
    if cache.get_detail(mst) != raw_xml:
        cache.put_detail(mst, raw_xml)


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
                raise CurrentListError(_redact_key(
                    f"Page {page} of the current law list has a row without its identity: {identity}", LAW_API_KEY))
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


def _number(detail: dict | None, row: dict) -> str:
    """Return the 공포번호 as the publication does: the detail first, then the list."""
    return (detail["metadata"]["공포번호"] if detail else "") or row.get("공포번호", "")


def _order(detail: dict | None, row: dict) -> tuple:
    """Return the order of a version. The list row gives the order of a version without a detail."""
    promulgated = detail["metadata"]["공포일자"] if detail else _compact_date(row["공포일자"])
    return revision_order(promulgated, _number(detail, row), row["법령일련번호"])


def _read_detail(mst: str) -> dict | None:
    """Read the detail of a version. Return None when upstream never gives the version."""
    try:
        # The detail cache is an input of the cache backfill, so do not add a version that can be held.
        detail = get_law_detail(mst, write_cache=False)
    except NoResultError as exc:
        logger.warning("%s", exc)
        return None
    except Exception as exc:
        if detail_failure_allowlist.accepted_entry(mst, exc) is not None:
            logger.warning("Known upstream detail failure for MST %s: %s", mst, exc)
            return None
        raise _Held(f"no detail for MST {mst}: {exc}") from exc
    if detail["metadata"]["법령ID"]:
        return detail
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
            if not isinstance(cached, list) or not all(
                    isinstance(entry, dict) and isinstance(entry.get("법령일련번호"), str)
                    and isinstance(entry.get("공포일자"), str) for entry in cached):
                raise ValueError("the cached list is damaged")
        except Exception as exc:
            raise _Held(f"no version list for {query}: {exc}") from exc
        if not fetched or (query == name and current not in {entry["법령일련번호"] for entry in fetched}):
            raise _Held(f"incomplete version list for {query}")
        versions.update({entry["법령일련번호"]: (query, entry) for entry in cached + fetched})
    return versions


def _select(result: Comparison, row: dict, head: tuple[tuple, str] | None) -> None:
    """Add the unpublished versions after ``head`` up to the current one to ``result``."""
    current, law_id = row["법령일련번호"], row["법령ID"]
    last, title = head or (("",), "")
    # The date alone shows most of the older versions without a request.
    current_detail = None if _compact_date(row["공포일자"]) < last[0] else _read_detail(current)
    if current_detail and current_detail["metadata"]["법령ID"] != law_id:
        # The publication reads the 법령ID from the detail, so hold that law.
        other_id = current_detail["metadata"]["법령ID"]
        raise _Held(f"the detail of MST {current} has 법령ID {other_id}", other_id)
    if _order(current_detail, row) < last:
        result.reasons[current] = OLDER
        return
    versions = _version_rows(row, title)
    current_order = _order(current_detail, versions[current][1])
    selected = {}
    for mst, (list_name, entry) in versions.items():
        listed = entry["공포일자"]
        if listed and not last[0] <= listed <= current_order[0] or published(KR_DIR.parent, "laws", law_id, mst):
            continue
        # A different law can have the same name. Only the detail has the 법령ID.
        detail = current_detail if mst == current else _read_detail(mst)
        if detail and detail["metadata"]["법령ID"] == law_id and last < _order(detail, entry) <= current_order:
            # One title for all versions keeps their order on a day with a rename.
            sort_fields = {"공포일자": detail["metadata"]["공포일자"], "공포번호": _number(detail, entry),
                           "법령명한글": row["법령명한글"]}
            selected[mst] = Version({**entry, "법령ID": law_id}, list_name, detail["raw_xml"], sort_fields)
    result.versions.update(selected)


def compare(rows: list[dict]) -> Comparison:
    """Find the unpublished current laws and select the versions to publish."""
    result = Comparison(rows=_unpublished(rows))
    heads = _published_heads({row["법령ID"] for row in result.rows}) if result.rows else {}
    for row in result.rows:
        try:
            _select(result, row, heads.get(row["법령ID"]))
        except _Held as exc:
            logger.warning("Hold law_id=%s (%s): %s", row["법령ID"], row["법령명한글"], exc)
            result.held[exc.law_id or row["법령ID"]] = result.reasons[row["법령일련번호"]] = str(exc)
    logger.info("Current law comparison: listed=%s unpublished=%s candidates=%s older=%s held=%s",
                len(rows), len(result.rows), len(result.versions), list(result.reasons.values()).count(OLDER),
                len(result.held))
    return result


def report_unpublished(result: Comparison) -> int:
    """Log each current law that is still unpublished, with the reason. Return the count."""
    remaining = _unpublished(result.rows)
    reasons = [result.reasons.get(row["법령일련번호"]) or result.held.get(row["법령ID"])
               or "skipped or failed, see the messages above" for row in remaining]
    for row, reason in zip(remaining, reasons):
        logger.warning("Unpublished current law MST=%s law_id=%s %s: %s",
                       row["법령일련번호"], row["법령ID"], row["법령명한글"], reason)
    logger.info("Unpublished current laws: %s (older=%s)", len(remaining), reasons.count(OLDER))
    return len(remaining)
