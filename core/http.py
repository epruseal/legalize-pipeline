"""Shared HTTP request with throttle, retry, and exponential backoff."""

import hashlib
import logging
import random
import re
import time
from collections.abc import Callable, Collection
from urllib.parse import quote, quote_plus

import requests

from .quota_run import QuotaError, current_run
from .throttle import Throttle

logger = logging.getLogger(__name__)


class _BudgetAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, run, charge):
        super().__init__(max_retries=0)
        self.run = run
        self.charge = charge

    def send(self, request, **kwargs):
        with self.run.attempt(self.charge):
            response = super().send(request, **kwargs)
            # Include body failures in the same attempt as the headers.
            _ = response.content
            return response


def _redact_key(text: str, api_key: str) -> str:
    """Hide authentication values in diagnostics without changing the request."""
    if api_key:
        encoded = {quote(api_key), quote(api_key, safe=""), quote_plus(api_key), quote_plus(api_key, safe="/")}
        for value in sorted(encoded, key=len, reverse=True):
            # Ignore case only in percent escapes, not in the key itself.
            pattern = re.sub(r"%[0-9A-F]{2}", r"(?i:\g<0>)", re.escape(value))
            text = re.sub(pattern, "***", text)
        text = text.replace(api_key, "***")
    return re.sub(r"(?i)(\bOC=)[^&\s\"<>]*", r"\1***", text)


def _redact_exception(error: BaseException, api_key: str) -> None:
    """Hide the key in exception messages that callers can log, including nested exceptions."""
    def redact(value: object) -> object:
        if isinstance(value, bytes):
            text = value.decode(errors="surrogateescape")
            return _redact_key(text, api_key).encode(errors="surrogateescape")
        if isinstance(value, str):
            return _redact_key(value, api_key)
        return value

    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        pending.extend(arg for arg in current.args if isinstance(arg, BaseException))
        pending.extend(item for item in (current.__cause__, current.__context__) if item is not None)
        current.args = tuple(redact(arg) for arg in current.args)
        notes = getattr(current, "__notes__", None)
        if isinstance(notes, list):
            notes[:] = [redact(note) for note in notes]
        if isinstance(current, OSError):
            for name in ("strerror", "filename", "filename2"):
                value = getattr(current, name, None)
                if isinstance(value, (str, bytes)):
                    setattr(current, name, redact(value))


def make_request(
    url: str,
    params: dict,
    *,
    throttle: Throttle,
    api_key: str,
    max_retries: int = 3,
    backoff_base: float = 2.0,
    non_retry_statuses: Collection[int] = (),
    on_attempt: Callable[[], None] | None = None,
    charge_daily: Callable[[], None] | None = None,
    timeout: float = 30,
) -> requests.Response:
    """Make a throttled HTTP GET with retry and exponential backoff."""
    params["OC"] = api_key

    for attempt in range(max_retries + 1):
        throttle.wait()
        try:
            if on_attempt is not None:
                on_attempt()
            run = current_run()
            if run is None:
                if charge_daily is not None:
                    charge_daily()
                resp = requests.get(url, params=params, timeout=timeout)
            else:
                with requests.Session() as session:
                    session.trust_env = False
                    for prefix in ('https://', 'http://'):
                        session.mount(prefix, _BudgetAdapter(run, charge_daily))
                    resp = session.get(url, params=params, timeout=timeout, allow_redirects=False)
                if 300 <= resp.status_code < 400:
                    raise QuotaError("Redirect blocked in isolated run")
            if resp.status_code == 429:
                wait = backoff_base * (2 ** attempt) + random.uniform(0, backoff_base)
                logger.warning(f"Rate limited (429). Waiting {wait}s before retry.")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            if params.get("type") == "XML" and re.match(
                br"\s*(?:<\?xml[^>]*>\s*)?(?:<!doctype\s+html\b|<html\b)",
                resp.content.lstrip(b"\xef\xbb\xbf"),
                re.IGNORECASE,
            ):
                raise requests.RequestException(
                    "Upstream API returned HTML instead of XML (possible service maintenance); "
                    f"sha256={hashlib.sha256(resp.content).hexdigest()}",
                    response=resp,
                )
            return resp
        except requests.RequestException as e:
            _redact_exception(e, api_key)
            status = e.response.status_code if e.response is not None else None
            if status in non_retry_statuses:
                raise
            if attempt == max_retries:
                raise
            wait = backoff_base * (2 ** attempt) + random.uniform(0, backoff_base)
            logger.warning(f"Request failed: {e}. Retry {attempt + 1}/{max_retries} in {wait}s")
            time.sleep(wait)

    raise RuntimeError(f"Exceeded {max_retries} retries for {_redact_key(url, api_key)}")
