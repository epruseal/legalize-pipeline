"""Import cached administrative rule XML into an admrule-kr working tree."""

import argparse
import logging
import re
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree

from core.attachments import AttachmentCacheError, add_rendering_argument, apply_rendering_argument
from core.atomic_io import atomic_write_text
from core.recovery import RecoveryConflict, RecoveryStateError, defer_revision, pending
from core.frontmatter import load_front_matter
from core.publication import PublicationReadError, read_blob, source_tip
from core.git_engine import require_own_repository
from core.revision_guard import RevisionGuard

from . import cache
from .config import ADMRULE_REPO
from .converter import (
    admrule_identity,
    format_date,
    get_admrule_path,
    is_repeal_revision,
    is_valid_date,
    reset_path_registry,
    xml_to_markdown,
)
from .detail_xml import parse_detail
from .git_engine import commit_admrule, commit_admrule_deletion
from .snapshot import RebuildRequired

logger = logging.getLogger(__name__)


def _text(root: ElementTree.Element, tag: str) -> str:
    return root.findtext(f".//{tag}", "") or ""


def metadata_from_raw(raw_xml: bytes | str) -> dict:
    root, _raw = parse_detail(raw_xml, context="admrule import")
    return {
        "행정규칙ID": _text(root, "행정규칙ID"),
        "행정규칙일련번호": cache.validate_detail(raw_xml),
        "행정규칙명": _text(root, "행정규칙명"),
        "행정규칙종류": _text(root, "행정규칙종류") or _text(root, "행정규칙종류명"),
        "상위부처명": _text(root, "상위부처명"),
        "소관부처명": _text(root, "소관부처명"),
        "담당부서기관명": _text(root, "담당부서기관명"),
        "발령번호": _text(root, "발령번호"),
        "발령일자": _text(root, "발령일자"),
        "시행일자": _text(root, "시행일자"),
        "제개정구분": _text(root, "제개정구분명"),
        "제개정구분코드": _text(root, "제개정구분코드"),
        "현행연혁구분": _text(root, "현행연혁구분"),
        "현행여부": _text(root, "현행여부"),
    }


def build_commit_msg(metadata: dict) -> str:
    serial = str(metadata.get("행정규칙일련번호", ""))
    rule_type = metadata.get("행정규칙종류") or "행정규칙"
    title = f"{rule_type}: {metadata.get('행정규칙명', '')} ({metadata.get('발령번호', '')})"
    return "\n".join([
        # The publication evidence reads only a message with a title of one line (#175).
        re.sub(r"[\r\n]+", " ", title),
        "",
        f"행정규칙일련번호: {serial}",
        f"행정규칙ID: {metadata.get('행정규칙ID', '')}",
        f"제개정구분: {metadata.get('제개정구분', '')}",
        f"제개정구분코드: {metadata.get('제개정구분코드', '')}",
    ])


def iter_cached_entries(limit: int | None = None, serials: list[str] | None = None) -> Iterator[tuple[str, bytes]]:
    """Read and validate one cached detail at a time."""
    serials = list(serials) if serials is not None else cache.list_cached_serials()
    if limit is not None:
        serials = serials[:limit]
    for serial in serials:
        yield serial, cache.get_validated_detail(serial) or b""


def cached_entries(limit: int | None = None, serials: list[str] | None = None) -> list[tuple[str, bytes]]:
    return list(iter_cached_entries(limit, serials))


def _sort_key(entry: dict) -> tuple[str, int, str]:
    metadata = entry["metadata"]
    date = format_date(metadata.get("발령일자", "")) or "1970-01-01"
    serial = str(metadata.get("행정규칙일련번호", ""))
    try:
        serial_key = int(serial)
    except ValueError:
        serial_key = 2**63 - 1
    return date, serial_key, entry.get("sort_path", entry["rel_path"])


def _document_key(fields: dict) -> tuple[str, tuple]:
    """Return the identity and the version of a published document, with its source date if it is valid."""
    original = str(fields.get("발령일자원문") or "")
    source = {**fields, "발령일자": original if is_valid_date(original) else fields.get("발령일자", "")}
    return admrule_identity(fields), _sort_key({"metadata": source, "rel_path": ""})[:2]


def _newest_repeal(repeals: dict[str, str], identity: str) -> tuple:
    """Return the newest version of the published repeals of ``identity``, from ``{serial: commit date}``.

    The detail can have a later correction of the date, or a date before 1970, which a commit cannot have.
    The source can also use the serial for another rule or a body. Its date then says nothing about the repeal (#239).
    """
    versions = [()]
    for serial, date in repeals.items():
        raw = cache.get_validated_detail(serial)
        metadata = metadata_from_raw(raw) if raw else {}
        same = raw and admrule_identity(metadata) == identity and is_repeal_revision(metadata)
        issued = format_date(metadata["발령일자"]) if same else ""
        versions.append(_document_key({"발령일자": issued or date, "행정규칙일련번호": serial})[1])
    return max(versions)


def _defer(repo: Path, serial: str, metadata: dict, *, daily: bool) -> None:
    """Record a revision for recovery. A daily update keeps the earlier record if the source then changed the rule ID.

    The ledger refuses another ID. That must not stop the publication of the other rules (#239).
    """
    try:
        defer_revision(repo, "admrules", serial, metadata)
    except RecoveryConflict:
        if not daily:
            raise
        logger.warning("Keep the recovery record of admrule serial=%s: the source changed its ID to %s", serial, metadata["행정규칙ID"])


def _is_hidden(repo_dir: Path, state, path: str, shown: dict, identity: str, version: tuple) -> bool:
    """Tell whether HEAD has a newer document or another rule at ``path`` that the work tree does not show.

    A render without a commit can replace a document (#171). ``shown`` has the fields of the work tree.
    Without such a render, the evidence in memory shows the same revision, and this function reads nothing.
    """
    blob = state.paths.get(path.encode())
    if blob is None or all(str(state.fields[blob].get(key) or "") == str(shown.get(key) or "") for key in ("행정규칙ID", "행정규칙일련번호")):
        return False
    from core.publication import document_fields, read_blob
    owner, published = _document_key(document_fields(read_blob(repo_dir, blob), cached=False))
    return owner != identity or published > version


def _is_covered(state, path: str, identity: str) -> bool:
    """Tell whether HEAD has a document of ``identity`` that a revision with the body ``path`` does not replace.

    Use this only when the work tree has no document of ``identity`` and none is missing from it. The file of
    another rule, or a file without a readable identity, then covers the document (#171).
    """
    blob = state.paths.get(path.encode())
    replaced = blob is not None and str(state.fields[blob].get("행정규칙ID") or "") == identity
    return state.counts[("admrules", identity)] > replaced


def _frontmatter_from_markdown(path: Path) -> dict:
    return document_front_matter(path.read_bytes())


def document_front_matter(content: bytes, load: Callable = load_front_matter) -> dict:
    try:
        text = content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return {}
    if not text.startswith("---\n"):
        return {}
    frontmatter, sep, _ = text[4:].partition("\n---")
    if not sep:
        return {}
    data = load(frontmatter) or {}
    return data if isinstance(data, dict) else {}


def _current_documents(repo_dir: Path) -> Iterator[tuple[str, str, dict]]:
    from .source_run import active
    run = active.get()
    documents = run.documents(repo_dir) if run is not None else (
        (path.relative_to(repo_dir).as_posix(), _frontmatter_from_markdown(path)) for path in repo_dir.rglob("본문.md"))
    for path, metadata in documents:
        identity = admrule_identity(metadata)
        if identity:
            yield identity, path, metadata


def reserve_publication_paths(repo: Path, originals: dict, *, selection: dict | None = None) -> dict[tuple[str, str], str]:
    """Separate current ownership from each revision's original path."""
    from .converter import reserve_path
    owners = {}
    identities = {}
    documents = list(_current_documents(repo))
    for identity, path, _ in documents:
        if identity in identities and identities[identity] != path:
            raise RebuildRequired("Administrative rule rebuild required: ambiguous current identity path")
        identities[identity] = path
        owners[path] = identity
    from .source_run import active, canonical_identity, resolved_path
    paths = {}
    held = {identity: (path, str(fields.get("행정규칙일련번호") or "")) for identity, path, fields in documents}
    decided = set()
    for key, entries in originals.items():
        if canonical_identity(key[1]) not in (None, key[0]):
            continue  # A previous ID of a reissued serial (#116) owns no path.
        source_path = resolved_path(key, entries)
        if source_path is not None:
            paths[key] = source_path
            decided.add(key)
            continue
        candidates = {path.decode() for path, _ in entries}
        if len(candidates) == 1:  # A past revision with two paths owns none.
            paths[key] = next(iter(candidates))
    run = active.get()
    if selection is None or run is None:
        for identity, (path, serial) in held.items():
            if (identity, serial) not in decided:
                paths[identity, serial] = path  # The current document keeps its path, also after a correction.
    if run is not None:
        # The import can replace a document that this run keeps. A body that is an original again gets the original path.
        paths.update((key, path) for key, (path, _) in run.kept.items())
        # A corrected document can have no original (#123, #232). A new revision must not take its path.
        paths.update((key, path) for key, (path, _) in run.decisions.items())
    for path, identity in owners.items():
        if selection is None or identity not in selection:
            reserve_path(path, identity)
    if selection is not None:
        # The current documents keep their paths first. A rule that comes back gets a new path if another rule has its own.
        # The import can already have replaced a kept document.
        kept = run.kept if run is not None else {}
        chosen = sorted(selection.items(), key=lambda key: (key not in kept, held.get(key[0], ("",))[0] != paths.get(key)))
        taken = {path: identity for path, identity in owners.items() if identity not in selection}
        for key in chosen:
            path = paths.get(key)
            if path is not None and taken.setdefault(path, key[0]) != key[0]:
                del paths[key]
            elif path is not None:
                reserve_path(path, key[0])
    return paths


def publication_path(metadata: dict, paths: dict, *, reserve: bool = True) -> str:
    """Use the verified revision path, or assign a new unoccupied path."""
    from .converter import reserve_path
    key = (admrule_identity(metadata), str(metadata.get("행정규칙일련번호") or ""))
    path = paths.get(key)
    if path is None:
        return get_admrule_path(metadata)
    if reserve:
        reserve_path(path, key[0])
    return path


def _other_status_only(original: bytes, rendered: bytes) -> bool:
    """Tell whether two bodies differ only in the Y/N value of their one status line."""
    pattern = r"(?m)^현행여부: (?:Y|N|'Y'|'N'|\"Y\"|\"N\")$".encode("utf-8")
    old_header, old_separator, old_body = original[4:].partition(b"\n---\n")
    new_header, new_separator, new_body = rendered[4:].partition(b"\n---\n")
    old_header, old_count = re.subn(pattern, b"status: OBSERVED", old_header)
    new_header, new_count = re.subn(pattern, b"status: OBSERVED", new_header)
    return bool(old_separator and new_separator and old_count == new_count == 1
                and old_body == new_body and old_header == new_header)


def verify_history(repo: Path, originals: dict, evidence: dict, *, selected: set[str], exempt: set[str]) -> None:
    """Validate the cached detail of each past revision and compare it with its publication, at the first compiler handoff.

    A daily update does not repeat this check (#180). It checks each selected revision in every run.
    """
    differs = []
    for serial in sorted(evidence.keys() - selected - exempt):
        raw = cache.get_validated_detail(serial)
        metadata = metadata_from_raw(raw)
        identity = admrule_identity(metadata) or serial
        kind = "admrules_repeal" if is_repeal_revision(metadata) else "admrules"
        if evidence[serial] != {(kind, identity)}:
            raise RebuildRequired(f"Administrative rule rebuild required: published serial identity or kind changed: {serial}")
        if kind == "admrules_repeal":
            continue
        content = xml_to_markdown(raw).encode("utf-8")
        bodies = [read_blob(repo, oid) for _, oid in originals.get((identity, serial), ())]
        if content not in bodies and not any(_other_status_only(body, content) for body in bodies):
            differs.append(serial)
    if differs:
        shown = ",".join(differs[:50]) + (",..." if len(differs) > 50 else "")
        raise RebuildRequired("Administrative rule rebuild required: original publication body differs: "
                              f"count={len(differs)} serials={shown}")


def import_from_cache(
    repo_dir: Path = ADMRULE_REPO,
    *,
    limit: int | None = None,
    commit: bool = False,
    serials: list[str] | None = None,
    skip_dedup: bool = False,
    recovery_repo: Path | None = None,
    original_publications: dict | None = None,
    selected_serials: set[str] | None = None,
) -> dict[str, int]:
    counters = {"written": 0, "deleted": 0, "committed": 0, "skipped": 0, "errors": 0}
    if commit:
        require_own_repository(repo_dir)
    repo_dir.mkdir(parents=True, exist_ok=True)
    reset_path_registry()
    verified_paths = reserve_publication_paths(repo_dir, original_publications) if original_publications is not None else {}
    from .converter import reserve_path
    current_owners = {path: identity for identity, path, _ in _current_documents(repo_dir)}
    claimed = dict(current_owners)
    for (identity, revision), path in verified_paths.items():
        # Two rules that come back can have the same original path. The first one gets it.
        if revision in (selected_serials or set()) and claimed.setdefault(path, identity) == identity:
            reserve_path(path, identity)
    latest_paths = {identity: path for path, identity in current_owners.items()}
    guard = None
    # Keep metadata in memory. Rendered bytes wait on disk beside the target tree.
    with TemporaryDirectory(prefix=".admrule-import-", dir=repo_dir.parent) as spool_name:
        spool = Path(spool_name)
        entries = []
        planning_registry: dict[str, str] = {}
        for serial, raw in iter_cached_entries(limit, serials):
            if not raw:
                counters["skipped"] += 1
                continue
            if guard is None:
                guard = RevisionGuard(repo_dir, _document_key, latest_paths, commit=commit)
                if original_publications is None and (guard.tip or not commit):
                    # A new body must not take the path of a document of another identity (#166).
                    # A rebuild starts without a published document, and does not keep the paths of an earlier render.
                    reset_path_registry(guard.lost_owners() | current_owners)
            try:
                metadata = metadata_from_raw(raw)
                # Reproduce the base ordering plan without reserving write paths.
                sort_path = (get_admrule_path(metadata, registry=planning_registry)
                             if original_publications is not None else None)
                historical = (admrule_identity(metadata), serial) in verified_paths
                rel_path = "" if is_repeal_revision(metadata) else (
                    publication_path(metadata, verified_paths, reserve=False) if historical else
                    ("" if original_publications is not None else get_admrule_path(metadata)))
                markdown = xml_to_markdown(raw)
                from core.publication import document_fields
                # A one-off parse. Keep the shared cache for work-tree scans.
                rendered = document_fields(markdown.encode("utf-8"), cached=False)
                if (admrule_identity(rendered) != admrule_identity(metadata)
                        or str(rendered.get("행정규칙일련번호") or "") != serial):
                    raise PublicationReadError("Rendered administrative rule identity differs from requested detail")
                (spool / f"{len(entries)}.md").write_bytes(markdown.encode("utf-8"))
                entries.append({
                    "serial": serial,
                    "identity": admrule_identity(metadata) or serial,
                    "metadata": metadata,
                    "rel_path": rel_path,
                    "sort_path": rel_path if sort_path is None else sort_path,
                    "repeal": is_repeal_revision(metadata),
                    "spool": len(entries),
                })
            except (AttachmentCacheError, PublicationReadError):
                # A damaged attachment cache stops the build before any commit.
                raise
            except Exception:
                logger.exception("Failed parsing admrule serial=%s", serial)
                counters["errors"] += 1

        entries = sorted(entries, key=_sort_key)
        daily = original_publications is not None
        direct = commit and not daily
        from core.publication import publication_state, published
        for entry in entries:
            entry["markdown"] = (spool / f"{entry.pop('spool')}.md").read_bytes().decode("utf-8")
            try:
                metadata = entry["metadata"]
                rel_path = entry["rel_path"]
                previous_path = latest_paths.get(entry["identity"])
                state = publication_state(repo_dir)
                done = ("admrules_repeal" if entry["repeal"] else "admrules", entry["identity"], entry["serial"]) in state.records
                repeals = state.repeals.get(entry["identity"], {})
                if done:
                    counters["skipped"] += 1
                    continue
                current = _frontmatter_from_markdown(repo_dir / previous_path) if previous_path else {}
                owner, version = _document_key(current)
                hidden = direct and (
                    owner != entry["identity"] and not guard.newest_lost(entry["identity"])
                    and _is_covered(state, rel_path, entry["identity"])
                    or any(_is_hidden(repo_dir, state, path, current if path == previous_path else {}, entry["identity"], _sort_key(entry)[:2])
                           for path in {previous_path, rel_path} if path))
                del state  # A later read must not hold two states.
                if previous_path and owner != entry["identity"]:
                    if original_publications is not None:
                        raise RebuildRequired("Administrative rule rebuild required: stale path has another owner")
                    # An earlier render left the file, and another identity took its path in this rebuild.
                    latest_paths.pop(entry["identity"])
                    previous_path = None
                if previous_path and version > _sort_key(entry)[:2]:
                    if not published(repo_dir, "admrules", entry["identity"], entry["serial"]):
                        _defer(recovery_repo or repo_dir, entry["serial"], metadata, daily=daily)
                    continue
                # The work tree does not show a published repeal. Do not publish an older body after it (#161, #239).
                # A daily update can still publish the selected revision, and a revision of a rule that has a document,
                # because that repeal is not in force yet.
                ordered = direct or commit and not previous_path and entry["serial"] not in (selected_serials or ())
                if ordered and _sort_key(entry)[:2] < max(
                        () if entry["repeal"] else _newest_repeal(repeals, entry["identity"]), guard.newest_lost(entry["identity"])):
                    logger.warning("Deferred admrule serial=%s: ID=%s has a newer repeal or document in HEAD",
                                   entry["serial"], entry["identity"])
                    _defer(recovery_repo or repo_dir, entry["serial"], metadata, daily=daily)
                    continue
                if hidden:
                    # A recovery record would stay after the correction of the work tree. An error does not.
                    raise ValueError(f"The work tree hides a document of HEAD: serial={entry['serial']} ID={entry['identity']}; "
                                     "make the documents of the work tree the same as in HEAD, then run the import again")
                if original_publications is not None and not entry["repeal"]:
                    # The guard keeps the current paths. Do not scan the tree again for each revision.
                    owners = {path: identity for identity, path in latest_paths.items()}
                    kept = {path: identity for (identity, revision), path in verified_paths.items()
                            if revision in (selected_serials or set()) and owners.get(path, identity) == identity}
                    reset_path_registry(kept | owners)
                    rel_path = publication_path(metadata, verified_paths)
                with guard.revision(entry["identity"], _sort_key(entry)[:2], None if entry["repeal"] else rel_path) as stale_paths:
                    if entry["repeal"]:
                        if stale_paths:
                            counters["deleted"] += 1
                        if commit:
                            date = format_date(metadata.get("발령일자", "")) or "2000-01-01"
                            if commit_admrule_deletion(repo_dir, stale_paths, build_commit_msg(metadata), date,
                                                       entry["serial"], skip_dedup=skip_dedup):
                                counters["committed"] += 1
                        continue

                    target = repo_dir / rel_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(target, entry["markdown"])
                    counters["written"] += 1
                    if commit:
                        date = format_date(metadata.get("발령일자", "")) or "2000-01-01"
                        if commit_admrule(
                            repo_dir,
                            rel_path,
                            build_commit_msg(metadata),
                            date,
                            entry["serial"],
                            skip_dedup=skip_dedup,
                            stale_paths=stale_paths,
                        ):
                            if original_publications is not None:
                                actual = subprocess.check_output(["git", "-C", str(repo_dir), "show", "HEAD:" + rel_path])
                                if actual != entry["markdown"].encode("utf-8"):
                                    raise RebuildRequired("Administrative rule rebuild required: committed body differs from rendered bytes")
                            counters["committed"] += 1

            except (RebuildRequired, RecoveryStateError, PublicationReadError):
                raise
            except Exception:
                logger.exception("Failed importing admrule serial=%s", entry["serial"])
                counters["errors"] += 1
            finally:
                del entry["markdown"]
    recovery_count = len(pending(recovery_repo or repo_dir))
    if recovery_count:
        counters["recovery_pending"] = recovery_count
    return counters


def main() -> None:
    parser = argparse.ArgumentParser(description="Import cached administrative rules into a working tree")
    parser.add_argument("--repo", type=Path, default=ADMRULE_REPO)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--commit", action="store_true")
    add_rendering_argument(parser)
    args = parser.parse_args()
    apply_rendering_argument(args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.limit is None:
        from .snapshot import validate_snapshot_inputs

        validate_snapshot_inputs(require_snapshot=args.commit)
        if args.commit:
            if not (args.repo / ".git").exists():
                parser.error("initialize a fresh Git repository before rebuilding administrative rules")
            # Only a HEAD that Git reports as unborn makes a fresh repository. A failure to read it refuses.
            try:
                head = source_tip(args.repo)
            except PublicationReadError as exc:
                parser.error(f"cannot read the HEAD of the rebuild repository: {exc}")
            if head:
                parser.error("full administrative rule rebuild requires a fresh Git repository")
    stats = import_from_cache(args.repo, limit=args.limit, commit=args.commit)
    if args.limit is None and not stats["errors"]:
        from .snapshot import reconcile_current_snapshot

        stats.update(reconcile_current_snapshot(args.repo, commit=args.commit))
    logger.info("admrule import done: %s", stats)
    if stats["errors"] or stats.get("recovery_pending"):
        raise SystemExit(f"Administrative rule import incomplete: {stats}")


if __name__ == "__main__":
    main()
