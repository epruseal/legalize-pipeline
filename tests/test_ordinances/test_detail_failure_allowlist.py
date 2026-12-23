from datetime import date
from xml.etree import ElementTree

import pytest

from ordinances import detail_failure_allowlist, fetch_cache

LISTED = {
    "692085": RuntimeError("invalid 자치법규일련번호=<missing>"),
    "1164395": RuntimeError("invalid 자치법규일련번호=<missing>"),
    "2000603": ElementTree.ParseError("mismatched tag: line 1, column 320"),
}
# The history fetch verifies these repeated CDATA errors itself (#156).
VERIFIED_BY_FETCH = (
    "669643 672797 685898 693438 701762 704067 704068 771298 795165 813696 813697 849561 868775 "
    "886588 888577 888578 890062 898958 900044 900045 900046 900047 900048 900049 960467 1004478 "
    "1011821 1039553 1152684 1172877 1172879 1177584"
).split()
# The cache already has valid originals of these revisions.
WITH_ORIGINALS = ("884951", "884952")
# These entries expired on 2026-10-31, and the source returned the listed revisions after that.
EXPIRED = (
    "722942 729362 729365 729366 733015 737279 740452 770827 834214 849946 852874 859315 862899 866942 "
    "874079 874969 899529 949968 1001768 1037286 1079638 1083571 1120350 1174287 1174290 1174298"
).split()


@pytest.fixture(autouse=True)
def _fresh_allowlist():
    detail_failure_allowlist.load_allowlist.cache_clear()
    yield
    detail_failure_allowlist.load_allowlist.cache_clear()


def test_only_unconfirmed_failures_are_listed():
    assert set(detail_failure_allowlist.load_allowlist()) == set(LISTED)


@pytest.mark.parametrize("serial", LISTED)
def test_listed_failures_are_expiring_and_error_specific(serial):
    last_day, expired = date(2027, 1, 30), date(2027, 1, 31)
    assert detail_failure_allowlist.is_listed(serial, today=last_day)
    assert detail_failure_allowlist.accepted_entry(serial, LISTED[serial], today=last_day)
    assert detail_failure_allowlist.accepted_entry(serial, RuntimeError("500 Server Error"), today=last_day) is None
    assert not detail_failure_allowlist.is_listed(serial, today=expired)
    assert detail_failure_allowlist.accepted_entry(serial, LISTED[serial], today=expired) is None


def test_history_fetch_selects_removed_serials_and_skips_listed_ones(monkeypatch, tmp_path):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 23)

    monkeypatch.setattr(detail_failure_allowlist, "date", FixedDate)
    monkeypatch.setattr(fetch_cache.cache, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(fetch_cache.cache, "HISTORY_DIR", tmp_path / "history")
    removed = [*VERIFIED_BY_FETCH, *WITH_ORIGINALS, *EXPIRED]
    assert len(set(removed)) == 60
    entries = [{"자치법규ID": "1", "자치법규일련번호": serial} for serial in [*removed, *LISTED]]
    assert fetch_cache.missing_detail_entries(entries) == entries[:60]
