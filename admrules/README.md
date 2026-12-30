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
- `source_run.py`: source responses of one daily update, and the corrections of the current documents.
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
It allows one more restart after 90 seconds for a different serial. If the same serial again has no result, the daily update [holds the rule](#판단할-수-없는-규칙의-보류) of an unpublished revision (#272).
In all other cases, the collection stops.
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

`data/known_detail_failures.yaml` has exceptions for three revisions that return this error page (#45).
Only the repository before the replacement of 2026-12-28 has a publication of them. The current repository does not have them (#247). Each exception matches only the digest of the page and has an expiration date.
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
A full daily update does the same if the rule has no current document and the current selection does not have the revision (#239).
If the repeal is not in the input, the import reads its date from the detail cache.
Without a date in the detail, it uses the date of the commit. That date is not before 1970, so a body from before 1970 also waits.
A repeal that had no source date has 2000-01-01 there.
An import with `--limit`, a partial update or an import without `--commit` reserves the path of each current document.
With `--commit`, it also reserves the paths of the files that `HEAD` has and the work tree does not.
A new rule with the same name gets a suffix, also when the owner of the path leaves it in the same import.
A rebuild in a repository without a commit does not reserve the paths of an earlier render.
Before you use `--commit`, make the documents of the work tree the same as in `HEAD`.
An uncommitted render can also make a later rebuild in the same folder report `FileNotFoundError` (#171).
This occurs when an ID takes the path of another ID, and the same run then renames or repeals the first ID.
The run counts an error and does not publish the affected revisions of the other ID.
Start the rebuild again in a fresh Git repository.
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

전체 증분은 두 경우에 판을 복구 대기에 적습니다. 현행 문서보다 이른 판과, 현행 문서가 없는 규칙에서 이미 게시한 폐지보다 이른 본문입니다(#239). 비교는 발령일과 일련번호로 하고 시행일은 보지 않습니다. 현행으로 선택된 판은 폐지와 비교하지 않습니다. 대기 중인 판의 `행정규칙ID`를 원천이 바꾸면 처음 기록을 그대로 두고 `Keep the recovery record of admrule`을 로그에 남깁니다.

기록이 하나라도 남아 있으면 정기 수집은 매일 비영 종료합니다. 다른 판은 그동안에도 데이터 저장소에 커밋합니다. 정기 워크플로(`daily-admrule-update.yml`)로 수집하면 비영 종료한 실행은 push하지 않으므로, 그 커밋이 원격에는 없습니다. 기록을 끝내는 명령은 없으므로 사람이 아래 순서로 끝냅니다. 아래의 게시 브랜치는 다음 수집이 시작하는 브랜치입니다. 워크플로에서는 원격의 기본 브랜치입니다.

1. 원장의 `admrules:<일련번호>` 기록마다 원천의 지금 상세와 목록, 게시 이력에서 그 일련번호를 확인합니다. 규칙ID는 기록과 다를 수 있습니다.
2. 이력에 없는 판이면 별도 저장소에서 발령일 순서로 넣어 다시 만들고 검증합니다. 운영 저장소는 승인을 받은 뒤 바꿉니다. 이미 게시한 발령을 다시 등록한 판처럼 이력에 넣지 않을 판이면 그 근거를 이슈에 남깁니다.
3. 아래 가운데 하나를 확인한 기록만 지웁니다.
   - 게시 브랜치의 이력에 그 일련번호의 게시 커밋이 있습니다. 다른 곳에만 있는 커밋은 게시로 보지 않습니다. 그 커밋의 규칙ID가 기록의 규칙ID나 원천의 지금 규칙ID와 같고, 폐지인지 본문인지도 기록과 같아야 합니다. 다른 규칙의 게시나 폐지 커밋은 이 판의 게시로 보지 않습니다. 시행일에 현행으로 선택되어 게시된 판과, 원천이 규칙ID를 바꾼 뒤 그 ID로 게시된 판도 여기에 듭니다. 뒤의 경우 기록에는 처음 규칙ID가 남아 있습니다.
   - 이력에 넣지 않기로 정했고, 다음 실행이 그 판을 다시 찾지 않습니다. 발령일이 조회 기간(`--days`)을 지났고, 현행 목록에 연혁 행으로도 없고, `current_snapshot.json`의 `held`와 `released`에도 없어야 합니다. 하나라도 남아 있으면 다음 실행이 다시 적습니다.
4. 수집이 돌지 않을 때 원장을 백업한 뒤 `revisions`에서 그 키만 지웁니다. 다른 기록과 `schema`는 그대로 둡니다. `revisions`가 비면 대기가 없는 것입니다.
5. 다음 정기 수집이 `recovery_pending` 없이 끝나는지 확인합니다.

대기 중인 판도 미게시 판이므로 정기 수집이 상세를 다시 요청합니다. 목록에는 있는데 상세가 무결과이면 그 규칙을 [보류](#판단할-수-없는-규칙의-보류)합니다(#272). 원장의 기록은 그대로 둡니다. 같은 규칙의 새 판도 상세가 돌아올 때까지 기다립니다.

이미 게시한 폐지의 상세가 `Invalid source detail`이면 대기 중인 판이 목록에 있는 동안 정기 수집 전체를 중단합니다. 원천을 확인하고 기다립니다.

import는 상세 XML을 한 건씩 읽고, 렌더한 본문은 대상 저장소 옆의 임시 디렉터리(`.admrule-import-*`)에 두며 메모리에는 정렬용 메타데이터만 남깁니다. candidate worktree(`.admrule-update-*`)도 `/tmp`가 아닌 데이터 저장소의 상위 디렉터리에 만듭니다. `/tmp`가 tmpfs인 머신에서 RAM을 쓰지 않기 위해서입니다. 두 임시 디렉터리는 실행이 끝나면 지웁니다. 전체 rebuild의 spool은 렌더한 본문 전체(수 GB)이므로 데이터 디스크에 그만큼 여유가 있어야 합니다. 비정상 종료 뒤에 남은 디렉터리는 지우고 `git -C <저장소> worktree prune`으로 candidate 등록을 정리합니다. 게시 근거(`core.publication`)는 프로세스에 한 벌만 둡니다. candidate는 같은 tip의 근거를 넘겨받습니다. tip이 바뀌어 근거를 다시 읽을 때는 낡은 사본을 먼저 버립니다. 근거는 이력 blob마다 식별 필드만 보관합니다.

`--commit` 전체 증분은 현행 상세를 한 실행에 한 번만 읽고 렌더합니다(#201). 메타데이터, 본문 유무, 렌더한 본문의 Git blob ID만 메모리에 두고 뒤 단계가 이것을 씁니다. 현행 문서는 작업 트리가 아니라 `HEAD`에서 읽으므로, 작업 트리가 깨끗하지 않으면 원천에 요청하기 전에 멈춥니다. 문서와 렌더 결과는 blob ID로 견줍니다.

- 원천에서 다시 받은 상세는 새로 읽습니다. `--prepare-attachments`로 첨부를 준비한 뒤에는 모두 다시 읽고 렌더합니다.
- 실행 중에 상세 캐시 파일이 바뀌어도 처음 읽은 내용으로 진행합니다. 다시 렌더할 때 파일이 처음과 다르면 `Changed source XML`로 멈춥니다. 첨부를 준비하는 실행과, 문서를 새로 쓰는 경우가 여기에 해당합니다.
- 실행 중에 첨부 캐시가 바뀌면 다음 실행에서 반영합니다. 새로 쓰는 문서의 렌더 결과가 앞의 비교 때와 다르면 `Changed source rendering`으로 멈춥니다.
- `--limit`, `--knd`, `--org`를 쓴 부분 갱신, `--commit` 없는 실행, `import_admrules.py`와 `fetch_cache.py`는 파일을 그때그때 읽습니다.

원 게시는 커밋 메시지의 `행정규칙ID`와 `행정규칙일련번호` 표식이 본문 frontmatter와 같은 커밋입니다. upstream `1c6ae30`(2026-07-05) 이전 형식 메시지에는 `행정규칙ID` 줄이 없습니다. 이 경우 메시지의 `행정규칙일련번호`가 본문과 같고 본문 frontmatter에 `행정규칙ID`가 있으면 원 게시로 인정합니다(#50). 메시지에 `행정규칙ID` 줄이 있으면 본문과 같아야 합니다. 일련번호 표식이 없는 커밋은 계속 원 게시가 아닙니다.

upstream `9755036`(2026-07-05)부터 `b23bf6c`(2026-11-28) 전까지의 코드는 `현행여부`가 N인 판을 HEAD에서 지우는 `비현행 제외:` 커밋을 만들었습니다. 이 커밋은 폐지가 아닙니다(사용자 결정, #112). 아래 세 조건을 모두 만족하면 게시 근거(`core.publication`)는 이 커밋을 폐지 기록(`admrules_repeal`)으로 남기지 않습니다. 하나라도 어긋나면 기존 폐지 판정을 따릅니다.

- 메시지 첫 줄이 `비현행 제외:`로 시작합니다.
- `비현행 제외 행정규칙일련번호:` 줄이 하나이고, 그 값이 하나뿐인 `행정규칙일련번호:` 값과 같습니다.
- `제개정구분:`과 `제개정구분코드:` 표식이 없습니다. 값이 빈 표식도 있는 것으로 봅니다.

삭제는 현행 트리 계산에 그대로 반영합니다. 그 판의 앞선 원 게시와 일반 게시 기록도 그대로입니다. compiler도 원문의 명시 폐지 종류만 폐지로 선언하므로 인계 대조가 일치합니다.

## 증분 게시의 대조와 정정

게시 이력은 고치지 않습니다. 전체 증분 게시(`--commit`, 범위 제한 없음)는 현행 문서만 최신 원천에 맞춥니다(#180).

**이미 게시한 과거 판은 비교하지 않습니다.** 이번 실행에서 상세를 다시 받았고 게시본과 다르면 `the history stays: count=N serials=...`를 로그에 남깁니다. 이 확인 때문에 원천에 더 요청하지 않습니다. 상세 파일이 있는지는 매번 파일 목록으로 보고, 없으면 다시 받습니다. 과거 판의 XML은 읽지 않으므로, 손상되었거나 일련번호가 다른 파일은 빌드를 처음 인수하는 실행이나 rebuild에서 드러납니다.

현행 선택판은 다음 순서로 봅니다.

1. 지금 현행 문서와 바이트가 같으면 그대로 둡니다. 경로도 유지합니다. 전에 정정한 문서도 여기에 해당합니다. 시행 전 개정이나 폐지를 게시하는 날에도 이 문서와 경로를 현행으로 둡니다.
2. 원 게시 가운데 하나와 바이트가 같으면 그 본문을 원 게시의 경로로 현행 트리에 넣습니다. 원 게시가 여럿이어도 원천을 다시 조회하지 않습니다.
3. 둘 다와 다르면 이번 실행에서 받은 원천 상세로 현행 문서만 정정합니다. 이름이나 기관이 바뀌면 새 경로를 씁니다. 원 게시에는 본문이나 원문 첨부가 있는데 받은 상세에 둘 다 없으면 `Current admrule body regression`으로 중단합니다.

3에서 원천의 행정규칙ID만 바뀐 판(#123)은 아래 조건을 모두 만족할 때 정정합니다. 아니면 그 규칙을 [보류](#판단할-수-없는-규칙의-보류)합니다. 원 게시에 ID가 둘 이상이면 [행정규칙ID 재발급](#행정규칙id-재발급)을 따릅니다.

- 현행 선택과 이번에 받은 상세가 같은 ID입니다.
- 그 일련번호의 원 게시에는 ID가 하나뿐입니다. 정정한 현행 트리 커밋의 ID는 세지 않습니다.
- `행정규칙명`, `기관코드`, `발령번호`, `발령일자`가 원 게시와 같습니다.

원천이 이미 게시한 발령을 더 작은 일련번호로 다시 등록하기도 합니다(#232). `행정규칙ID`, `행정규칙명`, `기관코드`, `발령번호`, `발령일자`가 모두 게시본과 같으면 새 판으로 게시하지 않고 `is a published issue with a smaller serial`을 로그에 남깁니다. 이력은 그대로 두며, 그 판이 현행으로 선택됐으면 3처럼 현행 문서만 정정합니다. 하나라도 다르거나, 발령번호가 비어 있거나, 그 일련번호를 폐지나 다른 ID로 게시한 적이 있으면 같은 발령으로 보지 않고 위의 규칙대로 처리합니다. 일련번호가 커졌으면 새 판으로 게시합니다. 보류했던 판이 이렇게 다시 등록한 판으로 밝혀지면 이력에 이미 있는 발령이므로 보류를 끝냅니다(#271). 이 확인은 전체 증분에서만 합니다. 부분 갱신과 직접 import는 작은 일련번호를 복구 대기에 적습니다. 전에 멈춘 실행이 복구 대기에 적은 항목도 지우지 않으므로, 원천과 이력을 확인한 뒤 사람이 정리합니다.

현행 문서나 새로 게시할 판이 있는 규칙이 현행 선택에 없으면 이유를 확인합니다. 그 판보다 나중이고 시행일이 된 폐지가 있으면 폐지로 끝난 규칙입니다(#181). 이미 게시한 폐지는 시행일 전이라도 원천에서 한 번 더 확인하고, 지금 원천의 시행일로 정합니다. 폐지 상세가 무결과이면 폐지로 보지 않고 아래처럼 직전 판의 상세로 정합니다. 그 밖에는 현행 문서에 실린 판의 상세를 이번 실행에서 받아, 아래 가운데 하나일 때만 현행 트리에서 뺍니다. 현행 문서가 없으면 새로 게시할 판 가운데 가장 나중 판의 상세를 봅니다. 나머지는 `current identity set differs`로 [보류](#판단할-수-없는-규칙의-보류)합니다. 상세의 행정규칙ID나 `현행여부`가 서로 다른 값으로 둘 이상이거나, `현행여부`가 Y도 N도 아니면 `Invalid source detail`로 중단합니다. 보충 선택과 정정에 쓰는 상세도 같게 봅니다.

- 두 번 모두 무결과이고, 발령일의 연혁 목록에도 없습니다.
- 같은 ID이고 `현행여부`가 N입니다. 시행일이 오지 않은 제정도 여기에 해당합니다. 이력에는 게시하고 현행 트리에는 넣지 않습니다. 이미 게시한 폐지보다 이르면 이력에도 게시하지 않고 [복구 대기](#누락-이력-복구-대기)에 적습니다.
- 다른 ID이고 그 ID가 현행으로 선택됐습니다. 그 ID의 선택판이 같은 일련번호이면 Y, 다른 판이면 N이어야 합니다.
- 다른 ID이고 `현행여부`가 N이며, 이 판의 이동 기록(`live_detail_identity_reassigned`)이 있습니다. 새 ID가 현행 선택에 없어도 이동으로 봅니다(#239).

현행 문서가 없고 새로 게시할 판이 이동 기록의 판보다 앞서면, `현행여부`가 Y여도 이력에만 게시하고 현행 트리에는 넣지 않습니다(#239).

폐지 없이 현행 목록에서 사라진 규칙이 하루에 100개 이상이면 그 규칙의 상세를 요청하기 전에 `Too many administrative rules left the current list`로 중단합니다. 현행 문서가 있는 규칙을 셉니다. 현행 목록 한 쪽(100개)만 빠져도 걸리는 수입니다. 지난 성공 때 이미 확인한 부재는 세지 않습니다. 캐시 상세의 `현행여부`는 보지 않습니다. 목록에 폐지 행이 있으면 그 시행일을 캐시보다 먼저 씁니다. 정말로 많이 사라진 날이면 원천을 확인한 뒤 `snapshot.ABSENT_RULE_LIMIT`을 조정합니다.

이미 게시한 판이 현행 선택에 다시 들어오면 현행 트리에 넣습니다. 시행일이 된 제정도 이 경로로 들어옵니다. 원 게시의 경로를 쓰고, 다른 규칙의 현행 문서가 그 경로를 쓰면 접미사를 붙입니다. 그 판보다 나중이고 시행일이 된 폐지가 게시돼 있으면 `the current list has a rule with a published repeal`로 [보류](#판단할-수-없는-규칙의-보류)합니다. 상세나 시행일이 없는 폐지가 있으면 중단합니다.

정정, 제외와 재투입은 `build(admrules): 현행 트리 생성` 커밋으로 남깁니다. 일련번호 표식이 없으므로 원 게시로도 폐지로도 세지 않습니다.

compiler 빌드를 처음 인수하는 실행에서는 게시된 과거 판 전부를 캐시와 대조합니다. manifest의 빌드 커밋이 `HEAD`와 같으면 처음 인수하는 실행입니다. 본문이 다르면 `original publication body differs: count=N serials=...`로 거부합니다. 50건을 넘으면 앞 50건 뒤에 `,...`를 붙입니다. `현행여부`의 Y와 N 차이만 허용합니다.

렌더러를 바꾸면 과거 판의 렌더 결과가 이력과 달라져도 매일의 증분은 알리지 않습니다. 렌더러를 바꾸는 PR에서 이력 전체를 한 번 대조하십시오.

현행 문서의 렌더 결과가 달라지면 다음 증분이 그 현행 판을 모두 원천에 다시 요청하고 정정 커밋을 만듭니다. `admrules.fetch_cache --published-repo`도 같은 판을 모두 다시 요청합니다. 그래서 렌더러와 저장소는 함께 바꿉니다. 새 렌더러로 저장소를 다시 만든 뒤 수집이 멈춘 동안 둘을 함께 교체하십시오. 되돌릴 때도 둘을 함께 되돌리십시오. 부칙 절(`render_spec.md`)을 넣은 변경(#247)이 이런 변경입니다.

## 전체 만들기와 compiler의 경로 차이

운영 저장소는 compiler로 만들고, 매일 증분이 그 경로를 이어받습니다. 파이프라인의 전체 만들기(`admrules.import_admrules`, `admrules.rebuild`)로 만든 저장소로 운영 저장소를 바꾸지 마십시오. 이미 게시한 문서의 경로가 바뀝니다(#260).

같은 기관과 종류에서 여러 규칙이 한 이름을 쓰면 하나만 접미사 없는 이름을 받습니다. 현행 트리에서 누가 받는지의 기준이 서로 다릅니다. 본문은 같습니다.

- compiler는 현행 선택판끼리만 비교해, 일련번호가 문자열 순서로 가장 앞서는 규칙에 줍니다. 이력에서 붙은 접미사는 현행 트리에서 없어질 수 있습니다.
- 파이프라인의 전체 만들기는 폐지 판을 뺀 모든 판을 일련번호의 문자열 순서로 보아, 그 이름을 처음 쓴 규칙에 줍니다. 그 규칙이 이름을 더 쓰지 않아도 다른 규칙에 다시 주지 않습니다. 현행 문서에는 게시한 경로를 씁니다. 다만 `--commit` 없이 만들면서 현행판이 그 규칙의 마지막 판이 아니면 경로를 다시 배정하므로 접미사가 없어질 수 있습니다.

경로가 갈리는 대표적인 입력은 아래와 같습니다.

- 이름을 처음 쓴 규칙의 현행 문서가 그 경로에 없는 경우입니다. 폐지, 개명, 기관이나 종류의 변경, 현행 목록에서 빠짐이 여기에 듭니다. 두 규칙이 이름을 맞바꾼 것도 이 경우입니다. compiler는 접미사를 떼고 파이프라인은 남깁니다.
- 이름이 같은 두 규칙이 모두 현행이고, 이름을 처음 쓴 규칙의 현행판이 다른 규칙의 현행판보다 문자열 순서로 뒤인 경우입니다. 접미사 없는 이름을 받는 규칙이 서로 바뀝니다.

드물게 접미사끼리도 다를 수 있습니다. compiler는 이력에서 폐지 판의 이름도 세므로, 이력의 경로도 파이프라인과 다를 수 있습니다.

compiler의 `admrules/tests/python_parity.rs`는 갈리는 입력에서 두 프로그램의 경로를 각각 고정하고, 갈리지 않는 입력에서는 경로까지 같은지 봅니다.

증분은 compiler가 정한 경로를 본문을 정정한 뒤에도 유지합니다. 다만 [위의 2번](#증분-게시의-대조와-정정)에 따라 원 게시의 본문으로 돌아가면 이력의 접미사 경로로 옮길 수 있습니다.

## 현행 상세를 돌아가며 다시 받기

원천이 이미 낸 판의 본문, 첨부 번호나 소관기관을 고쳐도 목록에는 드러나지 않습니다. 그래서 전체 증분 게시는 매일 현행 상세의 일부를 다시 받습니다(#192). 문서가 달라지면 위의 규칙대로 현행 문서만 정정합니다.

- 60일에 한 바퀴를 돕니다. 일련번호와 날짜로 그날의 몫을 정합니다. 캐시 파일의 시각을 쓰지 않으므로 캐시를 옮기거나 복사해도 순서가 바뀌지 않습니다.
- 발령 뒤 14일이 된 현행판도 그날 한 번 더 받습니다. 원천이 새 판을 낸 뒤 며칠 안에 고치는 일이 많기 때문입니다.
- 그날의 몫을 끝까지 요청하고 게시하면 스냅샷의 `cycled_on`에 날짜를 적습니다. 다음 실행은 그 뒤의 모든 날의 몫을 받습니다. 한 번에 7일 몫까지이고, 나머지는 다음 바퀴에 받습니다. 같은 날 다시 실행하면 받지 않습니다. 전체 수집과 부분 갱신은 이 날짜를 바꾸지 않습니다.
- 요청 하나가 실패하면 그 상세는 다음 바퀴에 받습니다. 5건이 잇달아 실패하면 요청을 멈추고, 다음 실행이 그 몫을 다시 받습니다. 요청 순서는 날마다 다릅니다. 늘 실패하는 상세가 같은 상세를 계속 가리지 않게 하려는 것입니다.
- 일일 한도의 잔량이 1,000건보다 적으면 요청을 멈추고 다음 실행으로 넘깁니다. 뒤의 단계가 쓸 요청을 남기려는 것입니다. 요청을 예약한 격리 실행(`core.quota_run`)에서는 이 요청을 하지 않습니다.
- 이 값들은 우리가 정했습니다. 원천이 밝힌 값이 아닙니다. 날짜와 건수는 `fetch_cache.py`의 `CYCLE_DAYS`, `SETTLE_DAYS`, `CATCH_UP_DAYS`, `CYCLE_FAILURES`, `CYCLE_RESERVE`입니다.

다시 받은 답 때문에 정기 증분이 멈추거나 규칙을 [보류](#판단할-수-없는-규칙의-보류)하지 않게, 아래의 답은 쓰지 않고 저장된 상세를 둡니다. 로그에 `Keep the cached admrule detail <일련번호>: 이유`를 남깁니다. 같은 변경이 목록에도 드러나면 다른 단계가 그 상세를 받아 처리합니다.

- 요청 실패, 무결과, 읽을 수 없는 상세, 폐지, 본문도 원문 첨부도 없는 상세
- 행정규칙ID나 발령일자가 목록과 다른 상세, 이름이 비었거나 종류를 모르는 상세
- NUL 문자뿐인 별표 제목이 있는 상세. 문서에서 제목이 없어질 수 있기 때문입니다. 저장된 상세의 제목이 이미 그래도 쓰지 않습니다.
- 저장된 상세에 있던 소관부처명이 빈 상세
- 만든 문서가 `validate.py`의 검사를 통과하지 못하는 상세
- 이력에 다른 ID나 다른 일련번호로 있는 판에서 `행정규칙명`, `기관코드`, `발령번호`, `발령일자` 가운데 하나가 바뀐 상세

이력에 원 게시의 ID가 하나로 정해지지 않은 판은 요청하지 않습니다. [행정규칙ID 재발급](#행정규칙id-재발급)에 맞는 판과 더 작은 일련번호로 다시 등록한 판은 받습니다.

끝나면 `admrule cycle done: due=N changed=N kept=N errors=N`을 로그에 남깁니다. `changed`는 문서가 달라진 상세의 수입니다. 실행이 원천을 처음부터 다시 수집하면 그날의 몫도 다시 받습니다.

첨부 렌더링을 켜면 정정할 문서에 확정 실패한 첨부나 링크 없는 첨부가 있는 날 실행 전체가 멈춥니다(#189). 이 요청으로 정정이 늘면 그런 날도 늘 수 있습니다.

## 판단할 수 없는 규칙의 보류

전체 증분 게시는 원천의 답이 모두 정상인데 한 규칙에 대해 서로 어긋나면 그 규칙만 보류하고 나머지를 게시합니다(사용자 결정, #190). 보류한 규칙의 현행 문서, 현행 선택과 상세 캐시는 지난번 그대로 둡니다. 새 판과 폐지는 이력에도, 복구 대기에도 넣지 않습니다. 전체 수집, 부분 갱신과 직접 import는 보류하지 않고 중단합니다.

보류하는 경우는 다음과 같습니다.

| 로그의 이유 | 어긋난 것 |
|---|---|
| `published serial identity changed` | 게시한 판의 ID나 이름과 이번 상세 |
| `a rule with a published repeal` | 폐지와 현행 목록. 폐지의 상세와 시행일이 있을 때만 |
| `current identity set differs` | 현행 목록에서 빠진 규칙과 그 상세 |
| `the selected revision comes before the published document` | 현행으로 선택된 판이 문서의 판보다 이름. 두 발령일을 모두 알 때만 |
| `... identity mismatch` | 목록이나 문서의 ID와 상세의 ID |
| `Ambiguous current admrule identity`, `revision conflict` | 현행인 판이 하나가 아니거나, 목록의 판이 폐지임 |
| `issue date changed`, `repeal differs from listing` | 목록과 상세의 날짜나 폐지 종류 |
| `the listed revision ... has no live detail` | 목록에는 있는데 상세가 무결과인 미게시 판(#272) |

표의 앞 네 줄은 바로 보류합니다. 나머지는 원천이 바뀌는 중일 수 있으므로, 처음부터 한 번 다시 수집한 뒤에도 같을 때 보류합니다. 그 실행에서 이미 다시 수집했으면 바로 보류합니다. 다만 상세가 무결과인 판은 두 번의 수집에서 모두 무결과일 때 보류합니다. 게시하지 않은 판이 목록에서만 빠졌을 때(`no list has the unpublished revision`)는 보류를 이어 갑니다.

목록, 상세와 문서의 ID와 일련번호로 이어진 규칙은 묶음 하나로 함께 보류합니다. ID가 바뀐 규칙의 옛 ID와 새 ID가 그 예입니다. 묶음 안에서 이번에 받은 답은 모두 정상이어야 합니다. 미게시 판이 목록에서만 빠져 보류를 이어 갈 때는, 그사이 관계가 풀린 규칙도 그 판이 돌아올 때까지 함께 보류합니다. 판을 순서대로 빠짐없이 게시하려는 것입니다.

상세가 무결과인 판의 보류는 상세가 돌아오거나 원천이 목록에서도 그 판을 거둘 때까지 이어지고, 그 규칙의 뒤 개정도 기다립니다. 조회 기간이 지나도 끝나지 않습니다. 어느 규칙의 판인지 상세로 확인할 수 없으므로, 그 실행의 목록이 한 번이라도 적은 규칙ID와 지난 보류에 함께 있던 규칙을 모두 묶어 둡니다. 오래 이어지면 원천에서 그 판을 확인합니다.

다음 경우에는 보류하지 않고 전체를 중단합니다.

- 요청 실패. 이미 게시한 판이 목록에는 있는데 상세가 무결과임. 다시 수집한 뒤에도 상세가 무결과인 판이 10개를 넘음(`Missing live details`, #272).
- 상세의 ID가 비었거나 둘 이상임. `현행여부`가 Y도 N도 아님. 게시하지 않은 판의 발령일이나 새 폐지의 시행일을 모름. 게시본에 있던 본문이 없어짐
- 보류한 규칙의 지금 문서를 만들 상세가 캐시에 없음(`Cannot hold admrule`). 증분 게시 밖에서 상세를 바꿨거나(전체 수집, 부분 갱신, 직접 import), 그 문서의 첨부를 다시 수집했으면 이렇게 됩니다. 원천의 답이 맞거나 상세나 첨부를 되돌리면 풀립니다.
- 보류한 규칙이 10개를 넘음(`Too many held administrative rules`). 함께 보류한 묶음은 하나로 셉니다. 다만 상세가 무결과인 판이 든 묶음은 규칙ID마다 셉니다. 원천을 확인한 뒤 `source_run.HELD_RULE_LIMIT`을 조정합니다.
- 게시 직전의 검사가 실패함(`The candidate breaks a hold`). 보류한 문서가 바뀌었거나, 보류한 규칙과 이어진 문서가 없어졌거나, 보류한 판이 이력에 들어갔거나, 지난번에 게시하지 않은 판의 기록이 사라졌다는 뜻입니다. 앞 단계의 판단과 따로 목록, 응답, 지난 스냅샷만으로 봅니다. 코드의 결함이므로 이슈로 남깁니다.

보류한 규칙마다 `Hold admrule id=... serial=... (이름) since=... unpublished=...: 이유`를 로그에 남기고, 결과의 `held`에 수를 적고, 비영으로 종료합니다. `current_snapshot.json`의 `held`에는 ID, 문서의 일련번호, 게시하지 않은 일련번호와 발령일, 이유, 시작일을 적습니다. 보류가 풀려 이번 실행에서 게시할 판은 `released`에 적습니다. 게시 도중 강제 종료되어도 다음 실행이 `held`처럼 그 판을 다시 찾습니다. 강제 종료가 이어져도 그 판을 게시할 때까지 `released`에 이어 적습니다(#278). 이미 게시한 판, 복구 대기에 있는 판, 다시 등록한 판과 원천이 거둔 판은 이어 적지 않습니다. 보류가 이어지는 실행이 브랜치를 옮긴 뒤 작업 트리 확인에서 실패했으면(`CheckoutIncomplete`) 새 기록을 되돌리지 않습니다. 보류를 정하게 한 상세 응답이 있으면 `source-evidence/<실행 ID>/<일련번호>.held.xml`에 남깁니다. 이 폴더는 보류가 이어지는 동안 실행마다 하나씩 늘며 자동으로 지우지 않습니다.

다음 실행은 처음부터 다시 판단하므로 원천의 답이 맞으면 저절로 풀리고, 밀린 판을 발령 순서대로 게시합니다. 이미 게시한 폐지나 현행 문서보다 이른 판은 [복구 대기](#누락-이력-복구-대기)에 적습니다. 게시하지 않은 판이 검색 기간을 벗어나면 `held`에 적은 발령일의 연혁 목록에서 찾습니다. 없으면 상세를 받아 지금의 발령일로 한 번 더 찾습니다. 상세가 무결과이면 연혁 목록 전체에서 찾습니다. 목록에도 없으면 원천이 거둔 것으로 보고 `The source withdrew the held admrule revision`을 남긴 뒤 추적을 끝냅니다. 거둔 판이 나중에 조회 기간 밖의 연혁 행으로만 돌아오면 정기 수집이 찾지 못합니다. 목록에 있으면 보류를 이어 갑니다. 목록에만 없으면 찾을 때까지 보류를 이어 갑니다.

## 원천 응답과 요청 한도

- `source-evidence/unpublished/<실행 ID>/`에 이번 실행의 응답을 둡니다. 게시에 성공하면 활성 캐시로 옮깁니다. 정정한 판본은 XML, 렌더링 결과, 관측 시각과 검증 해시를 `source-evidence/<실행 ID>/`에 남깁니다. `source_run.replay`는 따로 보관한 영수증 해시와 파일을 대조합니다. 이 대조는 그 실행만 재현하며 새 실행의 원천 증명이 아닙니다.
- `source-evidence/unpublished/`에는 게시하지 못한 수집의 폴더가 최근 3개까지 남습니다. 멈춘 원인을 조사할 때 씁니다. 다음 실행은 이 폴더를 읽지 않으며, 게시에 성공하면 모두 지웁니다. `source-evidence/` 바로 아래의 폴더는 지우지 않습니다. 정정한 판본이 있는 실행이 브랜치가 전진한 뒤 멈추거나(`CheckoutIncomplete`) 게시 도중 강제로 끝나면 그 폴더도 여기에 남습니다.
- 정정할 판본은 응답의 명시적 ID와 일련번호, 종류, 원문 유무를 확인합니다.
- 목록, 일반 상세, 누락 복구와 정정 조회는 기존 일일 예산을 공유합니다. HTTP 재시도와 무결과 재확인도 요청마다 차감합니다. 전체 증분 게시가 아닌 실행도 시도마다 한도를 검사하고 장부에 적습니다. `fetch_cache --skip-quota-check`는 한도를 검사하지 않고 장부에만 적습니다. 같은 실행의 응답 재사용은 차감하지 않습니다. 한도 초과나 원천 확인 실패는 게시를 중단합니다. 정기 갱신과 캐시 갱신 워크플로는 같은 장부에 예산 300,000건을 쓰고 둘 다 30%를 남깁니다. 이 값은 운영 한도이며 원천이 공개한 할당량이 아닙니다. 다른 코퍼스와 병렬로 예산 파일을 쓰지 마십시오.
- 증분 게시에서 기게시 상세를 복구하기 직전에 일련번호 중복, 캐시 적중과 유효한 면제를 제외합니다. 결손이 없으면 검사하지 않습니다. 결손이 있으면 일일 장부의 여유와 활성 예약의 잔량을 각각 확인합니다. 예약 모듈이 없는 구버전은 일일 장부만 확인합니다. 한쪽이라도 결손 수보다 적으면 복구 요청을 보내지 않고 전체 결손 수(`count`)를 보고합니다. 같은 값이면 허용합니다.
- 일괄 검사는 예산을 차감하거나 확보하지 않습니다. 동시 사용이나 재시도로 복구가 중단될 수 있습니다. 격리 실행에서는 송신할 때마다 예약 잔량과 미결 상태를 먼저 확인합니다. 일일 장부는 한 번 읽고 같은 데이터로 한도를 검사하고 기록합니다. 두 한도가 동시에 소진되면 예약 오류가 우선합니다.
- 정상 한도 거부 시 해당 시도는 양쪽 사용량을 늘리지 않습니다. 예약 거부는 봉인을 유지하고 일일 거부는 다시 봉인합니다. 예외가 실행 범위 밖으로 전파되면 정산하지 않고 예약 원금 전액을 미결로 유지합니다.
- 예약 검사 중 일일 장부를 읽거나 저장하지 못하면 송신을 중단합니다. 봉인이 무효로 남아 다른 실행도 차단됩니다. 파일 교체 뒤 장애가 나면 일일 차감이 남을 수 있습니다. 자동 환급하지 않습니다.

첨부 렌더링을 켜면 링크 없는 항목, 원문 누락, 원문 크기나 해시 불일치를 거부합니다. 기존 경로를 다른 ID가 소유하면 접미사를 배정합니다. 상세와 스냅샷은 게시 직전에 활성 캐시에 반영합니다. 쓰기 오류나 게시 거부 시 이전 캐시를 복원합니다. 프로세스 강제 종료나 복원 중 저장 장치 장애에는 자동 복구를 보장하지 않습니다.

## 행정규칙ID 재발급

원천은 이미 낸 행정규칙일련번호에 새 행정규칙ID를 붙여 다시 내기도 합니다(#116). 그러면 게시 이력의 한 일련번호에 ID가 둘 이상 남습니다. 이런 판의 현행 문서를 정정할 때는 아래 규칙 A나 B를 만족하는 경우만 통과시킵니다(사용자 결정, #116). 현행 문서가 선택한 ID와 본문 그대로이거나 현행 판이 아니면 판정하지 않습니다. 이때 원천이 지금 주는 ID가 정본이고, 나머지 ID는 이전 표기입니다. 판정 코드는 `identity_reissue.py`에 있습니다.

두 규칙에 공통인 조건은 다음과 같습니다.

- 그 일련번호의 게시 근거가 모두 본문입니다. 폐지 기록이 하나라도 있으면 대상이 아닙니다.
- 게시된 ID마다 원 게시가 있습니다.
- 당회 원천 상세의 행정규칙ID가 게시된 ID 가운데 하나입니다. 캐시로 대신하지 않으므로 정정할 때 상세 요청 하나가 필요합니다.

규칙별 조건은 다음과 같습니다.

- 규칙 A: 그 일련번호로 게시한 모든 본문의 `행정규칙명`, `기관코드`, `발령번호`, `발령일자`가 서로 같고, 원천 상세의 네 값도 같습니다. 표식 없는 커밋의 본문도 비교합니다. 네 값 중 하나라도 비어 있으면 대상이 아닙니다. 렌더러가 발령일자를 1970-01-01로 보정한 본문은 `발령일자원문`으로 비교합니다.
- 규칙 B: `data/known_identity_reissues.yaml`에 만료되지 않은 사용자 승인 항목이 있고, 항목의 `identities`가 게시된 ID 집합과 정확히 같습니다. 이때는 네 값을 비교하지 않습니다. 원천이 같은 일련번호에 다른 판본을 덮어 쓴 경우에 씁니다. 항목의 ID 집합이 다르면 규칙 A로 넘기지 않고 중단합니다.

통과한 일련번호는 당회 응답으로 현행 문서를 정정합니다. 이전 ID의 경로는 예약하지 않습니다. 영수증의 `identity`는 정본 ID입니다. 정본 ID와 이전 ID는 실행 로그에 `Reissued administrative rule ID serial=... canonical=... previous=...`로 남습니다. 이전 ID의 커밋은 그대로 둡니다.

그 밖의 ID 충돌은 정정을 중단합니다.

예외 목록에는 사용자 결정이 있는 일련번호만 올립니다. 항목 형식은 YAML 파일의 머리 주석에 있습니다. `expires_on` 날짜부터 그 항목은 무효이며, 그 뒤에 해당 현행 문서를 정정해야 하면 게시를 중단합니다. 만료 전에 원천 상태를 다시 확인하고, 연장하려면 사용자 승인을 다시 받습니다. 공통 조건의 앞 두 개를 만족하는 일련번호가 있으면 실행을 시작할 때 목록을 읽습니다. 이때 형식이 틀린 목록은 `IdentityReissueSchemaError`로 실행을 중단합니다.

## 자동 첨부 준비

`admrules.update --prepare-attachments`는 snapshot 확정 뒤 import 대상과 snapshot 현행 일련번호의 합집합을 준비합니다. 전체 증분 게시에서는 이미 게시한 과거 판을 빼고 준비합니다. 상세가 없는 판도 뺍니다(아래 "받지 못한 상세" 절). 첨부의 확정된 실패는 상태를 적고 게시하며, 일시 오류와 손상된 캐시는 import와 게시를 차단합니다(루트 `README.md`의 자동 첨부 준비 절). 묶음 원문의 링크 없는 파일은 게시를 막지 않습니다. 끝날 때의 요약에 `without a link`로 따로 셉니다. 현행 문서를 원천에 맞춰 정정할 때(원 게시 충돌과 ID 재발급 포함)의 원천 증거 검증은 `수집실패`와 링크 없는 첨부를 계속 거부합니다. 그래서 첨부를 켜면, 확정 실패한 첨부가 있는 현행 문서를 정정해야 하는 날에는 그 실행 전체가 `RebuildRequired`로 멈춥니다(#189). 기존 worktree 검증, fast-forward 및 `RebuildRequired`는 유지합니다. 기존 `--attachments`는 렌더링 전용이며 기본값은 OFF입니다.

실패 재시도에는 `--retry-failed-attachments`를 명시합니다. 변환기와 timeout, 모의 시험 명령 및 미완료 운영 전환 절차는 루트 `README.md`의 자동 첨부 준비 절을 따릅니다.

## 받지 못한 상세

첨부의 일시 오류나 손상된 첨부 캐시가 없으면, 첨부 준비를 켜거나 꺼도 게시할 판과 종료 코드가 같습니다(#301). 처리는 받지 못한 까닭과 실행의 종류에 따라 다릅니다.

| 까닭 | 부분 갱신(`--limit`, `--knd`, `--org`) | 전체 실행 |
|---|---|---|
| 요청 실패 | 그 판만 빼고 나머지를 게시합니다. `fetch_errors`로 세고 1로 끝납니다. | `Incomplete administrative rule update`로 멈추고 게시하지 않습니다. |
| 무결과 | `Missing live details`로 멈추고 게시하지 않습니다. | `--commit`이면 그 규칙을 보류합니다("판단할 수 없는 규칙의 보류" 절). 아니면 멈춥니다. |
| 알려진 실패(`data/known_detail_failures.yaml`) | 그 판만 빼고 나머지를 게시합니다. 실패로 세지 않습니다. | 게시하지 않은 과거 판이면 부분 갱신과 같습니다. 현행 판, 현행 판보다 늦게 발령된 판과 보류 중인 판이면 등록했어도 멈춥니다. |

빠진 판보다 새로운 판은 기다리지 않고 게시합니다. 나중에 원천이 빠진 판을 주면 그 판은 복구 대기에 들어갑니다("누락 이력 복구 대기" 절). 순서대로 게시하려면 요청이 성공할 때까지 부분 갱신을 `--commit`으로 실행하지 않습니다.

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
With `--commit`, the update then corrects the current document in a commit without a revision marker. History keeps the earlier body.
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
If the live detail of the listed revision says `Y`, that revision stays current. If the same update also publishes the repeal, it stops with `the current list has a rule with a published repeal`. An unavailable repeal, a conflicting detail or a difference between the two lists stops the update.
The pipeline saves `.cache/admrule/current_snapshot.json` after all selected details are available.
Its schema contains `schema_version: 1`, `observed_on` (KST date), `rules` (ID to serial), `excluded`, `supplemental`, and `conflicts`. It has `unresolved_history` when an entry is pending. `cycled_on` is the last day whose part of the current details a daily update requested again.
A missing search row does not prove repeal.
The pipeline rechecks absent candidates whose latest cached detail says `Y`.
An amendment that is not in force yet does not replace the revision before it as the candidate.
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
The record is `live_detail_identity_reassigned` in `excluded`. It stays until the current list has the old ID again or the detail returns to the old ID.
If the history list shows the moved revision under the old ID again, its live detail decides.
The record also ends if the tree has an earlier document of the old ID. In that case, the tree never had the moved revision under the old ID.
If the cached detail of the revision already says `N` on the day of the move, the selection does not make this record.
A later revision of the old ID that only its live detail shows as current also becomes current. The record then stays, but it does not have an effect on that revision.
While the record stays, a revision of the old ID that is earlier than the moved revision does not become current, also when its live detail says `Y` (#239).
The log names the earlier revision in each selection that finds it. A daily update publishes it in the history if its date window has it.
An earlier revision that only a full fetch finds stays in the cache, as other past revisions outside the window do. A revision that is later than the moved one gets the usual checks.
An earlier revision that was itself the current document of the old ID stays current.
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
They refresh a selected cached detail if its `현행여부` remains `N`, or if its name, number or dates differ from the current list.
For a joint rule, the list has the numbers of all ministries and the detail has only the first. The update compares the first number.
If a selected ID differs from its cached detail, the pipeline refreshes that detail.
If the refreshed ID still differs, the pipeline stops before it saves the selection.
Before publication, daily updates compare each selected cached document with the published document.
If the text differs or the document is missing, they fetch the selected detail again, including cached `Y` records.
A failed fetch or identity mismatch stops the update before publication.
A lost body stops the update if the published document previously contained text or original document attachments.
The update reports the additional published-body detail checks as `snapshot_refetched`.
The daily update tests new revisions in a detached worktree and fast-forwards only if the resulting files match the verified selection.
The candidate rejects another identity at the selected path.
The section "증분 게시의 대조와 정정" has the rules for a correction, a removal and a rule that comes back.
A repeal must be later than the document, and its effective date comes from its cached detail.
The daily update finds a new repeal only in its issue date window (`--days`, 14 by default). After a longer interruption, use a window that contains the last successful update.
The update reports `rebuild required` for unverified removals, an unverified ID change, or a missing stored selection.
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
