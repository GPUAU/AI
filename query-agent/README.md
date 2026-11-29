# query-agent

GPU 가격 질문을 SQL로 바꿔 답하는 챗봇. 설계는 [docs/query-agent-architecture.md](../docs/query-agent-architecture.md), 평가는 [docs/query-agent-evaluation.md](../docs/query-agent-evaluation.md).

## 실행

```bash
cp .env.example .env    # OPENAI_API_KEY, OPENAI_MODEL, EMBEDDING_MODEL, QUERY_DATABASE_URL
uv sync --extra dev
uv run python -m app.template_admin init          # 템플릿 테이블(처음 한 번)
uv run uvicorn app.main:create_app --factory --port 8000
uv run python -m app.cli "미국 H100 온디맨드 최저가" "B200은?"   # 서버 없이 대화
uv run --extra dev python -m app.evaluate         # 평가
uv run pytest -q
```

셸에 `OPENAI_API_KEY`가 이미 있으면 `.env`보다 우선한다(배포 Secret 우선). 로컬에서 `.env` 키를 쓰려면 `env -u OPENAI_API_KEY`를 붙인다.

## API

`POST /v1/messages` `{"message": "질문", "thread_id": "이전 start의 thread_id(선택)"}` → `text/event-stream`

| type | 내용 |
| --- | --- |
| `start` | `thread_id`(다음 질문에 보냄), `stream_id`, `new_thread`, `expired`(보낸 대화가 만료돼 새로 시작) |
| `step` | `node`, `label`(질문 이해 → 템플릿 찾기 → 뷰 고르기 → SQL 만들기 → SQL 검사 → 조회 → 답변 쓰기) |
| `template` | 맞은 템플릿 `id`, `similarity` |
| `sql` | 실행한 SQL |
| `result` | `columns`, `rows`(최대 100), `row_count`, `truncated` |
| `token` | 답변 조각 `text` |
| `metadata` | `route`(sql·clarify·reject·blocked), `path`(template·generated), `notes`(적용 기준), `row_count`, `truncated` |
| `done` | `route`, `answer`(전체 답변. 되묻기·거절은 token 없이 여기만) |
| `error` | `code`, `message`(사용자 문구) |

- 모르는 type은 무시한다. 15초마다 `: keepalive` 주석이 온다.
- 요청 검증 실패는 HTTP 422 `{isSuccess, code, message}`(BE와 같은 모양).
- 대화는 서버 메모리에 30분. 재시작·만료되면 `start.expired = true`로 새 대화가 된다.
- 민감 입력(원가·마진 등)은 대화를 만들지 않고 바로 `done`(route `blocked`). 이때 `start.thread_id`는 보낸 대화가 살아 있을 때만 그 값, 아니면 `null`.
- `GET /health`: MCP 자식 프로세스까지 확인. 죽으면 503(k8s가 Pod를 다시 띄움).
- FE nginx `/query/` → 이 서비스: `proxy_buffering off`, `proxy_http_version 1.1`, `proxy_set_header Connection ""`, `proxy_read_timeout` 120초 이상.
