# legalize-pipeline

한국 법령 및 판례 데이터를 수집·변환·검증하는 파이프라인입니다.

> 이 저장소는 [`legalize-kr/legalize-kr`](https://github.com/legalize-kr/legalize-kr)(법령 데이터), [`legalize-kr/precedent-kr`](https://github.com/legalize-kr/precedent-kr)(판례 데이터), [`legalize-kr/legalize-web`](https://github.com/legalize-kr/legalize-web)(웹사이트), [`legalize-kr/compiler`](https://github.com/legalize-kr/compiler)(법령 컴파일러, Rust)와 함께 사용됩니다.

## 패키지 구조

| 패키지 | 설명 |
|--------|------|
| `core/` | 공유 인프라 (HTTP, 스로틀, 원자적 I/O, 카운터) |
| `laws/` | 법령 수집·변환·검증 파이프라인 |
| `precedents/` | 판례 수집 파이프라인 |
| `images/` | 법령 이미지 추출·다운로드 파이프라인 |

자세한 사용법은 각 패키지의 README를 참조하세요.

## 격리 실행의 공유 요청 예산

`core.quota_run.reserved_run(path, run_id, amount)`는 전용 Python 프로세스의 선택 기능입니다. 기본 수집기의 동작은 바뀌지 않습니다. 이 기능은 `core.http.make_request`만 보호합니다. 다른 수집기, 첨부, 이미지, 별도 프로세스의 직접 요청은 통제하지 않습니다. 같은 할당량을 쓰는 소비자 하나라도 통제할 수 없으면 실행하지 마세요.

1. 모든 소비자의 송신을 중단합니다. 진행 중인 요청을 모두 종료하고 사용량에 반영합니다. 기준 확정 후에도 예약에 참여하지 않는 소비자는 중단 상태를 유지합니다.
2. 운영자가 증거를 확인합니다. 공급자의 날짜 귀속 기준, 시간대, 지연 여유가 있는 송신 마감과 당일 사용량 상한이 필요합니다. 근거가 없으면 실행하지 않습니다. 기존 캐시별 장부는 증거가 아닙니다.
3. 같은 호스트에서 모든 참여자가 동일한 로컬 원장 절대 경로와 그 옆의 `.lock` 파일을 사용합니다. 잠금 파일을 교체하지 않습니다. 운영자는 이 잠금 아래 기준을 확정하고 저장합니다. 임시 파일을 fsync하고 원자적으로 교체한 후 부모 디렉터리를 fsync합니다. 원장 자동 생성과 날짜 초기화는 없습니다.
4. 새 프로세스의 첫 요청과 작업자 생성 전에 `with reserved_run(path, run_id, amount):`로 작업을 감쌉니다. `path`는 정규화한 `Path`, `run_id`는 고유한 비밀 없는 식별자, `amount`는 양의 정수입니다. 범위 안에서 모든 작업자를 회수하고 실패를 전파합니다. 프로세스를 재사용하지 않습니다.

원장 JSON은 `baseline`과 `runs` 객체만 갖습니다. `baseline`에는 `zone`(IANA), `stopped`, `drained`, `verified`, `cutoff`(순서대로 중단, 진행 요청 종료, 기준 확정, 송신 마감 시각, 모두 당일 UTC 오프셋 포함 ISO 8601), `control_evidence`, `usage_evidence`, `attribution_evidence`(통제, 사용량, 일자 귀속 증거 참조), `limit`(승인된 안전 한도), `used_upper`(기준 시점 사용 상한)를 넣습니다. 프로그램은 참조의 진위를 검증하지 않습니다. 최초 `runs`는 비어 있습니다. 실행 중 기준 변경과 원장 복원은 금지합니다.

고정 잠금 파일은 마지막 관측 시각과 원장 전체의 체크섬을 보관합니다. 운영자가 최초 기준을 확정할 때만 시각을 ASCII `0`으로 둡니다. 형식은 `시각 공백 SHA256`입니다. 끝에 줄바꿈을 넣지 않습니다. 체크섬은 `원장 원본 바이트 + LF + 시각 바이트`의 SHA256 소문자 16진수입니다. 파일을 동기화하고 최초 생성 시 부모 디렉터리도 동기화합니다. 고의 변조나 두 파일의 동시 롤백은 검출하지 않습니다.

격리 모드는 POSIX `flock`이 필요합니다. 잠금 안에서 체크섬을 검증한 뒤 잠금 파일을 비우고 동기화합니다. 빈 파일은 미완료를 뜻합니다. 원장 교체와 디렉터리 동기화를 마친 뒤에만 새 시각과 체크섬을 기록하고 동기화합니다. 시각은 Unix 초입니다. 요청 준비 뒤 송신 직전과 응답 종료 때도 관측 시각을 공유합니다. 각 관측에서 시각이 증가하지 않으면 중단합니다. 시계 해상도가 낮아 동일 시각이 반복돼도 중단합니다. 검사는 요청 준비 후 HTTP 어댑터에서 수행합니다. 마지막 검사 이후의 프로세스 정지, 연결 지연과 공급자 접수 시각은 제어하지 못합니다. 검사 후 지연을 포함해 귀속 날짜를 보장할 여유가 없으면 실행하지 않습니다. 마감, 역행, 잠금 파일 부재, 미완료 또는 체크섬 불일치 시 자동 복구하지 않습니다. 원장에 정산액이 보여도 유효한 잠금 파일 없이는 사용할 수 없습니다.

실행별 `reserved`는 예약 원금입니다. `settled`가 `null`이면 원금 전액을 묶습니다. 정상 종료 때만 한 번 차감 합계로 바꿉니다. 사용 상한과 모든 실행 부담액을 뺀 잔량만 예약할 수 있습니다. 캐시 적중은 무료입니다. 재시도와 실패도 전송 전에 차감합니다. 격리 모드는 자동 리다이렉트와 환경 프록시를 사용하지 않습니다. 어댑터가 응답 본문까지 받지 못하면 귀속 불명으로 간주합니다. 이때 공유 송신을 차단하고 재시도와 정산을 거부합니다. 완전한 응답을 받은 경우에만 기존 재시도 정책을 적용합니다. 전량 재수신 가능 여부는 별도로 점검합니다.

중단, 시계 이상, 날짜 전환, 귀속 불명, 원장 손상이나 저장 실패 시 송신을 멈춥니다. 미결 예약은 자동 환급하지 않습니다. 복구나 새 날짜 시작 전 전체 소비자를 다시 중단합니다. 이전 미결과 지연 요청의 귀속까지 확인해 새 상한에 반영합니다. 확인할 수 없으면 계속 중단합니다.

### 행정규칙 격리 실행의 한도 거부

기게시 상세 결손을 일괄 확인할 때는 장부를 차감하지 않습니다. 재시도는 별도 예약하지 않습니다. 각 송신 직전에 예약 잔량과 미결 상태를 먼저 검사하고 일일 한도를 확인합니다. 양쪽이 동시에 소진되면 예약 오류(`QuotaError`)를 우선합니다. 행정규칙 전용 `charge_daily`만 이 순서를 사용합니다. 일반 `on_attempt`는 예약 승인 전에 호출할 수 있으므로 송신 횟수를 의미하지 않습니다.

정상 한도 거부는 해당 시도의 양쪽 사용량을 늘리지 않습니다. 예약 부족은 봉인을 건드리지 않고, 일일 한도 거부(`DailyLimitExceeded`)는 정상 재봉인 후 전파합니다. 실행 중 이 거부만으로 `failed`가 설정되지 않습니다. 예외가 `reserved_run` 밖으로 전파되면 정산하지 않고 예약 원금 전액을 미결로 유지합니다. 종료 시에는 정상 종료를 포함해 `failed=True`로 객체 재사용을 막습니다. 이 값만으로 공유 봉인 상태를 판정하지 않습니다.

예약 검사 중 일일 장부 저장이 실패하면 송신하지 않습니다. 공유 봉인이 무효로 남아 다른 실행도 차단합니다. 두 파일과 전송은 단일 트랜잭션이 아닙니다. 교체 후 오류가 나면 일일 차감이 남을 수 있습니다. 임의 장애에 자동 환급하지 않습니다. 일일 잠금은 같은 프로세스 안의 작업자만 직렬화합니다.

## 빠른 시작

### 1. 설정

Python 3.11.5 이상이 필요합니다.

```bash
pip install -r requirements.txt
```

환경 변수 `LAW_OC`에 [국가법령정보센터 OpenAPI](https://open.law.go.kr) 키를 설정합니다:

```bash
export LAW_OC=your-openapi-key
```

또는 `.env` 파일을 생성합니다:

```
LAW_OC=your-openapi-key
```

### 2. 법령 파이프라인

#### 전체 import (최초)

```bash
# 모든 법령
python -m laws.import_laws

# 특정 유형만 (예: 법률)
python -m laws.import_laws --law-type 법률

# 미리보기
python -m laws.import_laws --limit 10 --dry-run

# CSV 파일에서 (API 키 없이)
python -m laws.import_laws --csv /path/to/법령검색목록.csv
```

#### 캐시 수집 (병렬)

```bash
# 모든 현행 법령 + 명시 seed 법령의 상세 XML/개정 이력 캐시
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt

# 워커 수 조절
python -m laws.fetch_cache --refresh-history --history-name-file laws/data/history_seed_names.txt --workers 10

# 테스트 (10건)
python -m laws.fetch_cache --limit 10
```

#### 캐시에서 import (오프라인)

```bash
# API 호출 없이 캐시 사용
python -m laws.import_laws --from-cache
```

#### 증분 업데이트 (수동 실행)

```bash
# 최근 14일
python -m laws.update

# 최근 30일
python -m laws.update --days 30
```

매번 원천의 현행 목록 전체도 확인해, 최근 공포일 검색에 나오지 않는 현행판을 게시합니다. 자세한 규칙은 [laws/README.md](laws/README.md#증분-업데이트-수동-실행)를 참조하세요.

법령 `main`은 각 법령에서 가장 최근에 공포된 판본을 가리킵니다. Markdown 상단 YAML의 `공포일자`와 `시행일자`는 원천이 제공하는 별도 날짜이며, 시행 예정 개정도 공포 시점에 수록합니다.
현재 판본보다 오래된 미수록 판본이 발견되면 갱신을 중단합니다.
캐시에 보존된 판본은 아래의 전체 재빌드에서 공포일 순서에 맞춰 추가합니다.
법령 수록 감사와 판례 import의 중복 확인은 현재 브랜치의 정확한 원천 일련번호를 사용합니다. 보존 브랜치는 이전 판본 복구에 사용할 수 있습니다.

#### 메타데이터 재생성

```bash
# kr/ 스캔 → metadata.json + stats.json
python -m laws.generate_metadata
```

#### 검증

```bash
# YAML frontmatter, Unicode, 정합성 검증
python -m laws.validate
```

#### Git 히스토리 재구성

기존 결과 저장소와 분리한 경로에서 실행하고, 발행 전에 현행 파일과 판본 이력을 비교합니다.

```bash
# 미리보기
python -m laws.rebuild --infra-date "2026-03-30T12:00:00+09:00" --dry-run

# 실행 (~3시간)
python -m laws.rebuild --infra-date "2026-03-30T12:00:00+09:00"
```

### 3. 판례 파이프라인

#### 판례 수집

```bash
# 전체 판례 수집
python -m precedents.fetch_cache

# 이전 목록 재사용
python -m precedents.fetch_cache --skip-list

# 테스트 (100건)
python -m precedents.fetch_cache --limit 100

# 워커 수 조절
python -m precedents.fetch_cache --workers 3
```

정기 갱신(`python -m precedents.update`, `daily-precedent-update.yml`)은 실패한 후보가 하나라도 있으면 통계 줄 뒤 종료 코드 1로 끝납니다. 워크플로는 그 실행의 성공 커밋을 검사한 뒤 push하고 실패로 끝납니다. 자세한 판정은 `precedents/README.md`의 "정기 갱신" 절을 따릅니다.

### 4. 이미지 파이프라인

```bash
# 이미지 추출
python -m images extract

# 이미지 다운로드
python -m images download

# 리포트 생성
python -m images report

# 자세한 내용은 images/README.md 참조
```

### 누락 이력 복구 대기

법령과 행정규칙은 후행 수집한 과거판을 최신 본문 위에 덮어쓰지 않습니다. 과거 후보를 출력 저장소 옆의 전용 원장에 남기고 최신 후보를 계속 처리합니다. 복구 대기는 성공이나 api_error가 아니며 대기가 남으면 실행은 비영 종료합니다. 원장, snapshot 안전장치와 별도 복구 절차는 `laws/README.md`와 `admrules/README.md`를 따릅니다. 실제 전량 복구는 이 변경에서 수행하지 않습니다.

### 5. 별표와 별지 첨부 원문 (선택)

법령, 행정규칙, 자치법규의 별표와 별지 원문을 첨부 캐시에 받고 [kordoc](https://www.npmjs.com/package/kordoc)으로 Markdown으로 바꿉니다.
원문 바이너리는 캐시에만 둡니다. 데이터 저장소에는 변환한 Markdown만 들어갑니다.
기본 빌드는 첨부 캐시를 읽지 않으며 출력도 바뀌지 않습니다.

```bash
# kordoc 설치 (또는 KORDOC_BIN에 실행 파일 경로 지정)
npm install -g kordoc@4.25.56

# 1. 원문 수집: 대상은 --id(반복), --ids-file, --limit N, --all 가운데 정확히 하나
python -m laws.attachments fetch --limit 10
python -m admrules.attachments fetch --id 2100000012345
python -m ordinances.attachments fetch --ids-file ids.txt --retry-failed --delay 1.0

# 2. 변환: kordoc --no-ocr 실행, 파일당 제한 시간 기본 120초
python -m laws.attachments convert --limit 10 --kordoc /path/to/kordoc --timeout 120

# 3. 상태별 건수 확인
python -m laws.attachments status --limit 10
# 저장한 그림까지 확인
python -m laws.attachments status --limit 10 --images

# 4. 빌드: --attachments를 켜면 첨부 상태와 변환 본문을 판 본문에 기록
python -m laws.import_laws --from-cache --attachments
```

- ID는 각 코퍼스의 캐시 키를 그대로 씁니다. 법령은 `detail/{MST}.xml`의 MST, 행정규칙은 `admrule/`과 `admrule/retired/`의 일련번호, 자치법규는 `123`과 `history/456` 형식입니다. `--limit N`은 문자열 정렬 순서로 앞 N개를 고릅니다.
- 순서는 `fetch`, `convert`, 빌드입니다. 빌드는 그 시점의 캐시 상태로 판을 렌더링합니다.
- `--attachments`는 `laws.import_laws`, `laws.rebuild`, `laws.update`, `admrules.import_admrules`(`admrules.rebuild`), `admrules.update`, `admrules.fetch_cache`(`--published-repo` 비교), `ordinances.import_ordinances`(`ordinances.rebuild`), `ordinances.update`, `ordinances.restore`에 있습니다.
- 옵션을 켜면 첨부파일 항목마다 `원문키`, `원문상태`(`링크오류`, `미수집`, `수집실패`, `수집됨`), `원문sha256`, `원문크기`, `원문형식`, `원문실패사유`, `변환상태`(`미변환`, `변환실패`, `변환됨`), `변환실패사유` 가운데 해당하는 키가 붙습니다. 변환됨 항목이 있으면 본문 끝에 `## 첨부` 절과 항목별 `### {제목}` 절을 덧붙입니다.
- 첨부 캐시 기록이 손상됐거나 `converted.md`가 `convert.json`과 다르면 빌드는 `AttachmentCacheError`로 멈추고 0이 아닌 종료 코드로 끝납니다. 그 판은 실패 원장(`.failed_msts.json` 등)에 기록하거나 격리하지 않습니다.
  - 행정규칙과 자치법규는 모든 판을 렌더링한 뒤에 커밋하므로 아무것도 커밋하지 않고 멈춥니다.
  - 법령은 판마다 렌더링하고 커밋하므로 손상된 판에서 멈춥니다. 그 앞의 판은 이미 커밋되어 있습니다. 캐시를 고친 뒤 새 저장소에서 rebuild합니다.
- `fetch`, `convert`와 빌드를 같은 첨부 캐시에 동시에 돌리지 않습니다. `fetch`와 `convert`는 키마다 잠금을 잡지만 빌드는 잠금을 잡지 않고 읽으므로, 쓰는 도중의 기록을 읽어 손상 오류로 멈출 수 있습니다.
- 첨부 기록의 실패 사유는 정해진 코드만 허용합니다. 수집은 `http_` 뒤 세 자리 숫자이거나 `too_many_redirects`, `redirect_off_host`, `network_error`, `too_large`, `unexpected_encoding`, `empty_body`, `truncated`, `html_error`, `text_error` 가운데 하나이고, 변환은 `unsupported_format`, `converter_error`, `timeout`, `empty_output`, `output_too_large` 가운데 하나입니다. 그 밖의 값과 읽을 수 없는 캐시 경로(파일이 놓인 키 경로, 권한 오류)는 손상으로 보고 빌드를 멈춥니다. 기록 JSON은 컴파일러의 serde_json과 같은 규칙으로 읽습니다. 중첩이 128단계 이상이거나 무한대 수나 짝 없는 서로게이트가 있으면 손상입니다. i64와 u64 범위 밖의 정수와 `-0`은 실수로 읽으므로 알려진 정수 필드에서는 손상이고 추가 필드에서는 허용됩니다.
- 첨부 캐시 루트가 디렉터리로 없으면 빌드는 시작하지 않고 오류로 멈춥니다. 경로를 잘못 주었을 때 모든 항목이 `미수집`으로 기록되는 일을 막습니다. compiler의 `--attachments-dir`도 같습니다.
- `fetch`는 law.go.kr(하위 도메인 포함)의 `flDownload.do?flSeq=` 링크에서 키를 얻고 `https://www.law.go.kr/LSW/flDownload.do?flSeq={키}`로 받습니다. 리다이렉트는 law.go.kr 안에서 3회까지 따릅니다. 리다이렉트 대상은 두 가지로 검사합니다. 첫 `/` 앞의 host에 `?`, `#`, `\`가 있으면 거부합니다. urllib3가 실제로 접속할 host도 law.go.kr 규칙을 지켜야 합니다. 이 검사를 통과하지 못하거나 해석할 수 없는 `Location`은 `redirect_off_host`로 기록합니다. 네트워크 오류, 끊긴 본문, 429, 5xx는 3회까지 시도합니다. 끊긴 본문은 본문이 끝나기 전에 연결이 끊긴 경우입니다. `Content-Length`보다 적게 받은 경우와 chunked 본문이 마지막 청크 전에 끊긴 경우를 모두 포함합니다. 마지막 시도가 끊긴 본문이면 `truncated`로, 그 밖의 연결 오류면 `network_error`로 기록합니다. HTTP 200이어도 알려진 형식이 아닌 본문은 `<`로 시작하면 `html_error`, `Content-Type`이 `text/`나 `application/json`이면 `text_error`로 기록하고 저장하지 않습니다. 다만 응답 헤더 `Content-Disposition: attachment`에 파일 이름이 있으면 원문으로 저장합니다(#187, #234). `<`로 시작하는 본문은 그 이름이 `.htm`, `.html`, `.txt`, `.bak`일 때만 저장합니다. 이렇게 저장한 원문의 형식은 `unknown`입니다. 확인한 원문에서 tif는 그림으로 변환됐고, htm, html, txt, rtf, mht, wmf, exe, bak은 변환 결과가 `unsupported_format`이어서 본문에 별표 내용이 나오지 않습니다. 원천은 파일을 주지 못할 때도 원문의 이름을 붙여 오류 페이지를 보냅니다. 그래서 스크립트가 있고 문서 내용이 없는 페이지와, "요청하신 페이지를 찾을 수 없습니다"나 "웹 보안 정책 위반"이라는 글이 든 HTML은 이름과 상관없이 `html_error`입니다. 다른 글로 오류를 알리는 HTML이 위의 네 이름으로 오거나, HTML이 아닌 오류 글이 이름을 달고 오면 원문으로 저장합니다. 문서 보안(Fasoo)으로 암호화된 hwp는 `<!--`로 시작하므로 `html_error`로 남습니다. 실패 사유(`http_404`, `html_error` 등)는 `meta.json`에 남고, 실패 기록은 `--retry-failed`를 줄 때만 다시 받습니다. 변환 실패 기록도 같습니다. `prepare-new`가 적은 404만 다릅니다(아래 "404의 재요청" 절).
- 변환할 때마다 별도 임시 폴더를 씁니다. kordoc이 만든 그림과 목록 파일의 이름과 내용을 해시해 키 폴더의 `images/<해시>/`에 저장합니다. kordoc JSON의 블록과 Markdown에서 그림 참조의 개수와 순서, 이름이 일치하면 그림 블록에 해당하는 링크만 이 상대 경로로 바꿉니다. 대응이 불분명하면 원문을 유지합니다. JSON을 지원하지 않거나 이번 임시 출력명이 본문에 남으면 변환에 실패합니다. 그림이 바뀌어도 이전 그림 묶음은 덮어쓰거나 지우지 않습니다. 기존 성공 캐시는 그대로 재사용합니다. `fetch`, 빌드와 옵션 없는 `status`는 그림 파일이 바뀌거나 지워진 것을 찾지 않습니다. 이를 찾는 명령은 `status --images`이고, 그 범위와 한계는 아래에 있습니다. 이 처리는 첨부 캐시에만 적용하며 빌드 저장소로 그림을 복사하지 않습니다.
- `convert`는 시작할 때 `kordoc --version`을 확인합니다. 실패하면 아무것도 변환하지 않고 종료 코드 1로 끝납니다.
- `convert`와 `--prepare-attachments`는 kordoc의 상주 변환 프로세스(`kordoc __convert-worker`, `--jobs`가 쓰는 명령) 하나로 여러 파일을 바꿉니다. 파일마다 node를 새로 띄우지 않으므로 빠르고, 변환 함수와 옵션은 `kordoc --no-ocr --format json --image-refs -o`와 같습니다. 상주 프로세스가 성공을 보고하지 않은 파일(실패, 시간 초과, 비정상 종료)은 파일별 `kordoc --no-ocr --format json --image-refs -o`로 다시 변환하고 그 결과로 실패 사유를 정합니다. 제한 시간은 상주 프로세스에서도 파일마다 적용하며 node 기동 시간은 넣지 않습니다. 시간 초과한 상주 프로세스는 종료하고 다음 파일에서 새로 띄웁니다. 그 파일은 파일별 실행을 같은 제한 시간으로 다시 돌리므로 `timeout` 판정까지 제한 시간의 약 두 배가 걸립니다. 상주 프로세스는 200건마다 새로 띄웁니다. 시작 확인에 실패하면 그 실행은 경고 한 줄을 내고 파일별 실행만 씁니다.
- `fetch`, `convert`, `status`는 읽을 수 없는 키(키 경로가 일반 파일이거나 키 디렉터리에 권한이 없는 경우, `file.bin`이나 `converted.md`가 디렉터리이거나 권한이 없는 경우, 손상된 기록)를 건너뛰고 오류로 알린 뒤 나머지 키를 계속 처리합니다. 오류가 하나라도 있으면 종료 코드 1로 끝납니다.
- `convert`는 성공 기록이 있어도 `converted.md`가 없거나, sha256과 크기가 기록과 다르거나, UTF-8이 아니면 다시 변환합니다. `status`는 그런 키를 `손상`으로 세고 빌드도 그 키에서 멈춥니다.
- `status --images`는 저장한 그림 폴더도 확인합니다(#194). 읽기만 하고, 해시 이름의 폴더는 그림을 모두 읽으므로 정기 수집, 빌드와 `--prepare-attachments`는 이 확인을 하지 않습니다. 옵션이 없으면 출력과 종료 코드에 그림이 들어가지 않습니다.
  - 이름이 해시인 폴더는 내용의 해시를 이름과 대조합니다. #35 전에 변환한 폴더(`.converted.md.tmp-*`)는 이름이 해시가 아니므로 내용을 대조하지 않고 수를 세며, 본문이 가리키는 그림을 읽을 수 있는지만 봅니다. #218에서 이름을 해시로 바꾸기 전에는 법령과 행정규칙의 폴더가 대부분 여기에 듭니다.
  - 변환된 본문의 그림 링크가 가리키는 파일이 없거나 읽을 수 없으면 손상입니다. 옛 이름의 폴더도 같습니다. 본문에 링크가 없는 폴더가 통째로 지워진 것은 찾지 못합니다.
  - `images/` 바로 아래에 폴더가 아닌 파일이 있어도 문제로 알리지만 폴더 수에는 넣지 않습니다. `그림폴더`는 저장된 폴더 수, `그림폴더(대조하지 않음)`은 그 가운데 옛 이름의 폴더 수, `그림손상`은 문제가 있는 키 수입니다. 문제가 있으면 키, 문서 ID와 경로를 오류로 알리고 종료 코드 1로 끝납니다.
  - 고치기: 빌드와 다른 첨부 작업을 멈추고 키 폴더(`attachments/<키 끝 세 자리>/<키>/`)를 따로 복사해 둡니다. 오류에 나온 그림 폴더가 있으면 지우고, 같은 키의 `convert.json`도 지운 뒤 `convert --id <문서 ID>`를 실행합니다. `convert.json`이 남아 있으면 본문이 정상이라 `convert`가 건너뜁니다. kordoc은 지우기 전 `convert.json`의 `converter`와 같은 판을 씁니다. 끝나면 `status --id <문서 ID> --images`로 확인합니다.
  - 고친 뒤 `converted.md`를 복사해 둔 것과 비교합니다. 옛 이름의 폴더는 다시 변환하면 링크가 해시 이름으로 바뀌므로 본문이 달라집니다. 본문이 달라지면 별표를 넣은 저장소의 그 문서도 달라집니다. 별표를 넣은 시행일 증분은 이 변경을 거부하므로 전체를 다시 빌드해야 합니다.

#### 새 판의 첨부 준비 (`prepare-new`)

법령과 행정규칙에서, 첨부 준비를 아직 마치지 않은 상세만 골라 받고 변환합니다(#197). 시행일 전체 빌드 전에 매일 돌리는 명령입니다. 본문의 첨부 렌더링은 켜지 않습니다.

```bash
python -m laws.attachments prepare-new
python -m admrules.attachments prepare-new
python -m laws.attachments prepare-new --list   # 대상만 출력. 아무것도 바꾸지 않음
python -m laws.attachments prepare-new --all    # 요청과 변환 없이 모든 상세를 확인해 장부를 새로 만듦
```

- 장부는 첨부 캐시 루트의 `prepared-<코퍼스>.tsv`입니다. 첨부 준비를 마친 상세의 원천 상대 경로와 sha256을 한 줄에 적습니다. 지금 내용이 장부와 다르거나 장부에 없는 상세가 대상입니다. 같은 경로가 여러 번 있으면 마지막 줄을 쓰고, sha256 자리의 `-`는 기록을 지웠다는 뜻입니다.
- 바뀐 상세는 `core/enforcement_update.py`의 `SourceDigests`로 찾습니다. 크기, 수정 시각, 상태 변경 시각과 inode가 같으면 저장한 sha256을 씁니다. 이 값은 같은 폴더의 `source-digests-<코퍼스>.json`에 있고 지워도 다시 만듭니다. 처음 실행은 모든 상세를 읽습니다. 끊겨도 저장한 값은 다시 계산하지 않습니다. `--list`는 값을 저장하지 않으므로, 첫 `prepare-new` 전에 돌리면 매번 모든 상세를 읽습니다.
- 첨부가 모두 `변환됨`, `변환실패`, `수집실패`, `링크오류` 가운데 하나이면 장부에 적습니다. 일시 오류로 기다리는 첨부가 있는 상세는 적지 않고 다음 실행이 다시 봅니다. 다시 요청할 404가 있는 상세도 같습니다. 일시 오류의 기준, 3일의 기다림과 무응답 한도는 아래 자동 첨부 준비와 같습니다. 한 실행에서 같은 첨부는 한 번만 시도하고, 404이면 끝에 한 번 더 시도합니다.
- 요약 줄의 `pending`은 기다리는 첨부 때문에 장부에 적지 않은 상세의 수, `pending_attachments`는 다음 실행이 다시 요청할 첨부의 수입니다. 다시 요청할 404는 `failures`의 `수집실패:http_404`에도 셉니다.
- 읽을 수 없는 상세와 손상된 첨부는 오류로 알리고 나머지를 계속합니다. 오류가 있을 때만 종료 코드가 1입니다. 기다리는 첨부가 남은 것과 무응답 한도에서 멈춘 것은 오류가 아닙니다.
- 장부가 없거나 줄이 손상됐으면 요청하기 전에 멈춥니다. 끝까지 적히지 않은 마지막 줄은 무시하고, 다음에 장부를 쓸 때 잘라 냅니다.
- 처음 장부는 `--all`로 만듭니다. 장부에 로컬 경로와 시각이 없으므로, 캐시의 사본에서 만든 장부를 원래 캐시에도 쓸 수 있습니다. `--all`은 첨부의 `meta.json`, `convert.json`, `converted.md`만 읽습니다. 다음 두 경우에는 `--all`을 다시 돌립니다. 사본으로 장부를 만드는 동안 원래 캐시에서 `--retry-failed`를 돌린 경우와, 상세에서 첨부 링크를 읽는 코드가 바뀐 경우입니다. 장부는 상세의 내용만 비교하므로 두 변화를 알지 못합니다.
- `fetch`, `convert`의 `--retry-failed`와 update의 `--retry-failed-attachments`는 고른 상세를 장부에서 먼저 지웁니다. 그래서 도중에 끊겨도 `prepare-new`가 그 상세를 다시 확인합니다. 도중에 끊기면 같은 명령을 다시 끝까지 돌립니다. 그 사이 원천이 고른 상세의 첨부 링크를 바꿨으면, 같은 첨부를 쓰는 다른 상세에 변환되지 않은 첨부가 남을 수 있습니다. `prepare-new`는 이 첨부를 찾지 못하므로 `convert --all`로 마칩니다. 장부에 적은 뒤 밖에서 지워지거나 손상된 첨부는 찾지 못합니다. 빌드가 알린 첨부를 고친 뒤 그 상세를 `--retry-failed`로 다시 고릅니다.
- 다른 수집, 첨부 명령과 동시에 돌리지 않습니다. 정기 실행에서는 수집과 같은 잠금 안에서 돌립니다.
- 재현: `python -m pytest tests/test_core/test_attachment_ledger.py --basetemp=<새 전용 경로>`.

#### 404의 재요청

원천은 있는 첨부에도 가끔 404를 줍니다. 전에 404였던 첨부를 나중에 다시 요청하니 대부분 받아졌습니다(#248). 404는 게시를 멈추지 않습니다.

- **같은 실행의 끝:** `fetch`, `prepare-new`, `--prepare-attachments`는 처음 404인 첨부를 기록하지 않고, 나머지 첨부를 모두 시도한 뒤 한 번 더 요청합니다. 다시 404이거나 일시 오류이면 `http_404`로 적습니다. 무응답 한도에 닿았으면 더 요청하지 않고 `http_404`로 적습니다. 도중에 끊기면 기록이 없으므로 다음 실행이 새 첨부로 보고 받습니다. 요청하지 못한 첨부가 남아 멈춘 `--prepare-attachments`도 같습니다.
- **다음 실행(`prepare-new`만):** `prepare-new`는 404 기록에 첫 실패 시각(`first_failed_at`)을 함께 적습니다. 첫 실패부터 3일이 지난 뒤의 시도도 받지 못할 때까지 실행마다 다시 요청합니다. 일시 오류가 나와도 404 기록을 유지합니다. 그동안 본문에는 `수집실패`로 나옵니다. 첨부를 받으면 새 장부 줄이 생기고 다음 전체 빌드에 들어갑니다.
- `first_failed_at`이 없는 404는 확정한 실패입니다. `fetch`와 `--prepare-attachments`가 적은 404와 #248 전의 기록이 여기에 듭니다. 다시 받으려면 `--retry-failed`를 씁니다.
- 재요청이 첫 요청 바로 뒤이면 효과가 있는지 확인하지 못했습니다. 받아진 것을 확인한 재요청은 짧아야 10여 분 뒤였습니다. `fetch`로 문서 몇 개만 받았을 때는 시간을 두고 `--retry-failed`로 다시 실행합니다. 법령 update는 문서마다 준비하고 게시하므로 재요청도 문서마다 그 끝에 합니다.
- 늦게 받은 첨부는 문서의 본문을 바꿉니다. 매일 저장소 전체를 새로 만드는 시행일 기준 재빌드에는 문제가 없습니다. 첨부를 켠 공포일 증분이나 시행일 증분과 같은 첨부 캐시에 `prepare-new`를 함께 쓰지 않습니다. 시행일 증분은 게시한 판의 첨부 변경을 거부합니다.

#### update의 자동 첨부 준비 (기본 OFF)

세 코퍼스의 update는 `--prepare-attachments`로 선택 판의 원문 수집, kordoc 변환과 상태 확인을 순서대로 수행합니다. 이 옵션은 첨부 렌더링도 켭니다. 기존 `--attachments`는 캐시 렌더링만 수행합니다.

- 첨부 하나의 실패로 코퍼스의 게시를 멈추지 않습니다. 준비한 상태에 따라 다음과 같이 처리합니다(#188).

  | 상태 | 처리 |
  |---|---|
  | 링크오류, 변환실패, 응답을 받은 수집실패(`http_404`, `html_error`, `empty_body` 등) | 상태를 적고 게시 |
  | 링크가 없는 첨부 | 본문에 표시하지 않고 게시. compiler와 같음 |
  | 일시 오류(`network_error`, `truncated`, `http_429`, `http_5xx`) | 게시하지 않고 비영 종료. 다음 실행이 다시 받음 |
  | 손상된 첨부 캐시, 시작할 수 없는 kordoc | 게시하지 않고 비영 종료 |
  | 요청이 실패한 행정규칙 상세 | 부분 갱신(`--limit`, `--knd`, `--org`)은 그 판을 빼고 나머지를 게시한 뒤 1로 종료. 전체 실행은 게시하지 않고 비영 종료. 알려진 실패로 등록한 상세와 원천이 무결과로 답한 상세는 다르게 처리함(#301, `admrules/README.md`의 "받지 못한 상세" 절 참고) |
  | 읽을 수 없는 상세 | 행정규칙은 게시하지 않고 비영 종료. 자치법규는 그 판을 오류로 세고, 같은 자치법규의 더 새 판은 기다리고, 나머지 자치법규를 게시한 뒤 1로 종료(`ordinances/README.md`의 "앞 판의 실패" 절 참고). 법령은 그 판을 실패 원장에 적고, 같은 법령의 뒤 판은 보류하고, 나머지 법령을 게시. 종료 코드는 `laws/README.md`의 "게시 단계의 보류" 절 참고 |

- 일시 오류의 분류는 `core/attachments.py`의 `is_transient_fetch_reason` 한 곳에 있습니다. 기다리는 첨부는 키 폴더의 `fetch_pending.json`에 첫 실패 시각과 사유를 적고 `meta.json`을 만들지 않습니다. compiler와 시행일 증분은 이 첨부를 `미수집`으로 읽습니다.
- 첫 실패부터 3일이 지난 뒤의 시도도 일시 오류이면 `meta.json`에 실패를 적고 `수집실패`로 게시합니다. 마지막 시도 없이 확정하지 않습니다.
- 일시 오류가 있어도 나머지 첨부를 시도합니다. 연결하지 못했거나 본문을 받다가 멈춘 실패(`network_error`)는 하나에 몇 분이 걸릴 수 있으므로, 한 실행에서 10개가 되면 더 요청하지 않습니다. 법령은 문서마다 따로 세지 않고, 이번에 시도해 실패로 확정한 첨부도 셉니다. 전에 확정한 기록을 읽기만 한 첨부는 세지 않습니다. 요청할 첨부가 남았으면 비영 종료합니다. 그런 첨부가 10개를 넘고 3일 이상 이어지면 뒤의 첨부는 앞의 첨부가 확정된 다음에 기다리기 시작하므로 게시가 3일보다 오래 막힐 수 있습니다. 로그에 첨부 번호, 문서, 사유와 첫 실패 시각을 남깁니다.
- 끝날 때 `<코퍼스> attachment failures in the selected documents: ...` 한 줄에 첨부 준비를 마친 판의 실패 수와 사유를 적습니다. 링크가 없는 첨부는 실패로 세지 않고 `without a link`에 따로 적습니다. 일시 오류로 끝나면 이 줄은 앞서 게시한 판이 있을 수 있는 법령에만 있습니다. 이때 기다리는 첨부가 있는 판의 실패는 빠지고, 준비를 마쳤지만 게시하지 않은 판의 실패는 들어갑니다. 행정규칙은 현행 전체를 선택하므로 전에 게시한 실패도 셉니다.
- 확정한 실패는 정기 수집이 다시 시도하지 않습니다. 404도 같은 실행의 끝에 한 번 더 요청한 뒤 확정합니다("404의 재요청" 절). 새 판이 실패 기록이 있는 첨부를 함께 써도 다시 받지 않고 `수집실패`로 게시합니다. 그래서 첨부 때문에 게시한 본문이 바뀌지 않습니다. 나중에 받을 수 있게 된 첨부는 재구축에서 반영합니다.
- `--retry-failed-attachments`는 확정한 실패도 다시 시도합니다. 게시한 본문과 캐시가 달라질 수 있으므로 정기 수집에서 쓰지 않습니다. 네트워크 요청의 제한된 내부 재시도는 기존 fetch 정책을 따릅니다.
- `fetch` 명령은 일시 오류도 바로 실패로 확정하고 `fetch_pending.json`을 지웁니다. 전체 빌드는 `fetch`, `convert`, 빌드 순서로 실행해 `미수집`을 남기지 않습니다.
- 재현: `python -m pytest tests/test_core/test_attachment_failure_publication.py --basetemp=<새 전용 경로>`. 세 코퍼스의 게시, 다음 실행과 손상 캐시를 검사합니다. compiler 출력과의 대조는 아래 compiler 기준본 인수 절의 세 환경 변수가 필요합니다.
- 행정규칙의 연혁 판은 조회 기간(`--days`)에 든 판만 다시 선택합니다. 행정규칙의 현행 판은 매번 모두 선택합니다. 실행이 여러 날 실패했으면 `--days`를 그만큼 늘려 다시 실행합니다. 자치법규는 게시된 판보다 새것이면 기간과 관계없이 선택합니다. 법령은 마지막 성공일부터 조회합니다.
- 변환기는 `--kordoc` 또는 `KORDOC_BIN`을 사용합니다. `--attachment-timeout`의 기본값은 기존 convert와 같은 120초입니다.
- 성공 캐시는 재사용합니다. 준비를 마친 판에는 `미수집`과 `미변환`이 남지 않습니다. OFF와 렌더링 전용 모드의 출력은 그대로입니다.
- 자치법규 첨부 준비와 import는 같은 저장 유형 판정을 사용합니다. 저장 제외 유형의 첨부는 준비하지 않으므로 정상 조례의 게시를 막지 않습니다.
- 법령은 상세, 필터와 과거판 검사를 마친 MST를 준비합니다. 준비하지 못한 판의 성공 checkpoint와 최종 cursor는 기록하지 않습니다. 앞서 커밋한 다른 판은 되돌리지 않습니다. 일시 오류가 나온 뒤의 MST는 게시하지 않고 첨부만 시도합니다. `--dry-run`은 첨부 캐시를 만들거나 쓰지 않습니다.
- 행정규칙은 snapshot 확정 뒤 import 대상과 snapshot 현행 일련번호의 합집합을 준비합니다. 상세를 받지 못한 판은 뺍니다. 준비는 import와 최종 현행 트리 비교보다 먼저 끝납니다. snapshot 작성 중 기존 재조회는 유지합니다.
- 자치법규는 상세 수신 뒤 유보 판과 no-result를 제외한 실제 import 대상을 준비합니다. 해석하지 못하거나 일련번호가 다른 상세의 판은 준비하지 않고 import가 오류로 셉니다(#291). 준비와 import는 historical 캐시를 우선하며 일련번호가 일치하는 legacy 캐시만 fallback으로 읽습니다.

운영 runner와 스케줄은 변경하지 않았습니다. 새 모드 전환과 실제 구축은 미완료입니다. 전환에는 별도 승인이 필요합니다. 새 ON 저장소는 기존 OFF 저장소와 분리해 구축합니다. 구축 전 원천 및 첨부 캐시 쓰기를 중지하고 상태를 고정합니다. quota, 디스크 용량과 메모리 예산을 확정한 뒤 현행 본문과 이력을 검증합니다. 검증 뒤 작업 checkout과 checkpoint를 일관되게 교체합니다. 실패하면 기존 저장소와 checkpoint로 복구합니다.

기존 판의 첨부 재시도는 이미 게시한 Git 본문을 갱신하지 않습니다. 누락 상태를 반영하려면 새 저장소에서 rebuild가 필요합니다. 시행일 기준본 일일 증분은 게시 판본의 본문을 바꾸는 첨부 변경을 거부합니다("첨부 ON 기준본" 절). 이미 ON 모드로 게시한 판의 파일 교체나 원문 변경도 이 옵션이 자동 허용하지 않습니다.

모의 회귀 검사는 저장소 루트에서 다음 명령으로 실행합니다. `--basetemp`에는 매 실행마다 작업 공간 밖의 새 작업 소유 경로를 지정합니다. 시험은 네트워크와 변환기를 모의 구현으로 대체합니다.

```bash
python -m pytest tests/test_core/test_attachments.py tests/test_laws tests/test_admrules tests/test_ordinances --basetemp=/path/to/new-owned-test-dir
```

별도 lint 또는 build 게이트는 이 첨부 변경에 정의하지 않았습니다.

#### 저장소 모드 불변식

한 데이터 저장소는 처음 빌드한 모드(첨부 켬 또는 끔)를 이후 모든 rebuild와 update에서 그대로 씁니다.
매일 옵션 없이 update하는 운영 저장소는 첨부를 끈 모드입니다. 모드를 바꾸려면 새 저장소를 rebuild합니다.
모드를 섞으면 같은 판이 다른 바이트로 렌더링됩니다.
행정규칙 update는 현행 트리를 다시 렌더링해 비교하므로 모드가 다르면 모든 첨부 규칙을 변경으로 판정합니다.
`admrules.fetch_cache --published-repo`도 게시 트리를 다시 렌더링해 비교하므로 그 저장소의 모드에 맞춰 `--attachments`를 주거나 뺍니다.

#### 첨부 상태 반영 시점

첨부 상태는 그 판을 렌더링할 때 정해집니다.

- 법령과 자치법규 update는 이미 게시한 판을 다시 렌더링하지 않습니다. 게시 뒤의 `fetch`와 `convert` 결과는 rebuild(또는 compiler 빌드)에서 반영됩니다.
- 행정규칙 update는 현행 트리를 다시 렌더링해 비교합니다. 게시 뒤 첨부 상태가 바뀐 규칙은 다시 조회하고 현행 문서를 고칩니다. `--commit` 경로는 표식 없는 `현행 트리 생성` 커밋을 만들며 이력의 옛 본문은 그대로입니다.
- 같은 모드에서 첨부 상태가 그대로면 다시 조회하지 않습니다.

## 캐시 구조

```
LEGALIZE-KR-WORKSPACE-ROOT/
  legalize-pipeline/              # 이 저장소
  legalize-kr/
    kr/{법령명}/                  # 법령 Markdown 파일
    metadata.json                 # 법령 인덱스 (자동 생성)
    stats.json                    # 통계 (자동 생성)
  precedent-kr/                   # 판례 Markdown 저장소
  admrule-kr/                     # 행정규칙 Markdown 저장소
  ordinance-kr/                   # 자치법규 Markdown 저장소
  legalize-web/                   # 웹사이트 저장소
  .cache/
    detail/{MST}.xml              # 법령 상세 API XML
    history/{법령명}.json         # 법령 개정 이력
    precedent/{판례일련번호}.xml  # 판례 상세 API XML
    admrule/{행정규칙일련번호}.xml  # 행정규칙 연혁 상세 XML
    ordinance/{자치법규ID}.xml          # 기존 현행 자치법규 상세 XML
    ordinance/history/{자치법규일련번호}.xml  # 자치법규 연혁 상세 XML
    ordinance/ordinance_history_entries.json  # nw=2 전체 연혁 목록 (상세링크의 OC 매개변수는 저장하지 않음)
    ordinance/unresolved_history.json  # 검증한 원천 CDATA 오류 판본과 마지막 확인 시각
    ordinance/_no_result_serials.txt    # 원천에 없다고 확인된 연혁 일련번호
    ordinance/_held_revisions.json      # 상세 404로 게시를 보류한 자치법규 판
    images/                       # 이미지 캐시
    attachments/{shard}/{flSeq}/  # 첨부 원문 캐시 (shard = flSeq 마지막 세 글자, 짧으면 앞을 0으로 채움)
      file.bin                    # 수집한 원문 (수집 성공일 때만)
      meta.json                   # 수집 기록 (성공 또는 실패 사유)
      converted.md                # kordoc 변환 결과 (변환 성공일 때만)
      convert.json                # 변환 기록 (원문 sha256, 변환기 버전, 실패 사유)
    .checkpoint.json              # 법령 처리 상태
    .failed_msts.json             # 법령 실패 ledger
    .held_msts.json               # 마지막 laws.update가 보류한 판의 MST와 이유
```

> **참고**: `WORKSPACE_ROOT`는 메타 워크스페이스 루트입니다. 법령 저장소는
> 기본적으로 `WORKSPACE_ROOT/legalize-kr`, 공유 캐시는 `WORKSPACE_ROOT/.cache`를
> 사용합니다. CI에서는 `LEGALIZE_CACHE_DIR` secret으로 주입된 영속 캐시 경로를
> `WORKSPACE_ROOT/.cache`에 심볼릭 링크합니다.

### 자치법규 상세 XML의 NUL 처리

자치법규 상세 응답은 XML 파서에 넘길 사본에서만 NUL(`0x00`)을 제거합니다. 검색 목록에는 이 처리를 적용하지 않습니다. [상세 조회](ordinances/api_client.py)는 응답 검증을 통과하면 다음 바이트를 반환하고 캐시에 저장합니다.

- NUL만 제거해 파싱에 성공하면 NUL이 들어 있는 응답 바이트를 그대로 저장합니다.
- 엔티티 복구 후 재시도에 성공하면 NUL은 남기고 복구한 바이트를 저장합니다. 예를 들어 CDATA 밖의 `A & B`는 `A &amp; B`로 바뀝니다. NUL이 CDATA 시작이나 끝 구분자 사이에 끼어도 구분자의 NUL과 CDATA 내부 텍스트는 보존합니다.

[core.xml](core/xml.py)은 NUL을 제거한 파싱이 성공할 때마다 `WARNING`을 기록합니다. 상세 조회에서는 `Removed <개수> NUL character(s) from ordin detail ID=<ID> MST=<MST> before parsing`으로 표시합니다. 엔티티도 복구했다면 `Repaired undefined XML entity` 경고가 먼저 나옵니다. 캐시 파일을 그대로 읽을 때는 파싱하지 않지만, 일련번호 확인이나 Markdown 변환 등으로 다시 파싱하면 해당 작업 이름으로 경고가 다시 나올 수 있습니다.

파싱이 끝내 실패하면 두 경고 모두 나오지 않습니다. 복구 후 재시도도 실패하면 NUL을 제거한 첫 파서 입력의 오류 위치를 보고합니다. NUL 문제로 상세 실패 허용 목록에 있던 일련번호는 목록에서 제거했습니다. 연혁 수집에서 해당 상세 XML의 파싱이 다시 실패하면 알려진 실패가 아니라 오류로 집계합니다.

## 기존 캐시 압축 파일

캐시 압축 파일의 주간 배포는 끝났습니다. 공유 캐시는 `daily-cache-refresh.yml`이 매일 갱신합니다.
이전에 배포한 `cache-YYYYMMDD.tar.zst.part*` 분할 압축 파일은 [`legalize-kr/legalize-pipeline` 릴리스 페이지](https://github.com/legalize-kr/legalize-pipeline/releases)에서 받을 수 있습니다.

```bash
# 메타 워크스페이스 루트에서 모든 part 파일을 받은 뒤
mkdir -p .cache
cat cache-YYYYMMDD.tar.zst.part* | zstd -d --long=27 -T0 | tar -xf - -C .cache
# .cache/detail, .cache/history, .cache/precedent, .cache/admrule, .cache/ordinance, .cache/images가 생성됩니다
```

명령에 `-C .cache`가 없는 예전 릴리스 노트가 있습니다. 그 명령은 `.cache/`가 아니라 현재 폴더에 풀고, 파일 이름의 날짜도 실제 파일과 다를 수 있습니다(#146). 묶음 구조는 같으므로 그 릴리스도 위 명령으로 풉니다.

그 후 이 저장소를 체크아웃:

```bash
git clone https://github.com/legalize-kr/legalize-pipeline.git legalize-pipeline
```

## Markdown 변환 규칙

법령 상세 API XML은 다음과 같은 계층 구조를 가집니다:

```
<법령>
  ├── 메타데이터
  ├── 조문단위[]
  │   ├── 조문번호, 제목, 내용
  │   └── 항[]
  │       ├── 항번호, 항내용
  │       └── 호[]
  │           ├── 호번호, 호내용
  │           └── 목[] (하위 구조 없음)
  └── 부칙단위[]
```

Markdown 변환 규칙:

| 구조 | Markdown | 비고 |
|------|----------|------|
| 편/장/절/관 | `#` ~ `####` | 자동 감지 |
| 조 | `##### 제N조 (제목)` | 항상 h5 |
| 항 | `**N** 내용` | 원문자 제거 후 볼드 |
| 호 | `  N. 내용` (2칸) | 순서목록 방지 |
| 목 | `    가. 내용` (4칸) | 순서목록 방지 |
| 부칙 | `## 부칙` | 별도 섹션 |

### 텍스트 정규화

- **가운뎃점**: `·` (U+00B7), `・` (U+30FB), `･` (U+FF65) → `ㆍ` (U+318D)
- **공포일자**: `YYYYMMDD` → `YYYY-MM-DD`
- **공백**: 연속 공백·탭 → 단일 공백

## 중복 방지

같은 법령이 여러 번 처리되는 것을 방지합니다:

- 현재 HEAD에서 도달 가능한 이력의 실제 본문 identity와 revision을 게시 증거로 사용합니다. 커밋 메시지만으로 게시를 인정하지 않습니다.
- `.cache/.checkpoint.json`은 처리 힌트입니다. import와 update는 게시 증거와 실제 목적 경로를 확인합니다.
- 빈 ID와 0 또는 빈 MST는 같은 경로의 HEAD raw bytes와 후보를 비교해 재개를 확인합니다. CRLF와 LF는 같다고 처리하지 않습니다. 실행 안에서 같은 판과 경로를 다시 쓰지 않습니다.
- 과거판은 현행 본문을 덮지 않고 별도 pending 원장에 남깁니다. Python 법령 수집기는 기본 경로와 구분 경로가 모두 다른 ID의 문서일 때만 [법령ID 접미사](laws/README.md#정렬-키와-경로-선택)를 추가합니다. 최종 경로의 소유자가 다르거나 불명확하면 쓰지 않습니다.
- checkpoint와 실패 원장의 쓰기는 잠금 안에서 기존 입력을 엄격히 읽습니다. 신뢰 오류가 나면 같은 실행의 metadata 재시도를 중단합니다.
- 검색 실패와 파싱 실패 진단은 최종 입력의 상충 검사와 본문 신뢰 검사를 통과한 뒤 원장에 기록합니다.
- metadata는 실제 Markdown 경로와 바이트를 HEAD와 대조합니다. ignored 미추적 Markdown도 검사하며 비Markdown 설정 파일은 제외합니다. 모든 입력 읽기와 계산을 마친 뒤 산출물을 순서대로 씁니다.
- Git 조회 실패는 '없음'이 아닙니다(#85). 아래 경로는 Git이 실제로 보고한 '없음'만 없음으로 읽고, 신호나 그 밖의 종료 코드로 끝난 조회는 명령 이름과 종료 상태를 담은 오류로 거부합니다. 예: `Cannot read publication history: git log (signal SIGKILL)`.
  - 커밋 중복 확인(`core/git_engine.commit_exists`, 자치법규와 판례 게시의 중복 확인. 법령과 행정규칙은 게시 증거 `published`를 씁니다)과 자치법규 게시 이력(`committed_metadata`): `git log HEAD`의 종료 코드 0이 정상 조회이고, 출력이 없으면 '일치 없음'입니다. unborn HEAD도 128을 내지만 손상되거나 읽을 수 없는 HEAD ref도 128을 냅니다. 그래서 128 뒤에는 게시 HEAD 확인(`source_tip`)이 unborn을 확인한 때만 '커밋 없음'으로 읽습니다. 문구는 `Cannot read publication history: git log<종료 상태>`, `Cannot read ordinance history: git log<종료 상태>`입니다.
  - 지운 파일의 커밋: `ls-files --error-unmatch`의 종료 코드 1만 '추적하지 않음'입니다. 0과 1이 아닌 종료는 `Cannot read the Git index: git ls-files<종료 상태>`로 거부합니다. 헤더가 깨진 index는 128이지만, 잘린 index는 Git이 오류 없이 읽어 추적 중인 파일에도 1을 내거나 잘린 이름을 냅니다(#110). 그래서 0이나 1을 받은 뒤 `core/git_index.py`가 index 끝의 체크섬을 대조하고, 다르면 `Cannot read the Git index: the file is truncated or damaged`로 거부합니다. 체크섬 자리가 0인 index는 정상이어도 `Cannot read the Git index: it has no checksum, so it cannot be checked. ...`로 거부합니다. 잘린 index도 0으로 끝날 수 있어, `index.skipHash`(`feature.manyFiles` 포함)로 쓴 정상 index와 가려낼 수 없기 때문입니다. 그런 저장소는 `git config index.skipHash false` 뒤 `git update-index --force-write-index`로 체크섬을 다시 씁니다. index 파일이 없으면 Git은 빈 index로 읽습니다. 커밋이 없는 저장소에서만 이를 받아들이고, 커밋이 있으면 `Cannot read the Git index: the file is missing, but the repository has a commit. ...`로 거부합니다(#137). HEAD ref가 손상되었거나 읽을 수 없으면 '커밋 없음'으로 보지 않고 `Cannot read the Git index: the file is missing, and git <명령> cannot read HEAD<종료 상태>: <stderr>`로 거부합니다. `git clone --no-checkout`으로 만든 저장소도 여기에 듭니다. `git reset`이 HEAD에서 index를 다시 씁니다. 스테이지 확인(`git status`)의 실패도 '파일 없음' 건너뛰기 대신 `git status ... failed<종료 상태>: <stderr>`로 거부합니다. 자기 `.git`이 없는 폴더(저장소 밖 폴더와 저장소의 하위 폴더)는 Git을 부르기 전에 '저장소 없음'으로 보고 종전처럼 'File not found'로 건너뜁니다.
  - 법령 HEAD 본문(`laws/git_engine.head_law_snapshot`): `git show HEAD:<경로>`의 128만 없는 경로나 unborn 확인으로 넘깁니다. 그 밖의 실패는 `Cannot read law HEAD: git show<종료 상태>`입니다.
  - 법령 감사(`laws/audit_history_vs_git`): `rev-parse --verify --quiet HEAD`의 종료 코드 1은 unborn과 손상되거나 읽을 수 없는 ref에 같습니다. 게시 HEAD 확인이 unborn을 확인한 때만 빈 이력입니다.
  - 행정규칙 원 게시 대조(`admrules/snapshot.reconcile_published_selection`): 이력이 가리킨 blob을 읽지 못하면 재빌드 안내 대신 `Cannot read original publication: git cat-file<종료 상태>`로 거부합니다. 정정 대상을 고를 때의 문구는 `Cannot read original publication blob`입니다.
  - 캐시 manifest의 출처 커밋(`cache/pack.git_head`): 폴더나 그 `.git`이 없거나 HEAD가 unborn이면 종전처럼 `null`입니다. 자기 `.git`이 없는 폴더가 다른 저장소 안에 있으면 종전처럼 그 저장소의 HEAD를 적습니다. 그 밖의 실패(신호, 다른 종료 코드, git 실행 실패, 10초 초과)는 `null`이 '저장소 없음'과 구별되지 않으므로 `Cannot read the HEAD commit of <폴더 이름>: git rev-parse<종료 상태>` 등으로 manifest 생성을 멈춥니다.
    - `legalize-kr` 출처는 법령 checkout(`LEGALIZE_KR_REPO`, 기본 `WORKSPACE_ROOT/legalize-kr`)의 HEAD입니다(#93). 종전에는 `--cache-root`의 부모 폴더(지금은 없앤 주간 릴리스 워크플로에서는 저장소가 아닌 `WORKSPACE_ROOT`)를 읽어 `null`이나 그 상위 저장소의 HEAD를 적었습니다. 그래서 #93 이전 manifest의 `legalize-kr` 값은 법령 저장소의 커밋이 아닙니다.
    - `precedent-kr`는 늘 `null`(`manifest.md`에서는 `N/A`)입니다(#107). 판례 캐시에 대응하는 `precedent-kr` 커밋을 기록하지 않는다는 뜻이며, 저장소가 없거나 읽지 못했다는 뜻이 아닙니다. 판례 캐시의 원천은 국가법령정보센터 API이고 `precedent-kr`는 그 변환 결과입니다. `daily-cache-refresh.yml`은 `precedent-kr` 없이 판례 캐시를 갱신하므로, 러너에 남은 checkout이나 새 checkout의 HEAD는 캐시의 출처가 아닙니다.
  - 법령 경로 이전(`laws/migrate_ministry_paths --execute`): `git status` 실패를 깨끗한 작업 트리로 읽지 않고 멈춥니다.
  - 일일 워크플로의 셸 단계(#93): 네 `daily-*-update.yml`의 push 단계는 `git log origin/main..HEAD`가 실패하면 '새 커밋 없음'으로 건너뛰지 않고 `::error::Cannot list the commits to push: git log exited with status <상태>`로 단계를 실패시킵니다. `daily-precedent-update.yml`의 stale 파일 제거 단계는 `ls-files --error-unmatch`의 종료 코드 1만 '추적하지 않음'으로 읽고, 0과 1이 아니면 `::error::Cannot read the Git index for <파일>: git ls-files exited with status <상태>`와 Git의 stderr를 내고 실패합니다. 0이나 1이면 파일을 바꾸기 전에 `python3 -m core.git_index`로 위와 같은 index 대조를 하고, 실패하면 `::error::Cannot read the Git index for <파일>: the index check failed`로 실패합니다(#110). 커밋이 있는 저장소에 index 파일이 없을 때도 같습니다(#137). 이 단계는 `.gitignore`와 자기가 지운 파일만 경로로 지정해 커밋하므로, index에 다른 파일이 빠져 있어도 그 파일을 지우지 않습니다. `<상태>`는 bash의 종료 상태이며 신호는 128+신호 번호입니다. 다만 `git log`가 SIGINT로 끝나면 bash도 SIGINT로 끝나므로 오류 줄 없이 130으로 실패합니다. `daily-precedent-update.yml`의 파일 이름 길이 점검 단계도 `find`가 실패하면 '긴 이름 없음'으로 읽지 않고 `::error::Cannot check the filename lengths: find | awk exited with status <상태>`로 실패합니다(#108). 모든 self-hosted 워크플로의 venv 준비 단계는 러너 `python3`가 최소 버전보다 낮거나 실행되지 않으면 venv를 만들기 전에 `::error::Python <최소 버전> or later is required, but python3 is <실제 버전이나 오류>`로 실패합니다(#99). 어느 경우에도 push하지 않습니다. 재현: `tests/test_workflow_git_steps.py`가 YAML의 단계 스크립트를 `bash -e`로 실행합니다.
  - HEAD 확인(`source_tip`) 자체가 실패하면 그 문구(`Cannot resolve publication HEAD` 등)로 거부합니다. 이 문구는 종료 상태를 담지 않습니다(#80).
  - 게시 이력과 본문 blob을 읽는 중(`core/publication.py`)이나 metadata 검사가 법령 HEAD blob을 읽는 중(`laws/generate_metadata.py`)에 오류나 `KeyboardInterrupt`가 나면 실행은 그 Git 프로세스를 죽이고 회수를 최대 `EXIT_GRACE`초만 기다립니다. 정리는 원래 예외를 바꾸지 않습니다. 그 시간 안에 끝나지 않는 프로세스(커널 안에서 멈춘 경우 등)는 회수하지 않고 넘어갑니다(#114, #125).

## 병렬 처리

- 아래 괄호 안 상수의 값은 `core/config.py`에 있습니다.
- Thread-safe throttle로 API rate limit 관리 (`REQUEST_DELAY_SECONDS`)
- 여러 워커로 병렬 다운로드 (`CONCURRENT_WORKERS`)
- Atomic write (tempfile → rename)로 파일 안전성 보장
- 실패 재시도는 지수 백오프 (`MAX_RETRIES`, `BACKOFF_BASE_SECONDS`)
- XML 요청에 HTTP 200 HTML 점검 페이지가 반환되어도 같은 백오프로 재시도합니다.
  재시도 후에도 복구되지 않으면 `HTML instead of XML (possible service maintenance)` 오류로
  수집을 실패 처리하며, 점검 페이지를 정상 데이터나 무결과 응답으로 저장하지 않습니다.
  일일 워크플로우 5개는 이전 실행의 성공 여부와 관계없이 다음 날 같은 예약 시각에
  다시 실행됩니다. 이는 24시간 동안 실행 중인 작업을 유지하는 방식이 아니며,
  실제 시작 시각은 GitHub 예약 지연과 공유 캐시 작업 대기열에 따라 늦어질 수 있습니다.

## 커밋과 Git 자동 정리

Git은 커밋 뒤에 자동 정리(`git maintenance run --auto`)를 돌립니다. 기본값에서는 정리가 배경에서 돌고, git 2.47은 그동안 HEAD 기록을 정리하며 `HEAD.lock`을 쥡니다. 그때 다음 커밋이 오면 `cannot lock ref 'HEAD'`로 실패할 수 있습니다(#284).

- 수집이 만드는 커밋은 `-c maintenance.autoDetach=false -c gc.autoDetach=false`로 실행해 정리가 끝난 뒤에 돌아옵니다. 값은 `core/git_engine.FOREGROUND_MAINTENANCE`에 있고, `daily-precedent-update.yml`의 커밋은 같은 옵션을 직접 적습니다.
- 정리를 끄지 않으며 정리를 시작하는 기준(git 2.47에서는 `gc.auto`와 `gc.autoPackLimit`)도 그대로입니다. 정리가 도는 커밋은 그만큼 오래 걸립니다. 정리가 실패해도 커밋은 성공합니다.
- 이 커밋이 시작한 정리만 기다립니다. 옵션 없이 부른 다른 git이나 강제로 끝난 앞 실행의 정리가 아직 돌고 있으면 커밋이 실패할 수 있습니다. 그 정리가 끝난 뒤 다시 실행합니다.
- 정리 중에 SIGKILL이나 메모리 부족으로 git이 끝나면 `.git/objects/maintenance.lock`이 남을 수 있습니다. 그 뒤에도 커밋은 되지만 자동 정리는 알림 없이 건너뜁니다. 그 저장소를 쓰는 git 프로세스가 없는지 확인한 뒤 이 파일을 지웁니다.
- 저장소와 사용자의 git 설정 파일은 바꾸지 않습니다. 이미 준 `GIT_CONFIG_*` 값도 적용되지만, 두 옵션이 같은 이름의 값보다 우선합니다.
- `git commit`을 새로 부르는 수집 코드는 이 옵션을 함께 씁니다.
- 재현: `python -m pytest tests/test_core/test_foreground_maintenance.py --basetemp=<새 전용 경로>`

## compiler 기준본 인수

법령과 행정규칙 update는 공포일 및 발령일 compiler 기준본만 명시적으로 인수합니다. `--compiler-manifest <파일>`과 `--compiler-attachments on|off`를 함께 전달합니다. manifest 기본 위치는 compiler 출력 경로에 `.date-index.json`을 붙인 외부 sidecar입니다. clone은 sidecar를 복사하지 않으므로 위치를 명시해야 합니다. 첨부 선언은 호출자의 입력이며 manifest가 인증하는 값이 아닙니다. ON 선언에는 실제 `--attachments` 또는 `--prepare-attachments` 렌더 모드가 필요합니다. 직접 함수의 준비 옵션도 ON으로 검사하며 OFF 선언과 함께 쓰면 수집 전에 거부합니다. 명시 인수의 dry-run 준비는 기존 첨부 루트에서 읽기 렌더링만 수행합니다. 루트가 없으면 만들지 않고 거부합니다. manifest 없는 종전 dry-run 준비 동작은 유지합니다.

인수는 완성 bare 출력의 바깥 및 안쪽 schema, corpus, 날짜 기준, 원천 날짜 필드와 build HEAD를 검사합니다. build HEAD는 고정 기준점이며 현재 HEAD와 같거나 조상이어야 합니다. 후속 update는 같은 manifest를 재사용하며 manifest를 수정하지 않습니다. 완전한 Git 이력이 필요합니다. shallow, graft, replace, partial 및 promisor 저장소와 빈 역사 identity는 지원하지 않습니다. 행정규칙은 필터 없는 `--commit` 호출만 지원하며 full build snapshot 정책과 applied boolean을 확인합니다. applied 값은 true와 false 모두 정상입니다. 각 revision의 `repeal` boolean은 build HEAD의 검증된 본문 또는 폐지 사건 종류와 일치해야 합니다. 선행 본문이 없는 정상 폐지 사건도 전량 대조에 포함합니다. 원 ID가 없는 폐지나 명시 종류가 폐지와 모순되는 사건은 명시 인수와 후보 게시 전에 거부합니다. 종류 표식 없는 정상 compiler 폐지는 허용하며 manifest 전량 대조는 고정 build HEAD에만 적용합니다.

build HEAD와 현재 HEAD가 같으면 게시 근거 캐시를 재사용합니다. 다르면 해당 저장소의 캐시만 비우고 build 전체 대조를 끝낸 뒤 현재 이력 전체를 검사합니다. 두 근거를 동시에 보관하지 않기 위해 후속 인수를 반복할 때마다 현재 이력을 다시 읽습니다. 두 검사 모두 실패할 입력에서는 build 오류가 먼저 나타날 수 있습니다.

기준본 Git 근거를 읽는 Git 명령이 실패하면 `Cannot read compiler baseline Git evidence: git <명령><종료 상태>` 문구로 거부합니다. 예: `Cannot read compiler baseline Git evidence: git fsck (signal SIGKILL)`, `...: git merge-base (exit code 1)`. 명령 이름만 적고 커밋 해시 같은 나머지 인자와 stderr는 적지 않습니다(#80). 행정규칙 update의 기존 HEAD 확인과 전체 재빌드의 새 저장소 확인은 Git이 unborn으로 보고한 HEAD만 'HEAD 없음'으로 읽습니다. HEAD 읽기가 그 밖의 이유로 실패하면 재빌드 안내나 재빌드 진행 대신 `Cannot resolve publication HEAD` 같은 게시 근거 읽기 오류로 거부합니다. 이 두 문구는 종료 상태를 담지 않습니다.

시행일 전용 경로나 확정 기록이 있는 저장소는 legacy 호출에서도 거부합니다. 일반 `시행일자` 필드는 거부 근거가 아닙니다. manifest 없는 종전 명령은 legacy로 유지하지만 검증된 compiler 인수 성공으로 세지 않습니다. 표식과 manifest를 제거한 출처 불명 clone의 날짜 모드는 판별하지 못합니다. 이 한계는 시행일 저장소 지원이나 guard 우회 권한이 아닙니다.

법령 직접 함수의 반환은 처리 결과까지입니다. 쓰기 CLI는 metadata 후처리까지 마쳐야 성공하며 dry-run CLI는 metadata를 쓰지 않습니다. 행정규칙 증분은 현행 선택판이 원 게시와도 현행 문서와도 다르면 당회 상세 응답으로 현행 문서만 정정합니다. [대조와 정정](admrules/README.md#증분-게시의-대조와-정정)을 참고하세요. 원천이 같은 일련번호에 행정규칙ID를 다시 붙인 경우는 [행정규칙ID 재발급](admrules/README.md#행정규칙id-재발급)을 따릅니다.

행정규칙은 후보 worktree 안에서 현행 투영하며 원 revision event를 중복 게시하지 않습니다. 검증되지 않은 identity 삭제와 변경은 게시를 중단합니다. 기게시 비선택판은 빌드를 처음 인수하는 실행에서만 원 게시와 대조합니다. 필요한 기게시 상세가 캐시에 없으면 그 serial만 원천에서 다시 받습니다. 원천에도 없으면 결손 수와 serial을 밝힌 공개 오류로 보류하며 전 이력을 추가 수신하지 않습니다. 예외는 원천과 캐시 모두에 없는 것으로 확인된 기게시 serial 18건의 고정 목록(`admrules/absent_published_details.py`, #29) 하나입니다. 이 serial은 캐시에 상세가 없는 동안 기게시 상세 확인에서 빠지고, 확인과 `fetch_cache --published-repo` 복구는 이 serial을 원천에서 다시 받지 않습니다. 게시 이력은 그대로 남습니다. 현행 선택 재조회는 이 목록을 쓰지 않습니다. 목록 밖 결손은 위와 같이 처리합니다. 처음 인수할 때의 대조는 비선택판의 최상위 `현행여부` Y/N 관측 차이만 허용하고, 본문과 폐지 기록을 함께 조회하여 같은 serial의 identity 변경을 거부합니다. 원 게시를 확정하지 못한 기게시판은 신규판으로 취급하지 않습니다. legacy 빈 ID의 serial 대체는 원 게시 검증에도 적용하지만 명시 compiler 인수에서는 계속 거부합니다. 실제 본문이 없는 폐지 사건은 다른 identity의 본문 경로를 예약하지 않습니다. 현재 경로 소유와 각 `(identity, serial)`의 검증된 원 경로를 구분합니다. 기게시판 경로는 목록 순서로 재배정하지 않으며 정상 이름변경 이력의 여러 경로는 보존합니다. 비선택 과거판의 원 경로는 예약하지 않습니다. 비었거나 같은 소유자가 쓰는 선택 기게시 경로는 신규 배정 전에 예약합니다. 다른 현재 소유자가 쓰는 과거 선택판은 조회만 하고, 신규 import가 실제 이동을 마친 뒤 최종 snapshot에서 복원합니다. 엄격 증분의 신규 경로는 발령순 실제 쓰기 직전에 현재 후보 점유로 확정합니다. 완료한 이동만 반영하며 미래 이동으로 경로를 미리 비우지 않습니다. 일반 cache import와 rebuild의 사전 경로 배정 및 커밋 순서는 유지합니다. 엄격 증분의 날짜와 정수 serial 동률은 별도 빈 계획 registry에서 기존 cache순 allocator로 계산한 경로를 보조 키로 씁니다. 계획에는 기게시판과 폐지판도 포함하지만 실제 예약과 역사 경로 검증에는 쓰지 않습니다. 같은 이름과 번호의 충돌은 기존 allocator도 입력순으로 배정하므로 모든 정수 동률의 입력순 또는 분할 독립성을 보장하지 않습니다. 원문 serial 문자열 순서나 정수 신원 정규화 정책은 추가하지 않습니다. 최종 snapshot은 검증된 전체 선택의 목적지로 이동 소유와 잔류 소유를 구분하여 기게시판끼리의 이동도 처리합니다. 전체 선택의 경로 교환은 선택 밖 소유를 보존하며 동일 재실행에서 추가 커밋을 만들지 않습니다. 상세 검증과 렌더는 같은 serial 추출 결과를 사용합니다. 빈 후보는 건너뛰되 전량 빈값과 서로 다른 후보값은 거부하며, 렌더된 신원도 게시 전에 대조합니다. 상세 소비자는 캐시 키와 XML serial 별칭의 일치를 확인하며 raw 캐시 왕복 계약은 유지합니다. 빈 입력도 후보 검증을 거치며 숨긴 untracked 파일도 dirty로 거부합니다. 과거판 날짜순 복구 대기는 별도 과업이며 이 인수가 복구 완료를 뜻하지 않습니다.

재현 검사는 기존 시험 환경에서 `python -m pytest tests/test_core/test_compiler_handoff.py tests/test_core/test_compiler_integration.py --basetemp=<새 전용 경로>`로 실행합니다. 실행 전에 `LEGALIZE_COMPILER_BIN_DIR`에 검증된 두 compiler 바이너리 디렉터리를 지정합니다. `LEGALIZE_LAWS_COMPILER_SHA256`과 `LEGALIZE_ADMIN_COMPILER_SHA256`에는 각 파일을 `sha256sum`으로 확인한 값을 제공합니다. 통합 검사는 입력 부재나 해시 불일치를 실패로 남기며 개인 scratch를 기본값으로 찾거나 skip하지 않습니다. 깨끗한 checkout도 같은 명시 입력을 사용합니다. compiler 재빌드와 CI 서비스 추가는 이 로컬 게이트의 자동 단계가 아닙니다.

사용자는 커밋 실행 중 대상 저장소의 단일 작성자 조건을 승인했습니다. 호출자는 기존 수집 락을 수집 시작부터 후보 게시 및 checkout 후처리 종료까지 유지해야 합니다. 직접 API와 CLI는 자체 락을 제공하지 않으므로 호출자가 같은 조건을 보장합니다. 외부의 동시 checkout, commit과 파일 수정은 지원 범위 밖입니다. 감지한 ref, SHA와 dirty 변경은 거부합니다. 게시 ref의 예상 이전 SHA CAS와 작업 tree 전이는 별개이며 원자적이지 않습니다. CAS 뒤 checkout 실패는 새 ref를 보존하는 공개 오류로 남깁니다. 이때 원래 SHA와 새 SHA 및 작업 tree를 검사하고 단일 작성자 조건에서 `git read-tree -m -u <원래SHA> <새SHA>`로 안전 전이를 완료합니다. dirty 파일이 충돌하면 명령을 강제하거나 reset하지 않습니다. 후처리 복구 뒤 같은 update는 게시된 이력으로 중복을 거릅니다. compiler 소스의 빌드 후 Git 상태를 확인하지 못한 경우 그 한계를 별도로 기록합니다.

## 시행일 기준본 일일 증분

> **운영은 이 명령을 쓰지 않습니다.** 운영은 시행일 기준 법령과 행정규칙 저장소를 매일 compiler로 전체 다시 빌드합니다(#64). 이 명령에는 다음 한계가 그대로 남아 있습니다.
>
> - 원천이 이미 게시한 행정규칙의 `행정규칙ID`를 바꾸거나(#179) `현행여부`와 `생성일자`를 함께 바꾸면(#196) 갱신을 거부합니다.
> - 법령의 제명이 바뀐 새 판이 들어와도 갱신을 거부합니다(#198).
> - 별표를 넣은 저장소에서는 하루치 갱신이 하루 안에 끝나지 않을 수 있습니다(#195).

`python -m core.enforcement_update`는 compiler 시행일 빌드(`--commit-date-basis enforcement`)의 bare 저장소에 캐시의 새 원천을 더합니다. 전체가 아니라 영향을 받는 문서만 빌드하고, 바뀐 판본부터 뒤의 이력을 다시 만듭니다. 공포일과 발령일 update는 시행일 저장소를 계속 거부합니다. 해석은 compiler binary만 합니다. pipeline은 새 시행일 규칙을 만들지 않습니다.

```bash
# 공포일 또는 발령일 update가 캐시를 갱신한 뒤 오프라인으로 실행합니다.
python -m core.enforcement_update --corpus laws \
  --repo "$WORKSPACE_ROOT/build-enforcement/legalize-kr-enforcement.git" \
  --cache "$LEGALIZE_CACHE_DIR" \
  --compiler /path/to/legalize-kr-compiler --compiler-sha256 <sha256> \
  --compiler-attachments off --work-dir /path/to/work \
  --compiler-manifest /path/to/legalize-kr-enforcement-manifest.json   # 첫 인수에만 필요

# 행정규칙은 --cache "$LEGALIZE_CACHE_DIR/admrule"과 --originals <게시 원본 보관소>를 씁니다(아래 "행정규칙 게시 원본 보관소").
# compiler 빌드에 --llm-ledger를 썼으면 같은 폴더를 --llm-ledger로 줍니다.
# compiler 빌드에 --attachments-dir를 썼으면 --compiler-attachments on --attachments-dir <같은 첨부 캐시>를 줍니다.
```

동작:

1. 첫 실행은 manifest를 검사합니다. 대상은 `output_kind=bare`, `commit_date_basis=enforcement`, dataset, build HEAD와 `main`의 일치, date-index schema(LLM 원장이 있으면 2), LLM 원장 sha256, 사본별 revision의 전량 일치입니다. manifest 전체를 한 번 메모리에 읽습니다.
2. HEAD의 `.legalize/date-index/` 파일에서 원천 경로별 신원, `copy_id`(원천 XML sha256)와 전역 순번을 읽습니다. 캐시와 대조해 새 원천만 고릅니다. 원천 digest는 작업 폴더의 memo(`source-digests-{corpus}.json`)에서 재사용합니다. 크기, 수정 시각, 변경 시각(ctime), inode가 모두 memo와 같은 파일만 재사용하고 나머지는 다시 해시합니다. 수정 시각을 되돌려도 쓰기는 ctime을 바꾸므로 바이트 변경을 놓치지 않습니다. memo가 없으면 전량을 해시합니다. 실행 결과의 `hashed_sources`가 해시한 파일 수입니다.
3. 새 원천의 식별자, 같은 경로 디렉터리(법령 `kr/{그룹}`, 행정규칙 `{기관}/{종류}`)의 식별자, 같은 시행일 또는 공포일 묶음의 식별자, compiler 정렬 키(원문 공포일 문자열과 이름)가 같은 식별자, 새 경로의 상위 경로에 게시 파일이 있거나 새 경로 아래에 게시 파일이 있는 식별자, 같은 이름의 현행과 `retired/` 사본의 식별자, 이들과 같은 경로를 쓰거나 지우는 식별자를 모읍니다(핵심 구성원). 핵심 구성원의 각 경로 디렉터리에 있는 식별자도 넣어 같은 compiler로 부분 빌드합니다. 디렉터리 이웃은 자기의 다른 디렉터리를 가져오지 않습니다. 날짜 미정 사본이 있는 식별자는 모두 구성원이 되어 부분 빌드가 미정 사본 전체의 보존 커밋을 씁니다. 구성원 계산은 `plan_update` 한 곳에서 합니다. 범위가 넓어지면 고정점까지 다시 빌드합니다. 반복 상한은 신원 수에서 정하며, 넘으면 거부합니다.
4. 기존 데이터 불변식(`_check_existing`): 부분 빌드 결과에서 새 키(새 판본과 새 사본)를 빼면 구성원의 기존 데이터가 기준본과 같아야 합니다. 다르면 게시 전에 정책 거부합니다. 전체 빌드가 기존 커밋 SHA를 바꾸는 입력이기 때문입니다.
   - 구성원 신원의 date-index 파일 전체: 모든 필드와 배열 순서(예: 한 신원의 판본 순서)를 비교합니다. 빼는 값은 순번과 body `commit_sha`(전역 값이거나 부분 빌드 커밋을 가리키며 재생 때 다시 씀), 새 판본이 있는 신원의 `snapshot_date`입니다. 통째로 가진 디렉터리(핵심 구성원 경로의 디렉터리) 밖 판본은 경로도 뺍니다. 이런 판본은 경로 선점자가 부분 빌드에 없어 경로가 다를 수 있습니다. 하지만 그 디렉터리에는 새 원천이 없으므로 전체 빌드는 기준본 경로를 유지합니다. 그 신원은 재생 대상이 아니므로 게시 이력에는 기준본 커밋과 기준본 date-index 파일만 쓰입니다.
   - 시작일 뒤 기존 판본 커밋(재생 때 비교): 기준본 커밋을 다시 쓰는 신원은 메시지, 작성자, 커미터, 쓰는 blob만 비교합니다. 상태, 순서, 삭제는 경로 선점과 앞선 커밋에 따라 부분 빌드에서 다를 수 있으므로 비교하지 않습니다(공유 한정 경로의 inline 폐지, 부분 빌드 밖의 경로 선점자). 재생 대상 신원은 부분 빌드 커밋을 게시하므로 쓰는 경로도 비교합니다. 그 디렉터리는 통째로 가집니다. 시작일 앞 커밋은 게시 이력에서 그대로이며, 전체 빌드도 같은 레코드와 같은 순서로 씁니다.
   - 미정 사본의 보존 커밋 열(`Preserve undated source copy`): 빈 커밋까지 순서대로 비교합니다. 이력은 가장 이른 날짜 판본의 body 커밋에서 root 쪽으로만 걷습니다. 보존 커밋의 날짜는 첫 사건일 검사가 지킵니다(부분 빌드에는 가장 이른 날짜 원천이 없을 수 있음).
   - 커밋 순서는 순번이 정합니다. 새 키의 날짜 묶음은 부분 빌드가 통째로 가지므로 그 묶음 안 기존 판본의 순서를 대조합니다. 재생 대상 신원의 커밋 내용(무엇을 지우고 쓰는지)은 부분 빌드 자신의 순서로 정해집니다. 그래서 재생 대상 신원의 기존 키가 둘 이상 있는 시행일 묶음도 통째로 넣습니다. compiler는 묶음에 공포일 없는 판본이 하나라도 있으면 다른 정렬 키를 쓰므로, 일부만 가진 묶음은 순서가 다를 수 있습니다. 그 뒤 부분 빌드의 재생 대상 신원 키 순서가 게시 순서와 다르면 거부합니다(방어 검사). 다른 묶음은 부분 빌드가 일부만 가집니다. 그러나 전체 빌드에서도 구성과 순서가 바뀌지 않고, 재생 대상 신원의 키는 하나 이하입니다. 그 키의 경로를 쓰거나 지우는 다른 커밋은 모두 재생 대상이므로 그 키의 커밋 내용은 묶음 안 순서에 좌우되지 않습니다.
5. 새 판본 자리와 순번이 바뀌는 기존 판본 가운데 가장 이른 시행일부터 이력을 `git fast-import`로 다시 만듭니다. 새 원천이 있는 식별자와, 그 경로를 쓰거나 지우는 기존 식별자(경로 공유의 닫힘)는 부분 빌드의 커밋과 date-index 파일을 씁니다. compiler는 한 경로를 여러 식별자에 줄 수 있으므로, 한 경로의 커밋은 모두 한 compiler 실행에서 가져옵니다. 법령에서는 법령ID가 없는 법령(식별자는 MST)의 경로가 다른 법령과 겹칠 때 그렇습니다. 법령ID가 없는 법령은 이미 다른 법령이 쓰는 한정 경로(예: `대통령령(대통령령).md`)를 함께 쓰고, 그런 법령끼리는 기본 경로도 함께 씁니다. 법령ID가 있는 법령은 두 경로를 모두 다른 법령이 쓰면 경로 끝에 법령ID를 붙여 따로 둡니다(compiler#60). 다른 식별자는 기존 커밋을 옮기고 date-index의 순번과 `commit_sha`만 다시 계산합니다. 기존 커밋이 부분 빌드 경로를 바꾸면 거부합니다.
6. 실행마다 작업 폴더 안에 새 `run-*` 임시 폴더를 만들고, 부분 빌드와 임시 bare를 그 안에만 둡니다. 실행이 끝나면 성공과 거부 모두 그 폴더만 지웁니다. 작업 폴더의 다른 파일은 지우지 않습니다. 강제 종료된 실행의 `run-*` 폴더는 남으므로 운영자가 확인하고 지웁니다. pack은 대상 `objects/pack`에 `mkstemp`로 만든 `tmp_` 임시 파일에 복사하고 fsync한 뒤 hard link로 최종 이름을 붙입니다. 이미 있는 파일은 덮어쓰지 않고, 폴더도 fsync한 뒤 ref를 바꿉니다. 대상 파일시스템은 hard link를 지원해야 하며, 지원하지 않으면 거부합니다. 강제 종료로 남은 `tmp_` 파일은 `git prune`이 지웁니다. 임시 bare에서 후보를 만들고, 객체 pack을 옮긴 뒤 `update-ref --stdin` 트랜잭션 하나로 `refs/heads/main`(이전 SHA 대조), 보존 ref `refs/legalize/enforcement-previous/<이전 SHA>`, 상태 ref `refs/legalize/enforcement-state`를 함께 바꿉니다. 트랜잭션이 실패할 때 pack 정리는 아래 `ref 갱신 실패` 항목을 따릅니다.

받아들임 기준은 같은 입력으로 만든 compiler 전체 빌드와 HEAD SHA, 날짜 묶음별 tree, date-index가 모두 같은 것입니다. 행정규칙의 같은 입력은 게시 원천을 보관 원본으로 바꾼 입력입니다(아래 `--assemble-input`). 재현: `python -m pytest tests/test_core/test_enforcement_update.py tests/test_core/test_admrule_originals.py --basetemp=<새 전용 경로>`. 실행 전에 위 compiler 기준본 인수 절의 세 환경 변수를 지정합니다.

date-index는 정확한 `refs/heads/main`에서만 읽습니다(`git show-ref --exists`와 `--verify`). 같은 이름의 태그(`refs/tags/refs/heads/main`)는 `main`이 아닙니다. 이 명령은 Git 2.43 이상이 필요합니다. 참조가 없음과 조회 실패를 `show-ref --exists`의 종료 코드로 가르기 때문입니다(#80). 더 오래된 Git은 이 옵션을 모르므로 `Git command failed: git show-ref (exit code 129): ` 문구로 거부합니다. 한 JSON 객체에 같은 필드가 두 번 있거나, 한 판본 사본에 같은 원천 경로가 두 번 나오면 거부합니다. compiler 정상 출력은 이런 입력을 만들지 않습니다.

다음 입력은 저장소를 바꾸기 전에 거부합니다. compiler 전체 재빌드 뒤 다시 인수합니다.

재인수 절차: 기존 bare 저장소와 행정규칙 보관소는 지우지 않고 보존합니다. 원격 push 방식은 이 명령의 범위 밖입니다. 거부 사유에 따라 입력을 고릅니다.

1. 거부 문구와 종료 코드를 기록합니다. 저장소, 상태 ref, 보관소와 캐시는 그대로입니다.
2. 입력을 고릅니다.
   - 현재 캐시 재채택: 게시된 원천이 현행여부 단독 변경을 넘어 바뀌었거나(`A published source changed`), 없어졌거나(`A published source is missing from the cache`, `retired/` 이동 포함), 법령인 경우입니다. 현재 캐시가 입력입니다. 행정규칙은 새 보관소 경로를 씁니다.
   - 원본 보존 재빌드(행정규칙): 게시된 원천은 그대로이거나 현행여부만 바뀌었고, 새 원천이 정책 거부된 경우입니다. `--assemble-input <새 폴더>`가 만든 폴더가 입력입니다. 같은 보관소를 씁니다.
3. 같은 compiler binary(같은 sha256)로 그 입력에서 전체 시행일 빌드를 새 경로에 만듭니다(`--commit-date-basis enforcement --manifest <새 manifest>`).
4. 기존 bare 저장소를 보존하고 새 빌드로 바꿉니다.
5. `--compiler-manifest <새 manifest>`로 첫 실행을 해서 상태 ref를 다시 만듭니다. 행정규칙의 첫 실행은 아래 복원 단계이며 `main`을 바꾸지 않습니다. 새 원천은 다음 실행이 처리합니다. 이후 일일 실행은 manifest 없이 합니다.

- 지원 입력 영역 밖의 캐시(아래 "지원 입력 영역")
- 게시된 원천의 바이트 변경, 종류 변경, 삭제. 행정규칙의 현행여부 단독 변경은 예외입니다(아래 "행정규칙 게시 원본 보관소").
- 철회되어 `retired/`로 옮긴 행정규칙을 같은 바이트로 다시 수집한 입력. 전체 빌드가 기존 판본의 출처를 바꾸고(`retired/N.xml`에서 `N.xml`과 `retired/N.xml`로) 기존 커밋 SHA도 바꾸므로 정당한 거부입니다. 정상 수집(`refresh=True` 재수집)에서 생길 수 있습니다.
- 법령 `history/*.json`의 게시 MST 표지 변경 가운데 compiler 결과를 바꾸는 변경. 해당 신원을 compiler로 다시 빌드해 판본 요약이 같으면 받아들입니다. 첫 인수 실행은 기준본 빌드 때의 history를 모르므로, 현재 history가 가리키는 게시 MST를 모두 다시 빌드해 대조한 뒤에 상태 ref를 만듭니다.
- 새 원천 때문에 기존 판본의 경로, 본문, 날짜, 상태, 근거가 바뀌는 입력(계통 이름 변경, 경로 선점 변화, 다음 판본에 따른 해석 변화)
- 날짜 미정(`undated`) 사본이 있는데 새 판본이 전체 첫 사건일을 앞당기는 입력, 사건일이 없는 새 판본. 정책 거부이며, 전체 빌드가 기존 커밋 SHA를 바꿀 때 해당합니다(보존 커밋이 앞에 들어가 이후 SHA가 모두 바뀜).
- 새 원천 때문에 구성원의 기존 데이터가 바뀌는 입력(위 4단계 불변식). 예는 보관된 사본과 같은 일련번호를 다른 신원으로 다시 받아 그 사본을 가리는 행정규칙입니다. 가려진 사본이 뒤로 가서 그 신원의 판본 배열 순서나 미정 사본의 보존 커밋 순서가 바뀝니다. 전체 빌드가 기존 커밋 SHA를 바꾸므로 정책 거부입니다.
- 날짜 미정 판본 하나에 원천 사본이 둘 이상인 입력(`An undated revision has more than one source copy; ...`). 예는 같은 바이트의 `N.xml`과 `retired/N.xml`입니다. 철회 보관 뒤 같은 바이트를 다시 받는 정상 수집에서 생깁니다. date-index는 판본 body를 첫 보존 커밋에만 연결하므로, 보존 순서 대조는 사본이 하나인 판본만 지원합니다. 정책 거부이며, 전체 빌드가 기존 이력을 유지하는 입력도 거부합니다. 바이트가 다른 두 사본은 사본 키가 둘이므로 해당하지 않습니다. 운영 절차: 거부를 기록하고, 위 재인수 절차로 전체 시행일 빌드를 만들어 그 날 결과를 냅니다. 캐시에 그런 사본 쌍이 남아 있는 동안 일일 증분은 매번 거부되므로 전체 재빌드로 운영합니다.
- 법령 history JSON의 중첩이 Python 해석기 한도를 넘는 입력. 정책 거부입니다. serde는 무시하는 값의 중첩 한도가 없지만 수집기는 이런 파일을 만들지 않습니다.
- 새 원천 때문에 같은 날짜 묶음 안 기존 판본끼리의 순서가 바뀌는 입력. 공포일이 없는 새 원천이 같은 시행일의 공포일 있는 판본 앞에 놓이면 이렇게 됩니다.
- compiler가 실패하는 모든 입력. 거부 문구는 `Compiler subset build failed<종료 상태>: <stderr 발췌>`입니다. 예: `Compiler subset build failed (signal SIGKILL): `, `Compiler subset build failed (exit code 101): <진행 줄> [...] <원인>`. compiler는 진행 줄을 먼저 쓰므로 원인(panic이나 `Caused by`)은 대개 발췌의 끝 300자에 있습니다. 종료 상태와 발췌는 아래 'Git 오류 문구' 항목과 같은 규칙, 가림과 길이 상한을 따릅니다. 거부 뒤 실행 폴더와 그 안의 `compiler.stderr`를 지우므로 이 발췌가 원인을 남깁니다. 법령 history 검사의 compiler 실행이 실패하면 `The compiler refuses the law history cache: ` 뒤에 그 원인 문구를 붙입니다. 그래서 OOM kill 같은 신호 종료와 compiler의 거부를 구별합니다(#75).
- 첨부 ON 기준본에서 게시 판본의 본문을 바꾸는 첨부 변경, 첨부 없이 빌드한 기준본의 ON 인수, 새 판본의 `미수집`과 `미변환` 첨부(아래 "첨부 ON 기준본")
- 상태 ref와 다른 첨부 모드, 다른 binary sha256, 바뀐 LLM 원장, 상태 ref와 다른 `main`, bare가 아닌 저장소

### 행정규칙 게시 원본 보관소 (#25)

행정규칙 수집기는 현행여부 N인 상세를 다시 받고, 스냅숏과 원천 실행도 상세를 다시 받습니다. 다시 받은 바이트는 캐시 원본을 덮어씁니다. 게시된 원천의 바이트가 바뀌면 전체 빌드의 copy_id, 본문, date-index, HEAD가 모두 바뀝니다. 그래서 증분은 기준본 빌드가 읽은 바이트(게시 원본)를 따로 보관해 입력으로 씁니다(사용자 결정, #25).

- 보관소: `--originals <폴더>`. 캐시 바깥의 실제 폴더이며 `realpath`로 고정합니다. 파일 이름은 `<copy_id>.xml`이고, 같은 바이트의 여러 원천 경로는 한 파일을 씁니다. 쓰기 주체는 이 명령 하나입니다. 파일은 바꾸지 않습니다. 새 파일은 같은 폴더의 `tmp_original_` 임시 파일에 쓰고 sha256을 확인하고 fsync한 뒤 hard link로 이름을 붙입니다. 폴더도 fsync한 뒤 ref를 바꿉니다. 설치 전에 이번 실행이 쓸 기존 이름을 모두 먼저 확인하므로, 손상된 이름이 하나라도 있으면 새 파일을 하나도 쓰지 않고 거부합니다. 같은 이름의 기존 파일은 hard link가 하나뿐인 일반 파일이고 sha256이 맞을 때만 재사용합니다. 원본은 한 번에 한 파일만 읽습니다. 설치할 새 파일이 없어도 폴더 fsync는 매번 합니다. 앞선 실행이 링크만 만들고 폴더 fsync 전에 실패했을 수 있기 때문입니다. 강제 종료로 남은 `tmp_original_` 파일은 운영자가 지웁니다.
- 검증: 실행마다 게시 원천 전부의 보관 파일을 확인합니다. 작업 폴더의 memo(`original-digests-admrules.json`)와 stat(크기, 수정 시각, ctime, inode)이 같은 파일은 다시 해시하지 않습니다. 결과의 `hashed_originals`가 해시한 수입니다. memo가 없으면 보관소 전량을 다시 해시하며, 시간만 더 듭니다. 파일 부재, 링크나 특수 파일, 다른 hard link가 있는 파일, sha256 불일치는 거부합니다.
- 입력: 게시 원천은 보관 원본을, 새 원천은 캐시 항목을 compiler에 줍니다. 부분 빌드, 같은 이름 사본, 첨부 검증이 모두 이 입력을 씁니다. 캐시 digest memo는 계속 캐시 파일을 기록합니다.
- 현행여부 단독 변경: 게시 원천의 캐시 바이트가 copy_id와 다르면 `AdmRulService/행정규칙기본정보/현행여부` 하나를 봅니다. 이 경로에 속성 없는 요소가 정확히 하나 있고 값이 `Y` 또는 `N` 한 글자여야 합니다. 그 한 바이트를 반대 값으로 바꾼 바이트의 sha256이 copy_id와 같을 때만 받아들입니다(두 방향 모두). 다른 위치나 이름공간의 같은 이름 요소, 기본정보 중복, DOCTYPE, 파싱 실패, 16MiB 초과와 그 밖의 모든 차이는 `A published source changed`로 거부합니다. 시행일 해석과 compiler 판단은 바꾸지 않습니다.
- 관측: 받아들인 재수신은 캐시에 그대로 둡니다. 공포일 경로와 스냅숏은 계속 최신 바이트를 씁니다. 상태 ref의 `observed`에 원천 경로별로 받은 바이트의 sha256을 남기고, 결과의 `observed_sources`에 수를 냅니다. 이 기록은 판정을 생략하는 근거가 아니며, 관측 원천은 실행마다 다시 분류합니다. 관측만 바뀐 날은 `main`을 바꾸지 않고 상태 ref만 바꿉니다. 캐시가 원본으로 돌아오면 그 기록을 지웁니다.
- 상태 ref: 행정규칙은 schema 2이며 보관소의 `realpath`를 `originals`에 기록합니다. 일일 실행과 `--assemble-input`은 다른 경로의 보관소를 거부합니다. 보관소를 옮기면 새 경로로 `--restore-originals`를 한 번 실행해 기록을 바꿉니다. 법령은 schema 1 그대로이며 `--originals`를 받지 않습니다.
- 복원 단계: manifest 첫 인수, schema 1 상태(보관소 이전 기준본), 보관소 손실은 같은 단계로 처리합니다. schema 1 상태와 보관소 손실은 `--restore-originals`를 명시해야 합니다. 게시 원천마다 보관 파일이 있으면 그것을, 캐시가 copy_id와 같으면 캐시 바이트를, 현행여부 단독 변경이면 복원한 바이트를 실행별 임시 폴더에 준비합니다. 캐시와 같은 원천은 캐시 파일을 그대로 쓰고, 복원한 바이트만 실행 폴더에 씁니다. 그래서 임시 디스크 사용량은 현행여부 단독 변경 원천의 크기 합이고, 실행이 끝나면 지웁니다. 메모리는 원천 수와 무관하게 한 파일 크기 수준입니다(시험으로 고정). 하나라도 준비하지 못하면 아무것도 바꾸지 않고 거부합니다. 첨부 ON 첫 인수의 게시 검증은 준비한 원본을 읽습니다. 모든 검증 뒤 보관 파일을 설치하고 상태 ref만 바꿉니다(`main` 대조). 새 원천은 다음 실행이 처리합니다. 결과는 `restored_originals`, `prepared_originals`, `reused_originals`(이미 보관된 수), `stored_originals`, `deferred_sources`입니다. `--dry-run`은 같은 검증까지만 하고 아무것도 쓰지 않습니다.
- 운영 기준본의 첫 전환: `--restore-originals --dry-run`으로 복원 수를 확인합니다. 거부되면 문구가 첫 거부 원천을 밝힙니다. 거부가 없으면 `--restore-originals`로 실행합니다. 거부가 있으면 위 재인수 절차의 현재 캐시 재채택으로 새 기준본을 만듭니다. 보관소를 잃은 일일 실행은 본문 변경이 함께 있어도 먼저 복원 안내를 내고, 복원 단계가 그 원천을 밝힙니다. 출력은 개수와 원천 경로뿐이며 XML 원문은 내지 않습니다.
- 원본 보존 재빌드 입력: `python -m core.enforcement_update --corpus admrules --repo <bare> --cache <캐시> --originals <보관소> --assemble-input <새 폴더>`는 게시 원천에 보관 원본을, 그 밖의 원천에 캐시 바이트를 복사한 폴더를 만듭니다. 링크를 쓰지 않으므로 지원 입력 영역 안이고, 보관소가 이 폴더를 통해 바뀌지 않습니다. 게시 원천이 없거나 현행여부 단독 변경을 넘어 바뀌었으면 거부합니다. 출력 폴더는 없어야 하고 캐시, 보관소, 저장소와 겹치면 안 됩니다. 같은 부모 폴더의 `tmp_assemble_` 임시 폴더에 쓰고 성공할 때만 이름을 바꾸므로, 거부하면 출력이 남지 않습니다. `--dry-run`은 거부합니다.
- 게시 뒤 memo 저장이 실패하면 게시는 끝난 것입니다. CLI는 거부와 구분해 종료 코드 3과 `published with a warning`을 냅니다. 이전 memo가 남을 수 있으나, 다음 실행은 stat이 memo와 다른 파일을 다시 해시하므로 판정은 바뀌지 않습니다.
- ref 갱신 실패: `_publish`는 새 pack을 `objects/pack`에 복사한 뒤 ref transaction을 실행합니다(a03c812부터 법령과 행정규칙이 공용). transaction은 `prepare`까지 보내고 Git이 `prepare: ok`를 알린 뒤에만 `commit`을 보냅니다. 단계 응답을 바로 내보내는 Git 2.33.1 이상이 필요하며, 더 오래된 Git은 응답을 기다리며 멈출 수 있습니다. `commit`을 보내지 않은 실패에서는 모든 ref와 게시 결과가 그대로입니다. ref 잠금, 이전 SHA 불일치와 hook 거부는 prepare 실패로 Git이 transaction을 버리고 끝납니다. `prepare: ok`를 받지 못한 그 밖의 경우는 입력 끝에서 Git이 transaction을 버립니다. Git을 시작하지 못한 경우도 ref를 바꾸지 않습니다. 이때 이번 실행이 새로 붙인 pack 파일만 지웁니다(`.idx`부터, `.idx`를 지우지 못하면 그 pack을 남김). 복사 도중 실패도 같습니다. 이미 있던 같은 이름 파일은 지우지 않습니다. `commit`을 보낸 뒤의 실패는 일부나 전부의 ref가 바뀌었을 수 있으므로 pack을 남기고 오류 문구로 ref 확인을 요구합니다. 이 정리는 단일 작성자 조건에 기댑니다. 다른 작성자가 실행 중에 같은 pack 파일을 재사용해 게시하면 지운 객체를 가리킬 수 있으며, 이 경우는 범위 밖입니다. 실행이 강제 종료되면 정리하지 않습니다. `commit` 전이면 남은 pack은 도달할 수 없고 다음 `git gc`가 정리합니다. `commit` 뒤이면 ref가 바뀌었을 수 있으므로 pack은 도달할 수 있는 객체를 담을 수 있습니다. `.idx`를 지운 뒤 `.rev`나 `.pack`을 지우지 못하면 짝 없는 파일이 남습니다. `git gc`는 이 파일을 지우지 않으므로 `git count-objects -v`의 `garbage`로 확인하고 운영자가 지웁니다. 원인을 없앤 뒤 다시 실행하면 정상 갱신됩니다. 법령과 행정규칙 모두 시험으로 확인합니다(#60).
- Git 오류 문구: ref transaction과 `git fast-import`의 실패 문구는 Git stderr의 앞 300자와 끝 300자를 담고, 가운데를 줄였으면 ` [...] `로 표시합니다. Git이 비정상 종료했으면 고정 문구와 콜론 사이에 종료 상태를 괄호로 넣습니다. 종료 코드는 `(exit code 128)`, 신호는 `(signal SIGKILL)`처럼 신호 이름으로 적습니다. 예: `git fast-import failed (signal SIGKILL): `. 신호 자체는 stderr에 원인을 남기지 않으므로 이 상태가 원인을 보입니다. fast-import가 커밋 이름 대신 다른 응답을 내면 이 실행이 그 프로세스를 죽이므로 그 SIGKILL은 적지 않습니다. 응답 없이 출력을 닫았으면 종료 상태를 몇 초(`EXIT_GRACE`) 기다려 적고, 그동안 끝나지 않으면 죽이고 상태를 적지 않습니다(#68). 두 경우 모두 kill 뒤의 회수는 최대 `EXIT_GRACE`초만 기다립니다. 그때까지 끝나지 않은 프로세스는 회수하지 않고, 그 프로세스가 아직 stderr를 쥘 수 있으므로 발췌 없이 문구를 냅니다(#109). 터미널 Ctrl-C처럼 프로세스 그룹 전체가 SIGINT를 받으면 실행은 이 문구 대신 `KeyboardInterrupt`로 끝납니다. fast-import가 커밋을 쓰는 replay 중의 중단이면 대상 저장소는 바뀌지 않고, 같은 신호로 끝난 fast-import의 실패는 이 중단을 바꾸지 않습니다. pack 복사와 ref transaction 중의 중단은 위 'ref 갱신 실패' 항목의 강제 종료와 같으므로 남은 pack과 ref를 확인합니다. 게시가 끝난 뒤의 중단이면 갱신은 이미 게시된 것입니다. Python이 SIGINT를 예외로 바꾸지 않는 실행에서 fast-import만 끝나면 문구가 `(signal SIGINT)`를 보입니다. fast-import의 시작 뒤, 응답이 끊긴 뒤의 종료 상태 대기(#109), 마무리(`done` 쓰기, 입력 닫기, 종료 대기, stderr 읽기) 중에 `KeyboardInterrupt`가 나면 실행은 보내지 못한 입력을 기다리지 않고 버린 뒤 그 프로세스를 죽이고, 최대 `EXIT_GRACE`초 회수를 기다린 뒤 같은 `KeyboardInterrupt`를 냅니다. kill 거부 같은 정리 오류는 이 중단을 바꾸지 않습니다. 그 시간 안에 끝나지 않는 프로세스(커널 안에서 멈춘 경우 등)는 회수하지 않고 넘어갑니다. 두 창에서는 이 실행이 프로세스 객체를 갖지 못하므로 죽이지 못합니다(#96). `Popen` 안의 fork 뒤 중단이면 `Popen`의 정리가 입력을 닫아 fast-import가 스스로 끝나고(ref를 쓰지 않음), 남은 좀비는 표준 라이브러리가 다음 `Popen`에서 회수합니다. `Popen`이 돌아온 뒤 객체를 저장하기 전의 중단이면 표준 라이브러리가 잃은 `Popen` 객체를 입력이 열린 채 보관하므로, fast-import는 인터프리터가 끝날 때까지 입력을 기다립니다. CLI는 이 중단으로 끝나므로 그때 입력이 닫혀 fast-import도 끝납니다. 문구에 넣기 전에 `core/http.py`의 규칙으로 API 키(원문, 퍼센트 부호화와 그 혼합 형태), `OC=` 값과 URL 사용자 정보(`scheme://user:pass@`)를 `***`로 가립니다. 세 규칙의 일치 범위는 원문에서 찾아 겹치면 합치므로 한 규칙이 다른 규칙의 구분자를 지우지 않습니다. ref transaction과 fast-import의 stderr 파일이 길면 앞뒤 창만 읽고, 읽기 시작 때 잰 크기를 넘겨 읽지 않습니다. 읽기는 파일을 쥔 다른 프로세스와 공유하는 오프셋을 쓰지 않고, 물려받은 stderr와 `>>/dev/stderr`의 쓰기는 파일 끝에 붙습니다. 그래서 hook이 남긴 자식이 읽는 도중에 이렇게 써도 그 크기까지의 내용과 가림은 바뀌지 않습니다. 읽는 동안 파일이 짧아지면 발췌를 담지 않습니다. 래퍼나 hook이 `>/dev/stderr`나 `tee /dev/stderr`처럼 덧붙이기 없이 stderr를 다시 열면 앞 문구가 지워지거나 덮입니다. 이때 `OC=` 같은 비밀의 앞 표지가 덮이면 나머지 값이 문구에 남을 수 있으므로, 이런 경로에는 `>>/dev/stderr`나 `tee -a /dev/stderr`를 씁니다(#131). 창 가장자리에 걸린 줄의 일부는 가림 규칙이 알아볼 수 없는 비밀 조각을 담을 수 있으므로, 창을 가린 뒤 그 줄 조각을 통째로 `***`로 바꿉니다. 비밀은 줄바꿈을 담지 않는다고 봅니다. 그래서 한 줄이 창보다 긴 stderr는 그 끝이 `***`만 남습니다. stderr가 줄바꿈 없이 끝나고 마지막 URL의 `://` 뒤에 `/`, `?`, `#`, `@`, 공백이 아직 없으면, 다른 프로세스가 쓰는 중인 인증 정보일 수 있으므로 `://` 뒤를 `***`로 바꿉니다. 그래서 줄바꿈 없이 `https://host`로 끝나는 문구도 `https://***`가 됩니다. `https://host/path`는 그대로입니다(#113). URL 사용자 정보는 scheme 문자가 아닌 글자 뒤에서 찾으므로 `x_https://`처럼 붙은 형태도 가리며, 긴 `a.a.a.` 같은 입력에서도 시간이 입력 길이에 비례합니다. fast-import의 stderr도 임시 파일로 받습니다. 그래서 `git` 래퍼의 자식처럼 다른 프로세스가 stderr를 쥐고 있어도 fast-import가 끝나면 그 프로세스를 기다리지 않습니다(#113). 그 뒤에 쓴 내용은 문구에 없습니다. 가림이나 읽기가 실패하면 stderr 대신 `(standard error withheld: <예외 형식>)`를 담고 오류 유형과 pack 정리는 그대로입니다(#63). 실패한 실행의 폴더(`run-*`)를 지우지 못하면 원래 오류나 중단이 그대로 나가고, `The run folder stays: <경로>` 경고를 냅니다. 이 실행이 멈추지 못한 Git(예: 위 `Popen` 안의 fork 뒤 중단)이 끝나기 전에 그 폴더에 crash report를 쓰면 폴더가 남을 수 있습니다. 이 경우 대상 저장소는 바뀌지 않습니다. 그 Git이 끝난 뒤 폴더를 지웁니다(#113). 저장소를 읽고 쓰는 다른 Git 명령(`Git.run`)이 실패하면 `Git command failed: git <명령><종료 상태>: <stderr 발췌>` 문구를 냅니다. 예: `Git command failed: git cat-file (signal SIGTERM): `. 명령 이름만 적고 나머지 인자는 적지 않으며, 종료 상태와 발췌는 위와 같은 규칙과 길이 상한을 따릅니다. 실행 폴더에 후보 저장소를 만드는 `git init`도 이 문구로 거부합니다. 예: `Git command failed: git init (exit code 128): <stderr 발췌>`. 후보 경로 인자는 적지 않습니다(#78). 법령 history 검사의 compiler 실행은 오류를 `The compiler refuses the law history cache: ` 뒤에 원인 문구를 붙여 감싸므로, 그 안의 `Git.run` 실패도 이 문구로 보입니다(#75). 참조 조회(`Git.ref`)는 `git show-ref --exists`의 종료 코드 2만 '참조 없음'으로 읽습니다. 그 밖의 결과(신호, 손상되거나 읽을 수 없는 ref의 종료 코드 1 등)는 같은 문구로 거부합니다. 예: `Git command failed: git show-ref (signal SIGKILL): `. `show-ref --verify`는 `--quiet` 없이는 없는 참조와 다른 오류에 모두 128을, `--quiet`와 함께는 모두 1을 내므로 둘을 가르지 못합니다(Git 2.47.3 실측, #80).

재현: `python -m pytest tests/test_core/test_admrule_originals.py --basetemp=<새 전용 경로>`. 실행 전에 위 compiler 기준본 인수 절의 세 환경 변수를 지정합니다. 현행여부 두 방향, 같은 이름 사본, 첨부 ON 검증, 실제 상세 XML 고정 자료(메모리 대조군), 거부 형태, 보관소 손상과 설치 실패, 실제 ref 잠금 실패(법령 포함), 복원 재시도의 폴더 fsync, 보관소 경로 변경, 조립 출력 거부, 복원 단계, 두 재인수 절차, date-index 강화를 실제 binary의 전체 빌드와 대조합니다.

### 첨부 ON 기준본 (#22)

compiler를 `--attachments-dir`로 빌드한 기준본은 `--compiler-attachments on --attachments-dir <첨부 캐시 루트>`로 인수하고 갱신합니다. OFF는 #21과 같고 `--attachments-dir`를 받지 않습니다. 상태 ref는 첫 인수의 모드를 기록하고, 이후 실행이 다른 모드를 주면 거부합니다. 루트는 `realpath`로 고정하며, 부분 빌드마다 compiler에 같은 경로를 넘깁니다.

compiler는 키마다 `meta.json`, `convert.json`, `converted.md`만 읽고, 첨부 상태는 판본 본문(frontmatter와 `## 첨부` 절)에만 씁니다. 날짜, 경로, 순서는 바뀌지 않습니다. 증분은 다음과 같이 처리합니다.

1. 참조 관계: 게시 본문(compiler 출력)의 `첨부파일` 항목에서 `원문키`를 읽습니다. date-index의 모든 판본 사본을 읽으며, body가 Git blob이면 blob을, inline이면 그 text를 읽습니다. ON 본문은 항목마다 `원문상태`가 하나이고, `링크오류`가 아닌 항목마다 `원문키`가 있습니다. 이 조건이 깨지면 키를 판별할 수 없으므로 거부합니다. 첨부 없이 빌드한 기준본을 ON으로 인수하면 이 조건으로 거부됩니다(manifest에는 첨부 모드 기록이 없음).
2. 색인: 신원별 키 목록을 작업 폴더 memo `attachment-index-{corpus}.json`에 둡니다. memo는 반영한 `main` SHA를 가지며, 없거나 읽을 수 없거나 `main`과 다르면 본문을 모두 다시 읽어 만듭니다. 권위는 저장소 본문입니다.
3. 변경 감지: 신원마다 그 키들의 세 파일 stat(크기, 수정 시각, ctime, inode, 없음 표지)으로 서명을 만듭니다. 마지막으로 검증한 서명과 다르거나 서명이 없는 신원을 검증합니다. 쓰기는 ctime을 바꾸므로 바이트 변경을 놓치지 않습니다. 서명은 compiler 실행 전에 잽니다.
4. 검증: 검증할 신원의 게시 원천(같은 이름의 게시 사본 포함, 게시되지 않은 새 사본 제외)으로 compiler를 실행해, 판본 요약(경로와 순번 제외, body sha 포함)을 기준본과 비교합니다. 법령 history 대조와 한 번의 실행으로 합칩니다. 같으면 받아들이고 서명을 기록합니다. 예: 실패 키의 재시도가 같은 사유로 실패해 `fetched_at`만 바뀜, `convert.json`의 `converter`만 바뀜. 다르면 `An attachment change alters the published revision ...`로 거부합니다. 손상 기록으로 compiler가 실패해도 거부합니다.
5. 새 판본: 부분 빌드와 재생은 위 단계와 같습니다. 새 판본 본문에 `미수집` 또는 `미변환` 항목이 있으면 거부합니다(정책 거부). 일시 상태를 게시하면 수집 뒤 다음 증분이 매번 거부하기 때문입니다. `수집실패`와 `변환실패`는 받아들입니다. 게시 뒤 재생 대상 신원은 부분 빌드 본문으로 색인을 갱신하고 서명을 비웁니다. 다음 실행이 그 신원을 다시 검증합니다.

게시 판본의 본문을 바꾸는 첨부 변경은 재생하지 않고 거부합니다(설계 결정, #22). 이유는 다음과 같습니다.

- 기존 판본을 바꾸는 입력은 #21에서도 거부하고 재인수로 처리합니다. 첨부 변경도 그 판본 시행일 뒤 커밋 SHA를 모두 바꿉니다.
- 운영은 변환한 첨부를 다시 변환하지 않고 새로 받은 첨부만 변환합니다(사용자 결정 2026-12-15). 게시 판본의 본문은 원문을 다시 받아 바이트가 바뀐 경우, 미수집 키를 뒤에 받은 경우, 실패 키의 재시도가 성공한 경우에만 바뀝니다.
- 재생은 대개 몇 년 전 판본부터 이력을 다시 쓰므로 전체 재빌드와 비용 차이가 작습니다. 부분 빌드의 정합 논증은 기존 판본 불변을 전제합니다.

이런 거부는 위 재인수 절차(같은 첨부 캐시로 전체 시행일 빌드, 새 manifest로 첫 실행)로 처리합니다. 기준본은 첨부 수집과 변환을 마친 뒤에 빌드합니다. 기준본에 `미수집` 항목이 남으면 그 키를 받는 날 증분이 거부합니다.

비용: 첫 인수(또는 memo 손실)는 키가 있는 모든 신원을 compiler로 한 번 검증합니다. 법령은 history 대조와 합쳐 전체 빌드 한 번이고, 행정규칙은 이 비용이 새로 듭니다. 첫 인수는 모든 판본 본문도 한 번 읽습니다. 일일 실행은 참조 키마다 파일 세 개를 stat합니다. 전날 재생한 신원과 서명이 바뀐 신원만 compiler로 다시 검증합니다. 결과의 `checked_attachment_identities`가 검증한 신원 수입니다.

재현: `python -m pytest tests/test_core/test_enforcement_attachments.py --basetemp=<새 전용 경로>`. 실행 전에 위 compiler 기준본 인수 절의 세 환경 변수(`LEGALIZE_COMPILER_BIN_DIR`, `LEGALIZE_LAWS_COMPILER_SHA256`, `LEGALIZE_ADMIN_COMPILER_SHA256`)를 지정합니다. 실제 binary로 법령과 행정규칙의 ON 기준본을 인수하고, 새 판본(새 키와 기존 판본과 공유한 키)을 더한 증분이 같은 첨부 캐시의 ON 전체 빌드와 HEAD SHA, 커밋별 tree(`git log --format='%H %T %s'`), date-index가 같은지 대조합니다. 거부 사례는 저장소와 상태 ref가 그대로인지 확인합니다.

### 지원 입력 영역

지원 입력 영역은 실제 경로로 고정한 캐시, 일반 파일과 폴더, UTF-8 이름입니다. 링크와 특수 파일은 영역 밖입니다.

- `--cache`는 시작할 때 `realpath`로 고정합니다. compiler와 증분이 같은 실제 경로를 읽습니다.
- compiler가 읽는 폴더(법령 `detail`과 선택 `history`, 행정규칙 캐시 루트와 선택 `retired`)는 링크가 아닌 실제 폴더입니다.
- 이 폴더의 항목은 모두 일반 파일이나 폴더이고 이름은 UTF-8입니다. 원천 확장자(`.xml`, `history`의 `.json`)를 가진 항목은 일반 파일입니다.
- 검사는 이 폴더들을 `lstat`으로 한 번 나열합니다(`check_input_domain`). 영역 밖이면 `Unsupported cache input`으로 저장소와 상태 ref를 바꾸기 전에 거부합니다.
- 읽을 수 없는 일반 파일, 빈 파일, 파싱 불가 파일은 영역 안입니다. compiler 판단을 따릅니다.
- 행정규칙 `current_snapshot.json`은 compiler 공포일 경로만 읽습니다. 시행일 경로(`compile_enforcement`)는 읽지 않고 manifest에 `current_snapshot_applied: false`를 적으므로 증분도 보지 않습니다.

정상 수집기는 링크와 특수 파일을 만들지 않습니다. 강제 종료로 남는 `core/atomic_io.py`의 `tmp*.tmp`는 일반 파일이고 원천 확장자가 아니므로 영역 안이며 compiler도 읽지 않습니다. 운영 캐시 조사 결과는 #21에 있습니다. VM에 연결하기 전에 VM 캐시를 같은 방법으로 조사합니다.

### 캐시 입력 경계

pipeline은 캐시 항목을 compiler가 받을지 스스로 판단하지 않습니다. compiler가 나열하는 항목을 같은 규칙으로 나열하고, 항목마다 지문(sha256, 읽을 수 없으면 `kind:unreadable` 표지)을 두어 변경만 감지합니다. 새 항목이나 바뀐 항목은 링크로 부분 빌드에 그대로 넘기고, compiler 종료 코드로만 판단합니다. 진단 문자열은 읽지 않습니다. 첫 부분 빌드와 history 검사에는 게시된 원천 하나(앵커)를 넣어, 입력이 정상일 때 빌드가 성공으로 끝나게 합니다. 다음 회차의 부분 빌드에는 새 원천의 이웃인 게시 원천이 들어갑니다.

| 지점 | 코드 | 분류 | 내용 |
|---|---|---|---|
| 캐시 경로 | `update` | 계약 일치 | `realpath`로 고정해 compiler와 증분이 같은 폴더를 읽습니다. |
| 지원 입력 영역 | `check_input_domain` | 영역 정의 | 링크, 특수 파일, UTF-8이 아닌 이름, 원천 확장자를 가진 폴더, 실제 폴더가 아니거나 나열할 수 없는 폴더를 먼저 거부합니다. |
| 법령 `detail` 폴더 | `check_input_domain` | 계약 일치 | compiler는 `is_dir()`이 거짓이면 실패합니다. 증분도 거부합니다. |
| 원천 이름 선택 | `_compiler_names` | 계약 일치 | Rust `Path::extension`과 Python `Path.suffix`가 같은 이름을 고릅니다(`.xml`, `..xml`, 대문자 확장자, 끝 점). 파일 종류는 보지 않습니다. |
| 원천 항목의 내용 | `_fingerprint`, `_subset_cache` | compiler 판단 | 읽을 수 없는 파일, 빈 파일, 파싱 불가 파일을 그대로 넘깁니다. |
| 행정규칙 가림 | `_with_copies` | compiler 판단 | 같은 이름의 현행 원천과 `retired/` 사본, 그 신원을 함께 넘깁니다. 게시된 `retired/` 사본과 이름이 같은 새 현행 원천(철회 뒤 재수집)도 이름만으로 거부하지 않고 compiler 결과로 판단합니다. |
| 행정규칙 `retired` 폴더 | `check_input_domain`, `list_sources` | 계약 일치 | 실제 폴더면 안을 나열하고, 없으면 없는 것으로 봅니다. 그 밖은 영역 밖입니다. |
| 행정규칙 `current_snapshot.json` | 없음 | 계약 일치 | 시행일 경로의 compiler가 읽지 않으므로 증분도 읽지 않습니다. |
| 법령 `history` 폴더 | `check_input_domain`, `_history_files` | 계약 일치 | 없으면 history가 없는 것으로 봅니다(compiler `is_dir()`과 같음). 그 밖은 영역 밖입니다. |
| history 항목의 내용 | `_history_files`, `_check_history` | compiler 판단 | 항목 지문이 상태 ref와 다르면(인수 뒤 첫 실행 포함) 앵커와 실제 history 폴더로 compiler를 실행합니다. 이름은 UTF-8 원문으로 상태에 둡니다. |
| history 값 읽기 | `_laws_history` | 계약 일치 | compiler가 받은 뒤에만 읽습니다. 파일을 이름 바이트 순서로 읽고 뒤 값이 이깁니다. 정수와 실수는 문자열로 두어 크기 제한이 없고, 모르는 필드의 잘못된 UTF-8도 읽기를 막지 않습니다. serde가 받는 두 형식(객체, 필드 순서 배열과 기본값)을 같은 값으로 읽습니다. |
| 게시 판본의 history 표지 | `_check_published` | compiler 판단 | 해당 신원을 다시 빌드해 판본 요약이 같으면 받아들입니다. |
| 빈 입력 판정 | `_anchor` | compiler 판단 | 진단 문자열 대조를 없앴습니다. 앵커가 있으므로 종료 코드 0이 유일한 성공 신호입니다. 앵커는 지문이 `copy_id`와 같은 첫 게시 원천입니다. |
| compiler 정렬 이웃 | `plan_update` | 계약 일치 | compiler는 원문 공포일 문자열과 이름이 같은 원천끼리 공포번호와 MST를 숫자로 비교하고, 숫자가 아니면 중단(panic)합니다. 같은 키의 기존 식별자를 부분 빌드에 넣어 전체 빌드의 실패를 그대로 재현합니다. |
| 묶음 안 순서 | `_merge` | 정책 거부 | 부분 빌드가 기존 판본끼리의 순서를 바꾸면 거부합니다. |
| 재생 대상 키 순서 | `plan_update` | 방어 거부 | 부분 빌드의 재생 대상 신원 키 순서가 게시 순서와 다르면 거부합니다(`Subset order of rebuilt identities differs from the published order`). |
| 경로 조상과 자손 | `plan_update` | 계약 일치 | git은 한 경로에 파일과 폴더를 함께 둘 수 없어 compiler가 실패합니다. 양쪽 식별자를 부분 빌드에 넣어 같은 실패를 재현합니다. 경로는 바이트로 비교합니다. compiler는 대소문자를 접지 않습니다. 법령 compiler는 이름을 NFC로 바꾸지 않으므로 NFC/NFD만 다른 법령 경로는 서로 다른 경로입니다. 행정규칙 compiler는 이름을 NFC로 바꾸므로 같은 경로가 됩니다. 같은 경로를 다른 신원이 차지하는 경우는 같은 디렉터리 이웃으로 다룹니다. |
| 범위 반복 | `plan_update` | 계약 일치 | 수렴하지 않는 회차는 구성원을 늘리거나 같은 입력을 다시 빌드해 다음 회차에 수렴합니다. 그래서 신원 수가 반복 상한입니다. |
| LLM 원장 | `_ledger_digest` | 변경 감지 | sha256이 상태와 다르면 거부합니다(다시 인수). |
| manifest, date-index | `adopt`, `read_index` | compiler 출력 | 엄격한 형식과 왕복 검사를 합니다. 인수는 manifest revision의 중복을 거부하고, `commit_sha`만 뺀 revision 전체(순번, 경로 포함)를 date-index와 JSON 타입까지 직접 비교합니다. |

차등 시험 `tests/test_core/test_enforcement_boundary.py`는 위 지점마다 형식 변형을 만들어 실제 binary로 대조합니다. 영역 밖 변형은 `Unsupported cache input`으로 먼저 거부하고 저장소와 상태 ref가 그대로여야 합니다. 영역 안 변형은 같은 캐시에서 compiler 전체 빌드와 증분의 수용 여부가 같아야 합니다. 수용하면 이력이 같고, 거부하면 저장소와 상태 ref가 그대로입니다. 영역 안에서 전체 빌드가 받는 입력을 증분이 거부하는 경우는 위 정책 거부뿐입니다. 조건은 전체 빌드가 기존 판본이나 그 순서를 바꿀 때, 사건일 관련 거부에서는 전체 빌드가 기존 커밋 SHA를 바꿀 때, 그리고 history 중첩 한도입니다. 범위를 정한 정책 거부도 있습니다. 날짜 미정 판본 하나에 원천 사본이 둘 이상인 입력과, 첨부 ON에서 새 판본에 `미수집` 또는 `미변환` 첨부가 있는 입력입니다.

결과로 본 처리 예:

- 법령 파싱 불가 새 원천: compiler가 건너뜁니다. 증분은 지문을 상태 ref에 기록하고, 바뀌기 전까지 다시 빌드하지 않습니다.
- 행정규칙 현행 원천과 가려지지 않은 `retired/*.xml`의 파싱 불가: compiler가 실패합니다. 증분도 거부합니다.
- 가려진 `retired/*.xml`의 파싱 불가, 빈 파일: compiler가 건너뜁니다. 증분도 받아들입니다.
- 폴더, 링크, 특수 파일인 원천 항목: 영역 밖이므로 증분이 먼저 거부합니다.

`--compiler-attachments`는 운영자 선언입니다. 기준본 빌드에 쓴 값을 그대로 줍니다. ON 선언은 첨부 항목이 있는 기준본 본문에서 첨부 상태를 확인합니다. OFF 선언은 본문을 읽지 않으므로 ON 기준본을 OFF로 인수하는 실수는 감지하지 않습니다.

공개 제약:

- 지원 입력 영역은 실제 경로로 고정한 캐시, 일반 파일과 폴더, UTF-8 이름입니다. 링크와 특수 파일은 compiler가 받더라도 증분이 거부합니다.
- 첫 인수는 현재 history가 가리키는 게시 MST를 다시 빌드해 기준본과 대조합니다. 빌드 뒤 history에서 사라진 MST 항목은 확인하지 못하므로 빌드에 쓴 캐시로 인수합니다. history가 대부분의 법령을 가리키면 이 대조는 전체 빌드에 가까운 비용이 듭니다.
- 첫 인수는 캐시 전량을 해시하고 manifest 전체를 읽는 운영 실행입니다.
- 첨부 ON 증분은 실행하는 동안 첨부 캐시에 쓰는 작업(`attachments fetch`, `convert`, `--prepare-attachments`)이 없어야 합니다. compiler는 잠금 없이 읽습니다. 실행 중에 게시 판본의 키가 바뀌면 이번 실행의 검증과 부분 빌드가 바뀌기 전과 뒤의 상태를 섞어 읽을 수 있습니다. 서명은 compiler 실행 전에 재므로 다음 실행이 서명 차이로 그 신원을 다시 검증하고, 게시 본문과 다르면 거부합니다. 공포일 update와 같은 수집 락 안에서 차례로 실행합니다.
- 첨부 색인 memo와 원천 digest memo는 작업 폴더에 둡니다. 운영자 외에는 작업 폴더를 쓰지 않는다는 전제입니다.
- 증분 뒤에도 compiler manifest와 `.label-date-applied.json`은 인수 시점 상태로 남습니다. 최신 상태는 `main`의 date-index와 상태 ref에 있습니다.
- digest memo는 권위 자료가 아닙니다. 크기, 수정 시각, ctime, inode를 모두 되돌린 변경은 감지하지 못합니다. 시스템 시계 조작, 파일시스템 직접 편집, memo 파일 변조가 그런 경우입니다. ctime을 따로 기록하지 않는 파일시스템(FAT, exFAT 등)에서는 수정 시각을 되돌린 같은 크기 변경도 놓칠 수 있으므로 캐시를 그런 파일시스템에 두지 않습니다. 의심되면 memo를 지우고 실행해 전량을 해시합니다.
- 실행마다 HEAD date-index의 revision 요약 전체와 first-parent 이력을 읽습니다. VM에 연결하기 전에 운영 사본에서 최대 RSS를 측정합니다.
- 호출자는 실행 중 대상 저장소의 단일 작성자 조건을 지켜야 합니다. ref 트랜잭션은 이전 SHA를 대조하지만 자체 락은 없습니다.
- 기존 미래 커밋 앞에 판본이 들어가면 시작일 뒤 커밋 SHA가 모두 바뀌어 `main`이 fast-forward가 아니게 됩니다. 원격 push 방식은 이 명령의 범위 밖이며 수동으로 결정합니다.
- 공포일 update를 먼저 실행하고 시행일 update를 이어서 실행합니다. 이 순서를 VM 수집에 연결하는 일은 운영 변경입니다.
- 경로 조상과 자손 충돌(한 신원의 파일 경로가 다른 신원 경로의 폴더가 되는 경우)과 공포일 없는 판본이 한 시행일 묶음에 함께 있으면, 증분은 전체 빌드가 거부하는 입력을 게시할 수 있습니다. 순서 검사와 묶음 확장은 재생 대상 신원만 보고, 조상과 자손 신원은 기준본 커밋을 다시 씁니다. 이 입력은 법령 이름에 `/`와 `.md` 경로 조각이 있어야 생깁니다. 행정규칙 compiler는 이름의 `/`를 공백으로 바꿉니다. 로컬 운영 법령 저장소 `kr/`에는 둘째 단계 폴더가 없으므로 정상 수집은 이 입력을 만들지 않습니다. 재현: 13차 codex 판정의 `test_round13_review.py::test_file_directory_order`(#21).

## 환경 설정

```bash
# 필수
LAW_OC=your-openapi-key

# 선택사항
WORKSPACE_ROOT=/path/to/LEGALIZE-KR-WORKSPACE-ROOT
LEGALIZE_CACHE_DIR=/path/to/cache
LEGALIZE_KR_REPO=/path/to/legalize-kr
PRECEDENT_KR_REPO=/path/to/precedent-kr
ADMRULE_KR_REPO=/path/to/admrule-kr
ORDINANCE_KR_REPO=/path/to/ordinance-kr
LEGALIZE_ATTACHMENT_CACHE_DIR=/path/to/attachments  # 기본값: {LEGALIZE_CACHE_DIR}/attachments
KORDOC_BIN=/path/to/kordoc                          # 기본값: PATH의 kordoc
```

## CI/CD

정기 워크플로의 실행 시각, 명령과 검증 단계는 `AGENTS.md`의 "정기 워크플로" 절에 있습니다. 수동 작업을 시작하기 전에 그 절의 예약 시각을 확인합니다.

## API

- **데이터 소스**: [국가법령정보센터 OpenAPI](https://open.law.go.kr)
- **인증**: `LAW_OC` 환경변수
- 공유 HTTP 실행기는 재시도 로그와 호출자가 출력하는 실패 예외에서 `OC` 쿼리 값과 현재 인증 키를 `***`로 가립니다. `OC=`는 대소문자를 가리지 않고, `OC` 앞이 퍼센트 escape이면 그 escape가 ASCII 영문자를 나타내지 않을 때, 그 밖에는 앞 문자가 ASCII 영문자가 아닐 때 인자 이름으로 봅니다. 그래서 `LAW_OC=`, `_OC=`, `%26OC=`, `%3FOC=`의 값도 가립니다. `DOC=`, `kordoc=`, `%44OC=`(`DOC=`의 인코딩)처럼 ASCII 영문자 뒤에 붙은 OC는 다른 이름이므로 그대로 둡니다. 다른 문자 체계의 글자 뒤는 가리는 쪽으로 봅니다. 여러 겹 퍼센트 escape(`%253FOC=`)와 JS escape(`\u003FOC=`, `\x3fOC=`) 뒤도 인자 이름으로 보며, 이 형태는 ASCII 영문자를 나타내도(`%2544OC=`, `%254AOC=`, `\u0044OC=`) 가립니다. 종전에는 이 가운데 끝 글자가 숫자인 형태만 가렸습니다. 값이 따옴표(`"`, `'`)로 시작하면 같은 따옴표가 닫힐 때까지, 닫히지 않으면 줄 끝까지 값으로 보고 가립니다. 따옴표 안의 `\`는 다음 글자를 escape합니다. 값이 escape한 따옴표(`\"`, `\'`)로 시작하면 다음 escape한 따옴표나 줄 끝까지 가리고, 따옴표 앞의 두 개 이상 연속한 `\`는 값 안의 글자로 봅니다. 닫는 따옴표 뒤에 붙은 글자(`'abc'tail`)도 `&`나 공백 전까지 값으로 봅니다. 값 안에서 다시 나오는 `OC=` 바로 뒤의 따옴표 값도 함께 가립니다(#70). 셸과 JSON 인코더가 만드는 형태도 가립니다(#74). 따옴표 바로 뒤의 따옴표 구간은 이어진 값으로 봅니다(`'a'"'"'b c'`, `'a'\''b c'`). 여는 따옴표 앞의 `$`(`$'a b'`)는 따옴표에 포함합니다. 작은따옴표 안의 `\'`는 셸 따옴표를 닫을 수도 있으므로 그 값은 줄 끝까지 가립니다. `\`가 두 개 이상 붙은 따옴표(`\\\"`, JSON 안의 JSON)로 시작하는 값도 줄 끝까지 가립니다. 따옴표 밖의 `\`는 다음 글자를 값에 포함합니다(`a\ b`). `OC%3D`, `%253D` 바로 뒤의 따옴표도 값을 엽니다. 값 중간에 나와도 같으므로 `OC=a%253D"b c" next`는 `OC=*** next`가 됩니다. 따옴표 안에서 `OC=`, `OC%3D`, `%253D` 바로 뒤에 따옴표나 `\`가 오면 닫는 따옴표인지 안쪽 값의 여는 따옴표인지 모호하므로 줄 끝까지 가립니다. URL 안의 URL처럼 `=`까지 인코딩한 이름(`OC%3D`, `OC%253D`)과 `\`를 퍼센트 인코딩한 JS escape(`%5Cu003F`, `%5Cx3f`, `%` 없는 `5Cu003F`도 포함) 뒤의 OC도 인자 이름으로 봅니다. 둥근 따옴표(`“v w”`), 값 중간에서 여는 따옴표(`OC=a"v w"`), HTML entity(`&quot;`), JS `escape()`의 `%uXXXX`는 두 경로에 그 형태를 만드는 인코더가 없으므로 다루지 않습니다. 값 중간의 따옴표를 여는 따옴표로 보면 `Invalid URL '...?OC=v': ...`처럼 URL을 감싼 닫는 따옴표가 값 바로 뒤에 오는 문구의 나머지가 지워집니다. 키와 `OC=` 값은 원문에서 함께 찾아 가리므로 키가 `OC` 이름과 겹쳐도 값을 놓치지 않습니다. Git 오류 문구 가림도 같은 규칙과 같은 범위 병합 코드를 씁니다(#67, #71). 다른 가림 범위와 맞닿지 않는 빈 `OC=` 값은 가릴 값이 없으므로 Git 오류 문구에서는 `OC=`로 두고, HTTP 로그와 예외는 종전처럼 `OC=***`로 씁니다. 원천 응답의 글을 담는 예외 문구에도 같은 규칙을 씁니다. 네 문서 유형의 실패 응답(`result`, `msg`), 요청과 다른 일련번호나 ID를 적는 예외, 행정규칙의 예상과 다른 루트, 법령 현행 목록의 불완전한 행, 판례의 부재 응답이 대상입니다. 그래서 이 예외를 적는 로그와 법령 실패 장부에도 키가 남지 않습니다(#199). 요청과 응답 객체의 URL과 인증 파라미터는 바꾸지 않으므로 직접 로그에 남기지 마세요. `urllib3.connectionpool`의 DEBUG 로그는 요청 URL을 기록하므로 수집 시 활성화하지 마세요.
- 파일에 저장하는 링크에는 키를 남기지 않습니다(#178). 국가법령정보센터는 목록의 `상세링크`에 요청한 키를 `OC=<키>`로 넣어 보냅니다. `ordinances/cache.put_history_entries`는 `자치법규상세링크`에서 이 매개변수를 이름까지 빼고 저장합니다. 원천이 쓰는 `OC=값` 형태만 빼고, 다른 필드와 escape한 형태는 고치지 않습니다. 링크를 다시 쓸 때는 자신의 키를 `OC`로 붙입니다. 이전에 저장한 목록은 지금처럼 읽으며, 읽을 때 파일을 고치지 않습니다.
- `cache/pack.py`는 캐시의 파일 안에 키가 든 링크가 있으면 manifest를 만들지 않고 종료 코드 1로 끝냅니다(#178). 오류는 `Cannot pack the cache: files with an API key in a link: <개수>: <경로>, ...`이며 키 값은 적지 않습니다. URL 구분자(`?`, `&`) 바로 뒤의 `OC=값`만 세며, HTML의 `&amp;`, 여러 겹까지의 퍼센트 escape, JSON과 JS의 escape(`\u003F`, `\u0026`, `\u003d`, `\x3F` 등)로 적은 구분자와 등호도 찾습니다. JS escape의 등호를 다시 퍼센트 escape한 것(`%5Cu003d`)이나 이름과 값의 글자를 JS escape한 것(`\u004F`)은 찾지 못합니다. 원천과 이 저장소의 코드는 그런 형태를 만들지 않습니다. 이미지처럼 압축된 바이트에 우연히 든 것은 거르며, 그래서 바로 앞이 깨진 글자인 링크는 놓칠 수 있습니다. 압축된 바이트를 ASCII 글자로 적은 파일(ASCII85를 쓰는 PDF 등)은 거르지 못해, 키가 없어도 거부할 수 있습니다. 이때는 오류에 나온 파일을 직접 확인합니다. 값이 없거나 `***`(퍼센트 escape 포함)이면 세지 않습니다. 압축한 파일의 안은 보지 못합니다. 이 오류가 나면 이미 만든 캐시 압축본도 배포하지 않습니다.
- **Rate limit**: thread-safe 스로틀. 간격은 `core/config.py`의 `REQUEST_DELAY_SECONDS`이며 환경 변수 `LAW_API_REQUEST_DELAY_SECONDS`로 바꿉니다.

## 주의사항

- 6개 MST는 파싱 불가능 (GitHub Issues 참조)
- 2개 MST는 메타데이터 누락 (GitHub Issues 참조)
- `소관부처` 필드는 항상 YAML 리스트 형식
- **판례 긴 파일명 capping**: 형사 병합/분리 판결은 `사건번호` 한 필드에 수십~수백 개 사건번호를 쉼표로 나열하는 경우가 있어, 그대로 파일명으로 쓰면 macOS APFS의 `NAME_MAX=255 bytes` 제한을 초과해 `git checkout`이 실패한다. `precedents/converter.py`의 `cap_filename_bytes`가 파일명 stem을 UTF-8 기준 180바이트로 cap하고, 잘린 경우 `_{판례일련번호}`를 접미사로 붙여 고유성을 보존한다. `compiler-for-precedent`(Rust 재구현)도 동일한 로직을 갖는다.

## 자치법규 업데이트 실패 처리

### 연혁 원천의 CDATA 오류

원천 서버는 상세 원본의 CDATA에 XML 금지 문자가 있으면 XML 대신 XHTML 오류 페이지를 돌려줍니다.
`python -m ordinances.fetch_cache --history`의 전체 연혁 수집은 이 오류를 검증한 뒤 보류하고, 다음 전체 수집에서 다시 조회합니다.

- **오류 형식:** 한 조회의 첫 두 응답이 HTTP 200의 같은 오류 페이지이고, 페이지의 일련번호와 금지 문자가 요청한 판본에 맞을 때만 후보로 봅니다.
- **제외:** 현행, 게시된 판본, 폐지, `deferred_revisions.yaml`의 판본, 상세 XML이 있는 판본은 보류하지 않습니다.
- **대조:** 뒤 판본의 원문과 같은 기관의 다른 법규 원문을 다시 받아 확인합니다. 원문이 없다고 알려진 판본은 대조에 쓰지 않습니다. 고른 대조 판본에서 유효한 원문을 받지 못하면 다음 후보를 쓰며, 후보는 다섯 개까지입니다. 뒤 판본이 없는 단독 판본과 같은 날 폐지된 판본은 ID 조회의 부재 응답과 공포일별 연혁 목록도 확인합니다.
- **목록:** 전체 연혁 목록은 모든 쪽의 전체 건수가 같고 행이 빠지지 않아야 합니다. 어긋나면 상세를 받기 전에 실패합니다.
- **게시 이력:** `--published-repo`의 HEAD 전체 이력에서 읽습니다. 기본값은 `ORDINANCE_KR_REPO`입니다. shallow 저장소는 거부합니다.

모든 후보가 통과해야 `unresolved_history.json`에 ID, 사유, 응답 SHA-256, 확인 시각을 적습니다. 하나라도 통과하지 못하면 기록하지 않고 실패합니다.
오류 페이지를 상세 XML이나 영구 부재로 저장하지 않습니다. 한 실행에서 오류 페이지를 받은 판본은 뒤에 404나 부재 응답이 와도 영구 부재로 저장하지 않습니다. 부분 조회와 `--skip-list`에서는 이 오류가 실패입니다.
`--max-new-details` 한도 안에서는 확인한 지 오래된 재조회 건과 새 판본을 함께 처리합니다.
다시 조회해 정상 XML을 받으면 ID, 일련번호, 공포일자, 폐지 여부, 조문을 목록과 대조하고 원문을 저장한 뒤 기록에서 뺍니다.
기록한 판본이 연혁 목록에서 사라지거나 ID가 바뀌면 상세를 받기 전에 실패합니다. 원천을 확인하고 `unresolved_history.json`에서 그 일련번호를 직접 빼야 다시 진행합니다.
`ordinances.update`는 이 기록과 ID가 같은 과거 판본에 상세 XML이 없으면 건너뛰고, 일련번호와 건수를 로그와 통계(`unresolved`)에 남깁니다. 현행 판본이거나 ID가 다르면 정상으로 조회하므로 실패가 드러납니다.
이미 게시한 법규의 과거 판본은 원문을 받은 뒤 재빌드로 게시합니다.

형식이 다른 오류는 `ordinances/data/known_detail_failures.yaml`에 만료일과 함께 둡니다.

### 게시

`python -m ordinances.update --commit`은 현재 HEAD 이력으로 수집 중복을 판단합니다.
보관 브랜치에만 있는 판본은 수집 대상에서 제외하지 않습니다.
처음 게시할 선택 판본은 유효한 XML 캐시가 있어도 공식 원문을 다시 조회합니다.
MST로 조회해도 응답의 법규 ID와 일련번호가 요청과 일치해야 캐시를 저장합니다.
연혁 캐시 `history/{MST}.xml`의 일련번호가 없거나 파일명과 다르면 Python import와 Rust 컴파일러 모두 해당 입력을 거부합니다. 기존 ID 기반 현행 캐시 형식은 유지합니다.
수집 오류가 있으면 기존 캐시로 파일을 쓰거나 커밋하지 않고 실패합니다.
이미 HEAD에 반영한 일반 판본은 중복 방지로 건너뜁니다. 같은 일련번호의 원문 정정은 원본 대조와 별도 정정 커밋으로 반영합니다.
변환 오류가 있거나 선택한 판본이 HEAD 이력에 남지 않으면 명령은 실패합니다.
원천의 명시적 부재 응답이 `_no_result_serials.txt`에 기록된 판본은 미반영 검사에서 제외합니다.
상세 요청의 404는 부재로 기록하지 않고 그 자치법규만 보류합니다. 더 새 판이 이미 게시되어 넣을 수 없는 판은 그 판만 뺍니다. 이런 판만 있으면 나머지를 게시한 뒤 3으로 종료합니다. 자세한 내용은 [`ordinances/README.md`](ordinances/README.md#상세-요청의-404)에 있습니다.
다시 상세 캐시를 확보한 판본은 과거 부재 기록이 있어도 HEAD 반영을 검사합니다.
같은 조문 번호가 중복되거나 조문 시작 표기가 연달아 반복되면 `원문오류` 목록과 본문 경고를 추가합니다.
오류 판본은 조문 번호, 가지번호, 조문 여부, 제목, 내용 및 부칙의 날짜, 번호, 내용을 원천 XML의 필드 순서대로 표시합니다.
각 값은 코드 블록에 담으며 공백, 줄바꿈, 중복, 기호를 그대로 보존합니다. XML 표준에 따른 엔티티 해석과 줄바꿈 처리는 적용됩니다.
조문을 합치거나 번호를 고치거나 항을 다른 조문으로 옮기지 않습니다. 원본 XML 캐시도 수정하지 않습니다.
정상 판본의 형식은 유지합니다. Python import, 일일 갱신, Rust 컴파일러의 세 실행 모드에 같은 규칙을 적용합니다.
XML 문법 오류와 판본 식별번호 불일치는 여전히 실패합니다. 오류 표시가 없는 출력으로 대체하지 않습니다.

`ordinances/data/deferred_revisions.yaml`은 이전에 보류한 여섯 판본의 재조회 목록도 제공합니다.
아직 게시하지 않은 목록의 판본은 검색 기간 밖에서도 조회합니다. 중복 조문 원본은 이제 오류 표시와 함께 게시하므로 보류 해시나 만료일이 게시를 차단하지 않습니다.
재조회가 실패하면 기존 캐시로 게시하지 않습니다. 기존 이력에 반영한 동일 판본은 다시 커밋하지 않습니다.

이 기록은 영구 부재를 뜻하지 않습니다. 현행 캐시 갱신과 일일 업데이트는 복구된 판본을 다시 조회합니다. 자치법규의 일일 업데이트는 조회 기간의 판만 다시 조회합니다. 연혁 일괄 수집은 기존 부재 기록을 건너뜁니다.
일일 워크플로는 이 명령이 실패하면 게시 단계로 진행하지 않습니다. 확인하지 못한 자치법규만 빼서 3으로 끝나면 나머지를 게시합니다(`ordinances/README.md`의 "증분 수집" 절).
오류를 수정하고 다시 실행하면 이미 커밋한 판본은 건너뛰고 남은 판본을 처리합니다.
`python -m ordinances.import_ordinances`도 변환 오류가 있으면 실패 종료합니다.

자치법규 import는 상세 XML을 한 건씩 읽고 후보별 임시 파일에 저장합니다.
일련번호 문자열 순서로 렌더링한 뒤 공포일, 일련번호 숫자, 경로 순서로 게시합니다.
저장소의 상위 디렉터리에 쓰기 권한과 후보별 XML, 렌더 본문, 폐지 원문을 보관할 공간이 필요합니다.
정상 종료하거나 예외가 발생하면 임시 디렉터리를 지웁니다.

자치법규 import는 HEAD에 이미 반영한 판본을 파일 쓰기 전에 제외합니다.
과거 판본의 재시도가 최신 본문을 되돌리는 경우 업데이트를 중단합니다.
이 경우 기존 이력을 보존한 별도 저장소에서 개정 순서를 검증한 뒤 복구합니다.
기존 문서의 경로도 충돌 검사에 포함하므로 새 ID가 같은 이름의 기존 문서를 덮어쓰지 않습니다.

현행 캐시 갱신은 목록의 남은 페이지 수와 캐시에 없는 상세 수를 나누어 요청 예산을 검사합니다.
이미 캐시된 상세를 신규 요청으로 계산하지 않으며, 현행 목록도 지정한 워커 수로 수집합니다.
Rust 컴파일러는 이 수집 예산에 관여하지 않으며 기존 캐시 입력 형식을 유지합니다.

자치법규 목록의 공포일자 범위는 공식 API 인자 `ancYd`로 요청합니다.
`prmlYd`는 자치법규 목록에서 무시되어 전체 목록을 반환하므로 사용하지 않습니다.
반환된 항목의 공포일자도 다시 검사합니다. 이 변경은 캐시 XML과 Rust 변환 규약을 바꾸지 않습니다.
명세: https://open.law.go.kr/LSO/openApi/guideResult.do?htmlName=ordinListGuide

폐지 판본의 조문 구조에 오류가 있으면 현행 파일은 삭제하되, 삭제 커밋 본문에 경고와 원문 필드를 보존합니다. 파일이 없는 폐지 판본도 Git 이력에서 원문을 확인할 수 있습니다.

공포일자가 없거나 날짜로 해석할 수 없으면 Python과 Rust는 정렬 및 Git 커밋 날짜에 1970-01-01을 사용합니다. Markdown의 원문 날짜는 수정하지 않습니다. 유효한 1970년 이전 날짜는 실제 날짜 순서로 정렬하고 Git 타임스탬프만 1970-01-01로 보정합니다.
