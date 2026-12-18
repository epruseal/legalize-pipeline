"""Small XML helpers for malformed upstream responses."""

import logging
import re
from xml.etree import ElementTree

logger = logging.getLogger(__name__)

_UNDEFINED_ENTITY = re.compile(
    r"&(?!(?:amp|lt|gt|apos|quot|#[0-9]+|#x[0-9a-fA-F]+);)"
)


def _section_pattern(start: str, end: str) -> str:
    # Match the parser's NUL-free delimiters without moving the original bytes.
    opening = r"\x00*".join(map(re.escape, start))
    closing = r"\x00*".join(map(re.escape, end))
    return rf"{opening}.*?(?:{closing}|\Z)"


# Comments and processing instructions can contain literal CDATA markers.
_XML_SECTIONS = re.compile(
    _section_pattern("<!--", "-->")
    + "|" + _section_pattern("<?", "?>")
    + "|(?P<cdata>" + _section_pattern("<![CDATA[", "]]>") + ")",
    re.DOTALL,
)


def repair_undefined_entities(raw: bytes | str) -> bytes:
    """Escape bare or unknown ampersands outside CDATA. Keep valid XML references."""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    parts = []
    start = 0
    for section in _XML_SECTIONS.finditer(text):
        if section.lastgroup == "cdata":
            parts.append(_UNDEFINED_ENTITY.sub("&amp;", text[start:section.start()]))
            parts.append(section.group())
            start = section.end()
    parts.append(_UNDEFINED_ENTITY.sub("&amp;", text[start:]))
    repaired = "".join(parts)
    return repaired.encode("utf-8") if repaired != text else raw


def _without_nul(raw: bytes) -> tuple[bytes, int]:
    """Return the bytes without NUL and the number of removed NUL bytes."""
    count = raw.count(b"\x00")
    return (raw.replace(b"\x00", b""), count) if count else (raw, 0)


def _warn_removed_nul(count: int, context: str) -> None:
    if count:
        logger.warning("Removed %d NUL character(s) from %s before parsing", count, context)


def fromstring_without_nul(raw: bytes | str, *, context: str) -> ElementTree.Element:
    """Remove NUL from a copy of the XML. Parse the copy.

    This function does not repair entities. The caller keeps ``raw``
    unchanged. The function logs a warning only when the parse succeeds
    and the copy had at least one NUL.
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    cleaned, count = _without_nul(raw)
    root = ElementTree.fromstring(cleaned)
    _warn_removed_nul(count, context)
    return root


def parse_xml(
    raw: bytes | str, *, context: str = "XML", strip_nul: bool = False
) -> tuple[ElementTree.Element, bytes]:
    """Parse XML. Retry with repaired entities if law.go.kr supplies undefined entities.

    You can store the returned bytes. The function returns the input bytes
    unless it repairs undefined entities. In that case, it returns the
    repaired bytes. With ``strip_nul=True``, the function removes NUL only
    from the parser input. The returned bytes can still hold NUL.
    Read them again with ``strip_nul=True`` or ``fromstring_without_nul``.
    Each successful parse that removes NUL logs a warning.
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    prepare = _without_nul if strip_nul else (lambda data: (data, 0))
    cleaned, count = prepare(raw)
    try:
        root = ElementTree.fromstring(cleaned)
    except ElementTree.ParseError as exc:
        repaired = repair_undefined_entities(raw)
        if repaired == raw:
            raise
        try:
            root = ElementTree.fromstring(prepare(repaired)[0])
        except ElementTree.ParseError:
            raise exc
        logger.warning("Repaired undefined XML entity in %s", context)
        _warn_removed_nul(count, context)
        return root, repaired
    _warn_removed_nul(count, context)
    return root, raw
