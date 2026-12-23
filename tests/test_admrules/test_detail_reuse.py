"""One update reads and renders each unchanged detail once, and compares blob IDs after that (#201)."""

import json
from collections import Counter

import pytest

from admrules import cache, snapshot, source_run, update
from admrules.converter import xml_to_markdown
from admrules.import_admrules import _current_documents, import_from_cache
from admrules.snapshot import RebuildRequired
from core.attachments import AttachmentCacheError
from core.publication import PublicationReadError, publication_state
from tests.git_fault import wrap_git
from tests.test_admrules.test_snapshot import detail, git, source_row
from tests.test_admrules.test_source_run import conflict  # noqa: F401


@pytest.fixture
def settled(conflict, monkeypatch):  # noqa: F811
    """A repository with three published current rules that need no change."""
    for serial in ("2", "3"):
        cache.put_detail(serial, detail(serial, name=f"규정 {serial}").replace(b"123", b"50" + serial.encode()))
    import_from_cache(conflict.repo, serials=["2", "3"], commit=True)
    conflict.response = conflict.second
    rows = [source_row("1"), *({**source_row(serial), "행정규칙ID": "50" + serial} for serial in ("2", "3"))]
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: rows)
    assert update.run(repo=conflict.repo, commit=True)["errors"] == 0
    conflict.calls.clear()
    return conflict


def started(repo):
    run = source_run.SourceRun(publication_state(repo))
    return run, source_run.active.set(run)


def test_unchanged_detail_is_read_and_rendered_once(settled, monkeypatch):
    reads, renders = Counter(), Counter()
    read, render = cache.get_detail, xml_to_markdown

    def counted(raw, *args):
        renders[cache.validate_detail(raw)] += 1
        return render(raw, *args)

    monkeypatch.setattr(cache, "get_detail", lambda serial: reads.update([serial]) or read(serial))
    monkeypatch.setattr(source_run, "xml_to_markdown", counted)
    monkeypatch.setattr("core.publication.read_blob", lambda repo, oid: pytest.fail("read a document with a known body"))
    head = git(settled.repo, "rev-parse", "HEAD")
    assert update.run(repo=settled.repo, commit=True)["errors"] == 0
    assert git(settled.repo, "rev-parse", "HEAD") == head and settled.calls == []
    assert reads == renders == {"1": 1, "2": 1, "3": 1}


def test_run_reads_the_same_documents_from_head(settled):
    keep = ("행정규칙ID", "행정규칙일련번호", "발령일자", "시행일자", "제개정구분", "본문출처")
    plain = {(identity, path): {key: fields.get(key) for key in keep} for identity, path, fields in _current_documents(settled.repo)}
    run, token = started(settled.repo)
    try:
        for serial in ("1", "2"):
            run.detail(serial)  # The third document has an unknown body.
        assert {(identity, path): {key: fields.get(key) for key in keep}
                for identity, path, fields in _current_documents(settled.repo)} == plain
        blobs = source_run.document_blobs(settled.repo)
        assert all(blobs(path) == source_run.blob_id((settled.repo / path).read_bytes()) for _, path in plain)
    finally:
        source_run.active.reset(token)
    assert len(plain) == 3


def test_new_response_and_new_collection_replace_the_first_reading(settled):
    run, token = started(settled.repo)
    try:
        first = run.detail("1").blob
        changed = detail("1", name="다시 받은 규정")
        run.capture("1", changed)
        assert run.detail("1").metadata["행정규칙명"] == "다시 받은 규정"
        assert run.detail("1").blob == source_run.blob_id(xml_to_markdown(changed).encode()) != first
        run.restart()
        assert run.detail("1").blob == first
    finally:
        source_run.active.reset(token)


def test_changed_file_cannot_give_a_document(settled):
    """The cache can change after the first reading. A second rendering must use the same XML."""
    run, token = started(settled.repo)
    try:
        run.detail("1")
        cache.put_detail("1", detail("1", name="바뀐 파일"))
        with pytest.raises(RebuildRequired, match="Changed source XML: 1"):
            run.detail("1").render()
    finally:
        source_run.active.reset(token)


def test_early_rendering_error_waits_for_the_step_that_needs_the_body(settled, monkeypatch):
    """The source replaces a detail whose attachment is damaged. The update requests it before it needs the old body."""
    settled.response = detail("1", name="새 이름")
    rows = [{**source_row("1"), "행정규칙명": "새 이름"}]
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: rows)
    old, render = cache.get_detail("1"), xml_to_markdown

    def damaged(raw, *args):
        if raw == old:
            raise AttachmentCacheError("damaged")
        return render(raw, *args)

    monkeypatch.setattr(source_run, "xml_to_markdown", damaged)
    run, token = started(settled.repo)
    try:
        run.detail("1")
        with pytest.raises(AttachmentCacheError):
            assert run.detail("1").blob
        snapshot._refresh_changed_details({"123": "1"}, settled.repo, {"123": (settled.new.relative_to(settled.repo).as_posix(), {})},
                                          set(), 1, set(), {"123"})
        assert settled.calls == ["1"] and run.detail("1").metadata["행정규칙명"] == "새 이름"
    finally:
        source_run.active.reset(token)


def test_attachment_preparation_renders_again(settled, monkeypatch):
    run, token = started(settled.repo)
    try:
        before = run.detail("1").blob
        monkeypatch.setattr(source_run, "xml_to_markdown", lambda raw, *args: xml_to_markdown(raw) + "\n## 첨부\n")
        assert run.detail("1").blob == before
        run.forget_rendering()
        assert run.detail("1").blob != before
    finally:
        source_run.active.reset(token)


def test_update_forgets_the_rendering_after_the_preparation(settled, monkeypatch):
    calls = []
    monkeypatch.setattr(update, "configure_preparation_rendering", lambda: None)
    monkeypatch.setattr(update, "prepare_attachments", lambda *args: calls.append("prepare"))
    monkeypatch.setattr(source_run.SourceRun, "forget_rendering", lambda self: calls.append("forget"))
    update.run(repo=settled.repo, commit=True, attachment_preparation=object())
    assert calls == ["prepare", "forget"]


def test_changed_work_tree_stops_before_the_first_request(settled, monkeypatch):
    """The run reads the current documents from HEAD, so the work tree must show the same documents."""
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: pytest.fail("requested the list"))
    settled.new.write_text("바뀐 문서")
    with pytest.raises(RuntimeError, match="requires a clean worktree"):
        update.run(repo=settled.repo, commit=True)


def test_run_reads_the_original_of_a_returning_document(settled, tmp_path, monkeypatch):
    """The comparison reads the original blob. An ID alone does not show that the object is readable."""
    wrap_git(tmp_path, monkeypatch, '*" cat-file blob "*', "exit 128")
    selection = {"schema_version": 1, "observed_on": "2025-01-02", "rules": {"502": "2"}, "required_body_ids": [], "refreshed_details": 0}
    run, token = started(settled.repo)
    try:
        for serial in ("1", "2", "3"):
            run.detail(serial)
        repo = settled.repo
        git(repo, "rm", "-q", next(path for identity, path, _ in _current_documents(repo) if identity == "502"))
        git(repo, "commit", "-qm", "build(admrules): 현행 트리 생성")
        run.leaving = {"123", "503"}
        (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(selection))
        with pytest.raises(PublicationReadError, match="Cannot read original publication"):
            snapshot.reconcile_published_selection(repo, selection)
    finally:
        source_run.active.reset(token)
