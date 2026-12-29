"""Publish again the current revisions of ordinances that lost their documents to another ordinance (#277).

The daily update does not select a revision that is already in the history. This command adds new commits only.
"""

import argparse
import logging
import subprocess
from collections.abc import Collection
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
    _current_paths_by_identity, _document_key, _is_repeal_revision, import_from_cache,
)

logger = logging.getLogger(__name__)
NOTE = "복구: 다른 자치법규의 커밋이 없앤 현행 문서를 다시 게시합니다(legalize-pipeline #277)."


def _git(repo: Path, *args: str, codes: Collection[int] = (0,)) -> str:
    result = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode not in codes:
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


def _check_repository(repo: Path, rows: list[dict]) -> dict[str, list[str]]:
    """Return the documents. Stop if a revision is not in the history, or if it or its ordinance has a document."""
    if _git(repo, "status", "--porcelain", "--", ":(glob)**/본문.md"):
        raise SystemExit("The work tree has documents that differ from HEAD. Nothing is changed.")
    serials, newest = committed_metadata(repo)
    # The front matter of all documents takes many minutes to read, so look for the serials first.
    lines = [argument for row in rows for argument in ("-e", f"^자치법규일련번호: '\\?{row['자치법규일련번호']}'\\?$")]
    for path in _git(repo, "grep", "-l", "-z", *lines, "HEAD", "--", ":(glob)**/본문.md", codes=(0, 1)).split("\0"):
        if path:
            raise SystemExit(f"A document has a revision to restore: {path.removeprefix('HEAD:')}. Nothing is changed.")
    documents = _current_paths_by_identity(repo)
    for row in rows:
        identity, version = _document_key(row)
        serial = row["자치법규일련번호"]
        if serial not in serials:
            raise SystemExit(f"The history does not have MST={serial}. The daily update publishes it. Nothing is changed.")
        if identity in documents:
            raise SystemExit(f"Ordinance ID={identity} has a document: {documents[identity][0]}. Nothing is changed.")
        if newest.get(identity, version) > version:
            raise SystemExit(f"The history has a newer revision of ordinance ID={identity}. Nothing is changed.")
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
            if _is_repeal_revision(parse_ordinance_xml(raw)["metadata"]):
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
    for row in rows:
        serial = row["자치법규일련번호"]
        logger.info("%s ordinance ID=%s MST=%s: %s", "Restore" if commit else "Would restore", row["자치법규ID"], serial, paths[serial])
    if not commit:
        return list(paths.values())
    before = _git(repo, "rev-parse", "HEAD").strip()
    for serial, raw in details.items():
        cache.put_detail(serial, raw, historical=True)
    stats = import_from_cache(repo, commit=True, serials=list(details), skip_dedup=True, documents=documents, note=NOTE)
    changes = set(_git(repo, "diff", "--name-status", "--no-renames", before, "HEAD").splitlines())
    done = {serial for serial, path in paths.items() if f"A\t{path}" in changes}
    left = [row["자치법규ID"] for row in rows if row["자치법규일련번호"] not in done]
    if left or stats["errors"] or len(changes) != len(done):
        raise SystemExit(f"The restoration is not complete. Look at the commits after {before}. "
                         f"Run again only with these ordinances: {', '.join(left) or 'none'}")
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
