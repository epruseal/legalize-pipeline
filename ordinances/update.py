"""Incremental ordinance update entrypoint."""

import argparse
import logging
import os
from collections.abc import Collection
from datetime import datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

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


_ROW_FIELDS = ("자치법규ID", "자치법규일련번호", "자치법규명", "자치법규종류", "공포일자", "제개정구분명")


def _key(row: dict) -> tuple[str, str]:
    return str(row.get("자치법규ID", "")), str(row.get("자치법규일련번호", ""))


def _add_held_rows(
    entries: list[dict], repo: Path, *, every: bool, incomplete: Collection[str] | None,
) -> tuple[list[dict], set[str], set[tuple[str, str]]]:
    """Add the revisions that an earlier run held because of a 404 (#256).

    Return the rows, the serials of the held revisions, and the revisions that the publication cannot get any more.
    The search does not find the held revisions after the search period. A filtered run takes only its own ordinances.
    ``incomplete`` has the ordinances with an incomplete history list, or it is None after an incomplete search.
    """
    rows = cache.load_held_revisions()
    if not rows:
        return entries, set(), set()
    committed, published = _committed_metadata(repo)
    absent = cache.load_no_result_serials()
    listed = {_key(entry) for entry in entries}
    selected = {identity for identity, _ in listed}
    old = _superseded([row for row in rows if row["자치법규일련번호"] not in committed], published, repo)
    kept, waiting, dropped = [], [], set()
    for row in rows:
        identity, serial = key = _key(row)
        ours = every or identity in selected
        if key not in listed and (other := _other_owner(key)):
            if ours:
                dropped.add(key)
                _log_drop(key, f"the source gives this revision to ID={other}")
            continue
        if serial in committed:
            continue
        if serial in absent and cache.get_detail(serial, historical=True) is None:
            continue
        if key in old:
            if key in listed or incomplete is None or identity in incomplete:
                kept.append(row)  # The next list can have it again, and then the publication must not get it.
            if ours:
                dropped.add(key)
                _log_drop(key, _TOO_OLD)
            continue
        if _listed_missing_detail(row):
            if ours:
                logger.info("End the hold of ordinance ID=%s MST=%s: known_detail_failures.yaml has it", identity, serial)
            continue
        kept.append(row)
        if ours:
            waiting.append(row)
    if every and kept != rows:
        # Remove the commits of an earlier run only here. That run can fail to push them, and then its checkout is lost.
        cache.save_held_revisions(kept)
    return ([entry for entry in entries if _key(entry) not in dropped] + [row for row in waiting if _key(row) not in listed],
            {row["자치법규일련번호"] for row in waiting}, dropped)


_TOO_OLD = "a newer revision is published. Only a rebuild can add this revision"


def _is_reviewed(key: tuple[str, str]) -> bool:
    """Tell if a person listed the failure of a revision, or if the full fetch verified its CDATA error (#156)."""
    identity, serial = key
    return detail_failure_allowlist.is_listed(serial) or (
        cache.load_unresolved().get(serial, {}).get("id") == identity
        and cache.get_detail(serial, historical=True) is None
    )


def _log_drop(key: tuple[str, str], reason: str) -> None:
    logger.log(logging.INFO if _is_reviewed(key) else logging.WARNING, "Drop ordinance ID=%s MST=%s: %s.", *key, reason)


def _detail_key(serial: str) -> tuple[str, tuple[str, int]] | None:
    """Return the identity and the version of the cached detail."""
    raw = cache.get_detail(serial, historical=True)
    try:
        return _document_key(parse_ordinance_xml(raw)["metadata"]) if raw else None
    except (ValueError, ElementTree.ParseError):
        return None


def _other_owner(key: tuple[str, str]) -> str:
    """Return the ID in the cached detail, if it is not the ID of this row."""
    detail = _detail_key(key[1])
    return detail[0] if detail and detail[0] != key[0] else ""


def _superseded(
    rows: list[dict], published: dict[str, tuple[str, int]], repo: Path, *, fetched: Collection[str] = (),
) -> set[tuple[str, str]]:
    """Return the revisions that the publication refuses, because it already has a newer revision.

    Many old commits have no date line, so the date of the document decides, as in the publication. The publication
    uses the date of the detail. A detail that this run did not fetch can change, so then the later date decides.
    """
    versions = {}
    for row in rows:
        identity, version = _document_key(row)
        serial = row["자치법규일련번호"]
        if identity in published and (detail := _detail_key(serial)):
            version = detail[1] if serial in fetched else max(version, detail[1])
        if published.get(identity, version) > version:
            versions[_key(row)] = version
    documents = _current_paths_by_identity(repo) if versions else {}

    def newest(identity: str) -> tuple[str, int]:
        if identity not in documents:
            return published[identity]
        return _document_key(_frontmatter_from_markdown(repo / documents[identity][0]))[1]

    return {key for key, version in versions.items() if newest(key[0]) > version}


def _hold_failures(
    entries: list[dict], holds: dict[str, str], held_before: set[str], dropped: set[tuple[str, str]], repo: Path,
    *, commit: bool,
) -> set[str]:
    """Return the serials that this run must not publish, and keep the held revisions for the next runs.

    ``holds`` gives the reason for each revision without a usable detail. The publication refuses a revision that is
    older than the document, so the missing revision must come first (#256). A revision that the publication cannot
    get any more does not hold its ordinance. This function moves it from ``holds`` to ``dropped``. The new detail of
    a held revision can also show this.
    """
    if not holds and not held_before:
        return set()
    published = _committed_metadata(repo)[1] if commit else {}
    failed = [entry for entry in entries if _key(entry)[1] in holds]
    recovered = [entry for entry in entries if _key(entry)[1] in held_before and _key(entry)[1] not in holds]
    moved = {key: other for key in map(_key, recovered) if (other := _other_owner(key))}
    recovered = [entry for entry in recovered if _key(entry) not in moved]
    old = _superseded(failed + recovered, published, repo, fetched={_key(entry)[1] for entry in recovered})
    # The list and the record can give one serial to two ordinances. The other ordinance then keeps the hold.
    waiting = {serial for _, serial in {_key(entry) for entry in failed} - old}
    rows = {row["자치법규일련번호"]: row for row in cache.load_held_revisions()}
    for key, other in moved.items():
        dropped.add(key)
        _log_drop(key, f"the source gives this revision to ID={other}")
        if key[1] in rows and _key(rows[key[1]]) == key:
            del rows[key[1]]
    today = f"{datetime.now():%Y-%m-%d}"
    identities: dict[str, list[str]] = {}
    for entry in failed + recovered:
        identity, serial = key = _key(entry)
        if key in old and serial not in waiting:
            dropped.add(key)
            _log_drop(key, _TOO_OLD)
            if serial in holds:
                logger.warning("The detail of MST=%s failed: %s", serial, holds.pop(serial))
        elif key not in old and serial in holds:
            identities.setdefault(identity, []).append(serial)
    held = [entry for entry in entries if _key(entry)[0] in identities]
    for entry in held + [entry for entry in failed + recovered if _key(entry) in dropped]:
        identity, serial = _key(entry)
        if serial and rows.get(serial, entry)["자치법규ID"] == identity:
            since = rows.get(serial, {}).get("first_failure") or (today if entry in failed else None)
            # The detail link of a list row has the API key, so keep only the necessary fields.
            rows[serial] = {**{key: entry[key] for key in _ROW_FIELDS if key in entry}, **({"first_failure": since} if since else {})}
    for identity, serials in identities.items():
        name = next(entry.get("자치법규명", "") for entry in held if _key(entry)[0] == identity)
        logger.error("Hold ordinance ID=%s (%s): %s. To end the hold, see \"상세 요청의 404\" in ordinances/README.md.",
                     identity, name, ", ".join(f"MST={serial} {holds[serial]} since {rows[serial].get('first_failure', today)}"
                                               for serial in serials))
    if commit:
        cache.save_held_revisions(list(rows.values()))
    publishable = {_key(entry)[1] for entry in entries if _key(entry) not in dropped}
    return ({serial for _, serial in dropped if serial not in publishable}
            | {serial or identity for identity, serial in map(_key, held)})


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
    entries, held_before, dropped = _add_held_rows(
        entries, repo, every=complete_run, incomplete=held if complete else None,
    ) if commit else (entries, set(), set())
    # The publication refuses a revision that is older than the document, so the missing revisions must
    # come first (#212). Remove the held ordinances after the fallback, or it would add other ordinances.
    # A row without a serial uses its ID as the key, and that key can be the serial of a held revision.
    entries = [entry for entry in entries if str(entry.get("자치법규ID", "")) not in held
               and (entry.get("자치법규일련번호") or not held)]
    # Filter rows before an ID fallback can share a key with a listed serial.
    entries = [entry for entry in entries if not _listed_missing_detail(entry)]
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
                   if serial not in committed_serials and entry["자치법규ID"] not in held and _key(entry) not in dropped]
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
        withheld = _hold_failures(fetch_entries, holds, held_before, dropped, repo, commit=commit)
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
    import_stats = import_from_cache(
        repo,
        limit=None,
        commit=commit,
        serials=selected_serials,
        skip_dedup=False,
    )
    stats = {
        "cached": cached,
        "fetched": fetched,
        "fetch_errors": fetch_errors,
        "deferred": len(deferred),
        "unresolved": len(unresolved),
        # Not in fetch_errors, because a fetch error stops the publication of all ordinances.
        "list_errors": (not complete) + len(held),
        "held": len(holds),
        "dropped": sum(not _is_reviewed(key) for key in dropped),
        **import_stats,
    }
    if commit:
        committed_serials, _ = _committed_metadata(repo)
        unavailable = {serial for serial in import_serial_set & cache.load_no_result_serials()
                       if cache.get_detail(serial, historical=True) is None}
        missing = import_serial_set - committed_serials - unavailable - deferred - storage_excluded - withheld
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
