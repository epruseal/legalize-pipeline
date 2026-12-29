"""Run the daily update over days of source changes (#180, #181).

One repository holds all the cases that must publish. Each case owns one rule name, so its documents and
publications can be checked by themselves. A case that must stop has a repository of its own.
"""

import hashlib
import re
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from admrules import api_client, cache, fetch_cache, snapshot, source_run, update
from admrules.api_client import Hold, SourceChanged
from admrules.converter import xml_to_markdown
from admrules.fetch_cache import NoResultError
from admrules.import_admrules import import_from_cache
from admrules.snapshot import RebuildRequired
from core import publication
from core.recovery import ledger_path, pending
from tests.test_admrules.test_snapshot import detail, git, init_repo, source_row

FIRST = datetime(2026, 12, 14, 3, tzinfo=snapshot.ZoneInfo("Asia/Seoul"))
NO_RESULT = "<Law>일치하는 행정규칙이 없습니다.</Law>".encode()
TREE = "build(admrules): 현행 트리 생성"
PATH, MOVED = "국무총리/금융위원회/금융감독원/세칙/{}", "국무총리/금융위원회/세칙/{}"


def day_text(day) -> str:
    return "20240101" if day is None else f"{FIRST + timedelta(days=day):%Y%m%d}"


def rev(id="A", *, day=None, effective=None, state="current", repeal=False, name="{}", org="금융감독원", file="하나",
        body=True, wrong=""):
    """Describe one revision in the source. ``day`` is its issue day, or None for an old revision.

    ``wrong`` is a defect in the detail: a second rule ID, no rule ID, an unknown status, or two statuses.
    With "date", "owner" and "live", the detail is valid, but it has another issue date or another rule ID than the
    list, or the status Y. With "발령일자" and "시행일자", the list and the detail do not have that date.
    With "detail:X", the detail has the rule ID of case X. With "both:X", the list has it too.
    The states are: current (listed, Y), past (not listed, N), hidden (not listed, Y), stale (listed, N),
    lost (not current, and in the history list without a detail), blank (listed as current without a detail).
    """
    return SimpleNamespace(id=id, issue=day_text(day), effective=day_text(day if effective is None else effective),
                           state=state, repeal=repeal, name=name, org=org, file=file, body=body, wrong=wrong)


A, PAST = rev(), rev(state="past")


def repealed(day, id="A", **kwargs):
    return rev(id, day=day, state="past", repeal=True, **kwargs)


# Rule A leaves the list. The corrected document of rule C takes the path of A. Then A comes back on the day that a revision
# of C, which is not in force yet, replaces the document of C.
TAKEN = {0: dict(a=A, c=rev("C", name="{} 둘")), 1: dict(c=rev("C", name="{} 둘")), 2: dict(c=rev("C"))}
NEXT = rev("C", day=3, effective=9, state="past", name="{} 셋")
TAKEN_CHANGES = [(1, "", True, dict(c=PATH + " 둘")), (2, "", True, dict(c=PATH)), (3, "b", True, dict(a=PATH + "_제1호", c=PATH))]

# Case: the revisions by day, then each expected change: the day, the published revisions, whether the current
# tree is corrected, and the documents after it. A day without an expected change must make no commit.
CASES = {
    "개정": ({1: dict(a=PAST, b=rev(day=1))}, [(1, "b", False, dict(b=PATH))]),
    "즉시 폐지": ({1: dict(a=PAST, r=repealed(1))}, [(1, "r", False, {})]),
    "시행 전 폐지": ({1: dict(a=A, r=repealed(1, effective=3)), 3: dict(a=PAST, r=repealed(1, effective=3))},
                 [(1, "r", True, dict(a=PATH)), (3, "", True, {})]),
    "시행 전 폐지의 시행일에 목록만 늦음": (
        {1: dict(a=A, r=repealed(1, effective=2)), 2: dict(a=rev(state="stale"), r=repealed(1, effective=2)),
         3: dict(a=PAST, r=repealed(1, effective=2))}, [(1, "r", True, dict(a=PATH)), (2, "", True, {})]),
    "시행 전 폐지와 하루 빠짐": (
        {1: dict(a=PAST, r=repealed(1, effective=3)), 2: dict(a=A, r=repealed(1, effective=3)),
         3: dict(a=PAST, r=repealed(1, effective=3))}, [(1, "r", True, {}), (2, "", True, dict(a=PATH)), (3, "", True, {})]),
    "시행 전 개정": ({1: dict(a=A, b=rev(day=1, effective=3, state="past")), 3: dict(a=PAST, b=rev(day=1, effective=3))},
                [(1, "b", True, dict(a=PATH)), (3, "", True, dict(b=PATH))]),
    "시행 전 제정": ({0: {}, 1: dict(b=rev(day=1, effective=3, state="past")), 3: dict(b=rev(day=1, effective=3))},
                [(1, "b", True, {}), (3, "", True, dict(b=PATH))]),
    "시행 전 제정의 폐지": ({0: {}, 1: dict(b=rev(day=1, effective=3, state="past")),
                     2: dict(b=rev(day=1, effective=3, state="past"), r=repealed(2))}, [(1, "b", True, {}), (2, "r", False, {})]),
    "이름을 바꾼 새 판": ({1: dict(a=PAST, b=rev(day=1, name="{} 새 이름")),
                   2: dict(a=PAST, b=rev(day=1, name="{} 새 이름", state="past"), c=rev(day=2, name="{} 새 이름"))},
                  [(1, "b", False, dict(b=PATH + " 새 이름")), (2, "c", False, dict(c=PATH + " 새 이름"))]),
    "이름 정정": ({1: dict(a=rev(name="{} 정정")), 2: dict(a=rev(name="{} 정정", state="past"), b=rev(day=2, name="{} 정정"))},
              [(1, "", True, dict(a=PATH + " 정정")), (2, "b", False, dict(b=PATH + " 정정"))]),
    "이름 정정과 되돌림": ({1: dict(a=rev(name="{} 정정")), 3: dict(a=A)}, [(1, "", True, dict(a=PATH + " 정정")), (3, "", True, dict(a=PATH))]),
    "이름 정정 뒤 시행 전 개정": (
        {1: dict(a=rev(name="{} 정정")),
         2: dict(a=rev(name="{} 정정"), b=rev(day=2, effective=4, state="past", name="{} 정정")),
         3: dict(a=rev(name="{} 정정"), b=rev(day=2, effective=4, state="past", name="{} 정정"), c=rev(day=3, effective=5, state="past")),
         4: dict(a=rev(name="{} 정정", state="past"), b=rev(day=2, effective=4, name="{} 정정"), c=rev(day=3, effective=5, state="past")),
         5: dict(a=rev(name="{} 정정", state="past"), b=rev(day=2, effective=4, name="{} 정정", state="past"), c=rev(day=3, effective=5))},
        [(1, "", True, dict(a=PATH + " 정정")), (2, "b", True, dict(a=PATH + " 정정")), (3, "c", True, dict(a=PATH + " 정정")),
         (4, "", True, dict(b=PATH + " 정정")), (5, "", True, dict(c=PATH))]),
    "상태 정정 뒤 시행 전 폐지": (
        {1: dict(a=rev(state="stale")), 2: dict(a=rev(state="stale"), r=repealed(2, effective=4)), 4: dict(a=PAST, r=repealed(2, effective=4))},
        [(1, "", True, dict(a=PATH)), (2, "r", True, dict(a=PATH)), (4, "", True, {})]),
    "아이디 정정 뒤 시행 전 개정": (
        {1: dict(a=rev("C")), 2: dict(a=rev("C"), b=rev("C", day=2, effective=4, state="past")),
         4: dict(a=rev("C", state="past"), b=rev("C", day=2, effective=4))},
        [(1, "", True, dict(a=PATH)), (2, "b", True, dict(a=PATH)), (4, "", True, dict(b=PATH))]),
    "목록에서 빠진 뒤 시행 전 개정": (
        {1: dict(a=rev(state="hidden")), 2: dict(a=rev(state="hidden"), b=rev(day=2, effective=4, state="past")),
         4: dict(a=PAST, b=rev(day=2, effective=4))}, [(2, "b", True, dict(a=PATH)), (4, "", True, dict(b=PATH))]),
    "시행 전 개정 뒤 목록에서 빠짐": (
        {1: dict(a=A, b=rev(day=1, effective=4, state="past")), 2: dict(a=rev(state="hidden"), b=rev(day=1, effective=4, state="past")),
         4: dict(a=PAST, b=rev(day=1, effective=4))}, [(1, "b", True, dict(a=PATH)), (4, "", True, dict(b=PATH))]),
    "시행 전 폐지가 취소되고 빠짐": ({1: dict(a=A, r=repealed(1, effective=3)), 3: dict(a=PAST)}, [(1, "r", True, dict(a=PATH)), (3, "", True, {})]),
    "폐지 행이 목록에서 없어짐": (
        {1: dict(a=A, r=repealed(1, effective=3)), 2: dict(a=A, r=rev(day=1, effective=3, state="hidden", repeal=True)),
         4: dict(a=PAST, r=rev(day=1, effective=3, state="hidden", repeal=True))}, [(1, "r", True, dict(a=PATH)), (4, "", True, {})]),
    "폐지 상세만 없어짐": (
        {1: dict(a=A, r=repealed(1, effective=3)), 3: dict(a=PAST, r=rev(day=1, effective=3, state="lost", repeal=True))},
        [(1, "r", True, dict(a=PATH)), (3, "", True, {})]),
    "돌아온 규칙과 정정한 문서의 경로": (TAKEN | {3: dict(a=A, c=rev("C"), b=NEXT)}, TAKEN_CHANGES),
    "정정한 문서의 경로와 돌아온 규칙": (TAKEN | {3: dict(c=rev("C"), a=A, b=NEXT)}, TAKEN_CHANGES),
    "돌아온 규칙과 폐지할 문서의 경로": (
        TAKEN | {3: dict(a=A, c=rev("C"), r=repealed(3, "C", effective=9))}, [*TAKEN_CHANGES[:2], (3, "r", *TAKEN_CHANGES[2][2:])]),
    "본문 없는 시행 전 제정": ({0: {}, 1: dict(b=rev(day=1, effective=3, state="past", body=False)), 3: dict(b=rev(day=1, effective=3, body=False))},
                     [(1, "b", True, {}), (3, "", True, dict(b=PATH))]),
    "같은 경로의 두 규칙이 돌아옴": (
        {1: {}, 2: dict(c=rev("C", day=2)), 3: {}, 4: dict(a=A, c=rev("C", day=2))},
        [(1, "", True, {}), (2, "c", False, dict(c=PATH)), (3, "", True, {}), (4, "", True, dict(a=PATH, c=PATH + "_제1호"))]),
    "옆 경로에 게시한 규칙만 돌아옴": (
        {1: dict(a=A, c=rev("C", day=1)), 2: {}, 3: dict(c=rev("C", day=1))},
        [(1, "c", False, dict(a=PATH, c=PATH + "_제1호")), (2, "", True, {}), (3, "", True, dict(c=PATH + "_제1호"))]),
    "이름 정정과 그 이름의 새 규칙": ({1: dict(a=rev(name="{} 정정"), c=rev("C", day=1, name="{} 정정"))},
                         [(1, "c", True, dict(a=PATH + " 정정", c=PATH + " 정정_제1호"))]),
    "이름을 되돌린 날 그 이름의 새 규칙": (
        {1: dict(a=rev(name="{} 정정")), 3: dict(a=A, c=rev("C", day=3))},
        [(1, "", True, dict(a=PATH + " 정정")), (3, "c", True, dict(a=PATH + "_제1호", c=PATH))]),
    "기관을 옮긴 새 판": ({1: dict(a=PAST, b=rev(day=1, org="금융위원회")),
                   2: dict(a=PAST, b=rev(day=1, org="금융위원회"), c=rev("C", day=2))},
                  [(1, "b", False, dict(b=MOVED)), (2, "c", False, dict(b=MOVED, c=PATH))]),
    "기관 정정": ({1: dict(a=rev(org="금융위원회"))}, [(2, "", True, dict(a=MOVED))]),  # Day 2 receives the detail again.
    "첨부 정정": ({1: dict(a=rev(file="둘"))}, [(2, "", True, dict(a=PATH))]),
    "첨부를 바꾼 새 판": ({1: dict(a=PAST, b=rev(day=1, file="둘"))}, [(1, "b", False, dict(b=PATH))]),
    "상태 N으로 바뀜": ({1: dict(a=rev(state="stale")), 3: dict(a=A)}, [(1, "", True, dict(a=PATH)), (3, "", True, dict(a=PATH))]),
    "앞 판으로 되돌아감": ({1: dict(a=PAST, b=rev(day=1)), 3: dict(a=A, b=rev(day=1, state="past"))},
                   [(1, "b", False, dict(b=PATH)), (3, "", True, dict(a=PATH))]),
    "새 판이 없어짐": ({1: dict(a=PAST, b=rev(day=1)), 3: dict(a=A)}, [(1, "b", False, dict(b=PATH)), (3, "", True, dict(a=PATH))]),
    "목록에서만 빠짐": ({1: dict(a=rev(state="hidden")), 2: dict(a=A)}, []),
    "무결과로 두 번 빠짐": ({1: {}, 2: dict(a=A), 3: {}, 4: dict(a=A)},
                    [(1, "", True, {}), (2, "", True, dict(a=PATH)), (3, "", True, {}), (4, "", True, dict(a=PATH))]),
    "상태 N으로 빠짐": ({1: dict(a=PAST), 2: dict(a=A)}, [(1, "", True, {}), (2, "", True, dict(a=PATH))]),
    "빠진 뒤 새 판": ({1: {}, 2: dict(a=PAST, b=rev(day=2))}, [(1, "", True, {}), (2, "b", False, dict(b=PATH))]),
    "빠진 뒤 고친 판": ({1: {}, 2: dict(a=rev(name="{} 고침"))}, [(1, "", True, {}), (2, "", True, dict(a=PATH + " 고침"))]),
    "돌아올 경로가 찼음": ({1: {}, 2: dict(c=rev("C", day=2)), 3: dict(a=A, c=rev("C", day=2))},
                   [(1, "", True, {}), (2, "c", False, dict(c=PATH)), (3, "", True, dict(a=PATH + "_제1호", c=PATH))]),
    "같은 날 같은 이름의 새 규칙": ({1: dict(a=PAST, c=rev("C", day=1))}, [(1, "c", True, dict(c=PATH))]),
    "아이디 변경과 되돌림": ({1: dict(a=rev("C")), 3: dict(a=A)}, [(1, "", True, dict(a=PATH)), (3, "", True, dict(a=PATH))]),
    "아이디가 셋째로 바뀜": ({1: dict(a=rev("C")), 3: dict(a=rev("D"))}, [(1, "", True, dict(a=PATH)), (3, "", True, dict(a=PATH))]),
    "아이디 변경 뒤 개정": ({1: dict(a=rev("C")), 2: dict(a=rev("C", state="past"), b=rev("C", day=2))},
                    [(1, "", True, dict(a=PATH)), (2, "b", False, dict(b=PATH))]),
    "아이디 변경 뒤 폐지": ({1: dict(a=rev("C")), 2: dict(a=rev("C", state="past"), r=repealed(2, "C"))},
                    [(1, "", True, dict(a=PATH)), (2, "r", False, {})]),
    "아이디를 옮긴 개정": ({1: dict(a=rev("C", state="past"), b=rev("C", day=1))}, [(1, "b", True, dict(b=PATH))]),
    # The source registers a published issue again with a smaller serial, amends it, and returns to the published serial (#232).
    "작은 일련번호로 다시 등록": (
        {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev(day=0, file="둘")), 3: dict(a=PAST, b=rev(day=0, state="past"), r=rev(day=3))},
        [(1, "", True, dict(b=PATH)), (3, "r", False, dict(r=PATH))]),
    "다시 등록한 뒤 되돌림": (
        {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev(day=0)), 2: dict(a=PAST, b=rev(day=0, state="past"), c=rev(day=0))},
        [(1, "", True, dict(b=PATH)), (2, "", True, dict(c=PATH))]),
    "다시 등록한 규칙이 빠졌다가 돌아옴": (
        {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev(day=0)), 2: dict(a=PAST, b=rev(day=0, state="past")), 4: dict(a=PAST, b=rev(day=0))},
        [(1, "", True, dict(b=PATH)), (2, "", True, {}), (4, "", True, dict(b=PATH))]),
    "더 큰 일련번호로 다시 등록": ({0: dict(b=rev(day=0)), 1: dict(c=rev(day=0))}, [(1, "c", False, dict(c=PATH))]),
    "다른 아이디로 다시 등록": ({0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev("C", day=0), c=rev(day=0, state="past"))},
                      [(1, "b", True, dict(b=PATH))]),
    "다시 등록한 뒤 고치고 목록에서만 빠짐": (
        {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev(day=0)), 2: dict(a=PAST, b=rev(day=0, state="hidden", file="둘")),
         3: dict(a=PAST, b=rev(day=0, file="둘"))}, [(1, "", True, dict(b=PATH)), (2, "", True, dict(b=PATH))]),
    "다시 등록이 아닌 폐지": ({0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=repealed(0), c=rev(day=0, state="past"))},
                     [(1, "b", True, {})]),
    "다시 등록한 날 같은 이름의 규칙이 폐지됨": (
        {0: dict(a=rev("C")), 1: dict(a=rev("C"), c=rev(day=1)), 2: dict(a=rev("C", state="past"), b=rev(day=1), r=repealed(2, "C"))},
        [(1, "c", False, dict(a=PATH, c=PATH + "_제1호")), (2, "r", True, dict(b=PATH + "_제1호"))]),
    "다시 등록해 돌아온 날 그 이름의 새 규칙": (
        {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST), 2: dict(a=PAST, b=rev(day=0), r=rev("C", day=2))},
        [(1, "", True, {}), (2, "r", True, dict(b=PATH, r=PATH + "_제1호"))]),
    "기관을 옮겨 다시 등록한 날 그 이름의 새 규칙": (
        {0: dict(a=PAST, c=rev(day=0)), 1: dict(a=PAST, b=rev(day=0, org="금융위원회"), r=rev("C", day=1, org="금융위원회"))},
        [(1, "r", True, dict(b=MOVED, r=MOVED + "_제1호"))]),
    # The list and the new detail agree. Only the cached detail has the old date, which is before the repeal (#190).
    "폐지보다 나중으로 고친 발령일": ({1: dict(a=rev(day=1), r=repealed(0))}, [(1, "r", True, dict(a=PATH))]),
    "옛 형식 과거 판": ({0: dict(a=PAST, b=rev())}, []),
    "폐지로 잘못 게시한 판": ({}, []),
}
# The details that each case requests: "2:ab" is the first run of day 2, and "2':a" is its second run.
# A second run asks again only about a list and a detail that do not agree, a newer revision, or a missing detail.
REQUESTS = {
    "개정": "1:b",
    "즉시 폐지": "1:r",
    "시행 전 폐지": "1:r 3:r",
    "시행 전 폐지의 시행일에 목록만 늦음": "1:r 2:ar 2':ar",
    "시행 전 폐지와 하루 빠짐": "1:ar 2:a 3:r",
    "시행 전 개정": "1:b 3:b",
    "시행 전 제정": "1:b 3:b",
    "시행 전 제정의 폐지": "1:b 2:r",
    "이름을 바꾼 새 판": "1:b 2:c",
    "시행 전 개정 뒤 목록에서 빠짐": "1:b 2:a 2':a 3:a 3':a 4:b",
    "시행 전 폐지가 취소되고 빠짐": "1:r 3:ar",
    "폐지 행이 목록에서 없어짐": "1:r 4:ar",
    "폐지 상세만 없어짐": "1:r 3:ar",
    "돌아온 규칙과 정정한 문서의 경로": "1:a 1':a 2:ac 2':a 3:ab",
    "정정한 문서의 경로와 돌아온 규칙": "1:a 1':a 2:ac 2':a 3:ab",
    "돌아온 규칙과 폐지할 문서의 경로": "1:a 1':a 2:ac 2':a 3:ar",
    "본문 없는 시행 전 제정": "1:b 3:b",
    "옆 경로에 게시한 규칙만 돌아옴": "1:c 2:ac 2':ac 3:ac 3':a 4:a 4':a 5:a 5':a",
    "이름 정정과 그 이름의 새 규칙": "1:ac",
    "이름을 되돌린 날 그 이름의 새 규칙": "1:a 3:ac",
    "기관을 옮긴 새 판": "1:b 2:c",
    "첨부를 바꾼 새 판": "1:b",
    "앞 판으로 되돌아감": "1:b 3:ab 3':ab 4:ab 4':ab 5:ab 5':ab",
    "새 판이 없어짐": "1:b 3:ab 3':ab 4:ab 4':ab 5:ab 5':ab",
    "같은 날 같은 이름의 새 규칙": "1:ac",
    "아이디를 옮긴 개정": "1:ab",
    "상태 정정 뒤 시행 전 폐지": "1:a 1':a 2:ar 2':a 3:a 3':a 4:r",
    "상태 N으로 바뀜": "1:a 1':a 2:a 2':a 3:a",
    "아이디 정정 뒤 시행 전 개정": "1:a 2:b 4:b",
    "아이디 변경과 되돌림": "1:a 3:a",
    "아이디가 셋째로 바뀜": "1:a 3:a",
    "아이디 변경 뒤 개정": "1:a 2:b",
    "아이디 변경 뒤 폐지": "1:a 2:r",
    "목록에서 빠진 뒤 시행 전 개정": "1:a 1':a 2:ab 2':a 3:a 3':a 4:b",
    "같은 경로의 두 규칙이 돌아옴": "1:a 1':a 2:ac 2':a 3:ac 3':ac 4:ac",
    "목록에서만 빠짐": "1:a 1':a",
    "무결과로 두 번 빠짐": "1:a 1':a 2:a 3:a 3':a 4:a",
    "상태 N으로 빠짐": "1:a 2:a",
    "빠진 뒤 새 판": "1:a 1':a 2:b",
    "빠진 뒤 고친 판": "1:a 1':a 2:a",
    "돌아올 경로가 찼음": "1:a 1':a 2:ac 2':a 3:a",
    "이름 정정": "1:a 2:b",
    "이름 정정과 되돌림": "1:a 3:a",
    "이름 정정 뒤 시행 전 개정": "1:a 2:b 3:c 4:b 5:c",
    "기관 정정": "2:a",
    "첨부 정정": "2:a",
    "작은 일련번호로 다시 등록": "1:b 3:r",
    "다시 등록한 뒤 되돌림": "1:b 2:c",
    "다시 등록한 규칙이 빠졌다가 돌아옴": "1:b 2:b 4:b",
    "더 큰 일련번호로 다시 등록": "1:c",
    "다른 아이디로 다시 등록": "1:bc",
    "다시 등록한 뒤 고치고 목록에서만 빠짐": "1:b 2:b 2':b",
    "다시 등록이 아닌 폐지": "1:bc",
    "다시 등록한 날 같은 이름의 규칙이 폐지됨": "1:c 2:br",
    "다시 등록해 돌아온 날 그 이름의 새 규칙": "1:c 1':c 2:br",
    "기관을 옮겨 다시 등록한 날 그 이름의 새 규칙": "1:br",
    "폐지보다 나중으로 고친 발령일": "1:ar",
    "옛 형식 과거 판": "2:a",
}
RECEIVED = {1: ["상태 N으로 바뀜", "상태 정정 뒤 시행 전 폐지"], 2: ["기관 정정", "첨부 정정", "옛 형식 과거 판"]}  # The cache lost these details, so the update asks again.


class World:
    """The source, its clock and one published repository."""

    def __init__(self, tmp_path, monkeypatch, cases):
        self.plans = {title: {0: dict(a=A), **plan} for title, plan in cases.items()}
        self.serials = {(title, key): str(1000 + 10 * number + "abcr".index(key))
                        for number, title in enumerate(cases) for key in "abcr"}
        self.day, self.calls, self.history = 0, [], []
        world = self

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp((FIRST + timedelta(days=world.day)).timestamp(), tz)

        for module in (snapshot, update):
            monkeypatch.setattr(module, "datetime", Clock)
        for module in (fetch_cache, api_client):
            monkeypatch.setattr(module, "sleep", lambda delay: None)
        monkeypatch.setattr(fetch_cache, "CYCLE_DAYS", 10**6)  # test_cycle.py checks the requests of the cycle.
        monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
        monkeypatch.setattr(update, "fetch_all_current", self.rows)
        monkeypatch.setattr(update, "listed_history", self.listed_history)
        monkeypatch.setattr(api_client, "_request", self.request)
        self.repo = tmp_path / "repo"
        init_repo(self.repo)

    def revisions(self):
        for title, plan in self.plans.items():
            for key, item in plan[max(day for day in plan if day <= self.day)].items():
                yield title, key, self.serials[title, key], item

    def identity(self, title, item):
        title = item.wrong.partition("both:")[2] or title
        return str(5000 + 10 * list(self.plans).index(title) + "ACD".index(item.id))

    def source(self, serial) -> bytes:
        title, _, _, item = next(entry for entry in self.revisions() if entry[2] == serial)
        kind = dict(amendment="폐지", code="200404") if item.repeal or item.wrong == "repeal" else {}
        raw = detail(serial, name=item.name.format(title), issue=item.issue, effective=item.effective,
                     status="Y" if item.state in ("current", "hidden") else "N", **kind).decode()
        if not item.body:
            raw = re.sub("<조문내용>.*?</조문내용>", "", raw)
        if item.wrong == "id":
            raw = raw.replace("</조문내용>", "</조문내용><행정규칙ID>9999</행정규칙ID>")
        if item.wrong == "date":
            raw = raw.replace(f"<발령일자>{item.issue}", "<발령일자>20231231")
        if item.wrong == "live":
            raw = raw.replace("<현행여부>N", "<현행여부>Y")
        if item.wrong in ("발령일자", "시행일자"):
            raw = re.sub(f"<{item.wrong}>[0-9]+", f"<{item.wrong}>", raw)
        if item.wrong == "status":
            raw = re.sub("(<현행여부>).", r"\1?", raw)
        if item.wrong == "two":
            raw = raw.replace("</현행여부>", "</현행여부><현행여부>Y</현행여부>")
        title = item.wrong.partition("detail:")[2] or title
        identity = {"empty": "", "owner": f"{self.identity(title, item)}9"}.get(
            item.wrong, self.identity(title, item))
        return (raw.replace(">123<", f">{identity}<").replace("<소관부처명>금융감독원", f"<소관부처명>{item.org}")
                .replace("<발령일자>", "<발령번호>제1호</발령번호><소관부처코드>1160100</소관부처코드><발령일자>")
                .replace("</AdmRulService>", "<별표><별표번호>1</별표번호><별표구분>서식</별표구분>"
                         f"<별표제목>서식 {item.file}</별표제목><별표서식파일링크>/LSW/flDownload.do?flSeq={len(item.file)}{serial}"
                         "</별표서식파일링크></별표></AdmRulService>")).encode()

    def request(self, url, params):
        self.calls.append(params["ID"])
        found = any(serial == params["ID"] and item.state not in ("lost", "blank") for _, _, serial, item in self.revisions())
        return SimpleNamespace(content=self.source(params["ID"]) if found else NO_RESULT)

    def rows(self, date_range=None, **kwargs):
        start, end = date_range.split("~") if date_range else ("", "")
        return [source_row(serial, 행정규칙ID=self.identity(title, item), 행정규칙명=item.name.format(title), 발령번호="제1호",
                           발령일자=item.issue, 시행일자=item.effective, 제개정구분명="폐지" if item.repeal else "제정",
                           제개정구분코드="200404" if item.repeal else "200401",
                           현행연혁구분="현행" if item.state in ("current", "stale", "blank") else "연혁")
                | ({item.wrong: ""} if item.wrong in ("발령일자", "시행일자") else {})
                for title, _, serial, item in self.revisions()
                if (item.state != "hidden" and start <= item.issue <= end if date_range else item.state in ("current", "stale", "blank"))]

    def listed_history(self, serials, issued):
        rows = [row for row in self.rows("00000000~99999999") if row["행정규칙일련번호"] in serials]
        return self.history + [row for row in rows if None in issued or datetime.strptime(row["발령일자"], "%Y%m%d").date() in issued]

    def publish_first_day(self):
        serials = [serial for _, _, serial, _ in self.revisions()]
        for serial in serials:
            cache.put_detail(serial, self.source(serial))
        assert import_from_cache(self.repo, commit=True)["committed"] == len(serials)

    def held(self):
        """Return the held rules in the snapshot by title. The reason is the known one that it contains."""
        reasons = {reason for _, _, reason, *_ in HOLDS.values()}
        titles = list(self.plans)
        return {titles[(int(min(item["ids"])) - 5000) // 10]:
                item | {"reason": next((reason for reason in reasons if reason in item["reason"]), item["reason"])}
                for item in snapshot.load_current_snapshot().get("held", [])}

    def run(self):
        """Run once with the evidence read again from Git. Return the commits as (subject, serial, paths)."""
        publication._SESSION_RECORDS.clear()
        self.calls.clear()
        head = git(self.repo, "rev-parse", "HEAD")
        self.stats = update.run(repo=self.repo, workers=1, commit=True)
        assert not git(self.repo, "status", "--porcelain")
        assert not pending(self.repo)
        commits = []
        for commit in git(self.repo, "rev-list", "--reverse", f"{head}..HEAD").split():
            message = git(self.repo, "show", "-s", "--format=%B", commit)
            serial = re.search(r"(?m)^행정규칙일련번호: (.+)$", message)
            paths = git(self.repo, "-c", "core.quotePath=false", "show", "--no-renames", "--format=", "--name-only", commit)
            commits.append((message.splitlines()[0], serial and serial[1], paths.splitlines()))
        return commits

    def documents(self):
        result = {}
        for path in self.repo.rglob("본문.md"):
            content = path.read_bytes()
            serial = re.search(r"(?m)^행정규칙일련번호: '?(\d+)", content.decode())[1]
            assert serial not in result
            result[serial] = (str(path.parent.relative_to(self.repo)), content)
        return result


def publish_defects(world):
    """Publish one body in an old format, and one body as a repeal that a later commit restores."""
    title = "옛 형식 과거 판"
    old = next(path for path in world.repo.rglob("본문.md") if path.parent.name == title)
    original = old.read_text()
    body = re.sub(r"(?m)^현행여부: .*\n", "", original)
    assert body != original
    old.write_text(body)
    git(world.repo, "commit", "-qam", f"세칙: {title}\n\n행정규칙일련번호: {world.serials[title, 'a']}")
    title = "폐지로 잘못 게시한 판"
    path = next(path for path in world.repo.rglob("본문.md") if path.parent.name == title)
    serial, content = world.serials[title, "a"], path.read_text()
    marker = f"세칙: {title}\n\n행정규칙일련번호: {serial}\n행정규칙ID: {world.identity(title, A)}"
    path.unlink()
    git(world.repo, "commit", "-qam", marker)
    path.parent.mkdir(exist_ok=True)
    path.write_text(content)
    git(world.repo, "add", "-A")
    git(world.repo, "commit", "-qm", marker)
    kinds = {kind for kind, _ in publication.revision_evidence(publication.publication_state(world.repo))[serial]}
    assert kinds == {"admrules", "admrules_repeal"}


def test_each_source_change_is_published_once(tmp_path, monkeypatch, caplog):
    world = World(tmp_path, monkeypatch, {title: plan for title, (plan, _) in CASES.items()})
    # An old body has to be published before the current body of its rule.
    old = world.plans["옛 형식 과거 판"]
    later = old.pop(0)
    old[0] = dict(a=A)
    world.publish_first_day()
    publish_defects(world)
    old[0] = later
    serial = world.serials["옛 형식 과거 판", "b"]
    cache.put_detail(serial, world.source(serial))
    assert import_from_cache(world.repo, serials=[serial], commit=True, skip_dedup=True)["committed"] == 1

    expected = {title: {key: PATH.replace("{}", item.name) for key, item in world.plans[title][0].items() if item.state != "past"}
                for title in CASES}
    originals = {key: set(value) for key, value in publication.publication_state(world.repo).originals.items()}
    scans, read, asked = [], publication._publications, {}
    monkeypatch.setattr(publication, "_publications", lambda *args: scans.append(args) or read(*args))
    for world.day in range(6):
        changes = {title: change for title, (_, items) in CASES.items() for change in items if change[0] == world.day}
        for title in RECEIVED.get(world.day, ()):
            (cache.CACHE_DIR / f"{world.serials[title, 'a']}.xml").unlink()
        for turn in (1, 2):
            scans.clear()
            commits = world.run()
            assert len(scans) == 1  # A correction must not cause another scan of the complete history.
            documents = world.documents()
            published = [serial for _, serial, _ in commits if serial]
            corrected = {max((title for title in CASES if path.split("/")[-2].startswith(title)), key=len)
                         for _, serial, paths in commits if not serial for path in paths}
            assert {subject for subject, serial, _ in commits if not serial} <= {TREE}
            assert len(published) == len(set(published)) and len(commits) - len(published) <= 2
            seen = {}
            for title in CASES:
                _, new, tree, after = changes.get(title, (0, "", False, expected[title])) if turn == 1 else (0, "", False, expected[title])
                expected[title] = after
                own = {key: world.serials[title, key] for key in "abcr"}
                where = (world.day, turn, title)
                assert (where, {own[key] for key in new}) == (where, set(own.values()) & set(published))
                assert (where, tree) == (where, title in corrected)
                for key, path in after.items():
                    seen[own[key]] = path.format(title)
                    unseen = title in ("기관 정정", "첨부 정정") and world.day == 1  # The list does not show this change.
                    if not unseen:
                        assert (where, documents[own[key]][1]) == (where, xml_to_markdown(world.source(own[key])).encode())
            assert {serial: path for serial, (path, _) in documents.items()} == seen
            requests = {serial: world.calls.count(serial) for serial in world.calls}
            present = {serial for _, _, serial, item in world.revisions() if item.state != "lost"}
            assert all(count == (1 if serial in present else 2) for serial, count in requests.items())
            for serial in requests:
                title, key = next(name for name, value in world.serials.items() if value == serial)
                asked.setdefault(title, {}).setdefault(str(world.day) + "'" * (turn - 1), []).append(key)
    assert {title: " ".join(f"{run}:{''.join(sorted(keys))}" for run, keys in runs.items()) for title, runs in asked.items()} == REQUESTS
    state = publication.publication_state(world.repo).originals
    assert {key: value for key, value in state.items() if key in originals} == originals
    assert all(len(value) == 1 for key, value in state.items() if key not in originals)
    # The update received this past revision again. It differs from the publication, and the run continued.
    assert f"{world.serials['작은 일련번호로 다시 등록', 'b']} is a published issue with a smaller serial" in caplog.text
    assert re.search(rf"the history stays: count=\d+ serials=.*\b{world.serials['옛 형식 과거 판', 'a']}\b", caplog.text)


# The source gives valid answers that do not agree about one rule. The update holds the rule and publishes the others (#190).
# Case: the revisions by day, the first held day, the reason, the documents while the rule is held, and the change on day 4.
NEW, FIXED = "{} 새 이름", "{} 정정"
HOLDS = {
    "아이디와 이름이 함께 바뀜": ({1: dict(a=rev("C", name=NEW)), 4: dict(a=rev("C", name=NEW, state="past"), b=rev("C", day=4, name=NEW))},
                     1, "published serial identity changed", dict(a=PATH), ("b", True, dict(b=PATH + " 새 이름"))),
    "이름을 정정한 판의 아이디가 바뀜": ({1: dict(a=rev(name=FIXED)), 2: dict(a=rev("C", name=FIXED)), 4: dict(a=rev(name=FIXED))},
                         2, "published serial identity changed", dict(a=PATH + " 정정"), ("", False, dict(a=PATH + " 정정"))),
    "폐지한 규칙이 돌아옴": ({0: dict(a=PAST, r=repealed(0)), 1: dict(a=A, r=repealed(0)), 4: dict(a=PAST, r=repealed(0), b=rev(day=4))},
                   1, "a rule with a published repeal", {}, ("b", False, dict(b=PATH))),
    "시행 전 폐지와 상세 Y": ({1: dict(a=rev(state="hidden"), r=repealed(1, effective=9)), 4: dict(a=A, r=repealed(1, effective=9))},
                     1, "current identity set differs", dict(a=PATH), ("r", True, dict(a=PATH))),
    "새 폐지와 상세 Y": ({1: dict(a=A, r=repealed(1)), 4: dict(a=PAST, r=repealed(1))},
                  1, "a rule with a published repeal", dict(a=PATH), ("r", False, {})),
    "게시한 판의 상세가 폐지로 바뀜": ({1: dict(a=rev(state="past", repeal=True)), 4: dict(a=A)},
                         1, "current identity set differs", dict(a=PATH), ("", False, dict(a=PATH))),
    "새 판은 비현행이고 문서의 판은 현행": (
        {1: dict(a=rev(state="hidden"), b=rev(day=1, state="past")), 4: dict(a=PAST, b=rev(day=1))},
        1, "current identity set differs", dict(a=PATH), ("b", False, dict(b=PATH))),
    "선택되지 않은 아이디로 옮김": ({1: dict(a=rev("C", state="hidden")), 4: dict(a=A)},
                       1, "Supplemental admrule identity mismatch", dict(a=PATH), ("", False, dict(a=PATH))),
    "이른 발령일로 다시 등록": ({0: dict(a=rev(day=0)), 1: dict(b=rev(day=-1)), 4: dict(a=rev(day=0))},
                     1, "comes before the published document", dict(a=PATH), ("", False, dict(a=PATH))),
    "작은 일련번호로 다시 등록한 뒤 이름이 바뀜": (
        {0: dict(c=rev(day=0)), 1: dict(b=rev(day=0)), 2: dict(b=rev(day=0, name=NEW)), 4: dict(b=rev(day=0))},
        2, "published serial identity changed", dict(b=PATH), ("", False, dict(b=PATH))),
    "이름을 정정한 뒤 작은 일련번호로 다시 등록": (
        {0: dict(c=rev(day=0)), 1: dict(c=rev(day=0, name=FIXED)), 2: dict(b=rev(day=0, name=FIXED)), 4: dict(c=rev(day=0, name=FIXED))},
        2, "comes before the published document", dict(c=PATH + " 정정"), ("", False, dict(c=PATH + " 정정"))),
    "목록과 상세의 아이디가 다름": ({1: dict(a=PAST, b=rev(day=1, wrong="owner")), 4: dict(a=PAST, b=rev(day=1))},
                       1, "Current admrule identity mismatch", dict(a=PATH), ("b", False, dict(b=PATH))),
    "다시 받은 상세의 아이디만 다름": ({1: dict(a=rev(name=FIXED, wrong="owner")), 4: dict(a=A)},
                         1, "Snapshot identity mismatch", dict(a=PATH), ("", False, dict(a=PATH))),
    "현행인 판이 둘": ({1: dict(a=A, b=rev(day=1)), 4: dict(a=PAST, b=rev(day=1))},
                1, "Ambiguous current admrule identity", dict(a=PATH), ("b", False, dict(b=PATH))),
    "목록의 앞 판과 새 판이 모두 현행": ({1: dict(a=A, b=rev(day=1, state="past", wrong="live")), 4: dict(a=PAST, b=rev(day=1))},
                          1, "live current=", dict(a=PATH), ("b", False, dict(b=PATH))),
    "목록의 판이 폐지로 바뀜": ({1: dict(a=rev(state="stale", wrong="repeal"), b=rev(day=1, state="past")), 4: dict(a=PAST, b=rev(day=1))},
                     1, "listed detail is a repeal", dict(a=PATH), ("b", False, dict(b=PATH))),
    "폐지의 발령일이 목록과 다름": ({1: dict(a=A, r=repealed(1, wrong="date")), 4: dict(a=PAST, r=repealed(1))},
                       1, "Admrule repeal differs from listing", dict(a=PATH), ("r", False, {})),
    "발령일을 고친 목록과 상세가 다름": (
        {1: dict(a=rev(day=0, state="stale", wrong="date"), r=repealed(1)), 4: dict(a=PAST, r=repealed(1))},
        1, "Current admrule issue date changed", dict(a=PATH), ("r", False, {})),
    "폐지 뒤로 옮긴 발령일이 상세와 다름": (
        {1: dict(a=A, r=repealed(1, effective=2)), 2: dict(a=rev(day=2, state="stale", wrong="date"), r=repealed(1, effective=2)),
         4: dict(a=PAST, r=repealed(1, effective=2))}, 2, "Current admrule issue date changed", dict(a=PATH), ("", False, {})),
    "현행 판의 발령일이 목록과 다름": ({1: dict(a=rev(wrong="date"), r=repealed(1)), 4: dict(a=PAST, r=repealed(1))},
                         1, "Current admrule issue date changed", dict(a=PATH), ("r", False, {})),
}


# Case: the revisions of day 1, the reason of the stop, the revisions that end it, and the documents after it.
# The revisions of day 0 can come last.
STOPS = {
    "빠진 판의 상세에 아이디가 둘": (dict(a=rev(state="past", wrong="id")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "보충할 판의 상세에 아이디가 둘": (dict(a=rev(state="hidden", wrong="id")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "빠진 판의 상세에 상태가 둘": (dict(a=rev(state="past", wrong="two")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "정정할 상세의 상태를 모름": (dict(a=rev(name="{} 정정", wrong="status")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "아이디가 바뀌며 본문이 없어짐": (dict(a=rev("C", name="{} 새 이름", body=False)), "body regression", dict(a=A), dict(a=PATH)),
    "상세에 아이디가 없음": (dict(a=rev(name="{} 정정", wrong="empty")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "새 폐지의 시행일을 모름": (dict(a=A, r=repealed(1, wrong="시행일자")), "a rule with a published repeal", dict(a=A), dict(a=PATH)),
    "새 판의 발령일을 모름": (dict(a=PAST, b=rev(day=1, wrong="발령일자")), "original publication is absent", dict(a=A), dict(a=PATH)),
    "폐지한 규칙이 본문 없이 돌아옴": (
        dict(a=rev(body=False), r=repealed(0)), "body regression", dict(a=PAST, r=repealed(0)), {}, dict(a=PAST, r=repealed(0))),
    "목록의 판은 폐지이고 새 판의 상태를 모름": (
        dict(a=rev(state="stale", wrong="repeal"), b=rev(day=1, state="past", wrong="status")), "unknown live status", dict(a=A), dict(a=PATH)),
    "목록의 판은 폐지이고 새 판에 아이디가 둘": (
        dict(a=rev(state="stale", wrong="repeal"), b=rev(day=1, state="past", wrong="id")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "빠진 판은 현행이고 새 판의 상태를 모름": (
        dict(a=rev(state="hidden"), b=rev(day=1, state="past", wrong="status")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "빠진 판은 현행이고 새 판에 본문이 없음": (
        dict(a=rev(state="hidden"), b=rev(day=1, state="past", body=False)), "body regression", dict(a=A), dict(a=PATH)),
    "무결과인 판이 섞여 현행인 판이 없음": (
        dict(a=rev(state="stale"), b=rev(day=-1, state="past")), "live current=", dict(a=PAST, b=rev(day=-1)), dict(b=PATH),
        dict(a=PAST, b=rev(day=-1, state="past"), c=rev(day=0))),
    "현행인 판이 둘이고 새 폐지의 시행일을 모름": (
        dict(a=A, b=rev(day=1), r=repealed(1, wrong="시행일자")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "현행인 판이 셋이고 새 판의 발령일을 모름": (
        dict(a=A, b=rev(day=1), c=rev(day=1, wrong="발령일자")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "게시한 판의 상세가 본문 없는 폐지로 바뀜": (
        dict(a=rev(state="past", repeal=True, body=False)), "body regression", dict(a=A), dict(a=PATH)),
    "무결과인데 연혁 목록에 있음": ({}, "Missing live details", dict(a=A), dict(a=PATH)),
}


@pytest.mark.parametrize("first, change", [
    ({}, dict(name="{} 새 이름")), ({}, dict(day=-1)), ({}, dict(number=("제1호", "제2호"))), ({}, dict(code=("1160100", "1160101"))),
    (dict(b=repealed(0, "C")), {})])
def test_a_smaller_serial_of_another_issue_holds_the_rule(tmp_path, monkeypatch, first, change):
    """The edition fields must all agree, and history must not give the serial to another rule (#232)."""
    old, new = change.pop("number", None) or change.pop("code", ("", ""))
    world = World(tmp_path, monkeypatch, {"규정": {0: dict(a=PAST, c=rev(day=0), **first), 1: dict(a=PAST, b=rev(**{"day": 0, **change}))}, "기준": {}})
    source, rows, serial = world.source, world.rows, world.serials["규정", "b"]
    world.publish_first_day()
    world.run()
    monkeypatch.setattr(world, "source", lambda key: source(key).replace(old.encode(), new.encode()) if old and key == serial else source(key))
    monkeypatch.setattr(update, "fetch_all_current", lambda *args, **kwargs: [
        {**row, "발령번호": new} if row["행정규칙일련번호"] == serial and new.startswith("제") else row for row in rows(*args, **kwargs)])
    world.day = 1
    documents = world.documents()
    assert world.run() == [] and world.stats["held"] == 1
    assert world.documents() == documents


def contents(folder):
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file() and "source-evidence" not in path.parts}


@pytest.mark.parametrize("cycle_days", [10**6, 1])
def test_a_rule_without_a_decision_waits_and_the_others_are_published(tmp_path, monkeypatch, caplog, cycle_days):
    """With 1 cycle day, each day requests all current details again. This must not add a hold or a stop (#192)."""
    normal = {day: dict(a=PAST, **{key: rev(day=at, state="current" if at == day else "past") for key, at in zip("bc", range(1, day + 1))})
              for day in (1, 2)}
    world = World(tmp_path, monkeypatch, {**{title: plan for title, (plan, *_) in HOLDS.items()}, "기준": normal})
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", len(HOLDS))
    monkeypatch.setattr(fetch_cache, "CYCLE_DAYS", cycle_days)
    world.publish_first_day()
    world.run()
    own = {title: {world.serials[title, key]: key for key in "abcr"} for title in world.plans}
    for world.day in range(1, 6):
        now = {title for title, (_, first, *_) in HOLDS.items() if first <= world.day < 4}
        before = {title: {serial: (path, content, cache.get_detail(serial)) for serial, (path, content) in world.documents().items() if serial in own[title]}
                  for title in now}
        for turn in (1, 2):
            caplog.clear()
            commits = world.run()
            published = {serial for _, serial, _ in commits if serial}
            documents = world.documents()
            assert published & own["기준"].keys() == ({world.serials["기준", "abc"[world.day]]} if turn == 1 and world.day < 3 else set())
            expected = {(title, HOLDS[title][2], f"{FIRST + timedelta(days=HOLDS[title][1]):%Y-%m-%d}") for title in now}
            found = {(title, item["reason"], item["since"]) for title, item in world.held().items()}
            assert not (wrong := found ^ expected), (world.day, turn, wrong)
            assert world.stats.get("held", 0) == len(now)
            assert sum(line.startswith("Hold admrule id=") for line in caplog.messages) == len(now)
            snapshot.validate_snapshot_inputs(require_snapshot=True)
            snapshot.require_current_snapshot(world.repo, snapshot.load_current_snapshot())
            assert set(snapshot.load_current_snapshot()["required_body_ids"]) == set(snapshot.load_current_snapshot()["rules"])
            for title, (_, _, _, stay, (new, _, after)) in HOLDS.items():
                where = (world.day, turn, title)
                mine = {serial: path for serial, (path, _) in documents.items() if serial in own[title]}
                if title in now:
                    assert (where, published & own[title].keys()) == (where, set())
                    assert (where, {serial: (*documents[serial], cache.get_detail(serial)) for serial in mine}) == (where, before[title])
                    assert (where, {own[title][serial]: path for serial, path in mine.items()}) == (where, {key: path.format(title) for key, path in stay.items()})
                elif world.day >= 4:
                    assert (where, {own[title][serial] for serial in published & own[title].keys()}) == (where, set(new) if (world.day, turn) == (4, 1) else set())
                    assert (where, {own[title][serial]: path for serial, path in mine.items()}) == (where, {key: path.format(title) for key, path in after.items()})
                    for serial in mine:
                        assert (where, documents[serial][1]) == (where, xml_to_markdown(world.source(serial)).encode())
            if turn == 2:
                assert commits == []


@pytest.mark.parametrize("cycle_days", [10**6, 1])
def test_a_held_revision_is_published_after_it_left_the_window(tmp_path, monkeypatch, cycle_days):
    """The daily list has 14 days. The hold keeps the serials that history does not have."""
    first, both = dict(a=PAST), dict(a=A, b=rev(day=1))
    released = dict(a=PAST, b=rev(day=1))
    cases = {  # The revisions by day, the days without a hold, and the published revision with its day.
        "기간": ({1: both, 20: released}, "b", 20),
        "발령일": ({1: both, 18: dict(a=A, b=rev(day=2)), 20: dict(a=PAST, b=rev(day=2))}, "b", 20),
        "폐지": ({1: dict(a=A, r=repealed(1)), 20: dict(a=PAST, r=repealed(1))}, "r", 20),
        "폐지의 발령일": ({1: dict(a=A, r=repealed(1)), 20: dict(a=PAST, r=repealed(2))}, "r", 20),
        "목록에 없음": ({1: both, 17: dict(a=A, b=rev(day=1, state="hidden")), 20: released}, "b", 20),
        "철회": ({1: both, 18: dict(a=A)}, "", 18),
        "여러 판 가운데 하나만 빠짐": (
            {1: both, 2: dict(a=A, b=rev(day=1), c=rev(day=2)), 18: dict(a=A, b=rev(day=1), c=rev(day=2, state="hidden")),
             20: dict(a=PAST, b=rev(day=1, state="past"), c=rev(day=2))}, "bc", 20),
        "앞 판이 빠지고 뒤 판이 나옴": (
            {1: both, 17: dict(a=PAST, b=rev(day=1, state="hidden"), c=rev(day=17)),
             20: dict(a=PAST, b=rev(day=1, state="past"), c=rev(day=17))}, "bc", 20),
        "빠지며 발령일을 고침": (
            {1: dict(a=rev("C", name=NEW), b=rev("C", day=1, effective=9, state="past")),
             17: dict(a=rev("C", name=NEW), b=rev("C", day=2, effective=9, state="hidden")), 20: dict(a=PAST, b=rev(day=2, effective=9))}, "b", 20),
        "다음 판": ({1: both, 19: dict(**first, b=rev(day=1, state="past"), c=rev(day=19))}, "bc", 19),
    }
    world = World(tmp_path, monkeypatch, {title: plan for title, (plan, *_) in cases.items()} | {"기준": {}})
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", len(cases))
    monkeypatch.setattr(fetch_cache, "CYCLE_DAYS", cycle_days)
    world.publish_first_day()
    for world.day in (0, 1, 2, 16, 17, 18, 19, 20, 21):
        commits = world.run()
        published = [serial for _, serial, _ in commits if serial]
        expected = [world.serials[title, key] for title, (_, keys, end) in cases.items() for key in keys if end == world.day]
        assert (world.day, sorted(published)) == (world.day, sorted(expected))
        order = {serial: number for number, serial in enumerate(published)}  # Each rule publishes the oldest revision first.
        assert all(order[world.serials[title, "b"]] < order[world.serials[title, "c"]] for title, (_, keys, end) in cases.items()
                   if keys == "bc" and end == world.day)
        assert (world.day, set(world.held())) == (world.day, {title for title, (*_, end) in cases.items() if 1 <= world.day < end})
        assert world.run() == []
    assert {serial: path for serial, (path, _) in world.documents().items()} == {
        world.serials[title, key]: PATH.format(title)
        for title, key in {"기간": "b", "발령일": "b", "목록에 없음": "b", "철회": "a", "다음 판": "c", "기준": "a",
                           "여러 판 가운데 하나만 빠짐": "c", "앞 판이 빠지고 뒤 판이 나옴": "c", "빠지며 발령일을 고침": "b"}.items()}
    assert all(content == xml_to_markdown(world.source(serial)).encode() for serial, (_, content) in world.documents().items())


def test_a_full_fetch_and_a_hold(tmp_path, monkeypatch):
    """A full fetch does not end a hold. If it replaced the detail of the held document, the update stops."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=rev("C", name=NEW)), 3: dict(a=A)}, "기준": {},
                                         "새 판": {1: dict(a=A, b=rev(day=1)), 3: dict(a=PAST, b=rev(day=1, file="둘"))}})
    world.publish_first_day()
    world.run()
    serial, new = world.serials["규정", "a"], world.serials["새 판", "b"]
    before, documents = cache.get_detail(serial), world.documents()
    world.day = 1
    api_client.get_admrule_detail(new)
    assert world.run() == [] and set(world.held()) == {"규정", "새 판"}
    assert (cache.get_detail(serial), world.documents()) == (before, documents)
    world.day = 2
    assert api_client.get_admrule_detail(serial, refresh=True) != before
    state = contents(cache.CACHE_DIR)
    with pytest.raises(RebuildRequired, match="no cached detail gives its document"):
        world.run()
    assert contents(cache.CACHE_DIR) == state
    world.day = 3
    assert [serial for _, serial, _ in world.run()] == [new] and world.held() == {}
    assert cache.get_detail(serial) == before and world.documents()[serial] == documents[serial]
    # The list does not show that the source changed the new revision after the full fetch.
    assert world.documents()[new][1] == xml_to_markdown(world.source(new)).encode()


def test_rules_that_exchange_their_ids_are_one_hold(tmp_path, monkeypatch):
    names, turn = {1: dict(a=rev(name=NEW))}, {"하나": "둘", "둘": "넷", "넷": "하나"}
    world = World(tmp_path, monkeypatch, {"하나": names, "둘": names, "넷": names, "셋": {1: dict(a=rev("C", name=NEW))}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    identity = world.identity
    monkeypatch.setattr(world, "identity", lambda title, item: identity(turn.get(title, title) if world.day else title, item))
    world.publish_first_day()
    world.run()
    world.day = 1
    before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", 1)
    with pytest.raises(RebuildRequired, match="Too many held administrative rules: count=2 limit=1"):
        world.run()
    assert (git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)) == before
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", 2)
    assert [serial for _, serial, _ in world.run()] == [world.serials["기준", "b"]]
    assert sorted(len(item["ids"]) for item in snapshot.load_current_snapshot()["held"]) == [2, 3]
    # The responses about the held rules stay as evidence.
    assert {path.name for path in cache.CACHE_DIR.rglob("*.held.xml")} == {f"{world.serials[title, 'a']}.held.xml" for title in ("하나", "둘", "셋", "넷")}
    assert world.run() == []


def test_a_held_rule_is_a_known_absence(tmp_path, monkeypatch):
    """The list omits the rule on day 1. A later repeal causes the hold on day 2. The source removes the rule on day 3."""
    future = repealed(2, effective=9)
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=rev(state="hidden")), 2: dict(a=rev(state="hidden"), r=future), 3: dict(a=PAST, r=future)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    world.day = 2
    assert world.run() == [] and set(world.held()) == {"규정"}
    world.day = 3
    assert [serial for _, serial, _ in world.run() if serial] == [world.serials["규정", "r"]]
    assert world.held() == {} and world.documents().keys() == {world.serials["기준", "a"]}


def test_a_hold_keeps_the_last_selection_of_a_rule_without_a_document(tmp_path, monkeypatch):
    """The source withdrew the revision on day 2. On day 3 its detail returns, but with another rule ID."""
    world = World(tmp_path, monkeypatch, {"규정": {
        1: dict(a=PAST, b=rev(day=1)), 2: dict(a=PAST), 3: dict(a=rev(state="stale"), b=rev(day=1, state="hidden", wrong="owner")),
        5: dict(a=PAST, b=rev(day=1))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    documents = world.documents()
    for world.day in (3, 3, 4):
        assert world.run() == [] and set(world.held()) == {"규정"} and world.documents() == documents
    world.day = 5
    world.run()
    assert world.documents().keys() == {world.serials["규정", "b"], world.serials["기준", "a"]} and not world.held()


@pytest.mark.parametrize("wrong", ["owner", "detail:기준"])
def test_a_failed_request_stops_the_update_with_a_held_rule(tmp_path, monkeypatch, wrong):
    """The two requests are in one group. The hold must not hide the failure, also if it covers both rules."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=rev(name=FIXED, wrong=wrong))}, "기준": {1: dict(a=rev(name=FIXED))}})
    request = world.request

    def failed(url, params):
        if params["ID"] == world.serials["기준", "a"]:
            raise RuntimeError("the request failed")
        return request(url, params)

    world.publish_first_day()
    world.run()
    world.day = 1
    before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)
    with monkeypatch.context() as patch:
        patch.setattr(api_client, "_request", failed)
        with pytest.raises(RuntimeError, match="the request failed"):
            world.run()
    assert (git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)) == before
    assert [subject for subject, _, _ in world.run()] == ([TREE] if wrong == "owner" else []) and set(world.held()) == {"규정"}


CONNECTED = {
    "새 판의 상세가 앞 규칙을 가리킴": {"하나": dict(a=A, b=rev(day=1)), "둘": dict(a=PAST, b=rev(day=1, wrong="detail:하나"))},
    "새 판의 상세가 뒤 규칙을 가리킴": {"둘": dict(a=PAST, b=rev(day=1, wrong="detail:하나")), "하나": dict(a=A, b=rev(day=1))},
    "문서의 판이 다른 규칙으로 옮겨짐": {"하나": dict(a=rev(wrong="both:둘"), b=rev(day=1, wrong="owner")), "둘": dict(a=A)},
    "세 규칙을 이어 가리킴": {
        "하나": dict(a=PAST, b=rev(day=1, wrong="detail:둘")), "둘": dict(a=PAST, b=rev(day=1, wrong="detail:셋")), "셋": dict(a=A)},
}


@pytest.mark.parametrize("case", CONNECTED)
def test_connected_rules_wait_together(tmp_path, monkeypatch, case):
    """An answer about one rule names another rule. The update must not decide about only one of them."""
    released = {2: dict(a=PAST, b=rev(day=1))}
    world = World(tmp_path, monkeypatch, {title: {1: change} | released for title, change in CONNECTED[case].items()} | {"기준": {1: dict(a=PAST, b=rev(day=1))}})
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", 1)
    world.publish_first_day()
    world.run()
    world.day, documents = 1, world.documents()
    own = {world.serials["기준", key] for key in "ab"}
    for expected in ([world.serials["기준", "b"]], []):
        assert [serial for _, serial, _ in world.run()] == expected
        item, = snapshot.load_current_snapshot()["held"]
        assert {world.identity(title, A) for title in CONNECTED[case]} <= set(item["ids"])
        assert item["unpublished"] == {world.serials[title, "b"]: day_text(1) for title, change in CONNECTED[case].items() if "b" in change}
        assert {serial: value for serial, value in world.documents().items() if serial not in own} == {
            serial: value for serial, value in documents.items() if serial not in own}
    world.day = 2
    assert {serial for _, serial, _ in world.run()} == {world.serials[title, "b"] for title in CONNECTED[case]} and not world.held()


def test_an_answer_after_the_hold_connects_another_rule(tmp_path, monkeypatch):
    """The cached detail of the second rule already has the status N, so only the last check asks for it."""
    world = World(tmp_path, monkeypatch, {
        "하나": {1: dict(a=A, b=rev(day=1)), 2: dict(a=PAST, b=rev(day=1))},
        "둘": {0: dict(a=rev(state="stale")), 1: dict(a=rev(state="past", wrong="detail:하나")), 2: dict(a=PAST)},
        "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day, documents = 1, world.documents()
    assert [serial for _, serial, _ in world.run()] == [world.serials["기준", "b"]]
    item, = snapshot.load_current_snapshot()["held"]
    assert set(item["ids"]) == {world.identity(title, A) for title in ("하나", "둘")}
    assert all(world.documents()[world.serials[title, "a"]] == documents[world.serials[title, "a"]] for title in ("하나", "둘"))
    assert world.run() == []
    world.day = 2
    assert [serial for _, serial, _ in world.run() if serial] == [world.serials["하나", "b"]] and not world.held()
    assert world.documents().keys() == {world.serials["하나", "b"], world.serials["기준", "b"]}


def test_a_hold_checks_the_answer_and_not_the_cached_detail(tmp_path, monkeypatch):
    """The first hold reads the cached detail of the second rule. Then the source gives that revision without its body."""
    world = World(tmp_path, monkeypatch, {"하나": {1: dict(a=A, b=rev(day=1))}, "둘": {1: dict(a=A, b=rev(day=1, body=False))}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    serial = world.serials["둘", "b"]
    cache.put_detail(serial, world.source(serial).replace(b"</AdmRulService>", "<조문내용>본문</조문내용></AdmRulService>".encode()))
    before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)
    with pytest.raises(RebuildRequired, match="body regression"):
        world.run()
    assert (git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)) == before


@pytest.mark.parametrize("ends", ["detail", "withdrawn"])
def test_a_listed_revision_without_a_detail_stays_held_after_the_window(tmp_path, monkeypatch, ends):
    """The source changed the issue date of a held revision. Its detail fails after the revision left the date window (#272)."""
    after = dict(a=PAST, c=rev(day=20)) | (dict(b=rev(day=2, state="past")) if ends == "detail" else {})
    world = World(tmp_path, monkeypatch, {"규정": {
        1: dict(a=A, b=rev(day=1)), 20: dict(a=PAST, b=rev(day=2, state="lost"), c=rev(day=20)), 22: after}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 20, 20, 21):
        assert world.run() == []
    assert world.held()["규정"]["unpublished"].keys() == {world.serials["규정", key] for key in "bc"}
    assert world.held()["규정"]["since"] == "2026-12-15"
    world.day = 22
    assert [serial for _, serial, _ in world.run()] == [world.serials["규정", key] for key in ("bc" if ends == "detail" else "c")]
    assert not world.held() and world.run() == []


def test_a_cached_detail_does_not_replace_a_missing_one_after_the_window(tmp_path, monkeypatch):
    """Only the full history list has the held revision, and it says that the revision is current (#272)."""
    current = dict(a=rev(day=0))
    world = World(tmp_path, monkeypatch, {"규정": {
        0: current, 1: dict(current, b=rev(day=1)), 20: dict(current, b=rev(day=-1, state="lost"))}, "기준": {}})
    world.publish_first_day()
    world.run()
    world.day, serial = 1, world.serials["규정", "b"]
    cache.put_detail(serial, world.source(serial))
    assert world.run() == [] and world.held()["규정"]["unpublished"].keys() == {serial}
    monkeypatch.setattr(update, "listed_history", lambda *args: [row | {"현행연혁구분": "현행"} for row in world.listed_history(*args)])
    world.day = 20
    for _ in range(2):
        assert world.run() == [] and world.held()["규정"]["unpublished"] == {serial: day_text(-1)}


# Case: the revisions by day, the published revisions on day 3, and the documents on day 1 and on day 3 (#272).
NO_DETAIL = {
    "새 현행 판": ({1: dict(a=PAST, b=rev(day=1, state="blank")), 3: dict(a=PAST, b=rev(day=1))}, "b", "a", "b"),
    "비현행 판과 그 뒤의 판": (
        {1: dict(a=A, b=rev(day=1, state="lost")), 2: dict(a=PAST, b=rev(day=1, state="lost"), c=rev(day=2)),
         3: dict(a=PAST, b=rev(day=1, state="past"), c=rev(day=2))}, "bc", "a", "c"),
    "새 규칙": ({0: {}, 1: dict(b=rev(day=1, state="blank")), 3: dict(b=rev(day=1))}, "b", "", "b"),
    "새 폐지": ({1: dict(a=PAST, r=rev(day=1, state="lost", repeal=True)), 3: dict(a=PAST, r=repealed(1))}, "r", "a", ""),
    "현행인 판이 둘": ({1: dict(a=A, b=rev(day=1, state="blank")), 3: dict(a=PAST, b=rev(day=1))}, "b", "a", "b"),
    "원천이 거둔 새 판": ({1: dict(a=A, b=rev(day=1, state="lost")), 3: dict(a=A)}, "", "a", "a"),
}


@pytest.mark.parametrize("title", NO_DETAIL)
def test_only_the_rule_of_a_listed_revision_without_a_detail_waits(tmp_path, monkeypatch, caplog, title):
    plan, published, before, after = NO_DETAIL[title]
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    documents = lambda: "".join(key for key in "abcr" if world.serials["규정", key] in world.documents())
    world.publish_first_day()
    world.run()
    for world.day, others in ((1, ["b"]), (1, []), (2, [])):
        assert [serial for _, serial, _ in world.run()] == [world.serials["기준", key] for key in others]
        assert (documents(), world.stats["held"], world.held().keys()) == (before, 1, {"규정"})
    record, missing = world.held()["규정"], world.serials["규정", "r" if "폐지" in title else "b"]
    assert missing in record["unpublished"] and record["since"] == "2026-12-15"
    assert f"the listed revision {missing} has no live detail" in record["reason"] and "Hold admrule id=" in caplog.text
    world.day = 3
    assert [serial for _, serial, _ in world.run() if serial] == [world.serials["규정", key] for key in published]
    assert (documents(), world.held(), "held" in world.stats) == (after, {}, False)
    assert world.run() == []


def test_a_waiting_revision_without_a_detail_holds_its_rule(tmp_path, monkeypatch):
    """The ledger has the revision. A new revision of its rule waits for the detail, and the ledger does not change (#272)."""
    ended = dict(a=B, r=repealed(1))
    world = World(tmp_path, monkeypatch, {"규정": {
        0: dict(a=rev(day=0)), 1: ended, 2: dict(ended, b=EARLY), 3: dict(ended, b=rev(day=-1, state="lost"), c=rev(day=3)),
        4: dict(ended, b=EARLY, c=rev(day=3))}, "기준": {}})
    world.publish_first_day()
    assert [run_with_ledger(world)[:3] for world.day in (0, 1, 2)] == [("", "", "a"), ("r", "", ""), ("", "b", "")]
    world.day, before = 3, (git(world.repo, "rev-parse", "HEAD"), pending(world.repo))
    for _ in range(2):
        publication._SESSION_RECORDS.clear()
        stats = update.run(repo=world.repo, workers=1, commit=True)
        assert (stats["held"], stats["recovery_pending"]) == (1, 1)
        assert (git(world.repo, "rev-parse", "HEAD"), pending(world.repo)) == before
    world.day = 4
    assert run_with_ledger(world)[:3] == ("c", "b", "c")


@pytest.mark.parametrize(("count", "cached"), [(source_run.HELD_RULE_LIMIT, False), (source_run.HELD_RULE_LIMIT + 1, False),
                                               (source_run.HELD_RULE_LIMIT + 1, True)])
def test_many_revisions_without_a_detail_stop_the_update(tmp_path, monkeypatch, count, cached):
    """The limit counts the revisions. Eleven of them stop the update also if they belong to ten rules, or if one is cached."""
    lost = rev(day=1, state="lost")
    plans = {f"규정{number}": {1: dict(a=A, b=lost)} for number in range(source_run.HELD_RULE_LIMIT)}
    if count > source_run.HELD_RULE_LIMIT:
        plans["규정0"] = {1: dict(a=PAST, b=lost, c=rev(day=1, state="blank")) if cached else dict(a=A, b=lost, c=lost)}
    world = World(tmp_path, monkeypatch, {**plans, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    if cached:
        serial = world.serials["규정0", "c"]
        cache.put_detail(serial, world.source(serial).replace("<현행여부>N".encode(), "<현행여부>Y".encode()))
    before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)
    if count <= source_run.HELD_RULE_LIMIT:
        assert [serial for _, serial, _ in world.run()] == [world.serials["기준", "b"]]
        assert world.stats["held"] == count
        return
    for _ in range(2):
        with pytest.raises(NoResultError, match=f"Missing live details for {count} listed revisions"):
            world.run()
        assert (git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)) == before


def test_a_failed_request_stops_the_update_with_a_revision_without_a_detail(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=A, b=rev(day=1, state="lost"))}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day, before, request = 1, git(world.repo, "rev-parse", "HEAD"), world.request

    def failed(url, params):
        if params["ID"] == world.serials["기준", "b"]:
            raise RuntimeError("HTTP 500")
        return request(url, params)

    monkeypatch.setattr(api_client, "_request", failed)
    with pytest.raises(RuntimeError, match="Incomplete administrative rule update: 2 detail failures"):
        world.run()
    assert git(world.repo, "rev-parse", "HEAD") == before


def test_a_revision_that_leaves_its_issue_date_during_the_update_is_held(tmp_path, monkeypatch):
    """The first list has the revision. After the wait, only the history list of another date has it (#272)."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=A, b=rev(day=1, state="lost"))}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    monkeypatch.setattr(fetch_cache, "sleep", lambda delay: world.plans["규정"].update({1: dict(a=A, b=rev(day=-40, state="lost"))}))
    for others in (["b"], []):
        assert [serial for _, serial, _ in world.run()] == [world.serials["기준", key] for key in others]
        assert world.held()["규정"]["unpublished"] == {world.serials["규정", "b"]: day_text(-40)}


def world_with_a_moving_revision(tmp_path, monkeypatch, state):
    """On day 2, the first list gives b to one rule, and the next list gives it to another one. It has no detail."""
    b, c = dict(day=1, effective=9), rev(day=2, effective=9, state="past")
    world = World(tmp_path, monkeypatch, {
        "하나": {2: dict(a=A, b=rev(**b, state=state), c=c), 3: dict(a=A, b=rev(**b, state="past"), c=c)},
        "둘": {}, "기준": {2: dict(a=PAST, b=rev(day=2))}})
    world.publish_first_day()
    world.run()
    moved = rev(**b, state="lost", wrong="both:둘")
    monkeypatch.setattr(fetch_cache, "sleep", lambda delay: world.plans["하나"][2].update(b=moved))
    world.day = 2
    return world


@pytest.mark.parametrize("state", ["lost", "blank"], ids=["no-cache", "cached"])
def test_a_revision_that_changes_its_rule_during_the_update_holds_both_rules(tmp_path, monkeypatch, state):
    """The detail can name each of the rules later. A cached detail with the new ID does not name the first one (#272)."""
    world = world_with_a_moving_revision(tmp_path, monkeypatch, state)
    if state == "blank":
        serial, (one, two) = world.serials["하나", "b"], (world.identity(title, A) for title in ("하나", "둘"))
        raw = world.source(serial).replace(f">{one}<".encode(), f">{two}<".encode())
        cache.put_detail(serial, raw.replace("<현행여부>N".encode(), "<현행여부>Y".encode()))
    published = [serial for _, serial, _ in world.run() if serial]
    world.day = 3
    published += [serial for _, serial, _ in world.run() if serial]  # Another commit restores the document of a.
    assert published == [world.serials["기준", "b"], world.serials["하나", "b"], world.serials["하나", "c"]]
    assert not world.held()


def test_the_limit_counts_each_rule_of_a_revision_that_changes_its_rule(tmp_path, monkeypatch):
    world = world_with_a_moving_revision(tmp_path, monkeypatch, "lost")
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", 1)
    before = git(world.repo, "rev-parse", "HEAD")
    with pytest.raises(RebuildRequired, match="Too many held administrative rules: count=2 limit=1"):
        world.run()
    assert git(world.repo, "rev-parse", "HEAD") == before


def test_a_revision_without_a_detail_keeps_the_rules_of_its_hold_together(tmp_path, monkeypatch):
    """Only its detail told the rule of the revision. Without the detail, a later revision of that rule must wait too (#272)."""
    world = World(tmp_path, monkeypatch, {
        "하나": {1: dict(a=A, b=rev(day=1, wrong="detail:둘")), 2: dict(a=A, b=rev(day=1, state="lost")),
               3: dict(a=A, b=rev(day=1, state="past", wrong="both:둘"))},
        "둘": {2: dict(a=PAST, c=rev(day=2))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2, 2):
        assert world.run() == []
    assert world.stats["held"] == 1
    world.day = 3
    assert [serial for _, serial, _ in world.run()] == [world.serials["하나", "b"], world.serials["둘", "c"]]
    assert world.run() == [] and not world.held()


# Case: the rules, and the rules of the revisions b and c. The ledger has b when it loses its detail on day 3.
NOT_LATE, SOON = dict(day=-1, effective=9), rev(day=3, effective=9, state="past")
END = repealed(1, effective=9)
ORDER = {
    "게시본의 발령일이 앞으로 바뀜": ({"규정": {
        0: dict(a=rev(day=0)), 1: dict(a=rev(day=0), b=rev(**NOT_LATE, state="past")), 2: dict(a=rev(day=-3), b=rev(**NOT_LATE, state="past")),
        3: dict(a=rev(day=-3), b=rev(**NOT_LATE, state="lost"), c=SOON), 4: dict(a=rev(day=-3), b=rev(**NOT_LATE, state="past"), c=SOON)}},
        "규정", "규정"),
    "시행일에 현행이 됨": ({"규정": {
        0: {}, 1: dict(r=END), 2: dict(r=END, b=rev(day=-1, effective=4, state="past")),
        3: dict(r=END, b=rev(day=-1, effective=4, state="lost"), c=SOON), 4: dict(r=END, b=rev(day=-1, effective=4), c=SOON)}},
        "규정", "규정"),
    "문서가 현행에서 빠짐": ({"규정": {
        0: dict(a=rev(day=0)), 1: dict(a=rev(day=0), b=rev(day=-1, state="past")),
        3: dict(a=rev(day=0, state="past"), b=rev(day=-1, state="lost"), c=SOON),
        4: dict(a=rev(day=0, state="past"), b=rev(day=-1, state="past"), c=SOON)}}, "규정", "규정"),
    "지난 보류에 다른 규칙이 있음": ({"하나": {
        0: dict(a=rev(day=0)), 1: dict(a=rev(day=0), b=rev(day=-1, state="past")), 2: dict(a=rev(day=0), b=rev(day=-1, state="lost", wrong="both:둘")),
        3: dict(a=rev(day=0), b=rev(day=-1, state="lost")), 4: dict(a=rev(day=0), b=rev(day=-1, state="past", wrong="both:둘"))},
        "둘": {3: dict(a=A, c=SOON)}}, "하나", "둘"),
}


@pytest.mark.parametrize("title", ORDER)
def test_a_later_revision_does_not_come_before_a_waiting_one_without_a_detail(tmp_path, monkeypatch, title):
    """The ledger has the revision, but the import can still publish it (#272)."""
    plans, first, second = ORDER[title]
    world = World(tmp_path, monkeypatch, {**plans, "기준": {3: dict(a=PAST, b=rev(day=3))}})
    world.publish_first_day()
    results = []
    for world.day in (0, 1, 2, 3, 4):
        publication._SESSION_RECORDS.clear()
        stats = update.run(repo=world.repo, workers=1, commit=True)
        log = re.findall(r"(?m)^행정규칙일련번호: (.+)$", git(world.repo, "log", "--reverse", "--format=%B"))
        results.append((world.serials["기준", "b"] in log, world.serials[second, "c"] in log, stats.get("held", 0)))
    assert log.index(world.serials[first, "b"]) < log.index(world.serials[second, "c"])
    assert results[3:] == [(True, False, 1), (True, True, 0)]


def two_cached_revisions_without_a_detail(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {
        **{title: {1: dict(a=PAST, b=rev(day=1, state="blank"))} for title in ("하나", "둘")}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    for title in ("하나", "둘"):
        serial = world.serials[title, "b"]
        cache.put_detail(serial, world.source(serial).replace("<현행여부>N".encode(), "<현행여부>Y".encode()))
    return world


def test_each_cached_revision_without_a_detail_stays_known_when_it_leaves_the_lists(tmp_path, monkeypatch):
    """Both have no result in the first collection. Then the second one leaves the date window (#272)."""
    world = two_cached_revisions_without_a_detail(tmp_path, monkeypatch)
    monkeypatch.setattr(fetch_cache, "sleep", lambda delay: world.plans["둘"].update({1: dict(a=A, b=rev(day=-40, state="lost"))}))
    assert [serial for _, serial, _ in world.run()] == [world.serials["기준", "b"]]
    assert world.held().keys() == {"하나", "둘"} and world.held()["둘"]["unpublished"] == {world.serials["둘", "b"]: day_text(-40)}


def test_a_failed_request_with_a_cached_revision_without_a_detail_stops_the_update(tmp_path, monkeypatch):
    """A new collection must not hide the failure, also if the request then succeeds (#272)."""
    world = two_cached_revisions_without_a_detail(tmp_path, monkeypatch)
    before, failures = git(world.repo, "rev-parse", "HEAD"), [world.serials["둘", "b"]]

    def request(url, params):
        if params["ID"] in failures:
            failures.remove(params["ID"])
            world.plans["둘"][1]["b"] = rev(day=1)
            raise RuntimeError("HTTP 500")
        return world.request(url, params)

    monkeypatch.setattr(api_client, "_request", request)
    with pytest.raises(RuntimeError, match="HTTP 500"):
        world.run()
    assert not failures and git(world.repo, "rev-parse", "HEAD") == before


@pytest.mark.parametrize("before", [PAST, A], ids=["one-current", "two-current"])
def test_cached_details_do_not_hide_the_revisions_without_a_detail(tmp_path, monkeypatch, before):
    """The update collects the source only three times, so it must not find them one by one (#272)."""
    titles = ["하나", "둘", "셋", "넷"]
    world = World(tmp_path, monkeypatch, {
        **{title: {1: dict(a=before, b=rev(day=1, state="blank"))} for title in titles}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    for title in titles:
        serial = world.serials[title, "b"]
        cache.put_detail(serial, world.source(serial).replace("<현행여부>N".encode(), "<현행여부>Y".encode()))
    assert [serial for _, serial, _ in world.run()] == [world.serials["기준", "b"]]
    assert world.held().keys() == set(titles)


@pytest.mark.parametrize("state", ["past", "current"])
def test_a_hold_ends_as_a_reregistered_issue(tmp_path, monkeypatch, state):
    """The held revision is a published issue with a smaller serial. History has the issue, so the run loses nothing (#271)."""
    first, both = dict(a=PAST, c=rev(day=0)), dict(a=PAST, b=rev(day=0), c=rev(day=0))
    last = dict(a=PAST, b=rev(day=0, state=state), c=rev(day=0, state="past" if state == "current" else "current"))
    world = World(tmp_path, monkeypatch, {"규정": {0: first, 1: both, 2: last}, "기준": {2: dict(a=PAST, b=rev(day=2))}})
    world.publish_first_day()
    for world.day in (0, 1):
        assert world.run() == []
    assert world.held()["규정"]["unpublished"].keys() == {world.serials["규정", "b"]}
    world.day = 2
    assert [serial for _, serial, _ in world.run() if serial] == [world.serials["기준", "b"]]
    assert world.documents().keys() == {world.serials["규정", "b" if state == "current" else "c"], world.serials["기준", "b"]}
    for world.day in (2, 3):
        assert world.run() == [] and not world.held()


def test_a_reregistered_issue_with_two_ids_stops_the_update(tmp_path, monkeypatch):
    """Without this check, the run neither publishes the revision nor records it (#271)."""
    first, both = dict(a=PAST, c=rev(day=0)), dict(a=PAST, b=rev(day=0), c=rev(day=0))
    world = World(tmp_path, monkeypatch, {"규정": {0: first, 1: both, 2: dict(first, b=rev(day=0, state="past", wrong="id"))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day = 2
    with pytest.raises(RebuildRequired, match="Invalid source detail"):
        world.run()
    assert world.held()["규정"]["unpublished"].keys() == {world.serials["규정", "b"]}


def test_a_hold_does_not_hide_an_absent_rule_from_the_limit(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {"하나": {1: dict(a=PAST, b=rev(day=1, wrong="detail:둘"))}, "둘": {1: dict(a=PAST)}, "기준": {}})
    world.publish_first_day()
    world.run()
    world.day = 1
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    with pytest.raises(RuntimeError, match="Too many administrative rules left the current list: count=1 limit=1"):
        world.run()


@pytest.mark.parametrize("key, item", [("b", rev(day=1, effective=9, state="past")), ("r", repealed(1))], ids=["revision", "repeal"])
def test_a_joined_hold_keeps_the_unpublished_revisions(tmp_path, monkeypatch, key, item):
    """The first rule has a new revision. Then the answer about the second rule joins the two holds."""
    world = World(tmp_path, monkeypatch, {
        "하나": {1: {"a": A if key == "r" else rev(name=NEW, wrong="detail:둘"), key: item}, 20: {"a": PAST, key: item if key == "r" else rev(day=1, effective=9)}},
        "둘": {1: dict(a=rev(name=NEW, wrong="detail:하나")), 20: dict(a=A)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2, 16, 17):
        assert world.run() == []
        if world.day:
            held, = snapshot.load_current_snapshot()["held"]
            assert held["unpublished"] == {world.serials["하나", key]: day_text(1)}
    world.day = 20
    assert [serial for _, serial, _ in world.run() if serial] == [world.serials["하나", key]] and not world.held()


def test_a_revision_that_no_list_has_counts_for_the_limit(tmp_path, monkeypatch):
    """Two such revisions of one rule are one hold."""
    conflict, gone = dict(a=A, b=rev(day=1), c=rev(day=1)), rev(day=1, state="hidden")
    world = World(tmp_path, monkeypatch, {"하나": {1: conflict, 2: dict(a=A, b=gone, c=gone)}, "둘": {3: conflict}, "기준": {}})
    monkeypatch.setattr(source_run, "HELD_RULE_LIMIT", 1)
    world.publish_first_day()
    for world.day in (0, 1, 2):
        assert world.run() == []
    assert all(f"no list has the unpublished revision {world.serials['하나', key]}" in world.held()["하나"]["reason"] for key in "bc")
    world.day = 3
    with pytest.raises(RebuildRequired, match="Too many held administrative rules: count=2 limit=1"):
        world.run()


def test_the_only_other_rule_ends_on_the_day_of_a_hold(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {"하나": {1: dict(a=A, b=rev(day=1))}, "둘": {1: dict(a=PAST, r=repealed(1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    assert [serial for _, serial, _ in world.run()] == [world.serials["둘", "r"]]
    assert set(world.held()) == {"하나"} and world.documents().keys() == {world.serials["하나", "a"]}


def stop_publication(world, tmp_path, monkeypatch, killed):
    """Stop one run between the write of the snapshot and the commits. A killed process does not restore the cache."""
    import shutil
    from admrules import publication as branch

    before, folder = contents(cache.CACHE_DIR), tmp_path / f"killed-{killed}"

    def stop(*args):
        shutil.copytree(cache.CACHE_DIR, folder)
        raise RuntimeError("stopped")

    with monkeypatch.context() as patch:
        patch.setattr(branch, "publish", stop)
        with pytest.raises(RuntimeError, match="stopped"):
            world.run()
    assert contents(cache.CACHE_DIR) == before
    if killed:
        monkeypatch.setattr(cache, "CACHE_DIR", folder)


def released():
    return {serial for item in snapshot.load_current_snapshot().get("released", []) for serial in item["unpublished"]}


@pytest.mark.parametrize("kills", [0, 1, 2, 3])
def test_a_stopped_publication_loses_no_unpublished_revision(tmp_path, monkeypatch, kills):
    """A killed process leaves the new snapshot in the cache, but no commit. The repeal already left the window (#278)."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=A, r=repealed(1)), 20: dict(a=PAST, r=repealed(1))},
                                         "보류": {1: dict(a=A, b=rev(day=1))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day, repeal = 20, world.serials["규정", "r"]
    folders = set((cache.CACHE_DIR / "source-evidence").iterdir())
    stop_publication(world, tmp_path, monkeypatch, 0)
    assert {path for path in (cache.CACHE_DIR / "source-evidence").iterdir() if path.name != "unpublished"} == folders
    for kill in range(1, kills + 1):
        stop_publication(world, tmp_path, monkeypatch, kill)
        assert (kill, released()) == (kill, {repeal})
    assert [serial for _, serial, _ in world.run()] == [repeal]
    assert set(world.held()) == {"보류"}
    assert world.run() == [] and not released()


def test_a_kept_record_loses_a_waiting_revision_and_joins_a_new_release(tmp_path, monkeypatch):
    """One hold has a late revision and a repeal. The hold of the other rule ends one day later (#278)."""
    held = dict(a=rev(day=0), b=rev(day=-1), r=repealed(1))
    world = World(tmp_path, monkeypatch, {
        "규정": {0: dict(a=rev(day=0)), 1: held, 20: dict(a=B, b=EARLY, r=repealed(1))},
        "세칙": {1: dict(a=A, r=repealed(1)), 21: dict(a=PAST, r=repealed(1))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    late, one, two = world.serials["규정", "b"], world.serials["규정", "r"], world.serials["세칙", "r"]
    for number, (world.day, record) in enumerate([(20, {late, one}), (21, {one, two}), (22, {one, two})], 1):
        stop_publication(world, tmp_path, monkeypatch, number)
        assert (number, released()) == (number, record)
    published, waiting, _, log = run_with_ledger(world)
    assert (published, waiting) == ("r", "b") and log.count(f"행정규칙일련번호: {two}\n") == 1
    assert run_with_ledger(world)[:2] == ("", "b") and not released()


BEFORE, AGAIN = dict(a=PAST, r=repealed(0, effective=9)), dict(a=PAST, c=rev(day=0))
# Case: the revisions by day, and then the published and the waiting revisions from the release on day 2.
ENDS = {
    "복구 대기": ({1: dict(a=A, b=rev(day=1)), 2: dict(a=PAST, b=rev(day=1, state="past", wrong="date"), r=repealed(2))}, "r", "b"),
    "복구 대기 뒤 현행": ({0: BEFORE, 1: dict(BEFORE, b=rev(day=-1, effective=3, wrong="owner")),
                   2: dict(BEFORE, b=rev(day=-1, effective=3, state="past")), 3: dict(BEFORE, b=rev(day=-1, effective=3))}, "b", "b"),
    "다시 등록": ({0: AGAIN, 1: dict(AGAIN, b=rev(day=0)), 2: dict(a=PAST, b=rev(day=0), c=rev(day=0, state="past"))}, "", ""),
    "다시 등록한 뒤 현행": ({0: AGAIN, 1: dict(AGAIN, b=rev(day=0)), 2: dict(AGAIN, b=rev(day=0, state="past")),
                    3: dict(a=PAST, b=rev(day=0), c=rev(day=0, state="past"))}, "", ""),
    "철회": ({1: dict(a=A, b=rev(day=1)), 2: dict(a=PAST, b=rev(day=1)), 3: dict(a=A)}, "", ""),
}


@pytest.mark.parametrize("end, killed", [(end, killed) for end in ENDS for killed in (False, True) if killed or end != "철회"])
def test_a_released_revision_with_another_end_leaves_the_record(tmp_path, monkeypatch, end, killed):
    """Only the run that releases the revision records it, also if the publications stop (#278)."""
    plan, published, waiting = ENDS[end]
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    revision, found = world.serials["규정", "b"], ""
    assert world.held()["규정"]["unpublished"].keys() == {revision}
    for number, (world.day, record) in enumerate([(2, {revision}), (3, set()), (3, set())], 1):
        if killed:
            stop_publication(world, tmp_path, monkeypatch, number)
        else:
            found += run_with_ledger(world)[0]
        assert (number, released()) == (number, record)
    found += run_with_ledger(world)[0]
    assert (found, {key.partition(":")[2] for key in pending(world.repo)}) == (published, {revision} if waiting else set())
    assert not released() and not world.held()


@pytest.mark.parametrize("broken, reason", [
    ("document", "changed document"), ("answer", "deleted document"), ("revision", "published revision"), ("record", "lost revision")])
def test_a_wrong_decision_about_a_hold_does_not_reach_the_branch(tmp_path, monkeypatch, broken, reason):
    """Break one decision at a time. Only the last check can then stop the publication."""
    world = World(tmp_path, monkeypatch, {
        "하나": {1: dict(a=A, b=rev(day=1)), 20: dict(a=PAST, b=rev(day=1, state="past"), c=rev(day=20))},
        "둘": {0: dict(a=rev(state="stale")), 1: dict(a=rev(state="past", wrong="detail:하나") if broken == "answer" else A)}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.run()
    world.day = 1
    leaving, publish, restore = update._confirm_leaving, update._publish_incremental, source_run.SourceRun.restore_held
    with monkeypatch.context() as patch:
        if broken == "document":
            path = world.documents()[world.serials["하나", "a"]][0] + "/본문.md"
            patch.setattr(update, "_confirm_leaving", lambda *args: ([*leaving(*args)[0], path], leaving(*args)[1]))
            patch.setattr(snapshot, "reconcile_published_selection", lambda *args: dict(snapshot_deleted=0, snapshot_committed=0))
            patch.setattr(update, "require_current_snapshot", lambda *args: None)
        elif broken == "answer":
            patch.setattr(source_run.SourceRun, "restore_held", lambda run, repo, cause=None: bool(cause) and restore(run, repo, cause))
        elif broken == "revision":
            cache.put_detail(world.serials["하나", "b"], world.source(world.serials["하나", "b"]))
            patch.setattr(update, "_publish_incremental", lambda repo, serials, *args, **kwargs: publish(
                repo, [*serials, world.serials["하나", "b"]], *args, **kwargs))
        else:
            world.run()
            world.day = 20
            patch.setattr(update, "_find_held", lambda *args: [])
        before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)
        with pytest.raises(RebuildRequired, match=f"The candidate breaks a hold of administrative rules: .*{reason}"):
            world.run()
        assert (git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)) == before
    world.run()
    assert {serial for serial, kinds in publication.revision_evidence(publication.publication_state(world.repo)).items()} >= {
        world.serials["기준", "b"], *([world.serials["하나", "b"]] if broken == "record" else [])}


def test_an_error_after_the_branch_advanced_keeps_the_new_record(tmp_path, monkeypatch):
    """The commits of the day are on the branch. The old snapshot does not have the revision that leaves the window next."""
    from admrules import publication as branch

    late = rev(day=-12, state="past")
    world = World(tmp_path, monkeypatch, {
        "규정": {1: dict(a=A, b=rev(day=1)), 2: dict(a=A, b=rev(day=1, state="hidden"), c=late), 3: dict(a=PAST, b=rev(day=1), c=late)},
        "기준": {2: dict(a=PAST, b=rev(day=2))}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day, publish = 2, branch.publish

    def fail(*args):
        publish(*args)
        raise branch.CheckoutIncomplete("the last status failed")

    with monkeypatch.context() as patch:
        patch.setattr(branch, "publish", fail)
        with pytest.raises(branch.CheckoutIncomplete):
            world.run()
    assert world.documents().keys() == {world.serials["규정", "a"], world.serials["기준", "b"]}
    world.day = 3
    assert {serial for _, serial, _ in world.run() if serial} == {world.serials["규정", "b"], world.serials["규정", "c"]}


def test_a_released_revision_can_go_to_the_recovery_ledger(tmp_path, monkeypatch):
    """The new detail gives an issue date before the date of the document. The import then defers the revision."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=A, b=rev(day=1)), 2: dict(a=PAST, b=rev(day=1, state="past", wrong="date"), r=repealed(2))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day = 2
    publication._SESSION_RECORDS.clear()
    stats = update.run(repo=world.repo, workers=1, commit=True)
    assert stats["recovery_pending"] == 1 and "held" not in stats
    assert set(pending(world.repo)) == {"admrules:" + world.serials["규정", "b"]}
    assert world.documents().keys() == {world.serials["기준", "a"]}


EARLY, B = rev(day=-1, state="past"), rev(day=0, state="past")
# Case: the revisions by day, then each run: its day, the published revisions, the revisions that wait, and the documents.
# The current revision of day 0 is "a". "기준" gets a new revision in the first run of day 2.
LATE = {
    "같은 날 폐지": ({0: dict(a=rev(day=0)), 2: dict(a=B, b=EARLY, r=repealed(2))},
                [(2, "r", "b", ""), (2, "", "b", ""), (3, "", "b", "")]),
    "폐지 뒤의 날": ({0: dict(a=rev(day=0)), 1: dict(a=B, r=repealed(1)), 2: dict(a=B, b=EARLY, r=repealed(1))},
                [(1, "r", "", ""), (2, "", "b", ""), (2, "", "b", ""), (3, "", "b", "")]),
    "폐지가 목록에서 나감": ({0: dict(a=rev(day=0)), 1: dict(a=B, r=repealed(1)), 2: dict(b=EARLY)},
                   [(1, "r", "", ""), (2, "", "b", "")]),
    "발령일이 폐지와 같음": ({0: dict(a=rev(day=-1)), 1: dict(a=EARLY, c=repealed(1)),
                      2: dict(a=EARLY, c=repealed(1), b=rev(day=1, state="past"), r=rev(day=1, state="past"))},
                     [(1, "c", "", ""), (2, "r", "b", ""), (2, "", "b", "")]),
    # The source uses the serial of the published repeal for an older body of another rule.
    "폐지의 상세가 다른 규칙이 됨": ({0: dict(a=rev(day=0)), 1: dict(a=B, r=repealed(1)), 2: dict(a=B, b=EARLY, r=rev("C", day=-2, state="past"))},
                         [(1, "r", "", ""), (2, "", "b", ""), (2, "", "b", "")]),
    "문서를 뺀 실행": (
        {0: dict(a=rev(day=0)), 1: dict(a=rev(day=0), r=repealed(1, effective=9)),
         2: dict(a=B, r=repealed(1, effective=9), b=rev(day=1, effective=8, state="past"))},
        [(1, "r", "", "a"), (2, "", "b", ""), (2, "", "b", "")]),
    "문서 없이 함께 나옴": ({0: {}, 2: dict(b=EARLY, r=repealed(2))}, [(2, "br", "", ""), (2, "", "", "")]),
    "폐지보다 나중 판": ({0: dict(a=rev(day=0)), 1: dict(a=B, r=repealed(1)), 2: dict(a=B, r=repealed(1), b=rev(day=2, state="past"))},
                  [(1, "r", "", ""), (2, "b", "", ""), (2, "", "", "")]),
    "시행 전 폐지와 문서": (
        {0: dict(a=rev(day=0)), 1: dict(a=rev(day=0), r=repealed(1, effective=9)),
         2: dict(a=rev(day=0), r=repealed(1, effective=9), b=rev(day=1, effective=8, state="past"))},
        [(1, "r", "", "a"), (2, "b", "", "a"), (2, "", "", "a")]),
    "시행 전 폐지보다 이른 현행 판": (
        {0: {}, 1: dict(r=repealed(1, effective=9)), 2: dict(r=repealed(1, effective=9), b=rev(day=-1))},
        [(1, "r", "", ""), (2, "b", "", "b"), (2, "", "", "b")]),
    # The repeal came first. The new rule waits, and is published when it is current. The record stays.
    "시행 전 폐지보다 이른 시행 전 제정": (
        {0: {}, 1: dict(r=repealed(1, effective=9)), 2: dict(r=repealed(1, effective=9), b=rev(day=-1, effective=3, state="past")),
         3: dict(r=repealed(1, effective=9), b=rev(day=-1, effective=3))},
        [(1, "r", "", ""), (2, "", "b", ""), (3, "b", "b", "b"), (3, "", "b", "b")]),
}


def run_with_ledger(world, title="규정"):
    """Run once. Return the published revisions in their order, the waiting revisions and the documents of the rule, by key."""
    publication._SESSION_RECORDS.clear()
    head = git(world.repo, "rev-parse", "HEAD")
    names = {serial: key for (name, key), serial in world.serials.items() if name == title}
    waiting = lambda: "".join(sorted(names[key.partition(":")[2]] for key in pending(world.repo)))
    stats = update.run(repo=world.repo, workers=1, commit=True)
    assert stats.get("recovery_pending", 0) == len(waiting()) and "held" not in stats
    log = git(world.repo, "log", "--reverse", "--format=%B", f"{head}..HEAD")
    published = [names[serial] for serial in re.findall(r"(?m)^행정규칙일련번호: (.+)$", log) if serial in names]
    assert len(published) == len(set(published))
    return "".join(published), waiting(), "".join(sorted(names[serial] for serial in world.documents() if serial in names)), log


@pytest.mark.parametrize("title", LATE)
def test_an_older_body_does_not_follow_a_published_repeal(tmp_path, monkeypatch, title):
    """A repeal removes the document that the import compares with. The older body must then wait too (#239)."""
    plan, runs = LATE[title]
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {2: dict(a=PAST, b=rev(day=2))}})
    world.publish_first_day()
    world.run()
    results = []
    for world.day, *_ in runs:
        first = world.day not in [day for day, *_ in results]
        *result, log = run_with_ledger(world)
        results.append((world.day, *result))
        other = world.day == 2 and first  # The other rule gets its new revision in the same run.
        assert (world.day, world.serials["기준", "b"] in log, bool(log)) == (world.day, other, other or bool(result[0]))
    assert results == runs


# The source moves the current revision "b" of rule A to rule C. The revision before it, "a", stays in rule A with the status Y.
# Case: the revisions by day, then each run: its day, the published revisions, the documents, and whether it makes a commit.
LEFT = rev(day=0, state="past", wrong="live")
BACK = rev(day=1, state="past", wrong="live")
AMENDED = {0: dict(a=rev(day=0)), 1: dict(a=LEFT, b=rev(day=1))}
MOVE = AMENDED | {2: dict(a=LEFT, b=rev("C", day=1))}
AMENDED_RUN, MOVE_RUNS = (1, "b", "b", True), [(1, "b", "b", True), (2, "", "b", True), (2, "", "b", False)]
MOVES = {
    "다음 날": (MOVE, [*MOVE_RUNS, (3, "", "b", False), (3, "", "b", False)]),
    "옮긴 날을 거름": (MOVE, [AMENDED_RUN, (4, "", "b", True), (4, "", "b", False), (5, "", "b", False)]),
    "새 아이디의 개정": (MOVE | {3: dict(a=LEFT, b=rev("C", day=1, state="past"), c=rev("C", day=3))},
                  [*MOVE_RUNS, (3, "c", "c", True), (3, "", "c", False), (4, "", "c", False)]),
    "옮긴 날을 거르고 새 아이디의 개정": (MOVE | {3: dict(a=LEFT, b=rev("C", day=1, state="past"), c=rev("C", day=3))},
                             [AMENDED_RUN, (3, "c", "c", True), (3, "", "c", False), (4, "", "c", False)]),
    "새 아이디가 빠짐": (MOVE | {3: dict(a=LEFT, b=rev("C", day=1, state="past"))},
                  [*MOVE_RUNS, (3, "", "", True), (3, "", "", False), (4, "", "", False)]),
    "셋째 아이디": (MOVE | {3: dict(a=LEFT, b=rev("D", day=1))}, [*MOVE_RUNS, (3, "", "b", True), (3, "", "b", False), (4, "", "b", False)]),
    "돌아옴": (MOVE | {3: dict(a=LEFT, b=rev(day=1))}, [*MOVE_RUNS, (3, "", "b", True), (3, "", "b", False), (4, "", "b", False)]),
    # The history list and the detail show "b" under the old ID again, but the current list does not.
    "목록에 없이 돌아옴": (MOVE | {3: dict(a=LEFT, b=BACK)}, [*MOVE_RUNS, (3, "", "b", True), (3, "", "b", False), (4, "", "b", False)]),
    "새 아이디의 개정 뒤 목록에 없이 돌아옴": (
        MOVE | {3: dict(a=LEFT, b=rev("C", day=1, state="past"), c=rev("C", day=3)), 4: dict(a=LEFT, b=BACK, c=rev("C", day=3))},
        [*MOVE_RUNS, (3, "c", "c", True), (4, "", "bc", True), (4, "", "bc", False), (5, "", "bc", False)]),
    "옛 아이디의 나중 판도 옮김": (
        MOVE | {3: dict(a=LEFT, b=rev("C", day=1), c=rev(day=3)), 4: dict(a=LEFT, b=rev("C", day=1), c=rev("D", day=3))},
        [*MOVE_RUNS, (3, "c", "bc", True), (3, "", "bc", False), (4, "", "bc", True), (4, "", "bc", False), (5, "", "bc", False)]),
    "옛 아이디의 나중 판이 목록에만 없음": (
        MOVE | {3: dict(a=LEFT, b=rev("C", day=1), c=rev(day=3, state="past", wrong="live"))},
        [*MOVE_RUNS, (3, "c", "bc", True), (3, "", "bc", False), (4, "", "bc", False)]),
    "앞 판이 목록에 돌아옴": (MOVE | {3: dict(a=rev(day=0), b=rev("C", day=1)), 4: MOVE[2]},
                     [*MOVE_RUNS, (3, "", "ab", True), (4, "", "ab", False), (4, "", "ab", False), (5, "", "ab", False)]),
    "앞 판이 현행 문서": ({0: AMENDED[0], 1: MOVE[2]}, [(1, "b", "ab", True), (1, "", "ab", False), (2, "", "ab", False)]),
    "시행 전 개정만 옮김": (
        {0: AMENDED[0], 1: dict(a=rev(day=0), b=rev(day=1, effective=9, state="past")), 2: dict(a=LEFT, b=rev("C", day=1, effective=9, state="past"))},
        [(1, "b", "a", True), (2, "", "a", False), (2, "", "a", False), (3, "", "a", False)]),
    "앞 판이 N": (AMENDED | {2: dict(a=B, b=rev("C", day=1))}, [*MOVE_RUNS, (3, "", "b", False)]),
    "게시하지 않은 앞 판": (
        {0: dict(c=rev(day=-1)), 1: dict(c=EARLY, b=rev(day=1)), 2: dict(c=EARLY, b=rev("C", day=1)), 3: dict(c=EARLY, b=rev("C", day=1), a=LEFT)},
        [*MOVE_RUNS, (3, "a", "b", True), (3, "", "b", False), (4, "", "b", False)]),
}


def full_fetch(world, repo=True):
    """Write the selection of a full fetch. It has the complete history list."""
    snapshot.write_current_snapshot(world.rows(), history_entries=world.rows("00000000~99999999"), repo=world.repo if repo else None)


@pytest.mark.parametrize("fetched", [False, True], ids=["daily", "full-fetch"])
@pytest.mark.parametrize("title", MOVES)
def test_a_revision_before_a_moved_one_does_not_become_current(tmp_path, monkeypatch, title, fetched):
    """The result must not depend on the number of the runs, or on a full fetch before each run (#239)."""
    plan, runs = MOVES[title]
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {}})
    world.publish_first_day()
    world.run()
    results = []
    for world.day, *_ in runs:
        if fetched:
            for _, _, serial, _ in world.revisions():
                if cache.get_detail(serial) is None:
                    cache.put_detail(serial, world.source(serial))
            full_fetch(world)
        world.calls.clear()
        published, waiting, documents, log = run_with_ledger(world)
        repeated = world.day in [day for day, *_ in results]
        results.append((world.day, published, documents, bool(log)))
        assert waiting == ""
        selection = snapshot.load_current_snapshot()
        records = [(entry["id"], entry["serial"]) for entry in selection["excluded"]]
        assert len(records) == len(set(records)) and not set(records) & selection["rules"].items()
        if repeated and not selection["supplemental"]:
            assert (results, world.calls) == (runs[:len(results)], [])
    assert results == runs


def test_a_full_fetch_between_the_move_and_the_end_of_the_new_rule(tmp_path, monkeypatch):
    """The full fetch accepts the move, but the document still has the old ID when the new ID ends (#239)."""
    world = World(tmp_path, monkeypatch, {"규정": MOVES["새 아이디가 빠짐"][0], "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day = 2
    full_fetch(world)
    record = {"id": world.identity("규정", A), "serial": world.serials["규정", "b"], "reason": "live_detail_identity_reassigned",
              "live_id": world.identity("규정", rev("C"))}
    assert snapshot.load_current_snapshot()["excluded"] == [record]
    for world.day, commit in ((3, True), (3, False), (4, False)):
        *result, log = run_with_ledger(world)
        assert (world.day, *result, bool(log)) == (world.day, "", "", "", commit)
        assert record in snapshot.load_current_snapshot()["excluded"]


@pytest.mark.parametrize("repo", [True, False], ids=["with-repo", "without-repo"])
def test_a_document_before_a_moved_one_stays_current(tmp_path, monkeypatch, repo):
    """Only full fetches saw the later revision under the old ID. The tree still has the earlier document (#239)."""
    old = rev(day=-30, state="past", wrong="live")
    plan = {0: dict(a=rev(day=-30)), 1: dict(a=old, b=rev(day=1)), 2: dict(a=old, b=rev("C", day=1))}
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {}})
    world.publish_first_day()
    world.run()
    world.day, serial = 1, world.serials["규정", "b"]
    cache.put_detail(serial, world.source(serial))
    full_fetch(world, repo)
    world.day = 2
    full_fetch(world, repo)
    assert [entry["serial"] for entry in snapshot.load_current_snapshot()["excluded"]] == [serial]
    assert run_with_ledger(world)[:3] == ("b", "", "ab")
    assert snapshot.load_current_snapshot()["excluded"] == []
    for world.day in (2, 3):
        assert run_with_ledger(world) == ("", "", "ab", "")


@pytest.mark.parametrize("wrong", ["two", "status"])
def test_an_unclear_detail_before_a_moved_revision_stops_the_update(tmp_path, monkeypatch, wrong):
    """The record of the move must not publish a detail that no other step can use (#239)."""
    plan, _ = MOVES["게시하지 않은 앞 판"]
    world = World(tmp_path, monkeypatch, {"규정": plan | {3: plan[3] | dict(a=rev(day=0, state="past", wrong=wrong))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    world.day, head = 3, git(world.repo, "rev-parse", "HEAD")
    with pytest.raises(RebuildRequired, match="Invalid source detail"):
        world.run()
    assert git(world.repo, "rev-parse", "HEAD") == head


def test_the_record_of_the_move_ends_with_a_new_revision_of_the_old_rule(tmp_path, monkeypatch):
    """The old rule gets usual updates after the move. Each one publishes its revision and requests only that detail (#239)."""
    first, last = dict(a=LEFT, b=rev("C", day=1), c=rev(day=3)), dict(a=LEFT, b=rev("C", day=1), c=rev(day=3, state="past"), r=rev(day=4))
    world = World(tmp_path, monkeypatch, {"규정": MOVE | {3: first, 4: last}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    moved = lambda: [entry["serial"] for entry in snapshot.load_current_snapshot()["excluded"]]
    assert moved() == [world.serials["규정", "b"]]
    for world.day, key in ((3, "c"), (4, "r")):
        world.calls.clear()
        assert run_with_ledger(world)[:3] == (key, "", "b" + key)
        assert (world.calls, moved()) == ([world.serials["규정", key]], [])
        assert run_with_ledger(world) == ("", "", "b" + key, "")


def test_a_full_fetch_logs_an_earlier_revision_outside_the_window(tmp_path, monkeypatch, caplog):
    """The daily update does not publish it, as each other past revision that only the full fetch finds (#239)."""
    old = rev(day=-30, state="past", wrong="live")
    plan = {0: dict(b=rev(day=0)), 2: dict(b=rev("C", day=0)), 3: dict(b=rev("C", day=0), a=old)}
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    world.day, serial = 3, world.serials["규정", "a"]
    cache.put_detail(serial, world.source(serial))
    full_fetch(world)
    assert f"{serial} does not become current: the source moved the later revision {world.serials['규정', 'b']}" in caplog.text
    for world.day in (3, 4):
        assert run_with_ledger(world) == ("", "", "b", "")


def test_a_hold_of_the_new_rule_keeps_the_record_of_the_move(tmp_path, monkeypatch):
    held = dict(a=LEFT, b=rev("C", day=1, state="past"), c=rev("C", day=3, wrong="owner"))
    world = World(tmp_path, monkeypatch, {"규정": MOVE | {3: held, 5: held | dict(c=rev("C", day=3))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    documents = world.documents()
    assert documents.keys() == {world.serials["규정", "b"], world.serials["기준", "a"]}
    for world.day in (3, 3, 4):
        assert world.run() == [] and world.held().keys() == {"규정"}
        assert world.documents() == documents
    world.day = 5
    assert run_with_ledger(world)[:3] == ("c", "", "c")
    assert run_with_ledger(world) == ("", "", "c", "")


def test_the_record_of_a_move_does_not_accept_a_later_revision(tmp_path, monkeypatch):
    """The detail of a later revision says Y before its effective date. The record of the move does not explain it."""
    later = rev(day=3, effective=9, state="past", wrong="live")
    world = World(tmp_path, monkeypatch, {"규정": MOVE | {3: MOVE[2] | dict(c=later)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    world.day, documents = 3, world.documents()
    assert world.run() == [] and world.held().keys() == {"규정"}
    assert world.documents() == documents
    assert [entry["serial"] for entry in snapshot.load_current_snapshot()["excluded"]] == [world.serials["규정", "b"]]


def test_a_released_revision_waits_after_a_published_repeal(tmp_path, monkeypatch):
    before = dict(a=PAST, r=repealed(0))
    world = World(tmp_path, monkeypatch, {"규정": {0: before, 1: dict(before, b=rev(day=1, wrong="owner")), 2: dict(before, b=EARLY)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    assert world.held().keys() == {"규정"}
    for world.day in (2, 2, 3):
        assert run_with_ledger(world) == ("", "b", "", "")
    assert not world.held()


@pytest.mark.parametrize("ended", [False, True], ids=["document", "repeal"])
def test_a_waiting_revision_that_gets_another_id_does_not_stop_the_update(tmp_path, monkeypatch, caplog, ended):
    """The ledger refuses the new ID. The other rule ID has a newer document, or a newer repeal (#239)."""
    other = rev("C", day=0, name="{} 둘", state="past" if ended else "current")
    later = dict(c=other, r=repealed(1), **(dict(a=repealed(1, "C")) if ended else {}))
    plan = {0: dict(c=rev("C", day=0, name="{} 둘")), 1: later, 2: dict(later, b=EARLY), 3: dict(later, b=rev("C", day=-1, state="past"))}
    world = World(tmp_path, monkeypatch, {"규정": plan, "기준": {3: dict(a=PAST, b=rev(day=3))}})
    world.publish_first_day()
    world.run()
    current = "" if ended else "c"
    for world.day, published in ((1, "ar" if ended else "r"), (2, ""), (3, ""), (3, "")):
        *result, _ = run_with_ledger(world)
        assert (world.day, *result) == (world.day, published, "b" if world.day > 1 else "", current)
    record = pending(world.repo)["admrules:" + world.serials["규정", "b"]]
    assert record["metadata"]["행정규칙ID"] == world.identity("규정", A)
    assert "the source changed its ID" in caplog.text and world.serials["기준", "b"] in world.documents()


def test_the_same_disagreement_again_stops_the_update(tmp_path, monkeypatch):
    """A hold must change the next decision. If it does not, the update must not repeat it."""
    world = World(tmp_path, monkeypatch, {"규정": {}, "기준": {}})
    world.publish_first_day()

    def check(*args):
        raise Hold("no decision", {world.identity("규정", A)}, {world.serials["규정", "a"]}, retry=False)

    monkeypatch.setattr(update, "check_publishable", check)
    with pytest.raises(RebuildRequired, match="The update cannot hold a rule: no decision"):
        world.run()


@pytest.mark.parametrize("title", STOPS)
def test_stop_changes_nothing_and_the_next_run_continues(tmp_path, monkeypatch, title):
    change, reason, recovered, after, *first = STOPS[title]
    plan = {1: change, 2: recovered} | dict(enumerate(first))
    world = World(tmp_path, monkeypatch, {title: plan, "기준": {}})
    world.publish_first_day()
    world.run()
    world.day = 1
    if title == "무결과인데 연혁 목록에 있음":
        world.history = [source_row(world.serials[title, "a"])]
    before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR), contents(world.repo)
    for _ in range(2):
        with pytest.raises((RebuildRequired, NoResultError, SourceChanged), match=reason):
            world.run()
        assert git(world.repo, "rev-parse", "HEAD") == before[0]
        assert contents(cache.CACHE_DIR) == before[1]
        assert {path: value for path, value in contents(world.repo).items() if not path.startswith(".git/")} == {
            path: value for path, value in before[2].items() if not path.startswith(".git/")}
    if title == "새 판의 발령일을 모름":
        ledger_path(world.repo).unlink()  # The import wrote the revision to the ledger before the last check stopped the run.
    world.day, world.history = 2, []
    world.run()
    documents = {serial: path for serial, (path, _) in world.documents().items()}
    assert documents == {**{world.serials[title, key]: path.format(title) for key, path in after.items()},
                         world.serials["기준", "a"]: PATH.format("기준")}
    assert world.run() == []


@pytest.mark.parametrize("state, cached", [("hidden", ()), ("past", ()), ("past", ("하나", "둘", "셋")), ("past", ("하나",)), (None, ())])
def test_incomplete_current_list_stops_before_the_detail_requests(tmp_path, monkeypatch, state, cached):
    """Three rules leave the list on one day. The limit counts neither a known absence nor a repeal."""
    left = {1: dict(a=rev(state=state)) if state else {}}
    plans = {"기준": {}, "하나": left, "둘": left, "셋": left, "폐지": {1: dict(a=PAST, r=repealed(1))}}
    world = World(tmp_path, monkeypatch, plans)
    world.publish_first_day()
    world.run()
    world.day = 1
    for title in cached:  # An earlier run received the status N while the list still had the rule.
        cache.put_detail(world.serials[title, "a"], world.source(world.serials[title, "a"]))
    before = git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 3)
    with pytest.raises(RuntimeError, match="left the current list: count=3 limit=3"):
        world.run()
    assert set(world.calls) <= {world.serials["폐지", "r"]}  # The new repeal is in the list of the window.
    assert (git(world.repo, "rev-parse", "HEAD"), contents(cache.CACHE_DIR)) == before
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 4)
    world.run()
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    assert world.run() == []


def test_limit_does_not_count_a_known_absence_again(tmp_path, monkeypatch):
    """Day 1 confirms that the rule stays although the list omits it. Day 2 receives the status N."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=rev(state="hidden")), 2: dict(a=PAST)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day = 2
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    assert [subject for subject, _, _ in world.run()] == [TREE]
    assert world.documents().keys() == {world.serials["기준", "a"]}


def test_limit_counts_a_rule_with_another_revision_without_a_detail(tmp_path, monkeypatch):
    """Day 2 has no detail for revision b, and the list has revision a again. Day 3 omits the rule for the first time."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=PAST, b=rev(day=1)), 2: dict(a=A), 3: dict(a=PAST)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1, 2):
        world.run()
    world.day = 3
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    with pytest.raises(RuntimeError, match="left the current list: count=1 limit=1"):
        world.run()
    assert world.calls == []


def test_limit_counts_a_rule_with_an_older_repeal(tmp_path, monkeypatch):
    """The rule came back after a published repeal. That repeal does not explain the absence of the newer revision."""
    old = repealed(-2)
    world = World(tmp_path, monkeypatch, {"규정": {0: dict(a=rev(day=-1), r=old), 1: dict(a=rev(day=-1, state="past"), r=old)}, "기준": {}})
    world.publish_first_day()
    assert world.run() == [] and len(world.documents()) == 2
    world.day = 1
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    with pytest.raises(RuntimeError, match="left the current list: count=1 limit=1"):
        world.run()
    assert world.calls == []


def test_limit_does_not_count_an_old_repeal_that_is_now_in_force(tmp_path, monkeypatch):
    """The list of the window no longer has the repeal, but history has it."""
    old = repealed(-20, effective=1)
    world = World(tmp_path, monkeypatch, {"규정": {0: dict(a=A, r=old), 1: dict(a=PAST, r=old)}, "기준": {}})
    world.publish_first_day()
    world.run()
    assert len(world.documents()) == 2
    world.day = 1
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    assert [subject for subject, _, _ in world.run()] == [TREE]
    assert world.documents().keys() == {world.serials["기준", "a"]}


@pytest.mark.parametrize("later", [repealed(1, effective=5), rev(day=1, effective=3, state="lost", repeal=True)], ids=["postponed", "lost"])
def test_unconfirmed_repeal_does_not_remove_a_current_document(tmp_path, monkeypatch, later):
    """The cached detail of the published repeal still has the first effective date."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=A, r=repealed(1, effective=3)), 2: dict(a=A, r=later),
                                                 3: dict(a=rev(state="hidden"), r=later), 5: dict(a=PAST, r=later)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day = 2
    assert world.run() == []
    world.day = 3
    assert world.run() == [] and "current identity set differs" in world.held()["규정"]["reason"]
    world.day = 5
    assert [subject for subject, _, _ in world.run()] == [TREE]
    assert world.documents().keys() == {world.serials["기준", "a"]}


@pytest.mark.parametrize("state", ["past", "hidden"])
@pytest.mark.parametrize("first, later", [(2, 5), (5, 2)], ids=["postponed", "advanced"])
def test_limit_and_removal_use_the_new_date_of_a_repeal(tmp_path, monkeypatch, state, first, later):
    """The list and the detail have the new date on the day that the rule leaves the list."""
    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=A, r=repealed(1, effective=first)),
                                                 2: dict(a=rev(state=state), r=repealed(1, effective=later))}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day = 2
    monkeypatch.setattr(snapshot, "ABSENT_RULE_LIMIT", 1)
    if later == 2:
        assert [subject for subject, _, _ in world.run()] == [TREE]
        assert world.documents().keys() == {world.serials["기준", "a"]}
        assert world.calls == [world.serials["규정", "r"]]
    else:
        with pytest.raises(RuntimeError, match="left the current list: count=1 limit=1"):
            world.run()
        assert world.calls == []


def test_rule_does_not_come_back_without_its_published_body(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch, {"규정": {1: {}, 2: dict(a=rev(body=False)), 3: dict(a=A)}, "기준": {}})
    world.publish_first_day()
    for world.day in (0, 1):
        world.run()
    world.day, head = 2, git(world.repo, "rev-parse", "HEAD")
    with pytest.raises(RebuildRequired, match="Current admrule body regression"):
        world.run()
    assert git(world.repo, "rev-parse", "HEAD") == head
    world.day = 3
    world.run()
    assert world.documents()[world.serials["규정", "a"]][0] == PATH.format("규정")


def test_one_run_uses_one_response(tmp_path, monkeypatch):
    """The source changes its body for each request. The selection and the correction use the same response."""
    title = "정정"
    world = World(tmp_path, monkeypatch, {title: {1: dict(a=rev(name="{} 뒤"))}})
    world.publish_first_day()
    world.run()
    world.day, answers = 1, []

    def request(url, params):
        answers.append(world.source(params["ID"]).replace("본문 ".encode(), f"본문 {len(answers)}번째 ".encode()))
        return SimpleNamespace(content=answers[-1])

    monkeypatch.setattr(api_client, "_request", request)
    assert [subject for subject, _, _ in world.run()] == [TREE]
    serial = world.serials[title, "a"]
    assert len(answers) == 1 and cache.get_detail(serial) == answers[0]
    assert world.documents() == {serial: (PATH.format(title) + " 뒤", xml_to_markdown(answers[0]).encode())}


@pytest.mark.parametrize("first", [True, False])
def test_only_the_first_handoff_compares_the_past_revisions(tmp_path, monkeypatch, first):
    """The source changed a past revision after its publication."""
    from core import compiler_handoff

    world = World(tmp_path, monkeypatch, {"규정": {0: dict(a=PAST, b=rev(day=0))}})
    world.publish_first_day()
    serial = world.serials["규정", "a"]
    cache.put_detail(serial, world.source(serial).replace("본문 ".encode(), "다른 본문 ".encode()))
    monkeypatch.setattr(compiler_handoff, "require_compiler_handoff", lambda *args, **kwargs: first)
    if first:
        with pytest.raises(RebuildRequired, match="original publication"):
            world.run()
    else:
        assert world.run() == []


def test_the_first_handoff_allows_a_held_rule(tmp_path, monkeypatch):
    from core import compiler_handoff

    world = World(tmp_path, monkeypatch, {"규정": {1: dict(a=rev("C", name=NEW))}, "기준": {1: dict(a=PAST, b=rev(day=1))}})
    world.publish_first_day()
    world.day = 1
    monkeypatch.setattr(compiler_handoff, "require_compiler_handoff", lambda *args, **kwargs: True)
    assert [serial for _, serial, _ in world.run()] == [world.serials["기준", "b"]]
    assert set(world.held()) == {"규정"}


def test_attachment_preparation_skips_published_past_revisions(tmp_path, monkeypatch):
    from core.attachments import PreparationOptions

    title = "규정"
    world = World(tmp_path, monkeypatch, {title: {1: dict(a=PAST, b=rev(day=1)),
                                                 2: dict(a=PAST, b=rev(day=1, state="past"), c=rev(day=2))},
                                         "보류": {1: dict(a=A, r=repealed(1))}})
    world.publish_first_day()
    prepared = []

    def prepare(corpus, serials, options):
        prepared.append(serials)
        return Counter()

    monkeypatch.setattr(update, "configure_preparation_rendering", lambda: None)
    monkeypatch.setattr(update, "prepare_attachments", prepare)
    for world.day in (1, 2):
        update.run(repo=world.repo, workers=1, commit=True, attachment_preparation=PreparationOptions())
    # The list of day 2 still has revision b, but history already has its body.
    # The new repeal of the held rule is not prepared.
    held = world.serials["보류", "a"]
    assert prepared == [[world.serials[title, "b"], held], [world.serials[title, "c"], held]]
