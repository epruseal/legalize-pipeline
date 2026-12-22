"""#141: a repeal deletes the document that an earlier failed run left in HEAD, and no other file."""

from pathlib import Path
import shutil
import subprocess

import pytest

from admrules import import_admrules
from core import git_engine
from core.git_engine import lost_documents
from core.publication import PublicationReadError
from ordinances import import_ordinances
from tests.git_fault import git, new_repo, wrap_git

ORDINANCE = """<자치법규><자치법규ID>{id}</자치법규ID><자치법규일련번호>{serial}</자치법규일련번호>
<자치법규명>{name}</자치법규명><자치법규종류>조례</자치법규종류><지자체기관명>서울특별시</지자체기관명>
<공포일자>{date}</공포일자><공포번호>{serial}</공포번호><시행일자>{date}</시행일자><제개정정보>{kind}</제개정정보>
<조문단위><조문번호>1</조문번호><조문제목>목적</조문제목><조문내용>제1조(목적) 본문 {serial}</조문내용></조문단위></자치법규>"""
ADMRULE = """<AdmRulService><행정규칙ID>{id}</행정규칙ID><행정규칙일련번호>{serial}</행정규칙일련번호>
<행정규칙명>{name}</행정규칙명><행정규칙종류>고시</행정규칙종류><소관부처명>소방청</소관부처명><발령일자>{date}</발령일자>
<발령번호>{serial}</발령번호><제개정구분명>{kind}</제개정구분명><조문내용>본문 {serial}</조문내용></AdmRulService>"""
FIRST = ("1", "101", "대상", "20200101", "제정")
OTHER = ("2", "102", "다른문서", "20200102", "제정")
REPEAL = ("1", "103", "대상", "20210101", "폐지")


class Collector:
    """Import the given revisions with the real renderer and real Git."""

    def __init__(self, corpus: str, monkeypatch):
        self.module = {"ordinances": import_ordinances, "admrules": import_admrules}[corpus]
        self.corpus = corpus
        self.details: dict[str, bytes] = {}
        monkeypatch.setattr(self.module.cache, "get_detail", lambda serial, **kwargs: self.details[serial])

    def run(self, repo: Path, *revisions: tuple) -> dict:
        template = ORDINANCE if self.corpus == "ordinances" else ADMRULE
        self.details = {serial: template.format(id=identity, serial=serial, name=name, date=date, kind=kind).encode()
                        for identity, serial, name, date, kind in revisions}
        return self.module.import_from_cache(repo, serials=list(self.details), commit=True)


@pytest.fixture(params=["ordinances", "admrules"])
def collector(request, monkeypatch):
    return Collector(request.param, monkeypatch)


def names(repo: Path, revision: str = "HEAD") -> list[str]:
    paths = git(repo, "ls-tree", "-r", "-z", "--name-only", revision).split("\0")
    return sorted(path.split("/")[-2] for path in paths if path.endswith("/본문.md"))


def document(repo: Path, name: str) -> Path:
    (path,) = [path for path in repo.rglob("본문.md") if path.parent.name == name]
    return path


def seeded(collector, path: Path, *revisions) -> Path:
    repo = new_repo(path)
    assert collector.run(repo, *revisions)["committed"] == len(revisions)
    return repo


@pytest.mark.parametrize("pattern", ['*" ls-files "*', '*" add -u "*', '*" commit "*'],
                         ids=["before-staging", "staging", "commit"])
def test_retry_makes_the_same_commit_as_a_run_without_a_failure(tmp_path, monkeypatch, collector, pattern):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    expected = tmp_path / "expected"
    shutil.copytree(repo, expected)
    assert collector.run(expected, FIRST, OTHER, REPEAL)["committed"] == 1
    assert names(expected) == ["다른문서"]
    with monkeypatch.context() as patch:
        wrap_git(tmp_path, patch, pattern, "exit 128")
        try:
            assert collector.run(repo, FIRST, OTHER, REPEAL)["errors"] == 1
        except PublicationReadError:
            pass  # The administrative rule import stops at a failed read.
    assert names(repo) == ["다른문서", "대상"]
    assert not any(path.parent.name == "대상" for path in repo.rglob("본문.md"))
    counters = collector.run(repo, FIRST, OTHER, REPEAL)
    assert (counters["committed"], counters["deleted"], counters["errors"]) == (1, 1, 0)
    assert git(repo, "rev-parse", "HEAD") == git(expected, "rev-parse", "HEAD")
    assert git(repo, "status", "--porcelain") == ""
    assert collector.run(repo, FIRST, OTHER, REPEAL)["committed"] == 0


@pytest.mark.parametrize("name", ["대상", "새이름"], ids=["same-path", "new-path"])
def test_retry_after_a_revision_that_makes_the_file_again(tmp_path, collector, name):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    document(repo, "대상").unlink()
    revision = ("1", "104", name, "20200601", "일부개정")
    counters = collector.run(repo, FIRST, OTHER, revision, REPEAL)
    assert (counters["committed"], counters["errors"]) == (2, 0)
    assert names(repo) == ["다른문서"]
    assert git(repo, "status", "--porcelain") == ""


def test_second_repeal_makes_its_own_commit(tmp_path, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    document(repo, "대상").unlink()
    second = ("1", "105", "대상", "20210201", "폐지")
    assert collector.run(repo, FIRST, OTHER, REPEAL, second)["committed"] == 2
    assert names(repo, "HEAD^") == names(repo) == ["다른문서"]


SECOND = ("1", "120", "대상", "20210301", "폐지")
AGAIN = ("1", "140", "대상", "20210501", "제정")


@pytest.mark.parametrize("command", ["ls-files", "add -u", "commit"])
@pytest.mark.parametrize(("same_run", "late", "expected"), [
    ([SECOND], [], ["다른문서"]),
    ([SECOND, ("1", "130", "대상", "20210401", "폐지")], [], ["다른문서"]),
    ([("1", "115", "새이름", "20210201", "제정"), SECOND], [], ["다른문서"]),
    ([AGAIN], [], ["다른문서", "대상"]),
    ([], [AGAIN], ["다른문서", "대상"]),
    ([], [("1", "140", "새이름", "20210501", "제정")], ["다른문서", "새이름"]),
    ([], [SECOND], ["다른문서"]),
    ([], [("1", "105", "대상", "20200601", "폐지")], ["다른문서"]),
    ([], [("1", "105", "대상", "20200601", "일부개정")], ["다른문서"]),
], ids=["second-repeal", "three-repeals", "new-name-then-repeal", "new-body", "late-new-body", "late-new-name",
        "late-new-repeal", "late-old-repeal", "late-old-body"])
def test_head_has_the_last_revision_after_the_first_repeal_fails(tmp_path, monkeypatch, collector, command,
                                                                 same_run, late, expected):
    """The first repeal fails one time. The same command then runs again, with the late revisions."""
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    real, failed = subprocess.run, []

    def fail_once(args, *rest, **kwargs):
        if not failed and args[0] == "git" and all(word in args for word in command.split()):
            failed.append(args)
            return subprocess.CompletedProcess(args, 128, *(("", "") if kwargs.get("text") else (b"", b"")))
        return real(args, *rest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(git_engine.subprocess, "run", fail_once)
        try:
            collector.run(repo, FIRST, OTHER, REPEAL, *same_run)
        except PublicationReadError:
            pass  # The administrative rule import stops at a failed read.
    assert failed
    collector.run(repo, FIRST, OTHER, REPEAL, *same_run, *late)
    assert names(repo) == expected


@pytest.mark.parametrize("setting", ["GLOB", "ICASE", "NOGLOB", "LITERAL"])
def test_inherited_pathspec_setting_does_not_change_the_result(tmp_path, monkeypatch, collector, setting):
    monkeypatch.setenv(f"GIT_{setting}_PATHSPECS", "1")
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    target = document(repo, "대상")
    assert git_engine.file_is_tracked(repo, target.relative_to(repo))
    assert not git_engine.file_is_tracked(repo, Path("없음.md"))
    target.unlink()  # An earlier repeal deleted the document, and its commit failed.
    counters = collector.run(repo, FIRST, OTHER, REPEAL)
    assert (counters["committed"], counters["errors"]) == (1, 0)
    assert names(repo) == ["다른문서"]


@pytest.mark.parametrize("staged", [False, True], ids=["work-tree", "index"])
def test_repeal_reads_a_document_name_as_text(tmp_path, collector, staged):
    pattern, other = ("1", "101", "규정[12]", "20200101", "제정"), ("2", "102", "규정1", "20200102", "제정")
    repo = seeded(collector, tmp_path / "repo", pattern, other)
    target = document(repo, "규정[12]")
    target.unlink()
    if staged:
        git(repo, "add", "-A")
    else:
        document(repo, "규정1").unlink()
    counters = collector.run(repo, pattern, other, ("1", "103", "규정[12]", "20210101", "폐지"))
    assert (counters["committed"], counters["errors"]) == (1, 0)
    assert names(repo) == ["규정1"]


def test_repeal_does_not_commit_other_deletions(tmp_path, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    unknown = {"README.md": "읽기\n", "가/본문.md": "front matter 없음\n", "나/본문.md": "---\n제목: [\n---\n",
               "다/본문.md": "---\n제목: 식별자 없음\n---\n"}
    for path, text in unknown.items():
        (repo / path).parent.mkdir(exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "other files")
    before = set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"))
    target = document(repo, "대상").relative_to(repo).as_posix()
    for path in repo.rglob("*.md"):
        path.unlink()
    git(repo, "add", "-u", "--", "README.md")  # One of the deletions is in the index.
    assert collector.run(repo, FIRST, OTHER, REPEAL)["committed"] == 1
    after = set(git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"))
    assert before - after == {target}
    assert not list(repo.rglob("*.md"))


def test_repeal_deletes_all_lost_files_of_one_identity(tmp_path, monkeypatch, collector):
    monkeypatch.setattr(git_engine, "_LOST_BATCH", 1)
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    source = document(repo, "대상")
    copy = source.parent.with_name("사본") / "본문.md"
    copy.parent.mkdir()
    shutil.copy(source, copy)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "copy")
    source.unlink()
    copy.unlink()
    document(repo, "다른문서").unlink()
    assert collector.run(repo, FIRST, OTHER, REPEAL)["committed"] == 1
    assert names(repo) == ["다른문서"]


def test_repeal_keeps_a_document_that_the_index_lost(tmp_path, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    (repo / ".git" / "index").unlink()
    absent = ("9", "106", "없는문서", "20210101", "폐지")
    assert collector.run(repo, FIRST, OTHER, absent)["committed"] == 1
    assert names(repo) == ["다른문서", "대상"]


def test_repeal_keeps_a_newer_lost_revision(tmp_path, collector):
    newer = ("1", "107", "대상", "20220101", "일부개정")
    repo = seeded(collector, tmp_path / "repo", newer, OTHER)
    document(repo, "대상").unlink()
    collector.run(repo, newer, OTHER, REPEAL)
    assert names(repo) == ["다른문서", "대상"]


def test_repeal_keeps_a_newer_lost_revision_and_deletes_the_older_document(tmp_path, monkeypatch, collector):
    renamed = ("1", "107", "새이름", "20220101", "일부개정")
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    with monkeypatch.context() as patch:
        wrap_git(tmp_path, patch, '*" commit "*', "exit 128")
        assert collector.run(repo, FIRST, OTHER, renamed)["errors"] == 1
    assert collector.run(repo, FIRST, OTHER, renamed)["committed"] == 1
    assert names(repo) == ["다른문서", "대상", "새이름"]
    git(repo, "reset", "-q", "--hard")
    document(repo, "새이름").unlink()
    counters = collector.run(repo, FIRST, OTHER, REPEAL, renamed)
    assert (counters["committed"], counters["errors"]) == (1, 0)
    assert names(repo) == ["다른문서", "새이름"]


def lost(repo: Path, identity: str) -> dict:
    return lost_documents(repo, identity, lambda fields: str(fields.get("id", "")))


def lost_fixture(path: Path) -> Path:
    repo = new_repo(path)
    for name in ("a", "b"):
        (repo / name).mkdir()
        (repo / name / "본문.md").write_text(f"---\nid: {name}\n---\n")
        (repo / name / "별표.md").write_text(f"---\nid: {name}\n---\n")  # Not a document.
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    return repo


def test_lost_documents_are_in_head_and_not_in_the_work_tree(tmp_path):
    repo = lost_fixture(tmp_path / "repo")
    path = repo / "b" / "본문.md"
    assert lost(repo, "a") == {}
    for name in ("a", "b"):
        (repo / name / "본문.md").unlink()
        (repo / name / "별표.md").unlink()
    assert lost(repo, "a") == {"a/본문.md": {"id": "a"}}
    # HEAD gets another document at the path, and the work tree loses it again.
    path.write_text("---\nid: c\n---\n")
    git(repo, "add", "b")
    git(repo, "commit", "-q", "-m", "another document")
    path.unlink()
    assert (lost(repo, "b"), lost(repo, "c")) == ({}, {"b/본문.md": {"id": "c"}})
    git(repo, "add", "-u", "b")
    assert lost(repo, "c") == {"b/본문.md": {"id": "c"}}
    path.write_text("again")  # The index lost it, but the work tree has it.
    assert lost(repo, "c") == {}
    path.write_text("---\ntitle: no identity\n---\n")
    git(repo, "add", "b")
    git(repo, "commit", "-q", "-m", "no identity")
    path.unlink()
    assert lost(repo, "") == {}
    assert lost(new_repo(tmp_path / "unborn"), "a") == {}
    assert lost(tmp_path / "no-repository", "a") == {}


@pytest.mark.parametrize("command", ["diff-index", "cat-file --batch"])
def test_failed_lookup_is_not_an_empty_list(tmp_path, monkeypatch, command):
    repo = lost_fixture(tmp_path / "repo")
    (repo / "a" / "본문.md").unlink()
    wrap_git(tmp_path, monkeypatch, f'*" {command} "*', "kill -KILL $$")
    with pytest.raises(PublicationReadError, match=rf"^Cannot read publication HEAD: git {command.split()[0]} \(signal SIGKILL\)$"):
        lost(repo, "a")
