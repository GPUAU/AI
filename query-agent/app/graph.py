"""질문 처리 그래프 (LangGraph).

라우터 → 템플릿 검색 → 스키마 → (템플릿 생성) → SQL 생성 → 검증 → 실행 → 답변.
어느 노드가 어떤 도구를 부를지는 엣지가 정한다(LLM이 도구를 고르지 않는다). 재시도·되돌아가기는 코드가 통제한다.
민감 입력 검사는 그래프 밖(agent.py)에서 LLM·추적 전에 한다.
"""

from __future__ import annotations

import json
from typing import Literal, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from . import prompts as P
from .llm import LLM, record_tokens
from .sqlguard import views_in
from .tools import Catalog, MCPTools

MAX_ATTEMPTS = 3  # SQL 생성~실행 실패 허용 횟수
HISTORY = 6  # 라우터에 넘기는 최근 메시지 수
ROWS_FOR_ANSWER = 50

TIMEOUT_ANSWER = "조회 시간이 초과됐습니다. 모델·사업자·국가·기간 같은 조건을 좁혀 다시 물어봐 주세요."
GIVE_UP_ANSWER = "이 질문은 조회 SQL을 만들지 못했습니다. 조건을 바꾸거나 더 구체적으로 물어봐 주세요."
DB_DOWN_ANSWER = "가격 데이터베이스에 연결하지 못했습니다. 잠시 후 다시 물어봐 주세요."


class QState(TypedDict, total=False):
    input: str  # 이번 사용자 입력(원문)
    messages: list[dict]  # 대화. 다음 턴으로 넘어간다
    context: dict  # 누적 조건. 다음 턴으로 넘어간다
    question: str  # context와 합쳐 다시 쓴 질문
    route: str  # sql | clarify | reject
    template: dict | None  # {"sql": 템플릿, "source": "search" | "generated", "id"?, "similarity"?}
    selected_views: list[str]
    schema_retry: bool  # 뷰 누락으로 돌아왔는지(돌아오면 항상 LLM이 다시 고른다)
    sql: str | None
    notes: list[str]
    errors: list[str]  # 이번 턴의 검증·실행 오류(재생성 입력)
    last_error: str | None  # 방금 단계의 오류. 없으면 다음 단계로
    attempts: int
    result: dict | None
    provenance: dict | None  # 답변 근거의 출처 링크·수집 시각(lookup_sources)
    answer: str | None
    saved_template_id: int | None  # 이번 턴에 pending으로 저장한 템플릿


TURN_FIELDS = {"question": None, "route": None, "template": None, "selected_views": [], "schema_retry": False,
               "sql": None, "notes": [], "errors": [], "last_error": None, "attempts": 0, "saved_template_id": None, "result": None, "provenance": None, "answer": None}

# 결과 열 → 출처 조회 조건. 결과에 그 열이 있으면 결과 값을, 없으면 라우터가 뽑은 조건을 쓴다
SOURCE_COLUMNS = {"providers": (("provider_name", "provider"), "provider"),
                  "models": (("model_name", "model"), "model"),
                  "countries": (("country_code", "country"), "country"),
                  "contracts": (("contract_type", "contract"), "contract_type")}
CURRENT_VIEWS = {"offer_latest", "commitment_discount"}  # 출처 조회가 현재 가격표 기준이라 이 뷰만 쓴 답에만 붙인다


def source_filters(result: dict, context: dict | None) -> dict:
    context, out = context or {}, {}
    for key, (columns, ctx_key) in SOURCE_COLUMNS.items():
        column = next((c for c in columns if c in result["columns"]), None)
        if column:
            i = result["columns"].index(column)
            values = sorted({str(row[i]) for row in result["rows"] if row[i] is not None})
            if values:
                out[key] = values
        elif context.get(ctx_key):
            out[key] = [str(context[ctx_key])]
    return out


def has_data(result: dict) -> bool:
    """0건 집계(count 0, 나머지 NULL)는 근거가 없다."""
    return any(v not in (None, 0) for row in result["rows"] for v in row)


def build_graph(checkpointer, llm: LLM, tools: MCPTools, catalog: Catalog):
    async def start_turn(state: QState) -> dict:
        messages = [*state.get("messages", []), {"role": "user", "content": state["input"]}]
        return {**TURN_FIELDS, "messages": messages}

    async def router(state: QState) -> dict:
        recent = state["messages"][-HISTORY:]
        history = "\n".join(f"{m['role']}: {m['content'] if i == len(recent) - 1 else m['content'][:300]}"
                            for i, m in enumerate(recent))  # 지난 턴만 줄이고 이번 질문은 그대로
        user = (f"이전 조건: {json.dumps(state.get('context') or {}, ensure_ascii=False)}\n"
                f"대화(마지막이 이번 질문):\n{history}")
        out = await llm.json("router", P.ROUTER_SYSTEM, user, P.ROUTER_SCHEMA)
        update = {"route": out["route"], "question": out["question"], "context": out["context"]}
        if out["route"] != "sql":
            update["answer"] = out["reply"] or GIVE_UP_ANSWER
        return update

    async def template_search(state: QState) -> dict:
        if "search_templates" not in tools.names:
            return {"template": None}
        found = await tools.call("search_templates", {"question": state["question"], "context": state["context"]})
        if found.get("embedding"):  # MCP 쪽 임베딩은 LangSmith 트리 밖이라 결과로 받아 집계한다
            record_tokens("embedding", found["embedding"]["tokens"])
        hit = found.get("template")
        if not hit:
            return {"template": None}
        return {"template": {"sql": hit["sql_template"], "source": "search", "id": hit["id"],
                             "similarity": hit["similarity"]}}

    async def schema(state: QState) -> dict:
        template = state.get("template")
        if template and template["source"] == "search" and not state.get("schema_retry"):
            views = views_in(template["sql"])  # 템플릿이 쓰는 뷰를 코드로 뽑는다
            if views:
                return {"selected_views": sorted(views)}
        errors = "\n".join(state.get("errors", [])[-2:])
        user = f"뷰 목록:\n{catalog.get('뷰 목록')}\n\n질문: {state['question']}" + (f"\n\n이전 시도 오류:\n{errors}" if errors else "")
        try:
            views = (await llm.json("schema", P.SCHEMA_SYSTEM, user, P.SCHEMA_SCHEMA))["views"]
        except (KeyError, ValueError):
            views = []
        update = {"selected_views": sorted(set(views)) or list(P.VIEW_NAMES)}  # 비었거나 깨지면 전부(A안)
        if state.get("schema_retry"):
            update["template"] = None  # 뷰가 바뀌었으니 뼈대도 다시 만든다
        return update

    def view_docs(state: QState) -> str:
        return f"{catalog.get('공통 규칙')}\n\n{catalog.views(state['selected_views'])}"

    async def make_template(state: QState) -> dict:
        user = f"{view_docs(state)}\n\n{catalog.get('예시')}\n\n질문: {state['question']}"
        out = await llm.json("template", P.TEMPLATE_SYSTEM, user, P.TEMPLATE_SCHEMA)
        return {"template": {"sql": out["template_sql"], "source": "generated"}}

    async def make_sql(state: QState) -> dict:
        parts = [view_docs(state), catalog.get("예시"),
                 f"질문: {state['question']}",
                 f"조건: {json.dumps(state.get('context') or {}, ensure_ascii=False)}"]
        if state.get("template"):
            parts.append(f"템플릿:\n{state['template']['sql']}")
        if state.get("errors"):
            parts.append(f"이전 SQL:\n{state.get('sql')}\n\n이전 시도 오류:\n" + "\n".join(state["errors"][-2:]))
        out = await llm.json("sql", P.SQL_SYSTEM, "\n\n".join(p for p in parts if p), P.SQL_SCHEMA)
        return {"sql": out["sql"], "notes": out["notes"]}

    def failed(state: QState, message: str, *, retry_schema: bool) -> dict:
        return {"errors": [*state.get("errors", []), message], "last_error": message,
                "attempts": state.get("attempts", 0) + 1, "schema_retry": retry_schema}

    async def validate(state: QState) -> dict:
        verdict = await tools.call("validate_sql", {"sql": state["sql"]})
        if "error" in verdict:  # 도구 자체 오류
            return failed(state, f"검증 도구 오류: {verdict['error'].get('message')}", retry_schema=False)
        if not verdict["ok"]:
            # 공개 뷰가 아닌 테이블을 지어냈으면 필요한 뷰를 못 받은 것일 수 있어 스키마부터
            return failed(state, f"검증 실패({verdict['reason']}): {verdict['message']}",
                          retry_schema=verdict["reason"] == "table_not_allowed")
        unselected = views_in(state["sql"]) - set(state["selected_views"])
        if unselected:  # 설명을 못 받은 뷰를 썼다 = 뷰 누락
            return failed(state, f"고르지 않은 뷰를 썼습니다: {', '.join(sorted(unselected))}", retry_schema=True)
        return {"last_error": None, "schema_retry": False}

    async def execute(state: QState) -> dict:
        r = await tools.call("run_query", {"sql": state["sql"]})
        if r["ok"]:
            return {"result": r, "last_error": None}
        kind = r["error"]["type"]
        if kind == "timeout":  # 재생성해도 같다. 조건을 좁혀 달라고 안내
            return {"answer": TIMEOUT_ANSWER, "last_error": None}
        if kind in ("unavailable", "tool_error"):  # DB·도구 장애는 SQL 문제가 아니다
            return {"answer": DB_DOWN_ANSWER, "last_error": None}
        return failed(state, f"실행 오류({kind}): {r['error']['message']}", retry_schema=kind == "schema")

    async def answer(state: QState) -> dict:
        r = state["result"]
        payload = {"columns": r["columns"], "rows": r["rows"][:ROWS_FOR_ANSWER], "row_count": r["row_count"],
                   "truncated": r["truncated"] or r["row_count"] > ROWS_FOR_ANSWER}
        user = (f"질문: {state['question']}\n기준(notes): {json.dumps(state.get('notes', []), ensure_ascii=False)}\n"
                f"조회 결과: {json.dumps(payload, ensure_ascii=False, default=str)}")
        if not hasattr(llm, "stream"):
            return {"answer": await llm.text("answer", P.ANSWER_SYSTEM, user)}
        write, parts = get_stream_writer(), []
        async for piece in llm.stream("answer", P.ANSWER_SYSTEM, user):
            parts.append(piece)
            write({"type": "token", "text": piece})  # FastAPI가 SSE token 이벤트로 보낸다
        return {"answer": "".join(parts).strip()}

    async def sources(state: QState) -> dict:
        """출처·수집 시각은 코드가 붙인다(LLM이 만들지 않음). 답변 뒤에 돌아 첫 토큰을 늦추지 않는다.
        현재 가격표 뷰만 쓴 답, 데이터가 있는 결과에만. 실패해도 답변은 그대로(best-effort)."""
        result = state.get("result")
        if (not result or not has_data(result) or "lookup_sources" not in tools.names
                or not views_in(state["sql"]) or not views_in(state["sql"]) <= CURRENT_VIEWS):
            return {}
        try:
            found = await tools.call("lookup_sources", source_filters(result, state.get("context")))
        except Exception:  # noqa: BLE001
            return {}
        if not found.get("ok"):
            return {}
        return {"provenance": {"sources": found["sources"], "collected_at": found["collected_at"],
                               "truncated": found["truncated"]}}

    async def save_template(state: QState) -> dict:
        """새로 만든 템플릿으로 답했으면 pending으로 저장한다(best-effort, 실패해도 답변은 그대로).
        재시도한 턴은 저장하지 않는다. SQL만 다시 만들면 뼈대는 처음 것이라 실행된 SQL과 어긋날 수 있다."""
        template = state.get("template")
        if (template and template["source"] == "generated" and state.get("result") and not state.get("attempts")
                and "save_template" in tools.names):
            try:
                saved = await tools.call("save_template", {
                    "question": state["question"], "context": state.get("context"),
                    "sql_template": template["sql"], "example_sql": state["sql"]})
                if saved.get("embedding"):
                    record_tokens("embedding", saved["embedding"]["tokens"])
                if saved.get("saved"):
                    return {"saved_template_id": saved["id"]}
            except Exception:  # noqa: BLE001
                pass
        return {}

    async def give_up(state: QState) -> dict:
        return {"answer": GIVE_UP_ANSWER}

    async def finish(state: QState) -> dict:
        # 쿼리 결과 원본은 대화 상태에 남기지 않는다
        messages = [*state["messages"], {"role": "assistant", "content": state.get("answer") or ""}]
        return {"messages": messages[-20:], "result": None, "provenance": None}

    def after_router(state: QState) -> Literal["template_search", "finish"]:
        return "template_search" if state["route"] == "sql" else "finish"

    def after_schema(state: QState) -> Literal["make_template", "make_sql"]:
        return "make_sql" if state.get("template") else "make_template"

    def retry_target(state: QState) -> str | None:
        """방금 단계가 실패했으면 돌아갈 곳. 성공이면 None."""
        if not state.get("last_error"):
            return None
        if state.get("attempts", 0) >= MAX_ATTEMPTS:
            return "give_up"
        return "schema" if state.get("schema_retry") else "make_sql"

    def after_validate(state: QState) -> Literal["execute", "make_sql", "schema", "give_up"]:
        return retry_target(state) or "execute"

    def after_execute(state: QState) -> Literal["answer", "finish", "make_sql", "schema", "give_up"]:
        if state.get("answer"):  # 시간 초과 안내
            return "finish"
        return retry_target(state) or "answer"

    g = StateGraph(QState)
    for name, fn in [("start_turn", start_turn), ("router", router), ("template_search", template_search),
                     ("schema", schema), ("make_template", make_template), ("make_sql", make_sql),
                     ("validate", validate), ("execute", execute), ("answer", answer), ("sources", sources),
                     ("save_template", save_template),
                     ("give_up", give_up), ("finish", finish)]:
        g.add_node(name, fn)
    g.add_edge(START, "start_turn")
    g.add_edge("start_turn", "router")
    g.add_conditional_edges("router", after_router)
    g.add_edge("template_search", "schema")
    g.add_conditional_edges("schema", after_schema)
    g.add_edge("make_template", "make_sql")
    g.add_edge("make_sql", "validate")
    g.add_conditional_edges("validate", after_validate)
    g.add_conditional_edges("execute", after_execute)
    g.add_edge("answer", "sources")
    g.add_edge("sources", "save_template")
    g.add_edge("save_template", "finish")
    g.add_edge("give_up", "finish")
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)
