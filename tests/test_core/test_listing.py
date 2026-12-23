"""Compare the received rows of a list with its total (#212)."""

import pytest

from core.listing import ListCount


@pytest.mark.parametrize("pages, complete", [
    ([(["1", "2"], 3), (["3"], 3)], True),
    ([([], 0)], True),
    ([(["1", "2"], 3), ([], 3)], False),
    ([(["1", "2"], 4), (["2", "3", "4"], 5)], True),   # The source added a row, so a row moved to the next page.
    ([(["1", "2"], 3), ([], 2)], False),               # The source removed a row, so the next page skipped one.
    ([(["1", ""], 2)], False),
    ([(["1", None, "2"], 2)], False),                  # The number of the rows alone does not show the loss.
])
def test_list_count(pages, complete):
    count = ListCount("serial")
    for serials, total in pages:
        count.add([{"serial": serial} if serial is not None else {} for serial in serials], total)
    assert count.complete is complete


def test_list_count_message():
    count = ListCount("serial")
    count.add([{"serial": "1"}, {}], 3)
    assert str(count) == "totalCnt=3 received=2 without_serial=1"
