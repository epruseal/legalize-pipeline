"""Thin wrapper around law.go.kr OpenAPI for precedents."""

import logging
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

logger = logging.getLogger(__name__)

_throttle = Throttle(REQUEST_DELAY_SECONDS)


def _request(url: str, params: dict) -> requests.Response:
    """Make a throttled request with retry and exponential backoff."""
    return make_request(
        url, params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
    )


def is_no_result(root: ElementTree.Element) -> bool:
    """Tell if a detail response says that the precedent does not exist. A failure response never does."""
    return (root.tag == "Law" and "실패" not in root.findtext("result", "")
            and "일치하는 판례가 없습니다" in "".join(root.itertext()))


def _text(root: ElementTree.Element) -> str:
    """Put a space between the elements, so that the key filter finds a parameter at the start of a text."""
    return " ".join(" ".join(root.itertext()).split())


def _unexpected_response(context: str, root: ElementTree.Element) -> RuntimeError:
    # Hide the key before the cut. A cut can leave a part of the key that the filter does not find.
    return RuntimeError(_redact_key(f"Unexpected response ({context}): <{root.tag}> {_text(root)}", LAW_API_KEY)[:300])


def search_precedents(
    query: str = "",
    page: int = 1,
    display: int = 100,
    sort: str = "dasc",
    court: str = "",
    date_range: str = "",
) -> dict:
    """Search precedents via the search API.

    Returns dict with keys: totalCnt, page, precedents (list of precedent metadata dicts).
    """
    params = {
        "target": "prec",
        "type": "XML",
        "query": query,
        "page": str(page),
        "display": str(display),
        "sort": sort,
    }
    if court:
        params["curt"] = court
    if date_range:
        params["prncYd"] = date_range

    resp = _request(f"{LAW_API_BASE}/lawSearch.do", params)
    root, _raw = parse_xml(resp.content, context=f"prec search page {page}")

    # Check for error response
    result = root.findtext("result")
    if result and "실패" in result:
        raise RuntimeError(_redact_key(f"API error (search page {page}): {result} - {root.findtext('msg', '')}", LAW_API_KEY))

    total = root.findtext("totalCnt")
    if total is None:
        # An empty list has a total of 0. A response without a total is not a list (#209).
        raise _unexpected_response(f"prec search page {page}", root)
    page_num = root.findtext("page", "1")

    precedents = []
    for item in root.findall(".//prec"):
        precedents.append({
            "판례일련번호": item.findtext("판례일련번호", "").strip(),
            "사건명": item.findtext("사건명", ""),
            "사건번호": item.findtext("사건번호", ""),
            "선고일자": item.findtext("선고일자", ""),
            "선고": item.findtext("선고", ""),
            "법원명": item.findtext("법원명", ""),
            "법원종류코드": item.findtext("법원종류코드", ""),
            "사건종류명": item.findtext("사건종류명", ""),
            "사건종류코드": item.findtext("사건종류코드", ""),
            "판결유형": item.findtext("판결유형", ""),
            "데이터출처명": item.findtext("데이터출처명", ""),
            "판례상세링크": item.findtext("판례상세링크", ""),
        })

    return {"totalCnt": int(total), "page": int(page_num), "precedents": precedents}


class NoResultError(RuntimeError):
    """Raised when the detail API returns a "no matching precedent" response.

    The upstream API returns HTTP 200 with ``<Law>일치하는 판례가 없습니다...</Law>``
    for certain IDs that the search API lists but the detail API cannot resolve.
    These responses must not be cached as valid precedent XML.
    """

    def __init__(self, prec_id: str, message: str) -> None:
        super().__init__(f"No precedent for ID {prec_id}: {message}")
        self.prec_id = prec_id
        self.message = message


def get_precedent_detail(prec_id: str | int, *, refresh: bool = False, write_cache: bool = True) -> bytes:
    """Fetch raw precedent detail XML by ID.

    Checks cache first unless ``refresh`` is true. Fetches from API if not cached,
    validates that the response is a ``PrecService`` with the requested ID, stores to cache unless
    ``write_cache`` is false, and returns raw XML bytes. Raises :class:`NoResultError`
    for the "no matching precedent" error response so the caller can record the ID
    in the negative cache without polluting the positive cache. Any other response is an
    error. A later run that has the ID as a candidate requests it again (#208, #211).
    """
    prec_id = str(prec_id)

    cached = cache.get_detail(prec_id)
    if cached and not refresh:
        logger.debug(f"Cache hit: detail prec_id={prec_id}")
        return cached

    params = {
        "target": "prec",
        "ID": prec_id,
        "type": "XML",
    }
    resp = _request(f"{LAW_API_BASE}/lawService.do", params)
    raw = resp.content

    root, raw = parse_xml(raw, context=f"prec detail ID={prec_id}")
    result = root.findtext("result")
    if result and "실패" in result:
        raise RuntimeError(_redact_key(f"API error for prec_id {prec_id}: {result} - {root.findtext('msg', '')}", LAW_API_KEY))

    if is_no_result(root):
        raise NoResultError(prec_id, _redact_key(_text(root), LAW_API_KEY))
    if root.tag != "PrecService":
        raise _unexpected_response(f"prec detail ID={prec_id}", root)
    serial = (root.findtext("판례정보일련번호") or "").strip()
    if not serial or serial != prec_id:
        # Do not store or publish the detail of another precedent, or an empty one (#211).
        raise RuntimeError(_redact_key(
            f"prec detail ID={prec_id} returned invalid 판례정보일련번호={serial or '<missing>'}", LAW_API_KEY)[:300])

    if write_cache:
        cache.put_detail(prec_id, raw)
    return raw
