# legalize-pipeline — Agent Guidelines

## Repository

- **GitHub**: `legalize-kr/legalize-pipeline`
- **기본 브랜치**: `main`
- **Python**: 3.11.5+ (type hints: `str | None`, `list[str]`)
  - 하한은 3.11입니다. `core/http.py`가 정규식 possessive 반복(`*+`)과 `BaseExceptionGroup`을 씁니다.
  - 패치 하한은 3.11.5입니다. 3.11.4 이하는 possessive 반복 결함(CPython gh-100061, gh-106052, 3.11.5에서 수정) 때문에 `tests/test_core/test_http.py`가 실패하고 멈춥니다.
  - `README.md`도 같은 최소 버전을 적습니다. `.github/workflows/ci.yml`의 `python-version`과 `pyrightconfig.json`의 `pythonVersion`은 마이너 버전 `3.11`을 적습니다. CI는 3.11의 최신 패치판을 씁니다. self-hosted 워크플로의 venv 준비 단계도 같은 최소 버전을 `min`에 적고, 러너 `python3`가 그보다 낮으면 실패합니다. `tests/test_python_version.py`가 이 일치를 확인합니다.
- **의존성**: `requests`, `pyyaml`, `python-dotenv`

### 관련 저장소

| 저장소 | 용도 |
|---|---|
| `legalize-kr/legalize-kr` | 법령 데이터 (`kr/{법령명}/*.md`, `metadata.json`) |
| `legalize-kr/legalize-pipeline` | 수집·변환·검증 파이프라인 (이 저장소) |
| `legalize-kr/legalize-web` | 웹사이트 (`legalize.kr`, GitHub Pages) |
| `legalize-kr/compiler` | rebuild용 네이티브 컴파일러 (Rust). 로컬에서 전체 rebuild를 수행할 때 사용 |
| `legalize-kr/precedent-kr` | 판례 데이터 (`{사건종류}/{법원등급}/{법원명}_{선고일자}_{사건번호}.md`, force-push 가능) |
| `legalize-kr/admrule-kr` | 행정규칙 데이터 (`{기관경로...}/{행정규칙종류}/{행정규칙명}/본문.md`, force-push 가능) |
| `legalize-kr/ordinance-kr` | 자치법규 데이터 (`{광역}/{기초}/{자치법규종류}/{자치법규명}/본문.md`, force-push 가능) |

## Directory Structure

```
core/                  # 파이프라인 공통 인프라
  __init__.py          # 패키지 마커
  config.py            # 경로, API 키, rate limit, BOT_AUTHOR
  http.py              # HTTP 요청 (retry, exponential backoff)
  atomic_io.py         # 원자적 파일 쓰기 (tempfile + rename)
  throttle.py          # 스레드 안전 rate limiter
  counter.py           # 스레드 안전 진행 카운터
  listing.py           # 목록의 받은 행 수와 totalCnt 비교
  attachments.py       # 별표와 별지 원문 링크 키, 첨부 캐시, 수집, kordoc 변환, 본문 덧붙임
  attachment_ledger.py # 새 판과 바뀐 판의 첨부 준비 (prepare-new)와 준비를 마친 상세의 장부
  frontmatter.py       # 작업 트리 반복 스캔용 YAML front matter 파싱 캐시 (결과는 사본으로 반환)
  git_index.py         # Git index 체크섬 대조, 잘린 index와 커밋이 있는데 없는 index 거부 (python3 -m core.git_index)
  compiler_handoff.py  # compiler 공포일 및 발령일 기준본 인수 검사
  enforcement_update.py # compiler 시행일 기준본 일일 증분 (python -m core.enforcement_update)
  admrule_originals.py # 행정규칙 시행일 게시 원본 보관소와 현행여부 단독 변경 판별
laws/                  # 법령 파이프라인 (python -m laws.update)
  __init__.py          # 패키지 마커
  config.py            # 법령 전용 설정 (KR_DIR, CHILD_SUFFIXES 등)
  api_client.py        # law.go.kr OpenAPI 래퍼 (search, detail, history)
  cache.py             # 파일 기반 캐시 (detail XML, history JSON)
  checkpoint.py        # 처리 상태 관리 (processed_msts, last_update)
  converter.py         # XML → Markdown 변환 (frontmatter, 조문 파싱)
  git_engine.py        # Git 커밋 (공포일자 기반 historical date)
  fetch_cache.py       # 캐시 수집 (history + detail, 병렬)
  import_laws.py       # 전체 import (API/캐시/CSV 모드)
  rebuild.py           # Git 히스토리 재구성 (orphan branch)
  update.py            # 증분 업데이트 (최근 N일)
  current_list.py      # 현행 목록과 게시 이력 비교 (update가 사용)
  holds.py             # 앞 판을 받지 못한 법령의 뒤 판 보류 (update와 두 점검이 사용)
  generate_metadata.py # metadata.json, stats.json 생성
  validate.py          # 유효성 검증 (frontmatter, Unicode, 파일 일치)
  attachments.py       # 첨부 원문 수집과 변환 명령 (python -m laws.attachments fetch|convert|status|prepare-new)
precedents/            # 판례 파이프라인 (python -m precedents.fetch_cache)
  __init__.py          # 패키지 마커
  config.py            # 캐시 경로, API 설정 (LAW_OC 공유)
  cache.py             # .cache/precedent/{판례일련번호}.xml 캐시 (atomic write)
  api_client.py        # law.go.kr OpenAPI 래퍼 (target=prec)
  fetch_cache.py       # 전체 판례 목록 수집 + 상세 XML 병렬 캐시
  converter.py         # XML → Markdown 변환 (frontmatter, 경로 계산, 충돌 처리)
  import_precedents.py # 캐시 → Markdown 일괄 변환 (병렬 쓰기)
.github/workflows/     # CI/CD (daily-laws-update.yml, daily-precedent-update.yml 등)
```

`admrules/attachments.py`와 `ordinances/attachments.py`는 행정규칙과 자치법규에 같은 첨부 명령을 제공합니다. `prepare-new`는 법령과 행정규칙에만 있습니다.
첨부 명령의 순서(fetch, convert, 빌드), 저장소 모드 불변식, kordoc 설치는 `README.md`의 첨부 원문 절에 있습니다.

### 런타임 워크스페이스

파이프라인은 `WORKSPACE_ROOT` 환경변수(기본값: 상위 디렉토리)를 메타 워크스페이스 루트로 사용합니다.
데이터 저장소들은 이 루트의 하위 디렉토리이며, 공유 캐시는 `WORKSPACE_ROOT/.cache`입니다.
CI에서는 `LEGALIZE-KR-WORKSPACE-ROOT/` 아래에 로컬과 같은 sibling checkout을 구성하고,
영속 캐시 경로는 `LEGALIZE_CACHE_DIR` secret으로 주입해 `WORKSPACE_ROOT/.cache`에 심볼릭 링크합니다.

```
{WORKSPACE_ROOT}/
  legalize-pipeline/                    # 이 저장소
  legalize-kr/                          # 법령 데이터 저장소
    kr/{법령명}/
    metadata.json
    stats.json                          # 법령 데이터 저장소 내부 통계
  precedent-kr/
  admrule-kr/
  ordinance-kr/
  legalize-web/
  compiler/
  .cache/
    detail/{MST}.xml                    # 법령 API 상세 응답 캐시
    history/{법령명}.json                # 법령 개정 이력 캐시
    precedent/{판례일련번호}.xml
    precedent/precedent_ids.json
    admrule/{행정규칙일련번호}.xml       # 행정규칙 연혁 상세 XML
    ordinance/{자치법규ID}.xml         # 기존 현행 자치법규 상세 XML
    ordinance/history/{자치법규일련번호}.xml # 자치법규 연혁 상세 XML
    ordinance/ordinance_history_entries.json # nw=2 전체 연혁 목록 (상세링크의 OC 매개변수는 저장하지 않음)
    ordinance/unresolved_history.json  # 검증한 원천 CDATA 오류 판본(다음 전체 연혁 수집에서 재조회)
    ordinance/_no_result_serials.txt   # 원천에 없다고 확인된 판의 음성 캐시
    ordinance/_held_revisions.json     # 상세 404로 게시를 보류한 판
    .checkpoint.json                    # 법령 처리 상태
    .failed_msts.json                   # 법령 실패 ledger
    .held_msts.json                     # 마지막 laws.update가 보류한 판의 MST와 이유
```

## Pipeline Architecture

```
law.go.kr OpenAPI
    ↓
laws/api_client.py ──→ laws/cache.py (atomic write via core/atomic_io)
    ↓
laws/converter.py (XML → Markdown + YAML frontmatter)
    ↓
laws/git_engine.py (공포일자 기반 커밋, MST 기반 중복 방지)
    ↓
laws/checkpoint.py (processed_msts 추적)
    ↓
laws/generate_metadata.py (metadata.json + stats.json)
```

#### 판례 변환 파이프라인

```
.cache/precedent/{id}.xml  (precedents/fetch_cache.py로 수집)
    ↓
precedents/converter.py (XML → Markdown + YAML frontmatter, 경로 충돌 처리)
    ↓
precedents/import_precedents.py (단일 스레드 파싱 → 병렬 쓰기)
    ↓
precedent-kr/{사건종류}/{법원등급}/{법원명}_{선고일자}_{사건번호}.md
```

> 판례 통계는 저장소 내부에 생성하지 않고, `legalize-web` 빌드 시점에
> `precedent-kr` 디렉토리 구조를 스캔하여 `stats-precedents.json`으로 생성합니다.
> Rust 재구현(`compiler-for-precedent`)과의 동작 일치를 위해 판례 저장소에는
> `metadata.json`/`stats.json`을 더 이상 만들지 않습니다.

### 실행 모드

| 모드 | 엔트리포인트 | 용도 |
|---|---|---|
| 전체 import | `python -m laws.import_laws` | 모든 법령 + 개정 이력 수집 |
| 증분 업데이트 | `python -m laws.update --days 7` | 최근 변경 법령과 게시하지 못한 현행 법령 |
| 캐시 수집 | `python -m laws.fetch_cache` | API → 로컬 캐시 (병렬) |
| 캐시 import | `python -m laws.import_laws --from-cache` | 캐시 → Markdown (오프라인) |
| CSV import | `python -m laws.import_laws --csv path` | CSV 폴백 (본문 없음) |
| 히스토리 재구성 | `python -m laws.rebuild` | orphan branch, 시간순 커밋 |
| 메타데이터 생성 | `python -m laws.generate_metadata` | `kr/` 스캔 → JSON |
| 유효성 검증 | `python -m laws.validate` | frontmatter, Unicode, 정합성 |
| 판례 캐시 수집 | `python -m precedents.fetch_cache` | API → .cache/precedent/ (병렬) |
| 판례 변환 | `python -m precedents.import_precedents` | 캐시 → Markdown 변환 |
| 시행일 증분 | `python -m core.enforcement_update --corpus laws\|admrules` | compiler 시행일 기준본을 부분 빌드와 접미 재생으로 갱신 (README 참조). 운영은 쓰지 않음, 매일 전체 재빌드(#64) |
| 행정규칙 원본 복원 | `python -m core.enforcement_update --corpus admrules --originals DIR --restore-originals` | 게시 원본 보관소를 채우고 상태 ref만 갱신 (README "행정규칙 게시 원본 보관소") |
| 행정규칙 원본 보존 재빌드 입력 | `python -m core.enforcement_update --corpus admrules --repo BARE --cache DIR --originals DIR --assemble-input NEW_DIR` | 게시 원천은 보관 원본, 그 밖은 캐시 바이트로 전체 빌드 입력 폴더를 만듦 (README "행정규칙 게시 원본 보관소") |

## Configuration

### 환경변수

| 변수 | 용도 | 기본값 |
|---|---|---|
| `LAW_OC` | 국가법령정보센터 OpenAPI 키 | (필수) |
| `WORKSPACE_ROOT` | 메타 워크스페이스 루트 | 상위 디렉토리 |
| `LEGALIZE_CACHE_DIR` | 공유 캐시 루트 | `WORKSPACE_ROOT/.cache` |
| `LEGALIZE_KR_REPO` | 법령 데이터 저장소 | `WORKSPACE_ROOT/legalize-kr` |
| `PRECEDENT_KR_REPO` | 판례 데이터 저장소 | `WORKSPACE_ROOT/precedent-kr` |
| `ADMRULE_KR_REPO` | 행정규칙 데이터 저장소 | `WORKSPACE_ROOT/admrule-kr` |
| `ORDINANCE_KR_REPO` | 자치법규 데이터 저장소 | `WORKSPACE_ROOT/ordinance-kr` |
| `LAW_API_REQUEST_DELAY_SECONDS` | API 호출 간격(초). `REQUEST_DELAY_SECONDS`를 정함 | `core/config.py`에 적힌 값 |

### core/config.py 주요 설정

값의 정본은 `core/config.py`입니다. 문서에는 요청과 병렬 처리의 기본값을 숫자로 적지 않습니다.

- `REQUEST_DELAY_SECONDS`: API 호출 간격(초, thread-safe throttle)
- `MAX_RETRIES`: 첫 요청이 실패한 뒤의 재시도 횟수
- `BACKOFF_BASE_SECONDS`: 재시도 대기 시간의 기준(초)
- `CONCURRENT_WORKERS`: 병렬 worker 수. `--workers`를 주면 그 값을 씁니다.
- `BOT_AUTHOR = "legalize-kr-bot <bot@legalize.kr>"`: 자동 커밋 author

## CI/CD

### 정기 워크플로

실행 시각, 명령과 단계의 정본은 `.github/workflows/`입니다. 워크플로를 바꾸면 이 표도 함께 고칩니다. `README.md`는 이 절을 가리킵니다.

| 워크플로 | 예약 시각(KST) | 실행 명령 | 명령 뒤의 검증과 게시 |
|---|---|---|---|
| `daily-laws-update.yml` | 매일 19:00 | `python -m laws.update --days 14 --backfill-missing-from-cache` | `laws.validate`, `laws.audit_cache_vs_repo`, `laws.audit_history_vs_git`, `laws._ci.delta_gate`를 차례로 통과하면 `legalize-kr` push. 명령이 종료 코드 3(나머지를 게시하고 metadata를 저장했으며, 일부가 실패하거나 보류됨)으로 끝나도 여기까지 실행하고 마지막 단계에서 실패로 끝남 |
| `daily-precedent-update.yml` | 매일 20:00 | `python -m precedents.update --days 180 --id-overlap 2000 --id-probe-horizon 500 --refresh-recent` | 파일 이름 길이(255바이트) 점검, `core.git_index`로 index를 확인하며 `metadata.json`과 `stats.json` 추적 해제, 둘 다 통과하면 `precedent-kr` push. 명령이 실패해도 여기까지 실행하고 마지막 단계에서 실패로 끝남 |
| `daily-admrule-update.yml` | 매일 21:00 | `python -m admrules.update --repo "$ADMRULE_KR_REPO" --days 14 --commit` | `admrules.validate`를 통과하면 `admrule-kr` push |
| `daily-ordinance-update.yml` | 매일 22:00 | `python -m ordinances.update --repo "$ORDINANCE_KR_REPO" --days 14 --commit` | `ordinances.validate`를 통과하면 `ordinance-kr` push. 명령이 종료 코드 3(확인하지 못했거나 한도를 넘은 자치법규만 빼고 나머지를 게시함. `ordinances/README.md`의 "증분 수집" 절 참고)으로 끝나도 같은 검증과 push를 한 뒤 실패로 끝남 |
| `daily-cache-refresh.yml` | 매일 23:00 | 아래 캐시 수집 명령 네 개 | 캐시 크기 요약, `cache.baseline`으로 파일 수 회귀 점검, 기준선 artifact 보관, 수집 실패 집계. 데이터 저장소에 push하지 않음 |

- cron은 UTC로 적혀 있습니다. 표의 시각은 9시간을 더한 값입니다.
- 표의 검증 명령은 모듈 이름만 적습니다. 옵션은 워크플로 파일에서 확인합니다.
- 다섯 워크플로는 동시 실행 그룹 `workspace-cache`를 함께 써서 한 번에 하나만 실행됩니다. 앞 작업이 길어지거나 GitHub 예약이 지연되면 예약 시각보다 늦게 시작합니다.
- Actions 밖에서 직접 실행한 명령은 이 그룹에 들지 않아 정기 실행과 겹칠 수 있습니다. 같은 캐시나 실패 원장을 쓰는 수동 작업은 예약 시각을 피하고, 실행 중이거나 대기 중인 워크플로가 없는지 확인한 뒤 시작합니다. 예약 시각 직후에는 지연된 실행이 아직 목록에 없을 수 있으므로, 그날의 실행이 끝난 것을 확인합니다.

워크플로는 명령을 실행하기 전에 다음을 준비합니다. 순서는 워크플로마다 조금 다릅니다.

1. 필요한 데이터 저장소와 이 저장소를 `LEGALIZE-KR-WORKSPACE-ROOT/` 아래에 checkout
2. `LEGALIZE_CACHE_DIR` secret으로 주입된 영속 캐시를 `LEGALIZE-KR-WORKSPACE-ROOT/.cache`에 심볼릭 링크로 연결
3. 러너 Python 버전 확인, venv 생성과 의존성 설치
4. 데이터 저장소에 push하는 네 워크플로는 git 작성자 설정, `daily-cache-refresh.yml`은 디스크 여유 점검

`daily-cache-refresh.yml`은 다음 명령을 차례로 실행합니다. 하나가 실패해도 나머지를 실행하고, 마지막 단계에서 워크플로를 실패로 끝냅니다. 워크플로 파일의 `env`가 법령 명령의 요청 간격(`LAW_API_REQUEST_DELAY_SECONDS`)과, 행정규칙과 자치법규 명령이 검사하는 일일 요청 예산(`LAW_API_DAILY_BUDGET`)을 정합니다. 이 값 없이 직접 실행하면 코드의 기본값이 적용됩니다. `daily-admrule-update.yml`도 같은 장부를 쓰므로 예산 값을 같게 둡니다.

행정규칙 명령은 게시된 옛 문서를 읽으므로 `admrule-kr`을 필터 없이 checkout합니다. 러너에 `filter: blob:none`으로 만든 `admrule-kr` 폴더가 남아 있으면 필터 설정이 이어지고, 같은 폴더를 쓰는 `daily-admrule-update.yml`은 부분 복제 저장소라며 멈춥니다. 두 워크플로를 켜기 전에 그 폴더를 한 번 지웁니다.

```bash
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt --law-repo "$LEGALIZE_KR_REPO" --workers 5
python -m precedents.fetch_cache
python -m admrules.fetch_cache --published-repo "$GITHUB_WORKSPACE/LEGALIZE-KR-WORKSPACE-ROOT/admrule-kr"
python -m ordinances.fetch_cache --history --display 500 --max-new-details 20000 --published-repo "$GITHUB_WORKSPACE/LEGALIZE-KR-WORKSPACE-ROOT/ordinance-kr"
```

## Commit Convention

### 법령 커밋 (legalize-kr 저장소, 공포일자를 커밋 날짜로 사용)

```
{법령구분}: {법령명} ({제개정구분})

법령 전문: https://www.law.go.kr/법령/{법령명}
제개정문: https://www.law.go.kr/법령/제개정문/{법령명}/({공포번호},{공포일자})
신구법비교: https://www.law.go.kr/법령/신구법비교/{법령명}

공포일자: YYYY-MM-DD | 공포번호: NNNNN
소관부처: {부처명}
법령분야: {분야}
법령MST: {MST}
```

### 인프라 커밋 (이 저장소)

```
feat|fix|chore|docs|ci: 설명
```

## 시험 격리

- 시험은 작업 공간(`WORKSPACE_ROOT`)에 파일이나 폴더를 남기지 않습니다. 쓰는 경로는 모두 `tmp_path` 아래로 돌립니다.
- 시험은 작업 공간의 `legalize-kr`를 읽지 않습니다. `tests/conftest.py`의 `_isolate_shared_state`가 `laws` 모듈의 모듈 수준 경로 중 `LEGALIZE_KR_REPO` 아래인 것을 모두 `tmp_path/unset-legalize-kr` 아래로 돌립니다. 이 폴더는 만들지 않습니다. 저장소가 필요한 시험은 스스로 만들거나 경로를 바꿉니다. 함수 기본 인자에 묶인 경로와 새 Python 프로세스에는 이 격리가 닿지 않습니다.
- 시험은 외부 네트워크를 쓰지 않습니다. `tests/network_guard.py`가 loopback과 `AF_UNIX` 밖의 연결, 전송과 이름 풀이를 막고, 시도한 주소와 호출 위치를 적어 그 시험을 실패시킵니다. 제품 코드나 작업 스레드가 예외를 잡아도 시험이 끝날 때 실패합니다. 시험이 끝난 뒤의 스레드가 시도하면 그때 도는 시험이나 세션 끝에서 실패합니다. 세션 끝의 검사보다 늦은 시도는 막기만 하고 실패로 만들지 못합니다. 소켓의 `connect`나 `sendto`에 호스트 이름을 직접 넘기면 이름 풀이가 검사보다 먼저 일어나므로 잡지 못할 수 있습니다. 제품 코드에는 그런 호출이 없습니다. 시험이 띄운 새 Python 프로세스와 다른 프로그램에는 이 차단이 닿지 않으므로, 그런 시험은 요청 함수를 스스로 대체합니다(#193).
- `tests/conftest.py`의 세션 가드가 수집 전과 마지막 시험 뒤의 상태를 대조합니다. 다르면 세션이 오류로 끝나고 메시지에 경로가 나옵니다. 가드가 보는 대상은 다음과 같습니다.
  - 내용과 이름: `_workspace_state`의 목록에 있는 캐시 폴더, checkpoint, 쿼터 원장, 법령 실패 원장, 복구 원장과 잠금 파일
  - 이름만: `CACHE_ROOT` 바로 아래, 이 checkout 전체, `core/config.py`가 정한 저장소 경로. checkout에서 `.git`, `.venv`, `venv`, `.pytest_cache`, `.coverage`, `.coverage.*`는 뺍니다. `__pycache__`는 `PYTHONDONTWRITEBYTECODE`를 지정한 실행에서만 봅니다.
- 가드는 그 밖의 작업 공간 항목을 보지 않습니다. 이미 있던 데이터 저장소의 내부, `images` 캐시의 내부와 자치법규 실패 원장의 내용이 여기에 듭니다. 수집만 하는 실행(`--collect-only`)도 대조하지 않습니다.
- checkout보다 위 폴더에서 시험 경로 없이 실행하면 가드가 수집 단계의 쓰기를 보지 못합니다. 저장소 루트에서 실행합니다.
- `--basetemp`는 작업 공간 밖에 둡니다. 가드가 도는 동안 이 checkout에 다른 파일을 만들면 가드가 실패합니다.
- hypothesis 저장 폴더는 실행마다 새 임시 폴더입니다. 실패 예제를 다음 실행에서 다시 쓰려면 `HYPOTHESIS_STORAGE_DIRECTORY`에 작업 공간 밖의 경로를 지정합니다.

## Key Implementation Details

### 파일 경로 규칙 (laws/converter.py)

- `{법률명} 시행령` → `kr/{법률명}/시행령.md`
- `{법률명} 시행규칙` → `kr/{법률명}/시행규칙.md`
- 접미사 없는 법률 → `kr/{법률명}/법률.md`
- 독립 대통령령 → `kr/{대통령령명}/대통령령.md`
- 경로 충돌 판정 기준: **법령ID** — 같은 법령ID는 부처명이 달라도 동일 법령으로 취급, 항상 같은 파일에 덮어씀
- 진짜 충돌(다른 법령ID가 같은 구조적 경로를 가질 때)만 `시행규칙(총리령).md` 형태 한정자 사용. 그 경로도 다른 법령ID가 쓰면 `시행규칙(총리령)_{법령ID}.md`
- **기본 경로는 그 이름을 먼저 쓴 법령이 가짐**: 이름이 같은 새 법령은 현행이어도 한정자를 씀. 예: 현행 근로기준법은 `kr/근로기준법/법률(법률).md` ([찾는 방법](laws/README.md#법령명의-자식-법령), #64)
- **부처명 변경은 경로에 영향 없음** — 경로는 `법령ID`로만 결정, 부처명은 frontmatter에만 기록

### 파편화 마이그레이션 (laws/migrate_ministry_paths.py)

기존 부처명 파편화 파일(예: `시행규칙(안전행정부령).md` + `시행규칙(행정안전부령).md`)을 통합:

```bash
# 현황 확인 (dry-run)
python -m laws.migrate_ministry_paths

# 실제 적용
python -m laws.migrate_ministry_paths --execute

# 본문 차이가 있는 쌍도 강제 통합
python -m laws.migrate_ministry_paths --execute --force-merge-lossy
```

- 같은 `법령ID`를 가진 같은 디렉토리 내 파일들을 `공포일자` 최신 기준으로 통합
- winner(최신)의 본문 분량이 loser의 30% 미만인 쌍은 `REQUIRES_MANUAL_REVIEW`로 표시하고 기본적으로 건너뜀 (개정으로 인한 정상적인 분량 변화는 통과)
- 법령명 변경(다른 디렉토리, 같은 법령ID)은 별도 보고만 함

### Markdown 변환 규칙 (laws/converter.py)

| 법령 구조 | Markdown | 비고 |
|---|---|---|
| 편/장/절/관 | `#` ~ `####` | 조문내용에서 자동 감지 |
| 조 | `##### 제N조 (제목)` | 항상 h5 |
| 항 | `**N** 내용` | 원문자(①②…) 제거 |
| 호 | `  N\. 내용` (2칸 들여쓰기) | escape 처리 |
| 목 | `    가\. 내용` (4칸 들여쓰기) | escape 처리 |
| 적힌 날까지 시행되는 글 | 조문의 맨 끝, 줄마다 한 문단 | `조문참고자료`에 `아래의 내용`과 `시행됨`이 모두 있을 때만 |
| 부칙 | `## 부칙` 아래 본문 | 공통 들여쓰기 dedent |

### Unicode 정규화

가운뎃점 `·` (U+00B7), `・` (U+30FB), `･` (U+FF65) → `ㆍ` (U+318D)

### 중복 방지

- `core/publication.py`는 현재 HEAD에서 도달 가능한 이력의 실제 본문 identity와 revision으로 게시 여부를 판정한다.
- checkpoint의 `processed_msts`는 처리 힌트이며 본문 게시 증거를 대신하지 않는다.
- 법령 import와 update는 본문을 쓰기 전에 게시 여부와 실제 목적 경로를 검사한다.

### 캐시 안전성

- Atomic write: `tempfile.mkstemp()` → `os.replace()` (core/atomic_io.py)
- Thread-safe throttle: `threading.Lock` (core/throttle.py)
- 긴 파일명: 200바이트 초과 시 SHA256 해시 접미사

### 날짜 처리

- 공포일자 `YYYYMMDD` → `YYYY-MM-DD` 변환 (laws/converter.py)
- 1970-01-01 이전 날짜는 Git epoch 제한으로 1970-01-01로 클램프
- 커밋 시 `+09:00` (KST) 타임존 사용

## 판례 파이프라인

`precedents/` 패키지는 법령과 동일한 국가법령정보센터 API에서 판례(판결문)를 수집하여 캐시합니다.

```bash
# 전체 판례 목록 수집 및 상세 XML 캐시 (최초 실행)
python -m precedents.fetch_cache

# 이전에 수집한 precedent_ids.json 재사용, 목록 재수집 생략
python -m precedents.fetch_cache --skip-list

# 테스트용 (N건만)
python -m precedents.fetch_cache --limit 100

# 병렬 workers 수 조정
python -m precedents.fetch_cache --workers 3
```

> **참고**: 이미 캐시된 항목은 자동으로 건너뜁니다 (모든 실행에서 자동 재개).
> `--skip-list`는 목록 재수집(API 페이지네이션)을 생략할 뿐이며, 상세 XML 캐시 여부와 무관합니다.

**API 엔드포인트**
- 목록: `lawSearch.do?target=prec` (판례 검색, 페이지네이션)
- 본문: `lawService.do?target=prec&ID={판례일련번호}` (판례 전문 XML)

**환경변수**: `LAW_OC` (법령과 동일한 키)

### 판례 파일명 composite grammar (issue #4)

판례 파일은 `{사건종류}/{법원등급}/{COURT}{SEP}{DATE}{SEP}{CASENO}.md` 로 저장됩니다.
하급심 사건번호는 법원별로 발급되어 단일키로는 진정한 unique 가 아니기 때문에
법원명·선고일자·사건번호 합성 키만이 충돌 없이 분리합니다. 단일 진실 원본은
`legalize-pipeline/precedents/converter.py:compose_filename_stem` 입니다.

- 모듈 상단 상수: `SEP = "_"` (single underscore, 가독성 우선),
  `MISSING_DATE_SENTINEL = "0000-00-00"`, `MISSING_COURT_SENTINEL = "미상법원"`,
  `MAX_FILENAME_STEM_BYTES = 180`. `compiler-for-precedent/src/render.rs` 및
  `cli-tools/src/legalize_cli/SEP.py` 와 lockstep 으로 동기화 (3-repo PR 의무).
- `sanitize_case_number` 의 출력에는 `_` 가 정상적으로 포함됩니다 (병합 사건
  `2000나10828_10835_병합` 등). 파일명 파싱은 좌측 anchor 의 `split(SEP, 2)` 로
  수행 — 법원명에는 `_` 가 없고 선고일자는 고정 `YYYY-MM-DD` 포맷이므로 처음 두
  번의 `_` split 이 항상 (법원명, 선고일자) 슬롯을 분리합니다. 이후 잔여 문자열
  전체가 사건번호 슬롯이 됩니다.
- 결측치 정책: 선고일자 누락 → `0000-00-00` (frontmatter 키는 omit 유지),
  법원명 누락 → `미상법원` + CASENO 를 `serial` 로 강제 폴백, 사건번호 누락 → `serial`.
- `cap_caseno_slot` 은 stem byte 길이 초과 시 CASENO 슬롯만 잘라내고 `_{serial}`
  접미사를 붙입니다 — SEP 슬롯은 항상 살아남습니다.
- 사전 게이트: `python -m precedents.preflight_filename_audit --report ...` 로
  N1 (composite collision)·N2 (single-key collision)·SEP 결정·NFC mismatch
  ·cap firing·`판례일련번호` 건전성을 측정. `python -m precedents.dump_oracle
  --output /tmp/oracle.jsonl` 로 Rust 측 byte-equality 검증용 oracle 생성.

### 판례 파일명 capping (`NAME_MAX` 대응)

형사 병합(병합)/분리(분리) 판결은 하나의 판결에 여러 연관 사건이 묶일 때 법원이 모든 사건번호를 쉼표로 연결하여 `사건번호` 단일 필드에 기록한다 (예: `2011고합669, 743, 746, ..., 985-1 (병합) (분리)`). 수십~수백 건이 누적되면 변환된 파일명이 500바이트+가 되어 macOS APFS의 `NAME_MAX=255 bytes` 제한을 넘고, `git checkout` 시 `File name too long` 오류로 작업 트리 체크아웃이 실패한다.

- `precedents/converter.py:cap_filename_bytes(filename, serial)`이 파일명 stem을 UTF-8 기준 **180바이트**로 cap하고, truncation이 일어난 경우 `_{판례일련번호}`를 접미사로 붙인다. UTF-8 문자 경계에서 잘라 깨진 문자를 만들지 않는다.
- `MAX_FILENAME_STEM_BYTES = 180`은 `.md` 확장자와 충돌 해소용 `_{serial}` 접미사(최악의 경우)까지 포함했을 때 255바이트 안에 들어가도록 여유를 둔 값이다.
- `compiler-for-precedent`(Rust 재구현)의 `render.rs:cap_filename_bytes`도 동일 상수·동일 규약을 쓴다. 두 구현의 동등성이 깨지면 재컴파일된 `precedent-kr` 저장소가 API/프론트엔드와 어긋날 수 있으므로 한쪽을 바꿀 때는 양쪽을 같이 바꿔야 한다.
- 업스트림 API가 지나치게 긴 사건번호 나열을 끝에서 `....`로 잘라 보내는 케이스가 있으며(예: `..._초기3461 ....md`), 현재 파이프라인은 이 잘림 흔적을 별도로 정리하지 않고 파일명에 그대로 남긴다.

## API

- **데이터 출처**: [국가법령정보센터 OpenAPI](https://open.law.go.kr)
- **인증**: `LAW_OC` 환경변수 (GitHub Secrets: `LAW_OC`)

## Data Notes

- **다부처 법령**: `소관부처` 필드는 항상 YAML 리스트 형식
- **알려진 제한**: 6개 MST 파싱 불가, 2개 MST 메타데이터 누락 (GitHub Issues 참조)
- **판례 목록/상세 API 불일치 (업스트림)**: `lawSearch.do?target=prec`이 반환하는
  `판례일련번호` 중 약 48,214건(2026-04-09, 전체 171,701건의 약 28%)이
  `lawService.do?target=prec&ID=...`에서 `<Law>일치하는 판례가 없습니다...</Law>`
  응답을 돌려준다. 결정적 업스트림 이슈이며 수집 버그가 아니다. `precedents/api_client.py`
  의 `NoResultError`와 `.cache/precedent/_no_result_ids.txt` 네거티브 캐시로
  격리한다. 이 문구가 없는 다른 응답은 오류로 세고 격리하지 않는다(#208).
  기존 잘못된 캐시는 `python -m precedents.cleanup_no_result`로 이관 가능. 자세한 내용은 루트 `KNOWN_ISSUES.md` §10 참조.

## History Allowlist & Failure Baseline

### 전체 법령 import 불변성 실패 대응

- 에러 메시지의 stem 이름을 검사합니다.
- Unicode/긴 이름 클래스면 `laws/known_empty_history.yaml`에 추가 (추적 이슈, 3~9개월 만료 설정).
- 회귀 클래스면 pagination/fetch 경로 진단 후 추가합니다.

### daily-laws-update.yml 델타 게이트 실패 (exit 1)

- `::error::` 출력에서 `(mst, reason)` 튜플을 읽습니다.
- 기존 MST의 reason이 변경되면 근본원인 진단 필요 (의미 변경).
- 수정 후: `cp "$LEGALIZE_CACHE_DIR/.failed_msts.json" legalize-pipeline/.failure-baseline.json` → pipeline 저장소에 커밋 (legalize-kr 아님).

### 일시적 경고 (::warning::, api_error 24h 내)

- 다음 날까지 지속되지 않으면 조치 불필요.
- law.go.kr 일시적 오류는 예상 잡음입니다.

### allowlist 항목 expiry 임박

- 다음 `fetch_cache` 실행 시 불변성 위반.
- 버그 수정됨 → 항목 제거 또는 만료일 연장 (코드 변경 없는 bump는 안티패턴).

### ::notice::allowlist_orphan

- allowlist stem의 캐시 파일이 없음 → 다음 PR에서 allowlist 항목 제거.

### 기본 규칙

- **기존 실패 분류 후 baseline 갱신**: 현재 실패가 모두 예상 범주에 속함을 확인한 후에만 갱신.
- **파일 위치**: `.failure-baseline.json` → `legalize-pipeline/`; `known_empty_history.yaml` → `legalize-pipeline/laws/`.
- **hash-truncated stem 원래 이름 복구**: `.omc/logs/history-recovery-{date}.txt` 또는 `laws.api_client.search_laws(stem_prefix)`.
- **금지 사항**: 레드 실행에서 baseline 갱신 금지.

### 초기 baseline 시드

청정 복구 뒤 baseline을 처음부터 다시 만들 때 쓴다. `legalize-pipeline/`에서 정기 수집과 같은 캐시와 `legalize-kr`로 진행한다. 정기 수집이나 import처럼 같은 원장에 쓰는 작업이 돌지 않을 때 한다.
`--dry-run`은 실패를 원장에 적지 않으므로 쓰지 않는다. 이 절차의 수집은 `legalize-kr`에 커밋하고 checkpoint를 옮기는 실제 수집이다.

1. 시작 시각을 남기고 `daily-laws-update.yml`의 `Run update`와 같은 명령을 실행한다.

```bash
SEED_START=$(python -c 'import time; print(time.time())')
python -m laws.update --days 14 --backfill-missing-from-cache
```

2. 종료 코드가 0이나 3이고 `Update done: committed=..., errors=..., held=...` 로그가 있는지 확인한다. 3의 뜻은 "정기 워크플로" 절의 표에 있다. 다른 코드이거나 로그가 없으면 baseline을 만들지 않고 원인을 고친 뒤 1번부터 다시 한다. `LAW_OC`가 없으면 수집하지 않고 종료 코드 1로 끝나며 이 로그가 없다.
3. 같은 셸에서 이번 실행이 기록한 실패만 골라 baseline을 쓴다. 캐시의 원장은 바꾸지 않는다. 실패가 없으면 원장 파일이 없어도 빈 baseline이 된다.

```bash
python - "${SEED_START:?}" <<'PY'
import json, sys
from pathlib import Path
from laws.failures import get_failed_msts, get_search_misses

start = float(sys.argv[1])
baseline = {
    "failed_msts": {k: v for k, v in get_failed_msts(strict=True).items() if v.get("failed_at", 0) >= start},
    "search_misses": {k: v for k, v in get_search_misses().items() if v.get("last_attempt_at", 0) >= start},
}
Path(".failure-baseline.json").write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PY
```

4. baseline의 실패가 모두 예상 범주인지 분류한다. 아니면 커밋하지 않고 원인을 고친 뒤 1번부터 다시 한다. `api_error`는 다시 실행해도 남을 때만 예상 범주로 본다.
5. `python -m laws._ci.delta_gate`를 실행한다. `::error::`나 `::warning::`에 나온 항목은 이전 실행이 원장에 남긴 실패다. 재시도해 해소하거나, 예상 범주로 확인한 항목만 baseline에 더한다. `search_misses`는 재시도에 성공해도 원장에 남으므로, 게시를 확인한 이름만 원장에서 직접 지운다. 출력은 종류마다 20건까지만 보이므로, 종료 코드 0과 경고 없음이 될 때까지 되풀이한다.
6. baseline을 pipeline 저장소에 커밋한다. `legalize-kr` 커밋은 `daily-laws-update.yml`의 `Validate`부터 `Report import failures`까지 통과한 뒤 push한다.
