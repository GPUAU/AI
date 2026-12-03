# query-agent 코드 구조와 흐름

2026-12-01 코드(main 2e6c0b9)를 읽고 정리했고, 2026-12-03 main 배포까지 반영했다. agy와 교차 검토함.
12-02 이후 반영분(PR 번호는 기능 PR 기준): 공개 상태 뷰(12-02), P2 결과 검토 `review` 노드(#138), 확정 할인율에 추정 섞임 차단(#140), 템플릿 적중 턴도 검토(#142), 출처는 사업자당 한 줄 공식 가격 페이지(#144), `finish`가 `review_fallback`도 비움(#146).
설계 결정과 근거는 [query-agent-architecture.md](query-agent-architecture.md)에 있다. 여기는 코드가 실제로 어떻게 도는지만 적는다.
LangGraph로 만든 고정 워크플로우다(에이전트 아님, 아키텍처 문서 "형태").

## 구성

```
FE nginx /query/ (Basic Auth)
   │
   ▼
query-agent Pod (replicas 1, uvicorn 워커 1)
 ┌ 메인 프로세스 ──────────────────────────────────────────────┐
 │ main.py      FastAPI. POST /v1/messages(SSE), GET /health,  │
 │              그래프 이벤트 → 화면 이벤트(to_client)          │
 │ sessions.py  대화 ID 발급, 대화별 Lock, 30분 TTL, 1000개 상한 │
 │ agent.py     그래프 실행, 노드 결과 → 그래프 이벤트           │
 │ graph.py     LangGraph 노드 13개, 상태는 InMemorySaver        │
 │ llm.py       OpenAI. router·schema는 ROUTER_MODEL, review는 REVIEW_MODEL, 나머지 OPENAI_MODEL │
 │ tools.py     MCP 클라이언트, Catalog(스키마 설명서, 기동 때 1회) │
 └──────┬──────────────────────────────────────────────────────┘
        │ stdio. 환경변수는 허용 목록만(DB 설정, 임베딩용 키)
 ┌ MCP 자식 프로세스 (mcp_server.py) ─────────────────────────────┐
 │ 리소스  schema://agent/views, schema://agent/view/{name}       │
 │ 도구    validate_sql, run_query, lookup_sources,               │
 │         search_templates, save_template(--readonly면 없음)     │
 │ 풀 A    db.open_pool: 읽기 전용, search_path=agent, 5초         │
 │ 풀 B    db.open_template_pool: query_agent·public, 쓰기 가능    │
 │         (--readonly면 읽기 전용)                               │
 └──────┬─────────────────────────────────────────────────────────┘
        ▼
RDS  agent.* 공개 뷰 5개 / agent_internal.offer_listing / query_agent.sql_template
```

| 파일 | 역할 |
| --- | --- |
| `prompts.py` | 노드별 지시문과 JSON 스키마 |
| `sqlguard.py` | pglast AST로 SQL 검사. 검증 노드와 `run_query`가 같이 씀 |
| `sqlfacts.py` | SQL의 WHERE·HAVING·INNER JOIN ON 최상위 AND 조건과 GROUP BY로 적용 조건·주의 추출 |
| `db.py` | `run_query`, `lookup_sources`(고정 SQL, 사업자당 한 줄·공식 가격 페이지 `PRICE_PAGES`), 풀 두 개 |
| `templates.py` | 질문 값 가리기, 임베딩, 템플릿 검색·저장 |
| `sensitive.py` | 민감 입력 정규식(BE 규칙에서 "비공개"를 "비공개 계약·단가·요율·견적·할인·제안"과 "비공개 가격 + 숫자"로 좁힘) |
| `errors.py` | 예외 → `{isSuccess, code, message, meta}` |
| `tracing.py` | LangSmith. 키 있을 때만 |
| `template_admin.py` | init, views, list, show, approve/reject, reembed, approve-from-eval |
| `cli.py`, `evaluate.py` | 로컬 대화, 평가 실행 |

데이터는 수집 DB `public` 테이블 17개(사업자 7·모델 7·상품 304·오퍼 1,610·관측 약 6.8만, 2023-07~, 12-03 덤프 기준)이고, LLM에는 `agent` 스키마의 뷰 5개만 연다(공개 뷰): `offer_latest`(지금 가격), `price_history`(이력), `offer_disappeared`(가격표에서 빠짐), `commitment_discount`(약정 할인율), `disclosure_status`(공개 상태: 견적 문의·비공개·추적 여부, 12-02 추가).

정해 둔 원칙
- 도구는 LLM이 고르지 않는다. 엣지가 정하고, 재시도도 코드가 정한다.
- DB 접속 정보는 MCP 자식에만 있다. 자식에는 LLM 모델·추적 키를 넘기지 않는다.
- LLM이 보는 테이블은 공개 뷰 5개뿐이다.

## 질문 1건

```
POST /v1/messages {message, thread_id?}
 ├ 민감어 → blocked 답만 보내고 끝. 대화를 만들지 않고 원문도 안 남김
 ├ Threads.get → SSE start{thread_id, expired}
 └ 같은 대화는 Lock으로 순서대로. 기다리는 동안 15초마다 keepalive
 ▼
start_turn → router (LLM)
              ├ clarify·reject → reply가 답 → finish
              └ sql: 질문 다시 쓰기, 조건(context) 누적
 ▼
template_search ─MCP→ 값 가리기 → 임베딩 → approved 중 유사도 0.85 이상 + key_conditions 같음
 ▼
schema   템플릿 맞음: 뷰를 코드로 추출(views_in) / 아니면 LLM이 고름
 ▼
make_sql (LLM: 뷰 설명 + 예시 + 템플릿(맞았을 때만) + 이전 오류)
 ▼
validate ─MCP→ sqlguard + 고르지 않은 뷰를 썼는지
 │  확정 할인율을 물었는데 추정(scenario)이 섞이면 make_sql로(mixes_estimate, 코드 규칙)
 │  실패: 뷰 누락·없는 테이블 → schema로, 나머지 → make_sql로
 ▼
execute  ─MCP→ run_query (안에서 다시 검증, LIMIT 101)
 │  0건이면 모델·사업자·국가 값이 데이터에 있는지 확인(1시간 캐시)
 │    오타로 보이면(h100, H10) 있는 값을 주고 make_sql로 한 번만 / 그냥 없는 값(RTX4090)은 답변에 넘김
 │    모델·사업자 조건의 공개 상태(disclosure_status, public 제외)를 답변에 넘김(VR200 비공개 등)
 │  시간 초과·DB 장애 → 안내문 → finish
 │  schema 오류 → schema로, 나머지 → make_sql로
 │  (검증·실행 실패 합쳐 3번째 실패면 give_up)
 ▼
review (LLM, REVIEW_MODEL. 템플릿 적중 턴 포함. SQL_REVIEW=off면 건너뜀)
 │  결과(앞 10행)가 질문에 맞게 답하는지 판정. 검토 실패·20초 초과는 통과
 │  미달이고 처음이며 시도가 남았으면: 첫 결과를 review_fallback에 보관, 맞았던 템플릿은 버리고
 │    이유를 오류로 make_sql로(뷰가 틀렸으면 schema로). 다시 만든 SQL은 검증부터 다시
 │  다시 만든 SQL도 미달이거나 시도가 없으면: 그 결과로 답하고 주의(review_warning)
 │  다시 만든 SQL이 검증·실행에서 끝내 실패하면: give_up이 review_fallback으로 복구해 첫 결과로 답하고 주의
 │  (재시도 횟수는 검증·실행과 공유. 이미 2회 실패해 남은 재시도가 없으면 다시 만들지 않으므로, 검토 때문에 바로 give_up으로 가지는 않음)
 ▼
answer (LLM 스트리밍, 결과 50행까지) → SSE token
         SQL 조건(코드 확인: sqlfacts)·주의·데이터에 없는 값을 notes보다 우선해 넘김
 ▼
sources ─MCP→ lookup_sources. 현재 가격 뷰만 쓴 답 + 데이터 있을 때만. 사업자당 한 줄, 링크는 공식 가격 페이지
 ▼
save_template  템플릿 없이 답했고 검토 주의가 없으면 백그라운드로: 실행된 SQL → LLM 뼈대 → MCP pending 저장
               (done·대화 Lock을 붙잡지 않음. 임베딩 설정이 없으면 MCP가 템플릿 도구를 안 내놔 건너뜀)
 ▼
finish → SSE metadata{route, path, notes, conditions, sources, collected_at} → done
```

- SSE 순서: `start → step·template·sql·result·token → metadata → done`. 실패는 `error`.
- 스트림 시작 전 실패는 HTTP 오류, 시작 뒤 실패는 SSE `error`(같은 code·message).
- 클라이언트가 끊으면 `run_turn`이 그래프를 취소하고 끝난 뒤 Lock을 푼다. DB 쿼리는 statement_timeout에 맡긴다.
- `finish`는 대화를 최근 20개 메시지로 자르고 result·provenance·disclosure·review_fallback을 비운다.

## 안전장치

| 층 | 내용 | 위치 |
| --- | --- | --- |
| 입력 | 민감어 검사. main과 agent 두 곳, LLM·LangSmith 전에 | `sensitive.py` |
| SQL 구조 | SELECT 한 문장(`validate_sql`), 뷰 5개와 CTE만, 함수 허용 목록. reg* 형, `(x).f`, CROSS·NATURAL·쉼표 조인, FROM 함수, RECURSIVE, INTO, FOR UPDATE 차단(`check`·`check_select`) | `sqlguard.py` |
| SQL 의미 | 계약 유형이 섞인 가격 집계면 `contract_type` 고정이나 GROUP BY 필요. 확정 할인율을 물었는데 추정이 섞이면 다시 만듦 | `sqlguard.py:check_contract_type`, `graph.py:mixes_estimate` |
| 결과 의미 | 실행 결과가 질문에 맞는지 LLM이 판정(P2). 미달이면 한 번 다시 만들고, 안 되면 주의를 붙여 답함 | `graph.py:review` |
| DB | 읽기 전용 트랜잭션, search_path=agent, 5초, work_mem 16MB(`open_pool`). 100행 상한(`run_query`) | `db.py` |
| 프로세스 | 자식 환경변수 허용 목록, UID 10001, 비밀값은 Secret | `tools.py`, `Dockerfile`, `k8s/query-agent.yaml` |

## 템플릿 저장소

켜고 끄는 건 `EMBEDDING_MODEL` 하나다. 있으면 MCP가 `search_templates`·`save_template`을 내놓고 검색·저장을 한다. 비우면 두 도구가 없어 모든 질문이 미적중 경로로 가고 저장도, 뼈대 생성 LLM도 없다. 운영(`k8s/query-agent.yaml`)과 로컬 `.env`는 켬, 평가는 끔([평가 문서](query-agent-evaluation.md) "템플릿 켬·끔").

- 검색: 질문의 모델·사업자·국가·리전·숫자를 `{model}` 등으로 바꿔 임베딩. `key_conditions`(계약 유형, 통화, 쓴 필터 목록)가 정확히 같아야 한다. 벡터만으로는 온디맨드와 스팟이 안 갈린다.
- 저장: 실행된 SQL과 뼈대(자리표시자 → NULL) 둘 다 검증 통과해야 저장. 상태는 pending. `sql_hash`(구조 지문 + 조건)로 중복을 막는다.
- 생성: 템플릿 없이 답한 턴에서, 답변이 끝난 뒤 백그라운드로 실행된 SQL의 값을 LLM이 자리표시자로 바꾼다(아래 "흐름 변경").
  적중한 템플릿으로 답한 턴, 결과 검토 미달로 주의가 붙은 턴, 결과가 없는 턴(실패·포기·시간 초과), 되묻기·거절, 임베딩 설정이 없을 때는 만들지 않는다.
  적중했어도 결과 검토가 미달을 내 템플릿을 버리고 다시 만든 SQL이 통과하면, 그 SQL로 새 템플릿을 만든다(12-03).
- 승인: `template_admin approve|reject`, 또는 평가 통과 문항을 `approve-from-eval`로.
- 마스킹 어휘(`public.gpu_model`, `public.provider`)는 MCP 프로세스가 처음 한 번 읽고 계속 쓴다.

## 점검에서 나온 문제 (2026-12-01)

agy와 각자 읽고 토론해 합의한 것.

| # | 문제 | 상황 | 위치 | 상태 |
| --- | --- | --- | --- | --- |
| 1 | 평가 자동 승인이 틀린 뼈대를 승인할 수 있음 | make_sql 재시도로 통과하면 저장되는 건 처음 뼈대. `approve-from-eval`은 최종 SQL만 본다 | `graph.py:save_template`, `template_admin.py:approve_from_eval` | 고침: P0 재시도 턴 미저장 → P1 뼈대를 실행된 SQL로 만들어 원천 해소 |
| 2 | 계약 유형 검사가 OR에 뚫림 | `contract_type='spot' OR contract_type='on_demand'`도 통과. 보안 문제는 아니고 답이 틀릴 수 있음 | `sqlguard.py:fixes_contract_type` | 고침(P0): OR·NOT 아래 `=`·`IN`은 고정으로 안 봄 |
| 3 | 조회 결과가 메모리에 남음 | `finish`가 result를 비워도 InMemorySaver는 노드별 체크포인트를 다 갖고 있어 TTL(30분)까지 남는다 | `graph.py:finish` | 고침(P0): `durability="exit"`. 답변 중 끊긴 턴은 남음(수용). 12-03: 결과 검토가 보관한 첫 결과(`review_fallback`)가 남던 것도 고침(#146, [트러블슈팅](query-agent-troubleshooting.md) "그래프") |
| 4 | DB 계정 공용 | `rds-credentials`의 쓰기 가능 계정. 지금은 SELECT만 통과하고 읽기 전용 트랜잭션이라 뚫리진 않음. 읽기 전용 역할로 바꿀 땐 `public.gpu_model`·`provider` GRANT도 필요 | `k8s/query-agent.yaml`, `templates.py:load_vocab` | 운영 요청 필요 |
| 5 | 0건 결과의 템플릿도 저장 | `has_data`를 안 본다 | `graph.py:save_template` | 보류: 0건이 정답인 질문이 있고 승인 단계에서 걸러짐 |
| 6 | 출처가 답보다 넓을 수 있음 | 결과에 사업자·모델 열이 없으면 context로 거른다. 확정가 여부·리전은 안 본다 | `graph.py:source_filters`, `db.py:lookup_sources` | 남음(12-03 사업자당 한 줄로 바꿨지만 거르는 범위는 같음) |

경미한 것
- 응답 시작 전에 끊기면 `active`가 안 줄어 그 대화가 만료되지 않는다(`main.py:messages`에서 get 뒤 제너레이터가 한 번도 안 돌 때).
- 턴이 중간에 끊기면 답 없는 user 메시지가 대화에 남는다.
- 마스킹 어휘 캐시라 재시작 전까지 새 모델은 안 가려진다.
- `JOIN ... ON true`는 CROSS JOIN 차단을 피한다. 뷰가 작고 5초 제한이 있다.
- 인증·요청 수 제한 없음. ClusterIP라 FE를 거쳐야만 들어온다.
- 민감어 검사는 정규식이라 돌려 쓰거나 여러 턴에 나눠 쓰면 못 막는다. BE에서 가져온 규칙의 한계(`sensitive.py`).
- 대화 1000개 상한은 쉬는 대화만 지운다. 동시에 처리 중인 대화가 많으면 그만큼 넘는다(`sessions.py:get`).
- 롤링 배포 때 대화가 사라진다. 설계상 알려진 것이고 `start.expired`로 FE에 알린다.

검토했지만 문제 아님
- LLM 빈 응답 → KeyError: 스트림 시작 뒤라 SSE `error`(INTERNAL_ERROR)로 나간다.
- 임베딩 모델을 바꾸면 `sql_hash` 충돌: `reembed`가 전부 바꾸므로 중복 방지가 맞다.
- MCP의 동기 함수 `validate_sql`: pglast 파싱은 ms 단위라 영향 없다.

## 의미 검증 (2026-12-01)

생성한 SQL이 질문에 맞는지는 실행 때 확인하지 않는다. 검증은 안전(sqlguard), 계약 유형 규칙, 고르지 않은 뷰뿐이고 재시도는 오류 때만 돈다. 실행만 되면 틀린 SQL도 답변으로 나간다(평가 q09·q10·q37).

→ 12-03 결과 검토(`review` 노드)로 반영했다. 위 "질문 1건"과 아래 "흐름 변경" 참고. 이 절의 나머지는 12-01 점검 기록이다.

같은 계열의 약점
- notes(답변의 기준)를 SQL 만든 LLM이 따로 써서 실제 SQL과 어긋나도 모른다.
- 0건을 의심하지 않는다. 필터 값 오타도 "데이터가 없다"로 답한다.
- 지금 가격 조건(`listed·is_fresh·is_firm·is_computed`) 누락을 검사하지 않는다.
- 답변 숫자가 결과에 있는 값인지 코드로 대조하지 않는다.
- 대화 주제가 바뀌어도 이전 조건(context)이 남을 수 있다.
- 같은 질문에도 SQL 구조가 실행마다 바뀐다(같은 구조 5~9/28, 평가 문서 "모델 비교").
- 템플릿에 의도 키가 없어 "최저가"와 "평균가"처럼 비슷한 문장이 잘못 맞을 수 있다(미측정).
- SSE 결과 표는 100행, 답변은 50행 기준이다(답변이 "일부"라고 밝혀 경미).

agy와 토론해 정한 순서

| 순위 | 할 일 | 지연 |
| --- | --- | --- |
| P0 | 위 문제 1·2·3 수정(끝, 배포 24cc588) | 없음 |
| P1 | 뼈대를 답변 뒤 최종 SQL로 백그라운드 생성 / AST로 조건 추출(`sqlfacts`) / 지금 가격 조건 누락 주의 / 0건이면 필터 값 확인(끝, 평가 문서 "P1") | 첫 토큰 −3.7초, 토큰 −31%(템플릿 끔 기준) |
| P2 | (12-01 계획) LLM 의미 검증을 템플릿 미적중 턴 전부에, q09·q10·q37을 잡는지와 지연을 재고 결정. → 끝: 결과 검토(#138), 12-03 적중 턴까지 확대(#142) | +2~4초 |
| P3 | 템플릿 의도 키, 주제 전환 평가 문항 | 없음 |
| 보류 | 답변 숫자 대조(스트리밍과 충돌), 행이 많으면 재생성(목록 질문과 구분 안 됨), 0건 템플릿 저장 금지(0건이 정답인 질문이 있음) | |

- 의미 검증을 "0건·무집계처럼 의심되는 턴만"으로 좁히는 안은 뺐다. q37·q09처럼 조용히 틀리는 건 그런 신호가 없다.
- 처음엔 템플릿이 맞은 턴은 승인된 뼈대를 따르므로 건너뛰었다. 12-03부터 적중 턴도 검토한다: 승인은 템플릿이 원래 질문에 맞다는 것이지 이번 질문에 맞게 적중했다는 것은 아니다(의도 키가 없어 "최저가" 템플릿이 "평균" 질문에 맞을 수 있다). 미달이면 템플릿을 버리고(`template=None`) 미적중처럼 다시 만든다. 다시 만든 SQL이 통과하면 새 템플릿으로 pending 저장, 끝내 실패하면 템플릿 결과로 답하고 주의를 붙인다(경로 template, 저장 안 함). 적중 턴 +1회(약 2초). 템플릿 켠 평가로 오탐·지연은 아직 재지 않았다.

## 흐름 변경

### 배포된 것 (P0 24cc588, P1 b7e2675, P2 #138·#142)

```
이전  router → template_search → schema → (미적중) make_template → make_sql → validate → execute
      → answer → sources → save_template(그래프 안) → finish

지금  router → template_search → schema → make_sql → validate → execute
      │                                                 └ 0건: 필터 값이 오타로 보이면 make_sql로 한 번,
      │                                                   아니면 공개 상태를 조회해 답변에 넘김
      → review(P2, 적중 턴 포함)
      │  └ 미달(한 번): 이유를 넣어 make_sql로(뷰가 틀렸으면 schema로), 맞았던 템플릿은 버림
      │    다시 만든 SQL도 미달이거나 시도가 없으면 그 결과로 답하고 주의
      │    다시 만든 SQL이 끝내 실패하면 give_up이 첫 결과로 복구해 답하고 주의
      → answer(코드로 뽑은 조건 사용) → sources → save_template → finish → done
                                               └ 백그라운드: 실행된 SQL → 뼈대 → pending 저장
                                                 (템플릿 없이 답했고 검토 주의가 없을 때)
```

| 변경 | 내용 |
| --- | --- |
| `make_template` 노드 삭제 | 미적중이면 SQL 전에 뼈대를 만들지 않는다. LLM 호출 5 → 4회(P1 기준, 결과 검토 전), 첫 토큰 −3.7초 |
| 뼈대 생성 위치 | 답변 뒤 백그라운드에서 실행된 SQL로. 뼈대와 실행 SQL이 어긋나지 않는다 |
| 조건 추출 | `sqlfacts.py`가 SQL에서 조건·주의를 뽑아 답변 기준으로. `metadata.conditions` |
| 0건 분기 | 필터 값이 데이터에 없고 오타로 보일 때만 SQL을 한 번 다시 만든다 |
| 체크포인트 | 턴 끝에만 저장(`durability="exit"`). 조회 결과가 대화 메모리에 안 남는다 |
| 검증 | OR·NOT 아래 `contract_type = …`는 한 값 고정으로 안 본다 |
| 템플릿 도구 | 임베딩 설정이 없으면 MCP가 검색·저장 도구를 내놓지 않는다 |
| 결과 검토(P2) | 실행 뒤 LLM이 결과가 질문에 맞는지 본다. 적중 턴 포함(12-03), 실패·20초 초과는 통과. LLM 호출 +1회, +2~4초 |

아키텍처(FastAPI → LangGraph → MCP stdio 자식 → RDS 공개 뷰)와 고정 그래프 방식은 그대로다.

### make_template을 뺀 이유

템플릿은 계속 만든다. 만드는 시점과 재료만 바뀌었다.

| | 이전 | 지금 |
| --- | --- | --- |
| 시점 | SQL 생성 전, 그래프 안 | 답변 뒤, 백그라운드 |
| 재료 | 질문 + 뷰 설명 + 예시로 뼈대를 새로 씀 | 질문 + 실제로 실행된 SQL에서 값만 비움 |
| SQL 생성 | 뼈대를 받아 값을 채움 | 뼈대 없이 바로 씀(적중하면 승인 템플릿을 받음) |
| 저장 내용 | 처음 뼈대(재시도하면 실행 SQL과 다를 수 있음) | 실행된 SQL과 같은 구조 |

- 이전에는 미적중 질문마다 LLM이 뼈대 → SQL로 두 번 썼다. 뼈대가 정답에 도움이 된다고 봤지만, 평가에서 빼도 SQL 정답률은 그대로였다(20·21 → 20·22/24). 토큰 −31%, 첫 토큰 −3.7초(템플릿 끔 기준).
- 이전 방식은 SQL을 재시도해 통과하면 처음 뼈대가 저장돼, 평가 자동 승인이 틀린 뼈대를 승인할 수 있었다(P0에서 재시도 턴 저장 금지로 막음). 지금은 뼈대를 실행된 SQL에서 만드니 이 문제가 없다.
- 템플릿 켠 운영에서는 뼈대 생성 LLM 1회가 그대로 든다. 응답 시간 밖으로 옮겼을 뿐이다.
- 실패하면 로그만 남고 답변에는 영향이 없다. 종료 때 10초까지 기다린다.

### 계획된 것 ([물어보새 비교](query-agent-askbird-review.md) 순서)

| 순서 | 항목 | 흐름 영향 |
| --- | --- | --- |
| 1 | 계측: 검색 지표, LangSmith 실험 기록(끝, 12-03) | 런타임 그대로. `schema` 뒤 뷰 선택 이벤트(`views`, 화면에는 안 나감), `evaluate.py`가 LangSmith 실험으로 기록 |
| 2 | P2 의미 검증(끝, #138·#142) | `execute` 뒤·`answer` 앞에 `review`(LLM) 노드. 미달 1회면 `make_sql`로(뷰가 틀렸으면 `schema`로), 그래도 미달이면 주의 문구를 붙여 답변. 적중 턴 포함(12-03), +2~4초 |
| 3 | DB 값 enum + 의도 키 | 라우터 출력 형식 변경. 템플릿 비교 조건에 의도 추가 |
| 3 | 직전 턴 조건 | 라우터 입력에 직전 턴 conditions·views 필드 |
| 3 | 용어집, 적중 시 프롬프트 축소, 되묻기 예시 | 프롬프트·설명서만 |
| 4 | LangSmith 기록 보강 | `finish`에서 실행 기록에 route·retries 등. 주간 추출은 그래프 밖 |
| 5 | 유사 템플릿 참고 예시 | `template_search` 결과 0.7~0.85를 참고로 SQL 생성에 |
| 6 | 👍/👎 피드백 | 새 API·FE 버튼, 템플릿 승인 후보로 |

하지 않기로 한 것: ReAct 전환(출처가 늘면 지금 그래프를 도구 하나로 감싼 혼합형), 응답 캐시, 키·리전 분산, 기능 체인 확장.
