"""질문 처리 그래프 (LangGraph).

라우터 → 템플릿 검색 → 스키마 → SQL 생성 → 검증 → 실행 → 결과 검토 → 답변 → 출처 → (템플릿 저장, 백그라운드).
어느 노드가 어떤 도구를 부를지는 엣지가 정한다(LLM이 도구를 고르지 않는다). 재시도·되돌아가기는 코드가 통제한다.
민감 입력 검사는 그래프 밖(agent.py)에서 LLM·추적 전에 한다.
템플릿 뼈대는 답변 뒤에 실행된 SQL로 만든다. 뼈대와 실행 SQL이 어긋나지 않고, 미적중 질문의 LLM 호출이 한 번 준다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from . import prompts as P
from .llm import LLM, record_tokens
from .sqlfacts import VALUE_COLUMNS, extract
from .sqlguard import views_in
from .tools import Catalog, MCPTools

log = logging.getLogger("query-agent")

MAX_ATTEMPTS = 3  # SQL 생성~실행 실패 허용 횟수
HISTORY = 6  # 라우터에 넘기는 최근 메시지 수
ROWS_FOR_ANSWER = 50
KNOWN_VALUES_TTL = 3600  # 0건 점검에 쓰는 모델·사업자·국가 목록 캐시(초)
REVIEW_ROWS = 10  # 결과 검토에 보여 주는 행 수
REVIEW_TIMEOUT = 20  # 결과 검토가 이보다 늦으면 통과로 본다(검토 장애로 답을 막지 않는다)
REVIEW_WARNING = "주의: 질문과 다르게 조회됐을 수 있음(결과 검토에서 맞지 않다고 봄)"

TIMEOUT_ANSWER = "조회 시간이 초과됐습니다. 모델·사업자·국가·기간 같은 조건을 좁혀 다시 물어봐 주세요."
GIVE_UP_ANSWER = "이 질문은 조회 SQL을 만들지 못했습니다. 조건을 바꾸거나 더 구체적으로 물어봐 주세요."
DB_DOWN_ANSWER = "가격 데이터베이스에 연결하지 못했습니다. 잠시 후 다시 물어봐 주세요."


class QState(TypedDict, total=False):
    input: str  # 이번 사용자 입력(원문)
    messages: list[dict]  # 대화. 다음 턴으로 넘어간다
    context: dict  # 누적 조건. 다음 턴으로 넘어간다
    question: str  # context와 합쳐 다시 쓴 질문
    route: str  # sql | clarify | reject
    template: dict | None  # 검색으로 맞은 템플릿 {"sql", "source": "search", "id", "similarity"}. 없으면 None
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
    value_checked: bool  # 0건이라 필터 값을 확인하고 한 번 다시 만들었는지
    missing_values: list[str]  # 데이터에 없는 필터 값(다시 만들어도 그대로일 때 답변에 넘김)
    conditions: list[str]  # SQL에서 코드로 뽑은 적용 조건·주의
    review_result: dict | None  # 결과 검토 {"verdict", "reason", "wrong_view", "retry"}. 평가 이벤트용
    review_retried: bool  # 결과 검토 미달로 SQL을 한 번 다시 만들었는지
    review_warning: bool  # 다시 만들어도 미달이라 답변에 주의를 붙인다
    review_fallback: dict | None  # 검토 미달로 다시 만들기 전 결과. 다시 만든 SQL이 끝내 실패하면 이것으로 답한다
    disclosure: list[dict]  # 0건일 때 질문 조건의 공개 상태(견적 문의·비공개 등). 가격이 없는 이유


TURN_FIELDS = {"question": None, "route": None, "template": None, "selected_views": [], "schema_retry": False,
               "sql": None, "notes": [], "errors": [], "last_error": None, "attempts": 0, "result": None,
               "provenance": None, "answer": None, "value_checked": False, "missing_values": [], "conditions": [],
               "disclosure": [], "review_result": None, "review_retried": False, "review_warning": False,
               "review_fallback": None}

# 결과 열 → 출처 조회 조건. 결과에 그 열이 있으면 결과 값을, 없으면 라우터가 뽑은 조건을 쓴다
SOURCE_COLUMNS = {"providers": (("provider_name", "provider"), "provider"),
                  "models": (("model_name", "model"), "model"),
                  "countries": (("country_code", "country"), "country"),
                  "contracts": (("contract_type", "contract"), "contract_type")}
CURRENT_VIEWS = {"offer_latest", "commitment_discount"}  # 출처 조회가 현재 가격표 기준이라 이 뷰만 쓴 답에만 붙인다
DISCLOSURE_ROWS = 20  # 답변에 넘기는 공개 상태 행 수
STATE_VIEWS = {"offer_latest", "commitment_discount", "disclosure_status"}  # 0건에 공개 상태를 붙이는 뷰(지금 상태를 묻는 질문)
LOCATION_COLUMNS = ("country_code", "region_code")  # 공개 상태 뷰에 없는 조건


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


def normalize(value: str) -> str:
    return "".join(c for c in value.lower() if c.isalnum())


def similar(value: str, known: str) -> bool:
    """오타로 볼 만큼 겹치는가. 대소문자·공백·기호를 빼고 같거나, 둘 다 3자 이상이면서 한쪽이 다른 쪽을 품는다(H10 ⊂ H100).
    2자 국가 코드는 같을 때만(CHINA가 IN을 품는다고 오타로 보지 않게)."""
    a, b = normalize(value), normalize(known)
    return bool(a) and (a == b or (min(len(a), len(b)) >= 3 and (a in b or b in a)))


def quote(values) -> str:
    return ", ".join("'" + str(v).replace("'", "''") + "'" for v in sorted(map(str, values)))


def disclosure_sql(filters: dict) -> str | None:
    """0건 질문의 모델·사업자·계약 조건으로 공개 상태를 찾는 SQL. 모델·사업자 조건이 없으면 None(전체는 답에 도움이 안 된다)."""
    where = [f"{col} IN ({quote(filters[col])})" for col in ("model_name", "provider_name") if filters.get(col)]
    if not where:
        return None
    if filters.get("contract_type"):  # 계약 NULL = 모델 단위(랙 수기 확인·등재 확인)라 같이 본다
        where.append(f"(contract_type IS NULL OR contract_type IN ({quote(filters['contract_type'])}))")
    return ("SELECT provider_name, model_name, contract_type, status, last_checked_at, status_reason, source_url, "
            f"target_scope FROM disclosure_status WHERE {' AND '.join(where)} "
            "ORDER BY model_name, provider_name, contract_type NULLS FIRST")


def mixes_estimate(question: str, sql: str) -> bool:
    """확정 할인율을 물었는데(추정은 묻지 않음) commitment_discount에서 추정(scenario)도 가져오는가.
    discount_status를 ok로 거르지 않으면 섞인다. 코드 규칙이라 LLM 비용이 없다(평가 q08)."""
    if "확정" not in question or "추정" in question:
        return False
    facts = extract(sql)
    return "commitment_discount" in facts.views and facts.filters.get("discount_status") != {"ok"}


def has_data(result: dict) -> bool:
    """0건 집계(count 0, 나머지 NULL)는 근거가 없다."""
    return any(v not in (None, 0) for row in result["rows"] for v in row)


class Background:
    """답변 뒤에 도는 작업(템플릿 뼈대 생성·저장). 응답(done)과 대화 락을 붙잡지 않는다.
    실패는 로그만 남긴다. 종료할 때·평가가 저장 결과를 읽을 때 drain으로 기다린다."""

    def __init__(self, limit: int = 2, record: bool = True):
        self.tasks: set[asyncio.Task] = set()
        self.limit = asyncio.Semaphore(limit)
        self.record = record  # 평가·테스트만 저장 ID를 모은다(운영은 쌓이기만 하므로 끔)
        self.saved: dict[str, list[int]] = {}  # 대화 ID → 저장한 템플릿 ID

    def spawn(self, coro) -> None:
        task = asyncio.create_task(self._run(coro))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _run(self, coro) -> None:
        async with self.limit:
            try:
                await coro
            except Exception:  # noqa: BLE001 - 템플릿 저장은 best-effort
                log.warning("템플릿 저장 실패", exc_info=True)

    async def drain(self, timeout: float | None = None) -> None:
        """남은 작업을 기다린다. 시간을 넘기면 취소한다(종료 때 MCP를 닫기 전에 부른다)."""
        if not self.tasks:
            return
        _, pending = await asyncio.wait(set(self.tasks), timeout=timeout)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def build_graph(checkpointer, llm: LLM, tools: MCPTools, catalog: Catalog, background: Background | None = None,
                review_on: bool | None = None):
    background = background or Background()
    if review_on is None:  # SQL_REVIEW=off로 끈다(A/B 평가·문제 시 되돌리기)
        review_on = os.getenv("SQL_REVIEW", "on").lower() not in ("off", "false", "0")
    known: dict[str, tuple[float, set[str] | None]] = {}  # 컬럼 → (읽은 시각, 데이터에 있는 값)

    async def known_values(col: str) -> set[str] | None:
        hit = known.get(col)
        if hit and time.monotonic() - hit[0] < KNOWN_VALUES_TTL:
            return hit[1]
        r = await tools.call("run_query", {"sql": f"SELECT DISTINCT {col} FROM offer_latest WHERE {col} IS NOT NULL"})
        if not r.get("ok") or r["truncated"]:
            return None  # 못 읽으면 확인하지 않는다. 실패는 캐시하지 않는다
        known[col] = (time.monotonic(), values := {str(row[0]) for row in r["rows"]})
        return values

    async def missing_values(sql: str) -> tuple[list[str], list[str]]:
        """WHERE에 건 모델·사업자·국가 값 중 데이터에 없는 것. (오타로 보이는 것, 그냥 없는 것).
        오타 = 대소문자·기호를 빼고 비교해 있는 값과 겹침(h100, H10 → H100). 목록을 못 읽으면 확인하지 않는다."""
        typos, absent, filters = [], [], extract(sql).filters
        for col in VALUE_COLUMNS:
            if col not in filters or (have := await known_values(col)) is None:
                continue
            for v in sorted(str(v) for v in filters[col] if str(v) not in have):
                close = [h for h in sorted(have) if similar(v, h)]
                if close:
                    typos.append(f"{col} {v} (비슷한 값: {', '.join(close)}. 있는 값: {', '.join(sorted(have)[:40])})")
                else:
                    absent.append(f"{col} {v}")
        return typos, absent

    async def disclosure(sql: str) -> list[dict]:
        """0건일 때 가격이 없는 이유(공개 상태). 실패하면 빈 목록.
        지금 상태를 묻는 뷰만(이력·사라진 오퍼 0건은 공개 상태와 무관). 공개 상태 뷰를 status로 걸러 0건이 된 경우도 부른다.
        공개(public) 행은 넘기지 않는다. 국가·리전 조건이 있는데 공개 행이 있으면 0건의 원인은 위치라 아무것도 넘기지 않는다."""
        facts = extract(sql)
        query = disclosure_sql(facts.filters) if facts.views & STATE_VIEWS else None
        if not query:
            return []
        r = await tools.call("run_query", {"sql": query})
        if not r.get("ok"):
            return []
        rows = [dict(zip(r["columns"], row)) for row in r["rows"]]
        if any(c in facts.filters for c in LOCATION_COLUMNS) and any(row["status"] == "public" for row in rows):
            return []
        return [row for row in rows if row["status"] != "public"][:DISCLOSURE_ROWS]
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
            update["template"] = None  # 뷰가 바뀌었으니 맞았던 템플릿은 버린다
        return update

    def view_docs(state: QState) -> str:
        return f"{catalog.get('공통 규칙')}\n\n{catalog.views(state['selected_views'])}"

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
        # 사용자 원문도 본다: 라우터가 질문을 다시 쓰며 "확정"을 지운 사례(평가 q08)
        if mixes_estimate(f"{state.get('input') or ''} {state.get('question') or ''}", state["sql"]):
            return failed(state, "질문은 확정 할인율을 묻는데 추정(scenario)이 들어 있습니다. discount_status = 'ok'만 쓰세요",
                          retry_schema=False)
        return {"last_error": None, "schema_retry": False}

    async def execute(state: QState) -> dict:
        r = await tools.call("run_query", {"sql": state["sql"]})
        if r["ok"]:
            if has_data(r):
                return {"result": r, "last_error": None}
            # 0건: 필터 값 오타(모델명 대소문자 등)면 있는 값을 주고 한 번만 다시 만든다.
            # 데이터가 아직 없는 모델(VR200)처럼 그냥 없는 값은 다시 만들지 않고 답변이 밝힌다
            typos, absent = await missing_values(state["sql"])
            if typos and not state.get("value_checked") and state.get("attempts", 0) + 1 < MAX_ATTEMPTS:
                return {**failed(state, "필터 값이 데이터에 없습니다: " + "; ".join(typos), retry_schema=False),
                        "value_checked": True}
            status = await disclosure(state["sql"])
            # 공개 상태가 있는 모델·사업자는 "데이터에 없는 값"이 아니라 추적 중인데 가격이 없는 것(VR200 비공개 등)
            tracked = {f"{col} {row[col]}" for row in status for col in ("model_name", "provider_name")}
            return {"result": r, "last_error": None, "disclosure": status,
                    "missing_values": [m for m in [*absent, *(t.split(" (")[0] for t in typos)] if m not in tracked]}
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
        facts = extract(state["sql"])
        conditions = [*facts.conditions(), *facts.warnings(),
                      *(f"데이터에 없는 값: {m}" for m in state.get("missing_values") or []),
                      *([REVIEW_WARNING] if state.get("review_warning") else [])]
        user = (f"질문: {state['question']}\n"
                f"SQL 조건(코드 확인): {json.dumps(conditions, ensure_ascii=False)}\n"
                f"기준(notes): {json.dumps(state.get('notes', []), ensure_ascii=False)}\n"
                f"조회 결과: {json.dumps(payload, ensure_ascii=False, default=str)}")
        if state.get("disclosure"):
            user += f"\n공개 상태(코드 확인): {json.dumps(state['disclosure'], ensure_ascii=False, default=str)}"
        if not hasattr(llm, "stream"):
            return {"answer": await llm.text("answer", P.ANSWER_SYSTEM, user), "conditions": conditions}
        write, parts = get_stream_writer(), []
        async for piece in llm.stream("answer", P.ANSWER_SYSTEM, user):
            parts.append(piece)
            write({"type": "token", "text": piece})  # FastAPI가 SSE token 이벤트로 보낸다
        return {"answer": "".join(parts).strip(), "conditions": conditions}

    async def review(state: QState) -> dict:
        """실행 결과를 보고 SQL이 질문에 맞게 답하는지 LLM이 본다(P2). 안전은 이미 코드가 봤다.
        미달이면 이유를 오류로 SQL을 한 번 다시 만든다(뷰가 틀렸으면 뷰 선택부터). 다시 만든 SQL은 검증부터 다시 거친다.
        그래도 미달이거나 남은 시도가 없으면 실행 결과로 답하고 주의를 붙인다. 이유 문장은 사용자에게 보이지 않는다.
        템플릿 적중 턴도 검토한다: 승인은 템플릿이 원래 질문에 맞다는 것이지, 이번 질문에 맞게 적중했다는 것은 아니다
        (의도 키가 없어 "최저가" 템플릿이 "평균" 질문에 맞을 수 있다). 미달이면 템플릿을 버리고 미적중처럼 다시 만든다.
        검토가 실패·지연되면 통과로 본다."""
        if not review_on:
            return {}
        r = state["result"]
        payload = {"columns": r["columns"], "rows": r["rows"][:REVIEW_ROWS], "row_count": r["row_count"],
                   "truncated": r["truncated"]}
        facts = extract(state["sql"])
        user = (f"뷰 목록:\n{catalog.get('뷰 목록')}\n\n"
                f"질문: {state['question']}\n"
                f"조건: {json.dumps(state.get('context') or {}, ensure_ascii=False)}\n"
                f"기준(notes): {json.dumps(state.get('notes', []), ensure_ascii=False)}\n"
                f"SQL 조건(코드 확인): {json.dumps([*facts.conditions(), *facts.warnings()], ensure_ascii=False)}\n"
                f"데이터에 없는 값: {json.dumps(state.get('missing_values') or [], ensure_ascii=False)}\n\n"
                f"SQL:\n{state['sql']}\n\n"
                f"결과(앞 {REVIEW_ROWS}행): {json.dumps(payload, ensure_ascii=False, default=str)}")
        try:
            out = await asyncio.wait_for(llm.json("review", P.REVIEW_SYSTEM, user, P.REVIEW_SCHEMA), REVIEW_TIMEOUT)
            verdict = out["verdict"]
        except Exception:  # noqa: BLE001 - 검토는 품질 장치. 장애로 답을 막지 않는다
            log.warning("결과 검토 실패(통과로 봄)", exc_info=True)
            return {"review_result": {"verdict": "error", "reason": "", "wrong_view": False, "retry": False}}
        result = {"verdict": verdict, "reason": out.get("reason") or "", "wrong_view": bool(out.get("wrong_view"))}
        if verdict == "ok":
            return {"review_result": {**result, "retry": False}}
        if not state.get("review_retried") and state.get("attempts", 0) + 1 < MAX_ATTEMPTS:
            keep = {k: state.get(k) for k in ("sql", "result", "notes", "missing_values", "disclosure", "selected_views",
                                              "template")}
            # 맞았던 템플릿은 버린다: "템플릿 구조를 따르라"와 "그 구조가 틀렸다"를 같이 주지 않는다.
            # 다시 만든 SQL이 통과하면 새 템플릿으로 저장된다(save_template은 템플릿 없이 답한 턴만 저장)
            return {**failed(state, f"결과 검토: {result['reason']}", retry_schema=result["wrong_view"]),
                    "review_result": {**result, "retry": True}, "review_retried": True, "review_fallback": keep,
                    "result": None, "disclosure": [], "missing_values": [], "template": None}
        return {"review_result": {**result, "retry": False}, "review_warning": True}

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

    async def build_and_save(question: str, context: dict | None, sql: str, thread_id: str) -> None:
        user = f"질문: {question}\n조건: {json.dumps(context or {}, ensure_ascii=False)}\n\n실행한 SQL:\n{sql}"
        out = await llm.json("template", P.TEMPLATE_SYSTEM, user, P.TEMPLATE_SCHEMA)
        saved = await tools.call("save_template", {"question": question, "context": context,
                                                   "sql_template": out["template_sql"], "example_sql": sql})
        if saved.get("embedding"):
            record_tokens("embedding", saved["embedding"]["tokens"])
        if saved.get("saved") and background.record:
            background.saved.setdefault(thread_id, []).append(saved["id"])

    async def save_template(state: QState, config: RunnableConfig) -> dict:
        """템플릿 없이 답했으면 실행된 SQL로 뼈대를 만들어 pending으로 저장한다(사람이 승인해야 검색에 나온다).
        LLM 호출이라 백그라운드로 돌려 답변 완료(done)를 늦추지 않는다."""
        if (state.get("template") is None and state.get("result") and not state.get("review_warning")
                and "save_template" in tools.names):  # 결과 검토에서 미달로 남은 SQL은 템플릿으로 두지 않는다
            background.spawn(build_and_save(state["question"], state.get("context"), state["sql"],
                                            config["configurable"]["thread_id"]))
        return {}

    async def give_up(state: QState) -> dict:
        if state.get("review_fallback"):  # 검토로 다시 만든 SQL이 끝내 실패: 버렸던 첫 결과로 답하고 주의를 붙인다
            return {**state["review_fallback"], "review_warning": True, "review_fallback": None, "last_error": None}
        return {"answer": GIVE_UP_ANSWER}

    async def finish(state: QState) -> dict:
        # 쿼리 결과 원본은 대화 상태에 남기지 않는다. review_fallback도 첫 조회 결과를 담는다(give_up만 쓰고 비움).
        # 이번 턴 필드를 통째로 비우지는 않는다: agent.py가 노드 결과로 route·notes·sql을 읽어 답변 메타데이터를 만든다
        messages = [*state["messages"], {"role": "assistant", "content": state.get("answer") or ""}]
        return {"messages": messages[-20:], "result": None, "provenance": None, "disclosure": [], "review_fallback": None}

    def after_router(state: QState) -> Literal["template_search", "finish"]:
        return "template_search" if state["route"] == "sql" else "finish"

    def retry_target(state: QState) -> str | None:
        """방금 단계가 실패했으면 돌아갈 곳. 성공이면 None."""
        if not state.get("last_error"):
            return None
        if state.get("attempts", 0) >= MAX_ATTEMPTS:
            return "give_up"
        return "schema" if state.get("schema_retry") else "make_sql"

    def after_validate(state: QState) -> Literal["execute", "make_sql", "schema", "give_up"]:
        return retry_target(state) or "execute"

    def after_execute(state: QState) -> Literal["review", "finish", "make_sql", "schema", "give_up"]:
        if state.get("answer"):  # 시간 초과 안내
            return "finish"
        return retry_target(state) or "review"

    def after_review(state: QState) -> Literal["answer", "make_sql", "schema", "give_up"]:
        return retry_target(state) or "answer"

    g = StateGraph(QState)
    for name, fn in [("start_turn", start_turn), ("router", router), ("template_search", template_search),
                     ("schema", schema), ("make_sql", make_sql),
                     ("validate", validate), ("execute", execute), ("review", review), ("answer", answer),
                     ("sources", sources),
                     ("save_template", save_template),
                     ("give_up", give_up), ("finish", finish)]:
        g.add_node(name, fn)
    g.add_edge(START, "start_turn")
    g.add_edge("start_turn", "router")
    g.add_conditional_edges("router", after_router)
    g.add_edge("template_search", "schema")
    g.add_edge("schema", "make_sql")
    g.add_edge("make_sql", "validate")
    g.add_conditional_edges("validate", after_validate)
    g.add_conditional_edges("execute", after_execute)
    g.add_conditional_edges("review", after_review)
    g.add_edge("answer", "sources")
    g.add_edge("sources", "save_template")
    g.add_edge("save_template", "finish")
    g.add_conditional_edges("give_up", lambda s: "answer" if s.get("result") and not s.get("answer") else "finish",
                            ["answer", "finish"])
    g.add_edge("finish", END)
    return g.compile(checkpointer=checkpointer)
