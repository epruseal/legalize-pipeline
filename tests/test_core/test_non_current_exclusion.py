"""Old 비현행 제외 deletions are not repeal evidence (#112)."""
import subprocess

import pytest

from admrules import source_run
from admrules.snapshot import RebuildRequired
from core import publication
from core.compiler_handoff import CompilerHandoffError, _check_build_revisions

PATH = "국무총리/국가데이터처/고시/통계작성의 변경 승인(협의) 고시(김천시기본통계)/본문.md"
OLD, NEW = "2100000277698", "2100000288166"
EXCLUSION = (f"비현행 제외: 통계작성의 변경 승인(협의) 고시(김천시기본통계) (2026-778)\n\n"
             f"행정규칙일련번호: {NEW}\n행정규칙ID: 96800\n비현행 제외 행정규칙일련번호: {NEW}\n")


@pytest.mark.parametrize("message,excluded", [
    (EXCLUSION, True),
    (EXCLUSION.replace("\n", "\r\n"), True),
    # A wrong title keeps the old reading.
    (EXCLUSION.replace("비현행 제외:", "고시:", 1), False),
    # The exclusion line must name the same serial.
    (EXCLUSION.replace(f"비현행 제외 행정규칙일련번호: {NEW}", "비현행 제외 행정규칙일련번호: 1"), False),
    # The exclusion line must be present.
    (EXCLUSION.replace(f"비현행 제외 행정규칙일련번호: {NEW}\n", ""), False),
    # Two exclusion lines are ambiguous.
    (EXCLUSION + f"비현행 제외 행정규칙일련번호: {NEW}\n", False),
    # Two serial markers are ambiguous.
    (EXCLUSION + f"행정규칙일련번호: {NEW}\n", False),
    # Any amendment marker keeps the repeal reading, also an empty one.
    (EXCLUSION + "제개정구분: 폐지\n", False),
    (EXCLUSION + "제개정구분코드: 200404\n", False),
    (EXCLUSION + "제개정구분:\n", False),
    (EXCLUSION + "제개정구분코드:\n", False),
])
def test_exclusion_needs_all_three_conditions(message, excluded):
    assert publication._non_current_exclusion(message.encode()) is excluded


def body(serial, current):
    return (f"---\n행정규칙ID: '96800'\n행정규칙일련번호: '{serial}'\n현행여부: '{current}'\n---\n"
            f"본문 {serial}\n")


def build(tmp_path, deletion):
    """Repeat the production history of 96800 with the given deletion message."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args])

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    path = repo / PATH
    path.parent.mkdir(parents=True)

    def commit(message, text):
        previous = publication.source_tip(repo)
        if text is None:
            path.unlink()
        else:
            path.write_text(text)
        git("add", "-A")
        git("commit", "-qm", message)
        publication.remember_commit(repo, previous, [path])

    def marked(title, serial):
        return f"{title}\n\n행정규칙일련번호: {serial}\n행정규칙ID: 96800\n"

    commit(marked("고시: 통계 (2025-199)", OLD), body(OLD, "Y"))
    held = publication.publication_state(repo)  # Later commits update this state through remember_commit.
    commit(marked("고시: 통계 (2026-778)", NEW), body(NEW, "N"))
    commit(deletion, None)
    commit(marked("현행 스냅샷: 통계", OLD), body(OLD, "Y"))
    commit(marked("현행 스냅샷: 통계", NEW), body(NEW, "Y"))
    # The same object must reach the final tip. A full reread would make a new state.
    assert held.tip == publication.source_tip(repo)
    incremental = publication.publication_state(repo)
    assert incremental is held
    fresh = publication._publications(str(repo.resolve()), publication.source_tip(repo))
    assert incremental.records == fresh.records
    assert incremental.originals == fresh.originals
    publication.discard_state(repo)
    return repo, fresh


def test_production_history_has_no_repeal_and_starts_a_source_run(tmp_path):
    repo, state = build(tmp_path, EXCLUSION)
    assert len(state.originals[("96800", NEW)]) == 2
    assert publication.revision_evidence(state)[NEW] == {("admrules", "96800")}
    assert ("admrules_repeal", "96800", NEW) not in state.records
    run = source_run.SourceRun(state)
    assert run.targets[NEW] == "96800"


@pytest.mark.parametrize("deletion", [
    EXCLUSION + "제개정구분: 폐지\n",
    EXCLUSION + "제개정구분코드: 200404\n",
    # An ordinary marked deletion of the last path stays an implicit repeal.
    f"고시: 통계 (2026-778)\n\n행정규칙일련번호: {NEW}\n행정규칙ID: 96800\n",
    EXCLUSION.replace(f"비현행 제외 행정규칙일련번호: {NEW}", "비현행 제외 행정규칙일련번호: 1"),
])
def test_other_deletions_keep_the_repeal_record(tmp_path, deletion):
    _, state = build(tmp_path, deletion)
    assert ("admrules_repeal", "96800", NEW) in state.records
    with pytest.raises(RebuildRequired, match=f"Ambiguous source identity or kind: 96800/{NEW}"):
        source_run.SourceRun(state)


def test_empty_commit_with_exclusion_message_is_not_a_repeal(tmp_path):
    # An identity without paths makes an empty marked commit an empty repeal.
    repo, _ = build(tmp_path, EXCLUSION)
    subprocess.check_call(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m",
                           EXCLUSION.replace(NEW, "2100000299999").replace("96800", "99999")])
    subprocess.check_call(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m",
                           EXCLUSION.replace(NEW, "2100000299998").replace("96800", "99999")
                           + "제개정구분코드: 200404\n"])
    state = publication._publications(str(repo.resolve()), publication.source_tip(repo))
    assert not any(record[2] == "2100000299999" for record in state.records)
    assert ("admrules_repeal", "99999", "2100000299998") in state.records


@pytest.mark.parametrize("repeal,accepted", [(False, True), (True, False)])
def test_compiler_handoff_reads_the_revision_as_a_body(tmp_path, repeal, accepted):
    repo, _ = build(tmp_path, EXCLUSION)
    tip = publication.source_tip(repo)
    revisions = [{"identity": "96800", "revision": OLD, "repeal": False},
                 {"identity": "96800", "revision": NEW, "repeal": repeal}]
    try:
        if accepted:
            _check_build_revisions(repo, "admrules", tip, tip, revisions)
        else:
            with pytest.raises(CompilerHandoffError, match="repeal kind differs"):
                _check_build_revisions(repo, "admrules", tip, tip, revisions)
    finally:
        publication.discard_state(repo)
