"""Recognize one administrative edition that history publishes in more than one render format (#117).

An earlier renderer wrote the plain source text. It had no status line and no title line, and it added the
sections in ``OLD_SECTIONS``. A rebuild then published the same revision again in the current format. The user
approved these format differences as one edition. Two publications of one revision serial are one edition when
all of these conditions are true:

- The path is the same.
- Each front matter value is the same, but ``현행여부`` can be Y, N or absent.
- The old text without its ``OLD_SECTIONS`` gives the bytes of the current format when the current renderer
  renders it again.

Every other difference is a conflict, and the source decides it (``source_run``).
"""

import json
import logging
import re
from pathlib import Path

import yaml

from core import publication
from core.markdown import escape_accidental_markdown_links

from .converter import _render_structured_body
from .identity_reissue import _UniqueKeyLoader

logger = logging.getLogger(__name__)

OLD_SECTIONS = frozenset({"개정문", "제개정이유"})
_SECTION = re.compile(r"(?<![^\r\n])## ([^\r\n]*)")


def _parse(raw: bytes) -> tuple[str, str, dict[str, str] | None] | None:
    """Return the fields, the body in the current format, and the sections of an old body.

    Return ``None`` or raise for a document that this strict read cannot compare in full.
    """
    head, separator, tail = raw[4:].partition(b"\n---\n")
    fields = yaml.load(head.decode("utf-8"), Loader=_UniqueKeyLoader)
    body = tail.decode("utf-8")
    if (not raw.startswith(b"---\n") or not separator or not isinstance(fields, dict)
            or fields.pop("현행여부", "Y") not in ("Y", "N")):
        return None
    # Python reads False and 0 as equal. The text keeps the type.
    values = json.dumps(fields, ensure_ascii=False, sort_keys=True, default=repr)
    title = str(fields.get("행정규칙명") or "")
    if body.startswith(f"\n# {title}\n"):
        return values, body, None
    article, *rest = _SECTION.split(body)
    sections = dict(zip(rest[::2], rest[1::2]))
    if len(sections) * 2 != len(rest) or not OLD_SECTIONS.issuperset(sections):
        return None
    rendered = _render_structured_body(title, escape_accidental_markdown_links(article.strip()))
    return values, f"\n{rendered.strip()}\n", sections


def read_edition(repo: Path, entries) -> list[bytes] | None:
    """Return the bodies of the original ``entries`` of one revision, or ``None`` if they are not one edition."""
    if len({path for path, _ in entries}) != 1:
        return None
    bodies = [publication.read_blob(repo, oid) for _, oid in sorted(entries)]
    if len(bodies) == 1:
        return bodies
    try:
        documents = [_parse(raw) for raw in bodies]
    except Exception:  # Only this revision is a conflict. A failed Git read above still stops the run.
        logger.warning("Cannot compare the publications at %r. The source decides.", entries, exc_info=True)
        return None
    if None in documents or any(document[:2] != documents[0][:2] for document in documents):
        return None
    old = [sections for _, _, sections in documents if sections is not None]
    # Without a body in the current format, no detail can reproduce a publication.
    if len(old) == len(documents):
        return None
    # The decision permits a section that is absent, not two texts of one section.
    texts = {item for sections in old for item in sections.items()}
    return bodies if len(texts) == len({name for name, _ in texts}) else None
