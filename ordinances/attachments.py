"""Fetch and convert ordinance attachment originals (python -m ordinances.attachments)."""

import sys

from core.attachments import Corpus, run_cli
from core.xml import parse_xml

from . import cache
from .converter import UnsupportedOrdinanceType, _attachment_nodes, normalize_ordinance_type, require_storage_type


def attachments_for(cache_key: str) -> list[dict] | None:
    """Return the attachment links of one cached ordinance (``123`` or ``history/456``)."""
    historical = cache_key.startswith("history/")
    serial = cache_key.removeprefix("history/")
    raw = cache.get_detail(serial, historical=True) if historical else cache.get_detail(cache_key)
    if raw is None:
        return None
    root, _raw = parse_xml(raw, context="ordinance attachments", strip_nul=True)
    if historical and (root.findtext(".//자치법규일련번호") or "").strip() != serial:
        raise ValueError(f"history cache key {serial} returned a different ordinance serial")
    try:
        require_storage_type({"자치법규종류": normalize_ordinance_type(root.findtext(".//자치법규종류", ""))})
    except UnsupportedOrdinanceType:
        return []
    return _attachment_nodes(root, include_unlinked=True)


CORPUS = Corpus("ordinances", cache.list_cached_ids, attachments_for)


def main(argv: list[str] | None = None) -> int:
    return run_cli(CORPUS, argv)


if __name__ == "__main__":
    sys.exit(main())
