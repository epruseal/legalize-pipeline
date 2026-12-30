"""Publish again the current revisions of ordinances that lost their documents to another ordinance (#277).

Also correct the document of a revision to which the source later gave another 자치법규ID (#299).

The daily update does not select a revision that is already in the history. This command adds new commits only.
"""

import argparse
import logging
import subprocess
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree

import requests

from core.attachments import add_rendering_argument, apply_rendering_argument
from core.git_engine import require_own_repository
from core.process_status import exit_status

from . import cache
from .api_client import live_detail, validate_recovery
from .config import ORDINANCE_REPO
from .converter import parse_ordinance_xml, reset_path_registry, xml_to_markdown
from .fetch_cache import _QuotaBatch, fetch_all_current
from .full_lists import absent_ids, full_list
from .git_engine import committed_metadata
from .import_ordinances import (
    _document_key, _frontmatter_from_markdown, _is_repeal_revision, import_from_cache,
)
from .moved_ids import MovedRevisions

logger = logging.getLogger(__name__)
DOCUMENTS = ":(glob)**/본문.md"
NOTE = "복구: 다른 자치법규의 커밋이 없앤 현행 문서를 다시 게시합니다(legalize-pipeline #277)."
MOVED_NOTE = "정정: 원천이 자치법규ID를 바꾼 판의 문서를 다시 게시합니다({old} -> {new}, legalize-pipeline #299)."


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode:
        raise SystemExit(f"git {args[0]} failed{exit_status(result.returncode)}")
    return result.stdout


def _current_rows(identities: list[str]) -> tuple[list[dict], list[dict]]:
    """Return the row of each ordinance in the full current list of the source, and the full list."""
    entries = full_list(fetch_all_current)
    if entries is None:
        raise SystemExit("Cannot get the full current list. Nothing is changed.")
    rows = []
    for identity in identities:
        found = [entry for entry in entries if entry["자치법규ID"] == identity]
        if len(found) != 1:
            raise SystemExit(f"The current list has {len(found)} rows of ordinance ID={identity}. Nothing is changed.")
        rows += found
    return rows, entries


class _Document(NamedTuple):
    path: str
    identity: str
    serial: str
    version: tuple


class _Move(NamedTuple):
    """A published revision to which the source gave another ID. Its document has the old one (#299)."""
    document: _Document
    row: dict


def _published_documents(repo: Path) -> list[_Document]:
    """Read all documents only once."""
    documents = []
    for document in repo.rglob("본문.md"):
        fields = _frontmatter_from_markdown(document)
        identity, serial = str(fields.get("자치법규ID") or ""), str(fields.get("자치법규일련번호") or "")
        documents.append(_Document(document.relative_to(repo).as_posix(), identity, serial, _document_key(fields)[1] if identity else ()))
    return documents


def _find_move(rows: list[dict], documents: list[_Document]) -> _Move | None:
    """Return the one revision whose document has another ID. Stop if a row has another document."""
    moves = []
    for row in rows:
        identity, serial = row["자치법규ID"], row["자치법규일련번호"]
        owners = [document for document in documents if document.serial == serial]
        if len(owners) == 1 and owners[0].identity not in ("", identity):
            moves.append(_Move(owners[0], row))
    if len(moves) > 1:
        raise SystemExit(f"The source moved {len(moves)} of these revisions. Correct one at a time. Nothing is changed.")
    move = moves[0] if moves else None
    for row in rows:
        if move and row is move.row:
            continue
        identity, serial = row["자치법규ID"], row["자치법규일련번호"]
        for document in documents:
            if (document.identity == identity or document.serial == serial) and not (move and document == move.document):
                raise SystemExit(f"Ordinance ID={identity} MST={serial} has a document: {document.path}. Nothing is changed.")
    return move


def _check_owners(rows: list[dict], move: _Move | None, entries: list[dict], documents: list[_Document]) -> None:
    """Stop if the current list gives a revision to restore, or a document to remove, to another ordinance."""
    owners = {row["자치법규일련번호"]: row["자치법규ID"] for row in rows}
    if move:  # The new revision also removes the older documents of its ordinance.
        owners |= {document.serial: document.identity for document in documents if document.identity == move.row["자치법규ID"]}
    for entry in entries:
        owner = owners.get(serial := entry["자치법규일련번호"], entry["자치법규ID"])
        if entry["자치법규ID"] != owner:
            raise SystemExit(f"The current list gives MST={serial} to ordinance ID={entry['자치법규ID']}, not only to ID={owner}. "
                             "Nothing is changed.")


def _check_move(move: _Move, rows: list[dict], entries: list[dict], documents: list[_Document], history: tuple[set[str], dict]) -> None:
    """Stop if the correction could remove a newer document, or if it could leave the old ordinance without a document."""
    old, new = move.document.identity, move.row["자치법규ID"]
    for document in documents:
        if (document == move.document or document.identity == new) and document.version > _document_key(move.row)[1]:
            raise SystemExit(f"The document {document.path} is newer than the row of the source. Nothing is changed.")
    if old in [row["자치법규ID"] for row in rows]:
        return
    current = [entry for entry in entries if entry["자치법규ID"] == old]
    # A row that moves between two pages can hide the old ID, as for a repeal.
    if not current and absent_ids(fetch_all_current, {old}, MovedRevisions(())) != {old}:
        raise SystemExit(f"Ordinance ID={old} is not in the first current list, and a second list does not confirm this. "
                         "Nothing is changed.")
    published = {document.serial for document in documents if document.identity == old}
    for entry in current:
        if entry["자치법규일련번호"] in published:
            continue
        if entry["자치법규일련번호"] in history[0]:
            raise SystemExit(f"Ordinance ID={old} would have no document, because its current revision is already in the history. "
                             f"Also give --id {old}. Nothing is changed.")
        if _document_key(entry)[1] <= history[1].get(old, ()):
            raise SystemExit(f"Ordinance ID={old} would have no document, because the update cannot publish its current revision. "
                             "Nothing is changed.")


def _check_repository(repo: Path, rows: list[dict], entries: list[dict]) -> tuple[dict[str, list[str]], _Move | None]:
    """Return the paths of the documents by ordinance, and the moved revision. Its document is in the new ordinance."""
    # Other changed files can stay. The commits have only the paths of the restored documents.
    if _git(repo, "status", "--porcelain", "--", DOCUMENTS):
        raise SystemExit("The work tree has documents that differ from HEAD. Nothing is changed.")
    documents = _published_documents(repo)
    committed = {path for path in _git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0") if path.split("/")[-1] == "본문.md"}
    if committed != {document.path for document in documents}:  # The status can omit new files.
        raise SystemExit("The documents in the work tree are not the documents of HEAD. Nothing is changed.")
    serials, newest = history = committed_metadata(repo)
    for row in rows:
        if (serial := row["자치법규일련번호"]) not in serials:
            raise SystemExit(f"No commit names MST={serial} of ordinance ID={row['자치법규ID']}, so this is not a lost document. "
                             "Nothing is changed.")
    move = _find_move(rows, documents)
    _check_owners(rows, move, entries, documents)
    if move:
        _check_move(move, rows, entries, documents, history)
        newest = committed_metadata(repo, moved=move.document[1:3])[1]
    for row in rows:
        identity, version = _document_key(row)
        if newest.get(identity, version) > version:
            raise SystemExit(f"The history has a newer revision of ordinance ID={identity}. Nothing is changed.")
    paths: dict[str, list[str]] = {}
    for document in documents:
        identity = move.row["자치법규ID"] if move and document == move.document else document.identity
        if identity:
            paths.setdefault(identity, []).append(document.path)
    return paths, move


def _new_details(rows: list[dict]) -> dict[str, bytes]:
    """Get the details from the source. A cached one can have the ID that the source had before."""
    details = {}
    quota = _QuotaBatch()
    try:
        for row in rows:
            serial = row["자치법규일련번호"]
            try:
                raw = live_detail(row["자치법규ID"], mst=serial, on_request_attempt=quota.record_attempt)
                validate_recovery(row, raw)
            except (requests.RequestException, ElementTree.ParseError, LookupError, RuntimeError, ValueError) as error:
                # The text of a request error can have the API key.
                raise SystemExit(f"Cannot use the detail of MST={serial}: {type(error).__name__}. Nothing is changed.") from None
            if any(_is_repeal_revision(fields) for fields in
                   ({"제개정구분": row.get("제개정구분명", "")}, parse_ordinance_xml(raw)["metadata"])):
                raise SystemExit(f"MST={serial} is a repeal. Nothing is changed.")
            details[serial] = raw
    finally:
        quota.flush()
    return details


def _expected_changes(repo: Path, path: str, old: list[str]) -> set[str]:
    """Return the lines of ``git diff --name-status`` for a restored document that replaces the old ones."""
    if path not in old and (repo / path).exists():  # A document without an ID does not reserve its path.
        raise SystemExit(f"The path of a document to restore is in use: {path}. Nothing is changed.")
    return {f"{'M' if path in old else 'A'}\t{path}", *(f"D\t{other}" for other in old if other != path)}


def _changes(repo: Path, before: str) -> set[str]:
    return set(_git(repo, "diff", "--name-status", "--no-renames", before, "HEAD").splitlines())


def restore(repo: Path, identities: list[str], *, commit: bool = False) -> list[str]:
    """Return the paths of the restored documents. Without ``commit``, change neither the repository nor the details."""
    identities = list(dict.fromkeys(identities))
    require_own_repository(repo)
    rows, entries = _current_rows(identities)
    documents, move = _check_repository(repo, rows, entries)
    details = _new_details(rows)
    # Restore the document of the old ID first. If that fails, the moved document must stay, because it shows the move.
    groups = [[row for row in rows if not move or row is not move.row], [move.row] if move else []]
    groups = [sorted(row["자치법규일련번호"] for row in group) for group in groups if group]
    # Render in the order of the import, so that the paths are the same.
    reset_path_registry({path: identity for identity, paths in documents.items() for path in paths})
    paths = {serial: xml_to_markdown(details[serial], use_registry=True)[0] for group in groups for serial in group}
    owner = {row["자치법규일련번호"]: row["자치법규ID"] for row in rows}
    expected = {serial: _expected_changes(repo, path, documents.get(owner[serial], [])) for serial, path in paths.items()}
    for serial, lines in expected.items():
        logger.info("%s ordinance ID=%s MST=%s: %s", "Restore" if commit else "Would restore", owner[serial], serial,
                    ", ".join(line.replace("\t", " ") for line in sorted(lines)))
    before = _git(repo, "rev-parse", "HEAD").strip()
    if not commit:
        logger.info("HEAD is %s. Nothing is changed. Give --commit to add the commits.", before)
        return list(paths.values())
    for serial, raw in details.items():
        cache.put_detail(serial, raw, historical=True)
    errors = 1
    try:
        for group in groups:
            note = NOTE
            if move and group == [move.document.serial]:
                note = MOVED_NOTE.format(old=move.document.identity, new=move.row["자치법규ID"])
            errors = import_from_cache(repo, commit=True, serials=group, skip_dedup=True, documents=documents, note=note,
                                       moved=move.document[1:3] if move else None)["errors"]
            # The import can also skip a revision without an error. Then the moved document must stay.
            if errors or not set().union(*(expected[serial] for serial in group)) <= _changes(repo, before):
                break
            documents.update({owner[serial]: [paths[serial]] for serial in group})
    finally:  # An exception must also show what is left.
        changes = _changes(repo, before)
        done = {serial for serial, lines in expected.items() if lines <= changes}
        left = [owner[serial] for serial in paths if serial not in done]
        failed = bool(left or errors or changes != set().union(*expected.values()))
        if failed:
            logger.error("The restoration is not complete. Look at the commits after %s. Run again only with these ordinances: %s",
                         before, ", ".join(left) or "none")
    if failed:
        raise SystemExit(1)
    logger.info("Restored %s ordinance documents. HEAD was %s and is now %s.", len(done), before, _git(repo, "rev-parse", "HEAD").strip())
    return list(paths.values())


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish again current ordinances whose documents another ordinance removed, or have the old ID")
    parser.add_argument("--repo", type=Path, default=ORDINANCE_REPO)
    parser.add_argument("--id", dest="identities", action="append", required=True, help="자치법규ID. Repeatable.")
    parser.add_argument("--commit", action="store_true", help="Add the commits. Without it, only check and show the paths.")
    add_rendering_argument(parser)
    args = parser.parse_args()
    apply_rendering_argument(args)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    restore(args.repo, args.identities, commit=args.commit)


if __name__ == "__main__":
    main()
