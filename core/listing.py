"""Compare the received rows of a paged list with its total."""


class ListCount:
    """Count the rows of each page before a filter removes some of them (#212)."""

    def __init__(self, serial: str):
        self._serial = serial
        self.total = 0
        self.received = 0  # Repeated rows count. A row moves to the next page when the source adds a row.
        self.without_serial = 0

    def add(self, rows: list[dict], total: int) -> None:
        self.total = max(self.total, total)  # If the source removes a row, the next page skips one.
        self.received += len(rows)
        self.without_serial += sum(not row.get(self._serial) for row in rows)

    @property
    def complete(self) -> bool:
        return self.received >= self.total and not self.without_serial

    def __str__(self) -> str:
        return f"totalCnt={self.total} received={self.received} without_serial={self.without_serial}"
