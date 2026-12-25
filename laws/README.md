# laws — 법령 데이터 파이프라인

국가법령정보센터 OpenAPI에서 한국 법령 데이터를 수집하여 Markdown으로 변환하고 Git으로 관리하는 파이프라인입니다.

## 모듈

| 모듈 | 설명 |
|------|------|
| `config.py` | 법령 전용 설정 및 경로 (KR_DIR, CHILD_SUFFIXES 등) |
| `api_client.py` | law.go.kr OpenAPI 래퍼 (search, detail, history) |
| `cache.py` | 파일 기반 캐시 관리 (detail XML, history JSON) |
| `checkpoint.py` | 처리 상태 추적 (processed_msts, last_update) |
| `converter.py` | XML → Markdown + YAML frontmatter 변환 |
| `git_engine.py` | Git 커밋 (공포일자 기반 날짜 설정) |
| `fetch_cache.py` | API → 캐시 병렬 수집 |
| `import_laws.py` | 전체 법령 import (API/캐시/CSV 모드) |
| `audit_cache_vs_repo.py` | 캐시와 결과 저장소의 본문 누락/경로 drift 감사 |
| `update.py` | 증분 업데이트 (최근 N일) |
| `current_list.py` | 현행 목록과 게시 이력 비교 (`update.py`가 사용) |
| `holds.py` | 앞 판을 받지 못한 법령의 뒤 판 보류 (`update.py`와 `audit_*` 두 점검이 사용) |
| `rebuild.py` | Git 히스토리 재구성 (시간순 커밋) |
| `generate_metadata.py` | metadata.json, stats.json 생성 |
| `validate.py` | 유효성 검증 (frontmatter, Unicode, 정합성) |

## compiler 인수와 빈 본문 재개

명시 인수에는 `--compiler-manifest <파일> --compiler-attachments off`를 사용합니다. 첨부 ON 기준본은 `--compiler-attachments on --attachments`로 같은 렌더 모드를 유지합니다. 지원 모드와 sidecar 및 HEAD 수명 계약은 루트 README의 compiler 기준본 인수 절을 따릅니다.

빈 새판이 기존 Git 정상판과 같은 경로를 쓰더라도 정상판과 index를 격리하지 않습니다. HEAD와 작업 본문이 다르거나 읽기가 실패하면 게시판으로 추정하지 않고 거부합니다. Git 밖 stale 파일은 기존 격리 계약을 유지합니다. 빈 XML 캐시가 남으면 같은 clone과 cache의 재실행은 계속 실패합니다. 검증한 정상 XML로 해당 MST 캐시를 교정한 뒤 재실행합니다. 자동 캐시 무효화와 재수신은 하지 않습니다.

## 누락 이력 복구 대기

update와 API/캐시/CSV import는 게시판보다 과거인 후보를 덮어쓰지 않습니다. 과거 후보는 출력 저장소 옆의 `.{저장소명}.recovery-pending.json`에 원자적으로 보존하고 최신 후보를 계속 처리합니다. 과거 후보는 processed 또는 api_error로 기록하지 않습니다. 대기가 남으면 최종 실행은 비영 종료합니다. cursor가 전진하거나 다음 검색에 후보가 없어도 대기는 유지됩니다. 원장 저장 실패는 즉시 실행을 차단합니다.

원장은 성공 checkpoint가 아닙니다. 대기 해소에는 별도 저장소에서 본문 이력을 복구하고 검증하는 절차가 필요합니다. update는 원장을 자동 삭제하지 않습니다. 실제 복구와 운영 전환은 별도 승인 대상입니다. 최초 누락 시점의 입력 목록이 없어 최초 원인은 확정하지 않았습니다.

Python rebuild는 history MST와 detail MST의 합집합을 기존 순서로 정렬합니다. 캐시가 없는 history 판은 복구 성공으로 간주하지 않습니다.

## 자동 첨부 준비

`laws.update --prepare-attachments`는 상세 확보, 필터와 과거판 검사 뒤 MST의 첨부를 준비하고 렌더링합니다. 기존 `--attachments`는 렌더링 전용입니다. 기본값은 OFF입니다. `--dry-run`은 첨부를 쓰지 않습니다. 첨부의 확정된 실패는 상태를 적고 게시합니다. 일시 오류가 있는 판과 그 뒤의 판은 게시하거나 성공 checkpoint에 기록하지 않습니다(루트 `README.md`의 자동 첨부 준비 절). 이전에 커밋한 판은 유지합니다.

실패 재시도에는 `--retry-failed-attachments`를 명시합니다. 변환기와 timeout, 모의 시험 명령 및 미완료 운영 전환 절차는 루트 `README.md`의 자동 첨부 준비 절을 따릅니다.

## CLI 사용법

모든 명령은 `python -m laws.*` 형식으로 실행합니다.

`laws.import_laws`, `laws.update`, `laws.rebuild`와 `laws.migrate_ministry_paths --execute`의 대상(`LEGALIZE_KR_REPO`)은 자기 Git 저장소의 최상위 폴더여야 합니다. 아니면 원천에 요청하거나 파일을 쓰기 전에 오류로 끝납니다(#168). `--dry-run`은 확인하지 않습니다.

### 전체 import (최초 실행)

```bash
# 모든 법령
python -m laws.import_laws

# 특정 법령 유형만 (예: 법률)
python -m laws.import_laws --law-type 법률

# 미리보기
python -m laws.import_laws --limit 10 --dry-run

# CSV 파일에서 import (API 키 없이)
python -m laws.import_laws --csv /path/to/법령검색목록.csv
```

### API → 캐시 수집

```bash
# 모든 현행 법령 + 명시 seed 법령의 상세 XML + 개정 이력 캐시
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt

# 워커 수 조절
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt --workers 10

# 테스트용 (10건만)
python -m laws.fetch_cache --limit 10

# 개정 이력 건너뛰기
python -m laws.fetch_cache --skip-history
```

`--refresh-history`는 새 응답을 MST 기준으로 기존 캐시와 병합하므로, 상류가
일시적으로 생략한 기존 이력을 삭제하지 않습니다. 전체 법령명 조회가 비면
표기 정규화 또는 짧은 식별 질의로 재조회하되, 결과 행은 원래 전체 법령명과
일치하는 경우만 저장합니다.

현행 목록이 비었거나 모자라면(받은 행이 `totalCnt`보다 적거나 일련번호가 없는 행이 있으면) 받은 법령의
이력과 상세를 저장한 뒤 비영 종료합니다. API에서 바로 가져오는 `laws.import_laws`는 이때 아무것도 가져오지
않고 멈춥니다. 일부만 가져오면 빠진 법령이 공포일 순서 밖에 커밋되기 때문입니다(#212).

### 캐시에서 import (오프라인)

```bash
# 캐시된 XML에서 Markdown 변환 (API 호출 없음)
python -m laws.import_laws --from-cache

# 미리보기
python -m laws.import_laws --from-cache --dry-run

# 특정 MST만 backfill
python -m laws.import_laws --from-cache --msts-list /path/to/msts.txt
```

### 캐시/저장소 감사

```bash
# .cache/history + .cache/detail 기준으로 결과 저장소 누락 확인
python -m laws.audit_cache_vs_repo

# 실제 본문 누락이 있으면 실패
python -m laws.audit_cache_vs_repo --fail-on-missing-content

# 기존 baseline에 없는 새 경로 drift가 있으면 실패
python -m laws.audit_cache_vs_repo --fail-on-new-path-drift

# 상세 JSON 출력
python -m laws.audit_cache_vs_repo --json
```

### 증분 업데이트 (수동 실행)

정기 실행의 명령과 시각은 상위 `AGENTS.md`의 "정기 워크플로" 절에 있습니다. `LAW_OC`가 비어 있으면 수집하지 않고 종료 코드 1로 끝나며, 데이터 저장소, metadata와 checkpoint를 바꾸지 않습니다. `--dry-run`도 같습니다(#143).

```bash
# 최근 14일
python -m laws.update

# 최근 30일
python -m laws.update --days 30

# history refresh 중 발견한 window 밖 누락 MST는 기본적으로 backfill
# 문제 분석 시에만 비활성화
python -m laws.update --no-backfill-discovered-history

# 현행 목록 비교 끄기 (문제 분석 시에만)
python -m laws.update --no-compare-current
```

**공포일 검색이 모자랄 때(#212).** 목록 응답에 `totalCnt`가 없으면 오류로 멈춥니다. 받은 행이 가장 큰 `totalCnt`보다 적거나 일련번호가 없는 행이 있으면 받은 법령을 모두 처리하고 metadata를 저장한 뒤 비영 종료합니다. 복구 대기나 첨부 대기도 있으면 그 대기로 종료하고 이 오류는 로그에 남습니다. 첨부 대기이면 전과 같이 metadata를 저장하지 않습니다. 빠진 법령은 현행 목록 비교가 찾거나, 다음 실행이 최근 `--days` 기간을 다시 검색해 찾습니다. 이렇게 실패한 날에도 다음 검색의 시작일은 넘어갑니다. 그래서 수집이 `--days`보다 오래 멈춘 뒤였고 `--no-compare-current`나 `--law-type`으로 비교를 껐다면 `--days`를 늘려 다시 실행합니다. GitHub의 정기 워크플로는 이 오류로 끝난 날의 커밋을 push하지 않습니다.

**현행 목록 비교(#182).** 공포일 검색은 최근 며칠만 봅니다. 공포하고 한참 뒤에 시행되는 판과 수집이 오래 멈춘 동안의 판은 이 검색에 나오지 않습니다. 그래서 update는 매번 원천의 현행 목록 전체를 게시 이력과 비교하고, 빠진 현행판을 찾아 게시합니다. `--law-type`을 주거나 게시한 법령이 하나도 없으면 비교하지 않습니다.

- **게시하는 판:** 마지막 게시판보다 뒤이고 현행판까지인 판을 공포 순서로 게시합니다. 게시한 적이 없는 법령은 첫 판부터 게시합니다. 비교는 더 옛 판을 후보와 연혁 캐시에 넣지 않고, 고른 판의 상세와 연혁은 게시할 때만 캐시에 더합니다. 게시할 때는 비교에서 검사한 상세를 그대로 씁니다. 공포일 검색에 나온 법령의 연혁 보강은 이와 별개이며, 게시하지 않은 옛 판을 캐시와 복구 대기에 넣을 수 있습니다.
- **보류:** 연혁 목록이나 그 사이 판의 상세를 받지 못하거나, 연혁 캐시가 깨졌거나, 현행판의 법령ID가 목록과 상세에서 다르면 그 법령은 이번에 게시하지 않습니다. 법령ID가 다르면 상세에 적힌 법령을 보류합니다. 현행판을 먼저 게시하면 그 사이 판을 증분으로 넣을 수 없습니다. 다음 실행에서 다시 시도합니다. 상세 실패 허용 목록에 있는 판, 원천이 "일치하는 법령이 없습니다"라고 답한 판과 본문이 빈 판은 건너뛰고 뒤의 판을 게시합니다. HTTP 오류나 깨진 응답이 계속되면 보류도 계속되므로, 받을 수 없는 판으로 확인하면 허용 목록에 넣습니다.
- **게시하지 못한 현행판:** 마지막에 수와 사유를 로그에 남깁니다. 마지막 게시판보다 앞인 현행판은 재구축이 필요하며 복구 대기에 넣지 않습니다. 이 수만으로는 실행이 실패하지 않습니다.
- **목록 오류:** 목록이 비었거나 잘렸거나 쪽마다 총수가 다르면 다른 후보를 모두 처리한 뒤 비영 종료합니다. 복구 대기도 있으면 복구 대기로 종료하고 목록 오류는 로그에 남습니다. 이 실행에는 비교가 정한 보류는 없고, 아래의 게시 단계 보류만 있습니다.
- **한계:** 마지막 게시판과 현행판 사이에 제목이 두 번 이상 바뀌면 가운데 제목으로만 조회되는 판을 찾지 못합니다. 게시한 적이 없는 법령은 현행 제목으로 조회되는 판만 찾습니다. 비교는 고른 판의 원문을 게시할 때까지 메모리에 둡니다. 일부 법령만 가져온 저장소에서는 나머지 법령의 모든 판을 한꺼번에 받으므로, `laws.import_laws`로 전체를 먼저 만들거나 `--no-compare-current`를 줍니다.

**게시 단계의 보류(#215).** 판이나 연혁 목록 하나를 받지 못해도 그 법령만 보류하고 나머지 법령은 게시합니다. 현행 목록 비교를 껐거나 실패한 날에도 같습니다. 여기서 게시는 데이터 저장소의 로컬 커밋입니다.

- **게시 확인:** 공포일 검색에 나온 법령은 연혁 목록도 받아 빠진 판을 찾습니다. 게시 이력에 같은 MST가 있으면 게시한 판으로 보고, 검색 기간 밖이면 상세를 요청하지 않습니다. 그래서 update는 이미 게시한 옛 판의 상세를 캐시에 채우지 않습니다. 재구축의 입력은 `laws.fetch_cache`가 채웁니다.
- **판을 받지 못한 때:** 그 판이 마지막 게시판보다 앞이라고 확인되지 않으면 같은 법령의 뒤 판을 게시하지 않습니다. 게시한 적이 없는 법령과 공포일을 모르는 판도 보류합니다. 연혁 목록에는 법령ID가 없으므로 제목이 같은 다른 법령도 함께 보류될 수 있습니다. 상세 실패 허용 목록에 있는 판과 원천이 "일치하는 법령이 없습니다"라고 답한 판은 보류하지 않고, 실패로 세지 않으며, 실패 원장에도 적지 않습니다. 원장에 이미 있던 기록은 그대로 둡니다. 캐시에 이미 있는 법령ID 없는 응답도 새로 받은 응답과 같이 다룹니다.
- **연혁 목록을 쓸 수 없는 때:** 목록을 받지 못했거나, 받은 목록과 연혁 캐시 어디에도 공포일 검색에 나온 판이 없으면 그 법령을 보류합니다. 그 사이의 판을 모른 채 게시하면 빠진 판을 나중에 넣을 수 없습니다.
- **로그:** 보류한 판마다 `Hold MST=... law_id=...` 줄에 제목과 이유를 적습니다. 비교가 보류한 법령은 `Hold law_id=...` 줄에 적습니다. 끝의 `Update done:` 줄에 보류한 법령 수(`held`)가 있습니다.
- **종료 코드 3:** 판이나 연혁 목록의 처리가 하나라도 실패했거나 보류한 법령이 있으면, 나머지를 게시하고 metadata를 저장한 뒤 3으로 종료합니다. 비교가 보류한 법령, 응답에 법령ID가 없는 판(#205), 본문이 빈 판도 여기에 듭니다. 허용 목록에 있는 판과 "일치하는 법령이 없습니다"인 판은 들지 않습니다. 실패한 미게시 판의 MST는 `Unpublished versions with a failure` 줄에 있고, 본문이 빈 판은 `import_failure` 줄에만 있습니다. 원천에서 끝내 받을 수 없는 판은 허용 목록에 넣을 때까지 날마다 3이 됩니다. `--law-type`을 주어도 다른 종류의 요청 실패를 셉니다. 법령의 종류는 상세를 받아야 알 수 있기 때문입니다. `--dry-run`도 같은 코드로 끝나지만 아무것도 저장하지 않습니다. 커밋이 하나도 없는 저장소는 metadata를 저장하지 않으므로 1로 종료합니다. 복구 대기나 목록 오류도 있으면 그 오류로 종료하고 코드는 1입니다. 첨부 대기도 1로 종료하며 metadata, 위의 `Unpublished versions` 줄과 `Update done:` 줄을 남기지 않습니다.
- **검색 기간이 지난 뒤:** 뒤 판의 상세가 캐시에 있으면 캐시 보충(`--backfill-missing-from-cache`)이 그 앞의 미게시 판과 함께 매일 다시 시도합니다. 앞 판을 받을 때까지 보류도 이어집니다. 상세가 캐시에 없고 시행 전인 판은 시행되어 현행 목록에 나온 뒤에야 비교가 다시 찾습니다.
- **정기 워크플로의 push(#226):** 보류한 판은 상세와 연혁이 캐시에 있어도 `laws.audit_history_vs_git --fail-on-any-valid-missing`의 실패로 세지 않습니다. update가 보류한 판의 MST와 이유를 `.held_msts.json`에 적고, 점검은 이 파일에 있는 미게시 판을 뺀 나머지만 실패로 셉니다. 뺀 판은 수(`held`)와 MST, 이유를 출력합니다. 앞 단계의 `laws.audit_cache_vs_repo`도 이 파일에 있는 미게시 판이 캐시에 없는 것으로 보고 비교하며, 뺀 판을 똑같이 출력합니다. 그래서 게시한 적이 없는 법령이나 제목이 바뀐 법령을 보류해도 이 점검이 실패하지 않습니다. update는 시작할 때 이 파일을 지우고 마지막에 새로 쓰므로, 도중에 멈춘 실행 뒤에는 뺄 판이 없습니다. 파일이 없거나 깨졌을 때도 같습니다. 저장소, 컴파일러, 첨부 선택을 확인하는 단계에 걸려 수집을 시작하지 못한 실행은 앞 실행의 파일을 그대로 둡니다. `--dry-run`은 이 파일을 바꾸지 않습니다. `--backfill-missing-from-cache` 없이 돌린 update는 비교가 보류한 법령의 판을 다 적지 못할 수 있고, 적히지 않은 판은 점검이 실패로 셉니다. 출력의 `missing_in_git_with_valid_detail=` 줄과 `--fail-on-long-term-missing`은 보류한 판도 세고, 끝의 `audit failed:`에 나오는 수는 보류한 판을 뺀 것입니다. 종료 코드가 3이면(위의 "종료 코드 3") 워크플로는 점검과 push를 마친 뒤 마지막 단계에서 실패로 끝납니다. 다른 비영 종료이면 점검 전에 멈추고 push하지 않습니다. 실패한 이유가 요청 오류가 아니면(깨진 XML, 빈 본문 등) 네 점검 가운데 하나가 push를 막습니다.
- **한계:** 옛 제목의 목록에만 있는 판이 실패하고 뒤 판의 제목이 바뀌었으면, 비교가 없거나 두 판이 모두 시행 전일 때 뒤 판을 막지 못합니다.

### Git 히스토리 재구성

```bash
# 미리보기
python -m laws.rebuild --infra-date "2026-03-30T12:00:00+09:00" --dry-run

# 실제 실행 (~3시간, orphan branch 생성)
python -m laws.rebuild --infra-date "2026-03-30T12:00:00+09:00"
```

### 별표와 별지 첨부 원문 (선택)

```bash
# 원문 수집, kordoc 변환, 상태 확인 (대상: --id MST(반복), --ids-file, --limit N, --all 중 하나)
python -m laws.attachments fetch --limit 10
python -m laws.attachments convert --limit 10
python -m laws.attachments status --limit 10

# 변환 결과를 판 본문 끝 `## 첨부` 절에 덧붙여 빌드
python -m laws.import_laws --from-cache --attachments
python -m laws.rebuild --attachments
python -m laws.update --attachments
```

첨부 링크는 캐시된 상세 XML의 `별표단위`에서 읽습니다. 한 저장소는 처음 빌드한 모드를 계속 씁니다.
update는 이미 게시한 판을 다시 렌더링하지 않으므로 게시 뒤 수집과 변환 결과는 rebuild에서 반영됩니다.
캐시 배치, kordoc 설치, 저장소 모드 불변식은 상위 [README](../README.md#5-별표와-별지-첨부-원문-선택)를 참조하세요.
첨부 ON 시행일 기준본의 일일 증분(`core.enforcement_update --compiler-attachments on`)은 상위 README의 "첨부 ON 기준본" 절을 따릅니다.

### 메타데이터 재생성

HEAD가 있으면 저장 전에 작업 파일을 Git과 대조합니다. 자동 생성 시 같은 바이트 전체를 UTF-8로 검사합니다.
본문은 보관하지 않고 YAML 부분과 오류 상태만 남깁니다. 원본과 장부 검증 후 경로 순으로 YAML을 해석합니다.

```bash
# kr/ 아래 모든 .md 파일 스캔 → metadata.json + stats.json
python -m laws.generate_metadata
```

### 유효성 검증

```bash
# YAML frontmatter, Unicode, 정합성 검증
python -m laws.validate
```

## 캐시 구조

```
WORKSPACE_ROOT/
  .cache/
    detail/{MST}.xml              # 법령 상세 파서 입력 XML, 수리본 포함
    history/{법령명}.json         # 법령별 개정 이력
    .checkpoint.json              # 처리 상태 (processed_msts, last_update)
    .failed_msts.json             # 실패 ledger
    .held_msts.json               # 마지막 update가 보류한 판의 MST와 이유
  legalize-kr/
    kr/{법령명}/*.md              # 법령 Markdown
    metadata.json
    stats.json
```

캐시 모듈은 임시 파일을 쓴 뒤 rename으로 교체합니다.

`get_law_detail()`은 파싱과 메타데이터, 조문, 첨부파일 추출을 마친 XML을
캐시에 저장합니다. 반환값의 `raw_xml`도 이 파서 입력과 같습니다.
지원하는 오류를 수리했다면 두 값 모두 수리본이며 API 응답 원본을 별도로
보존하지 않습니다. compiler는 같은 `detail/` 파일을 직접 읽습니다.

법령ID 없는 XML 응답(안내 문구, "일치하는 법령이 없습니다")은 저장하지 않고 `MissingLawIdError`를 냅니다.
저장하면 다음부터 그 파일을 읽어 원천이 정상이 돼도 다시 받지 않습니다(#205). HTML 화면은 그보다 먼저
`core/http.py`가 요청 실패로 처리하므로 역시 저장하지 않습니다.
`laws.fetch_cache`는 이 응답을 오류로 세고 비영 종료합니다. 원천이 계속 그렇게 답하는 판으로 확인하면
`laws/data/known_detail_failures.yaml`에 적습니다. 이미 캐시에 있는 법령ID 없는 파일은 그대로 읽습니다.
다시 받으려면 `LEGALIZE_CACHE_DIR`을 빈 폴더로 두고 받아, 정상일 때만 그 파일을 바꿉니다. 먼저 지우면
원천이 아직 오류 화면을 줄 때 그 법령의 뒤 판이 보류되고 정기 수집이 비영 종료할 수 있습니다. 게시한 판보다 옛 판을
다시 받으면 캐시 보강이 복구 대기에 넣어, 재구축할 때까지 정기 수집이 비영 종료합니다.

캐시에서 읽은 XML을 수리한 경우에도 검증과 추출을 마친 뒤 수리본으로 교체합니다.
정상 캐시는 다시 쓰지 않으며 수리나 추출이 실패하면 기존 파일을 보존합니다.
수집기의 기존 캐시 건너뛰기 경로는 파일을 검증하지 않습니다.
이 계약은 새로 검증해서 저장한 파일에 적용되며 기존 캐시 전체의 검증을 뜻하지 않습니다.

## 법령명의 자식 법령

법령명에 특정 접미사가 붙으면 부모 법령과 같은 디렉토리에 저장됩니다:

```
민법 시행령       → kr/민법/시행령.md
민법 시행규칙     → kr/민법/시행규칙.md
(접미사 없음)     → kr/법령명/법률.md
```

경로 충돌 판정 기준은 **법령ID**입니다. 같은 법령ID를 가진 법령은 부처명이 달라도(부처 명칭 변경) 항상 같은 파일에 덮어씁니다. 진짜 다른 법령(다른 법령ID)이 같은 구조적 경로를 가질 때만 `시행규칙(총리령).md` 형태 한정자를 사용합니다.

문서를 찾을 때 두 가지를 확인합니다(#64).

- **이름이 같은 법령이 여럿이면 그 이름을 먼저 쓴 법령이 기본 경로를 가집니다.** 폐지된 법도 자리를 내주지 않습니다. 예를 들어 `kr/근로기준법/법률.md`는 1997년에 폐지된 법이고, 현행 근로기준법은 `kr/근로기준법/법률(법률).md`입니다. 폐지된 법인지는 그 문서의 마지막 커밋 제목에 적힌 제개정구분(예: `(폐지)`)으로 확인합니다.
- **공포일 기준 저장소의 마지막 문서는 가장 나중에 공포된 판입니다.** 아직 시행 전일 수 있습니다. 시행일은 `시행일자`에서 봅니다. 어느 날 시행 중인 판은 시행일 기준 저장소에서 찾습니다.

머리말의 `상태`는 폐지된 법과 시행 전인 판에도 언제나 `시행`으로 적히므로 판단에 쓰지 않습니다(#252).

### 정렬 키와 경로 선택

Python 캐시, CSV와 rebuild는 먼저 같은 `법령ID`의 개정 이력을 묶고, 각 lineage의 **최신 개정 법령명**으로 최종 경로를 계획합니다. 그래서 `송유관사업법` → `송유관 안전관리법`처럼 법령명이 바뀐 경우에도 최종 저장소에는 최신명 경로(`kr/송유관안전관리법/법률.md`)가 남습니다.

Python 일괄 계획과 증분 갱신은 현재 이름의 후보 중 같은 `법령ID`가 쓰는 경로를 우선합니다. 앞 경로가 비어도 기존 경로를 유지합니다. 새 계보는 `시행령.md`, `시행령(대통령령).md` 순으로 빈 경로를 찾습니다. 두 경로 모두 다른 ID가 쓰면 `시행령(대통령령)_010147.md`처럼 법령ID를 붙입니다. 선행 0을 보존하고 판본별 MST는 쓰지 않습니다. 공백뿐인 ID는 미상으로 처리합니다. 일일 감사도 실제 소유자를 반영해 경로와 ID별로 본문을 확인합니다. 접미사에는 영문자, 숫자, `_`, `-`만 허용합니다. 소유자를 확인할 수 없거나 마지막 경로도 다른 ID가 쓰면 덮어쓰지 않고 중단합니다.

증분, 캐시와 CSV는 개명된 새 판본을 쓸 때 기존 ID의 옛 경로를 같은 커밋에서 이동합니다. 기게시판, 과거판과 모의 실행은 이동하지 않습니다. 메타데이터는 구분자와 ID 접미사가 있는 시행령과 시행규칙도 자식 문서로 분류합니다. 스트리밍 `get_law_path()`는 같은 ID에 처음 배정한 경로를 유지합니다. 전체 입력이 있으면 `plan_current_law_paths()`를 먼저 사용합니다.

같은 계보의 최신판은 기존 과거판 보호와 같은 `(공포일자, 숫자 공포번호, 숫자 MST)` 순서로 정합니다. 같은 날 개명해도 이름으로 판본의 선후를 정하지 않습니다. 일괄 계획은 최신 경로에 진입한 순서로 계보를 배정합니다. 옛 이름의 첫 등장으로 새 이름의 경로를 선점하지 않습니다. 기존에 같은 ID의 문서가 여러 경로에 있으면 새 판본을 쓰기 전에 중단합니다.

서로 다른 법령을 포함한 입력 처리 순서에는 기존 4개 항목의 정렬 키를 사용합니다:

1. `공포일자` (문자열 오름차순)
2. `법령명한글`
3. `공포번호` (numeric)
4. `법령MST` (numeric)

공통 헬퍼는 `laws.converter.entry_sort_key`에 있으며, 정렬이 일어나는 호출 지점(`rebuild.py`, `import_laws.py` cache 모드, `update.py`)에서 같은 키를 사용합니다. Rust 쪽은 `compiler/src/main.rs`의 `plan_and_diagnose`에 동일 순서가 구현돼 있으며, 한쪽을 바꾸면 양쪽이 갈라져 canonical 파일이 뒤집힙니다.

### 부처명 변경과 파편화 방지

```
# 같은 법령ID → 같은 파일 (부처명 변경 무관)
집회및시위에관한법률 시행규칙 (법령ID: 008397)
  - 안전행정부령 시절 → kr/집회및시위에관한법률/시행규칙.md
  - 행정안전부령 이후 → kr/집회및시위에관한법률/시행규칙.md (덮어씀)
```

기존 파편화된 파일 통합: `python -m laws.migrate_ministry_paths`

## Markdown 변환 규칙

| 법령 구조 | Markdown 출력 | 비고 |
|---|---|---|
| 편/장/절/관 | `#` ~ `####` 제목 | 조문내용에서 자동 감지 |
| 조 | `##### 제N조 (제목)` | 항상 h5 |
| 항 | `**N** 내용` | 원문자(①②…) 제거 후 볼드 번호 |
| 호 | `  N. 내용` (2칸 들여쓰기) | Markdown 순서목록 방지 |
| 목 | `    가. 내용` (4칸 들여쓰기) | Markdown 순서목록 방지 |
| 적힌 날까지 시행되는 글 | 그 조문의 맨 끝, 줄마다 한 문단 | 아래 설명 |
| 부칙 | `## 부칙` 아래 본문 | 별도 섹션 |

**적힌 날까지 시행되는 글(#235).** 나중에 시행될 글이 조문 본문에 있으면 원천은 그 전까지 시행되는 글을 `<조문참고자료>`에 `...까지는 아래의 내용(...)으로 시행됨`으로 적습니다. 그 날이 지난 뒤에 공포된 판에도 이 글이 남아 있을 수 있습니다. 날짜는 판단하지 않고 원천에 있는 대로 넣습니다. 이 글은 조문의 항, 호, 목 뒤에 전체를 넣습니다. 개정 연혁, 위헌 결정, 유효기간, 시행일 안내처럼 `아래의 내용`과 `시행됨`이 함께 있지 않은 참고자료는 넣지 않습니다. compiler의 출력도 같습니다. 이미 게시한 판은 다시 쓰지 않습니다.

### 텍스트 정규화

- **가운뎃점**: `·` (U+00B7), `・` (U+30FB), `･` (U+FF65) → `ㆍ` (U+318D)
- **공포일자 형식**: `YYYYMMDD` → `YYYY-MM-DD`
- **호/목 접두사**: 중복 제거
- **공백**: 연속 공백·탭을 단일 공백으로 축소

## 중복 방지 메커니즘

같은 법령의 중복 처리를 방지합니다:

- Git 메시지의 MST는 게시 후보를 찾는 힌트입니다. 실제 게시 여부는 현재 HEAD 이력의 문서 blob identity와 MST로 확인합니다.
- `.cache/.checkpoint.json`의 `processed_msts`는 재개 힌트입니다. checkpoint만으로 현재 branch의 게시를 증명하지 않습니다.
- Update도 실제 게시와 쓰기 전 최신판 보호를 적용합니다. 다른 ref의 게시만으로 현재 branch의 처리를 생략하지 않습니다.

cache와 CSV는 전체 입력과 기존 출력의 점유로 경로를 배정한 뒤 처리 필터를 적용합니다. 기본 경로와 한정자 경로가 모두 다른 ID의 문서이면 위의 ID 접미사 규칙을 적용합니다. 개명 커밋이 끝난 뒤에만 비워진 경로를 다음 계보에 배정합니다. 같은 ID와 이름, 구분의 과거판을 재시도할 때 원래 대기 경로와 현재 경로가 모두 정상 후보이면 원래 대기 경로를 유지합니다. 기게시 행과 복구 대기 과거판은 성공 처리 한도를 소비하지 않습니다. CSV는 각 행을 쓰기 전에 현재 게시 여부를 다시 확인합니다.

실제 게시가 확인된 항목의 checkpoint와 실패 기록은 신규 처리 필터와 별도로 재시도합니다. 숫자가 같은 다른 원문 키는 동일 identity의 로컬 증거가 있을 때만 정리합니다. 삭제 잠금 안의 현재 기록이 후보 identity나 법령명과 다르면 보존합니다. 신원을 입증하지 못한 alias도 보존하고 사유를 기록합니다.

원장 쓰기는 기존 잠금 안에서 입력을 엄격히 읽습니다. 원장을 읽지 못하거나 구조가 손상됐으면 기존 바이트를 보존하고 중단합니다. 검색과 파싱 진단은 최종 입력의 상충 및 신뢰 검사를 통과한 뒤 원장에 기록합니다. 신뢰 오류가 나면 같은 실행에서 metadata를 재시도하지 않습니다. 게시 helper가 예외를 내면 다음 후보를 게시하지 않습니다.

metadata 생성은 원장 검사와 실제 Markdown 경로 및 raw bytes의 HEAD 대조를 통과해야 합니다. ignored 미추적 Markdown과 assume-unchanged 본문도 실제로 읽으며 index는 NUL 구분 경로로 검사합니다. 비Markdown 설정 파일은 제외합니다. 파서는 대조를 통과한 동일 bytes를 소비하며 CRLF 줄 구분을 지원합니다. 소유자 판독도 CRLF를 지원하되 exact 비교의 raw bytes는 바꾸지 않습니다. 통계의 Git 읽기 실패는 0으로 숨기지 않습니다. 실제 입력 읽기와 계산을 마친 뒤 산출물을 순서대로 씁니다. 다중 파일 transaction은 제공하지 않습니다.

게시 정리는 검색 행이 아닌 실제 상세의 identity와 후보 원문 키를 사용합니다. 정확한 본문 재개는 CRLF를 LF로 바꾸지 않고 HEAD raw bytes를 비교합니다. 입력 충돌이나 점유 거부가 게시 전에 나면 CLI는 metadata를 재시도하지 않습니다. 실제 부분 게시와 정상 pending의 후처리는 신뢰 검사를 통과한 경우에만 유지합니다. update는 원문 키가 빈 후보도 처리하며 정상 게시와 같은 공포번호 보충 및 최종 경로로 exact 재개를 확인합니다. 렌더 실패를 기록하거나 기존 본문을 격리하기 전에 최종 점유를 검사합니다. cache는 선택된 신규, 기게시 및 과거 후보의 기존 pending 신원과 최종 경로를 진단 기록 전에 검사합니다. 같은 판의 CSV 원문 키와 상세 키 및 필드 별칭은 같은 identity와 경로로 대조합니다. update/history/cache/CSV는 공통 준비 함수에서 신뢰 읽기, 선택된 후보의 점유 및 pending 검사, exact 재개, 새 후보의 과거판 보호 순서를 공유합니다. dry-run도 필수 읽기 검사를 거칩니다. 네 진입점은 후보가 없거나 상세 읽기가 실패해도 첫 진단 및 후처리 전에 pending 전체를 검사합니다. CLI와 검색 복구 helper 및 전체 API import도 첫 수신 전에 같은 검사를 거치므로 손상 pending이면 상세 캐시를 쓰지 않습니다. pending 신원 비교는 정수 0과 문자열 `0`을 같게 처리하고 빈 ID와 구분합니다. 경로와 이름 및 종류는 문자열이어야 하며 identity는 문자열 또는 정수여야 합니다. null과 잘못된 타입은 거부하고 선택 필드가 없는 구형 항목은 유지합니다. 일괄 사전 준비 결과는 쓰기 허가가 아닙니다. cache와 CSV는 HEAD 변화와 관계없이 실제 처리 직전에 같은 공통 함수로 현재 문서와 점유 및 게시 증거를 다시 확인합니다. 게시 집합은 기존 세션 캐시와 커밋 증분 갱신을 재사용합니다. 선택 밖 신규 후보는 원장을 바꾸지 않으며 정확한 기게시 증거가 있을 때만 후처리를 재개합니다. 선택된 후보도 없고 재개한 후보도 없으면 update는 cursor와 checkpoint를 바꾸지 않습니다. 선택 밖 exact 재개는 처리 키와 실패 기록만 정리하고 cursor를 전진하지 않습니다. dry-run은 과거판 pending과 검사 잠금 파일도 새로 쓰지 않습니다.

## HEAD 역행 방지와 복구 대기

`require_monotonic_revision`은 게시된 frontmatter와 후보를 `(공포일자, 공포번호, MST)` 순으로 비교합니다. 실제 목적 경로를 다른 identity가 점유하면 과거판 판정보다 먼저 충돌로 중단합니다. 선택된 과거 후보는 본문을 쓰기 전에 `OlderRevision`으로 구분합니다. 호출자는 후보를 복구 원장에 보존하고 다음 후보를 처리합니다. 최신본을 뒤에 재커밋하는 VersionTracker 경로는 사용하지 않습니다.

정렬에는 기존 `converter.entry_sort_key`의 `(공포일자, 법령명, 공포번호, MST)`를 사용합니다. update와 import CLI는 최신 커밋의 metadata 생성을 마친 뒤 복구 대기로 비영 종료합니다. metadata 저장이 실패한 뒤 재실행하면 현재 커밋 수가 없어도 게시 HEAD가 존재하는 저장소의 metadata를 다시 생성합니다. HEAD 없는 빈 저장소와 dry-run은 이 후처리 쓰기를 하지 않습니다. 저장 오류는 그대로 전파합니다. 캐시 import와 rebuild는 공유 cache-only 상세 읽기를 사용하므로 빈 파일, 누락 파일과 손상 원문에서 API로 대체하지 않습니다. API/history import의 네트워크 계약은 유지합니다.

HEAD 값은 커밋된 마크다운의 frontmatter에서 읽는데, 작성 경로에 따라
`공포일자: 2024-01-15`(API 경로)와 `공포일자: '2024-01-15'`(CSV 경로) 두 형식이
모두 나온다. 따옴표를 벗기지 않으면 `'`가 모든 숫자보다 작아 기준선이 항상
최하위로 밀리고 가드가 조용히 무력화되므로, `_frontmatter_value()`가 두 형식을
모두 처리한다.

적용 대상은 dedup 스킵이 일어날 수 있는 경로 전부다: `update`,
`import_from_cache`, `import_law_with_history`, `import_from_csv`.
`rebuild`는 orphan 브랜치에 정본 순서로 전량을 재생성하고 dedup 스킵이 없어
퇴행이 구조적으로 불가능하므로 제외한다.

## 실패 원장 (.failed_msts.json)

파싱·변환에 실패한 MST를 기록해 재개 가능한 임포트를 지원한다. CI의
`_ci.delta_gate`가 이 원장과 `.failure-baseline.json`을 비교해 **신규** 실패만
보고한다.

- 임포트가 성공하면 `clear_failed()`가 해당 항목을 지운다. 이게 없으면 이미
  해소된 MST가 영구히 "신규 실패"로 보고된다.
- 워커가 병렬로 도는 것을 전제로, 원장의 read-modify-write는 flock으로
  프로세스 간 직렬화하고 기록은 원자적으로 한다.

법령 상세 파싱이 실패하면 `api_client.repair_law_xml()`이 미닫힌
`<조문참고자료>` 수리를 시도합니다. 실제 태그를 CDATA와 주석에서 구분하고,
조문단위 바로 아래의 참고자료에 CDATA와 XML 공백만 있을 때 수리합니다.
다음 형제 조문내용이나 참고자료, 부모 조문단위의 종료 태그 앞에만 닫는 태그를 삽입합니다.
불명확한 구조나 지원하지 않는 오류에는 최초 파싱 예외를 그대로 전달합니다.
수리 후 파싱과 내용 추출이 성공하면 수리본을 저장하므로 재임포트는 API 없이 동작합니다.

관련 회귀 테스트는 다음 명령으로 실행합니다. 테스트는 임시 캐시를 사용합니다.

```bash
python -m pytest tests/test_laws/test_repair_xml.py
```

## 환경 설정

```bash
# 필수
LAW_OC=your-openapi-key

# 선택사항
WORKSPACE_ROOT=/path/to/LEGALIZE-KR-WORKSPACE-ROOT
LEGALIZE_CACHE_DIR=/path/to/cache
LEGALIZE_KR_REPO=/path/to/legalize-kr
```

> **참고**: 파이프라인은 `WORKSPACE_ROOT`(기본: 상위 디렉토리)를 메타 워크스페이스 루트로 사용합니다.
> 법령 저장소 기본값은 `WORKSPACE_ROOT/legalize-kr`, 공유 캐시 기본값은 `WORKSPACE_ROOT/.cache`입니다.

## API 엔드포인트

| 엔드포인트 | 용도 | 캐시 |
|---|---|---|
| `lawSearch.do` (target=law) | 법령 목록 검색 | 없음 |
| `lawService.do` (MST={id}) | 법령 상세 (본문 XML) | `detail/{MST}.xml` |
| `lawSearch.do` (target=lsHistory) | 개정 이력 | `history/{법령명}.json` |
