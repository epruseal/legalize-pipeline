"""Thin wrapper around law.go.kr OpenAPI for administrative rules."""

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


class NoResultError(RuntimeError):
    """Raised when the detail endpoint explicitly reports no matching rule."""


def _request(url: str, params: dict) -> requests.Response:
    from .source_run import active, charge_attempt
    return make_request(
        url,
        params,
        throttle=_throttle,
        api_key=LAW_API_KEY,
        max_retries=MAX_RETRIES,
        backoff_base=BACKOFF_BASE_SECONDS,
        **({'charge_daily': charge_attempt} if active.get() is not None else {}),
    )


def _require_no_api_error(root: ElementTree.Element, context: str) -> None:
    result = root.findtext("result")
    if result and "실패" in result:
        raise RuntimeError(_redact_key(f"API error ({context}): {result} - {root.findtext('msg', '')}", LAW_API_KEY))


def _require_admrule_detail_root(root: ElementTree.Element, serial_no: str) -> None:
    if root.tag == "Law" and "일치하는 행정규칙이 없습니다" in "".join(root.itertext()):
        raise NoResultError(f"no admrule detail for ID={serial_no}")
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


def get_admrule_detail(serial_no: str | int, *, refresh: bool = False) -> bytes:
    """Fetch raw administrative rule detail XML by 행정규칙일련번호."""
    serial_no = str(serial_no)
    from .source_run import active
    run = active.get()
    if run and serial_no in run.observed:
        return run.read(serial_no)
    cached = None if refresh else cache.get_validated_detail(serial_no)
    if cached:
        logger.debug("Cache hit: admrule detail serial_no=%s", serial_no)
        return cached

    resp = _request(f"{LAW_API_BASE}/lawService.do", {
        "target": "admrul",
        "ID": serial_no,
        "type": "XML",
    })
    raw = resp.content
    root, raw = parse_xml(raw, context=f"admrul detail ID={serial_no}")
    _require_no_api_error(root, f"admrul detail ID={serial_no}")
    _require_admrule_detail_root(root, serial_no)
    cache.validate_detail(raw, serial_no)
    if run and serial_no in run.targets:
        run.capture(serial_no, raw)
    else:
        cache.put_detail(serial_no, raw)
    return raw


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
