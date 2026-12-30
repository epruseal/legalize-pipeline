"""Find the published revisions to which the source later gave another 자치법규ID (#285).

The document of such a revision has the old ID. The next revision of the old ID would remove it as its own old document,
but it can be the current document of the new ID.
"""

from collections.abc import Collection

from .import_ordinances import REPEAL_AND_ENACT, _is_repeal_revision


class MovedRevisions:
    """Compare the published revisions with the rows of the source lists.

    ``documents`` has the version of the revision of each document, by ID and serial. ``undocumented`` has the same for the
    last commits of the ordinances without a document in HEAD. ``versions`` has the newest published version of each ordinance.
    """

    def __init__(self, documents: dict[tuple[str, str], tuple], undocumented: dict[tuple[str, str], tuple], versions: dict[str, tuple]):
        self._documents = documents
        self._revisions = undocumented | documents
        self._versions = versions
        self._serials = {serial: False for _, serial in undocumented} | {serial: True for _, serial in documents}
        self._seen: dict[str, dict[str, str]] = {}  # The IDs of each serial in the lists, with the name.

    def see(self, row: dict) -> None:
        """Record a row. One row with another ID is sufficient, so the rows of an incomplete list are also useful."""
        serial = row.get("자치법규일련번호", "")
        documented = self._serials.get(serial)
        if documented is None:
            return
        kind = row.get("제개정구분명", "")
        if not documented and kind != REPEAL_AND_ENACT and _is_repeal_revision({"제개정구분": kind}):
            return  # A repeal has no document to keep.
        self._seen.setdefault(serial, {})[row.get("자치법규ID", "")] = row.get("자치법규명", "")

    def _others(self, identity: str, serial: str) -> dict[str, str]:
        return {other: name for other, name in self._seen.get(serial, {}).items() if other != identity}

    def documents(self) -> dict[tuple[str, str], Collection[str]]:
        """Return the new IDs of each moved revision that has a document with the old ID."""
        return {key: sorted(others) for key in self._documents if (others := self._others(*key))}

    def _superseded(self, other: str, version: tuple) -> bool:
        """Tell whether the new ID has this revision or a newer one, and the source did not move that one too."""
        newest = self._versions.get(other)
        return bool(newest) and newest >= version and not self._others(other, str(newest[1]))

    def protected(self) -> dict[str, dict[str, list[str]]]:
        """Return the old IDs that must not publish now. Each has the new IDs of its moved serials."""
        found: dict[str, dict[str, list[str]]] = {}
        for (identity, serial), version in self._revisions.items():
            others = [other for other in self._others(identity, serial) if not self._superseded(other, version)]
            if others:
                found.setdefault(identity, {})[serial] = sorted(others)
        return found

    def unpublished(self, current: Collection[str]) -> list[tuple[dict, tuple]]:
        """Return the ID and the name of each new ID that has no publication and is not current, with the moved version.

        The full lists do not select the revisions of such an ordinance, but its repeal ends the protection.
        """
        return [({"자치법규ID": other, "자치법규명": name}, version)
                for (identity, serial), version in self._revisions.items()
                for other, name in self._others(identity, serial).items()
                if other not in self._versions and other not in current]
