"""FastAPI + SSE. 그래프는 가짜 LLM + 진짜 MCP 서버·로컬 DB(없으면 건너뜀)."""

import json
import time
from dataclasses import replace

import httpx
import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.config import Settings
from app.graph import build_graph
from app.main import create_app, to_client
from app.mcp_server import build_server
from app.sensitive import BLOCKED_ANSWER
from app.sessions import Threads
from app.tools import Catalog, connect
from tests.test_graph import GOOD_SQL, FakeLLM, route

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def settings():
    s = Settings.from_env()
    try:
        psycopg.connect(s.database_url, connect_timeout=2).close()
    except psycopg.OperationalError:
        pytest.skip("로컬 DB 없음")
    return replace(s, embedding_model=None, openai_api_key=None)


class StreamingLLM(FakeLLM):
    async def stream(self, task, system, user):
        for piece in self._next(task, user):
            yield piece


def sql_script(llm_cls=FakeLLM, answer="H100 최저가는 …", **extra):
    return llm_cls(router=[route(model="H100")] * 3, schema=[{"views": ["offer_latest"]}] * 3,
                   template=[{"template_sql": "…"}] * 3, sql=[{"sql": GOOD_SQL, "notes": ["사업자별 최저가"]}] * 3,
                   answer=[answer] * 3, **extra)


def parse(text: str) -> list[dict]:
    out = []
    for block in text.split("\n\n"):
        data = [line[6:] for line in block.splitlines() if line.startswith("data: ")]
        if data:
            out.append(json.loads(data[0]))
    return out


async def post(app, body):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        r = await client.post("/v1/messages", json=body)
        return r, (parse(r.text) if r.status_code == 200 else r.json())


async def make_app(settings, llm):
    stack = connect(build_server(settings))
    tools = await stack.__aenter__()
    saver = InMemorySaver()
    graph = build_graph(saver, llm, tools, await Catalog.load(tools))
    return create_app(graph, Threads(saver)), stack


async def test_stream_events_in_order(settings):
    app, stack = await make_app(settings, sql_script())
    try:
        r, events = await post(app, {"message": "H100 온디맨드 최저가"})
    finally:
        await stack.__aexit__(None, None, None)
    assert r.headers["content-type"].startswith("text/event-stream") and r.headers["x-accel-buffering"] == "no"
    types = [e["type"] for e in events]
    assert types[0] == "start" and types[-2:] == ["metadata", "done"]
    assert {"step", "sql", "result"} <= set(types)
    assert [e["label"] for e in events if e["type"] == "step"][:2] == ["질문 이해", "템플릿 찾기"]
    assert events[-1] == {"type": "done", "route": "sql", "answer": "H100 최저가는 …"}
    assert events[-2]["notes"] == ["사업자별 최저가"] and events[-2]["row_count"] > 0
    assert events[-2]["path"] == "generated" and "계약 유형: on_demand" in events[-2]["conditions"]
    # 출처·수집 시각은 결과의 사업자와 조건(H100·온디맨드)으로 코드가 붙인다
    sources = events[-2]["sources"]
    assert sources and all(s["url"] for s in sources) and events[-2]["collected_at"]["max"]


async def test_follow_up_keeps_thread_and_unknown_id_starts_new(settings):
    app, stack = await make_app(settings, sql_script())
    try:
        _, first = await post(app, {"message": "H100 온디맨드 최저가"})
        tid = first[0]["thread_id"]
        _, second = await post(app, {"message": "B200은?", "thread_id": tid})
        _, lost = await post(app, {"message": "B200은?", "thread_id": "사라진-대화"})
    finally:
        await stack.__aexit__(None, None, None)
    assert second[0]["thread_id"] == tid and not second[0]["new_thread"]
    assert lost[0]["thread_id"] != "사라진-대화" and lost[0]["expired"]


async def test_tokens_are_streamed(settings):
    app, stack = await make_app(settings, sql_script(StreamingLLM, answer=["H100 ", "최저가는 ", "3.20달러"]))
    try:
        _, events = await post(app, {"message": "H100 온디맨드 최저가"})
    finally:
        await stack.__aexit__(None, None, None)
    assert [e["text"] for e in events if e["type"] == "token"] == ["H100 ", "최저가는 ", "3.20달러"]
    assert events[-1]["answer"] == "H100 최저가는 3.20달러"


async def test_sensitive_and_validation(settings):
    llm = FakeLLM()
    app, stack = await make_app(settings, llm)
    try:
        _, blocked = await post(app, {"message": "원가 2달러에 마진 30%면?"})
        r, err = await post(app, {"message": ""})
        r2, _ = await post(app, {"message": "   "})
    finally:
        await stack.__aexit__(None, None, None)
    assert blocked[-1] == {"type": "done", "route": "blocked", "answer": BLOCKED_ANSWER} and llm.calls == []
    assert blocked[0]["thread_id"] is None and blocked[-2]["notes"] == []  # 차단 질문은 대화를 만들지 않는다
    assert r.status_code == 422 and err["code"] == "VALIDATION_ERROR" and err["isSuccess"] is False
    assert r2.status_code == 422  # 공백만 있는 질문


async def test_health_pings_mcp(settings):
    stack = connect(build_server(settings))
    tools = await stack.__aenter__()
    app = create_app(object(), Threads(InMemorySaver()), tools)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        ok = await client.get("/health")
        await stack.__aexit__(None, None, None)  # MCP 서버를 내리면 503
        down = await client.get("/health")
    assert ok.json() == {"status": "ok"} and down.status_code == 503


async def test_graph_failure_becomes_error_event(settings):
    import openai

    class Broken(FakeLLM):
        async def json(self, *a):
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://x"))

    app, stack = await make_app(settings, Broken())
    try:
        _, events = await post(app, {"message": "H100 가격"})
    finally:
        await stack.__aexit__(None, None, None)
    assert events[0]["type"] == "start" and events[-1]["type"] == "error"
    assert events[-1]["code"] == "LLM_UNAVAILABLE"


def test_threads_expire_and_evict():
    saver = InMemorySaver()
    threads = Threads(saver, ttl_seconds=60, max_threads=2)
    a, t, new = threads.get(None)
    assert new and threads.get(a)[0] == a
    Threads.release(t)
    Threads.release(t)
    threads.items[a].last_used = time.monotonic() - 120
    assert threads.expire() == 1 and a not in threads.items
    got = [threads.get(None) for _ in range(3)]
    assert len(threads.items) == 3  # 모두 사용 중이면 지우지 않는다(방금 만든 것이 스스로 지워지지 않게)
    for _, t, _ in got:
        Threads.release(t)
    threads.get(None)
    assert len(threads.items) == 2 and got[0][0] not in threads.items  # 다 쓴 것 중 오래된 것부터


async def test_disconnect_releases_thread_after_graph_stops():
    """끊기면 그래프가 멈춘 뒤에 락을 풀고, 사용 중 표시도 지운다."""
    import asyncio
    from app.main import stream
    finished = asyncio.Event()

    class SlowGraph:
        async def astream(self, *a, **k):
            try:
                yield ("updates", {"router": {"route": "sql"}})
                await asyncio.sleep(10)
            finally:
                await asyncio.sleep(0.05)  # 정리에 시간이 걸리는 그래프
                finished.set()

    threads = Threads(InMemorySaver())
    tid, thread, _ = threads.get(None)
    gen = stream(SlowGraph(), tid, thread, "H100 가격", {"type": "start", "stream_id": "s"})
    assert "start" in await gen.__anext__()
    assert "step" in await gen.__anext__()
    await gen.aclose()  # 사용자가 떠남
    assert finished.is_set() and not thread.lock.locked() and thread.active == 0


def test_eval_only_events_do_not_reach_the_screen():
    """뷰 선택(views)은 평가용이라 SSE로 내보내지 않는다."""
    assert to_client({"type": "views", "views": ["offer_latest"], "source": "llm"}) == []
