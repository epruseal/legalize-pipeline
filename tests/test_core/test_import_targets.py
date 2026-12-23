"""#165, #166, #167: the order of early documents, the paths of other identities, and the repository of an import."""

import pytest

from admrules import import_admrules, update as admrule_update
from core.git_engine import require_own_repository
from ordinances import import_ordinances, update as ordinance_update
from tests.git_fault import git, new_repo, wrap_git
from tests.test_core.test_revision_guard import FIRST, OTHER, Collector, collector, document, names, seeded

__all__ = ["collector"]
SAME_NAME = ("3", "150", "대상", "20210101", "제정")


def reported(counters: dict) -> int:
    return counters["errors"] + counters.get("recovery_pending", 0)


@pytest.mark.parametrize("kind", ["일부개정", "폐지"])
def test_next_revision_before_1970_is_published(tmp_path, collector, kind):
    repo = new_repo(tmp_path / "repo")
    first, second = ("1", "101", "대상", "19600101", "제정"), ("1", "110", "대상", "19650101", kind)
    counters = collector.run(repo, first, OTHER, second)
    assert (counters["committed"], reported(counters)) == (3, 0)
    assert sorted(collector.documents(repo).values()) == ([] if kind == "폐지" else [("1", "110")]) + [("2", "102")]
    counters = collector.run(repo, first, OTHER, second)
    assert (counters["committed"], reported(counters)) == (0, 0)


def test_late_revision_before_1970_does_not_replace_a_newer_document(tmp_path, collector):
    repo = seeded(collector, tmp_path / "repo", ("1", "102", "대상", "19650101", "제정"))
    counters = collector.run(repo, ("1", "103", "대상", "19600101", "일부개정"))
    assert (counters["committed"], reported(counters)) == (0, 1)
    assert list(collector.documents(repo).values()) == [("1", "102")]


@pytest.mark.parametrize("original", ["", "99999999"])
@pytest.mark.parametrize(("module", "name", "date"), [(import_ordinances, "자치법규", "공포일자"), (import_admrules, "행정규칙", "발령일자")])
def test_unreadable_source_date_uses_the_corrected_date(module, name, date, original):
    fields = {f"{name}ID": "1", f"{name}일련번호": "5", date: "1970-01-01", f"{date}원문": original}
    assert module._document_key(fields) == ("1", ("1970-01-01", 5))


def work_tree(repo) -> list[str]:
    return sorted(path.parent.name for path in repo.rglob("본문.md"))


@pytest.mark.parametrize(("commit", "lost"), [(True, False), (True, True), (False, False)], ids=["commit", "lost", "no-commit"])
def test_rule_does_not_take_the_path_of_another_identity(tmp_path, monkeypatch, commit, lost):
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", FIRST, OTHER)
    if lost:
        document(repo, "대상").unlink()
    assert rules.run(repo, SAME_NAME, commit=commit)["written"] == 1
    assert work_tree(repo) == sorted(["다른문서", "대상_150"] + ["대상"] * (not lost))
    assert reported(rules.run(repo, SAME_NAME)) == 0
    assert sorted(rules.documents(repo).values()) == [("1", "101"), ("2", "102"), ("3", "150")]


def test_rule_import_reserves_each_document_of_one_identity(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", FIRST, OTHER)
    source = document(repo, "대상")
    for name in ("가", "하"):  # One before and one after the first document in path order.
        copy = source.parent.with_name(name) / source.name
        copy.parent.mkdir()
        copy.write_bytes(source.read_bytes())
    revisions = [(str(n), str(150 + n), name, "20210101", "제정") for n, name in enumerate(["가", "대상", "하"], 3)]
    assert rules.run(repo, *revisions, commit=False)["written"] == 3
    assert work_tree(repo) == sorted(["가", "다른문서", "대상", "하", "가_153", "대상_154", "하_155"])


def test_rule_import_without_a_repository_keeps_both_documents(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    for revision in (FIRST, SAME_NAME):
        assert rules.run(tmp_path / "out", revision, commit=False)["written"] == 1
    assert work_tree(tmp_path / "out") == ["대상", "대상_150"]


@pytest.mark.parametrize("change", [("1", "140", "새이름", "20200601", "일부개정"), ("1", "140", "대상", "20200601", "폐지")],
                         ids=["rename", "repeal"])
def test_rule_path_stays_reserved_when_its_owner_leaves(tmp_path, monkeypatch, change):
    """The ordinance import and a rebuild give the same suffix."""
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", FIRST, OTHER)
    counters = rules.run(repo, change, SAME_NAME)
    assert (counters["committed"], reported(counters)) == (2, 0)
    assert names(repo) == sorted(["다른문서", "대상_150"] + ["새이름"] * (change[4] != "폐지"))


def test_rebuild_does_not_keep_the_paths_of_an_earlier_render(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    repo = new_repo(tmp_path / "repo")
    newest = ("1", "103", "대상", "20220101", "일부개정")
    rules.run(repo, newest, commit=False)
    counters = rules.run(repo, ("2", "101", "대상", "20200101", "제정"), ("1", "102", "대상", "20210101", "제정"), newest)
    assert (counters["committed"], reported(counters)) == (3, 0)
    assert {path.split("/")[-2]: owner for path, owner in rules.documents(repo).items()} == {
        "대상": ("2", "101"), "대상_103": ("1", "103")}


def test_import_without_a_commit_does_not_read_the_index(tmp_path, collector):
    repo = new_repo(tmp_path / "repo", commit="first")
    (repo / ".git/index").write_bytes(b"damaged")
    assert collector.run(repo, FIRST, commit=False)["written"] == 1


def test_rule_import_without_a_detail_does_not_read_the_repository(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo", commit="first")
    (repo / ".git/index").write_bytes(b"damaged")
    monkeypatch.setattr(import_admrules.cache, "get_detail", lambda serial: None)
    assert import_admrules.import_from_cache(repo, serials=["1"], commit=True)["skipped"] == 1


@pytest.fixture(params=["no .git", "empty .git"])
def folder(request, tmp_path):
    """A folder in a parent repository, without its own repository."""
    parent = new_repo(tmp_path / "parent", commit="parent")
    if request.param == "empty .git":
        (parent / "sub/.git").mkdir(parents=True)
    return parent / "sub"


def unchanged(folder) -> bool:
    files = [path.name for path in folder.iterdir()] if folder.exists() else []
    return git(folder.parent, "log", "--format=%s") == "parent" and files in ([], [".git"]) and folder.exists() == bool(files)


def test_import_does_not_commit_to_a_parent_repository(collector, folder):
    with pytest.raises(ValueError, match="not the top of its own Git repository"):
        collector.run(folder, FIRST)
    assert unchanged(folder)


def test_import_does_not_commit_the_files_of_another_work_tree(tmp_path, collector):
    repo = new_repo(tmp_path / "repo", commit="first")
    (tmp_path / "other").mkdir()
    git(repo, "config", "core.worktree", str(tmp_path / "other"))
    with pytest.raises(ValueError, match="not the top of its own Git repository"):
        collector.run(repo, FIRST)
    assert [path.name for path in repo.iterdir()] == [".git"]


def test_damaged_repository_is_refused_in_the_current_folder(tmp_path, monkeypatch):
    repo = new_repo(tmp_path / "repo")
    (repo / ".git/HEAD").unlink()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.chdir(repo)
    with pytest.raises(ValueError, match="not the top of its own Git repository"):
        require_own_repository(repo)


def test_symbolic_link_to_a_repository_is_accepted(tmp_path):
    new_repo(tmp_path / "저장소")
    (tmp_path / "link").symlink_to(tmp_path / "저장소")
    require_own_repository(tmp_path / "link")


@pytest.mark.parametrize("update", [ordinance_update, admrule_update], ids=["ordinances", "admrules"])
def test_update_checks_the_repository_before_it_collects(monkeypatch, folder, update):
    """The full rule update imports into a candidate worktree. The import does not see this folder."""
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: pytest.fail("the update collected"))
    with pytest.raises(ValueError, match="not the top of its own Git repository"):
        update.run(repo=folder, commit=True)
    assert unchanged(folder)


def test_import_without_a_commit_accepts_a_folder_of_a_parent_repository(collector, folder):
    assert collector.run(folder, FIRST, commit=False)["written"] == 1
    assert git(folder.parent, "log", "--format=%s") == "parent"


def test_import_commits_to_a_linked_worktree(tmp_path, collector):
    parent = new_repo(tmp_path / "parent", commit="parent")
    linked = tmp_path / "linked"
    git(parent, "worktree", "add", "-q", "--detach", str(linked))
    require_own_repository(linked)
    assert collector.run(linked, FIRST)["committed"] == 1
    assert git(parent, "log", "--format=%s") == "parent"


def two_documents(collector, path, older: str, newer: str):
    """Make a repository with two documents of one identity. An old import left the first one (#169)."""
    repo = seeded(collector, path, ("1", "101", older, "20200101", "제정"), OTHER)
    source = document(repo, older)
    content = source.read_bytes()
    assert collector.run(repo, ("1", "110", newer, "20210101", "일부개정"))["committed"] == 1
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "old document")
    return repo


@pytest.fixture(params=["가나", "나가"])
def ordinances(request, tmp_path, monkeypatch):
    """The collector, a repository with two documents, and their names. The folder order must not have an effect."""
    collector = Collector("ordinances", monkeypatch)
    return collector, two_documents(collector, tmp_path / "repo", *request.param), *request.param


@pytest.mark.parametrize("target", ["older", "newer", "다", "repeal"])
def test_ordinance_revision_deletes_each_older_document(ordinances, target):
    collector, repo, older, newer = ordinances
    name = {"older": older, "newer": newer, "repeal": newer}.get(target, target)
    counters = collector.run(repo, ("1", "130", name, "20220101", "폐지" if target == "repeal" else "일부개정"))
    assert (counters["committed"], counters["errors"]) == (1, 0)
    left = target != "repeal"
    assert sorted(collector.documents(repo).values()) == [("1", "130")] * left + [("2", "102")]
    assert work_tree(repo) == sorted([name] * left + ["다른문서"])
    assert git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("kind", ["일부개정", "폐지"])
def test_ordinance_between_two_documents_does_not_replace_the_newer_one(ordinances, kind):
    collector, repo, older, newer = ordinances
    tip = git(repo, "rev-parse", "HEAD")
    for name in (older, newer):
        assert collector.run(repo, ("1", "105", name, "20200601", kind))["errors"] == 1
    assert git(repo, "rev-parse", "HEAD") == tip and git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "no-commit"])
def test_ordinance_does_not_take_a_path_of_another_identity(ordinances, commit):
    collector, repo, older, newer = ordinances
    counters = collector.run(repo, ("3", "150", older, "20220101", "제정"), ("4", "151", newer, "20220101", "제정"), commit=commit)
    assert (counters["written"], counters["errors"]) == (2, 0)
    assert work_tree(repo) == sorted(["가", "나", "다른문서", f"{older}_150", f"{newer}_151"])


def test_both_ordinance_documents_come_back_when_the_commit_fails(ordinances, tmp_path, monkeypatch):
    collector, repo, *_ = ordinances
    revision = ("1", "130", "다", "20220101", "일부개정")
    with monkeypatch.context() as patch:
        wrap_git(tmp_path, patch, '*" commit "*', "exit 128")
        assert collector.run(repo, revision)["errors"] == 1
    assert work_tree(repo) == ["가", "나", "다른문서"] and git(repo, "status", "--porcelain") == ""
    assert collector.run(repo, revision)["errors"] == 0
    assert work_tree(repo) == ["다", "다른문서"]


@pytest.mark.parametrize("serial", ["100", "130"])
def test_ordinance_render_does_not_delete_a_document_or_check_the_order(ordinances, serial):
    collector, repo, *_ = ordinances
    counters = collector.run(repo, ("1", serial, "다", "20190101" if serial == "100" else "20220101", "일부개정"), commit=False)
    assert (counters["written"], counters["errors"]) == (1, 0)
    assert work_tree(repo) == ["가", "나", "다", "다른문서"]


@pytest.mark.parametrize("order", ["가나", "나가"])
def test_rule_between_two_documents_does_not_replace_the_newer_one(tmp_path, monkeypatch, order):
    """The import knows only one of the two documents (#49)."""
    rules = Collector("admrules", monkeypatch)
    repo = two_documents(rules, tmp_path / "repo", *order)
    assert reported(rules.run(repo, ("1", "105", order[1], "20200601", "일부개정"))) == 1
    assert ("1", "110") in rules.documents(repo).values()


@pytest.mark.parametrize("name", ["대상", "새이름"])
def test_render_does_not_hide_a_newer_rule_of_head(tmp_path, monkeypatch, name):
    """The work tree lost a document, and a render without a commit took its path (#171)."""
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", ("1", "110", "대상", "20210101", "제정"))
    document(repo, "대상").unlink()
    assert rules.run(repo, FIRST, commit=False)["written"] == 1
    assert reported(rules.run(repo, ("1", "105", name, "20200601", "일부개정"))) == 1
    assert list(rules.documents(repo).values()) == [("1", "110")]


def test_rule_newer_than_a_hidden_document_is_published(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", ("1", "110", "대상", "20210101", "제정"))
    document(repo, "대상").unlink()
    assert rules.run(repo, FIRST, commit=False)["written"] == 1
    assert rules.run(repo, ("1", "130", "대상", "20220101", "일부개정"))["committed"] == 1
    assert list(rules.documents(repo).values()) == [("1", "130")]


def test_render_does_not_hide_a_rule_of_another_identity(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", FIRST)
    document(repo, "대상").unlink()
    assert rules.run(repo, SAME_NAME, commit=False)["written"] == 1
    assert reported(rules.run(repo, SAME_NAME)) == 1
    assert list(rules.documents(repo).values()) == [("1", "101")]
    git(repo, "checkout", "-q", "--", ".")
    assert reported(rules.run(repo, SAME_NAME)) == 0
    assert sorted(rules.documents(repo).values()) == [("1", "101"), ("3", "150")]


@pytest.mark.parametrize("name", ["대상", "새이름"])
@pytest.mark.parametrize("kind", ["일부개정", "폐지"])
@pytest.mark.parametrize(("serial", "date"), [("105", "20200601"), ("130", "20220101")], ids=["past", "new"])
def test_rule_behind_the_file_of_another_rule_waits(tmp_path, monkeypatch, serial, date, kind, name):
    """A render put another rule at the path of the only document of the identity (#171)."""
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", ("1", "110", "대상", "20210101", "제정"))
    document(repo, "대상").unlink()
    assert rules.run(repo, SAME_NAME, commit=False)["written"] == 1
    tip = git(repo, "rev-parse", "HEAD")
    for _ in range(2):
        counters = rules.run(repo, ("1", serial, name, date, kind))
        assert (counters["errors"], counters.get("recovery_pending", 0)) == (1, 0)
    assert git(repo, "rev-parse", "HEAD") == tip and work_tree(repo) == ["대상"]
    git(repo, "checkout", "-q", "--", ".")
    assert reported(rules.run(repo, ("1", serial, name, date, kind))) == (serial == "105")
    assert list(rules.documents(repo).values()) == ([("1", "110")] if serial == "105" else [("1", "130")] * (kind != "폐지"))


def test_rule_replaces_its_own_file_without_front_matter(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", FIRST)
    document(repo, "대상").write_text("")
    assert reported(rules.run(repo, ("1", "120", "대상", "20210601", "폐지"))) == 1
    assert rules.run(repo, ("1", "130", "대상", "20220101", "일부개정"))["committed"] == 1
    assert list(rules.documents(repo).values()) == [("1", "130")]


@pytest.mark.parametrize("newline", ["\n", "&#13;", "&#13;&#10;"], ids=["LF", "CR", "CRLF"])
def test_repeal_of_a_rule_with_a_newline_in_its_name_is_read_again(tmp_path, monkeypatch, newline):
    """The evidence did not read a message with a title of two lines (#175)."""
    rules = Collector("admrules", monkeypatch)
    name = f"대{newline}상"
    repo = seeded(rules, tmp_path / "repo", ("1", "101", name, "20200101", "제정"), ("1", "110", name, "20210101", "폐지"))
    assert git(repo, "log", "-1", "--format=%B").splitlines()[:2] == ["고시: 대 상 (110)", ""]
    tip = git(repo, "rev-parse", "HEAD")
    assert rules.run(repo, ("1", "110", name, "20210101", "폐지"))["committed"] == 0
    assert reported(rules.run(repo, ("1", "105", name, "20200601", "일부개정"))) == 1
    assert git(repo, "rev-parse", "HEAD") == tip and rules.documents(repo) == {}


def test_rule_message_keeps_the_spaces_of_the_name():
    fields = {"행정규칙ID": "1", "행정규칙일련번호": "101", "행정규칙종류": "고시", "행정규칙명": " 대  상\t규정\u2028 ",
              "발령번호": "7", "제개정구분": "제정", "제개정구분코드": "200401"}
    assert import_admrules.build_commit_msg(fields) == (
        "고시:  대  상\t규정\u2028  (7)\n\n행정규칙일련번호: 101\n행정규칙ID: 1\n제개정구분: 제정\n제개정구분코드: 200401")


@pytest.mark.parametrize("corrected", [False, True])
def test_past_repeal_makes_no_commit_when_only_head_has_a_newer_document(tmp_path, collector, corrected):
    repo = seeded(collector, tmp_path / "repo", FIRST, ("1", "110", "대상", "20210101", "일부개정"))
    if corrected:  # The commit messages do not show the newer date.
        repo = seeded(collector, tmp_path / "corrected", FIRST)
        path, date = document(repo, "대상"), {"ordinances": "공포일자", "admrules": "발령일자"}[collector.corpus]
        path.write_text(path.read_text().replace(f"{date}: 2020-01-01", f"{date}: 2021-01-01").replace("'20200101'", "'20210101'"))
        git(repo, "commit", "-q", "-a", "-m", "correct the date")
    document(repo, "대상").unlink()
    tip = git(repo, "rev-parse", "HEAD")
    for _ in range(2):
        assert reported(collector.run(repo, ("1", "105", "대상", "20200601", "폐지"))) == 1
    assert git(repo, "rev-parse", "HEAD") == tip


def test_rule_import_reads_no_blob_when_the_work_tree_is_head(tmp_path, monkeypatch):
    rules = Collector("admrules", monkeypatch)
    repo = seeded(rules, tmp_path / "repo", FIRST, OTHER)
    monkeypatch.setattr("core.publication.read_blob", lambda *args: pytest.fail("the import read a blob"))
    assert rules.run(repo, ("1", "110", "대상", "20210101", "일부개정"), ("2", "111", "새이름", "20210102", "일부개정"))["committed"] == 2
