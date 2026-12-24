"""Text of a failure response must not bring the API key to an error, a log or the failure ledger (#199)."""

import traceback
from datetime import date

import pytest
import requests

import admrules.api_client
import admrules.cache
import laws.api_client
import laws.current_list
import laws.failures
import laws.import_laws
import laws.update
import ordinances.api_client
import precedents.api_client
import precedents.fetch_cache
from core.counter import Counter
from core.throttle import Throttle

KEY = "synthetic-secret"
KEY_ENTITY = KEY.replace("s", "&#115;", 1)  # The parser and the HTML unescape make the key again.
CLIENTS = (laws.api_client, admrules.api_client, ordinances.api_client, precedents.api_client)
CALLS = {
    "laws_search": lambda: laws.api_client.search_laws(query="민법"),
    "laws_detail": lambda: laws.api_client.get_law_detail("123"),
    "laws_history": lambda: laws.api_client.fetch_law_history("민법"),
    "admrules_search": lambda: admrules.api_client.search_admrules(),
    "admrules_detail": lambda: admrules.api_client.get_admrule_detail("123"),
    "ordinances_search": lambda: ordinances.api_client.search_ordinances(),
    "ordinances_detail": lambda: ordinances.api_client.get_ordinance_detail("1", mst="123"),
    "precedents_search": lambda: precedents.api_client.search_precedents(),
    "precedents_detail": lambda: precedents.api_client.get_precedent_detail("123"),
}


@pytest.fixture
def source(monkeypatch, tmp_path):
    """Give each request the same failure response. Return the function that sets it."""
    body = {}

    def get(url, params, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.encoding = "utf-8"
        response._content = body["text"].encode()
        return response

    monkeypatch.setattr("core.http.requests.get", get)
    for client in CLIENTS:
        monkeypatch.setattr(client, "LAW_API_KEY", KEY)
        monkeypatch.setattr(client, "_throttle", Throttle(0))
        for name in ("CACHE_DIR", "HISTORY_DIR", "PREC_CACHE_DIR"):
            if hasattr(client.cache, name):
                monkeypatch.setattr(client.cache, name, tmp_path / "cache" / name)

    def fail(result, message):
        body["text"] = f"<Response><result>{result}</result><msg>{message}</msg></Response>"

    fail.body = body
    return fail


@pytest.mark.parametrize("call", CALLS)
def test_failure_text_hides_the_key(source, call):
    source(f"검증 실패 {KEY}", f"/DRF/lawService.do?OC=other-value&amp;MST=1 key {KEY_ENTITY}")
    with pytest.raises(RuntimeError, match="API error") as error:
        CALLS[call]()
    text = str(error.value)
    assert text.endswith("검증 실패 *** - /DRF/lawService.do?OC=***&MST=1 key ***")


@pytest.mark.parametrize("call", CALLS)
def test_failure_text_without_a_key_does_not_change(source, call):
    source("사용자 정보 검증에 실패", "등록된 서버에서 호출해 주세요.")
    with pytest.raises(RuntimeError, match="API error") as error:
        CALLS[call]()
    assert str(error.value).endswith(": 사용자 정보 검증에 실패 - 등록된 서버에서 호출해 주세요.")


def test_failed_search_keeps_the_key_out_of_the_ledger(source, monkeypatch, tmp_path):
    monkeypatch.setattr(laws.import_laws, "KR_DIR", tmp_path / "kr")
    names = tmp_path / "names.txt"
    names.write_text("가법\n", encoding="utf-8")
    source("검증 실패", f"/DRF/lawSearch.do?OC=other-value {KEY}")
    monkeypatch.setattr(laws.import_laws, "require_clean_documents", lambda: None)
    diagnostics = laws.import_laws._run_search_api_recovery(names)
    laws.import_laws.import_from_cache(search_diagnostics=diagnostics)
    assert laws.failures.get_search_misses()["가법"]["detail"].endswith("검증 실패 - /DRF/lawSearch.do?OC=*** ***")
    assert KEY not in laws.failures.FAILED_FILE.read_text(encoding="utf-8")


def test_absent_precedent_hides_the_key_when_the_cache_write_fails(source, monkeypatch):
    """The traceback of the write error also shows the error that was handled at that time."""
    source.body["text"] = f"<Law>일치하는 판례가 없습니다. ?OC=other-value {KEY}</Law>"

    def full(prec_id):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(precedents.api_client.cache, "add_no_result_id", full)
    with pytest.raises(OSError) as error:
        precedents.fetch_cache._fetch_detail_task("123", Counter())
    absent = error.value.__context__
    assert isinstance(absent, precedents.api_client.NoResultError) and absent.prec_id == "123"
    assert absent.message == "일치하는 판례가 없습니다. ?OC=*** ***"
    text = "".join(traceback.format_exception(error.value))
    assert absent.message in text and KEY not in text and "other-value" not in text


@pytest.mark.parametrize("body,message", [
    (f'<Law xmlns="{KEY}/?OC=other-value"/>', "<{***/?OC=***"),
    (f"<Law>점검 중 ?OC=other-value {KEY}</Law>", "<Law> 점검 중 ?OC=*** ***"),
    (f"<Law><code>ERR</code><url>OC=other-value</url><msg>{KEY}</msg></Law>", "<Law> ERR OC=*** ***"),
    # The limit of the message is in the middle of the key.
    (f"<Law>{'가' * 240} {KEY * 5}</Law>", "가 ***"),
], ids=["namespace", "text", "elements", "long"])
@pytest.mark.parametrize("call", ["precedents_search", "precedents_detail"])
def test_unexpected_precedent_response_hides_the_key(source, caplog, call, body, message):
    source.body["text"] = body
    with pytest.raises(RuntimeError, match="Unexpected response") as error:
        CALLS[call]()
    assert message in str(error.value) and "synthetic" not in str(error.value) and "other-value" not in str(error.value)
    counter = Counter()
    precedents.fetch_cache._fetch_detail_task("123", counter)
    assert counter.snapshot()[2] == 1 and not precedents.cache.load_no_result_ids()
    assert "Failed prec_id 123" in caplog.text and "synthetic" not in caplog.text and "other-value" not in caplog.text


@pytest.mark.parametrize("call", ["laws_search", "ordinances_search"])
@pytest.mark.parametrize("total", ["", "<totalCnt/>", "<totalCnt> </totalCnt>"])
def test_list_response_without_a_total_is_an_error(source, call, total):
    source.body["text"] = f"<LawSearch>{total}<msg>{'가' * 240} ?OC=other-value {KEY * 5}</msg></LawSearch>"
    with pytest.raises(RuntimeError, match="Unexpected response") as error:
        CALLS[call]()
    assert "가" in str(error.value) and len(str(error.value)) <= 300
    assert "synthetic" not in str(error.value) and "other-value" not in str(error.value)
    source.body["text"] = "<LawSearch><totalCnt>0</totalCnt><page>1</page></LawSearch>"
    assert CALLS[call]()["totalCnt"] == 0


def test_wrong_precedent_serial_hides_the_key(source):
    source.body["text"] = f"<PrecService><판례정보일련번호>?OC=other-value {KEY}</판례정보일련번호></PrecService>"
    with pytest.raises(RuntimeError, match=r"ID=123 returned invalid 판례정보일련번호=\?OC=\*\*\* \*\*\*$"):
        precedents.api_client.get_precedent_detail("123")


def test_wrong_long_precedent_serial_hides_the_key_before_the_cut(source):
    start = len("prec detail ID=123 returned invalid 판례정보일련번호=")
    source.body["text"] = f"<PrecService><판례정보일련번호>{'x' * (295 - start)}{KEY}</판례정보일련번호></PrecService>"
    with pytest.raises(RuntimeError, match=r"x\*\*\*$"):
        precedents.api_client.get_precedent_detail("123")


def test_wrong_admrule_serial_hides_the_key(source, monkeypatch):
    monkeypatch.setattr(admrules.cache, "LAW_API_KEY", KEY, raising=False)
    source.body["text"] = f"<AdmRulService><ID>?OC=other-value {KEY}</ID></AdmRulService>"
    with pytest.raises(RuntimeError, match="serial mismatch: requested=123") as error:
        admrules.api_client.get_admrule_detail("123")
    assert KEY not in str(error.value) and "other-value" not in str(error.value) and "OC=***" in str(error.value)


@pytest.mark.parametrize("call", ["admrules_search", "admrules_detail"])
def test_unexpected_admrule_root_hides_the_key(source, call):
    source.body["text"] = f'<Other xmlns="{KEY}/?OC=other-value"/>'
    with pytest.raises(RuntimeError, match="(?i)unexpected admrule") as error:
        CALLS[call]()
    assert KEY not in str(error.value) and "other-value" not in str(error.value) and "OC=***" in str(error.value)


def test_current_law_list_hides_the_key(source, monkeypatch):
    monkeypatch.setattr(laws.current_list, "LAW_API_KEY", KEY, raising=False)
    source.body["text"] = ("<LawSearch><totalCnt>1</totalCnt><page>1</page><law><법령일련번호>1</법령일련번호><법령ID/>"
                           f"<법령명한글>?OC=other-value {KEY}</법령명한글></law></LawSearch>")
    with pytest.raises(laws.current_list.CurrentListError, match="without its identity") as error:
        laws.current_list.fetch_current_laws()
    held = laws.current_list._Held(f"the detail of MST 1 has 법령ID ?OC=other-value {KEY}")
    for text in (str(error.value), str(held)):
        assert KEY not in text and "other-value" not in text and "OC=***" in text


def test_law_update_keeps_the_key_out_of_the_log_and_the_ledger(source, monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(laws.update, "LAW_API_KEY", KEY)
    monkeypatch.setattr(laws.update, "KR_DIR", tmp_path / "kr")
    monkeypatch.setattr(laws.update, "get_last_update", lambda: date.today().isoformat())
    monkeypatch.setattr(laws.update, "search_laws", lambda **kw: {
        "laws": [{"법령일련번호": "123", "법령명한글": "가법", "공포일자": "20240101"}], "totalCnt": 1})
    source("검증 실패", f"/DRF/lawService.do?OC={KEY}")
    with pytest.raises(laws.update.IncompleteUpdate):
        laws.update.update(augment_history=False)
    assert laws.failures.get_failed_msts()["123"]["detail"].endswith("검증 실패 - /DRF/lawService.do?OC=***")
    assert "OC=***" in caplog.text and KEY not in caplog.text
    assert KEY not in laws.failures.FAILED_FILE.read_text(encoding="utf-8")
