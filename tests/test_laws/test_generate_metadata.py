"""Tests for laws/generate_metadata.py."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import laws.generate_metadata as gen_meta


@pytest.fixture(autouse=True)
def patch_dirs(tmp_path: Path, monkeypatch):
    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    monkeypatch.setattr(gen_meta, "LAW_REPO", tmp_path)
    monkeypatch.setattr(gen_meta, "METADATA_FILE", tmp_path / "metadata.json")
    monkeypatch.setattr(gen_meta, "STATS_FILE", tmp_path / "stats.json")
    monkeypatch.setattr(gen_meta, "ANOMALIES_FILE", tmp_path / "anomalies.json")
    # generate() reads KR_DIR from laws.config at call time via the imported name
    import laws.config as lconf
    monkeypatch.setattr(lconf, "LAW_REPO", tmp_path)
    monkeypatch.setattr(lconf, "KR_DIR", kr_dir)
    # Also patch the name directly in gen_meta's module namespace
    monkeypatch.setattr(gen_meta, "KR_DIR", kr_dir, raising=False)
    # Redirect failures ledger to tmp_path so tests don't read/write real workspace
    import laws.failures as failures_mod
    monkeypatch.setattr(failures_mod, "FAILED_FILE", tmp_path / ".failed_msts.json")


def _write_law(path: Path, mst: str, title: str, law_type: str = "법률") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = f"""\
---
제목: {title}
법령MST: {mst}
법령구분: {law_type}
법령구분코드: {law_type}
소관부처:
  - 법무부
공포일자: 2024-01-01
시행일자: 2024-01-01
상태: 시행
---

# {title}
"""
    path.write_text(content, encoding="utf-8")


def test_parse_frontmatter(tmp_path: Path):
    path = tmp_path / "kr" / "민법" / "법률.md"
    _write_law(path, "253527", "민법")
    fm = gen_meta.parse_frontmatter(path)
    assert fm is not None
    assert fm["제목"] == "민법"
    assert fm["법령MST"] == 253527


def test_parse_frontmatter_allows_attachment_values_with_dashes(tmp_path: Path):
    path = tmp_path / "kr" / "민법" / "법률.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        """---
제목: 민법
법령MST: 253527
첨부파일:
- 제목: 수수료 --- 기준
  파일링크: https://www.law.go.kr/LSW/flDownload.do?flSeq=1
---

# 민법
""",
        encoding="utf-8",
    )

    fm = gen_meta.parse_frontmatter(path)

    assert fm is not None
    assert fm["첨부파일"][0]["제목"] == "수수료 --- 기준"


def test_parse_frontmatter_no_yaml(tmp_path: Path):
    path = tmp_path / "kr" / "민법" / "법률.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# 민법\n본문\n", encoding="utf-8")
    fm = gen_meta.parse_frontmatter(path)
    assert fm is None


def test_generate_and_build_stats(tmp_path: Path):
    kr_dir = tmp_path / "kr"
    _write_law(kr_dir / "민법" / "법률.md", "253527", "민법", "법률")
    _write_law(kr_dir / "민법" / "시행령.md", "100001", "민법 시행령", "대통령령")

    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "abc commit\ndef commit"
        metadata = gen_meta.generate()

    assert len(metadata) == 2
    assert "253527" in metadata
    assert "100001" in metadata
    assert metadata["253527"]["제목"] == "민법"

    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = "abc commit"
        stats = gen_meta.build_stats(metadata)

    assert stats["total"] == 2
    assert "법률" in stats["types"]
    assert "대통령령" in stats["types"]


def test_duplicate_mst_raises(tmp_path: Path):
    """Two files with the same MST must fail fast, not silently lose one entry."""
    kr_dir = tmp_path / "kr"
    _write_law(kr_dir / "방송법" / "법률.md", "285487", "방송법", "법률")
    _write_law(kr_dir / "방송법" / "법률(법률).md", "285487", "방송법", "법률")

    with pytest.raises(RuntimeError, match="Duplicate 법령MST=285487"):
        gen_meta.generate()


def test_save_writes_files(tmp_path: Path):
    kr_dir = tmp_path / "kr"
    _write_law(kr_dir / "민법" / "법률.md", "253527", "민법")

    with patch("subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = ""
        count = gen_meta.save()

    assert count == 1
    assert (tmp_path / "metadata.json").exists()
    assert (tmp_path / "stats.json").exists()
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert "253527" in meta


# ---------------------------------------------------------------------------
# P5 tests: classifications + anomalies.json
# ---------------------------------------------------------------------------

MINIMAL_FRONTMATTER = """\
---
제목: 테스트
법령MST: 999
법령ID: X
법령구분: 대통령령
---

# 테스트
"""


def _run_save(monkeypatch):
    """Run save() with git stubbed out to return 0 commits."""
    monkeypatch.setattr(gen_meta, "count_law_commits", lambda **kwargs: 0)
    gen_meta.save()


def test_stats_has_classifications_scalars(tmp_path: Path, monkeypatch):
    _run_save(monkeypatch)
    stats = json.loads((tmp_path / "stats.json").read_text())
    c = stats["classifications"]
    assert c["child_only_count"] == 0
    assert c["failed_count"] == 0
    assert c["search_miss_count"] == 0
    assert c["quarantined_stale_count"] == 0


def test_child_only_dir_counted(tmp_path: Path, monkeypatch):
    kr_dir = tmp_path / "kr"
    child_file = kr_dir / "foo" / "시행령.md"
    child_file.parent.mkdir(parents=True, exist_ok=True)
    child_file.write_text(MINIMAL_FRONTMATTER, encoding="utf-8")

    _run_save(monkeypatch)

    stats = json.loads((tmp_path / "stats.json").read_text())
    assert stats["classifications"]["child_only_count"] == 1

    anomalies = json.loads((tmp_path / "anomalies.json").read_text())
    assert anomalies["child_only_dirs"] == ["kr/foo"]


def test_parent_present_not_counted(tmp_path: Path, monkeypatch):
    kr_dir = tmp_path / "kr"
    parent_file = kr_dir / "foo" / "법률.md"
    parent_file.parent.mkdir(parents=True, exist_ok=True)
    parent_file.write_text(MINIMAL_FRONTMATTER.replace("999", "1000"), encoding="utf-8")
    child_file = kr_dir / "foo" / "시행령.md"
    child_file.write_text(MINIMAL_FRONTMATTER, encoding="utf-8")

    _run_save(monkeypatch)

    stats = json.loads((tmp_path / "stats.json").read_text())
    assert stats["classifications"]["child_only_count"] == 0


def test_hidden_stale_files_ignored_in_child_only_check(tmp_path: Path, monkeypatch):
    kr_dir = tmp_path / "kr"
    law_dir = kr_dir / "foo"
    law_dir.mkdir(parents=True, exist_ok=True)
    # Hidden stale — should NOT count as parent markdown
    (law_dir / ".법률.md.stale").write_text(MINIMAL_FRONTMATTER, encoding="utf-8")
    # Child-only markdown present
    (law_dir / "시행령.md").write_text(MINIMAL_FRONTMATTER, encoding="utf-8")

    _run_save(monkeypatch)

    stats = json.loads((tmp_path / "stats.json").read_text())
    assert stats["classifications"]["child_only_count"] == 1
    assert stats["classifications"]["quarantined_stale_count"] == 1

    anomalies = json.loads((tmp_path / "anomalies.json").read_text())
    assert anomalies["quarantined_stale"] == ["kr/foo/.법률.md.stale"]


def test_anomalies_file_written(tmp_path: Path, monkeypatch):
    _run_save(monkeypatch)

    assert (tmp_path / "anomalies.json").exists()
    anomalies = json.loads((tmp_path / "anomalies.json").read_text())
    for key in ("child_only_dirs", "failed_msts", "search_misses", "quarantined_stale"):
        assert key in anomalies
        assert isinstance(anomalies[key], list)


def test_failed_msts_surface_in_anomalies(tmp_path: Path, monkeypatch):
    import laws.failures as failures_mod

    failures_mod.mark_failed("42", "api_error", detail="test error", law_name="테스트법")

    _run_save(monkeypatch)

    anomalies = json.loads((tmp_path / "anomalies.json").read_text())
    assert len(anomalies["failed_msts"]) == 1
    assert anomalies["failed_msts"][0]["mst"] == "42"
    assert anomalies["failed_msts"][0]["reason"] == "api_error"

    stats = json.loads((tmp_path / "stats.json").read_text())
    assert stats["classifications"]["failed_count"] == 1


def test_search_misses_surface_in_anomalies(tmp_path: Path, monkeypatch):
    import laws.failures as failures_mod

    failures_mod.mark_search_miss("foo")

    _run_save(monkeypatch)

    anomalies = json.loads((tmp_path / "anomalies.json").read_text())
    assert len(anomalies["search_misses"]) == 1
    assert anomalies["search_misses"][0]["name"] == "foo"

    stats = json.loads((tmp_path / "stats.json").read_text())
    assert stats["classifications"]["search_miss_count"] == 1


def _git(repo: Path, *args: str) -> None:
    import subprocess
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _committed_repo(tmp_path: Path) -> Path:
    for index in range(3):
        _write_law(tmp_path / "kr" / f"법{index}" / "법률.md", str(index + 1), f"법{index}")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "kr")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    return tmp_path


def _commit_kr(repo):
    _git(repo, "add", "kr")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "update")


def test_save_keeps_only_verified_headers(tmp_path, monkeypatch):
    repo = _committed_repo(tmp_path)
    path = repo / "kr/법0/법률.md"
    path.write_bytes(b'---\r\n' + '법령MST: "1"'.encode() + b'\r\n---\r\n' + b'x' * 8192)
    (repo / "kr/plain.md").write_bytes(b'plain')
    _commit_kr(repo)
    expected = json.dumps(gen_meta.generate(strict=True), ensure_ascii=False, indent=2).encode()
    original = Path.read_bytes
    reads = []

    def counted(file):
        if file.suffix == ".md":
            reads.append(file)
        return original(file)

    generate = gen_meta._generate_verified

    def inspect(headers):
        assert headers[path] == '법령MST: "1"'
        assert headers[repo / "kr/plain.md"] is None
        return generate(headers)

    monkeypatch.setattr(Path, "read_bytes", counted)
    monkeypatch.setattr(gen_meta, "_generate_verified", inspect)
    for _ in range(2):
        reads.clear()
        assert gen_meta.save() == 3
        assert sorted(reads) == sorted((repo / "kr").rglob("*.md"))
        assert gen_meta.METADATA_FILE.read_bytes() == expected


@pytest.mark.parametrize(("raw", "message"), [
    (b"---\na: b\n---\n\xff", "Cannot read metadata document"),
    (b"---\na: b\n", "Invalid metadata frontmatter"),
    (b"---\n- item\n---\n", "Invalid metadata YAML"),
])
def test_save_defers_header_errors(tmp_path, raw, message):
    from core.publication import PublicationReadError
    from laws.import_laws import PathCollision

    repo = _committed_repo(tmp_path)
    path = repo / "kr/법2/법률.md"
    path.write_bytes(raw)
    _commit_kr(repo)
    with pytest.raises(PublicationReadError, match=message):
        gen_meta.save()
    _write_law(repo / "kr/법1/법률.md", "1", "duplicate")
    _commit_kr(repo)
    with pytest.raises(RuntimeError, match="Duplicate 법령MST=1"):
        gen_meta.save()
    _git(repo, "rm", "--cached", "kr/법2/법률.md")
    with pytest.raises(PathCollision, match="index differs"):
        gen_meta.save()
    with pytest.raises(PathCollision, match="index differs"):
        gen_meta.save({})
    assert not any(p.exists() for p in (gen_meta.METADATA_FILE, gen_meta.STATS_FILE, gen_meta.ANOMALIES_FILE))
    _git(repo, "add", "kr")
    assert gen_meta.save({}) == 0
    assert gen_meta.METADATA_FILE.read_bytes() == b"{}"


def test_save_checks_ledger_before_parsing(tmp_path, monkeypatch):
    from core.publication import PublicationReadError
    from laws import failures

    repo = _committed_repo(tmp_path)
    (repo / "kr/bad.md").write_bytes(b"\xff")
    _commit_kr(repo)
    load = failures._load

    def invalidate_after_first_load(**kwargs):
        result = load(**kwargs)
        failures.FAILED_FILE.write_text("{")
        return result

    monkeypatch.setattr(failures, "_load", invalidate_after_first_load)
    with pytest.raises(PublicationReadError, match="Cannot read failure ledger"):
        gen_meta.save()
    assert not gen_meta.METADATA_FILE.exists()


def test_metadata_source_reads_head_bytes_in_one_git_process(tmp_path: Path, monkeypatch):
    import subprocess
    repo = _committed_repo(tmp_path)
    calls = []
    original = subprocess.run

    def counted(command, *args, **kwargs):
        calls.append(command)
        return original(command, *args, **kwargs)

    monkeypatch.setattr(gen_meta.subprocess, "run", counted)
    documents = gen_meta._require_metadata_source(repo)
    assert {path.relative_to(repo).as_posix(): raw for path, raw in documents.items()} == {
        f"kr/법{index}/법률.md": (repo / "kr" / f"법{index}" / "법률.md").read_bytes() for index in range(3)}
    assert not [command for command in calls if "blob" in command]


@pytest.mark.parametrize("change", ["bytes", "untracked", "staged", "missing"])
def test_metadata_source_rejects_work_tree_drift(tmp_path: Path, change):
    from laws.import_laws import PathCollision
    from core.publication import PublicationReadError
    repo = _committed_repo(tmp_path)
    target = repo / "kr" / "법1" / "법률.md"
    if change == "bytes":
        target.write_bytes(target.read_bytes() + b"\n")
    elif change == "untracked":
        _write_law(repo / "kr" / "새법" / "법률.md", "9", "새법")
    elif change == "staged":
        # The work tree keeps the HEAD bytes, but the index holds other bytes.
        original = target.read_bytes()
        target.write_bytes(original + b"\n")
        _git(repo, "add", str(target))
        target.write_bytes(original)
    else:
        # A HEAD blob that the object store cannot read stops the check.
        import subprocess
        oid = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD:kr/법1/법률.md"],
                             check=True, capture_output=True, text=True).stdout.strip()
        (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    expected, message = ((PublicationReadError, "Cannot verify metadata source") if change == "missing"
                         else (PathCollision, "Metadata document"))
    with pytest.raises(expected, match=message):
        gen_meta._require_metadata_source(repo)


def test_metadata_source_drift_reaps_the_blob_process(tmp_path: Path, monkeypatch):
    # The caller raises while the blob generator waits at its yield, so the release of the generator stops Git (#125).
    import subprocess
    from laws.import_laws import PathCollision
    repo = _committed_repo(tmp_path)
    for path in (repo / "kr").rglob("*.md"):
        path.write_bytes(path.read_bytes() + b"\n")
    started = []

    class Popen(subprocess.Popen):
        def __init__(self, command, *args, **kwargs):
            super().__init__(command, *args, **kwargs)
            if "--batch" in command:
                started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    try:
        gen_meta._require_metadata_source(repo)
    except PathCollision as error:  # ``pytest.raises`` would keep the traceback, and thus the generator
        message = str(error)
    [process] = started
    try:
        assert message == "Metadata document bytes differ from HEAD"
        assert process.returncode is not None and process.stdin.closed and process.stdout.closed
    finally:
        process.kill()
        process.wait()


def _requested_blobs(monkeypatch) -> list[list[str]]:
    requests = []
    original = gen_meta._head_blobs

    def counted(repo, oids):
        requests.append(list(oids))
        return original(repo, oids)

    monkeypatch.setattr(gen_meta, "_head_blobs", counted)
    return requests


def test_metadata_source_reads_each_head_blob_from_git_once(tmp_path: Path, monkeypatch):
    repo = _committed_repo(tmp_path)
    requests = _requested_blobs(monkeypatch)
    first = gen_meta.verified_occupied_paths(repo)
    assert len(requests) == 1 and len(requests[0]) == 3
    # The same HEAD and the same document bytes give the same owners without Git blob reads.
    assert gen_meta.verified_occupied_paths(repo) == first
    assert gen_meta._require_metadata_source(repo) is not None
    assert len(requests) == 1
    # A new commit reads only the blob that the commit changed.
    target = repo / "kr" / "법1" / "법률.md"
    target.write_bytes(target.read_bytes() + b"\n")
    _git(repo, "add", "kr")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "next")
    assert gen_meta.verified_occupied_paths(repo) == first
    assert len(requests) == 2 and len(requests[1]) == 1


@pytest.mark.parametrize("change", ["same_size", "untracked", "staged", "deleted"])
def test_verified_source_rejects_drift_after_cache(tmp_path: Path, monkeypatch, change):
    from laws.import_laws import PathCollision
    repo = _committed_repo(tmp_path)
    gen_meta.verified_occupied_paths(repo)
    requests = _requested_blobs(monkeypatch)
    target = repo / "kr" / "법1" / "법률.md"
    original = target.read_bytes()
    if change == "same_size":
        target.write_bytes(original.replace("법1".encode(), "법9".encode()))
        assert len(target.read_bytes()) == len(original)
    elif change == "untracked":
        _write_law(repo / "kr" / "새법" / "법률.md", "9", "새법")
    elif change == "staged":
        target.write_bytes(original + b"\n")
        _git(repo, "add", str(target))
        target.write_bytes(original)
    else:
        target.unlink()
    with pytest.raises(PathCollision):
        gen_meta.verified_occupied_paths(repo)
    with pytest.raises(PathCollision):
        gen_meta._require_metadata_source(repo)
    assert requests == []


def test_verified_owners_match_work_tree_scan(tmp_path: Path, monkeypatch):
    from laws import import_laws
    repo = tmp_path
    for index, identity in enumerate(["001", "", "003"]):
        path = repo / "kr" / f"법{index}" / "법률.md"
        _write_law(path, str(index + 1), f"법{index}")
        if identity:
            raw = path.read_text(encoding="utf-8").replace("법령MST:", f"법령ID: '{identity}'\n법령MST:", 1)
            path.write_text(raw, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "kr")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    monkeypatch.setattr(import_laws, "KR_DIR", repo / "kr")
    expected = import_laws._occupied_paths()
    assert set(expected.values()) == {"001", "", "003"}
    assert expected["kr/법1/법률.md"] == ""
    assert list(gen_meta.verified_occupied_paths(repo).items()) == list(expected.items())
    assert list(import_laws._clean_occupied_paths().items()) == list(expected.items())


def test_verified_owners_reject_undecodable_document(tmp_path: Path):
    from core.publication import PublicationReadError
    repo = tmp_path
    path = repo / "kr" / "법" / "법률.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"---\n\xff\n---\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "kr")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    assert gen_meta._require_metadata_source(repo) is not None
    for _ in range(2):
        with pytest.raises(PublicationReadError, match="occupied"):
            gen_meta.verified_occupied_paths(repo)


def test_verified_owners_follow_a_changed_identity_at_the_same_path(tmp_path: Path, monkeypatch):
    from laws import import_laws
    repo = tmp_path
    path = repo / "kr" / "법" / "법률.md"
    _write_law(path, "1", "법")
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("법령MST:", "법령ID: '001'\n법령MST:", 1), encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "kr")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed")
    monkeypatch.setattr(import_laws, "KR_DIR", repo / "kr")
    assert gen_meta.verified_occupied_paths(repo) == {"kr/법/법률.md": "001"}
    path.write_text(original.replace("법령MST:", "법령ID: '002'\n법령MST:", 1), encoding="utf-8")
    _git(repo, "add", "kr")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "next")
    assert gen_meta.verified_occupied_paths(repo) == import_laws._occupied_paths() == {"kr/법/법률.md": "002"}


@pytest.mark.parametrize('name', ['시행령(대통령령).md', '시행규칙(총리령)_003.md'])
def test_qualified_child_does_not_count_as_parent(tmp_path, monkeypatch, name):
    monkeypatch.setattr(gen_meta, 'LAW_REPO', tmp_path)
    monkeypatch.setattr(gen_meta, 'KR_DIR', tmp_path / 'kr')
    folder = tmp_path / 'kr' / '새법'
    folder.mkdir(parents=True)
    (folder / name).touch()
    assert gen_meta.classify_directories()['child_only_dirs'] == ['kr/새법']
    (folder / '법률(법률)_004.md').touch()
    assert not gen_meta.classify_directories()['child_only_dirs']
