"""The daily updates publish documents that have recorded attachment failures (#188)."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from core import attachments
from core.counter import Counter
from tests.test_core.test_compiler_integration import compiler_binary, git, isolate_laws
from tests.test_core.test_enforcement_attachments import law, rule

GOOD, UNSUPPORTED, MISSING, PAGE = "1001", "1002", "1003", "1004"
KEYS = [GOOD, UNSUPPORTED, MISSING, PAGE, None]  # None gives a link error.


def ordinance(serial, name, keys):
    units = "".join(
        f"<별표단위><별표번호>{number:04d}</별표번호><별표구분>별표</별표구분><별표제목>표 {number}</별표제목>"
        f"<별표첨부파일명>{attachments.download_url(key) if key else 'https://example.invalid/x'}</별표첨부파일명></별표단위>"
        for number, key in enumerate(keys, 1))
    return (f"<자치법규><자치법규ID>{serial}</자치법규ID><자치법규일련번호>{serial}</자치법규일련번호>"
            f"<자치법규명>{name}</자치법규명><자치법규종류>조례</자치법규종류><지자체기관명>서울특별시</지자체기관명>"
            f"<공포일자>20210930</공포일자><공포번호>{serial}</공포번호><시행일자>20210930</시행일자>"
            f"<조문단위><조문번호>1</조문번호><조문제목>목적</조문제목><조문내용>제1조(목적) 시험.</조문내용></조문단위>"
            f"<별표>{units}</별표></자치법규>").encode()


@pytest.fixture(params=["laws", "admrules", "ordinances"])
def daily(request, tmp_path, monkeypatch, attachment_store):
    """One update command over two documents: one with failing attachments, one without."""
    corpus = request.param
    monkeypatch.setattr(attachments, "DEFAULT_DELAY", 0)
    repo, cache = tmp_path / "repo", tmp_path / "cache"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "commit", "-q", "--allow-empty", "-m", "initial")
    cache.mkdir()
    options = attachments.PreparationOptions()
    if corpus == "laws":
        update, _, _ = isolate_laws(monkeypatch, tmp_path, repo, cache)
        (cache / "detail").mkdir()
        (cache / "detail/501.xml").write_bytes(law("000001", "가법", "501", "20200101", "20200201", "본문", KEYS))
        (cache / "detail/601.xml").write_bytes(law("000002", "나법", "601", "20200115", "20200301", "본문", [GOOD]))
        rows = [{"법령일련번호": "501", "법령명한글": "가법", "공포일자": "20200101"},
                {"법령일련번호": "601", "법령명한글": "나법", "공포일자": "20200115"}]
        monkeypatch.setattr(update, "search_laws", lambda **kw: {"laws": rows, "totalCnt": 2})

        def run():
            return update.update(augment_history=False, attachment_preparation=options)
    elif corpus == "admrules":
        from admrules import api_client
        from admrules import cache as storage
        from admrules import update
        details = {}
        monkeypatch.setattr(storage, "CACHE_DIR", cache)
        monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(content=details[params["ID"]]))
        details["501"] = rule("R1", "501", "가 지침", "20200101", "20200201", "본문", KEYS)
        details["601"] = rule("R2", "601", "나 지침", "20200115", "20200301", "본문", [GOOD])
        for serial, raw in details.items():
            (cache / f"{serial}.xml").write_bytes(raw)
        rows = [{"행정규칙ID": identity, "행정규칙일련번호": serial, "현행연혁구분": "현행", "제개정구분명": "일부개정"}
                for identity, serial in (("R1", "501"), ("R2", "601"))]
        monkeypatch.setattr(update, "fetch_all_current", lambda **kw: rows)
        monkeypatch.setattr(update, "fetch_details", lambda *args, **kw: Counter())

        def run():
            stats = update.run(repo=repo, commit=True, attachment_preparation=options)
            assert stats["errors"] == 0
            return stats["committed"]
    else:
        from ordinances import cache as storage
        from ordinances import update
        monkeypatch.setattr(storage, "CACHE_DIR", cache)
        monkeypatch.setattr(storage, "HISTORY_DIR", cache / "history")
        monkeypatch.setattr(update.deferred_revisions, "load_entries", lambda: {})
        storage.put_detail("501", ordinance("501", "가 조례", KEYS), historical=True)
        storage.put_detail("601", ordinance("601", "나 조례", [GOOD]), historical=True)
        rows = [{"자치법규ID": serial, "자치법규일련번호": serial, "자치법규명": name, "공포일자": "20210930"}
                for serial, name in (("501", "가 조례"), ("601", "나 조례"))]
        monkeypatch.setattr(update, "fetch_all_current",
                        lambda *args, keep=None, **kw: ([row for row in rows if keep is None or keep(row)], True))
        monkeypatch.setattr(update, "fetch_history_for_entries", lambda *args, **kwargs: (rows, set()))
        monkeypatch.setattr(update, "fetch_details", lambda *args, **kw: Counter())

        def run():
            stats = update.run(repo=repo, commit=True, attachment_preparation=options)
            assert stats["errors"] == stats["missing"] == 0
            return stats["committed"]

    source = {"requests": [], "reasons": {MISSING: "http_404", PAGE: "html_error"}}

    def download(self, url):
        key = attachments.link_key(url)
        source["requests"].append(key)
        if key in source["reasons"]:
            return attachments.FetchResult("failed", 3, reason=source["reasons"][key])
        return attachments.FetchResult("ok", 1, b"%PDF " + key.encode(), "pdf")

    def convert(kordoc, path, *args):
        return ("failed", "unsupported_format") if UNSUPPORTED.encode() in path.read_bytes() else ("ok", "변환 본문\n")

    monkeypatch.setattr(attachments.Fetcher, "download", download)
    monkeypatch.setattr(attachments, "kordoc_version", lambda executable: "test")
    monkeypatch.setattr(attachments, "_run_kordoc", convert)
    return corpus, repo, cache, source, run


def bodies(repo, revision="HEAD"):
    names = git(repo, "ls-tree", "-r", "-z", "--name-only", revision).decode().split("\0")
    return {name: git(repo, "show", f"{revision}:{name}").decode() for name in names if name.endswith(".md")}


def test_documents_with_recorded_failures_are_published(daily, caplog):
    corpus, repo, _, source, run = daily
    caplog.set_level("INFO")
    assert run() == 2
    published = bodies(repo)
    text = "\n".join(published.values()).replace("'", "")
    for state in ("변환실패사유: unsupported_format", "원문실패사유: http_404", "원문실패사유: html_error", "원문상태: 링크오류"):
        assert text.count(state) == 1
    assert text.count("변환상태: 변환됨") == 2 and "미수집" not in text and "미변환" not in text
    assert (f"{corpus} attachment failures in the selected documents: 4 (링크오류=1, 변환실패:unsupported_format=1, "
            "수집실패:html_error=1, 수집실패:http_404=1), without a link: 0") in caplog.messages
    # The next run with the same cache sends no request and makes no commit.
    head = git(repo, "rev-parse", "HEAD")
    source["requests"].clear()
    assert run() == 0
    assert source["requests"] == [] and git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("daily", ["laws", "admrules"], indirect=True)  # The gate supplies no ordinance compiler.
def test_failure_states_equal_the_compiler_output(daily, tmp_path, attachment_store):
    corpus, repo, cache, _, run = daily
    assert run() == 2
    # prepare-new adds this field to a 404. It must not change the output of the compiler (#248).
    meta = attachments.read_meta(attachment_store.dir(MISSING), MISSING)
    attachment_store.record(MISSING, "meta.json", {**meta, "first_failed_at": meta["fetched_at"]})
    if corpus == "admrules":
        (cache / "current_snapshot.json").write_text(json.dumps(
            {"schema_version": 1, "observed_on": "2025-01-01", "rules": {"R1": "501", "R2": "601"}}))
    binary = compiler_binary("legalize-kr-compiler" if corpus == "laws" else "admrule-kr-compiler")
    built = tmp_path / "built.git"
    subprocess.run([str(binary), str(cache), "-o", str(built), "--attachments-dir", str(attachment_store.root)],
                   check=True, capture_output=True)
    published, compiled = bodies(repo), bodies(built, "refs/heads/main")
    assert len(published) == 2 and {name: compiled[name] for name in published} == published


def test_404_that_the_second_try_resolves_is_not_published_as_a_failure(daily, monkeypatch):
    """#248."""
    _, repo, _, source, run = daily
    fake = attachments.Fetcher.download

    def download(self, url):
        result = fake(self, url)
        if attachments.link_key(url) == MISSING:
            source["reasons"].pop(MISSING, None)  # The next request gets the original.
        return result

    monkeypatch.setattr(attachments.Fetcher, "download", download)
    assert run() == 2
    assert source["requests"].count(MISSING) == 2
    text = "\n".join(bodies(repo).values()).replace("'", "")
    assert "http_404" not in text and text.count("변환상태: 변환됨") == 3


def test_transient_failure_publishes_on_the_next_run(daily):
    corpus, repo, _, source, run = daily
    head = git(repo, "rev-parse", "HEAD")
    source["reasons"].update({UNSUPPORTED: "http_503", GOOD: "network_error"})
    with pytest.raises(attachments.AttachmentPending):
        run()
    assert git(repo, "rev-parse", "HEAD") == head and not git(repo, "status", "--porcelain")
    assert source["requests"].count(GOOD) == (2 if corpus == "laws" else 1)  # Laws prepare each document.
    del source["reasons"][UNSUPPORTED], source["reasons"][GOOD]
    source["requests"].clear()
    assert run() == 2
    assert sorted(set(source["requests"])) == [GOOD, UNSUPPORTED]


def test_damaged_cache_keeps_the_repository(daily, attachment_store):
    _, repo, _, _, run = daily
    head = git(repo, "rev-parse", "HEAD")
    attachment_store.write(GOOD, "meta.json", "[]")
    with pytest.raises(attachments.AttachmentCacheError):
        run()
    assert git(repo, "rev-parse", "HEAD") == head and not git(repo, "status", "--porcelain")


@pytest.mark.parametrize("daily", ["laws"], indirect=True)
def test_limit_without_a_response_covers_all_laws_of_a_run(daily):
    """Each law has its own preparation, and the limit is for the run."""
    corpus, repo, cache, source, run = daily
    limit = attachments.MAX_NO_RESPONSE
    first = [str(number) for number in range(2001, 2000 + limit)]
    second = [str(number) for number in range(3001, 3001 + limit)]
    (cache / "detail/501.xml").write_bytes(law("000001", "가법", "501", "20200101", "20200201", "본문", first))
    (cache / "detail/601.xml").write_bytes(law("000002", "나법", "601", "20200115", "20200301", "본문", second))
    source["reasons"].update(dict.fromkeys(first + second, "network_error"))
    head = git(repo, "rev-parse", "HEAD")
    with pytest.raises(attachments.AttachmentPending):
        run()
    assert source["requests"] == first + second[:1]
    assert git(repo, "rev-parse", "HEAD") == head
