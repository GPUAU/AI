"""로컬 DB(docker compose, 5435)에 붙여 MCP 도구·Resource를 확인한다. DB가 없으면 건너뛴다."""

import json
from dataclasses import replace

import psycopg
import pytest
from mcp import Client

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
    return replace(s, timeout_ms=1000)  # 시간 초과 검사를 빨리 끝내려고


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def call(client, name, args):
    result = await client.call_tool(name, args)
    return result.structured_content or json.loads(result.content[0].text)


async def test_lists_tools_and_resources(settings):
    async with Client(build_server(settings)) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        assert tools == {"validate_sql", "run_query"}
        resources = {str(r.uri) for r in (await client.list_resources()).resources}
        assert "schema://agent/views" in resources


async def test_schema_resources(settings):
    async with Client(build_server(settings)) as client:
        whole = (await client.read_resource("schema://agent/views")).contents[0].text
        assert "## 공통 규칙" in whole
        one = (await client.read_resource("schema://agent/view/commitment_discount")).contents[0].text
        assert "## 공통 규칙" in one and "## agent.commitment_discount" in one
        assert "## agent.offer_latest" not in one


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
        slow = await call(client, "run_query", {"sql": "SELECT pg_sleep(3)"})
        assert slow["error"]["type"] == "timeout"


async def test_read_only_transaction(settings):
    async with Client(build_server(settings)) as client:
        r = await call(client, "run_query", {"sql": "SELECT current_setting('transaction_read_only') AS ro"})
        assert r["rows"] == [["on"]]
