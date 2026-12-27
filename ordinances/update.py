"""Incremental ordinance update entrypoint."""

import argparse
import logging
import os
from collections.abc import Collection
from datetime import datetime, timedelta
from pathlib import Path

from core.attachments import PreparationOptions, add_preparation_arguments, apply_preparation_arguments, log_attachment_failures, prepare_attachments
from .attachments import CORPUS as ATTACHMENT_CORPUS
from core.git_engine import require_own_repository
from core.github_actions import report_partial_fetch

from . import cache, deferred_revisions, detail_failure_allowlist
from .config import CONCURRENT_WORKERS, ORDINANCE_REPO
from .converter import UnsupportedOrdinanceType, parse_ordinance_xml, require_storage_type
from .fetch_cache import fetch_all_current, fetch_details, fetch_history_for_entries
from .import_ordinances import _current_paths_by_identity, _document_key, _frontmatter_from_markdown, import_from_cache
from .git_engine import committed_metadata as _committed_metadata

logger = logging.getLogger(__name__)
INCOMPLETE_EXIT_CODE = 3  # daily-ordinance-update.yml pushes the commits of such a run, and then fails (#256).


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



def _add_held_rows(entries: list[dict], repo: Path, *, every: bool) -> tuple[list[dict], set[str]]:
    """Add the revisions that an earlier run held because of a 404. Also return their serials (#256).

    The search does not find them after the search period. A filtered run takes only its own ordinances.
    """
    rows = cache.load_held_revisions()
    if not rows:
        return entries, set()
    committed, _ = _committed_metadata(repo)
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


def _older_than_publication(rows: list[dict], repo: Path) -> set[str]:
    """Return the serials that the publication would refuse.

    Many old commits have no date line, so the date of the document decides, as in the publication.
    """
    if not rows:
        return set()
    newest = _committed_metadata(repo)[1]
    paths = _current_paths_by_identity(repo)
    older = set()
    for row in rows:
        identity, version = _document_key(row)
        if identity in paths:
            newest[identity] = _document_key(_frontmatter_from_markdown(repo / paths[identity][0]))[1]
        if newest.get(identity, version) > version:
            older.add(row["자치법규일련번호"])
    return older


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


def _import_serials(
    entries: list[dict], repo: Path, date_range: str, *, commit: bool, held: Collection[str] = (),
) -> list[str]:
    current_serials = _current_serials(entries)
    if not commit:
        return current_serials

    committed_serials, committed_identities = _committed_metadata(repo)
    serials = []
    for entry in entries:
        serial = str(entry.get("자치법규일련번호", "")) or str(entry.get("자치법규ID", ""))
        identity = str(entry.get("자치법규ID", ""))
        if not serial or serial in committed_serials or serial in serials:
            continue
        if identity not in committed_identities or serial in held or _within_date_range(entry, date_range):
            serials.append(serial)
    return serials


def _unselected_before_range(entries: list[dict], selected: Collection[str], date_range: str) -> list[dict]:
    """Return the listed revisions that only the start of the search period omits (#263).

    They can be older than the publication: the baseline has only one revision of each ordinance.
    """
    start = date_range.partition("~")[0]
    reviewed = deferred_revisions.load_entries()
    absent = cache.load_no_result_serials()
    return [
        entry for entry in entries
        if (serial := entry.get("자치법규일련번호")) and serial not in selected and serial not in reviewed
        and "" < _compact_date(entry.get("공포일자", "")) < start
        and not (serial in absent and cache.get_detail(serial, historical=True) is None)
    ]


def _report_late_revisions(
    omitted: list[dict], steps: list[tuple[str, tuple, tuple]], held: Collection[str], repo: Path,
) -> int:
    """Warn when this run passed an omitted revision, or while a hold still lets it in. Return the count (#263).

    The publication gives the versions of ``steps``. The next step of an ordinance starts at the end of this one,
    so a passed revision gives one warning.
    """
    passed = {}
    for identity, before, after in steps:
        if before:
            passed.setdefault(identity, []).append((before, after))
    late = [(entry, "A newer revision is now published. Only a rebuild can add this revision.") for entry in omitted
            if any(before < _document_key(entry)[1] < after for before, after in passed.get(entry["자치법규ID"], ()))]
    waiting = [entry for entry in omitted if entry["자치법규ID"] in held]
    older = _older_than_publication(waiting, repo)
    late += [(entry, "The ordinance is held. Before the hold ends, a run with more --days can still add this revision.")
             for entry in waiting if entry["자치법규일련번호"] not in older]
    for entry, advice in late:
        logger.warning("Late ordinance revision ID=%s MST=%s (%s, %s) is before the search period and is not published. %s",
                       entry["자치법규ID"], entry["자치법규일련번호"], entry.get("자치법규명", ""), entry["공포일자"], advice)
    if late:
        print(f"::warning title=Late ordinance revisions::{len(late)} revisions are before the search period and are not published. "
              "See \"Late ordinance revision\" in the log.")
    return len(late)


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
    attachment_preparation: PreparationOptions | None = None,
) -> dict[str, int]:
    if commit:
        require_own_repository(repo)
    date_range = _date_range(days)
    logger.info("searching ordinances in date range %s", date_range)
    current_entries, complete = fetch_all_current(types, org=org, sborg=sborg, max_entries=limit, date_range=date_range)
    entries, held = fetch_history_for_entries(current_entries, types) if current_entries else ([], set())
    if not entries:
        entries = current_entries
    complete_run = commit and limit is None and not (types or org or sborg)
    entries, held_before = _add_held_rows(entries, repo, every=complete_run) if commit else (entries, set())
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
        committed_serials, _ = _committed_metadata(repo)
        selected = set(_current_serials(entries))
        pending = [entry for serial, entry in deferred_revisions.load_entries().items()
                   if serial not in committed_serials and entry["자치법규ID"] not in held]
        entries = entries + [entry for entry in pending if entry["자치법규일련번호"] not in selected]
    import_serials = _import_serials(entries, repo, date_range, commit=commit, held=held_before)
    import_serials.extend(serial for serial in _current_serials(pending) if serial not in import_serials)
    import_serial_set = set(import_serials)
    fetch_entries = [
        entry
        for entry in entries
        if (str(entry.get("자치법규일련번호", "")) or str(entry.get("자치법규ID", ""))) in import_serial_set
    ]
    holds: dict[str, str] = {}
    try:
        fetch_counter = fetch_details(fetch_entries, workers=workers, refresh_cached=commit, holds=holds, held=held_before)
    finally:
        # Also keep the held revisions when the fetch stops with an exception.
        older = _older_than_publication([entry for entry in fetch_entries
                                         if holds.get(serial := entry.get("자치법규일련번호")) == "HTTP 404"
                                         # The publication itself decides about a revision with a detail.
                                         and cache.get_detail(serial, historical=True) is None], repo) if commit else set()
        holds = {serial: reason for serial, reason in holds.items() if serial not in older}
        withheld = _hold_failures(fetch_entries, holds, commit=commit) | older
    cached, fetched, fetch_errors = fetch_counter.snapshot()
    deferred = _deferred_serials(import_serials) if commit and not fetch_errors else set()
    unavailable = {serial for serial in import_serial_set & cache.load_no_result_serials()
                   if cache.get_detail(serial, historical=True) is None}
    selected_serials = [serial for serial in import_serials if serial not in deferred | unavailable | withheld] if not fetch_errors else []
    storage_excluded = set()
    if attachment_preparation is not None:
        for serial in selected_serials:
            raw = cache.get_detail(serial, historical=True)
            if raw:
                try:
                    require_storage_type(parse_ordinance_xml(raw)["metadata"])
                except UnsupportedOrdinanceType:
                    storage_excluded.add(serial)
        attachment_failures = prepare_attachments(ATTACHMENT_CORPUS, [f"history/{serial}" for serial in selected_serials if serial not in storage_excluded], attachment_preparation)
    steps: list[tuple[str, tuple, tuple]] = []
    import_stats = import_from_cache(
        repo,
        limit=None,
        commit=commit,
        serials=selected_serials,
        skip_dedup=False,
        steps=steps,
    )
    refused = set(import_stats.pop("older", ()))
    import_stats["errors"] -= len(refused)
    older |= refused
    for entry in fetch_entries:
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
        **({"held": len(holds)} if holds else {}),
        **({"dropped": len(dropped)} if dropped else {}),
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
        held_identities = {entry["자치법규ID"] for entry in fetch_entries if entry.get("자치법규일련번호") in holds}
        try:
            omitted = _unselected_before_range(entries, committed_serials | import_serial_set, date_range)
            if count := _report_late_revisions(omitted, steps, held_identities, repo):
                stats["late"] = count
        except Exception:
            # The publication is complete. A warning must not change the result of the run.
            logger.exception("Could not check for late ordinance revisions. This run gives no warning about them. "
                             "The publication and the exit code do not change.")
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
        attachment_preparation=attachment_preparation,
    )
    report_partial_fetch("Ordinances", stats)
    failed = stats["errors"] or stats["fetch_errors"] or stats.get("missing", 0) or stats.get("list_errors", 0)
    held = stats.get("held", 0)
    dropped = stats.get("dropped", 0)
    if failed or held or dropped:
        message = (f"Ordinance update failed: errors={stats['errors']}, missing={stats.get('missing', 0)}, "
                   f"fetch_errors={stats['fetch_errors']}, list_errors={stats.get('list_errors', 0)}, held={held}, dropped={dropped}")
        if failed:
            raise SystemExit(message)
        logger.error("%s. The other ordinances are published.", message)
        raise SystemExit(INCOMPLETE_EXIT_CODE)


if __name__ == "__main__":
    main()
