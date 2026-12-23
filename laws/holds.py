"""Stop a newer version of a law when an older version is unavailable (#215)."""

import re
from dataclasses import dataclass

from . import current_list
from .api_client import normalize_history_law_name
from .converter import revision_order


@dataclass
class Failure:
    """A version that the run cannot publish, or a version list that it cannot use."""

    row: dict     # the list row of the version. A version list has only the title.
    law_id: str   # empty when no response gave it
    reason: str

    @property
    def order(self) -> tuple | None:
        date = re.sub(r"\D", "", self.row.get("공포일자") or "")
        return revision_order(date, self.row.get("공포번호", ""), self.row["법령일련번호"]) if len(date) == 8 else None


def blocking_reason(failures: list[Failure], law_id: str, title: str) -> str:
    """Return why the run must not publish the next version of a law, or an empty string.

    A failure without a 법령ID can belong to each law with its title. A version that is older than the
    published one cannot be appended in any case, so it does not stop the newer versions.
    """
    related = [failure for failure in failures if (
        failure.law_id == law_id if failure.law_id else
        normalize_history_law_name(failure.row["법령명한글"]) == normalize_history_law_name(title))]
    head = current_list.published_heads({law_id}).get(law_id) if related else None
    return next((failure.reason for failure in related
                 if head is None or failure.order is None or failure.order > head[0]), "")
