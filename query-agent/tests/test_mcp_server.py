"""로컬 DB(docker compose, 5435)에 붙여 MCP 도구·Resource를 확인한다. DB가 없으면 건너뛴다."""

import json
from dataclasses import replace

import psycopg
import pytest
from mcp import Client

from app import db
from app.config import Settings
from app.mcp_server import build_server

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def settings():
    s = Settings.from_env()
    try:
        psycopg.connect(s.database_url, connect_timeout=2).close()
    except psycopg.OperationalError:
        pytest.skip("로컬 DB 없음")
    return replace(s, timeout_ms=1000, embedding_model=None, openai_api_key=None)  # 시간 초과 검사를 빨리, 템플릿은 test_templates.py


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def call(client, name, args):
    result = await client.call_tool(name, args)
    return result.structured_content or json.loads(result.content[0].text)


async def test_lists_tools_and_resources(settings):
    async with Client(build_server(settings)) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        assert tools == {"validate_sql", "run_query", "lookup_sources"}  # 임베딩 설정이 없으면 템플릿 도구 없음
    async with Client(build_server(settings, embedder=object())) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        assert tools == {"validate_sql", "run_query", "lookup_sources", "search_templates", "save_template"}
    async with Client(build_server(settings, readonly=True, embedder=object())) as client:
        assert "save_template" not in {t.name for t in (await client.list_tools()).tools}
        resources = {str(r.uri) for r in (await client.list_resources()).resources}
        assert "schema://agent/views" in resources


async def test_schema_resources(settings):
    async with Client(build_server(settings)) as client:
        whole = (await client.read_resource("schema://agent/views")).contents[0].text
        assert "## 공통 규칙" in whole
        one = (await client.read_resource("schema://agent/view/commitment_discount")).contents[0].text
        assert "## 공통 규칙" in one and "## agent.commitment_discount" in one
        assert "## agent.offer_latest" not in one
        status = (await client.read_resource("schema://agent/view/disclosure_status")).contents[0].text
        assert "## agent.disclosure_status" in status and "not_disclosed" in status


async def test_run_query(settings):
    async with Client(build_server(settings)) as client:
        r = await call(client, "run_query", {"sql": "SELECT provider_name, count(*) AS n FROM offer_latest GROUP BY 1 ORDER BY 1"})
        assert r["ok"] and r["columns"] == ["provider_name", "n"] and not r["truncated"]


async def test_run_query_truncates(settings):
    async with Client(build_server(settings)) as client:
        r = await call(client, "run_query", {"sql": "SELECT * FROM price_history"})
        assert r["ok"] and r["truncated"] and r["row_count"] == settings.max_rows


async def test_run_query_errors(settings):
    async with Client(build_server(settings)) as client:
        bad = await call(client, "run_query", {"sql": "DROP VIEW agent.offer_latest"})
        assert bad["error"]["type"] == "invalid_sql"
        missing = await call(client, "run_query", {"sql": "SELECT no_such_col FROM offer_latest"})
        assert missing["error"]["type"] == "schema"
        slow = await call(client, "run_query", {"sql": "SELECT count(*) FROM price_history a JOIN price_history b ON a.offer_id <> b.offer_id"})
        assert slow["error"]["type"] == "timeout"


async def test_pool_is_read_only(settings):
    # 검증을 빠져나가도 DB 쪽에서 쓰기를 막는다
    pool = db.open_pool(settings)
    await pool.open()
    try:
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("SHOW transaction_read_only")
            assert (await cur.fetchone())[0] == "on"
            await cur.execute("SHOW search_path")
            assert (await cur.fetchone())[0] == "agent"
    finally:
        await pool.close()


async def test_array_result_is_json(settings):
    async with Client(build_server(settings)) as client:
        r = await call(client, "run_query", {"sql": "SELECT contract_type, array_agg(effective_usd_gpu_hour) AS p "
                                                    "FROM offer_latest WHERE model_name = 'H100' GROUP BY 1"})
        assert r["ok"] and isinstance(r["rows"][0][1][0], float)


async def test_lookup_sources(settings):
    async with Client(build_server(settings)) as client:
        got = await call(client, "lookup_sources", {"providers": ["AWS"], "models": ["H100"], "contracts": ["on_demand"]})
        none = await call(client, "lookup_sources", {})
        injected = await call(client, "lookup_sources", {"providers": ["AWS' OR '1'='1"]})
    assert got["ok"] and got["sources"] and {s["provider"] for s in got["sources"]} == {"AWS"}
    assert all(s["url"] and s["offers"] > 0 for s in got["sources"])
    # 사업자당 한 줄, 링크는 공식 가격 페이지. 수집 주소(리전별 API)는 api_urls에 남는다
    assert len(got["sources"]) == 1 and got["sources"][0]["url"] == "https://aws.amazon.com/ec2/pricing/on-demand/"
    assert got["sources"][0]["source_type"] == "official_page"
    assert got["sources"][0]["api_urls"] and all("api.pricing" in u for u in got["sources"][0]["api_urls"])
    assert got["collected_at"]["min"] <= got["collected_at"]["max"]
    assert none == {"ok": True, "sources": [], "collected_at": None, "truncated": False}  # 조건 없으면 조회 안 함
    assert injected["ok"] and injected["sources"] == []  # 값은 바인딩되어 SQL이 바뀌지 않는다


def test_price_page_by_contract():
    from app.db import price_page
    assert price_page("AWS", ["spot"]) == "https://aws.amazon.com/ec2/spot/pricing/"
    assert price_page("AWS", ["on_demand", "spot"]) == "https://aws.amazon.com/ec2/pricing/on-demand/"  # 섞이면 기본
    assert price_page("Verda", ["spot"]) == "https://verda.com/pricing"  # 계약별 페이지가 없으면 기본
    assert price_page("없는사업자", ["spot"]) is None  # 모르면 수집 주소를 그대로 쓴다
