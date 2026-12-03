"""질문 한 턴 실행. 민감 입력은 그래프·LLM·추적 전에 막는다. 이벤트는 FastAPI SSE와 CLI가 같이 쓴다."""

from __future__ import annotations

from collections.abc import AsyncIterator

from .sensitive import BLOCKED_ANSWER, is_sensitive


async def ask(graph, thread_id: str, text: str, metadata: dict | None = None) -> AsyncIterator[dict]:
    """이벤트: step(노드 끝남) / template / sql / result / token / retry / answer(마지막).
    막힌 질문은 원문을 상태·로그에 남기지 않는다."""
    if is_sensitive(text):
        yield {"type": "answer", "route": "blocked", "answer": BLOCKED_ANSWER, "notes": [], "conditions": [], "path": None,
               "row_count": None, "truncated": None, "sources": [], "collected_at": None,
               "sources_truncated": False}
        return
    answer, route, notes, conditions, result, path, prov, sql = None, None, [], [], None, None, None, None
    config = {"configurable": {"thread_id": thread_id}, "metadata": metadata or {}}
    # 체크포인트는 턴이 끝날 때만 남긴다(finish가 결과를 비운 뒤). 노드마다 남기면 조회 결과가 이력에 남는다
    async for mode, chunk in graph.astream({"input": text}, config, stream_mode=["updates", "custom"],
                                           durability="exit"):
        if mode == "custom":
            yield chunk
            continue
        for node, data in chunk.items():
            data = data or {}
            yield {"type": "step", "node": node}
            route = data.get("route", route)
            notes = data.get("notes", notes)
            sql = data.get("sql", sql)  # make_sql이 만든 것. 체크포인트를 턴 끝에만 남겨 중간 상태를 읽을 수 없다
            conditions = data.get("conditions", conditions)
            if node == "template_search":
                path = "template" if data.get("template") else "generated"
            # 맞았던 템플릿을 버림(schema: 뷰 누락, review: 검토 미달) / 되살림(give_up: 검토 전 첫 결과로 돌아감)
            if node in ("schema", "review", "give_up") and "template" in data:
                path = "template" if data["template"] else "generated"
            if node == "review" and data.get("review_result"):  # 평가용. 화면에는 단계 표시만
                yield {"type": "review", **data["review_result"]}
                if data["review_result"].get("retry"):
                    result = None  # 다시 만들 것이라 이 결과로 답하지 않는다
            if node == "give_up" and data.get("result"):  # 검토로 버렸던 첫 결과로 돌아감
                yield {"type": "sql", "sql": sql}
            if node == "schema" and data.get("selected_views"):  # 평가용(뷰 선택 재현율). 화면에는 안 나간다
                yield {"type": "views", "views": data["selected_views"],
                       "source": "template" if path == "template" else "llm"}
            if node == "template_search" and data.get("template"):
                t = data["template"]
                yield {"type": "template", "id": t.get("id"), "similarity": t.get("similarity")}
            if node == "validate" and data.get("last_error") is None:
                yield {"type": "sql", "sql": sql}
            if node in ("execute", "give_up") and data.get("result"):
                result = data["result"]
                yield {"type": "result", "columns": result["columns"], "rows": result["rows"],
                       "row_count": result["row_count"], "truncated": result["truncated"]}
            if node == "sources" and data.get("provenance"):
                prov = data["provenance"]
            if data.get("last_error"):
                yield {"type": "retry", "node": node, "error": data["last_error"]}
            if data.get("answer"):
                answer = data["answer"]
    yield {"type": "answer", "route": route, "answer": answer, "notes": notes, "conditions": conditions, "path": path,
           "row_count": result["row_count"] if result else None, "truncated": result["truncated"] if result else None,
           "sources": (prov or {}).get("sources", []), "collected_at": (prov or {}).get("collected_at"),
           "sources_truncated": bool((prov or {}).get("truncated"))}
