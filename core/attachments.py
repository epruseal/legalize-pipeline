"""Attachment originals: link keys, cache records, fetch, kordoc conversion, rendering.

The compiler (Rust) implements the link parser and the rendering rules with the
same byte-level contract. Keep `attachment_key`, the record validation table,
`annotate_attachments` and `append_section` in step with the compiler.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import itertools
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
from urllib.parse import urljoin

import requests
import urllib3

from .config import CACHE_ROOT

logger = logging.getLogger(__name__)

SCHEMA = 1
DOWNLOAD_URL = "https://www.law.go.kr/LSW/flDownload.do?flSeq={key}"
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_CONVERTED_BYTES = 10 * 1024 * 1024
MAX_ATTEMPTS = 3
MAX_REDIRECTS = 3
DEFAULT_DELAY = 1.0
DEFAULT_CONVERT_TIMEOUT = 120.0
# After this period, preparation records a transient fetch failure as a final failure, and prepare-new stops its new
# tries of an HTTP 404.
PENDING_PERIOD = timedelta(days=3)
# After this number of network_error results, a run stops its tries. Each one can wait for minutes, also
# when the source stops in the middle of a body.
MAX_NO_RESPONSE = 10
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The spec fixes no socket timeout. A hung socket becomes a network error.
REQUEST_TIMEOUT = (30, 120)
FORMATS = ("ole", "hwp3", "zip", "pdf", "png", "jpeg", "gif", "unknown")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_HEADING_RE = re.compile(r"^(#{1,6})([ \t]|$)")
_FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")
# One part of an HTML page that shows no document content.
_EMPTY_PART_RE = re.compile(
    rb"\s+|\xef\xbb\xbf|(?P<script><script\b[^>]*>.*?</script\s*>)|<title\b[^>]*>.*?</title\s*>|<!--.*?-->"
    rb"|<(?:!doctype|meta|/?(?:html|head|body))\b[^>]*>", re.IGNORECASE | re.DOTALL)
# An original with one of these names can start with "<". With a name such as .hwp, the source sent error pages and
# encrypted files (#234).
_HTML_NAMES = (".htm", ".html", ".txt", ".bak")
# The source kept these pages of other servers as the originals, with the names of the originals (#234).
_NOTICES = tuple(text.encode(charset) for charset in ("utf-8", "cp949")
                 for text in ("요청하신 페이지를 찾을 수 없습니다", "웹 보안 정책 위반"))


class AttachmentCacheError(RuntimeError):
    """A cache record breaks the record table. Builds stop on this error."""


class AttachmentPending(AttachmentCacheError):
    """A transient fetch failure waits for the next run."""


# ---------------------------------------------------------------------------
# 1. Link keys
# ---------------------------------------------------------------------------


def _ascii_lower(text: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _is_ascii_digits(text: str) -> bool:
    return bool(text) and all("0" <= c <= "9" for c in text)


def _strip_scheme(url: str) -> str | None:
    """Apply steps 2 to 4 of the link algorithm. Return the text after the authority."""
    lowered = _ascii_lower(url[:8])
    if lowered.startswith("http://"):
        rest = url[7:]
    elif lowered.startswith("https://"):
        rest = url[8:]
    else:
        return None
    slash = rest.find("/")
    if slash < 0:
        return None
    authority = rest[:slash]
    if "@" in authority or ":" in authority:
        return None
    if not _is_law_host(authority):
        return None
    return rest[slash:]


def _is_law_host(host: str) -> bool:
    host = _ascii_lower(host)
    return host == "law.go.kr" or host.endswith(".law.go.kr")


def link_key(url: str) -> str | None:
    """Return the flSeq key of a law.go.kr download link, or None for a link error."""
    hash_at = url.find("#")
    if hash_at >= 0:
        url = url[:hash_at]
    rest = _strip_scheme(url)
    if rest is None:
        return None
    question = rest.find("?")
    if question < 0:
        return None
    path, query = rest[:question], rest[question + 1:]
    if not path.endswith("/flDownload.do"):
        return None
    values = []
    for piece in query.split("&"):
        name, _sep, value = piece.partition("=")
        if name == "flSeq":
            values.append(value)
    if len(values) != 1:
        return None
    value = values[0]
    if not _is_ascii_digits(value) or len(value) > 20:
        return None
    return value


def candidate_link(attachment: dict) -> str:
    link = attachment.get("파일링크") or ""
    return link if link != "" else (attachment.get("PDF링크") or "")


def attachment_key(attachment: dict) -> str | None:
    return link_key(candidate_link(attachment))


def download_url(key: str) -> str:
    return DOWNLOAD_URL.format(key=key)


# ---------------------------------------------------------------------------
# 2. Cache layout, locking, records
# ---------------------------------------------------------------------------


def default_cache_root() -> Path:
    configured_root = os.environ.get("LEGALIZE_ATTACHMENT_CACHE_DIR")
    return Path(configured_root) if configured_root else CACHE_ROOT / "attachments"


def key_dir(root: Path, key: str) -> Path:
    shard = key[-3:] if len(key) >= 3 else key.rjust(3, "0")
    return Path(root) / shard / key


@contextlib.contextmanager
def locked_key(root: Path, key: str) -> Iterator[Path]:
    """Hold the key lock, then remove temporary files left by an interrupted writer."""
    directory = key_dir(root, key)
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ".lock", "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            for leftover in directory.glob(".*.tmp-*"):
                with contextlib.suppress(FileNotFoundError):
                    if leftover.name.startswith(".kordoc.tmp-") and not leftover.is_symlink() and leftover.is_dir():
                        shutil.rmtree(leftover)
                    else:
                        leftover.unlink()
            yield directory
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _replace_file(path: Path, content: bytes) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def dump_record(record: dict) -> bytes:
    return (json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def _remove(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


class _Pairs(list):
    """Raw key-value pairs of one JSON object."""


def _reject_constant(name: str):
    raise AttachmentCacheError(f"non-standard JSON constant {name}")


_INT_MIN, _INT_MAX = -(2 ** 63), 2 ** 64 - 1
# serde_json stops at 128 nested arrays and objects. The top-level object counts as one.
_MAX_DEPTH = 127


def _parse_int(text: str) -> int | float:
    """Read an integer as serde_json does.

    serde_json reads "-0" and integers outside the i64 and u64 range as f64.
    Known integer fields then reject the float. An infinite value is an error.
    """
    if text == "-0":
        return -0.0
    if len(text.lstrip("-")) <= 20:  # 2**64 - 1 has 20 digits.
        value = int(text)
        if _INT_MIN <= value <= _INT_MAX:
            return value
    return _parse_float(text)


def _parse_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise AttachmentCacheError(f"number out of range: {text[:40]}")
    return value


def _has_lone_surrogate(text: str) -> bool:
    return any("\ud800" <= char <= "\udfff" for char in text)


def _check_values(parsed) -> None:
    """Reject what serde_json rejects after parsing: lone surrogates and deep nesting."""
    pending = [(parsed, 0)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, str):
            if _has_lone_surrogate(value):
                raise AttachmentCacheError("string contains a lone surrogate")
        elif isinstance(value, list):  # Also _Pairs.
            depth += 1
            if depth > _MAX_DEPTH:
                raise AttachmentCacheError(f"nesting deeper than {_MAX_DEPTH}")
            if isinstance(value, _Pairs):
                for name, item in value:
                    pending.append((name, depth))
                    pending.append((item, depth))
            else:
                pending.extend((item, depth) for item in value)


def _load_record(path: Path) -> dict | None:
    """Read one top-level JSON object. Reject duplicate top-level keys."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        # A key path that is a file, or a permission error, is a damaged cache.
        raise AttachmentCacheError(f"{path}: cannot read: {exc}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_Pairs, parse_constant=_reject_constant,
                            parse_int=_parse_int, parse_float=_parse_float)
    except (ValueError, RecursionError) as exc:
        # ValueError covers invalid UTF-8, JSONDecodeError and integers above the digit limit.
        raise AttachmentCacheError(f"{path}: invalid JSON: {exc}") from exc
    except AttachmentCacheError as exc:
        raise AttachmentCacheError(f"{path}: {exc}") from exc
    try:
        _check_values(parsed)
    except AttachmentCacheError as exc:
        raise AttachmentCacheError(f"{path}: {exc}") from exc
    if not isinstance(parsed, _Pairs):
        raise AttachmentCacheError(f"{path}: top level is not an object")
    record: dict = {}
    for name, value in parsed:
        if name in record:
            raise AttachmentCacheError(f"{path}: duplicate key {name!r}")
        record[name] = value
    return record


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_hex64(value) -> bool:
    return isinstance(value, str) and _HEX64_RE.fullmatch(value) is not None


FETCH_REASONS = frozenset({
    "too_many_redirects", "redirect_off_host", "network_error", "too_large", "unexpected_encoding",
    "empty_body", "truncated", "html_error", "text_error",
})
CONVERT_REASONS = frozenset({"unsupported_format", "converter_error", "timeout", "empty_output", "output_too_large"})
_HTTP_REASON_RE = re.compile(r"http_[0-9]{3}")


def _is_fetch_reason(value) -> bool:
    return isinstance(value, str) and (value in FETCH_REASONS or _HTTP_REASON_RE.fullmatch(value) is not None)


def is_transient_fetch_reason(reason: str) -> bool:
    """Tell whether a later fetch can succeed. This is the only place that classifies fetch reasons."""
    return reason in {"network_error", "truncated", "http_429"} or reason.startswith("http_5")


def _is_convert_reason(value) -> bool:
    return isinstance(value, str) and value in CONVERT_REASONS


def _require(record: dict, path: Path, checks: dict[str, Callable[[object], bool]]) -> None:
    for name, check in checks.items():
        if name not in record or not check(record[name]):
            raise AttachmentCacheError(f"{path}: invalid field {name!r}")


def _check_schema(value) -> bool:
    return _is_int(value) and value == SCHEMA


def read_meta(directory: Path, key: str) -> dict | None:
    path = directory / "meta.json"
    record = _load_record(path)
    if record is None:
        return None
    common = {
        "schema": _check_schema,
        "key": lambda value: value == key and isinstance(value, str),
        "url": lambda value: isinstance(value, str),
        "fetched_at": lambda value: isinstance(value, str),
    }
    status = record.get("status")
    if status == "ok":
        _require(record, path, {
            **common,
            "sha256": _is_hex64,
            "size": lambda value: _is_int(value) and value >= 1,
            "format": lambda value: isinstance(value, str) and value in FORMATS,
            "attempts": lambda value: _is_int(value) and value >= 1,
        })
    elif status == "failed":
        _require(record, path, {
            **common,
            "reason": _is_fetch_reason,
            "http_status": lambda value: value is None or _is_int(value),
            "attempts": lambda value: _is_int(value) and value >= 0,
        })
    else:
        raise AttachmentCacheError(f"{path}: invalid field 'status'")
    return record


def read_convert(directory: Path) -> dict | None:
    path = directory / "convert.json"
    record = _load_record(path)
    if record is None:
        return None
    common = {
        "schema": _check_schema,
        "source_sha256": _is_hex64,
        "converter": lambda value: isinstance(value, str),
    }
    status = record.get("status")
    if status == "ok":
        _require(record, path, {
            **common,
            "sha256": _is_hex64,
            "size": lambda value: _is_int(value) and value >= 1,
        })
    elif status == "failed":
        _require(record, path, {**common, "reason": _is_convert_reason})
    else:
        raise AttachmentCacheError(f"{path}: invalid field 'status'")
    return record


def read_pending(directory: Path) -> dict | None:
    """Read the transient failure of a key that has no meta.json yet.

    The compiler does not read this file. It reports the key as 미수집.
    """
    path = directory / "fetch_pending.json"
    record = _load_record(path)
    if record is not None:
        _require(record, path, {
            "schema": _check_schema,
            "first_failed_at": _is_time,
            "reason": _is_fetch_reason,
        })
    return record


def _waits_after_404(directory: Path, meta: dict) -> bool:
    """Tell whether prepare-new must try this attachment again in its next run (#248).

    The source also sends HTTP 404 for an attachment that it has. Only prepare-new writes first_failed_at. A 404
    without it is final, because an incremental update can have published it.
    """
    if meta["status"] != "failed" or meta["reason"] != "http_404" or "first_failed_at" not in meta:
        return False
    if not _is_time(meta["first_failed_at"]) or not _is_time(meta["fetched_at"]):
        raise AttachmentCacheError(f"{directory / 'meta.json'}: invalid time of a 404")
    return _parse_time(meta["fetched_at"]) - _parse_time(meta["first_failed_at"]) < PENDING_PERIOD


def _is_time(value) -> bool:
    try:
        return isinstance(value, str) and bool(_parse_time(value))
    except ValueError:
        return False


def _parse_time(value: str) -> datetime:
    return datetime.strptime(value, _TIME_FORMAT)


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_TIME_FORMAT)


def _converted_matches(directory: Path, record: dict) -> bool:
    """Return True when converted.md is the recorded UTF-8 text. Otherwise convert again."""
    content = _matching_content(directory / "converted.md", record["sha256"], record["size"])
    if content is None:
        return False
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _file_matches(path: Path, sha256: str, size: int) -> bool:
    return _matching_content(path, sha256, size) is not None


def _matching_content(path: Path, sha256: str, size: int) -> bytes | None:
    """Return the file content when it has the recorded size and sha256, else None."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        # A directory or an unreadable file needs an operator. Report it and skip the key.
        raise AttachmentCacheError(f"{path}: cannot read: {exc}") from exc
    if len(content) == size and hashlib.sha256(content).hexdigest() == sha256:
        return content
    return None


# ---------------------------------------------------------------------------
# 3. Fetch
# ---------------------------------------------------------------------------


def detect_format(content: bytes) -> str:
    if content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole"
    if content.startswith(b"HWP Document File V3"):
        return "hwp3"
    if content.startswith(b"PK\x03\x04"):
        return "zip"
    if content.startswith(b"%PDF"):
        return "pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if content.startswith(b"GIF8"):
        return "gif"
    return "unknown"


def _looks_like_html(content: bytes) -> bool:
    if content.startswith(b"\xef\xbb\xbf"):
        content = content[3:]
    content = content.lstrip(b" \t\n\r\x0c")
    return content.startswith(b"<")


def _is_script_page(content: bytes) -> bool:
    """Tell whether the body is a page that has a script and no document content.

    The source sends such a page with HTTP 200, and with the file name of the original, when it cannot give the
    original (#187). The scan stops at the first document content.
    """
    end, script = 0, False
    while part := _EMPTY_PART_RE.match(content, end):
        end, script = part.end(), script or part["script"] is not None
    return script and end == len(content)


def _attachment_name(headers) -> str:
    """Return the file name in lower case if the source sends the body as an attachment, or an empty string."""
    header = Message()
    header["Content-Disposition"] = headers.get("Content-Disposition") or ""
    return header.get_filename("").strip().lower() if header.get_content_disposition() == "attachment" else ""


@dataclass
class FetchResult:
    status: str
    attempts: int
    content: bytes = b""
    format: str = ""
    reason: str = ""
    http_status: int | None = None


class _Abort(Exception):
    def __init__(self, reason: str, http_status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.http_status = http_status


_NETWORK_ERRORS = (requests.RequestException, urllib3.exceptions.HTTPError, http.client.HTTPException, OSError)
_SHORT_BODY_ERRORS = (urllib3.exceptions.IncompleteRead, http.client.IncompleteRead)


def _is_short_body(error: BaseException) -> bool:
    """Return True when the error chain shows a body shorter than Content-Length.

    urllib3 raises IncompleteRead, often wrapped in ProtocolError, and requests can wrap
    that again in ChunkedEncodingError. Search causes, contexts and exception arguments.
    """
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, _SHORT_BODY_ERRORS):
            return True
        pending.extend(item for item in (current.__cause__, current.__context__, *current.args)
                       if isinstance(item, BaseException))
    return False


def _redirect_allowed(url: str) -> bool:
    """Check a redirect target with the link rule and with the host that urllib3 connects to.

    The link rule ends the authority at the first "/". urllib3 also ends it at "?", "#" and "\\".
    """
    rest = _strip_scheme(url)
    if rest is None:
        return False
    authority = url[: len(url) - len(rest)]
    if any(char in authority for char in "?#\\"):
        return False
    try:
        host = urllib3.util.parse_url(url).host
    except urllib3.exceptions.LocationParseError:
        return False
    return host is not None and _is_law_host(host)


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": "legalize-pipeline", "Accept-Encoding": "identity"})
    return session


class Fetcher:
    """Download originals with manual redirects, retries and a fixed request gap.

    no_response counts the keys that fetch_key tried with this object and that gave network_error.
    not_found has the time of the first HTTP 404 of each key that gave one to fetch_key with this object.
    """

    def __init__(self, session: requests.Session | None = None, *, delay: float = DEFAULT_DELAY,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        self.session = session or make_session()
        self.delay = delay
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None
        self.no_response = 0
        self.not_found: dict[str, str] = {}

    def _get(self, url: str):
        if self._last_request is not None:
            wait = self.delay - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()
        return self.session.get(
            url,
            headers={"User-Agent": "legalize-pipeline", "Accept-Encoding": "identity"},
            stream=True,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )

    def _final_response(self, url: str):
        current = url
        redirects = 0
        while True:
            try:
                response = self._get(current)
            except requests.RequestException:
                raise
            except ValueError as exc:
                # requests parses Location even with allow_redirects=False and raises ValueError
                # for a malformed value, for example "http://[::1".
                raise _Abort("redirect_off_host") from exc
            if response.status_code not in _REDIRECT_STATUSES or not response.headers.get("Location"):
                return response
            location = response.headers["Location"]
            response.close()
            if redirects >= MAX_REDIRECTS:
                raise _Abort("too_many_redirects")
            redirects += 1
            try:
                current = urljoin(current, location)
            except ValueError as exc:
                # urljoin rejects some Location values, for example a malformed IPv6 host.
                raise _Abort("redirect_off_host") from exc
            if not _redirect_allowed(current):
                raise _Abort("redirect_off_host")

    @staticmethod
    def _read_body(response) -> bytes:
        chunks = []
        total = 0
        while True:
            chunk = response.raw.read(1024 * 1024, decode_content=False)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise _Abort("too_large")
            chunks.append(chunk)
        return b"".join(chunks)

    def download(self, url: str) -> FetchResult:
        attempts = 0
        while True:
            attempts += 1
            try:
                response = self._final_response(url)
                try:
                    status = response.status_code
                    retryable = status == 429 or 500 <= status <= 599
                    if retryable and attempts < MAX_ATTEMPTS:
                        continue
                    if status != 200:
                        return FetchResult("failed", attempts, reason=f"http_{status}", http_status=status)
                    content = self._read_body(response)
                    headers = response.headers
                finally:
                    response.close()
            except _Abort as abort:
                return FetchResult("failed", attempts, reason=abort.reason, http_status=abort.http_status)
            except _NETWORK_ERRORS as error:
                if attempts < MAX_ATTEMPTS:
                    continue
                # The last attempt decides the reason. A short body is truncated, not a network error.
                if _is_short_body(error):
                    return FetchResult("failed", attempts, reason="truncated", http_status=200)
                return FetchResult("failed", attempts, reason="network_error")
            return _judge_body(content, headers, attempts)


def _judge_body(content: bytes, headers, attempts: int) -> FetchResult:
    def failed(reason: str) -> FetchResult:
        return FetchResult("failed", attempts, reason=reason, http_status=200)

    encoding = headers.get("Content-Encoding")
    if encoding is not None and encoding.strip().lower() != "identity":
        return failed("unexpected_encoding")
    if not content:
        return failed("empty_body")
    length = headers.get("Content-Length")
    # A non-numeric Content-Length gives no length to compare, so it is ignored.
    if length is not None and _is_ascii_digits(length.strip()):
        if (length.strip().lstrip("0") or "0") != str(len(content)):
            return failed("truncated")
    detected = detect_format(content)
    if detected == "unknown":
        name = _attachment_name(headers)
        if _is_script_page(content) or _looks_like_html(content) and (
                not name.endswith(_HTML_NAMES) or any(notice in content for notice in _NOTICES)):
            return failed("html_error")
        content_type = (headers.get("Content-Type") or "").strip().lower()
        if not name and content_type.startswith(("text/", "application/json")):
            return failed("text_error")
    return FetchResult("ok", attempts, content=content, format=detected, http_status=200)


def fetch_key(fetcher: Fetcher, root: Path, key: str, *, retry_failed: bool = False,
              defer_transient: bool = False, wait_after_404: bool = False) -> str:
    """Fetch one key. Return fetched, failed, skipped, pending, not_tried, not_found or waiting.

    The first HTTP 404 of a key with this fetcher gives not_found and records nothing. The caller tries the key again
    after the other keys. If the second try gives a transient failure, the key keeps the 404, so a 404 never becomes
    pending (#248).
    With defer_transient, a transient failure writes fetch_pending.json and no meta.json, so the next run
    fetches the key again. A transient failure after PENDING_PERIOD becomes a final failure.
    Then the fetcher also sends no request after MAX_NO_RESPONSE, and the result is not_tried. A key with a 404 from
    this fetcher records its 404 instead.
    With wait_after_404, a recorded 404 gives waiting, and a later run tries the key again until PENDING_PERIOD ends.
    A transient failure keeps that 404 too, without a second try.
    """
    with locked_key(root, key) as directory:
        meta = read_meta(directory, key)
        waits = wait_after_404 and meta is not None and _waits_after_404(directory, meta)
        if meta is not None:
            if meta["status"] == "ok" and _file_matches(directory / "file.bin", meta["sha256"], meta["size"]):
                return "skipped"
            if meta["status"] == "failed" and not (retry_failed or waits):
                return "skipped"
        # Read this record before the request. A damaged record must stop the run for every result.
        pending = read_pending(directory) if defer_transient and meta is None else None
        url = download_url(key)
        second_try = key in fetcher.not_found
        result = FetchResult("failed", 1, reason="http_404", http_status=404)
        if not defer_transient or fetcher.no_response < MAX_NO_RESPONSE:
            answer = fetcher.download(url)
            if answer.reason == "http_404" and not second_try:
                fetcher.not_found[key] = _now()
                return "not_found"
            fetcher.no_response += answer.reason == "network_error"
            if not ((second_try or waits) and is_transient_fetch_reason(answer.reason)):
                result = answer
        elif not second_try:
            return "not_tried"
        record = {"schema": SCHEMA, "key": key, "url": url, "status": result.status,
                  "fetched_at": _now(), "attempts": result.attempts}
        if result.status == "ok":
            record.update(sha256=hashlib.sha256(result.content).hexdigest(),
                          size=len(result.content), format=result.format)
            _replace_file(directory / "file.bin", result.content)
            _replace_file(directory / "meta.json", dump_record(record))
            _remove(directory / "fetch_pending.json")
            return "fetched"
        if defer_transient and meta is None and is_transient_fetch_reason(result.reason):
            # min() ignores a first failure in the future, which a wrong clock can leave.
            first = min(pending["first_failed_at"], record["fetched_at"]) if pending else record["fetched_at"]
            if _parse_time(record["fetched_at"]) - _parse_time(first) < PENDING_PERIOD:
                _replace_file(directory / "fetch_pending.json", dump_record(
                    {"schema": SCHEMA, "first_failed_at": first, "reason": result.reason}))
                return "pending"
        record.update(reason=result.reason, http_status=result.http_status)
        if wait_after_404 and result.reason == "http_404":
            # min() as above. A transient failure before the 404 also started the period.
            times = [record["fetched_at"], fetcher.not_found.get(key)]
            times += [earlier["first_failed_at"] for earlier in (meta if waits else None, pending) if earlier]
            record["first_failed_at"] = min(filter(None, times))
        # Remove convert.json before converted.md, so a concurrent build sees no conversion, not a damaged one.
        for name in ("file.bin", "convert.json", "converted.md"):
            _remove(directory / name)
        _replace_file(directory / "meta.json", dump_record(record))
        _remove(directory / "fetch_pending.json")
        return "waiting" if wait_after_404 and _waits_after_404(directory, record) else "failed"


# ---------------------------------------------------------------------------
# 4. Convert
# ---------------------------------------------------------------------------


def normalize_converted(text: str) -> str:
    """Normalize kordoc Markdown before the cache stores it."""
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip(" \t") for line in text.split("\n")]
    fence: str | None = None
    for index, line in enumerate(lines):
        marker = _FENCE_RE.match(line)
        if marker:
            char = marker.group(1)[0]
            if fence is None:
                fence = char
            elif fence == char:
                fence = None
            continue
        if fence is not None:
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            level = min(len(heading.group(1)) + 3, 6)
            lines[index] = "#" * level + line[len(heading.group(1)):]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def resolve_kordoc(explicit: str | None = None) -> str:
    return explicit or os.environ.get("KORDOC_BIN") or "kordoc"


def kordoc_version(kordoc: str) -> str | None:
    try:
        completed = subprocess.run([kordoc, "--version"], capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    version = completed.stdout.decode("utf-8", errors="replace").strip()
    return version or None


# The options commander builds for `kordoc --no-ocr --format json --image-refs -o <output> <file>` in kordoc 4.25.x.
# convertFiles reads only the options set here. Keep them in step with the per-file arguments.
_WORKER_OPTIONS = {"jobs": "1", "format": "json", "imageRefs": True, "headerFooter": True, "tables": True,
                   "images": True, "ocr": False}
WORKER_RESTART_FILES = 200
WORKER_PROBE_TIMEOUT = 60.0


class KordocWorker:
    """One resident `kordoc __convert-worker` process that converts many files.

    kordoc --jobs uses this hidden command. Each IPC message runs the same convertFiles
    function as `kordoc --no-ocr --format json --image-refs -o <output> <file>`, so one node start serves many files.
    The worker reports only success. Any other result returns False, and the caller then
    runs the per-file command, which decides the failure reason.
    """

    def __init__(self, kordoc: str, *, restart_after: int = WORKER_RESTART_FILES):
        self.kordoc = kordoc
        self.restart_after = restart_after
        self.available = True
        self._process: subprocess.Popen | None = None
        self._channel = None
        self._buffer = b""
        self._served = 0

    def __enter__(self) -> "KordocWorker":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def close(self) -> None:
        process, channel = self._process, self._channel
        self._process, self._channel, self._buffer, self._served = None, None, b"", 0
        if channel is not None:
            channel.close()  # The worker exits on IPC disconnect.
        if process is not None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._kill(process)

    @staticmethod
    def _kill(process: subprocess.Popen) -> None:
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=5)

    def _abort(self) -> None:
        process = self._process
        if self._channel is not None:
            self._channel.close()
        self._process, self._channel, self._buffer, self._served = None, None, b"", 0
        if process is not None:
            self._kill(process)

    def _start(self) -> bool:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        env = {**os.environ, "NODE_CHANNEL_FD": str(child.fileno()), "NODE_CHANNEL_SERIALIZATION_MODE": "json"}
        try:
            self._process = subprocess.Popen(
                [self.kordoc, "__convert-worker"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(child.fileno(),), env=env, start_new_session=True)
        except OSError:
            parent.close()
            return False
        except BaseException:  # for example Ctrl-C while ``Popen`` runs (#104)
            with contextlib.suppress(OSError):  # a close error does not replace the exception
                parent.close()
            raise
        finally:
            child.close()
        self._channel = parent
        # A missing input makes convertFiles report a failure without any file output.
        probe = Path(tempfile.gettempdir()) / f".kordoc-worker-probe-{os.getpid()}-{time.time_ns()}"
        return self._request(str(probe), {}, WORKER_PROBE_TIMEOUT) is not None

    def _request(self, file: str, options: dict, timeout: float) -> dict | None:
        """Send one file and return the reply, or None after a timeout, exit or protocol error."""
        message = {"file": file, "opts": {**_WORKER_OPTIONS, **options}, "inputs": [file]}
        deadline = time.monotonic() + timeout
        try:
            self._channel.settimeout(timeout)
            self._channel.sendall((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            while True:
                line, newline, rest = self._buffer.partition(b"\n")
                if newline:
                    self._buffer = rest
                    reply = json.loads(line)
                    if isinstance(reply, dict) and isinstance(reply.get("ok"), bool):
                        return reply
                    continue  # Not a convertFiles reply.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._channel.settimeout(remaining)
                chunk = self._channel.recv(65536)
                if not chunk:
                    return None
                self._buffer += chunk
        except (OSError, ValueError):
            return None

    def convert(self, source: Path, output: str, timeout: float) -> bool:
        """Return True when kordoc wrote `output` for `source`, as the per-file command does."""
        if not self.available:
            return False
        if self._process is not None and self._served >= self.restart_after:
            self.close()  # Start again to bound memory growth in one node process.
        if self._process is None and not self._start():
            self._abort()
            self.available = False
            print(f"warning: kordoc worker unavailable ({self.kordoc}); converting one process per file",
                  file=sys.stderr)
            return False
        reply = self._request(str(source), {"output": output}, timeout)
        if reply is None:
            self._abort()  # Timeout, exit or protocol error. The next file starts a new worker.
            return False
        self._served += 1
        return reply["ok"]


def _run_kordoc(kordoc: str, source: Path, directory: Path, timeout: float,
                worker: KordocWorker | None = None) -> tuple[str, str]:
    """Return ("ok", markdown) or ("failed", reason).

    A worker converts first. When it does not report success with an output file, the
    per-file command runs and decides the result, so failure reasons stay the per-file reasons.
    """
    if worker is not None:
        with tempfile.TemporaryDirectory(dir=directory, prefix=".kordoc.tmp-") as stage:
            output = Path(stage) / (Path(stage).name + ".json")
            if worker.convert(source, str(output), timeout) and output.exists():
                return _read_kordoc_output(output, directory)
    # A failed worker can leave partial images. Never reuse its staging directory.
    with tempfile.TemporaryDirectory(dir=directory, prefix=".kordoc.tmp-") as stage:
        output = Path(stage) / (Path(stage).name + ".json")
        try:
            completed = subprocess.run([kordoc, "--no-ocr", "--format", "json", "--image-refs",
                                        "-o", str(output), str(source)],
                                       capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return "failed", "timeout"
        except OSError as exc:
            # The document is not the cause, so do not record a conversion failure.
            raise AttachmentCacheError(f"cannot start kordoc: {exc}") from exc
        if completed.returncode in (126, 127):
            raise AttachmentCacheError(f"cannot start kordoc: exit code {completed.returncode}")
        if completed.returncode != 0:
            if b"UNSUPPORTED_FORMAT" in completed.stdout or b"UNSUPPORTED_FORMAT" in completed.stderr:
                return "failed", "unsupported_format"
            return "failed", "converter_error"
        return _read_kordoc_output(output, directory)


def _image_digest(folder: Path) -> str:
    # kordoc writes a flat bundle of image files and a manifest.
    files = [(path.name, hashlib.sha256(path.read_bytes()).hexdigest()) for path in sorted(folder.iterdir())]
    return hashlib.sha256(json.dumps(files, separators=(",", ":")).encode()).hexdigest()


_OLD_IMAGE_FOLDER = ".converted.md.tmp-"  # Conversions before #35 left this temporary name.
_STORED_IMAGE_LINK = re.compile(r'(?:!\[image\]\(|<img\s+src=")images/((?:[0-9a-f]{64}|\.converted\.md\.tmp-\w+)/image_[\w.-]+)(?=[)"])')


def check_images(directory: Path, markdown: str | None) -> tuple[int, int, list[str]]:
    """Check the stored image folders of one key. Change nothing.

    The name of a folder is the digest of its files. A folder from an old conversion has a temporary name, so
    this check only counts it and reads its linked images. markdown is None when the key has no valid conversion.
    Return the number of folders, the number of old folders and the problems.
    """
    images = directory / "images"
    try:
        names = sorted(path.name for path in images.iterdir())
    except FileNotFoundError:
        names = []
    except OSError as exc:  # The path is a file, or it cannot be read.
        return 0, 0, [f"cannot list the image folders: {exc}"]
    folders = [name for name in names if os.path.isdir(images / name)]
    old = [name for name in folders if name.startswith(_OLD_IMAGE_FOLDER)]
    problems = []
    for link in dict.fromkeys(_STORED_IMAGE_LINK.findall(markdown or "")):
        try:
            if not (images / link).is_file():
                problems.append(f"{images / link}: converted.md links to this image, but it does not exist")
            elif link.startswith(_OLD_IMAGE_FOLDER):
                (images / link).read_bytes()  # The digest check below reads the images of the other folders.
        except OSError as exc:
            problems.append(f"{images / link}: cannot read the image: {exc}")
    for name in names:
        if name in old:
            continue
        try:
            if _image_digest(images / name) != name:
                problems.append(f"{images / name}: images differ from their digest")
        except OSError as exc:
            problems.append(f"{images / name}: cannot read the images: {exc}")
    return len(folders), len(old), problems


# The JSON Markdown has no output stem. Only image blocks identify generated links.
_IMAGE_LINK = re.compile(r'(?:!\[image\]\(|<img\s+src=")(image_[\w.-]+)(?=[)"])')


def _image_references(value) -> Iterator[tuple[str, bool]]:
    """Visit image blocks and literal references in document order, including table cells."""
    if isinstance(value, list):
        for item in value:
            yield from _image_references(item)
    elif isinstance(value, dict):
        if value.get("type") == "image":
            yield value.get("text", ""), True
        elif value.get("table") or value.get("cells") or value.get("blocks"):
            yield from _image_references(value.get("table") or value.get("cells") or value.get("blocks"))
        elif isinstance(value.get("text"), str):
            for match in _IMAGE_LINK.finditer(value["text"]):
                yield match[1], False


def _link_images(text: str, blocks: list, images: Path, digest: str) -> str:
    # A paragraph can contain the same literal as the image block. Do not guess
    # which occurrence to change if the block sequence and the Markdown disagree.
    refs = list(_image_references(blocks))
    if [name for name, _ in refs] != _IMAGE_LINK.findall(text):
        return text
    ordered = iter(refs)

    def replace(match: re.Match[str]) -> str:
        name, generated = next(ordered)
        if not generated or not (images / name).is_file():
            return match[0]
        return match[0][:-len(name)] + f"images/{digest}/{name}"

    return _IMAGE_LINK.sub(replace, text)


def _read_kordoc_output(output: Path, directory: Path) -> tuple[str, str]:
    try:
        result = json.loads(output.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, ValueError, RecursionError):
        return "failed", "converter_error"
    if not isinstance(result, dict) or result.get("success") is not True:
        return "failed", "converter_error"
    text = result.get("markdown")
    if not isinstance(text, str) or output.stem in text:
        return "failed", "converter_error"
    images = output.parent / "images" / output.stem
    target = None
    if images.is_dir():
        digest = _image_digest(images)
        target = directory / "images" / digest
        text = _link_images(text, result.get("blocks", []), images, digest)
    markdown = normalize_converted(text)
    if markdown == "":
        return "failed", "empty_output"
    if len(markdown.encode("utf-8")) > MAX_CONVERTED_BYTES:
        return "failed", "output_too_large"
    if target is not None:
        # The key lock serializes publication. Never overwrite a previous generation.
        target.parent.mkdir(exist_ok=True)
        if not target.exists():
            images.rename(target)
        elif _image_digest(target) != target.name:
            raise AttachmentCacheError(f"{target}: images differ from their digest")
    return "ok", markdown


def convert_key(root: Path, key: str, *, kordoc: str, converter: str,
                retry_failed: bool = False, timeout: float = DEFAULT_CONVERT_TIMEOUT,
                worker: KordocWorker | None = None) -> str:
    """Convert one key. Return converted, failed, skipped, not_fetched or source_mismatch."""
    meta_path = key_dir(root, key) / "meta.json"
    try:
        meta_path.stat()
    except FileNotFoundError:
        return "not_fetched"
    except OSError as exc:
        # The key path is a file, or the key directory cannot be searched.
        raise AttachmentCacheError(f"{meta_path}: cannot read: {exc}") from exc
    with locked_key(root, key) as directory:
        meta = read_meta(directory, key)
        if meta is None or meta["status"] != "ok":
            return "not_fetched"
        previous = read_convert(directory)
        if previous is not None and previous["source_sha256"] == meta["sha256"]:
            if previous["status"] == "ok" and _converted_matches(directory, previous):
                return "skipped"
            if previous["status"] == "failed" and not retry_failed:
                return "skipped"
        source = directory / "file.bin"
        if not _file_matches(source, meta["sha256"], meta["size"]):
            return "source_mismatch"
        status, value = _run_kordoc(kordoc, source, directory, timeout, worker)
        record = {"schema": SCHEMA, "status": status, "source_sha256": meta["sha256"], "converter": converter}
        if status == "ok":
            content = value.encode("utf-8")
            record.update(sha256=hashlib.sha256(content).hexdigest(), size=len(content))
            _replace_file(directory / "converted.md", content)
            _replace_file(directory / "convert.json", dump_record(record))
            return "converted"
        record["reason"] = value
        _remove(directory / "converted.md")
        _replace_file(directory / "convert.json", dump_record(record))
        return "failed"


# ---------------------------------------------------------------------------
# 5. Rendering
# ---------------------------------------------------------------------------

_rendering_root: Path | None = None


def _existing_cache_root(cache_root: Path | str) -> Path:
    # Stop on a missing root, like the compiler's --attachments-dir. A typo must not mark every entry 미수집.
    root = Path(cache_root)
    if not root.is_dir():
        raise AttachmentCacheError(f"attachment cache root is not a directory: {root}")
    return root


def configure_rendering(cache_root: Path | str) -> None:
    """Turn on attachment rendering for every converter in this process."""
    global _rendering_root
    _rendering_root = _existing_cache_root(cache_root)


def reset_rendering() -> None:
    global _rendering_root
    _rendering_root = None


def rendering_root() -> Path | None:
    return _rendering_root


def effective_rendering(*, prepare: bool = False, requested: bool = False) -> bool:
    """Include planned preparation and the current process rendering mode."""
    return prepare or requested or rendering_root() is not None


def configure_preparation_rendering(*, dry_run: bool = False) -> None:
    """Enable preparation rendering without creating files during a dry run."""
    root = default_cache_root()
    if not dry_run:
        root.mkdir(parents=True, exist_ok=True)
    configure_rendering(root)


@contextlib.contextmanager
def _rendering(root: Path | None) -> Iterator[None]:
    global _rendering_root
    previous = _rendering_root
    _rendering_root = root
    try:
        yield
    finally:
        _rendering_root = previous


def configured(cache_root: Path | str) -> contextlib.AbstractContextManager[None]:
    return _rendering(_existing_cache_root(cache_root))


def rendering_disabled() -> contextlib.AbstractContextManager[None]:
    return _rendering(None)


def add_rendering_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--attachments",
        action="store_true",
        help=("Append converted attachment Markdown and original-file states from the attachment cache. "
              "Use the same mode for every build of one data repository."),
    )


def apply_rendering_argument(args: argparse.Namespace) -> None:
    if args.attachments:
        configure_rendering(default_cache_root())


def _heading(attachment: dict) -> str:
    title = str(attachment.get("제목") or "")
    title = title.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip(" \t")
    if title:
        return title
    return f"{attachment.get('별표구분', '')} {attachment.get('별표번호', '')}"


def _annotate(root: Path, attachment: dict) -> tuple[dict, str | None]:
    item = dict(attachment)
    key = attachment_key(attachment)
    if key is None:
        item["원문상태"] = "링크오류"
        return item, None
    item["원문키"] = key
    directory = key_dir(root, key)
    meta = read_meta(directory, key)
    if meta is None:
        item["원문상태"] = "미수집"
        return item, None
    if meta["status"] == "failed":
        item["원문상태"] = "수집실패"
        item["원문실패사유"] = meta["reason"]
        return item, None
    item["원문상태"] = "수집됨"
    item["원문sha256"] = meta["sha256"]
    item["원문크기"] = meta["size"]
    item["원문형식"] = meta["format"]
    record = read_convert(directory)
    if record is None or record["source_sha256"] != meta["sha256"]:
        item["변환상태"] = "미변환"
        return item, None
    if record["status"] == "failed":
        item["변환상태"] = "변환실패"
        item["변환실패사유"] = record["reason"]
        return item, None
    markdown = _read_converted(directory, record)
    item["변환상태"] = "변환됨"
    return item, markdown


def _read_converted(directory: Path, record: dict) -> str:
    """Return converted.md of an ok convert record. Any difference from the record is damage."""
    path = directory / "converted.md"
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise AttachmentCacheError(f"{path}: cannot read converted Markdown: {exc}") from exc
    if len(content) != record["size"] or hashlib.sha256(content).hexdigest() != record["sha256"]:
        raise AttachmentCacheError(f"{path}: sha256 or size differs from convert.json")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AttachmentCacheError(f"{path}: invalid UTF-8") from exc


def annotate_attachments(attachments: list[dict] | None) -> tuple[list[dict], list[tuple[str, str]]]:
    """Add original-file keys to each attachment and collect converted sections.

    Return the input unchanged and no sections when rendering is off.
    """
    root = _rendering_root
    if root is None:
        return attachments if attachments is not None else [], []
    annotated = []
    sections = []
    for attachment in attachments or []:
        item, markdown = _annotate(root, attachment)
        annotated.append(item)
        if markdown is not None:
            sections.append((_heading(attachment), markdown))
    return annotated, sections


def append_section(markdown: str, rendered: list[tuple[str, str]]) -> str:
    """Append converted attachments after the revision body."""
    if not rendered:
        return markdown
    parts = [markdown.rstrip("\n"), "\n\n## 첨부\n"]
    for heading, content in rendered:
        parts.append(f"\n### {heading}\n\n{content}")
    return "".join(parts)


# ---------------------------------------------------------------------------
# 6. Command line
# ---------------------------------------------------------------------------

STATUS_LABELS = ("링크오류", "미수집", "수집실패", "수집됨", "미변환", "변환실패", "변환됨", "손상")
IMAGE_LABELS = ("그림폴더", "그림폴더(대조하지 않음)", "그림손상")  # Only with status --images.


@dataclass
class Corpus:
    name: str
    list_ids: Callable[[], Iterable[str]]
    attachments_for: Callable[[str], list[dict] | None]
    # Only for prepare-new: the cache folder that the compiler reads, and the attachments of one source file.
    source_root: Callable[[], Path] | None = None
    attachments_in: Callable[[bytes, str], list[dict]] | None = None


@dataclass(frozen=True)
class PreparationOptions:
    retry_failed: bool = False
    kordoc: str | None = None
    timeout: float = DEFAULT_CONVERT_TIMEOUT


def add_preparation_arguments(parser: argparse.ArgumentParser) -> None:
    add_rendering_argument(parser)
    parser.add_argument("--prepare-attachments", action="store_true",
                        help="Fetch and convert selected attachments before publication. This option enables attachment rendering.")
    parser.add_argument("--retry-failed-attachments", action="store_true",
                        help="Retry failed attachments with --prepare-attachments.")
    parser.add_argument("--kordoc", help="kordoc executable (default: KORDOC_BIN or kordoc)")
    parser.add_argument("--attachment-timeout", type=float, default=DEFAULT_CONVERT_TIMEOUT)


def apply_preparation_arguments(args: argparse.Namespace) -> PreparationOptions | None:
    if args.retry_failed_attachments and not args.prepare_attachments:
        raise SystemExit("--retry-failed-attachments requires --prepare-attachments")
    if not math.isfinite(args.attachment_timeout) or args.attachment_timeout <= 0:
        raise SystemExit("--attachment-timeout must be positive and finite")
    if args.prepare_attachments:
        if not getattr(args, "dry_run", False) or getattr(args, "compiler_manifest", None) is not None:
            configure_preparation_rendering(dry_run=getattr(args, "dry_run", False))
        return PreparationOptions(args.retry_failed_attachments, args.kordoc, args.attachment_timeout)
    apply_rendering_argument(args)
    return None


def prepare_attachments(corpus: Corpus, ids: list[str], options: PreparationOptions,
                        fetcher: Fetcher | None = None) -> Counter:
    """Prepare every selected attachment before the caller renders or publishes documents.

    Return the number of recorded failures by state and reason. The documents show these failures.
    Raise AttachmentPending when the next run must fetch a key again.
    A run with many calls gives the same fetcher to each call, so MAX_NO_RESPONSE is for the run.
    Raise another AttachmentCacheError for a damaged cache or an unusable converter.
    """
    try:
        return _prepare_attachments(corpus, ids, options, fetcher or Fetcher())
    except OSError as exc:
        raise AttachmentCacheError(f"{corpus.name}: attachment cache I/O failed") from exc


def log_attachment_failures(corpus: Corpus, failures: Counter) -> None:
    """Write one summary line at the end of an update.

    A document does not show an attachment without a link, so the line counts it apart from the failures.
    """
    shown = {label: count for label, count in sorted(failures.items()) if label != "링크없음"}
    details = ", ".join(f"{label}={count}" for label, count in shown.items())
    logger.info("%s attachment failures in the selected documents: %d (%s), without a link: %d",
                corpus.name, sum(shown.values()), details or "none", failures.get("링크없음", 0))


class _Preparer:
    """Fetch and convert keys with one fetcher and one conversion process. Do not change the rendering mode."""

    def __init__(self, corpus: Corpus, root: Path, options: PreparationOptions, fetcher: Fetcher, *,
                 wait_after_404: bool = False):
        self.corpus, self.root, self.options, self.fetcher = corpus, root, options, fetcher
        self.wait_after_404 = wait_after_404
        self.kordoc = resolve_kordoc(options.kordoc)
        self.converter: str | None = None
        self.worker = KordocWorker(self.kordoc)  # Starts on the first conversion.

    def __enter__(self) -> _Preparer:
        return self

    def __exit__(self, *_exc) -> None:
        self.worker.close()
        self.fetcher.session.close()  # The next use of the session opens a new connection.

    def check(self, key: str) -> None:
        """Reject a damaged success record before fetch or convert can replace its evidence."""
        directory = key_dir(self.root, key)
        meta = read_meta(directory, key)
        if meta is not None and meta["status"] == "ok":
            if not _file_matches(directory / "file.bin", meta["sha256"], meta["size"]):
                raise AttachmentCacheError(f"{key}: file.bin differs from meta.json")
        _count_status(directory, key, Counter(), Counter())

    def prepare(self, key: str, document_id: str, failures: Counter) -> str:
        """Fetch and convert one key. Return the fetch_key result and count a recorded failure.

        After not_found, call this again when the other keys are done.
        """
        directory = key_dir(self.root, key)
        outcome = fetch_key(self.fetcher, self.root, key, retry_failed=self.options.retry_failed, defer_transient=True,
                            wait_after_404=self.wait_after_404)
        if outcome == "not_found":
            return outcome
        if outcome == "not_tried":
            logger.error("%s fetch stops before attachment %s of document %s: %d attachments gave no response",
                         self.corpus.name, key, document_id, self.fetcher.no_response)
            return outcome
        if outcome == "pending":
            record = read_pending(directory)
            logger.error("%s attachment %s of document %s is pending: %s since %s",
                         self.corpus.name, key, document_id, record["reason"], record["first_failed_at"])
            return outcome
        counts: Counter = Counter()
        _count_status(directory, key, counts, Counter())
        if counts["미변환"] or (counts["변환실패"] and self.options.retry_failed):
            if self.converter is None:
                version = kordoc_version(self.kordoc)
                if version is None:
                    raise AttachmentCacheError("kordoc version check failed")
                self.converter = f"kordoc {version}"
            convert_key(self.root, key, kordoc=self.kordoc, converter=self.converter,
                        retry_failed=self.options.retry_failed, timeout=self.options.timeout, worker=self.worker)
        counts = Counter()
        _count_status(directory, key, counts, failures)
        if counts["미수집"] or counts["미변환"]:
            raise AttachmentCacheError(f"{key}: attachment preparation incomplete")
        return outcome


def _prepare_attachments(corpus: Corpus, ids: list[str], options: PreparationOptions, fetcher: Fetcher) -> Counter:
    root = default_cache_root()
    errors: list[str] = []
    keys, links = _collect(corpus, ids, errors)
    if errors:
        raise AttachmentCacheError(f"{corpus.name}: attachment selection failed: documents={len(errors)}")
    root.mkdir(parents=True, exist_ok=True)
    failures = +links
    pending = 0
    stopped = False
    with _Preparer(corpus, root, options, fetcher) as preparer:
        for key in keys:
            preparer.check(key)
        if options.retry_failed:
            _forget_prepared(corpus, ids)
        not_found: list[str] = []  # These keys get their second try after the others. The loop reads what it adds.
        for key in itertools.chain(keys, not_found):
            outcome = preparer.prepare(key, keys[key], failures)
            if outcome == "not_tried":
                stopped = True
                break
            if outcome == "not_found":
                not_found.append(key)
            # Try the other keys after a pending one too, so that one waiting period covers all of them.
            pending += outcome == "pending"
    if pending or stopped:
        raise AttachmentPending(
            f"{corpus.name}: {pending} attachments are pending after transient fetch failures"
            f"{' and the others were not tried' if stopped else ''}. The next run tries again.")
    configure_rendering(root)
    return failures


def _forget_prepared(corpus: Corpus, ids: list[str]) -> None:
    from .attachment_ledger import forget  # That module uses this one.
    forget(corpus, ids)


def _build_parser(corpus: Corpus) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"python -m {corpus.name}.attachments",
        description="Fetch attachment originals into the cache and convert them with kordoc",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="Download originals into the attachment cache")
    convert = commands.add_parser("convert", help="Convert fetched originals to Markdown with kordoc")
    status = commands.add_parser("status", help="Count attachment states of the selected documents")
    status.add_argument("--images", action="store_true", help="Also read and check the stored image folders")
    for sub in (fetch, convert, status):
        selection = sub.add_mutually_exclusive_group(required=True)
        selection.add_argument("--id", dest="ids", action="append", help="Cache ID. Repeatable.")
        selection.add_argument("--ids-file", type=Path, help="Newline-delimited cache IDs")
        selection.add_argument("--limit", type=int, help="First N cache IDs in sorted order")
        selection.add_argument("--all", action="store_true", help="Every cached document")
    fetch.add_argument("--retry-failed", action="store_true")
    fetch.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="Seconds between requests")
    convert.add_argument("--retry-failed", action="store_true")
    convert.add_argument("--kordoc", help="kordoc executable (default: KORDOC_BIN or kordoc)")
    convert.add_argument("--timeout", type=float, default=DEFAULT_CONVERT_TIMEOUT, help="Seconds per file")
    if corpus.attachments_in is not None:
        new = commands.add_parser("prepare-new", help="Fetch and convert the attachments of new and changed documents")
        mode = new.add_mutually_exclusive_group()
        mode.add_argument("--all", action="store_true",
                          help="Check every document without a request and write a new ledger")
        mode.add_argument("--list", action="store_true", help="Print the new and changed documents and change nothing")
        new.add_argument("--delay", type=float, default=DEFAULT_DELAY, help="Seconds between requests")
        new.add_argument("--kordoc", help="kordoc executable (default: KORDOC_BIN or kordoc)")
        new.add_argument("--timeout", type=float, default=DEFAULT_CONVERT_TIMEOUT, help="Seconds per file")
    return parser


def _selected_ids(corpus: Corpus, args: argparse.Namespace) -> list[str]:
    if args.ids:
        return list(dict.fromkeys(args.ids))
    if args.ids_file is not None:
        lines = args.ids_file.read_text(encoding="utf-8").splitlines()
        return list(dict.fromkeys(line.strip() for line in lines if line.strip()))
    ids = sorted(corpus.list_ids())
    if args.limit is not None:
        return ids[: max(args.limit, 0)]
    return ids


def _collect(corpus: Corpus, ids: list[str], errors: list[str]) -> tuple[dict[str, str], Counter]:
    """Return the first document of each key in selection order and the attachments without a key.

    A document does not show an attachment that has no link (링크없음).
    """
    keys: dict[str, str] = {}
    links: Counter = Counter()
    for document_id in ids:
        try:
            attachments = corpus.attachments_for(document_id)
        except Exception as exc:  # A broken cache file must not stop the other documents.
            errors.append(f"{document_id}: {exc}")
            continue
        if attachments is None:
            errors.append(f"{document_id}: not in cache")
            continue
        for attachment in attachments:
            key = attachment_key(attachment)
            if key is None:
                links["링크오류" if candidate_link(attachment) else "링크없음"] += 1
            else:
                keys.setdefault(key, document_id)
    return keys, links


def _status_of(root: Path, key: str, counts: Counter, reasons: Counter, errors: list[str]) -> str | None:
    """Count one key. Return its converted Markdown when the conversion is valid."""
    directory = key_dir(root, key)
    try:
        return _count_status(directory, key, counts, reasons)
    except (AttachmentCacheError, OSError) as exc:
        counts["손상"] += 1
        errors.append(f"{key}: {exc}")
        return None


def _count_status(directory: Path, key: str, counts: Counter, reasons: Counter) -> str | None:
    markdown = None
    meta = read_meta(directory, key)
    if meta is None:
        counts["미수집"] += 1
        return None
    if meta["status"] == "failed":
        counts["수집실패"] += 1
        reasons[f"수집실패:{meta['reason']}"] += 1
        return None
    record = read_convert(directory)
    if record is not None and record["status"] == "ok" and record["source_sha256"] == meta["sha256"]:
        markdown = _read_converted(directory, record)  # Count what the build would reject as damaged.
    counts["수집됨"] += 1
    if record is None or record["source_sha256"] != meta["sha256"]:
        counts["미변환"] += 1
    elif record["status"] == "failed":
        counts["변환실패"] += 1
        reasons[f"변환실패:{record['reason']}"] += 1
    else:
        counts["변환됨"] += 1
    return markdown


def run_cli(corpus: Corpus, argv: list[str] | None = None) -> int:
    args = _build_parser(corpus).parse_args(argv)
    if args.command == "prepare-new":
        from .attachment_ledger import run
        return run(corpus, args)
    root = default_cache_root()
    errors: list[str] = []
    ids = _selected_ids(corpus, args)
    keys, links = _collect(corpus, ids, errors)
    link_errors = sum(links.values())
    print(f"documents={len(ids)} keys={len(keys)} link_errors={link_errors}")
    outcomes: Counter = Counter()
    if args.command != "status" and args.retry_failed:
        try:
            _forget_prepared(corpus, ids)
        except AttachmentCacheError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.command == "status":
        reasons: Counter = Counter()
        outcomes["링크오류"] = link_errors
        for key, document_id in keys.items():
            markdown = _status_of(root, key, outcomes, reasons, errors)
            if args.images:
                folders, old, problems = check_images(key_dir(root, key), markdown)
                outcomes.update({"그림폴더": folders, "그림폴더(대조하지 않음)": old, "그림손상": bool(problems)})
                errors += [f"{key} (document {document_id}): {problem}" for problem in problems]
        for label in STATUS_LABELS + (IMAGE_LABELS if args.images else ()):
            print(f"{label}: {outcomes[label]}")
        for reason, count in sorted(reasons.items()):
            print(f"{reason}: {count}")
    elif args.command == "fetch":
        fetcher = Fetcher(delay=args.delay)
        not_found: list[str] = []  # These keys get their second try after the others. The loop reads what it adds.
        for key in itertools.chain(keys, not_found):
            try:
                outcome = fetch_key(fetcher, root, key, retry_failed=args.retry_failed)
            except (AttachmentCacheError, OSError) as exc:
                errors.append(f"{key}: {exc}")
                continue
            if outcome == "not_found":
                not_found.append(key)
            else:
                outcomes[outcome] += 1
        print(" ".join(f"{name}={outcomes[name]}" for name in ("fetched", "failed", "skipped")))
    else:
        kordoc = resolve_kordoc(args.kordoc)
        version = kordoc_version(kordoc)
        if version is None:
            print(f"kordoc version check failed: {kordoc}", file=sys.stderr)
            return 1
        converter = f"kordoc {version}"
        with KordocWorker(kordoc) as worker:
            for key in keys:
                try:
                    outcome = convert_key(root, key, kordoc=kordoc, converter=converter,
                                          retry_failed=args.retry_failed, timeout=args.timeout, worker=worker)
                except (AttachmentCacheError, OSError) as exc:
                    errors.append(f"{key}: {exc}")
                    continue
                if outcome == "source_mismatch":
                    errors.append(f"{key}: file.bin differs from meta.json")
                outcomes[outcome] += 1
        print(" ".join(f"{name}={outcomes[name]}" for name in
                       ("converted", "failed", "skipped", "not_fetched", "source_mismatch")))
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    return 1 if errors else 0
