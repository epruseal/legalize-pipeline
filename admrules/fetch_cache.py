"""Fetch and cache administrative rule detail XML responses."""

import argparse
from contextvars import copy_context
from datetime import date, timedelta
import logging
from collections.abc import Collection, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps
from pathlib import Path
from time import sleep
from zlib import crc32

from core.attachments import add_rendering_argument, apply_rendering_argument
from core.counter import Counter
from core.quota_budget import ensure_headroom
from core.quota_run import current_run

from . import cache, checkpoint, detail_failure_allowlist
from .api_client import NoResultError, SourceChanged, UpstreamXMLFailure, get_admrule_detail, live_detail, search_admrules
from .config import ADMRULE_TYPES, CONCURRENT_WORKERS, MAX_RETRIES, VALID_ADMRULE_TYPES
from .detail_xml import parse_detail
from .git_engine import committed_serials
from .snapshot import _source_date
from .source_run import active, check_daily_limit

logger = logging.getLogger(__name__)
# We chose these values (#192). The source does not document when it corrects a revision.
CYCLE_DAYS = 60  # The daily updates request each current detail again once in this number of days.
SETTLE_DAYS = 14  # They also request a new revision again this number of days after its issue date.
CATCH_UP_DAYS = 7  # One run requests the parts of at most this number of days, also after a longer interruption.
CYCLE_FAILURES = 5  # Requests that fail in a row. Then the run requests no more, because the source does not work.
CYCLE_RESERVE = 1000  # The cycle keeps this number of requests of the daily limit for the other steps.


class _ListChanged(SourceChanged):
    """The pages of one list read do not agree."""


def retry_source_change(operation):
    """Discard an inconsistent collection and start again from the first page.

    ``operation`` accepts ``_recheck``, the serials that had no result, with their issue dates.
    It must request them again.
    """
    @wraps(operation)
    def run(*args, **kwargs):
        list_delays = iter((30, 90, 180))
        detail_delays = iter((0,))
        missing_delays = iter((30, 90))
        while True:
            try:
                return operation(*args, **kwargs)
            except SourceChanged as exc:
                if isinstance(exc, NoResultError):
                    # A new list can move the revision between current and history.
                    # A cached copy must not hide the failed request.
                    previous = kwargs.get("_recheck") or {}
                    if exc.serials.keys() & previous.keys():
                        raise
                    kwargs["_recheck"] = previous | exc.serials
                    delay = next(missing_delays, None)
                else:
                    delay = next(list_delays if isinstance(exc, _ListChanged) else detail_delays, None)
                if delay is None:
                    raise
                logger.warning("Source changed during collection (%s). Restarting from page one in %ss.", exc, delay)
                if delay:
                    sleep(delay)
    return run


def _exit_if_errors(errors: int) -> None:
    if errors:
        raise SystemExit(f"admrule detail fetch failed: errors={errors}")


def _compact_date(value: str) -> str:
    return "".join(ch for ch in str(value) if ch.isdigit())


def _within_date_range(entry: dict, field: str, date_range: str) -> bool:
    if not date_range:
        return True
    try:
        start, end = date_range.split("~", 1)
    except ValueError:
        return True
    value = _compact_date(entry.get(field, ""))
    return bool(value) and start <= value <= end


def fetch_all_current(
    knd_values: list[str] | None = None,
    org: str = "",
    max_entries: int | None = None,
    date_range: str = "",
    history: bool = True,
) -> list[dict]:
    """Fetch administrative-rule history list pages for the selected kinds."""
    entries: list[dict] = []
    for page_entries in _list_pages(knd_values, org, date_range, history):
        entries.extend(page_entries)
        if max_entries is not None and len(entries) >= max_entries:
            return entries[:max_entries]
    return entries


def listed_history(serials: Collection[str], issued: set[date | None]) -> list[dict]:
    """Return the history rows of these serials. Read the lists of their issue dates.

    If a date is unknown, read the complete list. Do not keep the other rows in memory.
    """
    windows = [""] if None in issued else [f"{day:%Y%m%d}~{day:%Y%m%d}" for day in sorted(issued)]
    rows, total = [], 0
    for window in windows:
        for page_entries in _list_pages(date_range=window):
            total += len(page_entries)
            rows.extend(entry for entry in page_entries if entry["행정규칙일련번호"] in serials)
    if None in issued and not total:
        raise SourceChanged("Empty admrule history during withdrawal check")
    return rows


def _list_pages(knd_values: list[str] | None = None, org: str = "", date_range: str = "",
                history: bool = True) -> Iterator[list[dict]]:
    """Yield the new rows of each list page. Stop if the pages do not agree."""
    seen: set[str] = set()
    for knd in knd_values or [""]:
        page = 1
        expected_total = None
        kind_seen: set[str] = set()
        while True:
            result = search_admrules(
                page=page,
                display=100,
                knd=knd,
                org=org,
                date_range=date_range,
                history=history,
            )
            total = result["totalCnt"]
            if expected_total is None:
                expected_total = total
            page_entries = result["admrules"]
            expected_size = min(100, max(0, total - (page - 1) * 100))
            if total != expected_total or len(page_entries) != expected_size:
                raise _ListChanged(f"Incomplete admrule list: knd={knd} page={page} total={total} "
                                   f"expected_total={expected_total} rows={len(page_entries)} "
                                   f"expected_rows={expected_size}")
            new_entries = []
            for entry in page_entries:
                serial = entry.get("행정규칙일련번호", "")
                if not serial or serial in kind_seen:
                    raise _ListChanged(f"Missing or repeated admrule serial: knd={knd} page={page}")
                kind_seen.add(serial)
                if serial not in seen and _within_date_range(entry, "발령일자", date_range):
                    seen.add(serial)
                    new_entries.append(entry)
            unknown = {entry.get("행정규칙종류", "") for entry in page_entries} - VALID_ADMRULE_TYPES
            if unknown:
                logger.warning("Unrecognized administrative rule types: %s", sorted(unknown))
            logger.info("admrul knd=%s page=%s: %s/%s", knd, page, min(page * 100, total), total)

            yield new_entries
            if page * 100 >= total:
                break
            page += 1


def _fetch_detail_task(serial_no: str, counter: Counter, refresh_current: bool = False, *,
                       force_refresh: bool = False, listing: dict | None = None) -> str | None:
    """Fetch one detail. Return the serial if the source has no result for it."""
    cached = cache.get_validated_detail(serial_no)
    refresh = force_refresh and cached is not None
    if cached is not None and not refresh:
        if refresh_current:
            root, _raw = parse_detail(cached, context=f"cached admrul detail ID={serial_no}")
            refresh = root.findtext(".//현행여부", "").strip().upper() == "N"
        if not refresh:
            if run := active.get():
                run.remember(serial_no, cached)  # Each later step of this run uses this one read.
            counter.inc("cached")
            return None
    try:
        raw = get_admrule_detail(serial_no, refresh=refresh, listing=listing)
        # mark_detail_processed 를 부르지 않는다: 재개 판정은 위의 cache.get_detail
        # 존재 검사가 이미 담당하고, 이 호출은 매번 체크포인트 전체를 다시 쓰면서
        # 전역 락을 잡아 detail 한 건당 수백 ms 를 태운다(소비자도 없다).
        counter.inc("fetched")
        if b"\0" in raw:
            counter.inc("recovered")
    except NoResultError:
        counter.inc("errors")
        return serial_no
    except Exception as e:
        entry = detail_failure_allowlist.accepted_entry(serial_no, e)
        if entry is not None:
            logger.warning(
                "Known upstream admrule detail failure ID=%s: %s [%s]",
                serial_no,
                e,
                entry["reason"],
            )
            counter.inc("known_failures")
            return None
        if isinstance(e, UpstreamXMLFailure) and cached is None:
            raise
        logger.exception("Failed admrule detail ID=%s", serial_no)
        counter.inc("errors")
    return None


def fetch_details(entries: list[dict], workers: int = CONCURRENT_WORKERS, limit: int | None = None, *,
                  refresh_current: bool = False, unpublished: set[str] | None = None,
                  recheck: Collection[str] = (), source_errors: set[str] | None = None,
                  no_result: set[str] | None = None) -> Counter:
    """Fetch the details of the listed serials.

    ``unpublished`` has the serials without a publication, and ``recheck`` the serials that had no result
    before. ``source_errors`` receives the serials with a repeated XML error page. Without it, each one is an error.
    ``no_result`` receives the serials without a detail if no other request failed. Without it, they stop the command.
    """
    rows: dict[str, dict] = {}
    for entry in entries:
        serial = str(entry.get("행정규칙일련번호", ""))
        if serial:
            rows.setdefault(serial, entry)
    serials = list(rows)[:limit]

    current_serials = {entry.get("행정규칙일련번호") for entry in entries if entry.get("현행연혁구분") == "현행"}
    # The current selection checks only current revisions. The source can correct a future or late
    # revision before its first publication, so request it again.
    unpublished = unpublished or set()
    # In a daily update, a cached detail must not hide that another current revision has none too (#272).
    recheck_all = no_result is not None and not unpublished.isdisjoint(recheck)
    forced = (unpublished if recheck_all else unpublished - current_serials) | set(recheck)
    counter = Counter()
    missing = set()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(copy_context().run, _fetch_detail_task, serial, counter,
                               refresh_current and serial in current_serials,
                               force_refresh=serial in forced, listing=rows[serial]) for serial in serials]
        for future in as_completed(futures):
            try:
                if (serial := future.result()) is not None:
                    missing.add(serial)
            except UpstreamXMLFailure as exc:
                if source_errors is None:
                    logger.error("%s", exc)
                    counter.inc("errors")
                else:
                    source_errors.add(exc.serial)
    if missing and len(missing) == counter.snapshot()[2]:
        if no_result is None:
            raise missing_details(missing, entries)
        no_result |= missing
    return counter


def missing_details(serials: Collection[str], entries: list[dict]) -> NoResultError:
    """Name the listed revisions without a live detail, with their issue dates."""
    return NoResultError(f"Missing live details for {len(serials)} listed revisions: {sorted(serials)[:10]}",
                         {serial: {_source_date(row, "발령일자") for row in entries if row.get("행정규칙일련번호") == serial}
                          for serial in serials})


def refresh_in_turn(repo: Path, current: list[dict], today: date) -> None:
    """Request one part of the current details again, because the lists do not show each correction (#192).

    The serial and the date give the part. The run also requests a revision ``SETTLE_DAYS`` after its issue date,
    because the source often changes a new revision. The snapshot has the last day with a complete part. The run
    includes the parts of the days after it.
    If an answer could stop or hold the update, the cached detail stays. Thus the daily update continues.
    """
    from core.publication import publication_state, revision_evidence
    from .identity_reissue import edition
    from .snapshot import load_current_snapshot
    from .source_run import Detail, can_correct, check_refetch_budget, checked_metadata
    from .validate import validate_text

    if current_run() is not None:
        logger.info("Request no part of the current admrule details in a run with a request reservation")
        return
    run, state, previous = active.get(), publication_state(repo), load_current_snapshot() or {}
    # A snapshot from before #192 has no day of a part.
    last = date.fromisoformat(previous.get("cycled_on") or previous.get("observed_on") or f"{today - timedelta(days=1)}")
    run.cycled_on = last.isoformat()
    days = range(max(last.toordinal(), today.toordinal() - CATCH_UP_DAYS) + 1, today.toordinal() + 1)
    parts = {day % CYCLE_DAYS for day in days}

    def is_due(row: dict) -> bool:
        issued = _source_date(row, "발령일자")
        return (crc32(row["행정규칙일련번호"].encode()) % CYCLE_DAYS in parts
                or issued is not None and issued.toordinal() + SETTLE_DAYS in days)

    due = {row["행정규칙일련번호"]: row for row in current if row.get("현행연혁구분") == "현행"
           and row["행정규칙일련번호"] not in run.observed and is_due(row)}
    evidence, published = revision_evidence(state), {serial: set() for serial in due}
    for identity, serial in state.originals:
        if serial in published:
            published[serial].add(identity)
    run.find_reregistered(repo, due)

    def is_usable(row: dict, fresh: Detail, raw: bytes) -> bool:
        """Tell whether the other steps can use the answer. If the lists show the change, they request it themselves."""
        serial, metadata, content = fresh.serial, checked_metadata(raw), fresh.render().decode()
        cached, identities = run.detail(serial), published[serial]
        return (fresh.has_content and can_correct(metadata, row["행정규칙ID"]) and not validate_text(content)
                and _source_date(metadata, "발령일자") == _source_date(row, "발령일자")
                # The document must not lose its annex titles or its ministry.
                and b"\0" not in raw
                and bool(metadata["소관부처명"].strip() or not cached.metadata["소관부처명"].strip())
                # If history has this revision with another rule ID or another serial, these fields connect them.
                and (identities == {row["행정규칙ID"]} or edition(content.encode()) == edition(cached.render())))

    changed = kept = errors = failures = 0
    # Each day has another order. Thus details that always fail cannot always hide the same details behind them.
    for serial in sorted(due, key=lambda serial: crc32(f"{today} {serial}".encode())):
        if serial in evidence and len(published[serial]) != 1 and serial not in run.reissued.keys() | run.reregistered.keys():
            logger.warning("Keep the cached admrule detail %s: history does not give it one rule ID", serial)
            kept += 1
            continue
        try:
            check_refetch_budget(CYCLE_RESERVE + MAX_RETRIES)  # One request can use all its attempts.
        except RuntimeError as exc:
            logger.warning("Stop the requests of this part. The next run requests it again: %s", exc)
            break
        try:
            _root, raw = live_detail(serial)
            failures = 0
            fresh = Detail(serial, raw)
            usable = is_usable(due[serial], fresh, raw)
        except Exception as exc:
            logger.warning("Keep the cached admrule detail %s: %s", serial, exc)
            errors += 1
            failures = 0 if isinstance(exc, NoResultError) else failures + 1
            if failures == CYCLE_FAILURES:
                logger.warning("Stop after %s failures in a row. The next run requests this part again", failures)
                break
            continue
        if not usable:
            logger.warning("Keep the cached admrule detail %s: the update cannot use the answer", serial)
            kept += 1
        elif raw != cache.get_detail(serial):
            changed += fresh.blob != run.detail(serial).blob
            run.capture(serial, raw)
    else:
        run.cycled_on = today.isoformat()
    logger.info("admrule cycle done: due=%s changed=%s kept=%s errors=%s", len(due), changed, kept, errors)


def _verify_source_errors(errors: set[str], history: list[dict], current: list[dict],
                          unpublished: set[str]) -> list[dict]:
    """Accept a repeated XML error page only for unpublished history while the service works."""
    from .snapshot import load_current_snapshot

    previous = load_current_snapshot() or {}
    protected = set(previous.get("rules", {}).values()) | {row["행정규칙일련번호"] for row in current}
    rows = {row["행정규칙일련번호"]: row for row in history if row["행정규칙일련번호"] in errors}
    verified = []
    healthy = set()
    for serial in sorted(errors):
        row = rows.get(serial, {})
        group = (row.get("소관부처명"), row.get("발령일자"))
        if (serial in protected or serial not in unpublished or row.get("현행연혁구분") != "연혁"
                or not row.get("행정규칙ID") or not all(group) or cache.get_detail(serial) is not None):
            raise RuntimeError(f"Cannot defer upstream XML failure for admrule {serial}")
        if group not in healthy:
            control = next((r for r in history if (r.get("소관부처명"), r.get("발령일자")) == group
                            and r["행정규칙일련번호"] not in errors and r.get("행정규칙ID")), None)
            if control is None:
                raise RuntimeError(f"No independent control for admrule {serial}")
            root, _raw = live_detail(control["행정규칙일련번호"])
            if root.findtext(".//행정규칙ID") != control["행정규칙ID"]:
                raise SourceChanged(f"Control identity mismatch for admrule {serial}")
            healthy.add(group)
        verified.append({"id": row["행정규칙ID"], "serial": serial, "reason": "upstream_xml_parse_error"})
        logger.warning("Unresolved historical admrule %s: upstream XML parse error. "
                       "The next full fetch requests it again.", serial)
    return verified


def recover_details(serials: list[str]) -> list[str]:
    """Refetch the named published serials and return the serials the source does not have."""
    absent = []
    for serial in serials:
        try:
            get_admrule_detail(serial, refresh=True)
        except NoResultError:
            logger.warning("Published admrule %s has no source detail; retain the previous Git history", serial)
            absent.append(serial)
    return absent


def recover_published_details(repo: Path, entries: list[dict]) -> None:
    """Recover previously published XML no longer listed by the source."""
    from .absent_published_details import SOURCE_ABSENT_PUBLISHED_SERIALS

    listed = {row["행정규칙일련번호"] for row in entries}
    recover_details(sorted(committed_serials(repo) - listed - set(cache.list_cached_serials())
                           - SOURCE_ABSENT_PUBLISHED_SERIALS))


def prune_stale_cache(entries: list[dict], selected: Collection[str] = ()) -> list[str]:
    """Archive the details that no list has. Keep the selected revisions, because a list can omit one."""
    serials = set(selected) | {str(entry.get("행정규칙일련번호", "")) for entry in entries if entry.get("행정규칙일련번호")}
    removed = cache.prune_details(serials)
    if removed:
        logger.info("archived withdrawn admrule detail cache files: count=%s", len(removed))
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and cache admrule history detail XML")
    parser.add_argument("--knd", action="append", choices=sorted(ADMRULE_TYPES), help="Optional 행정규칙종류 code 1..8. Repeatable; omitted means all types.")
    parser.add_argument("--org", default="", help="Optional law.go.kr org code filter")
    parser.add_argument("--limit", type=int, help="Limit detail fetches for testing")
    parser.add_argument("--published-repo", type=Path, help="Compare selected documents with this published checkout")
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--skip-quota-check", action="store_true")
    add_rendering_argument(parser)
    args = parser.parse_args()
    apply_rendering_argument(args)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    refresh(published_repo=args.published_repo, workers=args.workers, knd=args.knd, org=args.org,
            limit=args.limit, skip_quota_check=args.skip_quota_check)


def refresh(*, skip_quota_check: bool = False, limit: int | None = None, **options) -> None:
    """Fetch the lists and the details. Check the daily limit before each attempt, unless the caller skips it."""
    if not skip_quota_check:
        ensure_headroom(expected_requests=limit or 60000, corpus="admrules")
    token = check_daily_limit.set(not skip_quota_check)
    try:
        _refresh(limit=limit, **options)
    finally:
        check_daily_limit.reset(token)


@retry_source_change
def _refresh(*, published_repo: Path | None = None, workers: int = CONCURRENT_WORKERS,
             knd: list[str] | None = None, org: str = "", limit: int | None = None,
             _recheck: Collection[str] = ()) -> None:
    entries = fetch_all_current(knd_values=knd, org=org, max_entries=limit)
    full_run = limit is None and knd is None and not org
    current = fetch_all_current(history=False) if full_run else []
    if full_run and (not entries or not current):
        raise RuntimeError("Empty full administrative rule list; cache remains unchanged")
    unpublished: set[str] = set()
    source_errors: set[str] | None = None
    if full_run and published_repo is not None:
        unpublished = {row["행정규칙일련번호"] for row in entries + current} - committed_serials(published_repo)
        source_errors = set()
    counter = fetch_details(entries + current, workers=workers, limit=limit, refresh_current=full_run,
                            unpublished=unpublished, recheck=_recheck, source_errors=source_errors)
    cached, fetched, errors = counter.snapshot()
    known = counter.snapshot_all().get("known_failures", 0)
    unresolved = _verify_source_errors(source_errors, entries, current, unpublished) if source_errors and not errors else []
    logger.info(
        "admrule fetch done: cached=%s fetched=%s recovered=%s known_failures=%s unresolved_history=%s errors=%s",
        cached,
        fetched,
        counter.snapshot_all().get("recovered", 0),
        known,
        len(unresolved),
        errors,
    )
    if known:
        logger.warning("Known admrule detail failures skipped: known_failures=%s", known)
    _exit_if_errors(errors)
    if full_run:
        from .snapshot import write_current_snapshot

        if published_repo is not None:
            recover_published_details(published_repo, entries + current)
        selection = write_current_snapshot(current, history_entries=entries, repo=published_repo, workers=workers,
                                           unresolved_history=unresolved)
        prune_stale_cache(entries + current, selection["rules"].values())


if __name__ == "__main__":
    main()
