"""Compare the full source lists with the publication, and select the repeals that a run can publish (#268, #269)."""

import logging
from collections.abc import Callable, Collection
from xml.etree import ElementTree

import requests

from .config import API_TYPES, STORAGE_TYPES
from .import_ordinances import _document_key, _is_repeal_revision
from .moved_ids import MovedRevisions

logger = logging.getLogger(__name__)
PAGE_ROWS = 500  # The API guide says 100, but the source gives 500. A smaller page ends the list with an error.
LIST_WORKERS = 5


def full_list(fetch: Callable, **options) -> list[dict] | None:
    """Return the exact list, or None after two tries. A try stops at the first page that does not agree with the total."""
    for attempt in (1, 2):
        try:
            entries, complete = fetch(display=PAGE_ROWS, list_workers=LIST_WORKERS, require_complete=True, **options)
            if complete:
                return entries
            reason = "incomplete"
        except RuntimeError as error:
            reason = str(error)
        except (requests.RequestException, ElementTree.ParseError, ValueError) as error:
            reason = type(error).__name__  # Its text can have the API key.
        logger.warning("Cannot get the full ordinance list (try %s of 2): %s", attempt, reason)
    return None


def compare(
    fetch: Callable, serials: Collection[str], versions: dict[str, tuple], date_range: str, moved: MovedRevisions,
) -> tuple[list[dict], list[dict], set[str]] | None:
    """Return the unpublished revisions to consider, the current list, and the ordinances with a gap between the lists.

    Consider a revision that is newer than the publication, or that is in the search period. An ordinance without a
    publication must be in the current list. The baseline omits the ordinances that were repealed before it.
    ``moved`` gets each received row, also when a list is incomplete.
    """
    current = full_list(fetch, keep=moved.see)
    if current is None:
        return None
    start, _, end = date_range.partition("~")
    current_ids = {entry["자치법규ID"] for entry in current}

    def new(entry: dict) -> bool:
        serial = entry.get("자치법규일련번호")
        return bool(serial) and serial not in serials and entry.get("자치법규종류") not in set(API_TYPES) - set(STORAGE_TYPES)

    def keep(entry: dict) -> bool:
        identity = entry.get("자치법규ID")
        if not new(entry):
            return False
        if identity not in versions:
            return identity in current_ids
        day = "".join(ch for ch in entry.get("공포일자", "") if ch.isdigit())
        return day <= end and (day >= start or _document_key(entry)[1] > versions[identity])

    # The full history has about 900,000 rows, so keep only the necessary ones.
    rows = full_list(fetch, history=True, keep=lambda entry: moved.see(entry) and keep(entry))
    if rows is None:
        return None
    listed = {entry["자치법규일련번호"] for entry in rows}
    if targets := moved.unpublished({entry["자치법규ID"] for entry in rows}, current_ids):
        # The source moved a published revision to these ordinances, so this is not their first publication. Only their
        # next revision, often a repeal, lets the old ID continue (#285). This is rare, so read the list again.
        rows += full_list(fetch, history=True, keep=lambda entry: (
            entry.get("자치법규ID") in targets and new(entry) and entry["자치법규일련번호"] not in listed
            and _document_key(entry)[1] > targets[entry["자치법규ID"]]
            and "".join(ch for ch in entry.get("공포일자", "") if ch.isdigit()) <= end)) or []
    gaps = {entry["자치법규ID"] for entry in current if keep(entry) and entry["자치법규일련번호"] not in listed}
    for identity in sorted(gaps):
        logger.error("Hold ordinance ID=%s: the history list does not have its current revision", identity)
    return rows, current, gaps


def absent_ids(fetch: Callable, identities: Collection[str], moved: MovedRevisions) -> set[str] | None:
    """Return the ordinances that a second current list also omits. A row that moves between pages can hide one."""
    current = full_list(fetch, keep=moved.see)
    return None if current is None else set(identities) - {entry["자치법규ID"] for entry in current}


def ending_repeals(rows: list[dict], versions: dict[str, tuple], enactments: Collection[str]) -> dict[str, set[str]]:
    """Return the serials of the repeals that no other revision follows, for each ordinance. They remove its document.

    The rows are list rows or the metadata of details. Ignore an ordinance that has a newer publication.
    ``enactments`` has the serials of the repeal-and-enact revisions with a new text. They are not repeals (#275).
    """
    groups: dict[str, list[tuple]] = {}
    for row in rows:
        identity, version = _document_key(row)
        kind = {"제개정구분": row.get("제개정구분명") or row.get("제개정구분", "")}
        serial = row.get("자치법규일련번호", "")
        groups.setdefault(identity, []).append((version, _is_repeal_revision(kind) and serial not in enactments, serial))
    found = {}
    for identity, group in groups.items():
        group.sort()
        if identity in versions and versions[identity] > group[-1][0]:
            continue
        serials = set()
        while group and group[-1][1]:
            serials.add(group.pop()[2])
        if serials:
            found[identity] = serials
    return found
