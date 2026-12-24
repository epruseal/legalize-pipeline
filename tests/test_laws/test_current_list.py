"""Publish current laws that the search window misses (#182). Upstream is fake and the Git repository is real."""

import json
import logging
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from core.recovery import RecoveryPending, ledger_path
from laws import api_client, audit_history_vs_git, cache, current_list, failures, generate_metadata, git_engine
from laws import import_laws, update as update_mod
from laws import converter

DETAIL_XML = (Path(__file__).parents[1] / "fixtures/detail_response.xml").read_bytes()
NO_LAW = b"<Law>temporary message</Law>"  # make_request already refuses an HTML page.
RECENT = (date.today() - timedelta(days=3)).strftime("%Y%m%d")


class Upstream:
    """Answer the three law endpoints from a table of versions."""

    def __init__(self):
        self.versions = {}
        self.current = []
        self.broken = set()        # MSTs with a failed detail request
        self.answers = {}          # detail responses without a law, by MST
        self.lost_rows = set()     # MSTs that the version list omits
        self.undated = set()       # MSTs without a date in the version list
        self.unnumbered = set()    # MSTs without a number in the version list
        self.listed_ids = {}       # a different 법령ID in the current list, by MST
        self.empty_lists = set()   # names with an empty version list
        self.damage = None         # change the rows and the total of one page of the current list
        self.requests = []

    def add(self, mst, day, name="민법", identity="001234", number=None, current=False):
        self.versions[mst] = SimpleNamespace(mst=mst, day=day, name=name, id=identity, number=number or mst)
        if current:
            self.current = [m for m in self.current if self.versions[m].id != identity] + [mst]

    def request(self, url, params, **kwargs):
        if params["target"] == "lsHistory":
            self.requests.append(("list", params["query"]))
            return SimpleNamespace(text=self._history(params["query"]))
        if url.endswith("lawService.do"):
            self.requests.append(("detail", params["MST"]))
            if params["MST"] in self.broken:
                raise RuntimeError("upstream detail failure")
            return SimpleNamespace(content=self.answers.get(params["MST"]) or self.detail(params["MST"]))
        window = params.get("ancYd")
        self.requests.append(("window" if window else "current", params["page"]))
        rows = [self.versions[mst] for mst in self.current]
        if window:
            start, end = window.split("~")
            rows = [row for row in rows if start <= row.day <= end]
        total, page = len(rows), int(params["page"])
        size = int(params["display"])
        rows = rows[(page - 1) * size:page * size]
        if self.damage and not window:
            rows, total = self.damage(page, rows, total)
        root = ET.Element("LawSearch")
        ET.SubElement(root, "totalCnt").text = str(total)
        ET.SubElement(root, "page").text = str(page)
        for row in rows:
            law = ET.SubElement(root, "law")
            for tag, text in [("법령일련번호", row.mst), ("법령명한글", row.name),
                              ("법령ID", self.listed_ids.get(row.mst, row.id)), ("공포일자", row.day), ("공포번호", row.number), ("제개정구분명", "일부개정"),
                              ("법령상세링크", f"/DRF/lawService.do?OC=fixture-key&target=law&MST={row.mst}")]:
                ET.SubElement(law, tag).text = text
        return SimpleNamespace(content=ET.tostring(root, encoding="utf-8"))

    def detail(self, mst, **changes):
        row = SimpleNamespace(**{**vars(self.versions[mst]), **changes})
        tree = ET.fromstring(DETAIL_XML)
        for tag, text in [("공포일자", row.day), ("공포번호", row.number), ("법령명_한글", row.name), ("법령ID", row.id)]:
            tree.find(".//" + tag).text = text
        return ET.tostring(tree, encoding="utf-8")

    def _history(self, query):
        if query in self.empty_lists:
            return "<table></table>"
        rows = [row for row in self.versions.values() if row.name == query and row.mst not in self.lost_rows]
        return "<table>" + "".join(
            f'<tr><td>1</td><td><a href="?MST={row.mst}">{row.name}</a></td><td></td><td>일부개정</td><td>법률</td>'
            f"<td>제 {'' if row.mst in self.unnumbered else row.number}호</td><td>{self._dot_date(row)}</td><td>2026.1.1</td></tr>"
            for row in rows) + "</table>"

    def _dot_date(self, row):
        return "" if row.mst in self.undated else f"{row.day[:4]}.{int(row.day[4:6])}.{int(row.day[6:])}"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "repo"
    subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
    for key, value in [("user.name", "Test"), ("user.email", "test@example.invalid")]:
        subprocess.run(["git", "-C", str(path), "config", key, value], check=True)
    for module in [update_mod, current_list, import_laws, failures, converter, generate_metadata]:
        monkeypatch.setattr(module, "KR_DIR", path / "kr", raising=False)
    for module in [git_engine, audit_history_vs_git, generate_metadata]:
        monkeypatch.setattr(module, "LAW_REPO", path)
    for name, file in [("METADATA_FILE", "metadata.json"), ("STATS_FILE", "stats.json"), ("ANOMALIES_FILE", "anomalies.json")]:
        monkeypatch.setattr(generate_metadata, name, path / file)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(update_mod, "LAW_API_KEY", "fixture")
    monkeypatch.setattr(api_client.time, "sleep", lambda seconds: None)
    return path


@pytest.fixture
def upstream(repo, monkeypatch):
    source = Upstream()
    monkeypatch.setattr(api_client, "_request", source.request)
    return source


def publish(repo, upstream, mst):
    """Commit a version as an earlier run did, with its cache files."""
    row = upstream.versions[mst]
    detail = api_client.get_law_detail(mst)
    text = converter.law_to_markdown(detail)
    group, filename = converter.get_group_and_filename(row.name, "법률")
    document = repo / "kr" / group / f"{filename}.md"
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "kr"], check=True)
    message = import_laws.build_commit_msg(row.name, "법률", mst, detail["metadata"])
    subprocess.run(["git", "-C", str(repo), "commit", "-m", message], check=True, capture_output=True)
    list_in_cache(upstream, mst)


def list_in_cache(upstream, mst):
    """Add a version to the cached list of its law."""
    row = upstream.versions[mst]
    api_client.record_law_history(row.name, [{
        "법령일련번호": mst, "법령명한글": row.name, "제개정구분명": "일부개정", "법령구분": "법률",
        "공포번호": row.number, "공포일자": row.day, "시행일자": row.day}])


def commits(repo):
    """Return the published MSTs, oldest first."""
    log = subprocess.run(["git", "-C", str(repo), "log", "--reverse", "--format=%B"],
                         check=True, capture_output=True, text=True).stdout
    return [line.split(":", 1)[1].strip() for line in log.splitlines() if line.startswith("법령MST:")]


def run(**kwargs):
    return update_mod.update(backfill_missing_from_cache=True, compare_current=True, **kwargs)


def run_incomplete(**kwargs):
    """Run an update that publishes the other laws and then fails (#215)."""
    with pytest.raises(update_mod.IncompleteUpdate):
        run(**kwargs)


def files(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_missed_versions_are_published_in_order_once(repo, upstream, tmp_path, caplog):
    """Criteria 1, 2, 3 and 6, on two days and with the audit of the scheduled workflow."""
    upstream.add("50", "20230101")          # older versions that Git does not have
    upstream.add("90", "20240101")
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")         # between the published and the current version
    upstream.add("300", "20250101", current=True)
    upstream.add("310", "20250101")         # versions after the current one
    upstream.add("400", "20260101")
    upstream.add("700", "20240301", name="새법", identity="009999")
    upstream.add("800", "20240701", name="새법", identity="009999", current=True)
    publish(repo, upstream, "100")
    caplog.set_level(logging.INFO)

    assert run() == 4
    assert commits(repo) == ["100", "700", "200", "800", "300"]
    assert not ledger_path(repo).exists()
    assert "Unpublished current laws: 0" in caplog.text

    # A later cache fetch gets the detail of every listed version. No listed version may stay unpublished.
    for name in cache.list_cached_history_names():
        for entry in cache.get_history(name):
            assert set(entry) == {"법령일련번호", "법령명한글", "제개정구분명", "법령구분", "공포번호", "공포일자", "시행일자"}
            api_client.get_law_detail(entry["법령일련번호"])
    report = audit_history_vs_git.audit()
    assert not report.missing_in_git_with_valid_detail and not report.git_msts_missing_from_history

    upstream.requests.clear()
    assert run() == 0
    assert commits(repo) == ["100", "700", "200", "800", "300"]
    assert not ledger_path(repo).exists()
    assert [kind for kind, _ in upstream.requests] == ["window", "current"]


def test_default_update_does_not_compare(repo, upstream):
    upstream.add("100", "20240101")
    upstream.add("300", "20250101", current=True)
    publish(repo, upstream, "100")
    assert update_mod.update() == 0
    assert update_mod.update(compare_current=True, law_type_filter="법률") == 0
    assert ("current", "1") not in upstream.requests


def test_empty_repository_is_not_compared(repo, upstream, caplog):
    """The first build is the work of laws.import_laws. The search window still publishes."""
    upstream.add("100", "20240101", current=True)
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    assert run() == 1
    assert commits(repo) == ["700"]
    assert "the repository has no published law" in caplog.text
    assert not [request for request in upstream.requests if request[0] == "current"]


@pytest.mark.parametrize("fault", ["middle_detail", "current_detail", "empty_list", "current_not_listed"])
@pytest.mark.parametrize("day", ["20250101", RECENT])
def test_unavailable_version_holds_the_law(repo, upstream, caplog, fault, day):
    """Hold the current version, also when the search window or the cache gives it (criterion 2)."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", day, current=True)
    upstream.add("700", "20240701", name="새법", identity="009999", current=True)
    publish(repo, upstream, "100")
    if fault != "current_detail":
        # The cached list and detail make the current version a candidate of the cache backfill.
        api_client.get_law_detail("300")
        list_in_cache(upstream, "300")
    if fault == "middle_detail":
        upstream.broken.add("200")
    elif fault == "current_detail":
        upstream.broken.add("300")
    elif fault == "empty_list":
        upstream.empty_lists.add("민법")
    else:
        upstream.lost_rows.add("300")

    caplog.set_level(logging.INFO)
    run_incomplete()
    assert commits(repo) == ["100", "700"]
    assert "Unpublished current law MST=300" in caplog.text
    assert not ledger_path(repo).exists()

    upstream.broken.clear(), upstream.empty_lists.clear(), upstream.lost_rows.clear()
    assert run() == 2
    assert commits(repo) == ["100", "700", "200", "300"]


def test_held_version_of_the_search_window_stays_out_of_the_cache(repo, upstream):
    """The next cache backfill must not publish a held version. A law without a hold still fills the cache."""
    upstream.add("100", "20240101")
    upstream.add("200", RECENT)
    upstream.add("300", RECENT, current=True)
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    upstream.add("710", RECENT, name="새법", identity="009999")  # not in force yet, so not in the comparison
    publish(repo, upstream, "100")
    publish(repo, upstream, "700")
    upstream.broken.add("200")
    run_incomplete()
    assert commits(repo) == ["100", "700", "710"]
    assert cache.get_detail("710") == upstream.detail("710")
    # Later the window has ended and the current list is damaged, so nothing holds the law.
    upstream.damage = DAMAGES["short"]
    with pytest.raises(current_list.CurrentListError):
        run(days=1)
    assert commits(repo) == ["100", "700", "710"]


@pytest.mark.parametrize("days", [("20240601", "20250101"), (RECENT, RECENT)])
@pytest.mark.parametrize("listed", [False, True])
def test_publication_failure_holds_newer_versions(repo, upstream, monkeypatch, days, listed):
    """A version that fails after the comparison must not let the current version pass.

    With the recent dates the refresh of the version list gives version 200, and its row has no 법령ID.
    When the cached list already has the current version, its detail alone would start the cache backfill.
    """
    upstream.add("100", "20240101")
    upstream.add("200", days[0])
    upstream.add("300", days[1], current=True)
    publish(repo, upstream, "100")
    if listed:
        list_in_cache(upstream, "300")
    original = update_mod.get_law_detail
    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst, **kwargs: (
        (_ for _ in ()).throw(RuntimeError("late failure")) if mst == "200" else original(mst, **kwargs)))
    run_incomplete()
    assert commits(repo) == ["100"]
    if days[0] != RECENT:
        # On the next day the list is damaged. The cache backfill must not publish the current version alone.
        upstream.damage = DAMAGES["short"]
        with pytest.raises(current_list.CurrentListError):
            run()
        assert commits(repo) == ["100"]
        upstream.damage = None
    monkeypatch.setattr(update_mod, "get_law_detail", original)
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]


def test_publication_uses_the_compared_detail(repo, upstream, monkeypatch):
    """Upstream can give a damaged answer after the comparison."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    publish(repo, upstream, "100")
    original = current_list.compare

    def compare(rows):
        result = original(rows)
        upstream.answers["200"] = b"<Law>temporary message</Law>"
        return result

    monkeypatch.setattr(current_list, "compare", compare)
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]
    assert cache.get_detail("200") == upstream.detail("200")


@pytest.mark.parametrize("known", ["200", "300"])
def test_known_detail_failure_does_not_hold(repo, upstream, monkeypatch, known):
    """The allowlist has details that upstream never gives. The other versions must not wait for them."""
    monkeypatch.setattr(current_list.detail_failure_allowlist, "accepted_entry",
                        lambda mst, error: {} if mst == known else None)
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    upstream.broken.add(known)
    publish(repo, upstream, "100")
    assert run() == 1
    assert commits(repo) == ["100", "300" if known == "200" else "200"]


@pytest.mark.parametrize("answer, expected", [
    ("<Law>일치하는 법령이 없습니다.  법령명을 확인하여 주십시오.</Law>", ["100", "300"]),
    ("<Law>temporary message</Law>", ["100"]),
])
def test_version_that_upstream_does_not_have(repo, upstream, caplog, answer, expected):
    """A clear "no such law" answer is the same each day, so it must not hold the law. A damaged answer must."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    upstream.answers["200"] = answer.encode()
    publish(repo, upstream, "100")
    run() if len(expected) == 2 else run_incomplete()
    assert commits(repo) == expected
    assert "MST 200" in caplog.text


@pytest.mark.parametrize("prepare", [False, True])
def test_answer_without_a_law_is_requested_again(repo, upstream, monkeypatch, prepare):
    """A notice that the version check of the search window gets must not hold the law on later days (#205)."""
    prepared = []
    monkeypatch.setattr(update_mod, "configure_preparation_rendering", lambda **kwargs: None)
    monkeypatch.setattr(update_mod, "prepare_attachments", lambda corpus, ids, *args: prepared.extend(ids) or {})
    options = {"attachment_preparation": update_mod.PreparationOptions()} if prepare else {}
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", RECENT, current=True)
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    upstream.answers["200"] = NO_LAW
    publish(repo, upstream, "100")
    run_incomplete(**options)
    assert commits(repo) == ["100", "700"] and cache.get_detail("200") is None
    upstream.answers.clear()
    assert run(**options) == 2
    assert commits(repo) == ["100", "700", "200", "300"]
    assert prepared == (["700", "200", "300"] if prepare else [])


def test_answer_without_a_law_on_a_day_with_a_hold(repo, upstream):
    """The publication step also fills the cache when a law is held."""
    upstream.add("100", "20240101")
    upstream.add("200", RECENT)
    upstream.add("300", RECENT, current=True)
    upstream.add("700", RECENT, name="새법", identity="009999", current=True)
    upstream.add("710", RECENT, name="새법", identity="009999")
    publish(repo, upstream, "100")
    publish(repo, upstream, "700")
    upstream.broken.add("200")
    upstream.answers["710"] = NO_LAW
    run_incomplete()
    assert cache.get_detail("710") is None


def test_no_result_answer_does_not_hold_a_later_version(repo, upstream):
    """The search row of version 200 has the 법령ID. The version list adds 300, which is not in force yet."""
    upstream.add("100", "20240101")
    upstream.add("200", RECENT, current=True)
    upstream.add("300", RECENT)
    upstream.answers["200"] = "<Law>일치하는 법령이 없습니다.</Law>".encode()
    publish(repo, upstream, "100")
    assert run() == 1
    assert commits(repo) == ["100", "300"] and cache.get_detail("200") is None
    assert not failures.get_failed_msts()
    assert not ledger_path(repo).exists()


def test_empty_body_does_not_hold(repo, upstream, monkeypatch):
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    publish(repo, upstream, "100")
    original = update_mod.law_to_markdown
    monkeypatch.setattr(update_mod, "law_to_markdown", lambda detail: (
        (_ for _ in ()).throw(ValueError("empty_body")) if detail["metadata"]["법령MST"] == "200" else original(detail)))
    run_incomplete()
    assert commits(repo) == ["100", "300"]


@pytest.mark.parametrize("state", ["listed", "{", "[null]", '{"a": 1}', '[{"법령일련번호": "200"}]'])
def test_cached_list_of_the_law(repo, upstream, state):
    """Use a cached version that the response omits. A damaged cache file holds only its law."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    upstream.add("700", "20240701", name="새법", identity="009999", current=True)
    publish(repo, upstream, "100")
    if state == "listed":
        api_client.record_law_history("민법", api_client.fetch_law_history("민법"))
        upstream.lost_rows.add("200")
        assert update_mod.update(compare_current=True) == 3
        assert commits(repo) == ["100", "200", "700", "300"]
    else:
        cache.history_path_for("민법").write_text(state, encoding="utf-8")
        with pytest.raises(update_mod.IncompleteUpdate, match="held=1"):
            update_mod.update(compare_current=True)
        assert commits(repo) == ["100", "700"]


def test_different_identity_in_the_detail_holds_the_law(repo, upstream, caplog):
    """The cache backfill also gives version 300, and the publication uses the 법령ID of the detail."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    upstream.listed_ids["300"] = "777777"
    publish(repo, upstream, "100")
    api_client.get_law_detail("300")
    list_in_cache(upstream, "300")
    run_incomplete()
    assert commits(repo) == ["100"]
    assert "Unpublished current law MST=300 law_id=777777 민법: the detail of MST 300 has 법령ID 001234" in caplog.text
    upstream.listed_ids.clear()
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]


@pytest.mark.parametrize("fault", ["200", "300", "undated 200", "undated 300", "unnumbered 300"])
def test_missing_order_fields_on_the_same_day(repo, upstream, fault):
    """Fill an empty number of the detail from the list, and an empty date of the list from the detail."""
    upstream.add("100", "20241231")
    upstream.add("200", "20250101", number="20")
    upstream.add("300", "20250101", number="30", current=True)
    if " " in fault:
        field, mst = fault.split()
        getattr(upstream, field).add(mst)
    else:
        upstream.answers[fault] = upstream.detail(fault, number="")
    publish(repo, upstream, "100")
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]


def test_rename_on_the_same_day_keeps_the_number_order(repo, upstream):
    upstream.add("100", "20240101", name="하법")
    upstream.add("200", "20250101", name="하법")
    upstream.add("300", "20250101", name="가법", current=True)
    publish(repo, upstream, "100")
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]
    assert not ledger_path(repo).exists()


def test_older_current_version_is_reported_only(repo, upstream, caplog):
    """Criterion 3: a current version before the published one stays out of the recovery ledger."""
    upstream.add("100", "20240101", current=True)
    upstream.add("300", "20250101")
    # The same date and a lower number are also older.
    upstream.add("500", "20250101", name="새법", identity="009999", number="7", current=True)
    upstream.add("600", "20250101", name="새법", identity="009999", number="8")
    publish(repo, upstream, "300")
    publish(repo, upstream, "600")
    caplog.set_level(logging.INFO)
    assert run() == 0
    assert commits(repo) == ["300", "600"]
    assert not ledger_path(repo).exists()
    assert "Unpublished current laws: 2 (older=2)" in caplog.text
    assert run() == 0


def test_renamed_law_uses_both_version_lists(repo, upstream):
    upstream.add("100", "20240101", name="옛이름법")
    upstream.add("200", "20240601", name="옛이름법")
    upstream.add("300", "20250101", name="새이름법", current=True)
    publish(repo, upstream, "100")
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]
    assert [entry["법령일련번호"] for entry in cache.get_history("옛이름법")] == ["100", "200"]
    assert [entry["법령일련번호"] for entry in cache.get_history("새이름법")] == ["300"]


def test_renamed_version_clears_its_failure(repo, upstream, monkeypatch):
    """The failure ledger must have the title of the version. A different title keeps the entry."""
    upstream.add("100", "20240101", name="옛이름법")
    upstream.add("200", "20240601", name="옛이름법")
    upstream.add("300", "20250101", name="새이름법", current=True)
    publish(repo, upstream, "100")
    original = update_mod.get_law_detail
    monkeypatch.setattr(update_mod, "get_law_detail", lambda mst, **kwargs: (
        (_ for _ in ()).throw(RuntimeError("late failure")) if mst == "200" else original(mst, **kwargs)))
    run_incomplete()
    assert set(failures.get_failed_msts()) == {"200"}
    monkeypatch.setattr(update_mod, "get_law_detail", original)
    assert run() == 2
    assert commits(repo) == ["100", "200", "300"]
    assert not failures.get_failed_msts()


def test_other_law_with_the_same_name_is_ignored(repo, upstream):
    """Criterion 5."""
    upstream.add("100", "20240101")
    upstream.add("200", "20240601", identity="005555")
    upstream.add("300", "20250101", current=True)
    publish(repo, upstream, "100")
    assert run() == 1
    assert commits(repo) == ["100", "300"]
    assert "200" not in [entry["법령일련번호"] for entry in cache.get_history("민법")]


def test_dry_run_changes_nothing(repo, upstream, tmp_path, caplog):
    upstream.add("100", "20240101")
    upstream.add("200", "20240601")
    upstream.add("300", "20250101", current=True)
    publish(repo, upstream, "100")
    before = files(tmp_path)
    caplog.set_level(logging.INFO)
    assert run(dry_run=True) == 0
    assert files(tmp_path) == before
    assert "[DRY-RUN] MST=200" in caplog.text and "[DRY-RUN] MST=300" in caplog.text


def cli(monkeypatch, *options):
    monkeypatch.setattr(sys, "argv", ["laws.update", "--backfill-missing-from-cache", *options])
    update_mod.main()


DAMAGES = {
    "short": lambda page, rows, total: (rows, total + 1),
    "empty": lambda page, rows, total: ([], 0),
    "no_identity": lambda page, rows, total: (
        [SimpleNamespace(**{**vars(rows[0]), "id": ""})] + rows[1:], total),
}


@pytest.mark.parametrize("damage", DAMAGES)
@pytest.mark.parametrize("pending", [False, True])
def test_damaged_list_publishes_the_window_and_then_fails(repo, upstream, monkeypatch, caplog, damage, pending):
    """Criterion 4, through the command line. A recovery entry must not hide the list error."""
    upstream.add("100", "20240101")
    upstream.add("300", "20250101", current=True)
    upstream.add("900", RECENT, name="새법", identity="009999", current=True)
    if pending:
        # The refresh of the version list defers this version, because 300 is already published.
        upstream.add("950", RECENT, name="다른법", identity="008888", current=True)
        upstream.add("940", "20230101", name="다른법", identity="008888")
        publish(repo, upstream, "950")
    publish(repo, upstream, "100")
    upstream.damage = DAMAGES[damage]
    with pytest.raises(RecoveryPending if pending else current_list.CurrentListError) as error:
        cli(monkeypatch)
    assert "Cannot compare the current laws" in caplog.text
    assert "fixture-key" not in caplog.text + str(error.value)
    assert commits(repo)[-1] == "900"
    assert set(json.loads((repo / "metadata.json").read_text())) == {"100", "900"} | ({"950"} if pending else set())
    assert ledger_path(repo).exists() == pending


def test_command_line_compares_by_default(repo, upstream, monkeypatch):
    upstream.add("100", "20240101")
    upstream.add("300", "20250101", current=True)
    publish(repo, upstream, "100")
    cli(monkeypatch, "--no-compare-current")
    assert commits(repo) == ["100"]
    cli(monkeypatch)
    assert commits(repo) == ["100", "300"]


@pytest.mark.parametrize("fault", [None, "repeat", "request", "total"])
def test_list_of_many_pages(upstream, monkeypatch, fault):
    """The full list has more pages than the search window permits."""
    for number in range(1, 5656):
        upstream.versions[str(number)] = SimpleNamespace(
            mst=str(number), day="20240101", name=f"법{number}", id=f"{number:06}", number="1")
    upstream.current = list(upstream.versions)
    first = [upstream.versions[str(number)] for number in range(1, 101)]
    if fault == "repeat":
        upstream.damage = lambda page, rows, total: (first if page == 30 else rows, total)
    elif fault == "total":
        upstream.damage = lambda page, rows, total: (rows, total + (page == 30))
    elif fault == "request":
        monkeypatch.setattr(api_client, "_request", lambda url, params, **kwargs: (
            (_ for _ in ()).throw(RuntimeError("timeout")) if params["page"] == "30" else upstream.request(url, params)))
    if fault is None:
        assert len(current_list.fetch_current_laws()) == 5655
        assert len(upstream.requests) == 57
    else:
        with pytest.raises(current_list.CurrentListError):
            current_list.fetch_current_laws()


def test_published_document_without_the_text_in_force_stays(repo, upstream, monkeypatch):
    """A document from before #235 does not change. Only a new version shows the text in force."""
    note = "[부칙 단서에 따라 2029.12.31까지는 아래의 내용으로 시행됨. < 아 래 > 제1조 지금 글]"

    def with_note(mst):
        tree = ET.fromstring(upstream.detail(mst))
        ET.SubElement(tree.find(".//조문단위"), "조문참고자료").text = note
        return ET.tostring(tree, encoding="utf-8")

    upstream.add("100", RECENT, current=True)
    upstream.answers["100"] = with_note("100")
    with monkeypatch.context() as before:
        before.setattr(converter, "_text_in_force", lambda article: "", raising=False)
        publish(repo, upstream, "100")
    document = repo / "kr/민법/법률.md"
    old = document.read_text(encoding="utf-8")
    assert note not in old

    assert run() == 0
    assert commits(repo) == ["100"] and document.read_text(encoding="utf-8") == old

    upstream.add("200", (date.today() - timedelta(days=1)).strftime("%Y%m%d"), current=True)
    upstream.answers["200"] = with_note("200")
    assert run() == 1
    assert commits(repo) == ["100", "200"] and document.read_text(encoding="utf-8").count(note) == 1
