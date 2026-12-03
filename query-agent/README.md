# query-agent

GPU 가격 질문을 SQL로 바꿔 답하는 챗봇. 설계는 [docs/query-agent-architecture.md](../docs/query-agent-architecture.md), 평가는 [docs/query-agent-evaluation.md](../docs/query-agent-evaluation.md).

## 디렉터리 구조

```text
query-agent/
├── app/
│   ├── main.py · agent.py · cli.py # FastAPI(SSE) API, 질문 한 턴 실행, 개발용 CLI
│   ├── graph.py · prompts.py · llm.py   # LangGraph 질문 처리 그래프, 노드별 지시문, OpenAI 호출
│   ├── mcp_server.py · tools.py    # MCP 서버(stdio)와 그래프가 부르는 통로
│   ├── sqlguard.py · sqlfacts.py   # SQL 검증, SQL에서 적용 조건 추출
│   ├── templates.py · template_admin.py   # 쿼리 템플릿(임베딩 검색·저장), 승인 관리
│   ├── db.py · schema_doc.py       # 읽기 전용 조회, LLM용 스키마 설명서
│   ├── sensitive.py · sessions.py  # 민감 입력 차단, 대화 30분 유지
│   ├── evaluate.py · eval_review.py · eval_diff.py · eval_langsmith.py   # 평가·회귀 시험·비교
│   └── config.py · errors.py · tracing.py
├── sql/query_agent.sql             # 템플릿 스키마
├── eval/questions.yaml             # 평가 문항
├── scripts/mcp-eks.sh              # EKS Pod 안 읽기 전용 MCP 서버 연결
├── tests/                          # pytest
├── k8s/query-agent.yaml · Dockerfile · pyproject.toml · uv.lock
```

로컬에서 cost-agent와 함께 띄울 때는 포트가 겹치지 않게 `--port 8001`처럼 다른 포트를 쓴다.

## 실행

```bash
cp .env.example .env    # OPENAI_API_KEY, OPENAI_MODEL, EMBEDDING_MODEL(비우면 템플릿 검색·저장 끔), QUERY_DATABASE_URL
uv sync --extra dev
uv run python -m app.template_admin init          # 템플릿 테이블(처음 한 번)
uv run uvicorn app.main:create_app --factory --port 8000
uv run python -m app.cli "미국 H100 온디맨드 최저가" "B200은?"   # 서버 없이 대화
uv run --extra dev python -m app.evaluate         # 평가(코드 비교는 EMBEDDING_MODEL= 로 템플릿 끄고, 결과 검토 끄기는 SQL_REVIEW=off)
uv run python -m app.eval_review                  # 결과 검토 회귀 시험(틀린 SQL은 잡고 맞는 SQL은 통과시키는지)
uv run pytest -q
```

셸에 `OPENAI_API_KEY`가 이미 있으면 `.env`보다 우선한다(배포 Secret 우선). 로컬에서 `.env` 키를 쓰려면 `env -u OPENAI_API_KEY`를 붙인다.

### 평가 기록(LangSmith 실험)

LangSmith 키가 있으면 평가가 LangSmith 실험(Experiment)으로 기록된다. `eval/questions.yaml`이 원본이고, 실행할 때 데이터셋 `query-agent-eval`을 yaml에 맞춘다(멘토 예시 질문은 split `mentor`). 문항마다 점수(pass·경로·SQL·답변·뷰·출처)와 그 실행 추적이 붙어, 화면에서 틀린 문항의 프롬프트·SQL로 바로 간다. 결과 파일(eval/results)도 그대로 남는다.

```bash
uv run python -m app.evaluate --label "P2 전"
uv run python -m app.evaluate --only q02,q08 --local
uv run python -m app.eval_diff 20261203-101500 20261203-113000
REVIEW_MODEL=gpt-6.2-sol uv run python -m app.eval_review   # 검토 모델·지시문을 바꿀 때
```

- `--label`은 실험 이름 앞부분, `--local`은 LangSmith에 기록하지 않는다. `eval_diff`는 두 실행(eval/results의 id)에서 문항별로 바뀐 것을 보여 준다. `eval_review`는 SQL을 고정해 넣고 결과 검토만 실제 LLM으로 돌린다(평가셋에는 SQL이 명백히 틀리는 문항이 거의 없어 검토 효과를 따로 잰다).
- 화면: LangSmith → Datasets & Experiments → `query-agent-eval` → Experiments. 실험 두 개를 골라 Compare.
- 지금 가격 대상이 0개인 DB(48시간 지난 덤프)면 평가가 시작하지 않는다. 비교할 두 실행은 같은 덤프로 만료 전에 돌린다.
- 지표 뜻은 [평가 문서](../docs/query-agent-evaluation.md) "계측", 시험 종류와 비교 규칙은 [테스트 절차](../docs/query-agent-eval-process.md).

### 로컬 테스트 DB

테스트·평가는 로컬 DB(`QUERY_DATABASE_URL`)를 그대로 읽는다. 지금 가격 조건(`is_fresh`, 48시간 안에 확인)이 있어 덤프가 이틀 넘게 지나면 지금 가격을 쓰는 테스트 3개가 0건으로 실패한다. 그때는 RDS 덤프를 새로 받아 새 DB에 복원한다(RDS는 읽기만).

```bash
D=gpu_erd_rds_$(date +%Y%m%d)
KUBECONFIG=~/.kube/u1-3.yaml kubectl -n u1-3 exec deploy/airflow-scheduler -c scheduler -- \
  sh -c 'pg_dump "$DATABASE_URL" -n public -Fc --no-owner --no-privileges' > ~/Desktop/$D.dump
docker exec gpuau-ai-db createdb -U postgres $D
docker cp ~/Desktop/$D.dump gpuau-ai-db:/tmp/$D.dump
docker exec gpuau-ai-db pg_restore -U postgres -d $D --no-owner --no-privileges /tmp/$D.dump
U=postgresql://postgres:postgres@127.0.0.1:5435/$D
QUERY_DATABASE_URL=$U uv run python -m app.template_admin views && QUERY_DATABASE_URL=$U uv run python -m app.template_admin init
```

복원 오류 "schema public already exists" 1건은 무시한다. `QUERY_DATABASE_URL`은 export하지 않는다(셸에 남으면 `.env`를 가린다). 그다음 `.env`의 `QUERY_DATABASE_URL`을 새 DB로 바꾼다. 갓 복원한 DB는 통계(ANALYZE)가 돌기 전이라 첫 실행에서 이력 조회가 테스트 제한(1초)을 넘길 수 있다. 다시 돌리면 된다.

## API

`POST /v1/messages` `{"message": "질문", "thread_id": "이전 start의 thread_id(선택)"}` → `text/event-stream`

| type | 내용 |
| --- | --- |
| `start` | `thread_id`(다음 질문에 보냄), `stream_id`, `new_thread`, `expired`(보낸 대화가 만료돼 새로 시작) |
| `step` | `node`, `label`(질문 이해 → 템플릿 찾기 → 뷰 고르기 → SQL 만들기 → SQL 검사 → 조회 → 결과 검토 → 답변 쓰기). SQL을 다시 만들면 `node: retry`(SQL 다시 만들기) |
| `template` | 맞은 템플릿 `id`, `similarity` |
| `sql` | 실행한 SQL |
| `result` | `columns`, `rows`(최대 100), `row_count`, `truncated` |
| `token` | 답변 조각 `text` |
| `metadata` | `route`(sql·clarify·reject·blocked), `path`(template·generated), `notes`(SQL 생성 LLM이 쓴 기준), `conditions`(SQL에서 코드로 뽑은 적용 조건·주의·데이터에 없는 값), `row_count`, `truncated`, `sources`(사업자당 한 줄, 최대 20. 필드는 아래), `collected_at`(`min`·`max`, UTC), `sources_truncated`. 현재 가격표 뷰만 쓴 답에만 붙는다(이력·사라진 오퍼·공개 상태·0건·되묻기·거절이면 빈 목록과 null) |
| `done` | `route`, `answer`(전체 답변. 되묻기·거절은 token 없이 여기만) |
| `error` | `code`, `message`(사용자 문구) |

- `metadata.sources` 한 줄: `provider`, `url`(공식 가격 페이지. 모르는 사업자는 수집 주소), `source_type`(`official_page`, 수집 주소를 쓴 줄은 수집 종류), `collected_via`(수집 종류 목록), `api_urls`(실제 수집 주소), `collected_from`·`collected_to`, `offers`.
- 모르는 type은 무시한다. 15초마다 `: keepalive` 주석이 온다.
- 요청 검증 실패는 HTTP 422 `{isSuccess, code, message}`(BE와 같은 모양).
- 대화는 서버 메모리에 30분. 재시작·만료되면 `start.expired = true`로 새 대화가 된다.
- 민감 입력(원가·마진 등)은 대화를 만들지 않고 바로 `done`(route `blocked`). 이때 `start.thread_id`는 보낸 대화가 살아 있을 때만 그 값, 아니면 `null`.
- `GET /health`: MCP 자식 프로세스까지 확인. 죽으면 503(k8s가 Pod를 다시 띄움).
- FE nginx `/query/` → 이 서비스: `proxy_buffering off`, `proxy_http_version 1.1`, `proxy_set_header Connection ""`, `proxy_read_timeout` 120초 이상.

## 배포

`main`에 `query-agent/` 또는 스키마 설명서가 바뀌어 올라가면 `.github/workflows/query-agent-deploy.yml`이 이미지(`teams/u1-3/app:query-agent-<sha>`)를 만들어 EKS `u1-3`에 적용한다.

`kubectl` 명령은 `KUBECONFIG=~/.kube/u1-3.yaml`로 실행한다(기본 kubeconfig는 토큰이 만료돼 Unauthorized).

처음 한 번:

1. Secret: `rds-credentials`(DB)·`cost-agent-openai`(LLM·임베딩)는 있는 것을 쓴다. `query-agent-langsmith`(선택, 없으면 추적만 꺼짐)는 배포 전에 개인 kubeconfig로 만든다(배포 뒤에 만들면 `kubectl -n u1-3 rollout restart deployment/query-agent`):
   ```bash
   read -rs LANGSMITH_API_KEY   # 키를 붙여 넣는다(화면·셸 기록에 남지 않음)
   KUBECONFIG=~/.kube/u1-3.yaml kubectl -n u1-3 create secret generic query-agent-langsmith \
     --from-literal=LANGSMITH_API_KEY="$LANGSMITH_API_KEY"
   unset LANGSMITH_API_KEY      # 남아 있으면 로컬 실행 때 .env를 가린다
   ```
2. 배포한다. `/health`는 MCP 자식만 보므로 뷰가 없어도 Pod는 뜬다(FE를 붙이기 전에 3·4를 마친다).
3. RDS에 agent 뷰를 만든다(사설 RDS라 Pod 안에서). 한 트랜잭션으로 지우고 다시 만들어 적용 중에도 뷰가 비지 않는다.
   `kubectl exec -n u1-3 deploy/query-agent -- python -m app.template_admin views`
   뷰 정의(`collector/src/gpu_collector/sql/agent_views.sql`)를 바꿨을 때도 배포 뒤 같은 명령을 다시 친다.
4. 템플릿 테이블: `kubectl exec -n u1-3 deploy/query-agent -- python -m app.template_admin init`. 없어도 템플릿 없이 답한다.

로컬 이미지 확인:

```bash
docker buildx build --load --build-context schema=collector/src/gpu_collector/sql -t query-agent:dev query-agent   # 저장소 루트에서
docker run --rm -p 8000:8000 -e OPENAI_API_KEY -e OPENAI_MODEL -e EMBEDDING_MODEL \
  -e QUERY_DATABASE_URL=postgresql://postgres:postgres@host.docker.internal:5435/gpu_erd_rds_20261201 query-agent:dev
```

되돌리기: 앱은 `kubectl -n u1-3 rollout undo deployment/query-agent`. DB는 새로 만든 스키마만 지우면 된다(`DROP SCHEMA agent, agent_internal, query_agent CASCADE`, public·airflow는 그대로).

템플릿 운영: 새로 만든 SQL로 답하면 템플릿이 `query_agent.sql_template`에 `pending`으로 쌓인다(결과 검토 미달로 주의가 붙은 턴은 저장하지 않음). 검색은 `approved`만 쓰므로 사람이 보고 승인한다(바로 반영, 재시작 불필요). 알림·자동 승인은 아직 없다.

```bash
kubectl exec -n u1-3 deploy/query-agent -- python -m app.template_admin list --status pending
kubectl exec -n u1-3 deploy/query-agent -- python -m app.template_admin show 3
kubectl exec -n u1-3 deploy/query-agent -- python -m app.template_admin approve 3   # reject도 같은 형식
```

개발 도구(MCP Inspector·Claude Code)는 Pod 안에 읽기 전용 MCP 서버를 하나 더 띄워 붙는다: `npx @modelcontextprotocol/inspector "$PWD/query-agent/scripts/mcp-eks.sh"`(저장소 루트에서. 절대 경로여야 한다 — Inspector 2.x는 다른 폴더에서 띄워 상대 경로면 ENOENT). 스크립트는 `kubectl exec -i -n u1-3 deploy/query-agent -- python -m app.mcp_server --readonly`를 감싼 것이다(Inspector에 직접 주면 `--`가 사라져 실패). 로컬은 `npx @modelcontextprotocol/inspector .venv/bin/python -m app.mcp_server --readonly`. 템플릿 승인도 같은 방식(`python -m app.template_admin list|approve`).
