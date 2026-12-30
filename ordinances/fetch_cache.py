"""Fetch and cache ordinance detail XML responses."""

import argparse
import logging
import math
import threading
from collections.abc import Callable, Collection
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import requests

from core.counter import Counter
from core.listing import ListCount
from core.quota_budget import ensure_headroom, record_requests

from . import (
    cache,
    checkpoint,
    deferred_revisions,
    detail_failure_allowlist,
    source_errors,
)
from .api_client import (
    NoResultError,
    UpstreamXMLFailure,
    get_ordinance_detail,
    search_ordinances,
)
from .config import API_TYPES, CONCURRENT_WORKERS, ORDINANCE_REPO
from .failures import append_failure

logger = logging.getLogger(__name__)


class _QuotaBatch:
    """Persist actual request attempts in bounded, interruption-safe batches."""

    def __init__(self, flush_every: int = 100):
        self._flush_every = flush_every
        self._pending = 0
        self._lock = threading.Lock()

    def record_attempt(self) -> None:
        with self._lock:
            self._pending += 1
            if self._pending >= self._flush_every:
                record_requests(self._pending, corpus="ordinances")
                self._pending = 0

    def flush(self) -> None:
        with self._lock:
            if self._pending:
                record_requests(self._pending, corpus="ordinances")
                self._pending = 0


def _exit_if_errors(errors: int) -> None:
    if errors:
        raise SystemExit(f"ordinance detail fetch failed: errors={errors}")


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
    ordinance_types: list[str] | None = None,
    *,
    org: str = "",
    sborg: str = "",
    display: int = 100,
    max_entries: int | None = None,
    date_range: str = "",
    history: bool = False,
    list_workers: int = 1,
    check_quota: bool = False,
    require_complete: bool = False,
    keep: Callable[[dict], bool] | None = None,
    see: Callable[[list[dict]], None] | None = None,
) -> tuple[list[dict], bool]:
    """Fetch ordinance list pages and filter selected types client-side. Tell if the list is complete.

    ``keep`` selects the rows to return. The full history does not fit in the memory of the server.
    ``see`` gets all rows of each received page before any check or filter.

    The law.go.kr ordinance ``knd`` parameter has shown inconsistent behavior
    during probes. Fetching unfiltered pages once and classifying by
    ``자치법규종류`` avoids duplicate detail fetches and matches the plan's
    fallback policy.
    """
    entries: list[dict] = []
    count = ListCount("자치법규일련번호")
    wanted = set(ordinance_types or API_TYPES)

    quota = _QuotaBatch()

    def fetch_page(page: int) -> dict:
        result = search_ordinances(
            page=page,
            display=display,
            org=org,
            sborg=sborg,
            date_range=date_range,
            nw="2" if history else "1",
            on_request_attempt=quota.record_attempt,
        )
        if see:  # Here, a failure of another page does not lose this one.
            see(result["ordinances"])
        return result

    def append_page(result: dict, page: int) -> None:
        if require_complete and (
            not total or result["totalCnt"] != total or result["page"] != page
            or len(result["ordinances"]) != min(display, total - (page - 1) * display)
        ):
            raise RuntimeError(f"Incomplete ordinance inventory on page {page}")
        count.add(result["ordinances"], result["totalCnt"])
        entries.extend(
            entry
            for entry in result["ordinances"]
            if entry.get("자치법규종류", "") in wanted and _within_date_range(entry, "공포일자", date_range)
            and (keep is None or keep(entry))
        )
        logger.info(
            "ordin types=%s org=%s sborg=%s page=%s: %s/%s",
            ",".join(sorted(wanted)),
            org or "*",
            sborg or "*",
            page,
            count.received,
            count.total,
        )

    def finish() -> tuple[list[dict], bool]:
        complete = count.complete and (count.total > 0 or bool(org or sborg or date_range))  # The full list is never empty.
        if not complete:
            logger.error("The ordinance list is incomplete: %s", count)
            if require_complete:
                raise RuntimeError(f"Incomplete ordinance inventory: {count}")
        return entries, complete

    try:
        first = fetch_page(1)
        total = first["totalCnt"]
        append_page(first, 1)
        if max_entries is not None and len(entries) >= max_entries:
            return entries[:max_entries], True

        total_pages = math.ceil(total / display)
        if total_pages <= 1:
            return finish()

        if check_quota:
            ensure_headroom(expected_requests=total_pages - 1, corpus="ordinances")

        if list_workers > 1 and max_entries is None:
            pages = range(2, total_pages + 1)
            with ThreadPoolExecutor(max_workers=list_workers) as pool:
                # Request a few pages at a time, so the received pages do not fill the memory behind a slow one.
                for first_page in range(0, len(pages), 4 * list_workers):
                    batch = pages[first_page:first_page + 4 * list_workers]
                    for page, result in zip(batch, pool.map(fetch_page, batch), strict=True):
                        append_page(result, page)
            return finish()

        for page in range(2, total_pages + 1):
            result = fetch_page(page)
            append_page(result, page)
            if max_entries is not None and len(entries) >= max_entries:
                return entries[:max_entries], True
        return finish()
    finally:
        quota.flush()


def fetch_history_for_entries(
    entries: list[dict],
    ordinance_types: list[str] | None = None,
    *,
    display: int = 100,
    see: Callable[[list[dict]], None] | None = None,
) -> tuple[list[dict], set[str]]:
    """Fetch full ``nw=2`` history for the identities represented by entries.

    Also return the identities with an incomplete list. The caller must not publish them (#212).
    ``see`` gets all rows of each received page, also those of other identities.
    """
    wanted = set(ordinance_types or API_TYPES)
    history_entries: list[dict] = []
    seen_queries: set[tuple[str, str]] = set()
    seen_serials: set[str] = set()
    incomplete: set[str] = set()
    for entry in entries:
        ordinance_id = str(entry.get("자치법규ID", ""))
        query = str(entry.get("자치법규명", ""))
        if not ordinance_id or not query:
            continue
        query_key = (ordinance_id, query)
        if query_key in seen_queries:
            continue
        seen_queries.add(query_key)

        # lawSearch.do returns smart quotes as undefined HTML entities in its
        # XML response and does not match the quoted title. The ordinance ID
        # filter below still limits results to the requested identity.
        search_query = query.translate(str.maketrans("", "", "‘’“”"))

        page = 1
        count = ListCount("자치법규일련번호")
        while True:
            quota = _QuotaBatch()
            try:
                result = search_ordinances(query=search_query, page=page, display=display, nw="2",
                                           on_request_attempt=quota.record_attempt)
            finally:
                quota.flush()
            if see:
                see(result["ordinances"])
            for candidate in result["ordinances"]:
                serial = str(candidate.get("자치법규일련번호", ""))
                if (
                    candidate.get("자치법규ID") == ordinance_id
                    and candidate.get("자치법규종류", "") in wanted
                    and serial
                    and serial not in seen_serials
                ):
                    seen_serials.add(serial)
                    history_entries.append(candidate)
            count.add(result["ordinances"], result["totalCnt"])
            logger.info("ordin history ID=%s page=%s: %s/%s", ordinance_id, page, count.received, count.total)
            if page * display >= count.total:
                break
            page += 1
        if not count.complete:
            logger.error("Hold ordinance ID=%s (%s): the history list is incomplete: %s", ordinance_id, query, count)
            incomplete.add(ordinance_id)
    return history_entries, incomplete


def _fetch_detail_task(
    ordinance_id: str,
    ordinance_mst: str,
    counter: Counter,
    quota: _QuotaBatch,
    refresh_cached: bool = False,
    entry: dict | None = None,
    unsettled: set[str] | None = None,
    defer_source_errors: bool = False,
    holds: dict[str, str] | None = None,
    held: Collection[str] = (),
) -> None:
    unsettled = set() if unsettled is None else unsettled
    cache_key = str(ordinance_mst or ordinance_id)
    refresh = reviewed = ordinance_mst in deferred_revisions.load_entries()
    if not refresh and cache.get_detail(cache_key, historical=bool(ordinance_mst)) is not None:
        if not refresh_cached:
            counter.inc("cached")
            return
        refresh = True

    def hold(reason: str) -> bool:
        """An ordinance that is already held stops only itself, also with another failure (#256)."""
        if holds is None or reviewed or ordinance_mst not in held:
            return False
        logger.warning("Ordinance detail ID=%s MST=%s stays held: %s", ordinance_id, ordinance_mst, reason)
        holds[ordinance_mst] = reason
        counter.inc("held")
        return True

    try:
        get_ordinance_detail(
            ordinance_id,
            mst=ordinance_mst,
            **({"refresh": True} if refresh else {}),
            entry=entry,
            unsettled=unsettled,
            on_request_attempt=quota.record_attempt,
        )
        # mark_detail_processed 를 부르지 않는다: 재개 판정은 cache.get_detail
        # 존재 검사가 이미 담당하고, 이 호출은 매번 체크포인트(9.5MB, 65만 항목)
        # 전체를 다시 쓰면서 전역 락을 잡아 detail 한 건당 약 0.9초를 태운다.
        # 소비자도 없다.
        counter.inc("fetched")
    except NoResultError:
        if ordinance_mst and not refresh and ordinance_mst not in unsettled:
            cache.add_no_result_serial(ordinance_mst)
            logger.warning("Recorded ordinance detail ID=%s MST=%s as absent: the source has no such ordinance",
                           ordinance_id, ordinance_mst)
            counter.inc("no_result")
            return
        if hold("the source has no such ordinance, but the cache has its detail"):
            return
        logger.exception("No ordinance detail ID=%s", ordinance_id)
        append_failure({"자치법규ID": ordinance_id, "자치법규일련번호": ordinance_mst, "reason": "detail_fetch_failed"})
        counter.inc("errors")
    except Exception as exc:
        if defer_source_errors and isinstance(exc, UpstreamXMLFailure) and not refresh:
            raise
        if (
            isinstance(exc, requests.HTTPError)
            and ordinance_mst
            and not reviewed
            and ordinance_mst not in unsettled
            and exc.response is not None
            and exc.response.status_code == 404
            and (refresh or detail_failure_allowlist.accepted_entry(ordinance_mst, exc) is None)
        ):
            if ordinance_mst in cache.load_no_result_serials() and cache.get_detail(ordinance_mst, historical=True) is None:
                logger.warning("HTTP 404 for ordinance detail ID=%s MST=%s, already recorded as absent", ordinance_id, ordinance_mst)
                counter.inc("no_result")
                return
            # The source also sends a 404 for a detail that it has, so this is not an absence (#256).
            logger.warning("HTTP 404 for ordinance detail ID=%s MST=%s", ordinance_id, ordinance_mst)
            if holds is not None:
                holds[ordinance_mst] = "HTTP 404"
            counter.inc("not_found")
            return
        known = None
        if not refresh and ordinance_mst not in unsettled:
            known = detail_failure_allowlist.accepted_entry(ordinance_mst, exc)
        if known is not None:
            logger.warning(
                "Known upstream ordinance detail failure MST=%s: %s [%s]",
                ordinance_mst,
                exc,
                known["reason"],
            )
            counter.inc("known_failures")
            return
        if hold(type(exc).__name__):
            return
        logger.exception("Failed ordinance detail ID=%s MST=%s", ordinance_id, ordinance_mst)
        append_failure({"자치법규ID": ordinance_id, "자치법규일련번호": ordinance_mst, "reason": "detail_fetch_failed"})
        counter.inc("errors")


def fetch_details(
    entries: list[dict],
    workers: int = CONCURRENT_WORKERS,
    limit: int | None = None,
    *,
    refresh_cached: bool = False,
    source_failures: dict[str, str] | None = None,
    unsettled: set[str] | None = None,
    holds: dict[str, str] | None = None,
    held: Collection[str] = (),
) -> Counter:
    """Fetch details. Pass the same ``unsettled`` set to each pass of one run.

    It holds the unresolved serials and the serials that returned a CDATA error page in the run.
    An absence response for them contradicts that page, so the run does not record it.
    This function adds the serials with an HTTP 404 to ``holds``, with the reason. It also adds each other
    failure of the serials in ``held``.
    """
    if unsettled is None:
        unsettled = set(cache.load_unresolved())
    ids = []
    seen = set()
    for entry in entries:
        ordinance_id = str(entry.get("자치법규ID", ""))
        ordinance_mst = str(entry.get("자치법규일련번호", ""))
        cache_key = ordinance_mst or ordinance_id
        if ordinance_id and cache_key and cache_key not in seen:
            seen.add(cache_key)
            ids.append((ordinance_id, ordinance_mst, entry))
    if limit is not None:
        ids = ids[:limit]

    counter = Counter()
    quota = _QuotaBatch()
    completed = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    source = iter(ids)
    pending = set()

    def submit_next() -> bool:
        try:
            ordinance_id, ordinance_mst, entry = next(source)
        except StopIteration:
            return False
        pending.add(pool.submit(_fetch_detail_task, ordinance_id, ordinance_mst, counter, quota, refresh_cached,
                                entry, unsettled, source_failures is not None, holds, held))
        return True

    for _ in range(min(workers, len(ids))):
        submit_next()
    try:
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                pending.remove(future)
                try:
                    future.result()
                except UpstreamXMLFailure as exc:
                    source_failures[exc.serial] = exc.sha256
                completed += 1
                if completed % 500 == 0:
                    logger.info("ordinance detail progress: completed=%s/%s stats=%s", completed, len(ids), counter.snapshot_all())
                submit_next()
    except BaseException:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown()
    finally:
        quota.flush()
    return counter


def missing_detail_entries(entries: list[dict], *, retry_no_results: bool = False) -> list[dict]:
    missing = []
    no_result_serials = cache.load_no_result_serials()
    unresolved = cache.load_unresolved()
    for entry in entries:
        ordinance_id = str(entry.get("자치법규ID", ""))
        ordinance_mst = str(entry.get("자치법규일련번호", ""))
        cache_key = ordinance_mst or ordinance_id
        if ordinance_mst and detail_failure_allowlist.is_listed(ordinance_mst):
            continue
        if ordinance_mst in no_result_serials and not retry_no_results and ordinance_mst not in unresolved:
            continue
        if ordinance_mst and cache.detail_path(ordinance_mst, historical=True).is_file():
            continue
        if cache_key and cache.get_detail(cache_key, historical=bool(ordinance_mst)) is None:
            missing.append(entry)
    return missing


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch and cache ordinance detail XML")
    parser.add_argument("--type", dest="types", action="append", choices=API_TYPES, help="자치법규종류. Repeatable.")
    parser.add_argument("--org", default="", help="Optional law.go.kr 광역 org code")
    parser.add_argument("--sborg", default="", help="Optional law.go.kr 기초 sborg code")
    parser.add_argument("--display", type=int, default=100)
    parser.add_argument("--limit", type=int, help="Limit detail fetches for testing/probe runs")
    parser.add_argument(
        "--max-new-details",
        type=int,
        help="Fetch at most this many currently missing details (safe resumable backfill batch)",
    )
    parser.add_argument("--workers", type=int, default=CONCURRENT_WORKERS)
    parser.add_argument("--history", action="store_true", help="Fetch nw=2 ordinance history list instead of current list")
    parser.add_argument("--published-repo", type=Path, default=ORDINANCE_REPO,
                        help="Full ordinance checkout for verifying historical source errors")
    parser.add_argument("--skip-list", action="store_true", help="Reuse the persisted full history list")
    parser.add_argument("--skip-quota-check", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    full_history = args.history and args.limit is None and not (args.skip_list or args.org or args.sborg or args.types)
    if not args.skip_quota_check:
        ensure_headroom(expected_requests=0 if args.history and args.skip_list else 1, corpus="ordinances")
    complete = True
    if args.history and args.skip_list:
        entries = cache.get_history_entries()
        if not entries:
            raise SystemExit("persisted ordinance history list is missing or empty")
        logger.info("reusing persisted ordinance history list: entries=%s", len(entries))
    else:
        entries, complete = fetch_all_current(
            args.types,
            org=args.org,
            sborg=args.sborg,
            display=args.display,
            max_entries=args.limit,
            history=args.history,
            list_workers=args.workers,
            check_quota=not args.skip_quota_check,
            **({"require_complete": True} if full_history else {}),
        )
        if full_history:
            cache.put_history_entries(entries)
            logger.info("persisted ordinance history list: entries=%s", len(entries))
    if args.history:
        seed_stats = cache.seed_history_from_current()
        logger.info("ordinance history seed done: %s", seed_stats)
        if seed_stats["errors"]:
            raise SystemExit(f"ordinance history seed failed: errors={seed_stats['errors']}")
    fetch_entries = missing_detail_entries(entries, retry_no_results=not args.history)
    missing_total = len(fetch_entries)
    unresolved = cache.load_unresolved() if full_history else {}
    had_unresolved = bool(unresolved)
    if had_unresolved:
        source_errors.reconcile(unresolved, entries)
    if args.max_new_details is not None:
        fetch_entries = source_errors.select_batch(fetch_entries, unresolved, args.max_new_details)
    if not args.skip_quota_check:
        ensure_headroom(expected_requests=len(fetch_entries), corpus="ordinances")
    logger.info(
        "ordinance detail backfill: missing_total=%s selected=%s",
        missing_total,
        len(fetch_entries),
    )
    source_failures = {}
    # Both passes share this state, so a transient error in the first pass does not hide a CDATA error.
    source_state = {"unsettled": set(cache.load_unresolved())}
    if full_history:
        source_state["source_failures"] = source_failures
    counter = fetch_details(fetch_entries, workers=args.workers, limit=args.limit, **source_state)
    cached, fetched, errors = counter.snapshot()
    known = counter.snapshot_all().get("known_failures", 0)
    no_result = counter.snapshot_all().get("no_result", 0)
    not_found = counter.snapshot_all().get("not_found", 0)
    if errors or not_found:
        recovery_entries = [e for e in missing_detail_entries(fetch_entries, retry_no_results=not args.history)
                            if e.get("자치법규일련번호") not in source_failures]
        if recovery_entries:
            logger.warning(
                "retrying ordinance detail recovery pass: unresolved=%s",
                len(recovery_entries),
            )
            if not args.skip_quota_check:
                ensure_headroom(expected_requests=len(recovery_entries), corpus="ordinances")
            recovery = fetch_details(recovery_entries, workers=args.workers, limit=args.limit, **source_state)
            recovery_stats = recovery.snapshot_all()
            logger.info("ordinance detail recovery done: %s", recovery_stats)
            cached += recovery_stats["cached"]
            fetched += recovery_stats["fetched"]
            errors = recovery_stats["errors"]
            known += recovery_stats.get("known_failures", 0)
            no_result += recovery_stats.get("no_result", 0)
            not_found = recovery_stats.get("not_found", 0)
    if not errors and full_history and (source_failures or had_unresolved):
        # Drop the revisions that this run recovered before the verification selects controls.
        source_errors.reconcile(unresolved, entries)
        if source_failures:
            if not args.skip_quota_check:
                ensure_headroom(expected_requests=1, corpus="ordinances")
            current, _ = fetch_all_current(display=args.display, list_workers=args.workers,
                                           check_quota=not args.skip_quota_check, require_complete=True)
            if not args.skip_quota_check:
                # An estimate: a successor, a control, an ID lookup and one history list page.
                ensure_headroom(expected_requests=4 * len(source_failures), corpus="ordinances")
            quota = _QuotaBatch()
            try:
                verified = source_errors.verify(source_failures, entries, current, args.published_repo,
                                                quota.record_attempt, unresolved)
            finally:
                quota.flush()
            if args.max_new_details == 1:
                for serial in verified.keys() & unresolved.keys():
                    verified[serial]["fresh_next"] = True
            unresolved.update(verified)
        cache.save_unresolved(unresolved)
    logger.info(
        "ordinance fetch done: cached=%s fetched=%s no_result=%s known_failures=%s unresolved_history=%s errors=%s",
        cached,
        fetched,
        no_result,
        known,
        len(unresolved),
        errors,
    )
    _exit_if_errors(errors)
    if not complete:
        raise SystemExit("ordinance list is incomplete. The received details are in the cache.")
    if not_found:
        raise SystemExit(f"ordinance details gave HTTP 404: not_found={not_found}. The next run tries them again.")


if __name__ == "__main__":
    main()
