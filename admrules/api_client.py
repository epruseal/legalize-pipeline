"""Thin wrapper around law.go.kr OpenAPI for administrative rules."""

import logging
import re
from datetime import date
from hashlib import sha256
from time import sleep
from xml.etree import ElementTree

import requests

from core.http import _redact_key, make_request
from core.throttle import Throttle
from core.xml import parse_xml

from . import cache
from .config import (
    BACKOFF_BASE_SECONDS,
    LAW_API_BASE,
    LAW_API_KEY,
    MAX_RETRIES,
    REQUEST_DELAY_SECONDS,
)
from .detail_xml import parse_detail

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)


class SourceChanged(RuntimeError):
    """The lists and the details can come from two versions of the source."""


class NoResultError(SourceChanged):
    """Raised when the detail endpoint explicitly reports no matching rule."""

    def __init__(self, message: str = "", serials: dict[str, set[date | None]] | None = None):
        super().__init__(message)
        # The issue dates of each serial. None is an unknown date.
        self.serials = serials or {}


class Hold(SourceChanged):
    """Valid answers of the source do not agree about one rule (#190).

    A daily update holds the rule and publishes the others. Each other command stops, as with each SourceChanged.
    ``serials`` names the revisions of the answers. With ``retry``, the update first collects the source again.
    """

    def __init__(self, message: str, identities, serials, *, retry: bool = True):
        super().__init__(message)
        self.identities, self.serials, self.retry = frozenset(identities), frozenset(serials), retry


class UpstreamXMLFailure(RuntimeError):
    """The detail service returned the same XML error page on the first two attempts."""

    def __init__(self, serial: str, page: bytes):
        # An entry of the detail failure allowlist matches the digest of the page (#45).
        super().__init__(f"Repeated upstream XML parsing failure for admrule {serial}; "
                         f"sha256={sha256(page).hexdigest()}")
        self.serial = serial


def _xml_error_page(content: bytes) -> bool:
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, LookupError, ValueError):  # An encoding that the parser cannot read is not the page.
        return False
    ns = "{http://www.w3.org/1999/xhtml}"
    body = root.find(ns + "body")
    script = root.findtext(f"{ns}head/{ns}script") or ""
    return (root.tag == ns + "html" and root.findtext(f"{ns}head/{ns}title") == "Error"
            and body is not None and not len(body) and not (body.text or "").strip()
            and re.fullmatch(r'\s*alert\("XML 파싱중 오류 발생"\);\s*history\.back\(\);\s*', script) is not None)


def _request(url: str, params: dict) -> requests.Response:
    from .source_run import charge_attempt, check_daily_limit, record_attempt

    charge = charge_attempt if check_daily_limit.get() else record_attempt
    attempts = 0
    first_page = None

    def charge_and_count() -> None:
        nonlocal attempts
        attempts += 1
        charge()

    def repeated_error_page(error: requests.RequestException) -> bool:
        nonlocal first_page
        response = error.response
        if response is not None and response.status_code == 200:
            if attempts == 1 and _xml_error_page(response.content):
                first_page = response.content
            elif attempts == 2 and first_page is not None and response.content == first_page:
                raise UpstreamXMLFailure(params["ID"], first_page) from error
        return False

    return make_request(
        url,
        params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
        charge_daily=charge_and_count,
        non_retry_error=repeated_error_page if url.endswith("/lawService.do") else None,
    )


def _require_no_api_error(root: ElementTree.Element, context: str) -> None:
    result = root.findtext("result")
    if result and "실패" in result:
        raise RuntimeError(_redact_key(f"API error ({context}): {result} - {root.findtext('msg', '')}", LAW_API_KEY))


def _require_admrule_detail_root(root: ElementTree.Element, serial_no: str) -> None:
    if root.tag == "Law" and len(root) == 0 and " ".join((root.text or "").split()) in {
        "일치하는 행정규칙이 없습니다",
        "일치하는 행정규칙이 없습니다.",
        "일치하는 행정규칙이 없습니다. 행정규칙명을 확인하여 주십시오.",
    }:
        raise NoResultError(f"no admrule detail for ID={serial_no}", {serial_no: {None}})
    if root.tag != "AdmRulService":
        raise RuntimeError(_redact_key(f"unexpected admrule detail root tag for ID={serial_no}: {root.tag}", LAW_API_KEY))


def search_admrules(
    query: str = "",
    page: int = 1,
    display: int = 100,
    sort: str = "lasc",
    knd: str = "",
    org: str = "",
    date_range: str = "",
    history: bool = False,
) -> dict:
    """Search administrative rules via ``target=admrul``.

    Returns ``{"totalCnt": int, "page": int, "admrules": list[dict]}``.
    """
    params = {
        "target": "admrul",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
        "sort": sort,
        "nw": "2" if history else "1",
    }
    if knd:
        params["knd"] = str(knd)
    if org:
        params["org"] = str(org)
    if date_range:
        params["prmlYd"] = date_range

    resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
    root, _raw = parse_xml(resp.content, context=f"admrul search page {page}")
    _require_no_api_error(root, f"admrul search page {page}")

    if root.tag != "AdmRulSearch" or root.findtext("totalCnt") is None:
        raise RuntimeError(_redact_key(f"Unexpected admrule search response: {root.tag}", LAW_API_KEY))
    if int(root.findtext("page", "0")) != page:
        raise RuntimeError(f"Unexpected admrule search page: requested={page}")

    admrules = []
    for item in root.findall(".//admrul"):
        admrules.append({
            "행정규칙일련번호": item.findtext("행정규칙일련번호", ""),
            "행정규칙명": item.findtext("행정규칙명", ""),
            "행정규칙종류": item.findtext("행정규칙종류", ""),
            "발령일자": item.findtext("발령일자", ""),
            "발령번호": item.findtext("발령번호", ""),
            "소관부처명": item.findtext("소관부처명", ""),
            "현행연혁구분": item.findtext("현행연혁구분", ""),
            "제개정구분코드": item.findtext("제개정구분코드", ""),
            "제개정구분명": item.findtext("제개정구분명", ""),
            "행정규칙ID": item.findtext("행정규칙ID", ""),
            "행정규칙상세링크": item.findtext("행정규칙상세링크", ""),
            "시행일자": item.findtext("시행일자", ""),
            "생성일자": item.findtext("생성일자", ""),
        })

    return {
        "totalCnt": int(root.findtext("totalCnt", "0")),
        "page": int(root.findtext("page", "1")),
        "admrules": admrules,
    }


def get_admrule_detail(serial_no: str | int, *, refresh: bool = False, listing: dict | None = None) -> bytes:
    """Fetch raw administrative rule detail XML by 행정규칙일련번호.

    ``listing`` is the list row of the serial. A detail with NUL annex titles must agree with it.
    """
    serial_no = str(serial_no)
    from .source_run import active
    run = active.get()
    if run and serial_no in run.observed:
        return run.read(serial_no)
    if run and serial_no in run.missing:
        raise NoResultError(f"no admrule detail for ID={serial_no}", {serial_no: {None}})
    cached = None if refresh else cache.get_validated_detail(serial_no)
    if cached:
        logger.debug("Cache hit: admrule detail serial_no=%s", serial_no)
        return cached

    try:
        root, raw = live_detail(serial_no)
    except NoResultError:
        # One no-result response can come from a source update in progress.
        logger.warning("Rechecking empty admrule detail for ID=%s", serial_no)
        sleep(BACKOFF_BASE_SECONDS)
        try:
            root, raw = live_detail(serial_no)
        except UpstreamXMLFailure as exc:
            raise SourceChanged(f"Inconsistent detail errors for ID={serial_no}") from exc
        except NoResultError:
            if run:
                run.missing.add(serial_no)
            raise
        logger.info("Recovered admrule detail on retry for ID=%s", serial_no)
    if b"\0" in raw:
        fields = ("행정규칙ID", "행정규칙명", "발령일자", "발령번호", "시행일자", "제개정구분코드")
        if (not root.findtext(".//행정규칙ID") or not any((node.text or "").strip() for node in root.iter("조문내용"))
                or listing is not None and any(listing.get(key) != root.findtext(".//" + key) for key in fields)):
            raise SourceChanged(f"Invalid detail with NUL annex titles for ID={serial_no}")
        logger.info("Verified admrule %s with NUL-only annex titles. The cache keeps the source bytes.", serial_no)
    if run:
        run.capture(serial_no, raw)
    else:
        cache.keep_accepted(serial_no, raw)
        cache.put_detail(serial_no, raw)
    return raw


def live_detail(serial_no: str) -> tuple[ElementTree.Element, bytes]:
    """Request one detail and check it. Do not read or write the cache."""
    resp = _request(f"{LAW_API_BASE}/lawService.do", {
        "target": "admrul",
        "ID": serial_no,
        "type": "XML",
    })
    root, raw = parse_detail(resp.content, context=f"admrul detail ID={serial_no}")
    _require_no_api_error(root, f"admrul detail ID={serial_no}")
    if getattr(resp, "status_code", 200) != 200:
        raise RuntimeError(f"Unexpected HTTP status for admrule detail ID={serial_no}: {resp.status_code}")
    _require_admrule_detail_root(root, serial_no)
    cache.detail_serial(root, serial_no)
    return root, raw


def search_old_and_new(
    query: str = "",
    page: int = 1,
    display: int = 100,
    knd: str = "",
) -> dict:
    """Search the admrulOldAndNew supplementary endpoint."""
    params = {
        "target": "admrulOldAndNew",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
    }
    if knd:
        params["knd"] = str(knd)

    resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
    root, _raw = parse_xml(resp.content, context=f"admrulOldAndNew search page {page}")
    _require_no_api_error(root, f"admrulOldAndNew search page {page}")
    return {
        "totalCnt": int(root.findtext("totalCnt", "0")),
        "page": int(root.findtext("page", "1")),
        "items": [
            {child.tag: (child.text or "") for child in item}
            for item in root.findall(".//admrulOldAndNew")
        ],
    }
