"""Accept a rule ID that the source reissued for one revision serial.

The source can give an existing 행정규칙일련번호 a new 행정규칙ID. The
published history then has two IDs for one serial. The user approved two
rules for this case (#116):

A. All published bodies of the serial have the same title, organization
   code, issue number and issue date. The source detail has the same four
   values and one of the published IDs. That source ID is then canonical.
B. A user-approved, unexpired entry in ``data/known_identity_reissues.yaml``
   lists the serial and its exact published IDs. The source detail must have
   one of the listed IDs. The four values need not agree.

Every other ID conflict stays a rebuild condition. ``SourceRun`` requests the
source detail of each serial that ``find_reissued`` returns.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import yaml

from core.publication import document_fields, read_blob

logger = logging.getLogger(__name__)

EDITION_FIELDS = ("행정규칙명", "기관코드", "발령번호", "발령일자")
_DEFAULT_PATH = Path(__file__).parent / "data" / "known_identity_reissues.yaml"
_REQUIRED_FIELDS = ("serial", "identities", "reason", "approval", "expires_on")
_APPROVAL_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/issues/[0-9]+#issuecomment-[0-9]+")


class IdentityReissueSchemaError(RuntimeError):
    """Raised when the identity reissue exception YAML is malformed."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """Reject the YAML that hides a value: a repeated mapping key, a merge key, an anchor and an alias."""

    def compose_node(self, parent, index):
        event = self.peek_event()
        if event.anchor is not None:
            raise yaml.composer.ComposerError(None, None, "anchor or alias", event.start_mark)
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        keys = [str(key.value) for key, _ in node.value]
        if len(set(keys)) != len(keys) or any(key.tag == "tag:yaml.org,2002:merge" for key, _ in node.value):
            raise yaml.constructor.ConstructorError(None, None, "repeated mapping key or merge key", node.start_mark)
        return super().construct_mapping(node, deep=deep)


def _validate_entry(entry: object, idx: int) -> dict:
    if not isinstance(entry, dict) or set(entry) != set(_REQUIRED_FIELDS):
        raise IdentityReissueSchemaError(f"entries[{idx}] must have exactly the fields {_REQUIRED_FIELDS}")
    for field in ("serial", "reason", "approval", "expires_on"):
        if not isinstance(entry[field], str) or not entry[field].strip():
            raise IdentityReissueSchemaError(f"entries[{idx}]: field '{field}' has an invalid value")
    if not re.fullmatch(r"[0-9]+", entry["serial"]):
        raise IdentityReissueSchemaError(f"entries[{idx}]: serial must contain digits only")
    identities = entry["identities"]
    if (not isinstance(identities, list) or len(identities) < 2
            or not all(isinstance(item, str) and re.fullmatch(r"[0-9]+", item) for item in identities)
            or len(set(identities)) != len(identities)):
        raise IdentityReissueSchemaError(f"entries[{idx}]: identities must be two or more distinct digit strings")
    if not _APPROVAL_LINK.fullmatch(entry["approval"]):
        raise IdentityReissueSchemaError(f"entries[{idx}]: approval must link the user decision comment")
    try:
        # date.fromisoformat also reads other ISO forms, such as 20270322.
        if date.fromisoformat(entry["expires_on"]).isoformat() != entry["expires_on"]:
            raise ValueError("not YYYY-MM-DD")
    except ValueError as exc:
        raise IdentityReissueSchemaError(f"entries[{idx}]: expires_on is not a YYYY-MM-DD date") from exc
    return dict(entry, identities=frozenset(identities))


@lru_cache(maxsize=1)
def load_exceptions(path: Path | None = None) -> dict[str, dict]:
    """Return ``{serial: entry}`` from the user-approved exception YAML."""
    resolved = path if path is not None else _DEFAULT_PATH
    if not resolved.exists():
        return {}
    try:
        raw = yaml.load(resolved.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        raise IdentityReissueSchemaError(f"failed to parse {resolved.name}: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict) or set(raw) != {"entries"} or not isinstance(raw["entries"], list):
        raise IdentityReissueSchemaError(f"{resolved.name}: the only top-level field must be the list 'entries'")
    result: dict[str, dict] = {}
    for idx, entry in enumerate(raw["entries"]):
        validated = _validate_entry(entry, idx)
        if validated["serial"] in result:
            raise IdentityReissueSchemaError(f"duplicate serial at entries[{idx}]")
        result[validated["serial"]] = validated
    return result


def exception_entry(serial: str, today: date | None = None) -> dict | None:
    """Return the unexpired exception entry of ``serial``, or ``None``."""
    entry = load_exceptions().get(serial)
    if entry is None or date.fromisoformat(entry["expires_on"]) <= (today or date.today()):
        return None
    return entry


def edition(content: bytes) -> tuple[str, ...] | None:
    """Read the four edition fields of a rendered body, or ``None`` if one is empty.

    The renderer writes 1970-01-01 for an earlier or invalid issue date. Use
    the raw source date of such a body.
    """
    values = document_fields(content, cached=False)
    if values.get("발령일자보정"):
        values = {**values, "발령일자": values.get("발령일자원문")}
    result = tuple(str(values.get(key) or "").strip() for key in EDITION_FIELDS)
    return result if all(result) else None


class Reissue(NamedTuple):
    """The published IDs of one serial. ``edition`` is ``None`` for an exception entry (rule B)."""

    identities: frozenset[str]
    edition: tuple[str, ...] | None

    def accepts(self, serial: str, identity: str, content: bytes) -> bool:
        """Tell whether the source body ``content`` with ``identity`` settles the serial."""
        if identity not in self.identities or (self.edition is not None and edition(content) != self.edition):
            return False
        logger.info("Reissued administrative rule ID serial=%s canonical=%s previous=%s",
                    serial, identity, ",".join(sorted(self.identities - {identity})))
        return True


def find_reissued(repo: Path, state, evidence: dict) -> dict[str, Reissue]:
    """Return each serial of the publication ``state`` that rule A or B can settle.

    Rule A reads every published blob of the serial, not only the originals.
    """
    result = {}
    editions: dict[str, set] = {}
    published = {}
    for serial, records in evidence.items():
        identities = frozenset(identity for _, identity in records)
        if (len(identities) < 2 or any(kind != "admrules" for kind, _ in records)
                or not serial.isascii() or not serial.isdecimal()
                or not all(state.originals.get((identity, serial)) for identity in identities)):
            continue
        entry = exception_entry(serial)
        if entry is None:
            published[serial] = identities
            editions[serial] = set()
        elif entry["identities"] == identities:
            result[serial] = Reissue(identities, None)
    if published:
        for oid, values in state.fields.items():
            serial = str(values.get("행정규칙일련번호") or "")
            if serial in published:
                editions[serial].add(edition(read_blob(repo, oid)))
    for serial, identities in published.items():
        if len(editions[serial]) == 1 and None not in editions[serial]:
            result[serial] = Reissue(identities, next(iter(editions[serial])))
    return result
