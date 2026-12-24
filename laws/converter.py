"""Convert law data to Markdown with YAML frontmatter."""

import datetime
import re
from collections.abc import Callable

import yaml

from core.attachments import annotate_attachments, append_section
from core.markdown import escape_accidental_markdown_links

from .config import CHILD_SUFFIXES, TYPE_TO_FILENAME


class _QuotedStr(str):
    """str subclass that forces single-quoted YAML output via _LawDumper."""


class _LawDumper(yaml.Dumper):
    """Custom YAML dumper that single-quotes _QuotedStr values."""


_LawDumper.add_representer(
    str,
    lambda dumper, value: dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None),
)
_LawDumper.add_representer(
    _QuotedStr,
    lambda dumper, value: dumper.represent_scalar(
        "tag:yaml.org,2002:str", value, style="'"
    ),
)

# Unicode normalization map for middle dots
_DOT_NORMALIZE = str.maketrans({
    "\u00B7": "\u318D",  # Middle Dot -> Hangul Letter Araea
    "\u30FB": "\u318D",  # Katakana Middle Dot -> Hangul Letter Araea
    "\uFF65": "\u318D",  # Halfwidth Katakana Middle Dot -> Hangul Letter Araea
})


def normalize_law_name(name: str) -> str:
    """Normalize Unicode dot variants in law names to canonical U+318D."""
    return name.translate(_DOT_NORMALIZE)


def parse_departments(raw: str) -> list[str]:
    """Parse multi-department string into a list."""
    if not raw:
        return []
    return [dept.strip() for dept in raw.split(",") if dept.strip()]


def format_date(date_str: str) -> str:
    """Convert YYYYMMDD to YYYY-MM-DD format."""
    if not date_str or len(date_str) != 8:
        return date_str
    return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"


def _as_int(value: str) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def revision_order(prom_date: str, prom_num: str, mst: str) -> tuple[str, int, int]:
    """Compare revisions of one law without using the title as a tie breaker."""
    return str(prom_date or "").replace("-", ""), _as_int(prom_num), _as_int(mst)


def entry_sort_key(
    prom_date: str, law_name: str, prom_num: str, mst: str
) -> tuple[str, str, int, int]:
    """Keep the compiler ingestion order across laws."""
    return (prom_date or "", law_name or "", _as_int(prom_num), _as_int(mst))


def _to_date(date_str: str) -> datetime.date | str:
    """Convert YYYY-MM-DD string to datetime.date for YAML date scalar output.

    Returns the original string unchanged if empty or not a valid ISO date,
    so callers need not guard against missing dates.
    """
    if not date_str:
        return date_str
    try:
        return datetime.date.fromisoformat(date_str)
    except ValueError:
        return date_str


def get_group_and_filename(law_name: str, law_type: str) -> tuple[str, str]:
    """Determine directory group name and filename for a law.

    Returns: (group_name, filename_without_ext)

    Examples:
        ("민법", "법률")           -> ("민법", "법률")
        ("민법 시행령", "대통령령") -> ("민법", "시행령")
        ("검사인사규정", "대통령령") -> ("검사인사규정", "대통령령")
    """
    normalized = normalize_law_name(law_name)

    for suffix, filename in CHILD_SUFFIXES:
        if normalized.endswith(suffix):
            group = normalized[:-len(suffix)].replace(" ", "")
            return group, filename

    filename = TYPE_TO_FILENAME.get(law_type, law_type)
    return normalized.replace(" ", ""), filename


# Tracks assigned paths during an import session to detect genuine collisions.
# Mirrors compiler::PathRegistry (Rust): forward map (path -> 법령ID) *and*
# reverse index (법령ID -> path). The reverse index ensures that later
# revisions of the same law — even after a rename or ministry change —
# always resolve to the path that was first assigned to that 법령ID.
_assigned_paths: dict[str, str] = {}
_by_id: dict[str, str] = {}
_anonymous_paths: set[str] = set()


class PathCollision(RuntimeError):
    """The selected document state prevents a safe write."""


def require_path_identity(path: str, identity: str, occupied: dict[str, str]) -> None:
    existing = occupied.get(path)
    if path in occupied and (not (existing or "").strip() or existing != str(identity)):
        raise PathCollision(f"Law path collision: {path}")


def revision_value(value: str):
    """Use the CSV renderer's revision value."""
    value = str(value)
    return int(value) if value.isdigit() else value


def reset_path_registry():
    """Clear the collision registry (call before each import run)."""
    _assigned_paths.clear()
    _by_id.clear()
    _anonymous_paths.clear()


def law_path_candidates(law_name: str, law_type: str, law_id: str) -> list[str]:
    group, filename = get_group_and_filename(law_name, law_type)
    stem = f"kr/{group}/{filename}"
    candidates = [f"{stem}.md", f"{stem}({law_type}).md"]
    if re.fullmatch(r"[A-Za-z0-9_-]+", law_id):
        candidates.append(f"{stem}({law_type})_{law_id}.md")

    return candidates


def select_law_path(
    law_name: str, law_type: str, law_id: str, owner: Callable[[str], str | None],
) -> str:
    """Reuse a current title candidate before allocating the first free path.

    The owner callback returns None for a free path and an empty string for an unknown owner.
    """
    candidates = law_path_candidates(law_name, law_type, law_id)
    if not law_id or not law_id.strip():
        # An empty owner permits an exact HEAD comparison, never a write.
        if owner(candidates[0]) in (None, ""):
            return candidates[0]
        raise PathCollision(f"Unknown law ID at {candidates[0]}")
    owners = {}
    for path in candidates:
        owners[path] = owner(path)
        if owners[path] == law_id:
            return path
    for path, existing in owners.items():
        if existing is None:
            return path
        if not existing.strip():
            raise PathCollision(f"Unknown law path owner: {path}")
    raise PathCollision(f"Law path collision: {candidates[-1]}")


def get_law_path(law_name: str, law_type: str, law_id: str = "") -> str:
    """Keep the first assigned path across renames in a streaming import."""
    law_id = str(law_id or "")
    if law_id and law_id in _by_id:
        require_path_identity(_by_id[law_id], law_id, _assigned_paths)
        return _by_id[law_id]

    path = select_law_path(law_name, law_type, law_id, _assigned_paths.get)
    if path in _anonymous_paths:
        raise PathCollision(f"Unknown law ID at {path}")
    _assigned_paths[path] = law_id
    if law_id.strip():
        _by_id[law_id] = path
    else:
        _anonymous_paths.add(path)
    return path


def _lineage_key(mst: str, metadata: dict) -> str:
    """Return the stable key used to group revisions of the same law."""

    law_id = metadata.get("법령ID", "")
    return f"id:{law_id}" if str(law_id or "").strip() else f"mst:{mst}"


def plan_current_law_paths(
    entries: list[tuple[str, dict]], *, occupied: dict[str, str] | None = None,
    current_titles: dict[str, tuple[str, str]] | None = None,
) -> dict[str, str]:
    """Plan output paths so each 법령ID lineage uses its latest law title.

    ``get_law_path`` intentionally keeps first-write-wins behavior for streaming
    imports. Full-cache rebuilds have the whole lineage available, so they can
    register each 법령ID once using the latest revision and avoid stale final
    paths after title renames.
    """

    identities = {}
    for mst, detail in entries:
        key = str(revision_value(mst))
        identity = str(detail["metadata"].get("법령ID") or "")
        if key in identities and identities[key] != identity:
            raise PathCollision(f"Conflicting law identities for MST {key}")
        identities[key] = identity
    # Register a lineage when it reaches its current group, not at its first old title.
    latest_by_lineage = {}
    arrival = {}
    for index, (mst, detail) in enumerate(entries):
        metadata = detail["metadata"]
        lineage = _lineage_key(mst, metadata)
        order = revision_order(metadata.get("공포일자", ""), metadata.get("공포번호", ""), mst)
        law_type = metadata.get("법령구분", "")
        location = (*get_group_and_filename(metadata.get("법령명한글", ""), law_type), law_type)
        previous = latest_by_lineage.get(lineage)
        if previous is not None:
            if order < previous[0]:
                continue
            if order == previous[0] and location != previous[1]:
                raise PathCollision(f"Ambiguous law path for MST {mst}")
        if previous is None or location != previous[1]:
            arrival[lineage] = index
        latest_by_lineage[lineage] = (order, location, metadata)

    reset_path_registry()
    if occupied:
        _assigned_paths.update(occupied)
    path_by_lineage: dict[str, str] = {}
    for lineage in sorted(arrival, key=arrival.__getitem__):
        _, _, metadata = latest_by_lineage[lineage]
        if current_titles is not None:
            current_titles[str(metadata.get("법령ID") or "")] = (
                metadata.get("법령명한글", ""), metadata.get("법령구분", ""),
            )
        path_by_lineage[lineage] = get_law_path(
            metadata.get("법령명한글", ""),
            metadata.get("법령구분", ""),
            metadata.get("법령ID", ""),
        )

    return {
        mst: path_by_lineage[_lineage_key(mst, detail["metadata"])]
        for mst, detail in entries
    }


def build_frontmatter(metadata: dict, attachments: list[dict] | None = None) -> dict:
    """Build YAML frontmatter dict from metadata."""
    raw_name = metadata.get("법령명한글", "")
    normalized_name = normalize_law_name(raw_name)

    fm = {
        "제목": normalized_name,
        "법령MST": int(metadata.get("법령MST", 0)) if metadata.get("법령MST", "").isdigit() else metadata.get("법령MST", ""),
        "법령ID": _QuotedStr(metadata.get("법령ID", "")),
        "법령구분": metadata.get("법령구분", ""),
        "법령구분코드": metadata.get("법령구분코드", ""),
        "소관부처": parse_departments(metadata.get("소관부처명", "")),
        "공포일자": _to_date(format_date(metadata.get("공포일자", ""))),
        "공포번호": _QuotedStr(metadata.get("공포번호", "")),
        "시행일자": _to_date(format_date(metadata.get("시행일자", ""))),
        "법령분야": metadata.get("법령분야", ""),
        "상태": "시행",
        "출처": f"https://www.law.go.kr/법령/{normalized_name.replace(' ', '')}",
        "첨부파일": [
            {key: _QuotedStr(value) if key in ("별표번호", "별표가지번호", "원문키") and isinstance(value, str) and value.isdecimal() else value
             for key, value in attachment.items()}
            for attachment in attachments or []
        ],
    }

    if normalized_name != raw_name:
        fm["원본제목"] = raw_name

    return fm


# Regex to detect structural headings and capture the type.
_STRUCTURE_RE = re.compile(
    r"^제\s*[\d일이삼사오육칠팔구십]+(?:의\s*[\d일이삼사오육칠팔구십]+)?\s*([편장절관항속목])\s*"
)

# Regex to strip 호 prefix: "1." or "1의2." etc.
_HO_PREFIX_RE = re.compile(r"^\d+(?:의\d+)?\.\s*")

# Regex to strip 목 prefix: "가." or "가의2." etc.
_MOK_PREFIX_RE = re.compile(r"^[가-힣](?:의\d+)?\.\s*")


def _normalize_ws(text: str) -> str:
    """Collapse runs of horizontal whitespace to a single space."""
    return re.sub(r"[ \t]+", " ", text).strip()

# Heading level by structure type. Rare lower structure labels are rendered as
# captions because article headings already use `#####`.
_STRUCTURE_LEVEL = {"편": "#", "장": "##", "절": "###", "관": "####"}
_CAPTION_STRUCTURE_TYPES = {"항", "속", "목"}


def _dedent_content(text: str) -> str:
    """Remove common leading whitespace, preserving relative indentation.

    Unlike textwrap.dedent, uses the minimum *non-zero* indent so that
    already-flush lines stay flush and deeper lines keep relative depth.
    """
    lines = text.splitlines()
    min_indent = None
    for line in lines:
        stripped = line.lstrip()
        if stripped:
            indent = len(line) - len(stripped)
            if indent > 0 and (min_indent is None or indent < min_indent):
                min_indent = indent
    if not min_indent:
        return text
    result = []
    for line in lines:
        stripped = line.lstrip()
        if not stripped:
            result.append("")
        else:
            indent = len(line) - len(stripped)
            new_indent = max(0, indent - min_indent)
            result.append(" " * new_indent + stripped)
    return "\n".join(result)


def _text_in_force(article: dict) -> str:
    """Return the note of an article when it holds the text in force, or an empty string.

    The article itself then has the text of a later date, and the note says until when the other text
    applies: "...까지는 아래의 내용(...)으로 시행됨. < 아 래 > 제1조(...) ...". That date can be before this version,
    and this function does not examine it. The other notes are about the amendment history, a court decision or
    an enforcement date (#235). The compiler has the same condition.
    """
    note = article.get("조문참고자료") or ""
    if "아래의 내용" not in note or "시행됨" not in note:
        return ""
    return escape_accidental_markdown_links(note.translate(_DOT_NORMALIZE))


def articles_to_markdown(articles: list[dict]) -> str:
    """Convert article list to Markdown text."""
    lines = []
    for article in articles:
        number = article.get("조문번호", "")
        branch_number = article.get("조문가지번호", "")
        article_kind = article.get("조문여부", "")
        title = article.get("조문제목", "")
        content = escape_accidental_markdown_links(
            (article.get("조문내용") or "").strip().translate(_DOT_NORMALIZE)
        )

        # `<조문여부>전문</조문여부>` uses `<조문번호>` only as a placement key.
        # It must not become a `제N조` heading.
        match = _STRUCTURE_RE.match(content) if not title and content else None
        if match and (article_kind == "전문" or not article_kind):
            structure_type = match.group(1)
            level = _STRUCTURE_LEVEL.get(structure_type)
            if level:
                lines.append(f"{level} {content}")
                lines.append("")
                continue
            if structure_type in _CAPTION_STRUCTURE_TYPES:
                lines.append(f"**{content}**")
                lines.append("")
                continue

        if article_kind == "전문":
            if content:
                lines.append(content)
                lines.append("")
            continue

        if match and not article_kind:
            level = _STRUCTURE_LEVEL[match.group(1)]
            lines.append(f"{level} {content}")
            lines.append("")
            continue

        heading = f"##### 제{number}조"
        if branch_number:
            heading += f"의{branch_number}"
        if title:
            heading += f" ({title})"
        lines.append(heading)
        lines.append("")

        if content:
            # Strip "제N조(제목)" prefix — already in the heading
            cleaned = re.sub(r"^제\d+조(?:의\d+)?\s*(?:\([^)]*\)\s*)?", "", content)
            if cleaned:
                lines.append(cleaned)
                lines.append("")

        for para in article.get("항", []):
            para_num = para.get("항번호", "")
            para_branch = para.get("항가지번호", "")
            if para_num and para_branch:
                para_num = f"{para_num}의{para_branch}"
            para_content = escape_accidental_markdown_links(
                para.get("항내용", "").translate(_DOT_NORMALIZE)
            )
            if para_content:
                # Strip leading ①②… — already shown as bold prefix
                stripped = re.sub(r"^[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳]\s*", "", para_content.strip())
                prefix = f"**{para_num}**" if para_num else ""
                lines.append(f"{prefix} {stripped}")
                lines.append("")

            for subpara in para.get("호", []):
                sub_num = subpara.get("호번호", "").strip().rstrip(".")
                sub_branch = subpara.get("호가지번호", "").strip()
                if sub_num and sub_branch:
                    sub_num = f"{sub_num}의{sub_branch}"
                sub_content = escape_accidental_markdown_links(
                    subpara.get("호내용", "").translate(_DOT_NORMALIZE)
                )
                if sub_content:
                    stripped = _HO_PREFIX_RE.sub("", sub_content.strip())
                    stripped = _normalize_ws(stripped)
                    if sub_num:
                        lines.append(f"  {sub_num}\\. {stripped}")
                    else:
                        lines.append(f"  {stripped}")

                for item in subpara.get("목", []):
                    item_num = item.get("목번호", "").strip().rstrip(".")
                    item_branch = item.get("목가지번호", "").strip()
                    if item_num and item_branch:
                        item_num = f"{item_num}의{item_branch}"
                    item_content = escape_accidental_markdown_links(
                        item.get("목내용", "").translate(_DOT_NORMALIZE)
                    )
                    if item_content:
                        stripped = _MOK_PREFIX_RE.sub("", item_content.strip())
                        stripped = _normalize_ws(stripped)
                        if item_num:
                            lines.append(f"    {item_num}\\. {stripped}")
                        else:
                            lines.append(f"    {stripped}")

            if para.get("호"):
                lines.append("")

        for line in _text_in_force(article).split("\n"):
            if line := line.strip():
                lines.append(line)
                lines.append("")

    return "\n".join(lines)


def law_to_markdown(detail: dict) -> str:
    """Convert a full law detail response to a complete Markdown document."""
    attachments, rendered = annotate_attachments(detail.get("attachments", []))
    return append_section(_law_markdown(detail, attachments), rendered)


def _law_markdown(detail: dict, attachments: list[dict]) -> str:
    metadata = detail["metadata"]
    frontmatter = build_frontmatter(metadata, attachments)

    yaml_str = yaml.dump(
        frontmatter,
        Dumper=_LawDumper,
        width=float("inf"),
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
    )

    normalized_name = normalize_law_name(metadata.get("법령명한글", ""))
    body_parts = [f"# {normalized_name}", ""]

    articles = detail.get("articles", [])
    addenda = detail.get("addenda", [])

    articles_md = articles_to_markdown(articles)
    if articles_md:
        body_parts.append(articles_md)

    has_articles = bool(articles_md and articles_md.strip())
    has_addenda_body = any((a.get("부칙내용") or "").strip() for a in addenda)
    if not has_articles and not has_addenda_body:
        from .empty_body_allowlist import is_accepted
        if is_accepted(metadata.get("법령MST")):
            return f"---\n{yaml_str}---\n\n# {normalized_name}\n"
        raise ValueError("empty_body: law has neither articles nor addenda content")


    if addenda:
        body_parts.append("## 부칙")
        body_parts.append("")
        for item in addenda:
            content = escape_accidental_markdown_links((item.get("부칙내용") or "").strip())
            if content:
                body_parts.append(_dedent_content(content))
                body_parts.append("")

    body = "\n".join(body_parts)
    return f"---\n{yaml_str}---\n\n{body}\n"
