"""Markdown text helpers shared by data converters."""

from __future__ import annotations

import re


# str.strip() also removes U+001C to U+001F. The compiler does not.
_SPACES = "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
_LEADING_SPACES_RE = re.compile(f"[{_SPACES}]*")
_OPENING_RE = re.compile(r"(?<![!\\])\[")
_KEPT_TARGETS = ("http://", "https://", "mailto:", "tel:", "#")


def escape_accidental_markdown_links(text: str) -> str:
    """Escape source text that accidentally looks like a relative Markdown link.

    Legal source text often uses forms such as ``[별표 3](일반직등)`` as plain
    prose. Markdown would render those as broken relative links, so keep the
    visible text while neutralizing only non-URL link targets. An empty label,
    an empty target, or a line break at either end of the target also makes a
    link. The function does not change a URL link, but it examines the text
    inside that link.

    The function of the same name in the compiler's git-writer gives the same
    result. The scan reads each part of the text a fixed number of times, so
    many unfinished links do not make it slow.
    """
    parts = []
    copied = 0  # The text before this index is in parts.
    position = 0  # The next label starts at or after this index.
    close = -1
    while (label_end := text.find("](", position)) >= 0:
        label_start = max(position, text.rfind("]", position, label_end) + 1)
        label_start = max(label_start, text.rfind("\n", label_start, label_end) + 1)
        opening = _OPENING_RE.search(text, label_start, label_end)
        position = label_end + 1
        if opening is None:
            continue
        target = label_end + 2
        if close < target:
            close = text.find(")", target)
            if close < 0:
                break
            target_end = target + len(text[target:close].rstrip(_SPACES))
            last_break = text.rfind("\n", target, target_end)
        target = _LEADING_SPACES_RE.match(text, target).end()
        if last_break >= target or text.startswith(_KEPT_TARGETS, target):
            continue
        parts += text[copied:opening.start()], "\\"
        copied = opening.start()
        position = close + 1
    parts.append(text[copied:])
    return "".join(parts)
