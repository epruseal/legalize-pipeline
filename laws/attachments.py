"""Fetch and convert law attachment originals (python -m laws.attachments)."""

import sys
from xml.etree import ElementTree

from core.attachments import Corpus, run_cli
from core.xml import parse_xml

from . import cache
from .api_client import _attachments_from_xml, repair_law_xml


def attachments_for(mst: str) -> list[dict] | None:
    """Return the attachment links of one cached detail XML without writing the cache."""
    raw = cache.get_detail(mst)
    if raw is None:
        return None
    try:
        root, _raw = parse_xml(raw, context=f"law detail MST={mst}")
    except ElementTree.ParseError:
        repaired = repair_law_xml(raw)
        if repaired == raw:
            raise
        root = ElementTree.fromstring(repaired)
    return _attachments_from_xml(root, include_unlinked=True)


CORPUS = Corpus("laws", cache.list_cached_msts, attachments_for)


def main(argv: list[str] | None = None) -> int:
    return run_cli(CORPUS, argv)


if __name__ == "__main__":
    sys.exit(main())
