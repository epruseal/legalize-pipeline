"""Fetch and convert administrative rule attachment originals (python -m admrules.attachments)."""

import sys

from core.attachments import Corpus, run_cli

from . import cache
from .converter import _attachment_nodes, _plain_text, _source_attachment_nodes
from .detail_xml import parse_detail


def attachments_for(serial: str) -> list[dict] | None:
    """Return the attachment links that the converter writes for one cached serial."""
    raw = cache.get_detail(serial)
    return None if raw is None else attachments_in(raw, serial)


def attachments_in(raw: bytes, serial: str) -> list[dict]:
    """Validate one detail XML and return its attachment links."""
    cache.validate_detail(raw, serial)
    root, _raw = parse_detail(raw, context="admrule attachments")
    attachments = _attachment_nodes(root, include_unlinked=True)
    if not _plain_text(root):
        attachments = attachments + _source_attachment_nodes(root, include_unlinked=True)
    return attachments


CORPUS = Corpus("admrules", cache.list_cached_serials, attachments_for,
                lambda: cache.CACHE_DIR, attachments_in)


def main(argv: list[str] | None = None) -> int:
    return run_cli(CORPUS, argv)


if __name__ == "__main__":
    sys.exit(main())
