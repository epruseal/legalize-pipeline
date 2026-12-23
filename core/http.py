"""Shared HTTP request with throttle, retry, and exponential backoff."""

import hashlib
import logging
import random
import re
import time
from collections.abc import Callable, Collection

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


# The value of an ``OC=`` parameter in any letter case. Group 2 is the value.
# When a percent escape comes before OC, the name starts if the escape does not encode an ASCII
# letter. Otherwise the name starts if the character before OC is not an ASCII letter.
# So ``LAW_OC=``, ``%26OC=`` and ``%3FOC=`` match, and ``DOC=``, ``%44OC=`` and ``kordoc=`` do
# not. Letters of other scripts also start a name, so doubt hides more (#67).
# The name also starts after an escape of more layers (``%253F``, which ends in ``25`` and two hex
# digits) and after a JS escape (``\u003F``, ``\x3f``). These forms hide also when they encode an
# ASCII letter. Before #70 only the forms that end in a digit, such as ``%2544``, were hidden.
# A JS escape with a percent-encoded backslash (``%5Cu003F``, ``%5Cx3f``) also starts a name, also
# without the ``%`` (#74). The name can end in an encoded ``=`` (``OC%3D``, ``OC%253D``), as in a
# URL inside a URL (#74).
# A value that starts with a quote runs to the same quote or to the line end, and a backslash in
# double quotes escapes the next character. In single quotes a backslash escapes the next
# character, but ``\'`` can also end shell quotes (``'a\'\''``), so a value with ``\'`` in single
# quotes runs to the line end (#74). A value that starts with an escaped quote (``\"``) runs to the
# next escaped quote, and a run of two or more backslashes before a quote stays in the value. A
# value that starts with two or more backslashes and a quote (``\\\"``, JSON in JSON) runs to the
# line end (#74). The same applies to a quote right after an ``OC=`` or an encoded ``OC%3D`` or
# ``%253D`` in the value, and to a quote right after a quote, so shell quotes joined together
# (``'a'"'"'b'``, ``'a'\''b'``) stay one value. In quotes, a quote or a backslash right after such
# a name can close the quotes or open the inner value, so the value runs to the line end (#74). A ``$``
# before the opening quote (``$'a b'``) is part of the quotes (#74). Outside quotes, a backslash
# keeps the next character in the value (``a\ b``, #74). Other value characters, also after a
# closing quote, stop at ``&``, whitespace, ``"``, ``<`` and ``>``. Possessive repeats keep no
# backtracking state for each character of a long value (#70, #74).
# Do not put a capturing group in a possessive repeat here. Use ``(?:...)``. Python 3.11, 3.12.0 to
# 3.12.7 and 3.13.0 can raise ``SystemError`` for such a pattern (CPython gh-101955), and the
# redaction then fails (#98). A group around the full repeat, such as group 2, is safe.
_NAME_BEFORE = r"(?:(?<=OC=)|(?<=OC%3D)|(?<=%253D))"
_UNCLEAR = _NAME_BEFORE + r"(?=[\"'\\])[^\r\n]*+"
_OC_QUOTED = "|".join([
    r'\$?"(?:' + _UNCLEAR + r'|[^"\\\r\n]|\\[^\r\n])*+"?',
    r"\$?'(?:" + _UNCLEAR + r"|[^'\\\r\n]|\\[^'\r\n])*+(?:'|\\'[^\r\n]*+)?",
    r'\\"(?:' + _UNCLEAR + r'|[^\\\r\n]|\\{2,}"|\\+[^\\"\r\n])*+(?:\\")?',
    r"\\'(?:" + _UNCLEAR + r"|[^\\\r\n]|\\{2,}'|\\+[^\\'\r\n])*+(?:\\')?",
    r"\\{2,}[\"'][^\r\n]*+",
])
OC_VALUE = re.compile(r"(?i)((?<!%4[1-9A-F]|%5[0-9A]|%6[1-9A-F]|%7[0-9A])"
                      r"(?:(?<=%[0-9A-F]{2})|(?<=25[0-9A-F]{2})|(?<=\\u[0-9A-F]{4})|(?<=\\x[0-9A-F]{2})"
                      r"|(?<=5Cu[0-9A-F]{4})|(?<=5Cx[0-9A-F]{2})"
                      r"|(?<!(?-i:[A-Za-z])))OC(?:=|%(?:25)*+3D))"
                      r"((?:(?:" + _NAME_BEFORE + r"|(?<=[\"']))(?:" + _OC_QUOTED + r")"
                      r"|\\[^\r\n]|[^&\s\"<>])*+)")


def _key_pattern(api_key: str) -> re.Pattern | None:
    """Match the key in raw or URL-encoded form.

    Each character matches as itself or as the percent escapes of its UTF-8 bytes in any hex case,
    and a space also matches ``+``. So every ``quote`` and ``quote_plus`` form and mixed forms match.
    """
    if not api_key:
        return None
    parts = []
    for char in api_key:
        forms = [re.escape(char), "".join(f"%[{b >> 4:X}{b >> 4:x}][{b & 15:X}{b & 15:x}]" for b in char.encode())]
        if char == " ":
            forms.append(r"\+")
        parts.append("(?:" + "|".join(forms) + ")")
    return re.compile("".join(parts))


def _hide_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """Replace each span with ``***``. Overlapping or touching spans become one.

    An empty span inserts ``***``, so an empty ``OC=`` value shows as ``OC=***`` as before.
    ``core.enforcement_update`` removes empty spans before the call and keeps ``OC=`` (#71).
    """
    joined: list[list[int]] = []
    for start, end in sorted(spans):
        if joined and start <= joined[-1][1]:
            joined[-1][1] = max(joined[-1][1], end)
        else:
            joined.append([start, end])
    pieces, at = [], 0
    for start, end in joined:
        pieces += [text[at:start], "***"]
        at = end
    return "".join(pieces) + text[at:]


def _redact_key(text: str, api_key: str) -> str:
    """Hide authentication values in diagnostics without changing the request.

    Both rules find their matches in the original text, so a key that overlaps an ``OC`` name
    cannot remove the name before the value is found (#67).
    """
    spans = [match.span(2) for match in OC_VALUE.finditer(text)]
    pattern = _key_pattern(api_key)
    if pattern is not None:
        spans += [match.span() for match in pattern.finditer(text)]
    return _hide_spans(text, spans)


def _escaped(digits: str) -> str:
    """Return a pattern for one character as a percent escape (also nested) or a JS escape."""
    return rf"(?:%(?:25)*{digits}|(?:\\|%(?:25)*5C)(?:u00|x){digits})"


# An ``OC`` parameter of a URL in stored data. ``OC_VALUE`` is wider: a log can hide too much, but stored data must
# keep the text around the key. After an escaped equals sign, an escaped delimiter of the same layer ends the value.
_AND = rf"(?:&(?:amp;|#38;|#x26;)?|{_escaped('26')})"
_NEXT_PARAMETER = re.compile(_AND, re.IGNORECASE)
KEY_PARAMETER = re.compile(
    rf"(?P<before>\?|{_escaped('3F')}|{_AND})(?:O|%(?:25)*[46]F)(?:C|%(?:25)*[46]3)"
    r"(?:%(?P<layers>(?:25)*)3D(?P<escaped>(?:(?!%(?P=layers)(?:2[02367]|3[CE]|5C|0[9AD]))[^\s&#\"'<>\\])*)"
    r"|(?:=|\\(?:u00|x)3D)(?P<value>[^\s&#\"'<>\\]*))",
    re.IGNORECASE,
)


def drop_key_parameter(url: str) -> str:
    """Remove each ``OC`` parameter from a link before the link goes into a file (#178).

    ``***`` is for diagnostics. A stored link without the parameter works again with the key of its reader.
    """
    while match := KEY_PARAMETER.search(url):
        after = _NEXT_PARAMETER.match(url, match.end())
        # The parameter goes with one delimiter: the one after it, or the one before it when it is the last.
        url = (url[:match.end("before")] + url[after.end():]) if after else url[:match.start()] + url[match.end():]
    return url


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
