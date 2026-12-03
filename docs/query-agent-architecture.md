# query-agent 아키텍처

2026-11-29 검토안으로 시작해 운영 반영(2026-11-30~)까지 고쳐 왔다. 이슈 #90. 코드가 실제로 도는 순서는 [코드 흐름](query-agent-code-flow.md).
구성은 수업 자료(AI Agent Capstone)의 "시스템 경계 핵심 결정 Q1~Q4"를 따른다. 각 결정은 선택지와 근거, 바꾸는 조건을 함께 적는다.

## 목적

수집 DB로 가격 질문에 답하는 챗봇.

- 예: H100 시장가, 가격 분포, 최저가 사업자, 온디맨드 대비 3년 약정 할인, 지난주 사라진 제품, 고객 제안가 근거
- 지금은 모든 질문을 Text-to-SQL(agent 뷰)로 답한다. 정해진 질문을 검증된 도구(BE API)로 답하는 경로는 보류했다(Q1).
- 1차 화면은 서비스 안 웹 챗봇. Slack은 나중.
- LLM과 임베딩은 OpenAI API(키 하나). 노드별 모델은 설정으로 둔다.

## 형태: 워크플로우 (에이전트 아님)

이름은 query-agent지만 LangGraph로 만든 **Text-to-SQL 워크플로우**다. 실행 경로를 코드가 미리 정하고, LLM은 정해진 자리에서 정해진 일만 한다.

- 노드 순서와 엣지가 고정이다. LLM이 도구를 고르거나 반복을 정하지 않는다(ReAct 아님).
- LLM이 경로에 관여하는 곳은 라우터의 세 갈래(sql·clarify·reject)뿐이다(라우팅 패턴).
- 재시도는 코드가 통제한다. 검증·실행 실패면 SQL 생성이나 뷰 선택으로 돌아간다. 시도는 모두 3번(재시도 2번).
- 고정하는 이유: 데이터가 DB 하나라 경로를 고정해야 SQL 안전(검증 지점이 정해짐)과 평가 재현성을 지키기 쉽다. 물어보새 3부를 검토할 때도 ReAct로 바꾸지 않기로 했다([비교](query-agent-askbird-review.md)).
- LangGraph를 쓰는 이유: 대화 상태 저장(체크포인터, 후속 질문 조건 이어받기), 조건부 엣지로 재시도 루프, 노드 진행·답변 토큰 스트리밍(SSE), LangSmith 노드 단위 추적.
- 에이전트로 바꾸는 조건: 출처가 DB 밖(문서·웹 등)으로 늘어 어떤 도구를 쓸지 질문마다 달라질 때. 그때도 지금 그래프를 도구 하나로 감싸 섞는다.

## 설계 과정

구현 전(2026-11 하순)에 질문 유형과 수업에서 제시된 흐름을 놓고 따져 본 것과, 실제로 정한 것. 처음 생각과 달라진 곳은 이유를 적는다.

| 고민 | 검토한 안 | 처음 생각 | 정한 것 |
| --- | --- | --- | --- |
| 벡터 DB가 필요한가 | 별도 벡터 DB / SQL 조회 | 질문이 모두 정형 데이터 조회·계산이라 필요 없다. 비슷한 문장 찾기로는 숫자가 틀리기 쉽다 | 답은 SQL로. 벡터 검색은 템플릿 찾기에만 쓰고, 별도 DB 없이 같은 RDS에 pgvector(`query_agent.sql_template`) |
| 함수 호출 vs Text-to-SQL | 미리 만든 SQL을 함수로(Tool calling) / LLM이 SQL 작성 / 섞기 | 정해진 질문은 함수, 안 되면 SQL로 넘김(라우터) | Text-to-SQL 하나로. 함수(BE API) 경로는 보류(Q1). 자주 나오는 질문은 승인 템플릿으로 재사용한다. 이유: 뷰를 BE 규칙과 같게 만들어 SQL로도 같은 기준의 답이 나오고, 경로가 하나라 평가·디버깅이 단순하다 |
| 템플릿 흐름 | 수업 흐름: 템플릿 검색 → (없으면) 템플릿 생성 → 스키마 → SQL 생성 → 검증 → 실행, 성공하면 저장 | 그대로. 템플릿을 먼저 만들고 SQL이 채움 | 순서만 바꿈: SQL을 바로 만들고 답변 뒤 실행된 SQL로 뼈대를 만든다(12-02, 뼈대와 실행 SQL이 어긋나지 않음). 저장은 pending, 사람이 승인해야 검색에 나온다 |
| LLM에 테이블을 어떻게 보여 주나 | DDL 그대로 / LLM용 설명서 / 필요한 테이블만 검색 | 원본 테이블은 조인이 깊어 숨기고, 질문 유형별 뷰 3~4개와 설명서를 전부 넣음 | `agent` 뷰 5개와 `agent_views.md`. 뷰는 LLM이 골라 필요한 설명만 넣는다(아래 "스키마 노드") |
| 프롬프트 | 단계마다 지시문·규칙·예시 | 실패를 규칙·예시로 추가 | 같은 방식. 바꿀 때마다 평가셋으로 전후 비교([평가](query-agent-evaluation.md)) |
| DB 연결 | 에이전트가 직접 / MCP | MCP로 표준화, 기존 원가 에이전트 컨테이너 안에 stdio로 | MCP는 그대로, 위치는 별도 서비스(query-agent) 안 자식 프로세스(stdio, Q2). DB 접속 정보는 자식에만. 개발 도구는 Pod 안에 읽기 전용 MCP를 하나 더 띄워 붙는다. 이유: 원가 에이전트는 BE API가 경계라 DB를 직접 보지 않지만, 가격 질의는 DB를 직접 조회해 SQL 검증 도구가 필요하고 개발 도구와 같은 MCP 서버를 쓴다(아래 "검토하며 따져 본 것") |
| SQL 안전 | 읽기 전용 계정·시간 제한·LIMIT·SELECT만·뷰만 | 실행 전 검사 | AST 검사(`sqlguard`)를 검증 노드와 `run_query` 두 곳에서, DB는 읽기 전용 트랜잭션. 실행 뒤 결과 검토(LLM)도 추가(12-03) |
| 애매한 질문 | SQL로 넘김 / 되묻기 | 계약 유형이 빠지면 되묻기 | 라우터의 clarify는 두 경우만: 가격을 묻는데 GPU 모델을 알 수 없을 때, "지난달 대비"처럼 기준 시점이 둘로 갈릴 때. 계약 유형이 빠지면 되묻지 않고 계약 유형별로 나눠 답한다 |

## 전체 구조

```
Presentation   브라우저 (FE 정적 페이지 + JS)
                  │ POST /query/... , 응답은 SSE로 흘려받음
                  ▼
               FE nginx  /query/* → query-agent Service  (BE는 거치지 않음)
─────────────────────────────────────────────────────────────────────
Application    ┌ query-agent Pod (컨테이너 1개) ─────────────────────┐
               │ FastAPI: 요청 수신, SSE 송신, 대화 ID 발급           │
Orchestration  │ LangGraph 그래프: 라우터 → Text-to-SQL 노드 → 답변   │
               │      │ MCP (stdio)                                  │
Tool           │ MCP 서버 (자식 프로세스, 같은 이미지)                │
               │  validate_sql · run_query · lookup_sources          │
               │  search_templates                                    │
               │  save_template                                       │
               │  schema Resource · (보류) 전용 도구(BE API)          │
               └──────┬──────────────────────────────────────────────┘
                      │ u1_3 (읽기 전용 역할 생기면 교체)      │ HTTP
                      ▼                                        ▼
Data           RDS  agent 뷰 · 템플릿(pgvector)            Spring BE API (보류)
               대화 상태는 Pod 메모리

개발자 Claude Code · agy · Claude Desktop
   ─kubectl exec (stdio)─▶ 같은 코드의 MCP 서버를 새 프로세스로 띄움 (--readonly)
```

## 질문 처리 흐름

```
질문
 → 민감 입력 검사 (코드, LLM 호출 전) ─ 걸림 → 차단, 원가 계산은 cost-agent 안내
 → 라우터 (LLM)
   ├ (보류) 전용 도구 → BE API. 지금은 아래 Text-to-SQL로 간다
   ├ 애매함 → 되묻기
   ├ 데이터 범위 밖 → 이유와 함께 거절
   └ 그 밖 → Text-to-SQL
        [템플릿 검색]
          ├ 있음 → [스키마] 템플릿이 쓰는 뷰를 코드로 추출 ┐
          └ 없음 → [스키마] LLM이 뷰 선택 ──────────────────┤
                                                            ▼
        [SQL 생성] (LLM: 질의 + 템플릿(있을 때) + 뷰 정보)
             ▼
        [검증] (코드) ─ 실패 → 오류를 넣어 SQL 생성으로 (뷰 누락이면 스키마로) (3회 실패하면 다시 물어 달라고 안내)
             ▼
        [실행] ─ 오류 → SQL 생성으로 (없는 컬럼이면 스키마로) / 시간 초과 → 조건을 좁혀 달라고 안내 / DB 연결 실패 → 잠시 후 다시
               0건이고 필터 값이 오타로 보이면 있는 값을 주고 SQL 생성으로 한 번
               0건이면 모델·사업자의 공개 상태(비공개·견적 문의 등)를 답변에 넘김
             ▼
        [결과 검토] (LLM, 템플릿 적중 턴 포함) ─ 미달 → 이유를 넣어 SQL 생성으로 한 번 (뷰가 틀렸으면 스키마로, 맞았던 템플릿은 버림)
               다시 만든 SQL도 미달이면 그 결과로, 검증·실행에서 끝내 실패하면 첫 결과로 답하고 주의를 붙임
               검토가 실패하거나 20초를 넘기면 통과로 봄
             ▼
        [답변] (LLM, SQL에서 코드로 뽑은 조건을 기준으로)
             ▼
        [출처] (코드, lookup_sources) → 백그라운드: [템플릿 생성] (LLM, 실행된 SQL로. 템플릿 없이 답했고 검토 주의가 없을 때) → 저장(pending)
```

| 노드 (수업 흐름의 Agent) | 하는 일 | 방식 |
| --- | --- | --- |
| 템플릿 검색 | 비슷한 approved 템플릿 찾기 | 도구 `search_templates` |
| 스키마 | 필요한 뷰·컬럼만 골라 설명 붙이기 | 기존 템플릿과 맞았으면 템플릿이 쓰는 뷰를 코드로 추출. 안 맞았으면 LLM이 고름(아래) |
| SQL 생성 | 질의 + 템플릿 + 뷰 정보로 SQL 완성 | LLM |
| 검증 | 규칙 검사. 실패하면 DB에 가지 않고 SQL 생성으로 | 코드, 도구 `validate_sql` |
| 실행 | 읽기 전용 실행, 잘림 판정 | 도구 `run_query`(안에서 한 번 더 검증) |
| 결과 검토 | 실행 결과가 질문에 맞게 답하는지 판정(템플릿 적중 턴 포함). 미달이면 SQL을 한 번 다시 만듦(아래) | LLM(`REVIEW_MODEL`). `SQL_REVIEW=off`면 끔 |
| 답변 | 결과와 적용 조건으로 문장 작성 | LLM |
| 출처 | 사업자별 공식 가격 페이지·수집 시각을 답 아래에 붙임(사업자당 한 줄). 현재 가격 뷰만 쓴 답, 데이터 있을 때만 | 코드, 도구 `lookup_sources` |
| 템플릿 생성 | 템플릿 없이 답했으면 실행된 SQL의 값을 비워 뼈대 작성. 검토 미달로 주의가 붙은 턴은 저장 안 함. 답변 뒤 백그라운드 | LLM |

스키마 노드: 템플릿이 없을 때 뷰 고르기

| 방법 | 동작 | 장점 | 약점 |
| --- | --- | --- | --- |
| A. 전부 넣기 | 모든 뷰 설명을 SQL 생성에 넘김 | 빠뜨림 없음, LLM 호출 그대로, 캐싱 잘 됨 | 뷰가 늘면 토큰 증가, 엉뚱한 뷰를 섞어 씀 |
| **B. LLM 선택** | 뷰 목록을 주고 LLM이 고름. 고른 뷰만 자세한 설명 | 조인에 필요한 조합까지 판단. 수업 흐름의 스키마 Agent | LLM 호출 +1, 빠뜨리면 SQL 실패 |
| C. 임베딩 검색 | 뷰·컬럼 설명을 pgvector에서 질문과 유사도 상위 k개 | LLM 호출 없음, 빠름 | 한국어 질문과 스키마 설명이 잘 안 맞고, 조인용 뷰는 질문과 닮지 않아 빠지기 쉽다 |
| D. 규칙 + 대체 | 키워드로 뷰 대응("변동"→이력 뷰 등), 못 고르면 A | 빠르고 예측 가능 | 규칙 관리 부담 |

B로 시작한다. 우리 질문은 조인이 많아 C는 빠뜨릴 위험이 크고, D는 규칙 관리 부담이 크다.

- LLM에 주는 목록: 뷰 이름, 한 줄 설명, 주요 컬럼, 조인 키. 출력은 뷰 이름 JSON 배열. 라우터와 같은 가벼운 모델(`ROUTER_MODEL`).
- 템플릿이 있으면 LLM을 부르지 않는다. 호출이 느는 건 템플릿이 없을 때만.
- 빠뜨림 복구: 검증·실행에서 "선택하지 않은 뷰 참조"·"없는 컬럼" 오류면 SQL 생성이 아니라 스키마 노드로 돌아가 다시 고른다(재시도 상한에 포함). 템플릿이 맞았던 경로에서 돌아와도 코드 추출을 다시 타지 않고 항상 LLM 선택으로 간다(같은 결과가 반복되는 루프 방지). 결과 검토가 뷰를 잘못 골랐다고 보면 같은 길로 스키마부터 다시 고른다.
- 선택이 비었거나 응답이 깨지면 A(전부 넣기)로 대체.
- 평가에서 같은 Dataset으로 A와 비교해 정답률과 호출 1회 비용을 본다.
- 검증 노드와 `run_query` 안 검증은 같은 코드다. `run_query`는 개발 도구가 직접 부를 수도 있어 마지막 방어선으로 남긴다.
- 의미 검증(LLM이 "이 SQL이 질문에 답하는가"를 확인)은 결과 검토 노드가 한다(2026-12-03 반영, 템플릿 적중 턴 포함). LLM 호출 +1, 지연 +2~4초. 도입 배경은 실행만 되면 틀린 SQL도 답변으로 나가던 것이다(2026-12-01 점검, [코드 흐름](query-agent-code-flow.md) "의미 검증").
  - 미달이면 이유를 오류로 넣어 SQL을 한 번 다시 만든다(뷰가 틀렸다고 보면 스키마 노드부터). 맞았던 템플릿은 버린다. 승인은 템플릿이 원래 질문에 맞다는 것이지 이번 질문에 맞게 적중했다는 것은 아니다.
  - 다시 만든 SQL도 미달이면 그 결과로 답하고 주의를 붙인다. 다시 만든 SQL이 검증·실행에서 끝내 실패하면 처음 결과(`review_fallback`)로 돌아가 주의를 붙여 답한다. 앞선 실패로 남은 시도가 없으면 다시 만들지 않고 주의만 붙인다.
  - 검토 호출이 실패하거나 20초(`REVIEW_TIMEOUT`)를 넘기면 통과로 본다. 검토 장애로 답을 막지 않는다.

- 쿼리 템플릿: 값만 비운 SQL 뼈대. 템플릿이 맞으면 SQL 생성(LLM)이 값을 채운다. 예: `commitment_months = :months` → `36`
- 템플릿 생성 순서(2026-12-02 변경): 처음엔 SQL 전에 뼈대를 만들고(LLM) SQL 생성이 채우는 2단계였다. 지금은 SQL을 바로 만들고, 답변 뒤 백그라운드에서 실행된 SQL의 값을 LLM이 비워 저장한다(수업 흐름의 템플릿 생성 Agent는 순서만 뒤로). 뼈대와 실행 SQL이 어긋날 수 없고, 평가에서 SQL 정답률은 그대로(20·21 → 20·22/24), 첫 토큰 −3.7초, 토큰 −31%였다(템플릿 끔 기준. 켜면 답변 뒤 뼈대 생성 토큰은 그대로 든다. 평가 문서 "P1"). 기계적 치환은 복잡한 SQL에서 어색해져 여전히 쓰지 않는다.
- 숫자 계산과 권한 판단은 코드가, 문장은 LLM이 맡는다(cost-agent와 같은 원칙). 집계는 SQL 안에서 끝낸다.
- 수업 흐름의 "템플릿 검색·생성·스키마·검증·실행 Agent"는 Pod가 아니라 한 그래프의 노드다. 어느 노드가 어떤 도구를 부를지는 엣지가 정한다(ReAct처럼 LLM이 도구를 고르지 않음). 그래서 재시도·폴백을 코드로 통제한다.

## 주요 질문과 경로

지금은 모든 조회가 Text-to-SQL(agent 뷰)이다. 아래 "전용 도구"는 보류한 목표 경로다(Q1). 뷰를 BE 규칙에 맞춰 만들어 같은 기준으로 답한다.

| 질문 | 경로 | 메모 |
| --- | --- | --- |
| [모델] 현재 시장가 | 전용 도구: BE `/api/v1/market/summaries` | 시장가 정의는 BE(Spring). 지금 비교 방식(`SAME_CONDITION`)은 리전·사양 텍스트까지 같아야 묶여 389개 그룹 모두 사업자 1곳이다. BE에 국가 단위 비교(`comparisonType=SAME_COUNTRY`) 추가를 요청한다. 반영 전까지는 "리전·구성별, 경쟁사 1곳 가격"이라고 밝힌다 |
| 가격 분포(최저~최고) | 전용 도구 또는 SQL | summaries는 그룹별 사업자 대표값의 최소·중앙값·최대를 준다. 조건을 넓힌 분포는 SQL(`agent.offer_latest`) |
| 가장 싼 사업자 | 전용 도구: `/api/v1/market/offers`, 또는 SQL(`agent.offer_latest`) | 계약 조건을 맞춰 비교. 같은 상품이 GPU 수만 다르게 여러 행이라 사업자별 최저가로 묶는다 |
| 지난주·지난달 대비 변동 | 전용 도구: `/api/v1/market/changes`, `/api/v1/market/price-histories` | BE 이벤트: `FIRST_OBSERVATION`·`BECAME_PUBLIC`·`PRICE_CHANGE`·`UNIT_CHANGE` |
| 온디맨드 → 장기계약 환산, 할인율 | 상품 하나: 전용 도구 `/api/v1/market/products/{id}/contracts`(도구 안에서 사업자·상품명으로 `/offers`를 검색해 id를 찾은 뒤 호출. 후보가 여럿이면 되묻기). 여러 사업자·모델 평균: SQL(`agent.commitment_discount`, BE와 같은 규칙) | 약정 오퍼 1,080개(1~60개월, 12-03). 할인율 가정 추정가(8,165건)는 확정가와 구분해 표시 |
| 지난주 가격표에서 사라진 상품 | SQL(`agent.offer_disappeared`) | BE changes에 "사라짐" 이벤트가 없다. 정의는 아래 조회용 뷰 참고. 단종 여부는 DB로 알 수 없어 "가격표에서 빠짐"까지만 답한다 |
| [모델] 고객 제안가와 이유 | 시장가 범위 기반 참고가만 답하고, 정식 제안가는 원가 계산(cost-agent 화면)으로 안내 | 제안가는 원가 입력이 필요하다(BE `/api/v1/cost-simulations`, cost-agent). 챗봇은 원가를 받지 않는다 |
| 전기료·메모리 가격 변동 뒤 GPU 임대가 반응(상관) | 거절(데이터 범위 밖) | DB에 전기료·메모리 가격이 없다. 2차 후보: 수집 대상 추가(메모리 가격 지수는 유료·약관 확인 필요), 상관 계산은 코드가 한다 |

- 전용 도구를 넣으면 대부분 전용 도구로 처리하고, Text-to-SQL은 조건을 섞은 변형 질문(예: "Verda·Nebius만, 12개월 이상 약정 평균")을 맡는다.
- 이 질문들과 변형을 평가 Dataset 첫 버전으로 쓴다(정답은 BE API 결과 또는 정답 SQL).
- BE에 규칙 기반 `POST /api/v1/agent-messages`(공개 온디맨드 가격 질의, 세션, 원가·마진 등 민감 입력 차단)가 이미 있다. 온디맨드만 답하고 할인·최저·이력·변동은 거른다. query-agent는 이 API를 건드리지 않는다(공존). 민감 입력 차단 규칙은 query-agent도 따른다. 외부 LLM에 보내기 전에 막아야 하므로 FastAPI 진입 직후(그래프·추적 시작 전) 코드(규칙)로 검사한다. 차단된 질문 원문은 로그·추적에 남기지 않고 "차단됨"만 기록한다.

## Q1. Retrieval은 누가 하는가

| 대상 | 선택 | 근거 |
| --- | --- | --- |
| 전용 도구 vs Text-to-SQL | Text-to-SQL만, 전용 도구는 보류(2026-11-30). 원래 안은 1B(라우터가 판단) | 뷰가 BE 규칙과 같아 SQL로 같은 기준의 답이 나온다. 경로가 하나라 평가·디버깅·배포가 단순하다. 시장가는 BE `SAME_COUNTRY` 전에는 API를 붙여도 쓸모가 적다 |
| SQL 경로의 템플릿 검색 | 1A에 가까움: 그래프가 항상 호출 | SQL 품질에 필수, 비용·지연 예측 가능, LLM 판단에 맡기지 않는다 |
| 스키마 설명 | 앱이 Resource로 읽어 두고, 스키마 노드가 필요한 뷰 설명만 골라 넣음 | 천천히 바뀌는 데이터. 기동 시 읽고 캐시 |

- 별도 vector DB는 두지 않는다. 가격 질문은 정형 데이터라 SQL이 맞고, 템플릿 검색에만 RDS pgvector를 쓴다.
- 다시 넣는 조건: ① 화면(BE) 숫자와 챗봇 숫자가 어긋남 ② 상품을 특정한 뒤 계약을 보는 것처럼 여러 단계가 필요한 질문 ③ BE에 국가 단위 비교(`SAME_COUNTRY`)가 들어옴. 넣을 때도 LLM이 도구를 골라 여러 번 부르는(tool calling) 방식이 아니라 라우터에 `tool` 갈래 하나를 더한다.
- 넣으면: BE에 있는 질문은 BE API, 없는 질문은 SQL. 자주 성공하는 Text-to-SQL 질문은 전용 도구로 옮긴다.

## Q2. MCP Server는 어디에 있는가

| 선택지 | 내용 | 판단 |
| --- | --- | --- |
| 2A in-process | 도구 함수를 직접 import | 수업 기준 "사실상 MCP 미사용". 처음엔 이것이었다 |
| **2B subprocess (stdio)** | 같은 컨테이너의 자식 프로세스 | **채택** |
| 2C 별도 서비스 (HTTP) | 별도 Pod | 조건 미충족 |

2B를 고른 이유

- 실제로 MCP로 통신하면서 Pod·이미지·배포는 늘지 않는다.
- 같은 MCP 서버 코드를 챗봇과 개발 도구가 같이 쓴다. 개발 도구는 `kubectl exec -i deploy/query-agent -n u1-3 -- python -m app.mcp_server --readonly`로 붙는다(Inspector는 이 명령을 감싼 `query-agent/scripts/mcp-eks.sh`를 command로 준다). stdio는 1:1이라 챗봇의 서버에 붙는 게 아니라 같은 코드로 프로세스를 하나 더 띄운다. 검증·도구는 같다. 지금처럼 소유자 계정(`u1_3`)으로 즉석 SQL을 치는 실수를 막는다.
- exec로 띄운 프로세스는 Pod 메모리를 같이 쓴다. 여럿이 동시에 쓰면 메모리 limit에 여유를 둔다(OOM이면 챗봇과 메모리 세션이 같이 날아감).
- exec로 들어가면 Pod 환경변수(DB 접속 정보, LLM 키)도 볼 수 있다. 보안 격리가 아니라 실수 방지다. exec 권한이 있는 사람만 쓸 수 있다.

2C를 고르지 않은 이유(수업의 2C 조건)

| 조건 | 우리 |
| --- | --- |
| 여러 Backend가 공유 | query-agent만 쓴다 |
| 다른 팀이 운영 | 같은 팀·같은 레포 |
| 독립 배포·확장 | 도구와 에이전트를 같이 고치고 배포한다 |

- 보안 이점도 작다. 같은 DB 계정을 쓰면 위험은 같고, 경계는 DB 역할과 `run_query` 검증이다.
- 자원은 이유가 아니다. 실사용 CPU는 Pod 6개 합쳐 약 0.05코어, 쿼터 limits는 1.2코어 남았다.
- 2C로 바꾸는 조건: 다른 에이전트가 같은 도구를 쓸 때, 웹 검색 등 신뢰할 수 없는 외부 입력이 붙어 DB 접속 정보를 떼어야 할 때, kubectl 권한 없는 사람이나 원격 MCP(URL)만 받는 클라이언트가 붙어야 할 때. 도구 코드는 그대로 두고 전송만 HTTP로 바꾼다.

MCP 구성 요소 (Resource / Tool / Prompt)

| 이름 | 구분 | 근거 |
| --- | --- | --- |
| `schema://agent/views`, `schema://agent/view/{name}` | Resource | 조회성, 천천히 바뀜. Tool로 두면 "일단 Tool" 안티패턴 |
| `validate_sql(sql)` | Tool (읽기 전용) | 규칙 검사 결과(통과/이유). DB에 가지 않는다 |
| `run_query(sql)` | Tool (읽기 전용) | 결과가 시점마다 다르다. 안에서 한 번 더 검증 |
| `lookup_sources(providers, models, countries, contracts)` | Tool (읽기 전용) | 답변 근거의 출처·수집 시각 범위. 사업자당 한 줄이고 링크는 공식 가격 페이지(`db.py` `PRICE_PAGES`. 계약 유형이 하나고 그 유형 페이지가 있으면 그 페이지, 없으면 사업자 기본 페이지, 모르는 사업자는 수집 주소). 실제 수집 주소는 `api_urls`에 남김. 고정 SQL(현재 가격표 listed 오퍼)에 값만 바인딩. 조건이 없으면 조회 안 함 |
| `search_templates(question, context)` | Tool (읽기 전용) | 값 가림·임베딩·벡터 검색을 서버 안에서. 결과에 임베딩 토큰·시간을 같이 돌려준다 |
| `save_template(question, context, sql_template, example_sql)` | Tool (쓰기) | 실행된 SQL을 다시 검증한 뒤 pending 저장. `--readonly`에서는 노출하지 않음 |
| 전용 도구(예: `market_price`, `cheapest_provider`) — 보류(Q1) | Tool (읽기 전용) | BE API 또는 검증된 SQL. BE에 있는 지표는 정의가 BE 한 곳에 있다 |
| 개발자용 분석 템플릿(예: GPU 가격 비교) — 미구현 | Prompt | 사용자가 골라 부르는 템플릿 |

- 챗봇의 SQL 생성 지시문은 MCP Prompt가 아니라 에이전트 레포에 둔다. MCP Prompt는 사용자가 부르는 것이고, 프롬프트 버전 실험을 한 곳에서 하기 위해서다.
- 도구 설명은 "X를 한다"가 아니라 "Z 상황에서 X를 한다"로 쓰고, 입력 설명도 docstring에 같이 쓴다. MCP Inspector로 점검한다.
- 챗봇용 서버는 앱 시작(lifespan) 때 한 번 띄워 유지한다. 죽으면 `/health`가 503을 내고 k8s가 Pod째 다시 띄운다(자식만 따로 살리지 않는다). exec로 뜬 서버는 stdin이 닫히면 바로 끝낸다.
- 한 서버에 여러 요청이 동시에 온다. 서버 안 DB 호출은 async(psycopg `AsyncConnectionPool`)로 해서 느린 쿼리 하나가 다른 요청을 막지 않게 한다.
- 참고 사례: https://jnh99.tistory.com/8 (서비스는 인-프로세스 `call_tool`, Claude Desktop은 stdio). 그 글의 약점(SELECT 문자열 검사만, 권한 분리 없음, 템플릿 재사용 없음)을 보완한다.
- AWS 공식 `postgres-mcp-server`는 Secrets Manager 권한이 필요해 쓰지 않는다.
- 웹 검색 같은 외부 도구는 넣게 되면 공식 MCP 서버에 클라이언트로 붙는다. 검색 결과는 SQL 생성에 넣지 않고, 가격 숫자는 DB 값만 쓴다.

## Q3. Session/State는 어디서 관리하는가

| 선택지 | 판단 |
| --- | --- |
| 3A Frontend가 이력 보관 | 안 씀. 매 요청 전체 이력 전송, 서버가 맥락을 검증할 수 없다 |
| **3B Backend 메모리(`MemorySaver`)** | **채택** |
| 3C State DB(`AsyncPostgresSaver`) | 조건이 생기면 전환 |

3B를 고른 이유

- 로그인이 없어 대화를 사용자에 묶을 수 없고, 지난 대화 목록을 보여줄 수도 없다.
- Pod는 1개. 재배포는 가끔이고, 끊겨도 새 대화로 다시 물으면 된다.
- FE는 대화 ID를 페이지 메모리에만 둔다. 새로고침하면 새 대화라 재시작 후 복원할 이유가 없다.

3C로 바꾸는 조건: 로그인이 붙거나, Pod를 늘리거나, 새로고침·재배포 후에도 대화를 이어 보게 할 때(Slack 스레드 포함). 그때 수업 4장 방식대로 바꾼다.

구현

- 체크포인터는 FastAPI lifespan에서 한 번 만들고 그래프에 주입한다: `build_graph(checkpointer)`. cost-agent와 같은 구조. 전환은 주입하는 구현체만 바꾸면 된다.
- 마지막 질문 후 30분 지나면 지우고 대화 수에 상한을 둔다. `MemorySaver`에는 만료 기능이 없어 주기 작업으로 `delete_thread`를 부르는 정도로 직접 만든다. 이때 그 대화의 Lock도 같이 지운다(사용 중인 것은 제외).
- 대화 ID 발급 주체는 서버(수업의 A안). 응답에 `thread_id`를 넣고 FE가 다음 요청에 보낸다. 사내망 HTTP·IP 접속에서는 `crypto.randomUUID()`가 동작하지 않는 점도 근거. UUID v4.
- 로그인이 없어 사용자별 소유권 검증은 없다.
- 후속 질문("그럼 Azure는?")은 이전 조건과 합쳐 다시 쓴다. 대화는 최근 20건만 남기고, 라우터에는 최근 메시지 6개를 넣되 지난 턴은 300자로 자른다(요약은 하지 않음). 쿼리 결과 원본은 State에 남기지 않는다.
- 같은 대화는 순서대로 처리한다. Pod가 1개라 대화 ID별 `asyncio.Lock`으로 충분하다.

State 필드는 `query-agent/app/graph.py`의 `QState`가 기준이다.

- 다음 질문으로 넘기는 것은 `messages`(최근 20건)와 `context`(라우터가 뽑은 누적 조건)뿐이다.
- 질문이 들어오면 이번 턴 필드(`TURN_FIELDS`: route·template·selected_views·sql·errors·attempts 등)를 초기화한다.
- 턴이 끝나면(답변·되묻기·거절·재시도 초과 어느 쪽이든) `finish`가 `result`·출처·공개 상태와 결과 검토가 보관한 첫 결과(`review_fallback`)를 비운다(12-03 수정. 전에는 검토로 다시 만든 턴에서 첫 결과가 남았다). 체크포인트는 턴 끝에만 남겨(`durability="exit"`) 조회 결과가 대화 메모리에 남지 않는다.

## Q4. 에러는 어디서 어떻게 처리하는가

에러 분류

| 분류 | 예 | 처리 |
| --- | --- | --- |
| 일시적 | LLM 타임아웃·rate limit | OpenAI SDK 재시도(2회). 그래도 실패하면 SSE `error`(LLM_UNAVAILABLE) |
| 연결 장애 | DB 연결 실패, MCP 도구 오류 | 재시도·재생성 없이 "잠시 후 다시" 안내(SQL을 다시 만들어도 같다). MCP 자식이 죽으면 `/health` 503 → Pod 재시작 |
| 쿼리 시간 초과 | `statement_timeout` | 재시도·재생성 없이 조건을 좁혀 달라고 안내 |
| BE API 장애 (보류) | 5xx·타임아웃 | 일시적 재시도 후 안내. Text-to-SQL로 대신하지 않는다(지표 정의가 BE에 있어 숫자가 달라질 수 있음) |
| 영구적 | 권한 오류, 잘못된 요청 | 바로 실패 |
| 의미 오류 | SQL 검증 실패, 실행 오류, `contract_type` 규칙 위반, 결과 검토 미달 | 오류를 넣어 SQL 재생성(3회 실패하면 다시 물어 달라고 안내). 뷰 누락·없는 컬럼이면 스키마 노드부터. 결과 검토 미달은 한 번만 다시 만들고, 그래도 안 되면 막지 않고 주의를 붙여 답함 |
| 사용자 | 애매한 질문, 범위 밖 | 되묻기 / 범위 설명 |
| 대체 불가 | LLM 장애 지속 | 안내 |

층별 책임

| 층 | 책임 | 방식 |
| --- | --- | --- |
| Data (RDS, BE API는 보류) | `statement_timeout` 초과, 연결 실패를 오류 유형으로 올림 | 4B |
| Tool (MCP 서버) | 검증 오류는 이유를 담아 반환. pgvector 실패 시 "템플릿 없음"으로 반환 | 4A |
| Orchestration (그래프) | 재생성·되묻기·거절 결정. 템플릿 없이 진행. 부분 결과를 줄지 판단 | 4C |
| Application (FastAPI) | 오류를 SSE `error` 이벤트로 변환. 스트림 중간 오류 처리 | 4B |
| Presentation (FE) | 사용자 문구, 다시 시도, 연결 끊김 처리 | — |

- 재시도가 곱해지지 않게 한 곳에서만 한다. LLM SDK 자체 재시도와 그래프 재생성 루프를 겹치지 않는다.
- `save_template`은 쓰기라 재시도 시 중복이 생길 수 있다. `sql_template`의 정규화 해시를 유일키로 두고(값만 다른 같은 패턴이 중복 저장되지 않게), 실패해도 답변은 그대로 보낸다(best-effort).
- 결과 0건은 실패와 구분해 "해당 조건 데이터 없음". 가까운 층에서 삼켜 진짜 문제가 숨지 않게, 대체 동작을 했으면 답변에 표시한다.
- 반복 실패 질문은 로그로 모아 템플릿·전용 도구 후보로 쓴다.

## DB 접근과 SQL 검증

LLM은 SQL 텍스트만 만든다. 실행은 `run_query`가 한다. 접속 정보는 LLM에 넘기지 않는다.

| 방어 | 내용 | 상태 |
| --- | --- | --- |
| DB 역할 | 읽기 전용 역할(이름 미정): agent 뷰 SELECT만 | 우리 계정은 역할 생성 권한 없음(`rolcreaterole=false`). 나중에 운영에 요청. 그전까지 `u1_3` |
| SQL 검증 | pglast로 SELECT 한 문장만. AST 전체를 재귀로 검사: CTE·UNION 양쪽·서브쿼리 안의 테이블까지 공개 뷰 5개(`agent.offer_latest`·`price_history`·`offer_disappeared`·`commitment_discount`·`disclosure_status`)만, CTE 안의 INSERT/UPDATE/DELETE, `SELECT INTO`, `FOR UPDATE/SHARE`, FROM 절 함수, `pg_catalog`·`information_schema` 차단. 함수는 허용 목록(속성 표기 `(x).func` 호출, `current_user` 같은 세션 정보, 큰 문자열을 만드는 `lpad`·`format`도 차단). `WITH RECURSIVE`, `CROSS`·`NATURAL`·쉼표 조인, `reg*` 형(형변환·`JSON_VALUE … RETURNING`) 차단. `pg_catalog`는 `search_path`와 상관없이 보이므로 이름으로 막는다. CTE 이름은 정의된 범위 안에서만 인정 | 구현(`app/sqlguard.py`) |
| 의미 검증 | `contract_type` 컬럼이 있는 뷰(`offer_latest`·`price_history`)를 집계(AVG·MIN·MAX·백분위)할 때 `contract_type`이 WHERE·GROUP BY 어디에도 없으면 차단 후 재생성. `commitment_discount`는 약정만 담아 해당 없음. 가격 컬럼(`*_usd_*`·`*_krw_*`) 집계에만 적용. `contract_type = '…'`·한 값 `IN`·`GROUP BY`(번호·별칭 포함)·`PARTITION BY`가 문장 어딘가에 있어야 통과. CTE별 흐름까지는 안 따진다(LLM 실수 방지용, 보안 경계 아님) | 구현 |
| 접속 | `run_query` 전용 풀에 `default_transaction_read_only=on`, `search_path=agent`. 템플릿 저장용 풀과 분리 | 구현(`app/db.py`) |
| 실행 | `BEGIN READ ONLY`, `statement_timeout`, `work_mem` 제한, `SELECT * FROM (q) AS _q LIMIT 101` + `fetchmany(101)`로 잘림 판정. 감싸기 전에 파서로 다시 써서 주석·세미콜론을 없앤다 | 구현 |

- 노출할 뷰는 아래 "조회용 뷰"(이슈 #26, 2026-11-30 확정). 뷰 설명의 품질이 스키마 노드의 선택 품질을 좌우한다.
- 서브쿼리·CTE는 허용한다(약정 대비 온디맨드 비교에 필요). EXPLAIN 비용 상한은 통계 의존이라 쓰지 않는다.
- 계약 유형별로 뷰를 나누지 않는다. 할인 비교에 뷰 간 조인이 필요해져 실패가 는다.
- 결과 행은 튜플로 받는다(dict는 중복 컬럼명이 덮어써짐). 감싸기 전에 끝 세미콜론을 뗀다.
- 당분간 `u1_3`으로 진행한다. 수집 테이블 소유자라 DB 수준 제한이 없으므로, 그동안 방어는 읽기 전용 접속·트랜잭션과 SQL 검증뿐이다. LLM 오작동은 이걸로 막지만 Pod가 뚫리면 막지 못한다(그래서 읽기 전용 역할은 나중에라도 받는다). 템플릿 저장도 같은 계정, 다른 풀로 한다.
- RDS는 VPC 사설 주소라 Mac에서 바로 붙지 않는다. 운영은 Pod에서 Secret으로, 개발은 로컬 덤프로.

RDS 현황 (2026-11-29 확인)

- `public` 테이블 17개(컬럼 154, FK 29). Airflow 메타는 `airflow` 스키마. pgvector 0.8.1 설치됨. 테이블·컬럼 주석이 없어 LLM용 스키마 설명서는 따로 쓴다.
- 로컬 개발 DB(도커 `gpuau-ai-db`, 127.0.0.1:5435)는 `pgvector/pgvector:pg18`(PostgreSQL 18.7, pgvector 0.8.7)이다. 지금 쓰는 DB는 `gpu_erd_rds_20261201`(2026-12-01 RDS `public` 덤프, agent 뷰·템플릿 테이블 적용). 11-29 덤프의 `gpu_erd`는 평가 템플릿과 함께 보관. 스키마는 RDS(18.3)와 같다. 갱신 방법은 `query-agent/README.md` "로컬 테스트 DB".
- 가격 하나의 경로: `provider`·`gpu_model` → `product`(사양·리전) → `offer`(계약 조건) → `price_observation`(수집 시점) → `price_normalization`(USD/GPU·시간) → `krw_conversion`(원화). 조인 5~6번이라 뷰가 사실상 필수다.
- 규모(2026-12-03 덤프): 사업자 7, GPU 모델 7, 제품 304, 오퍼 1,610(약정 1,080·온디맨드 275·스팟 255), 관측 약 6.8만 건(2023-07-28~).

조회용 뷰 (#26 확정, `collector/src/gpu_collector/sql/agent_views.sql`. RDS 적용 완료(공개 상태 뷰는 12-02). 바꿀 때는 Pod에서 `template_admin views`)

| 뷰 | 한 행 | 용도 |
| --- | --- | --- |
| `agent.offer_latest` | 오퍼의 최신 가격 | 시장가 변형, 최저가, 분포 |
| `agent.price_history` | 관측 1건 | 변동·추이 |
| `agent.offer_disappeared` | 가격표에서 빠진 오퍼 | 사라진 상품. 사업자·모델·계약 조건·마지막 가격을 같이 담아 단독 조회 가능 |
| `agent.commitment_discount` | 약정 오퍼 1개 | 온디맨드 대비 할인율 |
| `agent.disclosure_status` | 사업자 × 모델 × 계약 | 공개 상태(견적 문의·비공개·가격표에 없음)와 추적 여부. 12-02 추가([설계](query-agent-disclosure-view-design.md)) |
| `agent_internal.offer_listing` | 오퍼·대상의 가격표 상태 | 내부용. `run_query`에 노출하지 않는다 |

기준은 BE(Spring) `MarketOfferService`·`MarketOfferRepository`와 맞췄다.

- 최신 가격: 성공 점검의 관측 중 가장 늦은 것. 정정된 관측과 적용 시작이 미래인 관측은 뺀다. 환산 규칙 버전이 하나인 관측만 쓴다.
- 플래그: `is_fresh`(점검 시각 48시간 이내), `is_firm`(확정가), `is_computed`(환산 성공), `is_comparable`(BE 비교 조건이 모두 알려짐).
- 시장 비교 대상은 `listing_status = 'listed' AND is_fresh AND is_firm AND is_computed`. 추정가(`estimate`, 할인율 가정)는 확정가와 섞지 않는다.
- 가격은 실효가(`effective_*`)가 기본이다. 약정은 명목가가 대부분 비어 있다.
- 원화: 최신 가격은 BE와 같이 최신 USD × 최신 USD→KRW 환율(한국수출입은행, 기준일 ≤ 오늘). `fx_reference_date`를 같이 밝힌다. 저장된 원화 환산(관측 당시 환율)은 `price_history`에만 쓴다. 그래서 원화 환산 1시간 실행(#101)은 이력용이다.
- 가격표 상태(`listing_status`): `listed`(최신 가격표에 있음) / `disappeared`(있다가 빠짐) / `history_only`(과거 백필로만 있음). 점검 날짜는 `deduplication_key`의 날짜(KST)를 쓴다. 대상의 마지막 완료된 일일 점검(`daily:`)보다 오퍼가 마지막으로 보인 날(일일·시간별 성공 점검 중 가장 늦은 날)이 이르면 사라진 것이다. 수집 실패는 완료되지 않은 점검이라 판정에서 빠진다.
- 할인율(`discount_status`, BE `contractDiscountReason`과 같은 규칙): 기준 온디맨드가 정확히 1개이고, 약정 기간·선납 방식이 알려지고, 최소 수량·단위와 환산 규칙 버전이 기준과 같을 때만 `ok`. `scenario`(공개 할인율을 적용한 추정가) / `base_missing`·`base_ambiguous`·`not_listed`·`stale`·`price_unavailable`·`not_comparable`. 로컬: ok 126, scenario 450, 선납 방식을 모르는 약정 110건은 not_comparable.
- 전체 조회 0.1~0.2초(로컬).

남은 함정

- 같은 상품이 GPU 1·2·4·8개 구성으로 GPU당 가격이 같게 여러 행 나온다. 분포·평균은 사업자별로 묶어야 쏠리지 않는다.
- Nebius 1·8GPU 스팟 중복 정리(#26 항목)는 기준을 정하지 않았다.
- Oracle은 리전 구분 없는 단일 가격이라 `region_code`·`country_code`가 NULL이다(collector가 일부러 비움).
- `offer_latest`가 출처를 고르는 규칙(#26)은 공식 출처 우선만 넣었다. 답변 아래 출처는 이와 별개로 사업자별 공식 가격 페이지를 보여 준다(12-03).

## 쿼리 템플릿

- RDS 테이블(pgvector). 실행 중 `pending`으로 저장하고 `approved`만 `search_templates`에 나온다. 에러 없이 성공해도 의미가 틀린 SQL(예: 스팟·온디맨드 혼합 평균)이 굳는 것을 막기 위해서다.
- 승격: 실행 결과 샘플을 사람이 확인하고 그 패턴의 정답 테스트 1건을 평가 세트에 넣은 뒤.
- 템플릿 테이블은 `agent` 스키마가 아닌 별도 스키마(예: `query_agent`)에 둔다. `run_query`의 `search_path`·허용 목록은 `agent` 뷰만이라 LLM이 템플릿 테이블을 조회하지 못한다. `u1_3`은 DB 안 스키마 생성 권한이 있다(`airflow` 스키마도 이렇게 만들었다).

무엇을 벡터화하나

벡터화하는 것은 SQL이 아니라 템플릿이 답하는 질문 문장이다. 값(모델명·사업자명·숫자)은 빈칸으로 바꾼 뒤 벡터화한다.

| 컬럼 | 예 |
| --- | --- |
| `question` | `H100 AWS 3년 약정 가격 얼마야` |
| `question_masked` | `{model} {provider} {months}개월 약정 가격` |
| `embedding` | `question_masked`의 임베딩 벡터 |
| `sql_template` | `... WHERE model_name = :model AND provider_name = :provider AND commitment_months = :months` |
| `views` | `["agent.offer_latest"]` (스키마 노드가 코드로 추출) |
| `key_conditions` | `{"contract_type": "commitment", "currency": "USD", "filters": ["model", "provider"]}` |
| `sql_hash` | `sql_template`의 pglast fingerprint(값과 무관) + `key_conditions`. 유일키, `ON CONFLICT DO NOTHING`. fingerprint는 `'spot'` 같은 상수도 지워 조건을 붙인다 |
| `status` | `pending` → `approved` |

검색 순서

1. 새 질문의 값을 빈칸으로 바꾼다. 모델명·사업자명은 `gpu_model`·`provider` 테이블 목록으로, 국가(이름·ISO 코드), 리전 코드, 기간("3년", "일주일"), GPU 수는 패턴으로 코드가 바꾼다.
2. 임베딩해서 approved 템플릿과 거리를 잰다.
3. `key_conditions`(계약 유형·통화·거른 조건 종류)가 같은 템플릿 중 유사도 기준값을 넘는 것만 "맞음"으로 본다(조건은 SQL에서 먼저 거른다). 질문 쪽 조건은 라우터가 구조화 출력으로 뽑은 `context`를 쓴다. "온디맨드 가격"과 "스팟 가격"은 문장이 거의 같아 벡터만으로는 구분되지 않기 때문이다.
4. 없으면 "맞는 템플릿 없음" → 스키마 노드가 LLM으로 뷰를 고르는 경로.

- 값을 빼고 벡터화하는 이유: 템플릿이 재사용하는 것은 질문의 모양이다. 값이 섞이면 구조가 같은데 모델명만 다른 질문이 멀어지고, 모델명이 같다는 이유로 엉뚱한 템플릿이 가까워진다.
- 임베딩 모델 호출이 질문당 1번 는다(OpenAI 임베딩, `EMBEDDING_MODEL`). 미적중 뒤 저장할 때는 검색 때 벡터를 다시 쓴다.
- 임베딩은 MCP 서버가 한다. 도구가 질문만 받으면 되고, 개발 도구·Slack도 같은 도구로 검색한다. 같은 컨테이너의 자식 프로세스라 키를 나눠도 이득이 작다. 넘기는 키는 임베딩용 OpenAI 키뿐(LLM 모델·추적 키 없음).
- MCP 쪽 임베딩은 LangSmith 트리 밖이라 도구 결과로 토큰·시간을 받아 그래프가 집계한다.
- 벡터 차원은 고정하지 않고 `embedding_model`을 같이 저장해 같은 모델끼리만 검색한다. 모델을 바꾸면 `template_admin reembed`.
- 유사도 기준값은 0.85(`TEMPLATE_MIN_SIMILARITY`). 집계 종류(최저·평균·범위)는 조건에 넣지 않고 문장 유사도에 맡긴다. 실제로 "미국 H100 온디맨드 최저가" 템플릿에 "미국에서 B200 온디맨드 최저가 사업자"가 0.95로 맞았다.
- 승인은 `template_admin approve`(사람 확인) 또는 `approve-from-eval`(평가에서 정답과 맞은 문항의 템플릿).
- 템플릿이 수십 개 수준이면 pgvector 없이 파이썬 메모리에서 유사도를 계산해도 된다. 로컬 DB도 pgvector가 있다. 도구 인터페이스는 같아 그래프는 바뀌지 않는다.

## Streaming

| 차원 | 결정 |
| --- | --- |
| Transport | SSE. FE는 `fetch` + `ReadableStream`으로 받는다(EventSource는 GET만 돼 질문 본문을 못 보냄) |
| Content | `type`으로 구분: `start`(thread_id·stream_id), `step`(질문 이해·템플릿 찾기·뷰 고르기·SQL 만들기·SQL 검사·조회·결과 검토·답변 쓰기), `template`(맞은 템플릿), `sql`, `result`(표), `token`, `metadata`(경로·적용 기준·SQL 조건·행 수·잘림·출처·수집 시각), `done`, `error` |
| Lifecycle | 첫 이벤트 `start`로 대화 ID를 먼저 준다(중간에 끊겨도 FE가 ID를 가짐). 긴 단계는 `step` 이벤트와 heartbeat(`: keepalive`). 끝은 `done`. 사용자가 떠나면 LLM 호출은 바로 취소, DB 쿼리는 `statement_timeout`에 맡긴다 |

- 요청 검증 실패는 HTTP 400/422로, 스트림이 시작된 뒤의 실패는 `error` 이벤트로 보낸다.
- nginx: 응답 헤더 `X-Accel-Buffering: no`, FE nginx `/query/` location에 `proxy_buffering off`, `proxy_http_version 1.1`, `proxy_set_header Connection ""`, `proxy_read_timeout` 상향(기본 60초). Ingress도 버퍼링·타임아웃 확인. FE 레포는 직접 고친다.
- 그래프 내부의 `astream`은 단일 프로세스 안의 이벤트이고, 이를 SSE 이벤트로 바꾸는 것은 FastAPI가 맡는다.
- 요청은 Pydantic(`Message`)으로 검증하고, 이벤트는 `type`이 있는 dict로 보낸다. 새 type이 추가돼도 FE가 깨지지 않게 모르는 type은 무시한다.
- 구현: `query-agent/app/main.py`(`POST /v1/messages`), 이벤트 표는 `query-agent/README.md`. `metadata`는 경로(route·템플릿/생성 path)·적용 기준(notes)·SQL에서 코드로 뽑은 조건(`conditions`)·행 수·잘림과 출처(`sources`)·수집 시각 범위(`collected_at`)를 준다. 출처는 LLM이 아니라 코드가 붙인다(답변 뒤 `sources` 노드라 첫 토큰을 늦추지 않음): 결과에 사업자·모델·국가·계약 유형 열(별칭 포함)이 있으면 그 값, 없으면 라우터 조건으로 `lookup_sources`를 부른다. 현재 가격표(listed·fresh) 기준이라 `offer_latest`·`commitment_discount`만 쓴 답에만 붙이고, 이력·사라진 오퍼 질문과 0건 집계에는 붙이지 않는다. 시각은 UTC.
- 로컬 측정: `start` 0.04초, 템플릿 미적중 질문의 첫 토큰 14초·완료 15초.
- 배포: `query-agent/Dockerfile`, `query-agent/k8s/query-agent.yaml`, `.github/workflows/query-agent-deploy.yml`. 워커 1개, Pod 1개. 컨테이너 메모리는 앱과 MCP 자식 합쳐 약 210Mi.

## 화면

연결(2026-11-30 운영 반영 FE #75·#76, 2026-12-02 FE #112로 변경)

- FE nginx가 `/query/*`를 query-agent Service로 넘긴다(`deploy/nginx/default.conf.template`). SSE라 버퍼링·캐시를 끄고 앱의 `X-Accel-Buffering: no`를 앞단 Ingress까지 넘긴다(`proxy_pass_header`). 읽기 120초(앱이 15초마다 keepalive).
- 인증은 FE Ingress(IP 허용 목록 + 팀 Basic Auth).
- 화면은 새로 만들지 않고 기존 가격 Copilot 패널에 붙였다. 패널 질문은 모두 query-agent로 간다. FE가 Vue 앱(`web/`)으로 옮겨진 뒤(2026-12-03) 패널은 `web/src/components/copilot/CopilotPanel.vue`(`#/agent` 화면)이고 상태는 `web/src/stores/copilot.js`, 머리글의 미니 패널은 `web/src/components/AgentLauncher.vue`다. 기존 사이트(`index-erd.html`)는 배포에서 `/legacy/`로 남아 있다.
- 처음(#76)엔 BE 규칙 기반 조회(`/api/v1/agent-messages`)를 먼저 하고 BE가 범위 밖이라 되묻는 질문만 넘겼다. BE는 온디맨드·USD·모델 하나만 답해 범위 안 질문도 "가격 미확보"처럼 답하는 경우가 있었고, BE 대조 검사([평가](query-agent-evaluation.md) "BE 대조 검사")에서 같은 질문의 답이 같아 #112에서 넘김을 없앴다.
- BE `agent-messages`와 spring-analysis `askPrice`는 지우지 않았다(BE 팀 코드). 패널이 부르지 않을 뿐이다.
- 대화는 query-agent `thread_id` 하나로 기억한다. '새 대화'를 누르면 버린다.
- query-agent가 실패하면 패널이 오류 문구를 보여 준다. BE로 대신 답하는 폴백은 두지 않았다(필요해지면 추가).
- 코드: FE `web/src/lib/query-agent.js`(SSE·마크다운·출처), `web/src/lib/query-result-chart.js`(답 아래 그래프), `web/src/stores/copilot.js`(패널 상태). 기존 사이트에서는 `query-agent-client.js`, `spring-copilot.js`였다.
- 출처·수집 시각은 코드가 붙이고(`metadata.sources`·`collected_at`) 패널이 답 아래에 보여 준다. 출처는 사업자당 한 줄, 공식 가격 페이지 링크다(12-03. 전에는 수집 API 주소를 그대로 보여 줘 AWS처럼 리전마다 주소가 다른 사업자는 여러 줄이 됐고, 눌러도 쓸모가 없었다). `metadata.notes`(적용 기준)는 SQL 생성 LLM이 쓰며 패널에는 아직 표시하지 않는다(답변 끝 "기준: …" 문장으로 대신).
- Slack(나중): query-agent 안에 Socket Mode 봇을 두고 같은 그래프를 부른다. Ingress 변경 없음. 스레드 ID를 대화 ID로 쓴다.

## 관측과 평가

관측

- LangSmith 추적. 환경변수 이름은 cost-agent와 같고(`LANGSMITH_API_KEY`가 있으면 켜짐, 프로젝트 `gpuau-query-agent`), 가림은 하지 않는다. 민감 입력은 그래프 전에 막고 나머지는 공개 가격 질문이라, 가리면 질문·SQL을 추적에서 볼 수 없어 디버깅·평가에 못 쓴다. LangGraph 자동 추적 + OpenAI 클라이언트 `wrap_openai`. MCP 자식 프로세스에는 DB 설정과 임베딩 설정만 넘긴다(LLM 모델·추적 키 없음).
- 추적 metadata: 지금은 `thread_id`, `stream_id`. 경로(템플릿/생성/거절)·`template_id`·`prompt_version`·모델·재시도 횟수는 예정.
- stdout 구조화 로그: 대화 ID·경로(route)·걸린 시간. 차단 질문은 원문 없이 차단 사실만. 질문·SQL은 LangSmith 추적에서 본다.

평가

- Dataset: 질문, 정답 경로(SQL/되묻기/거절. 도구는 보류), 정답 SQL, 기대 결과.
- Evaluator: 결과 비교(정답 SQL 결과와 행 일치), 규칙(검증 통과, `contract_type` 규칙), LLM 심사(답변 문장 품질).
- 지표: 경로별 성공률, 재시도 횟수, 경로별 토큰·지연.
- 루프: 운영 trace에서 실패·오답 선정 → dataset 추가 → 프롬프트·모델 버전별 실험 비교 → 배포. 템플릿 승격 기준(정답 테스트 1건)과 같은 dataset을 쓴다.
- 수업 평가 기준(전달받은 내용): 챗봇 아키텍처 패턴과 세션/폴백 처리를 어디까지 고민했는지.

## 비용과 지연

- 질문 하나에 LLM 호출: 템플릿이 맞으면 4회(라우터, SQL 생성, 결과 검토, 답변), 안 맞으면 5회(+스키마 선택)와 답변 뒤 백그라운드 템플릿 생성 1회. 여기에 임베딩 1회와 재시도. 템플릿이 맞으면 스키마 선택과 템플릿 생성을 건너뛴다. 결과 검토는 적중 턴도 한다(12-03, 미달이면 템플릿을 버리고 다시 만듦. [코드 흐름](query-agent-code-flow.md) "의미 검증"). `SQL_REVIEW=off`면 검토를 하지 않는다. 경로별 토큰·지연을 재서 템플릿 효과를 수치로 본다.
- 고정 부분을 프롬프트 앞에 둬 프롬프트 캐싱을 받는다. 캐싱되는 건 공통 지시문과 스키마 노드의 전체 뷰 목록이다. SQL 생성에 넣는 뷰 설명은 질문마다 조합이 달라 캐싱되지 않는다.
- 모델 설정은 세 개다. 라우터·스키마 선택은 `ROUTER_MODEL`, SQL 생성·답변·템플릿 생성은 `OPENAI_MODEL`, 결과 검토는 `REVIEW_MODEL`(없으면 `OPENAI_MODEL`. SQL을 만든 모델과 다르게 둬 자기 SQL을 봐주지 않게 함)(`llm.py`). 사고 예산은 따로 두지 않는다.
- 노드에는 필요한 State만 넘긴다. 대화 이력이 매번 누적되지 않게 최근 턴만 잘라 넣는다.

## 검토하며 따져 본 것

| 질문 | 결론 |
| --- | --- |
| BE API로 조회할까, DB를 직접 볼까 | 지금은 SQL만(전용 도구 보류, Q1). 넣으면 BE에 있는 질문은 BE API, 없는 질문은 SQL. BE를 고칠 수 있어도 임의 SQL을 Spring으로 보내지 않는다(검증·재생성은 Python에 있어야 함) |
| 템플릿 검색은 RAG인가 | 넓게는 그렇다. 질문-SQL 예시를 검색해 SQL 생성 프롬프트에 붙이는 RAG(동적 few-shot)다. 문서 RAG와 달리 답의 근거는 검색 결과가 아니라 DB 조회 결과이고, 붙이는 것은 내용이 아니라 SQL 짜는 방법이다. 청킹은 없고 벡터 + `key_conditions` 필터 + 유사도 기준값으로 고른다. 가격 데이터 자체는 RAG가 아니라 Text-to-SQL로 조회한다 |
| 에이전트가 DB를 직접 보나 | 아니다. LLM은 SQL 텍스트만, 실행은 `run_query`가 한다 |
| MCP 서버가 보안을 해결하나 | 아니다. 경계는 DB 역할과 `run_query` 검증이다 |
| 노드마다 Pod를 띄우나 | 아니다. 한 그래프의 노드다 |
| 에이전트를 Pod로 나누는 경우 | 확장 규모가 다르거나, 다른 팀이 배포하거나, 다른 서비스가 한 에이전트만 부를 때. 지금은 해당 없음 |
| cost-agent와 왜 다른가 | cost-agent는 BE API가 경계이고 도구가 에이전트 안에 있다. query-agent는 DB를 직접 조회해 검증 도구가 필요하고, 개발 도구와 공유하므로 MCP 서버를 둔다 |
| MCP·에이전트별 Pod는 요구 사항인가 | 둘 다 필수는 아니다. MCP는 도구를 다른 Host·에이전트로 넓힐 수 있게 넣었다. 에이전트별 Pod는 복잡도만 늘어 한 Pod로 두고, 필요해지면 나눈다 |
| A2A가 필요한가 | 아니다. 에이전트끼리 협업이 필요해지면 HTTP API부터 |
| n8n이 필요한가 | 아니다. 정기 작업은 Airflow가 맡는다 |
| Dynamic Planning(복합 질문 분해) | 1차 범위 밖. 2차 후보 |
| 세션을 DB에 저장해야 하나 | 아직 아니다. 로그인 없음·Pod 1개라 메모리로 충분. 조건이 생기면 `AsyncPostgresSaver` |

## 남은 일

- 코드 점검(2026-12-01)에서 나온 문제와 우선순위(P0~P3): [query-agent-code-flow.md](query-agent-code-flow.md) "점검에서 나온 문제"·"의미 검증"
- 물어보새(우아한형제들) 비교와 수용 순서: [query-agent-askbird-review.md](query-agent-askbird-review.md)
- 나중에 운영 요청: 읽기 전용 역할
- 데이터가 쌓이면 `price_history`·`agent_internal.offer_listing` 인덱스 검토(#26)
- 템플릿 승인 운영 검토: `pending`이 쌓이면 Slack 알림, 평가를 통과한 것만 자동 승인(`approve-from-eval`을 운영 DB에 쓰는 방법). 지금은 사람이 `template_admin`으로 본다
- BE 요청: `/api/v1/market/summaries`에 국가 단위 비교(`comparisonType=SAME_COUNTRY`) 추가, Oracle(국가 없음) 처리
- 체감 지연(15~25초) 줄이기: 템플릿 의도 키, 결과가 많을 때 답변 단계 단축(트러블슈팅 "배포·운영")
- 웹 검색 넣을지 결정(넣으면 2C 전환 조건 검토)
- Slack 앱 생성 권한(나중)
