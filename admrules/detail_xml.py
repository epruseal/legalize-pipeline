"""Read administrative-rule details without a change to the source bytes."""

import re
from xml.etree import ElementTree

from core.xml import parse_xml

_NUL_TITLE = re.compile(r"<별표제목><!\[CDATA\[\x00+\]\]></별표제목>")
_MARKER = "__admrule_nul_title__"


def parse_detail(raw: bytes | str, *, context: str = "admrule detail") -> tuple[ElementTree.Element, bytes]:
    """Parse one detail like ``parse_xml``. Read an annex title of only NUL characters as an empty title.

    Any other NUL is an error. The caller stores the returned bytes, which can hold NUL.
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if b"\0" not in raw:
        return parse_xml(raw, context=context)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ElementTree.ParseError(f"NUL in {context} that is not UTF-8") from exc
    if _MARKER in text or "<!DOCTYPE" in text:
        raise ElementTree.ParseError(f"Ambiguous NUL in {context}")
    marked, count = _NUL_TITLE.subn(f"<별표제목>{_MARKER}</별표제목>", text)
    root = ElementTree.fromstring(marked.encode("utf-8"))
    # A match in a comment or at a different path is not an annex title.
    titles = [node for node in root.findall("./별표/별표단위/별표제목") if node.text == _MARKER and not len(node)]
    if not count or root.tag != "AdmRulService" or len(titles) != count:
        raise ElementTree.ParseError(f"Unexpected NUL outside an annex title in {context}")
    for node in titles:
        node.text = None
    return root, raw
