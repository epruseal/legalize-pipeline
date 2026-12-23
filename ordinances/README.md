# ordinances

자치법규 수집 파이프라인 (`target=ordin`).

## 파일 구성

- `api_client.py` — `ordin` API 래퍼. `search_ordinances(nw=...)` 로 현행/연혁 검색 지원.
- `cache.py` — detail XML 캐시 (`.cache/ordinance/<MST>.xml`).
- `checkpoint.py` — 페이지·상세 진행 체크포인트(`.cache/.ordinance-checkpoint.json`).
- `fetch_cache.py`: 기본 현행 목록(`nw=1`) 수집과 명시적 `--history` 연혁 목록(`nw=2`) 수집을 제공합니다.
- `source_errors.py`: 전체 연혁 수집에서 반복된 CDATA 오류를 검증합니다. 보류한 판본은 `.cache/ordinance/unresolved_history.json`에 적고 다음 수집에서 다시 조회합니다.
- `failures.py` — 조회 실패 레코드 JSONL 기록 (`.cache/ordinance_failures.jsonl`).
- `converter.py` — XML → Markdown/frontmatter 변환.
- `byls_metadata.py` — 별표·별지 첨부파일 메타데이터 헬퍼.
- `validate.py` — frontmatter·바이너리 불포함 불변 검증.

## 수집 방식

### 최초 전체 수집 (연혁 포함)

```bash
cd legalize-pipeline
LAW_OC=<api_key> python -m ordinances.fetch_cache --history --skip-quota-check --workers 40
```

기본 수집은 `nw=1` 현행 목록을 사용합니다. `--history`를 명시하면 `nw=2` 연혁 목록을 수집하며 MST(`자치법규일련번호`)로 중복을 제거합니다.

전체 연혁 수집에서 원천의 CDATA 오류가 반복되면 게시 이력과 대조합니다. 이때 `ordinance-kr`의 전체 이력(shallow가 아닌 저장소)이 필요합니다. 경로는 `--published-repo`로 주고, 기본값은 `ORDINANCE_KR_REPO`입니다. 저장소가 없으면 그 오류는 보류되지 않고 수집이 실패합니다.

수집기는 무필터 전체 연혁 목록만 저장합니다. 저장한 목록을 재사용하려면 `--history --skip-list`를 명시합니다. 기본 수집은 목록을 다시 조회합니다.

현행본만 수집하려면:

```bash
LAW_OC=<api_key> python -m ordinances.fetch_cache --skip-quota-check
```

### 증분 수집 (수동 실행)

정기 실행의 명령과 시각은 상위 `AGENTS.md`의 "정기 워크플로" 절에 있습니다.

```bash
LAW_OC=<api_key> python -m ordinances.update
```

`update.py`는 공포일자 범위로 신규 공포 건만 수집한다 (연혁 backfill 불필요).

목록 응답에 `totalCnt`가 없으면 오류로 멈춥니다. 받은 행이 가장 큰 `totalCnt`보다 적거나 일련번호가 없는 행이 있으면 모자란 목록입니다. 다음과 같이 처리한 뒤 비영 종료합니다(#212).

- **공포일자 검색이 모자라면** 받은 자치법규를 커밋합니다. 빠진 자치법규는 다음 실행이 다시 검색해 찾습니다. 그때 검색 기간 밖으로 밀려난 자치법규는 찾지 못합니다. 기간의 첫날에 공포된 자치법규가 그렇습니다.
- **이름별 연혁 검색이 모자라면** 그 자치법규만 커밋하지 않습니다. 최신판을 먼저 커밋하면 빠진 과거판을 나중에 넣을 수 없기 때문입니다. 로그의 `Hold ordinance ID=` 줄에 ID, 이름, 받은 수와 총계가 남습니다. 다음 실행이 다시 시도합니다.
- **한계:** 이미 게시된 자치법규는 검색 기간 안의 판만 고릅니다. 보류하는 동안 기간 밖으로 밀려난 판은 빠지며, 기간의 첫날에 공포된 판은 하루만 보류해도 그렇습니다. 보류가 기간(기본 14일) 내내 이어지면 그 자치법규를 더 찾지 않습니다. 모자란 목록으로 실패한 날에는 되도록 다음 정기 실행 전에 `--days`를 늘려 다시 실행합니다.
- GitHub의 정기 워크플로는 이 명령이 비영 종료하면 그날의 커밋을 push하지 않습니다.

`ordinances.fetch_cache`도 목록이 모자라면 받은 상세를 저장한 뒤 비영 종료합니다. `--limit`로 일찍 끝낸 목록은 해당하지 않습니다. 필터 없는 전체 연혁 목록(`--history`)이 모자라면 목록과 상세를 저장하지 않고 바로 멈춥니다.

판본의 커밋이 실패하면 그 판본의 파일과 index 항목을 처리 전으로 되돌립니다. 오류로 세고 다음 판본을 이어서 처리합니다. 같은 checkout에서 같은 명령을 다시 실행하면 실패한 판본을 게시합니다. 다만 같은 자치법규ID의 더 새 판본이 이미 게시됐으면 실패한 판본은 이력에서 빠집니다. 다시 선택되면 `Older revision` 오류로 알립니다. 작업 트리에서만 없어진 문서가 처리할 본문이나 폐지보다 새것이어도 같은 오류로 알립니다. 충돌이 남은 문서의 병합 단계와 `git add -N` 표시는 되돌리지 않습니다. 프로세스가 강제로 끝났으면 다음 실행이 `HEAD`에는 있고 작업 트리에는 없는 문서를 찾습니다. 그 문서는 같은 자치법규ID의 판본을 처리할 때만 `HEAD`에서 지우고, 처리하는 판본보다 새것이면 지우지 않습니다. 그 밖의 없어진 파일은 커밋하거나 되살리지 않습니다. `skip-worktree`나 `assume-unchanged`를 쓰는 checkout(sparse checkout 포함)은 지원하지 않습니다.

게시된 문서의 순서는 `공포일자원문`으로 비교하므로 1970년 이전 판본도 실제 날짜 순서를 지킵니다. `--commit`의 대상은 자기 Git 저장소의 최상위 폴더여야 합니다. 아니면 파일을 쓰기 전에 오류로 끝납니다. `--commit`으로 실행하기 전에 작업 트리의 문서를 `HEAD`와 맞춥니다. 커밋 없는 import도 이미 있는 문서의 경로를 예약하므로 이름이 같은 다른 자치법규ID의 문서를 덮지 않습니다. 그래서 문서가 많은 폴더에서는 시작할 때 문서를 모두 읽습니다. 다만 커밋 없는 import의 결과를 그대로 두고 실행하면 `HEAD`에 있던 다른 문서나 더 새 판본을 덮어쓸 수 있습니다.

재실행을 마치면 처리한 자치법규ID마다 `HEAD`의 문서는 하나 이하이고, 게시된 판본 중 가장 새것입니다. 같은 자치법규ID의 문서가 둘 이상인 저장소에서는 가장 새 문서와 순서를 비교하고, 새 판본의 커밋이 나머지 문서를 모두 지웁니다(#169). 새 판본이 오지 않은 자치법규ID의 문서는 그대로 남습니다. 이름이 같은 문서의 경로 접미사는 한 실행에 함께 들어온 판본에 따라 정해지므로, 한 번에 게시한 결과와 다를 수 있습니다. import할 문서를 직접 고쳤다면 먼저 커밋합니다. 게시에 성공하거나 프로세스가 강제로 끝나면 그 변경은 남지 않습니다.

### 자동 첨부 준비

`ordinances.update --prepare-attachments`는 상세 수신과 유보 판 제외 뒤 실제 import 대상의 첨부를 준비합니다. no-result는 준비와 import에서 제외합니다. 준비와 import는 historical 캐시를 우선하며 일련번호가 일치하는 legacy 캐시만 fallback으로 읽습니다. 첨부의 확정된 실패는 상태를 적고 게시하며, 일시 오류와 손상된 캐시는 게시를 차단합니다(루트 `README.md`의 자동 첨부 준비 절). 기존 `--attachments`는 렌더링 전용이며 기본값은 OFF입니다.

실패 재시도에는 `--retry-failed-attachments`를 명시합니다. 변환기와 timeout, 모의 시험 명령 및 미완료 운영 전환 절차는 루트 `README.md`의 자동 첨부 준비 절을 따릅니다.

### 별표와 별지 첨부 원문 (선택)

```bash
# 대상: --id(반복, 예: 123, history/456), --ids-file, --limit N, --all 중 하나
python -m ordinances.attachments fetch --limit 10
python -m ordinances.attachments convert --limit 10
python -m ordinances.attachments status --limit 10

# 변환 결과를 판 본문 끝 `## 첨부` 절에 덧붙여 빌드
python -m ordinances.rebuild --repo <새 저장소> --commit --attachments
python -m ordinances.update --attachments
```

첨부 링크는 `별표단위`의 `별표첨부파일명`에서 읽습니다. 원문 오류(`원문오류`)가 있는 판에도 같은 절을 덧붙입니다.
한 저장소는 처음 빌드한 모드를 계속 씁니다. update는 이미 게시한 판을 다시 렌더링하지 않으므로 게시 뒤 수집과 변환 결과는 rebuild에서 반영됩니다.
캐시 배치, kordoc 설치, 저장소 모드 불변식은 상위 [README](../README.md#5-별표와-별지-첨부-원문-선택)를 참조하세요.

## 지자체 명칭 정규화

`jurisdictions.py`의 `GWANGYEOK` 집합이 광역 단위 목록이고, `split_jurisdiction()`이
`지자체기관명`을 `(광역, 기초)`로 쪼갠다. 목록에 없는 광역 명칭은
`UnknownJurisdiction`으로 실패하며 해당 자치법규는 수집에서 탈락한다.

행정구역 개편이 있으면 두 가지를 함께 반영해야 한다.

- **신설 광역**: `GWANGYEOK`에 추가한다. 예) 전남·광주 통합으로 신설된
  `전남광주통합특별시`. 누락 시 해당 지자체 전체가 탈락한다 — 2026-07-22 수집에서
  3,704건이 이 원인으로 빠졌다.
- **개편 전 표기**: law.go.kr은 개편 전 발령기관을 `(구)전라남도`처럼 표기한다.
  `_normalize()`가 선두 `(구)` 접두를 떼고 옛 명칭으로 해석한다.

`compiler`의 `ordinances/src/main.rs`에도 동일한 목록과 `(구)` 규칙이 있다.
**두 구현이 어긋나면 같은 자치법규가 서로 다른 정본 경로에 놓이므로 반드시 함께 고친다.**

파싱 실패는 fetch 단계가 아니라 경로 계산 단계에서 나므로 원본 XML은
`.cache/ordinance`에 남는다. 따라서 목록을 고친 뒤에는 API 재조회 없이
`import_from_cache(msts=[...], skip_dedup=True)`로 회수할 수 있다.

## 알려진 제한

law.go.kr nw=2 검색 인덱스에 존재하지만 detail 조회가 불가능한 레코드가 일부 있다.

- **404** — 법령정보센터에서 삭제된 레코드. 재시도해도 복구 불가.
- **500** — 서버 일시 오류. 재시도 시 일부 복구 가능.

2026-06-16 기준 전체 864,510건 중 165건(0.02%)이 이에 해당한다. 해당 MST는 캐시되지 않으며
컴파일 대상에서 자동 제외된다. 일시 오류(500) 건은 다음 수집 시 재시도하면 해소될 수 있다.
