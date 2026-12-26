"""Request the current details again in turn, also when no list shows a change (#192)."""

import json
import re
from datetime import timedelta
from types import SimpleNamespace
from zlib import crc32

import pytest

from admrules import api_client, cache, fetch_cache, identity_reissue, snapshot, source_run, update, validate
from admrules import publication as publish_module
from admrules.converter import xml_to_markdown
from core import publication, quota_budget
from tests.test_admrules.test_daily_series import FIRST, NO_RESULT, PAST, PATH, TREE, A, World, rev

DAYS = 3
PRODUCT_DAYS = fetch_cache.CYCLE_DAYS  # conftest.py replaces the value in each test.
TITLES = ["하나", "둘", "셋", "넷", "다섯", "여섯", "일곱", "여덟"]
OTHER = rev(file="다른 서식")


def start(tmp_path, monkeypatch, cases, days=DAYS):
    world = World(tmp_path, monkeypatch, {title: cases.get(title, {}) for title in TITLES})
    monkeypatch.setattr(fetch_cache, "CYCLE_DAYS", days)
    world.publish_first_day()
    return world


def part(world, day, days=DAYS):
    """Return the serials that one day requests."""
    number = (FIRST + timedelta(days=day)).date().toordinal()
    return {world.serials[title, "a"] for title in TITLES
            if crc32(world.serials[title, "a"].encode()) % days == number % days}


def serials(world):
    return {world.serials[title, "a"] for title in TITLES}


def change(world, monkeypatch, serial, edit):
    """Give the answer ``edit(raw)`` for this serial."""
    request = world.request

    def answer(url, params):
        response = request(url, params)
        if params["ID"] == serial:
            response.content = edit(response.content.decode()).encode()
        return response

    monkeypatch.setattr(api_client, "_request", answer)


def test_each_current_detail_is_requested_once_in_a_cycle(tmp_path, monkeypatch, caplog):
    world = start(tmp_path, monkeypatch, {"둘": {1: dict(a=OTHER)}})
    caplog.set_level("INFO")
    serial, asked, corrected = world.serials["둘", "a"], [], []
    originals = dict(publication.publication_state(world.repo).originals)
    for world.day in range(1, 2 * DAYS + 1):
        commits = world.run()
        assert set(world.calls) == part(world, world.day) and len(world.calls) == len(set(world.calls))
        asked += world.calls
        corrected += [world.day] * len(commits)
        # The list does not show the change. History stays, and only the current document changes.
        assert {subject for subject, _, _ in commits} <= {TREE}
        assert f"due={len(world.calls)} changed={len(commits)} kept=0 errors=0" in caplog.text
        caplog.clear()
        world.run()
        assert world.calls == []  # The part of this day is complete.
    assert {asked.count(world.serials[title, "a"]) for title in TITLES} == {2}
    assert corrected == [next(day for day in range(1, DAYS + 1) if serial in part(world, day))]
    assert world.documents()[serial] == (PATH.format("둘"), xml_to_markdown(world.source(serial)).encode())
    assert dict(publication.publication_state(world.repo).originals) == originals


def test_the_cycle_of_the_product_requests_only_the_parts_of_the_days(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {}, PRODUCT_DAYS)
    for world.day in (1, 21):  # Without the snapshot of day 1, the second run requests only the part of its own day.
        world.run()
    parts = set().union(*(part(world, day, PRODUCT_DAYS) for day in range(22 - fetch_cache.CATCH_UP_DAYS, 22)))
    assert set(world.calls) == parts and 0 < len(parts) < len(TITLES)


def test_the_organization_code_of_a_normal_revision_is_corrected(tmp_path, monkeypatch):
    """The list does not show the code. A normal revision needs no comparison of the edition fields."""
    world = start(tmp_path, monkeypatch, {}, 1)
    world.day, serial = 1, world.serials["둘", "a"]
    change(world, monkeypatch, serial, lambda raw: raw.replace("1160100", "1160101"))
    assert [subject for subject, _, _ in world.run()] == [TREE]
    assert "1160101" in world.documents()[serial][1].decode()


@pytest.mark.parametrize("late", [15, 17])  # On days 15 and 16 of the second case, no update runs.
def test_a_new_revision_is_requested_again_after_two_weeks(tmp_path, monkeypatch, late):
    new = dict(a=PAST, b=rev(day=1))
    world = start(tmp_path, monkeypatch, {"둘": {1: new, 2: dict(a=PAST, b=rev(day=1, file="다른 서식"))}}, 10**6)
    serial, runs = world.serials["둘", "b"], {}
    for world.day in (1, 2, 14, late, late + 1):
        runs[world.day] = ([subject for subject, _, _ in world.run()], list(world.calls))
    assert runs.pop(1)[1] == [serial]
    assert runs == {2: ([], []), 14: ([], []), late: ([TREE], [serial]), late + 1: ([], [])}
    assert world.documents()[serial][1] == xml_to_markdown(world.source(serial)).encode()


def test_a_run_requests_the_parts_of_the_days_without_a_publication(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {}, 8)
    monkeypatch.setattr(fetch_cache, "CATCH_UP_DAYS", 4)
    world.day = 1
    world.run()
    world.day = 2
    with monkeypatch.context() as patch:
        # The run already wrote the new cache and the new snapshot. It puts the old ones back.
        patch.setattr(publish_module, "publish", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            world.run()
    # A full fetch writes the snapshot of this day, but it requests no part. The second one reads the snapshot of the first.
    for _ in range(2):
        snapshot.write_current_snapshot(world.rows(), history_entries=world.rows("00000000~99999999"), repo=world.repo)
    assert snapshot.load_current_snapshot()["observed_on"] == f"{FIRST + timedelta(days=2):%Y-%m-%d}"
    world.day = 3
    world.run()
    assert set(world.calls) == part(world, 2, 8) | part(world, 3, 8)
    world.day = 13
    world.run()
    assert set(world.calls) == set().union(*(part(world, day, 8) for day in range(10, 14))) != serials(world)


def test_a_run_that_passes_midnight_does_not_skip_a_part(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {})
    world.day = 1
    turn = fetch_cache.refresh_in_turn

    def late(*args):
        turn(*args)
        world.day = 2

    with monkeypatch.context() as patch:
        patch.setattr(update, "refresh_in_turn", late)
        world.run()
    assert set(world.calls) == part(world, 1)
    world.run()
    assert set(world.calls) == part(world, 2)


def test_a_repeated_collection_uses_only_its_own_answers(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {"둘": {1: dict(a=OTHER)}, "셋": {1: dict(a=PAST, b=rev(day=1, wrong="owner"))}}, 1)
    world.day = 1
    serial, answers = world.serials["둘", "a"], iter(["서식 처음", "서식 나중"])
    change(world, monkeypatch, serial, lambda raw: raw.replace("서식 다른 서식", next(answers)))
    assert [subject for subject, _, _ in world.run()] == [TREE]
    assert world.calls.count(serial) == 2 and set(world.held()) == {"셋"}
    assert "서식 나중" in world.documents()[serial][1].decode()


def test_a_small_rest_of_the_daily_limit_is_for_the_other_steps(tmp_path, monkeypatch, caplog):
    world = start(tmp_path, monkeypatch, {}, 1)
    world.day = 1
    monkeypatch.setattr(quota_budget, "DEFAULT_DAILY_BUDGET", 2000)  # 30% of it stays, thus 1400 requests are possible.
    request = world.request

    def charged(url, params):
        source_run.charge_attempt()
        return request(url, params)

    monkeypatch.setattr(api_client, "_request", charged)
    quota_budget.record_requests(1400 - fetch_cache.CYCLE_RESERVE - fetch_cache.MAX_RETRIES - 2, corpus="laws")
    assert world.run() == [] and len(world.calls) == 3  # The next request with all its attempts could use the reserve.
    assert "Stop the requests of this part" in caplog.text
    monkeypatch.setattr(quota_budget, "DEFAULT_DAILY_BUDGET", 100000)
    world.run()
    assert set(world.calls) == serials(world)


DEFECTS = {
    "issue date": ("<발령일자>20240101", "<발령일자>20231231"),
    "rule ID": ("</행정규칙ID>", "9</행정규칙ID>"),
    "no rule ID": ("<행정규칙ID>{}<", "<행정규칙ID><"),
    "serial": ("</행정규칙일련번호>", "9</행정규칙일련번호>"),
    "status": ("<현행여부>Y", "<현행여부>?"),
    "two statuses": ("</현행여부>", "</현행여부><현행여부>N</현행여부>"),
    # The parser accepts this title and reads it as an empty one. The document would lose its title.
    "NUL title": ("<별표제목>서식 하나</별표제목>", "<별표단위><별표제목><![CDATA[\0\0]]></별표제목></별표단위>"),
    "no name": ("<행정규칙명>여섯<", "<행정규칙명> <"),
    "unknown type": ("<행정규칙종류>세칙<", "<행정규칙종류>없는 종류<"),
    "organization code": ("1160100", "116-0100"),
    "no ministry": ("<소관부처명>금융감독원", "<소관부처명>"),
    "invalid link": ("<별표서식파일링크>/", "<별표서식파일링크>https://[/"),
    "link to another site": ("<별표서식파일링크>/", "<별표서식파일링크>https://example.org/"),
}


@pytest.mark.parametrize("case", [*DEFECTS, "repeal", "no body", "no result"])
def test_an_answer_that_no_list_explains_changes_nothing(tmp_path, monkeypatch, caplog, case):
    # The converter uses the serial for an empty rule ID. The ID of this rule is its serial, so nothing else shows the defect.
    identity = World.identity
    monkeypatch.setattr(World, "identity", lambda self, title, item: self.serials[title, "a"] if title == "여섯" else identity(self, title, item))
    world = start(tmp_path, monkeypatch, {"다섯": {1: dict(a=OTHER)}}, 1)
    world.day = 1
    serial, before = world.serials["여섯", "a"], world.documents()
    cached = (cache.CACHE_DIR / f"{serial}.xml").read_bytes()
    raw = cached.decode()
    if case in DEFECTS:
        old, new = (text.format(world.identity("여섯", A)) for text in DEFECTS[case])
        assert old in raw
        raw = raw.replace(old, new)
    elif case in ("repeal", "no body"):
        plan = world.plans["여섯"]
        plan[1] = dict(a=rev(repeal=True) if case == "repeal" else rev(body=False))
        raw = world.source(serial).decode()
        del plan[1]
        if case == "no body":
            raw = re.sub("<별표>.*</별표>", "", raw, flags=re.S)
    else:
        raw = NO_RESULT.decode()
    assert raw != cached.decode()
    raw = raw.replace("금융감독원", "금융위원회")  # Without the check, the document would change.
    change(world, monkeypatch, serial, lambda _: raw)
    assert [subject for subject, _, _ in world.run()] == [TREE]  # The other rule gets its correction.
    assert "held" not in world.stats
    assert f"Keep the cached admrule detail {serial}" in caplog.text
    assert world.documents()[serial] == before[serial]
    assert (cache.CACHE_DIR / f"{serial}.xml").read_bytes() == cached


def test_an_error_in_a_check_of_one_answer_does_not_stop_the_update(tmp_path, monkeypatch, caplog):
    world = start(tmp_path, monkeypatch, {"다섯": {1: dict(a=OTHER)}}, 1)
    world.day, serial, check = 1, world.serials["여섯", "a"], validate.validate_text
    monkeypatch.setattr(validate, "validate_text", lambda text: 1 / 0 if serial in text else check(text))
    assert [subject for subject, _, _ in world.run()] == [TREE]
    assert f"Keep the cached admrule detail {serial}: division by zero" in caplog.text


@pytest.mark.parametrize("case", ["another rule ID", "smaller serial", "reissued rule ID", "two rule IDs"])
def test_a_revision_that_history_has_in_another_form_does_not_hold_the_update(tmp_path, monkeypatch, caplog, case):
    """The organization code connects the revision to its publication. The lists do not show the code."""
    key = "b" if case == "smaller serial" else "a"
    plan = {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev(day=0))} if key == "b" else {1: dict(a=rev("C"))}
    world = start(tmp_path, monkeypatch, {"둘": plan}, 10**6)
    world.day = 1
    assert {subject for subject, _, _ in world.run()} == {TREE}
    serial, before = world.serials["둘", key], world.documents()
    if case in ("reissued rule ID", "two rule IDs"):
        state = publication.publication_state
        identities = [world.identity("둘", item) for item in (A, rev("C"))]

        def both(repo):
            result = state(repo)
            result.originals.setdefault((identities[1], serial), result.originals[identities[0], serial])
            return result

        monkeypatch.setattr(publication, "publication_state", both)
    if case == "two rule IDs":
        monkeypatch.setattr(identity_reissue, "find_reissued", lambda *args: {})  # No rule tells which ID is correct.
    monkeypatch.setattr(fetch_cache, "CYCLE_DAYS", 1)
    change(world, monkeypatch, serial, lambda raw: raw.replace("1160100", "1160101"))
    world.day = 2
    assert world.run() == []
    assert "held" not in world.stats and f"Keep the cached admrule detail {serial}" in caplog.text
    assert world.documents() == before
    # A change that keeps the four fields is a normal correction, if the correct rule ID is known.
    change(world, monkeypatch, serial, lambda raw: raw.replace("1160101", "1160100").replace("서식 하나", "서식 둘"))
    world.day = 3
    if case == "two rule IDs":
        assert world.run() == [] and serial not in world.calls
        assert world.documents() == before
    else:
        assert [subject for subject, _, _ in world.run()] == [TREE]
        assert "서식 둘" in world.documents()[serial][1].decode()


def test_a_change_of_a_registered_again_revision_in_the_list_still_holds_the_rule(tmp_path, monkeypatch):
    """The cached detail agrees with the publication, but the new detail does not. The cycle must not hide this."""
    first = dict(a=PAST, c=rev(day=0))
    world = start(tmp_path, monkeypatch, {"둘": {0: first, 1: dict(a=PAST, b=rev(day=0)), 2: dict(a=PAST, b=rev(day=0, name="{} 새 이름"))}}, 1)
    world.day = 1
    world.run()
    documents = world.documents()
    world.day = 2
    assert world.run() == [] and set(world.held()) == {"둘"}
    assert world.documents() == documents


@pytest.mark.parametrize("first", ["published", "stopped", "stopped before a full fetch"])
def test_the_first_part_is_not_lost(tmp_path, monkeypatch, first):
    """A snapshot from before #192 has only the day of the last update."""
    world = start(tmp_path, monkeypatch, {})
    world.run()
    path = cache.CACHE_DIR / snapshot.SNAPSHOT_NAME
    path.write_text(json.dumps({key: value for key, value in json.loads(path.read_text()).items() if key != "cycled_on"}))
    world.day = 1
    with monkeypatch.context() as patch:
        if first == "published":
            patch.setattr(fetch_cache, "CYCLE_RESERVE", 10**9)
            world.run()
            assert world.calls == []
        else:
            patch.setattr(publish_module, "publish", lambda *args: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                world.run()
            assert "cycled_on" not in snapshot.load_current_snapshot()
            if first == "stopped before a full fetch":
                snapshot.write_current_snapshot(world.rows(), history_entries=world.rows("00000000~99999999"), repo=world.repo)
    world.day = 2
    world.run()
    assert set(world.calls) == part(world, 1) | part(world, 2)


def test_the_necessary_details_come_first_and_once(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {"둘": {0: dict(a=PAST, b=rev(day=0))}, "셋": {1: dict(a=PAST, b=rev(day=1))}}, 1)
    world.run()
    world.day, absent, new = 1, world.serials["둘", "a"], world.serials["셋", "b"]
    (cache.CACHE_DIR / f"{absent}.xml").unlink()
    rows = world.rows
    # The current list also has rows of past revisions.
    past = [row for row in rows("00000000~99999999") if row["행정규칙일련번호"] == world.serials["셋", "a"]]
    monkeypatch.setattr(update, "fetch_all_current", lambda date_range=None, **kw: rows(date_range, **kw) + ([] if date_range else past))
    seen = []
    turn = fetch_cache.refresh_in_turn
    monkeypatch.setattr(update, "refresh_in_turn", lambda *args: (seen.extend(world.calls), turn(*args)))
    world.run()
    assert seen == [new, absent]
    assert sorted(world.calls) == sorted({*seen, *(serial for serial in serials(world) if serial != world.serials["셋", "a"]),
                                          world.serials["둘", "b"]})


def test_an_isolated_run_requests_no_part(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {}, 1)
    world.day = 1
    monkeypatch.setattr(fetch_cache, "current_run", lambda: object())
    world.run()
    assert world.calls == [] and "cycled_on" not in snapshot.load_current_snapshot()


@pytest.mark.parametrize("source_works", [True, False])
def test_failures_in_a_row_end_the_part_of_the_day(tmp_path, monkeypatch, source_works):
    world = start(tmp_path, monkeypatch, {"하나": {1: dict(a=PAST, b=rev(day=1))}}, 1)
    monkeypatch.setattr(fetch_cache, "CYCLE_FAILURES", 2)
    world.day = 1
    request, new = world.request, world.serials["하나", "b"]
    asked = []

    def answer(url, params):
        if params["ID"] == new:
            return request(url, params)
        asked.append(params["ID"])
        if source_works and len(asked) % 2:
            return request(url, params)
        raise TimeoutError("no answer")

    monkeypatch.setattr(api_client, "_request", answer)
    assert [serial for _, serial, _ in world.run()] == [new]
    assert len(asked) == (len(TITLES) - 1 if source_works else 2)
    assert snapshot.load_current_snapshot()["observed_on"] == f"{FIRST + timedelta(days=1):%Y-%m-%d}"


def test_answers_without_a_result_are_not_failures(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {}, 1)
    monkeypatch.setattr(fetch_cache, "CYCLE_FAILURES", 2)
    monkeypatch.setattr(api_client, "_request", lambda url, params: world.calls.append(params["ID"]) or SimpleNamespace(content=NO_RESULT))
    world.day = 1
    assert world.run() == [] and set(world.calls) == serials(world)


def test_an_incomplete_part_after_a_repeated_collection_is_requested_again(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {"셋": {1: dict(a=PAST, b=rev(day=1, wrong="owner"))}}, 1)
    world.run()
    last, turn, turns = snapshot.load_current_snapshot()["cycled_on"], fetch_cache.refresh_in_turn, []

    def second_stops(*args):
        turns.append(args)
        if len(turns) == 2:
            monkeypatch.setattr(fetch_cache, "CYCLE_RESERVE", 10**9)
        turn(*args)

    monkeypatch.setattr(update, "refresh_in_turn", second_stops)
    world.day = 1
    world.run()
    assert len(turns) == 2 and snapshot.load_current_snapshot()["cycled_on"] == last


def test_details_that_always_fail_do_not_hide_the_others(tmp_path, monkeypatch):
    world = start(tmp_path, monkeypatch, {}, 1)
    monkeypatch.setattr(fetch_cache, "CYCLE_FAILURES", 2)
    world.run()
    last, broken = snapshot.load_current_snapshot()["cycled_on"], {world.serials[title, "a"] for title in TITLES[:4]}
    request, answered = world.request, set()

    def answer(url, params):
        if params["ID"] in broken:
            raise TimeoutError("no answer")
        answered.add(params["ID"])
        return request(url, params)

    monkeypatch.setattr(api_client, "_request", answer)
    sizes = []
    for world.day in range(1, 8):
        world.run()
        sizes.append(len(answered))
        # The next run requests an incomplete part again.
        assert snapshot.load_current_snapshot()["cycled_on"] == last
    assert sizes[0] < sizes[-1] and answered == serials(world) - broken


@pytest.mark.parametrize("options", [dict(commit=False), dict(limit=100), dict(knd=["2"]), dict(org="1160100")])
def test_a_partial_update_requests_no_other_detail(tmp_path, monkeypatch, options):
    world = start(tmp_path, monkeypatch, {}, 1)
    update.run(repo=world.repo, workers=1, **dict(commit=True) | options)
    assert world.calls == []
