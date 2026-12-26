"""Shared fixtures for the legalize-pipeline test suite."""

import atexit
import importlib
import os
import pkgutil
import shutil
import stat
import tempfile
from pathlib import Path

import pytest

from tests.network_guard import network_guard, pytest_sessionfinish  # noqa: F401

FIXTURES_DIR = Path(__file__).parent / "fixtures"

# Hypothesis writes .hypothesis/ to the working directory, and it starts during
# collection. Set the variable before the run to keep the example database.
if not os.environ.get("HYPOTHESIS_STORAGE_DIRECTORY"):
    os.environ["HYPOTHESIS_STORAGE_DIRECTORY"] = tempfile.mkdtemp(prefix="legalize-hypothesis-")
    atexit.register(shutil.rmtree, os.environ["HYPOTHESIS_STORAGE_DIRECTORY"], ignore_errors=True)


# ---------------------------------------------------------------------------
# Session-scoped guard against workspace pollution by tests.
#
# Regression: tests that invoke code paths writing to laws.cache.CACHE_DIR or
# precedents.cache.PREC_CACHE_DIR without monkeypatching those module-level
# constants end up writing to the developer's real `.cache/history/` or
# `.cache/precedent/`. That poisons the next `python -m laws.fetch_cache` run
# (see the `Unallowlisted empty` invariant violation with stems like `법0`,
# `foo법`, etc.), or silently seeds bogus precedent XML files. Each offending
# test must isolate its own cache dir; this guard is the last-line trip wire
# that fails the session if any test slipped through without isolation.
# ---------------------------------------------------------------------------


def _snapshot_dir(directory: Path) -> dict[str, tuple[int, int]]:
    """Return {relative_path: (size, mtime_ns)} for every file under directory.

    Tolerates a missing directory by returning an empty mapping. Uses rglob so
    nested cache layouts (e.g. `.cache/detail/{MST}.xml`) are covered too. A
    directory, the root included, maps to (0, 0), so an empty one also counts.
    """
    if not directory.exists():
        return {}
    snap: dict[str, tuple[int, int]] = {".": (0, 0)}
    for p in directory.rglob("*"):
        try:
            st = p.stat()
        except OSError:
            continue
        snap[str(p.relative_to(directory))] = (0, 0) if stat.S_ISDIR(st.st_mode) else (st.st_size, st.st_mtime_ns)
    return snap


def _snapshot_file(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def _workspace_names() -> set[str]:
    """Return the names that a test run must neither add nor remove.

    These are the default paths of core.config that exist, the direct children
    of CACHE_ROOT, and every path of this checkout. Output of the test runner
    itself is left out. The rest of WORKSPACE_ROOT is not listed, because other
    work can run there at the same time.
    """
    import core.config as config

    names = {str(p) for p in vars(config).values() if isinstance(p, Path) and p.exists()}
    if config.CACHE_ROOT.is_dir():
        names.update(str(p) for p in config.CACHE_ROOT.iterdir())
    runner_output = {".git", ".venv", "venv", ".pytest_cache"}
    # Child processes inherit the variable but not the -B option.
    if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
        runner_output.add("__pycache__")
    for parent, dirs, files in os.walk(config.PROJECT_ROOT):
        dirs[:] = [d for d in dirs if d not in runner_output]
        names.update(os.path.join(parent, n) for n in dirs + files
                     if n != ".coverage" and not n.startswith(".coverage."))
    return names


def _workspace_state():
    """Return the snapshots of the guarded directories, files and names."""
    import core.attachments as attachments
    import core.config as config
    import core.quota_budget as quota_budget
    import core.recovery as recovery

    import admrules.cache as adm_cache
    import admrules.checkpoint as adm_checkpoint
    import laws.cache as law_cache
    import laws.checkpoint as law_checkpoint
    import laws.failures as law_failures
    import ordinances.cache as ord_cache
    import ordinances.checkpoint as ord_checkpoint
    import precedents.cache as prec_cache

    guarded: list[tuple[str, Path]] = [
        ("laws.cache.CACHE_DIR/history", law_cache.CACHE_DIR / "history"),
        ("laws.cache.CACHE_DIR/detail", law_cache.CACHE_DIR / "detail"),
        ("precedents.cache.PREC_CACHE_DIR", prec_cache.PREC_CACHE_DIR),
        ("admrules.cache.CACHE_DIR", adm_cache.CACHE_DIR),
        ("ordinances.cache.CACHE_DIR", ord_cache.CACHE_DIR),
        # 첨부 원문 캐시는 다시 받는 비용이 크다.
        ("core.attachments.default_cache_root()", attachments.default_cache_root()),
    ]
    # Checkpoints are single files rather than directories, and are the kind of
    # shared state that silently leaks between tests: a test that skips
    # isolating them reads (or overwrites) the developer's live crawl state.
    guarded_files: list[tuple[str, Path]] = [
        ("laws.checkpoint.CHECKPOINT_FILE", law_checkpoint.CHECKPOINT_FILE),
        ("admrules.checkpoint.CHECKPOINT_FILE", adm_checkpoint.CHECKPOINT_FILE),
        ("ordinances.checkpoint.CHECKPOINT_FILE", ord_checkpoint.CHECKPOINT_FILE),
        # 테스트가 실제 쿼터 원장에 허위 소비를 기록하면 그날의 수집이
        # 가드레일에 막힐 수 있다.
        ("core.quota_budget.STATE_FILE", quota_budget.STATE_FILE),
        # 실패 원장은 CI 델타 게이트의 입력이다. 테스트가 남긴 항목은
        # 다음 수집에서 신규 실패로 오보된다.
        ("laws.failures.FAILED_FILE", law_failures.FAILED_FILE),
        ("laws.failures.LOCK_FILE", law_failures.LOCK_FILE),
    ]

    # The recovery ledger and its lock sit next to a data repository, so they
    # can appear in the workspace even when the repository does not exist.
    for repo in (config.LEGALIZE_KR_REPO, config.ADMRULE_KR_REPO):
        ledger = recovery.ledger_path(repo)
        guarded_files += [("core.recovery.ledger_path()", ledger),
                          ("core.recovery.ledger_path() lock", ledger.with_suffix(ledger.suffix + ".lock"))]
    return (
        [(label, d, _snapshot_dir(d)) for label, d in guarded],
        [(label, p, _snapshot_file(p)) for label, p in guarded_files],
        _workspace_names(),
    )


_STATE = pytest.StashKey()


def pytest_sessionstart(session):
    """Take the snapshot before collection, because test modules can also write."""
    if not session.config.option.collectonly:
        session.stash[_STATE] = _workspace_state()


@pytest.fixture(scope="session", autouse=True)
def _guard_against_shared_cache_pollution(request):
    """Fail the session if tests write to the workspace.

    Any test that triggers `laws.cache.put_history()`, `laws.cache.put_detail()`,
    or `precedents.cache.put_detail()` without first monkeypatching the
    module-level `CACHE_DIR` / `PREC_CACHE_DIR` constant will mutate the
    developer's real `.cache/` — the exact failure mode behind the `법0..법49`
    / `foo법` invariant violation. This fixture compares the state from
    pytest_sessionstart with the state at teardown.
    """
    # pytest loads this file after the session start when the run begins above
    # the checkout and names no test path.
    snapshots, file_snapshots, names = request.session.stash.get(_STATE, None) or _workspace_state()

    yield

    violations: list[str] = []
    for label, directory, before in snapshots:
        after = _snapshot_dir(directory)
        added = sorted(set(after) - set(before))
        changed = sorted(k for k in set(after) & set(before) if after[k] != before[k])
        # Deletions matter most: prune_details() wipes every cached detail not in
        # the set it is handed, so an unisolated call can empty a corpus cache
        # that costs hours to refetch — and it leaves nothing behind for an
        # added/changed check to notice.
        removed = sorted(set(before) - set(after))
        if added or changed or removed:
            preview = (added + changed + removed)[:10]
            violations.append(
                f"{label} ({directory}): added={len(added)} changed={len(changed)} "
                f"removed={len(removed)}; examples={preview}"
            )
    for label, path, before in file_snapshots:
        if _snapshot_file(path) != before:
            violations.append(f"{label} ({path}): mutated")
    violations += [f"workspace path added or removed: {name}"
                   for name in sorted(names ^ _workspace_names())[:10]]

    if violations:
        raise AssertionError(
            "Tests mutated the workspace. Each test that exercises "
            "writing code paths must redirect the relevant path "
            "to a tmp_path. Details:\n  - " + "\n  - ".join(violations)
        )


@pytest.fixture(scope="session")
def _law_repository_paths():
    """List each module-level path of the laws package that is in legalize-kr.

    The modules copy these paths from laws.config when they are imported. The
    list covers every module, so a new copy is isolated too.
    """
    import laws
    from core.config import LEGALIZE_KR_REPO

    modules = [importlib.import_module(info.name) for info in pkgutil.walk_packages(laws.__path__, "laws.")]
    return [(module, name, value.relative_to(LEGALIZE_KR_REPO))
            for module in modules for name, value in vars(module).items()
            if isinstance(value, Path) and value.is_relative_to(LEGALIZE_KR_REPO)]


@pytest.fixture(autouse=True)
def _isolate_shared_state(tmp_path, monkeypatch, _law_repository_paths):
    """Keep the shared ledgers, the law and attachment caches and legalize-kr out of every test's reach.

    All are reached indirectly from many code paths, so relying on each test to
    stub them lets one omission corrupt developer state: a phantom day's
    consumption blocks that day's fetch on the headroom guardrail, a stray
    failure entry is reported as a new regression by the CI delta gate, and a
    stray checkpoint entry marks a law as already imported. Every update with
    attachment preparation creates the attachment cache folder, and every law
    update replaces its record of the held versions in the law cache. Reads of the
    developer's legalize-kr make the result depend on its documents, so the law
    repository is a path under tmp_path that does not exist. No test uses this
    name, so a test still fails when the code ignores the repository it passes.
    """
    import core.quota_budget as quota_budget
    import laws.cache as law_cache
    import laws.checkpoint as law_checkpoint
    import laws.failures as law_failures

    for module, name, relative in _law_repository_paths:
        monkeypatch.setattr(module, name, tmp_path / "unset-legalize-kr" / relative)
    monkeypatch.setattr(quota_budget, "STATE_FILE", tmp_path / "quota.json")
    monkeypatch.setenv("LEGALIZE_ATTACHMENT_CACHE_DIR", str(tmp_path / "attachments"))
    monkeypatch.setattr(law_cache, "CACHE_DIR", tmp_path / "unset-law-cache")
    monkeypatch.setattr(law_checkpoint, "CHECKPOINT_FILE", tmp_path / "law_checkpoint.json")
    monkeypatch.setattr(law_failures, "FAILED_FILE", tmp_path / "failed_msts.json")
    monkeypatch.setattr(law_failures, "LOCK_FILE", tmp_path / "failed_msts.lock")
    monkeypatch.setattr(law_failures, "_FAILED_KEYS", None)
    monkeypatch.setattr(law_failures, "_FAILED_STAMP", None)


@pytest.fixture(autouse=True)
def _request_all_current_admrule_details(monkeypatch):
    """Put each current detail in the part of each day, so a test cannot pass on one date and fail on another (#192)."""
    import admrules.fetch_cache as fetch_cache

    monkeypatch.setattr(fetch_cache, "CYCLE_DAYS", 1)


@pytest.fixture(autouse=True)
def _reset_attachment_rendering():
    """Return attachment rendering to the default off state after every test."""
    import core.attachments as attachments

    yield
    attachments.reset_rendering()


class AttachmentStore:
    """Write attachment cache records under a tmp_path root for tests."""

    def __init__(self, root: Path):
        self.root = root

    def dir(self, key: str) -> Path:
        from core.attachments import key_dir

        return key_dir(self.root, key)

    def write(self, key: str, name: str, content: bytes | str) -> Path:
        path = self.dir(key) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return path

    def record(self, key: str, name: str, record: dict) -> Path:
        from core.attachments import dump_record

        return self.write(key, name, dump_record(record))

    def fetched(self, key: str, content: bytes = b"%PDF-1.7 test", fmt: str = "pdf") -> dict:
        import hashlib

        self.write(key, "file.bin", content)
        meta = {"schema": 1, "key": key, "url": f"https://www.law.go.kr/LSW/flDownload.do?flSeq={key}",
                "status": "ok", "sha256": hashlib.sha256(content).hexdigest(), "size": len(content),
                "format": fmt, "fetched_at": "2026-12-08T00:00:00Z", "attempts": 1}
        self.record(key, "meta.json", meta)
        return meta

    def fetch_failed(self, key: str, reason: str = "html_error", http_status: int | None = 200) -> dict:
        meta = {"schema": 1, "key": key, "url": f"https://www.law.go.kr/LSW/flDownload.do?flSeq={key}",
                "status": "failed", "reason": reason, "http_status": http_status,
                "fetched_at": "2026-12-08T00:00:00Z", "attempts": 1}
        self.record(key, "meta.json", meta)
        return meta

    def converted(self, key: str, markdown: str, content: bytes = b"%PDF-1.7 test") -> dict:
        import hashlib

        meta = self.fetched(key, content)
        data = markdown.encode("utf-8")
        self.write(key, "converted.md", data)
        record = {"schema": 1, "status": "ok", "source_sha256": meta["sha256"],
                  "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "converter": "kordoc 4.25.56"}
        self.record(key, "convert.json", record)
        return record

    def convert_failed(self, key: str, reason: str = "unsupported_format", content: bytes = b"%PDF-1.7 test") -> dict:
        meta = self.fetched(key, content)
        record = {"schema": 1, "status": "failed", "source_sha256": meta["sha256"],
                  "converter": "kordoc 4.25.56", "reason": reason}
        self.record(key, "convert.json", record)
        return record


@pytest.fixture
def attachment_store(tmp_path: Path, monkeypatch) -> AttachmentStore:
    """An attachment cache under tmp_path. Commands also resolve it through the environment."""
    root = tmp_path / "attachments"
    root.mkdir()
    monkeypatch.setenv("LEGALIZE_ATTACHMENT_CACHE_DIR", str(root))
    return AttachmentStore(root)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES_DIR


@pytest.fixture
def search_response_xml() -> bytes:
    return (FIXTURES_DIR / "search_response.xml").read_bytes()


@pytest.fixture
def detail_response_xml() -> bytes:
    return (FIXTURES_DIR / "detail_response.xml").read_bytes()


@pytest.fixture
def error_response_xml() -> bytes:
    return (FIXTURES_DIR / "error_response.xml").read_bytes()


@pytest.fixture
def history_response_html() -> str:
    return (FIXTURES_DIR / "history_response.html").read_text(encoding="utf-8")


@pytest.fixture
def prec_search_response_xml() -> bytes:
    return (FIXTURES_DIR / "prec_search_response.xml").read_bytes()


@pytest.fixture
def prec_detail_response_xml() -> bytes:
    return (FIXTURES_DIR / "prec_detail_response.xml").read_bytes()


@pytest.fixture
def prec_error_response_xml() -> bytes:
    return (FIXTURES_DIR / "prec_error_response.xml").read_bytes()


@pytest.fixture
def sample_law_detail() -> dict:
    """Complete law detail dict matching the structure returned by get_law_detail."""
    return {
        "metadata": {
            "법령명한글": "민법",
            "법령MST": "253527",
            "법령ID": "001234",
            "법령구분": "법률",
            "법령구분코드": "법률",
            "소관부처명": "법무부",
            "소관부처코드": "1170000",
            "공포일자": "20240101",
            "공포번호": "20000",
            "시행일자": "20240101",
            "제개정구분": "일부개정",
            "법령분야": "민사",
        },
        "articles": [
            {
                "조문번호": "1",
                "조문제목": "통칙",
                "조문내용": "제1조(통칙) 이 법은 대한민국 민사에 관하여 규정한다.",
                "항": [
                    {
                        "항번호": "1",
                        "항내용": "①이 법은 민사에 관한 일반법이다.",
                        "호": [
                            {
                                "호번호": "1.",
                                "호내용": "1. 첫 번째 호",
                                "목": [
                                    {"목번호": "가.", "목내용": "가. 첫 번째 목"}
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
        "addenda": [
            {
                "부칙공포일자": "20240101",
                "부칙공포번호": "20000",
                "부칙내용": "  이 법은 공포한 날부터 시행한다.",
            }
        ],
        "raw_xml": b"<law/>",
    }


@pytest.fixture
def workspace_root(tmp_path: Path) -> Path:
    """A tmp_path-based workspace root with kr/ subdirectory."""
    kr_dir = tmp_path / "kr"
    kr_dir.mkdir()
    return tmp_path
