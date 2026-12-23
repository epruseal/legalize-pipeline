"""Tests for core/http.py."""

import hashlib
import importlib
import time
from unittest.mock import MagicMock

import pytest
import responses as responses_lib
from requests.exceptions import ConnectionError
from requests.exceptions import HTTPError
from requests.exceptions import RequestException

from core.http import OC_VALUE, _redact_key, make_request
from core.throttle import Throttle

LAW_API_BASE = "https://www.law.go.kr/DRF"
TEST_URL = f"{LAW_API_BASE}/lawSearch.do"
MAINTENANCE_HTML = """<!DOCTYPE HTML>
<html><head><title>시스템 점검</title></head><body>시스템 점검<br></body></html>""".encode()


def _throttle() -> Throttle:
    t = Throttle(delay_seconds=0)
    return t


@responses_lib.activate
def test_make_request_success():
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)
    resp = make_request(TEST_URL, {"target": "law"}, throttle=_throttle(), api_key="testkey")
    assert resp.status_code == 200
    assert resp.content == b"<ok/>"


def test_make_request_uses_configured_timeout(monkeypatch):
    response = MagicMock(status_code=200)
    response.raise_for_status.return_value = None
    get = MagicMock(return_value=response)
    monkeypatch.setattr("core.http.requests.get", get)

    make_request(
        TEST_URL,
        {"target": "law"},
        throttle=_throttle(),
        api_key="testkey",
        timeout=120,
    )

    get.assert_called_once_with(
        TEST_URL,
        params={"target": "law", "OC": "testkey"},
        timeout=120,
    )


@responses_lib.activate
def test_make_request_adds_api_key():
    """OC parameter is injected automatically."""
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)
    make_request(TEST_URL, {"target": "law"}, throttle=_throttle(), api_key="mykey")
    assert responses_lib.calls[0].request.url.count("OC=mykey") == 1


@responses_lib.activate
def test_make_request_retry_on_error():
    """On ConnectionError, retries up to max_retries."""
    responses_lib.add(responses_lib.GET, TEST_URL, body=ConnectionError("network down"))
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)
    resp = make_request(
        TEST_URL, {}, throttle=_throttle(), api_key="k",
        max_retries=2, backoff_base=0.0
    )
    assert resp.status_code == 200
    assert len(responses_lib.calls) == 2


@responses_lib.activate
def test_make_request_adds_jitter_to_backoff(monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr("core.http.random.uniform", lambda _start, _end: 0.5)
    monkeypatch.setattr("core.http.time.sleep", sleep)
    responses_lib.add(responses_lib.GET, TEST_URL, body=ConnectionError("network down"))
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)

    make_request(
        TEST_URL, {}, throttle=_throttle(), api_key="k",
        max_retries=1, backoff_base=2.0,
    )

    sleep.assert_called_once_with(2.5)


@responses_lib.activate
def test_make_request_retry_on_429():
    """On 429, retries and eventually succeeds."""
    responses_lib.add(responses_lib.GET, TEST_URL, status=429)
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)
    resp = make_request(
        TEST_URL, {}, throttle=_throttle(), api_key="k",
        max_retries=2, backoff_base=0.0
    )
    assert resp.status_code == 200
    assert len(responses_lib.calls) == 2


@responses_lib.activate
def test_make_request_retries_404_by_default():
    responses_lib.add(responses_lib.GET, TEST_URL, status=404)
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)

    resp = make_request(
        TEST_URL, {}, throttle=_throttle(), api_key="k", max_retries=1, backoff_base=0.0
    )

    assert resp.status_code == 200
    assert len(responses_lib.calls) == 2


@responses_lib.activate
def test_make_request_exceeds_retries():
    """After exhausting retries, raises RuntimeError."""
    for _ in range(4):
        responses_lib.add(responses_lib.GET, TEST_URL, body=ConnectionError("fail"))
    with pytest.raises((RuntimeError, ConnectionError)):
        make_request(
            TEST_URL, {}, throttle=_throttle(), api_key="k",
            max_retries=2, backoff_base=0.0
        )


@responses_lib.activate
def test_make_request_does_not_retry_selected_status():
    responses_lib.add(responses_lib.GET, TEST_URL, status=404)

    with pytest.raises(HTTPError):
        make_request(
            TEST_URL,
            {},
            throttle=_throttle(),
            api_key="k",
            max_retries=3,
            backoff_base=0.0,
            non_retry_statuses={404},
        )

    assert len(responses_lib.calls) == 1


@responses_lib.activate
def test_make_request_reports_each_attempt():
    attempts = []
    responses_lib.add(responses_lib.GET, TEST_URL, body=ConnectionError("network down"))
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)

    make_request(
        TEST_URL,
        {},
        throttle=_throttle(),
        api_key="k",
        max_retries=2,
        backoff_base=0.0,
        on_attempt=lambda: attempts.append(True),
    )

    assert len(attempts) == 2


@pytest.mark.parametrize("body", [
    MAINTENANCE_HTML,
    b"\xef\xbb\xbf \r\n<HTML lang='ko'><body>Maintenance</body></HTML>",
    b'<?xml version="1.0"?><html><body>Maintenance</body></html>',
])
@responses_lib.activate
def test_make_request_retries_html_for_xml(body, monkeypatch):
    sleep = MagicMock()
    monkeypatch.setattr("core.http.time.sleep", sleep)
    monkeypatch.setattr("core.http.random.uniform", lambda *_: 0)
    responses_lib.add(responses_lib.GET, TEST_URL, body=body, status=200)
    responses_lib.add(responses_lib.GET, TEST_URL, body=b"<ok/>", status=200)

    response = make_request(
        TEST_URL, {"type": "XML"}, throttle=_throttle(), api_key="k",
        max_retries=1, backoff_base=3,
    )

    assert response.content == b"<ok/>"
    assert len(responses_lib.calls) == 2
    sleep.assert_called_once_with(3)


@responses_lib.activate
def test_make_request_maintenance_exhausts_retries_without_leaking_key(monkeypatch, caplog):
    attempts = []
    monkeypatch.setattr("core.http.time.sleep", lambda _: None)
    responses_lib.add(responses_lib.GET, TEST_URL, body=MAINTENANCE_HTML, status=200)

    with pytest.raises(RequestException, match="HTML instead of XML.*maintenance") as error:
        make_request(
            TEST_URL, {"type": "XML"}, throttle=_throttle(), api_key="private-test-key",
            max_retries=2, backoff_base=0,
            on_attempt=lambda: attempts.append(True),
        )

    assert len(responses_lib.calls) == len(attempts) == 3
    assert error.value.response.status_code == 200
    assert f"sha256={hashlib.sha256(MAINTENANCE_HTML).hexdigest()}" in str(error.value)
    assert "private-test-key" not in str(error.value) + caplog.text


@responses_lib.activate
def test_make_request_allows_html_when_requested():
    responses_lib.add(responses_lib.GET, TEST_URL, body=MAINTENANCE_HTML, status=200)
    response = make_request(
        TEST_URL, {"type": "HTML"}, throttle=_throttle(), api_key="k",
    )
    assert response.content == MAINTENANCE_HTML
    assert len(responses_lib.calls) == 1


@responses_lib.activate
def test_make_request_accepts_xml_with_html_content_type():
    responses_lib.add(
        responses_lib.GET, TEST_URL, body=b"<Law>no result</Law>", status=200,
        content_type="text/html",
    )
    response = make_request(
        TEST_URL, {"type": "XML"}, throttle=_throttle(), api_key="k",
    )
    assert response.content == b"<Law>no result</Law>"
    assert len(responses_lib.calls) == 1


@pytest.mark.parametrize("package,search_name,root_tag", [
    ("laws", "search_laws", "LawSearch"),
    ("precedents", "search_precedents", "PrecSearch"),
    ("admrules", "search_admrules", "AdmRulSearch"),
    ("ordinances", "search_ordinances", "OrdinSearch"),
])
@responses_lib.activate
def test_search_recovers_after_maintenance(package, search_name, root_tag, monkeypatch):
    api = importlib.import_module(f"{package}.api_client")
    monkeypatch.setattr(api, "_throttle", _throttle())
    monkeypatch.setattr("core.http.time.sleep", lambda _: None)
    responses_lib.add(responses_lib.GET, TEST_URL, body=MAINTENANCE_HTML, status=200)
    xml = f"<{root_tag}><totalCnt>0</totalCnt><page>1</page></{root_tag}>".encode()
    responses_lib.add(responses_lib.GET, TEST_URL, body=xml, status=200)

    assert getattr(api, search_name)()["totalCnt"] == 0
    assert len(responses_lib.calls) == 2


@pytest.mark.parametrize("package,detail_name", [
    ("laws", "get_law_detail"),
    ("precedents", "get_precedent_detail"),
    ("admrules", "get_admrule_detail"),
    ("ordinances", "get_ordinance_detail"),
])
@responses_lib.activate
def test_detail_maintenance_does_not_write_cache(package, detail_name, monkeypatch):
    api = importlib.import_module(f"{package}.api_client")
    monkeypatch.setattr(api, "_throttle", _throttle())
    monkeypatch.setattr("core.http.time.sleep", lambda _: None)
    monkeypatch.setattr(api.cache, "get_detail", lambda *args, **kwargs: None)
    put_detail = MagicMock()
    monkeypatch.setattr(api.cache, "put_detail", put_detail)
    responses_lib.add(
        responses_lib.GET, f"{LAW_API_BASE}/lawService.do", body=MAINTENANCE_HTML, status=200,
    )

    with pytest.raises(RequestException, match="HTML instead of XML"):
        getattr(api, detail_name)("123456")

    assert len(responses_lib.calls) == api.MAX_RETRIES + 1
    put_detail.assert_not_called()


@responses_lib.activate
def test_non_retry_error_sees_redacted_messages_and_can_stop():
    key = "synthetic-secret"
    for _ in range(3):
        responses_lib.add(responses_lib.GET, TEST_URL, status=503)
    seen = []

    def stop_at_second(error):
        seen.append(str(error))
        return len(seen) == 2

    with pytest.raises(HTTPError):
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key,
                     max_retries=2, backoff_base=0, non_retry_error=stop_at_second)
    assert len(responses_lib.calls) == 2
    assert len(seen) == 2 and all("OC=***" in text and key not in text for text in seen)


@pytest.mark.parametrize("stop", [False, True])
@responses_lib.activate
def test_non_retry_error_sees_a_rate_limit_response(stop):
    for _ in range(2):
        responses_lib.add(responses_lib.GET, TEST_URL, body=b"limited", status=429)
    seen = []

    def check(error):
        seen.append(error.response.content)
        return stop

    with pytest.raises(HTTPError if stop else RuntimeError):
        make_request(TEST_URL, {}, throttle=_throttle(), api_key="k",
                     max_retries=1, backoff_base=0, non_retry_error=check)
    assert seen == [b"limited"] * (1 if stop else 2) and len(responses_lib.calls) == len(seen)


@pytest.mark.parametrize("non_retry", [(), (503,)])
@responses_lib.activate
def test_request_errors_hide_keys_in_logs_and_tracebacks(caplog, non_retry):
    import logging
    import traceback
    from urllib.parse import quote, quote_plus

    key = "synthetic+secret value/only"
    for _ in range(2):
        responses_lib.add(responses_lib.GET, TEST_URL, status=503)
    with pytest.raises(HTTPError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key,
                     max_retries=1, backoff_base=0, non_retry_statuses=non_retry)
    logging.getLogger(__name__).error("Caller failure: %s", caught.value)
    output = caplog.text + "".join(traceback.format_exception(caught.value))
    for secret in (key, quote(key, safe=""), quote_plus(key)):
        assert secret not in output
    assert "OC=***" in output
    assert caplog.text.count("Request failed:") == (0 if non_retry else 1)
    assert caught.value.response.status_code == 503
    assert len(responses_lib.calls) == (1 if non_retry else 2)
    # Redaction changes diagnostics, not the HTTP request.
    assert "OC=" + quote_plus(key) in responses_lib.calls[0].request.url
    assert caught.value.response.url == responses_lib.calls[-1].request.url
    assert "OC=" + quote_plus(key) in caught.value.response.url


def test_nested_request_exception_hides_keys(monkeypatch, caplog):
    import traceback

    key = "synthetic-secret-only"
    nested = ValueError(f"url?OC={key}&target=law")
    cause = ValueError(f"key {key}")
    error = RequestException(nested)
    error.__cause__ = cause
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(RequestException) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key, max_retries=0)
    assert caught.value is error
    assert error.args[0] is nested
    assert key not in "".join(traceback.format_exception(error)) + caplog.text
    assert "OC=***" in str(error)


@responses_lib.activate
def test_exhausted_rate_limit_hides_url_key():
    key = "synthetic-secret-only"
    url = TEST_URL + "?oC=" + key
    responses_lib.add(responses_lib.GET, url + "&OC=" + key, status=429)
    with pytest.raises(RuntimeError) as caught:
        make_request(url, {}, throttle=_throttle(), api_key=key, max_retries=0, backoff_base=0)
    assert key not in str(caught.value)
    assert "oC=***" in str(caught.value)


@pytest.mark.parametrize("nested_oserror", [False, True])
def test_raw_key_fragments_and_oserror_attributes_are_hidden(monkeypatch, caplog, nested_oserror):
    import traceback

    key = "synthetic+secret value/only"
    text = f"upstream?OC={key}&target=law"
    inner = OSError(5, text, text) if nested_oserror else ValueError(text)
    error = ConnectionError(inner)
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key, max_retries=1, backoff_base=0)
    output = caplog.text + "".join(traceback.format_exception(caught.value))
    assert key not in output
    assert "value/only" not in output
    assert caught.value is error
    if nested_oserror:
        assert inner.errno == 5
        assert "value/only" not in inner.strerror
        assert "value/only" not in inner.filename


def test_request_masks_other_oc_and_encoded_key_in_notes(monkeypatch, caplog):
    import traceback
    from urllib.parse import quote, quote_plus

    key = "synthetic+secret value/only"
    cause = ValueError("upstream")
    cause.add_note(f"encoded {quote(key, safe='')} and {quote_plus(key)}")
    error = ConnectionError("url?oC=other-synthetic&target=law")
    error.__cause__ = cause
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key, max_retries=1, backoff_base=0)
    output = "".join(traceback.format_exception(caught.value))
    assert "oC=***&target=law" in caplog.text
    assert "encoded *** and ***" in output
    for value in ("other-synthetic", quote(key, safe=""), quote_plus(key)):
        assert value not in output + caplog.text


@pytest.mark.parametrize("nested", [False, True])
def test_bytes_in_connection_errors(monkeypatch, caplog, nested):
    import traceback

    key = "synthetic-only"
    data = b"\xffOC=synthetic-only&target=law"
    error = ConnectionError(ValueError(data) if nested else data)
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key, max_retries=1, backoff_base=0)
    assert key not in caplog.text + "".join(traceback.format_exception(caught.value))
    assert "OC=***&target=law" in caplog.text


@pytest.mark.parametrize("status", [429, 503])
@responses_lib.activate
def test_quoted_oc_in_url(status):
    url = TEST_URL + "?OC=alpha'beta&target=law"
    responses_lib.add(responses_lib.GET, TEST_URL, status=status)
    with pytest.raises(RuntimeError if status == 429 else HTTPError) as caught:
        make_request(url, {}, throttle=_throttle(), api_key="synthetic-only", max_retries=0, backoff_base=0)
    assert "beta" not in str(caught.value)
    assert "OC=***&target=law" in str(caught.value)


# Mixed forms, such as an escaped letter, also decode to the key (#63).
@pytest.mark.parametrize("encoded", ["Test%2bkey%20a%2Fb", "Test%2Bkey+a%2fb", "Test%2Bkey%20a/b",
                                     "T%65st+key%20a/b", "Test%2Bk%65y a%2fb"])
def test_encoded_key_variants_in_notes(monkeypatch, encoded):
    error = ConnectionError("failure")
    error.add_note(f"encoded {encoded}")
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key="Test+key a/b", max_retries=0)
    assert caught.value.__notes__ == ["encoded ***"]


def test_grouped_cause_hides_key(monkeypatch):
    import traceback

    key = "synthetic-only"
    child = ValueError("nested")
    child.add_note(key)
    error = ConnectionError("failure")
    error.__cause__ = ExceptionGroup("group", [child])
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key=key, max_retries=0)
    assert key not in "".join(traceback.format_exception(caught.value))


# An OC name starts after a character that is not an ASCII letter, or after a percent escape that
# does not encode an ASCII letter (#67). ``LAW_OC`` is the environment variable that holds the key,
# and ``%26``, ``%3F`` and ``%5F`` are an encoded ``&``, ``?`` and ``_``. An ASCII letter before OC
# makes a different name, such as ``DOC``, ``kordoc`` or ``%44OC`` (an encoded ``DOC``). Other
# characters, such as a superscript digit or a Hangul letter, start a name.
# The escapes next to the ASCII letter ranges are ``%40``, ``%5B``, ``%60`` and ``%7B``.
# A name also starts after an escape of more layers, such as ``%253F``, and after a JS escape. These
# forms hide also when they encode an ASCII letter (``%2544``, ``\u0044``, ``%254A``) (#70).
# A JS escape with a percent-encoded backslash (``%5Cu003F``) also starts a name, also without the
# ``%``, and the name can end in an encoded ``=`` (``OC%3D``, ``OC%253D``) (#74).
OC_HIDDEN = ["?OC=", "&oC=", "LAW_OC=", "law_oc=", "_OC=", "1OC=", "\u00b2OC=", "\ud55cOC=",
             "\u017fOC=", "u%26OC=", "u%3FOC=", "u%3fOC=", "u%5FOC=", "u%40OC=", "u%5BOC=", "u%60OC=",
             "u%7bOC=", "u%253FOC=", "u%25253fOC=", "u\\u003FOC=", "u\\\\u003fOC=", "u\\x3fOC=",
             "u\\uD55COC=", "u%2544OC=", "u\\u0044OC=", "u%254AOC=", "u\\x4aOC=",
             "u%5Cu003FOC=", "u%255cu003fOC=", "u%5Cx3fOC=", "u%5Cu0044OC=", "OC%3D", "oc%3d", "?OC%253D",
             "u%3FOC%3D", "u%253FOC%253D", "LAW_OC%3D", "u%5Cu003FOC%3D", "u5Cx3FOC=",
             "u=OC%25253D"]
OC_SHOWN = ["DOC=", "xOC=", "kordoc=", "u%44OC=", "u%4cOC=", "u%64OC=", "u%41OC=", "u%5AOC=",
            "u%61OC=", "u%7aOC=", "DOC%3D", "kordoc%3D", "u%44OC%3D"]


@pytest.mark.parametrize("name", OC_HIDDEN + OC_SHOWN)
def test_oc_name_boundary(monkeypatch, caplog, name):
    import traceback

    value = "synthetic-value"
    error = ConnectionError(f"run {name}{value}&target=law")
    error.add_note(f"note {name}{value}")
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key="other-key", max_retries=1, backoff_base=0)
    output = caplog.text + "".join(traceback.format_exception(caught.value))
    if name in OC_HIDDEN:
        assert value not in output
        assert f"run {name}***&target=law" in caplog.text and f"note {name}***" in output
    else:
        assert f"run {name}{value}&target=law" in caplog.text and f"note {name}{value}" in output


def test_key_that_overlaps_an_oc_name(monkeypatch, caplog):
    # Hiding the key first removed the name, so the OC rule missed the value (#67).
    error = ConnectionError("run LAW_OC=other-value&target=law")
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key="OC", max_retries=1, backoff_base=0)
    assert "other-value" not in caplog.text + str(caught.value)
    assert "run LAW_***=***&target=law" in caplog.text


def test_empty_oc_value_shows_a_mask(monkeypatch, caplog):
    # The HTTP path keeps the old ``OC=***`` for an empty value. Git error text keeps ``OC=`` (#71).
    # Each attempt raises a new error, so the raised error shows the redaction of the last attempt.
    errors = [ConnectionError("run ?OC=&target=law"), ConnectionError("run ?OC=&target=law")]
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=errors))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key="other-key", max_retries=1, backoff_base=0)
    assert caught.value is errors[1]
    assert "run ?OC=***&target=law" in caplog.text
    assert "run ?OC=***&target=law" in str(caught.value)
    # An empty value that touches another hidden part adds no second mask.
    assert _redact_key("run ?OC=&a=1", "C=") == "run ?O***&a=1"


# A value in quotes can hold a space or ``&``. It runs to the same quote or to the line end, and a
# backslash in the quotes escapes the next character. A value that starts with an escaped quote runs
# to the next escaped quote. A quote right after a second ``OC=`` in the value also starts quotes
# (#70). Shell quotes joined together, ``$'...'``, a backslash before a space and JSON in JSON come
# from shell and JSON encoders, and requests encodes a URL inside a URL with ``%3D``. ``\'`` in
# single quotes can end shell quotes, so that value runs to the line end. In quotes, a quote right
# after ``OC=``, ``OC%3D`` or ``%253D`` is not clear, so that value also runs to the line end (#74).
OC_QUOTED = [
    ('run LAW_OC="synthetic value" next', "run LAW_OC=*** next"),
    ("run ?OC='synthetic value' next", "run ?OC=*** next"),
    ("run ?OC='synthetic value'tail&a=1", "run ?OC=***&a=1"),
    ('run OC=\\"synthetic value\\" next', "run OC=*** next"),
    ("run OC=\\'synthetic value\\' next", "run OC=*** next"),
    ('run OC=\\"a\\\\\\"synthetic value\\" next', "run OC=*** next"),
    ('run OC=\\"first\\"&OC="synthetic value"&a=1', "run OC=***&OC=***&a=1"),
    ("run OC=\\'first\\' OC='synthetic value'&a=1", "run OC=*** OC=***&a=1"),
    ('run OC="synthetic value&a=1', "run OC=***"),
    ('run OC="a\\" synthetic value"&a=1', "run OC=***&a=1"),
    ('run OC=first%2526OC="synthetic value"&a=1', "run OC=***&a=1"),
    ("run OC=first\\u0026OC='synthetic value'&a=1", "run OC=***&a=1"),
    ("run OC='a\\' synthetic value'&a=1", "run OC=***"),
    ("run OC='synthetic value&a=1", "run OC=***"),
    ('run OC=first%2526oc="synthetic value"&a=1', "run OC=***&a=1"),
    ('run OC=\\\\\\"synthetic value\\\\\\" next', "run OC=***"),
    ('run {\\"c\\": \\"OC=\\\\\\"synthetic value\\\\\\"\\"} next', 'run {\\"c\\": \\"OC=***'),
    ("run OC='a'\"'\"'synthetic value' next", "run OC=*** next"),
    ("run OC='a'\"synthetic value\" next", "run OC=*** next"),
    ("run LAW_OC='a'\\''synthetic value' next", "run LAW_OC=***"),
    ("run LAW_OC=$'synthetic\\tvalue x' next", "run LAW_OC=*** next"),
    ('run LAW_OC=$"synthetic value" next', "run LAW_OC=*** next"),
    ("run LAW_OC=synthetic\\ value\\'x next", "run LAW_OC=*** next"),
    ("run u=https%3A%2F%2Fy%2F%3FOC%3Dsynthetic+value&a=1", "run u=https%3A%2F%2Fy%2F%3FOC%3D***&a=1"),
    ("run j=%5Cu003FOC%3Dsynthetic+value&a=1", "run j=%5Cu003FOC%3D***&a=1"),
    ('run OC=\\\\\\"first\\\\\\"&OC=\\"second synthetic\\"&a=1', "run OC=***"),
    ("run LAW_OC='a\\'\\'' synthetic' next", "run LAW_OC=***"),
    ("run LAW_OC='a\\'\"'\"''\"'\"' synthetic' next", "run LAW_OC=***"),
    ('run OC%3D"synthetic value"&a=1', "run OC%3D***&a=1"),
    ("run OC='x'\"oc=\"synthetic value\" next", "run OC=***"),
    ('run OC%3D\'x OC="a \' synthetic" d', 'run OC%3D***'),
    ('run OC=\'a\'\'x OC="\' synthetic" end', 'run OC=***'),
    ('run OC=$\'x OC="\' synthetic" end', 'run OC=***'),
    ('run OC=$"x OC=\'" synthetic\' end', 'run OC=***'),
    ('run u%5Cu003FOC=\'x OC="\' synthetic" end', 'run u%5Cu003FOC=***'),
    ('run OC=\'a\'\\"x OC="\\" synthetic" end', 'run OC=***'),
    ("run OC='x''oc='&a synthetic' next", 'run OC=***'),
    ('run OC=\'x\'\\"oc=\\"&a synthetic\\" next', 'run OC=***'),
    ("run OC='x'\\'oc=\\'&a synthetic\\' next", 'run OC=***'),
    ('run OC="x oc="synthetic value" next', "run OC=***"),
    ("run OC='abc OC='&OC=\"a' synthetic\"&a=1", "run OC=***"),
    ("run LAW_OC='OC='\"'\"'\" synthetic' next", "run LAW_OC=***"),
    ('run OC="x OC%3D"synthetic value" next', "run OC=***"),
    ('run OC="x OC%253D"synthetic value" next', "run OC=***"),
    ('run OC%253D"synthetic value"&a=1', "run OC%253D***&a=1"),
    ('run OC=\\"x OC=\\"synthetic value\\" next', "run OC=***"),
    ("run OC=\\'x OC=\\'synthetic value\\' next", "run OC=***"),
    ('run u=\"https://x/?OC=abc253D\": reason', 'run u=\"https://x/?OC=***\": reason'),
    ('run DOC="synthetic value" next', 'run DOC="synthetic value" next'),
    ('run u%44OC="synthetic value" next', 'run u%44OC="synthetic value" next'),
]


@pytest.mark.parametrize("text, expected", OC_QUOTED)
def test_quoted_oc_value(monkeypatch, caplog, text, expected):
    import traceback

    error = ConnectionError(text)
    error.add_note(text)
    monkeypatch.setattr("core.http.requests.get", MagicMock(side_effect=error))
    with pytest.raises(ConnectionError) as caught:
        make_request(TEST_URL, {}, throttle=_throttle(), api_key="other-key", max_retries=1, backoff_base=0)
    assert str(caught.value) == expected and caught.value.__notes__ == [expected]
    assert f"Request failed: {expected}. Retry" in caplog.text
    if expected != text:
        assert "synthetic" not in caplog.text + "".join(traceback.format_exception(caught.value))


def test_repeated_quotes_and_escapes_take_linear_time():
    for text in ('OC="' * 100_000, "OC='\\" * 100_000, "_OC=" * 100_000, "\\" * 400_000,
                 "%" + "25" * 200_000, 'OC=OC="' * 60_000, "OC=" + "\\u003F" * 60_000,
                 'OC=\\"' + "\\" * 400_000, ('OC=\\"' + "\\") * 100_000, "OC=\\'" * 100_000,
                 "OC='a'" * 100_000, "OC=$'" * 100_000, "OC%25" * 100_000 + "3D", "%5Cu003F" * 60_000 + "OC=",
                 'OC=\\\\\\"' * 60_000, "'" * 400_000, "OC=" + "'\"" * 200_000, "OC=" + "\\'" * 200_000,
                 'OC="a OC=' * 100_000, "'OC=" * 100_000, '"OC%3D' * 100_000, "OC=%253D\\" * 100_000):
        started = time.monotonic()
        _redact_key(text, "other-key")
        assert time.monotonic() - started < 5


def test_long_quoted_values_keep_memory_flat():
    # A greedy repeat inside quotes keeps backtracking state for each character, which took tens of
    # megabytes for these inputs. The possessive repeats keep the peak below the input size (#74).
    import tracemalloc

    for text in ('OC="' + "a" * 400_000, "OC='" + "a" * 400_000, 'OC=\\"' + "a" * 400_000,
                 'OC=\\\\"' + "a" * 400_000, "OC='" + "\\a" * 200_000):
        tracemalloc.start()
        try:
            _redact_key(text, "other-key")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < len(text)


def test_oc_value_adds_no_capturing_group():
    # A capturing group in a possessive repeat can raise SystemError on Python 3.11 (CPython
    # gh-101955, #98). This check counts the groups, name and value, and does not check their
    # positions. Before you change the count, make sure that no possessive repeat holds a capturing
    # group.
    assert OC_VALUE.groups == 2
