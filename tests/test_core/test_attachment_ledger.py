"""prepare-new fetches and converts the attachments of new and changed documents (#197)."""

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import attachment_ledger, attachments, enforcement_update
from tests.test_core.test_enforcement_attachments import law, rule

ERROR_RESPONSE = (Path(__file__).parents[1] / "fixtures/error_response.xml").read_bytes()


@pytest.fixture(params=["laws", "admrules"])
def env(request, tmp_path, monkeypatch, attachment_store):
    """Two complete documents in the ledger. The network and the converter are fake."""
    corpus = request.param
    cache = tmp_path / "cache"
    if corpus == "laws":
        from laws import attachments as command, cache as storage
        folder, prefix = cache / "detail", "detail/"
    else:
        from admrules import attachments as command, cache as storage
        folder, prefix = cache, ""
    folder.mkdir(parents=True)
    monkeypatch.setattr(storage, "CACHE_DIR", cache)
    monkeypatch.setattr(attachments, "DEFAULT_DELAY", 0)
    e = SimpleNamespace(corpus=corpus, cache=cache, folder=folder, store=attachment_store, requests=[], reasons={},
                        converted=[], reads=[], hashed=[], now="2026-12-01T00:00:00Z",
                        ledger=attachment_store.root / f"prepared-{corpus}.tsv")

    def put(serial, keys, body="본문", path=None):
        make = (lambda: law("000001", "가법", serial, "20200101", "20200201", body, keys)) if corpus == "laws" else (
            lambda: rule("R1", serial, "가 지침", "20200101", "20200201", body, keys))
        path = path or folder / f"{serial}.xml"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(make())
        return path

    def download(self, url):
        key = attachments.link_key(url)
        e.requests.append(key)
        reason = e.reasons.get(key)
        if isinstance(reason, list):  # one result for each request
            reason = reason.pop(0)
        if isinstance(reason, BaseException):
            raise reason
        if reason:
            return attachments.FetchResult("failed", 3, reason=reason)
        return attachments.FetchResult("ok", 1, b"%PDF " + key.encode(), "pdf")

    def convert(kordoc, path, *args):
        if "convert" in e.reasons:
            raise e.reasons["convert"]
        e.converted.append(path.parent.name)
        return ("ok", "변환 본문\n")

    original = attachment_ledger._read
    monkeypatch.setattr(attachment_ledger, "_read", lambda c, path: e.reads.append(path.name) or original(c, path))
    fingerprint = enforcement_update._fingerprint
    monkeypatch.setattr(enforcement_update, "_fingerprint", lambda path: e.hashed.append(path.name) or fingerprint(path))
    monkeypatch.setattr(attachments.Fetcher, "download", download)
    monkeypatch.setattr(attachments, "kordoc_version", lambda executable: "test")
    monkeypatch.setattr(attachments, "_run_kordoc", convert)
    monkeypatch.setattr(attachments, "_now", lambda: e.now)
    e.put = put
    e.module = command
    e.run = lambda *options: command.main(["prepare-new", *options])
    e.done = lambda: {source.removeprefix(prefix).removesuffix(".xml")
                      for source, digest in attachment_ledger.Ledger(command.CORPUS).digests.items() if digest != "-"}
    put("501", ["11", None])
    put("601", [])
    attachment_store.converted("11", "변환 본문\n")
    assert e.run("--all") == 0 and e.done() == {"501", "601"}
    e.reads.clear()
    return e


def listed(env, capsys):
    capsys.readouterr()
    assert env.run("--list") == 0
    return capsys.readouterr().out.split()


def test_only_new_and_corrected_documents_are_prepared(env, capsys):
    """Criterion 1. The second run reads no document and sends no request."""
    env.put("502", ["21", "11"])
    env.put("601", ["22"])
    assert env.run() == 0
    assert env.requests == ["21", "22"] and env.converted == ["21", "22"]
    assert env.reads == ["502.xml", "601.xml"]
    assert "new=2 done=2 pending=0 errors=0 not_tried=0 fetched=2" in capsys.readouterr().out
    assert env.hashed == ["501.xml", "502.xml", "601.xml"]
    env.reads.clear(), env.requests.clear(), env.hashed.clear()
    assert env.run() == 0
    assert env.reads == env.requests == env.hashed == [] and env.done() == {"501", "502", "601"}


def test_interrupted_run_continues(env):
    """Criterion 2. The next run does not send a request again for a complete attachment."""
    for serial, keys in (("701", ["31"]), ("702", ["32", "33"]), ("703", ["34"])):
        env.put(serial, keys)
    env.reasons["33"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert env.done() == {"501", "601", "701"}
    env.reasons.clear(), env.requests.clear()
    assert env.run() == 0
    assert env.requests == ["33", "34"] and env.done() == {"501", "601", "701", "702", "703"}


@pytest.mark.parametrize("case", ["old_time", "same_size_and_time"])
def test_file_time_does_not_hide_a_document(env, case):
    """Criterion 3."""
    assert env.run() == 0  # Save the digests.
    if case == "old_time":
        path = env.put("502", ["21"])
        os.utime(path, (1, 1))
    else:
        path = env.folder / "501.xml"
        before = path.stat()
        env.put("501", ["21", None])
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert (path.stat().st_size, path.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert env.run() == 0
    assert env.requests == ["21"]


def test_transient_failure_waits_for_the_next_run(env, capsys):
    """Criteria 4 and 8. Two documents share the key, and each run tries it once."""
    for serial, keys in (("701", ["31"]), ("702", ["32"]), ("703", ["31", "33"])):
        env.put(serial, keys)
    env.reasons["31"] = "http_503"
    assert env.run() == 0  # A pending attachment is not an error.
    assert env.requests == ["31", "32", "33"] and env.done() == {"501", "601", "702"}
    assert "done=1 pending=2" in capsys.readouterr().out
    assert listed(env, capsys) == ["701", "703"]
    env.requests.clear()
    env.now = "2026-12-05T00:00:00Z"  # More than three days later the failure is final.
    assert env.run() == 0
    assert env.requests == ["31"] and env.done() == {"501", "601", "701", "702", "703"}
    assert "failures=(수집실패:http_503=1)" in capsys.readouterr().out


def test_404_is_tried_at_the_end_and_in_the_next_runs(env, capsys):
    """#248. The document shows the failure and stays a target until the attachment arrives."""
    env.put("701", ["31"])
    env.put("702", ["32", "31"])
    env.put("703", ["33"])
    env.reasons.update({"31": "http_404", "33": ["http_404", None]})
    assert env.run() == 0
    assert env.requests == ["31", "32", "33", "31", "33"]
    out = capsys.readouterr().out
    assert "new=3 done=1 pending=2 errors=0 not_tried=0 fetched=2 pending_attachments=1 failures=(수집실패:http_404=1)" in out
    assert env.done() == {"501", "601", "703"} and listed(env, capsys) == ["701", "702"]
    meta = attachments.read_meta(env.store.dir("31"), "31")
    assert (meta["reason"], meta["first_failed_at"]) == ("http_404", "2026-12-01T00:00:00Z")
    env.requests.clear()
    env.now = "2026-12-02T00:00:00Z"
    env.reasons.clear()
    before = env.ledger.read_text().splitlines()
    assert env.run() == 0
    assert env.requests == ["31"] and env.done() == {"501", "601", "701", "702", "703"}
    assert len(set(env.ledger.read_text().splitlines()) - set(before)) == 2  # The daily rebuild copies by new lines.
    assert "first_failed_at" not in attachments.read_meta(env.store.dir("31"), "31")


@pytest.mark.parametrize("days", [["01", "02", "03", "04"], ["01", "09"]])
@pytest.mark.parametrize("answer", ["http_404", "http_503", "network_error"])
def test_404_is_final_after_the_period(env, days, answer):
    """The last try is after the period, also when no run was active for some days."""
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    for day in days:
        assert env.done() == {"501", "601"}
        env.now = f"2026-12-{day}T00:00:00Z"
        env.requests.clear()
        assert env.run() == 0
        assert env.requests == (["31", "31"] if env.reasons["31"] == "http_404" else ["31"])  # Only a 404 gets a second try.
        env.reasons["31"] = answer
    assert env.done() == {"501", "601", "701"}
    meta = attachments.read_meta(env.store.dir("31"), "31")
    assert meta["reason"] == "http_404" and not (env.store.dir("31") / "fetch_pending.json").exists()
    env.requests.clear()
    env.put("702", ["31"])  # A new document does not start the tries again.
    assert env.run() == 0
    assert env.requests == [] and env.done() == {"501", "601", "701", "702"}


def test_one_second_before_the_end_of_the_period_the_404_still_waits(env):
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    assert env.run() == 0
    env.now = "2026-12-03T23:59:59Z"
    assert env.run() == 0
    assert env.done() == {"501", "601"}


def test_period_starts_at_the_first_404_of_the_run(env, monkeypatch):
    """The second try can be hours later. The period must not start again then."""
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    times = ["01T09:30", "01T09:45", "04T09:30", "04T09:31"]  # one for each request
    monkeypatch.setattr(attachments, "_now", lambda: f"2026-12-{times[len(env.requests) - 1]}:00Z")
    assert env.run() == env.run() == 0
    assert len(env.requests) == 4
    assert attachments.read_meta(env.store.dir("31"), "31")["first_failed_at"] == "2026-12-01T09:30:00Z"
    assert env.done() == {"501", "601", "701"}


def test_first_404_in_the_future_does_not_extend_the_period(env):
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    env.now = "2030-01-01T00:00:00Z"  # a wrong clock
    assert env.run() == 0
    env.now = "2026-12-01T00:00:00Z"
    assert env.run() == 0
    assert attachments.read_meta(env.store.dir("31"), "31")["first_failed_at"] == env.now


@pytest.mark.parametrize("stop", ["error", "response limit"])
def test_404_is_recorded_when_its_document_does_not_complete(env, monkeypatch, capsys, stop):
    """Without a record, the daily build shows the attachment as not tried, and the period does not start."""
    env.put("701", ["31", "32", "33", None])
    env.reasons["31"] = "http_404"
    if stop == "error":
        env.reasons["32"] = OSError("the disk is full")
    else:
        monkeypatch.setattr(attachments, "MAX_NO_RESPONSE", 1)
        env.reasons["32"] = "network_error"
    assert env.run() == (stop == "error")
    assert env.requests == ["31", "32"] + ["31"] * (stop == "error")
    assert f"errors={int(stop == 'error')} not_tried={int(stop != 'error')}" in capsys.readouterr().out
    meta = attachments.read_meta(env.store.dir("31"), "31")
    assert (meta["reason"], meta["first_failed_at"]) == ("http_404", "2026-12-01T00:00:00Z")
    assert env.done() == {"501", "601"}


def test_waiting_404_is_not_tried_after_the_response_limit(env, monkeypatch, capsys):
    env.put("702", ["32"])
    env.reasons["32"] = "http_404"
    assert env.run() == 0
    before = (env.store.dir("32") / "meta.json").read_bytes()
    monkeypatch.setattr(attachments, "MAX_NO_RESPONSE", 1)
    env.put("701", ["31"])
    env.reasons["31"] = "network_error"
    env.requests.clear()
    assert env.run() == 0
    assert env.requests == ["31"] and (env.store.dir("32") / "meta.json").read_bytes() == before
    assert "pending=1 errors=0 not_tried=1" in capsys.readouterr().out


def test_link_errors_of_a_document_with_a_second_try_are_counted(env, capsys):
    env.put("701", ["31", None])
    env.reasons["31"] = ["http_404", None]
    assert env.run() == 0
    assert "failures=(링크오류=1)" in capsys.readouterr().out


def test_another_answer_ends_the_tries_of_a_404(env):
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    assert env.run() == 0
    env.reasons["31"] = "html_error"
    env.requests.clear()
    assert env.run() == 0
    assert env.requests == ["31"] and env.done() == {"501", "601", "701"}


def test_transient_failure_and_404_share_one_period(env):
    env.put("701", ["31"])
    env.reasons["31"] = "http_503"
    assert env.run() == 0
    env.now, env.reasons["31"] = "2026-12-04T00:00:00Z", "http_404"
    assert env.run() == 0
    assert env.done() == {"501", "601", "701"}


@pytest.mark.parametrize("command", ["earlier version", "fetch", "update"])
def test_404_of_other_commands_is_final(env, command):
    """A published document can show it. The tries of the other document must not change that document."""
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    if command == "earlier version":
        env.store.fetch_failed("31", "http_404", 404)
    elif command == "fetch":
        assert env.module.main(["fetch", "--id", "701", "--delay", "0"]) == 0
    else:
        with attachments.rendering_disabled():
            attachments.prepare_attachments(env.module.CORPUS, ["701"], attachments.PreparationOptions())
    assert env.run() == 0 and env.done() == {"501", "601", "701"}
    env.requests.clear()
    env.reasons.clear()
    env.put("702", ["31"])
    assert env.run() == 0
    assert env.requests == [] and env.done() == {"501", "601", "701", "702"}


def test_new_ledger_leaves_out_a_waiting_404(env):
    env.put("701", ["31"])
    env.reasons["31"] = "http_404"
    assert env.run() == env.run("--all") == 0
    assert env.done() == {"501", "601"}
    env.reasons.clear()
    assert env.run() == 0 and env.done() == {"501", "601", "701"}


def test_404_waits_for_the_next_run_when_the_response_limit_ends_the_requests(env, monkeypatch, capsys):
    monkeypatch.setattr(attachments, "MAX_NO_RESPONSE", 1)
    for number, reason in enumerate(["http_404", "network_error", None]):
        env.put(f"70{number}", [f"3{number}"])
        env.reasons[f"3{number}"] = reason
    assert env.run() == 0
    assert env.requests == ["30", "31"]
    assert "new=3 done=0 pending=2 errors=0 not_tried=1" in capsys.readouterr().out
    assert attachments.read_meta(env.store.dir("30"), "30")["reason"] == "http_404"


@pytest.mark.parametrize("damage", ["second try", "time"])
def test_damage_of_a_404_is_an_error_and_the_others_continue(env, capsys, damage):
    env.put("701", ["31"])
    env.put("702", ["32"])
    if damage == "second try":
        env.reasons["31"] = ["http_404", OSError("the disk is full")]
    else:
        env.reasons["31"] = "http_404"
        assert env.run() == 0
        env.put("702", ["33"])
        path = env.store.dir("31") / "meta.json"
        path.write_text(path.read_text().replace('"first_failed_at": "2026', '"first_failed_at": "x'))
    assert env.run() == 1
    assert "701.xml" in capsys.readouterr().err and env.done() == {"501", "601", "702"}


def test_pending_attachment_that_arrives_later_completes_the_document(env):
    """Criterion 4."""
    env.put("701", ["31"])
    env.reasons["31"] = "http_503"
    assert env.run() == 0 and env.done() == {"501", "601"}
    env.reasons.clear()
    assert env.run() == 0
    assert env.requests == ["31", "31"] and env.done() == {"501", "601", "701"}


def test_link_error_is_final_and_counted(env, capsys):
    env.put("701", [None])
    assert env.run() == 0
    assert "failures=(링크오류=1)" in capsys.readouterr().out and env.done() == {"501", "601", "701"}


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_unusable_time_limit_is_refused(env, value):
    """A conversion without time would write a final failure."""
    env.put("701", ["31"])
    with pytest.raises(SystemExit):
        env.run("--timeout", value)
    assert env.requests == []


def test_no_response_ends_the_requests(env, monkeypatch, capsys):
    monkeypatch.setattr(attachments, "MAX_NO_RESPONSE", 2)
    for number in range(4):
        env.put(f"70{number}", [f"3{number}"])
        env.reasons[f"3{number}"] = "network_error"
    assert env.run() == 0
    assert env.requests == ["30", "31"]
    assert "new=4 done=0 pending=2 errors=0 not_tried=2" in capsys.readouterr().out


@pytest.mark.parametrize("damage", ["document", "error_response", "converted.md", "file.bin", "lock"])
def test_damage_is_an_error_and_the_others_continue(env, capsys, damage):
    path = env.put("701", ["31"])
    env.put("702", ["32"])
    if damage == "document":
        path.write_bytes(b"<broken")
    elif damage == "error_response":
        path.write_bytes(ERROR_RESPONSE)
    elif damage == "lock":
        (env.store.dir("31") / ".lock").mkdir(parents=True)  # The key cannot be locked.
    else:
        env.store.converted("31", "변환 본문\n")
        env.store.write("31", damage, b"changed")
    assert env.run() == 1
    assert "701.xml" in capsys.readouterr().err
    assert env.requests == ["32"] and env.done() == {"501", "601", "702"}
    if damage in ("converted.md", "file.bin"):
        assert (env.store.dir("31") / damage).read_bytes() == b"changed"  # The evidence stays.
    env.run("--all")  # This check reads what the compiler reads, so it does not read file.bin.
    assert env.done() == {"501", "601", "702"} | ({"701"} if damage == "file.bin" else set())


def test_source_name_that_the_ledger_cannot_hold(env, capsys):
    env.put("7\t01", ["31"])
    env.put("702", ["32"])
    assert env.run() == 1
    assert "cannot hold the source name" in capsys.readouterr().err
    assert env.requests == ["32"] and env.done() == {"501", "601", "702"}
    assert env.run("--all") == 1 and env.done() == {"501", "601", "702"}


def test_unfinished_last_line_is_dropped(env):
    """Criterion 5."""
    env.put("701", ["31"])
    complete = env.ledger.read_bytes()
    env.ledger.write_bytes(complete + "detail/701.xml\tab".encode())
    assert env.run() == 0
    assert env.requests == ["31"] and env.done() == {"501", "601", "701"}
    text = env.ledger.read_bytes()
    assert text.startswith(complete) and text.count(b"\n") == 3 and text.endswith(b"\n")


@pytest.mark.parametrize("state, options", [
    (state, options)
    for state in (None, b"damaged", b"detail/\xff.xml\t" + b"a" * 64, b"../701.xml\t" + b"a" * 64)
    for options in (["prepare-new"], ["prepare-new", "--list"], ["fetch", "--id", "701", "--retry-failed"])
    if state or options[0] != "fetch"  # fetch does not need a ledger.
])
def test_unusable_ledger_stops_before_the_requests(env, state, options, capsys):
    """Criterion 5."""
    env.put("701", ["31"])
    if state is None:
        env.ledger.unlink()
    else:
        env.ledger.write_bytes(state + b"\n" + env.ledger.read_bytes())
    assert env.module.main(options) == 1
    assert env.requests == [] and str(env.ledger) in capsys.readouterr().err


def test_list_changes_nothing(env, tmp_path, capsys):
    """Criterion 5."""
    env.put("701", ["31"])
    env.ledger.write_bytes(env.ledger.read_bytes() + b"unfinished")

    def files():
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in tmp_path.rglob("*") if path.is_file()}

    before = files()
    assert listed(env, capsys) == ["701"]
    assert files() == before


@pytest.mark.parametrize("on", [False, True])
def test_rendering_mode_does_not_change(env, tmp_path, on):
    """Criterion 6."""
    env.put("701", ["31"])
    other = tmp_path / "other"
    other.mkdir()
    with attachments.configured(other) if on else attachments.rendering_disabled():
        assert env.run() == env.run("--all") == 0
        assert attachments.rendering_root() == (other if on else None)
    assert env.requests == ["31"]


def test_new_ledger_has_only_complete_documents(env, tmp_path, monkeypatch, capsys):
    """Criterion 7. The ledger of a copy is valid for the original cache."""
    env.put("701", ["31"])                                # not fetched
    env.put("702", ["32", "11"])                          # not converted
    env.put("703", ["33", "34", "11"])                    # final failures
    env.store.fetched("32")
    env.store.fetch_failed("33")
    env.store.convert_failed("34")
    original = env.cache
    copy = shutil.copytree(env.cache, tmp_path / "copy")  # The copy has new times and inodes.
    from admrules import cache as admrules_cache
    from laws import cache as laws_cache
    storage = laws_cache if env.corpus == "laws" else admrules_cache
    monkeypatch.setattr(storage, "CACHE_DIR", copy)
    assert env.run("--all") == 0
    assert env.requests == env.converted == []
    assert env.done() == {"501", "601", "703"}
    monkeypatch.setattr(storage, "CACHE_DIR", original)
    assert listed(env, capsys) == ["701", "702"]


def test_interrupted_digests_are_kept(env, monkeypatch):
    """Criterion 7. The first run reads each document for its digest, and a later run continues."""
    monkeypatch.setattr(attachment_ledger, "SAVE_SECONDS", -1)
    hashed = []
    original = enforcement_update._fingerprint

    def fingerprint(path):
        if path.name == "601.xml" and not hashed.count("stopped"):
            hashed.append("stopped")
            raise KeyboardInterrupt
        hashed.append(path.name)
        return original(path)

    monkeypatch.setattr(enforcement_update, "_fingerprint", fingerprint)
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert env.run() == 0
    assert hashed == ["501.xml", "stopped", "601.xml"]


def test_partial_digest_save_keeps_the_other_sources(tmp_path):
    first, second = tmp_path / "1.xml", tmp_path / "2.xml"
    first.write_text("1"), second.write_text("2")
    digests = enforcement_update.SourceDigests(tmp_path / "memo.json")
    digests.digest("1", first), digests.digest("2", second)
    digests.save()
    digests = enforcement_update.SourceDigests(tmp_path / "memo.json")
    digests.digest("1", first)
    digests.save(partial=True)
    assert set(enforcement_update.SourceDigests(tmp_path / "memo.json").memo) == {"1", "2"}
    digests.save()
    assert set(enforcement_update.SourceDigests(tmp_path / "memo.json").memo) == {"1"}


@pytest.mark.parametrize("env", ["admrules"], indirect=True)
def test_archived_and_new_source_with_one_serial(env, capsys):
    """Criterion 9."""
    env.put("701", ["31"])
    env.put("701", ["32"], path=env.cache / "retired/701.xml")
    assert listed(env, capsys) == ["701", "retired/701"]
    assert env.run() == 0
    assert env.requests == ["31", "32"] and env.done() == {"501", "601", "701", "retired/701"}


@pytest.mark.parametrize("command", ["fetch", "convert", "update"])
def test_interrupted_retry_makes_the_document_a_target_again(env, command, capsys):
    """Criterion 10. The ledger drops the document before the command changes an attachment."""
    if command == "convert":
        env.store.convert_failed("11")
    else:
        env.store.fetch_failed("11")
    env.reasons.update({"11": KeyboardInterrupt(), "convert": KeyboardInterrupt()})
    with pytest.raises(KeyboardInterrupt):
        if command == "update":
            attachments.prepare_attachments(env.module.CORPUS, ["501"], attachments.PreparationOptions(retry_failed=True))
        else:
            env.module.main([command, "--id", "501", "--retry-failed"])
    env.reasons.clear()
    assert listed(env, capsys) == ["501"]
    assert env.run() == 0
    assert env.done() == {"501", "601"}


def test_convert_completes_an_attachment_that_an_interrupted_retry_left(env, capsys):
    """The README gives this command for a retry that stopped before a correction."""
    env.put("701", ["11"])
    env.store.fetch_failed("11")
    assert env.run("--all") == 0
    assert env.module.main(["fetch", "--id", "501", "--retry-failed"]) == 0  # not converted yet
    env.put("501", [])  # The correction removes the shared attachment.
    assert env.run() == 0
    assert env.converted == [] and listed(env, capsys) == []  # the known limit
    assert env.module.main(["convert", "--all"]) == 0
    assert env.converted == ["11"] and listed(env, capsys) == []


def test_command_is_only_for_the_daily_corpora():
    from ordinances import attachments as ordinances
    with pytest.raises(SystemExit):
        ordinances.main(["prepare-new"])
