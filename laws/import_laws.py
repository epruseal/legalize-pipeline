"""Import laws from law.go.kr OpenAPI.

Usage (from legalize-pipeline root):
    python -m laws.import_laws                          # Import all laws
    python -m laws.import_laws --law-type 법률           # Import 법률 only
    python -m laws.import_laws --law-type 대통령령       # Import 대통령령 only
    python -m laws.import_laws --limit 10 --dry-run     # Preview first 10
    python -m laws.import_laws --csv doc/references/법령검색목록.csv  # CSV fallback
"""

import argparse
import csv
import logging
import sys
import subprocess
from pathlib import Path

import yaml

from core.attachments import AttachmentCacheError, add_rendering_argument, apply_rendering_argument
from core.recovery import RecoveryPending, RecoveryStateError, defer_revision, pending, require_resolved
from core.git_engine import require_own_repository
from core.publication import PublicationReadError
from . import cache
from .api_client import get_cached_law_detail, get_law_detail, get_law_history, search_laws
from .checkpoint import get_processed_msts, mark_processed
from .config import KR_DIR, LAW_API_KEY
from .converter import (
    entry_sort_key,
    format_date,
    get_law_path,
    law_path_candidates,
    select_law_path,
    law_to_markdown,
    normalize_law_name,
    parse_departments,
    plan_current_law_paths,
    PathCollision,
    require_path_identity,
    revision_order,
    revision_value,
    reset_path_registry,
)
from .fetch_cache import fetch_all_msts
from .git_engine import commit_law, head_law_version

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Commit message builder
# ---------------------------------------------------------------------------

class RebuildRequired(RuntimeError):
    """An older law revision requires insertion into rebuilt history."""


class OlderRevision(RebuildRequired):
    """The candidate predates the published revision."""


def _occupied_paths() -> dict[str, str]:
    from core.publication import document_fields
    occupied = {}
    for path in KR_DIR.rglob("*.md") if KR_DIR.exists() else []:
        try:
            raw = path.read_bytes()
            raw.decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise PublicationReadError("Cannot read occupied law document") from exc
        identity = str(document_fields(raw).get("법령ID") or "")
        occupied[str(path.relative_to(KR_DIR.parent))] = identity
    return occupied


class PublicationWriteError(RuntimeError):
    """A publication or its finalization failed."""


def strict_ledgers() -> None:
    from .checkpoint import load
    from .failures import _load
    try:
        load(strict=True)
        _load(strict=True)
    except Exception as exc:
        raise PublicationReadError("Cannot read publication ledgers") from exc


def finalize_revision(mst: str, metadata: dict | None = None) -> None:
    from .failures import clear_failed
    try:
        strict_ledgers()
        mark_processed(mst, strict=True)
        from .failures import _load
        canonical = str(revision_value(mst))
        aliases = []
        for key in _load(strict=True)["failed_msts"]:
            try:
                if str(revision_value(key)) == canonical:
                    aliases.append(key)
            except ValueError:
                continue
        for key in dict.fromkeys([mst, *aliases]):
            evidence = {"law_id": str((metadata or {}).get("법령ID") or ""),
                        "law_name": (metadata or {}).get("법령명한글") or (metadata or {}).get("법령명") or "",
                        "alias": str(key) != str(mst)}
            removed = clear_failed(key, strict=True, evidence=evidence)
            if key in aliases and not removed:
                logger.warning("Preserved unverified failure key %s", key)
    except PublicationReadError:
        raise
    except Exception as exc:
        raise PublicationWriteError("Cannot finalize published revision") from exc


def require_clean_documents() -> None:
    from core.publication import source_tip
    if not source_tip(KR_DIR.parent):
        return
    from .generate_metadata import _require_metadata_source
    _require_metadata_source(KR_DIR.parent)


def _clean_occupied_paths() -> dict[str, str]:
    """Check the documents against HEAD and return their 법령ID owners.

    It reads each document once for both results. Without a HEAD it skips
    the check like require_clean_documents.
    """
    from core.publication import source_tip
    if source_tip(KR_DIR.parent):
        from .generate_metadata import verified_occupied_paths
        occupied = verified_occupied_paths(KR_DIR.parent)
        if occupied is not None:
            return occupied
    return _occupied_paths()


def migrate_law_path(repo: Path, existing_path: str, current_path: str) -> None:
    """Stage a verified same-ID move before writing the new revision."""
    target = repo / current_path
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        command = (["git", "rm", "--force", existing_path] if target.exists()
                   else ["git", "mv", "-f", existing_path, current_path])
        subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise PublicationWriteError(f"Cannot move {existing_path} to {current_path}") from exc


def _commit_revision(file_path, message, date, mst, metadata, *, extra_paths=None):
    from core.publication import source_tip
    previous = source_tip(KR_DIR.parent)
    try:
        result = commit_law(file_path, message, date, mst, extra_paths=extra_paths)
    except PublicationReadError:
        raise
    except Exception as exc:
        changed = source_tip(KR_DIR.parent) != previous
        raise PublicationWriteError(f"Publication commit failed; HEAD changed={changed}") from exc
    if result:
        finalize_revision(metadata.get("_original_mst", mst), metadata)
    return result


def _published_or_exact(mst, metadata, file_path=None, content=None):
    from core.publication import published
    key = str(revision_value(mst))
    if published(KR_DIR.parent, "laws", str(metadata.get("법령ID") or ""), key):
        return True
    if file_path is not None and content is not None:
        from .git_engine import head_law_snapshot
        snapshot = head_law_snapshot(file_path)
        return snapshot is not None and snapshot[1] == content
    return False


def _title_fields(meta):
    return (meta.get("법령명한글") or meta.get("법령명", ""),
            meta.get("법령구분") or meta.get("법령구분명", ""))


def pending_law_metadata(mst, metadata, file_path, records=None):
    """Keep the original pending path for a verified older revision after a move."""
    candidate = {**metadata, "path": file_path}
    identity = str(metadata.get("법령ID") or "")
    if not identity.strip():
        return candidate
    if records is None:
        records = pending(KR_DIR.parent)
    for key, record in records.items():
        if not key.startswith("laws:") or revision_value(key[5:]) != revision_value(mst):
            continue
        old = record["metadata"]
        path = old.get("path")
        if not path or path == file_path or str(old.get("법령ID")) != identity:
            continue
        paths = law_path_candidates(*_title_fields(metadata), identity)
        if (record.get("reason") == "older_revision" and _title_fields(old) == _title_fields(metadata)
                and path in paths and file_path in paths):
            try:
                require_monotonic_revision(file_path, metadata, mst)
            except OlderRevision:
                candidate["path"] = path
    return candidate


def prepare_revision(mst, metadata, file_path, selected, render, *, previous_paths: list[str] | None = None):
    """Read candidate evidence before callers change publication state."""
    records = pending(KR_DIR.parent)
    occupied = _clean_occupied_paths()
    identity = str(metadata.get("법령ID") or "")
    if selected:
        # Only an exact HEAD match may finish an anonymous retry.
        if identity or occupied.get(file_path) != "":
            require_path_identity(file_path, identity, occupied)
        defer_revision(KR_DIR.parent, "laws", mst, pending_law_metadata(mst, metadata, file_path, records), check_only=True)
    if _published_or_exact(mst, metadata):
        return True, None
    try:
        content = render()
    except ValueError:
        content = None
    if content is not None and _published_or_exact(mst, metadata, file_path, content):
        return True, content
    if not selected:
        return False, None
    require_monotonic_revision(file_path, metadata, mst)
    if previous_paths is not None and identity.strip():
        previous_paths.extend(path for path, owner in occupied.items() if owner == identity and path != file_path)
    return False, content


def require_monotonic_revision(file_path: str, metadata: dict, mst: str) -> None:
    identity = str(metadata.get("법령ID") or "")
    occupied = _clean_occupied_paths()
    require_path_identity(file_path, identity, occupied)
    owned = {path for path, owner in occupied.items() if identity.strip() and owner == identity}
    if len(owned) > 1:
        raise PathCollision(f"Ambiguous previous law paths for {file_path}")
    candidate = revision_order(metadata.get("공포일자", ""), metadata.get("공포번호", ""), mst)
    for path in owned | {file_path}:
        version = head_law_version(path)
        if version is not None and candidate < revision_order(*version):
            raise OlderRevision(f"Law rebuild required: MST {mst} predates published MST {version[2]} at {path}")


def build_commit_msg(law_name: str, law_type: str, mst: str, meta: dict) -> str:
    """Build a rich commit message with law.go.kr URLs and metadata."""
    normalized = normalize_law_name(law_name)
    name_compact = normalized.replace(" ", "")

    departments = meta.get("소관부처명", "")
    if isinstance(departments, list):
        departments = ", ".join(departments)
    departments = departments or "미상"

    prom_date = format_date(meta.get("공포일자", ""))
    prom_num = meta.get("공포번호", "")
    prom_raw = meta.get("공포일자", "").replace("-", "")
    field = meta.get("법령분야", "") or meta.get("법령분야명", "") or "미분류"
    amendment = meta.get("제개정구분", "") or meta.get("제개정구분명", "")
    reason = meta.get("제개정이유", "")

    # Title
    title = f"{law_type}: {normalized}"
    if amendment:
        title += f" ({amendment})"

    # URLs
    url_law = f"https://www.law.go.kr/법령/{name_compact}"
    url_revision = (
        f"https://www.law.go.kr/법령/제개정문/{name_compact}/({prom_num},{prom_raw})"
        if prom_num else ""
    )
    url_diff = f"https://www.law.go.kr/법령/신구법비교/{name_compact}"

    lines = [title, ""]
    lines.append(f"법령 전문: {url_law}")
    if url_revision:
        lines.append(f"제개정문: {url_revision}")
    lines.append(f"신구법비교: {url_diff}")

    lines.append("")
    lines.append(f"공포일자: {prom_date}")
    lines.append(f"공포번호: {prom_num}")
    lines.append(f"소관부처: {departments}")
    lines.append(f"법령분야: {field}")
    lines.append(f"법령MST: {mst}")

    if reason:
        lines.extend(["", "## 제개정이유", "", reason])

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# API-based import
# ---------------------------------------------------------------------------

def fetch_all_laws() -> list[dict]:
    """Fetch all law entries via search API (metadata only). Raise for an incomplete list."""
    all_laws, complete = fetch_all_msts()
    if not complete:
        # A law that a later run imports would not be in the order of the 공포일자 (#212).
        raise RuntimeError("The law list is incomplete, so nothing is imported. Run the command again.")
    return all_laws


def import_law_with_history(
    law_name: str,
    law_type_filter: str | None = None,
    dry_run: bool = False,
    check_recovery: bool = True,
    *,
    preview: set | None = None,
) -> int:
    """Import all historical versions of a single law.

    Fetches amendment history, then for each version (oldest first),
    fetches full detail, writes markdown, and commits with historical date.

    Returns count of committed versions.
    """
    pending(KR_DIR.parent)
    if not dry_run:
        strict_ledgers()
    from .converter import _assigned_paths
    _assigned_paths.update(_occupied_paths())
    logger.info(f"Fetching history for: {law_name}")
    history = get_law_history(law_name, write_cache=False) if dry_run else get_law_history(law_name)
    if not history:
        logger.warning(f"No history found for: {law_name}")
        if not dry_run and check_recovery:
            require_resolved(KR_DIR.parent)
        return 0

    logger.info(f"Found {len(history)} historical versions for {law_name}")

    processed = get_processed_msts()
    committed = 0
    errors = 0

    written = set()
    preview = preview if preview is not None else set()
    for i, entry in enumerate(history, 1):
        mst = entry["법령일련번호"]
        # The checkpoint is a hint. The document publication proves completion.

        file_path = None
        try:
            detail = get_law_detail(mst, write_cache=False) if dry_run else get_law_detail(mst)
            meta = detail["metadata"]
            law_type_name = meta.get("법령구분", "")

            fetched_name = meta.get("법령명한글", law_name)
            law_id = meta.get("법령ID", "")
            file_path = get_law_path(fetched_name, law_type_name, law_id)
            abs_path = KR_DIR.parent / file_path

            # Merge history metadata into detail metadata
            meta["제개정구분"] = entry.get("제개정구분명", meta.get("제개정구분", ""))
            if not meta.get("공포번호"):
                meta["공포번호"] = entry.get("공포번호", "")

            prom_date = format_date(meta.get("공포일자", ""))
            amendment = entry.get("제개정구분명", "")

            key = (str(law_id or ""), str(revision_value(mst)), file_path)
            if key in written:
                continue
            selected = not law_type_filter or law_type_filter == law_type_name
            complete, content = prepare_revision(mst, meta, file_path, selected, lambda: law_to_markdown(detail))
            if complete:
                written.add(key)
                if not dry_run:
                    require_clean_documents()
                    finalize_revision(mst, meta)
                continue
            if not selected:
                continue
            if content is None:
                content = law_to_markdown(detail)
            written.add(key)
            if dry_run:
                if law_id and revision_value(mst):
                    preview.add(key)
                logger.info(f"[DRY-RUN] {file_path}")
                continue
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            abs_path.write_text(content, encoding="utf-8")

            # Commit with historical date
            commit_msg = build_commit_msg(fetched_name, law_type_name, mst, meta)
            if not prom_date or len(prom_date) != 10:
                prom_date = "2000-01-01"

            result = _commit_revision(file_path, commit_msg, prom_date, mst, meta)
            if result:
                committed += 1
                logger.info(f"  [{i}/{len(history)}] Committed MST={mst} {prom_date} {amendment}")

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
            strict_ledgers()
            from .failures import log_failure, mark_failed, mark_failed_and_quarantine
            log_failure("import_law_with_history", str(mst), law_name, e)
            if file_path is not None:
                mark_failed_and_quarantine(
                    mst=str(mst), reason="empty_body", detail=str(e),
                    path=KR_DIR.parent / file_path,
                    step="import_law_with_history", law_name=law_name,
                )
            else:
                mark_failed(mst=str(mst), reason="empty_body", detail=str(e),
                            step="import_law_with_history", law_name=law_name)
            errors += 1
        except Exception as e:  # all other failures (P3)
            if dry_run:
                logger.warning("Dry-run import failed for MST %s", mst)
                continue
            strict_ledgers()
            from .failures import log_failure, classify, mark_failed
            log_failure("import_law_with_history", str(mst), law_name, e)
            mark_failed(mst=str(mst), reason=classify(e), detail=str(e),
                        step="import_law_with_history", law_name=law_name)
            errors += 1

    logger.info(f"History import for {law_name}: committed={committed}, errors={errors}")
    if not dry_run and check_recovery:
        require_resolved(KR_DIR.parent, committed=committed)
    return committed


def import_from_api(
    law_type_filter: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> int:
    """Import laws from API with full amendment history. Returns count of committed versions."""
    pending(KR_DIR.parent)
    reset_path_registry()
    logger.info("Fetching law list from API...")
    all_laws = fetch_all_laws()
    logger.info(f"Found {len(all_laws)} laws total")

    # Deduplicate by law name (search returns current versions only)
    seen_names: set[str] = set()
    unique_laws: list[dict] = []
    for law in all_laws:
        name = law.get("법령명한글", "")
        if name and name not in seen_names:
            seen_names.add(name)
            unique_laws.append(law)

    # Sort by (공포일자, 법령명, 공포번호, MST) to match compiler canonical ordering.
    unique_laws.sort(key=lambda x: entry_sort_key(
        x.get("공포일자", ""),
        x.get("법령명한글", ""),
        x.get("공포번호", ""),
        x.get("법령일련번호", ""),
    ))


    logger.info(f"Importing history for {len(unique_laws)} unique laws")

    committed = 0
    errors = 0

    successful_names = 0
    preview = set()
    for i, search_entry in enumerate(unique_laws, 1):
        if limit and successful_names >= limit:
            break
        name = search_entry.get("법령명한글", "")

        try:
            previous_preview = len(preview)
            if dry_run:
                count = import_law_with_history(name, law_type_filter, dry_run, False, preview=preview)
            else:
                count = import_law_with_history(name, law_type_filter, dry_run, False)
            committed += count
            if count or (dry_run and len(preview) > previous_preview):
                successful_names += 1
        except RecoveryPending:
            continue
        except (PublicationReadError, PathCollision, PublicationWriteError, AttachmentCacheError, RecoveryStateError):
            raise
        except Exception as e:
            logger.error(f"Failed history import for {name}: {e}")
            errors += 1

        if i % 50 == 0:
            logger.info(f"Progress: {i}/{len(unique_laws)} laws (committed={committed}, errors={errors})")

    logger.info(f"API import done: committed={committed}, errors={errors}")
    if not dry_run:
        require_resolved(KR_DIR.parent, committed=committed)
    return committed


# ---------------------------------------------------------------------------
# Cache-based import (offline)
# ---------------------------------------------------------------------------

class _BatchPaths:
    """Keep reservations until a successful move releases an occupied path."""

    def __init__(self, entries):
        self.owners = _occupied_paths()
        self.titles = {}
        self.paths = plan_current_law_paths(entries, occupied=self.owners, current_titles=self.titles)
        for mst, detail in entries:
            self.owners[self.paths[mst]] = str(detail["metadata"].get("법령ID") or "")
        self.moved = {}
        self.released = set()

    def current(self, mst, metadata):
        identity = str(metadata.get("법령ID") or "")
        if not identity.strip() or not self.released:
            return self.paths[mst]
        if identity in self.moved:
            return self.moved[identity]
        planned = self.paths[mst]
        name, kind = self.titles[identity]

        def owner(path):
            if path == planned and not (KR_DIR.parent / path).exists():
                return None
            return self.owners.get(path)
        return select_law_path(name, kind, identity, owner)

    def committed(self, mst, metadata, path, previous):
        identity = str(metadata.get("법령ID") or "")
        if not identity.strip():
            return
        self.released.update(previous)
        for released in [*previous, self.paths[mst]]:
            if self.owners.get(released) == identity:
                self.owners.pop(released)
        self.owners[path] = identity
        self.moved[identity] = path


def _write_planned_revision(file_path: str, content: str, previous_paths: list[str]) -> None:
    """Move the previous document only after the final publication and version checks."""
    target = KR_DIR.parent / file_path
    for previous in previous_paths:
        migrate_law_path(KR_DIR.parent, previous, file_path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise PublicationWriteError(f"Cannot write {file_path}") from exc


def import_from_cache(
    law_type_filter: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    only_orphans: bool = False,
    msts_filter: set[str] | None = None,
    search_diagnostics: list | None = None,
) -> int:
    """Import laws from cached raw XML files (no API calls).

    Reads all cached detail XMLs from .cache/detail/, parses them,
    converts to Markdown, and commits with historical dates.
    """
    pending(KR_DIR.parent)
    reset_path_registry()
    msts = cache.list_cached_msts()
    logger.info(f"Found {len(msts)} cached detail files")

    if not msts:
        logger.warning("No cached data found. Run fetch_cache.py first.")

    if not dry_run:
        strict_ledgers()
    all_msts = list(msts)
    if msts_filter is not None:
        before = len(msts)
        msts = sorted(set(msts) & {str(mst) for mst in msts_filter})
        logger.info(f"msts_filter: {before} cached -> {len(msts)} selected")

    if only_orphans:
        from .generate_metadata import generate as _gen_metadata
        from .failures import get_failed_msts
        # generate() is keyed by MST, so keys ARE the on-disk MSTs
        on_disk = set(_gen_metadata(strict=True).keys())
        processed = get_processed_msts()
        failed = set(get_failed_msts(strict=True).keys())
        before = len(msts)
        msts = sorted(set(msts) - on_disk - failed)
        logger.info(
            f"only_orphans: {before} cached -> {len(msts)} orphans "
            f"(on_disk={len(on_disk)} processed={len(processed)} failed={len(failed)})"
        )
    else:
        processed = get_processed_msts()
        # Actual publication checks follow metadata extraction.
        logger.info(f"After filtering processed: {len(msts)} remaining")

    # Parse metadata from each cached XML to sort by date
    entries: list[tuple[str, dict]] = []
    parse_failures = []
    selected_msts = set(msts)
    if not dry_run:
        strict_ledgers()
    for mst in all_msts:
        try:
            detail = get_cached_law_detail(mst)
            meta = detail["metadata"]
            entries.append((mst, detail))
        except Exception as e:
            if dry_run or mst not in selected_msts:
                logger.warning("Cache planning parse failed for MST %s", mst)
                continue
            parse_failures.append((mst, e))

    # Sort by (공포일자, 법령명, 공포번호, MST) to match compiler canonical ordering.
    entries.sort(key=lambda x: entry_sort_key(
        x[1]["metadata"].get("공포일자", ""),
        x[1]["metadata"].get("법령명한글", ""),
        x[1]["metadata"].get("공포번호", ""),
        x[0],
    ))

    batch = _BatchPaths(entries)
    from core.publication import published
    require_clean_documents()
    prepared = {}
    for mst, detail in entries:
        meta = detail["metadata"]
        selected = mst in selected_msts and (not law_type_filter or meta.get("법령구분") == law_type_filter)
        try:
            prepared[mst] = prepare_revision(mst, meta, batch.paths[mst], selected, lambda detail=detail: law_to_markdown(detail))
        except OlderRevision:
            prepared[mst] = None
    if not dry_run:
        from . import failures
        strict_ledgers()
        for mst, exc in parse_failures:
            failures.log_failure("import_from_cache.parse", str(mst), "", exc)
            failures.mark_failed(mst=str(mst), reason=failures.classify(exc), detail=str(exc),
                                 step="import_from_cache.parse", law_name="")
        for section, key, values in search_diagnostics or []:
            if section == "search_misses":
                failures.mark_search_miss(key, **values)
            else:
                failures.mark_failed(key, **values)
        for mst, detail in entries:
            if prepared[mst] is not None and prepared[mst][0]:
                finalize_revision(mst, detail["metadata"])
    entries = [(mst, detail) for mst, detail in entries
               if mst in selected_msts and (not law_type_filter or detail["metadata"].get("법령구분") == law_type_filter)]
    logger.info(f"Importing {len(entries)} laws from cache")

    committed = 0
    errors = 0

    previewed = set()
    written = set()
    for i, (mst, detail) in enumerate(entries, 1):
        if limit and (len(previewed) if dry_run else committed) >= limit:
            break
        meta = detail["metadata"]
        law_name = meta.get("법령명한글", "")
        law_type = meta.get("법령구분", "")

        file_path = None
        try:
            law_id = meta.get("법령ID", "")
            file_path = batch.current(mst, meta)
            prom_date = format_date(meta.get("공포일자", ""))

            key = (str(law_id or ""), str(revision_value(mst)), file_path)
            if key in written:
                continue
            previous_paths = []
            complete, content = prepare_revision(
                mst, meta, file_path, True, lambda: law_to_markdown(detail), previous_paths=previous_paths,
            )
            if complete:
                written.add(key)
                if not dry_run:
                    finalize_revision(mst, meta)
                continue
            if content is None:
                content = law_to_markdown(detail)
            if dry_run:
                written.add(key)
                if law_id and revision_value(mst):
                    previewed.add(key)
                logger.info(f"[DRY-RUN] {file_path}")
                continue
            written.add(key)
            _write_planned_revision(file_path, content, previous_paths)

            commit_msg = build_commit_msg(law_name, law_type, mst, meta)
            if not prom_date or len(prom_date) != 10:
                prom_date = "2000-01-01"

            result = _commit_revision(file_path, commit_msg, prom_date, mst, meta, extra_paths=previous_paths)
            if result:
                batch.committed(mst, meta, file_path, previous_paths)
                committed += 1
                logger.info(f"  [{i}/{len(entries)}] Committed MST={mst} {prom_date} {law_name}")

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
            strict_ledgers()
            from .failures import log_failure, mark_failed, mark_failed_and_quarantine
            log_failure("import_from_cache", str(mst), law_name, e)
            if file_path is not None:
                mark_failed_and_quarantine(
                    mst=str(mst), reason="empty_body", detail=str(e),
                    path=KR_DIR.parent / file_path,
                    step="import_from_cache", law_name=law_name,
                )
            else:
                mark_failed(mst=str(mst), reason="empty_body", detail=str(e),
                            step="import_from_cache", law_name=law_name)
            errors += 1
        except Exception as e:  # all other failures (P3)
            if dry_run:
                logger.warning("Dry-run import failed for MST %s", mst)
                continue
            strict_ledgers()
            from .failures import log_failure, classify, mark_failed
            log_failure("import_from_cache", str(mst), law_name, e)
            mark_failed(mst=str(mst), reason=classify(e), detail=str(e),
                        step="import_from_cache", law_name=law_name)
            errors += 1

        if i % 100 == 0:
            logger.info(f"Progress: {i}/{len(entries)} (committed={committed}, errors={errors})")

    logger.info(f"Cache import done: committed={committed}, errors={errors}")
    if not dry_run:
        require_resolved(KR_DIR.parent, committed=committed)
    return committed


def _read_msts_filter(path: Path) -> set[str]:
    """Read a newline-delimited MST allowlist, ignoring blanks and comments."""

    return {
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }


# ---------------------------------------------------------------------------
# CSV-based import (fallback)
# ---------------------------------------------------------------------------

CSV_COLUMNS = {
    "MST": 1, "DEPT_CODE": 2, "DEPT_NAME": 3, "LAW_ID": 4, "LAW_NAME": 5,
    "PROM_DATE": 6, "PROM_NUM": 7, "ENF_DATE": 8, "TYPE_CODE": 9,
    "TYPE_NAME": 10, "FIELD_CODE": 11, "FIELD_NAME": 12,
}


def parse_csv(csv_path: Path) -> list[dict]:
    """Parse reference CSV into law metadata dicts."""
    laws = []
    with open(csv_path, encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader)  # 총N건
        next(reader)  # column headers
        for row in reader:
            if len(row) < 13:
                continue
            c = CSV_COLUMNS
            laws.append({
                "법령MST": row[c["MST"]].strip(),
                "소관부처명": row[c["DEPT_NAME"]].strip(),
                "법령ID": row[c["LAW_ID"]].strip(),
                "법령명": row[c["LAW_NAME"]].strip(),
                "공포일자": row[c["PROM_DATE"]].strip(),
                "공포번호": row[c["PROM_NUM"]].strip(),
                "시행일자": row[c["ENF_DATE"]].strip(),
                "법령구분코드": row[c["TYPE_CODE"]].strip(),
                "법령구분명": row[c["TYPE_NAME"]].strip(),
                "법령분야명": row[c["FIELD_NAME"]].strip(),
            })
    return laws


def build_csv_markdown(law: dict) -> str:
    """Build markdown from CSV metadata (no full text)."""
    raw_name = law["법령명"]
    normalized = normalize_law_name(raw_name)
    departments = parse_departments(law["소관부처명"])

    fm = {
        "제목": normalized,
        "법령MST": revision_value(law["법령MST"]),
        "법령ID": law.get("법령ID", ""),
        "법령구분": law["법령구분명"],
        "법령구분코드": law.get("법령구분코드", ""),
        "소관부처": departments,
        "공포일자": format_date(law["공포일자"]),
        "공포번호": law.get("공포번호", ""),
        "시행일자": format_date(law.get("시행일자", "")),
        "법령분야": law.get("법령분야명", ""),
        "상태": "시행",
        "출처": f"https://www.law.go.kr/법령/{normalized.replace(' ', '')}",
    }
    if normalized != raw_name:
        fm["원본제목"] = raw_name

    yaml_str = yaml.dump(fm, allow_unicode=True, default_flow_style=False, sort_keys=False)
    return (
        f"---\n{yaml_str}---\n\n# {normalized}\n\n"
        f"> 본문은 추후 추가 예정입니다.\n>\n"
        f"> 법령 원문: [{normalized}]({fm['출처']})\n"
    )


def import_from_csv(
    csv_path: Path,
    law_type_filter: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> int:
    """Import from CSV fallback. Returns committed count."""
    pending(KR_DIR.parent)
    reset_path_registry()
    laws = parse_csv(csv_path)
    logger.info(f"Loaded {len(laws)} laws from CSV")

    for law in laws:
        law["_original_mst"] = law["법령MST"]
        law["법령MST"] = str(revision_value(law["법령MST"]))

    processed = get_processed_msts()
    # The checkpoint does not prove that a document exists in this branch.
    laws.sort(key=lambda x: entry_sort_key(
        x.get("공포일자", ""),
        x.get("법령명", ""),
        x.get("공포번호", ""),
        x.get("법령MST", ""),
    ))

    path_entries = [(law["법령MST"], {"metadata": {**law, "법령명한글": law["법령명"], "법령구분": law["법령구분명"]}}) for law in laws]
    batch = _BatchPaths(path_entries)
    from core.publication import published
    require_clean_documents()
    prepared = {}
    for law in laws:
        mst = law["법령MST"]
        selected = not law_type_filter or law["법령구분명"] == law_type_filter
        try:
            prepared[id(law)] = prepare_revision(law["_original_mst"], law, batch.paths[mst], selected, lambda law=law: build_csv_markdown(law))
        except OlderRevision:
            prepared[id(law)] = None
    if not dry_run:
        strict_ledgers()
        for law in laws:
            result = prepared[id(law)]
            if result is not None and result[0]:
                finalize_revision(law["_original_mst"], law)
    laws = [law for law in laws if not law_type_filter or law["법령구분명"] == law_type_filter]
    committed = 0
    previewed, written = set(), set()
    for i, law in enumerate(laws, 1):
        if limit and (len(previewed) if dry_run else committed) >= limit:
            break
        mst = law["법령MST"]
        name = law["법령명"]
        law_type = law["법령구분명"]

        file_path = None
        try:
            file_path = batch.current(mst, law)

            key = (str(law.get("법령ID") or ""), mst, file_path)
            if key in written:
                continue
            previous_paths = []
            complete, content = prepare_revision(
                law["_original_mst"], law, file_path, True, lambda: build_csv_markdown(law), previous_paths=previous_paths,
            )
            if complete:
                written.add(key)
                if not dry_run:
                    finalize_revision(law["_original_mst"], law)
                continue
            if content is None:
                content = build_csv_markdown(law)
            written.add(key)
            if dry_run:
                if law.get("법령ID") and revision_value(mst):
                    previewed.add(key)
                logger.info(f"[DRY-RUN] {file_path}")
                continue
            _write_planned_revision(file_path, content, previous_paths)

            commit_msg = build_commit_msg(name, law_type, mst, law)
            date = format_date(law["공포일자"])
            if not date or len(date) != 10:
                date = "2000-01-01"

            if _commit_revision(file_path, commit_msg, date, mst, law, extra_paths=previous_paths):
                batch.committed(mst, law, file_path, previous_paths)
                committed += 1
                if law["_original_mst"] != mst:
                    finalize_revision(law["_original_mst"], law)
        except OlderRevision:
            from core.publication import published
            if not dry_run and not published(KR_DIR.parent, "laws", str(law.get("법령ID") or ""), mst):
                defer_revision(KR_DIR.parent, "laws", mst, pending_law_metadata(mst, law, file_path))
            continue
        except (PublicationReadError, PathCollision, PublicationWriteError, RebuildRequired, RecoveryStateError):
            raise
        except ValueError as e:  # empty body (P1)
            if dry_run:
                logger.warning("Dry-run validation failed for MST %s", mst)
                continue
            strict_ledgers()
            from .failures import log_failure, mark_failed, mark_failed_and_quarantine
            log_failure("import_from_csv", str(mst), name, e)
            if file_path is not None:
                mark_failed_and_quarantine(
                    mst=str(mst), reason="empty_body", detail=str(e),
                    path=KR_DIR.parent / file_path,
                    step="import_from_csv", law_name=name,
                )
            else:
                mark_failed(mst=str(mst), reason="empty_body", detail=str(e),
                            step="import_from_csv", law_name=name)
        except Exception as e:  # all other failures (P3)
            if dry_run:
                logger.warning("Dry-run import failed for MST %s", mst)
                continue
            strict_ledgers()
            from .failures import log_failure, classify, mark_failed
            log_failure("import_from_csv", str(mst), name, e)
            mark_failed(mst=str(mst), reason=classify(e), detail=str(e),
                        step="import_from_csv", law_name=name)

        if i % 100 == 0:
            logger.info(f"Progress: {i}/{len(laws)} (committed={committed})")

    logger.info(f"CSV import done: committed={committed}")
    if not dry_run:
        require_resolved(KR_DIR.parent, committed=committed)
    return committed


# ---------------------------------------------------------------------------
# Search API recovery helper (BLOCK-5)
# ---------------------------------------------------------------------------

def _run_search_api_recovery(list_path: Path | None, *, dry_run: bool = False) -> list:
    """BLOCK-5: operator-supplied list; no-op if absent."""
    pending(KR_DIR.parent)
    from . import failures
    from .reverse_index import resolve_canonical_mst
    diagnostics = []
    if dry_run:
        logger.info("Dry-run skips search recovery cache publication")
        return diagnostics
    if not list_path:
        logger.warning("search_api_noop_no_list: pass --missing-laws-list <path>")
        return diagnostics
    names = [line.strip() for line in list_path.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]
    logger.info(f"search_api_recovery: {len(names)} names to resolve")
    for name in names:
        try:
            hits = search_laws(query=name)["laws"]
        except Exception as e:
            diagnostics.append(("search_misses", name, {"reason": "search_error", "detail": str(e)}))
            continue
        if not hits:
            diagnostics.append(("search_misses", name, {"reason": "no_hits", "detail": ""}))
            continue
        mst = resolve_canonical_mst(name, hits)
        if not mst:
            diagnostics.append(("search_misses", name, {"reason": "unresolved_canonical",
                                                       "detail": f"candidates={len(hits)}"}))
            continue
        try:
            get_law_detail(mst)  # write-through to cache via api_client
            logger.info(f"search_api_recovery: cached {name} -> MST {mst}")
        except Exception as e:
            diagnostics.append(("failed_msts", str(mst), {
                "reason": failures.classify(e), "detail": str(e),
                "step": "search_api_recovery", "law_name": name,
            }))
    return diagnostics


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Import Korean laws")
    parser.add_argument("--law-type", help="Filter by 법령구분 (e.g., 법률, 대통령령)")
    parser.add_argument("--law-name", help="Import history for a single law by name (e.g., 민법)")
    parser.add_argument("--limit", type=int, help="Limit number of laws")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--from-cache", action="store_true", help="Import from cached XML (offline, no API)")
    parser.add_argument("--csv", type=Path, help="CSV file path (fallback mode)")
    parser.add_argument("--only-orphans", action="store_true",
                        help="Only import MSTs in cache not yet on disk (after --from-cache)")
    parser.add_argument("--msts-list", type=Path,
                        help="Path to newline-delimited MST list for --from-cache")
    parser.add_argument("--search-api", action="store_true",
                        help="Use operator-supplied name list to search API and fill gaps")
    parser.add_argument("--missing-laws-list", type=Path,
                        help="Path to newline-delimited law name list for --search-api")
    add_rendering_argument(parser)
    args = parser.parse_args()
    if not args.dry_run:
        require_own_repository(KR_DIR.parent)
    pending(KR_DIR.parent)
    apply_rendering_argument(args)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from core.publication import source_tip
    initial_tip = source_tip(KR_DIR.parent)
    try:
        if args.from_cache:
            search_diagnostics = []
            if args.search_api:
                search_diagnostics = _run_search_api_recovery(args.missing_laws_list, dry_run=args.dry_run)
            msts_filter = None
            if args.msts_list:
                msts_filter = _read_msts_filter(args.msts_list)
            committed = import_from_cache(args.law_type, args.limit, args.dry_run,
                                          only_orphans=args.only_orphans,
                                          msts_filter=msts_filter,
                                          search_diagnostics=search_diagnostics)
        elif args.csv:
            committed = import_from_csv(args.csv, args.law_type, args.limit, args.dry_run)
        elif args.law_name:
            reset_path_registry()
            committed = import_law_with_history(args.law_name, args.law_type, args.dry_run)
        elif LAW_API_KEY:
            committed = import_from_api(args.law_type, args.limit, args.dry_run)
        else:
            logger.error("No API key (LAW_OC) set and no --csv provided. Cannot import.")
            sys.exit(1)
    except PublicationReadError:
        raise
    except RecoveryPending:
        if not args.dry_run:
            from .generate_metadata import save_if_published
            save_if_published(KR_DIR.parent)
        raise
    except (PathCollision, PublicationWriteError):
        if not args.dry_run and source_tip(KR_DIR.parent) != initial_tip:
            from .generate_metadata import save_if_published
            save_if_published(KR_DIR.parent)
        raise
    if not args.dry_run:
        logger.info("Generating metadata.json...")
        from .generate_metadata import save_if_published
        save_if_published(KR_DIR.parent)

    logger.info(f"Total committed: {committed}")


if __name__ == "__main__":
    main()
