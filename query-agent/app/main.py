"""query-agent API (FastAPI + SSE).

POST /v1/messages   {message, thread_id?} → text/event-stream
GET  /health

이벤트(type): start(대화 ID) → step·template·sql·result·token → metadata → done. 실패는 error.
FE는 fetch + ReadableStream으로 받는다(EventSource는 GET만 돼 질문 본문을 못 보냄). 모르는 type은 무시한다.
실행: uvicorn app.main:create_app --factory
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import AsyncExitStack, aclosing, asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, Field, field_validator

from .agent import ask
from .config import LLMSettings
from .errors import classify, install_handlers
from .graph import Background, build_graph
from .llm import OpenAILLM
from .sensitive import BLOCKED_ANSWER, is_sensitive
from .sessions import Threads
from .tools import Catalog, connect

log = logging.getLogger("query-agent")
HEARTBEAT_SECONDS = 15  # 프록시가 유휴 연결을 끊지 않게
STEP_LABELS = {"router": "질문 이해", "template_search": "템플릿 찾기", "schema": "뷰 고르기",
               "make_sql": "SQL 만들기", "validate": "SQL 검사",
               "execute": "조회", "review": "결과 검토", "answer": "답변 쓰기"}


class Message(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    thread_id: str | None = Field(default=None, max_length=64, description="이전 응답의 start.thread_id. 없으면 새 대화")

    @field_validator("message")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("질문이 비어 있습니다")
        return v.strip()


def sse(event: dict) -> str:
    return f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


def to_client(e: dict) -> list[dict]:
    """그래프 이벤트 → 화면 이벤트. 내부용 retry는 step으로 줄인다."""
    t = e["type"]
    if t == "step":
        return [{"type": "step", "node": e["node"], "label": STEP_LABELS[e["node"]]}] if e["node"] in STEP_LABELS else []
    if t == "retry":
        return [{"type": "step", "node": "retry", "label": "SQL 다시 만들기"}]
    if t in ("template", "sql", "result", "token"):
        return [e]
    if t == "answer":
        meta = {k: e.get(k) for k in ("route", "path", "row_count", "truncated", "collected_at", "sources_truncated")} | \
            {"notes": e.get("notes") or [], "conditions": e.get("conditions") or [], "sources": e.get("sources") or []}
        return [{"type": "metadata", **meta}, {"type": "done", "route": e["route"], "answer": e["answer"]}]
    return []


HEADERS = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}  # 프록시 버퍼링·압축 방지


def create_app(graph=None, threads: Threads | None = None, tools=None) -> FastAPI:
    """graph·threads를 넘기면 그대로 쓴다(테스트). 없으면 lifespan에서 LLM·MCP 자식 프로세스를 띄워 만든다."""
    state: dict = {"graph": graph, "threads": threads, "tools": tools, "background": None}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with AsyncExitStack() as stack:
            if state["graph"] is None:
                llm = OpenAILLM(LLMSettings.from_env())  # .env를 먼저 읽고 추적을 켠다(MCP 자식에 임베딩 설정 전달)
                state["tools"] = await stack.enter_async_context(connect())
                checkpointer = InMemorySaver()
                state["background"] = Background(record=False)
                state["graph"] = build_graph(checkpointer, llm, state["tools"], await Catalog.load(state["tools"]),
                                             state["background"])
                state["threads"] = Threads(checkpointer)
            expiry = asyncio.create_task(state["threads"].run_expiry())
            try:
                yield
            finally:
                expiry.cancel()
                if state["background"]:  # MCP 자식을 닫기 전에 남은 템플릿 저장을 기다린다
                    await state["background"].drain(timeout=10)

    if not log.handlers:  # 질의 로그(대화 ID·경로·시간)를 stdout으로. 막힌 질문 원문은 남기지 않는다
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
    app = FastAPI(title="GPU AU Query Agent", version="0.1.0", lifespan=lifespan)
    install_handlers(app)

    @app.get("/health")
    async def health():
        """MCP 자식 프로세스가 죽으면 503 → k8s가 Pod를 다시 띄운다(자식만 따로 살리지 않는다)."""
        if state["graph"] is None:
            return JSONResponse({"status": "starting"}, status_code=503)
        if state["tools"] is not None:
            try:
                await asyncio.wait_for(state["tools"].client.list_tools(), 3)  # ping은 MCP 2.x 현재 모드에서 빠짐
            except Exception:  # noqa: BLE001
                return JSONResponse({"status": "mcp_down"}, status_code=503)
        return {"status": "ok"}

    @app.post("/v1/messages")
    async def messages(req: Message):
        if is_sensitive(req.message):  # 대화를 새로 만들지 않는다(상한을 채워 정상 대화를 밀어내지 않게)
            return StreamingResponse(blocked_stream(req.thread_id, state["threads"]), media_type="text/event-stream",
                                     headers=HEADERS)
        thread_id, thread, new = state["threads"].get(req.thread_id)
        start = {"type": "start", "thread_id": thread_id, "stream_id": str(uuid.uuid4()), "new_thread": new,
                 "expired": bool(req.thread_id) and new}  # FE가 보낸 대화가 만료·재시작으로 사라졌는지
        return StreamingResponse(stream(state["graph"], thread_id, thread, req.message, start),
                                 media_type="text/event-stream", headers=HEADERS)

    return app


async def blocked_stream(thread_id: str | None, threads: Threads):
    known = thread_id if thread_id in threads.items else None
    log.info(json.dumps({"thread_id": known, "route": "blocked"}))  # 차단 사실만, 원문은 남기지 않는다
    yield sse({"type": "start", "thread_id": known, "stream_id": str(uuid.uuid4()), "new_thread": False,
               "expired": bool(thread_id) and known is None})
    for out in to_client({"type": "answer", "route": "blocked", "answer": BLOCKED_ANSWER}):
        yield sse(out)


async def stream(graph, thread_id: str, thread, text: str, start: dict):
    """thread는 get()에서 사용 중으로 표시됐다(처리·락 대기 중에는 만료·상한에서 지우지 않는다)."""
    started, seen = time.monotonic(), {"route": None}
    try:
        yield sse(start)  # 대화 ID를 먼저 준다(중간에 끊겨도 FE가 ID를 가짐). 여기서 끊겨도 release는 돈다
        while True:  # 같은 대화는 순서대로. 앞 턴을 기다리는 동안에도 heartbeat
            try:
                await asyncio.wait_for(thread.lock.acquire(), HEARTBEAT_SECONDS)
                break
            except TimeoutError:
                yield ": keepalive\n\n"
        try:
            # aclosing: 끊기면 run_turn의 정리(그래프 취소·대기)가 끝난 뒤에 락을 푼다
            async with aclosing(run_turn(graph, thread_id, text, start["stream_id"], seen)) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            thread.lock.release()  # 취소가 겹쳐도 락은 푼다
            log.info(json.dumps({"thread_id": thread_id, "route": seen["route"],
                                 "seconds": round(time.monotonic() - started, 1)}, ensure_ascii=False))
    finally:
        Threads.release(thread)


async def run_turn(graph, thread_id: str, text: str, stream_id: str, seen: dict):
    """그래프를 따로 돌려 이벤트를 SSE로 흘린다. 끊기면 그래프를 취소하고 끝날 때까지 기다린다."""
    queue: asyncio.Queue = asyncio.Queue()

    async def produce():
        try:
            async for e in ask(graph, thread_id, text, metadata={"thread_id": thread_id, "stream_id": stream_id}):
                await queue.put(e)
        except Exception as exc:  # noqa: BLE001 - 스트림 중 실패는 error 이벤트로
            log.exception("그래프 실행 실패")
            code = classify(exc)
            await queue.put({"type": "error", "code": code.name, "message": code.message})
        finally:
            await queue.put(None)

    task = asyncio.create_task(produce())
    try:
        while True:
            try:
                e = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if e is None:
                return
            if e["type"] == "answer":
                seen["route"] = e["route"]
            for out in ([e] if e["type"] == "error" else to_client(e)):
                yield sse(out)
    finally:
        task.cancel()  # 사용자가 떠나면 LLM 호출을 바로 끊는다. DB 쿼리는 statement_timeout에 맡긴다
        await asyncio.gather(task, return_exceptions=True)  # 끝난 뒤에 락을 푼다(다음 턴과 겹치지 않게)
