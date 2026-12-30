"""Publish the other rules when the source does not give one detail (#301). The source is fake."""

import re
import sys

import pytest

from admrules import api_client, cache, detail_failure_allowlist, fetch_cache, update
from core import attachments
from tests.test_core.test_attachment_failure_publication import GOOD, bodies, daily  # noqa: F401
from tests.test_core.test_compiler_integration import git

PARTIAL = {"limit": ["--limit", "5"], "knd": ["--knd", "1"], "org": ["--org", "1"]}
ERROR = "HTTP 500"


@pytest.fixture
def update_run(daily, monkeypatch, caplog):  # noqa: F811
    """Run the command. The source does not give the details in ``lost``, and the list also has ``older``."""
    _, repo, folder, source, _ = daily
    caplog.set_level("INFO")
    monkeypatch.setattr(update, "fetch_details", fetch_cache.fetch_details)
    request, rows = api_client._request, update.fetch_all_current
    lost, older = set(), []

    def answer(url, params):
        if params["ID"] in lost:
            raise RuntimeError(ERROR)
        return request(url, params)
    monkeypatch.setattr(api_client, "_request", answer)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: rows(**kwargs) + (older if kwargs.get("history", True) else []))

    def lose(serial):
        lost.add(serial)
        (folder / f"{serial}.xml").unlink(missing_ok=True)

    def run(*options, prepare, commit=True):
        """Return the exit code or the error, the statistics and the names of the documents."""
        caplog.clear()
        arguments = ["--repo", str(repo), "--workers", "1", *options]
        monkeypatch.setattr(sys, "argv", ["update", *arguments, *["--commit"] * commit, *["--prepare-attachments"] * prepare])
        try:
            update.main()
            result = 0
        except SystemExit as stop:
            result = stop.code if isinstance(stop.code, int) else 1
        except Exception as error:
            result = f"{type(error).__name__}: {error}"
        found = re.search(r"admrule update done: \{(.*)\}", caplog.text)
        stats = {name: int(count) for name, count in re.findall(r"'(\w+)': (\d+)", found[1])} if found else {}
        assert not commit or not git(repo, "status", "--porcelain")
        return result, stats, sorted(path.parent.name for path in repo.rglob("본문.md"))
    run.lose, run.older, run.repo = lose, older, repo
    return run


@pytest.fixture
def known(monkeypatch):
    def register(serial):
        entry = {"serial": serial, "reason": "test", "expected_error": ERROR, "expires_on": "9999-12-31"}
        monkeypatch.setattr(detail_failure_allowlist, "load_allowlist", lambda: {serial: entry})
    return register


admrules_only = pytest.mark.parametrize("daily", ["admrules"], indirect=True)
each_mode = pytest.mark.parametrize("prepare", [False, True], ids=["off", "prepare"])


@admrules_only
@each_mode
@pytest.mark.parametrize("scope", PARTIAL)
@pytest.mark.parametrize("commit", [False, True], ids=["files", "commit"])
def test_partial_update_publishes_the_other_rules_and_fails(daily, update_run, commit, scope, prepare):  # noqa: F811
    source = daily[3]
    update_run.lose("501")
    code, stats, names = update_run(*PARTIAL[scope], prepare=prepare, commit=commit)
    assert (code, stats["fetch_errors"], stats["written"], stats["committed"], stats["errors"]) == (1, 1, 1, int(commit), 0)
    assert names == ["나 지침"] and source["requests"] == [GOOD] * prepare
    if commit:
        assert ("변환상태: 변환됨" in "".join(bodies(update_run.repo).values()).replace("'", "")) == prepare


@admrules_only
@each_mode
@pytest.mark.parametrize("scope", PARTIAL)
def test_known_failure_does_not_fail_a_partial_update(update_run, known, scope, prepare):
    update_run.lose("501")
    known("501")
    code, stats, names = update_run(*PARTIAL[scope], prepare=prepare)
    assert (code, stats["fetch_errors"], names) == (0, 0, ["나 지침"])


@admrules_only
@each_mode
@pytest.mark.parametrize("commit", [False, True], ids=["files", "commit"])
def test_full_run_continues_after_a_known_failure_of_an_old_revision(update_run, known, commit, prepare):
    """The repository has no publication of the revision, so the run selects it."""
    update_run.older.append({"행정규칙ID": "R1", "행정규칙일련번호": "401", "현행연혁구분": "연혁", "제개정구분명": "일부개정",
                             "발령일자": "20190101"})
    update_run.lose("401")
    known("401")
    code, stats, names = update_run(prepare=prepare, commit=commit)
    assert (code, stats["fetch_errors"], stats["written"], names) == (0, 0, 2, ["가 지침", "나 지침"])


@admrules_only
@each_mode
@pytest.mark.parametrize("commit", [False, True], ids=["files", "commit"])
def test_full_run_still_stops_at_an_unregistered_failure_of_an_old_revision(update_run, commit, prepare):
    """The preparation skips the revision without an error, so the run must stop before it."""
    update_run.older.append({"행정규칙ID": "R1", "행정규칙일련번호": "401", "현행연혁구분": "연혁", "제개정구분명": "일부개정",
                             "발령일자": "20190101"})
    update_run.lose("401")
    head = git(update_run.repo, "rev-parse", "HEAD")
    code, _, names = update_run(prepare=prepare, commit=commit)
    assert str(code).startswith("RuntimeError: Incomplete administrative rule update: 1 detail failures")
    assert names == [] and git(update_run.repo, "rev-parse", "HEAD") == head


@admrules_only
@each_mode
@pytest.mark.parametrize("scope", PARTIAL)
def test_partial_update_still_stops_at_a_detail_without_a_result(daily, update_run, monkeypatch, scope, prepare):  # noqa: F811
    """Only a full run can hold the rule (#272)."""
    (cache.CACHE_DIR / "501.xml").unlink()

    def no_result(*args, **kwargs):
        raise api_client.NoResultError("no detail")
    monkeypatch.setattr(fetch_cache, "get_admrule_detail", no_result)
    monkeypatch.setattr(fetch_cache, "sleep", lambda seconds: None)
    code, _, names = update_run(*PARTIAL[scope], prepare=prepare)
    assert code.startswith("NoResultError: Missing live details") and names == [] and daily[3]["requests"] == []


@admrules_only
@each_mode
@pytest.mark.parametrize("registered", [False, True])
def test_full_run_still_stops_without_a_current_detail(update_run, known, registered, prepare):
    update_run.lose("501")
    if registered:
        known("501")
    head = git(update_run.repo, "rev-parse", "HEAD")
    code, _, names = update_run(prepare=prepare)
    assert names == [] and git(update_run.repo, "rev-parse", "HEAD") == head
    assert code.startswith("SourceChanged: Missing current admrule detail" if registered
                           else "RuntimeError: Incomplete administrative rule update: 1 detail failures")


@admrules_only
@pytest.mark.parametrize("fault", ["damaged", "pending"])
def test_attachment_cache_still_stops_a_partial_update(daily, update_run, attachment_store, fault):  # noqa: F811
    update_run.lose("501")
    if fault == "damaged":
        attachment_store.write(GOOD, "meta.json", "[]")
    else:
        daily[3]["reasons"][GOOD] = "http_503"
    code, _, names = update_run("--limit", "5", prepare=True)
    assert code.startswith("AttachmentCacheError" if fault == "damaged" else "AttachmentPending") and names == []


@admrules_only
def test_preparation_includes_a_retired_detail(daily, update_run):  # noqa: F811
    """The import reads the retired folder too."""
    (cache.CACHE_DIR / "retired").mkdir()
    (cache.CACHE_DIR / "601.xml").rename(cache.CACHE_DIR / "retired/601.xml")
    update_run.lose("501")
    (cache.CACHE_DIR / "retired").chmod(0o300)  # The import can read the file, but nobody can list the folder.
    try:
        code, _, names = update_run("--limit", "5", prepare=True)
    finally:
        (cache.CACHE_DIR / "retired").chmod(0o700)
    assert (code, names, daily[3]["requests"]) == (1, ["나 지침"], [GOOD])


@admrules_only
def test_full_run_prepares_a_detail_that_only_this_run_has(daily, update_run):  # noqa: F811
    """The cache folder gets the new detail after the publication."""
    (cache.CACHE_DIR / "601.xml").unlink()
    received = []

    def prepare(corpus, ids, options):
        received.extend(ids)
        assert not (cache.CACHE_DIR / "601.xml").exists()
        return attachments.prepare_attachments(corpus, ids, options)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(update, "prepare_attachments", prepare)
        code, _, names = update_run(prepare=True)
    assert (code, names) == (0, ["가 지침", "나 지침"]) and sorted(received) == ["501", "601"]
    assert GOOD in daily[3]["requests"] and (cache.CACHE_DIR / "601.xml").exists()
