"""Publish again the current revisions of ordinances that lost their documents to another ordinance (#277).

The daily update does not select a revision that is already in the history. This command adds new commits only.
"""

import argparse
import logging
import subprocess
from pathlib import Path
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
from .full_lists import full_list
from .git_engine import committed_metadata
from .import_ordinances import (
    _document_key, _frontmatter_from_markdown, _is_repeal_revision, import_from_cache,
)

logger = logging.getLogger(__name__)
DOCUMENTS = ":(glob)**/본문.md"
NOTE = "복구: 다른 자치법규의 커밋이 없앤 현행 문서를 다시 게시합니다(legalize-pipeline #277)."


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode:
        raise SystemExit(f"git {args[0]} failed{exit_status(result.returncode)}")
    return result.stdout


def _current_rows(identities: list[str]) -> list[dict]:
    """Return the row of each ordinance in the full current list of the source."""
    entries = full_list(fetch_all_current)
    if entries is None:
        raise SystemExit("Cannot get the full current list. Nothing is changed.")
    rows = []
    for identity in identities:
        found = [entry for entry in entries if entry["자치법규ID"] == identity]
        if len(found) != 1:
            raise SystemExit(f"The current list has {len(found)} rows of ordinance ID={identity}. Nothing is changed.")
        rows += found
    return rows


def _published_documents(repo: Path) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Return the paths of the documents by ordinance, and the path by revision. This reads all documents only once."""
    identities: dict[str, list[str]] = {}
    serials: dict[str, str] = {}
    for document in repo.rglob("본문.md"):
        path = document.relative_to(repo).as_posix()
        fields = _frontmatter_from_markdown(document)
        if identity := str(fields.get("자치법규ID") or ""):
            identities.setdefault(identity, []).append(path)
        if serial := str(fields.get("자치법규일련번호") or ""):
            serials[serial] = path
    return identities, serials


def _check_repository(repo: Path, rows: list[dict]) -> dict[str, list[str]]:
    """Return the documents. Stop if a revision is not in the history, or if it or its ordinance has a document."""
    # Other changed files can stay. The commits have only the paths of the restored documents.
    if _git(repo, "status", "--porcelain", "--", DOCUMENTS):
        raise SystemExit("The work tree has documents that differ from HEAD. Nothing is changed.")
    serials, newest = committed_metadata(repo)
    for row in rows:
        identity, version = _document_key(row)
        serial = row["자치법규일련번호"]
        if serial not in serials:
            raise SystemExit(f"No commit names MST={serial} of ordinance ID={identity}, so this is not a lost document. Nothing is changed.")
        if newest.get(identity, version) > version:
            raise SystemExit(f"The history has a newer revision of ordinance ID={identity}. Nothing is changed.")
    documents, revisions = _published_documents(repo)
    for row in rows:
        identity, serial = row["자치법규ID"], row["자치법규일련번호"]
        if path := next(iter(documents.get(identity, [])), None) or revisions.get(serial):
            raise SystemExit(f"Ordinance ID={identity} MST={serial} has a document: {path}. Nothing is changed.")
    return documents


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


def restore(repo: Path, identities: list[str], *, commit: bool = False) -> list[str]:
    """Return the paths of the restored documents. Without ``commit``, change neither the repository nor the details."""
    identities = list(dict.fromkeys(identities))
    require_own_repository(repo)
    rows = _current_rows(identities)
    documents = _check_repository(repo, rows)
    details = _new_details(rows)
    # Render in the order of the import, so that the paths are the same.
    reset_path_registry({path: identity for identity, paths in documents.items() for path in paths})
    paths = {serial: xml_to_markdown(details[serial], use_registry=True)[0] for serial in sorted(details)}
    for path in paths.values():
        # A document without an ID does not reserve its path.
        if (repo / path).exists():
            raise SystemExit(f"The path of a document to restore is in use: {path}. Nothing is changed.")
    for row in rows:
        serial = row["자치법규일련번호"]
        logger.info("%s ordinance ID=%s MST=%s: %s", "Restore" if commit else "Would restore", row["자치법규ID"], serial, paths[serial])
    if not commit:
        return list(paths.values())
    before = _git(repo, "rev-parse", "HEAD").strip()
    for serial, raw in details.items():
        cache.put_detail(serial, raw, historical=True)
    errors = 1
    try:
        errors = import_from_cache(repo, commit=True, serials=list(details), skip_dedup=True, documents=documents, note=NOTE)["errors"]
    finally:  # An exception must also show what is left.
        changes = set(_git(repo, "diff", "--name-status", "--no-renames", before, "HEAD").splitlines())
        done = {serial for serial, path in paths.items() if f"A\t{path}" in changes}
        left = [row["자치법규ID"] for row in rows if row["자치법규일련번호"] not in done]
        failed = bool(left or errors or len(changes) != len(done))
        if failed:
            logger.error("The restoration is not complete. Look at the commits after %s. Run again only with these ordinances: %s",
                         before, ", ".join(left) or "none")
    if failed:
        raise SystemExit(1)
    logger.info("Restored %s ordinance documents after %s", len(done), before)
    return list(paths.values())


def main() -> None:
    parser = argparse.ArgumentParser(description="Publish again current ordinances whose documents another ordinance removed")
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
