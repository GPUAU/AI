"""질문 한 턴 실행. 민감 입력은 그래프·LLM·추적 전에 막는다. 이벤트는 FastAPI SSE와 CLI가 같이 쓴다."""

from __future__ import annotations

from collections.abc import AsyncIterator

from .sensitive import BLOCKED_ANSWER, is_sensitive


async def ask(graph, thread_id: str, text: str, metadata: dict | None = None) -> AsyncIterator[dict]:
    """이벤트: step(노드 끝남) / sql / result / answer. 막힌 질문은 원문을 상태·로그에 남기지 않는다."""
    if is_sensitive(text):
        yield {"type": "answer", "route": "blocked", "answer": BLOCKED_ANSWER}
        return
    answer, route = None, None
    config = {"configurable": {"thread_id": thread_id}, "metadata": metadata or {}}
    async for update in graph.astream({"input": text}, config, stream_mode="updates"):
        for node, data in update.items():
            data = data or {}
            yield {"type": "step", "node": node}
            route = data.get("route", route)
            if node == "template_search" and data.get("template"):
                t = data["template"]
                yield {"type": "template", "id": t.get("id"), "similarity": t.get("similarity")}
            if node == "validate" and data.get("last_error") is None:
                yield {"type": "sql", "sql": (await graph.aget_state(config)).values.get("sql")}
            if node == "save_template" and data.get("saved_template_id"):
                yield {"type": "template_saved", "id": data["saved_template_id"]}
            if node == "execute" and data.get("result"):
                r = data["result"]
                yield {"type": "result", "columns": r["columns"], "rows": r["rows"], "row_count": r["row_count"],
                       "truncated": r["truncated"]}
            if data.get("last_error"):
                yield {"type": "retry", "node": node, "error": data["last_error"]}
            if data.get("answer"):
                answer = data["answer"]
    yield {"type": "answer", "route": route, "answer": answer}
