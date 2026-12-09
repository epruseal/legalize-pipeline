"""Fetch and convert ordinance attachment originals (python -m ordinances.attachments)."""

import sys

from core.attachments import Corpus, run_cli
from core.xml import parse_xml

from . import cache
from .converter import _attachment_nodes


def attachments_for(cache_key: str) -> list[dict] | None:
    """Return the attachment links of one cached ordinance (``123`` or ``history/456``)."""
    raw = cache.get_detail(cache_key)
    if raw is None:
        return None
    root, _raw = parse_xml(raw, context="ordinance attachments", strip_nul=True)
    return _attachment_nodes(root)


CORPUS = Corpus("ordinances", cache.list_cached_ids, attachments_for)


def main(argv: list[str] | None = None) -> int:
    return run_cli(CORPUS, argv)


if __name__ == "__main__":
    sys.exit(main())
