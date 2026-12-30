"""Incremental ordinance update entrypoint."""

import argparse
import logging
import os
from collections.abc import Collection
from datetime import datetime, timedelta
from functools import cached_property
from pathlib import Path
from xml.etree import ElementTree

import requests

from core.attachments import PreparationOptions, add_preparation_arguments, apply_preparation_arguments, log_attachment_failures, prepare_attachments
from .attachments import CORPUS as ATTACHMENT_CORPUS
from core.git_engine import require_own_repository
from core.github_actions import report_partial_fetch
from core.publication import document_fields, read_head_documents, source_tip
from core.revision_guard import lost_documents

from . import cache, deferred_revisions, detail_failure_allowlist, full_lists
from .config import CONCURRENT_WORKERS, ORDINANCE_REPO
from .converter import UnsupportedOrdinanceType, parse_ordinance_xml, require_storage_type
from .fetch_cache import fetch_all_current, fetch_details, fetch_history_for_entries
from .import_ordinances import (
    NO_DATE, REPEAL_AND_ENACT, _current_paths_by_identity, _document_key, _frontmatter_from_markdown, _is_repeal_detail, import_from_cache,
    parse_revision,
)
from .git_engine import committed_metadata as _committed_metadata
from .moved_ids import MovedRevisions

logger = logging.getLogger(__name__)
INCOMPLETE_EXIT_CODE = 3  # daily-ordinance-update.yml pushes the commits of such a run, and then fails (#256).
# We set these limits. The largest estimated day since July 2026 had 489 late revisions and 208 repeals (#269).
MAX_LATE = 500
MAX_REPEALS = 300
MAX_LATE_ERRORS = 10  # We also set this. More failed details of late revisions mean that the source has a general fault.


def _date_range(days: int) -> str:
    today = datetime.now()
    since = today - timedelta(days=days)
    return f"{since:%Y%m%d}~{today:%Y%m%d}"


def _listed_missing_detail(entry: dict) -> bool:
    serial = str(entry.get("자치법규일련번호", ""))
    return bool(serial) and (
        detail_failure_allowlist.is_listed(serial)
        and serial not in deferred_revisions.load_entries()
        and cache.get_detail(serial, historical=True) is None
    )


def _unresolved_serials(entries: list[dict], current_entries: list[dict]) -> set[str]:
    """Return the verified unresolved revisions that this run must skip.

    The record holds only for a past revision with the same ID. A current revision or a changed ID
    goes through the normal fetch, so a failure stops the run.
    """
    records = cache.load_unresolved()
    current = {str(entry.get("자치법규일련번호", "")) for entry in current_entries}
    return {
        serial for entry in entries
        if (serial := str(entry.get("자치법규일련번호", ""))) in records
        and records[serial]["id"] == str(entry.get("자치법규ID", ""))
        and serial not in current
        and serial not in deferred_revisions.load_entries()
        and cache.get_detail(serial, historical=True) is None
    }


def _current_serials(entries: list[dict], limit: int | None = None) -> list[str]:
    serials = []
    seen = set()
    for entry in entries:
        serial = str(entry.get("자치법규일련번호", "")) or str(entry.get("자치법규ID", ""))
        if serial and serial not in seen:
            seen.add(serial)
            serials.append(serial)
    return serials[:limit] if limit is not None else serials


def _compact_date(value: str) -> str:
    return "".join(ch for ch in str(value) if ch.isdigit())


def _within_date_range(entry: dict, date_range: str) -> bool:
    try:
        start, end = date_range.split("~", 1)
    except ValueError:
        return True
    value = _compact_date(entry.get("공포일자", ""))
    return bool(value) and start <= value <= end


def _is_late(entry: dict, date_range: str) -> bool:
    return "" < _compact_date(entry.get("공포일자", "")) < date_range.partition("~")[0]


def _late_serials(rows: list[dict], date_range: str, held: Collection[str]) -> set[str]:
    return {serial for row in rows if (serial := row.get("자치법규일련번호")) and serial not in held and _is_late(row, date_range)}


def _add_held_rows(entries: list[dict], committed: Collection[str], *, every: bool) -> tuple[list[dict], set[str]]:
    """Add the revisions that an earlier run held because of a 404. Also return their serials (#256).

    The search does not find them after the search period. A filtered run takes only its own ordinances.
    """
    rows = cache.load_held_revisions()
    if not rows:
        return entries, set()
    # A row without a serial uses its ID as the key. Do not let that key publish a held revision.
    recorded = {row["자치법규일련번호"] for row in rows}
    entries = [entry for entry in entries if entry.get("자치법규일련번호") or entry.get("자치법규ID") not in recorded]
    absent = cache.load_no_result_serials()
    listed = {str(entry.get("자치법규일련번호", "")): entry for entry in entries}
    records, waiting = [], []
    for row in rows:
        serial = row["자치법규일련번호"]
        if serial in committed or _listed_missing_detail(row) or (
            serial in absent and cache.get_detail(serial, historical=True) is None
        ):
            # Remove the commits of an earlier run only in a full run. That run can fail to push them, and then its
            # checkout is lost.
            if every:
                logger.info("End the hold of ordinance ID=%s MST=%s", row["자치법규ID"], serial)
            else:
                records.append(row)
            continue
        if entry := listed.get(serial):
            if entry["자치법규ID"] != row["자치법규ID"]:
                logger.warning("The source moved ordinance MST=%s from ID=%s to ID=%s. ID=%s does not wait for it.",
                               serial, row["자치법규ID"], entry["자치법규ID"], row["자치법규ID"])
            row = {**row, **_row_fields(entry)}
        records.append(row)
        waiting.append(row)
    cache.save_held_revisions(records)
    selected = {str(entry.get("자치법규ID", "")) for entry in entries}
    waiting = [row for row in waiting if every or row["자치법규ID"] in selected]
    return (entries + [row for row in waiting if row["자치법규일련번호"] not in listed],
            {row["자치법규일련번호"] for row in waiting})


def _row_fields(entry: dict) -> dict:
    """Return the fields to record. The detail link of a list row has the API key."""
    return {key: entry[key] for key in ("자치법규ID", "자치법규일련번호", "자치법규명", "자치법규종류", "공포일자", "제개정구분명")
            if key in entry}


class _Publication:
    """The state of the repository before this run publishes."""

    def __init__(self, repo: Path):
        self.serials, self.newest_commits = _committed_metadata(repo)
        self._repo = repo

    @cached_property
    def documents(self) -> dict[str, list[str]]:
        return _current_paths_by_identity(self._repo)

    @cached_property
    def _work_tree_versions(self) -> tuple[dict[str, tuple], dict[str, tuple | None]]:
        """Return the version of each document, and the documents that HEAD does not have, with the version in HEAD.

        A killed import can leave a new document without a commit. That revision is not published (#269). Only a document
        whose serial is in no commit can be such a document, so read only those from HEAD. ``git status`` is slow.
        """
        versions, unknown = {}, {}
        for identity, paths in self.documents.items():
            fields = _frontmatter_from_markdown(self._repo / paths[0])
            versions[identity] = _document_key(fields)[1]
            if str(fields.get("자치법규일련번호", "")) not in self.serials:
                unknown[paths[0]] = identity
        uncommitted = {}
        for path, raw in read_head_documents(self._repo, list(unknown)):
            try:
                owner, version = _document_key(document_fields(raw or b"", cached=False))
            except ValueError:  # A date that does not exist, without quotes. No collector writes such a document.
                owner, version = "", None
            identity = unknown[path]
            if (owner, version) != (identity, versions[identity]):
                uncommitted[path] = version if owner == identity else None
                del versions[identity]
                if uncommitted[path]:
                    versions[identity] = uncommitted[path]
        if uncommitted:
            logger.warning("%s ordinance documents have no commit, because an earlier import stopped. They are not published: %s",
                           len(uncommitted), _first(uncommitted))
        return versions, uncommitted

    @property
    def uncommitted(self) -> dict[str, tuple | None]:
        return self._work_tree_versions[1]

    @cached_property
    def versions(self) -> dict[str, tuple]:
        """Return the newest published version of each ordinance.

        Many old commits have no date line, so the date of the document decides, as in the publication.
        """
        return self.newest_commits | self._work_tree_versions[0]

    def moved_revisions(self) -> MovedRevisions:
        """Return the revisions to compare with the IDs in the source lists (#285)."""
        newest = self._work_tree_versions[0]
        documents = {(identity, str(version[1])): version for identity, version in newest.items()}
        for identity, paths in self.documents.items():
            for path in paths[1:]:  # The next revision also removes the older documents of its ordinance (#169).
                version = _document_key(_frontmatter_from_markdown(self._repo / path))[1]
                documents[identity, str(version[1])] = version
        # A killed import can remove a document before its commit, so also use the last commit.
        undocumented = {(identity, str(version[1])): version for identity, version in self.newest_commits.items()
                        if identity not in newest}
        return MovedRevisions(documents, undocumented, self.versions)

    def has_only_names(self, identity: str, names: set[str], lost: Collection[str]) -> bool:
        """Tell whether the names are the names of all documents of the ordinance, and the work tree lost no document."""
        return identity not in lost and all({str(_frontmatter_from_markdown(self._repo / path).get("자치법규명"))} == names
                                            for path in self.documents.get(identity, []))


def _older_than_publication(rows: list[dict], published: _Publication) -> set[str]:
    """Return the serials that the publication would refuse."""
    if not rows:
        return set()
    keys = {row["자치법규일련번호"]: _document_key(row) for row in rows}
    return {serial for serial, (identity, version) in keys.items() if published.versions.get(identity, version) > version}


def _hold_failures(entries: list[dict], holds: dict[str, str], *, commit: bool) -> set[str]:
    """Return the serials that this run must not publish, and keep the held revisions for the next runs.

    ``holds`` gives the reason for each revision without a usable detail. The publication refuses a revision that is
    older than the document, so the missing revision must come first (#256).
    """
    if not holds:
        return set()
    rows = {row["자치법규일련번호"]: row for row in cache.load_held_revisions()}
    today = f"{datetime.now():%Y-%m-%d}"
    identities = {entry["자치법규ID"] for entry in entries if entry.get("자치법규일련번호") in holds}
    withheld = set()
    for identity in sorted(identities):
        group = [entry for entry in entries if entry.get("자치법규ID") == identity]
        reasons, others = [], []
        for entry in group:
            serial = entry.get("자치법규일련번호", "")
            withheld.add(serial or identity)
            if serial in holds:
                rows[serial] = {"first_failure": today, **rows.get(serial, {}), **_row_fields(entry)}
                reasons.append(f"MST={serial} {holds[serial]} since {rows[serial]['first_failure']}")
            elif serial:
                rows[serial] = {**rows.get(serial, {}), **_row_fields(entry)}
                others.append(serial)
        logger.error("Hold ordinance ID=%s (%s): %s.%s To end the hold, see \"상세 요청의 404\" in ordinances/README.md.",
                     identity, group[0].get("자치법규명", ""), ", ".join(reasons),
                     f" These revisions wait for it: MST={', '.join(others)}." if others else "")
    if commit:
        cache.save_held_revisions(list(rows.values()))
    return withheld


def _stop_for_many_errors(holds: dict[str, str], late: Collection[str]) -> tuple[dict[str, str], set[str]]:
    """Remove the failures of the late revisions from the holds, if there are too many. Also return their serials.

    A failed detail of a late revision holds only its ordinance. It has no search period that ends the failure.
    But a general fault of the source must stop the run. A 404 is not a general fault (#256).
    """
    failed = {serial for serial, reason in holds.items() if serial in late and reason != "HTTP 404"}
    if len(failed) <= MAX_LATE_ERRORS:
        return holds, set()
    logger.error("Stop the publication: the details of %s late ordinance revisions failed, and the limit is %s: MST=%s",
                 len(failed), MAX_LATE_ERRORS, _first(sorted(failed)))
    return {serial: reason for serial, reason in holds.items() if serial not in failed}, failed


def _import_serials(
    entries: list[dict], published: _Publication | None, date_range: str, *, held: Collection[str] = (),
) -> list[str]:
    """Select the revisions to publish. Without a publication, select all.

    A revision that is newer than the publication is selected on each date (#270). An older one is selected only
    in the search period, and the run reports it as dropped. After the period, do not request again a detail that
    the source does not have.
    """
    current_serials = _current_serials(entries)
    if published is None:
        return current_serials

    end = date_range.partition("~")[2]
    absent = cache.load_no_result_serials()
    serials = {}
    skipped = {}
    for entry in entries:
        serial = str(entry.get("자치법규일련번호", "")) or str(entry.get("자치법규ID", ""))
        identity = str(entry.get("자치법규ID", ""))
        if not serial or serial in published.serials or serial in serials:
            continue
        if serial not in held and not _within_date_range(entry, date_range):
            if identity in published.newest_commits and not ("" < _compact_date(entry.get("공포일자", "")) <= end
                    and _document_key(entry)[1] > published.versions[identity]):
                continue
            if serial in absent and cache.get_detail(serial, historical=True) is None:
                skipped[serial] = True
                continue
        serials[serial] = True
    if skipped:  # Log them in each run, so they do not disappear without a sign.
        logger.info("Skipped %s late ordinance revisions, because the source has no detail: MST=%s",
                    len(skipped), _first(skipped))
    return list(serials)


def _first(names: Collection[str], count: int = 10) -> str:
    """Return the first names for a log line that comes in each run."""
    return ", ".join(list(names)[:count]) + (", ..." if len(names) > count else "")


def _detail_is_older(raw: bytes, identity: str, published: _Publication) -> bool:
    try:
        owner, version = _document_key(parse_ordinance_xml(raw)["metadata"])
    except ValueError:
        return False  # The import reports it.
    return owner == identity and version < published.versions[identity]


def _known_repeals(rows: list[dict], holds: dict[str, str]) -> set[str]:
    """Return the serials of the repeal-and-enact rows whose new details have only a repeal sentence (#275)."""
    repeals = set()
    for row in rows:
        serial = row["자치법규일련번호"]
        raw = None if serial in holds else cache.get_detail(serial, historical=True)
        try:
            if raw and _is_repeal_detail(parse_ordinance_xml(raw)):
                repeals.add(serial)
        except (ElementTree.ParseError, ValueError):
            logger.warning("Cannot read the text of ordinance MST=%s", serial)  # The import reports the error.
    return repeals


def _limit_changes(
    rows: list[dict], published: _Publication, date_range: str, removed: Collection[str], held: Collection[str],
    max_late: int, max_repeals: int, *, fallback: bool, enactments: Collection[str],
) -> tuple[set[str], dict[str, set[str]], dict[str, int]]:
    """Return the serials that this run must not publish, the repeals that it can publish, and the held numbers (#269).

    ``removed`` has the ordinances whose repeal both lists confirm. Only their repeals remove a document.
    The limits keep an old backlog or a source error out of a scheduled run. A run with a higher limit adds it.
    """
    excluded: set[str] = set()
    counts = {}
    repeals = full_lists.ending_repeals(rows, published.versions, enactments)
    if waiting := repeals.keys() - set(removed):
        excluded |= {serial for identity in waiting for serial in repeals[identity]}
        logger.info("%s repealed ordinances wait, because the full lists do not confirm the repeal: ID=%s",
                    len(waiting), _first(sorted(waiting)))
    confirmed = repeals.keys() & set(removed)
    if len(confirmed) > max_repeals:
        excluded |= {serial for identity in confirmed for serial in repeals[identity]}
        counts["repeals_limited"] = len(confirmed)
        logger.error("Hold %s repeals: the limit is %s. Check them, and then run with a higher --max-repeals.",
                     len(confirmed), max_repeals)
        confirmed = set()
    late = [row for row in rows if row["자치법규ID"] not in confirmed and row.get("자치법규일련번호") not in excluded
            and row.get("자치법규일련번호") not in held and _is_late(row, date_range)]
    if fallback:
        # Do not exempt held, reviewed or waiting revisions when the full history is missing.
        late = [row for row in rows if _is_late(row, date_range)]
    if len(late) > max_late:
        identities = {row["자치법규ID"] for row in late}
        # A newer revision must not pass the late one, so the whole ordinance waits.
        excluded |= {row["자치법규일련번호"] for row in rows if row["자치법규ID"] in identities}
        counts["late_limited"] = len(identities)
        advice = "Wait for the full lists." if fallback else "Check them, and then run with a higher --max-late."
        logger.error("Hold %s ordinances with %s revisions from before the search period: the limit is %s. %s",
                     len(identities), len(late), max_late, advice)
    # The publication refuses the older repeals, so they are not in the approved sets (#262).
    approved = full_lists.ending_repeals(_newer(rows, published), published.versions, enactments)
    return excluded, {identity: approved[identity] for identity in confirmed & approved.keys()}, counts


def _newer(rows: list[dict], published: _Publication) -> list[dict]:
    """Return the rows, or the metadata of the details, that are newer than the publication."""
    keys = [(row, *_document_key(row)) for row in rows]
    return [row for row, identity, version in keys if version > published.versions.get(identity, ())]


def _changed_repeals(rendered: list[dict], published: _Publication, allowed: dict[str, set[str]]) -> set[str]:
    """Compare the complete approved sets with the revisions that the importer can publish."""
    enactments = {entry["serial"] for entry in rendered if not entry["repeal"]}
    found = full_lists.ending_repeals(_newer([entry["metadata"] for entry in rendered], published), published.versions, enactments)
    changed = {identity for identity in found.keys() | allowed.keys() if found.get(identity) != allowed.get(identity)}
    if changed:
        logger.error("Hold %s ordinances: the lists and the details do not agree about the repeals: ID=%s. "
                     "See \"폐지 판\" in ordinances/README.md.", len(changed), _first(sorted(changed)))
    return changed


def _revisions_of_new_ids(moved: MovedRevisions, current: Collection[str], published: _Publication, date_range: str) -> list[dict]:
    """Return the newer revisions of the new IDs that ``full_lists.compare`` omits (#285). Their repeal must be published."""
    rows = {}
    end = date_range.partition("~")[2]
    for entry, version in moved.unpublished(current):
        try:
            found, incomplete = fetch_history_for_entries([entry])
        except (requests.RequestException, ElementTree.ParseError, RuntimeError, ValueError) as error:
            # The old ID stays held. The text of the error can have the API key.
            logger.warning("Cannot get the history of ordinance ID=%s: %s", entry["자치법규ID"], type(error).__name__)
            continue
        if not incomplete:
            rows |= {row["자치법규일련번호"]: row for row in found if row["자치법규일련번호"] not in published.serials
                     and _document_key(row)[1] > version and _compact_date(row.get("공포일자", "")) <= end}
    return list(rows.values())


def _hold_moved(entries: list[dict], protected: dict[str, dict[str, list[str]]], selected: Collection[str]) -> int:
    """Report the ordinances that must wait, because their next revision would remove the document of another one (#285)."""
    waiting: dict[str, dict[str, bool]] = {}
    for entry in entries:
        serial = entry.get("자치법규일련번호") or entry["자치법규ID"]
        if entry["자치법규ID"] in protected and serial in selected:
            waiting.setdefault(entry["자치법규ID"], {})[serial] = True
    for identity, serials in waiting.items():
        moved = ", ".join(f"MST={serial} to ID={'/'.join(others)}" for serial, others in protected[identity].items())
        logger.error("Hold ordinance ID=%s: the source moved its published revision: %s. These revisions wait: MST=%s. "
                     "See \"원천이 ID를 바꾼 판\" in ordinances/README.md.", identity, moved, ", ".join(serials))
    return len(waiting)


def _renamed(rendered: list[dict], published: _Publication, repo: Path) -> set[str]:
    """Return the ordinances whose new revisions have another name than the document.

    Without the full lists, a new name can mean that the source moved the published revision to another ID (#285).
    """
    names: dict[str, set[str]] = {}
    for entry in rendered:
        names.setdefault(entry["identity"], set()).add(entry["metadata"]["자치법규명"])
    lost = lost_documents(repo, "HEAD", _document_key) if names and source_tip(repo) else {}
    return {identity for identity, new in names.items() if not published.has_only_names(identity, new, lost)}


def _recheck_missing_repeals(
    rows: list[dict], current: list[dict], workers: int, published: _Publication,
) -> tuple[set[str], set[str], int, int, int]:
    """Get the details of the held repeals that are not in the history. Return the serials that still wait.

    An explicit absence response releases a repeal. A detail contradicts the missing list row, so the repeal waits.
    Also return the serials that are too old. They cannot be published, so nothing waits for them (#292).
    """
    serials = set(_current_serials(rows))
    versions = published.versions  # An error in a document must stop the run before the first request.
    failures = {}
    counter = fetch_details(rows, workers=workers, refresh_cached=True, holds=failures, held=serials)
    cached, fetched, errors = counter.snapshot()
    absent = {serial for serial in serials & cache.load_no_result_serials()
              if serial not in failures and cache.get_detail(serial, historical=True) is None}
    if absent:
        cache.save_held_revisions([row for row in cache.load_held_revisions() if row["자치법규일련번호"] not in absent])
    # An error is a failure of a reviewed revision. The cache can then have an old detail.
    older = set()
    if not errors:
        listed = {row.get("자치법규일련번호"): row for row in current}
        for serial, row in ((row["자치법규일련번호"], row) for row in rows if row["자치법규일련번호"] not in absent):
            if _is_before_publication([row, listed.get(serial, row)], failures.get(serial), versions):
                older.add(serial)
    waiting = serials - absent - older
    if waiting:
        logger.error("Hold ordinances with unconfirmed historical repeals: MST=%s", _first(sorted(waiting)))
    return waiting, older, cached, fetched, errors


def _is_before_publication(rows: list[dict], failure: str | None, versions: dict[str, tuple]) -> bool:
    """Tell whether the publication has a later date than a held revision after a new request for its detail.

    The new detail decides. The rows, from the record and from the current list, decide only after a 404 without a
    detail in the cache. A date that is equal, missing or not valid is not proof.
    """
    raw = cache.get_detail(rows[0]["자치법규일련번호"], historical=True)
    if raw is None and failure == "HTTP 404":
        sources = rows
    elif raw is not None and failure is None:
        try:
            sources = [parse_ordinance_xml(raw)["metadata"]]
        except (ElementTree.ParseError, ValueError):
            return False
    else:
        return False
    dates = [_document_key(fields)[1][0] for fields in sources]
    newest = versions.get(rows[0]["자치법규ID"], (NO_DATE,))[0]
    return NO_DATE not in (*dates, newest) and max(dates) < newest


def _late_and_older(rows: list[dict], published: _Publication) -> set[str]:
    """Return those of the late revisions whose list date is newer than the publication, but whose detail date is not.

    The source can correct a detail, so each run gets it again. These revisions do not fail the run.
    """
    found = {}
    for row in rows:
        serial, identity = row["자치법규일련번호"], row["자치법규ID"]
        if identity in published.versions:
            raw = cache.get_detail(serial, historical=True)
            if raw is not None and _detail_is_older(raw, identity, published):
                found[serial] = True
    if found:
        logger.warning("Skipped %s late ordinance revisions, because their details have an earlier date than the list, "
                       "and a newer revision is published: MST=%s", len(found), _first(found))
    return set(found)


def _deferred_serials(serials: list[str]) -> set[str]:
    deferred = set()
    for serial in serials:
        if serial not in deferred_revisions.load_entries():
            continue
        raw = cache.get_detail(serial, historical=True)
        if not raw:
            continue
        try:
            detail = parse_ordinance_xml(raw)
        except ValueError as error:
            entry = deferred_revisions.accepted_entry(serial, raw, error)
            if entry is None:
                continue
            deferred.add(serial)
            message = f"MST={serial}: {entry['reason']} Review expires {entry['expires_on']}. Revision not published."
            logger.warning("Deferred ordinance revision %s", message)
            print(f"::warning title=Deferred ordinance revision::{message}")
            summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary_path:
                with Path(summary_path).open("a", encoding="utf-8") as summary:
                    summary.write(f"\nDeferred ordinance revision {message}\n")
                    for url in entry["sources"]:
                        summary.write(f"\nSource: {url}\n")
        else:
            entry = deferred_revisions.load_entries()[serial]
            if any(str(detail["metadata"].get(key, "")) != entry[key]
                   for key in ("자치법규ID", "자치법규일련번호")):
                raise ValueError(f"Reviewed ordinance revision {serial} returned a different identity")
            if not any(article["조문내용"].strip() for article in detail["articles"]):
                raise ValueError(f"Reviewed ordinance revision {serial} lost its article text")
    return deferred


def run(
    *,
    repo: Path = ORDINANCE_REPO,
    limit: int | None = None,
    workers: int = CONCURRENT_WORKERS,
    commit: bool = False,
    types: list[str] | None = None,
    org: str = "",
    sborg: str = "",
    days: int = 14,
    max_late: int = MAX_LATE,
    max_repeals: int = MAX_REPEALS,
    attachment_preparation: PreparationOptions | None = None,
) -> dict[str, int]:
    if commit:
        require_own_repository(repo)
    date_range = _date_range(days)
    logger.info("searching ordinances in date range %s", date_range)
    complete_run = commit and limit is None and not (types or org or sborg)
    published = _Publication(repo) if commit else None
    moved = published.moved_revisions() if complete_run else None
    compared = full_lists.compare(fetch_all_current, published.serials, published.versions, date_range, moved.see) if complete_run else None
    if compared:
        entries, current_entries, held = compared
        complete = True
        listed = in_history = {entry["자치법규일련번호"] for entry in entries}
    else:
        if complete_run:
            logger.error("The full lists are not available. This run uses the search period. It holds late ordinances and final repeals.")
        current_entries, complete = fetch_all_current(types, org=org, sborg=sborg, max_entries=limit, date_range=date_range)
        entries, held = fetch_history_for_entries(current_entries, types) if current_entries else ([], set())
        in_history = set(_current_serials(entries))
        if not entries:
            entries = current_entries
        complete = complete and not complete_run
        listed = set()
        if complete_run:
            max_late = 0  # This list shows only a part of a backlog, so the limit cannot find it.
    current_ids = {str(entry.get("자치법규ID", "")) for entry in current_entries}
    new_ids: set[str] = set()  # The source moved a published revision to them, so this is not their first publication.
    if compared:
        rows = _revisions_of_new_ids(moved, current_ids, published, date_range)
        new_ids = {row["자치법규ID"] for row in rows}
        entries = entries + [row for row in rows if row["자치법규일련번호"] not in listed]
        listed.update(entry["자치법규일련번호"] for entry in entries)
    entries, held_before = _add_held_rows(entries, published.serials, every=complete_run) if commit else (entries, set())
    if commit:
        # An ordinance can leave the current list while it waits. Do not publish it for the first time then.
        left = {entry["자치법규일련번호"] for entry in entries if entry.get("자치법규일련번호") in held_before
                and entry["자치법규ID"] not in current_ids | new_ids and entry["자치법규ID"] not in published.versions}
        if left:
            logger.info("%s held ordinance revisions wait, because their new ordinances are not in the current list: MST=%s",
                        len(left), _first(sorted(left)))
        entries = [entry for entry in entries if entry.get("자치법규일련번호") not in left]
    # The publication refuses a revision that is older than the document, so the missing revisions must
    # come first (#212). Remove the held ordinances after the fallback, or it would add other ordinances.
    # A row without a serial uses its ID as the key, and that key can be the serial of a held revision.
    entries = [entry for entry in entries if str(entry.get("자치법규ID", "")) not in held
               and (entry.get("자치법규일련번호") or not held)]
    # Filter rows before an ID fallback can share a key with a listed serial.
    known = {entry["자치법규일련번호"] for entry in entries if _listed_missing_detail(entry)}
    if known:
        logger.info("Skipped ordinance revisions in known_detail_failures.yaml: %s", ", ".join(sorted(known)))
    entries = [entry for entry in entries if entry.get("자치법규일련번호") not in known]
    unresolved = _unresolved_serials(entries, current_entries)
    if unresolved:
        logger.warning("Skipped %s verified unresolved ordinance revisions: %s",
                       len(unresolved), ", ".join(sorted(unresolved)))
        entries = [entry for entry in entries if str(entry.get("자치법규일련번호", "")) not in unresolved]
    pending = []
    if complete_run:
        selected = set(_current_serials(entries))
        pending = [entry for serial, entry in deferred_revisions.load_entries().items()
                   if serial not in published.serials and entry["자치법규ID"] not in held]
        entries = entries + [entry for entry in pending if entry["자치법규일련번호"] not in selected]
    moved_counts: dict[str, int] = {}
    if complete_run:
        if documents := moved.documents():
            moved_counts["moved"] = len(documents)
            logger.warning("The source gave another ID to %s published ordinance documents: %s", len(documents), _first(
                [f"MST={serial} from ID={identity} to ID={'/'.join(others)}" for (identity, serial), others in documents.items()]))
        if protected := moved.protected():
            rows = [entry for entry in entries if entry["자치법규ID"] in protected]
            selected = {*_import_serials(rows, published, date_range, held=held_before), *_current_serials(pending)}
            if count := _hold_moved(rows, protected, selected):
                moved_counts["moved_held"] = count
            entries = [entry for entry in entries if entry["자치법규ID"] not in protected]
            pending = [entry for entry in pending if entry["자치법규ID"] not in protected]
    check_cached = check_fetched = check_errors = 0
    waiting, too_old = set(), set()
    missing_repeals: list[dict] = []
    if commit:
        unlisted = held_before - in_history
        missing_repeals = [row for row in entries if row.get("자치법규일련번호") in unlisted
                           and "폐지" in (row.get("제개정구분명") or "폐지")]  # A row without the kind can be a repeal.
        if missing_repeals:
            waiting, too_old, check_cached, check_fetched, check_errors = _recheck_missing_repeals(
                missing_repeals, current_entries, workers, published)
            blocked = {row["자치법규ID"] for row in missing_repeals if row["자치법규일련번호"] in waiting}
            checked = set(_current_serials(missing_repeals))
            entries = [row for row in entries if row.get("자치법규일련번호") not in checked and row["자치법규ID"] not in blocked]
            pending = [row for row in pending if row["자치법규일련번호"] not in checked and row["자치법규ID"] not in blocked]
    import_serials = _import_serials(entries, published, date_range, held=held_before)
    import_serials.extend(serial for serial in _current_serials(pending) if serial not in import_serials)
    allowed: dict[str, set[str]] = {}
    limited: dict[str, int] = {}
    holds: dict[str, str] = {}
    requested: set[str] = set()
    fallback = complete_run and not compared
    enacting: list[dict] = []
    fetch_entries: list[dict] = []
    late: set[str] = set()
    try:
        if commit:
            selected = set(import_serials)
            rows = [entry for entry in entries if entry.get("자치법규일련번호") in selected]
            versions = published.versions  # An error in a document must stop the run before the first request.
            # The lists do not have the text that tells whether a repeal-and-enact revision is a repeal. Get its detail
            # first, and only once. A revision without a usable detail removes no document. The fallback holds each
            # ordinance with a late revision, so it needs no detail.
            skipped = {row["자치법규ID"] for row in rows if _is_late(row, date_range)} if fallback else set()
            enacting = [row for row in rows if row.get("제개정구분명") == REPEAL_AND_ENACT and row["자치법규ID"] not in skipped]
            if enacting:
                requested = {row["자치법규일련번호"] for row in enacting}
                late = _late_serials(enacting, date_range, held_before)
                counter = fetch_details(enacting, workers=workers, refresh_cached=True, holds=holds, held=held_before | late)
                check_cached, check_fetched, check_errors = map(
                    sum, zip((check_cached, check_fetched, check_errors), counter.snapshot()))
            enactments = requested - _known_repeals(enacting, holds)
            # A record of a held revision does not prove a repeal. The history list of this run must have it.
            removed = {identity for identity, repeals in full_lists.ending_repeals(rows, versions, enactments).items()
                       if repeals <= listed and identity not in current_ids}
            if removed:
                absent = full_lists.absent_ids(fetch_all_current, removed)
                complete = absent is not None
                removed = absent or set()
            exempt = held_before | set(_current_serials(pending))
            excluded, allowed, limited = _limit_changes(
                rows, published, date_range, removed, exempt, max_late, max_repeals, fallback=fallback, enactments=enactments)
            import_serials = [serial for serial in import_serials if serial not in excluded]
        import_serial_set = set(import_serials)
        fetch_entries = [
            entry
            for entry in entries
            if (str(entry.get("자치법규일련번호", "")) or str(entry.get("자치법규ID", ""))) in import_serial_set
        ]
        late = _late_serials(fetch_entries + enacting, date_range, held_before) if commit else set()
        fetch_counter = fetch_details([entry for entry in fetch_entries if entry.get("자치법규일련번호") not in requested],
                                      workers=workers, refresh_cached=commit, holds=holds, held=held_before | late)
    finally:
        holds, overflow = _stop_for_many_errors(holds, late)
        # The limits can exclude an early row, but its failure must stay in the record. A row without a failure must not,
        # because a recorded row is exempt from the limits.
        in_run = {row.get("자치법규일련번호") for row in fetch_entries}
        hold_rows = fetch_entries + [row for row in enacting if row["자치법규일련번호"] in holds.keys() - in_run]
        # Also keep the held revisions when the fetch stops with an exception.
        older = _older_than_publication([entry for entry in hold_rows
                                         if holds.get(serial := entry.get("자치법규일련번호")) == "HTTP 404"
                                         # The publication itself decides about a revision with a detail.
                                         and cache.get_detail(serial, historical=True) is None], published) if commit else set()
        holds = {serial: reason for serial, reason in holds.items() if serial not in older}
        recordable = [row for row in hold_rows if row.get("자치법규일련번호") not in overflow]
        withheld = _hold_failures(recordable, holds, commit=commit) | older
    cached, fetched, fetch_errors = fetch_counter.snapshot()
    cached += check_cached
    fetched += check_fetched
    fetch_errors += len(overflow) + check_errors
    deferred = _deferred_serials(import_serials) if commit and not fetch_errors else set()
    unavailable = {serial for serial in import_serial_set & cache.load_no_result_serials()
                   if cache.get_detail(serial, historical=True) is None}
    selected_serials = [serial for serial in import_serials if serial not in deferred | unavailable | withheld] if not fetch_errors else []
    late_older: set[str] = set()
    if commit:
        chosen = late & set(selected_serials)
        late_older = _late_and_older([entry for entry in fetch_entries if entry.get("자치법규일련번호") in chosen], published)
        withheld |= late_older
        selected_serials = [serial for serial in selected_serials if serial not in withheld]

    def check_rendered(rendered: list[dict], failed: set[str]) -> list[dict]:
        if not compared:
            newer = _newer([entry["metadata"] for entry in rendered], published)
            waiting_names = {fields["자치법규일련번호"] for fields in newer}
            candidates = [entry for entry in rendered if entry["serial"] in waiting_names]
            if renamed := _renamed(candidates, published, repo):
                limited["renamed_held"] = len(renamed)
                rejected = {entry["serial"] for entry in candidates if entry["identity"] in renamed}
                withheld.update(rejected)
                rendered = [entry for entry in rendered if entry["serial"] not in rejected]
                failed = failed | renamed
                logger.error("Hold %s ordinances with a new name until a run without filters gets the full lists: ID=%s. "
                             "See \"원천이 ID를 바꾼 판\" in ordinances/README.md.", len(renamed), _first(sorted(renamed)))
        blocked = failed | {row["자치법규ID"] for row in fetch_entries if row.get("자치법규일련번호") in holds}
        expected = {identity: group for identity, group in allowed.items() if identity not in blocked}
        changed = _changed_repeals(rendered, published, expected)
        if changed:
            rejected = {row["자치법규일련번호"] for row in fetch_entries if row["자치법규ID"] in changed}
            limited["repeals_changed"] = len(rejected)
            withheld.update(rejected)
        return [entry for entry in rendered if entry["identity"] not in changed]

    storage_excluded, unreadable = set(), set()
    if attachment_preparation is not None:
        for serial in selected_serials:
            raw = cache.get_detail(serial, historical=True)
            if raw:
                try:
                    require_storage_type(parse_revision(raw, serial)["metadata"])
                except UnsupportedOrdinanceType:
                    storage_excluded.add(serial)
                except Exception:  # The import reads the detail with the same function and reports the error (#291).
                    unreadable.add(serial)
        prepared = [f"history/{serial}" for serial in selected_serials if serial not in storage_excluded | unreadable]
        attachment_failures = prepare_attachments(ATTACHMENT_CORPUS, prepared, attachment_preparation)
    import_stats = import_from_cache(
        repo,
        limit=None,
        commit=commit,
        serials=selected_serials,
        skip_dedup=False,
        **({"documents": published.documents, "uncommitted": published.uncommitted, "check_rendered": check_rendered,
            "listed": {row["자치법규일련번호"]: _document_key(row) for row in fetch_entries if row.get("자치법규일련번호")}}
           if commit and selected_serials else {}),
    )
    refused = set(import_stats.pop("older", ()))
    import_stats["errors"] -= len(refused)
    older |= refused
    behind = set(import_stats.pop("waiting", ()))  # They are newer than a failed revision (#262).
    withheld |= behind
    older |= too_old
    for entry in fetch_entries + [row for row in missing_repeals if row["자치법규일련번호"] in too_old]:
        if entry.get("자치법규일련번호") in older:
            logger.warning("Drop ordinance ID=%s MST=%s: a newer revision is published. Only a rebuild can add this revision.",
                           entry["자치법규ID"], entry["자치법규일련번호"])
    if older and complete_run:
        cache.save_held_revisions([row for row in cache.load_held_revisions() if row["자치법규일련번호"] not in older])
    dropped = [serial for serial in older if not detail_failure_allowlist.is_listed(serial)]
    stats = {
        "cached": cached,
        "fetched": fetched,
        "fetch_errors": fetch_errors,
        "deferred": len(deferred),
        "unresolved": len(unresolved),
        # Not in fetch_errors, because a fetch error stops the publication of all ordinances.
        "list_errors": (not complete) + len(held),
        **({"held": len(holds) + len(waiting)} if holds or waiting else {}),
        **({"dropped": len(dropped)} if dropped else {}),
        **limited,
        **moved_counts,  # "moved" does not fail the run.
        **({"late_older": len(late_older)} if late_older else {}),  # This does not fail the run.
        **({"waiting": len(behind)} if behind else {}),
        **import_stats,
    }
    if commit:
        committed_serials, _ = _committed_metadata(repo)
        unavailable = {serial for serial in import_serial_set & cache.load_no_result_serials()
                       if cache.get_detail(serial, historical=True) is None}
        missing = import_serial_set - committed_serials - unavailable - deferred - storage_excluded - withheld - older
        stats["missing"] = len(missing)
        if missing:
            logger.error("Selected ordinance revisions are missing from HEAD: %s", ", ".join(sorted(missing)))
    logger.info("ordinance update done: %s", stats)
    if attachment_preparation is not None:
        log_attachment_failures(ATTACHMENT_CORPUS, attachment_failures)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and import ordinances")
    parser.add_argument("--repo", type=Path, default=ORDINANCE_REPO)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--type", dest="types", action="append", help="자치법규종류. Repeatable.")
    parser.add_argument("--org", default="", help="Optional law.go.kr 광역 org code")
    parser.add_argument("--sborg", default="", help="Optional law.go.kr 기초 sborg code")
    parser.add_argument("--days", type=int, default=14, help="Look back this many days for daily updates")
    parser.add_argument("--max-late", type=int, default=MAX_LATE,
                        help="Hold the late ordinances when more than this many revisions are from before the --days period")
    parser.add_argument("--max-repeals", type=int, default=MAX_REPEALS,
                        help="Hold the repeals when they remove more than this many ordinances. 0 holds each repeal.")
    add_preparation_arguments(parser)
    args = parser.parse_args()
    attachment_preparation = apply_preparation_arguments(args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stats = run(
        repo=args.repo,
        limit=args.limit,
        workers=args.workers,
        commit=args.commit,
        types=args.types,
        org=args.org,
        sborg=args.sborg,
        days=args.days,
        max_late=args.max_late,
        max_repeals=args.max_repeals,
        attachment_preparation=attachment_preparation,
    )
    report_partial_fetch("Ordinances", stats)
    failed = stats["errors"] or stats["fetch_errors"] or stats.get("missing", 0)
    names = ("list_errors", "held", "dropped")
    limited = {name: stats[name] for name in ("late_limited", "repeals_limited", "repeals_changed", "waiting", "moved_held", "renamed_held") if name in stats}
    if failed or limited or any(stats.get(name, 0) for name in names):
        counts = {name: stats.get(name, 0) for name in ("errors", "missing", "fetch_errors", *names)} | limited
        message = "Ordinance update failed: " + ", ".join(f"{name}={count}" for name, count in counts.items())
        if failed:
            raise SystemExit(message)
        # The run published each ordinance that it could check (#215).
        logger.error("%s. The other ordinances are published.", message)
        raise SystemExit(INCOMPLETE_EXIT_CODE)


if __name__ == "__main__":
    main()
