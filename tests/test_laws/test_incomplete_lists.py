"""Process the received laws of an incomplete list, then fail the run (#212). Upstream is fake and the Git repository is real."""

import json
import logging
import sys
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from laws import api_client, cache, current_list, fetch_cache, import_laws, update
from tests.test_laws.test_current_list import DAMAGES, RECENT, commits, publish, repo, upstream  # noqa: F401


def short(root):
    root.find("totalCnt").text = str(int(root.find("totalCnt").text) + 1)


def no_serial(root):
    root.findall("law")[-1].find("법령일련번호").text = ""


def empty(root):
    for law in root.findall("law"):
        root.remove(law)
    root.find("totalCnt").text = "0"


def damage(monkeypatch, upstream, kind, change):  # noqa: F811
    """Change each page of one kind of list: the date search (window) or the full list (current)."""
    def request(url, params, **kwargs):
        response = upstream.request(url, params, **kwargs)
        if change and upstream.requests[-1][0] == kind:
            root = ET.fromstring(response.content)
            change(root)
            response = SimpleNamespace(content=ET.tostring(root, encoding="utf-8"))
        return response
    monkeypatch.setattr(api_client, "_request", request)


@pytest.mark.parametrize("compare", [None, "good", "damaged"])
@pytest.mark.parametrize("change", [None, short, no_serial])
def test_update_publishes_the_received_laws_and_then_fails(repo, upstream, monkeypatch, caplog, change, compare):  # noqa: F811
    upstream.add("100", "20240101", current=True)
    upstream.add("700", RECENT, name="가법", identity="007777", current=True)
    upstream.add("900", RECENT, name="나법", identity="009999", current=True)
    publish(repo, upstream, "100")
    damage(monkeypatch, upstream, "window", change)
    if compare == "damaged":
        upstream.damage = DAMAGES["short"]
    monkeypatch.setattr(sys, "argv", ["laws.update", *(["--no-compare-current"] if compare is None else [])])
    if change or compare == "damaged":
        with pytest.raises(current_list.LawListError, match="date search is incomplete" if change else "current law list"):
            update.main()
    else:
        update.main()
    published = {"100", "700"} if change is no_serial and compare != "good" else {"100", "700", "900"}
    assert set(commits(repo)) == published
    assert set(json.loads((repo / "metadata.json").read_text())) == published
    assert ("Cannot compare the current laws" in caplog.text) == (compare == "damaged")


@pytest.mark.parametrize("module", [update, fetch_cache])
def test_empty_page_does_not_end_the_search(repo, upstream, monkeypatch, module):  # noqa: F811
    upstream.add("100", "20240101", current=True)
    upstream.add("700", RECENT, name="가법", identity="007777", current=True)
    publish(repo, upstream, "100")
    monkeypatch.setattr(module, "search_laws", lambda page, **kwargs: {
        **api_client.search_laws(page=1, **kwargs), "totalCnt": 101, **({"laws": []} if page == 1 else {})})
    if module is fetch_cache:
        laws, complete = fetch_cache.fetch_all_msts()
        assert {law["법령일련번호"] for law in laws} == {"100", "700"} and not complete
    else:
        monkeypatch.setattr(sys, "argv", ["laws.update", "--no-compare-current"])
        with pytest.raises(current_list.LawListError, match="totalCnt=101"):
            update.main()
        assert commits(repo) == ["100", "700"]


@pytest.mark.parametrize("options", [["--skip-history"], []])
@pytest.mark.parametrize("change", [None, short, no_serial, empty])
def test_fetch_cache_stores_the_received_laws_and_then_fails(repo, upstream, monkeypatch, caplog, change, options):  # noqa: F811
    upstream.add("700", RECENT, name="가법", identity="007777", current=True)
    upstream.add("900", RECENT, name="나법", identity="009999", current=True)
    damage(monkeypatch, upstream, "current", change)
    monkeypatch.setattr(sys, "argv", ["laws.fetch_cache", "--workers", "1", *options])
    if change:
        with pytest.raises(SystemExit, match="law detail fetch failed: errors=1"):
            fetch_cache.main()
        assert "The law list is incomplete: totalCnt=" in caplog.text
    else:
        fetch_cache.main()
    assert cache.get_detail("700") is None if change is empty else cache.get_detail("700")
    if change in (None, short):
        assert cache.get_detail("900")


@pytest.mark.parametrize("change", [None, short, no_serial, empty])
def test_import_stops_before_the_first_law(repo, upstream, monkeypatch, caplog, change):  # noqa: F811
    upstream.add("700", "20240101", name="가법", identity="007777", current=True)
    upstream.add("900", "20240102", name="나법", identity="009999", current=True)
    damage(monkeypatch, upstream, "current", change)
    monkeypatch.setattr(import_laws, "LAW_API_KEY", "fixture")
    monkeypatch.setattr(sys, "argv", ["laws.import_laws"])
    caplog.set_level(logging.INFO)
    if change:
        with pytest.raises(RuntimeError, match="nothing is imported"):
            import_laws.main()
        assert [kind for kind, _ in upstream.requests] == ["current"] and not (repo / "kr").exists()
    else:
        import_laws.main()
        assert commits(repo) == ["700", "900"]
