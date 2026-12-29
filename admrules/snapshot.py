"""Current API selection, separate from publication-ordered revision history."""

from contextvars import copy_context
import json
import logging
import os
import subprocess
from collections.abc import Callable, Iterable, Set
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from core.atomic_io import atomic_write_text

from . import cache
from .api_client import Hold, NoResultError, SourceChanged
from .config import CONTENT_SOURCES
from .converter import admrule_identity, format_date, is_repeal_revision, reset_path_registry

if TYPE_CHECKING:
    from .source_run import Detail

SNAPSHOT_NAME = "current_snapshot.json"
# One page of the current list has 100 rows. The loss of one page must stop a daily update.
ABSENT_RULE_LIMIT = 100
REASSIGNED = "live_detail_identity_reassigned"  # The source moved the current revision of a rule to another ID.
logger = logging.getLogger(__name__)


def write_current_snapshot(entries: list[dict], history_entries: list[dict] | None = None, *, repo: Path | None = None,
                           workers: int = 1,
                           unresolved_history: list[dict] | None = None,
                           read_history: Callable[[Set[str], set[date | None]], list[dict]] | None = None) -> dict:
    """Publish a complete source selection only after all selected XML is available.

    Give ``read_history`` when ``history_entries`` is not the complete history list. It gets the serials
    without a live detail and their issue dates. It returns the rows that the history list has.
    """
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import _current_documents, _document_key, metadata_from_raw
    from .source_run import active, checked_metadata, read_detail, read_metadata

    observed_on = datetime.now(ZoneInfo("Asia/Seoul")).date()
    previous = load_current_snapshot()
    run = active.get()
    current_ids = {entry.get("행정규칙ID") for entry in entries if entry.get("현행연혁구분") == "현행"}
    if run:
        # A held rule keeps its document. No step below may use an answer about it (#190).
        entries = [entry for entry in entries if not run.is_held(entry)]
    rules = {}
    selected_dates = {}
    changed_metadata = set()
    seen = set()
    excluded = []
    conflicts = []
    grouped = {}
    for entry in entries:
        if entry.get("현행연혁구분") != "현행":
            continue
        identity, serial = entry.get("행정규칙ID", ""), entry.get("행정규칙일련번호", "")
        if not identity or not serial or not serial.isascii() or not serial.isdecimal():
            raise RuntimeError(f"Invalid or duplicate current rule identity: {identity}")
        candidates = grouped.setdefault(identity, {})
        if serial in candidates:
            raise RuntimeError(f"Invalid or duplicate current rule identity: {identity}")
        candidates[serial] = entry

    listed_repeal_ids = {entry.get("행정규칙ID") for entry in chain(entries, history_entries or ()) if _listed_repeal(entry)}
    for identity, candidates in grouped.items():
        seen.add(identity)
        if len(candidates) > 1:
            current = []
            details = {serial: metadata_from_raw(get_admrule_detail(serial, refresh=True)) for serial in candidates}
            for serial, metadata in details.items():
                if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
                    raise Hold(f"Current admrule identity mismatch: {identity}/{serial}", {identity, admrule_identity(metadata)}, details)
                status = metadata.get("현행여부")
                if status not in {"Y", "N"}:
                    raise RuntimeError(f"Unknown current admrule status: {identity}/{serial}")
                if status == "Y":
                    current.append(serial)
            if len(current) != 1:
                raise Hold(f"Ambiguous current admrule identity: {identity}: current={current}", {identity}, details)
            serial = current[0]
            conflicts.append({"id": identity, "serial": serial, "reason": "duplicate_current_list_identity",
                              "candidate_serials": sorted(candidates)})
            logger.warning("Current list repeats admrule %s across %s revisions; live detail selects %s",
                           identity, len(candidates), serial)
        else:
            serial = next(iter(candidates))
        entry = candidates[serial]
        if _listed_repeal(entry):
            excluded.append({"id": identity, "serial": serial, "reason": "repeal"})
            continue
        detail = read_detail(serial)
        if detail is None:
            raise SourceChanged(f"Missing current admrule detail: {identity}/{serial}")
        metadata = detail.metadata
        # A daily update needs the present issue date for the order of the repeals below. The cached one can be old.
        # Without the same date in the list and in the detail, that order is unknown.
        listed_on = run and _source_date(entry, "발령일자")
        if (admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial
                or listed_on and listed_on != _source_date(metadata, "발령일자")):
            raw = get_admrule_detail(serial, refresh=True)
            metadata = metadata_from_raw(raw)
            if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
                raise Hold(f"Current admrule identity mismatch: {identity}/{serial}", {identity, admrule_identity(metadata)}, {serial})
            if listed_on and identity in listed_repeal_ids and listed_on != _source_date(metadata, "발령일자"):
                raise Hold(f"Current admrule issue date changed: {identity}/{serial}", {identity}, {serial})
        # For a joint rule, the list has the numbers of all ministries and the detail has only the first.
        if (any(entry.get(key) and str(entry[key]).strip() != metadata[key].strip() for key in ("행정규칙명", "발령일자", "시행일자"))
                or entry.get("발령번호") and _first_number(entry["발령번호"]) != _first_number(metadata["발령번호"])):
            changed_metadata.add(identity)
        rules[identity] = serial
        selected_dates[identity] = _source_date(metadata, "발령일자")

    # Review newer revisions even when the current list already contains this ID.
    later = {}
    issue_dates = {}

    def remember_issue_date(entry: dict) -> None:
        # A published document shows a date before 1970 as 1970-01-01. It also keeps the original date.
        issued = _source_date(entry, "발령일자원문" if entry.get("발령일자원문") else "발령일자")
        issue_dates.setdefault(str(entry.get("행정규칙일련번호", "")), set()).add(issued)

    def consider_later(identity: str, entry: dict) -> None:
        selected_on = selected_dates.get(identity)
        serial = str(entry.get("행정규칙일련번호", ""))
        if (selected_on and serial.isascii() and serial.isdecimal()
                and serial not in grouped[identity] and not _listed_repeal(entry)
                and _is_later_revision(entry, selected_on, observed_on)):
            remember_issue_date(entry)
            later.setdefault(identity, set()).add(serial)

    documents, unlisted = {}, {}
    if repo is not None:
        for identity, path, metadata in _current_documents(repo):
            if identity not in current_ids:
                unlisted[identity] = metadata
            if run and identity in run.held_ids:
                continue
            documents[identity] = (path, metadata)
            consider_later(identity, metadata)

    # A missing search row is not proof of repeal. Recheck candidate details.
    latest = {}

    def version(entry: dict) -> tuple:
        # An amendment that is not in force yet cannot end the revision before it.
        effective = _source_date(entry, "시행일자")
        in_force = _listed_repeal(entry) or effective is None or effective <= observed_on
        return in_force, str(entry.get("발령일자", "")).replace("-", "").replace(".", ""), int(entry["행정규칙일련번호"])

    if history_entries is None:
        candidates = (read_metadata(serial) for serial in cache.list_cached_serials())
    else:
        candidates = history_entries
        if previous:
            # A failed collection can leave the detail with a different ID in the cache.
            # Keep the ID of the last accepted selection.
            recheck = {(identity, serial) for identity, serial in previous["rules"].items()
                       if serial != rules.get(identity)}
            recheck.update((entry["id"], entry["serial"]) for entry in previous.get("excluded", [])
                           if entry.get("reason") == "live_detail_no_result")
            candidates = candidates + [{**detail.metadata, "행정규칙ID": identity}
                                       for identity, serial in sorted(recheck) if (detail := read_detail(serial))]
        else:
            listed = {entry.get("행정규칙일련번호") for entry in history_entries}
            candidates = candidates + [read_metadata(serial)
                                       for serial in cache.list_cached_serials() if serial not in listed]
    for entry in candidates:
        identity = admrule_identity(entry)
        serial = entry.get("행정규칙일련번호", "")
        if not identity or not serial or run and run.is_held(entry):
            continue
        if identity in seen:
            consider_later(identity, entry)
            continue
        remember_issue_date(entry)
        key = version(entry)
        if identity not in latest or key > latest[identity][0]:
            latest[identity] = (key, serial)
    # Keep the record of a moved revision until its old ID is current again. An earlier revision under the old ID can
    # still have the status Y, but it did not become current again (#239).
    for record in (previous or {}).get("excluded", []):
        identity, serial = record["id"], record["serial"]
        if (record["reason"] != REASSIGNED or identity in seen or run and identity in run.held_ids
                or (detail := read_detail(serial)) is None):
            continue
        _, document = documents.get(identity, (None, None))
        if document and _document_key(document)[1] < _document_key(detail.metadata)[1]:
            # The tree never had the moved revision under the old ID. The usual checks decide about the earlier document.
            remember_issue_date(document)
            latest.setdefault(identity, (version(document), str(document["행정규칙일련번호"])))
            continue
        moved = version(detail.metadata)
        key, candidate = latest.get(identity, (None, None))
        if (live_identity := admrule_identity(detail.metadata)) == identity:  # The source moved it back.
            if key is None or moved > key:
                remember_issue_date(detail.metadata)
                latest[identity] = (moved, serial)
        elif candidate != serial:  # Else, the lists show it under the old ID again. Its live detail decides.
            excluded.append(record | {"live_id": live_identity})
            if key and key[1:] < moved[1:]:
                del latest[identity]
                logger.warning("Admrule %s/%s does not become current: the source moved the later revision %s to ID %s",
                               identity, candidate, serial, live_identity)

    # The current list can show an effective repeal together with the revision that it repeals.
    repeals = {}
    for entry in chain(entries, history_entries or ()):
        identity = entry.get("행정규칙ID")
        selected_on = selected_dates.get(identity)
        if not selected_on or not _listed_repeal(entry):
            continue
        serial = entry.get("행정규칙일련번호", "")
        issued, effective, *_ = facts = _repeal_facts(entry)
        if (serial.isascii() and serial.isdecimal() and serial not in grouped[identity]
                and issued and selected_on < issued <= observed_on
                and effective and effective <= observed_on):
            later.setdefault(identity, set()).add(serial)
            if repeals.setdefault(identity, {}).setdefault(serial, facts) != facts:
                raise SourceChanged(f"The lists show different admrule repeals: {identity}/{serial}")

    # The current list omits these rules, and the cached detail does not explain it.
    absent = []
    for identity, (_, serial) in sorted(latest.items()):
        detail = read_detail(serial)
        if detail is None:
            continue
        metadata = detail.metadata
        if admrule_identity(metadata) == identity and (metadata.get("현행여부") != "Y" or is_repeal_revision(metadata)):
            continue
        absent.append((identity, serial))
    if run:
        # The previous selection confirmed the absence of a supplemental rule, and of an excluded rule that it does not have.
        # A held rule was already absent or unclear.
        known = {entry["id"] for entry in (previous or {}).get("supplemental", [])}
        known |= {entry["id"] for entry in (previous or {}).get("excluded", [])} - (previous or {}).get("rules", {}).keys()
        known |= {identity for item in (previous or {}).get("held", []) for identity in item["ids"]}
        unlisted = {identity: fields for identity, fields in unlisted.items() if identity not in known}
        from core.publication import publication_state
        published = publication_state(repo).repeals
        listed_repeals = {}
        for entry in chain(entries, history_entries or ()):
            if entry.get("행정규칙ID") in unlisted and _listed_repeal(entry):
                listed_repeals.setdefault(entry["행정규칙ID"], []).append(entry)
        # For one repeal, max() takes the first item. The list can have a newer date than the cached detail.
        check_absent_rules(sum(
            ending_repeal(fields, listed_repeals.get(identity, []) + repeal_details(published.get(identity, {})), observed_on) is None
            for identity, fields in unlisted.items()))

    for identity, serials in sorted(later.items()):
        listed_serial = rules[identity]
        selected = _resolve_later_revisions(
            identity, listed_serial, serials, selected_dates[identity], observed_on, excluded,
            single_listing=len(grouped[identity]) == 1, repeals=repeals.get(identity, {}),
        )
        if selected is None:
            del rules[identity]
            continue
        rules[identity] = selected
        if selected != listed_serial:
            conflicts.append({"id": identity, "serial": rules[identity], "listed_serial": listed_serial,
                              "reason": "older_current_list_revision"})
            logger.warning("Current list selects older admrule %s/%s; live detail confirms %s",
                           identity, listed_serial, rules[identity])
    if not rules and not (run and any(item["rules"] for item in run.holds)):
        raise RuntimeError("Empty current admrule selection")

    supplemental = []
    for identity, serial in absent:
        try:
            raw = get_admrule_detail(serial, refresh=True)
        except NoResultError:
            excluded.append({"id": identity, "serial": serial, "reason": "live_detail_no_result"})
            logger.warning("Current list omits admrule %s/%s and live detail has no result. The pipeline preserves cached history.", identity, serial)
            continue
        metadata = checked_metadata(raw)
        live_identity = admrule_identity(metadata)
        if live_identity != identity and metadata["행정규칙일련번호"] == serial:
            selected = rules.get(live_identity)
            status = metadata.get("현행여부")
            if selected and (status == "Y" and selected == serial or status == "N" and selected != serial):
                excluded.append({"id": identity, "serial": serial, "reason": REASSIGNED,
                                 "live_id": live_identity})
                continue
        if live_identity != identity or metadata["행정규칙일련번호"] != serial:
            raise Hold(f"Supplemental admrule identity mismatch: {identity}/{serial}", {identity, live_identity}, {serial})
        if metadata.get("현행여부") == "Y" and not is_repeal_revision(metadata):
            rules[identity] = serial
            supplemental.append({"id": identity, "serial": serial, "reason": "live_detail_current_but_absent_from_current_list"})
        else:
            excluded.append({"id": identity, "serial": serial, "reason": "live_detail_non_current"})
    # A missing detail excludes a revision only if both lists omit it. The daily window does not have an
    # older revision, so read the history list of its issue date.
    missing = {item["serial"] for item in excluded if item["reason"] == "live_detail_no_result"}
    if missing:
        listed = {row["행정규칙일련번호"] for row in chain(entries, history_entries or ())}
        if read_history is not None and missing.isdisjoint(listed):
            dates = set().union(*(issue_dates[serial] for serial in missing))
            listed |= {row["행정규칙일련번호"] for row in read_history(missing, dates)}
        if disputed := missing & listed:
            raise NoResultError(f"Missing live details still listed: {sorted(disputed)}",
                                {serial: issue_dates[serial] for serial in disputed})
    required = set(previous.get("required_body_ids", [])) & rules.keys() if previous else set()
    refreshed = 0
    if repo is not None:
        checked = later.keys() | {entry["id"] for entry in supplemental}
        refreshed = _refresh_changed_details(rules, repo, documents, required, workers, checked, changed_metadata)
    for identity, serial in rules.items():
        detail = _selected_detail(identity, serial)
        if detail.metadata.get("현행여부") == "N":
            conflicts.append({"id": identity, "serial": serial, "reason": "current_list_detail_disagreement"})
        if detail.has_content:
            required.add(identity)
        elif identity in required:
            raise RuntimeError(f"Current admrule body regression: {identity}/{serial}")
    records = {key: (previous or {}).get(key, []) for key in ("held", "released")}  # Only a daily update can change them.
    if run:
        records["held"], records["released"] = run.held_state(previous or {}, observed_on.isoformat())
        for item in run.holds:
            rules.update(item["rules"])
            required |= item["bodies"]
        # The next update must check the same withdrawn revisions again.
        excluded += [entry for entry in (previous or {}).get("excluded", []) if entry["id"] in run.held_ids]
    snapshot = {"schema_version": 1, "observed_on": observed_on.isoformat(),
                "rules": rules, "excluded": excluded, "supplemental": supplemental, "conflicts": conflicts,
                "required_body_ids": sorted(required), "refreshed_details": refreshed}
    # Only a daily update requests the parts of the cycle (#192). Its last day can differ from the day of this snapshot.
    # A snapshot from before #192 has only its own day. Keep that day, so that the first part is not lost.
    if cycled_on := run and run.cycled_on or previous and (previous.get("cycled_on") or previous.get("observed_on")):
        snapshot["cycled_on"] = cycled_on
    if unresolved_history is None:
        # Only a full fetch can add an entry. A daily update keeps the entries that still have no detail.
        unresolved_history = [item for item in (previous or {}).get("unresolved_history", [])
                              if cache.get_detail(item["serial"]) is None]
    if unresolved_history:
        snapshot["unresolved_history"] = unresolved_history
    snapshot.update((key, value) for key, value in records.items() if value)
    cache.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    destination = cache.CACHE_DIR / SNAPSHOT_NAME
    if run:
        run.directory.mkdir(parents=True, exist_ok=True)
        destination = run.directory / SNAPSHOT_NAME
        run.snapshot = destination
    atomic_write_text(destination, json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
    return snapshot


def _first_number(value: object) -> str:
    return str(value).split(",")[0].strip()


def check_absent_rules(count: int) -> None:
    """Stop before the detail requests if too many rules left the current list without a repeal."""
    if count >= ABSENT_RULE_LIMIT:
        raise RuntimeError(f"Too many administrative rules left the current list: count={count} limit={ABSENT_RULE_LIMIT}. "
                           "The list can be incomplete")


def _source_date(metadata: dict, field: str) -> date | None:
    try:
        return date.fromisoformat(format_date(metadata.get(field, "")))
    except ValueError:
        return None


def _listed_repeal(entry: dict) -> bool:
    """Read the kind from a list row, a detail or a published document."""
    return is_repeal_revision({"제개정구분": entry.get("제개정구분명", entry.get("제개정구분", "")),
                               "제개정구분코드": entry.get("제개정구분코드", "")})


def _repeal_facts(entry: dict) -> tuple:
    """Return the dates and the kind of a repeal, from a list row or a detail."""
    return (_source_date(entry, "발령일자"), _source_date(entry, "시행일자"),
            entry.get("제개정구분명", entry.get("제개정구분", "")), entry.get("제개정구분코드", ""))


def _is_later_revision(metadata: dict, selected_on: date, observed_on: date) -> bool:
    # A published document has 1970-01-01 for an earlier date, and keeps the source date in another field.
    issued = _source_date(metadata, "발령일자원문") or _source_date(metadata, "발령일자")
    effective = _source_date(metadata, "시행일자")
    return (issued is not None and selected_on < issued <= observed_on
            and (effective is None or effective <= observed_on)
            and not is_repeal_revision(metadata))


def _resolve_later_revisions(identity: str, listed: str, candidates: set[str], selected_on: date,
                             observed_on: date, excluded: list[dict], *,
                             single_listing: bool, repeals: dict[str, tuple]) -> str | None:
    """Return the current serial from the live details, or None if a listed repeal ends the rule."""
    from .api_client import NoResultError, get_admrule_detail
    from .import_admrules import metadata_from_raw

    current = []
    unavailable = 0
    identities, answered = {identity}, set()
    unclear = ""  # The first disagreement. The loop still reads each answer, because a wrong one must stop the update.
    for serial in [listed, *sorted(candidates)]:
        try:
            raw = get_admrule_detail(serial, refresh=True)
        except NoResultError:
            if serial == listed or serial in repeals:
                raise
            unavailable += 1
            excluded.append({"id": identity, "serial": serial, "reason": "live_detail_no_result"})
            logger.warning("Newer admrule %s/%s has no live detail; retaining cached history", identity, serial)
            continue
        metadata = metadata_from_raw(raw)
        answered.add(serial)
        if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
            identities.add(admrule_identity(metadata))
            unclear = unclear or f"Current admrule identity mismatch: {identity}/{serial}"
        status = metadata.get("현행여부")
        if status not in {"Y", "N"}:
            raise SourceChanged(f"Current admrule revision conflict: {identity}/{serial}: unknown live status")
        if serial == listed and is_repeal_revision(metadata):
            unclear = unclear or f"Current admrule revision conflict: {identity}/{serial}: listed detail is a repeal"
        if serial == listed and repeals and (issued := _source_date(metadata, "발령일자")) != selected_on:
            unclear = unclear or f"Current admrule issue date changed: {identity}/{serial}"
            if not issued:
                raise SourceChanged(unclear)
        if serial in repeals:
            if (facts := _repeal_facts(metadata)) != repeals[serial]:
                unclear = unclear or f"Admrule repeal differs from listing: {identity}/{serial}"
                if not facts[0] or not facts[1]:
                    raise SourceChanged(unclear)
            # The loop reads the listed revision first. Keep it if its live status is Y.
            if not unclear and single_listing and len(candidates) == 1 and not current and status == "N":
                excluded.append({"id": identity, "serial": serial, "listed_serial": listed, "reason": "repeal"})
                return None
        if status == "Y" and (serial == listed or _is_later_revision(metadata, selected_on, observed_on)):
            current.append(serial)
    # Withdrawn revisions cannot reject the only listed revision. A later detail that says N still can.
    if not unclear and single_listing and not current and unavailable == len(candidates):
        logger.warning("Using sole current listing %s/%s despite detail N; all newer details returned no result",
                       identity, listed)
        return listed
    if unclear or len(current) != 1:
        unclear = unclear or f"Current admrule revision conflict: {identity}: listed={listed}, live current={current}"
        raise SourceChanged(unclear) if unavailable else Hold(unclear, identities, answered)
    return current[0]


def _refresh_changed_details(rules: dict, repo: Path, documents: dict[str, tuple[str, dict]], required: set[str],
                             workers: int, checked: Set[str], changed_metadata: Set[str]) -> int:
    from .api_client import get_admrule_detail
    from .source_run import CurrentDocuments, active
    from .validate import _frontmatter_and_body

    changed = []
    current = CurrentDocuments(repo)
    for identity, serial in rules.items():
        detail = _selected_detail(identity, serial)
        path, fields = documents.get(identity, (None, {}))
        refreshed = identity in checked or identity in changed_metadata
        same = not refreshed and current.has(path, detail)
        if path is not None and not same and _frontmatter_and_body(current.text(path))[2]:
            raise RuntimeError(f"Invalid published admrule: {identity}")
        if fields.get("본문출처") in CONTENT_SOURCES:
            required.add(identity)
        if identity not in checked and not same:
            changed.append((identity, serial))

    def refresh(item):
        identity, serial = item
        get_admrule_detail(serial, refresh=True)
        if not _selected_detail(identity, serial).has_content and identity in required:
            raise RuntimeError(f"Current admrule body regression: {identity}/{serial}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(copy_context().run, refresh, item) for item in changed]
        errors = [error for future in futures if (error := future.exception())]
    if active.get() is not None:
        # A new collection of a daily update can cover a failed request, and must find each missing revision (#272).
        failures = [error for error in errors if not isinstance(error, SourceChanged)]
        missing = {serial: dates for error in errors if isinstance(error, NoResultError) for serial, dates in error.serials.items()}
        if missing and not failures:
            raise NoResultError(f"no admrule detail for ID={','.join(sorted(missing))}", missing)
        errors = failures or errors
    # A hold can cover the rule of a failed request. The failure must still stop the update.
    for error in sorted(errors, key=lambda error: isinstance(error, Hold)):
        raise error
    return len(changed)


def load_current_snapshot() -> dict | None:
    from .source_run import active
    run = active.get()
    path = run.snapshot if run and run.snapshot is not None else cache.CACHE_DIR / SNAPSHOT_NAME
    if not path.exists():
        return None
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(snapshot, dict) or type(snapshot.get("schema_version")) is not int
            or snapshot["schema_version"] != 1 or not isinstance(snapshot.get("rules"), dict)
            or not snapshot["rules"]):
        raise RuntimeError("Invalid current admrule snapshot")
    observed_on = snapshot.get("observed_on", "")
    if not isinstance(observed_on, str) or datetime.strptime(observed_on, "%Y-%m-%d").date().isoformat() != observed_on:
        raise RuntimeError("Invalid snapshot date")
    if any(not isinstance(serial, str) or not serial.isascii() or not serial.isdecimal() for serial in snapshot["rules"].values()):
        raise RuntimeError("Invalid current admrule serial")
    required = snapshot.get("required_body_ids", [])
    if not isinstance(required, list) or any(not isinstance(identity, str) or identity not in snapshot["rules"] for identity in required):
        raise RuntimeError("Invalid required admrule body identities")
    return snapshot


def _selected_detail(identity: str, serial: str, *, body_required: bool = False) -> "Detail":
    from .source_run import read_detail

    detail = read_detail(serial)
    if detail is None:
        raise RuntimeError(f"Missing snapshot detail: {identity}/{serial}")
    metadata = detail.metadata
    if admrule_identity(metadata) != identity or metadata["행정규칙일련번호"] != serial:
        raise Hold(f"Snapshot identity mismatch: {identity}/{serial}", {identity, admrule_identity(metadata)}, {serial})
    if body_required and not detail.has_content:
        raise RuntimeError(f"Current admrule body regression: {identity}/{serial}")
    return detail


def validate_snapshot_inputs(*, require_snapshot: bool = False) -> None:
    snapshot = load_current_snapshot()
    if snapshot is None and require_snapshot:
        raise RuntimeError("Full Git rebuild requires current_snapshot.json; run admrules.fetch_cache first")
    if snapshot:
        required = set(snapshot.get("required_body_ids", []))
        for identity, serial in snapshot["rules"].items():
            _selected_detail(identity, serial, body_required=identity in required)


def _snapshot_changes(repo: Path, snapshot: dict) -> tuple[list[str], dict[str, str]]:
    from .import_admrules import _current_documents, reserve_publication_paths, publication_path
    from core.publication import publication_state
    from .source_run import CurrentDocuments

    reset_path_registry()
    verified_paths = reserve_publication_paths(repo, publication_state(repo).originals, selection=snapshot["rules"])
    desired = {}
    writes = {}
    current = CurrentDocuments(repo)
    required = set(snapshot.get("required_body_ids", []))
    for identity, serial in sorted(snapshot["rules"].items(), key=lambda item: item[1]):
        detail = _selected_detail(identity, serial, body_required=identity in required)
        desired[identity] = path = publication_path(detail.metadata, verified_paths)
        # A document with the body of this rule has the ID of this rule, so ``removals`` cannot have its path.
        if not current.has(path, detail):
            writes[path] = detail.render().decode("utf-8")
    removals = {path for identity, path, _ in _current_documents(repo) if desired.get(identity) != path}
    return sorted(removals), writes


class RebuildRequired(RuntimeError):
    """The candidate history does not reproduce the verified current tree."""


def require_current_snapshot(repo: Path, snapshot: dict) -> None:
    removals, writes = _snapshot_changes(repo, snapshot)
    if removals or writes:
        sample = sorted(set(removals) | writes.keys())[:5]
        raise RebuildRequired(f"Administrative rule rebuild required: {len(writes)} writes, "
                              f"{len(removals)} removals; sample={sample}")


def _original_blob(repo: Path, oid: bytes) -> bytes:
    result = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", oid.decode()], capture_output=True)
    if result.returncode:
        # The history of this repository named the blob, so a failed read is damage, not a different body.
        from core.process_status import exit_status
        from core.publication import PublicationReadError
        raise PublicationReadError(f"Cannot read original publication: git cat-file{exit_status(result.returncode)}")
    return result.stdout


def repeal_details(repeals: Iterable[str]) -> list[dict]:
    """Return the cached metadata of the published repeals that have a detail."""
    from .source_run import read_detail

    return [detail.metadata for serial in repeals if (detail := read_detail(serial))]


def ending_repeal(revision: dict, repeals: list[dict], observed_on: date) -> dict | None:
    """Return the newest repeal if it is newer than ``revision`` and its effective date is not in the future."""
    from .import_admrules import _document_key

    last = max(repeals, key=lambda fields: _document_key(fields)[1], default=None)
    effective = _source_date(last, "시행일자") if last else None
    if effective is None or effective > observed_on or _document_key(last)[1] <= _document_key(revision)[1]:
        return None
    return last


def repeal_in_force(revision: dict, repeals: dict[str, str], observed_on: date) -> bool:
    """Tell whether a published repeal ends ``revision``: it is newer and its effective date is not in the future.

    A repeal without a detail or an effective date counts as one, because it cannot show that the rule is current.
    """
    from .import_admrules import _document_key

    details = repeal_details(repeals)
    if len(details) != len(repeals):
        return True
    later = [metadata for metadata in details if _document_key(metadata)[1] > _document_key(revision)[1]]
    if not later:
        return False
    effective = _source_date(max(later, key=lambda metadata: _document_key(metadata)[1]), "시행일자")
    return effective is None or effective <= observed_on


def check_publishable(repo: Path, rules: dict, serials: list[str], observed_on: date) -> None:
    """Find a rule that the import would publish, and that the final check would then reject (#190).

    Hold it only if all dates of the comparison are known. Without them, the final check stops the update.
    """
    from core.publication import publication_state, revision_evidence
    from .import_admrules import _current_documents, _document_key
    from .source_run import active

    run, state = active.get(), publication_state(repo)
    evidence = revision_evidence(state)
    documents = {identity: fields for identity, _, fields in _current_documents(repo)}
    new = {}
    for serial in serials:
        if serial not in evidence and (detail := run.detail(serial)) and is_repeal_revision(detail.metadata):
            new.setdefault(admrule_identity(detail.metadata), {})[serial] = ""
    for identity, serial in rules.items():
        repeals = {**state.repeals.get(identity, {}), **new.get(identity, {})}
        if not repeals and (serial in evidence or identity not in documents):
            continue
        fields, document = _selected_detail(identity, serial).metadata, documents.get(identity)
        # A repeal that history already had did not remove the document that the rule still has.
        if repeals and (identity in new or document is None):
            details = repeal_details(repeals)
            if len(details) == len(repeals) and ending_repeal(fields, details, observed_on):
                raise Hold(f"the current list has a rule with a published repeal: {identity}", {identity},
                           {serial, *new.get(identity, {})}, retry=False)
        if (serial not in evidence and serial not in run.reregistered and document is not None
                and _document_key(document)[1] > _document_key(fields)[1] and _source_date(fields, "발령일자")
                and _source_date(document, "발령일자원문" if document.get("발령일자원문") else "발령일자")):
            raise Hold(f"the selected revision comes before the published document: {identity}/{serial}", {identity},
                       {serial}, retry=False)


def reconcile_published_selection(repo: Path, snapshot: dict) -> dict[str, int]:
    """Project only exact original publications into the verified current tree."""
    from core.publication import publication_state
    from .import_admrules import _current_documents, reserve_publication_paths, publication_path

    removals, writes = _snapshot_changes(repo, snapshot)
    if removals or writes:
        try:
            stored = load_current_snapshot()
            valid = stored == snapshot and stored is not None
        except (ValueError, TypeError, RuntimeError) as exc:
            raise RebuildRequired("Administrative rule rebuild required: invalid current selection") from exc
        if not valid:
            raise RebuildRequired("Administrative rule rebuild required: current selection is not stored")
    documents = list(_current_documents(repo))
    owners = {path: identity for identity, path, _ in documents}
    state = publication_state(repo)
    revisions = {identity: fields for identity, _, fields in documents}
    observed_on = date.fromisoformat(snapshot["observed_on"])
    from .source_run import CurrentDocuments, active, blob_id, resolved_path
    run = active.get()
    current = CurrentDocuments(repo)
    expected_absent = run.leaving if run else set()
    returning, repealed = set(), set()
    for identity in snapshot["rules"].keys() - revisions.keys():
        # The rule comes back to the current selection, or its first revision is now in force.
        revision = _selected_detail(identity, snapshot["rules"][identity]).metadata
        (repealed if repeal_in_force(revision, state.repeals.get(identity, {}), observed_on) else returning).add(identity)
    if repealed:
        raise RebuildRequired("Administrative rule rebuild required: "
                              f"the current list has a rule with a published repeal: {','.join(sorted(repealed)[:5])}")
    if different := (revisions.keys() ^ snapshot["rules"].keys()) - expected_absent - returning:
        raise RebuildRequired(f"Administrative rule rebuild required: current identity set differs: {','.join(sorted(different)[:5])}")
    reset_path_registry()
    verified_paths = reserve_publication_paths(repo, state.originals, selection=snapshot["rules"])
    required = set(snapshot.get("required_body_ids", []))
    verified = {}
    destinations = {}
    for identity, serial in sorted(snapshot["rules"].items(), key=lambda item: item[1]):
        detail = _selected_detail(identity, serial, body_required=identity in required)
        path = publication_path(detail.metadata, verified_paths)
        destinations[identity] = path
        originals = state.originals.get((identity, serial)) or (run.originals.get((identity, serial)) if run else None) or set()
        source_path = resolved_path((identity, serial), originals, detail)
        if source_path is not None:
            if source_path != path:
                raise RebuildRequired("Administrative rule source path changed")
            verified[path] = detail.blob
            continue
        if run and run.kept.get((identity, serial)) == (path, detail.blob) or (
                owners.get(path) == identity and current.has(path, detail)):
            verified[path] = detail.blob  # An earlier run published or corrected this document.
            continue
        if not originals:
            raise RebuildRequired("Administrative rule rebuild required: original publication is absent")
        if detail.blob not in [blob_id(_original_blob(repo, blob)) for _, blob in originals]:
            raise RebuildRequired("Administrative rule rebuild required: selected body differs from its original publication")
        verified[path] = detail.blob
    for identity, path in destinations.items():
        owner = owners.get(path)
        if owner is not None and owner != identity and (
                owner not in destinations or destinations[owner] == path):
            raise RebuildRequired("Administrative rule rebuild required: selected path has another owner")
    if any(verified.get(path) != blob_id(content.encode("utf-8")) for path, content in writes.items()):
        raise RebuildRequired("Administrative rule rebuild required: selection changed during rendering")
    stats = reconcile_current_snapshot(repo, commit=True, snapshot=snapshot, changes=(removals, writes))
    tree = subprocess.check_output(["git", "-C", str(repo), "ls-tree", "-r", "-z", "HEAD"])
    # Each record is "<mode> <type> <object>", then a tab and the path.
    records = [record.partition(b"\t") for record in tree.split(b"\0") if record.endswith("/본문.md".encode())]
    if {os.fsdecode(path): entry.split()[2] for entry, _, path in records} != verified:
        raise RebuildRequired("Administrative rule rebuild required: candidate differs from verified publication bytes")
    return stats


def _write_current_tree(repo: Path, removals: list[str], writes: dict[str, str]) -> None:
    for path in removals:
        (repo / path).unlink()
    for path, markdown in writes.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, markdown)


def commit_current_tree(repo: Path, removals: list[str], writes: dict[str, str], observed_on: str) -> bool:
    """Change the current tree in one commit without a revision marker. It is not a publication or a repeal."""
    from core.config import BOT_AUTHOR
    from core.git_engine import _LITERAL_PATHS, FOREGROUND_MAINTENANCE, historical_commit_env
    from core.publication import remember_commit, source_tip

    paths = sorted(set(removals) | writes.keys())
    if not paths:
        return False
    _write_current_tree(repo, removals, writes)
    previous = source_tip(repo)
    pathspec = b"".join(os.fsencode(path) + b"\0" for path in paths)
    git = ["git", "-C", str(repo)]
    options = ["--pathspec-from-file=-", "--pathspec-file-nul"]
    subprocess.run([*git, "add", "-A", *options], input=pathspec, check=True, env={**os.environ, **_LITERAL_PATHS})
    env = historical_commit_env(observed_on, author=BOT_AUTHOR)
    subprocess.run([*git, *FOREGROUND_MAINTENANCE, "commit", "-q", "--only", "-m", "build(admrules): 현행 트리 생성", *options],
                   input=pathspec, check=True, env={**os.environ, **_LITERAL_PATHS, **env})
    remember_commit(repo, previous, paths)  # Without this, the next check reads the complete history again.
    return True


def reconcile_current_snapshot(repo: Path, *, commit: bool = False, snapshot: dict | None = None,
                               changes: tuple[list[str], dict[str, str]] | None = None) -> dict[str, int]:
    """Materialize the verified current tree."""
    snapshot = load_current_snapshot() if snapshot is None else snapshot
    stats = {"snapshot_written": 0, "snapshot_deleted": 0, "snapshot_committed": 0}
    if snapshot is None:
        return stats
    removals, writes = _snapshot_changes(repo, snapshot) if changes is None else changes
    stats["snapshot_written"] = len(writes)
    stats["snapshot_deleted"] = len(removals)
    if commit:
        stats["snapshot_committed"] = int(commit_current_tree(repo, removals, writes, snapshot["observed_on"]))
    else:
        _write_current_tree(repo, removals, writes)
    return stats
