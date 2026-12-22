"""Import cached ordinance XML into an ordinance-kr working tree."""

import argparse
import datetime
import logging
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from core.attachments import AttachmentCacheError, add_rendering_argument, apply_rendering_argument
from core.atomic_io import atomic_write_text
from core.git_engine import LostDocuments

from . import cache
from .config import ORDINANCE_REPO
from .converter import UnsupportedOrdinanceType, format_date, parse_ordinance_xml, reset_path_registry, source_fields_to_markdown, xml_to_markdown
from .git_engine import SerialIndex, commit_ordinance, commit_ordinance_deletion, committed_metadata

logger = logging.getLogger(__name__)


def build_commit_msg(metadata: dict) -> str:
    ordinance_id = metadata.get("자치법규ID", "")
    serial = str(metadata.get("자치법규일련번호", ""))
    source_key = f"MST={serial}" if serial else f"ID={ordinance_id}"
    title = f"{metadata.get('자치법규종류', '')}: {metadata.get('자치법규명', '')}"
    if metadata.get("제개정구분"):
        title += f" ({metadata['제개정구분']})"
    return "\n".join([
        title,
        "",
        f"자치법규: https://www.law.go.kr/DRF/lawService.do?target=ordin&{source_key}",
        f"공포일자: {format_date(metadata.get('공포일자', ''))}",
        f"공포번호: {metadata.get('공포번호', '')}",
        f"지자체기관명: {metadata.get('지자체기관명', '')}",
        f"자치법규ID: {ordinance_id}",
        f"자치법규일련번호: {serial}",
    ])


def iter_cached_entries(limit: int | None = None, serials: list[str] | None = None) -> Iterator[tuple[str, bytes]]:
    ids = list(serials) if serials is not None else cache.list_cached_ids()
    if limit is not None:
        ids = ids[:limit]
    for cache_key in ids:
        yield cache_key, cache.get_detail(cache_key, historical=serials is not None) or b""


def cached_entries(limit: int | None = None, serials: list[str] | None = None) -> list[tuple[str, bytes]]:
    return list(iter_cached_entries(limit, serials))


def _revision_date(metadata: dict) -> str:
    try:
        return datetime.date.fromisoformat(format_date(metadata.get("공포일자", ""))).isoformat()
    except ValueError:
        return "1970-01-01"


def _sort_key(entry: dict) -> tuple[str, int, str]:
    metadata = entry["metadata"]
    date = _revision_date(metadata)
    serial = str(metadata.get("자치법규일련번호", ""))
    try:
        serial_key = int(serial)
    except ValueError:
        serial_key = 2**63 - 1
    return date, serial_key, entry["rel_path"]


def _remove_stale_path(repo_dir: Path, rel_path: str) -> bool:
    target = repo_dir / rel_path
    if not target.exists():
        return False
    target.unlink()
    return True


def _is_repeal_revision(metadata: dict) -> bool:
    return "폐지" in str(metadata.get("제개정구분", ""))


def _frontmatter_from_markdown(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return {}
    if not text.startswith("---\n"):
        return {}
    frontmatter, sep, _ = text[4:].partition("\n---")
    if not sep:
        return {}
    data = yaml.safe_load(frontmatter) or {}
    return data if isinstance(data, dict) else {}


def _current_paths_by_identity(repo_dir: Path) -> dict[str, str]:
    paths: dict[str, str] = {}
    if not repo_dir.exists():
        return paths
    for path in repo_dir.rglob("본문.md"):
        metadata = _frontmatter_from_markdown(path)
        identity = str(metadata.get("자치법규ID", ""))
        if identity:
            paths[identity] = path.relative_to(repo_dir).as_posix()
    return paths


def import_from_cache(
    repo_dir: Path = ORDINANCE_REPO,
    *,
    limit: int | None = None,
    commit: bool = False,
    serials: list[str] | None = None,
    skip_dedup: bool = False,
) -> dict[str, int]:
    counters = {"written": 0, "deleted": 0, "committed": 0, "skipped": 0, "errors": 0}
    repo_dir.mkdir(parents=True, exist_ok=True)
    reset_path_registry()
    with TemporaryDirectory(prefix=".ordinance-import-", dir=repo_dir.parent) as directory:
        details = iter_cached_entries(limit, serials)
        candidates = _select_candidates(Path(directory), details, serials is not None, counters)
        latest_paths = _current_paths_by_identity(repo_dir) if commit and candidates else {}
        reset_path_registry({path: identity for identity, path in latest_paths.items()})
        entries = _render_candidates(candidates, counters)
        if entries:
            _publish(repo_dir, entries, latest_paths, counters, commit=commit, skip_dedup=skip_dedup)
    return counters


def _select_candidates(
    spool: Path, details: Iterator[tuple[str, bytes]], historical: bool, counters: dict[str, int],
) -> dict[str, dict]:
    candidates: dict[str, dict] = {}
    for cache_key, raw in details:
        if not raw:
            counters["skipped"] += 1
            continue
        try:
            detail = parse_ordinance_xml(raw)
            if historical or cache_key.startswith("history/"):
                expected_serial = cache_key.removeprefix("history/")
                actual_serial = str(detail["metadata"].get("자치법규일련번호", ""))
                if actual_serial != expected_serial:
                    raise ValueError(
                        f"history cache key {expected_serial} returned invalid "
                        f"자치법규일련번호={actual_serial or '<missing>'}"
                    )
            serial = str(detail["metadata"].get("자치법규일련번호") or cache_key)
            ordinance_id = str(detail["metadata"].get("자치법규ID") or cache_key)
            repeal = _is_repeal_revision(detail["metadata"])
            source = source_fields_to_markdown(detail) if repeal and detail["source_errors"] else ""
            candidate = {
                "cache_key": cache_key,
                "serial": serial,
                "ordinance_id": ordinance_id,
                "identity": ordinance_id,
                "metadata": detail["metadata"],
                "repeal": repeal,
                "priority": int(cache_key.removeprefix("history/") == serial),
            }
            previous = candidates.get(serial)
            if previous and previous["identity"] != ordinance_id:
                raise ValueError(
                    f"duplicate 자치법규일련번호 {serial}: {previous['identity']} != {ordinance_id}"
                )
            if previous and candidate["priority"] < previous["priority"]:
                continue
        except UnsupportedOrdinanceType:
            counters["skipped"] += 1
            continue
        except Exception:
            logger.exception("Failed parsing ordinance cache_key=%s", cache_key)
            counters["errors"] += 1
            continue

        # Keep spool failures outside the per-record conversion handlers.
        body = previous["body"] if previous else spool / str(len(candidates))
        body.write_bytes(raw)
        candidate["body"] = body
        if source:
            candidate["source"] = body.with_suffix(".source")
            candidate["source"].write_bytes(source.encode("utf-8"))
        candidates[serial] = candidate
    return candidates


def _render_candidates(candidates: dict[str, dict], counters: dict[str, int]) -> list[dict]:
    entries = []
    for serial in sorted(candidates):
        candidate = candidates[serial]
        body = candidate["body"]
        raw = body.read_bytes()
        try:
            rel_path, markdown = xml_to_markdown(raw, use_registry=True)
        except UnsupportedOrdinanceType:
            counters["skipped"] += 1
        except AttachmentCacheError:
            # A damaged attachment cache stops the build before any commit.
            raise
        except Exception:
            logger.exception("Failed rendering ordinance cache_key=%s", candidate["cache_key"])
            counters["errors"] += 1
        else:
            # Replace the XML snapshot only after rendering succeeds.
            if not candidate["repeal"]:
                body.write_bytes(markdown.encode("utf-8"))
            candidate["rel_path"] = rel_path
            entries.append(candidate)
    return entries


def _publish(
    repo_dir: Path, entries: list[dict], latest_paths: dict[str, str], counters: dict[str, int],
    *, commit: bool, skip_dedup: bool,
) -> None:
    index = SerialIndex() if commit and not skip_dedup else None
    lost = LostDocuments(repo_dir, lambda fields: str(fields.get("자치법규ID", "")))
    committed_serials, published_versions = committed_metadata(repo_dir, index=index) if commit else (set(), {})
    for entry in sorted(entries, key=_sort_key):
        if not skip_dedup and entry["serial"] in committed_serials:
            counters["skipped"] += 1
            continue
        if entry["repeal"]:
            source = entry["source"].read_bytes().decode("utf-8") if commit and "source" in entry else ""
        else:
            markdown = entry["body"].read_bytes().decode("utf-8")
        try:
            meta = entry["metadata"]
            rel_path = entry["rel_path"]
            previous_path = latest_paths.get(entry["identity"])
            published = published_versions.get(entry["identity"])
            if commit and previous_path:
                current = _frontmatter_from_markdown(repo_dir / previous_path)
                published = _sort_key({"metadata": current, "rel_path": previous_path})[:2]
            if published and published > _sort_key(entry)[:2]:
                raise ValueError(
                    f"Older revision {entry['serial']} would replace a newer ordinance; "
                    "rebuild its history in an isolated repository before publication"
                )
            if entry["repeal"]:
                previous_path = latest_paths.pop(entry["identity"], None)
                # Read the lost documents before the next line deletes one more file. The order check above
                # reads the work tree, so it does not see a lost document that is newer than this repeal.
                lost_paths = [path for path, fields in (lost.take(entry["identity"]) if commit else {}).items()
                              if _sort_key({"metadata": fields, "rel_path": path})[:2] <= _sort_key(entry)[:2]]
                deleted_path = previous_path if previous_path and _remove_stale_path(repo_dir, previous_path) else None
                if deleted_path or lost_paths:
                    counters["deleted"] += 1
                if commit:
                    date = _revision_date(meta)
                    if commit_ordinance_deletion(
                        repo_dir,
                        deleted_path,
                        build_commit_msg(meta) + ("\n\n" + source if source else ""),
                        date,
                        entry["serial"],
                        skip_dedup=skip_dedup,
                        index=index,
                        preserve_message=bool(source),
                        lost_paths=lost_paths,
                    ):
                        counters["committed"] += 1
                continue

            stale_paths = []
            previous_path = latest_paths.get(entry["identity"])
            if previous_path and previous_path != rel_path and _remove_stale_path(repo_dir, previous_path):
                stale_paths.append(previous_path)
            latest_paths[entry["identity"]] = rel_path
            target = repo_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, markdown)
            counters["written"] += 1
            if commit:
                date = _revision_date(meta)
                if commit_ordinance(
                    repo_dir,
                    rel_path,
                    build_commit_msg(meta),
                    date,
                    entry["ordinance_id"],
                    entry["serial"],
                    skip_dedup=skip_dedup,
                    index=index,
                    stale_paths=stale_paths,
                ):
                    counters["committed"] += 1
        except Exception:
            logger.exception("Failed importing ordinance ID=%s", entry["ordinance_id"])
            counters["errors"] += 1
            lost.rescan()


def main() -> None:
    parser = argparse.ArgumentParser(description="Import cached ordinances into a working tree")
    parser.add_argument("--repo", type=Path, default=ORDINANCE_REPO)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--commit", action="store_true")
    add_rendering_argument(parser)
    args = parser.parse_args()
    apply_rendering_argument(args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stats = import_from_cache(args.repo, limit=args.limit, commit=args.commit)
    logger.info("ordinance import done: %s", stats)
    if stats["errors"]:
        raise SystemExit(f"Ordinance import failed: errors={stats['errors']}")


if __name__ == "__main__":
    main()
