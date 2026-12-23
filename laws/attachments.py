"""Fetch and convert law attachment originals (python -m laws.attachments)."""

import sys
from xml.etree import ElementTree

from core.attachments import Corpus, run_cli
from core.xml import parse_xml

from . import cache
from .api_client import _attachments_from_xml, _raise_if_api_error, repair_law_xml


def attachments_for(mst: str) -> list[dict] | None:
    """Return the attachment links of one cached detail XML without writing the cache."""
    raw = cache.get_detail(mst)
    return None if raw is None else attachments_in(raw, mst)


def attachments_in(raw: bytes, mst: str) -> list[dict]:
    """Return the attachment links of one detail XML."""
    try:
        root, _raw = parse_xml(raw, context=f"law detail MST={mst}")
    except ElementTree.ParseError:
        repaired = repair_law_xml(raw)
        if repaired == raw:
            raise
        root = ElementTree.fromstring(repaired)
    _raise_if_api_error(root, f"MST {mst}")
    return _attachments_from_xml(root, include_unlinked=True)


CORPUS = Corpus("laws", cache.list_cached_msts, attachments_for,
                lambda: cache.CACHE_DIR, attachments_in)


def main(argv: list[str] | None = None) -> int:
    return run_cli(CORPUS, argv)


if __name__ == "__main__":
    sys.exit(main())
