# admrules

Administrative rules pipeline package for `target=admrul`.

Scope:

- `api_client.py`: `admrul` and `admrulOldAndNew` API wrappers.
- `cache.py`: raw history detail XML cache under `.cache/admrule/`.
- `checkpoint.py`: resumable page/detail checkpoint.
- `fetch_cache.py`: `history=True` / `nw=2` history list and detail cache fetch loop.
- `detail_xml.py`: detail parser that accepts annex titles of only NUL characters.
- `converter.py`: raw XML to Markdown/frontmatter.
- `render_spec.md`: path and frontmatter rendering contract mirrored by the Rust compiler.
- `byls_metadata.py`: attachment metadata helpers.
- `snapshot.py`: source-current selection and final tree reconciliation.
- `identity_reissue.py`: rules that accept a rule ID reissued by the source for one serial.
- `source_run.py`: source responses of one daily update.
- `same_edition.py`: check for one edition that history publishes in two render formats.
- `validate.py`: frontmatter, binary files, and current source coverage.

The default fetch omits `knd` and collects all rule types with `nw=2`.
An explicit `--knd` restricts a probe to the requested types.
The collector rejects incomplete pages, duplicate serials within a query, and changing totals.
A full successful fetch moves withdrawn XML into `admrule/retired/` after it saves the current selection. XML is withdrawn if no list has it and the selection does not use it.
Python and Rust retain this XML in publication history. Active XML takes precedence for duplicate serials.
The cache analyzer includes archived XML with the same precedence.
Failed or partial fetches do not archive XML.
Detail responses must contain the requested serial before they replace cached XML.

The cache keeps the exact response bytes. `detail_xml.py` reads a `별표제목` under `AdmRulService/별표/별표단위` as an empty title if its CDATA has only NUL characters.
Any other NUL is a parse error. Before the collector caches such a response, it checks the identity, the list row and the article text.
The `recovered` counter is a subset of `fetched`.

If the pages of a list do not agree, the collector discards the list. It starts again from the first page after 30, 90 and 180 seconds.
If a list and a detail do not agree on an ID or on the current status, it repeats the complete collection once.
Then it stops. It does not replace the snapshot, archive XML or publish.
The daily update keeps each detail response in the folder of its run and uses it again in that run.
A repeated collection drops all responses and decisions of the earlier collection.
The active detail cache and the snapshot change only when the run publishes. If the run stops, the next run requests these details again.

The collector accepts a no-result response only if the message is one of the known sentences. It waits and requests the serial again.
Two no-result responses never replace XML.
If a list still has the revision, the collector waits 30 seconds, reads the lists again and requests that serial again.
If the new lists do not have the serial, the daily update reads the history list of its issue date.
It allows one more restart after 90 seconds for a different serial. The same serial without a result stops the collection.
Transport errors, malformed responses and unexpected serials do not confirm a missing detail.

The collector requests a cached historical revision again if it has no publication. This includes future revisions marked `연혁`.
`fetch_cache` does this only with `--published-repo` and finds publications from the commit messages.
The daily update uses the publication evidence in Git, so it finds a revision that only a message names. If the request fails, the update does not publish the cached copy.

Two identical XML error pages on the first two attempts identify a failure of the source.
A full fetch with `--published-repo` can record it under `unresolved_history` in the snapshot. All of these conditions must be true:

- The revision is history, has no cached detail and has no publication.
- The current list and the previous selection do not have it.
- Another revision of the same ministry and issue date returns a detail that agrees with its list row.

The next full fetch requests it again. In all other cases the page is an error.

`data/known_detail_failures.yaml` has exceptions for three published revisions that return this error page (#45).
A published revision cannot become unresolved history. Each exception matches only the digest of the page and has an expiration date.
The collector counts them as `known_failures` and requests them on each full fetch.
Do not add a no-result response to this file. An exception cannot bypass the detail of a listed current rule.

`import_admrules.py` writes revisions in `발령일자`, `행정규칙일련번호`, path order.
The rule identity is `행정규칙ID`, falling back to `행정규칙일련번호` only when
the ID is missing. The import compares a published document by `발령일자원문`, so a date before 1970 keeps its order.
Repeal codes `200404` and `200410` delete the latest file
for that identity. `200407` (`폐지제정`) writes a replacement body.
If the code is absent, the converter compares the exact names `폐지` and `타법폐지`.
Earlier text remains in Git history.

If the commit of a revision fails, the import puts its files and its index entries back.
The import counts an error and continues with the next revision.
Run the same command again in the same checkout to publish the failed revision.
If a newer revision of that identity is already published, the failed one is not published.
The next import that selects it puts it in recovery. A repeal that has no document makes a commit without a file change.
If the process was killed, the next import finds the files that `HEAD` has and the work tree does not.
It deletes such a file from `HEAD` only with a revision of the same identity.
It does not delete a newer revision, and it does not commit or restore other missing files.
An import with `--limit` or a partial update does not publish a body or a repeal that is older than such a file.
It also does not publish a body that is older than a published repeal. The revision waits for recovery, and the command fails.
If the repeal is not in the input, the import reads its date from the detail cache.
Without a date in the detail, it uses the date of the commit. That date is not before 1970, so a body from before 1970 also waits.
A repeal that had no source date has 2000-01-01 there.
An import with `--limit`, a partial update or an import without `--commit` reserves the path of each current document.
With `--commit`, it also reserves the paths of the files that `HEAD` has and the work tree does not.
A new rule with the same name gets a suffix, also when the owner of the path leaves it in the same import.
A rebuild in a repository without a commit does not reserve the paths of an earlier render.
Before you use `--commit`, make the documents of the work tree the same as in `HEAD`.
The output of an import without `--commit` can hide a newer document or another rule of `HEAD`.
The import does not publish a revision that would replace the hidden document, or a revision of the hidden rule at another path.
It counts an error. Make the documents the same as in `HEAD`, then run the same command again.
With `--commit`, the target must be the top folder of its own Git repository. If it is not, the import stops before it writes a file.
Commit your own changes to a document before an import. A published revision or a killed import overwrites them.
After a failed commit, the import does not restore the stages of a merge conflict or a `git add -N` mark.
The import does not support a checkout that uses `skip-worktree` or `assume-unchanged`, such as a sparse checkout.
A full rebuild with `--commit` cannot continue in that checkout. Start it again in a fresh Git repository.

## 발령일 동률 순서

이력 import는 발령일이 같으면 행정규칙일련번호(MST)의 정수값이 작은 판을 먼저 처리합니다. 이 순서는 현행 snapshot 선택을 대체하지 않습니다. 별도 복구도 같은 동률 순서를 사용하며 판 본문과 후속 현행 상태를 별도로 검증합니다.

## 누락 이력 복구 대기

import는 게시판보다 과거인 후보를 복구 대기로 보존하고 최신 후보를 계속 처리합니다. 원장은 최종 출력 저장소 옆의 `.{저장소명}.recovery-pending.json`에 있으며 임시 candidate worktree 경로를 사용하지 않습니다. 원장 쓰기 실패는 실행을 차단합니다. 대기는 import 오류나 처리 성공과 구분하며 대기가 남으면 update/import CLI는 비영 종료합니다. 다음 실행에 후보가 없어도 대기는 유지됩니다.

증분 게시의 clean worktree, snapshot 일치, branch 불변 및 fast-forward 검증은 유지합니다. 복구 대기만으로 최신 후보의 fast-forward를 막지는 않지만 snapshot 불일치와 실제 import 오류는 계속 게시를 차단합니다. 실패한 게시 뒤에도 복구 원장은 남습니다. 원장은 성공 checkpoint가 아니며 자동 삭제하지 않습니다. 실제 이력 복구와 운영 전환은 별도 승인 대상입니다.

증분 게시는 게시된 일련번호 전부를 다시 렌더해 원래 게시본과 대조합니다. 그래서 import는 상세 XML을 한 건씩 읽고, 렌더한 본문은 대상 저장소 옆의 임시 디렉터리(`.admrule-import-*`)에 두며 메모리에는 정렬용 메타데이터만 남깁니다. candidate worktree(`.admrule-update-*`)도 `/tmp`가 아닌 데이터 저장소의 상위 디렉터리에 만듭니다. `/tmp`가 tmpfs인 머신에서 RAM을 쓰지 않기 위해서입니다. 두 임시 디렉터리는 실행이 끝나면 지웁니다. spool은 렌더한 본문 전체(수 GB)이므로 데이터 디스크에 그만큼 여유가 있어야 합니다. 비정상 종료 뒤에 남은 디렉터리는 지우고 `git -C <저장소> worktree prune`으로 candidate 등록을 정리합니다. 게시 근거(`core.publication`)는 프로세스에 한 벌만 둡니다. candidate는 같은 tip의 근거를 넘겨받습니다. tip이 바뀌어 근거를 다시 읽을 때는 낡은 사본을 먼저 버립니다. 근거는 이력 blob마다 식별 필드만 보관합니다.

원 게시는 커밋 메시지의 `행정규칙ID`와 `행정규칙일련번호` 표식이 본문 frontmatter와 같은 커밋입니다. upstream `1c6ae30`(2026-07-05) 이전 형식 메시지에는 `행정규칙ID` 줄이 없습니다. 이 경우 메시지의 `행정규칙일련번호`가 본문과 같고 본문 frontmatter에 `행정규칙ID`가 있으면 원 게시로 인정합니다(#50). 메시지에 `행정규칙ID` 줄이 있으면 본문과 같아야 합니다. 일련번호 표식이 없는 커밋은 계속 원 게시가 아닙니다.

upstream `9755036`(2026-07-05)부터 `b23bf6c`(2026-11-28) 전까지의 코드는 `현행여부`가 N인 판을 HEAD에서 지우는 `비현행 제외:` 커밋을 만들었습니다. 이 커밋은 폐지가 아닙니다(사용자 결정, #112). 아래 세 조건을 모두 만족하면 게시 근거(`core.publication`)는 이 커밋을 폐지 기록(`admrules_repeal`)으로 남기지 않습니다. 하나라도 어긋나면 기존 폐지 판정을 따릅니다.

- 메시지 첫 줄이 `비현행 제외:`로 시작합니다.
- `비현행 제외 행정규칙일련번호:` 줄이 하나이고, 그 값이 하나뿐인 `행정규칙일련번호:` 값과 같습니다.
- `제개정구분:`과 `제개정구분코드:` 표식이 없습니다. 값이 빈 표식도 있는 것으로 봅니다.

삭제는 현행 트리 계산에 그대로 반영합니다. 그 판의 앞선 원 게시와 일반 게시 기록도 그대로입니다. compiler도 원문의 명시 폐지 종류만 폐지로 선언하므로 인계 대조가 일치합니다.

**이미 게시한 과거 판은 비교하지 않습니다.** 이번 실행에서 상세를 다시 받았고 게시본과 다르면 `the history stays: count=N serials=...`를 로그에 남깁니다. 이 확인 때문에 원천에 더 요청하지 않습니다. 상세 파일이 있고 XML의 일련번호가 맞는지는 매번 봅니다.

compiler 빌드를 처음 인수하는 실행에서는 게시된 과거 판 전부를 캐시와 대조합니다. manifest의 빌드 커밋이 `HEAD`와 같으면 처음 인수하는 실행입니다. 본문이 다르면 `original publication body differs: count=N serials=...`로 거부합니다. 50건을 넘으면 앞 50건 뒤에 `,...`를 붙입니다. `현행여부`의 Y와 N 차이만 허용합니다.

렌더러를 바꾸면 과거 판의 렌더 결과가 이력과 달라져도 매일의 증분은 알리지 않습니다. 렌더러를 바꾸는 PR에서 이력 전체를 한 번 대조하십시오.

## 같은 판본의 원 게시 충돌

전체 증분 게시에서 같은 ID와 일련번호에 서로 다른 `(경로, blob)`이 있으면 당회 국가법령정보센터 상세 응답을 사용합니다. 같은 경로에 서로 다른 본문이 있는 경우도 포함합니다. 옛 형식 메시지 판정(#50) 뒤 충돌 집합을 계산합니다. 최초 게시, 최신 Git 커밋, 현행 경로 또는 캐시와 일치하는 후보를 자동으로 고르지 않습니다.

표기 형식만 다른 원 게시는 충돌이 아니며 원천을 다시 조회하지 않습니다(사용자 결정, #117). 옛 렌더러가 쓴 판을 현재 형식으로 다시 게시한 경우입니다. 판정 코드는 `same_edition.py`에 있습니다. 아래를 모두 만족해야 같은 판본입니다.

- 경로가 같습니다.
- 머리의 필드 이름과 읽은 값이 모두 같습니다. `현행여부`는 Y, N, 없음 사이의 차이를 허용합니다. YAML 줄 접힘과 필드 줄 위치는 차이가 아닙니다. `false`와 `0`처럼 자료형이 다르면 다른 값입니다. 중복 필드, YAML 병합 키, 앵커나 별칭이 있거나 UTF-8이 아니면 충돌입니다. 비교 중에 오류가 나면 그 판본만 충돌로 봅니다.
- `# 행정규칙명` 줄로 시작하는 현재 형식의 본문이 하나 이상 있습니다. 옛 형식 본문에서 `## 개정문` 절과 `## 제개정이유` 절을 떼고 현재 렌더러로 다시 렌더한 결과가 그 본문과 바이트까지 같습니다. 이름이 다른 절이 있으면 충돌입니다. 옛 형식 본문끼리 같은 이름의 절 내용이 다르면 충돌입니다.

같은 판본의 원 게시는 모두 유효한 게시본입니다. 캐시 상세를 렌더한 바이트가 그 가운데 하나와 같아야 하며, 다르면 원 게시가 하나인 판본처럼 `original publication body differs`로 거부합니다. 현재 렌더러는 현재 형식만 만드므로 현행 트리에는 현재 형식을 투영합니다. 조문 렌더 규칙을 바꾸면 이 판정도 바뀌어 재조회 대상이 늘어납니다. 줄이는 것은 충돌을 풀기 위한 재조회입니다. 결손 상세의 복구와, 현행 선택판의 렌더 결과가 현재 트리와 다를 때 하는 재조회는 원 게시가 하나인 판본과 같게 남습니다.

아래는 충돌 판본의 처리입니다.

- 당회 응답은 한 번만 수집합니다. 원천이 수집 중에 바뀌어 처음부터 다시 수집하면 앞 응답을 버리고 다시 요청합니다. 응답의 명시적 ID와 일련번호, 종류, 원문 유무를 확인합니다. 충돌 판본에는 상세 부재 면제를 적용하지 않습니다. 다른 판본의 면제는 유지합니다.
- `source-evidence/<실행 ID>/`에 판본별 XML, 렌더링 결과, 관측 시각과 검증 해시를 보존합니다. `source_run.replay`는 따로 보관한 영수증 해시와 파일을 대조합니다. 이 대조는 그 실행만 재현하며 새 실행의 원천 증명이 아닙니다.
- 원 게시 이력은 유지합니다. 현행 선택분만 표식 없는 현행 트리 커밋으로 정정합니다. 비현행판은 증거만 남깁니다. 다음 증분은 이전 결정표를 재사용하지 않습니다.
- 목록, 일반 상세, 누락 복구와 충돌 조회는 기존 일일 예산을 공유합니다. HTTP 재시도와 무결과 재확인도 요청마다 차감합니다. 전체 증분 게시가 아닌 실행도 시도마다 한도를 검사하고 장부에 적습니다. `fetch_cache --skip-quota-check`는 한도를 검사하지 않고 장부에만 적습니다. 같은 실행의 응답 재사용은 차감하지 않습니다. 한도 초과나 원천 확인 실패는 게시를 중단합니다. 정기 갱신과 캐시 갱신 워크플로는 같은 장부에 예산 300,000건을 쓰고 둘 다 30%를 남깁니다. 이 값은 운영 한도이며 원천이 공개한 할당량이 아닙니다. 다른 코퍼스와 병렬로 예산 파일을 쓰지 마십시오.
- 증분 게시에서 기게시 상세를 복구하기 직전에 일련번호 중복, 캐시 적중과 유효한 면제를 제외합니다. 결손이 없으면 검사하지 않습니다. 결손이 있으면 일일 장부의 여유와 활성 예약의 잔량을 각각 확인합니다. 예약 모듈이 없는 구버전은 일일 장부만 확인합니다. 한쪽이라도 결손 수보다 적으면 복구 요청을 보내지 않고 전체 결손 수(`count`)를 보고합니다. 같은 값이면 허용합니다.
- 일괄 검사는 예산을 차감하거나 확보하지 않습니다. 동시 사용이나 재시도로 복구가 중단될 수 있습니다. 격리 실행에서는 송신할 때마다 예약 잔량과 미결 상태를 먼저 확인합니다. 일일 장부는 한 번 읽고 같은 데이터로 한도를 검사하고 기록합니다. 두 한도가 동시에 소진되면 예약 오류가 우선합니다.
- 정상 한도 거부 시 해당 시도는 양쪽 사용량을 늘리지 않습니다. 예약 거부는 봉인을 유지하고 일일 거부는 다시 봉인합니다. 예외가 실행 범위 밖으로 전파되면 정산하지 않고 예약 원금 전액을 미결로 유지합니다.
- 예약 검사 중 일일 장부를 읽거나 저장하지 못하면 송신을 중단합니다. 봉인이 무효로 남아 다른 실행도 차단됩니다. 파일 교체 뒤 장애가 나면 일일 차감이 남을 수 있습니다. 자동 환급하지 않습니다.

첨부 렌더링을 켜면 링크 없는 항목, 원문 누락, 원문 크기나 해시 불일치를 거부합니다. 기존 경로를 다른 ID가 소유하면 접미사를 배정합니다. 충돌 판본 상세와 스냅샷은 실행별로 검증한 뒤 게시 직전에 반영합니다. 쓰기 오류나 게시 거부 시 이전 캐시를 복원합니다. 프로세스 강제 종료나 복원 중 저장 장치 장애에는 자동 복구를 보장하지 않습니다.

## 행정규칙ID 재발급

원천은 이미 낸 행정규칙일련번호에 새 행정규칙ID를 붙여 다시 내기도 합니다(#116). 그러면 게시 이력의 한 일련번호에 ID가 둘 이상 남습니다. 전체 증분 게시는 아래 규칙 A나 B를 만족하는 경우만 통과시킵니다(사용자 결정, #116). 이때 원천이 지금 주는 ID가 정본이고, 나머지 ID는 이전 표기입니다. 판정 코드는 `identity_reissue.py`에 있습니다.

두 규칙에 공통인 조건은 다음과 같습니다.

- 그 일련번호의 게시 근거가 모두 본문입니다. 폐지 기록이 하나라도 있으면 대상이 아닙니다.
- 게시된 ID마다 원 게시가 있습니다.
- 당회 원천 상세의 행정규칙ID가 게시된 ID 가운데 하나입니다. 캐시로 대신하지 않으므로 대상 일련번호마다 실행당 상세 요청 하나가 필요합니다. 상세 부재 면제도 적용하지 않습니다.

규칙별 조건은 다음과 같습니다.

- 규칙 A: 그 일련번호로 게시한 모든 본문의 `행정규칙명`, `기관코드`, `발령번호`, `발령일자`가 서로 같고, 원천 상세의 네 값도 같습니다. 표식 없는 커밋의 본문도 비교합니다. 네 값 중 하나라도 비어 있으면 대상이 아닙니다. 렌더러가 발령일자를 1970-01-01로 보정한 본문은 `발령일자원문`으로 비교합니다.
- 규칙 B: `data/known_identity_reissues.yaml`에 만료되지 않은 사용자 승인 항목이 있고, 항목의 `identities`가 게시된 ID 집합과 정확히 같습니다. 이때는 네 값을 비교하지 않습니다. 원천이 같은 일련번호에 다른 판본을 덮어 쓴 경우에 씁니다. 항목의 ID 집합이 다르면 규칙 A로 넘기지 않고 중단합니다.

통과한 일련번호는 현행 선택판일 때 정본 ID의 원 게시만 검증하고, 이전 ID의 경로는 예약하지 않습니다. 정본 ID의 원 게시가 하나이면 본문 바이트를 그 게시본과 대조합니다. 둘 이상이면 표기 형식만 달라도 위 "같은 판본의 원 게시 충돌" 절차에 따라 당회 응답을 정본으로 쓰며 게시본과 바이트를 대조하지 않습니다. 영수증의 `identity`는 정본 ID입니다. 정본 ID와 이전 ID는 실행 로그에 `Reissued administrative rule ID serial=... canonical=... previous=...`로 남습니다. 이전 ID의 커밋은 그대로 둡니다.

그 밖의 ID 충돌은 게시를 중단합니다. 원천이 아직 게시하지 않은 ID를 주는 경우와, 현행으로 선택된 판의 ID가 `HEAD`에 있는 ID와 달라지는 경우도 중단합니다(#123).

예외 목록에는 사용자 결정이 있는 일련번호만 올립니다. 항목 형식은 YAML 파일의 머리 주석에 있습니다. `expires_on` 날짜부터 그 항목은 무효이며 해당 일련번호는 다시 게시를 중단시킵니다. 만료 전에 원천 상태를 다시 확인하고, 연장하려면 사용자 승인을 다시 받습니다. 공통 조건의 앞 두 개를 만족하는 일련번호가 있으면 실행을 시작할 때 목록을 읽습니다. 이때 형식이 틀린 목록은 `IdentityReissueSchemaError`로 실행을 중단합니다.

## 자동 첨부 준비

`admrules.update --prepare-attachments`는 snapshot 확정 뒤 import 대상과 snapshot 현행 일련번호의 합집합을 준비합니다. 전체 증분 게시에서는 이미 게시한 과거 판을 빼고 준비합니다. 준비 실패는 import와 게시를 차단합니다. 묶음 원문 첨부는 파일명마다 링크를 확인하며 정상 파일 앞뒤의 링크 없는 파일도 실패합니다. 기존 worktree 검증, fast-forward 및 `RebuildRequired`는 유지합니다. 기존 `--attachments`는 렌더링 전용이며 기본값은 OFF입니다.

실패 재시도에는 `--retry-failed-attachments`를 명시합니다. 변환기와 timeout, 모의 시험 명령 및 미완료 운영 전환 절차는 루트 `README.md`의 자동 첨부 준비 절을 따릅니다.

## Attachment originals (optional)

```bash
# Select exactly one of --id SERIAL (repeatable), --ids-file, --limit N, --all.
python -m admrules.attachments fetch --limit 10
python -m admrules.attachments convert --limit 10
python -m admrules.attachments status --limit 10

# Append converted Markdown to each revision under a `## 첨부` section.
python -m admrules.rebuild --repo <fresh repo> --commit --attachments
python -m admrules.update --attachments
```

IDs include serials under `admrule/retired/`.
The commands read `별표` links and, for a rule without body text, the `첨부파일` links of the attachment-only body.
Run `fetch`, then `convert`, then the build.
Use the first build mode of a data repository for every later rebuild and update.
The update re-renders the current tree and compares it with the published tree.
If an attachment state changes after publication, the update refetches that rule.
With `--commit`, the update then stops with `RebuildRequired`, and it refetches the rule on each run until a rebuild.
Without `--commit`, `reconcile_current_snapshot` rewrites the current tree.
If the state does not change, the update does not refetch.
`admrules.fetch_cache --published-repo` also re-renders the published tree for its comparison.
Give it `--attachments` when the published repository was built with attachments.
See the top-level [README](../README.md#5-별표와-별지-첨부-원문-선택) for the cache layout and kordoc installation.
For the daily update of an attachment-rendering effective-date baseline (`core.enforcement_update --compiler-attachments on`), see the section "첨부 ON 기준본" of the top-level README.
The effective-date update keeps the first published detail XML in an original store (`--originals`).
A refetch that changes only `현행여부` in `행정규칙기본정보` does not stop the update. See the section "행정규칙 게시 원본 보관소" of the top-level README.

## Current selection

A full fetch also collects `nw=1` without a date or kind filter.
This response includes historical rows, so only rows marked `현행` select a current revision.
Explicit repeals are recorded as exclusions.
Both lists can also show a repeal while the current list still has the revision that it repeals.
The pipeline removes that revision only if all of these conditions are true:

- The issue date and the effective date of the repeal have arrived in Korea.
- The current list has one revision of the ID, and the repeal is the only later candidate.
- Both live details say `N`. The detail of the repeal has the kind and the dates of its list row.

The exclusion records the serial of the repeal and the removed revision in `listed_serial`.
If the live detail of the listed revision says `Y`, that revision stays current. An unavailable repeal, a conflicting detail or a difference between the two lists stops the update.
The pipeline saves `.cache/admrule/current_snapshot.json` after all selected details are available.
Its schema contains `schema_version: 1`, `observed_on` (KST date), `rules` (ID to serial), `excluded`, `supplemental`, and `conflicts`. It has `unresolved_history` when an entry is pending.
A missing search row does not prove repeal.
The pipeline rechecks absent candidates whose latest cached detail says `Y`.
It retains a candidate if the live detail still says `Y` and records this discrepancy in `supplemental`.
Daily updates recheck these retained rules even outside the publication window.
If the current list omits a rule, the pipeline probes its live detail.
A repeated no-result response for a revision that no list has adds `live_detail_no_result` to `excluded`.
Before the daily update accepts such an exclusion, it reads the history list of the issue date of that revision.
If the issue date is unknown, it reads the complete history list.
This check does not find a historical row whose issue date the source changed. The full fetch does.
It preserves cached XML and publication history and retries the excluded detail on later runs.
This exclusion does not establish legal repeal.
A no-result response for a listed current rule still stops the update.
API errors or unexpected response roots stop this recheck without replacing the selection.
`conflicts` records selected rows whose detail says `N`. The selection preserves these rows instead of silently dropping them.
The selection follows the API classification. It does not infer legal validity from an effective date alone.
If the current list selects an older revision than the history list, previous snapshot, or published tree, the pipeline rechecks the competing details before saving a snapshot.
A unique live current revision can replace the listed revision once its effective date has arrived.
A newer revision that explicitly returns no result remains in cached history and is recorded in `excluded`.
If all newer revisions return no result, the only listed revision stays selected, also when its detail says `N` (#48).
If a newer detail is available but no detail is current, the update stops.
If an omitted ID's serial is now assigned to a different ID, the selection records the reassignment only when the live status agrees with the selected revision for that new ID.
The older revision can stay current when the live details confirm that selection.
An ambiguous result stops the update before replacing the snapshot.
The pipeline records a corrected selection as `older_current_list_revision` in `conflicts`.

Full rebuilds preserve publication history, then materialize this selection.
If the final tree differs from the history tip, the rebuild records the complete adjustment in one commit dated on the observation day.
A full Python rebuild with `--commit` requires a fresh Git repository.
Only a `HEAD` that Git reports as unborn counts as fresh. When Git cannot read `HEAD` for another reason, the rebuild stops with an error. The daily update uses the same rule before it asks for a rebuild.
A repeal whose predecessor is absent still creates a publication commit, with no file changes.

The daily cache refresh reads the published branch history and requests missing XML for previously published serials absent from the list. Recovered XML moves to `retired/` during pruning. Keep the previous Git tip under an archive ref to preserve historical revisions whose detail endpoint returns no result.
A future revision remains in history while the selected earlier revision remains in `HEAD`.
A full Git rebuild requires the snapshot. When only rendering old XML or running a limited probe, the output shows publication history. A cached `현행여부=N` is an observation about the revision, not a dated repeal. Only explicit repeal revisions delete a document during replay. Pass `--published-repo` to the full cache fetch to compare the selection and body with the existing checkout.
Limited compiler probes do not apply the full snapshot.
Full Python imports validate the snapshot and its selected details before they write files.
Both implementations require a canonical `YYYY-MM-DD` observation date.
New snapshots include `required_body_ids`, the selected IDs whose text or original document attachments must remain available.
The pipeline retains this requirement while an ID remains selected.
Python import and Rust compilation stop before output if these IDs provide neither text nor original document attachments.
The publication validator also rejects `parsing-failed` for these IDs.
Old snapshots without this field remain readable. Regenerate them with the pipeline before recovery.
Rules without source text or original document attachments from the start can retain their existing notice.

Daily updates collect this selection beyond the 14-day publication window.
They refresh a selected cached detail if its `현행여부` remains `N`.
If a selected ID differs from its cached detail, the pipeline refreshes that detail.
If the refreshed ID still differs, the pipeline stops before it saves the selection.
Before publication, daily updates compare each selected cached document with the published document.
If the text differs or the document is missing, they fetch the selected detail again, including cached `Y` records.
A failed fetch or identity mismatch stops the update before publication.
A lost body stops the update if the published document previously contained text or original document attachments.
The update reports the additional published-body detail checks as `snapshot_refetched`.
The daily update tests new revisions in a detached worktree and fast-forwards only if the resulting files match the verified selection.
For a revision without a source conflict, the update can restore the selection when its rendered bytes match an original publication and the stored snapshot.
The candidate rejects another identity at the selected path. Its identity set must agree with the selection, with two exceptions for a published repeal (#181):

- The repeal is not yet in force, and the selection still has the rule. The update publishes the repeal and keeps the rule in the current tree.
- The repeal is in force, and the selection does not have the rule. The update removes the rule from the current tree.

In both cases the repeal must be later than the document, and the effective date comes from its cached detail. An unknown date stops the update.
The daily update finds a new repeal only in its issue date window (`--days`, 14 by default). After a longer interruption, use a window that contains the last successful update.
The update reports `rebuild required` for unverified removals, changed publication bytes, or a missing stored selection.
Validate and compare a fresh compiler output before replacing the published repository.
Partial workflow probes cannot push and do not apply the global selection.
Import deduplication reads the current branch history. An archive branch does not suppress a missing revision in `main`.

After a full import, make sure that the files match the selection:

```bash
python -m admrules.validate ../admrule-kr --snapshot ../.cache/admrule/current_snapshot.json
```

The validator reports missing IDs, extra IDs, duplicate IDs, and incorrect revision serials.
New source types remain in the fetch results and produce warnings.
Add a new legitimate type to `VALID_ADMRULE_TYPES` before it passes the file validator.

If inline text is absent, the converter preserves original `첨부파일명` and `첨부파일링크` pairs.
It records these files as `원문첨부` and uses `본문출처: attachment-only`.
The Markdown body links to these documents. A `별표` alone does not replace the original body.
Both implementations accept original document attachments for `required_body_ids`.
