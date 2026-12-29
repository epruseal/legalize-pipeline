"""#141, #161: after a failed commit or a killed import, the next run gives the documents of a run without a failure."""

from pathlib import Path
import re
import shutil
import subprocess

import pytest

from admrules import import_admrules
from core import git_engine
from core.publication import PublicationReadError, discard_state, document_fields, publication_state
from core.revision_guard import RevisionGuard, lost_documents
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
        self.cached: dict[str, bytes] = {}  # Details that are not in the input.
        monkeypatch.setattr(self.module.cache, "get_detail",
                            lambda serial, **kwargs: self.details.get(serial) or self.cached.get(serial))

    def run(self, repo: Path, *revisions: tuple, commit: bool = True) -> dict:
        template = ORDINANCE if self.corpus == "ordinances" else ADMRULE
        self.details = {serial: template.format(id=identity, serial=serial, name=name, date=date, kind=kind).encode()
                        for identity, serial, name, date, kind in revisions}
        return self.module.import_from_cache(repo, serials=list(self.details), commit=commit)

    def serials(self, repo: Path) -> set[str]:
        """Return the serial of each published revision."""
        return set(re.findall(r"일련번호: (\d+)$", git(repo, "log", "--format=%B"), re.M))

    def documents(self, repo: Path) -> dict[str, tuple[str, str]]:
        """Return the identity and the serial of each document in HEAD."""
        name, result = {"ordinances": "자치법규", "admrules": "행정규칙"}[self.corpus], {}
        for path in git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0"):
            if path.endswith("/본문.md"):
                fields = document_fields(git(repo, "show", f"HEAD:{path}").encode())
                result[path] = str(fields[name + "ID"]), str(fields[name + "일련번호"])
        return result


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


class Killed(BaseException):
    """The process ends here."""


def stop_once(patch, command: str, *, kill: bool) -> list:
    """Stop the import one time before a Git command. ``kill`` leaves the files as they are."""
    real, stopped = subprocess.run, []

    def run(args, *rest, **kwargs):
        if not stopped and args[0] == "git" and all(word in args for word in command.split()):
            stopped.append(args)
            if kill:
                raise Killed
            return subprocess.CompletedProcess(args, 128, *(("", "") if kwargs.get("text") else (b"", b"")))
        return real(args, *rest, **kwargs)

    patch.setattr(subprocess, "run", run)
    if kill:
        patch.setattr(RevisionGuard, "_restore", lambda *args: None)
    return stopped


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
    assert document(repo, "대상").is_file()
    assert git(repo, "status", "--porcelain") == ""
    counters = collector.run(repo, FIRST, OTHER, REPEAL)
    assert (counters["committed"], counters["deleted"], counters["errors"]) == (1, 1, 0)
    assert git(repo, "rev-parse", "HEAD") == git(expected, "rev-parse", "HEAD")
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
BODY = ("1", "105", "대상", "20200601", "일부개정")
RENAME = ("1", "106", "새이름", "20200701", "일부개정")
BETWEEN = ("1", "115", "새이름", "20210201", "제정")
AGAIN = ("1", "140", "새이름", "20210501", "제정")
# Each case has the revisions of the first run and the revisions that arrive after it.
CASES = {
    "body": ([BODY], []),
    "rename": ([RENAME], []),
    "repeal": ([REPEAL], []),
    "body-then-repeal": ([BODY, REPEAL], []),
    "rename-then-repeal": ([RENAME, REPEAL], []),
    "two-repeals": ([REPEAL, SECOND], []),
    "repeal-then-new-name": ([REPEAL, AGAIN], []),
    "body-between-repeals": ([REPEAL, BETWEEN, SECOND], []),
    "late-body-between-repeals": ([REPEAL, SECOND], [BETWEEN]),
    "late-old-body": ([REPEAL], [BODY]),
    "late-old-repeal": ([REPEAL], [("1", "105", "대상", "20200601", "폐지")]),
    "other-identity-takes-the-path": ([RENAME, ("2", "108", "대상", "20200901", "일부개정")], []),
}


@pytest.mark.parametrize("kill", [False, True], ids=["refused", "killed"])
@pytest.mark.parametrize(("case", "command"), [(case, "commit") for case in CASES] + [
    ("rename-then-repeal", command) for command in ("diff-index", "ls-tree", "ls-files", "add")])
def test_next_run_gives_the_documents_of_a_run_without_a_failure(tmp_path, monkeypatch, collector, case, command, kill):
    revisions, late = CASES[case]
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    expected = tmp_path / "expected"
    shutil.copytree(repo, expected)
    assert collector.run(expected, FIRST, OTHER, *revisions, *late)["errors"] == 0
    with monkeypatch.context() as patch:
        stopped = stop_once(patch, command, kill=kill)
        try:
            counters = collector.run(repo, FIRST, OTHER, *revisions)
        except (PublicationReadError, Killed):
            pass
        else:
            assert counters["errors"]
    assert stopped
    published = collector.serials(repo)
    counters = collector.run(repo, FIRST, OTHER, *revisions, *late)
    reported = counters["errors"] + counters.get("recovery_pending", 0)
    # A revision can stay unpublished only when run 1 published a newer one. The next run then reports it.
    unpublished = [revision for revision in (*revisions, *late) if revision[1] not in collector.serials(repo)]
    assert reported == len(unpublished)
    assert all(any(newer[0] == old[0] and newer[1] in published and newer[3] > old[3] for newer in revisions)
               for old in unpublished)
    assert not (kill and unpublished)
    assert collector.documents(repo) == collector.documents(expected)
    assert git(repo, "status", "--porcelain") == ""
    assert collector.run(repo, FIRST, OTHER, *revisions, *late)["committed"] == 0


@pytest.mark.parametrize("first", [[FIRST, OTHER], [OTHER]], ids=["published-identity", "new-identity"])
def test_later_revisions_after_a_failed_revision(tmp_path, monkeypatch, collector, first):
    """The ordinances wait for the failed revision (#262), and the administrative rules continue.

    With a new identity, the failed revision leaves no document that the next revision can replace.
    """
    repo = seeded(collector, tmp_path / "repo", *first)
    with monkeypatch.context() as patch:
        stopped = stop_once(patch, "commit", kill=False)
        revisions = [*first, RENAME, ("1", "107", "셋째", "20200801", "일부개정"), AGAIN]
        counters = collector.run(repo, *revisions)
    assert stopped
    if collector.corpus == "ordinances":
        assert (counters["errors"], counters["committed"], counters["waiting"]) == (1, 0, ["107", "140"])
        assert sorted(collector.documents(repo).values()) == sorted((identity, serial) for identity, serial, *_ in first)
        assert git(repo, "status", "--porcelain") == ""
        assert collector.run(repo, *revisions)["committed"] == 3
        assert sorted(collector.documents(repo).values()) == [("1", "140"), ("2", "102")]
        return
    assert (counters["errors"], counters["committed"]) == (1, 2)
    assert sorted(collector.documents(repo).values()) == [("1", "140"), ("2", "102")]
    assert names(repo) == ["다른문서", "새이름"]
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("fail", [True, False], ids=["after-a-failed-rename", "without-a-failure"])
def test_later_rename_after_another_identity_with_the_same_name(tmp_path, monkeypatch, fail):
    """The other identity gets a suffix (#166), and the rename deletes only the document of its own identity."""
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST)
    other = ("2", "107", "대상", "20200701", "제정")
    later = ("1", "108", "새이름", "20200701", "일부개정")
    with monkeypatch.context() as patch:
        stopped = stop_once(patch, "commit", kill=False) if fail else None
        counters = collector.run(repo, *([RENAME] if fail else []), other, later)
    assert stopped or not fail
    assert (counters["errors"], counters["committed"]) == (int(fail), 2)
    assert sorted(collector.documents(repo).values()) == [("1", "108"), ("2", "107")]
    assert names(repo) == ["대상_107", "새이름"]


def test_rule_body_older_than_a_published_repeal_waits_for_recovery(tmp_path, monkeypatch):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER, REPEAL)
    counters = collector.run(repo, FIRST, OTHER, BODY, REPEAL)
    assert (counters["committed"], counters["errors"], counters["recovery_pending"]) == (0, 0, 1)
    assert names(repo) == ["다른문서"]
    assert collector.run(repo, FIRST, OTHER, REPEAL, ("1", "102", "대상", "20200301", "폐지"), AGAIN)["committed"] == 2
    assert names(repo) == ["다른문서", "새이름"]


@pytest.mark.parametrize("reread", [False, True], ids=["same-process", "new-process"])
def test_rule_body_older_than_a_repeal_that_is_not_in_the_input_waits_for_recovery(tmp_path, monkeypatch, caplog, reread):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER, REPEAL)
    if reread:
        discard_state(repo)
    counters = collector.run(repo, BODY)
    assert (counters["committed"], counters["errors"], counters["recovery_pending"]) == (0, 0, 1)
    assert "ID=1 has a newer repeal or document in HEAD" in caplog.text
    assert names(repo) == ["다른문서"]
    # A newer body of the same identity and an older body of another identity do not wait.
    assert collector.run(repo, AGAIN, ("3", "104", "셋째", "20200301", "제정"))["committed"] == 2
    assert names(repo) == ["다른문서", "새이름", "셋째"]


def test_two_commits_of_one_repeal_give_the_newer_date(tmp_path):
    """The order of the commits and the way of the read do not change the date."""
    for days in (["2021-01-01", "2023-01-01"], ["2023-01-01", "2021-01-01"]):
        repo = new_repo(tmp_path / days[0], commit="first")
        state = publication_state(repo)
        for day in days:
            git_engine.commit_with_historical_date(repo, [], "고시: 대상 (3)\n\n행정규칙일련번호: 103\n행정규칙ID: 1\n제개정구분: 폐지", day, allow_empty=True)
        assert publication_state(repo) is state
        assert state.repeals == {"1": {"103": "2023-01-01"}}
        discard_state(repo)
        assert publication_state(repo).repeals == state.repeals


def test_failed_rule_body_waits_for_recovery_after_the_next_repeal(tmp_path, monkeypatch):
    """The body fails and the second repeal is published. The next input has only the body (#161)."""
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER, REPEAL)
    body, repeal = ("1", "115", "새이름", "20210201", "일부개정"), ("1", "120", "대상", "20210301", "폐지")
    with monkeypatch.context() as patch:
        stop_once(patch, "commit", kill=False)
        counters = collector.run(repo, body, repeal)
    assert (counters["committed"], counters["errors"]) == (1, 1)
    counters = collector.run(repo, body)
    assert (counters["committed"], counters["recovery_pending"]) == (0, 1)
    assert names(repo) == ["다른문서"]


def test_rule_body_after_a_repeal_before_1970(tmp_path, monkeypatch):
    """The commit of the repeal has 1970-01-01. The detail in the input or in the cache gives the order."""
    collector = Collector("admrules", monkeypatch)
    first, repeal = ("1", "101", "대상", "19600101", "제정"), ("1", "103", "대상", "19650101", "폐지")
    repo = seeded(collector, tmp_path / "input", first, repeal)
    assert collector.run(repo, repeal, ("1", "105", "대상", "19680101", "제정"))["committed"] == 1
    repo = seeded(collector, tmp_path / "later", first, repeal)
    assert collector.run(repo, ("1", "106", "대상", "19700102", "제정"))["committed"] == 1
    # Without the detail of the repeal, the body waits. It does not bring back a deleted rule.
    repo = seeded(collector, tmp_path / "unknown", first, repeal)
    repeal_detail = collector.details["103"]
    assert collector.run(repo, ("1", "105", "대상", "19680101", "제정"))["recovery_pending"] == 1
    repo = seeded(collector, tmp_path / "cached", first, repeal)
    collector.cached = {"103": repeal_detail}
    assert collector.run(repo, ("1", "105", "대상", "19680101", "제정"))["committed"] == 1


@pytest.mark.parametrize(("published", "corrected", "waits"), [
    ("20210101", "20230101", True), ("20230101", "20210101", False), ("20210101", "", False), ("20230101", "", True),
])
def test_source_can_correct_the_date_of_a_published_repeal(tmp_path, monkeypatch, published, corrected, waits):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, ("1", "103", "대상", published, "폐지"))
    collector.cached = {"103": ADMRULE.format(id="1", serial="103", name="대상", date=corrected, kind="폐지").encode()}
    counters = collector.run(repo, ("1", "105", "대상", "20220101", "제정"))
    assert (counters["committed"], counters.get("recovery_pending", 0)) == (int(not waits), int(waits))


@pytest.mark.parametrize("identity, kind", [("2", "폐지"), ("1", "제정")])
def test_another_revision_with_the_serial_of_a_published_repeal_does_not_give_its_date(tmp_path, monkeypatch, identity, kind):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, REPEAL)
    collector.cached = {"103": ADMRULE.format(id=identity, serial="103", name="대상", date="20200301", kind=kind).encode()}
    assert collector.run(repo, BODY)["recovery_pending"] == 1


@pytest.mark.parametrize(("serial", "waits"), [("102", True), ("104", False)])
def test_serial_gives_the_order_on_the_day_of_a_repeal(tmp_path, monkeypatch, serial, waits):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, REPEAL)
    counters = collector.run(repo, ("1", serial, "대상", REPEAL[3], "제정"))
    assert (counters["committed"], counters.get("recovery_pending", 0)) == (int(not waits), int(waits))


def test_import_without_a_commit_does_not_use_the_order_check_of_a_repeal(tmp_path, monkeypatch):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, REPEAL)
    counters = collector.run(repo, BODY, commit=False)
    assert (counters["written"], counters.get("recovery_pending", 0)) == (1, 0)


def test_rule_body_older_than_a_lost_document_waits_for_recovery(tmp_path, monkeypatch):
    collector = Collector("admrules", monkeypatch)
    newer = ("1", "107", "대상", "20220101", "일부개정")
    repo = seeded(collector, tmp_path / "repo", newer, OTHER)
    document(repo, "대상").unlink()
    # The older repeal waits too (#171).
    counters = collector.run(repo, ("1", "103", "대상", "20200301", "폐지"), BODY)
    assert (counters["committed"], counters["errors"], counters["recovery_pending"]) == (0, 0, 2)
    assert sorted(collector.documents(repo).values()) == [("1", "107"), ("2", "102")]


def test_ordinance_body_older_than_a_lost_document_is_an_error(tmp_path, monkeypatch):
    """The commit messages do not show the newer version here, and the work tree has an older document."""
    collector = Collector("ordinances", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    renamed = ("1", "107", "새이름", "20220101", "일부개정")
    assert collector.run(repo, FIRST, OTHER, renamed)["committed"] == 1
    git(repo, "checkout", "-q", "HEAD^", "--", ".")
    git(repo, "commit", "-q", "-m", "two documents")
    document(repo, "새이름").unlink()
    before = git(repo, "rev-parse", "HEAD")
    counters = collector.run(repo, FIRST, OTHER, BODY, renamed)
    assert (counters["committed"], counters["errors"]) == (0, 1)
    assert git(repo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("selected", [True, False])
def test_full_rule_update_publishes_only_a_selected_body_after_a_repeal(tmp_path, monkeypatch, selected):
    collector = Collector("admrules", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", OTHER, REPEAL)
    details = {revision[1]: ADMRULE.format(**dict(zip(("id", "serial", "name", "date", "kind"), revision))).encode()
               for revision in (BODY, REPEAL)}
    monkeypatch.setattr(collector.module.cache, "get_detail", lambda serial, **kwargs: details[serial])
    counters = collector.module.import_from_cache(repo, serials=list(details), commit=True, original_publications={},
                                                 selected_serials={BODY[1]} if selected else set())
    assert (counters["committed"], counters.get("recovery_pending", 0)) == ((1, 0) if selected else (0, 1))


def test_first_import_of_a_sha256_repository(tmp_path, monkeypatch):
    collector = Collector("ordinances", monkeypatch)  # The administrative rule import reads only SHA-1 history.
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", "--object-format=sha256", str(repo)], check=True)
    with monkeypatch.context() as patch:
        stop_once(patch, "commit", kill=False)
        assert collector.run(repo, FIRST)["errors"] == 1
    assert git(repo, "status", "--porcelain") == ""
    assert collector.run(repo, FIRST, RENAME)["committed"] == 2
    assert names(repo) == ["새이름"]


def test_failed_revision_keeps_the_changes_of_the_user(tmp_path, monkeypatch, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    target = document(repo, "대상")
    text = target.read_text()
    target.write_text(text + "스테이지한 변경\n")
    git(repo, "add", "-A")
    target.write_text(text + "작업 트리의 변경\n")
    document(repo, "다른문서").unlink()
    index, status = git(repo, "ls-files", "-s"), git(repo, "status", "--porcelain")
    for revision in (BODY, RENAME, REPEAL):
        with monkeypatch.context() as patch:
            stop_once(patch, "commit", kill=False)
            assert collector.run(repo, FIRST, revision)["errors"] == 1
        assert target.read_text() == text + "작업 트리의 변경\n"
        assert (git(repo, "ls-files", "-s"), git(repo, "status", "--porcelain")) == (index, status)


def test_failure_after_a_commit_does_not_restore_an_old_staged_change(tmp_path, monkeypatch, collector):
    """The first commit replaces the staged change of the user. The second revision fails."""
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    target = document(repo, "대상")
    target.write_text(target.read_text() + "스테이지한 변경\n")
    git(repo, "add", "-A")
    real, commits = subprocess.run, []

    def run(args, *rest, **kwargs):
        if args[0] == "git" and "commit" in args:
            commits.append(args)
            if len(commits) == 2:
                return subprocess.CompletedProcess(args, 128, *(("", "") if kwargs.get("text") else (b"", b"")))
        return real(args, *rest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", run)
        counters = collector.run(repo, FIRST, OTHER, BODY, ("1", "111", "대상", "20200901", "일부개정"))
    assert (counters["committed"], counters["errors"]) == (1, 1)
    assert git(repo, "status", "--porcelain") == ""


def test_interrupted_revision_is_put_back(tmp_path, monkeypatch, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    with monkeypatch.context() as patch:
        name = {"ordinances": "commit_ordinance", "admrules": "commit_admrule"}[collector.corpus]
        patch.setattr(collector.module, name, lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            collector.run(repo, FIRST, OTHER, RENAME)
    assert document(repo, "대상").is_file()
    assert git(repo, "status", "--porcelain") == ""


def test_error_after_the_commit_keeps_the_new_document(tmp_path, monkeypatch, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    with monkeypatch.context() as patch:
        patch.setattr("core.publication.remember_commit", lambda *args: 1 / 0)
        try:
            assert collector.run(repo, FIRST, OTHER, RENAME)["errors"] == 1
        except PublicationReadError:
            pass
    assert names(repo) == ["다른문서", "새이름"]
    assert document(repo, "새이름").is_file()
    assert git(repo, "status", "--porcelain") == ""


def test_failure_in_a_merge_conflict_does_not_stage_a_deletion(tmp_path, collector):
    """Git refuses each commit of this state. The stages of the conflict are lost, but the document is not."""
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    target = document(repo, "대상")
    text = target.read_text()
    git(repo, "checkout", "-q", "-b", "side")
    for branch in ("side", "main"):
        git(repo, "checkout", "-q", branch)
        target.write_text(text + f"{branch}\n")
        git(repo, "commit", "-q", "-a", "-m", branch)
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "merge", "-q", "side")
    conflict = target.read_text()
    assert collector.run(repo, FIRST, OTHER, RENAME)["errors"] == 1
    assert target.read_text() == conflict
    assert git(repo, "diff", "--cached", "--name-status") == ""


def test_failed_restore_is_logged_and_the_first_error_stays(tmp_path, monkeypatch, collector, caplog):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    with monkeypatch.context() as patch:
        wrap_git(tmp_path, patch, '*" commit "*|*" update-index "*', "exit 128")
        assert collector.run(repo, FIRST, OTHER, REPEAL)["errors"] == 1
    assert [str(record.exc_info[1])[:10] for record in caplog.records if record.exc_info] == ["Cannot che", "git commit"]
    assert collector.run(repo, FIRST, OTHER, REPEAL)["committed"] == 1
    assert names(repo) == ["다른문서"]


def test_refused_older_revision_does_not_stop_later_revisions(tmp_path, collector):
    newer = ("1", "107", "대상", "20210201", "일부개정")
    repo = seeded(collector, tmp_path / "repo", newer, OTHER)
    counters = collector.run(repo, newer, OTHER, REPEAL, SECOND)
    assert (counters["committed"], counters["errors"] + counters.get("recovery_pending", 0)) == (1, 1)
    assert names(repo) == ["다른문서"]


def test_killed_new_file_does_not_stop_the_repeal(tmp_path, monkeypatch, collector):
    """The next run does not have the revision that wrote the file."""
    for command in ("add", "commit"):
        repo = seeded(collector, tmp_path / command, FIRST, OTHER)
        with monkeypatch.context() as patch:
            stop_once(patch, command, kill=True)
            with pytest.raises(Killed):
                collector.run(repo, FIRST, OTHER, RENAME)
        assert collector.run(repo, FIRST, OTHER, REPEAL)["committed"] == 1
        assert names(repo) == ["다른문서"]
        assert git(repo, "status", "--porcelain") == ""


def test_first_commit_keeps_the_index_of_the_user(tmp_path, monkeypatch, collector):
    path = document(seeded(collector, tmp_path / "other", FIRST), "대상").relative_to(tmp_path / "other")
    repo = new_repo(tmp_path / "repo")
    (repo / path).parent.mkdir(parents=True)
    (repo / path).write_text("스테이지한 파일\n")
    git(repo, "add", "-A")
    index = git(repo, "ls-files", "-s")
    with monkeypatch.context() as patch:
        stop_once(patch, "commit", kill=False)
        assert collector.run(repo, FIRST)["errors"] == 1
    assert (git(repo, "ls-files", "-s"), git(repo, "status", "--porcelain")[0]) == (index, "A")


def test_ordinance_does_not_take_the_path_of_a_lost_document(tmp_path, monkeypatch):
    collector = Collector("ordinances", monkeypatch)
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    document(repo, "대상").unlink()
    assert collector.run(repo, ("3", "150", "대상", "20210601", "제정"))["committed"] == 1
    assert sorted(collector.documents(repo).values()) == [("1", "101"), ("2", "102"), ("3", "150")]


def test_import_reads_a_repository_with_a_file_named_head(tmp_path, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    (repo / "HEAD").write_text("file")
    git(repo, "add", "HEAD")
    git(repo, "commit", "-q", "-m", "file")
    assert collector.run(repo, FIRST, OTHER, REPEAL)["committed"] == 1
    assert names(repo) == ["다른문서"]


@pytest.mark.parametrize("staged", [False, True])
def test_repeal_deletes_a_lost_document_from_before_1970(tmp_path, collector, staged):
    first = ("1", "101", "대상", "19600101", "제정")
    repo = seeded(collector, tmp_path / "repo", first, OTHER)
    document(repo, "대상").unlink()
    if staged:
        git(repo, "add", "-u")
    counters = collector.run(repo, first, OTHER, ("1", "103", "대상", "19650101", "폐지"))
    assert (counters["committed"], counters["errors"]) == (1, 0)
    assert names(repo) == ["다른문서"]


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


def test_repeal_deletes_all_lost_files_of_one_identity(tmp_path, collector):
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


def test_revision_keeps_a_file_that_is_back_at_a_lost_path(tmp_path, collector):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    target = document(repo, "대상")
    target.unlink()
    guard = RevisionGuard(repo, collector.module._document_key, {}, commit=True)
    assert set(guard.lost_owners().values()) == {"1"}
    target.write_text("다른 문서")
    with guard.revision("1", ("2021-01-01", 103)) as stale_paths:
        assert stale_paths == []
    assert target.read_text() == "다른 문서"


def test_repeal_keeps_a_newer_lost_revision(tmp_path, collector):
    newer = ("1", "107", "대상", "20220101", "일부개정")
    repo = seeded(collector, tmp_path / "repo", newer, OTHER)
    document(repo, "대상").unlink()
    counters = collector.run(repo, newer, OTHER, REPEAL)
    assert (counters["committed"], counters["errors"] + counters.get("recovery_pending", 0)) == (0, 1)
    assert names(repo) == ["다른문서", "대상"]


def test_repeal_older_than_a_lost_revision_keeps_both_documents(tmp_path, collector):
    """An earlier version of the import could leave two documents of one identity in HEAD."""
    renamed = ("1", "107", "새이름", "20220101", "일부개정")
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER, renamed)
    git(repo, "checkout", "-q", "HEAD^", "--", ".")
    git(repo, "commit", "-q", "-m", "two documents")
    assert names(repo) == ["다른문서", "대상", "새이름"]
    document(repo, "새이름").unlink()
    counters = collector.run(repo, FIRST, OTHER, REPEAL, renamed)
    assert (counters["committed"], counters["errors"] + counters.get("recovery_pending", 0)) == (0, 1)
    assert names(repo) == ["다른문서", "대상", "새이름"]


def lost(repo: Path) -> dict:
    return lost_documents(repo, "HEAD", lambda fields: (str(fields.get("id") or ""), (fields.get("version", 0),)))


def test_lost_documents_are_in_head_and_not_in_the_work_tree(tmp_path):
    repo = new_repo(tmp_path / "repo")
    for name, identity in (("a", "a"), ("b", "a"), ("c", ""), ("d", "d")):
        (repo / name).mkdir()
        (repo / name / "본문.md").write_text(f"---\nid: {identity}\nversion: 1\n---\n")
        (repo / name / "별표.md").write_text("---\nid: a\n---\n")  # Not a document.
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "fixture")
    assert lost(repo) == {}
    for path in repo.glob("[a-c]/*.md"):
        path.unlink()
    git(repo, "add", "-u", "b")
    git(repo, "rm", "-q", "--cached", "d/본문.md")  # The index lost it, but the work tree has it.
    assert lost(repo) == {"a": {"a/본문.md": (1,), "b/본문.md": (1,)}}


def test_lost_document_with_an_invalid_date_does_not_stop_the_import(tmp_path, monkeypatch):
    collector = Collector("ordinances", monkeypatch)  # The administrative rule import refuses such a history.
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    (repo / "가").mkdir()
    (repo / "가/본문.md").write_text("---\n공포일자: 2025-02-30\n---\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "invalid date")
    (repo / "가/본문.md").unlink()
    assert collector.run(repo, FIRST, OTHER, RENAME)["committed"] == 1


@pytest.mark.parametrize("command", ["diff-index", "cat-file blob"])
def test_failed_lookup_is_not_an_empty_list(tmp_path, monkeypatch, collector, command):
    repo = seeded(collector, tmp_path / "repo", FIRST, OTHER)
    document(repo, "대상").unlink()
    head = git(repo, "rev-parse", "HEAD")
    with monkeypatch.context() as patch:
        wrap_git(tmp_path, patch, f'*" {command} "*', "kill -KILL $$")
        with pytest.raises(PublicationReadError, match=rf"^Cannot check the documents of the import: git {command.split()[0]} \(signal SIGKILL\)$"):
            collector.run(repo, FIRST, OTHER, REPEAL)
    assert git(repo, "rev-parse", "HEAD") == head
