"""#178: the source puts the API key in the links of a list. The key must not go into a cache file or a manifest."""

import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys

import pytest

from cache.pack import collect_files
from ordinances import cache as ordinance_cache

KEY = "synthetic.key-1"
LINK = f"/DRF/lawService.do?OC={KEY}&target={{}}&MST=1&type=HTML&mobileYn="
CHUNK = 1024 * 1024


@pytest.fixture
def ordinance_list(tmp_path, monkeypatch):
    monkeypatch.setattr(ordinance_cache, "CACHE_DIR", tmp_path / "ordinance")
    monkeypatch.setattr(ordinance_cache, "HISTORY_DIR", tmp_path / "ordinance" / "history")
    monkeypatch.setattr(ordinance_cache, "HISTORY_LIST_PATH", tmp_path / "ordinance" / "ordinance_history_entries.json")
    return ordinance_cache.HISTORY_LIST_PATH


def test_stored_list_has_no_key_and_keeps_the_other_fields(ordinance_list):
    entry = {"자치법규ID": "1", "자치법규명": "가 & 나 ", "자치법규상세링크": LINK.format("ordin"), "순번": 3, "비고": None}
    given = dict(entry)
    ordinance_cache.put_history_entries([given])
    assert given == entry
    assert KEY not in ordinance_list.read_text(encoding="utf-8")
    assert ordinance_cache.get_history_entries() == [
        {**entry, "자치법규상세링크": "/DRF/lawService.do?target=ordin&MST=1&type=HTML&mobileYn="}]


@pytest.mark.parametrize(("link", "stored"), [
    (f"/a.do?OC={KEY}&target=ordin&MST=1", "/a.do?target=ordin&MST=1"),
    (f"/a.do?target=ordin&OC={KEY}&MST=1", "/a.do?target=ordin&MST=1"),
    (f"/a.do?target=ordin&oc={KEY}", "/a.do?target=ordin"),
    (f"/a.do?OC={KEY}", "/a.do"),
    ("/a.do?OC=&target=ordin", "/a.do?target=ordin"),
    (f"/a.do?OC={KEY}&OC={KEY}&MST=1", "/a.do?MST=1"),
    (f"/a.do?target=ordin&OC={KEY}&OC={KEY}", "/a.do?target=ordin"),
    (f"/a.do?OC={KEY}#section", "/a.do#section"),
    (f"/a.do?OC={KEY}&target=ordin#section?OC=1&a", "/a.do?target=ordin#section?OC=1&a"),
    (f"/a.do?OC={KEY}%26a%40b&target=ordin", "/a.do?target=ordin"),
    ("/a.do?DOC=1&OCR=2&target=ordin&&OC", "/a.do?DOC=1&OCR=2&target=ordin&&OC"),
    ("/a.do?", "/a.do?"),
    ("/a.do#section", "/a.do#section"),
    ("", ""),
    (None, None),
])
def test_stored_link_loses_only_the_key_parameter(ordinance_list, link, stored):
    ordinance_cache.put_history_entries([{"자치법규상세링크": link}])
    assert ordinance_cache.get_history_entries() == [{"자치법규상세링크": stored}]


@pytest.mark.parametrize("entry", [
    {"자치법규상세링크": "/a.do?u=b%3FOC%3Dfake.1&target=ordin"},  # The outer parameter must stay.
    {"자치법규명": "표기 예시 ?OC=값 보존"},
])
def test_stored_list_keeps_a_text_that_the_source_does_not_write_as_a_key(ordinance_list, entry):
    ordinance_cache.put_history_entries([entry])
    assert ordinance_cache.get_history_entries() == [entry]


@pytest.mark.parametrize("count", [0, 1, 3])
def test_stored_list_is_the_same_text_as_one_dump(ordinance_list, count):
    entries = [{"자치법규ID": str(number), "자치법규명": '조례 "가"\n', "페이지": number, "없음": None} for number in range(count)]
    ordinance_cache.put_history_entries(entries)
    assert ordinance_list.read_text(encoding="utf-8") == json.dumps(entries, ensure_ascii=False, separators=(",", ":"))


def test_old_list_with_a_key_is_still_read(ordinance_list):
    entries = [{"자치법규ID": "1", "자치법규상세링크": LINK.format("ordin")}]
    ordinance_list.parent.mkdir()
    ordinance_list.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    assert ordinance_cache.get_history_entries() == entries


class Source:
    """Answer the list and the detail requests. Each link of a list has the key."""

    def __init__(self, monkeypatch, module, lists: str, detail: str):
        self.lists, self.detail = lists, detail
        monkeypatch.setattr(module, "_request", self.answer)

    def answer(self, url, params, **kwargs):
        text = self.lists if url.endswith("lawSearch.do") else self.detail
        return type("Response", (), {"content": text.encode(), "text": text})()


def files_with_the_key(root: Path) -> list[str]:
    files = [path for path in root.rglob("*") if path.is_file()]
    assert files
    return [path.name for path in files if KEY.encode() in path.read_bytes()]


def link(target: str) -> str:
    return LINK.format(target).replace("&", "&amp;")


def test_ordinance_collection_stores_no_key(tmp_path, monkeypatch, ordinance_list):
    from ordinances import api_client, fetch_cache

    row = "<자치법규ID>1</자치법규ID><자치법규일련번호>5</자치법규일련번호><자치법규명>가</자치법규명><자치법규종류>조례</자치법규종류>"
    Source(monkeypatch, api_client,
           f"<OrdinSearch><totalCnt>1</totalCnt><page>1</page><law>{row}<자치법규상세링크>{link('ordin')}</자치법규상세링크></law></OrdinSearch>",
           f"<LawService><자치법규기본정보>{row}</자치법규기본정보></LawService>")
    monkeypatch.setattr(sys, "argv", ["ordinances.fetch_cache", "--history", "--skip-quota-check"])
    fetch_cache.main()
    assert ordinance_cache.get_history_entries()[0]["자치법규상세링크"].startswith("/DRF/lawService.do?target=ordin&")
    assert ordinance_cache.get_detail("5", historical=True)
    assert files_with_the_key(tmp_path) == []


def test_rule_collection_stores_no_key(tmp_path, monkeypatch):
    from admrules import api_client, cache, fetch_cache

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "admrule")
    row = ("<행정규칙ID>1</행정규칙ID><행정규칙일련번호>5</행정규칙일련번호><행정규칙명>가</행정규칙명><행정규칙종류>고시</행정규칙종류>"
           "<발령일자>20240101</발령일자><현행연혁구분>현행</현행연혁구분><제개정구분명>제정</제개정구분명>")
    Source(monkeypatch, api_client,
           f"<AdmRulSearch><totalCnt>1</totalCnt><page>1</page><admrul>{row}<행정규칙상세링크>{link('admrul')}</행정규칙상세링크></admrul></AdmRulSearch>",
           f"<AdmRulService>{row}<현행여부>Y</현행여부><조문내용>본문</조문내용></AdmRulService>")
    monkeypatch.setattr(sys, "argv", ["admrules.fetch_cache", "--skip-quota-check"])
    fetch_cache.main()
    assert cache.get_detail("5")
    assert files_with_the_key(tmp_path) == []


def test_precedent_collection_stores_no_key(tmp_path, monkeypatch):
    from precedents import api_client, cache, fetch_cache

    folder = tmp_path / "precedent"
    monkeypatch.setattr(cache, "PREC_CACHE_DIR", folder)
    monkeypatch.setattr(fetch_cache, "PREC_CACHE_DIR", folder)
    monkeypatch.setattr(fetch_cache, "_IDS_PATH", folder / "precedent_ids.json")
    Source(monkeypatch, api_client,
           "<PrecSearch><totalCnt>1</totalCnt><page>1</page><prec><판례일련번호>5</판례일련번호>"
           f"<판례상세링크>{link('prec')}</판례상세링크></prec></PrecSearch>",
           "<PrecService><판례정보일련번호>5</판례정보일련번호></PrecService>")
    monkeypatch.setattr(sys, "argv", ["precedents.fetch_cache"])
    fetch_cache.main()
    assert (folder / "precedent_ids.json").is_file() and cache.get_detail("5")
    assert files_with_the_key(tmp_path) == []


def test_law_history_stores_no_key(tmp_path, monkeypatch):
    from laws import api_client, cache

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "law")
    cells = "".join(f"<td>{text}</td>" for text in ("1", f'<a href="{link("law")}">민법</a>', "법무부", "제정", "법률", "제 471호", "1958.2.22", "1960.1.1"))
    Source(monkeypatch, api_client, f"<table><tr>{cells}</tr></table>", "")
    assert [entry["법령일련번호"] for entry in api_client.get_law_history("민법")] == ["1"]
    assert cache.get_history("민법") and files_with_the_key(tmp_path) == []


def pack(tmp_path: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "cache.pack", "--staging", str(tmp_path / "staging"), "--cache-root", str(tmp_path / "cache"),
         "--manifest", str(tmp_path / "out/manifest.json"), "--markdown", str(tmp_path / "out/manifest.md")],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True,
        env={**os.environ, "WORKSPACE_ROOT": str(tmp_path), "LEGALIZE_KR_REPO": str(tmp_path / "missing")})


URL = f"u?OC={KEY}&target=ordin".encode()
ESCAPED_URL = f"u%253F%254F%2543%253D{KEY}".encode()
WITH_KEY = {
    "list": json.dumps([{"자치법규상세링크": LINK.format("ordin")}], ensure_ascii=False).encode(),
    "last parameter": f'"/a.do?target=ordin&OC={KEY}"'.encode(),
    "lower case": URL.replace(b"OC", b"oc"),
    "XML": b"<a>" + URL.replace(b"u?", b"u?a=1&amp;") + b"</a>",
    "percent": f"u%3FOC%3D{KEY}%26a".encode(),
    "two percent layers": f"u%253FOC%253D{KEY}".encode(),
    "JSON escape": f"u?a=1\\u0026OC\\u003d{KEY}".encode(),
    "script escape": f"u\\x3FOC={KEY}".encode(),
    "script escape in a percent escape": f"u%5Cu003FOC%3D{KEY}".encode(),
    "escaped name": f"u?%4F%43={KEY}&target=ordin".encode(),
    "escaped name in two layers": f"u%253F%254f%2563%253D{KEY}".encode(),
    "value that starts with a deeper escape": f"u%3FOC%3D%2526{KEY}".encode(),
    "half of the name escaped": f"u?O%43={KEY}".encode(),
    "before a chunk without a key": URL + b"x" * CHUNK,
    "NUL": b"<a>\0\0</a>" + URL,
    "after Korean text": "가나다라마바사아자차카타파하?".encode() + URL[2:],
    "after a common text": b"DOC=1 OC= ?OC=*** " + b"x" * 100 + URL,
    "after a common text, in one read": b"DOC=1 OC= ?OC=*** " + URL + b"x" * 200,
    **{f"{before} bytes before the chunk end": b"x" * (CHUNK - before) + URL for before in (0, 1, 2, 3, 4, 5, 6, len(URL) - 1, len(URL), 90)},
    **{f"{before} bytes before the chunk end, with a text after": b"x" * (CHUNK - before) + URL + b"x" * 200 for before in (0, 1, 2, 63, 64, 65, 66, 67, 88, 89, 90)},
    **{f"escaped, {before} bytes before the chunk end": b"x" * (CHUNK - before) + ESCAPED_URL for before in range(0, 18, 2)},
}


@pytest.mark.parametrize("content", WITH_KEY.values(), ids=WITH_KEY)
def test_cache_with_a_key_is_refused(tmp_path, content):
    (tmp_path / "ordinance").mkdir()
    (tmp_path / "ordinance/1.xml").write_bytes(b"<a/>")
    (tmp_path / "ordinance/.list.jsonl").write_bytes(content)
    with pytest.raises(RuntimeError, match=r": 1: ordinance/\.list\.jsonl$") as caught:
        collect_files(tmp_path)
    assert KEY not in str(caught.value)


EMPTY_URL = b"u%253FOC%253D***%2526target"
WITHOUT_KEY = {
    "masked": b"u?OC=***&target=ordin",
    "empty": b"u?OC=&target=ordin",
    "end of the file": b"u?OC=",
    "empty before a fragment": b"u?OC=#section",
    "empty in JSON": b'{"a":"u?OC="}',
    "empty in HTML": b'<a href="u?OC="/>',
    "empty with an escape": b"u%3FOC%3D%26target%3Dordin",
    "masked with an escape": b"u%3FOC%3D***%26target%3Dordin",
    "escaped mask": b"u%3FOC%3D%2A%2A%2A%26target%3Dordin",
    "escaped mask in two layers": b"u%253FOC%253D%252a%252A%252A%2526target",
    "not a URL": b"abc;OC=ordinary",
    "empty before an escape that the search window cuts": b" ".join(
        b"u%253FDOC%253D" + b"x" * size + b"%2526OC%253D%2526b" for size in range(64)),
    **{f"empty with an escape, {before} bytes before the chunk end": b"x" * (CHUNK - before) + EMPTY_URL for before in range(len(EMPTY_URL))},
    "other names": b"u?DOC=1&TOC=2&kordoc=3",
    "common text": "?가 OC=값, [l♥OC='[x, COc=1, TOC=5".encode(),
    "damaged bytes": b"\xff\xfe?OC=abc",
    "masked at the chunk end": b"x" * (CHUNK - 7) + b"u?OC=***&target=ordin",
}


@pytest.mark.parametrize("content", WITHOUT_KEY.values(), ids=WITHOUT_KEY)
def test_cache_without_a_key_is_accepted(tmp_path, content):
    (tmp_path / "1.xml").write_bytes(content)
    files, _ = collect_files(tmp_path)
    assert files == [{"path": "1.xml", "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}]


def test_compressed_bytes_are_accepted(tmp_path):
    source = random.Random(178)
    parts = [source.randbytes(24) + b"?OC=" + source.randbytes(24) for _ in range(5000)]
    (tmp_path / "1.png").write_bytes(b"".join(parts))
    assert len(collect_files(tmp_path)[0]) == 1


def test_refused_cache_gives_no_manifest_and_does_not_show_the_key(tmp_path):
    (tmp_path / "cache").mkdir()
    for number in range(25):
        (tmp_path / "cache" / f"{number:02}.json").write_bytes(URL)
    result = pack(tmp_path)
    assert result.returncode == 1
    assert "files with an API key in a link: 25: 00.json, " in result.stderr and "19.json, ..." in result.stderr
    assert KEY not in result.stdout + result.stderr
    assert not (tmp_path / "out").exists()


def test_accepted_cache_gives_a_manifest(tmp_path):
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache/1.xml").write_bytes(b"u?target=ordin")
    assert pack(tmp_path).returncode == 0
    assert (tmp_path / "out/manifest.json").is_file()
