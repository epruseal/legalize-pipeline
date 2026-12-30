"""Import cached ordinance XML into an ordinance-kr working tree."""

import argparse
import datetime
import logging
import re
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

import yaml

from core.attachments import AttachmentCacheError, add_rendering_argument, apply_rendering_argument
from core.atomic_io import atomic_write_text
from core.git_engine import file_has_changes, require_own_repository
from core.revision_guard import RevisionGuard
from core.xml import parse_xml

from . import cache
from .config import ORDINANCE_REPO
from .converter import UnsupportedOrdinanceType, format_date, parse_ordinance_xml, reset_path_registry, source_fields_to_markdown, xml_to_markdown
from .git_engine import SerialIndex, commit_ordinance, commit_ordinance_deletion, committed_metadata

logger = logging.getLogger(__name__)
REPEAL_AND_ENACT = "폐지제정"
NO_DATE = "1970-01-01"  # The date of a revision without a valid 공포일자.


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
        return NO_DATE


def _sort_key(entry: dict) -> tuple[str, int, str]:
    metadata = entry["metadata"]
    date = _revision_date(metadata)
    serial = str(metadata.get("자치법규일련번호", ""))
    try:
        serial_key = int(serial)
    except ValueError:
        serial_key = 2**63 - 1
    return date, serial_key, entry["rel_path"]


def _document_key(fields: dict) -> tuple[str, tuple]:
    """Return the identity and the version of a published document, with its source date."""
    source = {**fields, "공포일자": fields.get("공포일자원문") or fields.get("공포일자", "")}
    return str(fields.get("자치법규ID") or ""), _sort_key({"metadata": source, "rel_path": ""})[:2]


def _is_repeal_revision(metadata: dict) -> bool:
    return "폐지" in str(metadata.get("제개정구분", ""))


def _is_repeal_detail(detail: dict) -> bool:
    """A repeal-and-enact revision is a repeal only if one repeal sentence is its whole text (#275).

    The compiler has the same rule (``repeal_sentence_only``). Change them together.
    """
    if detail["metadata"]["제개정구분"] != REPEAL_AND_ENACT:
        return _is_repeal_revision(detail["metadata"])
    text = "\n".join(article["조문내용"] for article in detail["articles"]).strip()
    return "\n" not in text and "".join(text.split()).rstrip(".").endswith("폐지한다")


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


def _current_paths_by_identity(repo_dir: Path) -> dict[str, list[str]]:
    """Return the paths of the documents of each identity. The newest document is first."""
    paths: dict[str, list[str]] = {}
    if not repo_dir.exists():
        return paths
    for path in repo_dir.rglob("본문.md"):
        metadata = _frontmatter_from_markdown(path)
        identity = str(metadata.get("자치법규ID", ""))
        if identity:
            paths.setdefault(identity, []).append(path.relative_to(repo_dir).as_posix())
    for documents in paths.values():
        if len(documents) > 1:
            documents.sort(key=lambda path: _document_key(_frontmatter_from_markdown(repo_dir / path))[1], reverse=True)
    return paths


class _OlderRevision(ValueError):
    """The repository has a newer revision. This is not a failure of the revision, so the next ones do not wait."""


def parse_revision(raw: bytes, serial: str) -> dict:
    """Parse the detail of the revision ``serial``. Refuse a detail of another revision."""
    detail = parse_ordinance_xml(raw)
    actual_serial = str(detail["metadata"].get("자치법규일련번호", ""))
    if actual_serial != serial:
        raise ValueError(
            f"history cache key {serial} returned invalid "
            f"자치법규일련번호={actual_serial or '<missing>'}"
        )
    return detail


def _field_from_raw(raw: bytes, name: str) -> str:
    """Return a field of a detail that ``parse_ordinance_xml`` refuses, or an empty string."""
    try:
        return (parse_xml(raw, context="failed ordinance", strip_nul=True)[0].findtext(f".//{name}") or "").strip()
    except (ElementTree.ParseError, LookupError, ValueError):  # An unknown encoding is a LookupError.
        pass
    match = re.search(rf"<{name}\s*>\s*(?:<!\[CDATA\[)?\s*([0-9A-Za-z]+)".encode(), raw.replace(b"\0", b""))
    return match[1].decode() if match else ""


def import_from_cache(
    repo_dir: Path = ORDINANCE_REPO,
    *,
    limit: int | None = None,
    commit: bool = False,
    serials: list[str] | None = None,
    skip_dedup: bool = False,
    documents: dict[str, list[str]] | None = None,
    uncommitted: dict[str, tuple | None] | None = None,
    check_rendered: Callable[[list[dict], set[str]], list[dict]] | None = None,
    note: str = "",
    listed: dict[str, tuple[str, tuple]] | None = None,
    moved: tuple[str, str] | None = None,
) -> dict[str, int]:
    """Import the cached revisions. ``documents`` is the result of ``_current_paths_by_identity``, if the caller has it.

    ``uncommitted`` has the paths of the documents that a killed import left without a commit, and their versions in HEAD.
    ``check_rendered`` gets the revisions to publish and the ordinances that a failed revision holds. It returns the approved ones.
    ``note`` is the last paragraph of each commit message.
    ``listed`` has the ``_document_key`` of the list row of each serial. It gives the order of a detail that the parser refuses.
    ``moved`` is for ``committed_metadata``. Only ``ordinances.restore`` gives it.
    When a revision fails, the newer ones of its ordinance wait for the next import (#262). ``waiting`` has their serials.
    """
    counters = {"written": 0, "deleted": 0, "committed": 0, "skipped": 0, "errors": 0}
    if commit:
        require_own_repository(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)
    reset_path_registry()
    failed: dict[str, tuple[str, tuple]] = {}  # The ordinance and the version of each revision that failed. () is not known.
    with TemporaryDirectory(prefix=".ordinance-import-", dir=repo_dir.parent) as directory:
        details = iter_cached_entries(limit, serials)
        candidates = _select_candidates(Path(directory), details, serials is not None, counters, failed, listed or {})
        if not candidates:
            documents = {}
        elif documents is None:
            documents = _current_paths_by_identity(repo_dir)
        # An import without a commit only reserves the paths. It can render revisions that are older than the documents.
        latest_paths = {identity: paths[0] for identity, paths in documents.items()} if commit else {}
        older = {identity: paths[1:] for identity, paths in documents.items() if paths[1:]} if commit else {}
        guard = RevisionGuard(repo_dir, _document_key, latest_paths, commit=commit and bool(candidates), older=older)
        reset_path_registry(guard.lost_owners() | {path: identity for identity, paths in documents.items() for path in paths})
        entries = _render_candidates(candidates, counters, failed)
        index = SerialIndex() if commit and not skip_dedup else None
        history = committed_metadata(repo_dir, index=index, moved=moved) if commit and entries else (set(), {})
        published = partial(_published_version, repo_dir, latest_paths, uncommitted or {}, guard, history[1])
        held: set[str] = set()
        if commit and failed:
            entries, held = _hold_newer(entries, failed, set() if skip_dedup else history[0], published, counters)
        if check_rendered is not None:
            entries = check_rendered(entries, held)
        if entries:
            _publish(repo_dir, entries, published, counters, guard, commit=commit, skip_dedup=skip_dedup,
                     committed_serials=history[0], index=index, note=note)
    return counters


def _select_candidates(
    spool: Path, details: Iterator[tuple[str, bytes]], historical: bool, counters: dict[str, int],
    failed: dict[str, tuple[str, tuple]], listed: dict[str, tuple[str, tuple]],
) -> dict[str, dict]:
    candidates: dict[str, dict] = {}
    for cache_key, raw in details:
        if not raw:
            counters["skipped"] += 1
            continue
        try:
            if historical or cache_key.startswith("history/"):
                detail = parse_revision(raw, cache_key.removeprefix("history/"))
            else:
                detail = parse_ordinance_xml(raw)
            serial = str(detail["metadata"].get("자치법규일련번호") or cache_key)
            ordinance_id = str(detail["metadata"].get("자치법규ID") or cache_key)
            repeal = _is_repeal_detail(detail)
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
            serial = cache_key.removeprefix("history/")
            if not historical and serial == cache_key:
                serial = _field_from_raw(raw, "자치법규일련번호") or serial  # The key of an old cache file is the 자치법규ID.
            identity, version = listed.get(serial) or (_field_from_raw(raw, "자치법규ID"), ())
            failed[serial] = identity, () if version[:1] == (NO_DATE,) else version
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


def _render_candidates(
    candidates: dict[str, dict], counters: dict[str, int], failed: dict[str, tuple[str, tuple]],
) -> list[dict]:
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
            failed[serial] = candidate["identity"], _document_key(candidate["metadata"])[1]
        else:
            # Replace the XML snapshot only after rendering succeeds.
            if not candidate["repeal"]:
                body.write_bytes(markdown.encode("utf-8"))
            candidate["rel_path"] = rel_path
            entries.append(candidate)
    return entries


def _published_version(
    repo_dir: Path, latest_paths: dict[str, str], uncommitted: dict[str, tuple | None], guard: RevisionGuard,
    history: dict[str, tuple], identity: str,
) -> tuple:
    """Return the newest published version of the ordinance now, or ``()``."""
    published = history.get(identity)
    previous_path = latest_paths.get(identity)
    if previous_path in uncommitted:
        published = uncommitted[previous_path] or published
    elif guard.commit and previous_path:
        published = _document_key(_frontmatter_from_markdown(repo_dir / previous_path))[1]
    return max(published or (), guard.newest_lost(identity))


def _hold_newer(
    entries: list[dict], failed: dict[str, tuple[str, tuple]], committed: set[str], published: Callable[[str], tuple],
    counters: dict[str, int],
) -> tuple[list[dict], set[str]]:
    """Remove the revisions that are newer than a failed one. The publication would refuse the failed one after them (#262).

    Also return the ordinances with such a failed revision.
    A repeal that is then the last revision also waits, because it would remove the document.
    """
    ready = {entry["serial"] for entry in entries} | committed  # Another copy of the detail can be correct.
    first: dict[str, tuple] = {}
    for serial, (identity, version) in failed.items():
        if serial not in ready and not (version and version < published(identity)):
            first[identity] = min(first.get(identity, version), version)
    waiting = []
    for identity, version in first.items():
        group = sorted((entry for entry in entries if entry["identity"] == identity and entry["serial"] not in committed),
                       key=_sort_key)
        rest = [entry for entry in group if _sort_key(entry)[:2] < version]
        while rest and rest[-1]["repeal"]:
            rest.pop()
        waiting += group[len(rest):]
    _report_waiting(waiting, counters)
    serials = {entry["serial"] for entry in waiting}
    return [entry for entry in entries if entry["serial"] not in serials], set(first)


def _report_waiting(entries: list[dict], counters: dict[str, int]) -> None:
    for entry in entries:
        counters.setdefault("waiting", []).append(entry["serial"])
        logger.error("Ordinance ID=%s MST=%s waits for a failed revision", entry["ordinance_id"], entry["serial"])


def _require_changes_committed(repo_dir: Path, paths: list[str], serial: str) -> None:
    """Raise an error if a commit function made no commit, but the revision has changes.

    The caller skips a serial that the history has, so the commit function has no other correct reason.
    """
    if not paths or file_has_changes(repo_dir, [Path(path) for path in paths]):
        raise RuntimeError(f"No commit was made for revision {serial}")


def _publish(
    repo_dir: Path, entries: list[dict], published_version: Callable[[str], tuple], counters: dict[str, int], guard: RevisionGuard,
    *, commit: bool, skip_dedup: bool, committed_serials: set[str], index: SerialIndex | None, note: str,
) -> None:
    failed: set[str] = set()
    for entry in sorted(entries, key=_sort_key):
        if not skip_dedup and entry["serial"] in committed_serials:
            counters["skipped"] += 1
            continue
        if entry["identity"] in failed:
            _report_waiting([entry], counters)
            continue
        guard.committed = False
        if entry["repeal"]:
            source = entry["source"].read_bytes().decode("utf-8") if commit and "source" in entry else ""
        else:
            markdown = entry["body"].read_bytes().decode("utf-8")
        try:
            meta = entry["metadata"]
            rel_path = entry["rel_path"]
            published = published_version(entry["identity"])
            if published and published > _sort_key(entry)[:2]:
                counters.setdefault("older", []).append(entry["serial"])  # ordinances.update does not stop for it (#256).
                raise _OlderRevision(
                    f"Older revision {entry['serial']} would replace a newer ordinance; "
                    "rebuild its history in an isolated repository before publication"
                )
            with guard.revision(entry["identity"], _sort_key(entry)[:2], None if entry["repeal"] else rel_path) as stale_paths:
                if entry["repeal"]:
                    if stale_paths:
                        counters["deleted"] += 1
                    if commit:
                        date = _revision_date(meta)
                        if commit_ordinance_deletion(
                            repo_dir,
                            stale_paths,
                            build_commit_msg(meta) + ("\n\n" + source if source else ""),
                            date,
                            entry["serial"],
                            skip_dedup=skip_dedup,
                            index=index,
                            preserve_message=bool(source),
                        ):
                            counters["committed"] += 1
                        else:
                            _require_changes_committed(repo_dir, stale_paths, entry["serial"])
                    continue

                target = repo_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(target, markdown)
                counters["written"] += 1
                if commit:
                    date = _revision_date(meta)
                    if commit_ordinance(
                        repo_dir,
                        rel_path,
                        build_commit_msg(meta) + (f"\n\n{note}" if note else ""),
                        date,
                        entry["ordinance_id"],
                        entry["serial"],
                        skip_dedup=skip_dedup,
                        index=index,
                        stale_paths=stale_paths,
                    ):
                        counters["committed"] += 1
                    else:
                        _require_changes_committed(repo_dir, [rel_path, *stale_paths], entry["serial"])
        except Exception as error:
            logger.exception("Failed importing ordinance ID=%s", entry["ordinance_id"])
            counters["errors"] += 1
            if commit and not guard.committed and not isinstance(error, _OlderRevision):
                failed.add(entry["identity"])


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
