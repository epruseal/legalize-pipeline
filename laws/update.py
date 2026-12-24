"""Incremental updater for new/amended laws.

Uses search API to find recently changed laws, then fetches and commits
only the new versions directly (no full history traversal). It also compares
the upstream list of current laws with Git and publishes the missing versions.

Usage (from legalize-pipeline root):
    python -m laws.update                    # Update recent laws (default 14 days)
    python -m laws.update --days 30          # Look back 30 days
    python -m laws.update --law-type 법률    # Only 법률
    python -m laws.update --dry-run          # Preview only
"""

import argparse
import logging
from collections import Counter
from datetime import datetime, timedelta

from core.attachments import MAX_NO_RESPONSE, AttachmentCacheError, AttachmentPending, Fetcher, PreparationOptions, add_preparation_arguments, apply_preparation_arguments, configure_preparation_rendering, effective_rendering, log_attachment_failures, prepare_attachments
from .attachments import CORPUS as ATTACHMENT_CORPUS
from .api_client import MissingLawIdError, NoResultError, get_law_detail, get_law_history, require_law_id, search_laws
from .audit_history_vs_git import DEFAULT_RECENT_DAYS, audit as audit_history_vs_git
from . import current_list, detail_failure_allowlist
from .checkpoint import get_last_update, get_processed_msts, mark_processed, set_last_update
from .config import KR_DIR, LAW_API_KEY
from .converter import (
    entry_sort_key,
    format_date,
    get_group_and_filename,
    select_law_path,
    law_to_markdown,
    reset_path_registry,
)
from .failures import clear_failed
from .git_engine import commit_law
from .holds import Failure, blocking_reason, clear_held, is_newer, row_order, save_held
from core.git_engine import commit_exists, require_own_repository
from core.listing import ListCount
from .import_laws import OlderRevision, RebuildRequired, PublicationWriteError, PathCollision, build_commit_msg, migrate_law_path, pending_law_metadata, require_monotonic_revision
from core.recovery import RecoveryPending, RecoveryStateError, defer_revision, require_resolved
from core.publication import PublicationReadError, document_fields, publication_state

logger = logging.getLogger(__name__)


class IncompleteUpdate(RuntimeError):
    """The run published the other laws, but some versions are unavailable."""


def _markdown_law_id(md_file) -> str:
    try:
        raw = md_file.read_bytes()
        raw.decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise PublicationReadError("Cannot read law path owner") from exc
    return str(document_fields(raw).get("법령ID") or "")


def _find_existing_path_for_law_id(law_name: str, law_type: str, law_id: str) -> str | None:
    """Return the relative path of an existing on-disk file matching ``law_id``.

    ``update.py`` runs with an empty ``PathRegistry`` every invocation, so
    ``get_law_path`` cannot honor the compiler's first-write-wins reverse
    index across runs. Without this lookup, a law whose canonical path was
    previously qualified (e.g. ``법률(법률).md``) or whose ``법령구분`` shifted
    (e.g. ``기획재정부령`` → ``재정경제부령``), or whose title changes enough
    to compute a new group directory, gets a *new* file written at the
    freshly computed canonical path, while the old file is left behind as an
    orphan. ``laws.validate`` then fails because two files share one MST and
    only one survives ``generate_metadata``'s MST-keyed dict.

    The fix mirrors compiler::PathRegistry's ``_by_id`` semantics by
    consulting the file system: prefer the expected group directory for the
    common law-type rename case, then fall back to all ``kr/**/*.md`` files
    for law title renames that move the group directory.
    """
    if not law_id or not str(law_id).strip():
        return None

    group, _ = get_group_and_filename(law_name, law_type)
    group_dir = KR_DIR / group
    candidates = []
    if group_dir.is_dir():
        candidates.extend(sorted(group_dir.glob("*.md")))
    candidates.extend(
        md_file
        for md_file in sorted(KR_DIR.rglob("*.md"))
        if md_file.parent != group_dir
    )

    for md_file in candidates:
        if _markdown_law_id(md_file) == str(law_id):
            return str(md_file.relative_to(KR_DIR.parent))

    return None


def _current_law_path(law_name: str, law_type: str, law_id: str, preview=None) -> str:
    """Return the natural current-name path, avoiding different-ID collisions."""

    def owner(path: str) -> str | None:
        if preview and path in preview:
            return preview[path]
        target = KR_DIR.parent / path
        if not target.exists():
            return None
        return _markdown_law_id(target)

    return select_law_path(law_name, law_type, str(law_id or ""), owner)


def _resolve_write_path_for_law(
    law_name: str,
    law_type: str,
    law_id: str,
    *,
    dry_run: bool = False,
    metadata: dict | None = None,
    mst: str = "",
    attachment_preparation: PreparationOptions | None = None,
    selected_path: str | None = None,
) -> tuple[str, list[str]]:
    """Return write path and extra paths needed to commit path migration.

    Existing same-ID files are moved to the current-name path instead of
    preserving stale title/ministry paths. This prevents future path drift
    like 법률 files remaining under a pre-rename directory while 시행령 and
    시행규칙 are written under the current directory.
    """

    existing_path = _find_existing_path_for_law_id(law_name, law_type, law_id) if law_id else None
    current_path = selected_path or _current_law_path(law_name, law_type, law_id)
    if metadata is not None and not dry_run:
        for protected in dict.fromkeys([current_path, *([existing_path] if existing_path else [])]):
            require_monotonic_revision(protected, metadata, mst)
    if attachment_preparation is not None and not dry_run:
        prepare_attachments(ATTACHMENT_CORPUS, [mst], attachment_preparation)
    if not existing_path or existing_path == current_path:
        return current_path, []

    logger.info("Moving law_id=%s path: %s -> %s", law_id, existing_path, current_path)
    if not dry_run:
        migrate_law_path(KR_DIR.parent, existing_path, current_path)
    elif (KR_DIR.parent / existing_path).exists():
        logger.info("[DRY-RUN] would move %s -> %s", existing_path, current_path)
    return current_path, [existing_path]


def _commit_exists_for_mst(mst: str) -> bool:
    return commit_exists(KR_DIR.parent, f"법령MST: {mst}")


def _append_missing_cache_history_msts(
    all_laws: list[dict],
    seen_msts: set[str],
    *,
    published_msts: set[str],
    recent_days: int = DEFAULT_RECENT_DAYS,
) -> int:
    """Append valid-detail history MSTs that are cached but absent from Git.

    Also append the unpublished versions between the published one and such an MST. Their details are
    not in the cache. Without them as candidates, a newer version could pass an unavailable one (#215).
    """

    report = audit_history_vs_git(recent_days=recent_days)
    cached = [record for record in report.missing_in_git_with_valid_detail if record.mst and record.mst not in seen_msts]
    if not cached:
        return 0
    lists: dict[str, list] = {}
    for record in report.missing_in_git_without_valid_detail:
        if record.mst not in published_msts:
            lists.setdefault(record.history_file, []).append(record)
    heads = current_list.published_heads({record.law_id for record in cached})
    added = 0
    for newest in cached:
        limit = row_order(_history_row(newest))
        for record in [newest, *lists.get(newest.history_file, [])]:
            row = _history_row(record)
            order = row_order(row)
            if record.mst in seen_msts or record is not newest and not (
                    is_newer(row, heads.get(newest.law_id)) and (order is None or limit is None or order < limit)):
                continue
            all_laws.append(row)
            seen_msts.add(record.mst)
            added += 1
    return added


def _history_row(record) -> dict:
    return {
        "법령일련번호": record.mst,
        "법령명한글": record.law_name,
        "제개정구분명": record.amendment,
        "법령구분": record.law_type,
        "공포일자": record.promulgation_date,
        "공포번호": record.promulgation_number,
        "시행일자": "",
    }


def update(
    days: int = 14,
    law_type_filter: str | None = None,
    dry_run: bool = False,
    max_pages: int = 50,
    augment_history: bool = True,
    backfill_discovered_history: bool = True,
    backfill_missing_from_cache: bool = False,
    cache_backfill_recent_days: int = DEFAULT_RECENT_DAYS,
    attachment_preparation: PreparationOptions | None = None,
    compiler_manifest=None,
    compiler_attachments: str | None = None,
    compare_current: bool = False,
) -> int:
    """Query API for recently amended laws and import their latest versions."""
    if not dry_run:
        clear_held()  # A run that stops leaves no file, so that the audit fails.
    from core.compiler_handoff import require_compiler_handoff
    require_compiler_handoff(KR_DIR.parent, "laws", manifest=compiler_manifest, attachments=compiler_attachments,
                             planned_rendering=effective_rendering(prepare=attachment_preparation is not None))
    if attachment_preparation is not None and (not dry_run or compiler_manifest is not None):
        configure_preparation_rendering(dry_run=dry_run)
    from core.recovery import pending
    pending(KR_DIR.parent)
    if not LAW_API_KEY:
        # Stop before main() writes metadata.json (#143).
        logger.error("No API key (LAW_OC) configured. Cannot update.")
        raise SystemExit(1)

    reset_path_registry()
    if not dry_run:
        from .import_laws import strict_ledgers
        strict_ledgers()

    last = get_last_update()
    fallback_since = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    since = min(last.replace("-", ""), fallback_since) if last else fallback_since
    today = datetime.now().strftime("%Y%m%d")

    logger.info(f"Searching amendments from {since} to {today}")

    # Collect all search results with their MSTs.
    # Bounded-iteration invariant: abort if pagination exceeds max_pages to
    # catch pagination regressions loudly (mirror of fetch_cache.py's invariant).
    all_laws: list[dict] = []
    count = ListCount("법령일련번호")
    page = 1
    while True:
        result = search_laws(query="", page=page, display=100, date_from=since, date_to=today)
        all_laws.extend(law for law in result["laws"] if law.get("법령일련번호"))
        count.add(result["laws"], result["totalCnt"])
        if page * 100 >= count.total:
            break
        if page >= max_pages:
            raise RuntimeError(
                f"laws.update pagination exceeded max_pages={max_pages} "
                f"(totalCnt={result['totalCnt']}, collected={len(all_laws)}). "
                f"Likely pagination regression, unexpected window size, or backfill — "
                f"raise --max-pages explicitly if this is intentional."
            )
        page += 1
    list_error = None
    if not count.complete:
        # Publish the received laws first. The comparison or the next search of the last --days finds the others (#212).
        list_error = current_list.LawListError(f"The list of the date search is incomplete: {count}")
        logger.error("%s", list_error)

    # lsHistory augmentation: lawSearch.do omits 타법개정 MSTs (whose 제개정구분 is
    # empty on the server), so for each law surfaced by the search, refresh its
    # amendment history from lsHistory and pick up any sibling MSTs that fall in
    # the [since, today] window. When a newly surfaced law reveals older history
    # whose commit is absent, backfill those MSTs too; otherwise window-bounded
    # daily updates can permanently miss historical entries discovered late.
    published_msts = current_list.published_msts()
    failures: list[Failure] = []
    discovered: set[str] = set()  # unpublished MSTs outside the search window
    if augment_history:
        searched = {law["법령일련번호"]: law.get("법령명한글", "") for law in all_laws}
        seen_msts = set(searched)
        unique_names = {law.get("법령명한글", "") for law in all_laws if law.get("법령명한글")}
        added = 0
        backfilled = 0
        history_errors = 0
        history_names = sorted(unique_names)
        for index, name in enumerate(history_names, 1):
            if index == 1 or index % 5 == 0:
                logger.info(
                    "lsHistory augmentation progress: %s/%s laws (errors=%s)",
                    index,
                    len(history_names),
                    history_errors,
                )
            try:
                history = get_law_history(name, refresh=True, write_cache=False) if dry_run else get_law_history(name, refresh=True)
            except Exception as e:
                logger.warning(f"lsHistory refresh failed for {name}: {e}")
                history_errors += 1
                failures.append(Failure({"법령명한글": name}, "", f"no version list for {name}: {e}"))
                continue
            missing = {mst for mst, title in searched.items() if title == name} - {
                entry.get("법령일련번호") for entry in history}
            if missing:
                # Versions between the published one and the missing one can also be absent.
                reason = f"incomplete version list for {name}: no MST {', '.join(sorted(missing))}"
                logger.warning("%s", reason)
                history_errors += 1
                failures.append(Failure({"법령명한글": name}, "", reason))
            for entry in history:
                mst = entry.get("법령일련번호", "")
                prom = entry.get("공포일자", "")
                if not mst or mst in seen_msts:
                    continue
                in_window = since <= prom <= today
                backfill_missing = (
                    backfill_discovered_history
                    and not in_window
                    and mst not in published_msts
                )
                if not in_window and not backfill_missing:
                    continue
                all_laws.append({
                    "법령일련번호": mst,
                    "법령명한글": entry.get("법령명한글", ""),
                    "제개정구분명": entry.get("제개정구분명", ""),
                    "공포일자": prom,
                    "공포번호": entry.get("공포번호", ""),
                    "시행일자": entry.get("시행일자", ""),
                })
                seen_msts.add(mst)
                if backfill_missing:
                    discovered.add(mst)
                    backfilled += 1
                else:
                    added += 1
        logger.info(
            f"lsHistory augmentation: +{added} window MSTs, +{backfilled} backfill MSTs "
            f"from {len(unique_names)} laws "
            f"(errors={history_errors})"
        )

    if backfill_missing_from_cache:
        seen_msts = {law.get("법령일련번호", "") for law in all_laws}
        backfilled = _append_missing_cache_history_msts(
            all_laws,
            seen_msts,
            published_msts=published_msts,
            recent_days=cache_backfill_recent_days,
        )
        logger.info(
            f"cache history backfill: +{backfilled} MSTs absent from Git"
        )

    # The search window misses a law that comes into force late, and a law of a long outage (#182).
    # The comparison is last, so that a held law also stops the candidates of the other sources.
    comparison = None
    if compare_current and law_type_filter:
        logger.info("Skip the current law comparison: --law-type selects a part of the laws")
    elif compare_current and not publication_state(KR_DIR.parent).records:
        # Each version of each law is unpublished. The comparison would request all of them and keep them in memory.
        logger.warning("Skip the current law comparison: the repository has no published law. Run laws.import_laws first.")
    elif compare_current:
        try:
            comparison = current_list.compare(current_list.fetch_current_laws())
        except current_list.CurrentListError as exc:
            # Publish the other candidates first. The search window can pass them before the next good run.
            logger.error("Cannot compare the current laws: %s", exc)
            list_error = list_error or exc
        else:
            seen_msts = {law.get("법령일련번호", "") for law in all_laws}
            all_laws.extend(version.row for mst, version in comparison.versions.items() if mst not in seen_msts)
    held = comparison.held if comparison else {}
    held_msts: dict[str, str] = {}
    selected = comparison.versions if comparison else {}

    # Checkpoints are only a cursor for the search window. Commit existence
    # must come from Git so a freshly cloned/generated result repo converges
    # even if the local checkpoint is stale or ahead.
    def order(law: dict):
        version = selected.get(law.get("법령일련번호", ""))
        if version:
            law = {**law, **version.sort_fields}
        return entry_sort_key(law.get("공포일자", ""), law.get("법령명한글", ""),
                              law.get("공포번호", ""), law.get("법령일련번호", ""))

    new_laws = sorted(all_laws, key=order)

    logger.info(f"Found {len(all_laws)} results, {len(new_laws)} commit candidates")

    committed = 0
    attachment_failures: Counter = Counter()
    attachment_fetcher = Fetcher()  # One for all laws, so the limit of the tries is for the run.
    pending_documents = 0
    errors = 0
    preview_owners = {}
    selected_candidates = False
    for i, law in enumerate(new_laws, 1):
        mst = law["법령일련번호"]
        name = law.get("법령명한글", "")

        file_path = None
        version = selected.get(mst)
        # A row of a version list from the other sources has no 법령ID.
        law_id = version.row["법령ID"] if version else law.get("법령ID", "")
        try:
            blocked = version and (held.get(law_id) or blocking_reason(failures, law_id, name))
            if blocked:
                held[law_id] = held_msts[mst] = blocked
                logger.warning("Hold MST=%s law_id=%s (%s): %s", mst, law_id, name, blocked)
                continue
            if version and not dry_run:
                # Publish the detail that the comparison checked. A second request can give a different answer.
                current_list.store_detail(mst, version.raw_xml)
            # A matching MST commit is immutable. Check before resolving paths or
            # rewriting Markdown so duplicate search results cannot leave dirty,
            # uncommitted files behind when commit_law's defensive dedup skips.
            detail = get_law_detail(mst, write_cache=False) if dry_run or held or failures else get_law_detail(mst)
            meta = require_law_id(detail)["metadata"]
            discovered.discard(mst)  # A failure after this point keeps the exit code of 0.
            from .import_laws import _published_or_exact, finalize_revision, require_clean_documents
            law_type = meta.get("법령구분", "")

            fetched_name = meta.get("법령명한글", name)
            law_id = meta.get("법령ID", "")
            blocked = held.get(law_id) or blocking_reason(failures, law_id, name)
            if (held or failures) and not dry_run and not blocked:
                current_list.store_detail(mst, detail["raw_xml"])
            meta["제개정구분"] = law.get("제개정구분명", meta.get("제개정구분", ""))
            if not meta.get("공포번호"):
                meta["공포번호"] = law.get("공포번호", "")
            file_path = _current_law_path(fetched_name, law_type, law_id, preview_owners)
            selected_type = not law_type_filter or law_type_filter == law_type
            from .import_laws import prepare_revision
            complete, content = prepare_revision(mst, meta, file_path, selected_type, lambda: law_to_markdown(detail))
            if complete:
                if not dry_run:
                    finalize_revision(mst, meta)
                selected_candidates |= selected_type
                continue
            if not selected_type:
                continue
            if blocked:
                # A newer version would make the unavailable version impossible to append.
                held[law_id] = held_msts[mst] = blocked
                logger.warning("Hold MST=%s law_id=%s (%s): %s", mst, law_id, fetched_name, blocked)
                continue
            selected_candidates = True
            if attachment_preparation is not None and not dry_run:
                try:
                    attachment_failures.update(prepare_attachments(
                        ATTACHMENT_CORPUS, [mst], attachment_preparation, attachment_fetcher))
                except AttachmentPending:
                    pending_documents += 1
                    if attachment_fetcher.no_response >= MAX_NO_RESPONSE:
                        break
                if pending_documents:
                    # Publish nothing more. Only try the other attachments, so that one waiting period covers all.
                    continue
                complete, content = prepare_revision(mst, meta, file_path, True, lambda: law_to_markdown(detail))
                if complete:
                    finalize_revision(mst, meta)
                    continue
            if content is None:
                content = law_to_markdown(detail)
            file_path, extra_commit_paths = _resolve_write_path_for_law(
                fetched_name,
                law_type,
                law_id,
                dry_run=dry_run,
                metadata=meta,
                mst=mst,
                attachment_preparation=None,
                selected_path=file_path,
            )
            abs_path = KR_DIR.parent / file_path

            prom_date = format_date(meta.get("공포일자", ""))

            if dry_run:
                preview_owners[file_path] = law_id
                logger.info(f"  [{i}/{len(new_laws)}] [DRY-RUN] MST={mst} {prom_date} {fetched_name} -> {file_path}")
                continue

            if comparison:
                comparison.record(mst)
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_text(content, encoding="utf-8")

            commit_msg = build_commit_msg(fetched_name, law_type, mst, meta)
            if not prom_date or len(prom_date) != 10:
                prom_date = "2000-01-01"

            try:
                result = commit_law(
                    file_path, commit_msg, prom_date, mst,
                    skip_dedup=False, extra_paths=extra_commit_paths,
                )
            except PublicationReadError:
                raise
            except Exception as exc:
                raise PublicationWriteError("Publication commit failed") from exc
            if result:
                from .import_laws import finalize_revision
                finalize_revision(mst, meta)
                committed += 1
                logger.info(f"  [{i}/{len(new_laws)}] Committed MST={mst} {prom_date} {fetched_name}")

        except OlderRevision:
            from core.publication import published
            if not dry_run and not published(KR_DIR.parent, "laws", str(meta.get("법령ID") or ""), mst):
                defer_revision(KR_DIR.parent, "laws", mst, pending_law_metadata(mst, meta, file_path))
            continue
        except (PublicationReadError, PathCollision, PublicationWriteError, RebuildRequired, AttachmentCacheError, RecoveryStateError):
            # A damaged attachment cache stops the build. Do not record or quarantine it.
            raise
        except ValueError as e:  # empty body (P1)
            if dry_run:
                logger.warning("Dry-run validation failed for MST %s", mst)
                continue
            from .import_laws import strict_ledgers
            strict_ledgers()
            from .failures import log_failure, mark_failed, mark_failed_and_quarantine
            log_failure("update", str(mst), name, e)
            if file_path is not None:
                mark_failed_and_quarantine(
                    mst=str(mst), reason="empty_body", detail=str(e),
                    path=KR_DIR.parent / file_path,
                    step="update", law_name=name,
                )
            else:
                mark_failed(mst=str(mst), reason="empty_body", detail=str(e),
                            step="update", law_name=name)
            errors += 1
        except Exception as e:  # all other failures (P3)
            # Upstream never gives these versions, so they must not hold the newer versions.
            if isinstance(e, NoResultError) or detail_failure_allowlist.accepted_entry(mst, e) is not None:
                logger.warning("Skip MST=%s (%s), upstream never gives it: %s", mst, name, e)
                continue  # No failure record: no run would renew it, and then the delta gate stops the push.
            if mst not in published_msts:
                failures.append(Failure(law, law_id, f"MST {mst} failed: {e}"))
                if comparison:
                    comparison.reasons.setdefault(mst, failures[-1].reason)
                if isinstance(e, MissingLawIdError):
                    discovered.discard(mst)  # An answer without a 법령ID keeps the exit code of 0 (#205).
            if dry_run:
                logger.warning("Dry-run update failed for MST %s", mst)
                continue
            from .import_laws import strict_ledgers
            strict_ledgers()
            from .failures import log_failure, classify, mark_failed
            log_failure("update", str(mst), name, e)
            mark_failed(mst=str(mst), reason=classify(e), detail=str(e),
                        step="update", law_name=name)
            errors += 1
        finally:
            # Skipped candidates leave through continue, so the progress line is here.
            if i % 50 == 0:
                logger.info(f"Progress: {i}/{len(new_laws)} (committed={committed}, errors={errors})")

    if attachment_preparation is not None and not dry_run:
        # Documents published before a pending one also need this line.
        log_attachment_failures(ATTACHMENT_CORPUS, attachment_failures)
    if pending_documents:
        raise AttachmentPending(f"laws: {pending_documents} documents have pending attachments. The next run tries again.")
    if not dry_run and selected_candidates:
        set_last_update(format_date(today))

    if comparison and not dry_run:
        current_list.report_unpublished(comparison)
    # The other failures keep the exit code of 0. To fail on all of them, use `errors or failures or held`
    # and remove the two `discard` lines above (#215).
    lost = [failure.row["법령일련번호"] for failure in failures if failure.row.get("법령일련번호") in discovered]
    if lost:
        logger.error("Unpublished versions without a detail: MST %s", ", ".join(lost))
    logger.info(f"Update done: committed={committed}, errors={errors}, held={len(held)}")
    if not dry_run:
        save_held(held_msts)
        require_resolved(KR_DIR.parent, committed=committed)
    if list_error is not None:
        raise list_error
    if lost:
        raise IncompleteUpdate(f"laws: {len(lost)} unpublished versions have no detail. The next run tries again.")
    return committed


def main():
    parser = argparse.ArgumentParser(description="Incremental law updater")
    parser.add_argument("--days", type=int, default=14, help="Look back N days (default: 14)")
    parser.add_argument("--law-type", help="Filter by 법령구분 (e.g., 법률)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--max-pages",
        type=int,
        default=50,
        help=(
            "Abort if pagination exceeds N pages (100 items/page). "
            "Default 50 = 5000 items, sized for daily cron. "
            "Raise for backfill (e.g. --days 3650 --max-pages 500)."
        ),
    )
    parser.add_argument(
        "--no-augment-history",
        action="store_true",
        help=(
            "Disable the lsHistory augmentation pass that catches 타법개정 MSTs "
            "missed by lawSearch.do. Only use when troubleshooting — default on."
        ),
    )
    parser.add_argument(
        "--no-backfill-discovered-history",
        action="store_true",
        help=(
            "Do not import older missing MSTs discovered while refreshing histories "
            "for laws in the update window. Default on to prevent historical gaps."
        ),
    )
    parser.add_argument(
        "--backfill-missing-from-cache",
        action="store_true",
        help=(
            "Audit cached history against Git and import every missing MST that "
            "can be appended in revision order. An older missing MST requires a full rebuild."
        ),
    )
    parser.add_argument(
        "--cache-backfill-recent-days",
        type=int,
        default=DEFAULT_RECENT_DAYS,
        help=(
            "Recent-days window used only for cache-backfill audit reporting "
            f"(default: {DEFAULT_RECENT_DAYS})."
        ),
    )
    parser.add_argument(
        "--no-compare-current",
        action="store_true",
        help=(
            "Do not compare the upstream list of current laws with Git. Only use when "
            "troubleshooting: laws that come into force after the search window stay unpublished."
        ),
    )
    from core.compiler_handoff import add_compiler_arguments
    add_compiler_arguments(parser)
    add_preparation_arguments(parser)
    args = parser.parse_args()
    if not args.dry_run:
        require_own_repository(KR_DIR.parent)
    from core.compiler_handoff import require_compiler_handoff
    require_compiler_handoff(KR_DIR.parent, "laws", manifest=args.compiler_manifest,
                             attachments=args.compiler_attachments,
                             planned_rendering=effective_rendering(prepare=args.prepare_attachments, requested=args.attachments))
    attachment_preparation = apply_preparation_arguments(args)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from core.publication import source_tip
    initial_tip = source_tip(KR_DIR.parent)
    try:
        committed = update(
            days=args.days,
            law_type_filter=args.law_type,
            dry_run=args.dry_run,
            max_pages=args.max_pages,
            augment_history=not args.no_augment_history,
            backfill_discovered_history=not args.no_backfill_discovered_history,
            backfill_missing_from_cache=args.backfill_missing_from_cache,
            cache_backfill_recent_days=args.cache_backfill_recent_days,
            compare_current=not args.no_compare_current,
            attachment_preparation=attachment_preparation,
            compiler_manifest=args.compiler_manifest,
            compiler_attachments=args.compiler_attachments,
        )
    except PublicationReadError:
        raise
    except (RecoveryPending, current_list.LawListError, IncompleteUpdate):
        if not args.dry_run:
            from .generate_metadata import save_if_published
            save_if_published(KR_DIR.parent)
        raise
    except (PathCollision, PublicationWriteError):
        if not args.dry_run and source_tip(KR_DIR.parent) != initial_tip:
            from .generate_metadata import save_if_published
            save_if_published(KR_DIR.parent)
        raise
    except RebuildRequired as exc:
        raise SystemExit(str(exc)) from exc

    if not args.dry_run:
        from .generate_metadata import save_if_published
        save_if_published(KR_DIR.parent)

    logger.info(f"Update complete: {committed} laws committed")


if __name__ == "__main__":
    main()
