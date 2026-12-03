"""템플릿 저장소. 임베딩은 같은 글자면 같은 벡터를 주는 가짜, DB는 로컬(없으면 건너뜀)."""

import hashlib
from dataclasses import replace

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from app.agent import ask
from app.config import Settings
from app.graph import Background, build_graph
from app.mcp_server import build_server
from app.templates import key_conditions, mask_question, sql_hash
from app.tools import Catalog, connect
from tests.test_graph import GOOD_SQL, FakeLLM, route, steps

pytestmark = pytest.mark.anyio
MARK = "테스트용 템플릿"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeEmbedder:
    model = "fake-test"

    def __init__(self):
        self.calls = []

    async def embed(self, text):
        self.calls.append(text)
        digest = hashlib.sha256(text.encode()).digest()
        return [b / 255 + 0.01 for b in digest[:16]], {"model": self.model, "tokens": 5, "ms": 1}


@pytest.fixture(scope="module")
def settings():
    s = Settings.from_env()
    try:
        with psycopg.connect(s.database_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1 FROM query_agent.sql_template LIMIT 1")
    except psycopg.Error:
        pytest.skip("로컬 DB 또는 query_agent 스키마 없음(template_admin init)")
    return replace(s, timeout_ms=1000)


@pytest.fixture
def cleanup(settings):
    yield
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        conn.execute("DELETE FROM query_agent.sql_template WHERE embedding_model = 'fake-test'")


def test_mask_question():
    models, providers = {"H100", "B200"}, {"AWS", "Nebius"}
    assert mask_question("AWS H100 3년 약정 가격 얼마야", models, providers) == "{provider} {model} {months} 약정 가격 얼마야"
    assert mask_question("미국 b200 8장 us-east-1 최근 7일", models, providers) == \
        "{country} {model} {gpu_count} {region} 최근 {days}"
    assert mask_question("H1000 HAWS", models, providers) == "H1000 HAWS"  # 단어 안은 안 바꾼다
    assert mask_question("US H100 eu-north1 CANADA-1 use1-az3", models, providers) == \
        "{country} {model} {region} {region} {region}"
    assert mask_question("지난 일주일, 최근 이틀, 한 달", models, providers) == "지난 {days}, 최근 {days}, {months}"
    assert mask_question("on-demand 가격", models, providers) == "on-demand 가격"  # 숫자 없는 하이픈 낱말은 그대로
    assert mask_question("us-east-1에서 가격", models, providers) == "{region}에서 가격"  # 조사가 붙어도
    assert mask_question("가격이 주춤한 곳, 가능한 달", models, providers) == "가격이 주춤한 곳, 가능한 달"
    assert mask_question("VRAM 180 GB, GB 가격", models, providers) == "VRAM 180 GB, {country} 가격"


def test_sql_hash_ignores_values_but_not_conditions():
    a = sql_hash("SELECT * FROM offer_latest WHERE model_name = :model AND commitment_months = :months")
    b = sql_hash("SELECT * FROM offer_latest WHERE model_name = 'H100' AND commitment_months = 36")
    c = sql_hash("SELECT * FROM offer_latest WHERE provider_name = :provider")
    assert a == b != c
    spot = "SELECT * FROM offer_latest WHERE contract_type = 'spot'"
    on_demand = "SELECT * FROM offer_latest WHERE contract_type = 'on_demand'"
    # 상수만 다른 두 SQL은 fingerprint가 같지만 조건이 다르면 따로 저장된다
    assert sql_hash(spot, {"contract_type": "spot"}) != sql_hash(on_demand, {"contract_type": "on_demand"})


def test_key_conditions():
    assert key_conditions({"model": "H100", "contract_type": "spot", "country": None}) == \
        {"contract_type": "spot", "currency": "USD", "filters": ["model"]}
    assert key_conditions({"model": "H100", "country": "US"})["filters"] == ["country", "model"]  # 거른 조건이 다르면 다른 템플릿


async def test_save_then_search_only_after_approval(settings, cleanup):
    embedder = FakeEmbedder()
    async with connect(build_server(settings, embedder=embedder)) as tools:
        q, ctx = f"{MARK} 미국 H100 온디맨드 최저가", {"contract_type": "on_demand"}
        tpl = GOOD_SQL.replace("'H100'", ":model")
        saved = await tools.call("save_template", {"question": q, "context": ctx, "sql_template": tpl,
                                                   "example_sql": GOOD_SQL})
        assert saved["saved"] and saved["question_masked"].endswith("{country} {model} 온디맨드 최저가")
        again = await tools.call("save_template", {"question": q, "context": ctx, "sql_template": tpl,
                                                   "example_sql": GOOD_SQL})
        assert not again["saved"]  # 같은 구조는 한 번만

        assert (await tools.call("search_templates", {"question": q, "context": ctx}))["template"] is None  # pending
        with psycopg.connect(settings.database_url, autocommit=True) as conn:
            conn.execute("UPDATE query_agent.sql_template SET status = 'approved' WHERE id = %s", (saved["id"],))

        other_model = f"{MARK} 미국 B200 온디맨드 최저가"  # 값만 다르면 같은 템플릿
        hit = await tools.call("search_templates", {"question": other_model, "context": ctx})
        assert hit["template"]["id"] == saved["id"] and hit["template"]["similarity"] > 0.99
        spot = await tools.call("search_templates", {"question": other_model, "context": {"contract_type": "spot"}})
        assert spot["template"] is None  # 조건이 다르면 안 맞음


async def test_save_rejects_invalid_sql(settings, cleanup):
    async with connect(build_server(settings, embedder=FakeEmbedder())) as tools:
        r = await tools.call("save_template", {"question": MARK, "sql_template": "SELECT * FROM pg_user",
                                               "example_sql": "SELECT * FROM pg_user"})
        assert not r["saved"]
        # 실행된 SQL은 맞아도 템플릿 자체가 규칙을 어기면 저장하지 않는다
        bad_tpl = "SELECT * FROM offer_latest WHERE model_name = :model UNION SELECT * FROM pg_user"
        r = await tools.call("save_template", {"question": MARK, "sql_template": bad_tpl, "example_sql": GOOD_SQL})
        assert not r["saved"]


async def test_readonly_server_searches_without_write_tool(settings, cleanup):
    async with connect(build_server(settings, readonly=True, embedder=FakeEmbedder())) as tools:
        assert "save_template" not in tools.names
        assert (await tools.call("search_templates", {"question": MARK}))["template"] is None


async def test_graph_saves_template_from_final_sql_after_retry(settings, cleanup):
    """뼈대는 답변 뒤에 실행된 SQL로 만든다. 재시도한 턴도 버린 SQL이 아니라 마지막 SQL로 저장한다."""
    q = f"{MARK} 재시도한 질문"
    llm = FakeLLM(router=[route(question=q)], schema=[{"views": ["offer_latest"]}],
                  template=[{"template_sql": GOOD_SQL.replace("'H100'", ":model")}],
                  sql=[{"sql": "SELECT pg_sleep(1)", "notes": []}, {"sql": GOOD_SQL, "notes": []}], answer=["답"])
    async with connect(build_server(settings, embedder=FakeEmbedder())) as tools:
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)
        events = [e async for e in ask(graph, "t1", q)]
        await background.drain()
    assert any(e["type"] == "retry" for e in events) and events[-1]["answer"] == "답"
    template_input = [c[1] for c in llm.calls if c[0] == "template"][0]
    assert GOOD_SQL in template_input and "pg_sleep" not in template_input
    assert len(background.saved["t1"]) == 1


async def test_graph_reuses_approved_template_and_saves_new_one(settings, cleanup):
    embedder = FakeEmbedder()
    q = f"{MARK} 미국 H100 온디맨드 최저가"
    llm = FakeLLM(router=[route(question=q, contract_type="on_demand")] * 2,
                  schema=[{"views": ["offer_latest"]}], template=[{"template_sql": GOOD_SQL.replace("'H100'", ":model")}],
                  sql=[{"sql": GOOD_SQL, "notes": []}] * 2, answer=["첫 답", "둘째 답"])
    async with connect(build_server(settings, embedder=embedder)) as tools:
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)
        first = [e async for e in ask(graph, "t1", q)]
        await background.drain()
        assert len(background.saved["t1"]) == 1 and not any(e["type"] == "template" for e in first)
        with psycopg.connect(settings.database_url, autocommit=True) as conn:
            conn.execute("UPDATE query_agent.sql_template SET status = 'approved' WHERE embedding_model = 'fake-test'")
        second = [e async for e in ask(graph, "t2", q)]
        await background.drain()
    # 템플릿이 맞으면 뷰 선택 LLM을 건너뛰고, 맞은 턴은 다시 저장하지 않는다
    assert "t2" not in background.saved and "schema" in steps(second)
    assert [e for e in second if e["type"] == "template"][0]["similarity"] > 0.99
    assert [c[0] for c in llm.calls].count("schema") == 1 and [c[0] for c in llm.calls].count("template") == 1
    assert second[-1]["path"] == "template"
    assert [c[0] for c in llm.calls].count("review") == 2  # 적중 턴도 결과 검토를 거친다(턴마다 1번)
    assert "템플릿:" in [u for t, u in llm.calls if t == "sql"][-1]


# ── 적중 턴의 결과 검토 ────────────────────────────────────────────────────
OK = {"verdict": "ok", "reason": "", "wrong_view": False}
MISMATCH = {"verdict": "mismatch", "reason": "최저가가 아니라 평균을 내야 함", "wrong_view": False}
AVG_SQL = ("SELECT avg(usd) AS avg_usd, count(*) AS providers FROM (SELECT provider_name, min(effective_usd_gpu_hour) AS usd "
           "FROM offer_latest WHERE listing_status = 'listed' AND is_fresh AND is_firm AND is_computed "
           "AND model_name = 'H100' AND contract_type = 'on_demand' GROUP BY provider_name) p")


async def hit_turn(settings, llm, embedder):
    """첫 턴(미적중)에서 저장한 템플릿을 승인하고, 같은 질문의 둘째 턴(적중)을 돌린다."""
    q = llm.script["router"][0]["question"]
    async with connect(build_server(settings, embedder=embedder)) as tools:
        background = Background()
        graph = build_graph(InMemorySaver(), llm, tools, await Catalog.load(tools), background)
        [e async for e in ask(graph, "t1", q)]
        await background.drain()
        with psycopg.connect(settings.database_url, autocommit=True) as conn:
            conn.execute("UPDATE query_agent.sql_template SET status = 'approved' WHERE embedding_model = 'fake-test'")
        second = [e async for e in ask(graph, "t2", q)]
        await background.drain()
    assert any(e["type"] == "template" for e in second)  # 둘째 턴은 적중
    return second, background


async def test_hit_review_mismatch_drops_template_and_saves_new_one(settings, cleanup):
    """적중했는데 검토 미달이면 템플릿을 버리고 미적중처럼 다시 만든다. 통과한 새 SQL은 새 템플릿(pending)으로 저장한다."""
    q = f"{MARK} 미국 H100 온디맨드 가격"
    llm = FakeLLM(router=[route(question=q, contract_type="on_demand")] * 2, schema=[{"views": ["offer_latest"]}],
                  template=[{"template_sql": GOOD_SQL.replace("'H100'", ":model")},
                            {"template_sql": AVG_SQL.replace("'H100'", ":model")}],
                  sql=[{"sql": GOOD_SQL, "notes": []}, {"sql": GOOD_SQL, "notes": []}, {"sql": AVG_SQL, "notes": []}],
                  review=[OK, MISMATCH, OK], answer=["첫 답", "둘째 답"])
    second, background = await hit_turn(settings, llm, FakeEmbedder())
    sql_prompts = [u for t, u in llm.calls if t == "sql"]
    assert "템플릿:" in sql_prompts[1] and "템플릿:" not in sql_prompts[2]  # 다시 만들 때는 템플릿을 주지 않는다
    assert "결과 검토: 최저가가 아니라 평균을 내야 함" in sql_prompts[2]
    assert second[-1]["path"] == "generated" and second[-1]["answer"] == "둘째 답"
    assert not any(c.startswith("주의: 질문과") for c in second[-1]["conditions"])
    assert len(background.saved["t2"]) == 1  # 새 의도의 템플릿
    with psycopg.connect(settings.database_url) as conn:
        status = conn.execute("SELECT status FROM query_agent.sql_template WHERE id = %s",
                              (background.saved["t2"][0],)).fetchone()[0]
    assert status == "pending"  # 사람이 승인해야 검색에 나온다


async def test_hit_review_retry_fails_falls_back_to_template_result(settings, cleanup):
    """템플릿을 버리고 다시 만든 SQL이 끝내 실패하면 템플릿 결과로 답하고 주의를 붙인다. 경로는 template, 저장은 안 한다."""
    q = f"{MARK} 미국 H100 온디맨드 가격대"
    bad = "SELECT * FROM public.provider"  # 공개 뷰가 아니라 검증 실패(뷰 선택부터 다시)
    llm = FakeLLM(router=[route(question=q, contract_type="on_demand")] * 2, schema=[{"views": ["offer_latest"]}] * 2,
                  template=[{"template_sql": GOOD_SQL.replace("'H100'", ":model")}],
                  sql=[{"sql": GOOD_SQL, "notes": []}, {"sql": GOOD_SQL, "notes": []},
                       {"sql": bad, "notes": []}, {"sql": bad, "notes": []}],
                  review=[OK, MISMATCH], answer=["첫 답", "둘째 답"])
    second, background = await hit_turn(settings, llm, FakeEmbedder())
    assert "give_up" in steps(second) and second[-1]["answer"] == "둘째 답"
    assert second[-1]["path"] == "template"
    assert [e for e in second if e["type"] == "sql"][-1]["sql"] == GOOD_SQL
    assert any(c.startswith("주의: 질문과 다르게") for c in second[-1]["conditions"])
    assert "t2" not in background.saved
