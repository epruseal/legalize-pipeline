"""Markdown text helpers shared by data converters."""

from __future__ import annotations

import re


# These rules match escape_accidental_markdown_links in the compiler's git-writer.
# Rust str::trim() does not remove U+001C to U+001F, but the Python \s matches them.
_SPACE = r"[^\S\x1c-\x1f]"
_ACCIDENTAL_LINK_RE = re.compile(
    rf"""(?<![!\\])(\[[^\]\n]*\]\("""
    rf"""(?!{_SPACE}*+(?:https?://|mailto:|tel:|\#))"""
    rf"""{_SPACE}*+[^)\n]*+{_SPACE}*+\))"""
)


def escape_accidental_markdown_links(text: str) -> str:
    """Escape source text that accidentally looks like a relative Markdown link.

    Legal source text often uses forms such as ``[별표 3](일반직등)`` as plain
    prose. Markdown would render those as broken relative links, so keep the
    visible text while neutralizing only non-URL link targets. An empty label,
    an empty target, or a line break at either end of the target also makes a
    link. The function does not change a URL link, but it examines the text
    inside that link.
    """
    return _ACCIDENTAL_LINK_RE.sub(r"\\\1", text)
