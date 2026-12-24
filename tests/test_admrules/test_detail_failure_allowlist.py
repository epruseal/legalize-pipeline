import json
from datetime import date
from pathlib import Path

import pytest
import yaml

import admrules.detail_failure_allowlist as allowlist
from admrules.detail_failure_allowlist import DetailFailureAllowlistSchemaError


@pytest.fixture(autouse=True)
def clear_allowlist_cache():
    allowlist.load_allowlist.cache_clear()
    yield
    allowlist.load_allowlist.cache_clear()


def _write_allowlist(tmp_path: Path, entries: list[dict]) -> Path:
    path = tmp_path / "known_detail_failures.yaml"
    path.write_text(yaml.dump({"entries": entries}, allow_unicode=True), encoding="utf-8")
    return path


def _entry(
    serial: str = "2100000000001",
    expected_error: str | list[str] = "500 Server Error",
    expires_on: str = "2099-01-01",
) -> dict:
    return {
        "serial": serial,
        "reason": "upstream_http_500",
        "expected_error": expected_error,
        "expires_on": expires_on,
    }


def test_is_accepted_requires_unexpired_matching_error(tmp_path: Path, monkeypatch):
    path = _write_allowlist(tmp_path, [_entry()])
    monkeypatch.setattr(allowlist, "_DEFAULT_PATH", path)
    allowlist.load_allowlist.cache_clear()

    assert allowlist.is_accepted("2100000000001", "500 Server Error", today=date(2026, 7, 5))
    assert not allowlist.is_accepted("2100000000001", "not well-formed", today=date(2026, 7, 5))
    assert not allowlist.is_accepted("2100000000001", "500 Server Error", today=date(2100, 1, 1))


def test_load_allowlist_rejects_duplicate_serial(tmp_path: Path):
    path = _write_allowlist(tmp_path, [_entry(), _entry()])
    allowlist.load_allowlist.cache_clear()

    with pytest.raises(DetailFailureAllowlistSchemaError, match="duplicate serial"):
        allowlist.load_allowlist(path)


def test_load_allowlist_rejects_missing_required_field(tmp_path: Path):
    bad = _entry()
    bad.pop("expected_error")
    path = _write_allowlist(tmp_path, [bad])
    allowlist.load_allowlist.cache_clear()

    with pytest.raises(DetailFailureAllowlistSchemaError, match="expected_error"):
        allowlist.load_allowlist(path)


@pytest.mark.parametrize("expected_error", [[], ["500 Server Error", ""]])
def test_load_allowlist_rejects_invalid_expected_error_list(tmp_path: Path, expected_error: list[str]):
    path = _write_allowlist(tmp_path, [_entry(expected_error=expected_error)])
    allowlist.load_allowlist.cache_clear()

    with pytest.raises(DetailFailureAllowlistSchemaError, match="expected_error"):
        allowlist.load_allowlist(path)


def test_default_allowlist_has_only_the_published_error_pages_of_issue_45():
    entries = allowlist.load_allowlist()
    assert set(entries) == {"2000000002205", "2100000001014", "2100000001016"}
    assert {entry["expires_on"] for entry in entries.values()} == {"2027-03-24"}


def test_only_verified_html_responses_match_the_retried_error(fixtures_dir):
    evidence = json.loads((fixtures_dir / "detail_failures_20261102.json").read_text())
    examples = [row for row in evidence["records"] if row["target"] == "admrul" and "xhtml" in row["error"]]
    assert len(examples) == 3
    for row in examples:
        observed = date(2026, 11, 28)
        assert allowlist.is_accepted(row["id"], "sha256=" + row["sha256"], today=observed)
        assert not allowlist.is_accepted(row["id"], "possible service maintenance", today=observed)
