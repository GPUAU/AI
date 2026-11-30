# query-agent 트러블슈팅

이슈 #90·#26 작업 중 겪은 문제. 평가 회차별 실패는 [평가 결과](query-agent-evaluation.md)에 따로 있다.

## 데이터·뷰

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| 원화 가격이 자주 비어 있음 | 원화 환산이 하루 1번(14:00)이고 주말·공휴일엔 환율이 없음. 1시간 수집분은 다음 날까지 원화 없음 | 환산을 매시 50분에도 실행(#101). `offer_latest`는 저장된 원화 대신 최신 USD × 최신 환율(`price_history`는 저장된 원화) | 77e3fd4(PR #102·#103), 743c19e |
| 사라진 오퍼 21건이 전부 오탐 | 시간별 점검(`hourly:`)은 바뀐 오퍼만 남겨, 마지막 점검에 안 보였다고 사라진 게 아님 | 기준은 대상의 마지막 완료 일일 점검, 마지막으로 보인 날은 일일·시간별 중 가장 늦은 날 | 743c19e |
| `offer_latest` 조회 5초 | `LATERAL` 서브쿼리가 오퍼마다 반복 | CTE로 한 번에 계산(0.1~0.2초) | 743c19e |
| 확정 할인율 236건 중 110건이 틀림 | `payment_option` NULL 비교가 NULL이 되어 조건이 빠짐 | `coalesce`로 처리 | 743c19e |
| 할인율 `ok`가 BE와 다름 | 최소 수량·단위, 환산 규칙 버전 비교 누락 | BE `contractDiscountReason`대로 조건 추가 | 743c19e |
| 환율이 없으면 오퍼 행이 사라짐 | 환율 CTE를 `CROSS JOIN` | `LEFT JOIN … ON true`(원화만 NULL) | 743c19e |
| 뷰 수정이 적용 안 됨 | `CREATE OR REPLACE VIEW`는 컬럼 순서를 못 바꿈 | 파일 맨 위에 `DROP VIEW IF EXISTS` | 743c19e |
| BE 시장가 비교 그룹 389개가 모두 사업자 1곳 | `SAME_CONDITION`이 리전 이름·사양 텍스트까지 같아야 묶음(사업자 고유값) | BE에 `comparisonType=SAME_COUNTRY` 추가 요청(미발송). 그전엔 "경쟁사 1곳 가격"이라고 밝힘 | — |
| 로컬 DB에서 템플릿 검색 불가 | 로컬은 PostgreSQL 17, pgvector 없음(RDS는 18) | `pgvector/pgvector:pg18` + 새 볼륨, RDS 덤프 복원 | 38f5420 |
| 이력 SQL 5.8초로 시간 초과 | `price_history` 뷰를 한 SQL에서 두 번 읽음 | 설명서에 "한 번만 읽고 CTE로 나눔". 뷰 튜닝은 남음 | c49989d |

## SQL 검증기

agy 검토 5차례에서 찾았다. 막힌 SQL은 이유와 고칠 방법을 LLM에 돌려준다.

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| `search_path=agent`인데 `pg_user`가 조회됨 | `pg_catalog`는 `search_path`와 상관없이 보임 | 테이블은 공개 뷰 4개만, 이름으로 검사 | 204284b |
| 서브쿼리 CTE 이름으로 진짜 테이블 조회 | CTE 이름을 문장 전체에서 인정 | CTE는 정의된 범위 안에서만 | 204284b |
| `('search_path'::text).current_setting`이 실행됨 | `(x).func`는 `func(x)` 호출인데 `FuncCall`이 아닌 `A_Indirection`으로 파싱 | 배열 첨자 외 `A_Indirection` 차단 | 204284b |
| `JSON_VALUE(… RETURNING regclass)`, `JSON_TABLE` 통과 | 형변환·FROM 함수 검사가 `TypeCast`·`RangeFunction`만 봄 | `TypeName` 전체에서 `reg*`, `JsonTable` 차단 | 204284b |
| `current_user`·`current_schema` 통과 | `SQLValueFunction`은 함수 검사 밖 | 날짜·시각만 허용 | 204284b |
| `FROM a, b`·`NATURAL JOIN`으로 카티션 곱 | `CROSS JOIN` 구문만 막음 | 쉼표·NATURAL 조인도 차단 | 204284b |
| `lpad('a', 500000000, 'a')`로 메모리 고갈 | 허용 함수가 큰 문자열을 만듦 | `lpad`·`rpad`·`format` 제외 | 204284b |
| 주석이 감싸기 괄호를 먹음(`SELECT 1 --`) | `SELECT * FROM (q) LIMIT 101`에 원문을 그대로 넣음 | 파서로 다시 쓴 SQL을 감쌈 | c0a9205 |
| 계약 유형을 섞은 평균이 통과 | `contract_type`이 어디든 있으면 통과(`IS NOT NULL`, `count(DISTINCT contract_type)`) | `= 상수`·한 값 `IN`·`GROUP BY`·`PARTITION BY`만 인정 | 204284b |
| 가격 컬럼을 `usd`로 바꾸면 검사 우회 | 가격 컬럼을 이름으로만 판단 | CTE·서브쿼리 별칭을 따라감(`count` 별칭 제외) | 204284b |
| `lower(contract_type) = …`, `GROUPING SETS ((…))` 정상 SQL이 막힘 | 감싼 식·`RowExpr`를 못 풂 | 형변환·`lower` 등은 벗기고, 그룹은 펼침 | 204284b |
| `split_part(…, 2)`의 2를 `GROUP BY 2`로 읽음 | GROUP BY 아래 모든 정수를 위치 번호로 봄 | 최상위 정수만 | 204284b |
| `array_agg` 결과에서 JSON 오류 | 배열 안 `Decimal`·날짜를 안 바꿈 | 재귀로 변환 | 204284b |

## MCP·환경

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| `from mcp.server.fastmcp` 실패 | MCP SDK 2.x에서 `FastMCP`가 `MCPServer`로 바뀜 | `mcp.server.mcpserver.MCPServer` | c0a9205 |
| MCP 자식 프로세스가 LLM·추적 키를 가짐 | 자식 env에서 빼도 자식이 `.env`를 다시 읽어 되살림 | 자식은 `.env`에서 필요한 키만 읽고(처음엔 DB 설정, 템플릿 뒤로 임베딩 설정 추가), env는 허용 목록으로 넘김. LLM 모델·추적 키는 안 넘김 | 1cffa9e, d15d5ae |
| 추적을 꺼도 계속 추적될 수 있음 | 옛 이름 `LANGCHAIN_TRACING_V2`가 남음 | 끌 때 옛 이름도 false | c5ba079 |
| OpenAI 401 (`.env`에 새 키를 넣었는데) | `~/.zshrc`가 예전 키를 export. 로더는 있는 env를 덮지 않음(배포 Secret 우선) | 로컬은 `env -u OPENAI_API_KEY`로 실행. `~/.zshrc` 정리 필요 | — |
| 테스트 15개가 갑자기 건너뜀 | 설정 테스트가 가짜 DB 주소를 프로세스 env에 남김 | 테스트에서 `os.environ`을 따로 둠 | 1cffa9e |
| Inspector가 서버를 못 띄움(ENOENT) | zsh는 `$S`를 단어로 안 나눔 | venv python 경로를 직접 넘김 | — |
| Inspector로 운영 Pod에 붙으면 도구가 안 보임 | Inspector가 명령 속 `--`를 먹어 kubectl이 `python -m`의 `-m`을 제 옵션으로 읽고 실패(연결 즉시 끊김) | `query-agent/scripts/mcp-eks.sh`로 감쌈 | — |

## 그래프

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| 템플릿에서 뷰를 못 뽑음 | `:model` 자리표시자가 파서 오류 | 자리표시자를 `NULL`로 바꿔 파싱, 비면 LLM 선택 | 1cffa9e |
| 긴 후속 질문이 잘림 | 라우터 이력을 300자로 자를 때 이번 질문도 자름 | 지난 턴만 자름 | 1cffa9e |
| 검증 도구 오류에 그래프가 멈춤 | 도구 오류 응답에 `reason`이 없어 `KeyError` | 도구 오류로 처리해 재생성 | 1cffa9e |
| SQL 안에 추천 이유 문자열 | LLM이 설명을 SQL 상수로 넣음 | 지시문: SQL은 값만 | 1cffa9e |

## 템플릿 저장소

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| `UNION SELECT * FROM pg_user`가 든 템플릿이 저장됨 | 실행된 SQL만 검증하고 템플릿 SQL은 안 봄 | 템플릿도 자리표시자를 NULL로 바꿔 검증 | d15d5ae |
| 스팟 템플릿이 저장 안 됨 | fingerprint가 `'spot'`·`'on_demand'` 상수를 지워 같은 해시 | 해시에 `key_conditions`를 붙임 | d15d5ae |
| 맞는 템플릿을 놓침 | 유사도 상위 5개를 자른 뒤 조건으로 거름 | 조건은 SQL에서 먼저 거름 | d15d5ae |
| 가림이 일반 문장을 깨거나 놓침 | `us-east-1에서`(조사), "가격이 주춤"(→ 기간), "180 GB"(→ 국가) | 영문·숫자 경계, 한글 앞 경계, 숫자 뒤 GB 제외 | d15d5ae |
| 임베딩이 LangSmith에 안 보임 | MCP 자식 프로세스라 추적 트리 밖 | 도구 결과로 토큰·시간을 받아 집계 | 25ae5b6 |
| 같은 질문인데 자기 템플릿에 못 맞음 | 라우터가 실행마다 질문을 조금씩 다르게 다시 씀. 단어 하나("임대")나 말끝만 달라도 유사도가 0.75~0.84로 떨어짐(평가 q29 0.838, 운영 0.754·0.816) | 남음: 해결안 검토 중(아래 운영 재현의 후보 A~D) | 23f1237 |
| 같은 의도의 템플릿이 `pending`으로 여러 개 쌓임 | 미적중이라 SQL을 매번 새로 만들고, 모양이 조금씩 달라 `sql_hash` 중복 방지에 안 걸림 | 남음: 위와 같은 해결안으로 함께 풀림. 그전까지 중복은 `reject` | — |

운영 재현(2026-11-30, RDS). 1번을 승인한 뒤 같은 의도로 두 번 물었다. 비교 조건(`on_demand`·USD·국가와 모델로 거름)은 셋 다 같았다.

| id | 값을 가린 질문 | 1번과 유사도 | 결과 |
| --- | --- | --- | --- |
| 1 | {country} {model} 온디맨드 임대 최저가는 얼마인가요? | 1.000 | approved |
| 2 | {country} {model} 온디맨드 최저가를 알려줘. | 0.754 | 미적중, pending 저장 |
| 3 | {country} {model} 온디맨드 최저가는? | 0.816 | 미적중, pending 저장 |

- 기준값(0.85)을 0.75로 낮추면 이 건은 맞지만 의도가 다른 질문도 맞을 위험이 커진다. 낮추지 않는다.
- 후보: (A) 라우터가 의도를 정해진 목록에서 골라 `key_conditions`에 넣고 정확히 비교 (B) 다시 쓰는 문장을 고정 형식으로 (C) 템플릿 하나에 여러 문장 저장 (D) 애매한 구간만 LLM이 2차 판단. A를 중심으로 B를 더하는 안을 검토 중.

## FastAPI·SSE

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| 끊긴 직후 같은 대화의 다음 질문과 그래프가 겹침 | `task.cancel()`만 하고 끝나길 안 기다린 채 락을 풂 | 취소 뒤 끝날 때까지 기다리고 락 해제 | ef51333 |
| 그래도 락이 먼저 풀림 | `async for`는 안쪽 비동기 제너레이터를 바로 닫지 않음 | `aclosing`으로 감쌈 | ef51333 |
| 새 대화가 `KeyError` | 사용 중 대화로 상한이 차면 방금 만든 대화를 상한 정리가 지움 | 꺼내는 즉시 사용 중 표시 | ef51333 |
| 사용 중 표시가 영구히 남음 | `start` 전송이 정리 블록 밖 | 정리 블록 안으로 | ef51333 |
| DB가 죽었는데 SQL을 3번 다시 만듦 | 연결 실패를 SQL 오류로 분류 | `unavailable`로 나눠 바로 안내 | 85d01ae |
| 차단 질문이 대화 상한을 채움 | 차단도 대화를 새로 만듦 | 대화를 만들지 않음 | ef51333 |
| `/health`의 MCP 확인이 늘 실패 | MCP 2.x 현재 모드에서 `ping`이 빠짐 | `list_tools`로 확인 | ef51333 |

## 배포·운영

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| `kubectl exec`가 Unauthorized | 기본 kubeconfig 토큰 만료 | `KUBECONFIG=~/.kube/u1-3.yaml`(README 배포 절) | c0b369e |
| FE nginx 뒤에서 SSE가 모여 올 수 있음 | nginx가 앱의 `X-Accel-Buffering` 헤더를 삼켜 앞단 Ingress가 버퍼링할 수 있음 | `/query/`에 `proxy_buffering off` + `proxy_pass_header X-Accel-Buffering` | FE #75 |
| 로컬에서 FE nginx가 안 뜸 | `/api/v1`은 변수 없는 `proxy_pass`라 기동 때 `BACKEND_URL` 호스트를 찾음 | 시험용으로 이름이 풀리는 호스트를 넣음(운영은 해당 없음) | — |
| 배포 중 답변이 끊길 수 있음 | astra 최대 48초인데 종료 대기 35·45초 | uvicorn 60초, Pod 75초 | 09765e6 |
| 1행 결과를 "사업자 1곳뿐"이라 답함(sol) | 최저 1곳만 뽑은 SQL 결과를 답변 LLM이 전체 개수로 읽음 | astra에선 재현 안 됨. 답변 지시문 보강은 남음 | — |
| 넘어간 질문이 15~25초 | 템플릿 미적중이면 LLM 5번(라우터·뷰·뼈대·SQL·답변). astra라 sol보다 약 40% 느림 | 남음: 템플릿 의도 키로 적중률 올리기(적중 시 뷰 선택·뼈대 생성을 건너뜀. 평가 4.1초, 운영 추적 1건 7.5초) | — |
| 결과가 많은 질문은 답변 단계만 12초 이상 | 결과가 50행을 넘으면 답변 LLM에 50행(상한)을 넘겨 긴 표를 다시 씀 | 남음: 답변에 넘기는 행 줄이고 나머지는 결과 표로 | — |
| 모든 질문이 실패, 패널엔 BE 대체 답(2026-11-30 15:56~16:33 KST) | OpenAI 조직 선불 잔액 소진: 429 `insufficient_quota`·`credit_balance_exhausted`. 키는 유효(`models.list` 성공). 팀 사용 현황 화면(한도 $700, 남은 $670)은 팀 배정 한도라 실제 잔액과 다름. cost-agent는 같은 키인데 규칙 매퍼·기본 순서로 대체해 정상처럼 보임 | 조직 잔액이 다시 채워지자 코드·배포 변경 없이 복구. 구분법: 401이면 키 문제, 404면 모델명, 429+`credit_balance_exhausted`면 잔액 | — |
| 같은 카드 질문이 한 번 57초·출처 없음 | 2회차는 30초·출처 8개로 정상. 재시도로 보이나 확인 못 함 | 남음: LangSmith 추적으로 확인 | — |

운영 측정(2026-11-30, astra, FE nginx 경유, 첫 토큰 / 완료): 최저가 템플릿 적중 14.3 / 16.0초, 이력 질문 22.2 / 23.8초, B300 가격·출처(24행) 22.8 / 32.4초.

## 평가·채점

자세한 건 [평가 결과](query-agent-evaluation.md). 채점기가 틀린 답을 통과시키던 것 위주.

| 증상 | 원인 | 해결 | 커밋 |
| --- | --- | --- | --- |
| 가격·횟수가 100배 틀려도 통과 | 소수↔퍼센트 배율을 모든 숫자 열에 허용(`changes`도 비율로 봄) | 비율 이름 열(`rate`·`pct`·`discount`)만 | 2c7b152 |
| 사업자가 틀려도 통과 | 모든 행이 같은 값인 열을 비교에서 뺌 | 정답 SQL의 필터 값일 때만 뺌 | 2c7b152 |
| 데이터가 있는데 "0건"으로 답해도 통과 / 0건을 집계 1행으로 답하면 탈락 | 0건 판정이 행 수만 봄 | 값 없는 집계 1행은 0건으로 봄 | 2c7b152 |
| 심사 토큰 0 | 토큰 집계를 심사 전에 닫음 | 심사까지 집계 | 2c7b152 |
| 대화 문항 심사 실패 | 마지막 질문만 넘김 | 앞선 대화도 넘김 | 2c7b152 |
| 한 문항 오류로 전체 결과가 저장 안 됨 | 정답 SQL 실행·심사가 예외 처리 밖 | 문항 단위로 격리, 정답 SQL 실패는 따로 표시 | 2c7b152 |
| 둘 다 0건인데 탈락 | rows 비교가 0건일 때도 열 수를 봄 | 둘 다 0건이면 통과 | 09f7864 |
