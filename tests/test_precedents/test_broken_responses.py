"""#208, #209, #211: a response that is not the requested precedent or a list is an error, not an empty result.

Only the HTTP responses are injected.
"""

import json
import runpy
import sys

import pytest
import responses

import precedents.api_client as prec_api
import precedents.cache as prec_cache
import precedents.cleanup_no_result as cleanup
import precedents.config as prec_config
from core.throttle import Throttle
from tests.git_fault import git, new_repo

BASE = "https://www.law.go.kr/DRF"
NO_RESULT = "<Law>일치하는 판례가 없습니다.  판례명을 확인하여 주십시오.</Law>"
BROKEN = {
    "other text": "<Law>서비스 점검 중입니다.</Law>",
    "empty": "<Law/>",
    "other root": "<Response><msg>잠시 뒤 다시 이용하십시오.</msg></Response>",
    "text in another root": "<Response>일치하는 판례가 없습니다.</Response>",
    "failure": "<Law><result>실패</result><msg>일치하는 판례가 없습니다.</msg></Law>",
}


# These responses have the root of a precedent.
WRONG = {"no serial": "<PrecService/>", "empty serial": "<PrecService><판례정보일련번호> </판례정보일련번호></PrecService>"}


def _detail(serial: str) -> str:
    return (f"<PrecService><판례정보일련번호>{serial}</판례정보일련번호><사건번호>2024다{serial}</사건번호>"
            "<선고일자>20240101</선고일자><법원명>대법원</법원명><법원종류코드>400201</법원종류코드>"
            "<사건종류명>민사</사건종류명><판례내용>본문</판례내용></PrecService>")


def _page(total, *serials) -> str:
    rows = "".join(f"<prec><판례일련번호>{s}</판례일련번호><선고일자>20240101</선고일자></prec>" for s in serials)
    return f"<PrecSearch><totalCnt>{total}</totalCnt>{rows}</PrecSearch>"


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    path = tmp_path / "cache" / "precedent"
    for module in (prec_cache, prec_config, cleanup):
        monkeypatch.setattr(module, "PREC_CACHE_DIR", path)
    monkeypatch.setattr(prec_api, "LAW_API_KEY", "testkey")
    monkeypatch.setattr(prec_api, "_throttle", Throttle(delay_seconds=0))
    monkeypatch.setattr("core.http.time.sleep", lambda _: None)
    return path


@pytest.fixture
def cli(tmp_path, cache_dir, monkeypatch):
    """Run a collection with the given responses. Return the exit code and the requested serials."""
    repo = new_repo(tmp_path / "repo", commit="initial")

    def run(command, pages, details, *args):
        module = f"precedents.{command}"
        target = ["--output-dir", str(repo), "--refresh-recent"] if command == "update" else ["--workers", "1"]
        monkeypatch.setattr(sys, "argv", [module, *target, *args])
        monkeypatch.delitem(sys.modules, module, raising=False)
        code = 0
        with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
            for number, body in enumerate(pages, 1):
                http.get(f"{BASE}/lawSearch.do", body=body,
                         match=[responses.matchers.query_param_matcher({"page": str(number)}, strict_match=False)])
            for serial, body in details.items():
                http.get(f"{BASE}/lawService.do", body=body,
                         match=[responses.matchers.query_param_matcher({"ID": serial}, strict_match=False)])
            try:
                runpy.run_module(module, run_name="__main__")
            except (SystemExit, RuntimeError) as exc:
                run.message = str(exc)
                code = exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, int) else 1
            requested = [call.request.params["ID"] for call in http.calls if "ID" in call.request.params]
        return code, requested
    run.repo = repo
    return run


def _published(repo) -> list[str]:
    return sorted(git(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD").split("\0")[:-1])


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("body", [*BROKEN.values(), *WRONG.values(), _detail("9")], ids=[*BROKEN, *WRONG, "other serial"])
def test_a_broken_detail_is_an_error_and_the_next_run_requests_it_again(cli, cache_dir, command, body):
    code, requested = cli(command, [_page(2, "1", "2")], {"1": body, "2": _detail("2")})
    assert (code, sorted(requested)) == (1, ["1", "2"])
    assert not prec_cache.load_no_result_ids() and prec_cache.get_detail("1") is None
    assert prec_cache.get_detail("2") is not None
    if command == "update":
        assert _published(cli.repo) == ["민사/대법원/대법원_2024-01-01_2024다2.md"]

    code, requested = cli(command, [_page(2, "1", "2")], {"1": _detail("1"), "2": _detail("2")})
    assert code == 0 and "1" in requested
    assert prec_cache.get_detail("1") == _detail("1").encode()
    if command == "update":
        assert len(_published(cli.repo)) == 2


@pytest.mark.parametrize("body", [BROKEN["other text"], WRONG["no serial"], _detail("9")], ids=["text", "no serial", "other serial"])
def test_a_broken_detail_keeps_the_cached_precedent(cli, body):
    """The daily update requests a listed precedent again, also when the cache has it."""
    assert cli("update", [_page(1, "1")], {"1": _detail("1")}) == (0, ["1"])
    published = git(cli.repo, "rev-parse", "HEAD")
    assert cli("update", [_page(1, "1")], {"1": body}) == (1, ["1"])
    assert prec_cache.get_detail("1") == _detail("1").encode() and not prec_cache.load_no_result_ids()
    assert git(cli.repo, "rev-parse", "HEAD") == published and not git(cli.repo, "status", "--porcelain")


@pytest.mark.parametrize("body", [BROKEN["other text"], WRONG["no serial"], _detail("9")], ids=["text", "no serial", "other serial"])
def test_a_broken_detail_of_the_id_window_is_an_error(cli, body):
    assert cli("update", [_page(1, "1")], {"1": _detail("1")}) == (0, ["1"])
    details = {"1": _detail("1"), "2": body, "3": NO_RESULT}
    assert cli("update", [_page(1, "1")], details, "--id-probe-horizon", "2") == (1, ["1", "2", "3"])
    assert prec_cache.get_detail("2") is None and len(_published(cli.repo)) == 1
    assert not prec_cache.load_no_result_ids()  # The update does not record a serial that only the window has.


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("body", [NO_RESULT, "<Law><msg>일치하는 판례가 없습니다.</msg></Law>"], ids=["root", "child"])
def test_an_absent_precedent_is_recorded_and_not_requested_again(cli, command, body):
    assert cli(command, [_page(1, "1")], {"1": body}) == (0, ["1"])
    assert prec_cache.load_no_result_ids() == {"1"}
    assert cli(command, [_page(1, "1")], {"1": NO_RESULT}) == (0, [])


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("listed", ["1", " 1 "])
@pytest.mark.parametrize("received", ["1", " 1 "])
def test_spaces_around_the_serial_are_not_a_difference(cli, command, listed, received):
    body = _detail("1").replace(">1<", f">{received}<", 1)
    assert cli(command, [_page(1, listed)], {"1": body}) == (0, ["1"])
    assert prec_cache.get_detail("1") == body.encode()
    if command == "update":
        assert _published(cli.repo) == ["민사/대법원/대법원_2024-01-01_2024다1.md"]


@pytest.mark.parametrize("body", WRONG.values(), ids=WRONG)
def test_a_preview_reports_a_detail_without_a_serial(cli, cache_dir, body):
    assert cli("update", [_page(1, "1")], {"1": body}, "--dry-run") == (1, ["1"])
    assert not cache_dir.exists()


def test_an_empty_serial_does_not_match_an_empty_request(cache_dir):
    with responses.RequestsMock() as http:
        http.get(f"{BASE}/lawService.do", body="<PrecService/>")
        with pytest.raises(RuntimeError, match="<missing>"):
            prec_api.get_precedent_detail("")


FULL_PAGE = _page(101, *map(str, range(1, 101)))


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("pages", [["<Law>서비스 점검 중입니다.</Law>"], ["<PrecSearch/>"], [FULL_PAGE, "<Law/>"]],
                         ids=["first page", "no total", "second page"])
def test_a_response_without_a_total_stops_the_run(cli, cache_dir, command, pages):
    cache_dir.mkdir(parents=True)
    (cache_dir / "precedent_ids.json").write_text("old", encoding="utf-8")
    assert cli(command, pages, {}) == (1, [])
    assert (cache_dir / "precedent_ids.json").read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize("command,code", [("update", 0), ("fetch_cache", 1)])
def test_only_the_list_of_a_period_can_be_empty(cli, cache_dir, command, code):
    assert cli(command, [_page(0)], {}) == (code, [])
    assert not (cache_dir / "precedent_ids.json").exists()


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("serials", [["1"], []], ids=["one of two", "none of two"])
def test_an_incomplete_list_processes_the_received_precedents_and_fails(cli, cache_dir, command, serials):
    cache_dir.mkdir(parents=True)
    (cache_dir / "precedent_ids.json").write_text("old", encoding="utf-8")
    assert cli(command, [_page(2, *serials)], {"1": _detail("1")}) == (1, serials)
    assert (prec_cache.get_detail("1") is not None) == bool(serials)
    assert (cache_dir / "precedent_ids.json").read_text(encoding="utf-8") == "old"
    if command == "update":
        assert len(_published(cli.repo)) == len(serials)


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("serials", [[""], [" "], ["1", ""], ["1", "1", ""]], ids=["only", "space", "mixed", "with a repeated row"])
def test_a_row_without_a_serial_makes_the_list_incomplete(cli, cache_dir, command, serials):
    cache_dir.mkdir(parents=True)
    (cache_dir / "precedent_ids.json").write_text("old", encoding="utf-8")
    received = sorted(set(serials) - {"", " "})
    pages = [_page(max(1, len(received)), *serials).replace("<판례일련번호></판례일련번호>", "")]
    assert cli(command, pages, {"1": _detail("1")}) == (1, received)
    assert (prec_cache.get_detail("1") is not None) == bool(received)
    assert (cache_dir / "precedent_ids.json").read_text(encoding="utf-8") == "old"


@pytest.mark.parametrize("serials,errors", [([], 1), (["1"], 1), (["1", "2"], 2)])
def test_the_update_counts_the_list_and_each_detail(cli, capsys, serials, errors):
    details = {"1": _detail("1"), "2": BROKEN["other text"]}
    assert cli("update", [_page(3, *serials)], details) == (1, serials)
    assert capsys.readouterr().out.endswith(f" errors={errors}\n")
    assert cli.message == f"Precedent update incomplete: errors={errors}"


def test_the_cache_collection_counts_the_list_and_each_detail(cli):
    details = {"1": _detail("1"), "2": BROKEN["other text"]}
    assert cli("fetch_cache", [_page(3, "1", "2")], details)[0] == 1
    assert cli.message == "precedent detail fetch failed: errors=2"


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
@pytest.mark.parametrize("total", [0, 100])
def test_a_smaller_total_on_a_later_page_makes_the_list_incomplete(cli, cache_dir, command, total):
    serials = [str(number) for number in range(1, 101)]
    assert cli(command, [FULL_PAGE, _page(total)], {serial: _detail(serial) for serial in serials})[0] == 1
    assert prec_cache.get_detail("100") is not None and not (cache_dir / "precedent_ids.json").exists()


@pytest.mark.parametrize("command", ["update", "fetch_cache"])
def test_a_repeated_row_does_not_make_the_list_incomplete(cli, cache_dir, command):
    """The source adds a precedent during the collection, so the last row of page 1 is also on page 2."""
    serials = [str(number) for number in range(1, 101)]
    assert cli(command, [FULL_PAGE, _page(101, "100")], {serial: _detail(serial) for serial in serials})[0] == 0
    if command == "fetch_cache":
        assert json.loads((cache_dir / "precedent_ids.json").read_text(encoding="utf-8"))["ids"] == serials


@pytest.mark.parametrize("body", ["<Law/>", "<Law>", "<Law>&unknown;</Law>"], ids=["removed", "parse error", "repaired"])
def test_cleanup_hides_the_key_in_a_file_name(cache_dir, caplog, monkeypatch, body):
    monkeypatch.setattr(cleanup, "LAW_API_KEY", "testkey")
    cache_dir.mkdir(parents=True)
    for name in ("OC=other-value.xml", "testkey.xml"):
        (cache_dir / name).write_text(body, encoding="utf-8")
    cleanup.run(dry_run=True)
    assert "***" in caplog.text and "other-value" not in caplog.text and "testkey" not in caplog.text


@pytest.mark.parametrize("dry_run", [True, False])
def test_cleanup_records_only_the_absent_precedents(cache_dir, dry_run):
    bodies = {"1": _detail("1"), "2": NO_RESULT, "3": "<Law>", **dict(zip("45678", BROKEN.values(), strict=True))}
    for serial, body in bodies.items():
        prec_cache.put_detail(serial, body.encode())
    stats = cleanup.run(dry_run=dry_run)
    assert stats == {"total": 8, "kept": 1, "migrated": 1, "removed": 5, "parse_errors": 1}
    left = {path.stem for path in cache_dir.glob("*.xml")}
    assert (left, prec_cache.load_no_result_ids()) == ((set(bodies), set()) if dry_run else ({"1", "3"}, {"2"}))
