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

from admrules import api_client, cache, fetch_cache, snapshot, update
from admrules.api_client import SourceChanged
from admrules.converter import xml_to_markdown
from admrules.fetch_cache import NoResultError
from admrules.import_admrules import import_from_cache
from admrules.snapshot import RebuildRequired
from core import publication
from core.recovery import pending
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

    ``wrong`` is a defect in the detail: a second rule ID, an unknown status, or two statuses.
    The states are: current (listed, Y), past (not listed, N), hidden (not listed, Y), stale (listed, N),
    lost (not current, and in the history list without a detail).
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
        monkeypatch.setattr(cache, "CACHE_DIR", tmp_path / "cache")
        monkeypatch.setattr(update, "fetch_all_current", self.rows)
        monkeypatch.setattr(update, "listed_history", lambda serials, issued: list(self.history))
        monkeypatch.setattr(api_client, "_request", self.request)
        self.repo = tmp_path / "repo"
        init_repo(self.repo)

    def revisions(self):
        for title, plan in self.plans.items():
            for key, item in plan[max(day for day in plan if day <= self.day)].items():
                yield title, key, self.serials[title, key], item

    def identity(self, title, item):
        return str(5000 + 10 * list(self.plans).index(title) + "ACD".index(item.id))

    def source(self, serial) -> bytes:
        title, _, _, item = next(entry for entry in self.revisions() if entry[2] == serial)
        kind = dict(amendment="폐지", code="200404") if item.repeal else {}
        raw = detail(serial, name=item.name.format(title), issue=item.issue, effective=item.effective,
                     status="Y" if item.state in ("current", "hidden") else "N", **kind).decode()
        if not item.body:
            raw = re.sub("<조문내용>.*?</조문내용>", "", raw)
        if item.wrong == "id":
            raw = raw.replace("</조문내용>", "</조문내용><행정규칙ID>9999</행정규칙ID>")
        if item.wrong == "status":
            raw = re.sub("(<현행여부>).", r"\1?", raw)
        if item.wrong == "two":
            raw = raw.replace("</현행여부>", "</현행여부><현행여부>Y</현행여부>")
        return (raw.replace(">123<", f">{self.identity(title, item)}<").replace("<소관부처명>금융감독원", f"<소관부처명>{item.org}")
                .replace("<발령일자>", "<발령번호>제1호</발령번호><소관부처코드>1160100</소관부처코드><발령일자>")
                .replace("</AdmRulService>", "<별표><별표번호>1</별표번호><별표구분>서식</별표구분>"
                         f"<별표제목>서식 {item.file}</별표제목><별표서식파일링크>/LSW/flDownload.do?flSeq={len(item.file)}{serial}"
                         "</별표서식파일링크></별표></AdmRulService>")).encode()

    def request(self, url, params):
        self.calls.append(params["ID"])
        found = any(serial == params["ID"] and item.state != "lost" for _, _, serial, item in self.revisions())
        return SimpleNamespace(content=self.source(params["ID"]) if found else NO_RESULT)

    def rows(self, date_range=None, **kwargs):
        start, end = date_range.split("~") if date_range else ("", "")
        return [source_row(serial, 행정규칙ID=self.identity(title, item), 행정규칙명=item.name.format(title), 발령번호="제1호",
                           발령일자=item.issue, 시행일자=item.effective, 제개정구분명="폐지" if item.repeal else "제정",
                           제개정구분코드="200404" if item.repeal else "200401",
                           현행연혁구분="현행" if item.state in ("current", "stale") else "연혁")
                for title, _, serial, item in self.revisions()
                if (item.state != "hidden" and start <= item.issue <= end if date_range else item.state in ("current", "stale"))]

    def publish_first_day(self):
        serials = [serial for _, _, serial, _ in self.revisions()]
        for serial in serials:
            cache.put_detail(serial, self.source(serial))
        assert import_from_cache(self.repo, commit=True)["committed"] == len(serials)

    def run(self):
        """Run once with the evidence read again from Git. Return the commits as (subject, serial, paths)."""
        publication._SESSION_RECORDS.clear()
        self.calls.clear()
        head = git(self.repo, "rev-parse", "HEAD")
        update.run(repo=self.repo, workers=1, commit=True)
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


# Case: the revisions of day 1, the reason of the stop, the revisions that end it, and the documents after it.
STOPS = {
    "아이디와 이름이 함께 바뀜": (dict(a=rev("C", name="{} 새 이름")), "published serial identity changed", dict(a=A), dict(a=PATH)),
    "폐지한 규칙이 돌아옴": (dict(a=PAST, r=repealed(0)), "the current list has a rule with a published repeal", dict(a=PAST, r=repealed(0)), {}),
    "시행 전 폐지와 상세 Y": (dict(a=rev(state="hidden"), r=repealed(1, effective=2)), "current identity set differs",
                     dict(a=PAST, r=repealed(1, effective=2)), {}),
    "다른 아이디의 폐지": (dict(a=rev("C", state="past", repeal=True)), "identity mismatch", dict(a=A), dict(a=PATH)),
    "선택되지 않은 아이디로 옮김": (dict(a=rev("C", state="past")), "identity mismatch", dict(a=A), dict(a=PATH)),
    "새 폐지와 상세 Y": (dict(a=A, r=repealed(1)), "the current list has a rule with a published repeal", dict(a=PAST, r=repealed(1)), {}),
    "빠진 판의 상세에 아이디가 둘": (dict(a=rev(state="past", wrong="id")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "보충할 판의 상세에 아이디가 둘": (dict(a=rev(state="hidden", wrong="id")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "빠진 판의 상세에 상태가 둘": (dict(a=rev(state="past", wrong="two")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "정정할 상세의 상태를 모름": (dict(a=rev(name="{} 정정", wrong="status")), "Invalid source detail", dict(a=A), dict(a=PATH)),
    "게시한 판의 상세가 폐지로 바뀜": (dict(a=rev(state="past", repeal=True)), "current identity set differs", dict(a=A), dict(a=PATH)),
    "새 판은 비현행이고 문서의 판은 현행": (dict(a=rev(state="hidden"), b=rev(day=1, state="past")), "current identity set differs",
                          dict(a=PAST, b=rev(day=1)), dict(b=PATH)),
    "무결과인데 연혁 목록에 있음": ({}, "Missing live details", dict(a=A), dict(a=PATH)),
}


@pytest.mark.parametrize("first, change", [
    ({}, dict(name="{} 새 이름")), ({}, dict(day=-1)), ({}, dict(number=("제1호", "제2호"))), ({}, dict(code=("1160100", "1160101"))),
    (dict(b=repealed(0, "C")), {})])
def test_a_smaller_serial_of_another_issue_stops(tmp_path, monkeypatch, first, change):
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
    head = git(world.repo, "rev-parse", "HEAD")
    with pytest.raises((RebuildRequired, SourceChanged), match="original publication is absent|revision conflict|published serial identity changed"):
        world.run()
    assert git(world.repo, "rev-parse", "HEAD") == head


def contents(folder):
    return {str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in folder.rglob("*") if path.is_file() and "source-evidence" not in path.parts}


@pytest.mark.parametrize("title", STOPS)
def test_stop_changes_nothing_and_the_next_run_continues(tmp_path, monkeypatch, title):
    change, reason, recovered, after = STOPS[title]
    plan = {1: change, 2: recovered}
    if title == "폐지한 규칙이 돌아옴":
        plan = {0: change, 1: dict(a=A, r=repealed(0)), 2: recovered}
    world = World(tmp_path, monkeypatch, {title: plan, "기준": {}})
    if title == "폐지한 규칙이 돌아옴":
        world.plans[title][0] = dict(a=A)
        world.publish_first_day()
        world.plans[title][0] = change
    else:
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
    world.day, head = 3, git(world.repo, "rev-parse", "HEAD")
    with pytest.raises(RebuildRequired, match="current identity set differs"):
        world.run()
    assert git(world.repo, "rev-parse", "HEAD") == head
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


def test_attachment_preparation_skips_published_past_revisions(tmp_path, monkeypatch):
    from core.attachments import PreparationOptions

    title = "규정"
    world = World(tmp_path, monkeypatch, {title: {1: dict(a=PAST, b=rev(day=1)),
                                                 2: dict(a=PAST, b=rev(day=1, state="past"), c=rev(day=2))}})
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
    assert prepared == [[world.serials[title, "b"]], [world.serials[title, "c"]]]
