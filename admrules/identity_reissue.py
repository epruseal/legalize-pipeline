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

Every other ID conflict stays a rebuild condition.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml

from core.publication import document_fields, read_blob

logger = logging.getLogger(__name__)

EDITION_FIELDS = ("행정규칙명", "기관코드", "발령번호", "발령일자")
_DEFAULT_PATH = Path(__file__).parent / "data" / "known_identity_reissues.yaml"
_REQUIRED_FIELDS = ("serial", "identities", "reason", "approval", "expires_on")


class IdentityReissueSchemaError(RuntimeError):
    """Raised when the identity reissue exception YAML is malformed."""


def _validate_entry(entry: object, idx: int) -> dict:
    if not isinstance(entry, dict) or set(entry) != set(_REQUIRED_FIELDS):
        raise IdentityReissueSchemaError(f"entries[{idx}] must have exactly the fields {_REQUIRED_FIELDS}")
    for field in ("serial", "reason", "approval", "expires_on"):
        if not isinstance(entry[field], str) or not entry[field].strip():
            raise IdentityReissueSchemaError(f"entries[{idx}]: field '{field}' has an invalid value")
    if not re.fullmatch(r"\d+", entry["serial"]):
        raise IdentityReissueSchemaError(f"entries[{idx}]: serial must contain digits only")
    identities = entry["identities"]
    if (not isinstance(identities, list) or len(identities) < 2
            or not all(isinstance(item, str) and re.fullmatch(r"\d+", item) for item in identities)
            or len(set(identities)) != len(identities)):
        raise IdentityReissueSchemaError(f"entries[{idx}]: identities must be two or more distinct digit strings")
    if not entry["approval"].startswith("https://github.com/"):
        raise IdentityReissueSchemaError(f"entries[{idx}]: approval must link the user decision")
    try:
        date.fromisoformat(entry["expires_on"])
    except ValueError as exc:
        raise IdentityReissueSchemaError(f"entries[{idx}]: expires_on is not a valid ISO date") from exc
    return dict(entry, identities=frozenset(identities))


@lru_cache(maxsize=1)
def load_exceptions(path: Path | None = None) -> dict[str, dict]:
    """Return ``{serial: entry}`` from the user-approved exception YAML."""
    resolved = path if path is not None else _DEFAULT_PATH
    if not resolved.exists():
        return {}
    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise IdentityReissueSchemaError(f"failed to parse {resolved.name}: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("entries", []), list):
        raise IdentityReissueSchemaError(f"{resolved.name}: 'entries' must be a list in a mapping")
    result: dict[str, dict] = {}
    for idx, entry in enumerate(raw.get("entries") or []):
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
    """Read the four edition fields of a rendered body, or ``None`` if one is empty."""
    values = document_fields(content, cached=False)
    result = tuple(str(values.get(key) or "").strip() for key in EDITION_FIELDS)
    return result if all(result) else None


def reissued_identities(repo: Path, originals: dict, fields: dict, evidence: dict,
                        serial: str) -> frozenset[str] | None:
    """Return the published IDs of ``serial`` if rule A or B can apply, else ``None``.

    ``fields`` is the publication state's front matter index by blob. Rule A
    reads every published blob of the serial, not only the original entries.
    """
    records = evidence.get(serial, set())
    identities = frozenset(identity for _, identity in records)
    if len(identities) < 2 or any(kind != "admrules" for kind, _ in records):
        return None
    if not all(originals.get((identity, serial)) for identity in identities):
        return None
    entry = exception_entry(serial)
    if entry is not None:
        return identities if entry["identities"] == identities else None
    return identities if _published_edition(repo, fields, serial) is not None else None


def _published_edition(repo: Path, fields: dict, serial: str) -> tuple[str, ...] | None:
    """Return the one edition shared by every published body of ``serial``, or ``None``."""
    editions = {edition(read_blob(repo, oid)) for oid, values in fields.items()
                if str(values.get("행정규칙일련번호") or "") == serial}
    return next(iter(editions)) if len(editions) == 1 else None


def accepts_source(repo: Path, originals: dict, fields: dict, evidence: dict, serial: str,
                   identity: str, content: bytes) -> bool:
    """Tell whether the source body ``content`` with ``identity`` settles a reissued serial."""
    identities = reissued_identities(repo, originals, fields, evidence, serial)
    if identities is None or identity not in identities:
        return False
    if exception_entry(serial) is None:
        published = _published_edition(repo, fields, serial)
        if published is None or edition(content) != published:
            return False
    logger.info("Reissued administrative rule ID serial=%s canonical=%s previous=%s",
                serial, identity, ",".join(sorted(identities - {identity})))
    return True
