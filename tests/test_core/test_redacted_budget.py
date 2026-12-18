import traceback
from urllib.parse import parse_qs, quote_plus, urlsplit

import pytest
import requests

from core import http, quota_run as q
from core.throttle import Throttle
from tests.test_core.test_quota_run import ledger, runs, wire


@pytest.mark.parametrize('lost', [False, True])
def test_redacted_budget(ledger, wire, caplog, lost):
    token = 'sample +/unit'
    calls, replies = wire

    def reply(request):
        assert q.current_run().inflight == 1
        assert parse_qs(urlsplit(request.url).query)['OC'] == [token]
        return requests.ConnectionError(request.url) if lost else 403

    replies.append(reply)
    with pytest.raises(q.QuotaError if lost else requests.HTTPError) as caught:
        with q.reserved_run(ledger, 'probe', 2):
            http.make_request('https://example.invalid/detail', {}, api_key=token,
                              throttle=Throttle(0), max_retries=1, non_retry_statuses={403})
    assert len(calls) == 1 and runs(ledger)['probe']['settled'] is None
    diagnostic = caplog.text + ''.join(traceback.format_exception(caught.value))
    assert token not in diagnostic and quote_plus(token) not in diagnostic
    if not lost:
        assert 'OC=***' in diagnostic
