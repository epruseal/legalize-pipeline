"""Find the published revisions to which the source later gave another 자치법규ID (#285).

The document of such a revision has the old ID. The next revision of the old ID would remove it as its own old document,
but it can be the current document of the new ID.
"""

from collections.abc import Collection

from .import_ordinances import _document_key


class MovedRevisions:
    """Compare the documents with the rows of the source lists.

    ``documents`` has the version of each document in HEAD, by ID and serial. ``versions`` has the newest published version
    of each ordinance.
    """

    def __init__(self, documents: dict[tuple[str, str], tuple], versions: dict[str, tuple]):
        self._documents = documents
        self._versions = versions
        self._serials = {serial for _, serial in documents} | {str(serial) for _, serial in versions.values()}
        self._seen: dict[str, dict[str, tuple]] = {}  # The IDs of each serial in the lists, with the listed version.

    def see(self, row: dict) -> bool:
        """Record a row. One row with another ID is sufficient, so the rows of an incomplete list are also useful."""
        serial = row.get("자치법규일련번호", "")
        if serial in self._serials:
            identity, version = _document_key(row)
            self._seen.setdefault(serial, {})[identity] = version
        return True

    def _others(self, identity: str, serial: str) -> dict[str, tuple]:
        return {other: version for other, version in self._seen.get(serial, {}).items() if other != identity}

    def documents(self) -> dict[tuple[str, str], Collection[str]]:
        """Return the new IDs of the moved revision of each document."""
        return {key: sorted(others) for key in self._documents if (others := self._others(*key))}

    def _superseded(self, other: str, version: tuple) -> bool:
        """Tell whether the new ID has this revision or a newer one. The lists must give that one only to the new ID."""
        newest = self._versions.get(other)
        return bool(newest) and newest >= version and self._seen.get(str(newest[1]), {}).keys() == {other}

    def protected(self) -> dict[str, dict[str, list[str]]]:
        """Return the old IDs that must not publish now. Each has the new IDs of its moved serials."""
        found: dict[str, dict[str, list[str]]] = {}
        for (identity, serial), version in self._documents.items():
            others = [other for other, listed in self._others(identity, serial).items()
                      if not self._superseded(other, max(version, listed))]
            if others:
                found.setdefault(identity, {})[serial] = sorted(others)
        return found

    def unpublished(self, waiting: Collection[str], current: Collection[str]) -> dict[str, tuple]:
        """Return the new IDs that have no publication and are not current, with the moved version.

        ``waiting`` has the old IDs with a revision to publish.
        """
        found: dict[str, tuple] = {}
        for (identity, serial), version in self._documents.items():
            if identity in waiting:
                for other in self._others(identity, serial).keys() - self._versions.keys() - set(current):
                    found[other] = min(found.get(other, version), version)
        return found
