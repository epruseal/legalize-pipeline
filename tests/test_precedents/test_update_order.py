"""Tests for deterministic precedent update ordering."""

import re
import subprocess
from pathlib import Path

import pytest

import precedents.update as update_mod
from tests.git_fault import FAILURES, damage_head_ref, git, new_repo, wrap_git


def _valid_prec_xml(serial: str, case_no: str = "2024다1") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<PrecService>
  <판례정보일련번호>{serial}</판례정보일련번호>
  <사건명>테스트</사건명>
  <사건번호>{case_no}</사건번호>
  <선고일자>20240101</선고일자>
  <법원명>대법원</법원명>
  <법원종류코드>400201</법원종류코드>
  <사건종류명>민사</사건종류명>
  <판례내용>본문</판례내용>
</PrecService>
""".encode("utf-8")


def test_collect_recent_ids_sorts_by_date_and_serial(monkeypatch):
    responses = {
        1: {
            "totalCnt": 3,
            "precedents": [
                {"판례일련번호": "30", "선고일자": "20240102"},
                {"판례일련번호": "9", "선고일자": "20240101"},
                {"판례일련번호": "20", "선고일자": "20240101"},
            ],
        },
    }

    def search_stub(*, query, page, display, sort, date_range):
        return responses[page]

    monkeypatch.setattr(update_mod, "search_precedents", search_stub)

    recent, complete = update_mod._collect_recent_ids(days=1)

    assert complete
    assert [item["판례일련번호"] for item in recent] == ["20", "9", "30"]


def test_collect_id_window_ids_uses_overlap_and_probe_horizon(monkeypatch, tmp_path):
    monkeypatch.setattr(update_mod, "_max_committed_precedent_id", lambda output_dir: 100)

    candidates = update_mod._collect_id_window_ids(
        tmp_path,
        overlap=2,
        probe_horizon=3,
    )

    assert [item["판례일련번호"] for item in candidates] == [
        "98",
        "99",
        "100",
        "101",
        "102",
        "103",
    ]
    assert {item["_source"] for item in candidates} == {"id_window"}


def test_max_committed_precedent_id_reads_frontmatter_without_git(tmp_path):
    first = tmp_path / "민사" / "first.md"
    second = tmp_path / "형사" / "second.md"
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_text("---\n판례일련번호: '100'\n---\n", encoding="utf-8")
    second.write_text("---\n판례일련번호: '200'\n---\n", encoding="utf-8")

    assert update_mod._max_committed_precedent_id(tmp_path) == 200


def _write_doc(repo: Path, serial: str) -> None:
    path = repo / "민사" / f"{serial}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n판례일련번호: '{serial}'\n---\n", encoding="utf-8")


@pytest.fixture
def two_docs(tmp_path) -> Path:
    """Return a repository that has the committed serials 100 and 200."""
    repo = new_repo(tmp_path / "repo")
    for serial in ("100", "200"):
        _write_doc(repo, serial)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "documents")
    return repo


def _truncate_index(repo: Path) -> None:
    index = repo / ".git" / "index"
    data = index.read_bytes()
    index.write_bytes(data[:len(data) // 2])


@pytest.mark.parametrize("damage", [
    pytest.param(lambda repo: None, id="complete"),
    pytest.param(lambda repo: (repo / ".git" / "index").unlink(), id="missing"),
    pytest.param(lambda repo: git(repo, "rm", "-q", "--cached", "민사/200.md"), id="partial"),
    pytest.param(_truncate_index, id="truncated"),
])
def test_committed_serials_do_not_depend_on_the_index(two_docs, caplog, damage):
    """#159: ``git grep`` without a revision does not find a file that the index lost."""
    damage(two_docs)
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]
    assert not caplog.records
    window = update_mod._collect_id_window_ids(two_docs, overlap=1, probe_horizon=1)
    assert [item["판례일련번호"] for item in window] == ["199", "200", "201"]


def test_commit_without_a_document_gives_no_serial(tmp_path, caplog):
    assert update_mod._iter_repo_serials(new_repo(tmp_path / "repo", commit="initial")) == []
    assert not caplog.records


def test_git_messages_stay_in_english(two_docs, tmp_path, caplog, monkeypatch):
    """The read error check looks for the English prefix."""
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    wrap_git(tmp_path, monkeypatch, '*" grep "*', '[ "$LC_ALL" = C ] || exit 9')
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]
    assert not caplog.records


def test_git_trace_output_is_not_a_read_error(two_docs, caplog, monkeypatch):
    git(two_docs, "rm", "-q", "--cached", "민사/200.md")
    monkeypatch.setenv("GIT_TRACE", "1")
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]
    assert not caplog.records


@pytest.mark.parametrize("name, value", [
    ("grep.lineNumber", "true"), ("grep.column", "true"), ("color.grep", "always"), ("grep.patternType", "fixed"),
])
def test_grep_configuration_does_not_hide_the_serials(two_docs, name, value):
    git(two_docs, "config", name, value)
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]


def test_partial_clone_does_not_fetch_the_missing_documents(two_docs, tmp_path, caplog):
    git(two_docs, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--no-checkout", "--filter=blob:none", two_docs.as_uri(), str(clone))
    before = git(clone, "count-objects", "-v")
    assert update_mod._iter_repo_serials(clone) == []
    assert git(clone, "count-objects", "-v") == before
    assert [r.levelname for r in caplog.records] == ["WARNING"]


def test_uncommitted_document_does_not_raise_the_maximum(two_docs):
    _write_doc(two_docs, "300")
    git(two_docs, "add", "-A")
    assert update_mod._max_committed_precedent_id(two_docs) == 200


@pytest.mark.parametrize("staged, expected", [(None, []), (False, []), (True, [300])],
                         ids=["empty", "untracked", "staged"])
def test_repository_without_a_commit_uses_the_index(tmp_path, staged, expected):
    repo = new_repo(tmp_path / "repo")
    if staged is not None:
        _write_doc(repo, "300")
    if staged:
        git(repo, "add", "-A")
    assert update_mod._iter_repo_serials(repo) == expected


def _remove_blob(repo: Path) -> None:
    blob = git(repo, "rev-parse", "HEAD:민사/200.md")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()


def _assert_one_warning(caplog, cause: str) -> None:
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert re.search(cause, record.getMessage())


@pytest.mark.parametrize("trace", ["0", "1"])
@pytest.mark.parametrize("damage, cause", [
    (damage_head_ref, r"from HEAD, .*: git grep \(exit code 128\): fatal: "),
    # Git exits with 0 here and finds only serial 100.
    (_remove_blob, r"from HEAD, .*: git grep: error: .*unable to read"),
], ids=["reference", "blob"])
def test_unreadable_head_uses_the_index_and_logs_the_cause(two_docs, caplog, monkeypatch, damage, cause, trace):
    damage(two_docs)
    monkeypatch.setenv("GIT_TRACE", trace)  # The trace lines come before the error.
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]
    _assert_one_warning(caplog, cause)


@pytest.mark.parametrize("action, status", FAILURES)
def test_failed_head_read_uses_the_index_and_logs_the_status(two_docs, tmp_path, caplog, monkeypatch, action, status):
    wrap_git(tmp_path, monkeypatch, '*" HEAD "*', action)
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]
    _assert_one_warning(caplog, rf"from HEAD, .*: git grep {status}: ")


def test_git_that_does_not_start_uses_the_files_and_logs_the_cause(two_docs, tmp_path, caplog, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert sorted(update_mod._iter_repo_serials(two_docs)) == [100, 200]
    _assert_one_warning(caplog, r"from HEAD, .*: git grep: .*No such file or directory")


def test_collect_id_window_ids_rejects_negative_window(tmp_path):
    with pytest.raises(ValueError):
        update_mod._collect_id_window_ids(tmp_path, overlap=-1, probe_horizon=0)


def test_merge_candidates_dedupes_and_preserves_sources():
    merged = update_mod._merge_candidates(
        [{"판례일련번호": "100", "선고일자": "20240101", "_source": "date"}],
        [
            {"판례일련번호": "99", "_source": "id_window"},
            {"판례일련번호": "100", "_source": "id_window"},
        ],
    )

    by_id = {item["판례일련번호"]: item for item in merged}
    assert set(by_id) == {"99", "100"}
    assert by_id["100"]["_source"] == "date,id_window"


def test_resolve_output_path_adds_serial_suffix_for_existing_different_serial(tmp_path):
    existing = tmp_path / "민사" / "대법원" / "대법원_2024-01-01_2024다1.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\n판례일련번호: '100'\n---\n", encoding="utf-8")

    resolved = update_mod._resolve_output_path(
        "민사/대법원/대법원_2024-01-01_2024다1.md",
        {"판례정보일련번호": "200"},
        tmp_path,
    )

    assert resolved == "민사/대법원/대법원_2024-01-01_2024다1_200.md"


@pytest.mark.parametrize("path, serial, expected", [
    ("민사/100.md", "100", "민사/100.md"),
    ("민사/100.md", "300", "민사/100_300.md"),
    ("민사/300.md", "300", "민사/300.md"),
], ids=["same serial", "other serial", "new path"])
def test_resolve_output_path_is_the_same_with_and_without_the_file(two_docs, path, serial, expected):
    parsed = {"판례정보일련번호": serial}
    assert update_mod._resolve_output_path(path, parsed, two_docs) == expected
    (two_docs / "민사/100.md").unlink()
    assert update_mod._resolve_output_path(path, parsed, two_docs) == expected


@pytest.mark.parametrize("documents, path, expected", [
    # Serial 3 is the merged case "1, 2", so its name is the name that serial 2 gets as a suffix.
    ({"1_2": "3", "1_2_2": "2"}, "1", "1_2_2"),
    ({"1": "2"}, "1_2", "1"),
    ({"1": "1", "1_2": "3"}, "1", "1_2_2"),
    ({"1_2": "2"}, "1", "1_2"),
    # Another document of this run has the name without the suffix, but it has no file yet.
    ({}, "1_2", "1_2"),
], ids=["suffix twice", "suffix reserved", "suffix taken", "suffix once", "new with suffix"])
def test_resolve_output_path_keeps_its_document_and_no_other(tmp_path, documents, path, expected):
    for name, serial in documents.items():
        (tmp_path / f"{name}.md").write_text(f"---\n판례일련번호: '{serial}'\n---\n", encoding="utf-8")
    assert update_mod._resolve_output_path(f"{path}.md", {"판례정보일련번호": "2"}, tmp_path) == f"{expected}.md"


@pytest.mark.parametrize("damage", [damage_head_ref, _remove_blob], ids=["reference", "blob"])
def test_resolve_output_path_refuses_a_document_that_head_cannot_give(two_docs, damage):
    damage(two_docs)
    (two_docs / "민사/200.md").unlink()
    with pytest.raises(RuntimeError, match="Cannot|unable to read"):
        update_mod._resolve_output_path("민사/200.md", {"판례정보일련번호": "300"}, two_docs)


@pytest.mark.parametrize("name", ["1", "1_2", "1_2_2"])
@pytest.mark.parametrize("path", ["1", "1_2"])
def test_resolve_output_path_does_not_call_git_for_an_existing_file(tmp_path, monkeypatch, path, name):
    (tmp_path / f"{name}.md").write_text("---\n판례일련번호: '2'\n---\n", encoding="utf-8")
    monkeypatch.setattr(update_mod, "_head_serial", lambda *args: pytest.fail("Git call"))
    assert update_mod._resolve_output_path(f"{path}.md", {"판례정보일련번호": "2"}, tmp_path) == f"{name}.md"


def test_resolve_output_path_refuses_when_other_documents_have_every_path(tmp_path):
    for name in ("1", "1_2", "1_2_2"):
        (tmp_path / f"{name}.md").write_text("---\n판례일련번호: '9'\n---\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Other documents have every path of 2"):
        update_mod._resolve_output_path("1.md", {"판례정보일련번호": "2"}, tmp_path)


def test_resolve_output_path_ignores_an_error_about_another_object(two_docs):
    (two_docs / ".git/objects/info/alternates").write_text("/nonexistent/objects\n")
    with pytest.raises(update_mod._SerialReadError):
        update_mod._grep_serials(two_docs, "HEAD")
    assert update_mod._resolve_output_path("민사/300.md", {"판례정보일련번호": "300"}, two_docs) == "민사/300.md"


def test_resolve_output_path_without_a_commit_keeps_the_path(tmp_path):
    for repo in (new_repo(tmp_path / "unborn"), tmp_path / "folder"):
        repo.mkdir(exist_ok=True)
        assert update_mod._resolve_output_path("민사/100.md", {"판례정보일련번호": "100"}, repo) == "민사/100.md"


def test_run_uses_id_window_without_persisting_probe_no_result(monkeypatch, tmp_path):
    new_repo(tmp_path)
    added_no_result: list[str] = []
    committed: list[tuple[str, bool]] = []

    monkeypatch.setattr(update_mod, "_collect_recent_ids", lambda days: ([], True))
    monkeypatch.setattr(
        update_mod,
        "_collect_id_window_ids",
        lambda output_dir, *, overlap, probe_horizon: [
            {"판례일련번호": "101", "_source": "id_window"},
            {"판례일련번호": "102", "_source": "id_window"},
        ],
    )
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())
    monkeypatch.setattr(
        update_mod.cache,
        "add_no_result_id",
        lambda prec_id: added_no_result.append(prec_id),
    )

    def detail_stub(prec_id, *, refresh=False, write_cache=True):
        assert refresh is False
        if prec_id == "101":
            return _valid_prec_xml("101")
        raise update_mod.NoResultError(prec_id, "missing")

    def commit_stub(path, parsed, *, cwd, skip_dedup=False):
        committed.append((path, skip_dedup))
        return "abc123"

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)
    monkeypatch.setattr(update_mod, "commit_precedent", commit_stub)

    stats = update_mod.run(
        days=180,
        output_dir=tmp_path,
        id_overlap=1,
        id_probe_horizon=1,
    )

    assert stats["found"] == 2
    assert stats["date_found"] == 0
    assert stats["id_window_found"] == 2
    assert stats["committed"] == 1
    assert stats["no_result"] == 1
    assert added_no_result == []
    assert committed == [("민사/대법원/대법원_2024-01-01_2024다1.md", True)]


def test_run_records_date_search_no_result(monkeypatch, tmp_path):
    new_repo(tmp_path)
    added_no_result: list[str] = []

    monkeypatch.setattr(
        update_mod,
        "_collect_recent_ids",
        lambda days: ([{"판례일련번호": "101", "선고일자": "20240101", "_source": "date"}], True),
    )
    monkeypatch.setattr(update_mod, "_collect_id_window_ids", lambda *args, **kwargs: [])
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())
    monkeypatch.setattr(
        update_mod.cache,
        "add_no_result_id",
        lambda prec_id: added_no_result.append(prec_id),
    )

    def detail_stub(prec_id, *, refresh=False, write_cache=True):
        raise update_mod.NoResultError(prec_id, "missing")

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)

    stats = update_mod.run(days=180, output_dir=tmp_path)

    assert stats["no_result"] == 1
    assert added_no_result == ["101"]


def test_run_refreshes_recent_candidates_and_allows_update_commits(monkeypatch, tmp_path):
    new_repo(tmp_path)
    calls: list[tuple[str, bool]] = []
    committed: list[bool] = []

    monkeypatch.setattr(
        update_mod,
        "_collect_recent_ids",
        lambda days: ([{"판례일련번호": "101", "선고일자": "20240101", "_source": "date"}], True),
    )
    monkeypatch.setattr(update_mod, "_collect_id_window_ids", lambda *args, **kwargs: [])
    monkeypatch.setattr(update_mod.cache, "load_no_result_ids", lambda: set())

    def detail_stub(prec_id, *, refresh=False, write_cache=True):
        calls.append((prec_id, refresh))
        return _valid_prec_xml("101")

    def commit_stub(path, parsed, *, cwd, skip_dedup=False):
        committed.append(skip_dedup)
        return "abc123"

    monkeypatch.setattr(update_mod, "get_precedent_detail", detail_stub)
    monkeypatch.setattr(update_mod, "commit_precedent", commit_stub)

    stats = update_mod.run(days=180, output_dir=tmp_path, refresh_recent=True)

    assert stats["committed"] == 1
    assert calls == [("101", True)]
    assert committed == [True]

def test_import_dedup_uses_exact_serial_on_current_branch(tmp_path):
    from precedents.git_engine import commit_precedent

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-m", "published", "-m", "판례일련번호: 1230")
    git("switch", "-c", "archive")
    git("commit", "--allow-empty", "-m", "archived", "-m", "판례일련번호: 123")
    git("switch", "main")
    (tmp_path / "case.md").write_text("decision")
    parsed = {"판례정보일련번호": "123", "선고일자": "20240101"}
    assert commit_precedent("case.md", parsed, cwd=tmp_path)
    assert commit_precedent("case.md", parsed, cwd=tmp_path) is None
