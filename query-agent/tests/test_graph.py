"""그래프 흐름 테스트. LLM은 정해진 답을 돌려주는 가짜, MCP 서버·DB는 진짜(로컬 DB가 없으면 건너뜀)."""

from dataclasses import replace

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.agent import ask
from app.config import Settings
from app.graph import (DB_DOWN_ANSWER, GIVE_UP_ANSWER, MAX_ATTEMPTS, TIMEOUT_ANSWER, Background, build_graph,
                       disclosure_sql)
from app.mcp_server import build_server
from app.sensitive import BLOCKED_ANSWER
from app.tools import Catalog, connect

pytestmark = pytest.mark.anyio

GOOD_SQL = ("SELECT provider_name, min(effective_usd_gpu_hour) AS usd FROM offer_latest "
            "WHERE listing_status = 'listed' AND is_fresh AND is_firm AND is_computed "
            "AND model_name = 'H100' AND contract_type = 'on_demand' GROUP BY 1 ORDER BY 2")
SLOW_SQL = "SELECT count(*) FROM price_history a JOIN price_history b ON a.offer_id <> b.offer_id"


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
    return replace(s, timeout_ms=1000, embedding_model=None, openai_api_key=None)  # 템플릿은 test_templates.py


class FakeLLM:
    """task별로 차례대로 꺼내 줄 답을 받는다. 부른 기록은 calls에 남긴다."""

    def __init__(self, **script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def _next(self, task, user):
        self.calls.append((task, user))
        if task == "review" and task not in self.script:  # 결과 검토는 따로 적지 않으면 통과
            return {"verdict": "ok", "reason": "", "wrong_view": False}
        return self.script[task].pop(0)

    async def json(self, task, system, user, schema):
        return self._next(task, user)

    async def text(self, task, system, user):
        return self._next(task, user)


def route(r="sql", question="미국 H100 온디맨드 최저가", reply=None, **context):
    return {"route": r, "question": question, "reply": reply, "context": context}


async def run(settings, llm, *questions):
    async with connect(build_server(settings)) as tools:
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)
        turns = []
        for q in questions:
            turns.append([e async for e in ask(graph, "t1", q)])
        await background.drain()  # 답변 뒤 템플릿 저장까지 끝낸다
        state = (await graph.aget_state({"configurable": {"thread_id": "t1"}})).values
        return turns, state


def last(events, kind):
    return [e for e in events if e["type"] == kind][-1]


def steps(events):
    return [e["node"] for e in events if e["type"] == "step"]


async def test_happy_path(settings):
    llm = FakeLLM(router=[route(model="H100")], schema=[{"views": ["offer_latest"]}],
                  template=[{"template_sql": GOOD_SQL.replace("'H100'", ":model")}],
                  sql=[{"sql": GOOD_SQL, "notes": ["사업자별 최저가"]}], answer=["H100 최저가는 …"])
    (events,), state = await run(settings, llm, "H100 온디맨드 최저가")
    assert steps(events) == ["start_turn", "router", "template_search", "schema", "make_sql",
                             "validate", "execute", "review", "answer", "sources", "save_template", "finish"]
    assert last(events, "result")["row_count"] > 0
    assert last(events, "answer")["sources"] and state["provenance"] is None  # 출처는 답변 뒤에 붙고 상태엔 안 남는다
    assert last(events, "answer")["answer"] == "H100 최저가는 …" and last(events, "answer")["route"] == "sql"
    assert state["result"] is None  # 결과 원본은 대화 상태에 남기지 않는다
    assert [m["role"] for m in state["messages"]] == ["user", "assistant"]
    tasks = [c[0] for c in llm.calls]
    # 뼈대 생성은 SQL 전에 없다(답변 뒤 실행된 SQL로 만든다: test_templates). 임베딩 설정이 없으면 아예 안 부른다
    assert tasks == ["router", "schema", "sql", "review", "answer"] and "템플릿:" not in llm.calls[2][1]
    # 답변에는 코드로 뽑은 조건이 들어가고, 지금 가격 조건을 다 걸었으니 주의는 없다
    conditions = last(events, "answer")["conditions"]
    assert "계약 유형: on_demand" in conditions and "확정가만" in conditions
    assert not any(c.startswith("주의") for c in conditions) and "SQL 조건(코드 확인)" in llm.calls[4][1]
    # 뷰 선택은 평가용 이벤트로 나간다(LLM이 골랐음)
    assert [e for e in events if e["type"] == "views"] == [{"type": "views", "views": ["offer_latest"], "source": "llm"}]


async def test_result_not_kept_in_checkpoint_history(settings):
    """체크포인트는 턴 끝에만 남는다. 노드마다 남기면 finish가 지운 조회 결과가 이력에 남는다."""
    any_rows = "SELECT provider_name, contract_type FROM offer_latest ORDER BY 1, 2 LIMIT 3"  # 신선도와 무관하게 행이 나옴
    llm = FakeLLM(router=[route(model="H100")] * 2, schema=[{"views": ["offer_latest"]}] * 2,
                  template=[{"template_sql": "…"}] * 2, sql=[{"sql": any_rows, "notes": []}] * 2,
                  answer=["첫 답", "둘째 답"])
    async with connect(build_server(settings)) as tools:
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools))
        config = {"configurable": {"thread_id": "t1"}}
        for q in ("H100 최저가", "다시"):
            events = [e async for e in ask(graph, "t1", q)]
            assert last(events, "result")["row_count"] > 0
            assert last(events, "sql")["sql"] == any_rows  # 중간 상태를 안 읽어도 sql 이벤트가 나간다
        history = [s async for s in graph.aget_state_history(config)]
    assert history and all(s.values.get("result") is None for s in history)
    assert [m["content"] for m in history[0].values["messages"]] == ["H100 최저가", "첫 답", "다시", "둘째 답"]


async def test_unknown_filter_value_regenerates_once(settings):
    """0건이고 필터 값이 데이터에 없으면(모델명 오타) 있는 값을 주고 한 번 다시 만든다."""
    typo, fixed = ("SELECT count(*) AS n FROM offer_latest WHERE model_name = 'H10'",
                   "SELECT count(*) AS n FROM offer_latest WHERE model_name = 'H100'")
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}], template=[{"template_sql": fixed}],
                  sql=[{"sql": typo, "notes": []}, {"sql": fixed, "notes": []}], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    error = last(events, "retry")["error"]
    assert "필터 값이 데이터에 없습니다: model_name H10" in error and "H100" in error
    assert last(events, "result")["rows"][0][0] > 0


async def test_missing_value_goes_to_answer(settings):
    """오타가 아니라 그냥 없는 값(수집하지 않는 모델)은 다시 만들지 않고 답변에 넘긴다."""
    sql = "SELECT count(*) AS n FROM offer_latest WHERE model_name = 'RTX4090'"
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}], sql=[{"sql": sql, "notes": []}],
                  answer=["수집하지 않는 모델입니다"])
    (events,), _ = await run(settings, llm, "q")
    assert steps(events).count("make_sql") == 1 and last(events, "answer")["answer"] == "수집하지 않는 모델입니다"
    assert "데이터에 없는 값: model_name RTX4090" in last(events, "answer")["conditions"]


async def test_tracked_model_without_price_gets_disclosure_status(settings):
    """가격이 없는 추적 모델(VR200)은 "데이터에 없는 값"이 아니라 공개 상태(비공개 등)를 답변에 넘긴다."""
    sql = ("SELECT provider_name, effective_usd_gpu_hour FROM offer_latest WHERE listing_status = 'listed' AND is_fresh "
           "AND is_firm AND is_computed AND model_name = 'VR200' AND contract_type = 'on_demand'")
    llm = FakeLLM(router=[route(model="VR200")], schema=[{"views": ["offer_latest"]}], sql=[{"sql": sql, "notes": []}],
                  answer=["VR200은 비공개입니다"])
    (events,), state = await run(settings, llm, "VR200 온디맨드 가격")
    assert steps(events).count("make_sql") == 1
    assert not any(c.startswith("데이터에 없는 값") for c in last(events, "answer")["conditions"])
    user = llm.calls[-1][1]
    assert "공개 상태(코드 확인)" in user and "VR200" in user.split("공개 상태(코드 확인)")[1]
    assert state["disclosure"] == []  # 대화 상태에 남기지 않는다


async def test_disclosure_view_filtered_to_zero_still_gets_status(settings):
    """공개 상태 뷰를 status로 걸러 0건이어도 그 모델은 "데이터에 없는 값"이 아니다."""
    sql = "SELECT provider_name, status FROM disclosure_status WHERE model_name = 'VR200' AND status = 'public'"
    llm = FakeLLM(router=[route(model="VR200")], schema=[{"views": ["disclosure_status"]}],
                  sql=[{"sql": sql, "notes": []}], answer=["없습니다"])
    (events,), _ = await run(settings, llm, "VR200 가격 공개한 곳 있어?")
    assert not any(c.startswith("데이터에 없는 값") for c in last(events, "answer")["conditions"])
    assert "not_disclosed" in llm.calls[-1][1]


async def test_no_disclosure_for_location_or_history_zero_rows(settings):
    """국가 조건 0건인데 공개된 사업자가 있으면, 또 이력 뷰 0건이면 공개 상태를 붙이지 않는다."""
    by_country = ("SELECT provider_name FROM offer_latest WHERE model_name = 'H100' AND contract_type = 'commitment' "
                  "AND country_code = 'KR'")
    history = ("SELECT offer_id FROM price_history WHERE model_name = 'H100' AND contract_type = 'commitment' "
               "AND collected_at > now() + interval '1 day'")
    for sql in (by_country, history):
        llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest", "price_history"]}],
                      sql=[{"sql": sql, "notes": []}], answer=["없음"])
        await run(settings, llm, "q")
        assert "공개 상태(코드 확인)" not in llm.calls[-1][1]


MISMATCH = {"verdict": "mismatch", "reason": "사업자별 최저가로 나눠야 함", "wrong_view": False}
ANY_ROWS = "SELECT provider_name, contract_type FROM offer_latest ORDER BY 1, 2 LIMIT 3"


async def test_review_mismatch_regenerates_once_then_answers(settings):
    """결과 검토가 미달이면 이유를 오류로 SQL을 한 번 다시 만들고, 다시 만든 SQL은 검증부터 거친다."""
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}],
                  sql=[{"sql": ANY_ROWS, "notes": []}, {"sql": GOOD_SQL, "notes": []}],
                  review=[MISMATCH, {"verdict": "ok", "reason": "", "wrong_view": False}], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert steps(events)[6:12] == ["execute", "review", "make_sql", "validate", "execute", "review"]
    assert "결과 검토: 사업자별 최저가로 나눠야 함" in llm.calls[[t for t, _ in llm.calls].index("sql", 3)][1]
    assert [e["verdict"] for e in events if e["type"] == "review"] == ["mismatch", "ok"]
    assert not any(c.startswith("주의: 질문과") for c in last(events, "answer")["conditions"])


async def test_review_mismatch_twice_warns_instead_of_blocking(settings):
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}],
                  sql=[{"sql": ANY_ROWS, "notes": []}] * 2, review=[MISMATCH, MISMATCH], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert last(events, "answer")["answer"] == "ok" and steps(events).count("make_sql") == 2
    assert any(c.startswith("주의: 질문과 다르게") for c in last(events, "answer")["conditions"])
    assert "사업자별 최저가" not in last(events, "answer")["answer"]  # 이유 문장은 사용자에게 안 보인다


async def test_review_wrong_view_goes_back_to_schema(settings):
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}, {"views": ["offer_latest"]}],
                  sql=[{"sql": ANY_ROWS, "notes": []}, {"sql": GOOD_SQL, "notes": []}],
                  review=[{**MISMATCH, "wrong_view": True}], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert steps(events)[7:9] == ["review", "schema"]


async def test_review_retry_that_fails_falls_back_to_first_result(settings):
    """검토로 다시 만든 SQL이 끝내 검증에 실패하면 버렸던 첫 결과로 답하고 주의를 붙인다(답을 잃지 않는다)."""
    bad = "SELECT * FROM public.provider"  # 공개 뷰가 아니라 검증 실패(뷰 선택부터 다시)
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}] * 3,
                  sql=[{"sql": GOOD_SQL, "notes": []}, {"sql": bad, "notes": []}, {"sql": bad, "notes": []}],
                  review=[MISMATCH], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert "give_up" in steps(events) and last(events, "answer")["answer"] == "ok"
    assert last(events, "result")["row_count"] > 0 and last(events, "sql")["sql"] == GOOD_SQL
    assert any(c.startswith("주의: 질문과 다르게") for c in last(events, "answer")["conditions"])


async def test_review_retry_keeps_no_result_in_checkpoint_history(settings):
    """검토 미달로 다시 만든 턴도 조회 결과를 대화 상태에 남기지 않는다. 첫 결과(review_fallback)는 give_up만 쓰고 비우므로
    다시 만든 SQL이 성공하면 finish가 비워야 한다(안 비우면 그 턴 체크포인트 이력에 대화 만료까지 남는다)."""
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}],
                  sql=[{"sql": ANY_ROWS, "notes": []}, {"sql": GOOD_SQL, "notes": []}],
                  review=[MISMATCH, {"verdict": "ok", "reason": "", "wrong_view": False}], answer=["ok"])
    async with connect(build_server(settings)) as tools:
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools))
        events = [e async for e in ask(graph, "t1", "q")]
        history = [s async for s in graph.aget_state_history({"configurable": {"thread_id": "t1"}})]
    assert [e["verdict"] for e in events if e["type"] == "review"] == ["mismatch", "ok"]  # 재시도 경로를 탔다
    assert history and all(s.values.get("result") is None and not s.values.get("review_fallback") for s in history)


async def test_review_failure_or_off_passes(settings):
    class Broken(FakeLLM):
        async def json(self, task, system, user, schema):
            if task == "review":
                raise RuntimeError("down")
            return await super().json(task, system, user, schema)
    llm = Broken(router=[route()], schema=[{"views": ["offer_latest"]}], sql=[{"sql": GOOD_SQL, "notes": []}],
                 answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert last(events, "answer")["answer"] == "ok"
    assert [e["verdict"] for e in events if e["type"] == "review"] == ["error"]  # 장애 건수를 센다
    async with connect(build_server(settings)) as tools:  # SQL_REVIEW=off와 같다
        off = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}], sql=[{"sql": GOOD_SQL, "notes": []}],
                      answer=["ok"])
        graph = build_graph(InMemorySaver(), off, tools, await Catalog.load(tools), review_on=False)
        [e async for e in ask(graph, "t1", "q")]
    assert "review" not in [t for t, _ in off.calls]


def test_mixes_estimate_only_when_confirmed_rate_is_asked():
    from app.graph import mixes_estimate
    both = "SELECT avg(discount_rate) FROM commitment_discount WHERE discount_status IN ('ok', 'scenario')"
    ok_only = "SELECT avg(discount_rate) FROM commitment_discount WHERE discount_status = 'ok'"
    assert mixes_estimate("사업자별 1년 약정 확정 할인율 비교해줘", both)
    assert mixes_estimate("확정 할인율", "SELECT avg(discount_rate) FROM commitment_discount")  # 거르지 않음
    assert not mixes_estimate("사업자별 1년 약정 확정 할인율 비교해줘", ok_only)
    assert not mixes_estimate("Verda 약정 할인율은?", both)  # 확정을 묻지 않음
    assert not mixes_estimate("확정이랑 추정 할인율 둘 다", both)
    assert not mixes_estimate("확정가 최저가", "SELECT min(effective_usd_gpu_hour) FROM offer_latest")


async def test_confirmed_rate_with_estimate_regenerates(settings):
    both = ("SELECT provider_name, discount_status, avg(discount_rate) FROM commitment_discount "
            "WHERE commitment_months = 12 AND discount_status IN ('ok', 'scenario') GROUP BY 1, 2")
    ok_only = ("SELECT provider_name, avg(discount_rate) FROM commitment_discount "
               "WHERE commitment_months = 12 AND discount_status = 'ok' GROUP BY 1")
    # 라우터가 다시 쓰며 "확정"을 지워도 사용자 원문으로 잡는다
    llm = FakeLLM(router=[route(question="공개 가격표의 1년 약정 할인율을 사업자별로 비교")],
                  schema=[{"views": ["commitment_discount"]}],
                  sql=[{"sql": both, "notes": []}, {"sql": ok_only, "notes": []}], answer=["ok"])
    (events,), _ = await run(settings, llm, "사업자별 1년 약정 확정 할인율 비교해줘")
    assert "추정(scenario)이 들어 있습니다" in last(events, "retry")["error"]
    assert last(events, "sql")["sql"] == ok_only


def test_disclosure_sql():
    assert disclosure_sql({"country_code": {"US"}}) is None  # 모델·사업자 없이는 찾지 않는다
    q = disclosure_sql({"model_name": {"VR200"}, "provider_name": {"O'Brien"}, "contract_type": {"on_demand"}})
    assert "model_name IN ('VR200')" in q and "provider_name IN ('O''Brien')" in q
    assert "(contract_type IS NULL OR contract_type IN ('on_demand'))" in q and "target_scope" in q


def test_similar_values():
    from app.graph import similar
    assert similar("h100", "H100") and similar("H10", "H100") and similar("H100 SXM", "H100")
    assert not similar("VR200", "B200") and not similar("RTX4090", "H100") and not similar("1", "H100")
    assert similar("us", "US") and not similar("CHINA", "IN") and not similar("RUSSIA", "US")


async def test_invalid_sql_regenerates(settings):
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}], template=[{"template_sql": "…"}],
                  sql=[{"sql": "SELECT pg_sleep(1)", "notes": []}, {"sql": GOOD_SQL, "notes": []}], answer=["ok"])
    (events,), state = await run(settings, llm, "q")
    assert [e["error"].split(":")[0] for e in events if e["type"] == "retry"] == ["검증 실패(function_not_allowed)"]
    assert "pg_sleep" in [c for c in llm.calls if c[0] == "sql"][1][1]  # 이전 SQL과 오류를 넣어 다시 만든다
    assert last(events, "answer")["answer"] == "ok"


async def test_unselected_view_goes_back_to_schema(settings):
    llm = FakeLLM(router=[route()], schema=[{"views": ["price_history"]}, {"views": ["offer_latest"]}],
                  template=[{"template_sql": "a"}, {"template_sql": "b"}],
                  sql=[{"sql": GOOD_SQL, "notes": []}, {"sql": GOOD_SQL, "notes": []}], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert steps(events).count("schema") == 2 and steps(events).count("make_sql") == 2
    assert "고르지 않은 뷰" in [c for c in llm.calls if c[0] == "schema"][1][1]


async def test_missing_column_goes_back_to_schema(settings):
    bad = "SELECT no_such_col FROM offer_latest"
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}] * 2, template=[{"template_sql": "…"}] * 2,
                  sql=[{"sql": bad, "notes": []}, {"sql": GOOD_SQL, "notes": []}], answer=["ok"])
    (events,), _ = await run(settings, llm, "q")
    assert "실행 오류(schema)" in last(events, "retry")["error"] and steps(events).count("schema") == 2


async def test_gives_up_after_max_attempts(settings):
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}], template=[{"template_sql": "…"}],
                  sql=[{"sql": "SELECT pg_sleep(1)", "notes": []}] * MAX_ATTEMPTS)
    (events,), _ = await run(settings, llm, "q")
    assert steps(events)[-2:] == ["give_up", "finish"] and last(events, "answer")["answer"] == GIVE_UP_ANSWER


async def test_timeout_is_not_retried(settings):
    llm = FakeLLM(router=[route()], schema=[{"views": ["price_history"]}], template=[{"template_sql": "…"}],
                  sql=[{"sql": SLOW_SQL, "notes": []}])
    (events,), _ = await run(settings, llm, "q")
    assert last(events, "answer")["answer"] == TIMEOUT_ANSWER and "make_sql" == steps(events)[4]
    assert steps(events).count("make_sql") == 1


async def test_clarify_and_follow_up_keeps_context(settings):
    llm = FakeLLM(router=[route("clarify", "가격 알려줘", "어떤 GPU 모델인가요?"),
                          route(question="H100 온디맨드 최저가", model="H100", contract_type="on_demand")],
                  schema=[{"views": ["offer_latest"]}], template=[{"template_sql": "…"}],
                  sql=[{"sql": GOOD_SQL, "notes": []}], answer=["ok"])
    (first, second), state = await run(settings, llm, "가격 알려줘", "H100 온디맨드")
    assert steps(first) == ["start_turn", "router", "finish"]
    assert (last(first, "answer")["route"], last(first, "answer")["answer"]) == ("clarify", "어떤 GPU 모델인가요?")
    router_input = [c for c in llm.calls if c[0] == "router"][1][1]
    assert "어떤 GPU 모델인가요?" in router_input and "H100 온디맨드" in router_input  # 앞 대화를 넘긴다
    assert state["context"]["model"] == "H100" and len(state["messages"]) == 4


async def test_sensitive_input_never_reaches_llm(settings):
    llm = FakeLLM()
    (events,), state = await run(settings, llm, "원가가 2달러인데 마진 30%면 제안가는?")
    assert len(events) == 1 and (events[0]["route"], events[0]["answer"]) == ("blocked", BLOCKED_ANSWER)
    assert llm.calls == [] and not state  # 그래프도 안 탄다(원문이 상태에 남지 않음)


async def test_db_down_is_not_retried(settings):
    """MCP 쪽 DB 연결 실패는 SQL을 다시 만들어도 같아 바로 안내한다."""
    llm = FakeLLM(router=[route()], schema=[{"views": ["offer_latest"]}], template=[{"template_sql": "…"}],
                  sql=[{"sql": GOOD_SQL, "notes": []}])
    async with connect(build_server(settings)) as tools:
        real = tools.call

        async def flaky(name, args):
            if name == "run_query":
                return {"ok": False, "error": {"type": "unavailable", "message": "연결 실패"}}
            return await real(name, args)

        tools.call = flaky
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools))
        events = [e async for e in ask(graph, "t1", "q")]
    assert last(events, "answer")["answer"] == DB_DOWN_ANSWER and steps(events).count("make_sql") == 1


def test_source_filters_prefers_result_columns():
    from app.graph import source_filters
    result = {"columns": ["provider_name", "usd"], "rows": [["AWS", 1.0], ["Nebius", 2.0], [None, 3.0]]}
    ctx = {"model": "H100", "provider": "Azure", "contract_type": "on_demand", "country": None}
    assert source_filters(result, ctx) == {"providers": ["AWS", "Nebius"], "models": ["H100"], "contracts": ["on_demand"]}
    assert source_filters({"columns": ["avg"], "rows": [[1.0]]}, None) == {}


def test_has_data_skips_empty_aggregate():
    from app.graph import has_data
    assert not has_data({"rows": [[0, None]]}) and has_data({"rows": [["AWS", 3.2]]})
    from app.graph import source_filters
    assert source_filters({"columns": ["provider", "contract"], "rows": [["AWS", "spot"]]}, None) == \
        {"providers": ["AWS"], "contracts": ["spot"]}  # 별칭 열도


async def test_no_sources_for_history_views(settings):
    """출처 조회는 현재 가격표 기준이라 이력 뷰를 쓴 답에는 붙이지 않는다."""
    sql = "SELECT provider_name, effective_usd_gpu_hour FROM price_history WHERE contract_type = 'on_demand' LIMIT 3"
    llm = FakeLLM(router=[route(model="H100")], schema=[{"views": ["price_history"]}],
                  template=[{"template_sql": sql}], sql=[{"sql": sql, "notes": []}], answer=["이력"])
    (events,), _ = await run(settings, llm, "H100 가격 이력")
    assert last(events, "result")["row_count"] > 0 and last(events, "answer")["sources"] == []
