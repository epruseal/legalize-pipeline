"""Check repeated ordinance CDATA errors against live inventories and publication history."""

import logging
import subprocess
from collections import defaultdict
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime
from heapq import nsmallest
from pathlib import Path
from xml.etree import ElementTree

import requests

from core.quota_run import QuotaError

from . import cache, deferred_revisions, detail_failure_allowlist
from .api_client import (
    NoResultError,
    live_detail,
    search_ordinances,
    validate_recovery,
)
from .git_engine import committed_metadata

logger = logging.getLogger(__name__)
SERIAL = "자치법규일련번호"
IDENTITY = "자치법규ID"
DAY = "공포일자"
ORG = "지자체기관명"
CONTROL_LIMIT = 5


def published_serials(repo: Path) -> set[str]:
    shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=repo, text=True)
    if shallow.strip() != "false":
        raise RuntimeError("Full published ordinance history required")
    published, _ = committed_metadata(repo)
    if not published:
        raise RuntimeError("Could not read published ordinance revisions")
    return published


def _confirm_inactive(row: dict, attempt: Callable[[], None]) -> None:
    """Without a later date, corroborate both the ID absence and exact history row."""
    try:
        live_detail(row[IDENTITY], on_request_attempt=attempt)
    except NoResultError:
        pass
    else:
        raise RuntimeError(f"Unexpected current ordinance for {row[SERIAL]}")
    page = 1
    while True:
        attempt()  # Count one request for each list page, as the list fetch does. Retries are not counted.
        result = search_ordinances(nw="2", date_range=f"{row[DAY]}~{row[DAY]}", display=500, page=page)
        if any(all(item.get(key) == row[key] for key in (IDENTITY, SERIAL, ORG, DAY))
               for item in result["ordinances"]):
            return
        if page * 500 >= result["totalCnt"]:
            raise RuntimeError(f"Unconfirmed historical ordinance {row[SERIAL]}")
        page += 1


def _controls(row: dict, candidates: list[dict]) -> list[dict]:
    """Order the other ordinances of the agency: the same day first, then the same type by distance."""
    issued = date.fromisoformat(row[DAY])
    ranked = []
    for item in candidates:
        if item[IDENTITY] == row[IDENTITY]:
            continue
        if item[DAY] == row[DAY]:
            ranked.append((-1, item))
            continue
        if item["자치법규종류"] != row["자치법규종류"]:
            continue
        try:
            ranked.append((abs(date.fromisoformat(item[DAY]) - issued).days, item))
        except ValueError:
            continue  # Some unrelated older listings have invalid calendar dates.
    return [item for _, item in nsmallest(CONTROL_LIMIT, ranked, key=lambda pair: pair[0])]


def verify(errors: dict[str, str], history: list[dict], current: list[dict],
           repo: Path, attempt: Callable[[], None], unresolved: Collection[str] = ()) -> dict[str, dict]:
    """Verify all errors or raise. ``unresolved`` holds the serials that are still without an original."""
    published = published_serials(repo)
    if not current or any(not row.get(SERIAL) or not row.get(IDENTITY) for row in current):
        raise RuntimeError("Incomplete current ordinance inventory")
    deferred = set(deferred_revisions.load_entries())
    protected = published | {row[SERIAL] for row in current} | deferred
    rows = {row[SERIAL]: row for row in history if row.get(SERIAL) in errors}
    if (rows.keys() != errors.keys() or protected.intersection(errors)
            or sum(r.get(SERIAL) in errors for r in history) != len(errors)):
        raise RuntimeError(f"Cannot defer protected or unlisted ordinances: {sorted(errors)}")

    # A revision without an original cannot show that the source works. Old records can remain
    # after a recovery, so a cached original makes the revision usable again.
    unusable = errors.keys() | set(unresolved) | deferred
    no_result = cache.load_no_result_serials()

    def usable(serial: str) -> bool:
        return serial not in unusable and (
            not (serial in no_result or detail_failure_allowlist.is_listed(serial))
            or cache.get_detail(serial, historical=True) is not None
        )

    identities = {row.get(IDENTITY) for row in rows.values()}
    agencies = {row.get(ORG) for row in rows.values()}
    versions = defaultdict(list)
    active = defaultdict(list)
    controls = defaultdict(list)
    for row in current:
        if row[IDENTITY] in identities:
            active[row[IDENTITY]].append(row)
    for row in history:
        if row.get(IDENTITY) in identities:
            versions[row[IDENTITY]].append(row)
        if (row.get(ORG) in agencies and row.get(SERIAL) and usable(row[SERIAL])
                and row.get(IDENTITY) and row.get(DAY) and row.get("제개정구분명") != "폐지"):
            controls[row[ORG]].append(row)

    verified = {}
    healthy = set()
    broken = set()

    def key(item: dict) -> tuple:
        # The lists can disagree on the ID of a serial, so a serial alone does not name an original.
        return item[SERIAL], item[IDENTITY], item[DAY], item.get("제개정구분명") == "폐지"

    def probe(item: dict) -> None:
        if key(item) not in healthy:
            raw = live_detail(item[IDENTITY], mst=item[SERIAL], on_request_attempt=attempt)
            validate_recovery(item, raw)
            healthy.add(key(item))

    def working_control(row: dict) -> dict:
        # One valid original is enough, so a bad candidate must not block the others. It can be a
        # CDATA error without a record yet, an original without a body, an unknown encoding, or a revision
        # that is gone.
        for item in _controls(row, controls[row[ORG]]):
            if key(item) in broken:
                continue
            try:
                probe(item)
            except QuotaError:
                raise
            except (requests.RequestException, ElementTree.ParseError, LookupError, RuntimeError, ValueError) as exc:
                logger.warning("Cannot use ordinance MST=%s as a control: %s", item[SERIAL], exc)
                broken.add(key(item))
                continue
            return item
        raise RuntimeError(f"No independent control for ordinance {row[SERIAL]}")

    for serial, row in rows.items():
        if (not all(row.get(k) for k in (IDENTITY, ORG, DAY, "자치법규종류", "제개정구분명"))
                or row["제개정구분명"] == "폐지" or cache.get_detail(serial, historical=True) is not None):
            raise RuntimeError(f"Cannot defer ordinance {serial}")
        identity = row[IDENTITY]
        family = versions[identity]
        if len(active[identity]) > 1:
            raise RuntimeError(f"Ambiguous ordinance inventory for {serial}")
        if not active[identity] and not any(r[DAY] > row[DAY] for r in family):
            repeals = [r for r in family if r[DAY] == row[DAY] and r["제개정구분명"] == "폐지"]
            if len(family) > 1 and not repeals:
                raise RuntimeError(f"No verified successor to ordinance {serial}")
            _confirm_inactive(row, attempt)
            for other in repeals:
                probe(other)
        else:
            successor = max(active[identity] or family, key=lambda r: r[DAY])
            if successor[DAY] <= row[DAY] or successor[SERIAL] in errors:
                raise RuntimeError(f"No verified successor to ordinance {serial}")
            probe(successor)

        control = working_control(row)
        verified[serial] = {"id": identity, "reason": "upstream_invalid_xml_character",
                            "sha256": errors[serial], "checked_at": datetime.now(UTC).isoformat()}
        logger.warning("Unresolved historical ordinance MST=%s: upstream CDATA error, control=%s; will retry",
                       serial, control[SERIAL])
    return verified


def reconcile(pending: dict[str, dict], history: list[dict]) -> None:
    """Retire evidence only once the exact revision has a valid original."""
    rows = {r[SERIAL]: r for r in history if r.get(SERIAL) in pending}
    for serial in list(pending):
        row = rows.get(serial)
        if not row or row[IDENTITY] != pending[serial]["id"]:
            raise RuntimeError(f"Unresolved ordinance missing or changed in history: {serial}")
        raw = cache.get_detail(serial, historical=True)
        if raw is not None:
            validate_recovery(row, raw)
            del pending[serial]


def select_batch(missing: list[dict], pending: dict[str, dict], limit: int) -> list[dict]:
    """Rotate retry work by last check and reserve room for fresh revisions."""
    if limit <= 0:
        return []
    if not pending or len(missing) <= limit:
        return missing[:limit]
    retry = [r for r in missing if r.get(SERIAL) in pending]
    retry.sort(key=lambda r: pending[r[SERIAL]]["checked_at"])
    fresh = [r for r in missing if r.get(SERIAL) not in pending]
    if limit == 1 and fresh and any(record.pop("fresh_next", False) for record in pending.values()):
        return fresh[:1]
    slots = min(len(retry), max(1, limit // 2, limit - len(fresh)))
    return retry[:slots] + fresh[:limit - slots]
