"""Find the published revisions to which the source later gave another 자치법규ID (#285).

The document of such a revision has the old ID. The next revision of the old ID would remove it as its own old document,
but it can be the current document of the new ID.
"""

from collections.abc import Iterable


class MovedRevisions:
    """Compare the documents in HEAD with the received rows of the source lists."""

    def __init__(self, documents: Iterable[tuple[str, str]]):
        """``documents`` has the ID and the serial of each document."""
        self._documents = sorted(set(documents))
        self._listed: dict[str, set[str]] = {serial: set() for _, serial in self._documents}

    def see(self, rows: Iterable[dict]) -> None:
        """Record rows. One row with another ID is sufficient, so the rows of an incomplete list are also useful."""
        for row in rows:
            if (serial := row.get("자치법규일련번호")) in self._listed and row.get("자치법규ID"):
                self._listed[serial].add(row["자치법규ID"])

    def found(self) -> dict[str, dict[str, list[str]]]:
        """Return the old IDs of the moved documents. Each has the new IDs by serial.

        These ordinances must not publish. This ends only when the source gives the old ID back, or when no document has
        the old ID with that serial. A newer revision of the new ID does not end it.
        """
        found: dict[str, dict[str, list[str]]] = {}
        for identity, serial in self._documents:
            if others := self._listed[serial] - {identity}:
                found.setdefault(identity, {})[serial] = sorted(others)
        return found
