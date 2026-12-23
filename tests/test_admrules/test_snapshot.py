"""Regression coverage for source-current selection and publication history."""

import json
import subprocess
from pathlib import Path

import pytest

from admrules import cache, fetch_cache, snapshot, update
from admrules.converter import is_repeal_revision
from admrules.import_admrules import import_from_cache
from core.publication import publication_state
from admrules.validate import validate_current_snapshot, validate_frontmatter


def detail(serial, *, name="금융감독원 규정", kind="세칙", status="Y", issue="20240101", effective="", amendment="제정", code="200401"):
    return f"""<AdmRulService><행정규칙ID>123</행정규칙ID>
<행정규칙일련번호>{serial}</행정규칙일련번호><행정규칙명>{name}</행정규칙명>
<행정규칙종류>{kind}</행정규칙종류><소관부처명>금융감독원</소관부처명>
<발령일자>{issue}</발령일자><시행일자>{effective}</시행일자><현행여부>{status}</현행여부>
<제개정구분명>{amendment}</제개정구분명><제개정구분코드>{code}</제개정구분코드>
<조문내용>제1조 본문 {serial}</조문내용></AdmRulService>""".encode()


def source_row(serial, **overrides):
    return {"행정규칙ID": "123", "행정규칙일련번호": serial,
            "현행연혁구분": "현행", "제개정구분명": "제정", **overrides}


def init_repo(path):
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.invalid"], check=True)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def rebuild_repo(repo, monkeypatch):
    import sys

    from admrules import rebuild

    init_repo(repo)
    monkeypatch.setattr(sys, "argv", ["admrules.rebuild", "--repo", str(repo), "--commit"])
    rebuild.main()


@pytest.mark.parametrize("kind", ["세칙", "규정", "등기예규", "가족관계등록예규", "매뉴얼"])
def test_nonstandard_rule_survives_import_and_validation(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", kind=kind))
    repo = tmp_path / "out"
    assert import_from_cache(repo)["written"] == 1
    files = list(repo.rglob("본문.md"))
    assert len(files) == 1 and validate_frontmatter(files[0]) == []


@pytest.mark.parametrize("name,code,expected", [
    ("폐지제정", "200407", False), ("폐지제정", "", False),
    ("폐지", "200404", True), ("타법폐지", "200410", True),
    ("폐지", "", True), ("타법폐지", "", True),
])
def test_repeal_codes_are_exact(name, code, expected):
    assert is_repeal_revision({"제개정구분": name, "제개정구분코드": code}) is expected


def test_repeal_reenact_writes_body(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", amendment="폐지제정", code="200407"))
    assert import_from_cache(tmp_path / "out")["written"] == 1
    assert len(list((tmp_path / "out").rglob("본문.md"))) == 1


def test_repeal_without_predecessor_preserves_publication_in_git(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", status="N", amendment="폐지", code="200404"))
    repo = tmp_path / "out"
    init_repo(repo)

    assert import_from_cache(repo, commit=True)["committed"] == 1
    assert import_from_cache(repo, commit=True)["committed"] == 0
    assert not list(repo.rglob("본문.md"))
    message = subprocess.check_output(["git", "-C", str(repo), "log", "-1", "--format=%B"], text=True)
    assert "행정규칙일련번호: 1" in message


def test_future_revision_stays_in_history_and_current_body_is_restored(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(fetch_cache.checkpoint, "mark_detail_processed", lambda *args: None)
    cache.put_detail("1", detail("1"))
    cache.put_detail("2", detail("2", name="새 규정", status="N", issue="20260201", effective="20990101"))
    snapshot.write_current_snapshot([source_row("1"), source_row("2", 현행연혁구분="연혁")])
    repo = tmp_path / "out"
    init_repo(repo)
    assert import_from_cache(repo, commit=True)["errors"] == 0
    assert "본문 2" in next(repo.rglob("본문.md")).read_text()
    assert subprocess.check_output(["git", "-C", str(repo), "rev-list", "--count", "HEAD"], text=True).strip() == "2"
    snapshot.reconcile_current_snapshot(repo, commit=True)
    files = list(repo.rglob("본문.md"))
    assert len(files) == 1 and "본문 1" in files[0].read_text()
    log = subprocess.check_output(["git", "-C", str(repo), "log", "--format=%B"], text=True)
    assert "행정규칙일련번호: 2" in log
    future_commit = subprocess.check_output(["git", "-C", str(repo), "log", "--format=%H", "--grep=^세칙: 새 규정"], text=True).strip()
    assert "본문 2" in subprocess.check_output(["git", "-C", str(repo), "show", f"{future_commit}:국무총리/금융위원회/금융감독원/세칙/새 규정/본문.md"], text=True)
    assert snapshot.reconcile_current_snapshot(repo, commit=True)["snapshot_committed"] == 0

    # Activation must work after the publication lookback and after deduplication.
    from admrules import api_client
    monkeypatch.setattr(api_client, "get_admrule_detail", lambda serial, **kwargs: cache.get_detail(serial))
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [source_row("2")] if kwargs.get("history") is False else [])
    monkeypatch.setattr(fetch_cache, "get_admrule_detail", lambda serial, **kwargs: cache.get_detail(serial))
    result = update.run(repo=repo, commit=True)
    assert result["committed"] == 0 and result["snapshot_committed"] == 1
    assert "본문 2" in next(repo.rglob("본문.md")).read_text()
    assert update.run(repo=repo, commit=True)["snapshot_committed"] == 0
    rebuilt = tmp_path / "rebuilt"
    rebuild_repo(rebuilt, monkeypatch)
    files = list(rebuilt.rglob("본문.md"))
    assert len(files) == 1 and "본문 2" in files[0].read_text()


@pytest.mark.parametrize("scenario,expected", [
    ("stale_current_list", "2"),
    ("outside_lookback", "2"),
    ("withdrawn", "1"),
    ("newer_noncurrent", "1"),
    ("future_effective", "1"),
    ("multiple_live_current", None),
    ("unknown_live_status", None),
    ("no_live_current", None),
    ("noncurrent_and_withdrawn", None),
    ("listed_repeal", None),
])
def test_daily_rechecks_older_snapshot_selection(tmp_path, monkeypatch, scenario, expected):
    from types import SimpleNamespace

    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    older = detail("1")
    newer = detail("2", issue="20240201", effective="20240201")
    cache.put_detail("1", older)
    snapshot.write_current_snapshot([source_row("1")], history_entries=[])
    if scenario == "future_effective":
        newer = detail("2", issue="20240201", effective="20990101", status="N")
    cache.put_detail("2", newer)
    repo = tmp_path / "out"
    init_repo(repo)
    published = ["1"] if scenario == "future_effective" else ["1", "2"]
    if scenario == "noncurrent_and_withdrawn":
        cache.put_detail("3", detail("3", issue="20240301"))
        published.append("3")
    assert import_from_cache(repo, serials=published, commit=True)["committed"] == len(published)
    path = next(repo.rglob("본문.md"))
    before = path.read_bytes()
    manifest = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    before_manifest = manifest.read_bytes()
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    history = [source_row("2", 발령일자="20240201", 시행일자="20240201")]
    if scenario in {"outside_lookback", "withdrawn", "listed_repeal"}:
        history = []
    if scenario == "future_effective":
        history = [source_row("2", 발령일자="20240201", 시행일자="20990101", 현행연혁구분="연혁")]

    if expected == "2" or scenario in {"no_live_current", "noncurrent_and_withdrawn"}:
        older = detail("1", status="N")
    if scenario == "listed_repeal":
        older = detail("1", status="N", amendment="폐지", code="200404")
    responses = {
        "1": older,
        "2": {
            "withdrawn": "<Law>일치하는 행정규칙이 없습니다.</Law>".encode(),
            "listed_repeal": "<Law>일치하는 행정규칙이 없습니다.</Law>".encode(),
            "unknown_live_status": detail("2", issue="20240201", effective="20240201", status=""),
            "newer_noncurrent": detail("2", issue="20240201", effective="20240201", status="N"),
            "no_live_current": detail("2", issue="20240201", effective="20240201", status="N"),
            "noncurrent_and_withdrawn": detail("2", issue="20240201", effective="20240201", status="N"),
        }.get(scenario, newer),
        "3": "<Law>일치하는 행정규칙이 없습니다.</Law>".encode(),
    }
    requests = []

    def request(url, params):
        assert url.endswith("/lawService.do")
        serial = params["ID"]
        requests.append(serial)
        return SimpleNamespace(content=responses[serial])

    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: history if "date_range" in kwargs else [source_row("1")])
    monkeypatch.setattr(update, "listed_history", lambda serials, issued: [])

    if expected is None:
        with pytest.raises(RuntimeError, match="Current admrule revision conflict"):
            update.run(repo=repo, workers=1, commit=True)
        assert manifest.read_bytes() == before_manifest
        assert path.read_bytes() == before
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == head
        return

    if expected == "1":
        result = update.run(repo=repo, workers=1, commit=True)
        assert result["committed"] == (1 if scenario == "future_effective" else 0)
        assert result["snapshot_committed"] == 1
        if scenario == "future_effective":
            event = subprocess.check_output(["git", "-C", str(repo), "log", "--format=%H", "--grep=^행정규칙일련번호: 2$"], text=True).strip()
            assert event
            assert "본문 2" in subprocess.check_output(["git", "-C", str(repo), "show", f"{event}:{path.relative_to(repo)}"], text=True)
        stable = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
        again = update.run(repo=repo, workers=1, commit=True)
        assert again["committed"] == again["snapshot_committed"] == 0
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == stable
        path = next(repo.rglob("본문.md"))
    else:
        update.run(repo=repo, workers=1, commit=True)
    selection = snapshot.load_current_snapshot()
    assert selection["rules"] == {"123": expected}
    assert f"본문 {expected}" in path.read_text()
    assert validate_current_snapshot(repo, manifest) == []
    if expected == "2":
        assert {"1", "2"} <= set(requests)
        assert selection["conflicts"] == [{"id": "123", "serial": "2", "listed_serial": "1",
                                           "reason": "older_current_list_revision"}]
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == head
    elif scenario == "withdrawn":
        assert {"1", "2"} <= set(requests)
        assert selection["excluded"] == [{"id": "123", "serial": "2", "reason": "live_detail_no_result"}]
        assert cache.get_detail("2") == newer
        update.run(repo=repo, workers=1, commit=True)
        assert snapshot.load_current_snapshot()["excluded"] == selection["excluded"]


@pytest.mark.parametrize("statuses", [("N", "Y"), ("N", "N"), ("Y", "N"), ("", "Y")])
@pytest.mark.parametrize("dates", [("19600101", "19650101"), ("19650101", "20200101"), ("20200101", "20210101")])
def test_published_document_before_1970_is_not_a_newer_revision(tmp_path, monkeypatch, dates, statuses):
    """The published document has 1970-01-01 for an earlier date (#172)."""
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    details = {serial: detail(serial, issue=date, status=status) for serial, date, status in zip(("1", "2"), dates, statuses)}
    monkeypatch.setattr(api_client, "get_admrule_detail", lambda serial, **kwargs: details[serial])
    monkeypatch.setattr(fetch_cache, "get_admrule_detail", lambda serial, **kwargs: details[serial])
    repo = tmp_path / "out"
    init_repo(repo)
    cache.put_detail("1", details["1"])
    assert import_from_cache(repo, commit=True)["committed"] == 1
    cache.put_detail("2", details["2"])
    rows = [source_row("2", 발령일자=dates[1])]
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: rows)
    assert update.run(repo=repo, commit=True)["committed"] == 1
    assert snapshot.load_current_snapshot()["rules"] == {"123": "2"}
    assert "본문 2" in next(repo.rglob("본문.md")).read_text()


def test_missing_detail_does_not_replace_snapshot_or_modify_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot([source_row("1")])
    original = (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes()
    with pytest.raises(RuntimeError, match="Missing current"):
        snapshot.write_current_snapshot([source_row("2")])
    assert (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes() == original
    repo = tmp_path / "out"
    import_from_cache(repo)
    before = {str(p): p.read_bytes() for p in repo.rglob("본문.md")}
    data = json.loads(original)
    data["rules"]["123"] = "2"
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text(json.dumps(data))
    with pytest.raises(RuntimeError, match="Missing snapshot"):
        snapshot.reconcile_current_snapshot(repo)
    assert {str(p): p.read_bytes() for p in repo.rglob("본문.md")} == before


def test_snapshot_validator_detects_missing_and_wrong_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot([source_row("1")])
    manifest = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    repo = tmp_path / "out"
    import_from_cache(repo)
    assert validate_current_snapshot(repo, manifest) == []
    path = next(repo.rglob("본문.md"))
    path.write_text(path.read_text().replace("행정규칙일련번호: '1'", "행정규칙일련번호: '2'"))
    assert any("Incorrect current revisions" in e for e in validate_current_snapshot(repo, manifest))
    path.unlink()
    assert any("Missing current rules" in e for e in validate_current_snapshot(repo, manifest))


def test_live_current_detail_is_retained_when_search_omits_it(tmp_path, monkeypatch):
    from admrules import api_client
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    supplemental = detail("2").replace(b">123<", b">456<")
    cache.put_detail("2", supplemental)
    probes = []
    def live_detail(serial, *, refresh):
        assert refresh is True
        probes.append(serial)
        return supplemental
    monkeypatch.setattr(api_client, "get_admrule_detail", live_detail)
    result = snapshot.write_current_snapshot([source_row("1")], history_entries=[])
    assert result["rules"] == {"123": "1", "456": "2"}
    assert probes == ["2"]
    assert result["supplemental"][0]["id"] == "456"

    # A later daily run rechecks the retained rule even without a recent issue date.
    retired = supplemental.replace(b">Y<", b">N<")
    monkeypatch.setattr(api_client, "get_admrule_detail", lambda *args, **kwargs: retired)
    result = snapshot.write_current_snapshot([source_row("1")], history_entries=[])
    assert result["rules"] == {"123": "1"}
    assert result["excluded"][0]["reason"] == "live_detail_non_current"


def test_current_identity_change_refreshes_detail_before_selection(tmp_path, monkeypatch):
    from admrules import api_client
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1").replace(b">123<", b">456<"))
    calls = []
    def refreshed(serial, *, refresh):
        calls.append((serial, refresh))
        cache.put_detail(serial, detail(serial))
        return detail(serial)
    monkeypatch.setattr(api_client, "get_admrule_detail", refreshed)
    assert snapshot.write_current_snapshot([source_row("1")])["rules"] == {"123": "1"}
    assert calls == [("1", True)]
    original = (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes()
    cache.put_detail("1", detail("1").replace(b">123<", b">456<"))
    monkeypatch.setattr(api_client, "get_admrule_detail", lambda *args, **kwargs: cache.get_detail("1"))
    with pytest.raises(RuntimeError, match="Current admrule identity mismatch"):
        snapshot.write_current_snapshot([source_row("1")])
    assert (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes() == original


@pytest.mark.parametrize("response, message", [
    ("<Law><result>사용자 정보 검증에 실패</result><msg>bad key</msg></Law>", "API error"),
    ("<Law><result>사용자 정보 검증에 실패</result><msg>일치하는 행정규칙이 없습니다</msg></Law>", "API error"),
    ("<html><body>일치하는 행정규칙이 없습니다</body></html>", "unexpected admrule detail root"),
    ("<Law>일시적인 서버 오류입니다.</Law>", "unexpected admrule detail root"),
    ("<Law/>", "unexpected admrule detail root"),
])
def test_api_failure_during_absent_rule_probe_preserves_selection(tmp_path, monkeypatch, response, message):
    from admrules import api_client
    from types import SimpleNamespace
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    cache.put_detail("2", detail("2").replace(b">123<", b">456<"))
    original = {"schema_version": 1, "observed_on": "2026-10-09", "rules": {"123": "1", "456": "2"}}
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    path.write_text(json.dumps(original))
    before = path.read_bytes()
    monkeypatch.setattr(api_client, "_request", lambda *args: SimpleNamespace(content=response.encode()))
    with pytest.raises(RuntimeError, match=message):
        snapshot.write_current_snapshot([source_row("1")], history_entries=[])
    assert path.read_bytes() == before
    assert cache.get_detail("2") == detail("2").replace(b">123<", b">456<")


@pytest.mark.parametrize("entrypoint", ["update", "fetch_cache"])
def test_absent_rule_no_result_excludes_current_but_preserves_history(tmp_path, monkeypatch, caplog, entrypoint):
    import sys
    from types import SimpleNamespace
    from admrules import api_client
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    withdrawn = detail("2", name="목록에서 제외된 규정").replace(b">123<", b">456<")
    cache.put_detail("2", withdrawn)
    snapshot.write_current_snapshot([source_row("1"), source_row("2", 행정규칙ID="456")])
    repo = tmp_path / "out"
    init_repo(repo)
    assert import_from_cache(repo, commit=True)["committed"] == 2

    response = "<Law>일치하는 행정규칙이 없습니다. 행정규칙명을 확인하여 주십시오.</Law>".encode()
    monkeypatch.setattr(api_client, "_request", lambda *args: SimpleNamespace(content=response))
    rows = [source_row("1")]
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda **kwargs: rows)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: rows)
    monkeypatch.setattr(update, "listed_history", lambda serials, issued: [])
    if entrypoint == "update":
        with pytest.raises(snapshot.RebuildRequired, match="rebuild required"):
            update.run(repo=repo, commit=True)
        assert len(list(repo.rglob("본문.md"))) == 2
        assert snapshot.load_current_snapshot()["rules"] == {"123": "1", "456": "2"}  # A stopped run keeps the snapshot.
        snapshot.write_current_snapshot(rows, history_entries=[])
        repo = tmp_path / "rebuilt"
        rebuild_repo(repo, monkeypatch)
    else:
        monkeypatch.setattr(sys, "argv", ["admrules.fetch_cache", "--skip-quota-check"])
        fetch_cache.main()
        snapshot.reconcile_current_snapshot(repo, commit=True)

    selection = snapshot.load_current_snapshot()
    assert selection["rules"] == {"123": "1"}
    assert selection["excluded"] == [{"id": "456", "serial": "2", "reason": "live_detail_no_result"}]
    assert "456/2" in caplog.text
    assert cache.get_detail("2") == withdrawn
    files = list(repo.rglob("본문.md"))
    assert len(files) == 1 and "본문 1" in files[0].read_text()
    history = subprocess.check_output(["git", "-C", str(repo), "log", "--format=%B"], text=True)
    assert "행정규칙일련번호: 2" in history
    assert validate_current_snapshot(repo, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME) == []

    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    repeated = snapshot.write_current_snapshot(rows, history_entries=[])
    assert repeated["rules"] == selection["rules"]
    assert repeated["excluded"] == selection["excluded"]
    assert snapshot.reconcile_current_snapshot(repo, commit=True)["snapshot_committed"] == 0
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == head
    assert cache.get_detail("2") == withdrawn

    monkeypatch.setattr(api_client, "_request", lambda *args: SimpleNamespace(content=withdrawn))
    recovered = snapshot.write_current_snapshot(rows, history_entries=[])
    assert recovered["rules"] == {"123": "1", "456": "2"}
    assert recovered["excluded"] == []
    snapshot.reconcile_current_snapshot(repo)
    assert len(list(repo.rglob("본문.md"))) == 2


def test_current_list_no_result_still_preserves_previous_snapshot(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from admrules import api_client
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot([source_row("1")])
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    before = path.read_bytes()
    wrong_identity = detail("1").replace(b">123<", b">456<")
    cache.put_detail("1", wrong_identity)
    response = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()
    monkeypatch.setattr(api_client, "_request", lambda *args: SimpleNamespace(content=response))

    with pytest.raises(RuntimeError):
        snapshot.write_current_snapshot([source_row("1")])

    assert path.read_bytes() == before
    assert cache.get_detail("1") == wrong_identity


@pytest.mark.parametrize("corroborated", [False, True])
def test_missing_id_is_excluded_only_when_live_detail_has_a_supported_reassignment(tmp_path, monkeypatch, corroborated):
    from types import SimpleNamespace

    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    cache.put_detail("2", detail("2").replace(b">123<", b">456<"))
    snapshot.write_current_snapshot([source_row("1"), source_row("2", 행정규칙ID="456")])
    manifest = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    before = manifest.read_bytes()
    new_identity = b"123" if corroborated else b"789"
    live = detail("2", status="N").replace(b">123<", b">" + new_identity + b"<")
    monkeypatch.setattr(api_client, "_request", lambda *args: SimpleNamespace(content=live))
    if not corroborated:
        with pytest.raises(RuntimeError, match="Supplemental admrule identity mismatch"):
            snapshot.write_current_snapshot([source_row("1")], history_entries=[])
        assert manifest.read_bytes() == before
        return
    selection = snapshot.write_current_snapshot([source_row("1")], history_entries=[])
    assert selection["rules"] == {"123": "1"}
    assert selection["excluded"] == [{"id": "456", "serial": "2", "reason": "live_detail_identity_reassigned",
                                      "live_id": "123"}]
    assert cache.get_detail("2") == live


@pytest.mark.parametrize("entrypoint", ["update", "import"])
def test_archive_only_revision_does_not_skip_main_import(tmp_path, monkeypatch, entrypoint):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    repo = tmp_path / "out"
    init_repo(repo)
    (repo / "README.md").write_text("test")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "switch", "-c", "archive"], check=True, capture_output=True)
    import_from_cache(repo, commit=True)
    subprocess.run(["git", "-C", str(repo), "switch", "main"], check=True, capture_output=True)
    row = source_row("1", 현행연혁구분="연혁")
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [row])
    stats = (update.run(repo=repo, commit=True, knd=["3"]) if entrypoint == "update"
             else import_from_cache(repo, commit=True))
    assert stats["committed"] == 1
    assert list(repo.rglob("본문.md"))
    log = subprocess.check_output(["git", "-C", str(repo), "log", "HEAD", "--format=%B"], text=True)
    assert "행정규칙일련번호: 1" in log


def test_full_import_cli_rejects_bad_snapshot_before_writing(tmp_path, monkeypatch):
    from admrules import import_admrules
    import sys
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    path.write_text(json.dumps({"schema_version": 1, "observed_on": "2026-10-09", "rules": {"123": "2"}}))
    repo = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["admrules.import_admrules", "--repo", str(repo)])
    with pytest.raises(RuntimeError, match="Missing snapshot"):
        import_admrules.main()
    assert not repo.exists()


def test_full_git_rebuild_requires_selection_before_recording_history(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", status="N"))
    repo = tmp_path / "rebuilt"
    with pytest.raises(RuntimeError, match="current_snapshot.json"):
        rebuild_repo(repo, monkeypatch)
    assert not list(repo.rglob("본문.md"))
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "HEAD"], capture_output=True).returncode


def test_full_import_cli_refuses_existing_history(tmp_path, monkeypatch):
    import sys

    from admrules import rebuild

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot([source_row("1")])
    repo = tmp_path / "out"
    init_repo(repo)
    import_from_cache(repo, commit=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"])
    monkeypatch.setattr(sys, "argv", ["admrules.rebuild", "--repo", str(repo), "--commit"])
    with pytest.raises(SystemExit, match="2"):
        rebuild.main()
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"]) == head
    assert not subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"])


@pytest.mark.parametrize("rows", [[], [source_row("1"), source_row("1")]])
def test_empty_or_duplicate_selection_does_not_replace_snapshot(tmp_path, monkeypatch, rows):
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot([source_row("1")])
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    before = path.read_bytes()
    with pytest.raises(RuntimeError):
        snapshot.write_current_snapshot(rows)
    assert path.read_bytes() == before


def test_current_cached_non_current_detail_is_refetched_through_api(tmp_path, monkeypatch):
    from admrules import api_client
    from types import SimpleNamespace
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(fetch_cache.checkpoint, "mark_detail_processed", lambda *args: None)
    cache.put_detail("1", detail("1", status="N"))
    calls = []
    monkeypatch.setattr(api_client, "_request", lambda url, params: calls.append(params) or SimpleNamespace(content=detail("1")))
    result = fetch_cache.fetch_details([source_row("1")], workers=1, refresh_current=True)
    assert result.snapshot() == (0, 1, 0)
    assert len(calls) == 1 and cache.get_detail("1") == detail("1")
    assert snapshot.write_current_snapshot([source_row("1")])["conflicts"] == []


def test_daily_unknown_fetch_failure_preserves_tree_and_snapshot(tmp_path, monkeypatch):
    from core.counter import Counter
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot([source_row("1")])
    repo = tmp_path / "out"
    import_from_cache(repo)
    before = {str(p): p.read_bytes() for p in repo.rglob("본문.md")}
    selection = (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes()
    errors = Counter()
    errors.inc("errors")
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [source_row("2")])
    monkeypatch.setattr(update, "fetch_details", lambda *args, **kwargs: errors)
    with pytest.raises(RuntimeError, match="Incomplete administrative rule update"):
        update.run(repo=repo)
    assert {str(p): p.read_bytes() for p in repo.rglob("본문.md")} == before
    assert (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes() == selection


@pytest.mark.parametrize("limit", [0, 1])
def test_partial_import_does_not_apply_global_selection(tmp_path, monkeypatch, limit):
    from admrules import import_admrules
    import sys
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).write_text('{"schema_version":999}')
    repo = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", ["admrules.import_admrules", "--repo", str(repo), "--limit", str(limit)])
    import_admrules.main()
    assert len(list(repo.rglob("본문.md"))) == limit


@pytest.mark.parametrize("setting", [None, "GLOB", "ICASE"])
def test_snapshot_path_swap_preserves_both_identities(tmp_path, monkeypatch, setting):
    if setting:
        monkeypatch.setenv(f"GIT_{setting}_PATHSPECS", "1")  # Git refuses it together with literal paths.
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", name="규칙 A"))
    cache.put_detail("2", detail("2", name="규칙 B").replace(b">123<", b">456<"))
    repo = tmp_path / "out"
    init_repo(repo)
    import_from_cache(repo, commit=True)
    cache.put_detail("3", detail("3", name="규칙 B", issue="20250101"))
    cache.put_detail("4", detail("4", name="규칙 A", issue="20250101").replace(b">123<", b">456<"))
    snapshot.write_current_snapshot([source_row("3"), source_row("4", 행정규칙ID="456")])
    result = snapshot.reconcile_current_snapshot(repo, commit=True)
    assert result == {"snapshot_written": 2, "snapshot_deleted": 2, "snapshot_committed": 1}
    assert subprocess.check_output(["git", "-C", str(repo), "log", "-1", "--format=%s"], text=True).strip() == "build(admrules): 현행 트리 생성"
    assert validate_current_snapshot(repo, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME) == []
    assert snapshot.reconcile_current_snapshot(repo, commit=True)["snapshot_committed"] == 0


def test_snapshot_commit_reads_a_document_name_as_text(tmp_path, monkeypatch):
    """The name `규칙[12]` is also a pattern that matches `규칙1`. The change of the user in `규칙1` is not committed."""
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", name="규칙[12]"))
    cache.put_detail("2", detail("2", name="규칙1").replace(b">123<", b">456<"))
    repo = tmp_path / "out"
    init_repo(repo)
    import_from_cache(repo, commit=True)
    cache.put_detail("3", detail("3", name="규칙[12]", issue="20250101"))
    snapshot.write_current_snapshot([source_row("3"), source_row("2", 행정규칙ID="456")])
    changes = snapshot._snapshot_changes(repo, snapshot.load_current_snapshot())
    (other,) = [path for path in repo.rglob("본문.md") if path.parent.name == "규칙1"]
    other.write_text(other.read_text() + "사용자의 변경\n")
    snapshot.reconcile_current_snapshot(repo, commit=True, changes=changes)
    status = subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain", "-z"], text=True).split("\0")
    assert [line[:2] for line in status if line] == [" M"]


@pytest.mark.parametrize('stale_kind', ['name', 'body', 'empty'])
def test_daily_rechecks_changed_cached_y_against_live_detail(tmp_path, monkeypatch, stale_kind):
    from admrules import api_client
    from types import SimpleNamespace
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    fresh = detail('1')
    cache.put_detail('1', fresh)
    snapshot.write_current_snapshot([source_row('1')])
    repo = tmp_path / 'repo'
    init_repo(repo)
    import_from_cache(repo, commit=True)
    before = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'])
    stale = fresh.replace('금융감독원 규정'.encode(), '오래된 규정'.encode()) if stale_kind == 'name' else fresh.replace('제1조 본문 1'.encode(), b'' if stale_kind == 'empty' else '오래된 본문'.encode())
    cache.put_detail('1', stale)
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: [source_row('1')] if kw.get('history') is False else [])
    calls = []
    monkeypatch.setattr(api_client, '_request', lambda url, params: calls.append(params) or SimpleNamespace(content=fresh))
    result = update.run(repo=repo, commit=True, workers=1)
    assert len(calls) == 1
    assert cache.get_detail('1') == fresh
    assert result['committed'] == 0
    assert subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD']) == before


@pytest.mark.parametrize('failure', ['empty', 'network', 'wrong_identity'])
def test_daily_refetch_failure_preserves_published_tree_and_selection(tmp_path, monkeypatch, failure):
    from admrules import api_client
    from types import SimpleNamespace
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    fresh = detail('1')
    cache.put_detail('1', fresh)
    snapshot.write_current_snapshot([source_row('1')])
    repo = tmp_path / 'repo'
    init_repo(repo)
    import_from_cache(repo, commit=True)
    before = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'])
    files = {str(p): p.read_bytes() for p in repo.rglob('본문.md')}
    selection = (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes()
    cache.put_detail('1', fresh.replace('제1조 본문 1'.encode(), b''))
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: [source_row('1')] if kw.get('history') is False else [])
    def request(url, params):
        if failure == 'network':
            raise RuntimeError('network unavailable')
        raw = fresh.replace('제1조 본문 1'.encode(), b'') if failure == 'empty' else fresh.replace('<행정규칙ID>123</행정규칙ID>'.encode(), b'')
        return SimpleNamespace(content=raw)
    monkeypatch.setattr(api_client, '_request', request)
    with pytest.raises(RuntimeError):
        update.run(repo=repo, commit=True, workers=1)
    assert subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD']) == before
    assert {str(p): p.read_bytes() for p in repo.rglob('본문.md')} == files
    assert (cache.CACHE_DIR / snapshot.SNAPSHOT_NAME).read_bytes() == selection


def test_live_same_serial_correction_changes_only_the_current_document(tmp_path, monkeypatch):
    from admrules import api_client
    from types import SimpleNamespace
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    old = detail('1')
    cache.put_detail('1', old)
    snapshot.write_current_snapshot([source_row('1')])
    repo = tmp_path / 'repo'
    init_repo(repo)
    import_from_cache(repo, commit=True)
    fresh = detail('1', name='정정된 규정').replace('본문 1'.encode(), '정정 본문'.encode())
    cache.put_detail('1', fresh)
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: [source_row('1')] if kw.get('history') is False else [])
    calls = []
    monkeypatch.setattr(api_client, '_request', lambda url, params: calls.append(params) or SimpleNamespace(content=fresh))
    originals = {key: set(value) for key, value in publication_state(repo).originals.items()}
    first = update.run(repo=repo, commit=True)
    assert first['committed'] == 0 and first['snapshot_committed'] == 1
    assert '정정 본문' in next(repo.rglob('본문.md')).read_text()
    assert publication_state(repo).originals == originals
    second = update.run(repo=repo, commit=True)
    assert second['snapshot_committed'] == 0
    assert second['committed'] == 0
    assert second['snapshot_refetched'] == 0 and len(calls) == 1


def test_required_body_is_checked_before_any_snapshot_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    cache.put_detail('1', detail('1'))
    snapshot.write_current_snapshot([source_row('1')])
    repo = tmp_path / 'repo'
    import_from_cache(repo)
    before = {str(p): p.read_bytes() for p in repo.rglob('본문.md')}
    cache.put_detail('1', detail('1', name='잘못된 새 경로').replace('제1조 본문 1'.encode(), b''))
    with pytest.raises(RuntimeError, match='body regression'):
        snapshot.reconcile_current_snapshot(repo)
    assert {str(p): p.read_bytes() for p in repo.rglob('본문.md')} == before
    # The publication validator also rejects a previously valid body lost later.
    path = next(repo.rglob('본문.md'))
    path.write_text(path.read_text().replace("본문출처: 'api-text'", "본문출처: 'parsing-failed'"))
    assert any('body regression' in error for error in validate_current_snapshot(repo, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME))


def test_current_content_repairs_bare_entity_for_snapshot(tmp_path, monkeypatch):
    from admrules import converter

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    raw = detail("1").replace(b"</AdmRulService>", "<본문>A & B</본문></AdmRulService>".encode("utf-8"))
    cache.put_detail("1", raw)

    assert converter.has_current_content(raw)
    result = snapshot.write_current_snapshot([source_row("1")])
    assert result["required_body_ids"] == ["123"]


def test_current_content_keeps_unrelated_xml_errors(tmp_path, monkeypatch):
    from xml.etree import ElementTree

    from admrules import converter

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    malformed = "<AdmRulService><본문>text</본문>".encode("utf-8")
    cache.put_detail("1", malformed)

    with pytest.raises(ElementTree.ParseError):
        converter.has_current_content(malformed)
    with pytest.raises(ElementTree.ParseError):
        snapshot.write_current_snapshot([source_row("1")])


def test_live_attachment_only_rule_preserves_original_file_links(tmp_path, monkeypatch):
    from admrules import api_client, converter
    from types import SimpleNamespace
    monkeypatch.setattr(cache, 'CACHE_DIR', tmp_path / 'cache')
    old = detail('1')
    cache.put_detail('1', old)
    snapshot.write_current_snapshot([source_row('1')])
    repo = tmp_path / 'repo'
    init_repo(repo)
    import_from_cache(repo, commit=True)
    fresh = old.replace('제1조 본문 1'.encode(), b'').replace(b'</AdmRulService>', '''<첨부파일>
<첨부파일명>원문.pdf</첨부파일명><첨부파일링크>http://law.go.kr/flDownload.do?flSeq=1</첨부파일링크>
<첨부파일명>원문.hwpx</첨부파일명><첨부파일링크>/LSW/flDownload.do?flSeq=2</첨부파일링크>
</첨부파일></AdmRulService>'''.encode())
    cache.put_detail('1', fresh)
    monkeypatch.setattr(update, 'fetch_all_current', lambda **kw: [source_row('1')] if kw.get('history') is False else [])
    monkeypatch.setattr(api_client, '_request', lambda url, params: SimpleNamespace(content=fresh))
    assert update.run(repo=repo, workers=1, commit=True)['snapshot_committed'] == 1
    path = next(repo.rglob('본문.md'))
    text = path.read_text()
    assert "본문출처: 'attachment-only'" in text and 'parsing-failed' not in text
    assert '<http://law.go.kr/flDownload.do?flSeq=1>' in text
    assert '<https://www.law.go.kr/LSW/flDownload.do?flSeq=2>' in text
    assert converter.has_current_content(fresh)
    assert validate_frontmatter(path) == []
    assert validate_current_snapshot(repo, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME) == []


@pytest.mark.parametrize("entrypoint", ["full", "daily"])
def test_effective_repeal_supersedes_stale_listing_but_preserves_issued_history(tmp_path, monkeypatch, entrypoint):
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))  # Previously current, still cached as Y.
    cache.put_detail("2", detail("2", issue="20240201", effective="20240301", status="N",
                                 amendment="폐지", code="200404"))
    cache.put_detail("3", detail("3", name="별도 규정").replace(b">123<", b">456<"))
    listed = [source_row("1"), source_row("3", 행정규칙ID="456")]
    repeal = source_row("2", 현행연혁구분="연혁", 발령일자="20240201", 시행일자="20240301",
                        제개정구분명="폐지", 제개정구분코드="200404")
    repo = tmp_path / "repo"
    init_repo(repo)
    assert import_from_cache(repo, commit=True)["committed"] == 3
    before = git(repo, "rev-parse", "HEAD")
    calls = []

    def live(serial, *, refresh):
        assert refresh
        calls.append(serial)
        if serial == "1":
            cache.put_detail(serial, detail(serial, status="N"))
        return cache.get_detail(serial)

    monkeypatch.setattr(api_client, "get_admrule_detail", live)
    if entrypoint == "full":
        monkeypatch.setattr(fetch_cache, "fetch_all_current",
                            lambda **kw: listed if kw.get("history") is False else [*listed, repeal])
        fetch_cache.refresh(published_repo=repo, workers=1, skip_quota_check=True)
    else:
        # The current inventory also carries history outside the daily issue window.
        monkeypatch.setattr(update, "fetch_all_current",
                            lambda **kw: [] if "date_range" in kw else [*listed, repeal])
        update.run(repo=repo, workers=1, commit=True)
    result = snapshot.load_current_snapshot()
    assert result["rules"] == {"456": "3"}
    assert result["required_body_ids"] == ["456"]
    assert result["excluded"] == [{"id": "123", "serial": "2", "listed_serial": "1", "reason": "repeal"}]
    assert result["conflicts"] == []
    assert {"1", "2"} <= set(calls)
    assert git(repo, "rev-parse", "HEAD") == before
    assert cache.get_detail("1") and cache.get_detail("2")
    assert validate_current_snapshot(repo, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME) == []


@pytest.mark.parametrize("case", [
    "live_current", "future", "missing_date", "changed_detail", "changed_kind", "changed_predecessor", "re_enactment",
    "unavailable",
])
def test_unconfirmed_repeal_cannot_remove_a_listing(tmp_path, monkeypatch, case):
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    listed = [source_row("1")]
    original = snapshot.write_current_snapshot(listed, history_entries=[])
    effective = {"future": "20990101", "missing_date": ""}.get(case, "20240301")
    repeal = source_row("2", 현행연혁구분="연혁", 발령일자="20240201", 시행일자=effective,
                        제개정구분명="타법폐지", 제개정구분코드="200410")

    def live(serial, *, refresh):
        if serial == "1":
            return detail("1", status="Y" if case == "live_current" else "N",
                          issue="20240401" if case == "changed_predecessor" else "20240101")
        if case == "unavailable":
            raise api_client.NoResultError("unavailable", {serial: {None}})
        if case == "re_enactment":
            return detail("2", status="N", amendment="폐지제정", code="200407", issue="20240201", effective=effective)
        if case == "changed_kind":
            return detail("2", status="N", amendment="폐지", code="200404", issue="20240201", effective=effective)
        return detail("2", status="N", amendment="타법폐지", code="200410", issue="20240201",
                      effective="20240401" if case == "changed_detail" else effective)

    monkeypatch.setattr(api_client, "get_admrule_detail", live)
    if case in {"changed_detail", "changed_kind", "changed_predecessor", "re_enactment", "unavailable"}:
        with pytest.raises(api_client.SourceChanged):
            snapshot.write_current_snapshot(listed, history_entries=[repeal])
        assert snapshot.load_current_snapshot() == original
    else:
        assert snapshot.write_current_snapshot(listed, history_entries=[repeal])["rules"] == {"123": "1"}


@pytest.mark.parametrize("field, value", [("시행일자", "20240302"), ("제개정구분코드", "200410"), ("제개정구분명", "타법폐지")])
def test_lists_must_agree_on_a_repeal(tmp_path, monkeypatch, field, value):
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    monkeypatch.setattr(api_client, "get_admrule_detail", lambda *args, **kwargs: pytest.fail("detail before the list check"))
    repeal = source_row("2", 현행연혁구분="연혁", 발령일자="20240201", 시행일자="20240301",
                        제개정구분명="폐지", 제개정구분코드="200404")
    with pytest.raises(api_client.SourceChanged, match="different admrule repeals: 123/2"):
        snapshot.write_current_snapshot([source_row("1"), repeal], history_entries=[{**repeal, field: value}])
    assert snapshot.load_current_snapshot() is None


@pytest.mark.parametrize("entrypoint", ["update", "fetch_cache"])
def test_withdrawn_later_revision_does_not_override_current_list(tmp_path, monkeypatch, entrypoint):
    """Replay the 58424 source transition observed on December 16 and 17."""
    from types import SimpleNamespace

    from admrules import api_client, checkpoint

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    listed, withdrawn, replacement = "2100000281328", "2100000289334", "2100000289642"
    cache.put_detail(listed, detail(listed, issue="20260608"))
    issued = detail(withdrawn, issue="20261207")
    cache.put_detail(withdrawn, issued)
    snapshot.write_current_snapshot([source_row(withdrawn)], history_entries=[])
    repo = tmp_path / "repo"
    init_repo(repo)
    assert import_from_cache(repo, commit=True)["committed"] == 2
    base = git(repo, "rev-parse", "HEAD")
    responses = {
        listed: detail(listed, issue="20260608", status="N"),
        withdrawn: "<Law>일치하는 행정규칙이 없습니다.</Law>".encode(),
        replacement: detail(replacement, issue="20261207"),
    }
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(content=responses[params["ID"]]))
    rows = [source_row(listed)]
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda **kw: rows)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kw: rows)
    monkeypatch.setattr(update, "listed_history", lambda serials, issued: [])

    if entrypoint == "update":
        # The earlier revision is current again, and the source now gives it the status N.
        stats = update.run(repo=repo, workers=1, commit=True)
        assert (stats["committed"], stats["snapshot_committed"]) == (0, 1)
        assert f"본문 {listed}" in next(repo.rglob("본문.md")).read_text()
        assert git(repo, "rev-parse", "HEAD^") == base
        base = git(repo, "rev-parse", "HEAD")
    else:
        fetch_cache.refresh(published_repo=repo, workers=1, skip_quota_check=True)
        assert (cache.CACHE_DIR / "retired" / f"{withdrawn}.xml").read_bytes() == issued
    selection = snapshot.load_current_snapshot()
    assert selection["rules"] == {"123": listed}
    assert selection["conflicts"] == [{"id": "123", "serial": listed, "reason": "current_list_detail_disagreement"}]
    assert selection["excluded"] == [{"id": "123", "serial": withdrawn, "reason": "live_detail_no_result"}]
    assert cache.get_detail(listed) == responses[listed]
    assert cache.get_detail(withdrawn) == issued
    assert git(repo, "rev-parse", "HEAD") == base
    assert not git(repo, "status", "--porcelain")

    rows[:] = [source_row(replacement)]
    update.run(repo=repo, workers=1, commit=True)
    assert snapshot.load_current_snapshot()["rules"] == {"123": replacement}
    assert snapshot.load_current_snapshot()["conflicts"] == []
    assert git(repo, "rev-parse", "HEAD^") == base
    assert validate_current_snapshot(repo, cache.CACHE_DIR / snapshot.SNAPSHOT_NAME) == []


def test_retry_cannot_forget_previous_identity_after_refresh(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from admrules import api_client
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1"))
    cache.put_detail("2", detail("2").replace(b">123<", b">456<"))
    before = snapshot.write_current_snapshot([source_row("1"), source_row("2", 행정규칙ID="456")])
    live = detail("2", status="N").replace(b">123<", b">789<")
    monkeypatch.setattr(api_client, "_request", lambda *args: SimpleNamespace(content=live))
    attempt = fetch_cache.retry_source_change(snapshot.write_current_snapshot)
    with pytest.raises(RuntimeError, match="Supplemental admrule identity mismatch"):
        attempt([source_row("1")], history_entries=[])
    assert snapshot.load_current_snapshot() == before


@pytest.mark.parametrize("full_check", [False, True])
def test_recheck_unpublished_future_revision_before_import(tmp_path, monkeypatch, full_check):
    from types import SimpleNamespace

    from admrules import api_client, checkpoint

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    repo = tmp_path / "repo"
    init_repo(repo)
    git(repo, "commit", "--allow-empty", "-m", "initial commit")
    cache.put_detail("1", detail("1"))
    cache.put_detail("2", detail("2", issue="20230101", status="N"))
    import_from_cache(repo, commit=True)
    if not full_check:
        # A message without a published document is not a publication.
        (repo / "README.md").write_text("안내\n", encoding="utf-8")
        git(repo, "add", "README.md")
        git(repo, "commit", "-m", "README\n\n행정규칙일련번호: 3")
    base = git(repo, "rev-parse", "HEAD")
    # nw=1 also includes future revisions classified as history.
    rows = [source_row("1"), source_row("2", 현행연혁구분="연혁"),
            source_row("3", 현행연혁구분="연혁", 발령일자="20241201", 시행일자="20990101")]
    stale = detail("3", issue="20241201", effective="20990101", status="N")
    cache.put_detail("3", stale)
    fresh = stale.replace("본문 3".encode(), "정정된 본문".encode())
    calls = []

    def request(url, params):
        serial = params["ID"]
        calls.append(serial)
        return SimpleNamespace(content={"1": detail("1"), "3": fresh}[serial])

    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(fetch_cache, "fetch_all_current", lambda **kw: rows)
    monkeypatch.setattr(update, "fetch_all_current", lambda **kw: rows)
    if full_check:
        fetch_cache.refresh(published_repo=repo, workers=1, skip_quota_check=True)
        assert git(repo, "rev-parse", "HEAD") == base
    else:
        assert update.run(repo=repo, commit=True, workers=1)["committed"] == 1
        event = git(repo, "log", "-1", "--format=%H", "--grep=^행정규칙일련번호: 3$")
        path = next(repo.rglob("본문.md")).relative_to(repo).as_posix()
        assert "정정된 본문" in git(repo, "show", f"{event}:{path}")
    assert calls.count("3") == 1 and "2" not in calls
    assert cache.get_detail("3") == fresh
    assert snapshot.load_current_snapshot()["rules"] == {"123": "1"}


@pytest.mark.parametrize("entrypoint", ["fetch", "update"])
@pytest.mark.parametrize("second", ["recovered", "unavailable", "timeout", "wrong_serial", "malformed", "api_error"])
def test_omitted_current_rule_needs_two_explicit_no_results(tmp_path, monkeypatch, entrypoint, second):
    from types import SimpleNamespace
    from xml.etree import ElementTree

    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    rows = [source_row("1")]
    cache.put_detail("1", detail("1"))
    original = detail("2", name="두번째 규정").replace(b">123<", b">456<")
    cache.put_detail("2", original)
    previous = snapshot.write_current_snapshot(rows + [source_row("2", 행정규칙ID="456")])
    module = fetch_cache if entrypoint == "fetch" else update
    monkeypatch.setattr(module, "fetch_all_current", lambda **kwargs: rows)
    monkeypatch.setattr(update, "listed_history", lambda serials, issued: [])
    missing = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()
    responses = iter([missing, {"recovered": original, "unavailable": missing, "timeout": TimeoutError(),
                                "wrong_serial": detail("3"), "malformed": b"<Law>",
                                "api_error": "<Law><result>실패</result></Law>".encode()}[second]])
    calls = []

    def request(url, params):
        if params["ID"] == "1":
            return SimpleNamespace(content=detail("1"))
        calls.append(params["ID"])
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return SimpleNamespace(content=response)

    monkeypatch.setattr(api_client, "_request", request)
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    run = (lambda: fetch_cache.refresh(skip_quota_check=True)) if entrypoint == "fetch" else (
        lambda: update.run(repo=tmp_path / "out", workers=1))
    if second in {"recovered", "unavailable"}:
        run()
        selection = snapshot.load_current_snapshot()
        if second == "recovered":
            assert selection["rules"] == previous["rules"]
            assert not selection["excluded"]
            assert (cache.CACHE_DIR / "2.xml").read_bytes() == original
        else:
            assert selection["rules"] == {"123": "1"}
            assert selection["excluded"] == [{"id": "456", "serial": "2", "reason": "live_detail_no_result"}]
    else:
        with pytest.raises({"timeout": TimeoutError, "malformed": ElementTree.ParseError}.get(second, RuntimeError)):
            run()
        assert snapshot.load_current_snapshot() == previous
        assert not (cache.CACHE_DIR / "retired").exists()
    assert calls == ["2", "2"]
    assert cache.get_detail("2") == original


@pytest.mark.parametrize("same_identity", [True, False])
def test_history_listing_blocks_exclusion_even_if_omitted_from_current(tmp_path, monkeypatch, same_identity):
    from types import SimpleNamespace
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    rows = [source_row("1")]
    cache.put_detail("1", detail("1"))
    previous = snapshot.write_current_snapshot(rows)
    identity = "123" if same_identity else "456"
    xml = detail("2", issue="20240201").replace(b">123<", f">{identity}<".encode())
    cache.put_detail("2", xml)
    history = [source_row("2", 행정규칙ID=identity, 발령일자="20240201", 현행연혁구분="연혁")]
    missing = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(
        content=missing if params["ID"] == "2" else detail("1")))
    with pytest.raises(api_client.NoResultError):
        snapshot.write_current_snapshot(rows, history_entries=history)
    assert snapshot.load_current_snapshot() == previous
    assert cache.get_detail("2") == xml


def test_different_withdrawals_on_consecutive_inventories(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from admrules import api_client, checkpoint

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(checkpoint, "CHECKPOINT_FILE", tmp_path / "checkpoint.json")
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    waits = []
    monkeypatch.setattr(fetch_cache, "sleep", waits.append)
    monkeypatch.setattr(fetch_cache, "committed_serials", lambda repo: {"1"})
    rows = [source_row("1")]
    cache.put_detail("1", detail("1"))
    snapshot.write_current_snapshot(rows)
    for serial in ("2", "3"):
        cache.put_detail(serial, detail(serial, status="N"))
    history = iter([rows + [source_row(s, 현행연혁구분="연혁")] for s in ("2", "3")] + [rows])

    def inventory(**kwargs):
        assert not (cache.CACHE_DIR / "retired").exists()
        return next(history) if kwargs.get("history", True) else rows

    monkeypatch.setattr(fetch_cache, "fetch_all_current", inventory)
    missing = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(
        content=detail("1") if params["ID"] == "1" else missing))
    fetch_cache.refresh(published_repo=tmp_path / "repo", workers=1, skip_quota_check=True)
    assert len(waits) == 2 and 0 < waits[0] < waits[1]
    assert checkpoint.get_processed_serials() == set()
    assert snapshot.load_current_snapshot()["rules"] == {"123": "1"}
    for serial in ("2", "3"):
        assert (cache.CACHE_DIR / "retired" / f"{serial}.xml").read_bytes() == detail(serial, status="N")


@pytest.mark.parametrize("issued, window", [("20210101", "20210101~20210101"), ("", "")])
@pytest.mark.parametrize("still_listed", [True, False])
def test_daily_window_cannot_hide_listed_history(tmp_path, monkeypatch, issued, window, still_listed):
    """Read the history list of the issue date, or the complete list if the date is unknown."""
    from types import SimpleNamespace
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(fetch_cache, "sleep", lambda _: None)
    rows = [source_row("1")]
    older = source_row("2", 행정규칙ID="456", 발령일자=issued)
    unrelated = source_row("9", 행정규칙ID="789", 발령일자=issued)
    cache.put_detail("1", detail("1"))
    cache.put_detail("2", detail("2", issue=issued).replace(b">123<", b">456<"))
    previous = snapshot.write_current_snapshot(rows + [older])
    windows = []

    def search(page, *, date_range, history, **kwargs):
        assert page == 1 and history is True
        windows.append(date_range)
        listed = [unrelated, older] if still_listed else [unrelated]
        return {"totalCnt": len(listed), "admrules": listed}

    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [] if "date_range" in kwargs else rows)
    monkeypatch.setattr(fetch_cache, "search_admrules", search)
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(
        content=detail("1") if params["ID"] == "1" else "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()))
    if still_listed:
        with pytest.raises(api_client.NoResultError, match="Missing live details"):
            update.run(repo=tmp_path / "out", workers=1)
        assert windows == [window, window]
        assert snapshot.load_current_snapshot() == previous
        assert not (tmp_path / "out").exists()
    else:
        update.run(repo=tmp_path / "out", workers=1)
        assert windows == [window]
        assert snapshot.load_current_snapshot()["excluded"] == [
            {"id": "456", "serial": "2", "reason": "live_detail_no_result"}]


def test_withdrawal_check_uses_the_original_issue_date_of_a_published_document(tmp_path, monkeypatch):
    """A published document shows a date before 1970 as 1970-01-01."""
    from datetime import date
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("1", detail("1", issue="19600101"))
    cache.put_detail("2", detail("2", issue="19650301"))
    repo = tmp_path / "repo"
    init_repo(repo)
    import_from_cache(repo, commit=True)
    (cache.CACHE_DIR / "2.xml").unlink()

    def live(serial, *, refresh):
        if serial == "2":
            raise api_client.NoResultError("no result", {serial: {None}})
        return cache.get_detail(serial)

    monkeypatch.setattr(api_client, "get_admrule_detail", live)
    reads = []
    rows = [source_row("1", 발령일자="19600101")]
    selection = snapshot.write_current_snapshot(rows, history_entries=[], repo=repo,
                                                read_history=lambda serials, issued: reads.append((serials, issued)) or [])
    assert reads == [({"2"}, {date(1965, 3, 1)})]
    assert selection["rules"] == {"123": "1"}
    assert selection["excluded"] == [{"id": "123", "serial": "2", "reason": "live_detail_no_result"}]


@pytest.mark.parametrize("outcome", ["withdrawn", "listed", "recovered"])
def test_new_collection_finds_a_missing_revision_that_left_the_current_list(tmp_path, monkeypatch, outcome):
    """The next list can show the revision only as history outside the daily window."""
    from types import SimpleNamespace
    from admrules import api_client

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(api_client, "BACKOFF_BASE_SECONDS", 0)
    monkeypatch.setattr(fetch_cache, "sleep", lambda _: None)
    cache.put_detail("1", detail("1"))
    rows = [source_row("1")]
    older = source_row("2", 행정규칙ID="456", 발령일자="20100101")
    currents = iter([[*rows, older], rows])
    monkeypatch.setattr(update, "fetch_all_current",
                        lambda **kwargs: [] if "date_range" in kwargs else next(currents))
    windows = []

    def search(page, *, date_range, **kwargs):
        windows.append(date_range)
        history = [source_row("9", 행정규칙ID="789")] + ([] if outcome == "withdrawn" else [{**older, "현행연혁구분": "연혁"}])
        return {"totalCnt": len(history), "admrules": history}

    monkeypatch.setattr(fetch_cache, "search_admrules", search)
    found = detail("2", issue="20100101", status="N").replace(b">123<", b">456<")
    missing = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()
    calls = []

    def request(url, params):
        if params["ID"] == "1":
            return SimpleNamespace(content=detail("1"))
        calls.append(params["ID"])
        return SimpleNamespace(content=found if outcome == "recovered" and len(calls) > 2 else missing)

    monkeypatch.setattr(api_client, "_request", request)
    if outcome == "listed":
        with pytest.raises(api_client.NoResultError, match="listed revisions"):
            update.run(repo=tmp_path / "out", workers=1)
        assert snapshot.load_current_snapshot() is None
    else:
        update.run(repo=tmp_path / "out", workers=1)
        assert snapshot.load_current_snapshot()["rules"] == {"123": "1"}
    assert windows == ["20100101~20100101"]
    assert calls == ["2"] * {"withdrawn": 2, "listed": 4, "recovered": 3}[outcome]
    assert cache.get_detail("2") == (found if outcome == "recovered" else None)


def test_published_repeal_ends_the_rule_on_its_effective_date(tmp_path, monkeypatch):
    """Publish a repeal before it is in force. Keep the rule until the effective date (#181)."""
    from datetime import datetime
    from types import SimpleNamespace
    from admrules import api_client

    today = [datetime(2026, 12, 18, 3, tzinfo=snapshot.ZoneInfo("Asia/Seoul"))]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return today[0]

    monkeypatch.setattr(snapshot, "datetime", Clock)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    other = detail("9", name="별도 규정").replace(b">123<", b">456<")
    cache.put_detail("1", detail("1"))
    cache.put_detail("9", other)
    repo = tmp_path / "repo"
    init_repo(repo)
    assert import_from_cache(repo, commit=True)["committed"] == 2
    responses = {"1": detail("1"), "9": other,
                 "2": detail("2", issue="20261218", effective="20261220", status="N", amendment="폐지", code="200404")}
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(content=responses[params["ID"]]))
    rows = [source_row("1"), source_row("9", 행정규칙ID="456")]
    repeal = source_row("2", 현행연혁구분="연혁", 발령일자="20261218", 시행일자="20261220",
                        제개정구분명="폐지", 제개정구분코드="200404")
    monkeypatch.setattr(update, "fetch_all_current", lambda **kwargs: [repeal] if "date_range" in kwargs else rows)

    def names():
        assert not git(repo, "status", "--porcelain")
        return sorted(path.parent.name for path in repo.rglob("본문.md"))

    assert update.run(repo=repo, workers=1, commit=True)["committed"] == 1
    assert names() == ["금융감독원 규정", "별도 규정"]
    head = git(repo, "rev-parse", "HEAD")
    assert "행정규칙일련번호: 2" in git(repo, "log", "-1", "--format=%B", "HEAD^")
    assert update.run(repo=repo, workers=1, commit=True)["snapshot_committed"] == 0
    assert git(repo, "rev-parse", "HEAD") == head

    # On the effective date the list can still have the rule, but its live detail is not current.
    today[0] = datetime(2026, 12, 20, 3, tzinfo=snapshot.ZoneInfo("Asia/Seoul"))
    responses["1"] = detail("1", status="N")
    stats = update.run(repo=repo, workers=1, commit=True)
    assert stats["committed"] == 0 and stats["snapshot_deleted"] == 1
    assert names() == ["별도 규정"]
    head = git(repo, "rev-parse", "HEAD")
    assert git(repo, "rev-list", "--count", "HEAD") == "5"
    rows.pop(0)
    assert update.run(repo=repo, workers=1, commit=True)["snapshot_committed"] == 0
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("case, removed, kept", [
    ("in_force", True, False), ("not_in_force", False, True), ("no_date", False, False), ("older_repeal", False, False),
    ("other_identity", False, False), ("not_a_repeal", False, False), ("missing_detail", False, False),
    ("one_missing_detail", False, False), ("no_repeal", False, False),
])
def test_only_a_later_published_repeal_explains_a_different_identity_set(tmp_path, monkeypatch, case, removed, kept):
    from datetime import date

    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
    cache.put_detail("5", detail("5", issue="20240501"))
    raw = detail("6", issue="20240401" if case == "older_repeal" else "20240601", status="N",
                 effective={"not_in_force": "20260102", "no_date": ""}.get(case, "20260101"),
                 amendment="일부개정" if case == "not_a_repeal" else "폐지", code="200403" if case == "not_a_repeal" else "200404")
    if case == "other_identity":
        raw = raw.replace(b">123<", b">456<")
    if case != "missing_detail":
        cache.put_detail("6", raw)
    repeals = {} if case == "no_repeal" else {"6": "2024-06-01"}
    if case == "one_missing_detail":
        repeals["7"] = "2024-07-01"
    document = {"행정규칙ID": "123", "행정규칙일련번호": "5", "발령일자": "2024-05-01"}
    today = date(2026, 1, 1)
    assert snapshot._published_repeal_explains("123", document, None, repeals, today) is removed
    assert snapshot._published_repeal_explains("123", None, "5", repeals, today) is kept


def test_consecutive_days_publish_each_source_change_once(tmp_path, monkeypatch):
    """Run the update day by day. A day with a change publishes it, and a day without a change has no commit."""
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from admrules import api_client
    from core.publication import publication_state

    first = datetime(2026, 12, 14, 3, tzinfo=snapshot.ZoneInfo("Asia/Seoul"))
    # Serial, ID, issue date, effective date, repeal.
    revisions = [("1", "101", "20240101", "20240101", False), ("2", "102", "20240101", "20240101", False),
                 ("3", "103", "20240101", "20240101", False), ("4", "104", "20240101", "20240101", False),
                 ("11", "101", "20261215", "20261215", False),   # Amendment in force at once.
                 ("12", "102", "20261216", "20261216", True),    # Repeal in force at once.
                 ("13", "103", "20261217", "20261220", True)]    # Repeal in force later.
    today = [first]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(today[0].timestamp(), tz)

    monkeypatch.setattr(snapshot, "datetime", Clock)
    monkeypatch.setattr(update, "datetime", Clock)
    monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")

    def current():
        day = f"{today[0]:%Y%m%d}"
        newest = {}
        for serial, identity, _, effective, repeal in revisions:
            if effective <= day:
                newest[identity] = None if repeal else serial
        return set(newest.values()) - {None}

    def source(serial):
        _, identity, issue, effective, repeal = next(row for row in revisions if row[0] == serial)
        amendment, code = ("폐지", "200404") if repeal else ("제정", "200401")
        return detail(serial, name=f"규정 {identity}", issue=issue, effective=effective, amendment=amendment, code=code,
                      status="Y" if serial in current() else "N").replace(b">123<", f">{identity}<".encode())

    def rows(date_range=None, **kwargs):
        start, end = date_range.split("~") if date_range else ("", f"{today[0]:%Y%m%d}")
        return [source_row(serial, 행정규칙ID=identity, 발령일자=issue, 시행일자=effective,
                           현행연혁구분="현행" if serial in current() else "연혁", 제개정구분명="폐지" if repeal else "제정",
                           제개정구분코드="200404" if repeal else "200401")
                for serial, identity, issue, effective, repeal in revisions
                if (start <= issue <= end if date_range else serial in current())]

    monkeypatch.setattr(update, "fetch_all_current", rows)
    monkeypatch.setattr(api_client, "_request", lambda url, params: SimpleNamespace(content=source(params["ID"])))
    repo = tmp_path / "repo"
    init_repo(repo)
    for serial in "1234":
        cache.put_detail(serial, source(serial))
    assert import_from_cache(repo, commit=True)["committed"] == 4

    def run():
        head = git(repo, "rev-parse", "HEAD")
        update.run(repo=repo, workers=1, commit=True)
        assert not git(repo, "status", "--porcelain")
        documents = {path.read_text(encoding="utf-8").split("행정규칙일련번호: ")[1].split("\n")[0].strip("'\"")
                     for path in repo.rglob("본문.md")}
        assert documents == current()
        messages = git(repo, "log", "--reverse", "--format=%B", f"{head}..HEAD")
        return messages.count("행정규칙일련번호: "), messages.count("현행 트리 생성")

    published = []
    for day in range(10):
        today[0] = first + timedelta(days=day)
        published.append(run())
        assert run() == (0, 0)
    # Publications and corrections of the current tree, December 14 to 23.
    assert published == [(0, 0), (1, 0), (1, 0), (1, 1), (0, 0), (0, 0), (0, 1), (0, 0), (0, 0), (0, 0)]
    originals = publication_state(repo).originals
    assert {serial: len(entries) for (_, serial), entries in originals.items()} == dict.fromkeys(
        ["1", "2", "3", "4", "11"], 1)
