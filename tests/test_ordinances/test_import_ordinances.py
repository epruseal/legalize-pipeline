"""Tests for ordinances/import_ordinances.py."""

from pathlib import Path

import pytest

from ordinances import import_ordinances
from tests.git_fault import new_repo
from .test_converter import SAMPLE_XML


def test_import_from_cache_writes_markdown(tmp_path, monkeypatch):
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["2000111"])
    monkeypatch.setattr(
        import_ordinances.cache,
        "get_detail",
        lambda ordinance_id, **kwargs: SAMPLE_XML.encode("utf-8"),
    )

    counters = import_ordinances.import_from_cache(tmp_path)

    assert counters["written"] == 1
    assert (tmp_path / "서울특별시/_본청/조례/서울특별시 테스트 조례/본문.md").exists()


def test_import_from_cache_skips_head_scan_when_no_serials_need_import(tmp_path, monkeypatch):
    new_repo(tmp_path)
    monkeypatch.setattr(
        import_ordinances,
        "_current_paths_by_identity",
        lambda repo: (_ for _ in ()).throw(AssertionError("HEAD scan must not run")),
    )

    counters = import_ordinances.import_from_cache(tmp_path, commit=True, serials=[])

    assert counters == {"written": 0, "deleted": 0, "committed": 0, "skipped": 0, "errors": 0}


def test_import_from_cache_commits_in_date_order(tmp_path, monkeypatch):
    new_repo(tmp_path)
    old_xml = SAMPLE_XML.replace("<자치법규ID>2000111</자치법규ID>", "<자치법규ID>200</자치법규ID>").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>2000</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20200101</공포일자>",
    )
    new_xml = SAMPLE_XML.replace("<자치법규ID>2000111</자치법규ID>", "<자치법규ID>100</자치법규ID>").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>1000</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20210101</공포일자>",
    )
    details = {"1000": new_xml.encode("utf-8"), "2000": old_xml.encode("utf-8")}
    commits = []
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["1000", "2000"])
    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda serial, **kwargs: details[serial])
    monkeypatch.setattr(
        import_ordinances,
        "commit_ordinance",
        lambda repo, path, msg, date, ordinance_id, serial, **kwargs: commits.append(serial) or True,
    )

    counters = import_ordinances.import_from_cache(tmp_path, commit=True)

    assert counters["committed"] == 2
    assert commits == ["2000", "1000"]


def test_import_from_cache_removes_stale_path_when_ordinance_name_changes(tmp_path, monkeypatch):
    old_xml = SAMPLE_XML.replace("서울특별시 테스트 조례", "이전 조례").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>1</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20240101</공포일자>",
    )
    new_xml = SAMPLE_XML.replace("서울특별시 테스트 조례", "새 조례").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>2</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20240201</공포일자>",
    )
    details = {"1": old_xml.encode("utf-8"), "2": new_xml.encode("utf-8")}
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["2", "1"])
    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda serial, **kwargs: details[serial])

    counters = import_ordinances.import_from_cache(tmp_path)

    assert counters["written"] == 2
    assert (tmp_path / "서울특별시/_본청/조례/새 조례/본문.md").exists()
    assert not (tmp_path / "서울특별시/_본청/조례/이전 조례/본문.md").exists()


def test_import_from_cache_commits_stale_path_deletion(tmp_path, monkeypatch):
    new_repo(tmp_path)
    old_xml = SAMPLE_XML.replace("서울특별시 테스트 조례", "이전 조례").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>1</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20240101</공포일자>",
    )
    new_xml = SAMPLE_XML.replace("서울특별시 테스트 조례", "새 조례").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>2</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20240201</공포일자>",
    )
    details = {"1": old_xml.encode("utf-8"), "2": new_xml.encode("utf-8")}
    commits, commit = [], import_ordinances.commit_ordinance
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["1", "2"])
    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda serial, **kwargs: details[serial])
    monkeypatch.setattr(
        import_ordinances,
        "commit_ordinance",
        lambda repo, path, *args, **kwargs: commits.append((path, kwargs.get("stale_paths", [])))
        or commit(repo, path, *args, **kwargs),
    )

    counters = import_ordinances.import_from_cache(tmp_path, commit=True)

    assert counters["committed"] == 2
    assert commits[-1] == (
        "서울특별시/_본청/조례/새 조례/본문.md",
        ["서울특별시/_본청/조례/이전 조례/본문.md"],
    )


def test_import_from_cache_deletes_repealed_ordinance_from_head(tmp_path, monkeypatch):
    active_xml = SAMPLE_XML.replace("서울특별시 테스트 조례", "폐지 대상 조례").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>1</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20200101</공포일자>",
    ).replace(
        "<제개정정보>일부개정</제개정정보>",
        "<제개정정보>제정</제개정정보>",
    )
    repeal_xml = SAMPLE_XML.replace("서울특별시 테스트 조례", "폐지 대상 조례").replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>2</자치법규일련번호>",
    ).replace(
        "<공포일자>20210930</공포일자>",
        "<공포일자>20210101</공포일자>",
    ).replace(
        "<제개정정보>일부개정</제개정정보>",
        "<제개정정보>폐지</제개정정보>",
    )
    details = {"1": active_xml.encode("utf-8"), "2": repeal_xml.encode("utf-8")}
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["1", "2"])
    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda serial, **kwargs: details[serial])

    counters = import_ordinances.import_from_cache(tmp_path)

    assert counters["written"] == 1
    assert counters["deleted"] == 1
    assert not (tmp_path / "서울특별시/_본청/조례/폐지 대상 조례/본문.md").exists()


def test_import_from_cache_commits_repeal_without_cached_predecessor(tmp_path, monkeypatch):
    new_repo(tmp_path)
    repeal_xml = SAMPLE_XML.replace(
        "<제개정정보>일부개정</제개정정보>",
        "<제개정정보>폐지</제개정정보>",
    )
    commits = []
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["12345"])
    monkeypatch.setattr(
        import_ordinances.cache,
        "get_detail",
        lambda serial, **kwargs: repeal_xml.encode("utf-8"),
    )
    monkeypatch.setattr(
        import_ordinances,
        "commit_ordinance_deletion",
        lambda repo, path, msg, date, serial, **kwargs: commits.append((path, serial)) or True,
    )

    counters = import_ordinances.import_from_cache(tmp_path, commit=True)

    assert counters["deleted"] == 0
    assert counters["committed"] == 1
    assert commits == [([], "12345")]


def test_import_from_cache_deduplicates_legacy_id_and_history_serial(tmp_path, monkeypatch):
    raw = SAMPLE_XML.encode("utf-8")
    monkeypatch.setattr(
        import_ordinances.cache,
        "list_cached_ids",
        lambda: ["2000111", "history/12345"],
    )
    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda cache_key, **kwargs: raw)

    counters = import_ordinances.import_from_cache(tmp_path)

    assert counters["written"] == 1


def test_import_from_cache_assigns_collision_paths_in_serial_order(tmp_path, monkeypatch):
    first = SAMPLE_XML.replace(
        "<자치법규ID>2000111</자치법규ID>",
        "<자치법규ID>1</자치법규ID>",
    ).replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>1</자치법규일련번호>",
    ).replace("<공포번호>7825</공포번호>", "<공포번호>101</공포번호>")
    second = SAMPLE_XML.replace(
        "<자치법규ID>2000111</자치법규ID>",
        "<자치법규ID>2</자치법규ID>",
    ).replace(
        "<자치법규일련번호>12345</자치법규일련번호>",
        "<자치법규일련번호>2</자치법규일련번호>",
    ).replace("<공포번호>7825</공포번호>", "<공포번호>102</공포번호>")
    details = {"1": first.encode(), "2": second.encode()}
    monkeypatch.setattr(import_ordinances.cache, "list_cached_ids", lambda: ["2", "1"])
    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda serial, **kwargs: details[serial])

    counters = import_ordinances.import_from_cache(tmp_path)

    clean_path = tmp_path / "서울특별시/_본청/조례/서울특별시 테스트 조례/본문.md"
    collision_path = tmp_path / "서울특별시/_본청/조례/서울특별시 테스트 조례_102/본문.md"
    assert counters["written"] == 2
    assert "자치법규ID: '1'" in clean_path.read_text(encoding="utf-8")
    assert "자치법규ID: '2'" in collision_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("serial_tag", [
    "<자치법규일련번호>99999</자치법규일련번호>",
    "<자치법규일련번호/>",
    "",
])
def test_history_key_mismatch_rejects_revision_and_keeps_valid_sibling(tmp_path, monkeypatch, selected, serial_tag):
    from ordinances import cache

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cache, "HISTORY_DIR", tmp_path / "cache/history")
    bad = SAMPLE_XML.replace("<자치법규일련번호>12345</자치법규일련번호>", serial_tag)
    cache.put_detail("12345", bad.encode(), historical=True)
    good = SAMPLE_XML.replace("12345", "12346").replace("2000111", "2000112")
    cache.put_detail("12346", good.encode(), historical=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    sentinel = repo / "published.md"
    sentinel.write_text("Existing publication")

    counters = import_ordinances.import_from_cache(
        repo, serials=["12346", "12345"] if selected else None,
    )

    assert counters["errors"] == 1
    assert counters["written"] == 1
    assert counters["committed"] == 0
    assert sentinel.read_text() == "Existing publication"
    publications = list(repo.rglob("본문.md"))
    assert len(publications) == 1
    assert "자치법규일련번호: '12346'" in publications[0].read_text()


def test_import_body_lifetimes_and_publication(tmp_path, monkeypatch):
    def tracked(base):
        class Body(base):
            live = peak = 0

            def __new__(cls, value):
                obj = super().__new__(cls, value)
                cls.live += 1
                cls.peak = max(cls.live, cls.peak)
                return obj

            def __del__(self):
                type(self).live -= 1

        return Body

    Raw, Markdown, Source = tracked(bytes), tracked(str), tracked(str)
    rendered = []
    published = []

    def detail(key, *, historical):
        assert historical
        xml = SAMPLE_XML.replace("12345", key).replace("2000111", key)
        if int(key) % 2:
            xml = xml.replace("일부개정", "폐지")
        return Raw(xml.encode())

    parse = import_ordinances.parse_ordinance_xml

    def parse_with_errors(raw):
        result = parse(raw)
        result["source_errors"] = ["test"]
        return result

    def render(raw, *, use_registry):
        assert use_registry
        key = parse(raw)["metadata"]["자치법규일련번호"]
        rendered.append(key)
        return f"{key}.md", Markdown(f"본문\r\n{key}\n")

    def commit(repo, path, msg, date, identity, serial, **kwargs):
        assert (repo / path).read_bytes() == f"본문\r\n{serial}\n".encode()
        published.append(serial)
        return True

    def delete(repo, path, msg, date, serial, **kwargs):
        assert kwargs["preserve_message"] and msg.endswith(f"\n\n원문\r\n{serial}")
        published.append(serial)
        return True

    monkeypatch.setattr(import_ordinances.cache, "get_detail", detail)
    monkeypatch.setattr(import_ordinances, "parse_ordinance_xml", parse_with_errors)
    monkeypatch.setattr(
        import_ordinances,
        "source_fields_to_markdown",
        lambda d: Source("원문\r\n" + d["metadata"]["자치법규일련번호"]),
    )
    monkeypatch.setattr(import_ordinances, "xml_to_markdown", render)
    monkeypatch.setattr(import_ordinances, "commit_ordinance", commit)
    monkeypatch.setattr(import_ordinances, "commit_ordinance_deletion", delete)
    peaks = []
    for size in (12, 48):
        rendered.clear()
        published.clear()
        Raw.peak = Markdown.peak = Source.peak = 0
        keys = [str(n) for n in range(1, size + 1)]
        counters = import_ordinances.import_from_cache(new_repo(tmp_path / str(size)), commit=True, serials=keys[::-1])
        assert counters == dict(written=size // 2, committed=size, deleted=0, skipped=0, errors=0)
        assert rendered == sorted(keys)
        assert published == keys
        peaks.append((Raw.peak, Markdown.peak, Source.peak))
        print(size, peaks[-1])
    assert peaks[0] == peaks[1]


@pytest.mark.parametrize("stage", ["write", "read", "source", "attachment"])
def test_staging_failure_keeps_old_path(tmp_path, monkeypatch, stage):
    repo = new_repo(tmp_path / "repo")
    old = repo / "본문.md"
    original = "---\n자치법규ID: 2000111\n---\n기존".encode()
    old.write_bytes(original)
    xml = SAMPLE_XML
    if stage == "source":
        xml = xml.replace("일부개정", "폐지").replace("</자치법규>", SAMPLE_XML[SAMPLE_XML.index("<조문단위>") :])
    monkeypatch.setattr(
        import_ordinances.cache, "get_detail", lambda key, **kw: xml.replace("12345", key).encode()
    )
    read = Path.read_bytes
    write = Path.write_bytes
    render = import_ordinances.xml_to_markdown

    def fail_write(path, data):
        if stage == "write" and path.parent.name.startswith(".ordinance-import-"):
            raise OSError("staging")
        return write(path, data)

    def fail_read(path):
        data = read(path)
        if path.parent.name.startswith(".ordinance-import-"):
            if (stage == "read" and data.startswith(b"---")) or (stage == "source" and path.suffix == ".source"):
                raise OSError("staging")
        return data

    def fail_render(raw, **kwargs):
        if stage == "attachment" and "<자치법규일련번호>2<" in raw.decode():
            raise import_ordinances.AttachmentCacheError("staging")
        return render(raw, **kwargs)

    monkeypatch.setattr(Path, "write_bytes", fail_write)
    monkeypatch.setattr(Path, "read_bytes", fail_read)
    monkeypatch.setattr(import_ordinances, "xml_to_markdown", fail_render)
    with pytest.raises(
        import_ordinances.AttachmentCacheError if stage == "attachment" else OSError, match="staging"
    ):
        import_ordinances.import_from_cache(repo, serials=["1", "2"], commit=True)
    assert sorted(repo.iterdir()) == [repo / ".git", old]
    assert old.read_bytes() == original
    assert list(tmp_path.iterdir()) == [repo]


def test_import_continues_after_record_errors(tmp_path, monkeypatch):
    def detail(key, **kwargs):
        return SAMPLE_XML.replace("12345", key).encode()

    parse = import_ordinances.parse_ordinance_xml

    def parse_one(raw):
        if "<자치법규일련번호>1<" in raw.decode():
            raise import_ordinances.UnsupportedOrdinanceType("test")
        return parse(raw)

    def render(raw, **kwargs):
        key = parse(raw)["metadata"]["자치법규일련번호"]
        if key == "2":
            raise ValueError("render")
        return key, "본문"

    write = import_ordinances.atomic_write_text

    def publish(path, body):
        if path.name == "3":
            raise OSError("publish")
        write(path, body)

    monkeypatch.setattr(import_ordinances.cache, "get_detail", detail)
    monkeypatch.setattr(import_ordinances, "parse_ordinance_xml", parse_one)
    monkeypatch.setattr(import_ordinances, "xml_to_markdown", render)
    monkeypatch.setattr(import_ordinances, "atomic_write_text", publish)
    counts = import_ordinances.import_from_cache(tmp_path, serials=list("1234"))
    assert counts == dict(written=1, deleted=0, committed=0, skipped=1, errors=2)
    assert (tmp_path / "4").read_bytes() == "본문".encode()


def test_equal_priority_replacement_drops_previous_source(tmp_path, monkeypatch):
    clean = SAMPLE_XML.replace("일부개정", "폐지")
    damaged = clean.replace("</자치법규>", clean[clean.index("<조문단위>") :])
    records = iter([damaged.encode(), clean.encode()])
    messages = []

    def delete(repo, path, msg, date, serial, **kwargs):
        messages.append((msg, kwargs["preserve_message"]))
        return True

    monkeypatch.setattr(import_ordinances.cache, "get_detail", lambda key, **kw: next(records))
    monkeypatch.setattr(import_ordinances, "commit_ordinance_deletion", delete)
    repo = new_repo(tmp_path / "repo")
    counts = import_ordinances.import_from_cache(repo, serials=["12345", "12345"], commit=True)
    assert counts["committed"] == 1
    meta = import_ordinances.parse_ordinance_xml(clean)["metadata"]
    assert messages == [(import_ordinances.build_commit_msg(meta), False)]
    assert list(tmp_path.iterdir()) == [repo]
