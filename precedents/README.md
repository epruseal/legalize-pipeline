# precedents — 판례 데이터 파이프라인

국가법령정보센터 OpenAPI에서 한국 법원 판례(판결문) 데이터를 수집하여 캐시하는 파이프라인입니다.

## 모듈

| 모듈 | 설명 |
|------|------|
| `config.py` | 판례 전용 설정 및 경로 (PREC_CACHE_DIR 등) |
| `api_client.py` | law.go.kr OpenAPI 판례 API 래퍼 (search, detail) |
| `cache.py` | 파일 기반 캐시 관리 (detail XML) |
| `fetch_cache.py` | API → 캐시 병렬 수집 |
| `converter.py` | XML → Markdown + composite filename grammar |
| `import_precedents.py` | 캐시 → Markdown 일괄 변환 |
| `update.py` | 최근 판례 정기 갱신 (검색 → 상세 → Markdown → 커밋) |
| `preflight_filename_audit.py` | 파일명 grammar 사전 측정 (N1/N2/SEP 결정) |
| `dump_oracle.py` | Python ↔ Rust byte-equality oracle (JSONL) |

## 파일명 Grammar (composite key)

판례 파일은 `{사건종류}/{법원등급}/{COURT}{SEP}{DATE}{SEP}{CASENO}.md` 로 저장됩니다.
하급심은 사건번호가 법원별로 발급되어 단일키로는 충돌하므로 합성 키만이 진정한
unique key 입니다.

| 슬롯 | 값 | 결측 시 |
|---|---|---|
| `COURT` | `normalize_court_name(법원명)` (NFC) | `미상법원` + CASENO 를 `serial` 로 강제 폴백 |
| `DATE` | `YYYY-MM-DD` (ISO 8601) | `0000-00-00` 센티넬 |
| `CASENO` | `sanitize_case_number(사건번호)` (NFC) | `serial` 폴백 |
| `SEP` | `_` (single underscore, 가독성 우선) | 변경 시 lockstep PR (3-repo) |

상수는 `converter.py` 모듈 상단에 분리되어 있습니다 (`SEP`, `MISSING_DATE_SENTINEL`,
`MISSING_COURT_SENTINEL`, `MAX_FILENAME_STEM_BYTES`). `compiler-for-precedent` (Rust)
및 `cli-tools` 와 lockstep 으로 동기화해야 합니다 (3-repo PR 의무).

`sanitize_case_number` 의 출력에는 `_` 가 정상적으로 포함됩니다 (병합 사건
`2000나10828_10835_병합` 등). 파일명 파싱은 좌측 anchor 의 `split(SEP, 2)` 로
수행하며, 법원명에는 `_` 가 없고 선고일자는 고정 `YYYY-MM-DD` 포맷이므로 처음
두 번의 split 이 항상 (법원명, 선고일자) 슬롯을 분리하고 잔여 문자열 전체가
사건번호 슬롯이 됩니다.

## Preflight 측정 (필수 사전 게이트)

```bash
WORKSPACE_ROOT=/path/to/LEGALIZE-KR-WORKSPACE-ROOT \
  python -m precedents.preflight_filename_audit \
    --report .omc/plans/preflight-report.json
```

10개 측정 결과를 stdout + JSON 으로 출력하고 `N1`/`N2`/`SEP` 를 결정합니다
(`exit 2` 시 모든 후보 SEP 가 데이터에 침입). `compiler-for-precedent` 의
`cargo test --test oracle` 입력으로 사용되는 oracle 도 함께 생성합니다:

```bash
WORKSPACE_ROOT=/path/to/LEGALIZE-KR-WORKSPACE-ROOT \
  python -m precedents.dump_oracle --output /tmp/oracle.jsonl
```

## CLI 사용법

### 전체 판례 수집 (최초 실행)

```bash
# 전체 판례 목록 수집 및 상세 XML 캐시 (병렬)
python -m precedents.fetch_cache

# 워커 수 조절
python -m precedents.fetch_cache --workers 3

# 테스트용 (100건만)
python -m precedents.fetch_cache --limit 100
```

### 판례 목록 재사용 (이후 실행)

```bash
# all_ids.txt 재사용, 목록 수집 생략 (캐시 확인만 수행)
python -m precedents.fetch_cache --skip-list  # precedent_ids.json 재사용
```

### 동작

1. `search_precedents()` 호출하여 판례 목록 페이지네이션 (또는 `--skip-list` 시 precedent_ids.json 읽기)
2. 각 판례의 상세 XML을 병렬로 다운로드. 상세 조회가 실패하면 오류로 세고 나머지를 계속 받은 뒤 종료 코드 1로 끝남. 오류로 보는 응답은 정기 갱신과 같음
3. 이미 캐시된 항목은 자동으로 건너뜀
4. 수집된 ID 목록을 `precedent_ids.json`에 저장 (수집일시 포함, 이후 `--skip-list` 재사용)
5. 목록 응답에 `totalCnt`가 없으면 오류로 멈춤. 받은 행이 가장 큰 `totalCnt`보다 적거나, 일련번호가 없는 행이 있거나, 전체가 0건이면 목록을 저장하지 않음. 이때 받은 판례의 상세는 저장하고, 오류 1건으로 세어 종료 코드 1로 끝남(#209)

### 캐시 → Markdown 변환 (`import_precedents`)

```bash
python -m precedents.import_precedents                      # 병렬 쓰기만
python -m precedents.import_precedents --git --output-dir PATH  # 선고일자 순 커밋
```

- `--git`의 대상은 자기 Git 저장소의 최상위 폴더여야 합니다. 아니면 파일을 쓰기 전에 오류로 끝납니다(#168). `--dry-run`은 확인하지 않습니다.
- 파싱 실패, Markdown 쓰기 실패, `git add`/`commit` 실패는 항목 오류입니다. 세고 다음 항목으로 진행합니다.
- 실행이 끝나면 `total= converted= skipped_errors= skipped_empty=` 줄을 출력합니다. `skipped_errors`가 0이 아니면 `Precedent import incomplete` 메시지와 종료 코드 1로 끝납니다. `--dry-run`도 같습니다. 일련번호가 없는 XML(`skipped_empty`)은 오류가 아닙니다.
- `--git`에서 게시 근거 읽기가 실패하면(`PublicationReadError`, 예: 중복 확인의 `git log`가 신호로 끝남) 그 자리에서 실행을 멈추고 종료 코드 1로 끝납니다. 통계 줄은 출력하지 않습니다. 그 항목의 Markdown 파일은 커밋되지 않은 채 작업 트리에 남고, 이미 만든 커밋도 남습니다. 원인을 해소한 뒤 같은 명령을 다시 실행하면 중복 확인으로 이어서 처리합니다.
- 그 밖의 Git 명령 실패(`git add`, `git status`, `git commit`, `git rev-parse`)는 위의 항목 오류로 셉니다. 실패한 항목의 파일은 스테이지에 남을 수 있습니다.
- 루트가 `PrecService`가 아닌 캐시 XML(이전 무결과 응답 잔여)은 파일 이름을 ERROR로 기록하고 파싱 오류로 셉니다. `python -m precedents.cleanup_no_result`로 정리합니다. 이 명령은 그런 파일을 모두 지우고, 무결과 응답의 일련번호만 무결과 목록에 적습니다(`migrated`). 다른 응답은 적지 않으므로(`removed`) 캐시 수집이 다시 받습니다. 이미 목록에 있는 일련번호는 파일을 지워도 다시 받지 않습니다(#208).

### 정기 갱신 (`update`)

```bash
python -m precedents.update --days 180 --id-overlap 2000 --id-probe-horizon 500 --refresh-recent
```

`.github/workflows/daily-precedent-update.yml`이 매일 이 명령을 실행합니다.

- `--output-dir`는 자기 Git 저장소의 최상위 폴더여야 합니다. 아니면(bare 저장소 포함) 원천에 요청하거나 파일을 쓰기 전에 오류로 끝납니다(#168). `--dry-run`은 확인하지 않습니다.
- 후보마다 상세 조회, Markdown 쓰기, 커밋을 하고 실패한 후보는 `errors`로 센 뒤 다음 후보로 진행합니다. 상세 API 조회 실패(일시적 실패 포함), 상세 캐시 읽기와 쓰기 실패, XML 파싱과 경로 계산과 Markdown 변환의 예외, Markdown 쓰기 실패, `git add`/`status`/`commit`/`rev-parse` 실패가 `errors`에 듭니다. 상세 조회의 무결과(`no_result`)와 변경 없음은 오류가 아닙니다. 무결과는 루트가 `Law`이고 `result`에 "실패"가 없으며 "일치하는 판례가 없습니다" 문구가 있는 응답입니다. 날짜 검색에 나온 후보의 무결과만 무결과 목록에 적고, 일련번호 창에서만 나온 후보의 무결과는 적지 않습니다. `PrecService`도 무결과도 아닌 응답은 `errors`로 세며, 캐시와 무결과 목록에 남기지 않습니다(#208). `판례정보일련번호`가 비었거나 요청한 번호와 다른 `PrecService`도 같습니다(#211). 캐시에 이미 있는 `PrecService`가 아닌 XML은 오류로도 무결과로도 세지 않고 건너뜁니다. `git rev-parse`는 커밋 뒤에 실행하므로 이 실패에서는 `committed`가 실제 커밋 수보다 작을 수 있습니다.
- 일련번호 창의 기준인 최대 `판례일련번호`는 HEAD에 커밋된 문서에서 구합니다. Git index를 쓰지 않으므로 index 파일이 없거나 항목이 빠져도 창이 같습니다(#159). 커밋하지 않은 추가, 수정, 삭제는 반영하지 않습니다. HEAD나 HEAD의 문서를 읽지 못하면 `Cannot read the precedent IDs from HEAD` 경고를 남기고 index에 있는 문서에서 구합니다. index도 읽지 못하면(Git 저장소가 아니거나 Git을 실행할 수 없을 때 포함) 폴더의 문서에서 구합니다. 커밋이 없는 저장소에서도 이 경고가 나오며 오류가 아닙니다. 일련번호를 하나도 찾지 못하면 `Skipping ID window probe` 로그를 남기고 창 탐색을 건너뜁니다. 이것만으로는 실행이 실패하지 않습니다.
- 쓸 경로에 일련번호가 다른 문서가 있으면 파일 이름에 `_{판례일련번호}`를 붙입니다. 작업 트리에 그 파일이 없으면 HEAD에서 확인하므로, checkout이 끝나지 않은 저장소에서도 커밋된 다른 판례를 덮어쓰지 않습니다(#159). 같은 판례가 접미사가 있거나 없는 이름으로 이미 있으면, 처리 순서나 다른 판례의 실패와 관계없이 그 경로를 다시 씁니다(#118, #176). HEAD에 그 문서가 있는데 읽지 못하거나 HEAD가 손상되었으면 파일을 쓰지 않고 그 후보를 `errors`로 셉니다.
- sparse checkout으로 판례 폴더를 뺀 저장소에는 이 명령을 쓰지 않습니다. 창 탐색은 HEAD를 읽어 동작하지만, 찾은 판례의 `git add`가 실패하므로 `errors`로 세고 종료 코드 1로 끝납니다. 커밋된 문서는 바뀌지 않습니다.
- 실행이 끝나면 `found= date_found= id_window_found= committed= no_result= errors=` 줄을 출력합니다. `errors`가 0이 아니면 그 뒤 `Precedent update incomplete: errors=<n>` 메시지(stderr)와 종료 코드 1로 끝납니다(#103). `--dry-run`도 같습니다. 목록 검색 실패(`totalCnt`가 없는 응답 포함), 무결과 목록(`_no_result_ids.txt`)의 읽기나 기록 실패는 통계 줄 없이 실행을 멈추고 0이 아닌 종료 코드로 끝납니다. 받은 행이 가장 큰 `totalCnt`보다 적거나 일련번호가 없는 행이 있으면 받은 후보는 처리하고 `errors`에 1을 더합니다(#209).
- `--dry-run`은 파일을 쓰지 않습니다. Markdown과 커밋을 만들지 않고, 상세 캐시(`{판례일련번호}.xml`)와 무결과 목록(`_no_result_ids.txt`)도 바꾸지 않습니다(#121). 무결과 목록에 적힌 판례는 이후 실행이 다시 조회하지 않으므로 미리보기 실행은 그 결과를 남기지 않습니다. 쓸 경로와 적을 무결과 일련번호는 `[dry-run]` 로그로 보고합니다. 목록 검색과 상세 조회 요청은 실제 실행과 같이 보내며, 받은 상세를 저장하지 않으므로 다음 실행이 다시 요청합니다. 이 명령은 dry-run과 실제 실행 모두 일일 요청 원장(`law_api_quota_budget.json`)을 기록하지 않습니다.
- 실패한 실행에서 이미 만든 커밋은 로컬 저장소에 남습니다. 워크플로는 이 명령이 실패해도 파일 이름 길이 점검과 stale 파일 제거를 실행하고, 둘 다 통과하면 그 실행의 성공 커밋을 push합니다. 마지막 단계가 `The precedent update failed` 오류를 남기고 job을 실패로 끝냅니다(#118).
- 파일 이름 길이 점검이나 stale 파일 제거가 실패하면 push하지 않습니다. 준비 단계의 실패, 취소와 시간 초과도 같습니다. 원격의 게시 이력은 바뀌지 않습니다. 다음 실행은 원격 main을 새로 checkout하므로 그 실행의 커밋은 버려지고, 아래 조건에서만 다시 게시됩니다.
- 실패한 후보와 버려진 커밋의 게시는 조건부입니다. 다음 실행이 같은 후보를 다시 찾아야 하고, `--refresh-recent`로 날짜 검색 후보의 상세를 다시 받으므로 그때의 응답으로 커밋합니다. 후보가 날짜 창(`--days`)과 일련번호 창(`--id-overlap`, `--id-probe-horizon`) 밖으로 밀리거나, 다시 받은 상세가 무결과이면 그 후보는 정기 실행에서 게시되지 않습니다. 일련번호 창은 게시된 최대 일련번호를 따라 올라가므로, 실패한 실행이 더 큰 일련번호를 게시하면 실패한 후보가 다음 창에서 빠질 수 있습니다. 같은 후보가 계속 실패하면 job은 날마다 실패로 끝나지만 다른 후보의 게시는 계속됩니다.
- 복구: 실패한 실행의 로그(`Failed prec_id`)와 그 기간의 후보를 원격 저장소의 `판례일련번호`와 상세 캐시(`{판례일련번호}.xml`)에 대조해 빠진 일련번호를 찾습니다. 그다음 `workflow_dispatch`에 더 큰 `days`나 `id_overlap`을 주어 다시 실행하거나 별도 복구를 합니다. `import_precedents --git`은 같은 일련번호의 커밋이 이미 있으면 건너뛰므로 기존 일련번호의 수정본은 반영하지 않습니다.

## 캐시 구조

```
WORKSPACE_ROOT/
  .cache/
    precedent/
      {판례일련번호}.xml        # 판례 상세 API 원본 XML
      precedent_ids.json        # 수집된 판례 ID 목록 (collected_at, total, ids)
  precedent-kr/
    {사건종류}/{법원등급}/*.md # 판례 Markdown
```

캐시 파일은 원자적 쓰기(tempfile → rename)로 저장되어 병렬 실행에 안전합니다.

## API 엔드포인트

| 엔드포인트 | 용도 |
|---|---|
| `lawSearch.do` (target=prec) | 판례 목록 검색 (페이지네이션) |
| `lawService.do` (target=prec, ID={id}) | 판례 전문 XML |

## 환경 설정

```bash
# 필수
LAW_OC=your-openapi-key

# 선택사항
WORKSPACE_ROOT=/path/to/LEGALIZE-KR-WORKSPACE-ROOT
LEGALIZE_CACHE_DIR=/path/to/cache
PRECEDENT_KR_REPO=/path/to/precedent-kr
```

## 병렬 처리

- 여러 워커로 병렬 다운로드 (기본 워커 수는 `core/config.py`의 `CONCURRENT_WORKERS`)
- `--workers` 플래그로 조절 가능
- Thread-safe throttle로 API rate limit 관리
- 실패 항목은 로그되고 계속 진행
